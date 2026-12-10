"""T16: the extension's insertion primitives (clipboard, keys, typing, focus, notifications) in the
nested session, and the daemon's `shell` insertion backend end to end.

The extension (extension/local-whisper@local) runs in the nested headless shell of tests/nested, pointed
by LW_RUNTIME_DIR at a `FakeDaemon` (the first four groups) or at the real daemon (the last group). A
Gtk4 test window (testwin.js) with one Entry is the focused client: it logs every key event it receives
(keyval, hardware keycode, modifier state) and every change of the entry text, and that log is what the
assertions read. The clipboard is read back inside the nested shell. Nothing touches the live session.

Key injection method (answers the open question of ARCHITECTURE 11 item 2): `keys.send` uses
`Clutter.VirtualInputDevice.notify_key` with the evdev code and it delivers (the first test prints the
events); no `notify_keyval` mapping is needed for chords. `text.type` must use `notify_keyval`, and
mutter delivers only the key symbols that the ACTIVE layout has: Latin under `us` arrives, Cyrillic
under `us` is dropped without any report (test_text_type...cyrillic prints the observed result).

Run: python3 -m pytest tests/nested/test_extension_inject.py -m nested -q
"""

import asyncio
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from localwhisper import config, paths
from localwhisper.daemon import Daemon, Options
from localwhisper.focus import Signature
from tests.nested import shellharness as H
from tests.nested.extprobe import EXTENSION, without_shell_shutdown_noise
from tests.nested.fake_daemon import FakeDaemon, FakeError

pytestmark = pytest.mark.nested

LINUX = Path(__file__).resolve().parents[2]
AUDIO = LINUX / "tests" / "audio"
HELLO = "Hello world, this is a test of the local dictation system."
CYRILLIC = "Привіт, світе"
TESTWIN_CLASS = "test.localwhisper.TestWin"
SHELL_CAPS = {"overlay", "menu", "notify", "clipboard", "keys", "type", "focus"}

KEY_LINE = re.compile(r"KEY (press|release) keyval=0x([0-9a-f]+) keycode=(\d+) state=0x([0-9a-f]+)")
CTRL, SHIFT, V, INSERT, RETURN = 0xffe3, 0xffe1, 0x76, 0xff63, 0xff0d      # keyvals Gtk reports
CTRL_MASK, SHIFT_MASK = 0x4, 0x1


# ---------------------------------------------------------------- helpers

def key_events(win, since=0):
    """[(phase, keyval, keycode, state)] of the window log lines from index `since`."""
    out = []
    for line in win.lines()[since:]:
        m = KEY_LINE.match(line)
        if m:
            out.append((m.group(1), int(m.group(2), 16), int(m.group(3)), int(m.group(4), 16)))
    return out


def clipboard(shell, kind="CLIPBOARD", timeout=5.0):
    """What the nested shell's own clipboard holds (St.Clipboard read inside the nested session)."""
    shell.eval_js("globalThis.lwClip = undefined")
    ok, value = shell.eval_js(
        f"imports.gi.St.Clipboard.get_default().get_text(imports.gi.St.ClipboardType.{kind}, "
        "(c, t) => { globalThis.lwClip = (t === null ? '<null>' : t); })")
    assert ok, value
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        ok, value = shell.eval_js("globalThis.lwClip")
        if ok and value is not None:
            return value
        time.sleep(0.05)
    raise AssertionError(f"the {kind} read-back never came")


def tray(shell):
    """[(title, body)] of the notifications in the nested shell's message tray."""
    ok, value = shell.eval_js("lwHarness.Main.messageTray.getSources().flatMap(s => s.notifications.map(n => [n.title, n.body]))")
    assert ok, value
    return [tuple(item) for item in value]


def wait_until(predicate, timeout=10.0, what="the awaited state"):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        value = predicate()
        if value:
            return value
        time.sleep(0.05)
    raise AssertionError(f"timed out waiting for {what}")


def log_problems(shell_logs):
    """Lines of the nested shell's stderr that report a GLib or JavaScript problem or an error of this
    extension (its own notes are `-Message` lines and are not problems)."""
    text = (shell_logs / "run.err").read_text(errors="replace")
    return without_shell_shutdown_noise([line for line in text.splitlines()
                                         if re.search(r"Gjs-CRITICAL|JS ERROR|\[local-whisper\]", line) and "-Message" not in line])


def virtual_keyboards(shell):
    ok, value = shell.eval_js("global.stage.context.get_backend().get_default_seat().list_devices().map(d => d.get_device_name())")
    assert ok, value
    return [name for name in value if "irtual" in name]


class Rig:
    def __init__(self, shell, fake, win):
        self.shell, self.fake, self.win = shell, fake, win

    def call(self, method, params=None, timeout=5.0):
        return self.fake.call(method, params or {}, timeout=timeout)

    def lines(self):
        return len(self.win.lines())


@pytest.fixture
def rig(make_nested_shell, lw_dirs):
    fake = FakeDaemon(lw_dirs.runtime / "local-whisper" / "ui.sock", state={"t": "state", "recording": False})
    fake.start()
    try:
        shell = make_nested_shell(extensions=[EXTENSION], extra_env={"LW_TEST": "1", "LW_RUNTIME_DIR": str(lw_dirs.runtime)})
        fake.wait_hello(20)
        win = shell.start_testwin()
        win.wait_for(lambda ls: "FOCUS in" in ls, 10)       # the keyboard exists from enable(), so the window gets keyboard focus
        yield Rig(shell, fake, win)
    finally:
        fake.stop()


# ---------------------------------------------------------------- clipboard.set and keys.send

def test_hello_announces_every_capability_of_the_shell_backend(rig):
    hello = rig.fake.hellos()[0]
    assert hello["client"] == "shell" and hello["proto"] == 1 and set(hello["caps"]) == SHELL_CAPS
    assert [c[1] for c in rig.fake.clients()] == ["shell"] and set(rig.fake.clients()[0][2]) == SHELL_CAPS
    assert len(virtual_keyboards(rig.shell)) == 1                  # one virtual keyboard from enable(), not one per request


def test_clipboard_set_then_ctrl_v_pastes_cyrillic_and_notify_key_delivers_the_evdev_codes(rig):
    assert rig.call("clipboard.set", {"text": CYRILLIC, "primary": True}) is True
    assert clipboard(rig.shell, "CLIPBOARD") == CYRILLIC and clipboard(rig.shell, "PRIMARY") == CYRILLIC
    before = rig.lines()
    assert rig.call("keys.send", {"codes": [29, 47], "delay_ms": 10}) is True
    rig.win.wait_for(lambda ls: rig.win.text() == CYRILLIC)
    events = wait_until(lambda: (lambda e: e if len(e) == 4 else None)(key_events(rig.win, before)), what="four key events")
    print("T16 notify_key delivered Ctrl+V as", [(p, hex(k), c, hex(s)) for p, k, c, s in events])
    # evdev 29 and 47 arrive as hardware codes 37 and 55 (evdev + 8), Control_L and `v`, Ctrl state on the `v`
    assert [e[:3] for e in events] == [("press", CTRL, 37), ("press", V, 55), ("release", V, 55), ("release", CTRL, 37)]
    assert events[1][3] == CTRL_MASK and events[2][3] == CTRL_MASK


def test_clipboard_set_without_primary_leaves_primary_alone_and_an_empty_text_is_accepted(rig):
    assert rig.call("clipboard.set", {"text": "first", "primary": True}) is True
    assert rig.call("clipboard.set", {"text": "second", "primary": False}) is True
    assert clipboard(rig.shell, "CLIPBOARD") == "second" and clipboard(rig.shell, "PRIMARY") == "first"
    assert rig.call("clipboard.set", {"text": ""}) is True
    assert clipboard(rig.shell, "CLIPBOARD") in ("", "<null>")       # an empty selection reads back as nothing


def test_ctrl_shift_v_arrives_with_ctrl_and_shift_state_and_keyval_capital_v_and_shift_insert_pastes(rig):
    rig.call("clipboard.set", {"text": "abc", "primary": True})
    before = rig.lines()
    assert rig.call("keys.send", {"codes": [29, 42, 47], "delay_ms": 10}) is True
    events = wait_until(lambda: (lambda e: e if len(e) == 6 else None)(key_events(rig.win, before)), what="six key events")
    assert [e[:3] for e in events] == [("press", CTRL, 37), ("press", SHIFT, 50), ("press", 0x56, 55),
                                       ("release", 0x56, 55), ("release", SHIFT, 50), ("release", CTRL, 37)]
    assert events[2][3] == CTRL_MASK | SHIFT_MASK                   # state 0x5 on the V, keyval 0x56 = capital V
    assert rig.win.text() == ""                                     # a Gtk4 Entry does not bind Ctrl+Shift+V (terminals do)

    before = rig.lines()
    assert rig.call("keys.send", {"codes": [42, 110]}) is True      # delay_ms defaults to 10
    rig.win.wait_for(lambda ls: rig.win.text() == "abc")
    events = wait_until(lambda: (lambda e: e if len(e) == 4 else None)(key_events(rig.win, before)), what="four key events")
    assert [e[:3] for e in events] == [("press", SHIFT, 50), ("press", INSERT, 118),
                                       ("release", INSERT, 118), ("release", SHIFT, 50)]
    assert events[1][3] & SHIFT_MASK


def test_two_key_sequences_sent_at_once_do_not_interleave(rig):
    rig.call("clipboard.set", {"text": "x", "primary": True})
    before = rig.lines()
    results = []

    def go(codes):
        results.append(rig.call("keys.send", {"codes": codes, "delay_ms": 30}))

    first = threading.Thread(target=go, args=([29, 47],))
    first.start()
    time.sleep(0.02)                                                # inside the first sequence (it takes about 90 ms)
    second = threading.Thread(target=go, args=([42, 110],))
    second.start()
    first.join(10)
    second.join(10)
    assert results == [True, True]
    events = wait_until(lambda: (lambda e: e if len(e) == 8 else None)(key_events(rig.win, before)), what="eight key events")
    assert [e[:2] for e in events[:4]] == [("press", CTRL), ("press", V), ("release", V), ("release", CTRL)]
    assert [e[:2] for e in events[4:]] == [("press", SHIFT), ("press", INSERT), ("release", INSERT), ("release", SHIFT)]


# ---------------------------------------------------------------- focus.get

def test_focus_get_describes_the_focused_window_and_its_id_is_stable_across_a_focus_change(rig):
    first = rig.call("focus.get")
    assert set(first) == {"app_id", "wm_class", "pid", "window_id", "title", "fullscreen"}
    assert first["wm_class"] == TESTWIN_CLASS and first["app_id"] == TESTWIN_CLASS
    assert first["pid"] == rig.win.proc.pid and first["title"] == "lw-testwin" and first["fullscreen"] is False
    assert first["window_id"].isdigit()
    assert rig.call("focus.get") == first                           # nothing moved: the same answer
    sig = Signature.from_ui(first)                                  # what the daemon builds from it
    assert str(sig) == f"{TESTWIN_CLASS} | {rig.win.proc.pid} | {first['window_id']} | lw-testwin" and sig.source == "shell"

    second_win = rig.shell.start_testwin()
    second_win.wait_for(lambda ls: "FOCUS in" in ls, 10)
    second = wait_until(lambda: (lambda f: f if f and f["window_id"] != first["window_id"] else None)(rig.call("focus.get")),
                        what="focus on the second window")
    assert second["pid"] == second_win.proc.pid and second["pid"] != first["pid"] and second["wm_class"] == TESTWIN_CLASS

    ok, found = rig.shell.eval_js(
        "(() => { const w = global.get_window_actors().map(a => a.meta_window)"
        f".find(w => String(w.get_id()) === '{first['window_id']}'); if (!w) return false; "
        "w.activate(global.get_current_time()); return true; })()")
    assert ok and found is True
    assert wait_until(lambda: rig.call("focus.get")["window_id"] == first["window_id"], what="the first window focused again")
    ok, _ = rig.shell.eval_js("global.display.focus_window.make_fullscreen()")
    assert ok
    assert wait_until(lambda: rig.call("focus.get")["fullscreen"] is True, what="fullscreen reported")


# ---------------------------------------------------------------- text.type

def test_text_type_delivers_three_key_events_for_abc_and_shifts_capitals_and_punctuation(rig):
    before = rig.lines()
    assert rig.call("text.type", {"text": "abc"}) == {"typed": 3}
    rig.win.wait_for(lambda ls: rig.win.text() == "abc")
    events = wait_until(lambda: (lambda e: e if len(e) == 6 else None)(key_events(rig.win, before)), what="six key events")
    assert [(p, k, c) for p, k, c, _ in events] == [("press", 0x61, 38), ("release", 0x61, 38), ("press", 0x62, 56),
                                                    ("release", 0x62, 56), ("press", 0x63, 54), ("release", 0x63, 54)]
    assert len([e for e in events if e[0] == "press"]) == 3

    text = "Hello, World! 100% (done) ~ a_b"
    assert rig.call("text.type", {"text": text}) == {"typed": len(text)}
    rig.win.wait_for(lambda ls: rig.win.text() == "abc" + text)

    before = rig.lines()                                            # Tab and Return are keys, other controls are not typed
    assert rig.call("text.type", {"text": "\tX\r\n\x01Y"}) == {"typed": 4}
    presses = wait_until(lambda: (lambda e: e if len([x for x in e if x[0] == "press" and x[1] in (RETURN, 0x59)]) == 2 else None)(
        key_events(rig.win, before)), what="Return and Y")
    assert any(e[:2] == ("press", RETURN) for e in presses) and not any(e[1] == 0x0d for e in presses)


def test_text_type_cyrillic_is_a_documented_drop_under_the_us_layout_and_never_a_crash(rig):
    start = rig.lines()
    result = rig.call("text.type", {"text": "Привіт"})
    time.sleep(1.5)                                                 # the events are in flight to the client
    delivered = rig.win.text()
    letters = [e for e in key_events(rig.win, start) if e[0] == "press"]
    print(f"T16 Cyrillic typing: reply {result}, the window received {len(letters)} key presses, entry text {delivered!r}; "
          "mutter drops a key symbol that the active layout (us in the nested session) does not have, silently")
    assert result == {"typed": 6}                                   # the count of characters SENT: the Shell cannot tell which arrive
    assert delivered in ("", "Привіт")                              # all or nothing, never garbage
    if delivered == "":
        assert letters == []                                        # documented drop (the outcome with the single us layout)
    else:
        assert len(letters) >= 6                                    # pass: the layout had the letters
    assert any("beyond Latin-1" in line for line in (rig.shell.logs / "run.err").read_text(errors="replace").splitlines()), \
        "the loss is not logged"
    assert rig.call("text.type", {"text": "ok"}) == {"typed": 2}    # still alive afterwards
    rig.win.wait_for(lambda ls: rig.win.text() == "ok")
    assert rig.call("focus.get")["wm_class"] == TESTWIN_CLASS


def test_text_type_of_300_characters_takes_about_a_millisecond_each_and_all_arrive(rig):
    started = time.monotonic()
    assert rig.call("text.type", {"text": "x" * 300}, timeout=10) == {"typed": 300}
    elapsed = time.monotonic() - started
    rig.win.wait_for(lambda ls: len(rig.win.text()) == 300, 10)
    assert elapsed < 4.0                                            # the daemon allows 2 s plus 10 ms per character


# ---------------------------------------------------------------- failures, notifications, disable

def test_bad_requests_are_answered_with_errors_and_leave_the_extension_and_the_keyboard_intact(rig):
    bad = [("keys.send", {"codes": []}, "codes must be a list"), ("keys.send", {"codes": [0]}, "not an evdev key code"),
           ("keys.send", {"codes": [768]}, "not an evdev key code"), ("keys.send", {"codes": ["29"]}, "not an evdev key code"),
           ("keys.send", {"codes": "x"}, "codes must be a list"), ("keys.send", {"codes": list(range(1, 10))}, "codes must be a list"),
           ("keys.send", {"codes": [29], "delay_ms": -1}, "delay_ms"), ("keys.send", {}, "codes must be a list"),
           ("clipboard.set", {"text": 5}, "text must be a string"), ("clipboard.set", {}, "text must be a string"),
           ("text.type", {}, "text must be a string"), ("text.type", {"text": None}, "text must be a string")]
    for method, params, message in bad:
        with pytest.raises(FakeError, match=message):
            rig.call(method, params)
    before = rig.lines()
    assert rig.call("keys.send", {"codes": [29, 47]}) is True       # still works, and no modifier was left pressed
    wait_until(lambda: len(key_events(rig.win, before)) == 4, what="the chord")
    assert key_events(rig.win, before)[-1][:2] == ("release", CTRL)
    state = rig.shell.eval_js("1")
    assert state[0] and len(rig.fake.hellos()) == 1                 # no reconnect
    problems = log_problems(rig.shell.logs)                         # each refusal is logged once by the client, nothing else is
    assert len(problems) == len(bad) and all(re.search(r"\[local-whisper\] (keys\.send|clipboard\.set|text\.type) failed: ", p) for p in problems)
    assert not any("JS ERROR" in p for p in problems)


def test_a_notify_event_shows_a_notification_and_odd_fields_fall_back_to_defaults(rig):
    rig.fake.push({"t": "notify", "title": "local-whisper", "body": "Pasted"})
    wait_until(lambda: ("local-whisper", "Pasted") in tray(rig.shell), what="the notification")
    rig.fake.push({"t": "notify", "title": None, "body": 5})
    rig.fake.push({"t": "notify"})
    rig.fake.push({"t": "notify", "title": "Милий", "body": "Привіт <b>&</b>"})
    wait_until(lambda: ("Милий", "Привіт <b>&</b>") in tray(rig.shell), what="the Cyrillic notification")
    assert tray(rig.shell).count(("local-whisper", "")) >= 2
    assert rig.call("focus.get")["wm_class"] == TESTWIN_CLASS       # the connection is fine
    assert log_problems(rig.shell.logs) == []


def test_disable_during_typing_releases_the_keyboard_and_enable_brings_it_back(rig):
    assert len(virtual_keyboards(rig.shell)) == 1
    answers = {}

    def long_text():
        try:
            answers["typed"] = rig.call("text.type", {"text": "y" * 1000}, timeout=8)
        except FakeError as exc:
            answers["error"] = str(exc)

    typing = threading.Thread(target=long_text)
    typing.start()
    time.sleep(0.5)
    ok, disabled = rig.shell.eval_js(f"lwHarness.Main.extensionManager.disableExtension('{EXTENSION}')")
    assert ok and disabled is True
    wait_until(lambda: not rig.fake.clients(), what="the socket closed")
    assert virtual_keyboards(rig.shell) == []                       # the virtual keyboard went with the extension
    time.sleep(1.0)
    seen = rig.win.text().count("y")
    assert 0 < seen < 1000                                          # typing stopped where disable() cut it
    time.sleep(1.0)
    assert rig.win.text().count("y") == seen                        # and never resumed
    events = key_events(rig.win)
    assert len([e for e in events if e[0] == "press"]) == len([e for e in events if e[0] == "release"]), "a key is stuck"
    assert events[-1][0] == "release"
    typing.join(12)

    mark = rig.fake.mark()
    ok, enabled = rig.shell.eval_js(f"lwHarness.Main.extensionManager.enableExtension('{EXTENSION}')")
    assert ok and enabled is True
    rig.fake.wait_hello(10, since=mark)
    assert wait_until(lambda: len(virtual_keyboards(rig.shell)) == 1, what="the virtual keyboard again")
    rig.call("clipboard.set", {"text": "back", "primary": True})
    before = rig.lines()
    assert rig.call("keys.send", {"codes": [29, 47]}) is True
    wait_until(lambda: len(key_events(rig.win, before)) == 4, what="the chord after enable")
    problems = log_problems(rig.shell.logs)                         # the one request that disable() cancelled is logged, nothing else
    assert len(problems) == 1 and "text.type failed: the extension is disabled" in problems[0]


# ---------------------------------------------------------------- the daemon's shell backend end to end

class LoopThread:
    """An asyncio loop on a thread, so the real daemon runs while the test waits on the nested shell."""

    def __init__(self):
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True, name="real-daemon")
        self.thread.start()

    def run(self, coro, timeout=20):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    def call(self, fn, *args):
        async def runner():
            return fn(*args)
        return self.run(runner())

    def close(self):
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(timeout=5)
        self.loop.close()


class RefusingRunner:
    """The insertion commands (ydotool, wl-copy, xclip) must never run: the shell backend has to carry the dictation."""

    def __init__(self):
        self.calls = []

    async def __call__(self, argv, **kwargs):
        self.calls.append(list(argv))
        raise AssertionError(f"the test must not run {argv[0]}")


def lwctl(*args, timeout=150):
    res = subprocess.run([sys.executable, "-m", "localwhisper.cli", *args], cwd=LINUX, capture_output=True, text=True,
                         timeout=timeout, env=dict(os.environ, PYTHONPATH=str(LINUX)))
    return res.returncode, res.stdout, res.stderr


def feed():
    code, out, err = lwctl("feed", str(AUDIO / "en_hello.wav"), "--lang", "en", "--speed", "50", "--daemon", "--timeout", "120",
                           "--provider", "whispercpp:http://127.0.0.1:8003/inference")
    assert code == 0, (out, err, paths.log_file().read_text(errors="replace")[-3000:])
    return json.loads(out.strip().splitlines()[-1])


@pytest.mark.server
def test_lwctl_feed_through_the_real_daemon_pastes_and_types_into_the_nested_window_through_the_shell_backend(make_nested_shell, lw_dirs):
    (paths.lw_home() / "model").write_text("API")
    (paths.lw_home() / "api.json").write_text(json.dumps({
        "providers": [{"kind": "whispercpp", "url": "http://127.0.0.1:8003/inference", "health_url": "http://127.0.0.1:8003/health"}],
        "local": {"server_url": "http://127.0.0.1:8003/inference"}}))
    config.set_output_mode("paste")
    config.set_enter_mode(True)                                     # the Return key goes through keys.send as well
    runner = RefusingRunner()
    daemon = Daemon(Options(test_hooks=True, hotkey=False, inserter="real", fallback_ui=False), runner=runner,
                    focus_active_secs=0.05, focus_idle_secs=0.2)
    loop = LoopThread()
    try:
        loop.run(daemon.start())
        shell = make_nested_shell(extensions=[EXTENSION], extra_env={"LW_TEST": "1", "LW_RUNTIME_DIR": str(lw_dirs.runtime)})
        wait_until(lambda: loop.call(lambda: all(daemon.server.client_with(c) for c in ("clipboard", "keys", "type", "focus", "notify"))),
                   20, "the extension to connect with every capability")
        win = shell.start_testwin()
        win.wait_for(lambda ls: "FOCUS in" in ls, 10)
        focus = wait_until(lambda: loop.call(daemon.focus_cache.fetch), 10, "the daemon to learn the focus from the extension")
        assert focus["wm_class"] == TESTWIN_CLASS and focus["pid"] == win.proc.pid

        # the daemon's own notification reaches the extension, which shows it
        loop.call(daemon.notify, "Hello from the daemon")
        wait_until(lambda: ("local-whisper", "Hello from the daemon") in tray(shell), 10, "the daemon notification")

        # paste mode: clipboard.set (CLIPBOARD and PRIMARY) then Ctrl+V, then Return after 0.15 s
        before = len(win.lines())
        result = feed()
        assert result["text"] == HELLO and result["inserted"] is True and result["mode"] == "paste" and result["target_ok"] is True
        win.wait_for(lambda ls: win.text() == HELLO, 15)
        assert clipboard(shell, "CLIPBOARD") == HELLO and clipboard(shell, "PRIMARY") == HELLO
        events = wait_until(lambda: (lambda e: e if any(x[:2] == ("press", RETURN) for x in e) else None)(key_events(win, before)),
                            10, "the Return key of the enter setting")
        assert [e[:2] for e in events[:4]] == [("press", CTRL), ("press", V), ("release", V), ("release", CTRL)]
        code, out, _ = lwctl("last-insert")
        assert code == 0 and out.strip() == HELLO
        assert "insert: paste via shell" in paths.log_file().read_text(errors="replace")

        # type mode: text.type of the same sentence, appended at the cursor
        config.set_output_mode("type")
        config.set_enter_mode(False)
        result = feed()
        assert result["text"] == HELLO and result["inserted"] is True and result["mode"] == "type"
        win.wait_for(lambda ls: win.text() == HELLO + HELLO, 15)
        assert "insert: type via shell" in paths.log_file().read_text(errors="replace")

        assert runner.calls == [], "an external insertion command ran"
    finally:
        loop.run(daemon.stop())
        loop.close()
    assert log_problems(shell.logs) == []


def test_type_mode_pastes_cyrillic_and_still_types_ascii_through_the_real_daemon_and_the_shell_backend(make_nested_shell, lw_dirs):
    """Mutter drops the key symbols of a layout it does not have (the single `us` layout of the nested
    session has no Cyrillic) while `text.type` answers `typed: 6`, so the daemon sends a text with a
    non-ASCII character through the clipboard and Ctrl+V in `type` mode. The window must hold the
    whole Cyrillic text, and ASCII must still be typed by key symbols."""
    runner = RefusingRunner()
    daemon = Daemon(Options(test_hooks=True, hotkey=False, inserter="real", fallback_ui=False), runner=runner,
                    focus_active_secs=0.05, focus_idle_secs=0.2)
    loop = LoopThread()
    try:
        loop.run(daemon.start())
        shell = make_nested_shell(extensions=[EXTENSION], extra_env={"LW_TEST": "1", "LW_RUNTIME_DIR": str(lw_dirs.runtime)})
        wait_until(lambda: loop.call(lambda: all(daemon.server.client_with(c) for c in ("clipboard", "keys", "type"))),
                   20, "the extension to connect with every capability")
        win = shell.start_testwin()
        win.wait_for(lambda ls: "FOCUS in" in ls, 10)
        inserter = daemon.real_inserter

        before = len(win.lines())
        assert loop.run(inserter.insert(CYRILLIC, "type", TESTWIN_CLASS)) == "shell"
        win.wait_for(lambda ls: win.text() == CYRILLIC, 15)
        assert clipboard(shell, "CLIPBOARD") == CYRILLIC
        events = key_events(win, before)
        assert [e[:2] for e in events[:4]] == [("press", CTRL), ("press", V), ("release", V), ("release", CTRL)]
        assert "insert: type mode - 11 of 13 characters are not ASCII" in paths.log_file().read_text(errors="replace")

        assert loop.run(inserter.insert(" ok", "type", TESTWIN_CLASS)) == "shell"
        win.wait_for(lambda ls: win.text() == CYRILLIC + " ok", 15)
        assert "insert: type via shell (3 chars)" in paths.log_file().read_text(errors="replace")
        assert runner.calls == [], "an external insertion command ran"
    finally:
        loop.run(daemon.stop())
        loop.close()
    assert [p for p in log_problems(shell.logs) if "beyond Latin-1" not in p] == []
