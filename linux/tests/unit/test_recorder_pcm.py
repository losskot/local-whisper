"""The recorder's raw mode (`python -m localwhisper.recorder -`): the stream the voice trigger's
listener reads (SPEC 12, 4.3). It is the Mac's `lw-record -`: the s16le stream itself on stdout,
no chunk files, none of the `READY`, `chunk` or `CAPTURED` lines. A file source stands in for the
microphone; the existing chunk mode is covered by test_recorder_file.py.
"""

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from localwhisper.wavutil import read_wav
from tests.unit.test_recorder_file import (EN_HELLO, FAKE_CAPTURE, LINUX, child_env, fake_bin, pattern_wav,  # noqa: F401
                                           pid_alive)


def raw_recorder(*args, env=None, **popen):
    return subprocess.Popen([sys.executable, "-m", "localwhisper.recorder", "-", *args], cwd=LINUX,
                            env=env or child_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, **popen)


def test_a_file_comes_out_byte_for_byte_and_nothing_else_is_written(tmp_path):
    proc = raw_recorder("--source", "file:" + str(EN_HELLO), "--speed", "200")
    out, err = proc.communicate(timeout=20)
    assert proc.returncode == 0 and err == b""
    assert out == read_wav(EN_HELLO).pcm                 # no READY, no chunk lines, no CAPTURED
    assert not (LINUX / "-").exists()                    # `-` is not a directory name here


def test_no_chunk_files_are_written_anywhere(tmp_path):
    work = tmp_path / "cwd"
    work.mkdir()
    proc = subprocess.Popen([sys.executable, "-m", "localwhisper.recorder", "-", "--source", "file:" + str(EN_HELLO),
                             "--speed", "200"], cwd=work, env=child_env(), stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE)
    proc.communicate(timeout=20)
    assert list(work.iterdir()) == []


def test_the_stream_is_paced_like_live_audio(tmp_path):
    wav = tmp_path / "pattern.wav"
    pattern_wav(wav, 1.0)
    begun = time.monotonic()
    proc = raw_recorder("--source", "file:" + str(wav), "--speed", "4")
    out, _err = proc.communicate(timeout=20)
    elapsed = time.monotonic() - begun
    assert len(out) == 32000
    assert elapsed >= 0.2                                # one second of audio at 4x takes 0.25 s


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM])
def test_a_signal_ends_the_stream_with_exit_0(tmp_path, sig):
    wav = tmp_path / "long.wav"
    pattern_wav(wav, 30)
    proc = raw_recorder("--source", "file:" + str(wav), "--speed", "1")
    first = proc.stdout.read(3200)
    assert len(first) == 3200
    proc.send_signal(sig)
    rest = proc.stdout.read()
    assert proc.wait(timeout=10) == 0
    assert (len(first) + len(rest)) % 2 == 0
    assert len(first) + len(rest) < 5 * 32000


def test_a_reader_that_goes_away_stops_the_capture_quietly(tmp_path):
    wav = tmp_path / "long.wav"
    pattern_wav(wav, 30)
    proc = raw_recorder("--source", "file:" + str(wav), "--speed", "1")
    assert len(proc.stdout.read(1000)) == 1000
    proc.stdout.close()                                  # the listener died
    assert proc.wait(timeout=10) == 0
    assert proc.stderr.read() == b""


def test_a_stalled_reader_does_not_hold_the_recorder_past_sigterm(tmp_path):
    """The pipe fills up (nobody reads); the recorder must still obey SIGTERM promptly."""
    wav = tmp_path / "long.wav"
    pattern_wav(wav, 60)
    proc = raw_recorder("--source", "file:" + str(wav), "--speed", "1000")
    time.sleep(0.6)                                      # far more than a pipe holds has been offered
    proc.send_signal(signal.SIGTERM)
    assert proc.wait(timeout=5) == 0
    proc.stdout.close()
    proc.stderr.close()


def test_a_capture_program_that_dies_gives_exit_1_with_its_error_on_stderr(tmp_path, fake_bin):
    directory, calls = fake_bin
    env = child_env({"FAKE_CAPTURE_LOG": str(calls), "FAKE_CAPTURE_MODE": "die"}, path=str(directory) + os.pathsep + "/usr/bin:/bin")
    proc = raw_recorder("--source", "pw", env=env)
    out, err = proc.communicate(timeout=20)
    assert proc.returncode == 1
    assert len(out) == 40000                             # what the capture program wrote before dying
    assert b"exited early (code 3)" in err and b"boom: device vanished" in err


def test_the_capture_program_is_given_the_pinned_device(tmp_path, fake_bin):
    import json
    directory, calls = fake_bin
    env = child_env({"FAKE_CAPTURE_LOG": str(calls), "FAKE_CAPTURE_MODE": "die"}, path=str(directory) + os.pathsep + "/usr/bin:/bin")
    proc = raw_recorder("--source", "pw", "--device", "mic_node", env=env)
    proc.communicate(timeout=20)
    argv = json.loads(Path(calls).read_text().splitlines()[0])["argv"]
    assert argv[:4] == ["--target", "mic_node", "-P", "node.dont-fallback=true"]


def test_sigterm_reaches_the_capture_program_too(tmp_path, fake_bin):
    import json
    directory, calls = fake_bin
    env = child_env({"FAKE_CAPTURE_LOG": str(calls)}, path=str(directory) + os.pathsep + "/usr/bin:/bin")
    proc = raw_recorder("--source", "pw", env=env)
    assert len(proc.stdout.read(1600)) == 1600
    child = json.loads(Path(calls).read_text().splitlines()[0])["pid"]
    assert pid_alive(child)
    proc.send_signal(signal.SIGTERM)
    proc.stdout.read()
    assert proc.wait(timeout=10) == 0
    deadline = time.monotonic() + 3
    while pid_alive(child) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not pid_alive(child)


def test_chunk_mode_is_unchanged_by_the_raw_mode(tmp_path):
    out = tmp_path / "rec"
    proc = subprocess.Popen([sys.executable, "-m", "localwhisper.recorder", str(out), "--source",
                             "file:" + str(EN_HELLO), "--speed", "200"], cwd=LINUX, env=child_env(),
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    stdout, _ = proc.communicate(timeout=20)
    lines = stdout.decode().splitlines()
    assert lines[0] == "READY" and lines[-1].startswith("CAPTURED ")
    assert len(list(out.glob("chunk_*.wav"))) == 4
