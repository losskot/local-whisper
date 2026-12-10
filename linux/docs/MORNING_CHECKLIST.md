# Morning checklist: the checks only a person can do

The steps are ordered so that dictation works as early as possible: install, switch from VocaLinux, first hold test, then the rest. Each block is meant to be pasted into a terminal; "expect" says what a working system prints or does. The log is `~/.local/state/local-whisper/whisper-dictate.log`.

Setup for the terminal you use:

```
export PATH=$HOME/.local/bin:$PATH
L=~/Documents/code/local-whisper/linux
LOG=~/.local/state/local-whisper/whisper-dictate.log
```

If `lwctl` is not found after the install, use `$L/bin/lwctl`.

## 1. Install (1 minute)

```
cd $L && ./install.sh
ls -l ~/.config/systemd/user/local-whisper.service ~/.local/share/gnome-shell/extensions/ ~/.local/bin/lwctl
```

Expect: exit status 0; lines starting `ok` for python3, python-evdev, the `input` group, the recorder, the clipboard writer and GTK3; `created` for `api.json`, `model`, `prompt`, the unit, the extension link and the `lwctl` link; `reloaded   systemd user manager`; and `extension  the running GNOME Shell does not know local-whisper@local yet`, which is correct on Wayland until you log out and in. A `warning:` line names a missing piece; the README lists what each one costs. Running the script again prints `unchanged` and `kept` lines.

## 2. Pipeline check without microphone or keyboard (30 seconds)

This sends a test WAV through the real pipeline to the bare whisper server on port 8003 (not the archive proxy on 8002), with temporary settings directories.

```
curl -s http://127.0.0.1:8003/health
cd $L && LW_HOME=$(mktemp -d) LW_STATE_DIR=$(mktemp -d) LW_RUNTIME_DIR=$(mktemp -d) \
  lwctl feed tests/audio/en_hello.wav --lang en --provider whispercpp:http://127.0.0.1:8003/inference
```

Expect: `{"status":"ok"}`, then one JSON line whose `text` is `Hello world, this is a test of the local dictation system.` with `"inserted": true`. If the first command fails, the server is down and nothing else will work: `systemctl --user status whisper-server`.

## 3. Switch from VocaLinux to local-whisper

Both programs read the keyboard, so for the first tests only one runs. VocaLinux currently runs as the scope `app-gnome-vocalinux-<number>.scope` and holds the physical keyboards.

```
systemctl --user stop 'app-gnome-vocalinux-*.scope'
pgrep -af vocalinux || echo "VocaLinux is stopped"
systemctl --user start local-whisper
sleep 3
systemctl --user is-active local-whisper
lwctl status
tail -n 12 $LOG
```

If the first command says the unit is not loaded, VocaLinux was started another way: quit it from its tray menu, or run `pkill -f 'vocalinux\.main'; pkill -f 'vocalinux/text_injection/ibus_engine.py'`.

Expect: `VocaLinux is stopped`; `active`; a JSON line with `"daemon": "0.1.0"`, `"trigger": "rightctrl"`, `"inserter": "real"` and `"keyboards"` of at least 1; in the log `daemon: starting local-whisper`, `hotkey: trigger=rightctrl chord_guard=350ms, reading N keyboard(s): ...` and `loaded (trigger=rightctrl, lang=en, output=paste, model=API, mic=System Default)`; a desktop notification `Loaded (EN / PASTE / API) - hold right Control`.

```
cd $L && python3 -m localwhisper.hotkey --list
cd $L && python3 -m localwhisper.hotkey --state
```

Expect: one line per keyboard device (here `AT Raw Set 2 keyboard`, `Logitech K400 Plus`, `solaar-keyboard` and a few more) with `has_rightctrl=True` and `has_trigger=True`, no `ydotoold virtual device`, and no `(vocalinux)` devices now that VocaLinux is stopped; with `--state`, `held=[]` per device and `trigger_held=False` while no key is pressed. Neither command prints key events.

Wait 10 seconds after the start: with no Shell extension connected, the daemon then starts the GTK3 fallback (`ui: no Shell extension after 10 s - started the GTK fallback UI`), which shows a tray icon and the overlay.

## 4. First real hold test

Open a GTK application with a text field (`gnome-text-editor`), click into the document, hold right Control, say "Hello world, this is a test", release.

Expect: a short tick and a Pop sound while recording starts; with the fallback UI running (10 seconds after the daemon start) the overlay strip at the top centre with a red dot and a timer; a Tink when you release; after about 3 to 4 seconds `Hello world, this is a test.` at the cursor (`lwctl feed` against the server on port 8003 took 2.8 to 4.1 s per dictation; port 8002 was not measured); a Glass sound.

```
lwctl last-insert
grep -E "hotkey: trigger (down|up)|recording: (start|captured)|pipeline: gen .* finalized|insert: paste via" $LOG | tail -n 6
```

Expect: the text; and lines such as `hotkey: trigger down`, `recording: start (audio flowing)`, `hotkey: trigger up`, `recording: captured 3.40s of 3.60s wall (94%)`, `pipeline: gen 1 finalized 1 seg(s): 'Hello world, this is a test.'`, `insert: paste via ydotool (28 chars, keys 29+47)`. The numbers differ; the shape is what matters. A hold under about one second logs `final: not enough chunks, skipping` and inserts nothing. If nothing reacts to the key, `lwctl status` shows `"keyboards": 0` and the README troubleshooting table covers it (group `input`, then log out and in).

## 5. Paste into real windows

Chrome: click a text field on any page, hold the trigger, say "Testing paste in Chrome", release. Expect the sentence in the field, with a capital T; the log line shows keys `29+47`.

GNOME Terminal: at an empty prompt, hold the trigger, say "echo hello world", release. Expect `echo hello world` typed at the prompt, in lower case, not executed (Enter after insert is off); the log line shows keys `29+42+47` (Ctrl+Shift+V). If it printed `^V` or nothing, the terminal was not recognised: `grep "recording: app=" $LOG | tail -n 2` shows the id it saw, and `echo 'that-id shift+insert' >> ~/.local-whisper/paste_rules` fixes it.

Layout: press Alt+Shift to switch to `ua`, repeat the GTK editor test with English words, switch back. Expect the same result under both layouts, because the paste chord is sent as key codes.

## 6. Cyrillic

```
lwctl set lang ru
```

Hold the trigger in the GTK editor, then in Chrome, then in the terminal, say "Привет, это проверка системы локальной диктовки", release. Expect Cyrillic text at the cursor each time, as whisper wrote it. Then:

```
lwctl set lang uk
lwctl set lang auto
lwctl set lang en
```

Say a Ukrainian sentence under `uk`, a sentence that mixes English and Russian under `auto`, and check that each word comes out in its own language; `en` restores the default. Under `ua` layout the characters must still be Cyrillic, because insertion is a paste, not typing.

## 7. Focus moved, emergency stop

Focus check: hold the trigger in the GTK editor, say a sentence, release, and within a second click into another window. Expect nothing pasted; the overlay shows `CLIPBOARD:` before the text for 2 seconds with two chimes; Ctrl+V pastes the text by hand; the log has `insert: focus moved since the key was released -- clipboard only`.

```
lwctl emergency-stop
```

Expect the notification `Stopped` and `"phase": "idle"` from `lwctl status`.

## 8. Make it the default, or go back

Keep local-whisper: start it at every login and stop VocaLinux from starting.

```
cd $L && ./install.sh --enable
sed -i 's/^X-GNOME-Autostart-enabled=.*/X-GNOME-Autostart-enabled=false/' ~/.config/autostart/vocalinux.desktop
```

Expect `enabled    local-whisper.service` and `started`. VocaLinux's own setting `general.autostart` can rewrite that file the next time VocaLinux runs; repeat the `sed` if it does.

Go back to VocaLinux:

```
systemctl --user disable --now local-whisper
sed -i 's/^X-GNOME-Autostart-enabled=.*/X-GNOME-Autostart-enabled=true/' ~/.config/autostart/vocalinux.desktop
setsid -f ~/.local/bin/vocalinux --start-minimized >/dev/null 2>&1
```

Expect the VocaLinux tray icon and `pgrep -af vocalinux` listing `vocalinux.main`. To remove local-whisper completely: `cd $L && ./uninstall.sh` (it keeps `~/.local-whisper`).

## 9. The extension after one logout and login

Log out and log back in. Then:

```
gnome-extensions enable local-whisper@local
gnome-extensions info local-whisper@local
sleep 2
lwctl status
grep "ui:" $LOG | tail -n 2
```

Expect: `Enabled: Yes` and `State: ACTIVE`; in `lwctl status` a client `shell` whose capabilities include `overlay` and `menu` (and `clipboard`, `keys`, `type`, `focus`, `notify` once the injection part of the extension is in) and no `gtk` client; in the log `ui: a Shell extension connected - stopping the GTK fallback UI`. If the state is ERROR: `journalctl --user -b | grep -i local-whisper | tail -n 20`. (Re-running `./install.sh` after the login does the enable step when the Shell lists the extension.)

Then look at it:

1. A waveform icon in the top bar; click it: Idle, Language: EN, Model: API (auto-fallback), Output: PASTE, Enter after insert: OFF, Mic: System Default, the voice trigger items shown as not installed, Reload Actions, Emergency Stop. Pick Language, RU and back to EN: `lwctl get lang` follows.
2. Hold the trigger: the icon turns red; the strip shows a pulsing red dot, the timer `0:01`, `0:02`, ... and an orange bar that grows; after release the bar turns gray-blue, then gray, and the text appears with ` [EN]` after it. The text box holds about 40 characters: a longer text is cut at the end with `…`, so the tag is not visible then (the Mac strip also shows only the first line of a long text).
3. Full-screen window: press F11 in Chrome, hold the trigger. Expect the strip visible over the full-screen window while the panel is hidden.
4. Hands-free lock without losing focus: click in the text editor, hold the trigger, click the pin at the left of the strip, release the key. Recording continues. Speak, then click the pin again. Expect the text inserted in the editor (the focus stayed there) and the log lines `overlay: dictation locked (hands-free)` and `unlocked`.
5. Insertion through the extension: dictate into the GTK editor, then into GNOME Terminal. Expect `insert: paste via shell (... keys 29+47)` and in the terminal `keys 29+42+47`.
6. Typing mode: `lwctl set output type`, dictate a short English sentence into the editor. Expect the sentence typed; Cyrillic under `type` may be partly dropped (known limit); `lwctl set output paste` restores the default.

## 10. VocaLinux coexistence

Start VocaLinux while the local-whisper daemon runs:

```
setsid -f ~/.local/bin/vocalinux --start-minimized >/dev/null 2>&1
sleep 8
cd $L && python3 -m localwhisper.hotkey --list
grep "hotkey: reader" $LOG | tail -n 4
```

Expect: the list now also shows devices named `... (vocalinux)`; the log has `hotkey: reader attached: ... (vocalinux) (/dev/input/eventN)`. Hold right Control in the GTK editor and dictate: the text arrives once. Hold left Alt (VocaLinux's trigger): VocaLinux records and types by its own path; local-whisper stays idle. Then:

```
systemctl --user stop 'app-gnome-vocalinux-*.scope'
sleep 6
grep "hotkey: reader" $LOG | tail -n 3
```

Expect `hotkey: reader detached: ... (vocalinux)` lines and the trigger working again on the physical keyboards.

## If something fails

Collect these and send them back:

```
tail -n 80 $LOG
journalctl --user -u local-whisper -n 60 --no-pager
lwctl status
```

The first command is the full log. The journal carries only the start, stop and error lines of the daemon, so a problem in one dictation shows in the log file and not in the second command. The README has a table from log lines to causes.
