"""Recorder against a virtual PipeWire microphone (marker `pipewire`, run with `-m pipewire`).

`en_hello.wav` is played into a virtual source (ARCHITECTURE 8.3, tests/e2e/pipewire_fixture.py)
and recorded the way the app records. Nothing reaches the speakers, no default or volume
changes, and the fixture reports every leftover node, process and changed default as a
test error.
"""

import array
import asyncio
import math
import os
import select
import signal
import subprocess
import sys
import time
import wave
from pathlib import Path

import pytest

from localwhisper.recorder import RecorderProcess
from localwhisper.wavutil import concat_wavs, read_wav
from tests.e2e.pipewire_fixture import PipewireError, PipewireLab, group_members

pytestmark = pytest.mark.pipewire

LINUX = Path(__file__).resolve().parents[2]
EN_HELLO = LINUX / "tests" / "audio" / "en_hello.wav"
FRAME = 160   # 10 ms at 16 kHz


@pytest.fixture
def lab():
    lab = PipewireLab()
    try:
        try:
            lab.start()
        except PipewireError as exc:
            pytest.fail("PipeWire virtual microphone unavailable: %s" % exc, pytrace=False)
        yield lab
    finally:
        problems = lab.close()
    if problems:
        pytest.fail("PipeWire teardown: " + " | ".join(problems), pytrace=False)


def recorder_env():
    return dict(os.environ, PYTHONPATH=str(LINUX))


def start_recorder(lab, out, *args):
    argv = [sys.executable, "-m", "localwhisper.recorder", str(out), *args]
    return lab.spawn(argv, cwd=LINUX, env=recorder_env(), stdout=subprocess.PIPE,
                     stderr=subprocess.PIPE, bufsize=0)


def read_until(proc, prefix, timeout=5):
    """Read stdout until a line starts with `prefix`; return every byte read so far."""
    buffer = b""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if select.select([proc.stdout], [], [], 0.05)[0]:
            data = os.read(proc.stdout.fileno(), 4096)
            if not data:
                break
            buffer += data
            if any(line.startswith(prefix) for line in buffer.decode().splitlines()):
                return buffer
    raise AssertionError("no %r line within %ss, got %r" % (prefix, timeout, buffer))


def envelope(samples):
    """RMS per 10 ms frame."""
    return [math.sqrt(math.sumprod(frame, frame) / FRAME)
            for frame in (samples[i:i + FRAME] for i in range(0, len(samples) - FRAME + 1, FRAME))]


def sound_extent(env, threshold=300):
    loud = [i for i, value in enumerate(env) if value > threshold]
    return loud[0], loud[-1]


def correlation(a, b):
    n = min(len(a), len(b))
    a, b = a[:n], b[:n]
    mean_a, mean_b = sum(a) / n, sum(b) / n
    cov = sum((x - mean_a) * (y - mean_b) for x, y in zip(a, b))
    var = math.sqrt(sum((x - mean_a) ** 2 for x in a) * sum((y - mean_b) ** 2 for y in b))
    return cov / var if var else 0.0


def samples_of(path):
    data = array.array("h")
    data.frombytes(read_wav(path).pcm)
    return data


@pytest.mark.parametrize("source", ["pw", "ffmpeg"])
def test_playback_into_the_virtual_microphone_is_recorded_intact(lab, tmp_path, source):
    out = tmp_path / "rec"
    launched = time.monotonic()
    proc = start_recorder(lab, out, "--source", source, "--device", lab.mic_name)
    seen = read_until(proc, "READY")
    ready_after = time.monotonic() - launched
    assert ready_after < 1.5, "READY took %.2f s" % ready_after

    played = lab.play(EN_HELLO)
    assert played.peers == {lab.node_id}, "the player was linked to %s" % played.peers
    assert played.polls > 10
    time.sleep(0.6)   # trailing silence

    proc.send_signal(signal.SIGINT)
    out_rest, err = proc.communicate(timeout=15)
    wall = time.monotonic() - launched
    lines = (seen + out_rest).decode().splitlines()
    assert proc.returncode == 0, err.decode()
    assert lines[-1].startswith("CAPTURED ")
    captured = float(lines[-1].split()[1])

    chunks = sorted(out.glob("chunk_*.wav"))
    sizes = [read_wav(p).frames for p in chunks]
    assert [p.name for p in chunks] == ["chunk_%03d.wav" % i for i in range(len(chunks))]
    assert all(n == 16000 for n in sizes[:-1]), "every middle chunk is exactly 1 s: %s" % sizes
    assert 0 < sizes[-1] <= 16000
    assert not list(out.glob("*.part"))
    assert abs(sum(sizes) - captured * 16000) <= 8

    joined = tmp_path / "joined.wav"
    assert concat_wavs(chunks, joined) == sum(sizes)
    with wave.open(str(joined)) as w:
        assert (w.getframerate(), w.getnchannels(), w.getsampwidth()) == (16000, 1, 2)
        assert w.getnframes() == sum(sizes)

    recorded, original = samples_of(joined), samples_of(EN_HELLO)
    assert len(recorded) >= len(original), "audio was lost: %d < %d samples" % (len(recorded), len(original))
    assert captured <= wall + 0.01, "more audio (%.2f s) than wall clock (%.2f s)" % (captured, wall)
    assert captured >= 0.85 * wall - 0.3, "capture ran at %.0f%% of wall clock" % (captured / wall * 100)

    env_rec, env_src = envelope(recorded), envelope(original)
    (rec_start, rec_end), (src_start, src_end) = sound_extent(env_rec), sound_extent(env_src)
    rec_len, src_len = rec_end - rec_start, src_end - src_start
    assert abs(rec_len - src_len) <= max(3, round(0.01 * len(original) / FRAME)), \
        "the sound lasts %d frames, the source %d" % (rec_len, src_len)
    lag = rec_start - src_start
    assert 0 <= lag * FRAME / 16000 <= 3.0, "start-up latency %.2f s" % (lag * FRAME / 16000)
    # the 10 ms envelope of the recording matches the source at the start-up lag (+-4 frames)
    match = max(correlation(env_src[src_start:src_end + 1], env_rec[src_start + shift:src_end + 1 + shift])
                for shift in range(lag - 4, lag + 5))
    assert match > 0.95, "envelope correlation %.3f" % match
    peak_ratio = max(abs(x) for x in recorded) / max(abs(x) for x in original)
    assert 0.8 < peak_ratio < 1.2

    assert not group_members(proc.pid), "the recorder left processes behind"


def test_the_wrapper_starts_and_terminates_the_real_capture_process(lab, tmp_path, run):
    async def scenario():
        rec = RecorderProcess(tmp_path / "rec", source="pw", device=lab.mic_name)
        await rec.start()
        lab.track_group(rec.pid)
        started = time.monotonic()
        while not rec.ready and time.monotonic() - started < 5:
            await asyncio.sleep(0.02)
        assert rec.ready, "no READY from the real recorder"
        assert len(group_members(rec.pid)) == 2, "recorder and pw-record share the process group"
        await asyncio.sleep(1.3)
        rec.terminate()
        await rec.wait()
        return rec

    rec = run(scenario())
    assert rec.returncode == 0 and rec.captured and rec.captured > 1.0
    assert not group_members(rec.pid), "no pw-record may keep the microphone"
    chunks = sorted((tmp_path / "rec").glob("chunk_*.wav"))
    assert chunks and all(read_wav(p).frames == 16000 for p in chunks[:-1])


def test_a_pinned_microphone_that_is_gone_never_falls_back_to_the_default(lab, tmp_path):
    out = tmp_path / "rec"
    proc = start_recorder(lab, out, "--source", "pw", "--device", "lw_missing_" + lab.mic_name)
    stdout, stderr = proc.communicate(timeout=15)
    assert proc.returncode == 1
    assert stdout.decode().split() == ["CAPTURED", "0.000"], "no READY: nothing was recorded"
    assert b"pw-record exited early" in stderr and b"target not found" in stderr
    assert not list(out.glob("chunk_*"))
