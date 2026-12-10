"""recorder: chunking, signals and exit codes (SPEC 4.3, ARCHITECTURE 6) without audio hardware.

The recorder runs as a real subprocess. Its `file:` source replays a WAV; `pw` and `ffmpeg`
sources run fake capture programs from a temporary directory on PATH. `RecorderProcess`
(the daemon-side wrapper) is exercised against the same subprocess.
"""

import array
import json
import os
import re
import select
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

from localwhisper import paths
from localwhisper.recorder import OutputParser, RecorderProcess, recorder_command
from localwhisper.wavutil import read_wav, write_wav

LINUX = Path(__file__).resolve().parents[2]
EN_HELLO = LINUX / "tests" / "audio" / "en_hello.wav"

FAKE_CAPTURE = '''#!%s
"""Stands in for pw-record / ffmpeg. FAKE_CAPTURE_MODE: stream (default), stubborn, die."""
import json, os, signal, sys, time
with open(os.environ["FAKE_CAPTURE_LOG"], "a") as f:
    f.write(json.dumps({"argv": sys.argv[1:], "pid": os.getpid()}) + "\\n")
mode = os.environ.get("FAKE_CAPTURE_MODE", "stream")
if mode == "stubborn":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
out = sys.stdout.buffer
if mode == "die":
    out.write(b"\\x01\\x00" * 20000)
    out.flush()
    sys.stderr.write("boom: device vanished\\n")
    sys.exit(3)
while True:
    out.write(b"\\x01\\x00" * 800)   # 800 samples every 50 ms: real time at 16 kHz
    out.flush()
    time.sleep(0.05)
'''


# ------------------------------------------------------------------ helpers

def pattern_wav(path, seconds, rate=16000):
    """A WAV whose samples count up modulo 30000, so lost or reordered samples show."""
    samples = array.array("h", (i % 30000 for i in range(int(seconds * rate))))
    write_wav(path, samples, rate)
    return samples


def chunk_paths(directory):
    return sorted(Path(directory).glob("chunk_*.wav"))


def chunk_sizes(directory):
    return [read_wav(p).frames for p in chunk_paths(directory)]


def pcm_of(directory):
    return b"".join(read_wav(p).pcm for p in chunk_paths(directory))


@pytest.fixture
def fake_bin(tmp_path):
    """A directory with fake `pw-record` and `ffmpeg`; returns (dir, env, call_log_path)."""
    directory = tmp_path / "fakebin"
    directory.mkdir()
    for name in ("pw-record", "ffmpeg"):
        script = directory / name
        script.write_text(FAKE_CAPTURE % sys.executable)
        script.chmod(script.stat().st_mode | stat.S_IXUSR)
    calls = tmp_path / "fake-calls.jsonl"
    return directory, calls


def child_env(extra=None, path=None):
    env = dict(os.environ, PYTHONPATH=str(LINUX))
    if path is not None:
        env["PATH"] = path
    env.update(extra or {})
    return env


class Recorder:
    """A recorder subprocess whose stdout is read without hidden buffering, so that
    `until()` never misses a line that arrived together with the previous one."""

    def __init__(self, argv, env):
        self._proc = subprocess.Popen(argv, cwd=LINUX, env=env, stdout=subprocess.PIPE,
                                      stderr=subprocess.PIPE, bufsize=0)
        self._pending = b""
        self.lines = []

    returncode = property(lambda self: self._proc.returncode)
    stdout = property(lambda self: self._proc.stdout)
    stderr = property(lambda self: self._proc.stderr)

    def send_signal(self, sig):
        self._proc.send_signal(sig)

    def wait(self, timeout):
        return self._proc.wait(timeout)

    def _take(self, data):
        self._pending += data
        *whole, self._pending = self._pending.split(b"\n")
        self.lines += [line.decode() for line in whole]

    def until(self, prefix, timeout=10):
        """Read until a line starting with `prefix` has arrived; return all lines so far."""
        end = time.monotonic() + timeout
        while not any(line.startswith(prefix) for line in self.lines):
            if time.monotonic() > end:
                raise AssertionError("no %r line within %ss, got %r" % (prefix, timeout, self.lines))
            if select.select([self._proc.stdout], [], [], 0.1)[0]:
                data = os.read(self._proc.stdout.fileno(), 65536)
                if not data:
                    raise AssertionError("recorder closed stdout before %r, got %r" % (prefix, self.lines))
                self._take(data)
        return self.lines

    def finish(self, timeout=15):
        out, err = self._proc.communicate(timeout=timeout)
        self._take(out)
        return self.lines, err.decode()


def spawn(outdir, *args, env=None):
    return Recorder([sys.executable, "-m", "localwhisper.recorder", str(outdir), *args], env or child_env())


def captured_of(lines):
    assert lines[-1].startswith("CAPTURED "), lines
    return float(lines[-1].split()[1])


def pid_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    with open("/proc/%d/stat" % pid) as f:  # a zombie is dead for our purposes
        return f.read().rsplit(")", 1)[1].split()[0] != "Z"


def group_members(pgid):
    found = []
    for name in os.listdir("/proc"):
        if name.isdigit():
            try:
                if os.getpgid(int(name)) == pgid:
                    found.append(int(name))
            except (ProcessLookupError, PermissionError):
                pass
    return found


def calls_of(log_path):
    return [json.loads(line) for line in Path(log_path).read_text().splitlines()]


# ------------------------------------------------------------------ file source

def test_file_source_cuts_exact_chunks(tmp_path):
    out = tmp_path / "rec"
    proc = spawn(out, "--source", "file:" + str(EN_HELLO), "--speed", "40")
    lines, err = proc.finish()
    assert proc.returncode == 0, err
    assert lines == ["READY", "chunk 0 16000", "chunk 1 16000", "chunk 2 16000", "chunk 3 7914", "CAPTURED 3.495"]
    assert [p.name for p in sorted(out.iterdir())] == ["chunk_000.wav", "chunk_001.wav", "chunk_002.wav", "chunk_003.wav"]
    assert chunk_sizes(out) == [16000, 16000, 16000, 7914]


def test_file_source_chunks_reproduce_the_file_and_use_the_44_byte_header(tmp_path):
    out = tmp_path / "rec"
    proc = spawn(out, "--source", "file:" + str(EN_HELLO), "--speed", "100")
    assert proc.finish()[0][-1] == "CAPTURED 3.495"
    assert pcm_of(out) == read_wav(EN_HELLO).pcm
    for p in chunk_paths(out):
        assert p.stat().st_size == 44 + 2 * read_wav(p).frames
        header = p.read_bytes()[:44]
        assert header[:4] == b"RIFF" and header[8:16] == b"WAVEfmt " and header[36:40] == b"data"


def test_ready_comes_before_the_first_chunk_and_captured_is_last(tmp_path):
    lines, _ = spawn(tmp_path / "rec", "--source", "file:" + str(EN_HELLO), "--speed", "100").finish()
    assert lines[0] == "READY"
    assert lines.index("READY") < lines.index("chunk 0 16000")
    assert [l for l in lines if l.startswith("CAPTURED")] == [lines[-1]]


def test_exact_multiple_of_a_second_writes_no_empty_final_chunk(tmp_path):
    wav = tmp_path / "two.wav"
    pattern_wav(wav, 2)
    lines, _ = spawn(tmp_path / "rec", "--source", "file:" + str(wav), "--speed", "100").finish()
    assert lines == ["READY", "chunk 0 16000", "chunk 1 16000", "CAPTURED 2.000"]


def test_the_file_is_replayed_at_the_requested_speed(tmp_path):
    started = time.monotonic()
    lines, _ = spawn(tmp_path / "rec", "--source", "file:" + str(EN_HELLO), "--speed", "2").finish()
    elapsed = time.monotonic() - started
    assert lines[-1] == "CAPTURED 3.495"
    assert 1.6 < elapsed < 3.0   # 3.5 s of audio at 2x


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM])
def test_signal_mid_stream_flushes_the_partial_chunk(tmp_path, sig):
    wav = tmp_path / "long.wav"
    source = pattern_wav(wav, 20)
    out = tmp_path / "rec"
    proc = spawn(out, "--source", "file:" + str(wav), "--speed", "8")
    proc.until("chunk 1 ")
    proc.send_signal(sig)
    lines, err = proc.finish()
    assert proc.returncode == 0, err
    seconds = captured_of(lines)
    sizes = chunk_sizes(out)
    assert seconds > 2.0 and seconds < 20.0
    assert all(n == 16000 for n in sizes[:-1])
    assert 0 < sizes[-1] < 16000, "the partial chunk is flushed"
    assert abs(sum(sizes) - seconds * 16000) <= 8   # CAPTURED has millisecond resolution
    assert pcm_of(out) == source[:sum(sizes)].tobytes()
    assert not list(out.glob("*.part"))
    assert lines[-2] == "chunk %d %d" % (len(sizes) - 1, sizes[-1])


def test_a_second_signal_does_not_abort_the_flush(tmp_path):
    out = tmp_path / "rec"
    wav = tmp_path / "long.wav"
    pattern_wav(wav, 20)
    proc = spawn(out, "--source", "file:" + str(wav), "--speed", "8")
    proc.until("chunk 0 ")
    proc.send_signal(signal.SIGINT)
    proc.send_signal(signal.SIGTERM)
    lines, err = proc.finish()
    # The two sends are separate system calls. When the test process is descheduled between them for a few
    # milliseconds (a loaded machine) the recorder has already flushed, printed CAPTURED and is in interpreter
    # shutdown, where Python has put the default SIGTERM action back and the late signal ends it with -SIGTERM
    # (measured: a 2 to 10 ms gap gives -15 every time). That is not an aborted flush, so what is asserted is
    # the flush itself: the CAPTURED line, a whole last chunk, no `.part` file, and an exit status of 0 or the
    # late SIGTERM.
    assert proc.returncode in (0, -signal.SIGTERM), err
    assert lines[-1].startswith("CAPTURED ")
    sizes = chunk_sizes(out)
    assert abs(sum(sizes) - captured_of(lines) * 16000) <= 8
    assert not list(out.glob("*.part"))


def wait_for_handlers(proc, timeout=15):
    """Block until the recorder has installed its signal handlers (`StopFlag.install`). SIGTERM and SIGHUP are caught
    only by it (Python itself catches SIGINT from the start), so their bits in `SigCgt` say it has run."""
    wanted = (1 << (signal.SIGTERM - 1)) | (1 << (signal.SIGHUP - 1))
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        with open("/proc/%d/status" % proc._proc.pid) as f:
            caught = int(next(line for line in f if line.startswith("SigCgt:")).split()[1], 16)
        if caught & wanted == wanted:
            return
        time.sleep(0.005)
    raise AssertionError("the recorder never installed its signal handlers")


def test_a_signal_before_any_audio_exits_cleanly(tmp_path):
    # The signal must land after the handlers exist and before the first audio. A fixed sleep cannot promise that:
    # on a loaded machine the interpreter is still starting after 20 ms, and when the parent ignores SIGINT (any
    # shell background job does) the child inherits that, so a SIGINT sent before StopFlag.install() is lost and the
    # recorder never stops (measured: 10 of 10 runs hang at 20 ms; the default disposition gives -SIGINT or exit 1).
    # The first block of a 0.05x replay arrives after 1.3 s, so there is a wide window once the handlers are known.
    out = tmp_path / "rec"
    wav = tmp_path / "long.wav"
    pattern_wav(wav, 20)
    proc = spawn(out, "--source", "file:" + str(wav), "--speed", "0.05")
    wait_for_handlers(proc)
    proc.send_signal(signal.SIGINT)
    lines, err = proc.finish()
    assert proc.returncode == 0, err
    assert lines == ["CAPTURED 0.000"]
    assert not list(out.glob("chunk_*"))


def test_existing_chunks_are_never_replaced(tmp_path):
    out = tmp_path / "rec"
    out.mkdir()
    (out / "chunk_001.wav").write_bytes(b"keep me")
    proc = spawn(out, "--source", "file:" + str(EN_HELLO), "--speed", "100")
    lines, err = proc.finish()
    assert proc.returncode == 0
    assert (out / "chunk_001.wav").read_bytes() == b"keep me"
    assert "chunk 1 16000" not in lines and "chunk 0 16000" in lines and "chunk 2 16000" in lines
    assert "existing files kept" in err
    assert lines[-1] == "CAPTURED 3.495"   # the audio was still counted


def test_a_closed_stdout_stops_the_recorder(tmp_path):
    wav = tmp_path / "long.wav"
    pattern_wav(wav, 30)
    out = tmp_path / "rec"
    proc = spawn(out, "--source", "file:" + str(wav), "--speed", "1")
    proc.until("READY")
    proc.stdout.close()      # the daemon died
    assert proc.wait(timeout=10) == 0
    proc.stderr.close()
    assert chunk_sizes(out), "what was captured stays on disk"
    assert sum(chunk_sizes(out)) < 5 * 16000


@pytest.mark.parametrize("args,needle", [
    (["--source", "file:/nonexistent/x.wav"], "cannot read"),
    (["--source", "nonsense"], "unknown source"),
    (["--source", "file:" + str(EN_HELLO), "--speed", "0"], "--speed"),
])
def test_usage_errors_exit_2(tmp_path, args, needle):
    proc = spawn(tmp_path / "rec", *args)
    lines, err = proc.finish()
    assert proc.returncode == 2 and lines == []
    assert needle in err


def test_a_wav_in_the_wrong_format_is_refused(tmp_path):
    wav = tmp_path / "wrong.wav"
    write_wav(wav, [0] * 4410, rate=44100)
    proc = spawn(tmp_path / "rec", "--source", "file:" + str(wav))
    lines, err = proc.finish()
    assert proc.returncode == 2 and lines == []
    assert "16 kHz mono" in err


# ------------------------------------------------------------------ capture programs

def test_pw_source_command_line_and_default_device(tmp_path, fake_bin):
    directory, calls = fake_bin
    env = child_env({"FAKE_CAPTURE_LOG": str(calls)}, path=str(directory) + os.pathsep + os.environ["PATH"])
    out = tmp_path / "rec"
    proc = spawn(out, "--source", "pw", env=env)
    proc.until("chunk 0 ")
    proc.send_signal(signal.SIGINT)
    lines, err = proc.finish()
    assert proc.returncode == 0, err
    (call,) = calls_of(calls)
    assert call["argv"] == ["--rate", "16000", "--channels", "1", "--format", "s16", "-a", "-"]
    assert not pid_alive(call["pid"]), "the capture program is gone when the recorder exits"
    sizes = chunk_sizes(out)
    assert all(n == 16000 for n in sizes[:-1]) and sizes[-1] > 0
    assert abs(sum(sizes) - captured_of(lines) * 16000) <= 8


def test_pw_source_pins_the_device_without_fallback(tmp_path, fake_bin):
    directory, calls = fake_bin
    env = child_env({"FAKE_CAPTURE_LOG": str(calls)}, path=str(directory) + os.pathsep + os.environ["PATH"])
    proc = spawn(tmp_path / "rec", "--source", "pw", "--device", "alsa_input.test", env=env)
    proc.until("READY")
    proc.send_signal(signal.SIGINT)
    proc.finish()
    assert calls_of(calls)[0]["argv"] == ["--target", "alsa_input.test", "-P", "node.dont-fallback=true",
                                          "--rate", "16000", "--channels", "1", "--format", "s16", "-a", "-"]


def test_ffmpeg_source_command_line(tmp_path, fake_bin):
    directory, calls = fake_bin
    env = child_env({"FAKE_CAPTURE_LOG": str(calls)}, path=str(directory) + os.pathsep + os.environ["PATH"])
    for device, expected in (("", "default"), ("alsa_input.test", "alsa_input.test")):
        calls.unlink(missing_ok=True)
        args = ["--source", "ffmpeg"] + (["--device", device] if device else [])
        proc = spawn(tmp_path / ("rec" + device), *args, env=env)
        proc.until("READY")
        proc.send_signal(signal.SIGTERM)
        proc.finish()
        argv = calls_of(calls)[0]["argv"]
        assert argv[argv.index("-i") + 1] == expected
        assert argv[argv.index("-f") + 1] == "pulse"
        assert argv[-5:] == ["-ar", "16000", "-f", "s16le", "pipe:1"]
        assert "-ac" in argv and argv[argv.index("-ac") + 1] == "1"


def test_auto_source_prefers_pw_record_and_falls_back_to_ffmpeg(tmp_path, fake_bin):
    directory, calls = fake_bin
    both = child_env({"FAKE_CAPTURE_LOG": str(calls)}, path=str(directory) + os.pathsep + os.environ["PATH"])
    proc = spawn(tmp_path / "a", env=both)
    proc.until("READY")
    proc.send_signal(signal.SIGINT)
    proc.finish()
    assert calls_of(calls)[0]["argv"][-1] == "-" and "--rate" in calls_of(calls)[0]["argv"]   # pw-record

    only_ffmpeg = tmp_path / "only-ffmpeg"
    only_ffmpeg.mkdir()
    (only_ffmpeg / "ffmpeg").symlink_to(directory / "ffmpeg")
    calls.unlink()
    proc = spawn(tmp_path / "b", env=child_env({"FAKE_CAPTURE_LOG": str(calls)}, path=str(only_ffmpeg)))
    proc.until("READY")
    proc.send_signal(signal.SIGINT)
    proc.finish()
    assert "-f" in calls_of(calls)[0]["argv"] and "pulse" in calls_of(calls)[0]["argv"]   # ffmpeg


def test_a_capture_program_that_exits_early_gives_exit_code_1(tmp_path, fake_bin):
    directory, calls = fake_bin
    env = child_env({"FAKE_CAPTURE_LOG": str(calls), "FAKE_CAPTURE_MODE": "die"},
                    path=str(directory) + os.pathsep + os.environ["PATH"])
    out = tmp_path / "rec"
    proc = spawn(out, "--source", "pw", env=env)
    lines, err = proc.finish()
    assert proc.returncode == 1
    assert "pw-record exited early (code 3)" in err and "boom: device vanished" in err
    assert lines == ["READY", "chunk 0 16000", "chunk 1 4000", "CAPTURED 1.250"]   # what was captured is kept
    assert chunk_sizes(out) == [16000, 4000]


def test_a_missing_capture_program_exits_1(tmp_path):
    proc = spawn(tmp_path / "rec", "--source", "pw", env=child_env(path=str(tmp_path)))
    lines, err = proc.finish()
    assert proc.returncode == 1 and lines == []
    assert "cannot run pw-record" in err


def test_a_stubborn_capture_program_is_killed_after_sigterm(tmp_path, fake_bin):
    directory, calls = fake_bin
    env = child_env({"FAKE_CAPTURE_LOG": str(calls), "FAKE_CAPTURE_MODE": "stubborn"},
                    path=str(directory) + os.pathsep + os.environ["PATH"])
    proc = spawn(tmp_path / "rec", "--source", "pw", env=env)
    proc.until("READY")
    started = time.monotonic()
    proc.send_signal(signal.SIGTERM)
    lines, err = proc.finish()
    assert proc.returncode == 0, err
    assert time.monotonic() - started < 4
    assert not pid_alive(calls_of(calls)[0]["pid"])


# ------------------------------------------------------------------ OutputParser

def test_parser_matches_captured_split_across_two_reads():
    parser = OutputParser()
    parser.feed("READY\nchunk 0 16000\nCAPTU")
    assert parser.captured is None
    parser.feed("RED 100.199\n")
    assert parser.captured == 100.199


def test_parser_matches_captured_split_inside_the_number_and_keeps_the_final_value():
    parser = OutputParser()
    parser.feed("CAPTURED 3.4")
    assert parser.captured == 3.4
    parser.feed("95\n")
    assert parser.captured == 3.495


def test_parser_reports_ready_once_even_when_it_is_split():
    parser = OutputParser()
    assert parser.feed("REA") is False
    assert parser.feed("DY\n") is True
    assert parser.ready
    assert parser.feed("chunk 0 16000\n") is False


def test_parser_keeps_only_a_200_character_tail():
    parser = OutputParser()
    parser.feed("READY\n" + "chunk 12 16000\n" * 100)
    assert len(parser.tail) == 200
    parser.feed("CAPTURED 7.250\n")
    assert parser.captured == 7.25 and len(parser.tail) == 200


def test_recorder_command_line(tmp_path):
    argv = recorder_command(tmp_path, device="mic", source="file:/x.wav", speed=40)
    assert argv[1:] == ["-m", "localwhisper.recorder", str(tmp_path), "--device", "mic",
                        "--source", "file:/x.wav", "--speed", "40"]
    assert recorder_command(tmp_path)[3:] == [str(tmp_path)]


# ------------------------------------------------------------------ health line

class Clock:
    def __init__(self, *values):
        self.values = list(values)

    def __call__(self):
        return self.values.pop(0) if len(self.values) > 1 else self.values[0]


def test_health_line_uses_the_captured_token(tmp_path):
    rec = RecorderProcess(tmp_path, clock=Clock(20.0))
    rec.started_at = 10.0
    rec._parser.feed("CAPTURED 9.700\n")
    assert rec.health_line() == "recording: captured 9.70s of 10.00s wall (97%)"


def test_health_line_measures_the_chunks_on_disk_without_the_token(tmp_path):
    write_wav(tmp_path / "chunk_000.wav", [0] * 16000)
    write_wav(tmp_path / "chunk_001.wav", [0] * 16000)
    write_wav(tmp_path / "chunk_002.wav", [0] * 8000)
    rec = RecorderProcess(tmp_path, clock=Clock(3.0))
    rec.started_at = 0.0
    assert rec.chunk_seconds_on_disk() == pytest.approx(2.5)
    assert rec.health_line() == "recording: no CAPTURED line - chunks on disk hold 2.50s of 3.00s wall (83%)"


def test_health_line_with_no_wall_time_does_not_divide_by_zero(tmp_path):
    rec = RecorderProcess(tmp_path, clock=Clock(5.0))
    rec.started_at = 5.0
    assert rec.health_line().endswith("(0%)")


# ------------------------------------------------------------------ RecorderProcess

def log_text():
    path = paths.log_file()
    return path.read_text() if path.exists() else ""


async def wait_until(condition, timeout=10, what="condition"):
    import asyncio
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if condition():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("timed out waiting for " + what)


def test_wrapper_runs_a_file_recording_to_its_end(run, tmp_path):
    events = []

    async def scenario():
        rec = RecorderProcess(tmp_path / "rec", source="file:" + str(EN_HELLO), speed=40,
                              on_ready=lambda r: events.append(("ready", r.running)),
                              on_exit=lambda r: events.append(("exit", r.returncode)))
        await rec.start()
        assert rec.running and rec.pid
        assert await rec.wait() == 0
        return rec

    rec = run(scenario())
    assert events == [("ready", True), ("exit", 0)]
    assert rec.ready and rec.captured == 3.495 and not rec.running
    assert chunk_sizes(tmp_path / "rec") == [16000, 16000, 16000, 7914]
    text = log_text()
    assert "recording: recorder exited 0" in text
    assert re.search(r"recording: captured 3\.\d\ds of \d+\.\d\ds wall \(\d+%\)", text)
    assert "ERROR" not in text


def test_wrapper_interrupt_flushes_and_reports_the_capture(run, tmp_path):
    wav = tmp_path / "long.wav"
    pattern_wav(wav, 20)

    async def scenario():
        rec = RecorderProcess(tmp_path / "rec", source="file:" + str(wav), speed=4)
        await rec.start()
        await wait_until(lambda: rec.ready and len(chunk_paths(tmp_path / "rec")) >= 2, what="two chunks")
        rec.interrupt()
        await rec.wait()
        return rec

    rec = run(scenario())
    assert rec.returncode == 0 and rec.captured > 1.0
    assert abs(sum(chunk_sizes(tmp_path / "rec")) - rec.captured * 16000) <= 8
    assert not group_members(rec.pid)


def test_wrapper_interrupt_after_the_process_ended_is_harmless(run, tmp_path):
    async def scenario():
        rec = RecorderProcess(tmp_path / "rec", source="file:" + str(EN_HELLO), speed=100)
        await rec.start()
        await rec.wait()
        rec.interrupt()
        rec.terminate()
        return rec

    assert run(scenario()).returncode == 0


def test_wrapper_terminate_kills_the_whole_group(run, tmp_path, fake_bin):
    directory, calls = fake_bin
    env = dict(os.environ, FAKE_CAPTURE_LOG=str(calls), FAKE_CAPTURE_MODE="stubborn",
               PATH=str(directory) + os.pathsep + os.environ["PATH"])

    async def scenario():
        rec = RecorderProcess(tmp_path / "rec", source="pw", env=env)
        await rec.start()
        await wait_until(lambda: rec.ready, what="READY")
        assert len(group_members(rec.pid)) == 2, "recorder and its capture child share a group"
        rec.terminate()
        await rec.wait()
        return rec

    rec = run(scenario())
    assert rec.returncode is not None
    assert not group_members(rec.pid)
    assert not pid_alive(calls_of(calls)[0]["pid"])


def test_wrapper_kills_a_recorder_that_ignores_sigterm(run, tmp_path):
    stubborn = ("import signal, sys, time\n"
                "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                "print('READY', flush=True)\n"
                "time.sleep(60)\n")

    async def scenario():
        rec = RecorderProcess(tmp_path, command=[sys.executable, "-c", stubborn], term_grace=0.3)
        await rec.start()
        await wait_until(lambda: rec.ready, what="READY")
        rec.terminate()
        started = time.monotonic()
        await rec.wait()
        return rec, time.monotonic() - started

    rec, took = run(scenario())
    assert rec.returncode == -signal.SIGKILL and took < 3
    assert "ignored SIGTERM" in log_text()


def test_wrapper_without_a_captured_line_measures_the_chunks(run, tmp_path):
    write_wav(tmp_path / "chunk_000.wav", [0] * 16000)
    write_wav(tmp_path / "chunk_001.wav", [0] * 4000)
    quiet = "print('READY', flush=True)"

    async def scenario():
        rec = RecorderProcess(tmp_path, command=[sys.executable, "-c", quiet])
        await rec.start()
        await rec.wait()
        return rec

    rec = run(scenario())
    assert rec.captured is None
    assert "recording: no CAPTURED line - chunks on disk hold 1.25s of " in log_text()


def test_wrapper_logs_the_error_of_a_recorder_that_failed(run, tmp_path, fake_bin):
    directory, calls = fake_bin
    env = dict(os.environ, FAKE_CAPTURE_LOG=str(calls), FAKE_CAPTURE_MODE="die",
               PATH=str(directory) + os.pathsep + os.environ["PATH"])
    exits = []

    async def scenario():
        rec = RecorderProcess(tmp_path / "rec", source="pw", env=env, on_exit=exits.append)
        await rec.start()
        await rec.wait()
        return rec

    rec = run(scenario())
    assert rec.returncode == 1 and rec.captured == 1.25
    assert "pw-record exited early" in rec.stderr_tail
    text = log_text()
    assert "recording: ERROR - recorder failed (exit 1)" in text and "boom: device vanished" in text
    assert "recording: captured 1.25s of " in text
    assert exits == [rec]


def test_a_superseded_recorder_stays_silent(run, tmp_path):
    events = []

    async def scenario():
        rec = RecorderProcess(tmp_path / "rec", source="file:" + str(EN_HELLO), speed=20,
                              on_ready=events.append, on_exit=events.append)
        await rec.start()
        rec.supersede()
        await rec.wait()
        return rec

    rec = run(scenario())
    assert rec.superseded and events == []
    text = log_text()
    assert "recording: recorder exited 0" in text
    assert "recording: captured" not in text


def test_a_failing_callback_does_not_stop_the_pump(run, tmp_path):
    def boom(_rec):
        raise RuntimeError("callback bug")

    async def scenario():
        rec = RecorderProcess(tmp_path / "rec", source="file:" + str(EN_HELLO), speed=40, on_ready=boom, on_exit=boom)
        await rec.start()
        return await rec.wait(), rec

    code, rec = run(scenario())
    assert code == 0 and rec.captured == 3.495
    assert log_text().count("recorder callback failed") == 2


def test_wrapper_cannot_be_started_twice(run, tmp_path):
    async def scenario():
        rec = RecorderProcess(tmp_path / "rec", source="file:" + str(EN_HELLO), speed=100)
        await rec.start()
        with pytest.raises(RuntimeError):
            await rec.start()
        await rec.wait()

    run(scenario())
