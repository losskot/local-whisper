# local-whisper for Linux

Hold a key, speak, release: the speech is transcribed by a whisper.cpp server (or a local model) and inserted at the cursor. This is the Linux port of the macOS Hammerspoon app in `hammerspoon/init.lua`; behaviour follows `docs/SPEC.md`, the design is in `docs/ARCHITECTURE.md`.

Parts:

| Part | What it is |
|---|---|
| daemon | `python3 -m localwhisper`, run by the systemd user unit `local-whisper.service`. Reads the keyboards through evdev, records, transcribes, inserts. Works with no UI at all. |
| GNOME Shell extension | `extension/local-whisper@local`: top-bar icon and menu, recording overlay, clipboard and key injection, focused-window information. Loaded after one logout and login. |
| GTK3 fallback UI | `ui_gtk3`: tray icon and overlay. The daemon starts it when no Shell extension has connected 10 seconds after start. |
| `lwctl` | `bin/lwctl`, command line of the running daemon. |

The daemon and its UIs talk newline-delimited JSON over `$XDG_RUNTIME_DIR/local-whisper/ui.sock`.

## Requirements

Ubuntu with GNOME Shell 50 on Wayland (the extension's `metadata.json` lists shell version 50 only), Python 3.11 or newer (only 3.14.4 has been run) with the system `python3-evdev` and `python3-gi` (no pip, no virtualenv), a user in the `input` group, and a whisper.cpp server that answers `POST /inference`.

Programs used when present: `pw-record` (else `ffmpeg -f pulse`), `pw-play`, `wpctl`, `pw-dump`, `wl-copy` and `xclip`, `ydotool` with a running `ydotoold`, `notify-send`, `gnome-extensions`. The GTK3 fallback needs `gir1.2-gtk-3.0` and `gir1.2-ayatanaappindicator3-0.1`. `install.sh` prints which of these it found.

## What was verified on this machine

The machine: Ubuntu 26.04.1, GNOME Shell 50.1, Wayland, Python 3.14.4, PipeWire 1.6.2, ffmpeg 8.0.1, a whisper.cpp server with `large-v3-turbo` on `127.0.0.1:8003` behind an archive proxy on `127.0.0.1:8002`.

Verified by tests (`cd linux && python3 -m pytest -q`): the text and WAV logic against the original Lua; the whole pipeline from a WAV file to inserted text against the server on port 8003 (English, Russian, Ukrainian, silence, a 75 second file); the recorder against a virtual PipeWire microphone (`-m pipewire`); the daemon, its socket protocol and `lwctl`; the GTK3 fallback under Xvfb (`-m xvfb`); the extension's overlay and menu inside a nested headless GNOME Shell 50.1 on its own bus (`-m nested`); the installer scripts against a temporary home with a stub `systemctl`; the voice trigger against the real openWakeWord model (`LW_TEST_WAKE_VENV=<venv built by tools/wake-setup.sh> python3 -m pytest -m wake`, skipped without it).

Not verified: a hold on the real keyboard, paste into real applications and terminals under the `us` and `ua` layouts, the extension in the live session, and coexistence with VocaLinux. Those are the human checks in `docs/MORNING_CHECKLIST.md`.

## Install

```
cd ~/Documents/code/local-whisper/linux
./install.sh
```

`install.sh` creates `~/.local-whisper` and `~/.local/state/local-whisper`, writes `api.json`, `model` (`API`) and a seeded `prompt` only when absent, installs the unit into `~/.config/systemd/user` with the path of this directory filled in, symlinks the extension into `~/.local/share/gnome-shell/extensions` and `bin/lwctl` into `~/.local/bin`, reloads the systemd user manager, and prints the steps that need a person. A second run changes nothing. Every path derives from `$HOME`; `XDG_*` and `LW_*` variables are ignored.

| Option | Effect |
|---|---|
| none | files and `daemon-reload`; if the running Shell already lists the extension, `gnome-extensions enable` is run. The unit is neither enabled nor started. |
| `--enable` | also `systemctl --user enable` (start at every login) and `systemctl --user start`. |
| `--no-start` | no `gnome-extensions` call and the unit is not started; `systemctl --user daemon-reload` still runs, and with `--enable` the unit is enabled. |

It never stops or changes VocaLinux, never restarts GNOME Shell, never writes dconf or gsettings, never uses sudo.

Start by hand: `systemctl --user start local-whisper`. After pulling new code: `systemctl --user restart local-whisper`. A changed extension needs a logout and login. `./uninstall.sh` stops and disables the unit, removes the unit and the two symlinks, and keeps `~/.local-whisper`.

On Wayland a new extension is not discovered by a running Shell. Log out and in once, then `gnome-extensions enable local-whisper@local`. Until then the GTK3 fallback provides the tray icon and the overlay, and insertion goes through `wl-copy` or `xclip` plus `ydotool`.

## Trigger key

The trigger is a setting, read at daemon start from `~/.local-whisper/trigger`. The default is `rightctrl`.

```
echo leftalt > ~/.local-whisper/trigger        # or rightalt, rightctrl, rightmeta, leftctrl, ...
systemctl --user restart local-whisper
lwctl status                                    # "trigger": the key the running daemon reacts to
lwctl get trigger                               # what the file says now, whether or not the daemon was restarted
```

Names: `leftctrl rightctrl leftalt rightalt leftmeta rightmeta leftshift rightshift`, and any evdev key name in lower case without the `KEY_` prefix (`f9`, `capslock`). Join keys with `+` for a combo that needs every key held: `leftctrl+leftalt`. A wrong name logs `trigger: invalid trigger`, posts the notification `ERROR: Invalid TRIGGER_KEY: <value>` (the Mac app posts it and stops; here the daemon carries on) and the default is used.

The right-hand key of a pair does not trigger a left-hand setting. The daemon reads every keyboard device passively and never grabs one, so it works while VocaLinux holds the physical keyboards (it then reads VocaLinux's `(vocalinux)` clones). Devices named `ydotoold virtual device` are ignored.

Chord guard: when a key other than a modifier goes down within 350 ms after the trigger, the recording is cancelled and the trigger is ignored until released (so Alt+Tab or Ctrl+C do not record). `chord_guard_ms` in `api.json` changes it; 0 turns it off. Modifier keys do not cancel: with `leftalt` the layout switch Alt+Shift starts a recording, which is skipped when it is shorter than about one second. `rightmeta` is the Super key: GNOME opens the Overview when it is held for a second.

`python3 -m localwhisper.hotkey --list` shows the keyboards the daemon would read and `--state` the keys held now; both are read-only and print no key events.

## Settings files

Everything lives in `~/.local-whisper/` and is read when needed, so an edit applies to the next dictation (the trigger and `api.json` provider list are the exceptions noted below). Formats match the Mac app.

| File | Format | Default | Notes |
|---|---|---|---|
| `lang` | `en`, `ru`, `uk` or `auto` | `en` | anything else reads as `en` |
| `model` | `API` or the name of a `ggml-<name>.bin` in `~/models/whisper` or `~/whisper.cpp/models` | `API` (written by the installer; a missing file reads as `medium`) | `API` uses the provider chain below |
| `output` | `paste`, `type`, `copy` | `paste` | `type` is best effort, see limits |
| `enter` | `on` or `off` | `off` | press Return after inserting |
| `mic` | PipeWire `node.name`, may be empty | empty | empty or an absent device means the system default; the daemon never changes the system default |
| `prompt` | free text | seeded sample | a writing sample in the languages you mix, not an instruction; added to every request |
| `trigger` | key names joined by `+` | `rightctrl` | read at start |
| `api.json` | provider list, next section | written by the installer | invalid content logs `api: invalid api.json` and the defaults apply |
| `azure.json` | `{"endpoint", "deployment", "apiKey"}` | absent | optional cloud step; keep it mode 600 |
| `recent.json` | array of `{text, time, inserted, app}`, newest first, at most 10 | absent | written after every insertion; the menu re-pastes from it |
| `focus_check` | `title`, `window`, `off` | `title` | what counts as "focus moved" before insertion; `window` ignores the window title |
| `sounds` | `off` turns sounds off | on | |
| `paste_rules` | lines `<app id or prefix*> <ctrl+v \| ctrl+shift+v \| shift+insert \| default> [delay_ms]` | absent | `#` starts a comment |
| `no_capitalize` | one app id per line | absent | apps whose text keeps its first letter as spoken |
| `hallucinations.txt` | one phrase per line | absent | extra phrases dropped as noise |
| `actions.py` | Python hooks, see Voice commands | absent | reloaded when its modification time changes |
| `wake`, `wake-model` | `on`/`off`, `hey_mycroft`, `hey_jarvis`, `hey_rhasspy` | off, `hey_mycroft` | the voice trigger, see Voice trigger; the menu items write them and are disabled until `tools/wake-setup.sh` has run |
| `voice-archive/` | one directory per recording | created at start | chunks of every recording; nothing deletes them |

Log: `~/.local/state/local-whisper/whisper-dictate.log`, lines `[HH:MM:SS] message`, mode 0600 in a 0700 directory. At 5 MB it moves to `whisper-dictate.log.1` (one older file is kept). The journal (`journalctl --user -u local-whisper`) gets only the daemon's start, stop and error lines and tracebacks; what was dictated and window titles stay in the file. The settings and log directories can be redirected with `LW_HOME`, `LW_STATE_DIR` and `LW_RUNTIME_DIR`, which the tests do.

## Providers

With `model` set to `API` a dictation goes through a chain: the `providers` list in order, then Azure when `azure.json` is valid, then the local fallback. The first entry is probed at its `health_url` when the key goes down (2 seconds); if it does not answer, the dictation starts on the next step. A failing request moves the rest of that dictation one step down, after a request that got HTTP 429, 5xx, a timeout or a network error was retried twice with backoff. The local fallback is `whisper-cli` when one is found (`local.whisper_cli`, `~/whisper.cpp/build/bin/whisper-cli`, or `PATH`), otherwise the server at `local.server_url`. This machine has no `whisper-cli`.

`api.json` as the installer writes it:

```json
{
  "providers": [
    {"kind": "whispercpp", "url": "http://127.0.0.1:8002/inference", "health_url": "http://127.0.0.1:8002/health"}
  ],
  "local": {"whisper_cli": null, "models_dir": null,
            "server_url": "http://127.0.0.1:8003/inference", "fallback_model": "large-v3-turbo"},
  "chord_guard_ms": 350
}
```

`kind` is `whispercpp` (a server with `POST /inference`) or `openai` (any server with an OpenAI-style `/v1/audio/transcriptions` URL; optional `api_key_file` with the key, mode 600, and `model`). The provider list is read at each dictation.

Port 8002 or 8003: 8002 is an archiving proxy in front of the whisper server. It records every request, and the back-end order in its environment file starts with `elevenlabs` and `openai`, so audio sent there can leave this machine depending on that proxy's configuration. It is the default because VocaLinux and the Mac app use the same endpoint and because the proxy normalises quiet audio. Port 8003 is the bare local server: nothing is archived and nothing leaves the machine. To keep audio local, put `http://127.0.0.1:8003/inference` and `http://127.0.0.1:8003/health` in `url` and `health_url`. The tests and `lwctl feed` examples use 8003 only.

## Voice trigger

Optional hands-free start, off by default. A small classifier (openWakeWord, onnx backend) listens for one phrase, `hey mycroft` by default, and starts a dictation exactly as the trigger key does; transcription is unchanged and goes to whichever model is selected. Tapping the trigger key ends a voice-started dictation. Otherwise it ends itself: 8 s of silence after speech, 12 s when nobody starts talking, 10 min at most; none of these applies while the dictation is pinned from the overlay.

Setup, once (needs the network, about 400 MB, nothing outside the venv is touched):

```
./tools/wake-setup.sh
```

It builds `~/.local-whisper/wake-venv` (numpy and onnxruntime live only there; the daemon stays standard library) and downloads the three pretrained models. openWakeWord is installed without its dependencies because release 0.6.0 requires `tflite-runtime` on Linux, which has no wheel for current Python; the onnx backend does not need it. `LW_WAKE_PYTHON` picks the interpreter, `LW_WAKE_VENV` or `LW_HOME` move the venv (the daemon reads the same variables).

The menu items `Voice trigger` and `Wake word` read `not installed` and are disabled until the venv exists; the daemon looks again each time the menu opens, so no restart is needed. `Voice trigger` writes `wake`, `Wake word` writes `wake-model` and restarts a running listener. `lwctl status` shows `wake` with `installed`, `enabled` and `running`.

What it listens to: the pinned microphone (`mic`, else the default) through the recorder in raw mode, `python3 -m localwhisper.recorder -`, which writes the 16 kHz mono s16le stream to stdout. That stream goes into `localwhisper/wake_listener.py`, run by the venv's Python. Both processes share one process group, so one signal ends both, and if either exits the other follows within half a second; the listener also ends when the daemon is gone. Only the selected word is armed. A frame (80 ms) quieter than RMS 40 is not evaluated, and the last 13 such frames are replayed into the model when sound arrives, so the start of the phrase is not cut. The detection threshold is 0.95; a detection is delivered over the daemon's socket as the request `wake.trigger` from a thread, so the audio loop never waits for it. The log lines start with `wake:`.

It runs only on mains power (a machine without a battery counts as plugged in) and while the screen is on. Power comes from `/sys/class/power_supply`, the screen from the screensaver's `GetActive` on the session bus (`gdbus`), both looked at every 5 s while the feature is on, so the listener goes up or down up to 5 s after the change. When no screensaver answers, only the power gate applies and the log says `wake: screen state is not available`. The menu status says `ON · on battery` or `ON · paused` while it is held down. A listener that exits by itself (the microphone is gone, a model file is missing) is logged as `wake: listener exited, code=N` with the reason on the lines before it and is not restarted; toggle `Voice trigger` to try again.

Choose the word by measuring: `tools/wake-score.sh 30` records 30 s while you say the candidates and prints the peak score and the number of frames over 0.95 for each word; `tools/wake-score.sh clip.wav` scores a 16 kHz mono file. A word that holds above 0.95 for several frames in a row is reliable, a single frame is a coin flip.

Measured here with synthetic speech (Piper): `tests/audio/en_hey_mycroft.wav` scores 1.000 for `hey_mycroft` on 8 frames and at most 0.008 for the other two words, `en_hey_jarvis.wav` scores 0.999 for `hey_jarvis` on 8 frames and at most 0.002 for the others, and none of the other files in `tests/audio` scored above 0.11 for any word. Other synthetic voices differ (one `hey mycroft` clip scored 0.142), and a real voice differs again. The screensaver probe and the power gate are tested against fakes; the screen gate was not run against a live GNOME session.

## Voice commands

Without `~/.local-whisper/actions.py` dictation is inserted as spoken. To enable the example commands:

```
cp ~/Documents/code/local-whisper/linux/localwhisper/data/actions.example.py ~/.local-whisper/actions.py
```

Each command starts with `voice command`: `note <text>` appends `- <text>` to `~/whisper_notes.md`; `remind <text>` appends to `~/whisper_reminders.md`; `open app <name>` starts an application; `select all`, `copy`, `paste`, `undo` send the matching Ctrl chord; ending a dictation with `voice command cancel` discards it. A handled command inserts nothing.

The file is Python: optional `before_insert(ctx)`, a list `actions`, optional `after_insert(ctx)`. The context fields and methods are listed at the top of the example file (`ctx.text`, `ctx.set_text`, `ctx.disable_insert`, `ctx.append_to_file`, `ctx.run_shell`, `ctx.keystroke`, `ctx.notify`, ...). Hooks run in a worker thread; a hook that raises is logged and the dictation continues. The menu item Reload Actions re-reads the file at once. `docs/VOICE_COMMANDS.md` at the repository root describes the Lua version of the Mac app. Whisper often mishears command words; adding them to `prompt` helps.

## Extension and fallback UI

| | Shell extension | GTK3 fallback |
|---|---|---|
| Loaded | after one logout and login, then `gnome-extensions enable` | started by the daemon 10 s after start when no extension is connected; stopped when one connects |
| Top bar | icon (idle and red recording) and the menu | tray icon through `ubuntu-appindicators` |
| Overlay | 420 x 28 strip, 20 px under the panel, above full-screen windows, clicking it does not take focus | same strip on the X11 backend (XWayland); below full-screen windows |
| Insertion | sets the clipboard and sends the paste chord as evdev key codes through the Shell's virtual keyboard; types by key symbol in `type` mode | `wl-copy` or `xclip` for the clipboard, `ydotool key` for the chord |
| Focused window | window class, application id, pid and window id from the Shell | AT-SPI (needs `toolkit-accessibility`, already on here); without it the focus check is skipped |

The paste chord is Ctrl+V, Ctrl+Shift+V in terminals, or what `paste_rules` says; it is sent as key codes, so it does not depend on the active layout. If the focused window changed between key release and insertion, the text goes to the clipboard only, the overlay says `CLIPBOARD:` and two chimes play.

## lwctl

```
lwctl status              state, trigger, keyboards read, voice trigger, connected UI clients (JSON)
lwctl ping                pong
lwctl get lang|model|output|enter|mic|trigger
lwctl set lang ru         lang, model, output, enter, mic
lwctl cycle model         lang, model, output, enter
lwctl emergency-stop      stop recording and drop every dictation in progress
lwctl last-insert         the text inserted last
lwctl feed FILE.wav [--lang ru] [--provider whispercpp:URL] [--speed N]
```

Without a daemon `ping`, `status`, `get`, `set`, `cycle` and `emergency-stop` print `daemon not running` and exit 2. `last-insert` then reads the saved copy: it prints the text and exits 0, or prints `last-insert: nothing was inserted` and exits 1. `feed` dictates a WAV file through the real pipeline into an in-memory sink, without microphone, keyboard or desktop; offline it refuses to run unless `LW_HOME`, `LW_STATE_DIR` and `LW_RUNTIME_DIR` are all set and not empty. It does not check that they point to temporary directories, so set them to ones you can throw away.

## Known limits

- Hold-to-talk on a lone modifier is only possible through evdev. The GlobalShortcuts portal never reports the release of a modifier, and a Shell extension cannot tell left from right modifiers. The cost: any process of the `input` group can read keystrokes, which is also true of VocaLinux.
- Pasting overwrites the clipboard and does not restore it, as on the Mac.
- `type` mode is best effort. Through the extension it types by key symbol and characters the active layout cannot produce may be dropped (the text is then also put on the clipboard). Without the extension it uses `ydotool type` for ASCII, which produces US-layout characters, and a paste for anything else. `paste` is the dependable mode.
- Remote-desktop windows that sync the clipboard late need a `delay_ms` entry in `paste_rules`.
- Insertion into applications that ignore Ctrl+V needs a `paste_rules` line.
- LLM refine, meeting notes and auto-stop on silence of the Mac app are not built.
- The extension cannot be reloaded in a running Wayland session; it contains no logic beyond rendering and four injection requests, so changes to behaviour only need a daemon restart.
- A short silent recording can come back from whisper as `Thank you.` or `Продолжение следует...`; a built-in list and `hallucinations.txt` drop the known phrases, others are inserted.

## Troubleshooting

Find the line in the log (`tail -f ~/.local/state/local-whisper/whisper-dictate.log`). `...` stands for text that varies.

| Log line | Meaning and what to check |
|---|---|
| `loaded (trigger=` | Start-up finished; the line names trigger, language, output, model and microphone. |
| `hotkey: trigger=...reading ... keyboard(s)` | Keyboards opened at start. A zero count means hold-to-talk is off. |
| `hotkey: no readable keyboard device found` | No keyboard could be opened. `id -nG` must list `input` in the session that runs the daemon (log out and in after adding the group); `python3 -m localwhisper.hotkey --list`. |
| `hotkey: cannot open ... - is the user in the input group?` | Permission denied on a device; same check. |
| `hotkey: python-evdev is not installed - hold-to-talk is off` | `python3 -c 'import evdev'` fails for `/usr/bin/python3`. |
| `trigger: invalid trigger` and `trigger: ERROR: Invalid TRIGGER_KEY: ...` | The `trigger` file holds an unknown key name; the daemon used `rightctrl` and posted the same text as a notification. Fix the file and restart. |
| `hotkey: another key went down right after the trigger - treated as a shortcut, cancelled` | The chord guard fired. Expected for shortcuts; set `chord_guard_ms` to 0 in `api.json` to disable it. |
| `warmup: FAILED after ... attempts - audio device unresponsive` | The recorder never delivered audio; the overlay showed `Микрофон недоступен`. `wpctl status`; `lwctl get mic` (a pinned device that is gone reads as the default); `pw-record --rate 16000 --channels 1 --format s16 -a - \| head -c 32000 > /dev/null`. |
| `recording: ERROR - could not start the recorder` | The recorder process did not start; the line names the exception. |
| `recording: ERROR - recorder failed` | The recorder exited early; its error text follows. |
| `recording: captured ... of ... wall` | Health line after each recording: captured seconds against wall-clock seconds. Close to 100 percent plus start-up is normal; a clear shortfall means audio was lost. |
| `final: not enough chunks, skipping` | The hold was shorter than about one second; nothing was sent. |
| `REJECTED (empty or hallucination)` | The server returned an empty or known-noise text for a segment; it contributes nothing. |
| `pipeline: gen ... failed: ... - using ...` | A provider failed and the chain moved down. `connection refused`: the server is down; `request timed out`; `unexpected server response`. The same dictation continues on the next step. |
| `api: invalid api.json` | The file is not valid JSON or has a wrong field; the defaults are in use. |
| `azure: invalid azure.json - skipping cloud fallback` | Endpoint, deployment or key failed validation; Azure is treated as not configured. |
| `insert: focus moved since the key was released -- clipboard only` | The focused window changed before insertion; the text is on the clipboard. Set `focus_check` to `window` or `off` if a terminal retitles itself. |
| `insert: no backend could send the paste keys` | Neither the extension nor `ydotool` could send Ctrl+V; the text is on the clipboard. `systemctl --user status ydotool`; `ydotool` needs `/dev/uinput`. |
| `insert: ... failed (...) - skipped for ...` | A backend failed and is skipped for 30 s; the next one is used. |
| `focus: AT-SPI unavailable (...)` | Without the extension the accessibility bus is the only source of focus information, and it did not answer (the text in brackets says how the lookup helper process ended, for example `was killed by SIGABRT`). The focus check is skipped and the text is pasted. The line appears once per outage; the lookup is tried again after 2 s, then 4 s, up to every 60 s, and `focus: AT-SPI available again` marks the end. |
| `ui: no Shell extension after ... started the GTK fallback UI` | Expected until the extension is enabled after a login. `lwctl status` lists the connected clients. |
| `daemon: another daemon is already running - exiting` | A second instance; `systemctl --user status local-whisper`. |
| `wake: venv missing at ...` | The voice trigger is on but `tools/wake-setup.sh` has not been run (or `LW_WAKE_VENV` points elsewhere). |
| `wake: on battery, listener stays down` and `wake: the screen is off, listener stays down` | The power and screen gates; the listener starts by itself when they open. |
| `wake: listener exited, code=` | The listener or its capture ended. The lines before it say why (`wake: cannot load ...`, `wake: recorder: ...`). Toggle `Voice trigger` in the menu to start it again. |
| `wake: detected, starting dictation` and `wake: detection ignored, a dictation is already running` | A phrase was heard and started a dictation, or was heard while one was running. |
| `wake: N.Ns of silence, stopping`, `wake: nothing was said within 12s, stopping` | The silence watch ended a voice-started dictation. |
| `actions: could not load config` | `actions.py` has an error; hooks are off until it is fixed. |

If the unit fails to start: `journalctl --user -u local-whisper -n 50`.

## Moving from VocaLinux

The owner's VocaLinux config (`~/.config/vocalinux/config.json`) points to the same server. Its `shortcuts` section has `mode` set to `push_to_talk` and `toggle_recognition` set to `left_alt+left_alt`; it has no key that names the push-to-talk key, so left Alt is an inference:

| VocaLinux | local-whisper |
|---|---|
| `remote_api_url` `http://127.0.0.1:8002`, endpoint `/inference` | the default `api.json` |
| `language` `auto` | `echo auto > ~/.local-whisper/lang` |
| `shortcuts.mode` `push_to_talk`, `shortcuts.toggle_recognition` `left_alt+left_alt` | `echo leftalt > ~/.local-whisper/trigger`, then restart the unit (left Alt is the inference above; check it in VocaLinux's settings) |
| `append_trailing_space` | not done; the text is inserted as transcribed |

Both programs read the keyboard, so for the first tests stop one of them. The exact commands to switch to local-whisper and back are in `docs/MORNING_CHECKLIST.md`; the installer does not touch VocaLinux.
