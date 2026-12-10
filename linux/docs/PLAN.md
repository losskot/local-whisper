# local-whisper for Linux: build plan

Status: analyst output, 2026-12-10. Read SPEC.md (behaviour) and ARCHITECTURE.md (design, test recipes) first. Each task below is one focused coder run (Sonnet, under about 800 lines of code including tests) followed by a tester run. Tasks are ordered so that a working dictation exists as early as possible: milestone M1 (a WAV file in, inserted text out, no hardware) after T8b, milestone M2 (real hotkey, real recording, text pasted at the cursor, no UI) after T11.

## 0. Rules for every task

Repository layout: ARCHITECTURE.md section 4.1. Python 3.14 system interpreter, standard library plus system `gi`, `evdev`, `PIL` (tests only). No pip installs, no virtualenv. Tests run from `linux/` as `python3 -m pytest <path> -q`. pytest-asyncio is not installed; coroutine tests use a `run(coro)` helper (`asyncio.run`) defined in `linux/tests/conftest.py` (task T1).

Environment variables used by tests and the harness: `LW_HOME`, `LW_STATE_DIR`, `LW_RUNTIME_DIR` redirect the three directories (ARCHITECTURE 4.3). Tests always set them to temporary directories.

Safety rules the code under `tests/` must honour and the tester must check (the live desktop belongs to the owner):

1. No `ydotool`, no uinput device, no `xdotool`, no `wtype`, no live RemoteDesktop portal or `org.gnome.Mutter.RemoteDesktop` call on the live bus. Key injection is tested with fakes, or inside the nested session (ARCHITECTURE 9.3) on its private bus only.
2. Never restart, reload or kill the live `gnome-shell`; never `gnome-extensions enable/disable/install` on the live session; never write dconf or gsettings in the live session.
3. Never change the default audio sink or source or any volume; never play to the speakers. Playback only through the manual-link recipe of ARCHITECTURE 8.3.
4. HTTP only to `127.0.0.1:8003` (and mock servers on loopback). Never to port 8002. No other network access from tests.
5. Do not stop, restart or reconfigure existing services (whisper, llama, ydotoold, VocaLinux, pipewire).
6. Do not read `/dev/input` event streams; `evdev` listing, capabilities and `active_keys()` are allowed.

Definition of done for every task: the acceptance commands below pass; new code has unit tests; no TODO placeholders; log lines use the tags of SPEC; no module imports Lua or Hammerspoon names except in comments citing `M:` lines; SPEC, ARCHITECTURE and PLAN are not edited by coder runs (report doc errors to the orchestrator instead).

Tester kinds: H = headless unit test; O = oracle differential test against the Mac Lua (needs `liblua5.3.so.0`, present); W = WAV-feed end to end (needs the whisper server on 127.0.0.1:8003); V = virtual microphone (PipeWire, ARCHITECTURE 8.3); N = nested GNOME Shell (ARCHITECTURE 9.3); X = Xvfb rendering; M = human-only morning check.

## 1. Interfaces fixed by this plan (names the tasks share)

```
paths.py     LW_HOME, STATE_DIR, RUNTIME_DIR, ARCHIVE_DIR, LOG_FILE, SOCKET_PATH, SCRATCH_DIR            (module constants, functions resolve env at call time)
log.py       log(msg)                                         writes "[HH:MM:SS] msg\n" to LOG_FILE and journald
config.py    get_lang() get_output_mode() get_enter_mode() get_model_name() is_api_mode() get_mic() read_prompt()
             set_lang(v) set_output_mode(v) set_enter_mode(on) set_model(v) set_mic(v) cycle_lang() cycle_model() cycle_output() cycle_enter()
             available_models() list_mics() load_api_config() read_azure_config() get_trigger_spec()
textproc.py  normalize_text(s) post_process(s, app_id=None) is_hallucination(s) is_noise(s) join_api_text(decoded) normalize_api_lang(s)
             strip_timestamps(s) provider_error_message(exc_or_status)
wavutil.py   chunk_files(dir) wav_rms(path) split_at_silence(chunks, max_secs=55, lookback=8, rms=wav_rms, log=None) concat_wavs(paths, out) write_wav(path, samples, rate=16000)
netutil.py   post_multipart(url, fields, files, headers=None, timeout=60) get(url, timeout) with_retry(...) ProviderError(kind, message)
providers.py Result(text, lang)  class Provider: async transcribe(wav, lang, prompt, timeout) -> Result
             WhisperCppProvider OpenAIProvider AzureProvider LocalCliProvider LocalServerProvider  Backend (per-job chain selector, SPEC 6.1)
pipeline.py  Job  PipelineManager(...)  (SPEC 5)
controller.py Controller(...)  Timings dataclass  (SPEC 4)
recorder.py  python -m localwhisper.recorder OUTDIR [--device NODE] [--source pw|ffmpeg|file:WAV] [--speed N]; class RecorderProcess (daemon-side wrapper)
hotkey.py    TriggerSpec.parse(str)  HoldTracker  EvdevReader  (SPEC 4.2)
insert.py    Inserter.insert(text, mode, app) backends shell|ydotool|clipboard   chord_for(app=None, rule=None) -> list[int] (evdev codes)
             focus.py  Signature  FocusProvider.get() -> Signature|None  (UiFocus, AtspiFocus)
actions.py   load_hooks() run_before(ctx) run_after(ctx) Ctx (SPEC 9)
menu.py      build_menu(state) -> dict    recent.py  load() add(entry) save()
uiserver.py  UiServer (ARCHITECTURE 5)       cli.py  lwctl, `feed`
```

A task may add helpers but must keep these names and signatures so later tasks and the tester's one-liners keep working.

## 2. Task list

### T1. Scaffold, paths, logging, settings files (H)

Goal: package skeleton, test infrastructure, and the settings layer with the exact read rules of SPEC section 2.
Files: `linux/localwhisper/{__init__,__main__,paths,log,config}.py`, `linux/tests/{conftest.py,unit/test_config.py}`, `linux/pytest.ini` (markers `oracle server pipewire nested xvfb`), `linux/tests/conftest.py` with `run(coro)`, temp-dir fixture setting `LW_*`, and the `forbidden_calls` fixture of ARCHITECTURE 9.5.
Depends on: nothing. About 450 lines.
Acceptance:
```
cd linux && python3 -m pytest tests/unit/test_config.py -q          # expect: all passed
cd linux && LW_HOME=$(mktemp -d) python3 -c "
from localwhisper import config as c
print(c.get_lang(), c.get_output_mode(), c.get_enter_mode(), c.get_model_name())"
# expect: en paste False medium     (no files exist; model default is `medium` per SPEC section 2; the installer later writes `API`)
```
Unit tests must cover: invalid `lang` becomes `en`; `output` other than `type`/`copy` becomes `paste`; `enter` is on only for exactly `on`; `model` sentinel `API`; a saved model whose `ggml-<name>.bin` is missing falls back to `medium`; `available_models()` ignores `ggml-large-v3-turbo.bin.save` and sorts; `cycle_lang` order en, ru, uk, auto, en; `cycle_model` appends `API` last and wraps; `recent.json` round trip; log line regex `^\[\d\d:\d\d:\d\d\] `.

### T2. Text processing and hallucination filter, with the Lua oracle (H, O)

Goal: `textproc.py` reproducing SPEC section 7 and Appendix C exactly; `is_noise` = `is_hallucination` plus the extension list (`data/hallucinations_extra.txt` shipped with the package, seeded with `Продолжение следует`, `Дякую за перегляд`, `Дякую`, the entries of `~/Documents/code/srv/whisper/hallucinations/whole.txt` worth keeping; optional `LW_HOME/hallucinations.txt`) plus "no letter or digit at all" (for example `.`).
Files: `linux/localwhisper/textproc.py`, `linux/localwhisper/data/hallucinations_extra.txt`, `linux/tests/unit/test_textproc.py`, `linux/tests/oracle/lua_oracle.py` (the ctypes harness of ARCHITECTURE 9.2), `linux/tests/oracle/test_textproc_oracle.py`.
Depends on: T1 (log only). About 500 lines.
Acceptance:
```
cd linux && python3 -m pytest tests/unit/test_textproc.py tests/oracle/test_textproc_oracle.py -q    # expect: all passed, 0 skipped on this machine
python3 -c "
from localwhisper.textproc import post_process as p, is_hallucination as h, is_noise as n, join_api_text as j
print(repr(p('Um, so I think, uh, we should ship it on Friday.')))
print(repr(p('um_x and (um) and um-')), repr(p('Um.')), repr(p('hello world','gnome-terminal-server')))
print(h('Продолжение следует...'), n('Продолжение следует...'), h('(a) b (c)'), n('.'))
print(repr(j({'segments':[{'text':' Hello wor'},{'text':'ld. How are'},{'text':' you?'}]})))"
# expect, one per line:
#   ', so I think, , we should ship it on Friday.'
#   '_x and () and -' '.' 'hello world'
#   False True True True
#   ' Hello world. How are you?'
```
The oracle test runs at least 2000 random strings through `postProcess`, `isHallucination`, `normalizeText`, `joinApiText` of `git show 6321b2c:hammerspoon/init.lua` (line ranges M:120-128, M:362-412, M:624-635) and compares with the Python functions, including Cyrillic, underscores, brackets and punctuation. Every Appendix C vector is also a plain unit test.

### T3. WAV utilities and silence-aware splitting (H, O)

Goal: `wavutil.py`: numeric chunk sort (999 to 1000 boundary), `wav_rms` (SPEC 5.1), pure-Python concat of equal-format PCM WAVs, WAV writer, `split_at_silence` with the exact algorithm and log lines of SPEC 5.2.
Files: `linux/localwhisper/wavutil.py`, `linux/tests/unit/test_wavutil.py`, `linux/tests/oracle/test_split_oracle.py`.
Depends on: T1. About 400 lines.
Acceptance:
```
cd linux && python3 -m pytest tests/unit/test_wavutil.py tests/oracle/test_split_oracle.py -q   # expect: all passed
python3 -c "
from localwhisper.wavutil import split_at_silence
rms={50:100}
chunks=['c%d'%i for i in range(1,121)]
g=split_at_silence(chunks,55,8,rms=lambda c: rms.get(int(c[1:]),1000))
print([len(x) for x in g])"
# expect: [50, 55, 15]
```
Unit tests: every Appendix C splitAtSilence row; `chunk_files` on names `chunk_999.wav`, `chunk_1000.wav`, `chunk_000.wav.part` (the `.part` file is ignored); `wav_rms` of silence is 0 and of a full-scale square wave is about 32767; a one-byte or missing file returns infinity; `concat_wavs` output length equals the sum and plays through `wave`. The oracle test compares group boundaries and log lines with the Lua function for 500 random RMS vectors and N from 1 to 250.

### T4a. Network utility and the whisper.cpp provider (H, W)

Goal: `netutil.py` (SPEC 6.1 retry rule, ARCHITECTURE 7) and `WhisperCppProvider` of SPEC 6.2 with `join_api_text`, `normalize_api_lang`, the error-message mapping, the health probe (GET `<origin>/health`, 2 s) and the provider override syntax `whispercpp:<url>` used by the harness.
Files: `linux/localwhisper/{netutil,providers}.py`, `linux/tests/unit/{test_netutil,test_provider_whispercpp}.py` (stdlib `http.server` mock on loopback), `linux/tests/e2e/test_provider_live.py` (marker `server`).
Depends on: T1, T2. About 600 lines.
Acceptance:
```
cd linux && python3 -m pytest tests/unit/test_netutil.py tests/unit/test_provider_whispercpp.py -q    # expect: all passed
cd linux && python3 -m pytest tests/e2e/test_provider_live.py -m server -q
# expect: passed; it posts tests/audio/en_hello.wav to http://127.0.0.1:8003/inference with language=en and temperature=0
# and asserts the text equals "Hello world, this is a test of the local dictation system.", and that no request is ever made to port 8002
```
Mock-server cases: the request carries `response_format=verbose_json`, `language` always present (including `auto`), `temperature=0`, `prompt` only when non-empty and as a literal form string; segment join without separator; a missing `text` gives `unexpected server response`; HTTP 429 with `Retry-After: 1` is retried then succeeds; HTTP 500 twice then 200 succeeds (2 retries); three 500s raise `ProviderError`; a stalled response raises `request timed out`; a closed port gives `connection refused`; every retry and failure is logged with the label.

### T4b. Azure and OpenAI-style providers (H)

Goal: `AzureProvider` (SPEC 6.3: validation regexes, endpoint path and api-version, `api-key` header, `language` omitted for `auto`, key never in argv, logs or archive), `OpenAIProvider` (SPEC 6.5: configurable URL, bearer key from `api_key_file`, `verbose_json` with fallback to `json`, `language` omitted for `auto`), `read_azure_config` and `load_api_config` provider-list parsing.
Files: `linux/localwhisper/providers.py` (extended), `linux/localwhisper/config.py` (extended), `linux/tests/unit/test_provider_cloud.py`.
Depends on: T4a. About 450 lines.
Acceptance:
```
cd linux && python3 -m pytest tests/unit/test_provider_cloud.py -q       # expect: all passed
```
Cases: Azure sends header `api-key`, URL `<endpoint>/openai/deployments/<deployment>/audio/transcriptions?api-version=2025-04-01-preview`, fields `file`, `response_format=json`, `model=<deployment>`; an invalid `azure.json` (host outside `*.openai.azure.com` and `*.cognitiveservices.azure.com`, a deployment with a space, a key with a space) is rejected with the log line of SPEC 6.3 and Azure is treated as not configured; the key string does not occur in any log line or captured exception text; OpenAI provider sends `Authorization: Bearer`, retries once with `json` when the server answers 400 to `verbose_json`; `api.json` with an unknown `kind` or invalid JSON logs and falls back to the defaults of SPEC 6.5.

### T5. Local provider and per-job backend chain (H, W)

Goal: `LocalCliProvider` (whisper-cli arguments, timestamp stripping, auto-language parse, launch failure notification), `LocalServerProvider` (section 6.5 fallback when no `whisper-cli`), and `Backend` implementing SPEC 6.1: probe at key-down with a 2 s timeout, waiters, fall-down rules (`lan` to `azure` to `local`, only if the current backend is still the failed one), `FALLBACK_MODEL` handling, progress-neutral retry of the same segment.
Files: `linux/localwhisper/providers.py` (extended), `linux/tests/unit/test_backend_chain.py`, `linux/tests/unit/test_local_provider.py` (fake `whisper-cli` shell script printing timestamped text), `linux/tests/e2e/test_chain_live.py` (marker `server`).
Depends on: T4a, T4b. About 600 lines.
Acceptance:
```
cd linux && python3 -m pytest tests/unit/test_backend_chain.py tests/unit/test_local_provider.py -q    # expect: all passed
cd linux && python3 -m pytest tests/e2e/test_chain_live.py -m server -q
# expect: passed. It configures api.json with the first provider on a closed loopback port and local.server_url=http://127.0.0.1:8003/inference,
# runs a segment, and asserts the chain fell to the local server and still returned the en_hello sentence.
```
Unit cases (names mirror the upstream tests listed in SPEC and `T:`): a segment waits for the probe instead of choosing LAN optimistically; an unhealthy probe selects Azure when configured, else local, and releases waiters; LAN failure retries the same audio through Azure; Azure failure starts local; a late LAN failure cannot move `local` back to `azure`; concurrent failures only move down; later segments stay local without probing again; an abandoned job never starts a new request; whisper-cli stdout with `[00:00:00.000 --> 00:00:03.000]` markers is stripped; `auto` parses `auto-detected language: ru`; launch failure completes the segment empty and raises the notification callback.

### T6. Recorder (H, V)

Goal: `python -m localwhisper.recorder` per SPEC 4.3 and ARCHITECTURE section 6, plus the daemon-side wrapper `RecorderProcess` (spawn in its own process group, parse `READY` and the `CAPTURED` tail across split reads, terminate the group, health line). Sources: `file:WAV` with `--speed`, `pw` (`pw-record ... -a -`), `ffmpeg` (`-f pulse`).
Files: `linux/localwhisper/recorder.py`, `linux/tests/unit/test_recorder_file.py`, `linux/tests/e2e/test_recorder_pipewire.py` (marker `pipewire`), `linux/tests/e2e/pipewire_fixture.py` (virtual mic setup, manual-link playback and teardown of ARCHITECTURE 8.3, with the before/after default checks).
Depends on: T1, T3 (`write_wav`). About 650 lines.
Acceptance:
```
cd linux && D=$(mktemp -d) && python3 -m localwhisper.recorder $D --source file:tests/audio/en_hello.wav --speed 40 ; ls $D
# expect stdout: READY, then chunk 0 16000 / chunk 1 16000 / chunk 2 16000 / chunk 3 7914, then CAPTURED 3.495 ; exit code 0 ; files: chunk_000.wav chunk_001.wav chunk_002.wav chunk_003.wav (no .part files)
python3 -c "import wave,glob; print([wave.open(f).getnframes() for f in sorted(glob.glob('$D/chunk_*.wav'))])"
# expect: [16000, 16000, 16000, 7914]
cd linux && python3 -m pytest tests/unit/test_recorder_file.py -q                 # expect: all passed
cd linux && python3 -m pytest tests/e2e/test_recorder_pipewire.py -m pipewire -q  # expect: passed (virtual mic, nothing audible)
```
Unit cases: SIGINT mid-stream flushes the partial chunk and prints `CAPTURED` with the sample count over 16000; SIGTERM does the same; a child that exits early gives exit code 1; the `CAPTURED` token split across two reads is still parsed; with the token missing the daemon falls back to measuring chunks on disk (`(size-44)/32000`). Virtual-mic case: play `en_hello.wav` into `lw_test`, record with `--source pw --device lw_test`, concatenate the chunks, assert total samples within 1 percent of the source plus start-up latency, every middle chunk exactly 16000 samples, `READY` within 1.5 s of launch, no `pw-record` left running, `wpctl` defaults unchanged, and that no stream was linked to the default sink during playback.

### T7. Pipeline manager (H)

Goal: SPEC section 5 in full: `Job`, per-key-press snapshot of model, language, prompt and Azure config, streaming dispatch every poll with the exact thresholds, tail dispatch, `finalize`, pending queue, `pipe_insert_is_safe`, `flush_pending`, `reset` (abandon), progress counters (`submitted_secs`, `transcribed_secs`), archive directory naming and leftover recovery, log tags of SPEC 5.
Files: `linux/localwhisper/pipeline.py`, `linux/tests/unit/test_pipeline.py` (fake provider with controllable latency and failures, chunk files written by a helper).
Depends on: T1 to T5. About 800 lines.
Acceptance:
```
cd linux && python3 -m pytest tests/unit/test_pipeline.py -q      # expect: all passed
```
Required cases (each maps to an upstream behaviour in `T:`): nothing is dispatched until more than 55 completed chunks exist and the first group has at least 15; a segment is dispatched during recording, at most one per poll; streamed plus tail segments cover every chunk exactly once and in order; no segment is dispatched empty; results joined in segment order when segments finish out of order; a second `start_job` while the first is transcribing detaches it and it still delivers its own text; a detached job's segments never move the current progress counters; a finished detached job while a recording is active is queued and is prepended in spoken order to the next insertion; the queue is emptied after use; reset marks every job abandoned, late segments are dropped, a queued transcript is returned for the clipboard; retries never double-count `submitted_secs`; `not enough chunks` (fewer than 2 unclaimed chunks and no segment) skips and flushes the pending queue; the archive directory name collides then gets `_1`; a leftover chunk directory at start is moved into the archive as `..._recovered_chunks`.

### T8a. Controller core: warm-up, stop, finalization, lock, emergency stop, sleep recovery (H)

Goal: `Controller` implementing SPEC sections 4.4 to 4.8 against the pipeline of T7: `press()` and `release()` entry points, `start_recording` (re-press flush, `start_job`, warm-up with up to 10 attempts of 1.0 s, READY handling, capture of the active app, recorder launch through `RecorderProcess`), `stop_recording` (target pin, SIGINT, the 0.3 s timer and the 5 s watchdog), lock and unlock, `emergency_stop` (SPEC 4.7 order), wall-clock-gap wake recovery, the capture health line, and the `Timings` dataclass. UI is an injected `Ui` object receiving plain events (`phase`, `text`) at this stage; the overlay numbers come in T8b.
Files: `linux/localwhisper/controller.py`, `linux/tests/unit/test_controller.py` (fake recorder, fake provider, fake focus provider, tiny `Timings`).
Depends on: T1 to T7. About 700 lines.
Acceptance:
```
cd linux && python3 -m pytest tests/unit/test_controller.py -q            # expect: all passed
```
Cases: key released during warm-up cancels it, terminates the recorder and flushes a pending queued dictation; ten silent warm-ups show `Микрофон недоступен`, play the Basso hook and hide after 2.5 s; a late READY after the key was released starts nothing; re-press inside the 0.3 s window flushes the pending finalization for the old job and still starts the new recording; the 5 s watchdog finalizes when the 0.3 s timer never fires; `press` while recording or warming is a no-op; a retry attempt uses the directory `g<gen>_attempt<N>`; a recorder from the previous dictation still running at warm-up is terminated first and its late output is ignored; emergency stop clears both timers, abandons every job, returns a queued transcript for the clipboard sink, terminates the recorder and never inserts afterwards; lock ignores the release until unlock; unlock while the trigger is up stops on mouse-up with the mouse-down target; X during warm-up cancels; a wall-clock gap of more than 3 s with `finalizationPending` finalizes, and with `isRecording` forces a stop.

### T8b. Overlay and state models, insertion flow, WAV-feed harness (H, W) — milestone M1

Goal: the overlay model of SPEC 10 (text states, timer `m:ss`, bars with the 60 s scale that grows by 60 s at elapsed >= scale - 5 and freezes at stop, pin visibility, pinned and unpinned colours as data, 1 Hz and on-change emission), `finishInsertion` and `insertTranscribedText` of SPEC 8.1 (misdirected target forces `copy`, double chime, 0.5 s or 2.0 s linger, `originalText` captured before hooks, recent dictation entry, Enter after 0.15 s) against an injected `Inserter` (an in-memory sink here), `cli.py` with `feed` and `last-insert`. `feed` simulates press, runs the `file:` recorder at `--speed`, then release, and prints one JSON line. Provider override `--provider whispercpp:<url>`; the health URL is derived as `<origin>/health`.
Files: `linux/localwhisper/{overlay_model,cli}.py`, `linux/localwhisper/controller.py` (extended), `linux/tests/unit/test_overlay_model.py`, `linux/tests/e2e/test_feed.py` (marker `server`).
Depends on: T8a. About 700 lines.
Acceptance:
```
cd linux && python3 -m pytest tests/unit/test_overlay_model.py -q         # expect: all passed
cd linux && export LW_HOME=$(mktemp -d) LW_STATE_DIR=$(mktemp -d) LW_RUNTIME_DIR=$(mktemp -d)
P=whispercpp:http://127.0.0.1:8003/inference
python3 -m localwhisper.cli feed tests/audio/en_hello.wav --lang en --provider $P --speed 50
# expect one JSON line, exit 0:
#   {"text": "Hello world, this is a test of the local dictation system.", "inserted": true, "segments": 1, ...}
python3 -m localwhisper.cli feed tests/audio/ru_hello.wav --lang ru --provider $P --speed 50   # text contains "проверка системы локальной диктовки"
python3 -m localwhisper.cli feed tests/audio/uk_hello.wav --lang uk --provider $P --speed 50   # text contains "перевірка системи локальної диктовки"
python3 -m localwhisper.cli feed tests/audio/silence_5s.wav --lang en --provider $P --speed 50 # {"text": "", "inserted": false, ...}
python3 -m localwhisper.cli feed tests/audio/en_filler.wav --lang en --provider $P --speed 50  # text == ", so I think, , we should ship it on Friday."
python3 -m localwhisper.cli feed tests/audio/en_long_70s.wav --lang en --provider $P --speed 50 # segments >= 2, word error rate vs the .txt sidecar <= 0.05
python3 -m localwhisper.cli feed tests/audio/en_voice_note.wav --lang en --provider $P --speed 50   # 2 chunks, accepted, "inserted": true
grep -c "recording: captured" $LW_STATE_DIR/whisper-dictate.log           # expect: 7 (one health line per feed)
ls $LW_HOME/voice-archive | wc -l                                          # expect: 7 directories, never deleted
python3 -m localwhisper.cli feed tests/audio/en_hello.wav --lang en --provider whispercpp:http://127.0.0.1:9/inference --speed 50
# expect: the first provider is refused, the chain falls to the local server of the default api.json (http://127.0.0.1:8003/inference), the JSON text is still
# "Hello world, this is a test of the local dictation system.", and the log has: "pipeline: gen N seg 1 lan failed: connection refused - using local"
```
Overlay-model cases: text per phase (`...`, `... N/10`, empty while recording, `Transcribing...`, `Transcribing... (N left)`, final text with ` [EN]`, `CLIPBOARD: ` prefix); bars at elapsed 10 s are rec 10/60, then the scale becomes 120 at 55 s and 180 at 115 s; after stop the scale and rec fraction are frozen; `bar_txn` advances once per segment submission and not again on a provider retry; a detached job never changes the bars; `finishInsertion` with a changed focus signature forces `copy` mode, logs the two signatures and plays two chimes; empty text after hooks inserts nothing, adds no recent entry and plays no chime.

### T9. Hotkey (H, partly M)

Goal: `TriggerSpec.parse` (names, `+` combos, default `rightctrl`), `HoldTracker` (pure: set of held keys per device, union, all-keys-held rule, release detection, chord guard of SPEC 4.2, ignore list for synthetic devices), `EvdevReader` (device discovery by keyboard capabilities, `ydotoold`-like names skipped, 5 s rescan for hot-plug, 0.1 s `active_keys()` poll while warming or recording, device-vanished-means-released, `loop.add_reader`), wired to `Controller.press()` and `release()`. Read-only commands `python -m localwhisper.hotkey --list` and `--state`.
Files: `linux/localwhisper/hotkey.py`, `linux/tests/unit/test_hotkey.py` (scripted fake devices).
Depends on: T1, T8a. About 550 lines.
Acceptance:
```
cd linux && python3 -m pytest tests/unit/test_hotkey.py -q       # expect: all passed
cd linux && python3 -m localwhisper.hotkey --list
# expect: one line per keyboard (event2 AT Raw, event5 M720, event6 K400 Plus, ...) with columns path, name, has_rightctrl=True; never prints key events
cd linux && python3 -m localwhisper.hotkey --state                # expect: held=[] when no key is pressed (read-only EVIOCGKEY)
```
Unit cases: `rightctrl` alone triggers; `leftctrl+leftalt` triggers only when both are down and not on either alone; the right-hand twin of a left-hand trigger does not fire; unrelated keys held at the same time do not block; the chord guard cancels when a non-modifier key goes down within 350 ms and ignores the hold until fully released; a second keyboard holding the key keeps the union held; the union releases only when every device released; device removal while held counts as released; `--list` excludes devices named `ydotoold virtual device`; no `EVIOCGRAB` anywhere (grep test). M: the first real hold test is the morning check.

### T10. Insertion backends, focus signature, sounds, notifications (H, partly M)

Goal: `insert.py` (backends `shell`, `ydotool`, `clipboard`, paste rules of SPEC 8.2 with evdev key codes, terminal detection, per-app `paste_rules` file, enter key after 0.15 s, 2 s timeout and 30 s unhealthy flag, the clipboard writer choice `wl-copy` then `xclip`), `focus.py` (signature from the UI client when connected, else AT-SPI, else none; `focus_check` modes), `sounds.py` (`pw-play` of the freedesktop files, non-blocking, never raises), `notify.py` (`notify-send`). Commands are built by pure functions and executed through an injectable runner, so tests assert argv and never execute `ydotool`.
Files: `linux/localwhisper/{insert,focus,sounds,notify}.py`, `linux/tests/unit/test_insert.py`, `linux/tests/unit/test_focus.py`.
Depends on: T1, T8b. About 700 lines.
Acceptance:
```
cd linux && python3 -m pytest tests/unit/test_insert.py tests/unit/test_focus.py -q    # expect: all passed
python3 -c "
from localwhisper import insert
print(insert.chord_for(app='gnome-terminal-server'), insert.chord_for(app='google-chrome'), insert.chord_for(app='x', rule='shift+insert'))"
# expect: [29, 42, 47] [29, 47] [42, 110]
python3 -c "from localwhisper.focus import AtspiFocus; s=AtspiFocus().get(); print(type(s).__name__, bool(s))"
# expect: Signature True   (read-only; run from the live session user shell, prints no window title)
```
Unit cases: argv for `wl-copy --type text/plain;charset=utf-8`, `xclip -selection clipboard`, `ydotool key 29:1 47:1 47:0 29:0`; the `shell` backend sends `clipboard.set` then `keys.send` through a fake UI client; backend order and the unhealthy-flag fallback (shell times out, ydotool used, shell retried after 30 s); `type` mode without the extension uses `ydotool type` for ASCII and clipboard paste for non-ASCII; focus signature with `focus_check` = `title`, `window`, `off`; terminal and no-capitalise app lists of SPEC 7.3; sounds never raise when the file or `pw-play` is missing.

### T11. Daemon, UI socket server, `lwctl`, systemd unit (H, W, M) — milestone M2

Goal: `__main__` daemon wiring (hotkey, controller, pipeline, providers, inserter, focus, sounds, notifications, recent, menu stub), `uiserver.py` with the protocol of ARCHITECTURE 5 (handshake, snapshots, requests with 2 s timeouts, response matching, several clients, capability gating), `cli.py` commands `status`, `get`, `set`, `cycle`, `emergency-stop`, `last-insert`, `feed`, `ping`, startup sequence and notification of SPEC 13.1, shutdown of SPEC 13.2, `--test-hooks`, the unit file.
Files: `linux/localwhisper/{__main__,uiserver}.py` (extended `cli.py`), `linux/systemd/local-whisper.service`, `linux/tests/unit/test_uiserver.py`, `linux/tests/e2e/test_daemon.py`.
Depends on: T1 to T10 (T12 not required). About 800 lines.
Acceptance:
```
cd linux && python3 -m pytest tests/unit/test_uiserver.py -q                   # expect: all passed
cd linux && python3 -m pytest tests/e2e/test_daemon.py -m server -q            # expect: passed
# test_daemon starts `python -m localwhisper --test-hooks` with temp LW_* dirs and a config pointing to 8003, with the evdev reader disabled (`--no-hotkey`),
# connects a socket client, performs hello, sends feed for en_hello.wav, receives overlay events (text "Transcribing...", then the final sentence with " [EN]"),
# `lwctl last-insert` prints the sentence, then SIGTERM stops the daemon, the socket file disappears, and no recorder process remains.
cd linux && python3 -m localwhisper.cli status       # with the daemon running: prints state JSON; without it: exit code 2 and "daemon not running"
```
M (morning): `systemctl --user daemon-reload && systemctl --user start local-whisper`, hold the trigger, speak, release: text appears in a GTK app and in GNOME Terminal through the ydotool and clipboard path; this is the first real end-to-end check and needs no extension.

### T12. Action hooks and voice commands (H, W)

Goal: SPEC section 9: `actions.py` with the loader (mtime reload, error logs), `Ctx`, the list runner (`function | {run, when | pattern}`), `handled` short-circuit, worker-thread execution with a 30 s `run_shell` timeout, `launch_app` through Gio desktop-file lookup, `keystroke` through the insertion backend, `append_to_file`, and the ported example file `linux/localwhisper/data/actions.example.py` (SPEC 9.2). "Reload Actions" entry point. Wire into the controller's finish step.
Files: `linux/localwhisper/actions.py`, `linux/localwhisper/data/actions.example.py`, `linux/tests/unit/test_actions.py`, `linux/tests/e2e/test_voice_commands.py` (marker `server`).
Depends on: T8b, T10 (for `keystroke`). About 600 lines.
Acceptance:
```
cd linux && python3 -m pytest tests/unit/test_actions.py -q                       # expect: all passed
cd linux && python3 -m pytest tests/e2e/test_voice_commands.py -m server -q       # expect: passed
# The e2e test copies actions.example.py to a temp LW_HOME/actions.py, feeds en_voice_note.wav (server text "Voice command note by coffee.")
# and asserts: nothing inserted, "inserted": false, a line "- by coffee" appended to a temp notes file (HOME redirected),
# then feeds en_voice_cancel.wav and asserts nothing was inserted and the notification "Dictation discarded" was raised.
```
Unit cases: `before_insert` runs before `actions`; `handled` stops the list; a `when` that raises logs `actions: <name>.when failed` and skips; a hook that raises logs `actions: <label> failed: ...` and the dictation continues; a syntax error in the file logs `actions: could not load config` and disables hooks, fixing the file and touching it reloads on the next dictation; `ctx.set_text` normalises; `append_to_file` expands `~/` and creates parents; `run_shell` times out; a hook that sleeps 5 s does not block the event loop; `after_insert` sees `inserted` true or false; `ctx.original_text` is unchanged by `set_text`.

### T13. Menu model and recent dictations (H)

Goal: `menu.py` building the SPEC 11.2 menu as the JSON of ARCHITECTURE 5 (ids, checks, submenus, `API (auto-fallback)` label, mic submenu from `list_mics()` through `pw-dump` JSON parsing, `Recent Dictations` entries with icon, 40 or 37 plus `...` preview, age strings, wake items disabled with `not installed`), `menu.click` handling for every id (writes the settings files, `recent:<n>` pastes and notifies `Pasted`, `actions:reload`, `emergency`), `recent.py` persistence. Controller pushes `menu` on every setting change and on `menu.open`.
Files: `linux/localwhisper/{menu,recent}.py`, `linux/tests/unit/test_menu.py`.
Depends on: T1, T8b, T10, T11, T12. About 500 lines.
Acceptance:
```
cd linux && python3 -m pytest tests/unit/test_menu.py -q                    # expect: all passed
cd linux && LW_HOME=$(mktemp -d) python3 -c "
from localwhisper import menu
m = menu.build_menu(recording=False)
print([i['title'] for i in m['items'] if i['type']!='separator'][:8])"
# expect: ['Idle', 'Language: EN', 'Model: medium', 'Output: PASTE', 'Enter after insert: OFF', 'Mic: System Default', 'Voice trigger: not installed', 'Wake word: hey mycroft']
```
Unit cases: the recent-dictations title format with two spaces before the age (`just now`, `5m ago`, `3h ago`), `⏎` for inserted and `⚡` otherwise; a 41-character text is cut to 37 characters plus `...`; clicking `lang:ru` writes `ru`; clicking `model:API` writes `API`; `mic:` writes an empty file; `pw-dump` parser excludes monitors and keeps `node.name`/`node.description` of `Audio/Source` nodes (fixture JSON captured from this machine's `pw-dump` shape); `recent.json` is capped at 10 and survives a corrupt file.

### T14. Nested-session test harness (N)

Goal: the reusable L4 infrastructure of ARCHITECTURE 9.3 as test code: `tests/nested/start.sh`, `inner.sh`, `pbus.sh`, a harness extension `harness@test` (sets `global.context.unsafe_mode = true`), the Gtk4 test window (`testwin.js`, logs key events and entry text), the RemoteDesktop key injector (`rdinject.py`, refuses non-private buses), a pytest fixture `nested_shell` (start, wait for the Wayland socket and the private bus, stop, assert the live `gnome-shell` PID is unchanged and no nested process remains), a `screenshot()` helper and a PNG pixel sampler using PIL.
Files: `linux/tests/nested/*`, `linux/tests/nested/test_harness.py`.
Depends on: nothing from the app (can run in parallel with T6 to T13). About 450 lines.
Acceptance:
```
cd linux && python3 -m pytest tests/nested/test_harness.py -m nested -q    # expect: passed in under 60 s
# asserts: nested shell starts; a screenshot is a 1280x800 PNG whose top-left pixels are the shell panel colour (not all one colour);
# the Gtk test window receives Control_R keyval 0xffe4 / hardware code 105 after rdinject.py presses evdev key 97;
# the live gnome-shell PID recorded before the test equals the PID after; no gnome-shell or dbus-daemon child of the test remains;
# no command in the test touched the live session bus (the helper refuses any address not under /tmp/dbus-).
```

### T15. GNOME Shell extension: socket client, overlay, panel menu (N)

Goal: `extension/local-whisper@local` (ESM, `metadata.json` with `shell-version ["50"]`): socket client (`Gio.SocketClient`, line reader, 2 s reconnect loop, hello with `proto 1`, caps), overlay actor built with `addTopChrome(..., {trackFullscreen:false, affectsStruts:false})` exactly per SPEC 10.1 and 10.2 (420 x 28 at the top centre of the primary monitor, 20 px under the panel, colours, the three bars, pulse animation driven locally, timer text, `✕`, pin images), click handling sending `overlay.click` with `down` and `up` phases and focus info; panel button with the two waveform icons (SPEC 11.1) and a menu rendered from the `menu` model (check marks, submenus, disabled items, separators), `menu.open` on open, `menu.click`. A test-only mode enabled by env `LW_TEST=1` that exposes a D-Bus method for synthetic clicks through the extension's own virtual pointer.
Files: `linux/extension/local-whisper@local/{metadata.json,extension.js,icons/*.svg,pin-on.png,pin-off.png}`, `linux/tests/nested/fake_daemon.py` (a Python socket server speaking the protocol), `linux/tests/nested/test_extension_ui.py`.
Depends on: T11 (protocol), T13 (menu model), T14. About 750 lines (JS).
Acceptance:
```
cd linux && python3 -m pytest tests/nested/test_extension_ui.py -m nested -q    # expect: passed in under 120 s
# using fake_daemon.py and the nested shell, the test asserts:
#  1. the extension connects: fake_daemon receives hello with proto 1 and caps containing overlay and menu;
#  2. after an overlay event {visible:true,text:"Transcribing...",timer:"0:07",dot:true,bars:{rec:0.5,sub:0.25,done:0.1}} a screenshot shows
#     a strip 420x28 centred horizontally with its top 20 px below the panel; sampled pixels in the orange region (about 1.0,0.35,0.15 blended)
#     over the left half, gray-blue and gray inside it, and the light track on the right;
#  3. over a fullscreen test window the strip stays visible while the panel hides (screenshot);
#  4. a synthetic click on the close button produces overlay.click target close phase down at the daemon; a click on the pin produces target lock;
#     after the click the focused window of the nested session is still the test window (focus is not stolen);
#  5. the panel button shows the idle icon, then the red icon when state.recording is true; opening the menu issues menu.open; the rendered items match the model
#     (check marks on the current language, submenu for Model, separators, disabled header); activating an item sends menu.click with its id;
#  6. killing and restarting fake_daemon makes the extension reconnect within 5 s and re-send hello.
```
If the socket client turns out not to work inside the Shell (ARCHITECTURE 11 item 1), stop and report; the fallback is a D-Bus transport.

### T16. Extension injection: clipboard, keys, typing, focus (N)

Goal: handle daemon requests `clipboard.set` (CLIPBOARD and PRIMARY, Cyrillic safe), `keys.send` (evdev codes through `Clutter.VirtualInputDevice`; verify `notify_key`, fall back to `notify_keyval` mapping if it does not deliver), `text.type` (key symbols, Cyrillic via `Clutter.unicode_to_keysym`, report the count typed), `focus.get` (fields of ARCHITECTURE 5), and `notify`. Wire the daemon's `shell` insertion backend to them end to end.
Files: `linux/extension/local-whisper@local/extension.js` (extended), `linux/tests/nested/test_extension_inject.py`.
Depends on: T10, T15. About 450 lines.
Acceptance:
```
cd linux && python3 -m pytest tests/nested/test_extension_inject.py -m nested -q    # expect: passed
# with the Gtk4 test window focused in the nested session:
#  clipboard.set "Привіт, світе" then keys.send [29,47] -> the window logs the entry text "Привіт, світе";
#  keys.send [29,42,47] arrives with Ctrl+Shift state and keyval V (0x56); keys.send [42,110] pastes (Shift+Insert);
#  focus.get returns wm_class and pid of the test window and a stable window_id; moving focus to a second window changes window_id;
#  text.type "abc" delivers three key events (Cyrillic typing is recorded as pass or documented as dropped, never a crash);
#  with the daemon's real Inserter (shell backend) and the real pipeline fed en_hello.wav through `lwctl feed` against the nested session, the test window's entry
#  contains "Hello world, this is a test of the local dictation system." and the clipboard holds the same text.
```
If `notify_key` does not deliver, document the mapping used and the result in the test output; do not leave a silently failing path.

### T17. GTK3 fallback UI (X, N, M)

Goal: `ui_gtk3/` Python client of the same protocol: tray icon with AyatanaAppIndicator3 (idle and red waveform icons, menu from the model, rebuilt on every `menu` event and on open), overlay window forced to the X11 backend (`GDK_BACKEND=x11`, undecorated, keep above, sticky, skip taskbar, `accept_focus=False`, input hint false, 420 x 28, centred 20 px under the top, same colours and elements, local pulse and timer), notifications; auto-started by the daemon only when no `shell` client is connected after 10 s. Rendering test under Xvfb with an `xwd` screenshot; tray registration test against a mock StatusNotifierWatcher or inside the nested session with `ubuntu-appindicators` enabled.
Files: `linux/ui_gtk3/{__main__,tray,overlay}.py`, `linux/tests/unit/test_gtk3_model.py`, `linux/tests/e2e/test_gtk3_xvfb.py` (marker `xvfb`).
Depends on: T11, T13. About 700 lines.
Acceptance:
```
cd linux && python3 -m pytest tests/unit/test_gtk3_model.py -q                 # expect: all passed
cd linux && python3 -m pytest tests/e2e/test_gtk3_xvfb.py -m xvfb -q           # expect: passed
# xvfb-run starts the client against fake_daemon.py, an xwd screenshot of the root window is sampled with PIL: the strip is 420x28 and its colours match the overlay events.
```
M: after the app is installed, with the extension not yet loaded, the tray icon appears in the top bar through `ubuntu-appindicators`, the menu opens and shows the same items, the overlay appears while recording. It stays below fullscreen windows (documented limitation).

### T18. Install, uninstall, autostart, README and morning checklist (H, M)

Goal: `linux/install.sh` and `uninstall.sh` per ARCHITECTURE section 10 (idempotent, `--no-start`, writes default `api.json` and a seeded `prompt` only if absent, symlinks the extension, installs the unit, prints the human steps, never stops VocaLinux or the shell), `linux/README.md` (what it is, requirements, install, trigger configuration, settings files, providers and the 8002 privacy note, troubleshooting by log line), `linux/docs/MORNING_CHECKLIST.md` (the human checks of ARCHITECTURE 9.6 as copyable commands and expected results).
Files: `linux/install.sh`, `linux/uninstall.sh`, `linux/README.md`, `linux/docs/MORNING_CHECKLIST.md`, `linux/tests/unit/test_install.py` and `linux/tests/stubs/systemctl` (the test runs the scripts with `HOME` redirected to a temp directory and `systemctl` replaced by the stub on `PATH`).
Depends on: T11, T15 (paths), T17. About 400 lines plus docs.
Acceptance:
```
cd linux && python3 -m pytest tests/unit/test_install.py -q                     # expect: all passed
H=$(mktemp -d); HOME=$H PATH=$PWD/tests/stubs:$PATH ./install.sh --no-start; echo $?        # expect: 0
ls -l $H/.local/share/gnome-shell/extensions/ $H/.config/systemd/user/          # expect: symlink local-whisper@local, local-whisper.service
HOME=$H PATH=$PWD/tests/stubs:$PATH ./install.sh --no-start; echo $?                         # expect: 0 and unchanged files (idempotent)
HOME=$H PATH=$PWD/tests/stubs:$PATH ./uninstall.sh; test -d $H/.local-whisper && echo kept   # expect: kept
```

### T19 (optional, only if the owner asks). Voice trigger

SPEC section 12. Port `tools/lw-wake.py` (openWakeWord, onnx backend) with its own venv under `~/.local-whisper/wake-venv`, stream mode of the recorder, silence watch, menu items enabled, gating on screen and power if available. H plus M. About 500 lines.

### T20 (optional). Auto-stop on silence

SPEC Appendix A.2: setting `auto_stop_silence` (default off), 3 s and -40 dB from the `L` tree, implemented on the completed-chunk RMS rather than `ffmpeg volumedetect`. New behaviour on the Mac side too, so it needs the owner's request. H.

### T21 (optional). LLM refine

SPEC Appendix A.1 against an OpenAI-style chat endpoint (127.0.0.1:8011) instead of Ollama. Needs the owner's request because the owner switched correction off on 2026-11-28. H and W.

### T22 (optional). Meeting mode

SPEC Appendix A.3 with a sink-monitor capture and a GTK notepad. Needs the owner's request. H, V, X.

## 3. Milestones and ordering

| Milestone | After | What works | Tester kinds used |
|---|---|---|---|
| M1 | T8b | `lwctl feed file.wav` reproduces the Mac pipeline end to end against the local server | H, O, W |
| M2 | T11 | real hotkey, real recording, text inserted at the cursor through ydotool or the clipboard, voice archive, logs | H, W, M |
| M3 | T16 | hooks, menu, extension overlay, menu, paste, focus checks | H, W, N |
| M4 | T18 | installable and documented; fallback tray UI | H, X, M |

Parallelism: T14 can run any time; T9, T10 and T12 are independent of each other once T8b is done; T15 and T17 are independent of each other once T11 and T13 are done.

## 4. Open decisions for the orchestrator or the owner

1. Default trigger key: `rightctrl` is proposed; the owner's VocaLinux was configured for push-to-talk on left Alt.
2. Whether to build optional tasks T19 to T22 at all (upstream removed or never enabled them).
3. Default API URL: port 8002 (archive proxy, normalises quiet audio, may forward to cloud back ends) or 8003 (bare local server). ARCHITECTURE 11 item 9.
4. Whether the unit may be enabled on the live session before the owner is present (it reads `/dev/input` and can paste text into whatever is focused).
