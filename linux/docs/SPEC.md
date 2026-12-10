# local-whisper for Linux: behavioural specification of the macOS app

Status: analyst output, 2026-12-10. This document is the contract the Linux port is built against. It describes what the macOS app does, with constants, algorithms and line citations, and marks every feature PORT-AS-IS, ADAPT (with the Linux equivalent) or DROP (with the reason).

## 0. What "the Mac app" means (read this first)

The checked-out branch `linux-port` (HEAD d8825e2, 2026-08-03) is stale. `origin/main` is 59 commits ahead (HEAD `6321b2c`, 2026-10-15) and is the version the owner runs and is happy with. The two differ materially:

| Feature | linux-port tree (`L:`) | origin/main (`M:`) |
|---|---|---|
| Trigger | right Command (rightCmd) | fn + left Control (combo; all bits must be held) |
| Mic capture | `ffmpeg -f avfoundation` | native `lw-record` (ffmpeg dropped about 10 percent of samples) |
| Streaming pipeline (segments transcribed while recording) | absent | present, with silence-aware splitting |
| One independent job per key press, detach, pending queue | absent | present |
| Insert only where aimed (focus signature re-check) | absent | present |
| Overlay | 420x56, text/dot/timer/thin bar/X | 420x28 strip, window is the progress bar, X, pin (hands-free lock) |
| Provider chain | single OpenAI-style API | LAN whisper.cpp /inference, then Azure, then local whisper-cli |
| Menu | flat cycling items, "Settings..." overlay | submenus with checkmarks, Mic submenu, wake word items |
| Meeting mode, LLM refine (Ollama), undo, preferred languages | present | removed on 2026-08-16 (commit 3e41166, ac4c275); `tests/test_init.lua` guards against them returning |
| Auto-stop on silence | defined but never started (`checkSilence` is not referenced anywhere, `L:1563`; README claims it) | absent; only a wake-word-started dictation has a silence watch |
| Voice trigger (wake word "hey mycroft") | absent | optional, off by default |
| Permanent audio archive `~/.local-whisper/voice-archive/` | absent | present, never deleted |

Decision recorded for the port: the target is `origin/main` at `6321b2c`. Features that exist only in the `linux-port` tree are documented in Appendix A, marked DROP by default, and are scheduled as optional tasks at the end of PLAN.md. Evidence that the owner does not want them: upstream deleted them deliberately, and `~/Documents/code/srv/whisper/whisper-archive.env` on this machine carries the owner's note dated 2026-11-28 that no post-processing exists anywhere and LLM correction is switched off (`CORRECTION_ENABLED=0`).

Citation keys used below:

- `M:123` is line 123 of `hammerspoon/init.lua` at `6321b2c`. Read it with `git show 6321b2c:hammerspoon/init.lua | sed -n 120,130p`.
- `L:123` is line 123 of `hammerspoon/init.lua` in the working tree (HEAD d8825e2).
- `T:` refers to `tests/test_init.lua` at `6321b2c` (`git show 6321b2c:tests/test_init.lua`), which names the behaviours the owner considers load-bearing.
- `README@M`, `AGENTS@M` are the upstream documents at `6321b2c`.

Nothing in the Linux port may import or execute any Lua. The Lua is read-only reference, and also a test oracle (see ARCHITECTURE.md section 9).

## 1. Feature matrix

| # | Feature | Mac source | Status | Linux equivalent or reason |
|---|---|---|---|---|
| 1 | Hold trigger to record, release to transcribe | M:134-173, M:2754-2802 | ADAPT | evdev reader in the daemon; default key Right Ctrl; combo support; chord guard (section 4.2) |
| 2 | Warmup (recorder is the probe; 10 attempts of 1 s) | M:2214-2379 | PORT-AS-IS | recorder subprocess prints READY when audio flows |
| 3 | Lossless 1 s chunk capture to disk, atomic rename | `tools/lw-record.swift` | ADAPT | `localwhisper.recorder` over `pw-record` or `ffmpeg -f pulse` (section 4.3) |
| 4 | Streaming pipeline, 55 s segments cut at the quietest second | M:1735-2208 | PORT-AS-IS | section 5 |
| 5 | One job per key press, detach, pending queue, emergency reset | M:1754-1878 | PORT-AS-IS | sections 5.3 and 5.7 |
| 6 | Provider chain LAN, Azure, local | M:44-55, M:637-736, M:2068-2115 | PORT-AS-IS plus ADAPT | adds an OpenAI-style provider and a local whisper-server fallback (section 6) |
| 7 | Prompt file as style anchor | M:600-609 | PORT-AS-IS | same file |
| 8 | Post-processing (fillers, capitalise) | M:381-400 | PORT-AS-IS | regexes in section 7.1, golden vectors in Appendix C |
| 9 | Hallucination filter | M:121-128, M:402-412 | PORT-AS-IS | list and rules in section 7.2; optional extra list is an extension |
| 10 | App-aware capitalisation | M:367-377 | ADAPT | Linux app-id lists (section 7.3) |
| 11 | Action hooks and voice commands | M:806-986, `hammerspoon/local_whisper_actions.example.lua` | ADAPT | Python hook file, same ctx API (section 9) |
| 12 | Insert modes paste, type, copy; Enter after insert | M:1328-1348, M:1638-1717 | ADAPT | Shell extension or ydotool (ARCHITECTURE section 4) |
| 13 | Insert only where aimed (focus signature) | M:762-800, M:1652-1665 | ADAPT | focus info from the Shell extension, AT-SPI as fallback |
| 14 | Recent dictations (10, persisted, re-paste from menu) | M:1254-1278, M:1696-1705 | PORT-AS-IS | `recent.json`, same schema |
| 15 | Overlay strip (text, dot, timer, three-colour progress, X, pin) | M:1003-1217, M:1513-1594 | ADAPT | St widgets in the Shell extension; GTK3 fallback |
| 16 | Hands-free lock (pin) | M:1013-1017, M:1158-1178 | PORT-AS-IS | section 10.4 |
| 17 | Menu bar icon and menu | M:1284-1320, M:1350-1507 | ADAPT | panel button in the Shell extension; tray fallback |
| 18 | Emergency stop | M:1606-1631 | PORT-AS-IS | `killall whisper-cli` becomes terminate of owned subprocesses |
| 19 | Finalization timer, 5 s watchdog, re-press flush | M:2381-2463 | PORT-AS-IS | section 4.6 |
| 20 | Sleep recovery | M:2804-2822 | ADAPT | wall-clock gap detector instead of caffeinate watcher |
| 21 | Permanent voice archive | M:187-216, M:1760-1789 | PORT-AS-IS | `~/.local-whisper/voice-archive/` |
| 22 | Capture health line "captured X of Y wall" | M:2291-2337 | PORT-AS-IS | recorder prints CAPTURED, daemon logs the ratio |
| 23 | Mic pin (menu, `mic` file) | M:294-306, M:539-552, M:1408-1426 | ADAPT | PipeWire node names from `pw-dump` |
| 24 | Release Bluetooth input on exit | M:316-343 | DROP | macOS HFP behaviour; no Linux equivalent needed |
| 25 | Sounds Pop, Tink, Glass, Basso, Morse | M:248-256 | ADAPT | freedesktop sound theme files (section 13.3) |
| 26 | Notifications | `hs.notify` | ADAPT | `notify-send` or the Shell extension |
| 27 | Voice trigger (wake word) | M:2466-2748, `tools/lw-wake.py` | ADAPT, optional, off by default | late optional task |
| 28 | Swift recorder build, Dock icon, `hs` IPC, eventtap GC rooting, 200-local ceiling, URL event | M:5-9, M:221-243, M:2785-2802 | DROP | Hammerspoon and macOS specific |
| 29 | Meeting mode (BlackHole, aggregate device, notepad webview) | L:1849-2735 | DROP (removed upstream) | optional late task using a sink monitor |
| 30 | LLM refine via Ollama | L:99-152, L:299-344 | DROP (removed upstream, owner turned correction off) | optional late task via OpenAI-style chat endpoint |
| 31 | Auto-stop on silence | L:1563-1593 | DROP (dead code even in L) | optional late task with the L constants |
| 32 | Partial transcription during recording | L:1193-1260 | DROP (disabled in L, absent in M) | none |
| 33 | `preferred_langs`, Settings overlay, undo | L:226-235, L:1027-1039 | DROP (removed upstream) | none |
| 34 | `transcribe.sh` batch tool | `tools/transcribe.sh` | DROP | out of scope; `curl` to the server does the same |

## 2. Files and persisted settings

All settings live in `~/.local-whisper/` with the same names and formats as the Mac app, so a Mac settings directory can be copied across. Each file is read fresh at the moment it is needed (the Mac does no caching), so a manual edit takes effect on the next use. Writes are plain `open(path,"w")` truncating writes.

| File | Format | Read rule | Default | Written by |
|---|---|---|---|---|
| `lang` | one word | whitespace stripped; accept `en`, `ru`, `uk`, `auto`, else `en` (M:273-277) | `en` | menu (M:1366) |
| `model` | one word | stripped; `API` (the sentinel) returns API mode; otherwise must name an existing `ggml-<name>.bin` in the models dir, else `medium` (M:71-83) | `medium` on Mac; Linux default is chosen by the installer (section 6.5) | menu |
| `output` | `paste`, `type`, `copy` | stripped; unknown becomes `paste` (M:279-284) | `paste` | menu |
| `enter` | `on` or `off` | `on` only if the stripped content equals `on` (M:286-289) | off | menu toggle |
| `mic` | device id, may be empty | stripped; empty or a device that is no longer connected counts as "System Default" (M:294-299) | empty | menu |
| `prompt` | free text | trailing whitespace stripped (M:607-609) | empty (README says first-run seeding with a ru/uk/en sample, the code does not do it; the Linux installer seeds one, section 6.4) | user |
| `wake`, `wake-model` | `on`/`off`; `hey_mycroft`, `hey_jarvis`, `hey_rhasspy` | stripped (M:2535-2545) | off; `hey_mycroft` | menu |
| `recent.json` | JSON array of `{text, time, inserted, app}`, newest first, at most 10 | decode failure is ignored (M:1259-1276) | missing file means empty | after every insertion |
| `azure.json` | `{endpoint, deployment, apiKey}` | validated (section 6.3) | absent means no Azure | user, mode 600 |
| `voice-archive/` | directory tree | never deleted | created at start | every recording |
| `trigger` (Linux only) | trigger spec, e.g. `rightctrl` | stripped; invalid value logs an error and falls back to `rightctrl` | `rightctrl` | user |
| `api.json` (Linux only) | provider list, section 6.5 | invalid file logs and uses defaults | written on first start | user |

Temporary state: Mac uses `$TMPDIR/whisper-dictate/` with the log `whisper-dictate.log`. Linux: `$XDG_RUNTIME_DIR/whisper-dictate/` for sockets and scratch files, and the log at `~/.local/state/local-whisper/whisper-dictate.log` (the runtime dir is volatile and small). Log line format is `[HH:MM:SS] message` (M:179-185), one line per event, opened and appended per line. Keep that format so existing habits and greps (`grep "recording: captured"`) keep working. Log and notification strings quoted in this document are the tags to keep; the source writes some of them with an em dash where this document writes a hyphen, and that punctuation is not contractual.

Mac config files that stay Mac only: `~/.hammerspoon/local_whisper_actions.lua`. The Linux hook file is `~/.local-whisper/actions.py` (section 9).

## 3. Constants

| Name | Value | Where |
|---|---|---|
| FINAL_SEGMENT_SECS | 55 | M:1735 |
| Segment lookback (silence search window) | 8 chunks, default argument of splitAtSilence | M:463 |
| Near-silence early-exit RMS | 300 (int16 units) | M:486 |
| Streaming poll interval | 3 s (`hs.timer.doEvery(3, ...)`) | M:2237 |
| Streaming dispatch thresholds | more than 55 unclaimed completed chunks, and a first group of at least 15 chunks | M:2139-2142 |
| Stop to finalize delay | 0.3 s timer | M:2446 |
| Finalization watchdog | 5 s | M:2453 |
| WARMUP_ATTEMPT_SECS | 1.0 | M:2217 |
| WARMUP_MAX_ATTEMPTS | 10 | M:2218 |
| Warm-up tick sound volume | 0.15 | M:2250 |
| Minimum recording | fewer than 2 unclaimed 1 s chunks and no segment dispatched yet means "not enough chunks, skipping" | M:2165 |
| Chunk length | 1 s, 16 kHz, mono, 16-bit PCM WAV with 44-byte header; names `chunk_%03d.wav` starting at 000 | recorder args `{dir,"1","16000",mic}` M:2355 |
| OVERLAY_LINGER | 0.5 s (2.0 s when the text was misdirected, M:1716) | M:118 |
| MAX_RECENT | 10 | M:1255 |
| API health timeout | 2 s | M:53 |
| LAN segment timeout | 60 s | M:2109 |
| Azure segment timeout | 60 s, connect timeout 3 s | M:697 |
| Azure api-version | `2025-04-01-preview` | M:707 |
| Enter key delay after insertion | 0.15 s | M:1684 |
| Overlay size | 420 x 28 px, 20 px below the menu bar, centred | M:1041-1044 |
| Progress bar initial scale | 60 s; extends by 60 s when elapsed >= scale - 5 | M:1522, M:1544 |
| Pulse | alpha step 0.03 every 0.05 s between 1.0 and 0.2 | M:1559-1569 |
| Clock tick | 1 s | M:1572 |
| Release poll | 0.1 s | M:2765 |
| Trigger watchdog | 5 s | M:2797 |
| Misdirected double chime gap | 0.35 s | M:1714 |
| Error overlay linger when the microphone is unavailable | 2.5 s | M:2376 |
| Wake word (optional feature) | threshold 0.95, silence RMS 100, silence 8 s, lead 12 s, cap 600 s | M:2512-2532 |
| Whisper hallucination list | section 7.2 | M:121-128 |

## 4. Trigger, recording state machine, finalization

### 4.1 State variables (Mac names, keep the semantics)

`isWarmingUp`, `isRecording`, `finalizationPending`, `recordingLocked`, `overlayPinned`, `finalizeTimers{timer,watchdog}`, `recorderTask`, `warmupTimer`, `warmupAttempt`, the current job `pipe` and the set of live jobs `pipeJobs.live`. The daemon owns exactly one controller object holding these; every UI is a view of it.

States: IDLE, WARMING (isWarmingUp), RECORDING (isRecording), FINALIZING (finalizationPending, 0.3 s window), TRANSCRIBING (jobs live, no key activity). WARMING and RECORDING never overlap; TRANSCRIBING can overlap with a new WARMING or RECORDING (sections 5.3 and 5.7).

### 4.2 Trigger

Mac: an event tap on modifier flag changes. The trigger is a set of bits; it fires only when every bit of the mask is present, because matching a single bit fires on unrelated combos (every Ctrl-C would start a recording) (M:160-165, T: "trigger: no single half of the combo fires on its own"). Release cannot be seen from the flags event for every modifier, so a 0.1 s poller re-reads the live keyboard state and stops the recording when the trigger is no longer held (M:2761-2776). A 5 s watchdog re-enables the tap if the system disabled it (M:2797-2802).

Press logic (M:2759-2777): if triggered and not isRecording then startRecording(); install the release poller. If not triggered and (isRecording or isWarmingUp) and not recordingLocked then remove the poller and stopRecording(). While recordingLocked the release is ignored and the poller keeps running: `if not triggerHeld() and not recordingLocked then stop`.

Linux ADAPT:

- Trigger spec is a `+`-joined list of key names; all must be held. Supported names: `leftctrl rightctrl leftalt rightalt leftmeta rightmeta leftshift rightshift` plus any evdev `KEY_*` name lowercased without the prefix. Default `rightctrl`. Source of truth: `~/.local-whisper/trigger`. (The owner's previous tool, VocaLinux, was configured for push-to-talk on left Alt; decide the default in the morning.)
- Source of key state: `/dev/input/event*` keyboards read through python-evdev (details and evidence in ARCHITECTURE section 3). Held state is the union over all keyboard devices. Events from devices named like `ydotoold virtual device` are ignored so that the daemon's own synthetic keys are never read as the trigger.
- Release poller equivalent: every 0.1 s while WARMING or RECORDING, re-read `active_keys()` of every open device; if the trigger set is not fully held and not locked, call stopRecording. A device that disappears while keys are down counts as released.
- Rescan `/dev/input` every 5 s (hot-plug) and log `eventtap was disabled, re-enabling` equivalent lines when a reader is re-attached.
- Chord guard (new, because a lone modifier on Linux is also used in shortcuts such as Alt+Tab): if any non-modifier key goes down within 350 ms after the trigger went down and before RECORDING started or within the first 350 ms of recording, cancel silently (same path as "key released before device ready": hide overlay, delete nothing already archived) and ignore the trigger until it is fully released. Configurable as `chord_guard_ms` in `api.json`-style settings; 0 disables. Mac has no equivalent because fn+Ctrl is not a shortcut prefix.

### 4.3 Recorder contract (replaces lw-record)

The Mac recorder `lw-record <outDir> [chunkSecs=1] [rate=16000] [deviceUID]` (`tools/lw-record.swift`, header comment) behaves as follows, and the Linux recorder must keep this contract because the pipeline depends on it:

- Writes `chunk_000.wav`, `chunk_001.wav`, ... as 16 kHz mono 16-bit PCM WAV. Each chunk is written to `chunk_NNN.wav.part` and renamed when complete, so a poller never sees a half-written header (M:2124-2134 relies on this and still ignores the newest file as insurance).
- Chunks hold exactly `chunkSecs * rate` samples, except the final partial chunk which is flushed on SIGINT or SIGTERM, after which the process exits 0.
- Prints `READY` on stdout once audio is actually flowing, then one line `chunk <index> <samples>` per written chunk (`lw-record.swift:125`). It has been recording since before that line, so words spoken during warmup are kept (M:2252-2256).
- On exit prints `CAPTURED <seconds>`. The daemon accumulates stdout into a 200-character tail and matches `CAPTURED%s+([%d%.]+)` on the tail, because a pipe read can split the token (T: "capture: the CAPTURED match runs against an accumulated tail"). When the line is missing the daemon measures the chunks on disk as `(size - 44) / 32000` seconds each and logs that instead (M:2327-2336). The health line is `recording: captured %.2fs of %.2fs wall (%.0f%%)`; about 97 percent of wall clock is normal on the Mac, near 90 percent means capture regressed (README@M troubleshooting).
- Optional device pin: argument is the pinned device identity (Linux: PipeWire `node.name`).
- When a recorder from the previous dictation is still alive at the next warmup it is terminated before the device is opened again (M:2267-2275). A superseded recorder's stdout and exit are ignored (M:2310-2314, M:2343).

Linux implementation is specified in ARCHITECTURE section 6. Measured on this machine (virtual mic, 75 s file): neither `ffmpeg -f pulse` nor `pw-record` lost samples; `ffmpeg -f segment` chunk boundaries are irregular (first chunk 16784 samples, last 8016), which is why the recorder cuts exact 16000-sample chunks itself from a raw stream.

### 4.4 startRecording (M:2381-2404)

1. No-op if `isRecording` or `isWarmingUp`.
2. If `finalizationPending` (fast re-press inside the 0.3 s window, or a timer lost over sleep): clear the flag, stop both finalize timers, log `recovery: flushing pending finalization, then starting the new recording`, call doFinalTranscription() for the old job, then continue (the key press must never be swallowed).
3. `pipeStartJob()`: stop the current job's poll timer; if the previous job is still live and has dispatched a segment (`nextSeg > 1`) or is finalizing, log `pipeline: gen N still transcribing - detached, it delivers its own text`; otherwise clean it up (audio stays archived). Create a fresh job. If the model is API, start the availability probe now (parallel with capture).
4. `isWarmingUp = true`, `warmupAttempt = 0`, overlay text `...`, show a new overlay (also resets `overlayPinned = false` and `recordingLocked = false`), then tryWarmup().

### 4.5 tryWarmup (M:2257-2379) and onRecorderReady (M:2221-2238)

Per attempt: increment `warmupAttempt`; log `warmup: attempt N/10`; play the quiet tick (Tink at volume 0.15); overlay text `... N/10`; terminate a still-running recorder from the previous dictation; if attempt > 1 give the job a fresh archive directory named `g<gen>_attempt<N>` so a failed attempt's chunks do not mix with the retry; reset `nextChunk = 1`, `nextSeg = 1`; capture the active app and log `recording: app=<name> (<id>)`; record `recordStartedAt`, clear `recorderCaptured`; spawn the recorder with `{jobDir, "1", "16000", pinnedMic or ""}`; arm a 1.0 s warmup timer.

If READY arrives while `isWarmingUp`: log `warmup: device ready on attempt N`, set `isWarmingUp=false`, `warmupAttempt=0`, `isRecording=true`, stop the warmup timer, log `recording: start (audio flowing)`, overlay text empty, start the recording indicator (section 10.3), update the menu icon (red), play Pop, and start the 3 s streaming poll timer on the current job.

If the warmup timer fires first: terminate the recorder; if attempts < 10 log `warmup: no response, retrying...` and try again; else `isWarmingUp=false`, log `warmup: FAILED after 10 attempts - audio device unresponsive`, overlay text `Микрофон недоступен` (hard-coded Russian string, keep), play Basso, hide overlay after 2.5 s.

The app is captured per attempt, so the app signature used for capitalisation and hooks is the app focused at the start of the last attempt (M:2288).

### 4.6 stopRecording (M:2408-2463)

1. `recordingLocked = false`.
2. If warming up: clear the flag, `warmupAttempt=0`, cancel warmup (stop the timer, terminate the recorder), log `warmup: cancelled (key released before device ready)`, hide the overlay, flush any pending queued dictation (`pipeFlushPending()`), return.
3. If not recording: return.
4. `isRecording=false`, log `recording: stop`.
5. Pin the destination: `pipe.target = explicitTarget or focusTargetId()`; log `insert: target at release: <sig>`.
6. Stop the recording indicator (freezes the elapsed time, stops pulse and clock, hides dot, timer text and the pin), update the menu icon.
7. Send SIGINT to the recorder (it flushes its final partial chunk). Keep the process handle: the process is still flushing, and the next warmup uses it to detect and kill a slow predecessor.
8. `finalizationPending = true`; arm timer A at 0.3 s and watchdog B at 5 s. Whichever fires first while `finalizationPending` is true clears the flag, cancels the other, and calls doFinalTranscription() (B logs `recovery: finalization timer delayed, starting directly`).
9. Play Tink.

### 4.7 Emergency stop (M:1606-1631)

Called by the menu item "Emergency Stop", by the overlay X while recording, and by the lock logic. In order: log `emergency stop`; `isRecording=false`; `recordingLocked=false`; `finalizationPending=false`; cancel both finalize timers; stop the recording indicator; terminate (not interrupt) the recorder; `pipelineReset()` which marks every live job `abandoned`, cleans them up, and, if a finished transcript is waiting in the pending queue, copies it to the clipboard and returns true; force-hide the overlay; update the menu icon; kill the local whisper processes; notification `Stopped` or `Stopped - the earlier dictation is on the clipboard`.

An abandoned job never starts new work, drops segments that come back later (`pipeline: gen N seg M came back after a stop - dropped`), and a late remote error does not launch a fallback (T: "fallback: emergency stop prevents a remote error from launching fallback"). Recorded audio stays in the archive.

Upstream quirk: the overlay X while merely warming up only deletes the overlay and lets warmup continue (M:1148-1152). Port as a fix: X during warmup is an emergency stop.

### 4.8 Sleep recovery (M:2804-2822, plus T: "startRecording: a pending finalization is flushed on re-press")

On wake from system sleep: log `system: woke from sleep`; if `finalizationPending` clear it, stop both timers, log `system: finalization timer was lost across sleep, resuming now`, call doFinalTranscription(); else if `isRecording` log `system: recording was still active across sleep, forcing stop` and call stopRecording().

Linux ADAPT: the daemon runs a 1 s ticker that compares the monotonic clock against the wall clock; a jump of more than 3 s means the machine slept (monotonic stops during suspend, wall clock does not). Treat the jump as the wake event. Subscribing to logind `PrepareForSleep` is an acceptable alternative.

## 5. Transcription pipeline

### 5.1 Chunks

`getChunkFiles(dir)` (M:417-436): every file matching `^chunk_.*%.wav$`, sorted by the integer after `chunk_`, ties by name. The numeric sort matters: `%03d` overflows past 999 and a string sort would splice the tail of a recording longer than 16 min 40 s into the middle (T: "sort: chunk 999 precedes chunk 1000"). The `.part` temp files do not match.

`getWavRMS(path)` (M:440-457): skip the first 44 bytes; interpret the rest as little-endian signed 16-bit samples; return `sqrt(mean(s^2))`; unreadable file or fewer than 2 bytes returns +infinity.

### 5.2 splitAtSilence(chunks, maxSecs, lookback=8) (M:463-496)

Indices are 1-based in the Lua; the golden vectors in Appendix C use the same numbering.

```
groups = []
i = 1
while i <= N:
    if N - i + 1 <= maxSecs:
        groups.append(chunks[i..N]); break
    hardEnd   = i + maxSecs - 1
    scanStart = max(i + floor(maxSecs/2), hardEnd - lookback + 1)
    bestIdx, bestRMS = hardEnd, +inf
    for j from hardEnd down to scanStart:
        rms = getWavRMS(chunks[j])
        if rms < bestRMS:                 # strict: first minimum from the hard end wins ties
            bestRMS, bestIdx = rms, j
            if rms < 300: break
    groups.append(chunks[i..bestIdx])
    log("split: seg ends at chunk %d (RMS=%d, hard=%d)" % (bestIdx, floor(bestRMS), hardEnd))
    i = bestIdx + 1
```

The boundary is never moved earlier than halfway through the window. The log line is emitted only for cuts, not for the trailing group. Note that a trailing group can be a single chunk (N=56 gives groups of 55 and 1).

### 5.3 Job (per key press) (M:1760-1789)

Fields: `gen` (monotonic counter, restarts at 1 on each daemon start), `dir` (new unique archive directory), `results[segN]`, `lang` (first detected language of any segment), `target` (focus signature taken at release), `nextChunk` (1-based index of the first chunk not yet claimed by a segment), `nextSeg`, `total` (fixed when recording stops and the tail is dispatched), `done`, `finalizing`, `inserted`, `abandoned`, plus a snapshot of `model` (`getModelName()`), `language` (`getLang()`), `prompt` (`readPrompt()`), `azure` (config only if the model is API), `backend` (`"local"` immediately when the model is a local model, otherwise `nil` until the health probe resolves), `backendWaiters`, `remoteTasks`, `concatTasks`, `localTasks`, `timer`.

Settings changes apply only to the next dictation (T: "fallback: new settings apply only to the next dictation").

Archive directory name: `voice-archive/YYYYmmdd_HHMMSS_g<gen>`; if the path exists append `_1`, `_2`, ... (M:189-197). At daemon start, move a leftover `$TMP/chunks` directory and any `pipe_seg_*`/`pipe_concat_*` scratch files into the archive as `..._recovered_*` (M:207-216); a failed move leaves the source and logs `archive: could not move ...`.

### 5.4 Streaming dispatch (M:2126-2150)

While RECORDING, every 3 s: take `all = getChunkFiles(job.dir)`, `safeCount = #all - 1`, `candidates = all[nextChunk .. safeCount]`. If `#candidates <= 55` return (at exactly 55 splitAtSilence would hand back the whole still-growing list as its trailing group, so wait one more chunk). `firstGroup = splitAtSilence(candidates, 55)[1]`; if it is nil or shorter than 15 chunks return. Otherwise `segN = nextSeg`, advance `nextSeg` by 1 and `nextChunk` by `#firstGroup`, log `stream: gen G dispatching seg N live during recording (K chunks, R still unclaimed)` and dispatchSegment(segN, firstGroup, job). At most one segment per tick.

### 5.5 doFinalTranscription (M:2152-2208)

Runs on the current job. Stop its timer; return if abandoned or already finalizing. `all = getChunkFiles(dir)`, `remaining = all[nextChunk..]`. If `nextSeg == 1 and #remaining < 2`: log `final: not enough chunks, skipping`, clean up the job, hide the progress bar, and if `pipeFlushPending()` inserted nothing hide the overlay; return. Overlay text `Transcribing...`. If `#remaining >= 2`: for each group of `splitAtSilence(remaining, 55)` assign the next `segN` and dispatch (log `final: dispatching tail seg N -> K chunks`). `total = nextSeg - 1`, `finalizing = true`. If `total == 0`: clean up, hide, flush pending, return. If `done < total` set overlay text `Transcribing... (N left)` with `N = total - done`; else call pipelineFinalize immediately (every streamed segment finished before the key came up).

### 5.6 dispatchSegment(segN, group, job) (M:1969-2122)

Always reads language, prompt from the job snapshot, never from globals. Steps:

1. Concat the group's chunks into `seg_<segN>.wav` in the job directory. Mac does it with `ffmpeg -f concat -safe 0 -c copy`. Linux: pure-Python concatenation of equal-format PCM (no subprocess). A failure completes the segment with empty text (`pipeline: ... concat FAILED`), and the pipeline continues.
2. Choose the backend (section 6.1). `submittedSecs += nChunks` exactly once per segment, when the segment first reaches a provider, and only if `job == pipe` (progress bars belong to the dictation in progress; T: "progress: provider retries never count the same audio twice").
3. Run the provider; on text: if empty or hallucination, log `pipeline: gen G seg N REJECTED (empty or hallucination): '<first 80>'` and use empty text, else log `accepted: '<first 120>'`.
4. `onPipelineDone(job, segN, text, detectedLang, nChunks)`.

onPipelineDone (M:1936-1962): ignore if abandoned (drop log). `results[segN] = text`; `job.lang = job.lang or detected`; `done += 1`; if `job == pipe` then `transcribedSecs += nChunks` and refresh the progress bar; log `pipeline: gen G seg N complete (done=D/T)` with `T` shown as `?` until finalizing. If not finalizing, return (the overlay belongs to the timer while recording). If `left = total - done > 0` and `job == pipe` set overlay `Transcribing... (left left)`; if `left == 0` pipelineFinalize(job).

Segment results are keyed by segment number, so segments finishing out of order still concatenate in order (T: "pipeline: streamed segments plus the tail cover every chunk exactly once, in order").

### 5.7 pipelineFinalize and the pending queue (M:1822-1932)

pipelineFinalize(job): return if abandoned or already inserted; `inserted = true`; `finalText = join(non-empty results[1..total], " ")` then whitespace-collapsed and trimmed; log `pipeline: gen G finalized N seg(s): '<text>'`; clean up the job (remove from `live`, stop its timer).

- If `job ~= pipe` (a newer recording took over) and not pipeInsertIsSafe(): if the text is non-empty push `{text, lang=job.lang, target=job.target}` to `pending` and log `queued behind the current dictation (K pending)`; return.
- If `job ~= pipe` and safe: log `inserting late - the recorder is idle` and insert on its own with its own target.
- If `job == pipe`: take pending (oldest first, texts joined by a space, language of the first with a language, target dropped to `""` if the pending entries differ in target); if there was queued text, prepend it to this job's text (`queued .. " " .. finalText`), log the prepend, and use this job's target. If the final text is empty: hide progress bar and overlay. Else set `submittedSecs = transcribedSecs = barMaxSecs`, refresh the bar (flash the bar to full), after 0.4 s hide the progress bar if `job == pipe`, then insertTranscribedText.

pipeInsertIsSafe (M:1822-1828): false if recording, warming up, `finalizationPending`, the trigger is held, or the current job has dispatched a segment or is finalizing; otherwise true.

pipeFlushPending (M:1832-1838): take pending; if any, insert it (with `insertTranscribedText`) and return true.

pipelineReset: section 4.7.

### 5.8 Progress counters

`transcribedSecs` (completed audio, gray bar), `submittedSecs` (handed to a provider, gray-blue bar), recorded elapsed (orange bar, frozen at stop). Detached jobs never move them. Sections 10.3 and 10.4 give the pixel mapping.

## 6. Providers

### 6.1 Backend selection (M:723-736, M:2068-2114)

The model setting is either a local model name or the sentinel `API`. For a local model the job's backend is `local` from the start. For `API` the job's backend is decided by a probe started at key-down: a GET of the health URL with a 2 s timeout (curl `-f -s -m 2`; success means HTTP status below 400). Result: `lan` if it answers; else `azure` if a valid Azure config exists; else `local`. Segments that become ready before the probe returns wait in `backendWaiters` and run when it resolves; a late probe result never overrides a backend that is already chosen. Each dictation probes again.

Failure handling: when a remote provider fails for a segment, the job's backend moves down one step (`lan` to `azure` if configured, else `local`; `azure` to `local`), but only if the job's current backend is still the failed one, so concurrent failures can only move it downwards and a late LAN failure cannot move `local` back up to `azure`. The same segment is then re-run through the new backend (log `pipeline: gen G seg N <backend> failed: <msg> - using <next>`). Local mode failures complete the segment with empty text (`whisper FAILED`). When the model is `API` and the backend is `local`, the model used is `FALLBACK_MODEL = large-v3-turbo-q5_0` (Linux: section 6.5).

Additional rule from the owner's global conventions, which the Mac code does not implement: a request that fails with HTTP 429, 5xx, a timeout or a network error is retried inside the provider call with exponential backoff plus jitter, capped, at most 2 retries, honouring `Retry-After` for 429, before the failure is reported to the chain. The retry helper is one shared module used by every provider (ARCHITECTURE section 7).

### 6.2 LAN provider: whisper.cpp `examples/server` `/inference`

Mac constants: `URL = http://192.168.0.13:8002/inference`, `HEALTH_URL = http://192.168.0.13:8002/health` (M:49-50). `192.168.0.13` is this Linux machine, so on Linux the same server is `http://127.0.0.1:8002/inference` (the archive proxy, which normalises loudness, filters hallucinations server side, archives every request and may forward to cloud back ends according to `TRANSCRIPTION_ORDER`) and `http://127.0.0.1:8003/inference` (the bare local whisper-server, large-v3-turbo). The server has no `model` field and no model list; it transcribes with whatever it was launched with.

Request (multipart/form-data POST, M:640-657): `file` (the segment WAV), `response_format=verbose_json`, `language` (always sent; the value is `auto` for auto-detect, because omitting the field makes the server translate to English even with a task field), `temperature=0` (pins the decoder; no fallback ladder paraphrasing), `prompt` only when non-empty, sent as a literal form string (a `@` or `<` at the start must not be interpreted). Timeout 60 s for a final or streamed segment.

Response parse (M:624-635, M:666-672): JSON object whose `text` is a string, else the error `unexpected server response`. Text is `joinApiText(decoded)`: if `segments` is a non-empty array, concatenate the `text` of every segment that is a table with a string `text`, with no separator (the server may cut a segment mid-word; a real word boundary carries its own leading space; a newline in `text` is only the server's line wrapping); if that yields no parts, return `decoded.text` with every `\r` and `\n` removed. Detected language: `normalizeApiLang(decoded.language)`, which maps full lowercase names to ISO codes using the table at M:574-595 (copy it verbatim) and passes unknown values through lowercased. Whisper returned `language:"russian"` in the Linux probe, so the mapping is exercised.

Observed on this machine, `/inference` of the bare server (`linux/tests/audio`): fields `file`, `response_format` (`json`, `text`, `srt`, `verbose_json`), `language` (including `auto`), `prompt`, `temperature` accepted; `/v1/audio/transcriptions` returns 404; `GET /health` returns `{"status":"ok"}`. `verbose_json` carries `language` as a full name plus `detected_language` and `detected_language_probability` (0.37 on silence against 0.998 on speech); `no_speech_prob` was 0.000 even on hallucinated silence, so it is not a usable gate.

Error messages shown on the overlay and in notifications as `API error: <msg>` come from the curl exit code table (M:555-567): 6 `host not found`, 7 `connection refused`, 22 `server returned an error`, 28 `request timed out`, 35 `SSL error`, otherwise `curl error N`, with `: <stderr>` appended when stderr is non-empty. Linux maps the equivalent Python exceptions to the same five strings and otherwise `request error: <detail>`.

### 6.3 Azure provider (M:678-719)

`azure.json` is `{endpoint, deployment, apiKey}`. It is valid only when: `endpoint` matches `^https://[%w%-%.]+%.openai%.azure%.com/?$` or `^https://[%w%-%.]+%.cognitiveservices%.azure%.com/?$` (Lua `%w` is ASCII alphanumeric), `deployment` matches `^[%w%._%-]+$`, `apiKey` matches `^[%w%-_]+$`. Invalid or unreadable: log `azure: invalid azure.json - skipping cloud fallback` and treat as not configured. Trailing slashes are stripped from the endpoint.

Request: POST `<endpoint>/openai/deployments/<deployment>/audio/transcriptions?api-version=2025-04-01-preview`, header `api-key: <key>` (the key must never appear in process arguments, logs or the archive; on Mac it goes to curl on stdin), form fields `file`, `response_format=json`, `model=<deployment>`, `language` only if not `auto` (so mixed-language speech stays in its original languages), `prompt` only if non-empty. Connect timeout 3 s, total 60 s. Parse `text` (string) and `normalizeApiLang(language)`; otherwise error `unexpected Azure transcription response`.

### 6.4 Local provider: whisper-cli (M:2031-2066)

Arguments: `-m <modelPath> -f <seg.wav> -l <lang>`, plus `--no-prints` when the language is not `auto`, plus `--prompt <text>` when the prompt is non-empty. Timestamps are deliberately not disabled (`-nt` is not passed): the timestamp tokens are what lets the decoder keep advancing through a pause; without them whisper can treat a pause after a full sentence as the end of audio and drop what follows. The timestamps are stripped from the output afterwards: remove every `[...]` span (`%[[^%]]*%]`), trim, collapse whitespace. For `auto`, parse the detected language from stderr with `auto%-detected language:%s*(%w+)`; for a fixed language the detected language is the requested one. A non-zero exit completes the segment with empty text; a launch failure completes the segment with empty text and posts the notification `Local transcription could not start. Check the whisper-cli installation; audio is saved.` Auto-detect stays per segment (code-switching: forcing a later segment into an earlier segment's language would translate it).

The prompt is a writing sample, not an instruction: whisper continues in the style the prompt establishes, which is how mixed ru/uk/en speech is kept from being normalised into one language (M:600-606, AGENTS@M). The Linux installer seeds `~/.local-whisper/prompt` with a short sample of the owner's mix if the file does not exist.

### 6.5 Linux provider additions (ADAPT)

`~/.local-whisper/api.json` (written with defaults on first start; invalid content logs and uses the defaults):

```json
{
  "providers": [
    {"kind": "whispercpp", "url": "http://127.0.0.1:8002/inference", "health_url": "http://127.0.0.1:8002/health"}
  ],
  "local": {
    "whisper_cli": null,
    "models_dir": null,
    "server_url": "http://127.0.0.1:8003/inference",
    "fallback_model": "large-v3-turbo"
  },
  "chord_guard_ms": 350
}
```

- `kind: "whispercpp"` is section 6.2. `kind: "openai"` is a new provider for any OpenAI-compatible server: POST `<base_url>/v1/audio/transcriptions` (note the path is configurable as `url`), form fields `file`, `model`, `response_format=verbose_json` (fall back to `json` if the server rejects it), `language` (omit when `auto`, as for Azure, so mixed-language speech is not forced), `prompt`, `temperature=0`; `Authorization: Bearer <key>` where the key comes from an `api_key_file` path (mode 600) and never from argv or logs. The provider list is the chain: element 0 is probed by `health_url` (if present; an `openai` element without `health_url` is assumed healthy), failures move down the list, then Azure if `azure.json` is valid, then local. This generalises the fixed LAN, Azure, local chain of the Mac and reduces to it for the default file.
- Local mode on this machine: there is no `whisper-cli` binary. The local provider therefore tries, in order: `whisper_cli` if set or found at `~/whisper.cpp/build/bin/whisper-cli` or on `PATH`; otherwise the bare local server at `local.server_url` (it ignores the model name and transcribes with its own model; the call is the section 6.2 request). Models are listed from `models_dir` or the first existing of `~/models/whisper`, `~/whisper.cpp/models` (files `ggml-<name>.bin`), sorted, with `API` appended last, exactly as the Mac cycle does (M:58-68, M:506-521). Names ending in `.save` or not matching `^ggml%-(.+)%.bin$` are ignored.
- Default model on this machine: `API`.
- Archive-proxy note: audio sent to port 8002 can leave the machine (ElevenLabs, Azure) depending on the server's `TRANSCRIPTION_ORDER`; this is the same exposure the Mac has today through `192.168.0.13:8002`. Tests and development use port 8003, so the archive is not polluted.

## 7. Text processing

### 7.1 normalizeText and postProcess (M:362-400)

normalizeText: replace every run of whitespace with one space, trim both ends.

postProcess(text, appId):

1. Trim. If empty return empty.
2. Remove fillers, in this order, each a plain deletion (no space is inserted):
   - `(?<![0-9A-Za-z])[Uu]m(?![0-9A-Za-z])`
   - `(?<![0-9A-Za-z])[Uu]h(?![0-9A-Za-z])`
   - `(?<![0-9A-Za-z])[Hh][Mm][Mm]+(?![0-9A-Za-z])`
   - `(?<![0-9A-Za-z])[Ll]ike,[ \t\r\n\f\v]*` (the comma form only)
   The Lua originals are `%f[%w][Uu][mm]%f[%W]` and friends; `[mm]` is a one-letter class. Lua's `%w` is ASCII-only, so a filler next to a Cyrillic letter or an underscore counts as standalone; use the explicit ASCII classes above, not `\b`.
3. Collapse whitespace runs to one space, trim.
4. If the focused app is not in the no-capitalise set, upper-case the first character only if it is an ASCII lowercase letter `[a-z]` (Lua `^%l` and `string.upper` are ASCII-only, so a Cyrillic first letter is left alone).

Quirks that are part of the contract (verified with the Lua oracle, Appendix C): `"Um."` becomes `"."` and is then inserted; `"Um, so I think, uh, we should ship it on Friday."` becomes `", so I think, , we should ship it on Friday."`; `"umbrella and uhura"` is untouched apart from capitalisation; `"um_x and (um) and um-"` becomes `"_x and () and -"`.

### 7.2 Hallucination filter (M:121-128, M:402-412)

List, case-insensitive exact match on the whole text (not substrings): `you`, `thank you`, `thanks for watching`, `thanks for listening`, `bye`, `goodbye`, `the end`, `thank you for watching`, `subscribe`, `like and subscribe`, `see you`, `you.`, `(applause)`, `(keyboard clicking)`, `(typing)`, `(silence)`, `(soft music)`, `(lighter clicking)`, `(applauding)`, `[BLANK_AUDIO]`, `[silence]`.

isHallucination(text): `lower = trim(lowercase(text))`; `stripped = lower` with trailing `[.!?]+` removed; true if `stripped` or `lower` equals a list entry lowercased; true if `lower` matches `^\[.*\]$` or `^\(.*\)$` with dot-all (anything fully wrapped in brackets or parentheses, including `(a) b (c)` because the match is greedy). Everything else false. Lowercasing is ASCII-only in Lua, which does not matter for the ASCII list.

It is applied twice: to each segment text (a rejected segment contributes empty text) and to the joined text before post-processing (insertTranscribedText, M:1720-1731). The overlay-visible "partial" path does not exist in M.

Observed on this machine through the bare server (so no server-side filter): silence returned `Thank you.` (en), `Продолжение следует...` (ru), `Дякую за перегляд!` (uk); quiet noise returned `.` or `Дякую.`. The first is caught by the list; the others are not, and the Mac would insert them too (its server, the archive proxy, filters them with `whole.txt` and `anywhere.txt`). Extension (not in M): an optional `~/.local-whisper/hallucinations.txt` with one phrase per line, whole-text match after stripping punctuation and case, plus a rule that a result with no letters or digits (for example `.`) is dropped. Seed it with the observed strings and with the entries from `~/Documents/code/srv/whisper/hallucinations/whole.txt`.

### 7.3 App-aware capitalisation (ADAPT, M:367-377)

The Mac set is a list of bundle ids of terminals and code editors. Linux set, matched case-insensitively against any of: window `wm_class`, GTK application id, desktop file id (without `.desktop`), AT-SPI application name: `gnome-terminal-server`, `org.gnome.Terminal`, `org.gnome.Ptyxis`, `ptyxis`, `kitty`, `alacritty`, `foot`, `wezterm`, `org.wezfurlong.wezterm`, `konsole`, `xterm`, `tilix`, `com.gexperts.Tilix`, `terminator`, `guake`, `code`, `code-url-handler`, `vscodium`, `cursor`, `jetbrains-*` (prefix), `sublime_text`, `dev.zed.Zed`, `zed`, `atom`, `org.gnome.Builder`, `emacs`, `gvim`. The list is a module constant plus an optional `~/.local-whisper/no_capitalize` file (one id per line).

Terminal subset used for the paste chord (section 8.2): the first group above up to and including `guake`, plus `hyper`.

## 8. Insertion

### 8.1 insertTranscribedText and finishInsertion (M:1720-1731, M:1652-1717)

insertTranscribedText(text, lang, target): if empty or hallucination: hide overlay, stop. `text = postProcess(text, app)`; if empty hide overlay, stop; call finishInsertion.

finishInsertion(text, lang, target):

1. `mode = getOutputMode()`. If `target` is set and `mode ~= copy`: `now = focusTargetId()`; if `now` exists and differs from `target`, set `misdirected`, force `mode = copy`, and log `insert: focus moved since the key was released -- clipboard only` followed by the two signatures. A missing signature skips the check.
2. Build the hook context with `normalizeText(text)`, language `lang or getLang()`, output mode `mode`; run beforeInsert then the actions list (section 9).
3. `finalText = normalizeText(ctx.text)`; empty: log `final: empty text after actions`, hide overlay, stop (no recent entry, no sound).
4. If `ctx.insert`: insertTextAtCursor(finalText, ctx.outputMode); `ctx.inserted = true`; if enter mode is on and `ctx.outputMode ~= copy` press Return after 0.15 s. Otherwise log `final: insertion disabled by action hooks`.
5. `ctx.text = finalText`; run afterInsert.
6. Prepend to `recentDictations` the entry `{text = ctx.originalText, time = now, inserted = ctx.inserted, app = capturedAppName or "?"}`; truncate to 10; save. Note `originalText` is the text as it was when the context was built, before any hook edit.
7. Overlay text: `finalText`, plus ` [XX]` (language upper-cased) when a language is known, prefixed with `CLIPBOARD: ` when misdirected. Play Glass; when misdirected play it a second time 0.35 s later. Hide the overlay after 0.5 s (2.0 s when misdirected).

insertTextAtCursor(text, mode) (M:1638-1649): `paste` calls pasteText; `copy` sets the clipboard only; any other value (`type`) types the text. The clipboard is never saved or restored (reading it can block for a minute when another app holds a large object).

### 8.2 pasteText (ADAPT, M:1328-1348)

Mac: set the clipboard, then Cmd+V by key code 9 ("V", works regardless of layout); Royal TSX gets a special four-event sequence after an 0.8 s wait. Linux: set the clipboard (CLIPBOARD, and PRIMARY as well so Shift+Insert and middle click agree), wait about 50 ms, then send the paste chord by evdev key codes, not by key symbols, so the result is the same under the `us` and `ua` layouts the owner uses (`gsettings` shows sources `us` and `ua`, toggled with Alt+Shift):

- default: Ctrl+V (codes 29, 47);
- terminals (section 7.3 terminal subset): Ctrl+Shift+V (29, 42, 47);
- optional per-app override file `~/.local-whisper/paste_rules` mapping an app id to `ctrl+v`, `ctrl+shift+v` or `shift+insert` (codes 42, 110).

Remote-desktop clients that sync the clipboard asynchronously (the Mac Royal TSX case): `paste_delay_ms` per app in the same rules file (default 0, 800 for the Mac's measured case) and the blocking wait must precede the Enter keystroke.

type mode: key-by-key typing. Linux types each character by key symbol through the Shell extension's virtual keyboard when available; characters the active layout cannot produce may be dropped (the Mac README states the same limitation for non-ASCII), so `type` is best effort and documented as such.

### 8.3 focusTargetId (ADAPT, M:778-800)

A signature string, not an object reference: `app id | pid | window id | window title`, with the Mac's extra AX element attributes dropped because Wayland offers none. Volatile attributes (window frame, field value) are left out on purpose; a false alarm costs a manual paste every time. Source order on Linux: the Shell extension (`global.display.focus_window`: wm_class, gtk application id, pid, stable window id, title); else AT-SPI (the active window of the focused application, verified readable on this machine: found the active window in 0.11 s); else none (check skipped, as the Mac does when AX is unavailable). `focus_check` in settings: `title` (default, Mac parity), `window` (excludes the title, avoids false alarms from terminals that retitle on every prompt), `off`.

Taken at: key release (stopRecording), mouse-down on the overlay (so a click on the overlay cannot move the target), and re-checked immediately before insertion.

## 9. Action hooks

### 9.1 Semantics (M:806-986, `docs/VOICE_COMMANDS.md`)

The config file returns a table with optional `beforeInsert(ctx)`, `actions` (ordered list) and `afterInsert(ctx)`. It is reloaded when its modification time changes (checked each time hooks run) or when the menu item "Reload Actions" is chosen (which also posts `Action hooks reloaded` or `No action hook config found`). A load, compile or execution error logs `actions: could not load config: <err>` or `actions: config execution failed: <err>` and the file is skipped. A config that does not return a table logs `actions: config must return a table`. Startup logs `actions: enabled` or `actions: disabled`.

Run order: beforeInsert; if not `ctx.handled`, the actions list; insertion; afterInsert (always runs when the config is loaded). Every hook runs under pcall; an exception logs `actions: <label> failed: <err>` and the dictation proceeds. In the actions list each element is one of: a function (runs unconditionally); a table with `run` and optionally `when(ctx)` (a function; a failure logs `actions: <name>.when failed` and skips the action); a table with `run` and `pattern` (a Lua pattern matched against `ctx.textLower`, runs if it matches); a table with `run` and neither (runs). The loop stops as soon as `ctx.handled` is true.

ctx fields: `text`, `textLower`, `originalText`, `lang`, `outputMode` (`paste`, `type` or `copy`; `copy` when misdirected), `appName`, `appBundleID`, `insert` (default true), `inserted`, `handled`, `timestamp` (epoch seconds), `isoTime` (UTC `%Y-%m-%dT%H:%M:%SZ`).

ctx methods: `setText(s)` (ignored unless a string; stores `normalizeText(s)` and refreshes `textLower`), `disableInsert()`, `enableInsert()`, `launchApp(name)` (empty name returns false), `appendToFile(path, line)` (expands a leading `~/`, creates parent directories, appends `line or text` plus a newline, returns `true` or `false, reason`), `runShell(cmd, input)` (runs the command with the input, default `ctx.text`, as stdin through a temp file; returns `ok, output, kind, rc`; blocks), `keystroke(mods, key)`, `notify(msg)`, `log(msg)` (logged as `action: <msg>`).

### 9.2 Linux mapping (ADAPT)

The hook file is Python: `~/.local-whisper/actions.py`, a module exposing optional `before_insert(ctx)`, `actions` (list) and `after_insert(ctx)`. List elements: a callable; a dict `{name, run, when|pattern}`, where `pattern` is a Python regular expression applied with `re.search` to `ctx.text_lower` (the Lua pattern dialect is not carried over; the example file is translated by hand). Names: `ctx.text`, `ctx.text_lower`, `ctx.original_text`, `ctx.lang`, `ctx.output_mode`, `ctx.app_name`, `ctx.app_bundle_id` (the Linux app id; kept under the Mac name so ported hooks keep working) and `ctx.app_id` (same value), `ctx.insert`, `ctx.inserted`, `ctx.handled`, `ctx.timestamp`, `ctx.iso_time`; methods `set_text`, `disable_insert`, `enable_insert`, `launch_app` (resolve a `.desktop` entry by name through Gio and launch it; return whether it started), `append_to_file`, `run_shell(cmd, input=None)` (30 s timeout, returns `(ok, output, kind, rc)`), `keystroke(mods, key)` (mods such as `["ctrl"]`, key `"a"`; sent as evdev codes through the active insertion backend), `notify`, `log`. Hooks run in a worker thread so a slow `run_shell` cannot freeze the daemon; `keystroke` and `notify` marshal back to the event loop. The semantic rules in 9.1 apply unchanged.

The example hook file to port (`hammerspoon/local_whisper_actions.example.lua`): matches on `ctx.textLower` with trailing `.,!?` stripped; "voice command cancel" or "voice command abort" at the end of the text discards the dictation (`disableInsert`, notify `Dictation discarded`, `handled`); every other command needs `voice command` at the start; `note` appends `- <content>` to `~/whisper_notes.md` and notifies `Note saved: <content>`; `remind` or `reminder` (Mac: creates a Reminders entry through osascript; Linux: append to `~/whisper_reminders.md` and notify, DROP the osascript part); `open app <name>` launches the app; `select all`, `copy`/`copy that` (notify `Copied`), `paste`/`paste that`, `undo` fire Ctrl+A, Ctrl+C, Ctrl+V, Ctrl+Z (Linux: Ctrl in place of Cmd); `afterInsert` logs `inserted [<app>]: <text>` or `command [<app>]: <originalText>`. Content extraction uses the original-case text, with the first three words (the words "voice command note") removed through the pattern `%w+%s+%w+%s+%w+[%s%p]+(.+)$`, falling back to the lowercase match.

## 10. Overlay

### 10.1 Window

A single borderless, non-activating strip, 420 x 28 logical pixels, horizontally centred on the primary monitor, with its top edge 20 px below the top of the usable area (the work area under the menu bar or panel). It shows above every application and every full-screen space (Mac: screenSaver level, canJoinAllSpaces, fullScreenAuxiliary). It must not take keyboard focus from the application being dictated into, and clicking it must not change the focused window (M:1127-1139: the Mac hands focus back after mouse-up). Created by showOverlay (`overlayPinned=false`, `recordingLocked=false`) and destroyed by hideOverlay unless pinned or recording; forceHideOverlay destroys unconditionally. The window itself is the progress bar.

### 10.2 Elements, bottom to top (M:1048-1117)

| Element | Geometry | Colour (r,g,b,a) | Notes |
|---|---|---|---|
| bg (track) | full window, corner radius 8 | (0.93, 0.93, 0.95, 0.50) | click toggles `overlayPinned`; pinned colour (0.85, 0.89, 0.97, 0.55); unpinned colour (0.93, 0.93, 0.95, 0.38) (M:1183, M:1186, note the 0.38) |
| bar_rec | x 0, y 0, height 28, width `max(1, floor(recFrac * 420))`, radius 8 | (1.0, 0.35, 0.15), alpha 0.50 while recording | orange, recorded audio awaiting submission |
| bar_txn | same, width `floor(submittedFrac * 420)` | (0.48, 0.63, 0.74), alpha 0.95 | gray-blue, submitted to a provider |
| bar_done | same, width `floor(doneFrac * 420)` | (0.62, 0.62, 0.64), alpha 1.0 | gray, completed |
| text | x 36, y 14 percent, w 224, h 72 percent, size 13 | (0.12, 0.12, 0.14, 1.0) | initial text `Listening...`; set by the state machine |
| dot | x 341, y 10, 8 x 8 oval | (0.85, 0.10, 0.10) | hidden (alpha 0) until recording starts; pulses |
| timer | x 63 percent, y 4 percent, w 16 percent, h 92 percent, size 20, right aligned | (0.75, 0.15, 0.15) | hidden until recording; text `m:ss` |
| close | x 87 percent, y 8 percent, w 10 percent, h 84 percent, size 15, centred, text `✕` | (0.75, 0.15, 0.15, 0.85) | mouse down, up, enter and exit tracked |
| lock | x 7, y 5, 18 x 18, image | pin-off (outlined gray) or pin-on (filled dark) | mouse down and up tracked |

Draw order follows the table; the close and lock elements are topmost so they receive clicks. The text element is not clipped to its box on the Mac; the Linux widget ellipsizes at the end.

### 10.3 Recording indicator and progress bar (M:1538-1594, M:1513-1536)

startRecordingIndicator: `recordingStartTime = now`, `recordedSecs = nil`, `transcribedSecs = 0`, `submittedSecs = 0`, `barMaxSecs = 60`, `pulseAlpha = 1.0`, pulse direction down; set the dot to alpha 1.0 and the timer colour to alpha 1.0; set bar_rec to (1.0, 0.35, 0.15, 0.50), bar_txn to (0.48, 0.63, 0.74, 0.95), bar_done to (0.62, 0.62, 0.64, 1.0); update the bars. Pulse timer every 0.05 s: alpha moves by 0.03 per tick, down until it reaches 0.2 or lower, then up until 1.0 or higher. Clock timer every 1 s: set the timer text to `%d:%02d` of the elapsed whole seconds and update the bars.

updateProgressBar: `elapsed = recordedSecs or (now - recordingStartTime)`; if `elapsed >= barMaxSecs - 5` then `barMaxSecs += 60` (so the scale bounces at 0:55, 1:55, 2:55, and so on; the scale stops expanding once recording stopped because `recordedSecs` freezes `elapsed`, T: "progress: the bar scale stops expanding once recording stops"); `recFrac = min(elapsed / barMaxSecs, 1)`, `submittedFrac = min(submittedSecs / barMaxSecs, 1)`, `doneFrac = min(transcribedSecs / barMaxSecs, 1)`; widths as in the table with BAR_MAX = 420.

stopRecordingIndicator: `recordedSecs = now - recordingStartTime`; stop both timers; dot alpha 0; timer alpha 0 and text empty; the lock image alpha 0 (the pin only means something while recording).

hideProgressBar sets the three bars to alpha 0 (it keeps their colours).

### 10.4 Interaction

Mouse down on any element records the focused window and the target signature (`clickWin, clickTarget`); at mouse up the focus is handed back to that window after 0.05 s.

- close, mouse down: log `overlay: X close`; hide the window immediately; after 0.01 s clear `overlayPinned`; if recording call emergencyStop else destroy the overlay (deferred, because deleting a canvas inside its own mouse callback is ignored). The Linux widget has no such restriction but keeps the same ordering.
- lock: only while WARMING or RECORDING. Mouse down toggles `recordingLocked`, swaps the pin image (on or off, imageAlpha 1.0) and logs `overlay: dictation locked (hands-free)` or `unlocked`. When the click unlocked the recording and the trigger is not held (`stopOnUp = not recordingLocked and not triggerHeld()`), then on mouse up, after 0.01 s, call `stopRecording(clickTarget)` (the target taken at mouse down). Mouse up on the pin never falls through to the background handler.
- bg, mouse up: toggle `overlayPinned`; pinned colour and log `overlay pinned`; unpinned colour, log `overlay unpinned`, and if not recording hide the overlay (T: "overlay: unpinning mid-recording keeps the overlay on screen").
- While locked: trigger release is ignored, the wake-word silence watch is ignored, and only the pin, the X or an emergency stop ends the dictation. The lock lives for one recording; every stop path clears it (AGENTS@M).

### 10.5 Text states

`...` (initial, M:2400); `... N/10` (warm-up attempts); empty (recording); `Transcribing...`; `Transcribing... (N left)`; the final text with ` [XX]`; `CLIPBOARD: <text> [XX]`; and the hard-coded Russian `Микрофон недоступен` when warm-up failed.

The `L` tree showed `API error: <msg>` on the overlay and in a notification; M has no such text. M reports a failed remote provider only in the log and falls down the chain. Linux follows M, with one addition: when every provider including the local one failed for every segment and nothing was inserted, post the notification `Transcription failed: <last error>` and hide the overlay after 2.5 s, so a dead server does not look like silence. The Mac does not do this (Appendix B item 5).

## 11. Menu bar

### 11.1 Icon (M:1284-1320)

18 x 18 waveform of five rounded bars: heights as fractions of `floor(18 * 0.75 * k)` for k = 0.3, 0.55, 1.0, 0.55, 0.3; bar width 2, gap 1.5, corner radius 1, vertically centred, horizontally centred as a group. Idle: black template image (follows the light or dark panel colour; on GNOME a `-symbolic` SVG so the shell recolours it). Recording: the same bars filled red (1.0, 0.15, 0.15), not a template. `updateMenuBar` is called after every setting change and at start and stop of recording.

### 11.2 Menu structure (M:1350-1498)

The menu is rebuilt each time it opens. Items in order; `-` is a separator; "submenu" entries list their children, each with a check mark when it is the current value:

1. `● Recording...` or `Idle` (disabled).
2. separator
3. `Language: <EN|RU|UK|AUTO>`; submenu `EN`, `RU`, `UK`, `AUTO`; choosing writes the value (lower-case) to `lang`.
4. `Model: <name>` where API shows `API (auto-fallback)`; submenu of every local model name sorted, then `API (auto-fallback)`; choosing writes the name or `API`.
5. `Output: <PASTE|TYPE|COPY>`; submenu `PASTE`, `TYPE`, `COPY`.
6. `Enter after insert: ON|OFF` with a check mark when on; one click toggles.
7. `Mic: <label>` where the label is `System Default` or the device name; submenu `System Default` then every input device; choosing writes the device id (empty for default).
8. `Voice trigger: <status>` (checked when on; status strings `OFF`, `ON — run lw-wake-setup.sh`, `ON · on battery`, `ON · paused`, `ON · <wake word>`; the source uses the em dash and the middle dot U+00B7); toggling starts or stops the listener.
9. `Wake word: <label>`; submenu `hey mycroft`, `hey jarvis`, `hey rhasspy` (underscores shown as spaces); choosing writes `wake-model` and restarts the listener if it is on.
10. If there are recent dictations: separator, `Recent Dictations` (disabled), then one entry per dictation, newest first.
11. separator, `Reload Actions`.
12. separator, `Emergency Stop`.

A recent-dictation entry title is `<icon> <preview>  <age>` with two spaces before the age. `icon` is `⏎` when the dictation was inserted and `⚡` when not. `preview` is the text, cut to 37 characters plus `...` when longer than 40 bytes (Lua byte length; the Linux port counts characters). `age` is `just now` below 60 s, `Nm ago` below an hour, otherwise `Nh ago` (integer division). Clicking pastes the entry's text through pasteText and posts a notification titled `Pasted` whose body is the text.

On the Mac the voice-trigger items stay visible even when the wake feature is not installed. Linux ADAPT: when the optional wake feature is not installed, the two items are shown disabled with the status `not installed`.

### 11.3 Notifications (M:704-708, M:1186, M:1629, M:2853-2856)

Title `local-whisper` except `Pasted`. Texts: `Stopped` / `Stopped - the earlier dictation is on the clipboard`; `Action hooks reloaded` / `No action hook config found`; at start `Loaded (<LANG> / <OUTPUT><⏎ if enter on> / <model><+actions if hooks loaded>) - hold <trigger label>`; `Local transcription could not start. ...` (section 6.4). The trigger label on Linux is `right Control` and so on.

## 12. Voice trigger (wake word), optional (ADAPT, M:2466-2748)

Optional and off by default (file `wake`). A separate small classifier process (openWakeWord, onnx backend, pretrained `hey_mycroft`, `hey_jarvis`, `hey_rhasspy`; `alexa` is deliberately excluded) listens on a raw 16 kHz mono 16-bit stream from the recorder in streaming mode and signals a detection (threshold 0.95, measured by the owner against 114 minutes of archived speech: false positives scored 0.564 and 0.900, a real phrase 0.998 to 1.000 for 8 consecutive frames). The daemon then does `voiceTrigger()`: ignore if disabled or a dictation is already running (log `wake: detection ignored, a dictation is already running`); log `wake: detected, starting dictation`; play Morse at volume 0.3; startRecording(); start the silence watch.

Silence watch (M:2577-2624), every 0.5 s: stop watching if the dictation ended another way or a newer job took over; while locked reset and keep going; stop at 600 s (`wake: hit the 600s cap, stopping`); judge only finished chunks (second-to-last file): RMS >= 100 marks speech heard and resets the quiet timer; quiet for 8 s after speech stops the dictation (`wake: Xs of silence, stopping`); no speech within 12 s stops it (`wake: nothing was said within 12s, stopping`). Tapping the trigger also ends it. Gating: the listener runs only while the screen is on and on mains power (a machine without a battery counts as plugged in); a reload terminates the previous listener. Linux gating inputs: UPower for power source and the screensaver or idle state for the screen; the Linux first version may gate on neither and say so.

## 13. Start-up, shutdown, logging

### 13.1 Start-up order (M:2837-2856, M:207-243)

Create the config directory and archive directory; recover leftovers into the archive; load recent dictations; create the menu (icon); request microphone permission (not applicable on Linux); load action hooks (`actions: enabled|disabled`); log `loaded (trigger=<key>, lang=<l>, output=<o>, model=<m>, mic=<label>)`; post the Loaded notification; start the voice-trigger listener if enabled. Linux: one daemon process owns all of this; UIs connect afterwards and receive the full current state.

### 13.2 Shutdown

Stop the wake listener first. Nothing else is required: recorded audio is already on disk. The Linux daemon also terminates its recorder and any local whisper subprocess on exit and removes its socket.

### 13.3 Sounds (ADAPT, M:248-256, M:2249)

Names and use: Pop at recording start; Tink at recording stop and as the quiet pre-attempt tick (volume 0.15); Glass when text was inserted (twice when misdirected); Basso when the microphone is unavailable; Morse (volume 0.3) for a wake detection. A failed or missing sound must never break the flow (T: "sound: no unguarded getByFile():play()"). Linux: files from `/usr/share/sounds/freedesktop/stereo/` played with `pw-play` (non-blocking): Pop `message-new-instant.oga`, Tink `audio-volume-change.oga`, Glass `complete.oga`, Basso `dialog-error.oga`, Morse `message.oga`. A `sounds` setting (`on`/`off`, default on) is an addition.

### 13.4 Mic pin (ADAPT)

The Mac lists CoreAudio inputs by UID. Linux lists PipeWire `Audio/Source` nodes (`pw-dump`: `node.name`, `node.description`), excluding monitors (`.monitor` of sinks) and the daemon's own streams. The `mic` file holds `node.name`. A name that is not currently present counts as the system default. Choosing a device never changes the system default source (nor does anything else the daemon does).

## Appendix A. Legacy features of the linux-port tree (DROP by default)

These exist only in `L:` and were removed from `origin/main`. They are specified so the owner can opt in; implementation is the last tasks of PLAN.md and needs the owner's request first.

A.1 LLM refine (L:99-152, L:299-344, L:1333-1355). Files `refine` (`on`/`off`), `refine_model` (default `gemma3:4b`), `refine_prompt` (default text at L:108). Conditions: refine on, Ollama reachable at `http://localhost:11434` (or its binary present), text of at least 50 characters, and the text does not contain `voice command` (case-insensitive pattern `voice%s+command`). It runs after post-processing and before the hooks, with overlay text `Refining...`. Request: POST `/api/generate` with `{model, prompt = <refine prompt> .. "\n\n" .. text, stream=false}`; on exit code 0 and a JSON `response`: trim, strip the preambles `Here is the cleaned text:`, `Here's the cleaned text:`, `Here is the refined text:`, `Sure, here's the ...`, trim again; if non-empty use it, else the original. Menu item `LLM Refine: ON|OFF (<model>)` when Ollama exists, `LLM Refine (install ollama.com)` disabled otherwise. This machine has no Ollama. The OpenAI-style chat servers on 127.0.0.1:8011 (Qwen3-1.7B, warm) and 8001 (router, models loaded on demand) could serve it, but the owner switched correction off on 2026-11-28.

A.2 Auto-stop on silence (L:98-100, L:1563-1593). Constants `AUTO_STOP_SILENCE_SECONDS = 3`, `AUTO_STOP_THRESHOLD_DB = -40`. Each new completed chunk is run through `ffmpeg -af volumedetect`; `max_volume` below the threshold increments `silentChunkCount`, otherwise it is reset; at 3 consecutive silent chunks call stopRecording. It was never started in `L` (dead code), so the README promise has never been true on any tree.

A.3 Meeting mode (L:1849-2735). Menu item `🎙 Start Meeting Notes` / `⏹ Stop Meeting Notes (Nm)`. Records system audio (BlackHole through a Multi-Output aggregate device) mixed with the default microphone (`amix inputs=2:duration=longest:dropout_transition=0`) into a raw 16 kHz mono s16le file; windows of `MEETING_CHUNK_SECONDS = 8` s with `MEETING_OVERLAP_SECONDS = 4` s of reused audio are sliced out of the growing file every `MEETING_TRANSCRIBE_POLL_SECONDS = 2` s, one at a time (whisper on Metal deadlocks when concurrent), 60 s watchdog per window, language `auto`; `stripOverlap(prev, curr)` removes the duplicated overlap by searching for the last K = 6 down to 3 words of the previous window in the first `max(8, 60 percent)` words of the next and cutting through the match; hallucinations and bracketed noise are dropped; a notepad window (380 x 500, tabs "My Notes" and "Live Transcript", Stop and Save button, timer) shows the live transcript; stop flushes the last window if at least 1 s remains, then saves `~/.local-whisper/meetings/YYYY-MM-DD-HHMM.md` with `# Meeting Notes - <date>`, `## My Notes`, `## Transcript` (`[m:ss] text` blocks), and an Ollama summary section when refine is on and the transcript exceeds 100 characters. macOS specific parts to DROP: BlackHole, the aggregate-audio Swift helper, `default-uid`/`set-default` output switching and its stranded-output recovery, the WebKit notepad. Linux equivalent if wanted: record `<sink>.monitor` (`pw-record --target <sink> -P stream.capture.sink=true`) mixed with the microphone, no output switching, a GTK window for the notepad.

A.4 Partial transcription (L:1193-1260): disabled in L (`L:1642`), absent in M. Skip.

A.5 `preferred_langs` (L:226-235), `Settings...` status overlay (L:1027-1039), undo (`lastInsertedText`): removed upstream. Skip.

## Appendix B. Upstream behaviours worth knowing

1. The post-processing quirks of section 7.1 are intentional parity targets; do not "fix" them in the first version. A later optional improvement is allowed behind a setting.
2. `README@M` says the local model path uses `--carry-initial-prompt`; the code does not pass it (M:2031-2036).
3. The README says the overlay shows partial text while recording; it does not (text is empty while recording).
4. `getModelName` returns `medium` when the saved model file is missing, so a stale `model` file silently selects `medium`.
5. A segment with a failed concat or a non-zero whisper exit completes with empty text and the dictation continues; a total failure ends with the overlay hidden and nothing inserted, with no notification (except the whisper launch failure notification).
6. `hs.notify` messages and the overlay text `Микрофон недоступен` are the only user-visible errors on the capture side.

## Appendix C. Golden vectors (generated by running the upstream Lua through liblua5.3)

Produced on 2026-12-10 by loading the functions of `6321b2c` (`M:120-128`, `M:362-412`, `M:624-635`, `M:459-496`) into the system `liblua5.3` through ctypes (ARCHITECTURE section 9 gives the harness). The Linux functions must reproduce these exactly. `[` `]` delimit the string; `->` is the result.

postProcess (app id is `nil` unless stated):

| Input | Result |
|---|---|
| `Um, so I think, uh, we should ship it on Friday.` | `[, so I think, , we should ship it on Friday.]` |
| `hello world` | `[Hello world]` |
| `hello world` with `com.apple.Terminal` (a no-capitalise app) | `[hello world]` |
| `  hmm  well, like, it works  ` | `[Well, it works]` |
| `привет мир` | `[привет мир]` |
| `um` | `[]` |
| `Hmmm okay` | `[Okay]` |
| `umbrella and uhura` | `[Umbrella and uhura]` |
| `so, like, you know` | `[So, you know]` |
| `Like, wow` | `[Wow]` |
| `the album is great` | `[The album is great]` |
| `Um.` | `[.]` |
| `hello   world` + newline + `new line` | `[Hello world new line]` |
| `um_x and (um) and um-` | `[_x and () and -]` |
| `ум это uh по-русски` | `[ум это по-русски]` |

isHallucination: true for `You`, `Thank you.`, `thank you!`, `Thank you for watching`, `(applause)`, `[BLANK_AUDIO]`, `[Music]`, `(смех)`, `Thanks for watching!!`, `you.`, `Bye.`, `see you.`, `(a) b (c)`, `the end`, `THE END.`, `Subscribe`; false for `Hello`, the empty string, a single space, `Продолжение следует...`, `Дякую за перегляд!`, `[ foo ] bar`.

normalizeText: `"  a   b \n c  "` gives `[a b c]`; empty gives `[]`.

joinApiText on decoded JSON: segments `[" Hello wor", "ld. How are", " you?"]` give `[ Hello world. How are you?]` (the leading space is kept; later steps trim); `{segments: [], text: "a\nb\r\nc"}` gives `[abc]`; `{text: "no segments\n"}` gives `[no segments]`; segments `[{text:"x"}, {notext:1}, {text:"y"}]` with `text:"zzz"` give `[xy]`.

splitAtSilence with `maxSecs = 55`, lookback 8, `N` chunks named c1..cN, RMS 1000 unless listed. Result as `count[first..last]` groups, then the log lines.

| Case | Groups | Log lines |
|---|---|---|
| N=120, all 1000 | `55[c1..c55] 55[c56..c110] 10[c111..c120]` | `seg ends at chunk 55 (RMS=1000, hard=55)`, `... 110 (RMS=1000, hard=110)` |
| N=120, c50=100 | `50[c1..c50] 55[c51..c105] 15[c106..c120]` | `... 50 (RMS=100, hard=55)`, `... 105 (RMS=1000, hard=105)` |
| N=120, c50=450, c53=300 | `53[c1..c53] 55[c54..c108] 12[c109..c120]` | `... 53 (RMS=300, hard=55)`, `... 108 (RMS=1000, hard=108)` |
| N=120, c40=10 (outside the window) | `55[c1..c55] 55[c56..c110] 10[c111..c120]` | as the first row |
| N=55 | `55[c1..c55]` | none |
| N=56 | `55[c1..c55] 1[c56..c56]` | `... 55 (RMS=1000, hard=55)` |
| N=60, c30=5 (before halfway) | `55[c1..c55] 5[c56..c60]` | `... 55 (RMS=1000, hard=55)` |
| N=200, c52=50, c107=20, c160=1 | `52[c1..c52] 55[c53..c107] 53[c108..c160] 40[c161..c200]` | `... 52 (RMS=50, hard=55)`, `... 107 (RMS=20, hard=107)`, `... 160 (RMS=1, hard=162)` |
| N=30, maxSecs=20, lookback 8, c15=10 | `15[c1..c15] 15[c16..c30]` | `... 15 (RMS=10, hard=20)` |
| N=120, c50=100, c49=100 (tie) | `50[c1..c50] 55[c51..c105] 15[c106..c120]` | `... 50 (RMS=100, hard=55)`, `... 105 (RMS=1000, hard=105)` |
| N=120, every chunk 500 except c52=400, c51=350 | `51[c1..c51] 55[c52..c106] 14[c107..c120]` | `... 51 (RMS=350, hard=55)`, `... 106 (RMS=500, hard=106)` |

Full log line is `split: seg ends at chunk <j> (RMS=<floor rms>, hard=<hardEnd>)`.

Test audio with expected text and the transcripts the local server produced is in ARCHITECTURE.md section 8.
