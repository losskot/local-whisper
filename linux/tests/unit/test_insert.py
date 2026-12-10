"""Insertion backends, key codes, paste rules, sounds and notifications (T10).

Nothing here touches the live session: backends run through a recording fake runner, a fake UI
client or fake executables that sit alone on PATH inside a temporary directory (so the real
`wl-copy`, `xclip`, `ydotool`, `pw-play` and `notify-send` are unreachable) and the
`forbidden_calls` guard of conftest stays active throughout.
"""

import asyncio
import json
import sys
import time

import pytest

from localwhisper import config, insert, notify, paths, sounds
from localwhisper.controller import Controller, MemoryInserter, Timings
from localwhisper.insert import (InsertError, Inserter, chord_for, is_terminal, key_events,
                                 paste_rule_for, resolve_keystroke, typeable_count, wl_copy_argv, xclip_argv,
                                 ydotool_key_argv, ydotool_type_argv)
from localwhisper.runner import RunResult
from localwhisper.textproc import NO_CAPITALIZE_APPS, is_no_capitalize_app

CYRILLIC = "Привіт, світе"
WL_COPY = ["wl-copy", "--type", "text/plain;charset=utf-8"]
WL_COPY_PRIMARY = ["wl-copy", "--primary", "--type", "text/plain;charset=utf-8"]
XCLIP = ["xclip", "-selection", "clipboard"]
CTRL_V = ["ydotool", "key", "29:1", "47:1", "47:0", "29:0"]
CTRL_SHIFT_V = ["ydotool", "key", "29:1", "42:1", "47:1", "47:0", "42:0", "29:0"]


def log_text():
    return paths.log_file().read_text() if paths.log_file().exists() else ""


# ---------------------------------------------------------------- fakes

class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class FakeRunner:
    """The injectable runner: records every command and answers per program name with a
    RunResult, an exception to raise, or "hang" (never answers, so the 2 s limit fires)."""

    def __init__(self, journal, **behaviour):
        self.journal = journal
        self.calls = []                 # (argv, stdin bytes, capture)
        self.behaviour = behaviour

    async def __call__(self, argv, *, input=None, timeout=2.0, capture=True, env=None):
        self.calls.append((list(argv), input, capture))
        self.journal.append(("run", list(argv)))
        what = self.behaviour.get(argv[0], RunResult(0))
        if isinstance(what, str) and what == "hang":
            await asyncio.sleep(30)
        if isinstance(what, BaseException):
            raise what
        return what

    def argvs(self):
        return [c[0] for c in self.calls]


class FakeClient:
    """A UI client (the Shell extension) as `Inserter` sees it: caps and `await request(...)`."""

    def __init__(self, journal, caps=("clipboard", "keys", "type"), typed=None, hang=(), fail=()):
        self.journal, self.caps, self.typed, self.hang, self.fail = journal, tuple(caps), typed, set(hang), set(fail)
        self.requests = []

    async def request(self, method, params):
        await asyncio.sleep(0)                                  # a real request yields to the loop
        self.requests.append((method, params))
        self.journal.append(("ui", method, params))
        if method in self.hang:
            await asyncio.sleep(30)
        if method in self.fail:
            raise ConnectionError("client gone")
        if method == "text.type":
            return {"typed": len(params["text"]) if self.typed is None else self.typed}
        return True


class FakeUi:
    def __init__(self, client=None):
        self.client = client

    def client_with(self, cap):
        return self.client if self.client is not None and cap in self.client.caps else None


class Rig:
    """An Inserter wired to fakes. `timeout` is short so a hanging fake costs milliseconds."""

    def __init__(self, *, client=None, timeout=0.05, **runner_behaviour):
        self.journal = []
        self.clock = Clock()
        self.client = FakeClient(self.journal, **client) if isinstance(client, dict) else client
        if self.client is not None:
            self.client.journal = self.journal
        self.ui = FakeUi(self.client)
        self.runner = FakeRunner(self.journal, **runner_behaviour)
        self.notes, self.sleeps = [], []

        async def sleep(secs):
            self.sleeps.append(secs)
            self.journal.append(("sleep", secs))

        self.ins = Inserter(self.ui, runner=self.runner, notify=self.notes.append, clock=self.clock,
                            sleep=sleep, timeout=timeout)

    def ui_methods(self):
        return [r[0] for r in self.client.requests] if self.client else []


def write_setting(name, text):
    (paths.lw_home() / name).write_text(text)


# ---------------------------------------------------------------- argv of the commands

def test_clipboard_and_key_commands_have_the_argv_of_the_plan():
    assert wl_copy_argv() == WL_COPY and wl_copy_argv(primary=True) == WL_COPY_PRIMARY
    assert xclip_argv() == XCLIP and xclip_argv(primary=True) == ["xclip", "-selection", "primary"]
    assert ydotool_key_argv([29, 47]) == CTRL_V
    assert ydotool_key_argv([29, 42, 47]) == CTRL_SHIFT_V
    assert key_events([42, 110]) == ["42:1", "110:1", "110:0", "42:0"]
    assert ydotool_type_argv("-x hello") == ["ydotool", "type", "--", "-x hello"]


def test_chord_for_gives_the_plan_values_for_a_terminal_a_browser_and_a_rule():
    assert chord_for(app="gnome-terminal-server") == [29, 42, 47]
    assert chord_for(app="google-chrome") == [29, 47]
    assert chord_for(app="x", rule="shift+insert") == [42, 110]
    assert chord_for() == [29, 47] and chord_for(app=None, rule=None) == [29, 47]


def test_a_rule_beats_the_app_and_is_read_leniently_while_an_unknown_rule_is_ignored():
    assert chord_for(app="kitty", rule="ctrl+v") == [29, 47]
    assert chord_for(app="chrome", rule="Ctrl+Shift+V") == [29, 42, 47]
    assert chord_for(app="chrome", rule="shift + control + v") == [29, 42, 47]
    assert chord_for(app="kitty", rule="alt+x") == [29, 42, 47] and chord_for(app="chrome", rule="alt+x") == [29, 47]


# ---------------------------------------------------------------- terminal and no-capitalise lists (SPEC 7.3)

SPEC_7_3_TERMINALS = ["gnome-terminal-server", "org.gnome.Terminal", "org.gnome.Ptyxis", "ptyxis", "kitty",
                      "alacritty", "foot", "wezterm", "org.wezfurlong.wezterm", "konsole", "xterm", "tilix",
                      "com.gexperts.Tilix", "terminator", "guake"]
SPEC_7_3_EDITORS = ["code", "code-url-handler", "vscodium", "cursor", "sublime_text", "dev.zed.Zed", "zed", "atom",
                    "org.gnome.Builder", "emacs", "gvim"]


def test_the_terminal_set_is_the_terminal_subset_of_spec_7_3_plus_hyper():
    assert insert.TERMINAL_APPS == {t.lower() for t in SPEC_7_3_TERMINALS} | {"hyper"}
    for app in SPEC_7_3_TERMINALS + ["hyper", "GNOME-Terminal-Server", "org.gnome.Ptyxis.desktop"]:
        assert is_terminal(app) and chord_for(app=app) == [29, 42, 47], app
    for app in SPEC_7_3_EDITORS + ["google-chrome", "firefox", "jetbrains-idea", "nautilus", "", None]:
        assert not is_terminal(app) and chord_for(app=app) == [29, 47], app


def test_the_app_may_be_an_id_a_focus_get_mapping_or_a_signature_and_any_field_matches():
    from localwhisper.focus import Signature
    assert chord_for(app={"app_id": "", "wm_class": "Alacritty"}) == [29, 42, 47]
    assert chord_for(app={"app_id": "com.example.Terminal", "desktop_id": "org.gnome.Ptyxis"}) == [29, 42, 47]
    assert chord_for(app=Signature(app_id="x", wm_class="kitty")) == [29, 42, 47]
    assert chord_for(app=Signature(app_id="Alacritty", atspi_name="Alacritty", source="atspi")) == [29, 42, 47]
    assert chord_for(app=Signature(app_id="firefox", wm_class="firefox")) == [29, 47]


def test_every_terminal_is_also_a_no_capitalise_app_and_the_whole_spec_7_3_list_is_covered():
    assert {t.lower() for t in SPEC_7_3_TERMINALS} <= set(NO_CAPITALIZE_APPS)
    for app in SPEC_7_3_TERMINALS + SPEC_7_3_EDITORS + ["jetbrains-idea", "jetbrains-pycharm", "Alacritty"]:
        assert is_no_capitalize_app(app), app
    for app in ["google-chrome", "firefox", "nautilus", "libreoffice-writer", "hyper"]:
        assert not is_no_capitalize_app(app), app
    write_setting("no_capitalize", "# mine\nmy-ide\nlocal-*\n")
    assert is_no_capitalize_app("my-ide") and is_no_capitalize_app("local-notes") and not is_no_capitalize_app("other")


# ---------------------------------------------------------------- key names for the hooks

def test_resolve_keystroke_turns_modifier_and_key_names_into_evdev_codes():
    assert resolve_keystroke(["ctrl"], "a") == [29, 30]
    assert resolve_keystroke(["ctrl", "shift"], "V") == [29, 42, 47]
    assert resolve_keystroke([], "Return") == [28] and resolve_keystroke(None, "escape") == [1]
    assert resolve_keystroke("alt", "f4") == [56, 62] and resolve_keystroke(["super"], "space") == [125, 57]
    assert resolve_keystroke(["cmd"], "c") == [29, 46]              # a ported Mac hook: Cmd means Ctrl
    assert resolve_keystroke(["ctrl", "control"], "ctrl") == [29]   # no key is pressed twice


@pytest.mark.parametrize("mods,key", [(["hyper"], "a"), ([], "nokey"), (["ctrl"], "")])
def test_resolve_keystroke_rejects_unknown_names(mods, key):
    with pytest.raises(ValueError):
        resolve_keystroke(mods, key)


def test_the_key_table_agrees_with_the_kernel_constants():
    ecodes = pytest.importorskip("evdev.ecodes")                    # constants only, no device is opened
    for name, code in insert.KEY_CODES.items():
        if len(name) == 1 and name.isalnum():
            assert code == getattr(ecodes, "KEY_" + name.upper()), name
        elif name.startswith("f") and name[1:].isdigit():
            assert code == getattr(ecodes, "KEY_" + name.upper()), name
    for name, kernel in (("enter", "KEY_ENTER"), ("insert", "KEY_INSERT"), ("pagedown", "KEY_PAGEDOWN"),
                         ("backspace", "KEY_BACKSPACE"), ("tab", "KEY_TAB"), ("space", "KEY_SPACE"),
                         ("up", "KEY_UP"), ("end", "KEY_END"), ("slash", "KEY_SLASH"), ("grave", "KEY_GRAVE")):
        assert insert.KEY_CODES[name] == getattr(ecodes, kernel), name
    assert (insert.KEY_CTRL, insert.KEY_SHIFT, insert.KEY_ALT, insert.KEY_SUPER) == (
        ecodes.KEY_LEFTCTRL, ecodes.KEY_LEFTSHIFT, ecodes.KEY_LEFTALT, ecodes.KEY_LEFTMETA)


# ---------------------------------------------------------------- paste_rules

RULES = """\
# app id              chord           delay
gnome-terminal-server ctrl+v
google-chrome         shift+insert
royal-tsx = default 800
slow-vnc: ctrl+v, delay=300
jetbrains-*           ctrl+shift+v    50
org.example.App.desktop  delay=120
broken-line           alt+q
nochord
"""


def test_paste_rules_map_an_app_to_a_chord_and_a_delay_and_a_bad_line_is_logged_and_skipped():
    rule = lambda app: paste_rule_for(app, RULES)
    assert rule("gnome-terminal-server") == insert.PasteRule("ctrl+v", 0)
    assert rule("Google-Chrome") == insert.PasteRule("shift+insert", 0)
    assert rule("royal-tsx") == insert.PasteRule(None, 800)
    assert rule("slow-vnc") == insert.PasteRule("ctrl+v", 300)
    assert rule("jetbrains-idea") == insert.PasteRule("ctrl+shift+v", 50)
    assert rule("org.example.App") == insert.PasteRule(None, 120)
    assert rule("firefox") is None and rule("broken-line") is None and rule(None) is None
    text = log_text()
    assert "paste_rules line 8 ignored (unknown chord 'alt+q')" in text
    assert "paste_rules line 9 ignored (no chord or delay)" in text


def test_the_rules_file_is_read_at_each_use_and_a_missing_file_is_no_rule():
    assert paste_rule_for("google-chrome") is None
    write_setting("paste_rules", "google-chrome shift+insert\n")
    assert paste_rule_for("google-chrome").chord == "shift+insert"
    write_setting("paste_rules", "google-chrome ctrl+v\n")
    assert paste_rule_for("google-chrome").chord == "ctrl+v"


# ---------------------------------------------------------------- shell backend

def test_the_shell_backend_sends_clipboard_set_then_keys_send_through_the_ui_client(run):
    async def body():
        rig = Rig(client={})
        assert await rig.ins.insert(CYRILLIC, "paste", "google-chrome") == "shell"
        assert rig.client.requests == [("clipboard.set", {"text": CYRILLIC, "primary": True}),
                                       ("keys.send", {"codes": [29, 47], "delay_ms": 10})]
        assert rig.runner.calls == []                               # no process, so no ydotool and no wl-copy
        assert rig.sleeps == [0.05]                                 # the clipboard settles before the chord
        assert [e[0] for e in rig.journal] == ["ui", "sleep", "ui"]
    run(body())


def test_the_shell_backend_uses_the_terminal_chord_and_a_rule_for_the_focused_app(run):
    async def body():
        rig = Rig(client={})
        await rig.ins.insert("x", "paste", "org.gnome.Ptyxis")
        assert rig.client.requests[-1][1]["codes"] == [29, 42, 47]
        write_setting("paste_rules", "org.gnome.Ptyxis shift+insert\n")
        await rig.ins.insert("x", "paste", "org.gnome.Ptyxis")
        assert rig.client.requests[-1][1]["codes"] == [42, 110]
    run(body())


def test_paste_delay_ms_waits_between_the_clipboard_and_the_chord_and_before_the_enter_key(run):
    async def body():
        write_setting("paste_rules", "royal-tsx default 800\n")
        rig = Rig(client={})
        await rig.ins.insert("remote text", "paste", "royal-tsx")
        await rig.ins.press_enter()
        assert [e[1] for e in rig.journal] == ["clipboard.set", pytest.approx(0.85), "keys.send", "keys.send"]
        assert rig.client.requests[1][1]["codes"] == [29, 47] and rig.client.requests[2][1]["codes"] == [28]
    run(body())


def test_a_client_without_the_clipboard_and_keys_capabilities_is_not_a_backend(run):
    async def body():
        rig = Rig(client={"caps": ("overlay", "menu", "notify")})
        assert await rig.ins.insert("hello", "paste") == "ydotool"
        assert rig.client.requests == []
        assert "insert: shell failed" not in log_text()
    run(body())


# ---------------------------------------------------------------- ydotool backend and clipboard writers

def test_the_ydotool_backend_sets_the_clipboard_then_sends_the_chord_by_key_code(run):
    async def body():
        rig = Rig()
        assert await rig.ins.insert(CYRILLIC, "paste", "google-chrome") == "ydotool"
        assert rig.runner.argvs() == [WL_COPY, WL_COPY_PRIMARY, CTRL_V]
        assert [c[1] for c in rig.runner.calls] == [CYRILLIC.encode(), CYRILLIC.encode(), None]
        assert [c[2] for c in rig.runner.calls][:2] == [False, False]   # writers leave a child behind: no pipes
        assert [e[0] for e in rig.journal] == ["run", "run", "sleep", "run"]
        await rig.ins.insert("x", "paste", "gnome-terminal-server")
        assert rig.runner.argvs()[-1] == CTRL_SHIFT_V
    run(body())


def test_the_clipboard_writer_falls_from_wl_copy_to_xclip_and_the_working_one_is_remembered(run):
    async def body():
        rig = Rig(**{"wl-copy": FileNotFoundError("wl-copy")})
        await rig.ins.insert(CYRILLIC, "paste")
        assert rig.runner.argvs() == [WL_COPY, XCLIP, ["xclip", "-selection", "primary"], CTRL_V]
        rig.runner.calls.clear()
        await rig.ins.insert("again", "paste")
        assert rig.runner.argvs() == [XCLIP, ["xclip", "-selection", "primary"], CTRL_V]      # wl-copy is not retried
        rig.runner.behaviour["xclip"] = RunResult(1, b"", b"Error: Can't open display")
        rig.runner.behaviour["wl-copy"] = RunResult(0)
        rig.runner.calls.clear()
        await rig.ins.insert("third", "paste")
        assert rig.runner.argvs() == [XCLIP, WL_COPY, WL_COPY_PRIMARY, CTRL_V]               # and wl-copy takes over
    run(body())


def test_a_failing_primary_selection_does_not_fail_the_paste(run):
    async def body():
        rig = Rig()
        calls = []

        async def runner(argv, **kw):
            calls.append(argv)
            return RunResult(1, b"", b"primary selection unsupported") if "--primary" in argv else RunResult(0)
        rig.ins.writers._runner = runner
        rig.ins.ydotool._runner = runner
        assert await rig.ins.insert("hello", "paste") == "ydotool"
        assert "insert: wl-copy did not set PRIMARY (wl-copy exited 1: primary selection unsupported)" in log_text()
    run(body())


# ---------------------------------------------------------------- order, unhealthy flag, fallbacks

def test_a_shell_timeout_falls_to_ydotool_and_the_shell_is_retried_after_30_seconds(run):
    async def body():
        rig = Rig(client={"hang": ["keys.send"]})
        assert await rig.ins.insert("one", "paste") == "ydotool"                 # shell timed out in the same call
        assert rig.ui_methods() == ["clipboard.set", "keys.send"]
        assert rig.runner.argvs()[-1] == CTRL_V
        assert "insert: shell failed (TimeoutError) - skipped for 30s" in log_text()

        rig.clock.now += 29.9
        assert await rig.ins.insert("two", "paste") == "ydotool"
        assert rig.ui_methods() == ["clipboard.set", "keys.send"]                # not asked while flagged

        rig.clock.now += 0.2                                                     # 30.1 s after the failure
        rig.client.hang.clear()
        assert await rig.ins.insert("three", "paste") == "shell"
        assert rig.ui_methods() == ["clipboard.set", "keys.send", "clipboard.set", "keys.send"]
        assert "insert: shell works again" in log_text()
        assert await rig.ins.insert("four", "paste") == "shell" and log_text().count("works again") == 1
    run(body())


def test_a_ui_client_that_raises_is_flagged_like_a_timeout(run):
    async def body():
        rig = Rig(client={"fail": ["clipboard.set"]})
        assert await rig.ins.insert("one", "paste") == "ydotool"
        assert "insert: shell failed (ConnectionError: client gone)" in log_text()
    run(body())


def test_no_ui_client_is_not_a_failure_so_the_shell_is_used_as_soon_as_one_connects(run):
    async def body():
        rig = Rig()
        assert await rig.ins.insert("one", "paste") == "ydotool"
        rig.ui.client = FakeClient(rig.journal)
        rig.client = rig.ui.client
        assert await rig.ins.insert("two", "paste") == "shell"
        assert "skipped for" not in log_text()
    run(body())


def test_without_any_key_backend_the_text_stays_on_the_clipboard_with_a_notification_and_an_error(run):
    async def body():
        rig = Rig(ydotool=RunResult(1, b"", b"failed to connect socket"))
        with pytest.raises(InsertError, match="paste keys"):
            await rig.ins.insert(CYRILLIC, "paste", "google-chrome")
        assert rig.notes == ["Copied - paste manually"]
        assert rig.runner.argvs() == [WL_COPY, WL_COPY_PRIMARY, CTRL_V, WL_COPY, WL_COPY_PRIMARY]
        assert "insert: ydotool failed (BackendError: ydotool exited 1: failed to connect socket)" in log_text()
        rig.runner.calls.clear()
        with pytest.raises(InsertError):                                         # flagged: ydotool is not asked again
            await rig.ins.insert("next", "paste")
        assert CTRL_V not in rig.runner.argvs() and rig.notes == ["Copied - paste manually"] * 2
    run(body())


def test_when_no_clipboard_writer_works_either_the_error_says_so_and_no_one_is_told_it_was_copied(run):
    async def body():
        rig = Rig(**{"wl-copy": FileNotFoundError(), "xclip": FileNotFoundError()})
        with pytest.raises(InsertError, match="no clipboard writer worked"):
            await rig.ins.insert("lost", "paste")
        assert rig.notes == []
        assert CTRL_V not in rig.runner.argvs()                                  # no chord without text to paste
        await rig.ins.keystroke(["ctrl"], "a")                                   # a missing writer does not flag ydotool
        assert rig.runner.argvs()[-1] == ["ydotool", "key", "29:1", "30:1", "30:0", "29:0"]
    run(body())


def test_a_shell_whose_keys_fail_after_the_clipboard_was_set_falls_through_to_ydotool_in_one_call(run):
    async def body():
        rig = Rig(client={"fail": ["keys.send"]})
        assert await rig.ins.insert("hello", "paste", "kitty") == "ydotool"
        assert rig.runner.argvs()[-1] == CTRL_SHIFT_V
    run(body())


# ---------------------------------------------------------------- copy mode

def test_copy_mode_only_sets_the_clipboard_and_sends_no_keys_and_no_notification(run):
    async def body():
        rig = Rig(client={})
        assert await rig.ins.insert(CYRILLIC, "copy", "kitty") == "shell"
        assert rig.client.requests == [("clipboard.set", {"text": CYRILLIC, "primary": True})]
        rig2 = Rig()
        assert await rig2.ins.insert(CYRILLIC, "copy") == "wl-copy"
        assert rig2.runner.argvs() == [WL_COPY, WL_COPY_PRIMARY] and rig2.notes == [] and rig2.sleeps == []
        rig3 = Rig(**{"wl-copy": FileNotFoundError(), "xclip": FileNotFoundError()})
        with pytest.raises(InsertError):
            await rig3.ins.insert("x", "copy")
    run(body())


# ---------------------------------------------------------------- type mode

def test_type_mode_with_the_extension_types_ascii_through_it_and_keeps_the_clipboard_alone(run):
    async def body():
        rig = Rig(client={})
        assert await rig.ins.insert("Hello, World! 100% (done)", "type") == "shell"
        assert rig.client.requests == [("text.type", {"text": "Hello, World! 100% (done)"})] and rig.runner.calls == []
        assert "insert: type via shell (25 chars)" in log_text()
    run(body())


def test_type_mode_sends_text_with_a_non_ascii_character_through_the_paste_path_and_says_so(run):
    """Mutter drops a key symbol the active layout lacks and `ydotool type` sends US-layout codes, so
    typing is only trusted for ASCII (Cyrillic under `us` arrived as 0 of 6 letters while the reply said
    `typed: 6`)."""
    async def body():
        for text in ("Привіт", "Hello, Привіт", "naïve café", "it\u2019s done", "one \u2014 two"):
            rig = Rig(client={})
            assert await rig.ins.insert(text, "type", "google-chrome") == "shell"
            assert rig.client.requests == [("clipboard.set", {"text": text, "primary": True}),
                                           ("keys.send", {"codes": [29, 47], "delay_ms": 10})], text
            assert rig.runner.calls == []
        assert log_text().count("are not ASCII and typing sends the key symbols of the active layout - using paste instead") == 5
        assert "insert: type mode - 6 of 6 characters are not ASCII" in log_text()
        assert "insert: type mode - 6 of 13 characters are not ASCII" in log_text()
        assert "insert: paste via shell (6 chars, keys 29+47)" in log_text()
        rig = Rig(client={})                                                     # the chord is the one of the focused app
        await rig.ins.insert("Привіт", "type", "kitty")
        assert rig.client.requests[-1] == ("keys.send", {"codes": [29, 42, 47], "delay_ms": 10})
        write_setting("paste_rules", "royal-tsx shift+insert 800\n")
        rig = Rig(client={})
        await rig.ins.insert("Привіт", "type", "royal-tsx")
        assert rig.client.requests[-1] == ("keys.send", {"codes": [42, 110], "delay_ms": 10})
        assert rig.sleeps[-1] == pytest.approx(0.85)
    run(body())


def test_type_mode_with_a_non_ascii_text_behaves_like_paste_when_the_paste_cannot_be_sent(run):
    async def body():
        rig = Rig(ydotool=RunResult(1, b"", b"no socket"))
        with pytest.raises(InsertError):
            await rig.ins.insert("Привіт", "type")
        assert not any(a[:2] == ["ydotool", "type"] for a in rig.runner.argvs())
        assert WL_COPY in rig.runner.argvs() and rig.notes == ["Copied - paste manually"]
        rig2 = Rig(client={"fail": ["clipboard.set"]})                           # the extension fails: the next backend pastes
        assert await rig2.ins.insert("Привіт", "type", "gedit") == "ydotool"
        assert rig2.runner.argvs() == [WL_COPY, WL_COPY_PRIMARY, CTRL_V]
    run(body())


def test_typeable_count_is_the_number_of_characters_the_extension_sends():
    assert typeable_count("abc") == 3 and typeable_count("") == 0
    assert typeable_count("\tX\r\n\x01Y") == 4                                      # the nested test: Tab, X, Return, Y
    assert typeable_count("a\x7fb") == 2 and typeable_count("Привіт") == 6


def test_type_mode_that_delivered_fewer_characters_than_it_should_pastes_instead_and_logs_it(run):
    async def body():
        rig = Rig(client={"typed": 3})                                           # 3 of 6 characters delivered
        assert await rig.ins.insert("hello!", "type", "google-chrome") == "shell"
        assert rig.ui_methods() == ["text.type", "clipboard.set", "keys.send"]
        assert rig.client.requests[1] == ("clipboard.set", {"text": "hello!", "primary": True})
        assert "insert: type via shell delivered 3 of 6 characters - using paste instead" in log_text()
        rig0 = Rig(client={"typed": 0})                                          # nothing delivered
        assert await rig0.ins.insert("hello", "type", "kitty") == "shell"
        assert rig0.ui_methods() == ["text.type", "clipboard.set", "keys.send"]
        assert rig0.client.requests[2][1]["codes"] == [29, 42, 47]
        assert rig0.runner.calls == [] and "delivered 0 of 5 characters" in log_text()
        assert rig0.ins._health["shell"].usable()                                # a short count is not a broken backend
        rig0.client.typed = None                                                 # the next text is typed in full
        assert await rig0.ins.insert("again", "type") == "shell"
        assert rig0.ui_methods()[-1] == "text.type"
    run(body())


def test_type_mode_does_not_paste_when_the_count_matches_what_the_extension_is_meant_to_send(run):
    async def body():
        rig = Rig(client={"typed": 3})                                           # `a`, Tab, `b`: the control character is not typed
        assert await rig.ins.insert("a\tb\x01", "type") == "shell"
        assert rig.ui_methods() == ["text.type"] and rig.runner.calls == []
        rig2 = Rig(client={"typed": 99})                                         # more than expected is not a shortfall
        assert await rig2.ins.insert("abc", "type") == "shell"
        assert rig2.ui_methods() == ["text.type"]
    run(body())


def test_type_mode_whose_text_type_request_fails_types_ascii_through_ydotool(run):
    async def body():
        rig = Rig(client={"fail": ["text.type"]})
        assert await rig.ins.insert("hello", "type") == "ydotool"
        assert rig.runner.argvs() == [ydotool_type_argv("hello")]
        assert "insert: shell failed (ConnectionError: client gone)" in log_text()
    run(body())


def test_type_mode_without_the_extension_uses_ydotool_type_for_ascii(run):
    async def body():
        rig = Rig()
        assert await rig.ins.insert("hello world, 42 -x", "type") == "ydotool"
        assert rig.runner.argvs() == [["ydotool", "type", "--", "hello world, 42 -x"]]
    run(body())


def test_type_mode_without_the_extension_pastes_through_the_clipboard_for_non_ascii(run):
    async def body():
        rig = Rig()
        assert await rig.ins.insert(CYRILLIC, "type", "google-chrome") == "ydotool"
        assert rig.runner.argvs() == [WL_COPY, WL_COPY_PRIMARY, CTRL_V]
        assert not any(a[:2] == ["ydotool", "type"] for a in rig.runner.argvs())
        rig2 = Rig()
        await rig2.ins.insert("naïve café", "type", "kitty")
        assert rig2.runner.argvs()[-1] == CTRL_SHIFT_V
    run(body())


def test_a_failing_ydotool_type_falls_back_to_the_clipboard_paste(run):
    async def body():
        rig = Rig(ydotool=RunResult(1, b"", b"no socket"))
        with pytest.raises(InsertError):                                         # ydotool is the only key backend
            await rig.ins.insert("hello", "type")
        assert rig.runner.argvs()[0] == ydotool_type_argv("hello") and WL_COPY in rig.runner.argvs()
        assert rig.notes == ["Copied - paste manually"]
    run(body())


def test_an_unknown_mode_types_like_the_mac_and_an_empty_text_does_nothing(run):
    async def body():
        rig = Rig(client={})
        await rig.ins.insert("abc", "whatever")
        assert rig.client.requests == [("text.type", {"text": "abc"})]
        assert await rig.ins.insert("", "paste") is None and len(rig.client.requests) == 1
    run(body())


# ---------------------------------------------------------------- Return key and hook keystrokes

def test_press_enter_sends_return_through_the_first_working_backend(run):
    async def body():
        rig = Rig(client={})
        assert await rig.ins.press_enter() == "shell"
        assert rig.client.requests == [("keys.send", {"codes": [28], "delay_ms": 10})]
        rig2 = Rig()
        assert await rig2.ins.press_enter() == "ydotool"
        assert rig2.runner.argvs() == [["ydotool", "key", "28:1", "28:0"]]
        rig3 = Rig(ydotool=RunResult(1))
        with pytest.raises(InsertError, match="no backend could send keys"):
            await rig3.ins.press_enter()
    run(body())


def test_keystroke_sends_the_chord_as_codes_and_rejects_unknown_names_without_sending(run):
    async def body():
        rig = Rig(client={})
        assert await rig.ins.keystroke(["ctrl", "shift"], "v") == "shell"
        assert rig.client.requests == [("keys.send", {"codes": [29, 42, 47], "delay_ms": 10})]
        with pytest.raises(ValueError):
            await rig.ins.keystroke(["ctrl"], "nope")
        assert len(rig.client.requests) == 1
        rig2 = Rig()
        await rig2.ins.keystroke(["ctrl"], "z")
        assert rig2.runner.argvs() == [["ydotool", "key", "29:1", "44:1", "44:0", "29:0"]]
    run(body())


def test_the_memory_inserter_records_keystrokes_like_the_real_one_accepts_them():
    sink = MemoryInserter()
    sink.keystroke(("ctrl",), "a")
    sink.press_enter()
    assert sink.keystrokes == [(["ctrl"], "a")] and sink.events == [("keystroke", ["ctrl"], "a"), ("enter",)]


# ---------------------------------------------------------------- concurrency, rescue, privacy

def test_two_insertions_never_interleave_their_clipboard_and_chord_steps(run):
    async def body():
        rig = Rig(client={})
        await asyncio.gather(rig.ins.insert("first", "paste"), rig.ins.insert("second", "paste"),
                             rig.ins.keystroke(["ctrl"], "a"))
        assert [(r[0], r[1].get("text") or r[1]["codes"]) for r in rig.client.requests] == [
            ("clipboard.set", "first"), ("keys.send", [29, 47]),
            ("clipboard.set", "second"), ("keys.send", [29, 47]),
            ("keys.send", [29, 30])]
    run(body())


def test_the_synchronous_clipboard_rescue_schedules_a_copy_inside_a_running_loop(run):
    async def body():
        rig = Rig()
        assert rig.ins.clipboard("rescued text") is None                          # returns at once
        await asyncio.sleep(0.05)
        assert rig.runner.argvs() == [WL_COPY, WL_COPY_PRIMARY]
        assert rig.runner.calls[0][1] == b"rescued text"
    run(body())


def test_the_synchronous_clipboard_rescue_works_without_a_loop_and_never_raises():
    rig = Rig(**{"wl-copy": FileNotFoundError(), "xclip": FileNotFoundError()})
    rig.ins.clipboard("nothing can take it")
    assert "insert: clipboard copy failed" in log_text()


def test_the_text_never_reaches_the_log(run):
    async def body():
        secret = "my secret dictation ключ"
        rig = Rig(client={"typed": 2})
        await rig.ins.insert(secret, "paste")
        await rig.ins.insert(secret, "type")
        rig2 = Rig(ydotool=RunResult(1, b"", b"nope"))
        with pytest.raises(InsertError):
            await rig2.ins.insert(secret, "paste")
        assert "secret" not in log_text() and "ключ" not in log_text()
    run(body())


# ---------------------------------------------------------------- the controller with the real inserter

def test_the_controller_inserts_through_the_real_inserter_and_records_a_failure_as_not_inserted(run):
    async def body():
        rig = Rig(client={})
        sounds_played = []
        ctl = Controller(inserter=rig.ins, play_sound=lambda *a: sounds_played.append(a[0]), notify=rig.notes.append,
                         clipboard=rig.ins.clipboard, get_mic=lambda: None, timings=Timings(overlay_linger_secs=0.01))
        await ctl.finish_insertion("Hello world.", "en", None)
        assert rig.client.requests[0] == ("clipboard.set", {"text": "Hello world.", "primary": True})
        assert ctl.last_insertion["inserted"] is True and sounds_played == ["Glass"]

        rig.client.fail.add("keys.send")                                         # the extension stops answering keys
        rig.ui.client = None                                                     # ... and then disconnects
        rig.runner.behaviour["ydotool"] = RunResult(1, b"", b"no socket")
        await ctl.finish_insertion("Second.", "en", None)
        await asyncio.sleep(0.05)
        assert ctl.last_insertion["inserted"] is False
        assert rig.notes == ["Copied - paste manually"]
        assert "insert: failed (InsertError" in log_text() and "text copied instead" in log_text()
        ctl.shutdown()
    run(body())


def test_enter_mode_presses_return_only_after_the_paste_and_its_delay_are_done(run):
    async def body():
        write_setting("enter", "on")
        write_setting("paste_rules", "kitty default 500\n")
        rig = Rig(client={})
        ctl = Controller(inserter=rig.ins, get_mic=lambda: None,
                         timings=Timings(enter_delay_secs=0.01, overlay_linger_secs=0.01))
        ctl.captured_app_id = "kitty"
        ctl.captured_app = "kitty"
        await ctl.finish_insertion("run it", "en", None)
        await asyncio.sleep(0.1)
        assert [e[1] for e in rig.journal if e[0] != "sleep"] == ["clipboard.set", "keys.send", "keys.send"]
        assert rig.journal[1] == ("sleep", pytest.approx(0.55))
        assert rig.client.requests[1][1]["codes"] == [29, 42, 47] and rig.client.requests[2][1]["codes"] == [28]
        ctl.shutdown()
    run(body())


# ---------------------------------------------------------------- the real runner with fake executables

def install_tools(tmp_path, monkeypatch, tools):
    """Fake executables alone on PATH. Each records its argv and stdin as one JSON line in
    rec/<name>.jsonl; `tools[name]` is extra Python run after recording."""
    bin_dir, rec = tmp_path / "fakebin", tmp_path / "rec"
    bin_dir.mkdir()
    rec.mkdir()
    for name, extra in tools.items():
        script = bin_dir / name
        script.write_text(f"#!{sys.executable}\nimport json, os, sys, time\n"
                          f"data = sys.stdin.buffer.read()\n"
                          f"open({str(rec / (name + '.jsonl'))!r}, 'a').write(json.dumps({{'argv': sys.argv[1:], "
                          f"'stdin': data.decode('utf-8', 'replace')}}) + '\\n')\n{extra}\n")
        script.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir))
    return rec


def recorded(rec, name, wait=3.0):
    path = rec / (name + ".jsonl")
    deadline = time.monotonic() + wait
    while not path.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def test_the_real_runner_feeds_stdin_to_the_clipboard_writer_and_runs_ydotool_with_the_chord(tmp_path, monkeypatch, run):
    rec = install_tools(tmp_path, monkeypatch, {"wl-copy": "", "ydotool": ""})
    run(Inserter().insert(CYRILLIC, "paste", "google-chrome"))
    assert recorded(rec, "wl-copy") == [{"argv": WL_COPY[1:], "stdin": CYRILLIC},
                                        {"argv": WL_COPY_PRIMARY[1:], "stdin": CYRILLIC}]
    assert recorded(rec, "ydotool") == [{"argv": CTRL_V[1:], "stdin": ""}]


def test_a_clipboard_writer_that_leaves_a_child_holding_its_output_does_not_stall_the_paste(tmp_path, monkeypatch, run):
    rec = install_tools(tmp_path, monkeypatch, {
        "xclip": "if os.fork() == 0:\n    time.sleep(2)\n    os._exit(0)",       # xclip serves the selection from a child
        "ydotool": ""})
    started = time.monotonic()
    run(Inserter(settle_secs=0).insert("x", "paste"))
    assert time.monotonic() - started < 1.5
    assert [c["argv"] for c in recorded(rec, "xclip")] == [["-selection", "clipboard"], ["-selection", "primary"]]


def test_the_real_runner_reports_a_nonzero_exit_and_a_hang_as_a_failed_backend(tmp_path, monkeypatch, run):
    install_tools(tmp_path, monkeypatch, {"wl-copy": "", "ydotool": "sys.stderr.write('no socket\\n'); sys.exit(3)"})
    with pytest.raises(InsertError):
        run(Inserter().insert("x", "paste"))
    assert "insert: ydotool failed (BackendError: ydotool exited 3: no socket)" in log_text()
    (tmp_path / "hang").mkdir()
    install_tools(tmp_path / "hang", monkeypatch, {"wl-copy": "time.sleep(10)", "xclip": "time.sleep(10)"})
    started = time.monotonic()
    with pytest.raises(InsertError, match="no clipboard writer worked"):
        run(Inserter(timeout=0.3).insert("y", "copy"))
    assert time.monotonic() - started < 2.0                                      # killed at the limit, not waited for


# ---------------------------------------------------------------- sounds

@pytest.fixture
def theme(tmp_path):
    directory = tmp_path / "theme"
    directory.mkdir()
    for filename in sounds.SOUND_FILES.values():
        (directory / filename).write_bytes(b"OggS")
    return directory


def test_every_mac_sound_name_has_its_freedesktop_file_and_volume_is_an_option(theme):
    assert sounds.SOUND_FILES == {"Pop": "message-new-instant.oga", "Tink": "audio-volume-change.oga",
                                  "Glass": "complete.oga", "Basso": "dialog-error.oga", "Morse": "message.oga"}
    assert sounds.play_command("Glass", dirs=[str(theme)]) == ["pw-play", str(theme / "complete.oga")]
    assert sounds.play_command("Tink", 0.15, dirs=[str(theme)]) == ["pw-play", "--volume", "0.15", str(theme / "audio-volume-change.oga")]
    assert sounds.play_command("Morse", 0.3, dirs=[str(theme)])[:3] == ["pw-play", "--volume", "0.3"]
    assert sounds.play_command("Nope", dirs=[str(theme)]) is None


def test_the_theme_is_searched_in_the_xdg_data_dirs_then_usr_share():
    dirs = sounds.sound_dirs({"XDG_DATA_DIRS": "/home/u/.local/share:/usr/share"})
    assert dirs[0] == "/home/u/.local/share/sounds/freedesktop/stereo" and "/usr/share/sounds/freedesktop/stereo" in dirs
    assert len(dirs) == len(set(dirs))


def test_a_sound_starts_a_player_without_waiting_and_a_missing_file_is_logged_once_not_raised(theme, tmp_path):
    started = []
    play = sounds.SoundPlayer(spawn=started.append, dirs=[str(theme)])
    assert play("Pop") is True and play("Tink", 0.15) is True
    assert started == [["pw-play", str(theme / "message-new-instant.oga")],
                       ["pw-play", "--volume", "0.15", str(theme / "audio-volume-change.oga")]]
    (theme / "complete.oga").unlink()
    assert play("Glass") is False and play("Glass") is False and play("Whatever") is False
    assert len(started) == 2
    assert log_text().count("sound: Glass not played (sound file not found)") == 1
    assert "sound: Whatever not played (unknown sound)" in log_text()


def test_sounds_never_raise_when_pw_play_is_missing_or_the_start_fails(theme):
    def missing(argv):
        raise FileNotFoundError(2, "No such file or directory", "pw-play")

    def broken(argv):
        raise PermissionError("denied")
    assert sounds.SoundPlayer(spawn=missing, dirs=[str(theme)])("Glass") is False
    assert sounds.SoundPlayer(spawn=broken, dirs=[str(theme)])("Basso") is False
    assert sounds.SoundPlayer(spawn=missing, dirs=[])("Pop") is False
    assert "sound: Glass not played (FileNotFoundError" in log_text()


def test_the_sounds_setting_off_silences_everything_and_is_read_at_each_call(theme):
    started = []
    play = sounds.SoundPlayer(spawn=started.append, dirs=[str(theme)])
    write_setting("sounds", "off\n")
    assert config.get_sounds() is False and play("Pop") is False and started == []
    write_setting("sounds", "on")
    assert config.get_sounds() is True and play("Pop") is True
    (paths.lw_home() / "sounds").unlink()
    assert config.get_sounds() is True


def test_the_real_spawn_starts_the_fake_player_and_returns_before_it_finishes(theme, tmp_path, monkeypatch):
    rec = install_tools(tmp_path, monkeypatch, {"pw-play": "time.sleep(0.5)"})
    play = sounds.SoundPlayer(dirs=[str(theme)])
    started = time.monotonic()
    assert play("Tink", 0.15) is True
    assert time.monotonic() - started < 0.3
    assert recorded(rec, "pw-play") == [{"argv": ["--volume", "0.15", str(theme / "audio-volume-change.oga")], "stdin": ""}]


def test_a_missing_player_on_path_is_caught_by_the_player_itself(theme, tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    popen_calls = []

    class Refusing:
        def __init__(self, argv, **kw):
            popen_calls.append(argv)
            raise FileNotFoundError(2, "No such file or directory", argv[0])
    from localwhisper import runner
    play = sounds.SoundPlayer(spawn=lambda argv: runner.spawn_detached(argv, popen=Refusing), dirs=[str(theme)])
    assert play("Glass") is False and popen_calls == [["pw-play", str(theme / "complete.oga")]]


# ---------------------------------------------------------------- notifications

def test_notify_command_names_the_app_and_escapes_the_markup_of_the_body():
    assert notify.notify_command("Stopped") == ["notify-send", "--app-name=local-whisper", "--", "local-whisper", "Stopped"]
    assert notify.notify_command("-x <b>&", "Pasted") == ["notify-send", "--app-name=local-whisper", "--", "Pasted", "-x &lt;b&gt;&amp;"]


def test_the_notifier_spawns_notify_send_and_never_raises():
    started = []
    note = notify.Notifier(spawn=started.append)
    assert note("Loaded") is True and note("body", "Pasted") is True
    assert started[1][3:] == ["Pasted", "body"]

    def missing(argv):
        raise FileNotFoundError("notify-send")
    assert notify.Notifier(spawn=missing)("x") is False
    assert "notify: not shown (FileNotFoundError: notify-send)" in log_text()


def test_a_ui_client_that_shows_the_notification_replaces_notify_send_and_a_failing_one_falls_back():
    started, shown = [], []
    note = notify.Notifier(spawn=started.append, ui_send=lambda title, text: shown.append((title, text)) or True)
    assert note("Stopped") is True and shown == [("local-whisper", "Stopped")] and started == []

    declined = notify.Notifier(spawn=started.append, ui_send=lambda title, text: False)
    declined("no client")
    assert len(started) == 1

    def raising(title, text):
        raise ConnectionError("gone")
    notify.Notifier(spawn=started.append, ui_send=raising)("still shown")
    assert len(started) == 2 and "notify: UI client failed (ConnectionError: gone)" in log_text()


def test_the_real_spawn_runs_the_fake_notify_send(tmp_path, monkeypatch):
    rec = install_tools(tmp_path, monkeypatch, {"notify-send": ""})
    assert notify.Notifier()("Copied - paste manually") is True
    assert recorded(rec, "notify-send") == [{"argv": ["--app-name=local-whisper", "--", "local-whisper",
                                                      "Copied - paste manually"], "stdin": ""}]
