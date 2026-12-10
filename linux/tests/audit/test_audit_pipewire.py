"""Independent audit, step 3: the real recording path through the daemon (marker `pipewire`, opt-in:
`python3 -m pytest tests/audit/test_audit_pipewire.py -m pipewire`; also needs the whisper server on
127.0.0.1:8003).

A virtual PipeWire microphone (tests/e2e/pipewire_fixture.py, ARCHITECTURE 8.3) is fed with the test WAVs
through a manually linked, unlinked-to-anything-else `pw-play` stream: nothing is audible, no default or
volume changes (the fixture compares them before and after and reports every leftover node or process).
The daemon is the real `Daemon` in `--test-hooks` mode (in-memory insertion, no sounds, no desktop
notification, no hotkey); the recorder is the real recorder subprocess with the real `pw-record` source,
pinned to the virtual mic through the `mic` setting; the provider is the bare server on port 8003 (never 8002).
"""

import asyncio
import json
import os
import re
from pathlib import Path

import pytest

from localwhisper import paths
from localwhisper.controller import IDLE, Timings
from localwhisper.daemon import Daemon, Options
from localwhisper.controller import default_recorder_factory
from tests.e2e.pipewire_fixture import PipewireError, PipewireLab, audio_state
from tests.unit.uiwire import log_text, until

pytestmark = [pytest.mark.pipewire, pytest.mark.server]

LINUX = Path(__file__).resolve().parents[2]
AUDIO = LINUX / "tests" / "audio"
URL = "http://127.0.0.1:8003/inference"
FAST = Timings(finalize_delay_secs=0.3, overlay_linger_secs=0.05, misdirected_extra_linger_secs=0.1)


@pytest.fixture
def lab():
    lab = PipewireLab()
    try:
        lab.start()
    except PipewireError as exc:
        pytest.fail("PipeWire virtual microphone unavailable: %s" % exc, pytrace=False)
    try:
        yield lab
    finally:
        problems = lab.close()
    if problems:
        pytest.fail("PipeWire teardown: " + " | ".join(problems), pytrace=False)


@pytest.fixture(autouse=True)
def settings_for_the_bare_server():
    (paths.lw_home() / "model").write_text("API")
    (paths.lw_home() / "api.json").write_text(json.dumps({
        "providers": [{"kind": "whispercpp", "url": URL, "health_url": "http://127.0.0.1:8003/health"}],
        "local": {"server_url": URL}}))


def words(text):
    return re.findall(r"[\w']+", text.casefold().replace("ё", "е"))


def wer(reference, hypothesis):
    ref, hyp = words(reference), words(hypothesis)
    row = list(range(len(hyp) + 1))
    for i, r in enumerate(ref, 1):
        new = [i]
        for j, h in enumerate(hyp, 1):
            new.append(min(row[j] + 1, new[j - 1] + 1, row[j - 1] + (r != h)))
        row = new
    return row[-1] / max(1, len(ref))


def sidecar(name):
    return (AUDIO / (name + ".txt")).read_text(encoding="utf-8").strip()


def mic_processes(name):
    """Processes whose command line names the virtual microphone: the recorder and its pw-record."""
    found = []
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            with open("/proc/%s/cmdline" % entry, "rb") as f:
                if name.encode() in f.read():
                    found.append(int(entry))
        except OSError:
            pass
    return found


async def started_daemon(lab):
    (paths.lw_home() / "mic").write_text(lab.mic_name)
    daemon = Daemon(Options(test_hooks=True, hotkey=False), timings=FAST,
                    recorder_factory=default_recorder_factory(source="pw"), focus_active_secs=0.05, focus_idle_secs=0.5)
    await daemon.start()
    return daemon


async def dictate_wav(daemon, lab, wav, tail=0.8):
    """press, READY, play `wav` into the virtual microphone, `tail` seconds of silence, release."""
    ctl = daemon.controller
    ctl.press()
    await until(lambda: ctl.is_recording, 15)
    assert ctl.recorder is not None and lab.mic_name in " ".join(ctl.recorder._command), ctl.recorder._command
    played = await asyncio.to_thread(lab.play, wav, 150)
    assert played.peers == {lab.node_id}, "the player was linked to %s" % played.peers
    await asyncio.sleep(tail)
    ctl.release()


@pytest.mark.parametrize("name,lang", [("en_hello", "en"), ("ru_hello", "ru")])
def test_a_spoken_file_through_the_virtual_microphone_is_transcribed_by_the_real_server(run, lab, name, lang):
    async def body():
        before = audio_state()
        (paths.lw_home() / "lang").write_text(lang)
        d = await started_daemon(lab)
        try:
            await dictate_wav(d, lab, AUDIO / (name + ".wav"))
            await until(lambda: d.controller.phase == IDLE and not d.controller.inserting and d.memory.inserts, 60)
            text = d.memory.last_text
            expected = sidecar(name)
            assert wer(expected, text) <= 0.25, (expected, text)
            assert len(d.memory.inserts) == 1
            log = log_text()
            assert "warmup: device ready on attempt 1" in log
            ratio = re.search(r"recording: captured ([\d.]+)s of ([\d.]+)s wall \((\d+)%\)", log)
            assert ratio and 80 <= int(ratio.group(3)) <= 101, log
            print("AUDIT %s: wer=%.3f text=%r %s" % (name, wer(expected, text), text, ratio.group(0)))
        finally:
            await d.stop()
        assert mic_processes(lab.mic_name) == [], "recorder or pw-record survived the daemon"
        assert audio_state() == before
    run(body(), timeout=120)


def test_a_seventy_second_dictation_streams_while_recording_and_loses_no_words(run, lab):
    async def body():
        (paths.lw_home() / "lang").write_text("en")
        d = await started_daemon(lab)
        try:
            await dictate_wav(d, lab, AUDIO / "en_long_70s.wav", tail=1.0)
            await until(lambda: d.controller.phase == IDLE and not d.controller.inserting and d.memory.inserts, 120)
            text = d.memory.last_text
            expected = sidecar("en_long_70s")
            log = log_text()
            assert "stream: gen 1 dispatching seg 1 live during recording" in log, log
            assert "final: dispatching tail seg" in log
            assert wer(expected, text) <= 0.08, (wer(expected, text), expected, text)
            assert len(d.memory.inserts) == 1
            ratio = re.search(r"recording: captured ([\d.]+)s of ([\d.]+)s wall \((\d+)%\)", log)
            assert ratio and 90 <= int(ratio.group(3)) <= 101, ratio
            print("AUDIT long: wer=%.3f %s streamed=%s" % (wer(expected, text), ratio.group(0),
                                                           re.findall(r"stream: gen 1 dispatching seg \d+ [^\n]*", log)))
        finally:
            await d.stop()
        assert mic_processes(lab.mic_name) == []
    run(body(), timeout=240)


def test_a_tap_shorter_than_the_warm_up_or_than_two_chunks_inserts_nothing_and_leaves_nothing_behind(run, lab):
    async def body():
        d = await started_daemon(lab)
        try:
            ctl = d.controller
            # released before the device was ready (pw-record needs about 0.1 to 0.2 s)
            ctl.press()
            await asyncio.sleep(0.05)
            ctl.release()
            await until(lambda: ctl.phase == IDLE, 10)
            await asyncio.sleep(0.8)
            assert mic_processes(lab.mic_name) == [], "a cancelled warm-up left a recorder behind"
            # released 0.2 s after READY: less than two chunks on disk
            ctl.press()
            await until(lambda: ctl.is_recording, 15)
            await asyncio.sleep(0.2)
            ctl.release()
            await until(lambda: ctl.phase == IDLE, 15)
            await asyncio.sleep(1.0)
            assert d.memory.inserts == []
            log = log_text()
            assert "final: not enough chunks, skipping" in log
            assert mic_processes(lab.mic_name) == []
            # and the daemon still works afterwards
            await dictate_wav(d, lab, AUDIO / "en_hello.wav")
            await until(lambda: d.memory.inserts, 60)
            assert wer(sidecar("en_hello"), d.memory.last_text) <= 0.25
        finally:
            await d.stop()
        assert mic_processes(lab.mic_name) == []
    run(body(), timeout=120)


def test_the_sigint_flush_of_the_real_pw_source_is_exact_and_the_archive_keeps_every_chunk(run, lab):
    """SPEC 4.3: whole 16000-sample chunks, a flushed partial last chunk after SIGINT, CAPTURED equal to the
    samples on disk, no `.part` file left, exit 0 (so the health line is the `captured` one)."""
    async def body():
        from localwhisper.wavutil import chunk_files, read_wav
        d = await started_daemon(lab)
        try:
            ctl = d.controller
            ctl.press()
            await until(lambda: ctl.is_recording, 15)
            job_dir = ctl.pipeline.current.dir
            await asyncio.sleep(2.6)
            ctl.release()
            await until(lambda: ctl.phase == IDLE and not ctl.inserting, 30)
            files = chunk_files(job_dir)
            sizes = [read_wav(f).frames for f in files]
            assert len(files) in (3, 4), sizes
            assert all(n == 16000 for n in sizes[:-1]) and 0 < sizes[-1] <= 16000, sizes
            assert not list(job_dir.glob("*.part"))
            log = log_text()
            captured = re.search(r"recording: captured ([\d.]+)s of ([\d.]+)s wall", log)
            assert captured and "recorder exited 0" in log, log
            assert abs(sum(sizes) - float(captured.group(1)) * 16000) <= 80, (sum(sizes), captured.group(0))   # the log rounds to 0.01 s
            print("AUDIT flush: chunks=%s %s" % (sizes, captured.group(0)))
        finally:
            await d.stop()
        assert mic_processes(lab.mic_name) == []
    run(body(), timeout=90)
