"""The voice trigger inside the daemon (SPEC 12, `localwhisper/wake.py`, PLAN T19): the two-process
pipeline and its lifecycle, the supervisor behind the menu items, the power and screen gates, the
silence watch, the `wake.trigger` request, and the whole chain from audio to inserted text with the
real recorder in raw mode, the real listener and a fake openWakeWord.

The listener and the capture here are small fake programs (or the real listener over a fake model
package); no microphone, no model files, no network beyond a loopback mock server. The
`wake` marker is for the tests with the real model (test_wake_real.py).
"""

import array
import asyncio
import json
import os
import stat
import sys
import textwrap
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from localwhisper import config, paths
from localwhisper.menu import Menu, MenuError, build_menu
from localwhisper.wake import (LEAD_SECS, MAX_SECS, SILENCE_RMS, SILENCE_SECS, SilenceWatch, WakePipeline, WakeSupervisor,
                               WakeTimings, WakeUnavailable, default_commands, on_mains_power, screen_is_on)
from localwhisper.wavutil import write_wav
from tests.unit.mockhttp import MockServer
from tests.unit.test_daemon import HELLO_WAV, point_at, running, says
from tests.unit.test_recorder_file import pid_alive
from tests.unit.uiwire import FakeShell, Wire, log_text, until

LINUX = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def no_tools_on_path(tmp_path, monkeypatch):
    """No pw-dump, no gdbus, no notify-send of this machine can be reached by name."""
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))


# ================================================================ fake programs

FAKE_CAPTURE = '''
import os, signal, subprocess, sys, time
pidfile, mode = sys.argv[1], sys.argv[2]
open(pidfile, "w").write(str(os.getpid()))
signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
if mode == "grandchild":     # like pw-record: a child in the same group that outlives a careless parent
    child = subprocess.Popen([sys.executable, "-c",
        "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)"])
    open(pidfile + ".child", "w").write(str(child.pid))
if mode == "die":
    time.sleep(0.2)
    sys.stderr.write("device vanished\\n")
    sys.stderr.flush()
    sys.exit(1)
while True:
    try:
        os.write(1, b"\\0" * 2560)
    except OSError:
        sys.exit(0)
    time.sleep(0.02)
'''

FAKE_LISTENER = '''
import os, signal, sys, time
pidfile, mode, word = sys.argv[1:4]
open(pidfile, "w").write(str(os.getpid()))
open(pidfile + ".argv", "w").write(" ".join(sys.argv[1:]))
sys.stderr.write("loaded " + word + "\\n")
sys.stderr.flush()
if mode == "stubborn":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    while True:
        time.sleep(0.05)
if mode == "die":
    time.sleep(0.2)
    sys.exit(3)
while True:
    if not sys.stdin.buffer.read(2560):
        sys.exit(0)
'''


class Rig:
    """Fake capture and listener programs, a launch counter and mutable gate inputs."""

    def __init__(self, tmp_path):
        self.dir = tmp_path / "fakes"
        self.dir.mkdir()
        (self.dir / "capture.py").write_text(FAKE_CAPTURE)
        (self.dir / "listener.py").write_text(FAKE_LISTENER)
        self.capture_mode = "stream"
        self.listener_mode = "read"
        self.built = []                 # (word, device) per launch
        self.power = True
        self.screen = True
        self.mic = None
        self.changes = 0
        self.controller = None
        self.supervisors = []

    # what the supervisor is given
    def commands(self, word, device):
        n = len(self.built)
        self.built.append((word, device))
        return ([sys.executable, str(self.dir / "capture.py"), str(self.dir / f"rec{n}.pid"), self.capture_mode],
                [sys.executable, str(self.dir / "listener.py"), str(self.dir / f"lis{n}.pid"), self.listener_mode, word])

    async def screen_probe(self):
        return self.screen

    def supervisor(self, **kwargs):
        options = {"timings": WakeTimings(term_grace_secs=0.5, gate_poll_secs=60.0), "commands": self.commands,
                   "power_probe": lambda: self.power, "screen_probe": self.screen_probe,
                   "get_mic": lambda: self.mic, "on_change": self._changed}
        options.update(kwargs)
        sup = WakeSupervisor(controller=lambda: self.controller, **options)
        self.supervisors.append(sup)
        return sup

    def _changed(self):
        self.changes += 1

    # the machine
    @staticmethod
    def install():
        python = paths.wake_python()
        python.parent.mkdir(parents=True, exist_ok=True)
        if not python.exists():
            os.symlink(sys.executable, python)

    @staticmethod
    def enable(word=None):
        config.set_wake_enabled(True)
        if word:
            config.set_wake_word(word)

    def pids(self, n=0):
        files = [self.dir / f"rec{n}.pid", self.dir / f"lis{n}.pid"]
        if not all(f.exists() and f.read_text() for f in files):
            return None
        return int(files[0].read_text()), int(files[1].read_text())

    def argv_of_listener(self, n=0):
        return (self.dir / f"lis{n}.pid.argv").read_text().split()


@pytest.fixture
def rig(tmp_path):
    return Rig(tmp_path)


def gone(*pids):
    return lambda: not any(pid_alive(p) for p in pids)


# ================================================================ installed, status, refusals

def test_installed_means_the_venv_has_an_executable_python(rig):
    sup = rig.supervisor()
    assert sup.installed is False
    python = paths.wake_python()
    python.parent.mkdir(parents=True)
    python.write_text("#!/bin/sh\n")
    assert sup.installed is False                                   # present but not executable
    python.chmod(python.stat().st_mode | stat.S_IXUSR)
    assert sup.installed is True


def test_the_venv_can_be_redirected_for_a_relocated_install(monkeypatch, tmp_path):
    monkeypatch.setenv("LW_WAKE_VENV", str(tmp_path / "elsewhere"))
    assert paths.wake_venv() == tmp_path / "elsewhere" and paths.wake_python() == tmp_path / "elsewhere/bin/python"
    monkeypatch.delenv("LW_WAKE_VENV")
    assert paths.wake_venv() == paths.lw_home() / "wake-venv"


def test_the_status_label_follows_the_state(run, rig):
    async def body():
        sup = rig.supervisor()
        assert sup.status_label() == "OFF"
        rig.enable()
        assert sup.status_label() == "ON — run wake-setup.sh"
        rig.install()
        assert sup.status_label() == "ON · paused"
        sup.start("test")
        assert sup.status_label() == "ON · hey mycroft"
        config.set_wake_word("hey_rhasspy")
        assert sup.status_label() == "ON · hey rhasspy"
        sup.stop("test")
        assert sup.status_label() == "ON · paused"
        rig.power, sup._on_power = False, False
        assert sup.status_label() == "ON · on battery"
        config.set_wake_enabled(False)
        assert sup.status_label() == "OFF"
        await sup.shutdown()
    run(body())


def test_nothing_starts_unless_it_is_on_installed_on_mains_and_the_screen_is_lit(run, rig):
    async def body():
        sup = rig.supervisor()
        sup.start("off")                                            # the setting is off
        assert rig.built == [] and "wake:" not in log_text()
        rig.enable()
        sup.start("no venv")
        assert rig.built == [] and f"wake: venv missing at {paths.wake_venv()}" in log_text()
        assert "run tools/wake-setup.sh" in log_text()
        rig.install()
        rig.power = False
        sup.start("unplugged")
        assert rig.built == [] and "wake: on battery, listener stays down (unplugged)" in log_text()
        rig.power, sup._screen_on = True, False
        sup.start("blank")
        assert rig.built == [] and "wake: the screen is off, listener stays down (blank)" in log_text()
        assert not sup.running
        await sup.shutdown()
    run(body())


def test_a_refusing_command_builder_keeps_the_microphone_closed(run, rig):
    async def body():
        def refuse(word, device):
            raise WakeUnavailable("disabled under --test-hooks")

        sup = WakeSupervisor(controller=lambda: None, commands=refuse, power_probe=lambda: True)
        rig.install()
        rig.enable()
        sup.start("test")
        assert not sup.running and "wake: listener not started (disabled under --test-hooks)" in log_text()

        def explode(word, device):
            raise RuntimeError("bad")

        sup = WakeSupervisor(controller=lambda: None, commands=explode, power_probe=lambda: True)
        sup.start("test")
        assert not sup.running and "wake: cannot build the listener command (RuntimeError: bad)" in log_text()
    run(body())


def test_a_program_that_cannot_be_started_is_logged_and_leaves_the_supervisor_idle(run, rig):
    async def body():
        rig.install()
        rig.enable()
        sup = WakeSupervisor(controller=lambda: None, power_probe=lambda: True,
                             commands=lambda word, device: (["/nonexistent/recorder"], ["/nonexistent/listener"]))
        sup.start("test")
        await until(lambda: "wake: could not start the listener" in log_text())
        assert not sup.running and sup.pipeline is None
        await sup.shutdown()
    run(body())


def test_default_commands_name_the_raw_recorder_and_the_listener_with_its_arguments():
    recorder, listener = default_commands("hey_jarvis", "alsa_input.usb", socket_path="/run/x/ui.sock", python="/v/bin/python")
    assert recorder == [sys.executable, "-m", "localwhisper.recorder", "-", "--device", "alsa_input.usb"]
    assert listener == ["/v/bin/python", "-m", "localwhisper.wake_listener", "--model", "hey_jarvis", "--threshold", "0.95",
                        "--socket", "/run/x/ui.sock", "--parent-pid", str(os.getpid())]
    recorder, _ = default_commands("hey_mycroft", None, socket_path="/s", python="/p")
    assert recorder == [sys.executable, "-m", "localwhisper.recorder", "-"]


def test_the_pinned_microphone_reaches_the_commands(run, rig):
    async def body():
        rig.install()
        rig.enable()
        rig.mic = "alsa_input.pci"
        sup = rig.supervisor()
        sup.start("test")
        assert rig.built == [("hey_mycroft", "alsa_input.pci")]
        await sup.shutdown()
    run(body())


# ================================================================ the two halves

def test_the_halves_share_one_process_group_and_stop_together(run, rig):
    async def body():
        rig.install()
        rig.enable()
        sup = rig.supervisor()
        sup.start("enabled from menu")
        await until(lambda: rig.pids())
        rec, lis = rig.pids()
        assert os.getpgid(rec) == os.getpgid(lis) == rec
        assert sup.running and "wake: starting listener (enabled from menu, model=hey_mycroft)" in log_text()
        assert rig.argv_of_listener()[1:] == ["read", "hey_mycroft"]
        sup.stop("disabled from menu")
        assert not sup.running                                       # detached at once, reaped in the background
        await until(gone(rec, lis))
        await until(lambda: "wake: listener exited, code=" in log_text())
        assert "wake: stopping listener (disabled from menu)" in log_text()
        await sup.shutdown()
    run(body())


def test_when_the_listener_dies_the_capture_goes_with_it(run, rig):
    async def body():
        rig.install()
        rig.enable()
        rig.listener_mode = "die"
        sup = rig.supervisor()
        sup.start("test")
        await until(lambda: rig.pids())
        rec, lis = rig.pids()
        await until(gone(rec, lis))
        await until(lambda: not sup.running)
        assert "wake: listener exited, code=3" in log_text()
        assert sup.status_label() == "ON · paused" and rig.changes >= 2
        await sup.shutdown()
    run(body())


def test_when_the_capture_dies_the_listener_goes_with_it_and_the_error_is_logged(run, rig):
    async def body():
        rig.install()
        rig.enable()
        rig.capture_mode = "die"
        sup = rig.supervisor()
        sup.start("test")
        await until(lambda: rig.pids())
        rec, lis = rig.pids()
        await until(gone(rec, lis))
        await until(lambda: "wake: listener exited" in log_text())
        text = log_text()
        assert "wake: recorder: device vanished" in text and "(capture exited 1)" in text
        assert not sup.running
        await sup.shutdown()
    run(body())


def test_the_stderr_of_the_listener_is_copied_into_the_log(run, rig):
    async def body():
        rig.install()
        rig.enable()
        sup = rig.supervisor()
        sup.start("test")
        await until(lambda: "wake: loaded hey_mycroft" in log_text())
        await sup.shutdown()
    run(body())


def test_a_listener_that_ignores_sigterm_is_killed_after_the_grace_period(run, rig):
    async def body():
        rig.install()
        rig.enable()
        rig.listener_mode = "stubborn"
        sup = rig.supervisor(timings=WakeTimings(term_grace_secs=0.3))
        sup.start("test")
        await until(lambda: rig.pids())
        rec, lis = rig.pids()
        begun = time.monotonic()
        sup.stop("test")
        await until(gone(rec, lis), timeout=5)
        assert time.monotonic() - begun >= 0.25                     # it was given the grace period first
        await until(lambda: "wake: listener exited, code=-9" in log_text())
        await sup.shutdown()
    run(body())


def test_a_straggler_of_the_group_does_not_outlive_the_pipeline(run, rig):
    """The capture program of the real recorder (`pw-record`) is a child in the same group; if the
    recorder leaves without taking it along, the group is swept."""
    async def body():
        rig.install()
        rig.enable()
        rig.capture_mode = "grandchild"
        sup = rig.supervisor()
        sup.start("test")
        await until(lambda: rig.pids() and (rig.dir / "rec0.pid.child").exists())
        child = int((rig.dir / "rec0.pid.child").read_text())
        assert pid_alive(child)
        sup.stop("test")
        await until(lambda: not pid_alive(child), timeout=5)
        await sup.shutdown()
    run(body())


def test_stopping_before_the_processes_exist_still_ends_them(run, rig):
    async def body():
        rig.install()
        rig.enable()
        sup = rig.supervisor()
        sup.start("test")
        pipeline = sup.pipeline
        sup.stop("changed my mind")                                  # nothing has been spawned yet
        await until(lambda: "wake: listener exited" in log_text(), timeout=5)
        assert len(pipeline.pids) == 2 and gone(*pipeline.pids)()   # they were created, then ended at once
        assert pipeline.codes == (-15, -15)
        await sup.shutdown()
    run(body())


def test_starting_twice_runs_one_listener_and_stopping_twice_is_harmless(run, rig):
    async def body():
        rig.install()
        rig.enable()
        sup = rig.supervisor()
        sup.start("one")
        sup.start("two")
        assert len(rig.built) == 1
        pipeline = sup.pipeline
        sup.stop("a")
        sup.stop("b")
        assert log_text().count("wake: stopping listener") == 1
        await sup.shutdown()
        assert len(pipeline.pids) == 2 and gone(*pipeline.pids)()
    run(body())


def test_shutdown_ends_the_listener_and_waits_for_it(run, rig):
    async def body():
        rig.install()
        rig.enable()
        sup = rig.supervisor()
        sup.attach()
        sup.start("test")
        await until(lambda: rig.pids())
        rec, lis = rig.pids()
        await sup.shutdown()
        assert gone(rec, lis)()                                      # no polling: shutdown returned after the exit
        assert "wake: stopping listener (daemon stopping)" in log_text()
        sup.start("after shutdown")                                  # a closed supervisor stays closed
        assert len(rig.built) == 1
    run(body())


# ================================================================ the menu

def test_the_menu_items_are_disabled_until_the_venv_exists_and_then_live(run, rig):
    async def body():
        sup = rig.supervisor()
        model = build_menu(mics=[], models=[], wake=sup)
        items = {i["id"]: i for i in model["items"]}
        assert (items["wake:toggle"]["title"], items["wake:toggle"]["disabled"]) == ("Voice trigger: not installed", True)
        assert items["wakeword"]["disabled"] is True and all(c["disabled"] for c in items["wakeword"]["children"])
        rig.install()                                               # `tools/wake-setup.sh` just finished
        items = {i["id"]: i for i in build_menu(mics=[], models=[], wake=sup)["items"]}
        assert (items["wake:toggle"]["title"], items["wake:toggle"]["disabled"], items["wake:toggle"]["checked"]) == \
            ("Voice trigger: OFF", False, False)
        assert items["wakeword"]["disabled"] is False and not any(c["disabled"] for c in items["wakeword"]["children"])
        await sup.shutdown()
    run(body())


def test_clicking_the_items_writes_the_files_and_drives_the_listener(run, rig):
    async def body():
        rig.install()
        sup = rig.supervisor()
        menu = Menu(wake=sup)
        assert menu.click("wake:toggle") is True
        assert config.get_wake_enabled() is True and (paths.lw_home() / "wake").read_text() == "on"
        assert sup.running and rig.built == [("hey_mycroft", None)]
        await until(lambda: rig.pids())
        first = rig.pids()

        menu.click("wakeword:hey_jarvis")                           # restarts with the new word
        assert (paths.lw_home() / "wake-model").read_text() == "hey_jarvis"
        assert rig.built[-1] == ("hey_jarvis", None) and sup.running
        await until(lambda: rig.pids(1))
        await until(gone(*first))
        assert rig.argv_of_listener(1)[1:] == ["read", "hey_jarvis"]
        assert build_menu(mics=[], models=[], wake=sup)["items"][7]["title"] == "Voice trigger: ON · hey jarvis"

        menu.click("wake:toggle")                                   # off
        assert config.get_wake_enabled() is False and not sup.running
        assert (paths.lw_home() / "wake").read_text() == "off"
        await until(gone(*rig.pids(1)))
        menu.click("wakeword:hey_rhasspy")                          # the word is kept while it is off, nothing starts
        assert config.get_wake_word() == "hey_rhasspy" and len(rig.built) == 2
        await sup.shutdown()
    run(body())


def test_a_click_without_the_venv_is_refused_and_changes_nothing(run, rig):
    async def body():
        sup = rig.supervisor()
        menu = Menu(wake=sup)
        with pytest.raises(MenuError, match="not installed"):
            menu.click("wake:toggle")
        with pytest.raises(MenuError, match="not installed"):
            menu.click("wakeword:hey_jarvis")
        assert not (paths.lw_home() / "wake").exists() and not (paths.lw_home() / "wake-model").exists()
    run(body())


def test_the_off_by_default_setting_and_the_word_default(run, rig):
    assert config.get_wake_enabled() is False and config.get_wake_word() == "hey_mycroft"
    assert not (paths.lw_home() / "wake").exists()


# ================================================================ the gates

def sysfs(root, supplies):
    """supplies: {name: {file: content}}"""
    for name, files in supplies.items():
        directory = root / name
        directory.mkdir(parents=True)
        for filename, content in files.items():
            (directory / filename).write_text(content + "\n")
    return root


@pytest.mark.parametrize("supplies,expected", [
    ({}, True),                                                                                           # no supply data at all
    ({"AC": {"type": "Mains", "online": "1"}}, True),                                                    # a desktop
    ({"AC": {"type": "Mains", "online": "1"}, "BAT0": {"type": "Battery", "status": "Charging"}}, True),
    ({"AC": {"type": "Mains", "online": "0"}, "BAT0": {"type": "Battery", "status": "Discharging"}}, False),
    ({"AC": {"type": "Mains", "online": "0"}, "BAT0": {"type": "Battery", "status": "Full"}}, True),
    ({"BAT0": {"type": "Battery", "status": "Discharging"}}, False),
    ({"BAT0": {"type": "Battery", "status": "Not charging"}}, True),
    ({"BAT0": {"type": "Battery", "status": "Unknown"}}, True),                                          # only "Discharging" is battery
    ({"ucsi": {"type": "USB", "online": "1"}, "BAT0": {"type": "Battery", "status": "Discharging"}}, True),   # USB-C charging
    ({"AC": {"type": "Mains", "online": "0"}, "BAT0": {"type": "Battery", "status": "Discharging"},
      "BAT1": {"type": "Battery", "status": "Charging"}}, True),
    ({"hidpp": {"type": "Battery", "status": "Discharging", "scope": "Device"}}, True),                  # a mouse is not the machine
    ({"hidpp": {"type": "Battery", "status": "Discharging", "scope": "Device"},
      "BAT0": {"type": "Battery", "status": "Discharging", "scope": "System"}}, False),
])
def test_power_source_from_sysfs(tmp_path, supplies, expected):
    root = sysfs(tmp_path / "ps", supplies) if supplies else tmp_path / "ps"
    root.mkdir(exist_ok=True)
    assert on_mains_power(str(root)) is expected


def test_an_unreadable_power_supply_directory_counts_as_mains(tmp_path):
    assert on_mains_power(str(tmp_path / "missing")) is True


class FakeRun:
    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.calls = []

    async def __call__(self, argv, *, timeout):
        self.calls.append(argv)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def result(text, code=0):
    from localwhisper.runner import RunResult
    return RunResult(code, text.encode(), b"")


@pytest.mark.parametrize("outcomes,expected", [
    ([result("(true,)\n")], False),                                  # the screensaver is active: blanked or locked
    ([result("(false,)\n")], True),
    ([result("", 1), result("(false,)\n")], True),                  # no GNOME screensaver, the freedesktop name answers
    ([result("", 1), result("", 1)], None),
    ([result("garbage"), result("garbage")], None),
    ([FileNotFoundError("gdbus")], None),
    ([TimeoutError()], None),
])
def test_screen_state_from_the_screensaver(run, outcomes, expected):
    async def body():
        fake = FakeRun(*outcomes)
        assert await screen_is_on(fake) is expected
        assert fake.calls[0] == ["gdbus", "call", "--session", "--dest", "org.gnome.ScreenSaver", "--object-path",
                                 "/org/gnome/ScreenSaver", "--method", "org.gnome.ScreenSaver.GetActive"]
        if len(fake.calls) > 1:
            assert fake.calls[1][4] == "org.freedesktop.ScreenSaver"
    run(body())


def test_screen_state_runs_gdbus_for_real_against_a_fake_on_the_path(run, tmp_path, monkeypatch):
    fakebin = tmp_path / "fakebin"
    fakebin.mkdir()
    (fakebin / "gdbus").write_text('#!/bin/sh\necho "$@" >> "%s"\necho "(true,)"\n' % (tmp_path / "gdbus.log"))
    (fakebin / "gdbus").chmod(0o755)
    monkeypatch.setenv("PATH", str(fakebin))

    async def body():
        assert await screen_is_on() is False
        assert (tmp_path / "gdbus.log").read_text().strip() == \
            "call --session --dest org.gnome.ScreenSaver --object-path /org/gnome/ScreenSaver --method org.gnome.ScreenSaver.GetActive"
    run(body())


def test_the_gates_start_and_stop_the_listener_on_a_change_only(run, rig):
    async def body():
        rig.install()
        rig.enable()
        sup = rig.supervisor()
        await sup.gate_tick()                                       # first look: nothing changed, nothing running yet
        assert rig.built == []
        sup.start("enabled at load")
        assert len(rig.built) == 1
        await sup.gate_tick()
        assert len(rig.built) == 1 and "running on battery" not in log_text()

        rig.power = False                                           # unplugged
        await sup.gate_tick()
        assert not sup.running and "wake: stopping listener (running on battery)" in log_text()
        await sup.gate_tick()                                       # and again: no second log line
        assert log_text().count("running on battery") == 1
        assert sup.status_label() == "ON · on battery"

        rig.power = True
        await sup.gate_tick()
        assert sup.running and "wake: starting listener (power connected, model=hey_mycroft)" in log_text()

        rig.screen = False                                          # the screen blanks
        await sup.gate_tick()
        assert not sup.running and "wake: stopping listener (screen off)" in log_text()
        rig.screen = True
        await sup.gate_tick()
        assert sup.running and "wake: starting listener (screen on, model=hey_mycroft)" in log_text()
        assert len(rig.built) == 3
        await sup.shutdown()
    run(body())


def test_a_screen_that_comes_back_while_on_battery_does_not_start_the_listener(run, rig):
    async def body():
        rig.install()
        rig.enable()
        sup = rig.supervisor()
        sup.start("t")
        rig.screen = False
        await sup.gate_tick()
        rig.power = False
        await sup.gate_tick()
        rig.screen = True
        await sup.gate_tick()
        assert not sup.running and "wake: on battery, listener stays down (screen on)" in log_text()
        await sup.shutdown()
    run(body())


def test_the_gates_are_not_looked_at_while_the_feature_is_off_or_not_installed(run, rig):
    async def body():
        calls = []

        async def probe():
            calls.append("screen")
            return True

        sup = rig.supervisor(screen_probe=probe, power_probe=lambda: calls.append("power") or True)
        await sup.gate_tick()
        rig.enable()
        await sup.gate_tick()                                       # on, but there is no venv
        assert calls == []
        rig.install()
        await sup.gate_tick()
        assert calls == ["power", "screen"]
        await sup.shutdown()
    run(body())


def test_an_unknown_screen_leaves_the_gate_open_and_says_so_once(run, rig):
    async def body():
        async def unknown():
            return None

        rig.install()
        rig.enable()
        sup = rig.supervisor(screen_probe=unknown)
        sup.start("test")
        await sup.gate_tick()
        await sup.gate_tick()
        assert sup.running and sup.screen_on is True
        assert log_text().count("wake: screen state is not available") == 1
        await sup.shutdown()
    run(body())


def test_probes_that_raise_are_logged_and_never_stop_the_listener(run, rig):
    async def body():
        async def boom():
            raise RuntimeError("bus gone")

        def bad_power():
            raise OSError("sysfs")

        rig.install()
        rig.enable()
        sup = rig.supervisor(screen_probe=boom, power_probe=bad_power)
        sup.start("test")
        await sup.gate_tick()
        assert sup.running
        text = log_text()
        assert "wake: power state unreadable (OSError: sysfs)" in text
        assert "wake: screen state unreadable (RuntimeError: bus gone)" in text
        await sup.shutdown()
    run(body())


def test_the_gate_poll_runs_by_itself_after_attach(run, rig):
    async def body():
        rig.install()
        rig.enable()
        sup = rig.supervisor(timings=WakeTimings(gate_poll_secs=0.02, term_grace_secs=0.5))
        sup.start("test")
        sup.attach()
        rig.power = False
        await until(lambda: not sup.running)
        rig.power = True
        await until(lambda: sup.running)
        await sup.shutdown()
        assert sup._gate_task is None
    run(body())


# ================================================================ the silence watch

class Ctl:
    """The parts of the Controller the watch reads."""

    def __init__(self):
        self.job = SimpleNamespace(dir="job-dir")
        self.pipeline = SimpleNamespace(current=self.job)
        self.is_recording = True
        self.is_warming_up = False
        self.recording_locked = False
        self.stops = 0

    def stop_recording(self):
        self.stops += 1
        self.is_recording = False


class Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


class Chunks:
    """`files` names the chunks that exist; `rms` maps a name to its RMS."""

    def __init__(self):
        self.files = []
        self.rms = {}
        self.listed = []

    def list(self, directory):
        self.listed.append(directory)
        return list(self.files)

    def measure(self, name):
        return self.rms[name]


def watch_rig(**timings):
    ctl, clock, chunks, lines = Ctl(), Clock(), Chunks(), []
    watch = SilenceWatch(ctl, timings=WakeTimings(watch_poll_secs=3600, **timings), clock=clock, rms=chunks.measure,
                         chunks=chunks.list, log_fn=lines.append)
    return ctl, clock, chunks, lines, watch


def tick(watch, clock, advance=0.5):
    clock.now += advance
    watch._tick()


def test_the_documented_constants_are_the_macs():
    assert (SILENCE_RMS, SILENCE_SECS, LEAD_SECS, MAX_SECS) == (100, 8, 12, 600)
    timings = WakeTimings()
    assert (timings.silence_secs, timings.lead_secs, timings.max_secs, timings.watch_poll_secs) == (8, 12, 600, 0.5)


def test_eight_quiet_seconds_after_speech_end_the_dictation(run):
    async def body():
        ctl, clock, chunks, lines, watch = watch_rig()
        watch.start()
        chunks.files, chunks.rms = ["c0", "c1", "c2"], {"c0": 500, "c1": 450, "c2": 0}
        tick(watch, clock)                                           # c1 is judged (the second to last): speech
        chunks.files, chunks.rms = ["c0", "c1", "c2", "c3"], {"c0": 500, "c1": 450, "c2": 20, "c3": 0}
        tick(watch, clock)                                           # c2 is quiet: the quiet timer starts here
        quiet_from = clock.now
        for _ in range(15):
            tick(watch, clock)
        assert ctl.stops == 0 and watch.active                      # 7.5 s of quiet so far
        tick(watch, clock)
        assert ctl.stops == 1 and not watch.active
        assert lines == ["wake: 8.0s of silence, stopping"] and clock.now - quiet_from == 8.0
    run(body())


def test_speech_resets_the_quiet_timer(run):
    async def body():
        ctl, clock, chunks, lines, watch = watch_rig()
        watch.start()
        chunks.files, chunks.rms = ["a", "b", "c"], {"b": 500}
        tick(watch, clock)
        chunks.rms["b"] = 5
        for _ in range(14):                                          # 7 s quiet
            tick(watch, clock)
        chunks.rms["b"] = 900                                        # the user speaks again
        tick(watch, clock)
        chunks.rms["b"] = 5
        for _ in range(16):                                          # the quiet timer starts at the first of these: 7.5 s
            tick(watch, clock)
        assert ctl.stops == 0
        tick(watch, clock)
        assert ctl.stops == 1
        watch.stop()
    run(body())


def test_a_chunk_exactly_at_the_threshold_counts_as_speech(run):
    async def body():
        ctl, clock, chunks, lines, watch = watch_rig(silence_secs=1.0, lead_secs=1.0)
        watch.start()
        chunks.files, chunks.rms = ["a", "b", "c"], {"b": SILENCE_RMS}
        for _ in range(4):
            tick(watch, clock)
        assert ctl.stops == 0                                        # speech heard: the lead timeout does not apply
        chunks.rms["b"] = SILENCE_RMS - 1
        for _ in range(4):
            tick(watch, clock)
        assert ctl.stops == 1 and lines[-1].endswith("of silence, stopping")
    run(body())


def test_nobody_speaking_within_twelve_seconds_ends_it(run):
    async def body():
        ctl, clock, chunks, lines, watch = watch_rig()
        watch.start()
        chunks.files, chunks.rms = ["a", "b", "c"], {"b": 3}
        for _ in range(23):
            tick(watch, clock)
        assert ctl.stops == 0
        tick(watch, clock)
        assert ctl.stops == 1 and lines == ["wake: nothing was said within 12s, stopping"]
    run(body())


def test_only_finished_chunks_are_judged(run):
    async def body():
        ctl, clock, chunks, lines, watch = watch_rig()
        watch.start()
        chunks.files, chunks.rms = ["only"], {"only": 9999}
        tick(watch, clock)                                           # one chunk: nothing to judge yet
        chunks.files, chunks.rms = ["a", "b"], {"a": 9999, "b": 0}   # the newest one is short and reads as silence
        for _ in range(23):
            tick(watch, clock)
        assert ctl.stops == 0 and watch.active                       # `a` is speech: heard; `b` is never looked at
        assert chunks.listed[0] == "job-dir"
        watch.stop()
    run(body())


def test_the_hard_cap_stops_a_dictation_that_never_ends(run):
    async def body():
        ctl, clock, chunks, lines, watch = watch_rig()
        watch.start()
        chunks.files, chunks.rms = ["a", "b", "c"], {"b": 700}
        clock.now += 599.5
        watch._tick()
        assert ctl.stops == 0
        tick(watch, clock)
        assert ctl.stops == 1 and lines == ["wake: hit the 600s cap, stopping"]
    run(body())


def test_a_locked_dictation_is_left_alone_and_counts_as_heard(run):
    async def body():
        ctl, clock, chunks, lines, watch = watch_rig()
        watch.start()
        chunks.files, chunks.rms = ["a", "b", "c"], {"b": 0}
        ctl.recording_locked = True
        for _ in range(60):                                          # a minute of quiet while pinned
            tick(watch, clock)
        assert ctl.stops == 0 and watch.active
        ctl.recording_locked = False                                 # unpinned: the quiet timer starts from here
        for _ in range(16):
            tick(watch, clock)
        assert ctl.stops == 0
        tick(watch, clock)
        assert ctl.stops == 1 and lines[-1].endswith("of silence, stopping")
    run(body())


def test_the_watch_gives_up_when_the_dictation_ended_another_way(run):
    async def body():
        ctl, clock, chunks, lines, watch = watch_rig()
        watch.start()
        ctl.is_recording = False                                     # the trigger key was tapped
        tick(watch, clock)
        assert not watch.active and ctl.stops == 0 and lines == []
    run(body())


def test_the_watch_gives_up_when_a_newer_job_took_over(run):
    async def body():
        ctl, clock, chunks, lines, watch = watch_rig()
        watch.start()
        ctl.pipeline.current = SimpleNamespace(dir="newer")          # a key press started another dictation
        tick(watch, clock)
        assert not watch.active and ctl.stops == 0
    run(body())


def test_a_warm_up_still_counts_as_the_dictation_being_alive(run):
    async def body():
        ctl, clock, chunks, lines, watch = watch_rig()
        ctl.is_recording, ctl.is_warming_up = False, True
        watch.start()
        tick(watch, clock)
        assert watch.active
        watch.stop()
    run(body())


def test_a_failing_measurement_is_logged_and_the_watch_goes_on(run):
    async def body():
        ctl, clock, chunks, lines, watch = watch_rig()
        watch.start()
        chunks.files = ["a", "b", "c"]                               # no entry in `rms`: KeyError
        tick(watch, clock)
        assert lines == ["wake: silence watch failed (KeyError: 'b')"] and watch.active
        chunks.rms = {"b": 900}
        tick(watch, clock)
        assert watch.active
        watch.stop()
    run(body())


def test_restarting_the_watch_forgets_the_previous_run(run):
    async def body():
        ctl, clock, chunks, lines, watch = watch_rig()
        watch.start()
        chunks.files, chunks.rms = ["a", "b", "c"], {"b": 900}
        tick(watch, clock)
        ctl.pipeline.current = ctl.job = SimpleNamespace(dir="second")
        watch.start()                                                # a second wake dictation
        chunks.rms = {"b": 3}
        for _ in range(23):
            tick(watch, clock)
        assert ctl.stops == 0
        tick(watch, clock)
        assert lines == ["wake: nothing was said within 12s, stopping"]
    run(body())


# ================================================================ voice_trigger

class FakeCtl(Ctl):
    def __init__(self):
        super().__init__()
        self.started = 0
        self.fail = False
        self.is_recording = False

    def start_recording(self):
        if self.fail:
            raise RuntimeError("no recorder")
        self.started += 1
        self.is_recording = True


def trigger_rig(rig):
    ctl, sounds = FakeCtl(), []
    rig.controller = ctl
    sup = rig.supervisor(timings=WakeTimings(watch_poll_secs=3600, term_grace_secs=0.5))
    sup._play_sound = lambda name, volume=None: sounds.append((name, volume))
    return sup, ctl, sounds


def test_a_trigger_while_the_feature_is_off_does_nothing(run, rig):
    async def body():
        sup, ctl, sounds = trigger_rig(rig)
        assert sup.voice_trigger() == {"started": False, "reason": "disabled"}
        assert ctl.started == 0 and sounds == [] and log_text() == ""
    run(body())


def test_a_trigger_starts_a_dictation_like_a_key_press_and_arms_the_silence_watch(run, rig):
    async def body():
        rig.enable()
        sup, ctl, sounds = trigger_rig(rig)
        assert sup.voice_trigger() == {"started": True}
        assert ctl.started == 1 and sounds == [("Morse", 0.3)]
        assert "wake: detected, starting dictation" in log_text()
        assert sup.watch.active
        sup.watch.stop()
    run(body())


@pytest.mark.parametrize("recording,warming", [(True, False), (False, True)])
def test_a_trigger_during_a_dictation_is_ignored(run, rig, recording, warming):
    async def body():
        rig.enable()
        sup, ctl, sounds = trigger_rig(rig)
        ctl.is_recording, ctl.is_warming_up = recording, warming
        assert sup.voice_trigger() == {"started": False, "reason": "busy"}
        assert ctl.started == 0 and sounds == [] and sup.watch is None
        assert "wake: detection ignored, a dictation is already running" in log_text()
    run(body())


def test_a_dictation_that_is_only_being_transcribed_does_not_block_a_trigger(run, rig):
    async def body():
        rig.enable()
        sup, ctl, sounds = trigger_rig(rig)
        ctl.is_recording = False                                     # recording finished, the pipeline is still busy
        assert sup.voice_trigger() == {"started": True}
        sup.watch.stop()
    run(body())


def test_a_start_that_fails_is_reported_and_no_watch_is_armed(run, rig):
    async def body():
        rig.enable()
        sup, ctl, sounds = trigger_rig(rig)
        ctl.fail = True
        assert sup.voice_trigger() == {"started": False, "reason": "error"}
        assert "wake: could not start the dictation (RuntimeError: no recorder)" in log_text() and sup.watch is None
    run(body())


def test_a_sound_that_fails_does_not_stop_the_dictation(run, rig):
    async def body():
        rig.enable()
        sup, ctl, _ = trigger_rig(rig)

        def broken(name, volume=None):
            raise OSError("no pw-play")

        sup._play_sound = broken
        assert sup.voice_trigger() == {"started": True} and ctl.started == 1
        sup.watch.stop()
    run(body())


# ================================================================ in the daemon

FAKE_SITE_FILES = {
    "numpy/__init__.py": '''
        import array
        int16 = "h"
        def frombuffer(raw, dtype):
            return array.array(dtype, raw)
    ''',
    "openwakeword/__init__.py": "",
    "openwakeword/model.py": '''
        import json, os
        class Model:
            def __init__(self, wakeword_models, inference_framework):
                self.word = wakeword_models[0]
                with open(os.environ["FAKE_OWW_LOG"], "a") as f:
                    f.write(json.dumps({"models": wakeword_models, "framework": inference_framework}) + "\\n")
            def predict(self, frame):
                return {self.word: 1.0 if max(abs(x) for x in frame) >= 5000 else 0.0,
                        "other_word": 1.0}
            def reset(self):
                with open(os.environ["FAKE_OWW_LOG"], "a") as f:
                    f.write('"reset"\\n')
    ''',
}


def fake_site(tmp_path):
    root = tmp_path / "fake-site"
    for name, content in FAKE_SITE_FILES.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(content))
    return root


def phrase_wav(path, quiet_before=2.0, loud=0.5, quiet_after=6.0):
    """Room noise, half a second that the fake model takes for the phrase, room noise."""
    samples = array.array("h", [5] * int(16000 * quiet_before) + [8000] * int(16000 * loud)
                          + [5] * int(16000 * quiet_after))
    write_wav(str(path), samples)
    return path


def daemon_wake_options(rig, **extra):
    options = {"commands": rig.commands, "power_probe": lambda: rig.power, "screen_probe": rig.screen_probe,
               "timings": WakeTimings(watch_poll_secs=0.05, lead_secs=0.5, silence_secs=0.3, max_secs=30,
                                      term_grace_secs=0.5, gate_poll_secs=60.0)}
    options.update(extra)
    return options


def test_the_menu_of_the_daemon_enables_when_the_venv_appears_and_shows_the_status(run, rig):
    async def body():
        async with running(wake_options=daemon_wake_options(rig)) as d:
            model = d.menu_model()
            toggle = next(i for i in model["items"] if i["id"] == "wake:toggle")
            assert (toggle["title"], toggle["disabled"]) == ("Voice trigger: not installed", True)
            shell = await FakeShell.connect()
            rig.install()
            assert d.status()["wake"] == {"installed": True, "enabled": False, "running": False}
            d.menu_click("wake:toggle")
            assert d.wake.running and config.get_wake_enabled()
            await until(lambda: shell.of("menu") and any(
                i["id"] == "wake:toggle" and i["title"] == "Voice trigger: ON · hey mycroft"
                for i in shell.of("menu")[-1]["items"]))
            assert d.status()["wake"]["running"] is True
            d.menu_click("wake:toggle")
            await until(lambda: any(i["id"] == "wake:toggle" and i["title"] == "Voice trigger: OFF"
                                    for i in shell.of("menu")[-1]["items"]))
            await shell.close()
    run(body())


def test_an_enabled_listener_starts_with_the_daemon_and_is_gone_when_it_stops(run, rig):
    async def body():
        rig.install()
        rig.enable("hey_jarvis")
        async with running(wake_options=daemon_wake_options(rig)) as d:
            assert d.wake.running and "wake: starting listener (enabled at load, model=hey_jarvis)" in log_text()
            await until(lambda: rig.pids())
            pids = rig.pids()
            assert log_text().index("loaded (trigger=") < log_text().index("wake: starting listener")
        assert gone(*pids)()                                         # stop() returned after the processes were gone
        text = log_text()
        assert text.index("wake: stopping listener (daemon stopping)") < text.index("daemon: stopped")
    run(body())


def test_a_disabled_voice_trigger_never_starts_at_load(run, rig):
    async def body():
        rig.install()
        async with running(wake_options=daemon_wake_options(rig)) as d:
            assert not d.wake.running and rig.built == []
    run(body())


def test_under_test_hooks_the_real_pipeline_is_never_started(run, rig):
    """`--test-hooks` keeps the daemon away from the desktop; the microphone belongs to it."""
    async def body():
        rig.install()
        rig.enable()
        async with running(wake_options={"power_probe": lambda: True}) as d:
            assert not d.wake.running
            assert "wake: listener not started (disabled under --test-hooks)" in log_text()
            assert await d.wake._screen_probe() is None
    run(body())


def test_the_wake_trigger_request_starts_a_dictation_and_a_second_one_is_busy(run, rig):
    async def body():
        with MockServer(default=says("hello")) as srv:
            point_at(srv)
            async with running(wake_options=daemon_wake_options(rig)) as d:
                wire = await Wire.connect()
                await wire.hello("wake")
                reply = await wire.ask(1, "wake.trigger", word="hey_mycroft", score=0.99)
                assert reply["ok"] is True and reply["result"] == {"started": False, "reason": "disabled"}
                config.set_wake_enabled(True)
                reply = await wire.ask(2, "wake.trigger", word="hey_mycroft", score=0.99)
                assert reply["result"] == {"started": True}
                await until(lambda: d.controller.is_recording)
                reply = await wire.ask(3, "wake.trigger", word="hey_mycroft", score=0.99)
                assert reply["result"] == {"started": False, "reason": "busy"}
                assert "Morse" in d.sounds
                text = log_text()
                assert "wake: detected, starting dictation" in text
                assert "wake: detection ignored, a dictation is already running" in text
                await until(lambda: d.controller.recorder is None)  # the whole file has been replayed
                d.controller.stop_recording()                        # tapping the trigger ends a voice-started dictation
                await until(lambda: d.memory.inserts, timeout=10)
                assert d.memory.inserts[0][0].lower() == "hello"
                await wire.close()
    run(body())


def test_a_wake_dictation_ends_after_speech_and_silence_by_the_real_chunks(run, rig):
    async def body():
        with MockServer(default=says("hello")) as srv:
            point_at(srv)
            config.set_wake_enabled(True)
            options = daemon_wake_options(rig, timings=WakeTimings(watch_poll_secs=0.05, lead_secs=30, silence_secs=0.4,
                                                                  max_secs=60, gate_poll_secs=60.0))
            speech = HELLO_WAV.parent / "en_speech_then_silence.wav"
            async with running(wake_options=options, wav=speech, speed=4) as d:
                wire = await Wire.connect()
                await wire.hello("wake")
                assert (await wire.ask(1, "wake.trigger"))["result"] == {"started": True}
                await until(lambda: d.memory.inserts, timeout=15)
                text = log_text()
                assert "of silence, stopping" in text and "recording: stop" in text
                assert "nothing was said" not in text
                await wire.close()
    run(body())


def test_the_whole_chain_from_audio_to_inserted_text(run, rig, tmp_path):
    """Raw recorder (file source) -> pipe -> the real listener over a fake openWakeWord -> the socket ->
    the daemon starts a dictation -> the silence watch ends it -> the text is inserted."""
    async def body():
        site = fake_site(tmp_path)
        oww_log = tmp_path / "oww.jsonl"
        wav = phrase_wav(tmp_path / "phrase.wav")
        rig.install()
        rig.enable()

        def commands(word, device):
            recorder, listener = default_commands(word, device, socket_path=paths.socket_path(),
                                                  python=paths.wake_python())
            return recorder + ["--source", f"file:{wav}", "--speed", "4"], listener

        env = dict(os.environ, PYTHONPATH=str(site), FAKE_OWW_LOG=str(oww_log))
        with MockServer(default=says("hello")) as srv:
            point_at(srv)
            options = daemon_wake_options(rig, commands=commands, env=env)
            speech = HELLO_WAV.parent / "en_speech_then_silence.wav"      # what the dictation itself records
            async with running(wake_options=options, wav=speech, speed=4) as d:
                await until(lambda: "DETECTED hey_mycroft" in log_text(), timeout=15)
                await until(lambda: d.memory.inserts, timeout=20)
                text = log_text()
                assert d.memory.inserts[0][0].lower() == "hello"
                assert "wake: loaded hey_mycroft (onnx), threshold=0.95, hold=1 frame(s)" in text
                assert "wake: detected, starting dictation" in text
                assert text.count("wake: detected, starting dictation") == 1     # one phrase, one dictation
                assert "Morse" in d.sounds
                assert "wake: trigger delivered: dictation started" in text
                assert "recording: stop" in text and ("of silence, stopping" in text or "nothing was said" in text)
                armed = [json.loads(line) for line in oww_log.read_text().splitlines() if line.startswith("{")]
                assert armed == [{"models": ["hey_mycroft"], "framework": "onnx"}]    # one word, onnx backend
            await until(lambda: "wake: listener exited" in log_text())
    run(body())


def test_the_chain_stays_quiet_on_audio_without_the_phrase(run, rig, tmp_path):
    async def body():
        site = fake_site(tmp_path)
        wav = phrase_wav(tmp_path / "quiet.wav", quiet_before=3.0, loud=0.0, quiet_after=1.0)
        rig.install()
        rig.enable()

        def commands(word, device):
            recorder, listener = default_commands(word, device, socket_path=paths.socket_path(),
                                                  python=paths.wake_python())
            return recorder + ["--source", f"file:{wav}", "--speed", "8"], listener

        env = dict(os.environ, PYTHONPATH=str(site), FAKE_OWW_LOG=str(tmp_path / "oww.jsonl"))
        async with running(wake_options=daemon_wake_options(rig, commands=commands, env=env)) as d:
            await until(lambda: "wake: listener exited, code=0" in log_text(), timeout=15)    # the file ended
            assert "DETECTED" not in log_text() and not d.controller.is_recording
            assert "wake: detected" not in log_text()
    run(body())


def test_no_process_of_the_pipeline_outlives_the_daemon(run, rig, tmp_path):
    async def body():
        rig.install()
        rig.enable()
        async with running(wake_options=daemon_wake_options(rig)) as d:
            await until(lambda: rig.pids())
            pids = rig.pids() + tuple(d.wake.pipeline.pids)
        assert gone(*pids)()
    run(body())
