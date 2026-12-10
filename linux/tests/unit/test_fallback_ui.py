"""When the daemon starts the GTK3 fallback UI (PLAN T17, `daemon.FallbackUi`): not before 10 s
without a `shell` client, never while a `shell` or a `gtk` client is connected, ended when the
extension connects or the daemon stops, started again when the extension leaves. The process is a
recording fake, so nothing is started, and the delay is shrunk to milliseconds.
"""

import asyncio
import sys

import pytest

from localwhisper import daemon as daemon_module
from localwhisper.daemon import FALLBACK_UI_DELAY_SECS, Daemon, FallbackUi, Options
from tests.unit.test_daemon import FAST, running
from tests.unit.uiwire import FakeShell, Wire, log_text, until

DELAY = 0.05
SLOW = 0.4              # for the tests that must connect a client before the delay ends, with room to spare


class FakeProc:
    """A Popen stand-in: alive until terminated or `exit()` is called."""

    def __init__(self, pid):
        self.pid = pid
        self.code = None
        self.terminated = False

    def poll(self):
        return self.code

    def terminate(self):
        self.terminated = True
        self.code = -15

    def wait(self):
        return self.code if self.code is not None else 0


class Spawner:
    def __init__(self, fail=False):
        self.calls = []
        self.procs = []
        self.fail = fail

    def __call__(self, argv, env, cwd):
        if self.fail:
            raise FileNotFoundError("no python")
        self.calls.append((list(argv), dict(env), cwd))
        self.procs.append(FakeProc(1000 + len(self.procs)))
        return self.procs[-1]


async def settle(seconds=DELAY * 3):
    await asyncio.sleep(seconds)


def options(**kwargs):
    return Options(test_hooks=True, hotkey=False, fallback_ui=True, **kwargs)


def test_the_delay_is_ten_seconds_and_in_process_daemons_default_to_no_fallback():
    assert FALLBACK_UI_DELAY_SECS == 10.0
    assert Options().fallback_ui is False and Options(test_hooks=True).fallback_ui is False


def test_without_any_client_the_gtk_client_is_started_once_with_the_right_command(run):
    async def body():
        spawn = Spawner()
        async with running(options(), fallback_delay=DELAY, fallback_spawn=spawn):
            assert spawn.calls == []                                   # not before the delay
            await settle()
            await settle()
            (argv, env, cwd), = spawn.calls
            assert argv == [sys.executable, "-m", "ui_gtk3"]
            assert cwd == FallbackUi.LINUX_DIR and (cwd + "/ui_gtk3").startswith(cwd)
            assert env["PYTHONPATH"].split(":")[0] == FallbackUi.LINUX_DIR
            assert "started the GTK fallback UI (pid 1000)" in log_text()
        assert spawn.procs[0].terminated, "the daemon's shutdown must end the client it started"
    run(body())


def test_a_shell_client_within_the_delay_keeps_the_fallback_away(run):
    async def body():
        spawn = Spawner()
        async with running(options(), fallback_delay=SLOW, fallback_spawn=spawn):
            shell = await FakeShell.connect(kind="shell")
            await settle(SLOW * 1.5)
            assert spawn.calls == []
            await shell.close()
    run(body())


def test_a_gtk_client_that_was_started_by_hand_is_not_doubled(run):
    async def body():
        spawn = Spawner()
        async with running(options(), fallback_delay=SLOW, fallback_spawn=spawn):
            wire = await Wire.connect()
            await wire.hello("gtk", caps=("overlay", "menu"))
            await settle(SLOW * 1.5)
            assert spawn.calls == []
            await wire.close()
    run(body())


def test_other_client_kinds_do_not_count_as_a_shell(run):
    async def body():
        spawn = Spawner()
        async with running(options(), fallback_delay=SLOW, fallback_spawn=spawn):
            cli = await Wire.connect()
            await cli.hello("cli")
            await settle(SLOW * 1.5)
            assert len(spawn.calls) == 1
            await cli.close()
    run(body())


def test_a_shell_client_that_connects_later_ends_the_fallback(run):
    async def body():
        spawn = Spawner()
        async with running(options(), fallback_delay=DELAY, fallback_spawn=spawn):
            await settle(DELAY * 4)
            proc = spawn.procs[0]
            assert not proc.terminated
            shell = await FakeShell.connect(kind="shell")
            await until(lambda: proc.terminated)
            assert "a Shell extension connected - stopping the GTK fallback UI" in log_text()
            await shell.close()
    run(body())


def test_when_the_shell_client_leaves_the_fallback_comes_back_after_the_delay(run):
    async def body():
        spawn = Spawner()
        async with running(options(), fallback_delay=SLOW, fallback_spawn=spawn):
            shell = await FakeShell.connect(kind="shell")
            await settle(SLOW * 1.5)
            assert spawn.calls == []
            await shell.close()
            await until(lambda: len(spawn.calls) == 1, timeout=SLOW * 5)
    run(body())


def test_a_running_client_is_not_started_twice(run):
    async def body():
        spawn = Spawner()
        async with running(options(), fallback_delay=DELAY, fallback_spawn=spawn) as d:
            await until(lambda: len(spawn.calls) == 1)
            d.fallback._arm()
            await settle(DELAY * 4)
            assert len(spawn.calls) == 1
    run(body())


def test_a_failed_start_is_logged_and_does_not_stop_the_daemon(run):
    async def body():
        spawn = Spawner(fail=True)
        async with running(options(), fallback_delay=DELAY, fallback_spawn=spawn) as d:
            await until(lambda: "could not start the GTK fallback UI (FileNotFoundError" in log_text())
            assert (await FakeShell.connect(kind="test")) is not None and d.started
    run(body())


def test_disabled_it_never_starts(run):
    async def body():
        spawn = Spawner()
        async with running(Options(test_hooks=True, hotkey=False), fallback_delay=DELAY, fallback_spawn=spawn):
            await settle(DELAY * 4)
            assert spawn.calls == []
    run(body())


def test_stopping_the_daemon_does_not_start_it_while_the_clients_are_closed(run):
    async def body():
        spawn = Spawner()
        d = Daemon(options(), fallback_delay=SLOW, fallback_spawn=spawn, timings=FAST)
        await d.start()
        shell = await FakeShell.connect(kind="shell")
        await d.stop()                                       # the shell client is closed by the shutdown
        await settle(SLOW * 1.5)
        assert spawn.calls == []
        await shell.close()
    run(body())


@pytest.mark.parametrize("argv, expected", [
    ([], True), (["--test-hooks"], False), (["--fallback-ui", "on", "--test-hooks"], True),
    (["--fallback-ui", "off"], False), (["--fallback-ui", "auto"], True)])
def test_the_command_line_turns_the_fallback_on_except_under_test_hooks(monkeypatch, argv, expected):
    seen = []

    async def fake_run(opts):
        seen.append(opts)
    monkeypatch.setattr(daemon_module, "run", fake_run)
    assert daemon_module.main(argv) == 0
    assert seen[0].fallback_ui is expected
