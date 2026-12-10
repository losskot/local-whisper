# local-whisper for Linux: architecture decision and testing approach

Status: analyst output, 2026-12-10. Target machine: Ubuntu 26.04.1, GNOME Shell 50.1, Wayland, PipeWire 1.6.2, Python 3.14.4, user `vitaliy` in group `input`. Behaviour to reproduce is in SPEC.md; the ordered work is in PLAN.md.

## 1. Decision in one page

Stack: a Python 3 daemon (`localwhisper`, standard library plus system PyGObject and python-evdev, no virtualenv, no pip installs) that owns every behaviour of SPEC.md, talks newline-delimited JSON over a Unix socket to thin UI clients, and runs as a systemd user service. The primary UI client is a small GNOME Shell extension in GJS (top-bar icon and menu, overlay strip, clipboard, paste keystrokes, focused-window information). A GTK3 Python client (tray icon through AyatanaAppIndicator3 plus an XWayland overlay) is the fallback when the extension is not loaded, and the daemon also works with no UI at all (hotkey, recording, transcription, insertion through ydotool, sounds, notifications).

Why this and not the alternatives:

- Hold-to-talk on a lone modifier is only available from evdev here. The two compositor-level routes were tried in a nested GNOME Shell 50.1 and do not provide it (section 3.2).
- Text insertion and focus information belong inside the compositor on Wayland. Mutter has no virtual-keyboard protocol for `wtype` and the portal route prompts and is the thing the owner's previous tool kept breaking on, so the extension does clipboard plus key injection and the daemon keeps ydotool as a working fallback (sections 3.3, 3.7).
- A Shell extension cannot be reloaded or even discovered without a new login on Wayland (verified), so it is kept thin and protocol-versioned, and everything that changes often lives in the daemon, which restarts in one second.
- Python is the one candidate that has PyGObject, evdev, pytest 9 and asyncio on this machine already, so the core is unit-testable without audio hardware, a compositor or a network. GJS has no evdev binding or test runner; there is no Rust or Go toolchain; Node has no evdev binding either. AGENTS.md says "No Python anywhere" for the Mac project; that sentence describes the Hammerspoon stack and does not bind this port.

Blocker status: none for the headless core, recording and the daemon. One human step is unavoidable: the extension is loaded only after the owner logs out and in once (section 3.9). Until then the fallback UI and the ydotool path carry the app.

## 2. Verified facts about this machine

Facts below were observed on 2026-12-10 by read-only probes or by tests inside an isolated nested session (section 9.3). "Source" says how.

| Fact | Source |
|---|---|
| `gnome-shell 50.1`, `XDG_SESSION_TYPE=wayland`, `gjs 1.88.0`, Xwayland running on `:0` | `gnome-shell --version`, `pgrep -a Xwayland` |
| `ubuntu-appindicators` enabled, `org.kde.StatusNotifierWatcher` on the bus; also enabled: `ubuntu-dock`, `tiling-assistant`, `ding`, `apu-mode@localrnd` | `gnome-extensions list --enabled`, bus introspection |
| gjs loads Gtk 4.0, Adw 1, Gdk 4.0, Soup 3.0, Gst 1.0, Notify 0.7, AyatanaAppIndicator3 0.1; no Libei, Xdp, GtkLayerShell | `gjs -c "imports.gi.versions..."` |
| Python 3.14.4 with gi 3.56.2, evdev 1.9.3, dbus-python, jeepney, dasbus, numpy, requests, pytest 9.0.2; no pytest-asyncio, no aiohttp, no dbus_next | `python3 -c import` |
| python gi can load Gtk 3.0, AyatanaAppIndicator3 0.1, Notify, Atspi, Soup 3.0 (Gtk 3 and 4 cannot share a process) | `gi.require_version` |
| `/dev/input/event*` keyboards are `crw-rw---- root:input`, user is in `input` (gid 995); keyboards expose KEY_LEFTCTRL 29, RIGHTCTRL 97, RIGHTALT 100, RIGHTMETA 126 | `ls -l`, `id`, python-evdev capability query (no events read) |
| VocaLinux is running and has created uinput clones named `(vocalinux)` (event15, event18), which suggests it grabs the physical keyboards; ydotoold has its own virtual device (event16) | `evdev.list_devices()` names |
| `/dev/uinput` has an ACL for `vitaliy`; `ydotoold` user service active, socket `/run/user/1000/.ydotool_socket` | `ls -l`, `systemctl --user` |
| `gsettings org.gnome.desktop.input-sources sources` is `[('xkb','us'),('xkb','ua')]`, `grp:alt_shift_toggle`; `toolkit-accessibility` is `true` | `gsettings get` |
| AT-SPI returns the active window and its application in 0.11 s (25 applications on the bus) | python `Atspi.get_desktop(0)` walk |
| Portals: RemoteDesktop v2, GlobalShortcuts v1, Clipboard v1, InputCapture v1, Settings v2, Notification v1; `org.gnome.Shell.Introspect` and `.Screenshot` answer only allow-listed senders (read from the Shell 50.1 JS, not exercised) | `busctl --user get-property ... version`, extracted shell JS |
| PipeWire 1.6.2 with pipewire-pulse; `pactl` and `parec` are not installed; `wpctl`, `pw-dump`, `pw-cli`, `pw-record`, `pw-play`, `pw-link` are; `ffmpeg 8.0.1` has `-f pulse` and no `-f pipewire` | tool runs |
| Real input device is `AB13X Headset Adapter Mono` (USB), default source; the sink monitor sources exist and are listed by `ffmpeg -sources pulse` | `ffmpeg -hide_banner -sources pulse`, `pw-dump` |
| Servers: whisper.cpp server on 127.0.0.1:8003 (large-v3-turbo, `-t 8 -ml 10000 --convert`, no VAD) behind an archive proxy on 0.0.0.0:8002 (loudness normalisation, hallucination filter, request archive, configurable back-end order that can include cloud back ends); several llama-servers on other local ports | `GET /v1/models`, service units and env files (read only) |
| This machine's address is 192.168.0.13, which is the LAN address the Mac config points to (`API.URL`) | `hostname -I` |
| Models: `~/models/whisper/ggml-large-v3-turbo.bin`, `ggml-large-v3.bin` (and a `.save` copy); no `whisper-cli`, no Ollama, no `bd`, no cargo or go | `ls`, `which` |
| Machine: 32 cores, 121 GB RAM, no NVIDIA GPU (the server uses Vulkan) | `nproc`, `free`, service env comment |

## 3. Decisions with evidence

### 3.1 Language and process model

Single asyncio process. Why asyncio and not GLib: the algorithms of SPEC.md section 5 are callback and timer graphs (Hammerspoon `hs.task` and `hs.timer`); coroutines express them more directly, and python-evdev, `asyncio.create_subprocess_exec` and `asyncio.start_unix_server` need no extra loop. D-Bus is avoided inside the daemon (section 3.10), so no GLib loop is needed in the core. The GTK3 fallback UI is its own process with its own GLib loop.

Standard library only for the core (HTTP through `http.client` in worker threads, WAV through `wave` and `struct`, JSON, `re`, `asyncio`). Optional imports guarded: `evdev` (hotkey), `gi` (GTK fallback UI, notifications, Gio app launching, AT-SPI).

### 3.2 Global push-to-talk on a lone modifier: evdev

Options tested or researched:

| Option | Result |
|---|---|
| XDG GlobalShortcuts portal (xdg-desktop-portal-gnome) | VERIFIED in the nested shell: a grab on `Control_R`, `Alt_R` or `Shift_R` fires `accelerator-activated` once on press and never reports the release; the focused client sees only the release (the press is swallowed); `Super_R` cannot be grabbed (returns 0). A normal combo such as `<Control>F9` fires both Activated and Deactivated. So hold-to-talk on a lone modifier is not possible; combos with a regular key are. Source reading: `globalshortcuts.c` maps CTRL, SHIFT, ALT, NUM and LOGO and grabs through Shell `GrabAccelerators` with TRIGGER_RELEASE. The portal spec says nothing about modifier-only triggers. |
| Shell extension `global.stage` `captured-event` | VERIFIED: a lone modifier arrives only as `KEY_STATE` (type 28) with `get_key_state()` `[4,0,0]` on press and `[0,0,0]` on release, key code and symbol 0, so Left and Right Ctrl are indistinguishable; no `KEY_PRESS` or `KEY_RELEASE` is seen for any key while a Wayland client has focus. Also: a 1 s Super_R hold opened the Overview. Unusable for a specific physical key. |
| Compositor custom keybinding calling a CLI (what Handy, voxtype and others tell GNOME users to do) | Fires on press only; there is no release binding on GNOME. Fine for toggle, not for hold. |
| keyd or another root remapper (r/Fedora speakwrite does this for double-tap Ctrl) | Needs root, a system service and a config edit; solves a different problem. |
| evdev on `/dev/input/event*` | VERIFIED feasible: keyboards are readable by group `input`, and the owner is in it. Gives press and release for any physical key, left and right distinct, independent of focus and compositor. Trade-off: any process in the group can read every keystroke (voxtype's README says so, recommends compositor keybindings, and keeps evdev only as a fallback for desktops where no keybinding can run its command; the Handy write-up for GNOME binds a custom shortcut in toggle mode, and the nested-shell tests above show why a hold cannot be built on GNOME's accelerator route); a Reddit commenter in r/Ubuntu (1xvsah3) calls an evdev fallback "a ticking permissions nightmare", while the author of that thread uses evdev only for mouse side buttons and the portal for the keyboard, which does not work for the lone-modifier case. |

Decision: evdev, passive reads only (never `EVIOCGRAB`), all keyboard devices, union of held keys. VocaLinux grabs the physical keyboards and re-emits through uinput clones named `(vocalinux)`; because the daemon reads every keyboard device, including those clones, it works whether or not VocaLinux is running. Devices named like `ydotoold virtual device` are skipped. The owner already runs a tool that reads `/dev/input`, so the exposure is not new.

The daemon cannot be tested against a real device unattended: creating a uinput keyboard would register a new keyboard in the live compositor, which the safety rules forbid. The hotkey module is split into a pure state machine (testable) and a thin device reader (listing and `active_keys()` are read-only and can be run live); the first real hold test is a human check.

### 3.3 Text insertion at the cursor

| Option | Evidence | Verdict |
|---|---|---|
| `wtype` | Mutter does not implement `zwp_virtual_keyboard_v1`: "Compositor does not support the virtual keyboard protocol" (atx/wtype issue 45; askubuntu 1524311; Handy and OSTT troubleshooting pages; vibetyper blog "does not work on GNOME") | rejected |
| `xdotool` | XWayland windows only | rejected |
| `ydotool type` | Works below the compositor through uinput; the user's daemon already runs. But it types by US-layout key codes: ydotool issue 249 (non-ASCII "nothing is outputted"), VocaLinux issue 164 and TuxTalk issue 8 (wrong characters on non-US layouts), hyprwhspr docs (direct typing only for layouts that keep ASCII where US QWERTY does) | rejected for text (Cyrillic would not arrive); keep only for key chords |
| Clipboard plus synthetic paste chord | The pattern used by voxtral-dictate (r/gnome 1uy9x9v: "pasted at your cursor") and by hyprwhspr's paste mode. Caveats from the same sources: it clobbers the clipboard (the Mac does too and chooses not to restore, M:1639-1641) and terminals need Ctrl+Shift+V; hyprwhspr documents that on non-Latin layouts they switch to a Latin input source for the chord | chosen |
| Portal RemoteDesktop (`NotifyKeyboardKeycode`, restore token) | This is what VocaLinux and "wayland-push-to-talk-fix" use. r/Ubuntu 1tqpi9j: after the upgrade to 26.04 the same workaround shows an "Allow Remote Interactions" popup. Docs: `persist_mode=2` plus a stored restore token lets `Start` skip the dialog if the stored data is still valid, but each Start returns a new single-use token that must be stored, and a failed restore prompts (UNVERIFIED, source reading). The owner is "fed up with glitches" of this tool | not used in v1; documented as a possible later backend |
| IBus engine (`commit_text`) | VocaLinux's primary path. VocaLinux issue 481: on GNOME/Mutter Wayland "IBus text injection is a silent no-op: `commit_text()` reports success ... the text never reaches the focused application" | rejected |
| Shell extension: `St.Clipboard` plus `Clutter.VirtualInputDevice` | VERIFIED in the nested session: `St.Clipboard` set/get round-trips Cyrillic; a virtual keyboard from `seat.create_virtual_device(KEYBOARD_DEVICE)` delivered Ctrl+V and the Gtk entry received the Cyrillic text; Shift+Insert also pasted; Ctrl+Shift+V arrived with state 0x5 but a GTK4 `Entry` does not bind it (terminals do) | chosen primary |

Design: insertion backends are tried in this order, each with a 2 s timeout and a health flag:

1. `shell`: the extension sets CLIPBOARD and PRIMARY and sends the chord as evdev key codes (29 Ctrl, 42 Shift, 47 V, 110 Insert, 28 Return) through its virtual keyboard. Key codes, not key symbols: they reproduce what a physical key sends under any layout, and the owner has `us` and `ua` layouts with `Alt+Shift` toggling. The probe verified `notify_keyval`; `notify_key` with evdev codes is UNVERIFIED and is an acceptance item of the extension task. Terminal detection uses the focused window class (SPEC 7.3).
2. `ydotool` plus a clipboard writer: `wl-copy` (works on GNOME through a transient focus surface; flicker or failure is possible, UNVERIFIED here) or `xclip -selection clipboard` through the XWayland clipboard bridge (installed; no focus needed, UNVERIFIED), then `ydotool key 29:1 47:1 47:0 29:0` (or with Shift for terminals). The first working clipboard writer is remembered.
3. clipboard only: set the clipboard, notify "Copied - paste manually". This is also the `copy` output mode.

`type` mode: through the extension's virtual keyboard by key symbol (`Clutter.unicode_to_keysym`); characters the active layout cannot produce may be dropped (UNVERIFIED for Cyrillic; the Mac README documents the same limitation). Without the extension, `type` falls back to `ydotool type` for ASCII and to clipboard paste for text containing non-ASCII.

### 3.4 Always-on-top overlay

| Option | Evidence | Verdict |
|---|---|---|
| wlr-layer-shell | Mutter does not implement it: "GNOME (Mutter) doesn't implement zwlr_layer_shell_v1, so an overlay HUD doesn't show at all" (anomalyco/rune issue 20); hyprwhspr docs ("GNOME on Wayland lacks layer-shell, so feedback uses notifications"); GNOME Discourse "Any way to set window always on top programmatically": no Wayland API, a GNOME team member points a developer at a Shell extension; `gtk4-layer-shell` typelib not present here | rejected |
| Plain GTK window | Wayland clients cannot choose position or stacking | rejected as primary |
| GTK window forced to the X11 backend (XWayland) | Position and `_NET_WM_STATE_ABOVE` honoured; stays below a fullscreen window; Xwayland is running here. UNVERIFIED headless; Xvfb and Xephyr exist for rendering tests | fallback |
| Shell extension St actor added with `Main.layoutManager.addTopChrome(actor, {trackFullscreen:false, affectsStruts:false})` | VERIFIED in the nested shell (screenshots `shot3/4_fullscreen.png`): stays visible over a fullscreen Gtk window while the panel and a `trackFullscreen:true` actor are hidden; reactive actors receive clicks (the test close button logged "clicked"); `reactive:false` is click-through. `affectsInputRegion` is rejected by 50.1 ("Unrecognized parameter"). hyprwhspr ships exactly this kind of overlay extension for GNOME ("always-on-top, without stealing focus") | chosen primary |

Focus-steal check (clicking the overlay must not move keyboard focus) is an acceptance item (St buttons with `can_focus:false`).

### 3.5 Top-bar icon and menu

| Option | Evidence | Verdict |
|---|---|---|
| Shell extension `PanelMenu.Button` plus `PopupMenu` | VERIFIED: icon, check items (`Ornament.CHECK`), radio dots, separators, submenu, switch item render in the nested panel (`shot5_menu.png`); the menu can be rebuilt on `open-state-changed` | chosen primary |
| StatusNotifierItem through `ubuntu-appindicators` | Present and enabled on this machine; AyatanaAppIndicator3 imports from Python 3 and gjs (GTK3 only). Works today without a re-login | fallback |

Both clients render the same JSON menu model produced by the daemon (section 5), so the menu logic exists once.

### 3.6 Audio capture

Chosen: a small recorder subprocess (`python -m localwhisper.recorder`) that reads raw PCM and cuts exact 16000-sample WAV chunks itself (SPEC 4.3). Raw source, in order: `pw-record --target <node> --rate 16000 --channels 1 --format s16 -a -` (RAW mode to stdout is advertised by `pw-record --help`), else `ffmpeg -f pulse -i <source> -ac 1 -ar 16000 -f s16le pipe:1`.

Measurements on this machine (through a virtual mic playing the 75 s test file): neither `ffmpeg -f pulse` nor `pw-record` lost samples (both span 75.046 s of sound; constant cross-correlation lag; a 20 s 1 kHz tone recorded at 1000.000 Hz with zero phase residual). The Mac's 10 percent loss was a property of avfoundation, not a reason to avoid ffmpeg here. `ffmpeg -f segment` yields irregular first and last chunks (16784, then exactly 16000 each, last 8016 samples), which is why the recorder does its own cutting. First chunk file appears 0.09 to 0.12 s after launch; the first 683 samples are zeros. There is no `ffmpeg -f pipewire`. `pw-play --target <Audio/Source/Virtual node>` does not link and silently falls back to the default sink (section 9.4); always link manually.

Device selection: `mic` file holds a PipeWire `node.name` (SPEC 13.4); empty means the default source. The daemon never changes defaults.

### 3.7 Focused-application detection

| Source | Evidence | Use |
|---|---|---|
| Shell extension: `global.display.focus_window` (`get_wm_class`, `get_title`, `get_pid`, `get_gtk_application_id`, stable window id), `Shell.WindowTracker.focus_app.get_id()` | VERIFIED in the nested shell. `get_sandboxed_app_id()` was null and `focus_app.get_id()` gave `window:1` for an app without a `.desktop` file, so the class and the GTK application id are the dependable fields | primary |
| AT-SPI (`Atspi.get_desktop(0)`, active window of the focused application) | VERIFIED on the live session read-only: `toolkit-accessibility` is already true; active window found in 0.11 s. hyprwhspr uses the same route on GNOME and KDE and documents that without the accessibility bridge GNOME cannot tell terminals apart | fallback without the extension |
| `org.gnome.Shell.Introspect.GetWindows` from a normal client | Answers only allow-listed senders (the two portal back ends), per the Shell 50.1 JS (UNVERIFIED by call) | not used |
| `focused-window-dbus` and `window-calls` third-party extensions (extensions.gnome.org 5592, github ickyicky/window-calls) | Exist, expose a D-Bus call | not needed; our extension already does it |

### 3.8 System-audio capture for the optional meeting mode

`ffmpeg -hide_banner -sources pulse` lists `alsa_output...monitor` sources for both sinks on this machine; record the monitor of the default sink (`pw-record --target <sink> -P stream.capture.sink=true`, or `ffmpeg -f pulse -i <sink>.monitor`) and mix with the microphone. No output switching and no virtual driver are needed, which removes the macOS BlackHole and aggregate-device machinery (SPEC Appendix A.3). Official sources only for the `stream.capture.sink` property; the monitor listing is VERIFIED.

### 3.9 Extension lifecycle on Wayland (drives the design)

VERIFIED in the nested shell: a new extension directory is not discovered until the shell starts (`ListExtensions` omits it, `gnome-extensions enable` says "does not exist", `EnableExtension` returns false); after loading, editing the code and disabling or enabling still runs the old code; reloading with a bumped version errors "A different version was loaded previously. You need to log out". gjs.guide says the same ("Wayland sessions can not restart GNOME Shell while the user is logged in, so you must log out and log back in"), and a 2026 gist reports that GNOME 50 on Wayland no longer allows restarting the shell or reloading extensions programmatically. A r/gnome thread (1m0cgvn, title read only) is a user hitting the same wall on 24.04.

Consequences: (1) the extension has a protocol version and tolerates a newer or older daemon (handshake `proto`); (2) it contains no business logic, only rendering and four injection primitives; (3) the install step is "link the directory, log out and in once"; (4) the whole app must work without it.

### 3.10 Daemon to UI channel: Unix socket with JSON lines, not D-Bus

The Shell can export D-Bus objects (VERIFIED: `Gio.DBusExportedObject.wrapJSObject` plus `bus_own_name_on_connection`, called with `gdbus call`), and python has dasbus, dbus-python and jeepney. A socket was chosen because: the daemon core is asyncio and a D-Bus server in Python would need a GLib loop or hand-written jeepney message handling; presence of a UI is simply "a client is connected", with no name-owner races when the Shell restarts; the same protocol serves the extension, the GTK client, the `lwctl` CLI and the test harness; tests need only a socket, not a private bus. Cost: no `gdbus introspect`; mitigated by `lwctl`. The extension's socket client (`Gio.SocketClient` plus `Gio.DataInputStream.read_line_async`) is UNVERIFIED inside the Shell and is the first acceptance item of the extension task; if it fails, the fallback is a D-Bus interface with the same message set.

## 4. Process architecture

```
                 +--------------------- localwhisper daemon (asyncio, systemd user service) -------------------+
 evdev keyboards |  hotkey.py --> controller.py (state machine, SPEC 4)                                          |
 /dev/input ---> |                  |      |                                                                    |
                 |                  |      +--> recorder.py (subprocess: pw-record | ffmpeg) --> chunk_NNN.wav  |
                 |                  |                          archive dir ~/.local-whisper/voice-archive/...     |
                 |                  +--> pipeline.py (jobs, split_at_silence, dispatch) --> providers.py --HTTP--> whisper server 8002/8003, Azure, OpenAI-style
                 |                                   |                                                          |
                 |                                   +--> finish: textproc.py, actions.py, insert.py, recent.py |
                 |  uiserver.py  <--------- JSON lines over $XDG_RUNTIME_DIR/local-whisper/ui.sock ---------+     |
                 +----------------------------------------------------------------------------------+------+----+
                                                                                                    |      |
                              GNOME Shell extension (GJS): panel button, overlay, clipboard, keys, focus      |
                              GTK3 fallback client (Python): tray icon + XWayland overlay                     |
                              lwctl (CLI), test harness clients ----------------------------------------------+
```

Supervised children: the recorder subprocess, optional local `whisper-cli` subprocesses, optional wake-word listener. The daemon owns their lifetimes (terminate on emergency stop and on exit).

### 4.1 Module layout under `linux/`

```
linux/
  docs/                  SPEC.md ARCHITECTURE.md PLAN.md (this set)
  localwhisper/
    __init__.py          version
    __main__.py          entry: daemon (default), `--version`
    paths.py             all paths (home, config dir, runtime dir, archive, log, socket)
    config.py            settings files get/set/cycle, api.json, azure.json, models listing, mic listing
    log.py               "[HH:MM:SS] msg" file logger, journald mirror
    netutil.py           shared HTTP client: multipart POST, GET, retry/backoff/jitter, Retry-After, progress logging (section 7)
    textproc.py          normalize_text, post_process, is_hallucination, join_api_text, normalize_api_lang, strip_timestamps, error-message mapping
    wavutil.py           chunk listing and numeric sort, wav_rms, pure-Python concat, split_at_silence, wav writer
    providers.py         whispercpp, openai, azure, local-cli, local-server; health probe; chain with fall-down rules
    pipeline.py          Job, PipelineManager: streaming dispatch, final dispatch, finalize, pending queue, reset
    controller.py        Controller: warm-up, start/stop/emergency, timers, lock, sleep recovery, overlay model, menu actions
    recorder.py          recorder subprocess contract (READY, chunk files, CAPTURED) with pw-record, ffmpeg and file-feed sources
    hotkey.py            TriggerSpec parsing, HoldTracker (pure), EvdevReader (hot-plug, active_keys poll), chord guard
    insert.py            backends shell | ydotool | clipboard, paste rules, focus signature, enter key
    focus.py             FocusProvider: from shell client, from AT-SPI, none
    actions.py           hook loader (mtime reload), Ctx, runner (worker thread), example hooks
    recent.py            recent.json load/save, menu entries
    menu.py              menu model builder (SPEC 11), id scheme, click handler
    uiserver.py          socket server, hello/handshake, snapshots, request/response with timeouts
    sounds.py notify.py  non-blocking pw-play, notify-send (or UI notify)
    cli.py               `lwctl` and the `feed` test harness
  extension/local-whisper@local/   metadata.json extension.js (ESM) icons/ (symbolic SVG, pin-on, pin-off)
  ui_gtk3/               gtk fallback client: tray (AyatanaAppIndicator3), overlay window (X11 backend)
  bin/                   lwctl, local-whisper-daemon wrappers
  systemd/local-whisper.service
  install.sh uninstall.sh
  tests/                 unit/ oracle/ e2e/ nested/ audio/ (see section 9)
```

### 4.2 Concurrency rules

One event loop thread runs the controller, pipeline and UI server. Blocking work goes to threads: HTTP requests (`asyncio.to_thread`), hook execution (worker thread), pure-Python WAV concat and RMS for long files. Per-dictation state is carried by the `Job` object that every callback closes over, never by globals (SPEC 5.3; this is the bug class the upstream suite guards). Timers use `loop.call_later`; every timer handle is stored on its owner so it can be cancelled by emergency stop. All durations are in a `Timings` dataclass (defaults from SPEC section 3) so tests can shrink them to milliseconds.

### 4.3 Runtime paths

| Path | Purpose |
|---|---|
| `~/.local-whisper/` | settings files, `recent.json`, `azure.json`, `api.json`, `actions.py`, `prompt`, `voice-archive/` (same names as the Mac) |

Every path above can be redirected for tests with environment variables: `LW_HOME` (replaces `~/.local-whisper`), `LW_STATE_DIR` (log directory) and `LW_RUNTIME_DIR` (socket and scratch directory). Tests set all three to temporary directories so they never touch the owner's settings, archive or log.
| `~/.local/state/local-whisper/whisper-dictate.log` | the debug log |
| `$XDG_RUNTIME_DIR/local-whisper/ui.sock` | UI socket (directory mode 0700) |
| `$XDG_RUNTIME_DIR/whisper-dictate/` | scratch (concat files, payloads) |
| `~/.local/share/gnome-shell/extensions/local-whisper@local` | symlink to `linux/extension/local-whisper@local` |
| `~/.config/systemd/user/local-whisper.service` | the unit |

## 5. UI protocol (version 1)

Transport: Unix stream socket, one JSON object per line, UTF-8, at most 1 MiB per line. The daemon accepts several clients. Message field `t` is the type. Requests carry `id` (integer, unique per sender); a response is `{"t":"res","id":N,"ok":true,"result":...}` or `{"t":"res","id":N,"ok":false,"error":"..."}`. Unknown message types are ignored and logged, so versions can differ.

Handshake: the client sends `{"t":"hello","client":"shell|gtk|cli|test","proto":1,"caps":[...]}` where caps is a subset of `overlay`, `menu`, `clipboard`, `keys`, `type`, `focus`, `notify`. The daemon answers `{"t":"hello","proto":1,"daemon":"<version>"}` and then pushes the current `overlay`, `menu` and `state` snapshots. A client lacking a capability is never sent requests of that kind.

Daemon to client events:

| Event | Fields |
|---|---|
| `state` | `{"t":"state","recording":bool,"warming":bool,"locked":bool,"jobs":int,"trigger_label":"right Control"}` |
| `overlay` | `{"t":"overlay","visible":bool,"text":str,"timer":"m:ss"|"","dot":bool,"locked":bool,"pinned":bool,"pin_visible":bool,"bars":{"rec":0..1,"sub":0..1,"done":0..1,"visible":bool}}` pushed on change and once per second while recording; the client animates the dot pulse itself (SPEC 10.3) so no high-rate traffic exists |
| `menu` | `{"t":"menu","icon":"idle"|"recording","items":[Item...]}` |
| `notify` | `{"t":"notify","title":str,"body":str}` (clients with `notify`; otherwise the daemon runs `notify-send`) |

Menu `Item`: `{"id":"lang:ru","type":"item"|"header"|"separator"|"submenu","title":"RU","checked":bool,"disabled":bool,"children":[Item...]}`. Ids: `lang:<v>`, `model:<name>`, `output:<v>`, `enter:toggle`, `mic:<node.name or "">`, `wake:toggle`, `wakeword:<v>`, `recent:<index>`, `actions:reload`, `emergency`.

Daemon to client requests (answered within 2 s or the call fails and the backend is marked unhealthy for 30 s):

| Method | Params | Result |
|---|---|---|
| `focus.get` | `{}` | `{"app_id","wm_class","pid","window_id","title","fullscreen"}` or `null` |
| `clipboard.set` | `{"text":str,"primary":bool}` | `true` |
| `keys.send` | `{"codes":[29,47],"delay_ms":10}` press in order, release in reverse | `true` |
| `text.type` | `{"text":str}` | `{"typed":int}` |

Client to daemon requests: `menu.open` (returns a fresh menu model, matches the Mac's lazy build), `menu.click {"id"}`, `overlay.click {"target":"close"|"lock"|"bg","phase":"down"|"up","focus":<focus.get result>}`, `emergency_stop`, `state.get`, `settings.get {"key"}`, `settings.set {"key","value"}`, `ping`. The CLI and test clients additionally use `feed` and `inject` (section 9.1), enabled only when the daemon runs with `--test-hooks`.

Security: the socket directory is `0700` under the runtime dir, so only the same user connects.

## 6. Recorder design

Contract: SPEC 4.3. Implementation notes:

- `python -m localwhisper.recorder OUTDIR [--device NODE] [--source pw|ffmpeg|file:<wav>] [--speed N]`. A `file:` source reads a WAV and emits chunks as if live, at `--speed` times real time (default 1, tests use 50 or more); it is how the headless harness drives the whole pipeline without audio hardware.
- Reader task: read raw s16le from the child's stdout into a byte buffer; whenever 32000 bytes are available write one chunk to `chunk_NNN.wav.part` and rename it. Print `READY` after the first bytes arrive, and one line `chunk <index> <samples>` per written chunk. On SIGINT or SIGTERM: flush the partial buffer as a final chunk (only if non-empty), terminate the child, print `CAPTURED <seconds>` where seconds is total samples divided by 16000, exit 0. If the child exits early (device gone) exit 1 with the error on stderr.
- The daemon launches it through `asyncio.create_subprocess_exec` with its own process group and kills the group on terminate, so no orphan `pw-record` can hold the microphone (SPEC 4.3 and the upstream note on orphaned recorders).
- Capture health line `recording: captured %.2fs of %.2fs wall (%.0f%%)` is logged at exit as in SPEC 4.3. On this machine the expected ratio is within a few percent of 100 plus start-up latency.

## 7. Shared network and logging module (the owner's rule for API scripts)

The owner's global rules require one shared retry and logging module for scripts that call rate-limited or paginated APIs: progress to stdout for work longer than 30 s, retries with backoff for 429 and 5xx, explicit pagination. The transcription calls are the only network use. `netutil.py` is that module:

- `post_multipart(url, fields, files, headers, timeout)` and `get(url, timeout)` return `(status, headers, body)`.
- `with_retry(call, *, max_retries=2, base=0.5, cap=4.0, label)`: retries on HTTP 429 (waits `Retry-After` seconds when present, capped at 10 s, otherwise exponential), on HTTP 5xx, on timeouts and on connection errors (exponential plus jitter, capped, bounded count); raises `ProviderError(kind, message)` when exhausted; a retry of a write after a 5xx checks nothing because the transcription POST has no side effect.
- Every retry and every final failure is logged with the label.
- Pagination does not apply to these endpoints; the module still exposes `iter_pages(fetch)` only if a later feature needs it (YAGNI otherwise).
- Local connection refusals after a successful health probe count as network errors and are retried at most twice, so the chain still falls down within about 3 s.

The tests use the real module against a mock server that returns 429 with `Retry-After`, 500, and a stalled response.

## 8. Test audio, transcripts, latency

### 8.1 Files

`linux/tests/audio/` (16 kHz, mono, 16-bit PCM; each with a sidecar `.txt` holding the exact synthesised text, UTF-8; the two silence sidecars are empty):

| File | Seconds | Expected text | Language param | Observed transcript from the local server | Latency |
|---|---|---|---|---|---|
| `en_hello` | 3.49 | Hello world, this is a test of the local dictation system. | en | identical | 1.32 s (auto 2.49 s) |
| `ru_hello` | 3.99 | Привет, это проверка системы локальной диктовки. | ru | `«Привет!» Это проверка системы локальной диктовки.` | 1.34 s |
| `uk_hello` | 3.60 | Привіт, це перевірка системи локальної диктовки. | uk | `Привіт – це перевірка системи локальної диктовки.` | 1.34 s |
| `en_voice_note` | 1.90 | Voice command note buy coffee. | en | `Voice command note by coffee.` (with `prompt="Voice commands: note, cancel. The note is: buy coffee."` it becomes `Voice command: note, buy coffee.`) | 1.23 s |
| `en_voice_cancel` | 3.19 | This sentence should be discarded. Voice command cancel. | en | identical | 1.26 s |
| `en_filler` | 3.33 | Um, so I think, uh, we should ship it on Friday. | en | identical | 1.34 s |
| `en_speech_then_silence` | 9.49 | (the en_hello sentence, then 6 s of digital silence) | en | identical to en_hello | 1.34 s |
| `silence_5s` | 5.00 | (empty) | en / ru / uk | `Thank you.` / `Продолжение следует...` / `Дякую за перегляд!` | 1.2 to 1.3 s |
| `silence_noise_5s` | 5.00 | (empty; white noise about -60 dBFS) | en / uk | `.` / `Дякую.` | 1.2 s |
| `en_long_70s` | 75.24 | 12 sentences joined by single spaces, 1.2 s pauses between them | en | identical except `9.30` for "nine thirty" and fewer commas | 5.69 s |

`language=auto` costs about 1.1 s more. Fields accepted by the server: `file`, `response_format` (`json`, `text`, `srt`, `verbose_json`), `language`, `prompt`, `temperature`. `/v1/audio/transcriptions` returns 404 on 8003. The `verbose_json` shape: `{task, language:"russian", duration, text, segments:[{id,text,start,end,tokens,words:[...],temperature,avg_logprob,no_speech_prob}], detected_language:"russian", detected_language_probability:0.9994, language_probabilities:{"ru":0.9994}}`; languages are full names, the silence segment reports `end` 29.98 although `duration` is 5.0.

### 8.2 Working commands

Transcribe (use 8003, the bare server, so the archive proxy on 8002 is not polluted and no audio reaches the cloud back ends):

```bash
A=linux/tests/audio
curl -s -m 120 -w '\n[%{http_code}] %{time_total}s\n' http://127.0.0.1:8003/inference \
  -F file=@$A/en_hello.wav -F response_format=json --form-string language=en
# {"text":"Hello world, this is a test of the local dictation system."}
# [200] 1.32s
curl -s -m 120 http://127.0.0.1:8003/inference -F file=@$A/ru_hello.wav \
  -F response_format=verbose_json --form-string language=auto --form-string temperature=0
```

Regenerate the speech files (Piper, offline after the voices are downloaded; no system packages; `uv` creates the venv):

```bash
SP=$(mktemp -d)                                   # any scratch directory
uv venv --python 3.12 $SP/venv
uv pip install --python $SP/venv/bin/python piper-tts          # piper-tts 1.9.0, onnxruntime 1.32.0
V=https://huggingface.co/rhasspy/piper-voices/resolve/main
for v in en/en_US/lessac/medium/en_US-lessac-medium ru/ru_RU/irina/medium/ru_RU-irina-medium uk/uk_UA/lada/medium/uk_UA-lada-medium; do
  curl -sL -o $SP/$(basename $v).onnx      $V/$v.onnx
  curl -sL -o $SP/$(basename $v).onnx.json $V/$v.onnx.json
done
printf '%s\n' "Привет, это проверка системы локальной диктовки." \
 | $SP/venv/bin/python -I -m piper -m $SP/ru_RU-irina-medium.onnx -f $SP/ru.wav
ffmpeg -v error -y -i $SP/ru.wav -ac 1 -ar 16000 -c:a pcm_s16le linux/tests/audio/ru_hello.wav
```

The long file and the silence files were assembled with numpy from trimmed per-sentence syntheses with 1.2 s of digital silence between them (the generator is not kept in the repository; the WAV files are the data). Alternatives tried: `spd-say` has only espeak-ng, dummy and generic modules and cannot write a file; `uk_UA-lada-x_low` gave phoneme warnings and a worse transcript; `uk_UA-tetiana-high` gave the same transcript as `lada-medium`.

### 8.3 Virtual-microphone recipe (tested; defaults untouched; nothing reaches the speakers)

```bash
# 1. record the defaults to prove they do not change
wpctl status > /tmp/defaults.before          # also: wpctl inspect @DEFAULT_AUDIO_SINK@ @DEFAULT_AUDIO_SOURCE@

# 2. create a virtual source that applications can record from like a microphone
pw-cli create-node adapter '{ factory.name=support.null-audio-sink node.name=lw_test node.description="LW test virtual mic" media.class=Audio/Source/Virtual audio.position=[FL FR] object.linger=true }'
ID=$(pw-dump | python3 -c 'import sys,json; print(next(o["id"] for o in json.load(sys.stdin) if o.get("info",{}).get("props",{}).get("node.name")=="lw_test"))')

# 3. play a WAV into it. NEVER use `pw-play --target lw_test`: an Audio/Source/Virtual node is not a valid playback
#    target, and without node.dont-fallback=true the stream silently plays on the DEFAULT SINK (this happened once during analysis).
#    Disable autoconnect and link by hand, so nothing is audible unless the link to lw_test exists:
pw-play -P node.autoconnect=false file.wav &
PP=$!
until pw-link -o | grep -q '^pw-play:output_'; do sleep 0.02; done
pw-link pw-play:output_MONO lw_test:input_FL; pw-link pw-play:output_MONO lw_test:input_FR   # stereo file: output_FL/FR to input_FL/FR
wait $PP

# 4. record it exactly as the app does (run step 4 before step 3 in a second shell)
PULSE_SOURCE=lw_test ffmpeg -f pulse -i default -ac 1 -ar 16000 -f s16le pipe:1 > raw.pcm      # or:
pw-record --target lw_test -P node.dont-fallback=true --rate 16000 --channels 1 --format s16 -a - > raw.pcm

# 5. tear down
kill -INT <pid of the ffmpeg or pw-record from step 4>; pw-cli destroy $ID
wpctl status | diff - /tmp/defaults.before    # only streams differ; defaults identical
```

Alternatives that also worked: (b) a null sink `media.class=Audio/Sink priority.session=1 priority.driver=1 object.linger=true`, play with `pw-play --target lw_sink -P node.dont-fallback=true`, record `lw_sink.monitor`; (c) `pw-loopback -n lw_loop -i 'media.class=Audio/Sink node.name=lw_loop_sink priority.session=1' -o 'media.class=Audio/Source node.name=lw_loop_mic priority.session=1'` (chunk sizes were irregular with this one). Verified end to end: `en_hello.wav` played into the virtual mic, recorded as 1 s ffmpeg chunks, concatenated, posted to 8003 and transcribed as `Hello world, this is a test of the local dictation system.` in 0.64 s; the 75 s file transcribed with word error rate 0.000 through both recorders.

## 9. Testing approach

Principle: every task is verifiable without a human and without touching the live session, except the three human-only checks of section 9.6.

### 9.1 Layers

| Layer | Runs with | Needs | Covers |
|---|---|---|---|
| L0 unit | `pytest linux/tests/unit -q` | Python only | textproc, wavutil, config, netutil (mock server), providers (mock server), pipeline and controller with fake recorder and fake provider and shrunken `Timings`, hotkey state machine with scripted events, insert backends with fake command runners, actions, menu model, UI protocol against a socket client |
| L1 oracle | `pytest linux/tests/oracle -q` | system `liblua5.3.so.0` and `git` | differential tests: the Python functions against the upstream Lua functions on thousands of random strings and chunk-RMS lists (section 9.2) |
| L2 WAV feed | `pytest linux/tests/e2e -m server` | whisper server on 127.0.0.1:8003 | the real recorder in `file:` mode plus controller plus provider: the audio files go in, expected text comes out; no audio hardware, no hotkey |
| L3 virtual mic | `pytest linux/tests/e2e -m pipewire` | PipeWire (section 8.3) | the real `pw-record` or `ffmpeg -f pulse` recorder path, chunk exactness, READY latency, orphan cleanup |
| L4 nested compositor | `pytest linux/tests/nested -m nested` | `gnome-shell --headless`, gjs, a private bus (section 9.3) | the extension: handshake, overlay screenshots, menu, clipboard, key injection into a test window, focus info |
| L5 human | morning checklist | the owner at the keyboard | real hotkey hold, paste into real apps and terminals, `ua` layout, VocaLinux coexistence |

Test hooks: the daemon accepts `--test-hooks`; with it the UI socket understands `feed` (`{"wav":path,"speed":N,"press_ms":...}` = simulate trigger down, feed the file through the file recorder, trigger up) and `inject` (replace the insertion backend with an in-memory sink whose content `lwctl last-insert` returns). The `lwctl feed` command prints one JSON line `{"text":..., "inserted":bool, "segments":N, "target_ok":bool}` and exits 0 when text was produced. Dependencies are injected through constructors (`Recorder`, `Provider`, `Inserter`, `FocusProvider`, `Ui`), so L0 needs no patching of globals.

pytest-asyncio is not installed: tests run coroutines with a small `run(coro)` helper around `asyncio.run`.

### 9.2 Differential oracle against the Mac Lua

The upstream pure functions can be executed on this machine without Lua tooling through the system library:

```python
import ctypes
from ctypes import c_void_p, c_char_p, c_int, c_long
L = ctypes.CDLL("liblua5.3.so.0")
L.luaL_newstate.restype = c_void_p
L.luaL_openlibs.argtypes = [c_void_p]
L.luaL_loadstring.argtypes = [c_void_p, c_char_p]; L.luaL_loadstring.restype = c_int
L.lua_pcallk.argtypes = [c_void_p, c_int, c_int, c_int, c_long, c_void_p]; L.lua_pcallk.restype = c_int
L.lua_tolstring.argtypes = [c_void_p, c_int, c_void_p]; L.lua_tolstring.restype = c_char_p
def run(code):                                   # code must `return` a string
    st = L.luaL_newstate(); L.luaL_openlibs(st)
    assert L.luaL_loadstring(st, code.encode()) == 0
    assert L.lua_pcallk(st, 0, 1, 0, 0, None) == 0
    return L.lua_tolstring(st, -1, None).decode()
```

The test fetches `git show 6321b2c:hammerspoon/init.lua`, slices the line ranges of the functions (SPEC Appendix C lists them: M:120-128, M:362-412, M:459-496, M:624-635), stubs `log` and `getWavRMS`, and compares with the Python port. It skips itself when `liblua5.3.so.0` or the commit is missing. Lua 5.3 is not 5.4 (Hammerspoon runs 5.4); the string functions involved are identical. This produced the golden vectors of SPEC Appendix C.

### 9.3 Nested headless GNOME Shell (VERIFIED recipe)

Starts in about 2 s, no window on the live desktop, own bus, own settings. Replace `$NR` with a scratch directory (for example `$(mktemp -d)/nested`) and create `home cfg data cache state logs` and a `0700` `rt` below it.

`start.sh <timeout-seconds> <logname> [gnome-shell args]`:

```bash
#!/bin/bash
NR=${NR:?}; T=${1:-60}; LOG=${2:-run}; shift 2
chmod 700 $NR/rt
exec timeout --signal=TERM --kill-after=5 "$T" env -i \
  HOME=$NR/home PATH=/usr/local/bin:/usr/bin:/bin LANG=C.UTF-8 \
  XDG_CONFIG_HOME=$NR/cfg XDG_DATA_HOME=$NR/data XDG_CACHE_HOME=$NR/cache XDG_STATE_HOME=$NR/state \
  XDG_RUNTIME_DIR=$NR/rt XDG_DATA_DIRS=/usr/local/share:/usr/share XDG_CONFIG_DIRS=/etc/xdg \
  GSETTINGS_BACKEND=keyfile XDG_SESSION_TYPE=wayland XDG_CURRENT_DESKTOP=GNOME NO_AT_BRIDGE=1 SHELL_NESTED=1 \
  dbus-run-session -- $NR/inner.sh "$@" > $NR/logs/$LOG.out 2> $NR/logs/$LOG.err
```

`inner.sh` (runs inside the private session bus; the stand-in system bus is mandatory):

```bash
#!/bin/bash
NR=${NR:?}
rm -f $NR/rt/fake-system-bus
dbus-daemon --session --nofork --address=unix:path=$NR/rt/fake-system-bus > $NR/logs/fakesys.out 2> $NR/logs/fakesys.err &
FAKE=$!; trap 'kill $FAKE 2>/dev/null' EXIT; sleep 0.5
export DBUS_SYSTEM_BUS_ADDRESS=unix:path=$NR/rt/fake-system-bus
gnome-shell --headless --wayland --no-x11 --wayland-display=nested-wl-0 --virtual-monitor 1280x800 "$@"
```

Safety note from the analysis run: the first nested start was made before the stand-in system bus existed, and that shell talked to the live system bus (logind "monitor session", GDM RegisterSession and RegisterDisplay). No visible effect was seen and the live shell PID was unchanged, but without the stand-in bus the nested shell crashes in `background.js` and with the live bus it touches live services. Never start `gnome-shell` outside `start.sh`; never omit `env -i`.

`pbus.sh` prints the private bus address from the nested shell's environment and refuses anything that is not under `/tmp/dbus-`:

```bash
P=$(pgrep -u "$(id -u)" -f '^gnome-shell --headless --wayland --no-x11 --wayland-display=nested-wl-0' | head -1)
A=$(tr '\0' '\n' < /proc/$P/environ | grep ^DBUS_SESSION_BUS_ADDRESS= | cut -d= -f2-)
case "$A" in unix:path=/tmp/dbus-*) echo "$A";; *) echo "refusing: $A" >&2; exit 2;; esac
```

Facts about the nested shell on 50.1: there is no `--unsafe-mode` flag; unsafe mode (needed for `org.gnome.Shell.Eval` and `Screenshot` over D-Bus) comes from a test-only harness extension whose `enable()` sets `global.context.unsafe_mode = true`. `--devkit` exists but `mutter-devkit` is not installed. Private settings are set with `env GSETTINGS_BACKEND=keyfile XDG_CONFIG_HOME=$NR/cfg gsettings set org.gnome.shell enabled-extensions "['harness@test','local-whisper@local']"` (also `idle-delay 0`, `lock-enabled false`). Extensions are discovered at nested-shell start from `$NR/data/gnome-shell/extensions/` (symlink the repo extension there). Non-fatal noise in the log: colord, logind, PolicyKit, GeoClue, PipeWire, keyring.

Screenshot (VERIFIED, needs the harness extension):

```bash
A=$($NR/pbus.sh)
gdbus call --address "$A" --dest org.gnome.Shell.Screenshot --object-path /org/gnome/Shell/Screenshot \
  --method org.gnome.Shell.Screenshot.Screenshot false false $NR/x.png
```

A client window inside the nested session (VERIFIED with gjs and Gtk4): `env -i XDG_RUNTIME_DIR=$NR/rt WAYLAND_DISPLAY=nested-wl-0 GDK_BACKEND=wayland DBUS_SESSION_BUS_ADDRESS="$A" gjs testwin.js` after checking that `$NR/rt/nested-wl-0` exists. The window is a Gtk4 `Entry` that logs every key event and the entry text, which is how clipboard paste and key injection are verified.

Keyboard input into the nested session only (VERIFIED, works without a ScreenCast link; the session must stay on one connection): call `org.gnome.Mutter.RemoteDesktop` `CreateSession`, `Start`, then `NotifyKeyboardKeycode(keycode:u, pressed:b)` on the PRIVATE bus; the helper refuses any address that is not `unix:path=/tmp/dbus-*`. Right Ctrl is evdev code 97; Gtk received `Control_R` keyval `0xffe4`, hardware code 105. `ConnectToEIS` and pointer injection through RemoteDesktop were not exercised. Pointer clicks are tested through a test-only extension method that uses the extension's own virtual pointer (`seat.create_virtual_device(POINTER_DEVICE)`, `notify_absolute_motion`, `notify_button`), which was VERIFIED to click the overlay's close button.

Verified extension API usage on Shell 50.1 (reference code for the extension task):

```js
import St from 'gi://St'; import Clutter from 'gi://Clutter'; import Gio from 'gi://Gio'; import GLib from 'gi://GLib';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import * as PanelMenu from 'resource:///org/gnome/shell/ui/panelMenu.js';
import * as PopupMenu from 'resource:///org/gnome/shell/ui/popupMenu.js';
import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';
// virtual devices
const seat = global.stage.context.get_backend().get_default_seat();
const kbd = seat.create_virtual_device(Clutter.InputDeviceType.KEYBOARD_DEVICE);   // kbd.notify_keyval(t, keysym, Clutter.KeyState.PRESSED)
const ptr = seat.create_virtual_device(Clutter.InputDeviceType.POINTER_DEVICE);
// clipboard (Cyrillic round trip VERIFIED)
St.Clipboard.get_default().set_text(St.ClipboardType.CLIPBOARD, text);
// focus
const w = global.display.focus_window;   // w.get_wm_class(), w.get_title(), w.get_pid(), w.get_gtk_application_id()
// overlay: addTopChrome accepts only trackFullscreen and affectsStruts on 50.1
Main.layoutManager.addTopChrome(actor, {trackFullscreen: false, affectsStruts: false});
// panel button + menu
Main.panel.addToStatusArea('local-whisper', button);       // button extends PanelMenu.Button; menu items via PopupMenu.*, setOrnament(PopupMenu.Ornament.CHECK|DOT)
// lone modifiers as seen by captured-event: Clutter.EventType.KEY_STATE (28) only, no left/right (so not used)
```

The throwaway extension used for these probes (264 lines) lived in the analysis scratchpad and is not kept; the snippets above are its relevant parts.

### 9.4 Virtual mic for L3

Section 8.3. L3 additionally asserts: after the test, `wpctl status` shows the same default sink and source as before; no `lw_*` node remains; no `pw-record` or `ffmpeg` child of the test remains; the audio never reached the default sink (the test links by hand and checks `pw-link -l` before playing).

### 9.5 Test environment rules the test code enforces

Nothing under `tests/` may call `ydotool`, create a uinput device, run `xdotool` or `wtype`, call the live RemoteDesktop portal or the live `org.gnome.Mutter.RemoteDesktop`, restart `gnome-shell`, change audio defaults or volumes, or send requests to port 8002. A shared `conftest.py` fixture `forbidden_calls` monkeypatches `subprocess` entry points to raise when a forbidden binary name is invoked outside the nested-session helper, and checks that `DBUS_SESSION_BUS_ADDRESS` is not the live bus when a D-Bus call is made.

### 9.6 Human-only checks (morning)

1. Hold the real trigger key, speak, release; text lands in a Chrome text field, GNOME Terminal (Ctrl+Shift+V path) and a GTK app, with the `ua` layout active and with `us` active.
2. With VocaLinux stopped, and then with it running: the trigger still works (reads the `(vocalinux)` clones when it holds the grabs).
3. After one log out and in, the top-bar icon, menu, overlay over a fullscreen window and focus-moved clipboard behaviour (SPEC 8.1).

## 10. Installation and service

`linux/install.sh` (idempotent, `--no-start` supported): creates `~/.local-whisper` and the state directory; writes default `api.json` and `prompt` if absent; symlinks the extension directory into `~/.local/share/gnome-shell/extensions/`; installs `systemd/local-whisper.service` (user unit: `ExecStart=/usr/bin/python3 -m localwhisper`, `Environment=PYTHONPATH=<repo>/linux`, `Restart=on-failure`, `RestartSec=2`, `After=graphical-session.target`, `PartOf=graphical-session.target`, `WantedBy=graphical-session.target`); runs `systemctl --user daemon-reload`; and prints the human steps: stop VocaLinux (`vocalinux.desktop` autostart in `~/.config/autostart` and its running scope), log out and in to load the extension, then `gnome-extensions enable local-whisper@local`. It does not stop VocaLinux, restart the shell or enable the unit unless asked. `uninstall.sh` reverses it and keeps `~/.local-whisper`.

## 11. Risks and items not verified

1. Extension socket client inside the Shell (Gio sockets in the extension): not exercised; first acceptance item; fallback is a D-Bus transport with the same messages.
2. `notify_key` with evdev codes on the Clutter virtual device (the probe used `notify_keyval`), and key-symbol typing of Cyrillic through `notify_keyval` or `unicode_to_keysym`: not exercised.
3. Ctrl+V under the active `ua` layout in real applications and terminals: not testable headless (the nested session has one layout); human check 1. Fallbacks in the order: Ctrl+V by key code, per-app `shift+insert`, switching the input source for the chord as hyprwhspr does.
4. `wl-copy` and `xclip` as clipboard writers without the extension: not exercised in the nested compositor yet (the nested run has no XWayland); both are installed.
5. Overlay click does not steal focus: not exercised.
6. GlobalShortcuts portal was exercised only inside the nested shell (the host process cannot call it without an app id); the live portal is untouched.
7. `evdev` hold detection with real keyboards: only listing and capabilities were exercised.
8. Whisper server behaviour on a 5 s silent file returns hallucinated text; the client must filter (SPEC 7.2) and tests assert that the filter plus an extra list catch the observed strings.
9. The archive proxy (8002) can forward audio to cloud back ends; the default API provider URL points at it because that is what the Mac's `API.URL` resolves to on this machine and because the proxy normalises quiet audio (the machine's microphone is weak). The owner should confirm the default in the morning; development always uses 8003.
10. One safety deviation during the analysis (details in the report to the orchestrator): a 3.5 s speech file was played once on the default speakers while testing the virtual-mic playback target (the recipe above prevents it), and the first nested shell start touched the live system bus (section 9.3).

## 12. Evidence log

Discussions of people (the owner's rule: look for them before deciding):

- r/Fedora 1vt5mlb, "macOS-style dictation for Fedora Workstation (GNOME Wayland): double-tap Ctrl and talk" (read): types through ydotool and /dev/uinput "below the compositor", trigger through a keyd snippet.
- r/gnome 1uy9x9v, "tiny voice dictation tool for GNOME/Wayland" (read): single Python script, text pasted at the cursor, small Shell extension for the recording indicator.
- r/Ubuntu 1tqpi9j, "Push-to-talk not working on GNOME Wayland (Ubuntu 26.04)" (read): an uinput/RemoteDesktop workaround now raises "Allow Remote Interactions".
- r/Ubuntu 1xvsah3, "Is the GlobalShortcuts portal the right way to do a global hotkey on Wayland?" (read): portal on 26.04.1 and Shell 50.1, evdev only for mouse buttons; one commenter against evdev.
- r/gnome 1m0cgvn on extension reload on Wayland (title and snippet only).
- GitHub issues and pages read: VocaLinux issue 481 (IBus injection silent no-op), voxtype README (compositor keybindings, evdev needs the input group), hyprwhspr docs "GNOME and KDE" (AT-SPI window detection, Latin source switching for non-Latin layouts, overlay extension), gallon.me "Getting Handy to work in GNOME Wayland" (portal shortcut only fires with focus, wtype blocked, ydotool route), vibetyper "Whisper Dictation on Linux: What Actually Works" (injection options), GNOME Discourse "Any way to set window always on top programmatically", gjs.guide debugging page.
- Search results consulted by title and snippet only (not opened): ydotool issue 249, VocaLinux issue 164, TuxTalk issue 8, atx/wtype issue 45, askubuntu 1524311, the OSTT troubleshooting page, the gist about GNOME 50 and shell restarts, anomalyco/rune issues 20 and 85, extensions.gnome.org focused-window-d-bus and window-calls.

Official sources only (no practitioner discussion found): GlobalShortcuts portal behaviour for modifier-only triggers (spec silent; behaviour taken from nested-shell tests and `globalshortcuts.c`); `stream.capture.sink` PipeWire property.

## 12. Addendum after the overnight build (2026-12-10)

Modules added after this document was written: `localwhisper/atspi_helper.py` (a persistent helper child process that answers AT-SPI focus queries, so a libatspi abort cannot reach the daemon; `focus.py` restarts it with a growing delay and the daemon closes it at stop), `localwhisper/wake.py` (daemon-side supervisor of the voice trigger) and `localwhisper/wake_listener.py` (the listener that runs in `~/.local-whisper/wake-venv`). `tools/wake-setup.sh` builds that venv and `tools/wake-score.sh` scores a voice against the three wake words.

Protocol and recorder: the daemon accepts a `wake.trigger` request from a client with the `wake` capability and starts a dictation as a trigger press does. `python -m localwhisper.recorder -` is the raw mode: 16 kHz mono 16-bit PCM goes to stdout instead of WAV chunks, and the recorder and the listener share one process group.

Behaviour changes found by the audits: a chord-guard cancel is silent and discards the audio (SPEC 4.2 describes the Mac, where it ends as a normal stop); `type` output mode pastes text that contains non-ASCII characters; daemon log lines that carry transcripts or window titles go to the log file only, and journald receives start, stop and error lines (`LogLevelMax=notice` in the unit); the log file rotates at 5 MB with one older file.

Test audio added: `tests/audio/en_hey_mycroft.wav` and `en_hey_jarvis.wav` with sidecar text. The test voices came from the Piper recipe of section 8; the voice model is downloaded from huggingface.co.
