"""M4-1: the AT-SPI lookup runs in a helper process, so an abort of libatspi cannot end the daemon.

The protocol of `atspi_helper.serve` is tested over text streams; the client (`AtspiHelper`, used by
`AtspiFocus`) against small helper scripts written into the temp directory, each of which loads the
real `serve` with a fake Atspi or misbehaves in one way (abort, silence, garbage, no gi). The real helper
is started only with `tests.conftest.dead_bus_env`: sockets that do not exist, no display, so it cannot
reach the accessibility bus of the person running the suite, and the `forbidden_calls` guard refuses
any other environment for it.
"""

import io
import json
import os
import signal
import statistics
import subprocess
import sys
import time
from pathlib import Path

import pytest

from localwhisper import atspi_helper, paths
from localwhisper.focus import AtspiFocus, AtspiHelper, FocusChain
from tests.conftest import dead_bus_env
from tests.unit.test_focus import FakeApp, FakeAtspi, FakeWindow, set_focus_check

HELPER = Path(atspi_helper.__file__)

PRELUDE = f'''
import importlib.util, json, os, resource, signal, sys, time
resource.setrlimit(resource.RLIMIT_CORE, (0, 0))        # no crash report for the aborts below
with open(PIDFILE, "w") as f:
    f.write(str(os.getpid()))
with open(COUNT, "a") as f:
    f.write("x")
spec = importlib.util.spec_from_file_location("atspi_helper", {str(HELPER)!r})
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

class Win:
    path = "/org/a11y/atspi/accessible/77"
    def get_name(self): return "zsh \\u2014 \\u041f\\u0440\\u0438\\u0432\\u0456\\u0442"
    def get_state_set(self): return self
    def contains(self, state): return True

class App:
    def get_name(self): return "Alacritty"
    def get_process_id(self): return 4711
    def get_child_count(self): return 1
    def get_child_at_index(self, i): return Win()

class Desktop:
    def get_child_count(self): return 1
    def get_child_at_index(self, i): return App()

class FakeAtspi:
    class StateType:
        ACTIVE = "ACTIVE"
    @staticmethod
    def get_desktop(i): return Desktop()

SERVE = lambda load=lambda: FakeAtspi: sys.exit(mod.serve(sys.stdin, sys.stdout, load))
'''


class Fake:
    """A helper script (`body` follows PRELUDE) and the file that counts its starts."""

    def __init__(self, tmp_path, body, name="helper"):
        self.count = tmp_path / f"{name}.starts"
        self.pidfile = tmp_path / f"{name}.pid"
        self.flag = tmp_path / f"{name}.flag"
        script = tmp_path / f"{name}.py"
        script.write_text(f"COUNT = {str(self.count)!r}\nPIDFILE = {str(self.pidfile)!r}\nFLAG = {str(self.flag)!r}\n"
                          + PRELUDE + body)
        self.command = [sys.executable, "-I", str(script)]

    @property
    def starts(self):
        return len(self.count.read_text()) if self.count.exists() else 0

    def helper(self, **kwargs):
        return AtspiHelper(command=self.command, **kwargs)


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def unavailable_lines():
    text = paths.log_file().read_text() if paths.log_file().exists() else ""
    return [line for line in text.splitlines() if "focus: AT-SPI unavailable" in line]


def log_text():
    return paths.log_file().read_text() if paths.log_file().exists() else ""


def pid_is_gone(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


# ---------------------------------------------------------------- the protocol of the helper (in process)

def serve(text, load=None):
    out = io.StringIO()
    code = atspi_helper.serve(io.StringIO(text), out, load or (lambda: FakeAtspi(
        [FakeApp("Alacritty", 4711, [FakeWindow("vim", False), FakeWindow("zsh", True, "/p/77")])])))
    return code, [json.loads(line) for line in out.getvalue().splitlines()]


def test_serve_answers_get_with_the_active_windows_and_stops_at_quit():
    code, replies = serve("get\nquit\nget\n")
    assert code == 0
    assert replies == [{"ok": True, "windows": [["Alacritty", 4711, "/p/77", "zsh"]]}]


def test_serve_stops_at_the_end_of_its_input_and_names_an_unknown_request():
    code, replies = serve("get\nbogus\n")
    assert code == 0 and len(replies) == 2 and replies[0]["ok"] is True
    assert replies[1]["ok"] is False and "bogus" in replies[1]["error"]


def test_serve_reports_a_lookup_that_raised_and_keeps_serving():
    atspi = FakeAtspi([], fail=True)
    code, replies = serve("get\nget\n", load=lambda: atspi)
    assert replies == [{"ok": False, "error": "RuntimeError: no accessibility bus"}] * 2 and code == 0


def test_serve_without_the_gi_module_says_so_once_as_fatal_and_exits():
    def no_gi():
        raise ImportError("No module named 'gi'")
    code, replies = serve("get\nget\n", load=no_gi)
    assert code == 0
    assert replies == [{"ok": False, "fatal": True, "error": "ImportError: No module named 'gi'"}]


def test_serve_loads_atspi_only_at_the_first_get():
    loaded = []
    code, replies = serve("quit\n", load=lambda: loaded.append(1))
    assert code == 0 and replies == [] and loaded == []


# ---------------------------------------------------------------- the client against a working helper process

def test_a_helper_process_answers_with_a_signature_and_is_reused(tmp_path):
    fake = Fake(tmp_path, "SERVE()\n")
    provider = AtspiFocus(helper=fake.helper())
    try:
        first = provider.get()
        assert (first.app_id, first.pid, first.window_id, first.source) == ("Alacritty", 4711, "/org/a11y/atspi/accessible/77", "atspi")
        assert first.title == "zsh — Привіт"       # non-ASCII text survives the pipe
        assert str(provider.get()) == str(first) and fake.starts == 1
        assert provider._helper.running
    finally:
        provider.close()
    assert not provider._helper.running
    assert log_text() == ""


def test_the_helper_is_not_started_when_the_focus_check_is_off(tmp_path):
    set_focus_check("off")
    fake = Fake(tmp_path, "SERVE()\n")
    provider = AtspiFocus(helper=fake.helper())
    assert provider.get() is None and fake.starts == 0


def test_a_warm_lookup_costs_milliseconds_not_a_process_start(tmp_path):
    fake = Fake(tmp_path, "SERVE()\n")
    provider = AtspiFocus(helper=fake.helper())
    try:
        assert provider.get() is not None
        samples = []
        for _ in range(25):
            t = time.perf_counter()
            assert provider.get() is not None
            samples.append(time.perf_counter() - t)
        assert statistics.median(samples) < 0.05, samples
        assert fake.starts == 1
    finally:
        provider.close()


def test_the_chain_closes_the_helper_of_its_provider(tmp_path):
    fake = Fake(tmp_path, "SERVE()\n")
    atspi = AtspiFocus(helper=fake.helper())
    chain = FocusChain(atspi)
    assert chain.get() is not None and atspi._helper.running
    chain.close()
    assert not atspi._helper.running


# ---------------------------------------------------------------- a helper that dies, hangs or lies

ABORT = '''
sys.stdin.readline()
sys.stderr.write("(process:1): dbind-ERROR **: AT-SPI: Couldn't connect to accessibility bus.\\n")
sys.stderr.flush()
os.kill(os.getpid(), signal.SIGABRT)
time.sleep(30)
'''


def test_a_helper_that_aborts_is_focus_unavailable_logged_once_and_not_restarted_at_each_call(tmp_path):
    fake = Fake(tmp_path, ABORT)
    clock = Clock()
    provider = AtspiFocus(helper=fake.helper(), clock=clock)
    for _ in range(6):                                  # six key presses during one outage
        assert provider.get() is None
    assert fake.starts == 1
    lines = unavailable_lines()
    assert len(lines) == 1
    assert "was killed by SIGABRT" in lines[0] and "Couldn't connect to accessibility bus" in lines[0]


def test_the_retry_delay_doubles_from_two_seconds_to_a_cap_of_sixty(tmp_path):
    fake = Fake(tmp_path, ABORT)
    clock = Clock()
    provider = AtspiFocus(helper=fake.helper(), clock=clock)
    assert provider.get() is None and fake.starts == 1
    failed_at = clock.now
    for delay in (2, 4, 8, 16, 32, 60, 60):
        before = fake.starts
        clock.now = failed_at + delay - 0.01
        provider.get()
        assert fake.starts == before                    # too early: no process is started
        clock.now = failed_at + delay
        provider.get()
        assert fake.starts == before + 1                # on time: exactly one new start, which fails again
        failed_at = clock.now
    assert len(unavailable_lines()) == 1                # all of it one outage


def test_a_helper_that_works_again_ends_the_outage_and_a_second_outage_is_logged_again(tmp_path):
    body = '''
def load():
    if os.path.exists(FLAG):
        os.kill(os.getpid(), signal.SIGABRT)
    return FakeAtspi
SERVE(load)
'''
    fake = Fake(tmp_path, body)
    clock = Clock()
    provider = AtspiFocus(helper=fake.helper(), clock=clock)
    try:
        fake.flag.write_text("down")
        assert provider.get() is None and len(unavailable_lines()) == 1
        fake.flag.unlink()
        clock.now += 2.0
        assert provider.get().app_id == "Alacritty"
        assert log_text().count("focus: AT-SPI available again") == 1
        assert provider.get() is not None               # no delay once it works
        provider._helper.close()                        # a new helper process meets the flag again
        fake.flag.write_text("down")
        assert provider.get() is None
        assert len(unavailable_lines()) == 2
    finally:
        provider.close()


def test_a_helper_that_does_not_answer_is_killed_and_reaped(tmp_path):
    body = '''
sys.stdin.readline()
time.sleep(60)
'''
    fake = Fake(tmp_path, body)
    provider = AtspiFocus(helper=fake.helper(startup_secs=1.0), clock=Clock())
    started = time.monotonic()
    assert provider.get() is None
    assert time.monotonic() - started < 5
    assert "the helper did not answer in time" in unavailable_lines()[0]
    assert pid_is_gone(int(fake.pidfile.read_text()))
    assert not provider._helper.running


def test_a_warm_helper_that_stops_answering_is_killed_after_the_query_timeout(tmp_path):
    body = '''
sys.stdin.readline()
print(json.dumps({"ok": True, "windows": [["Alacritty", 1, "/p", "t"]]}), flush=True)
sys.stdin.readline()
time.sleep(60)
'''
    fake = Fake(tmp_path, body)
    clock = Clock()
    provider = AtspiFocus(helper=fake.helper(query_secs=0.3), clock=clock)
    assert provider.get().app_id == "Alacritty"
    started = time.monotonic()
    assert provider.get() is None
    assert time.monotonic() - started < 3
    assert pid_is_gone(int(fake.pidfile.read_text()))
    assert len(unavailable_lines()) == 1


def test_a_helper_that_sends_garbage_is_discarded(tmp_path):
    body = '''
sys.stdin.readline()
print("this is not json", flush=True)
time.sleep(60)
'''
    fake = Fake(tmp_path, body)
    provider = AtspiFocus(helper=fake.helper(), clock=Clock())
    assert provider.get() is None
    assert "unreadable answer" in unavailable_lines()[0]
    assert pid_is_gone(int(fake.pidfile.read_text()))


def test_malformed_window_entries_in_an_answer_are_dropped(tmp_path):
    body = '''
sys.stdin.readline()
print(json.dumps({"ok": True, "windows": [["only", "three", "items"], "text", [1, 2, 3, 4],
                                           ["Good", True, "/p", "t"], ["Fine", 9, "/q", "u"]]}), flush=True)
sys.stdin.readline()
'''
    fake = Fake(tmp_path, body)
    helper = fake.helper()
    try:
        assert helper.query() == [("Good", None, "/p", "t"), ("Fine", 9, "/q", "u")]
    finally:
        helper.close()


def test_a_helper_without_gi_is_given_up_for_good_after_one_log_line(tmp_path):
    body = '''
def no_gi():
    raise ImportError("No module named 'gi'")
SERVE(no_gi)
'''
    fake = Fake(tmp_path, body)
    clock = Clock()
    provider = AtspiFocus(helper=fake.helper(), clock=clock)
    assert provider.get() is None
    clock.now += 100000
    assert provider.get() is None
    assert fake.starts == 1
    lines = unavailable_lines()
    assert len(lines) == 1 and "ImportError: No module named 'gi'" in lines[0]


def test_a_lookup_error_reported_by_the_helper_keeps_it_running_and_backs_off(tmp_path):
    body = '''
class Broken(FakeAtspi):
    @staticmethod
    def get_desktop(i): raise RuntimeError("no accessibility bus")
SERVE(lambda: Broken)
'''
    fake = Fake(tmp_path, body)
    clock = Clock()
    provider = AtspiFocus(helper=fake.helper(), clock=clock)
    try:
        assert provider.get() is None and provider._helper.running
        assert provider.get() is None
        assert "RuntimeError: no accessibility bus" in unavailable_lines()[0] and len(unavailable_lines()) == 1
        assert fake.starts == 1
    finally:
        provider.close()


def test_a_helper_command_that_cannot_be_started_is_focus_unavailable(tmp_path):
    provider = AtspiFocus(helper=AtspiHelper(command=[str(tmp_path / "no-such-helper")]), clock=Clock())
    assert provider.get() is None and provider.get() is None
    lines = unavailable_lines()
    assert len(lines) == 1 and "cannot start the helper (FileNotFoundError" in lines[0]


def test_a_helper_that_exits_at_once_is_reported_with_its_exit_status(tmp_path):
    fake = Fake(tmp_path, "sys.exit(3)\n")
    provider = AtspiFocus(helper=fake.helper(), clock=Clock())
    assert provider.get() is None
    assert "the helper exited with status 3" in unavailable_lines()[0]


# ---------------------------------------------------------------- the real helper against a dead bus

def test_the_real_helper_gives_up_its_core_dump_so_an_expected_abort_leaves_no_crash_report():
    """Started and left idle: it has not asked libatspi anything, so it never touches a bus."""
    proc = subprocess.Popen([sys.executable, "-I", str(HELPER)], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            limits = Path(f"/proc/{proc.pid}/limits").read_text()
            core = [line for line in limits.splitlines() if line.startswith("Max core file size")][0].split()
            if core[4:6] == ["0", "0"]:
                break
            time.sleep(0.05)                            # the interpreter is still starting
        assert core[4:6] == ["0", "0"], core
        proc.stdin.write(b"quit\n")
        proc.stdin.close()
        assert proc.wait(timeout=10) == 0
    finally:
        proc.kill()
        proc.wait()
        proc.stdout.close()


def atspi_installed():
    try:
        import gi
        gi.require_version("Atspi", "2.0")
        from gi.repository import Atspi  # noqa: F401
        return True
    except (ImportError, ValueError):
        return False


needs_atspi = pytest.mark.skipif(not atspi_installed(), reason="gi.repository.Atspi 2.0 is not installed: "
                                 "the abort of libatspi on a dead bus cannot be shown")


@needs_atspi
def test_the_real_helper_aborts_on_a_dead_accessibility_bus(tmp_path):
    """The failure of M4-1 in its own process: libatspi aborts, the way the tester saw it in the daemon."""
    result = subprocess.run([sys.executable, "-I", str(HELPER)], input=b"get\n", env=dead_bus_env(tmp_path),
                            capture_output=True, timeout=60)
    assert result.returncode == -signal.SIGABRT, (result.returncode, result.stderr)
    assert b"Couldn't connect to accessibility bus" in result.stderr
    assert result.stdout == b""


@needs_atspi
def test_the_daemon_side_survives_a_dead_accessibility_bus_and_logs_the_outage_once(tmp_path):
    provider = AtspiFocus(helper=AtspiHelper(env=dead_bus_env(tmp_path)))
    started = time.monotonic()
    for _ in range(8):
        assert provider.get() is None
    assert time.monotonic() - started < 10               # one failed start, seven instant answers
    lines = unavailable_lines()
    assert len(lines) == 1 and "was killed by SIGABRT" in lines[0]
    assert not provider._helper.running


# ---------------------------------------------------------------- the guard of the suite

def test_the_suite_refuses_the_real_helper_unless_it_is_cut_off_from_the_live_bus(tmp_path, forbidden_calls):
    for env in (None, {}, {"DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/1000/bus"},
                dict(dead_bus_env(tmp_path), DISPLAY=":0"),
                dict(dead_bus_env(tmp_path), XDG_RUNTIME_DIR="/run/user/1000"),
                dict(dead_bus_env(tmp_path), AT_SPI_BUS_ADDRESS="unix:path=/run/user/1000/at-spi/bus_0")):
        with forbidden_calls.expect_refusal():
            AtspiHelper(env=env)
    AtspiHelper(env=dead_bus_env(tmp_path))              # accepted
    AtspiHelper(command=["/bin/true"])                   # a fake command is accepted
