"""Independent audit: settings snapshots (SPEC 5.3), prompt handling (SPEC 6.2) and process lifetime (SPEC 13.2).

Daemon in-process (`--test-hooks`, in-memory insertion, loopback mock server) for the snapshot rules; the
real daemon as a child process for the shutdown and crash rules (it is started with `--test-hooks
--no-hotkey`, so it reads no input device and touches no desktop).
"""

import asyncio
import json
import os
import signal
import sys
import time
from pathlib import Path

import pytest

from localwhisper import paths
from localwhisper.controller import IDLE, Timings, default_recorder_factory
from localwhisper.daemon import Daemon, Options
from localwhisper.wavutil import chunk_files
from tests.unit.mockhttp import MockServer, Reply
from tests.unit.uiwire import Wire, log_text, until

LINUX = Path(__file__).resolve().parents[2]
AUDIO = LINUX / "tests" / "audio"
HELLO = AUDIO / "en_hello.wav"
LONG = AUDIO / "en_long_70s.wav"
FAST = Timings(warmup_attempt_secs=5.0, finalize_delay_secs=0.05, finalize_watchdog_secs=2.0,
               overlay_linger_secs=0.05, misdirected_extra_linger_secs=0.1, double_chime_gap_secs=0.02)


@pytest.fixture(autouse=True)
def isolated_tools(monkeypatch, tmp_path):
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))


def says(text, language="english"):
    return Reply(200, json_body={"text": text, "language": language})


def point_at(server, health):
    (paths.lw_home() / "model").write_text("API")
    (paths.lw_home() / "api.json").write_text(json.dumps({
        "providers": [{"kind": "whispercpp", "url": server.url(), "health_url": health.url("/health")}],
        "local": {"server_url": server.url()}}))


async def rec_until_chunks(d, n=3):
    ctl = d.controller
    ctl.press()
    await until(lambda: ctl.is_recording, 15)
    job = ctl.pipeline.current
    await until(lambda: len(chunk_files(job.dir)) >= n, 15)
    return job


def test_language_and_prompt_are_snapshotted_at_key_down_and_output_mode_is_read_at_the_end(run):
    async def body():
        with MockServer(says("snapshot")) as server, MockServer() as health:
            point_at(server, health)
            (paths.lw_home() / "lang").write_text("en")
            (paths.lw_home() / "prompt").write_text("anchor sample \n\n")
            d = Daemon(Options(test_hooks=True, hotkey=False), timings=FAST,
                       recorder_factory=default_recorder_factory(source=f"file:{HELLO}", speed=100),
                       focus_active_secs=0.01, focus_idle_secs=0.01)
            await d.start()
            try:
                ctl = d.controller
                ctl.press()
                await until(lambda: ctl.is_recording, 15)
                (paths.lw_home() / "lang").write_text("ru")                   # changed while recording
                (paths.lw_home() / "prompt").write_text("changed prompt")
                (paths.lw_home() / "output").write_text("copy")
                job = ctl.pipeline.current
                await until(lambda: len(chunk_files(job.dir)) >= 3, 15)
                ctl.release()
                await until(lambda: ctl.phase == IDLE and not ctl.inserting and d.memory.inserts, 20)
                fields = server.requests[0].fields()
                assert fields["language"] == "en" and fields["prompt"] == "anchor sample"
                assert fields["temperature"] == "0" and fields["response_format"] == "verbose_json"
                assert d.memory.inserts[0][1] == "copy"                      # SPEC 8.1: getOutputMode() at insertion
                # the next dictation uses the new values
                d.memory.inserts.clear()
                server.requests.clear()
                (paths.lw_home() / "output").write_text("paste")
                await rec_until_chunks(d)
                ctl.release()
                await until(lambda: d.memory.inserts, 20)
                fields = server.requests[0].fields()
                assert fields["language"] == "ru" and fields["prompt"] == "changed prompt"
            finally:
                await d.stop()
    run(body(), timeout=60)


def test_a_prompt_that_looks_like_a_file_reference_is_sent_as_literal_text(run):
    async def body():
        with MockServer(says("literal")) as server, MockServer() as health:
            point_at(server, health)
            (paths.lw_home() / "prompt").write_text("@/etc/hostname <script>")
            (paths.lw_home() / "lang").write_text("auto")
            d = Daemon(Options(test_hooks=True, hotkey=False), timings=FAST,
                       recorder_factory=default_recorder_factory(source=f"file:{HELLO}", speed=100),
                       focus_active_secs=0.01, focus_idle_secs=0.01)
            await d.start()
            try:
                await rec_until_chunks(d)
                d.controller.release()
                await until(lambda: d.memory.inserts, 20)
                fields = server.requests[0].fields()
                assert fields["prompt"] == "@/etc/hostname <script>" and fields["language"] == "auto"
                assert server.requests[0].file("file") is not None
            finally:
                await d.stop()
    run(body(), timeout=60)


def test_api_mode_language_names_are_normalised_for_the_overlay_and_unknown_names_pass_through(run):
    async def body():
        for server_lang, shown in (("russian", "[RU]"), ("Ukrainian", "[UK]"), ("klingon", "[KLINGON]")):
            with MockServer(says("privet", server_lang)) as server, MockServer() as health:
                point_at(server, health)
                (paths.lw_home() / "lang").write_text("auto")
                d = Daemon(Options(test_hooks=True, hotkey=False), timings=FAST,
                           recorder_factory=default_recorder_factory(source=f"file:{HELLO}", speed=100),
                           focus_active_secs=0.01, focus_idle_secs=0.01)
                await d.start()
                try:
                    await rec_until_chunks(d)
                    d.controller.release()
                    await until(lambda: d.memory.inserts and d.controller.last_insertion, 20)
                    assert d.controller.last_insertion["display"].endswith(shown), d.controller.last_insertion
                finally:
                    await d.stop()
    run(body(), timeout=60)


# ------------------------------------------------------------------ process lifetime

def child_env():
    return dict(os.environ, PYTHONPATH=str(LINUX))


def recorder_pids(home):
    """Pids whose command line is a recorder working inside `home` (the archive path is in its argv)."""
    found = []
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            with open("/proc/%s/cmdline" % entry, "rb") as f:
                cmd = f.read().decode("utf-8", "replace")
            with open("/proc/%s/stat" % entry) as f:
                state = f.read().rsplit(")", 1)[1].split()[0]
        except OSError:
            continue
        if "localwhisper.recorder" in cmd and str(home) in cmd and state != "Z":
            found.append(int(entry))
    return found


async def start_daemon_with_a_long_dictation():
    (paths.lw_home() / "model").write_text("API")
    proc = await asyncio.create_subprocess_exec(sys.executable, "-m", "localwhisper", "--test-hooks", "--no-hotkey",
                                                cwd=LINUX, env=child_env(), stdout=asyncio.subprocess.PIPE,
                                                stderr=asyncio.subprocess.PIPE)
    end = time.monotonic() + 15
    while not paths.socket_path().exists():
        assert time.monotonic() < end and proc.returncode is None, "no daemon: " + log_text()
        await asyncio.sleep(0.05)
    wire = await Wire.connect()
    await wire.hello()
    wire.send(t="req", id=1, method="feed", params={"wav": str(LONG), "speed": 1, "lang": "en"})
    await until(lambda: recorder_pids(paths.lw_home()), 15)
    await asyncio.sleep(1.5)
    return proc, wire


def test_sigterm_mid_dictation_stops_the_daemon_promptly_and_leaves_no_recorder(run):
    async def body():
        proc, wire = await start_daemon_with_a_long_dictation()
        started = time.monotonic()
        proc.send_signal(signal.SIGTERM)
        await asyncio.wait_for(proc.communicate(), 20)
        assert proc.returncode == 0 and time.monotonic() - started < 8
        await asyncio.sleep(0.5)
        assert recorder_pids(paths.lw_home()) == []
        assert not paths.socket_path().exists()
        assert "daemon: stopped" in log_text()
    run(body(), timeout=90)


def test_a_daemon_killed_with_sigkill_does_not_leave_a_recorder_holding_the_microphone(run):
    """SPEC 4.3 / recorder.Console: a recorder whose reader went away stops by itself."""
    async def body():
        proc, wire = await start_daemon_with_a_long_dictation()
        pids = recorder_pids(paths.lw_home())
        assert pids
        proc.send_signal(signal.SIGKILL)
        await proc.communicate()
        end = time.monotonic() + 10
        while recorder_pids(paths.lw_home()) and time.monotonic() < end:
            await asyncio.sleep(0.2)
        left = recorder_pids(paths.lw_home())
        for pid in left:
            os.kill(pid, signal.SIGKILL)                 # never leave it behind, whatever the verdict
        assert left == [], "recorder survived its daemon for 10 s: %s" % left
    run(body(), timeout=90)
