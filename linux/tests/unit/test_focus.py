"""Focus signature (T10, SPEC 8.3): the three `focus_check` modes, the UI-client and AT-SPI
providers against fakes (the live AT-SPI bus is read only by the acceptance command of PLAN T10),
and the way the controller uses the result."""

import sys

import pytest

from localwhisper import config, paths
from localwhisper.controller import Controller
from localwhisper.focus import (AtspiFocus, FocusChain, FocusProvider, Signature, UiFocus, app_idents,
                                default_focus, signature_text)
from localwhisper.textproc import is_no_capitalize_app

SHELL_RESULT = {"app_id": "org.gnome.TextEditor", "wm_class": "Gnome-text-editor", "pid": 4242,
                "window_id": "w-17", "title": "notes.txt - Text Editor", "fullscreen": False}


def set_focus_check(value):
    (paths.lw_home() / "focus_check").write_text(value)


def log_text():
    return paths.log_file().read_text() if paths.log_file().exists() else ""


# ---------------------------------------------------------------- the three focus_check modes

def test_focus_check_title_is_the_default_and_signs_app_pid_window_and_title():
    assert config.get_focus_check() == "title"
    sig = UiFocus(lambda: SHELL_RESULT).get()
    assert str(sig) == "org.gnome.TextEditor | 4242 | w-17 | notes.txt - Text Editor"


def test_focus_check_window_leaves_the_title_out_so_a_retitling_terminal_does_not_raise_an_alarm():
    set_focus_check("window\n")
    ui = UiFocus(lambda: SHELL_RESULT)
    first = str(ui.get())
    assert first == "org.gnome.TextEditor | 4242 | w-17"
    retitled = dict(SHELL_RESULT, title="user@host: ~/code")
    assert str(UiFocus(lambda: retitled).get()) == first
    set_focus_check("title")
    assert str(UiFocus(lambda: retitled).get()) != str(UiFocus(lambda: SHELL_RESULT).get())


def test_focus_check_off_makes_every_provider_answer_none_so_the_controller_skips_the_check():
    set_focus_check("off")
    assert UiFocus(lambda: SHELL_RESULT).get() is None
    assert AtspiFocus(FakeAtspi([FakeApp("kitty", 7, [FakeWindow("t", True)])])).get() is None
    assert signature_text(SHELL_RESULT) is None and default_focus(lambda: SHELL_RESULT).get() is None


@pytest.mark.parametrize("content", ["", "nonsense", "TITLE", "Window"])
def test_focus_check_unknown_values_mean_title(content):
    set_focus_check(content)
    assert config.get_focus_check() == "title"


def test_signature_text_accepts_a_raw_focus_get_result_as_the_overlay_click_carries_it():
    assert signature_text(SHELL_RESULT) == str(UiFocus(lambda: SHELL_RESULT).get())
    assert signature_text(SHELL_RESULT, "window") == "org.gnome.TextEditor | 4242 | w-17"
    assert signature_text(None) is None and signature_text("garbage") is None


# ---------------------------------------------------------------- the UI client provider

def test_ui_focus_maps_the_extension_fields_and_feeds_the_app_lists():
    sig = UiFocus(lambda: dict(SHELL_RESULT, app_id="", wm_class="gnome-terminal-server")).get()
    assert (sig.app_id, sig.wm_class, sig.app_name, sig.pid, sig.window_id, sig.source) == \
        ("gnome-terminal-server", "gnome-terminal-server", "gnome-terminal-server", 4242, "w-17", "shell")
    assert set(app_idents(sig)) == {"gnome-terminal-server"}
    assert is_no_capitalize_app(sig)                      # the controller passes the Signature as the app


@pytest.mark.parametrize("answer", [None, {}, [], "x", {"title": "only a title"}, {"app_id": 5, "wm_class": None}])
def test_ui_focus_without_a_usable_answer_is_none(answer):
    assert UiFocus(lambda: answer).get() is None


def test_ui_focus_lookup_failure_is_logged_and_never_raised():
    def boom():
        raise ConnectionError("client gone")
    assert UiFocus(boom).get() is None
    assert "focus: shell lookup failed (ConnectionError: client gone)" in log_text()


def test_a_non_integer_pid_is_dropped_not_trusted():
    sig = UiFocus(lambda: dict(SHELL_RESULT, pid="12")).get()
    assert sig.pid is None and str(sig).startswith("org.gnome.TextEditor |  | w-17")


# ---------------------------------------------------------------- the AT-SPI provider (fake Atspi)

class FakeStates:
    def __init__(self, active):
        self.active = active

    def contains(self, state):
        return state == "ACTIVE" and self.active


class FakeWindow:
    def __init__(self, title, active, path="/org/a11y/atspi/accessible/9"):
        self._title, self._active, self.path = title, active, path

    def get_name(self):
        return self._title

    def get_state_set(self):
        return FakeStates(self._active)


class FakeApp:
    def __init__(self, name, pid, windows, broken=False):
        self._name, self._pid, self._windows, self._broken = name, pid, windows, broken

    def get_name(self):
        return self._name

    def get_process_id(self):
        return self._pid

    def get_child_count(self):
        if self._broken:
            raise RuntimeError("application vanished")
        return len(self._windows)

    def get_child_at_index(self, i):
        return self._windows[i]


class FakeAtspi:
    class StateType:
        ACTIVE = "ACTIVE"

    def __init__(self, apps, fail=False):
        self.apps, self.fail = apps, fail

    def get_desktop(self, index):
        if self.fail:
            raise RuntimeError("no accessibility bus")
        return self

    def get_child_count(self):
        return len(self.apps)

    def get_child_at_index(self, i):
        return self.apps[i]


def test_atspi_signature_is_the_active_window_of_its_application():
    atspi = FakeAtspi([
        FakeApp("nautilus", 11, [FakeWindow("Files", False)]),
        FakeApp("Alacritty", 4711, [FakeWindow("vim", False), FakeWindow("zsh", True, "/org/a11y/atspi/accessible/77")]),
    ])
    sig = AtspiFocus(atspi).get()
    assert isinstance(sig, Signature) and bool(sig) and sig.source == "atspi"
    assert (sig.app_id, sig.atspi_name, sig.pid, sig.window_id, sig.title) == \
        ("Alacritty", "Alacritty", 4711, "/org/a11y/atspi/accessible/77", "zsh")
    assert str(sig) == "Alacritty | 4711 | /org/a11y/atspi/accessible/77 | zsh"
    assert is_no_capitalize_app(sig)                      # the AT-SPI application name is matched, case-insensitively


def test_atspi_prefers_the_application_over_the_shell_which_reports_an_active_window_too():
    atspi = FakeAtspi([FakeApp("gnome-shell", 8953, [FakeWindow("", True)]),
                       FakeApp("chromium", 3028, [FakeWindow("page", True, "/p/2956")])])
    assert AtspiFocus(atspi).get().app_id == "chromium"
    only_shell = FakeAtspi([FakeApp("gnome-shell", 8953, [FakeWindow("", True)])])
    assert AtspiFocus(only_shell).get().app_id == "gnome-shell"


def test_atspi_no_active_window_or_a_failing_bus_is_none_and_a_vanished_app_is_skipped():
    assert AtspiFocus(FakeAtspi([FakeApp("kitty", 1, [FakeWindow("t", False)])])).get() is None
    assert AtspiFocus(FakeAtspi([])).get() is None
    atspi = FakeAtspi([FakeApp("gone", 2, [], broken=True), FakeApp("foot", 3, [FakeWindow("t", True)])])
    assert AtspiFocus(atspi).get().app_id == "foot"
    provider = AtspiFocus(FakeAtspi([], fail=True))
    assert provider.get() is None and provider.get() is None
    assert log_text().count("focus: AT-SPI lookup failed (RuntimeError: no accessibility bus)") == 1


def test_atspi_without_the_gi_module_is_none_and_logged_once(monkeypatch):
    monkeypatch.setitem(sys.modules, "gi", None)
    provider = AtspiFocus()
    assert provider.get() is None and provider.get() is None
    assert log_text().count("focus: AT-SPI unavailable") == 1


# ---------------------------------------------------------------- the chain

class Fixed(FocusProvider):
    def __init__(self, sig, name="fixed", error=None):
        self.sig, self.name, self.error = sig, name, error
        self.calls = 0

    def get(self):
        self.calls += 1
        if self.error:
            raise self.error
        return self.sig


def test_the_chain_answers_with_the_first_provider_that_knows_and_survives_a_failing_one():
    sig_a, sig_b = Signature(app_id="a"), Signature(app_id="b")
    broken, first, second = Fixed(None, "broken", RuntimeError("x")), Fixed(sig_a, "first"), Fixed(sig_b, "second")
    assert FocusChain(broken, first, second).get() is sig_a and second.calls == 0
    assert FocusChain(Fixed(None), Fixed(None)).get() is None
    assert FocusChain(None, Fixed(sig_b)).get() is sig_b
    assert "focus: broken lookup failed (RuntimeError: x)" in log_text()


def test_the_default_chain_is_the_ui_client_first_then_at_spi():
    chain = default_focus(lambda: SHELL_RESULT)
    assert [type(p) for p in chain.providers] == [UiFocus, AtspiFocus]
    assert [type(p) for p in default_focus().providers] == [AtspiFocus]


# ---------------------------------------------------------------- the controller's use of it

def test_the_controller_takes_the_target_from_str_of_the_signature_and_the_app_from_its_fields():
    ctl = Controller(focus=UiFocus(lambda: SHELL_RESULT))
    ctl.capture_active_app()
    assert ctl.focus_target() == "org.gnome.TextEditor | 4242 | w-17 | notes.txt - Text Editor"
    assert (ctl.captured_app_id, ctl.captured_app_name) == ("org.gnome.TextEditor", "Gnome-text-editor")
    ctl.shutdown()
