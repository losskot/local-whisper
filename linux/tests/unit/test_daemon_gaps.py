"""Two gaps of the daemon found by the M4 audit and closed with T19:

M4-9   a `trigger` file with a value that cannot be a trigger: the Mac posts the notification
       `ERROR: Invalid TRIGGER_KEY: <value>` and stops (M:156); the Linux daemon logs it, posts the
       same text through the normal notification path and carries on with right Control.
focus  the AT-SPI helper child process (`atspi_helper.py`) must not outlive the daemon: stopping the
       daemon calls `close()` on the focus provider.
"""

import sys
from pathlib import Path

import pytest

from localwhisper import config, hotkey, paths
from localwhisper.daemon import Daemon, Options
from localwhisper.focus import AtspiFocus, AtspiHelper, FocusChain, FocusProvider
from tests.conftest import dead_bus_env
from tests.unit.test_daemon import NoFocus, Spawned, running
from tests.unit.test_recorder_file import pid_alive
from tests.unit.uiwire import log_text, until


def set_trigger(text):
    (paths.lw_home() / "trigger").write_text(text)


def error_notes(daemon):
    return [n for n in daemon.notifications if n["text"].startswith("ERROR")]


# ================================================================ M4-9

def test_an_invalid_trigger_is_logged_and_notified_and_the_daemon_carries_on_with_right_control(run):
    async def body():
        set_trigger("nonsense\n")
        async with running() as d:
            assert error_notes(d) == [{"title": "local-whisper", "text": "ERROR: Invalid TRIGGER_KEY: nonsense"}]
            assert str(d.spec) == "rightctrl" and d.spec.label == "right Control"
            text = log_text()
            assert "trigger: ERROR: Invalid TRIGGER_KEY: nonsense - using right Control" in text
            assert "loaded (trigger=rightctrl," in text
            assert d.notifications[-1]["text"].endswith("hold right Control")      # the Loaded notification follows
            assert d.notifications[-2]["text"] == "ERROR: Invalid TRIGGER_KEY: nonsense"
    run(body())


def test_the_error_notification_takes_the_normal_notify_path(run):
    async def body():
        set_trigger("nonsense")
        spawned = Spawned()
        async with running(Options(test_hooks=False, hotkey=False), focus=NoFocus(), spawn=spawned):
            commands = [a for a in spawned.argv if a[0] == "notify-send"]
            assert [c[-1] for c in commands] == ["ERROR: Invalid TRIGGER_KEY: nonsense",
                                                 "Loaded (EN / PASTE / medium) - hold right Control"]
            assert commands[0][:3] == ["notify-send", "--app-name=local-whisper", "--"]
            assert commands[0][3] == "local-whisper"
    run(body())


def test_the_error_names_the_value_as_written_without_whitespace(run):
    async def body():
        set_trigger("  Left Ctrl + Banana \n")
        async with running() as d:
            assert error_notes(d)[0]["text"] == "ERROR: Invalid TRIGGER_KEY: LeftCtrl+Banana"
    run(body())


def test_a_combination_with_one_bad_key_is_refused_as_a_whole(run):
    async def body():
        set_trigger("leftctrl+nonsense")
        async with running() as d:
            assert str(d.spec) == "rightctrl" and len(error_notes(d)) == 1
    run(body())


@pytest.mark.skipif(hotkey._ecodes is None, reason="python-evdev is not installed")
def test_a_name_that_config_accepts_but_the_hotkey_refuses_is_also_reported(run):
    """`max` is an evdev constant (KEY_MAX) but not a key: config lets it through, TriggerSpec refuses it."""
    async def body():
        set_trigger("max")
        assert config.get_trigger_check() == ("max", None)
        async with running() as d:
            assert str(d.spec) == "rightctrl"
            assert [n["text"] for n in error_notes(d)] == ["ERROR: Invalid TRIGGER_KEY: max"]
    run(body())


@pytest.mark.parametrize("content", [None, "", "  \n", "rightctrl", "leftctrl+leftalt", "f9", "RightCtrl"])
def test_a_usable_or_missing_trigger_posts_no_error(run, content):
    async def body():
        if content is not None:
            set_trigger(content)
        async with running() as d:
            assert error_notes(d) == [] and "Invalid TRIGGER_KEY" not in log_text()
    run(body())


def test_the_trigger_checks_keep_the_old_entry_points(run):
    set_trigger("nonsense")
    assert config.get_trigger_spec() == "rightctrl"
    assert config.get_trigger_check() == ("rightctrl", "nonsense")
    assert str(hotkey.load_spec()) == "rightctrl"
    spec, rejected = hotkey.load_spec_checked()
    assert (str(spec), rejected) == ("rightctrl", "nonsense")
    set_trigger("leftalt")
    assert config.get_trigger_check() == ("leftalt", None) and hotkey.load_spec_checked()[1] is None
    (paths.lw_home() / "trigger").unlink()
    assert config.get_trigger_check() == ("rightctrl", None)


# ================================================================ focus.close at stop

class ClosableFocus(FocusProvider):
    def __init__(self, fail=False):
        self.closed = 0
        self.fail = fail

    def close(self):
        self.closed += 1
        if self.fail:
            raise RuntimeError("helper stuck")


def test_stopping_the_daemon_closes_the_focus_provider_once(run):
    async def body():
        focus = ClosableFocus()
        async with running(focus=focus) as d:
            assert d.focus_provider is focus and focus.closed == 0
        assert focus.closed == 1 and d.focus_provider is None
        await d.stop()                                               # stopping twice does not close twice
        assert focus.closed == 1
    run(body())


def test_a_focus_provider_that_cannot_close_does_not_stop_the_shutdown(run):
    async def body():
        focus = ClosableFocus(fail=True)
        async with running(focus=focus) as d:
            pass
        text = log_text()
        assert "daemon: closing the focus provider failed (RuntimeError: helper stuck)" in text
        assert text.rstrip().endswith("daemon: stopped")
    run(body())


def test_a_provider_without_close_is_fine(run):
    async def body():
        class Bare:
            def get(self):
                return None

        async with running(focus=Bare()):
            pass
        assert "closing the focus provider failed" not in log_text()
    run(body())


def test_a_failed_start_closes_the_provider_too(run):
    async def body():
        focus = ClosableFocus()
        daemon = Daemon(Options(test_hooks=True, hotkey=False), focus=focus, socket_path="/proc/no-such-dir/ui.sock")
        with pytest.raises(OSError):
            await daemon.start()                                      # the socket cannot be created
        assert focus.closed == 1 and daemon.focus_provider is None
    run(body())


HELPER_SCRIPT = '''
import json, os, sys
with open(sys.argv[1], "w") as f:
    f.write(str(os.getpid()))
for line in sys.stdin:
    if line.strip() == "quit":
        break
    print(json.dumps({"ok": True, "windows": [["gedit", 4242, "/org/a11y/atspi/accessible/1", "notes"]]}), flush=True)
'''


def test_the_atspi_helper_child_does_not_outlive_the_daemon(run, tmp_path):
    async def body():
        script = tmp_path / "helper.py"
        script.write_text(HELPER_SCRIPT)
        pidfile = tmp_path / "helper.pid"
        helper = AtspiHelper(command=[sys.executable, str(script), str(pidfile)], env=dead_bus_env(tmp_path))
        chain = FocusChain(AtspiFocus(helper=helper))
        async with running(focus=chain) as d:
            signature = d.focus_provider.get()                        # the first query starts the child
            assert signature is not None and signature.app_id == "gedit"
            pid = int(pidfile.read_text())
            assert pid_alive(pid) and helper.running
        assert not helper.running
        await until(lambda: not pid_alive(pid))
    run(body())


def test_the_default_focus_chain_is_closed_at_stop_and_never_spawned_without_a_query(run):
    async def body():
        async with running() as d:
            chain = d.focus_provider
            assert isinstance(chain, FocusChain)
        assert d.focus_provider is None
    run(body())
