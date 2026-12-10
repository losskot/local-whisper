"""Independent audit, step 4: failure injection through the daemon (SPEC 4.5 to 4.7, 6.1, 10.5, 13).

The daemon runs in-process with `--test-hooks` semantics (in-memory insertion, no sounds, no desktop
notification, no hotkey: `controller.press()` / `release()` stand for the key). The recorder is the real
recorder subprocess on a `file:` source, so it can be killed like `pw-record`'s parent would be. The
transcription server is a loopback mock. Nothing here touches the live session.

Every test ends the same way: the daemon is not wedged (a normal dictation still works afterwards, or
the state is IDLE) and the failure left a log line.
"""

import asyncio
import contextlib
import dataclasses
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from localwhisper import config, paths
from localwhisper.controller import IDLE, Timings, default_recorder_factory
from localwhisper.daemon import Daemon, Options
from localwhisper.wavutil import chunk_files
from tests.unit.mockhttp import MockServer, Reply, closed_port
from tests.unit.uiwire import FakeShell, Wire, log_text, until

LINUX = Path(__file__).resolve().parents[2]
AUDIO = LINUX / "tests" / "audio"
HELLO = AUDIO / "en_hello.wav"
LONG = AUDIO / "en_long_70s.wav"
FAST = Timings(warmup_attempt_secs=5.0, finalize_delay_secs=0.05, finalize_watchdog_secs=2.0,
               overlay_linger_secs=0.05, misdirected_extra_linger_secs=0.1, double_chime_gap_secs=0.02,
               mic_error_linger_secs=0.2)


@pytest.fixture(autouse=True)
def isolated_tools(monkeypatch, tmp_path):
    """No whisper-cli, wl-copy, ydotool or notify-send can be found by accident."""
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))


def says(text, language="english", **kwargs):
    return Reply(200, json_body={"text": text, "language": language}, **kwargs)


def point_at(server, *, health=None, local=None, model="API"):
    (paths.lw_home() / "model").write_text(model)
    (paths.lw_home() / "api.json").write_text(json.dumps({
        "providers": [{"kind": "whispercpp", "url": server.url(),
                       "health_url": health or server.url("/health")}],
        "local": {"server_url": local or server.url()}}))


@contextlib.asynccontextmanager
async def running(*, wav=HELLO, speed=100, timings=FAST, **kwargs):
    factory = default_recorder_factory(source=f"file:{wav}", speed=speed)
    daemon = Daemon(Options(test_hooks=True, hotkey=False), recorder_factory=kwargs.pop("recorder_factory", factory),
                    timings=timings, focus_active_secs=0.01, focus_idle_secs=0.01, **kwargs)
    await daemon.start()
    try:
        yield daemon
    finally:
        await daemon.stop()


async def dictate_and_wait(d, hold=0.0, timeout=20, min_chunks=3):
    """Press, wait for READY and (unless `hold`) for `min_chunks` chunks on disk, release."""
    ctl = d.controller
    ctl.press()
    await until(lambda: ctl.is_recording, timeout)
    job = ctl.pipeline.current
    if hold:
        await asyncio.sleep(hold)
    else:
        await until(lambda: len(chunk_files(job.dir)) >= min_chunks, timeout)
    ctl.release()


async def idle(d, timeout=20):
    await until(lambda: d.controller.phase == IDLE and not d.controller.inserting, timeout)


def assert_no_loop_errors():
    assert "unhandled error in the event loop" not in log_text(), log_text()


# ------------------------------------------------------------------ the recorder dies

def test_a_recorder_killed_mid_dictation_does_not_wedge_the_daemon(run):
    async def body():
        with MockServer(says("hello after a crash")) as server:
            point_at(server)
            async with running(wav=LONG, speed=1) as d:
                ctl = d.controller
                ctl.press()
                await until(lambda: ctl.is_recording)
                rec = ctl.recorder
                await asyncio.sleep(2.4)                     # two whole chunks are on disk
                os.kill(rec.pid, signal.SIGKILL)
                await until(lambda: "recording: ERROR - recorder failed" in log_text())
                assert ctl.is_recording                      # the key is still down: the state machine waits for it
                ctl.release()
                await idle(d)
                assert d.memory.last_text == "Hello after a crash"       # what had been recorded is transcribed
                assert ctl.recorder is None
                # the next dictation works
                d.memory.inserts.clear()
                ctl.recorder_factory = default_recorder_factory(source=f"file:{HELLO}", speed=100)
                await dictate_and_wait(d)
                await idle(d)
                assert d.memory.last_text == "Hello after a crash"
            assert_no_loop_errors()
    run(body(), timeout=90)


def test_a_recorder_killed_during_warm_up_is_retried(run):
    async def body():
        with MockServer(says("second attempt")) as server:
            point_at(server)
            timings = dataclasses.replace(FAST, warmup_attempt_secs=1.5)
            async with running(timings=timings) as d:
                ctl = d.controller
                ctl.press()
                await until(lambda: ctl.recorder is not None and ctl.recorder.pid is not None)
                os.kill(ctl.recorder.pid, signal.SIGKILL)
                await until(lambda: ctl.is_recording, 20)
                assert "warmup: no response, retrying..." in log_text() or "warmup: attempt 2/10" in log_text()
                job = ctl.pipeline.current
                await until(lambda: len(chunk_files(job.dir)) >= 3, 20)
                ctl.release()
                await idle(d)
                assert d.memory.last_text == "Second attempt"
            assert_no_loop_errors()
    run(body(), timeout=60)


def test_a_recorder_that_never_says_ready_fails_the_warm_up_cleanly_and_the_next_press_works(run):
    async def body():
        from localwhisper.recorder import RecorderProcess
        with MockServer(says("after the dead mic")) as server:
            point_at(server)
            made = []

            def dead(out_dir, *, device=None, on_ready=None, on_exit=None):
                rec = RecorderProcess(out_dir, command=["/bin/sleep", "60"], on_ready=on_ready, on_exit=on_exit)
                made.append(rec)
                return rec

            timings = dataclasses.replace(FAST, warmup_attempt_secs=0.05)
            async with running(recorder_factory=dead, timings=timings) as d:
                ctl = d.controller
                shown = []
                ctl.press()
                await until(lambda: not ctl.is_warming_up, 20)
                assert not ctl.is_recording and len(made) == 10
                assert "warmup: FAILED after 10 attempts - audio device unresponsive" in log_text()
                await asyncio.sleep(0.5)
                assert all(not r.running for r in made), "a dead-microphone recorder was left running"
                ctl.recorder_factory = default_recorder_factory(source=f"file:{HELLO}", speed=100)
                ctl.timings = FAST
                await dictate_and_wait(d)
                await idle(d)
                assert d.memory.last_text == "After the dead mic"
    run(body(), timeout=90)


# ------------------------------------------------------------------ the providers fail

@pytest.mark.xfail(strict=True, raises=AssertionError,
                   reason="AUDIT BUG-2: SPEC 10.5 `Transcription failed: <last error>` is not implemented (no notification when every provider fails)")
def test_a_dead_provider_port_and_a_dead_local_server_end_in_a_defined_state_with_a_notification(run):
    """SPEC 10.5 (Linux addition): when every provider failed for every segment and nothing was inserted,
    post `Transcription failed: <last error>` so a dead server does not look like silence."""
    async def body():
        dead, dead_local = closed_port(), closed_port()
        (paths.lw_home() / "model").write_text("API")
        (paths.lw_home() / "api.json").write_text(json.dumps({
            "providers": [{"kind": "whispercpp", "url": f"http://127.0.0.1:{dead}/inference",
                           "health_url": f"http://127.0.0.1:{dead}/health"}],
            "local": {"server_url": f"http://127.0.0.1:{dead_local}/inference"}}))
        async with running() as d:
            await dictate_and_wait(d)
            await idle(d, 40)
            assert d.memory.inserts == []
            log = log_text()
            assert "gen 1 selected local" in log and "segment left empty" in log
            assert any(n["text"].startswith("Transcription failed:") for n in d.notifications), d.notifications
        assert_no_loop_errors()
    run(body(), timeout=90)


def test_a_dead_first_provider_falls_to_the_local_server(run):
    async def body():
        dead = closed_port()
        with MockServer(says("from the local server")) as local:
            (paths.lw_home() / "model").write_text("API")
            (paths.lw_home() / "api.json").write_text(json.dumps({
                "providers": [{"kind": "whispercpp", "url": f"http://127.0.0.1:{dead}/inference"}],
                "local": {"server_url": local.url()}}))
            async with running() as d:
                await dictate_and_wait(d)
                await idle(d, 30)
                assert d.memory.last_text == "From the local server"
                assert "gen 1 selected local" in log_text()
    run(body(), timeout=60)


def test_a_500_then_a_200_is_retried_inside_the_provider_without_falling_down(run):
    async def body():
        with MockServer(says("retry worked")) as server, MockServer() as health:
            server.script = [Reply(500, body=b"oops")]
            point_at(server, health=health.url("/health"))
            async with running() as d:
                await dictate_and_wait(d)
                await idle(d, 30)
                assert d.memory.last_text == "Retry worked"
                posts = [r for r in server.requests if r.method == "POST"]
                assert len(posts) == 2
                log = log_text()
                assert "failed: server returned an error: HTTP 500" in log and "retrying in" in log
                assert "succeeded on attempt 2/3" in log
                assert " - using " not in log                # the chain did not move
    run(body(), timeout=60)


def test_a_429_with_retry_after_is_honoured_then_succeeds(run):
    async def body():
        with MockServer(says("after the pause")) as server, MockServer() as health:
            server.script = [Reply(429, headers={"Retry-After": "1"}, body=b"slow down")]
            point_at(server, health=health.url("/health"))
            async with running() as d:
                started = time.monotonic()
                await dictate_and_wait(d)
                await idle(d, 30)
                assert d.memory.last_text == "After the pause"
                posts = [r for r in server.requests if r.method == "POST"]
                assert len(posts) == 2
                assert time.monotonic() - started >= 1.0
    run(body(), timeout=60)


def test_a_hanging_server_leaves_the_daemon_usable_and_shutdown_prompt(run):
    async def body():
        with MockServer(says("second dictation")) as server, MockServer() as health:
            server.script = [Reply(200, json_body={"text": "never"}, stall=60)]
            point_at(server, health=health.url("/health"))
            started = time.monotonic()
            async with running() as d:
                ctl = d.controller
                await dictate_and_wait(d)
                await until(lambda: any(r.method == "POST" for r in server.requests), 20)
                await asyncio.sleep(0.3)
                assert ctl.phase != IDLE                     # transcribing: waiting for the hung server
                status = await FakeShell.connect(caps=("overlay",))
                answer = await status.ask(1, "state.get")
                assert answer["ok"] is True and answer["result"]["jobs"] == 1
                await status.close()
                # the user dictates again while the first request hangs: its own job, its own request
                await dictate_and_wait(d)
                await until(lambda: d.memory.last_text == "Second dictation", 30)
                # and an emergency stop ends the hung job at once
                d.controller.emergency_stop()
                assert ctl.phase == IDLE
            assert time.monotonic() - started < 30, "shutdown waited for the hung request"
            assert_no_loop_errors()
    run(body(), timeout=90)


def test_a_hanging_health_probe_costs_about_two_seconds_then_the_local_server_answers(run):
    async def body():
        with MockServer(says("lan")) as lan, MockServer(says("local answer")) as local, MockServer() as health:
            (paths.lw_home() / "model").write_text("API")
            health.script = [Reply(200, json_body={"status": "ok"}, stall=30)]
            (paths.lw_home() / "api.json").write_text(json.dumps({
                "providers": [{"kind": "whispercpp", "url": lan.url(), "health_url": health.url("/health")}],
                "local": {"server_url": local.url()}}))
            async with running() as d:
                started = time.monotonic()
                await dictate_and_wait(d)
                await idle(d, 30)
                took = time.monotonic() - started
                assert d.memory.last_text == "Local answer"
                assert 1.5 < took < 6, took
                assert [r for r in lan.requests if r.method == "POST"] == []
                assert "gen 1 selected local" in log_text()
    run(body(), timeout=60)


# ------------------------------------------------------------------ two rapid cycles

def test_two_rapid_press_release_cycles_lose_nothing_and_keep_the_order(run):
    async def body():
        with MockServer(says("one")) as server, MockServer() as health:
            server.script = [says("first dictation"), says("second dictation")]
            point_at(server, health=health.url("/health"))
            async with running() as d:
                ctl = d.controller
                await dictate_and_wait(d)                  # press, READY, release
                await dictate_and_wait(d)                  # re-press at once, inside the 0.05 s window or just after
                await idle(d, 30)
                text = " ".join(t for t, _m, _a in d.memory.inserts)
                assert text.lower() == "first dictation second dictation", d.memory.inserts
                assert len([r for r in server.requests if r.method == "POST"]) == 2
                assert ctl.pipeline.pending == [] and ctl.pipeline.live == {}
            assert_no_loop_errors()
    run(body(), timeout=60)


def test_a_press_released_before_the_device_is_ready_inserts_nothing_and_the_next_one_works(run):
    async def body():
        with MockServer(says("after the tap")) as server:
            point_at(server)
            async with running(speed=100) as d:
                ctl = d.controller
                ctl.press()
                ctl.release()                              # well under 0.3 s, before READY
                assert not ctl.is_recording and not ctl.is_warming_up
                await asyncio.sleep(0.6)                   # the superseded recorder is gone, nothing records
                assert not ctl.is_recording and d.memory.inserts == []
                assert "warmup: cancelled (key released before device ready)" in log_text()
                await dictate_and_wait(d)
                await idle(d)
                assert d.memory.last_text == "After the tap"
    run(body(), timeout=60)


# ------------------------------------------------------------------ socket clients

def test_a_client_that_disconnects_mid_request_or_mid_line_never_hurts_the_daemon(run):
    async def body():
        async with running() as d:
            path = paths.socket_path()
            # a half line, then gone
            r, w = await asyncio.open_unix_connection(str(path))
            w.write(b'{"t":"hello","client":"x","proto":1,"ca')
            await w.drain()
            w.close()
            # a request whose answer nobody reads, then gone
            wire = await Wire.connect()
            await wire.hello(caps=("overlay", "menu"))
            for n in range(50):
                wire.send(t="req", id=n + 1, method="state.get", params={})
            wire.writer.close()
            # a flood of garbage
            r2, w2 = await asyncio.open_unix_connection(str(path))
            w2.write(b"\x00\xff\xfe not json\n[1,2,3]\n" + b"x" * 100 + b"\n")
            await w2.drain()
            w2.close()
            await asyncio.sleep(0.3)
            good = await Wire.connect()
            await good.hello()
            answer = await good.ask(7, "ping")
            assert answer["ok"] is True and answer["result"] == "pong"
            await good.close()
            assert_no_loop_errors()
    run(body(), timeout=30)


@pytest.mark.xfail(strict=True, raises=AssertionError,
                   reason="AUDIT BUG-3 (daemon.py:607-657): a `feed` client that disconnects mid-dictation leaves the controller RECORDING")
def test_a_feed_client_that_disconnects_mid_dictation_leaves_no_recording_behind(run):
    """`feed` is a test hook, but a client that drops during it must not leave the controller RECORDING
    forever (the dictation was started on its behalf)."""
    async def body():
        async with running(wav=LONG, speed=1) as d:
            wire = await Wire.connect()
            await wire.hello(kind="test")
            wire.send(t="req", id=1, method="feed", params={"wav": str(LONG), "speed": 1, "lang": "en"})
            await until(lambda: d.controller.is_recording, 20)
            wire.writer.close()                             # the client goes away mid-dictation
            await asyncio.sleep(1.0)
            ctl = d.controller
            assert not ctl.is_recording and not ctl.is_warming_up, (ctl.state(), log_text())
    run(body(), timeout=90)


def test_a_shell_client_that_disconnects_during_the_paste_falls_back_and_does_not_wedge(run):
    async def body():
        calls = []

        async def runner(argv, *, input=None, timeout=2.0, capture=True, env=None):
            calls.append(list(argv))
            from localwhisper.runner import RunResult
            return RunResult(0)

        with MockServer(says("pasted text")) as server:
            point_at(server)
            async with running(runner=runner) as d:
                shell = await FakeShell.connect(focus=None)
                shell.hang.add("clipboard.set")
                inject = await shell.ask(2, "inject", inserter="real")
                assert inject["ok"] is True
                await dictate_and_wait(d)
                await until(lambda: shell.calls("clipboard.set"), 20)
                await shell.close()                         # the extension goes away with the request outstanding
                await idle(d, 30)
                text = log_text()
                assert "insert:" in text
                assert d.controller.phase == IDLE
                assert_no_loop_errors()
    run(body(), timeout=90)


# ------------------------------------------------------------------ the single-instance lock

def child_env():
    return dict(os.environ, PYTHONPATH=str(LINUX))


async def start_proc(*extra):
    return await asyncio.create_subprocess_exec(
        sys.executable, "-m", "localwhisper", "--test-hooks", "--no-hotkey", *extra, cwd=LINUX, env=child_env(),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)


async def wait_socket(proc, timeout=15):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if paths.socket_path().exists():
            return
        if proc.returncode is not None:
            break
        await asyncio.sleep(0.05)
    raise AssertionError("the daemon did not come up: " + log_text())


def test_a_lock_held_by_another_live_process_makes_the_daemon_exit_75(run):
    async def body():
        paths.ensure_dirs()
        lock = paths.socket_dir() / "daemon.lock"
        holder = subprocess.Popen([sys.executable, "-c",
                                   "import fcntl,os,time\nfd=os.open(%r,os.O_RDWR|os.O_CREAT)\n"
                                   "fcntl.flock(fd,fcntl.LOCK_EX)\nprint('locked',flush=True)\ntime.sleep(60)" % str(lock)],
                                  stdout=subprocess.PIPE, text=True)
        try:
            assert holder.stdout.readline().strip() == "locked"
            proc = await start_proc()
            out, err = await asyncio.wait_for(proc.communicate(), 20)
            assert proc.returncode == 75, (proc.returncode, err)
            assert b"already running" in err
            assert "daemon: another daemon is already running - exiting" in log_text()
        finally:
            holder.kill()
            holder.wait()
        # the holder is gone: the stale file (with its pid inside) no longer blocks anything
        proc = await start_proc()
        try:
            await wait_socket(proc)
            assert int(lock.read_text().strip()) == proc.pid
        finally:
            proc.send_signal(signal.SIGTERM)
            await asyncio.wait_for(proc.communicate(), 20)
        assert proc.returncode == 0 and not paths.socket_path().exists()
    run(body(), timeout=90)


def test_a_stopped_daemon_still_holds_the_lock_and_a_stale_socket_file_is_replaced(run):
    async def body():
        first = await start_proc()
        try:
            await wait_socket(first)
            first.send_signal(signal.SIGSTOP)
            second = await start_proc()
            out, err = await asyncio.wait_for(second.communicate(), 20)
            assert second.returncode == 75, (second.returncode, err)
        finally:
            first.send_signal(signal.SIGCONT)
            first.send_signal(signal.SIGKILL)               # a crashed daemon leaves its socket file behind
            await first.communicate()
        assert paths.socket_path().exists()
        third = await start_proc()
        try:
            await wait_socket(third)
            await asyncio.sleep(0.3)
            wire = await Wire.connect()
            await wire.hello()
            assert (await wire.ask(1, "ping"))["result"] == "pong"
            await wire.close()
            assert "ui: removed a stale socket" in log_text()
        finally:
            third.send_signal(signal.SIGTERM)
            await asyncio.wait_for(third.communicate(), 20)
        assert third.returncode == 0
    run(body(), timeout=90)
