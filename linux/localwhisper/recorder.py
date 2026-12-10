"""Recorder (SPEC 4.3, ARCHITECTURE 6): replaces the Mac's `tools/lw-record.swift`.

    python -m localwhisper.recorder OUTDIR [--device NODE] [--source auto|pw|ffmpeg|file:WAV] [--speed N]

Reads a raw 16 kHz mono s16le stream and cuts it into exact 16000-sample chunks
`chunk_000.wav`, `chunk_001.wav`, ... (each written to `.part`, then renamed). Output on
stdout, one line at a time and flushed: `READY` once the first audio bytes have arrived
(it has been recording since before that), `chunk <index> <samples>` per written chunk, and
`CAPTURED <seconds>` at the end. SIGINT, SIGTERM or SIGHUP flush the partial last chunk and
exit 0. A capture program that dies by itself gives exit code 1 with its error on stderr
(the partial chunk and the CAPTURED line are still written). A `file:` source simply ends
at the end of the file (exit 0); `--speed N` replays it N times faster than real time.

Sources: `pw` runs `pw-record ... -a -`, `ffmpeg` runs `ffmpeg -f pulse ...`, `auto` (the
default) is `pw` when `pw-record` is installed and `ffmpeg` otherwise. With `--device`, `pw`
refuses to fall back to the default microphone (`node.dont-fallback`); `ffmpeg` cannot
detect a missing device, PulseAudio falls back silently.

With `-` as OUTDIR the recorder writes the raw stream itself to stdout and nothing else: no
chunk files, no `READY`, `chunk` or `CAPTURED` lines (the voice trigger's listener reads it,
SPEC 12; the Mac's `lw-record -`). The same signals stop it with exit 0, a reader that closed
the pipe stops it too (silently, exit 0), so a listener that died takes the capture with it, and
a capture program that dies by itself gives exit code 1 as above.

The second half of the module is the daemon side: `RecorderProcess` spawns the recorder in
its own process group, parses `READY` and the `CAPTURED` tail and writes the health line
(`recording: captured %.2fs of %.2fs wall (%.0f%%)`, M:2321-2337).
"""

import argparse
import asyncio
import os
import re
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import time

from . import log as _logmod
from .wavutil import HEADER_BYTES, SAMPLE_RATE, chunk_files, read_wav, write_wav

CHUNK_SAMPLES = SAMPLE_RATE          # 1 s chunks (SPEC 3)
CHUNK_BYTES = CHUNK_SAMPLES * 2
BLOCK_BYTES = 2048                   # 1024 samples (64 ms): what the `file:` source delivers per step
TERM_WAIT = 1.0                      # seconds a capture child gets to exit after SIGTERM
STDERR_TAIL = 2000


class SourceError(Exception):
    """The audio source cannot be started; `code` is the exit status for it."""

    def __init__(self, message, code=1):
        super().__init__(message)
        self.code = code


# ================================================================== recorder process

class StopFlag:
    """A flag that SIGINT, SIGTERM and SIGHUP set, with a pipe to wake a blocked select().

    `signal.set_wakeup_fd` makes the C-level handler write into the pipe, so a signal that
    arrives just before select() starts is not lost.
    """

    SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)

    def __init__(self):
        self._r, self._w = os.pipe()
        os.set_blocking(self._r, False)
        os.set_blocking(self._w, False)
        self._set = False

    def install(self):
        signal.set_wakeup_fd(self._w, warn_on_full_buffer=False)
        for sig in self.SIGNALS:
            signal.signal(sig, lambda _n, _f: self.set())

    def set(self):
        self._set = True
        try:
            os.write(self._w, b"\0")
        except OSError:
            pass  # pipe full: it is already readable

    def is_set(self):
        return self._set

    def wait(self, fd=None, timeout=None):
        """Block until the flag is set, `fd` is readable or `timeout` passes.
        Returns (stopped, readable)."""
        fds = [self._r] if fd is None else [self._r, fd]
        ready = select.select(fds, [], [], timeout)[0]
        if self._r in ready:
            try:
                while os.read(self._r, 512):
                    pass
            except OSError:
                pass
            self._set = True
        return self._set, fd in ready


class Console:
    """stdout lines of the recorder protocol. A reader that went away stops the recording,
    so a daemon that died cannot leave a recorder holding the microphone."""

    def __init__(self, stop):
        self._stop = stop
        self._dead = False

    def say(self, line):
        if self._dead:
            return
        try:
            sys.stdout.write(line + "\n")
            sys.stdout.flush()
        except (OSError, ValueError):
            self._dead = True
            self._stop.set()
            try:  # let the interpreter flush at exit without another BrokenPipeError
                os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
            except (OSError, ValueError):
                pass

    @staticmethod
    def warn(message):
        try:
            sys.stderr.write("localwhisper.recorder: %s\n" % message)
            sys.stderr.flush()
        except (OSError, ValueError):
            pass


class ChunkWriter:
    """Cuts the byte stream into whole-second chunks and publishes them."""

    def __init__(self, out_dir, console):
        self._dir = os.fspath(out_dir)
        self._console = console
        self._buf = bytearray()
        self._index = 0
        self.total_bytes = 0

    @property
    def total_samples(self):
        return self.total_bytes // 2

    def feed(self, data):
        self.total_bytes += len(data)
        self._buf += data
        while len(self._buf) >= CHUNK_BYTES:
            self._publish(bytes(self._buf[:CHUNK_BYTES]))
            del self._buf[:CHUNK_BYTES]

    def flush(self):
        """Write the partial last chunk (an odd trailing byte is dropped)."""
        raw = bytes(self._buf[:len(self._buf) // 2 * 2])
        self._buf.clear()
        if raw:
            self._publish(raw)

    def _publish(self, raw):
        index, self._index = self._index, self._index + 1
        path = os.path.join(self._dir, "chunk_%03d.wav" % index)
        if os.path.exists(path):  # never replace existing audio, even if a directory is reused
            self._console.warn("failed to publish %s: it exists; existing files kept" % path)
            return
        try:
            write_wav(path, raw, SAMPLE_RATE)
        except OSError as exc:
            self._console.warn("failed to publish %s: %s" % (path, exc))
            return
        self._console.say("chunk %d %d" % (index, len(raw) // 2))


class FileSource:
    """A WAV replayed as if it were live: blocks arrive when their audio has "happened",
    `speed` times faster than real time. The end of the file is a normal end."""

    eof_is_error = False

    def __init__(self, path, speed):
        try:
            wav = read_wav(path)
        except (OSError, ValueError) as exc:
            raise SourceError("cannot read %s: %s" % (path, exc), 2)
        if (wav.channels, wav.rate, wav.bits) != (1, SAMPLE_RATE, 16):
            raise SourceError("%s must be 16 kHz mono 16-bit PCM, not %d Hz %d ch %d bit"
                              % (path, wav.rate, wav.channels, wav.bits), 2)
        self._pcm = wav.pcm
        self._pos = 0
        self._speed = speed
        self._t0 = None

    def read(self, stop):
        if stop.is_set():
            return None
        if self._pos >= len(self._pcm):
            return b""
        end = min(self._pos + BLOCK_BYTES, len(self._pcm))
        now = time.monotonic()
        if self._t0 is None:
            self._t0 = now
        delay = self._t0 + (end // 2) / SAMPLE_RATE / self._speed - now
        if delay > 0 and stop.wait(timeout=delay)[0]:
            return None
        block, self._pos = self._pcm[self._pos:end], end
        return block

    def drain(self):
        return b""

    def close(self):
        pass


class ProcessSource:
    """Raw s16le from the stdout of a capture program (`pw-record`, `ffmpeg`)."""

    eof_is_error = True

    def __init__(self, argv):
        self.name = os.path.basename(argv[0])
        self.returncode = None
        self.stderr_tail = ""
        self._errfile = tempfile.TemporaryFile()
        try:
            self._proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                          stderr=self._errfile)
        except OSError as exc:
            self._errfile.close()
            raise SourceError("cannot run %s: %s" % (argv[0], exc), 1)
        self._fd = self._proc.stdout.fileno()

    def read(self, stop):
        stopped, readable = stop.wait(self._fd)
        if stopped:
            return None
        return os.read(self._fd, 65536) if readable else b""

    def drain(self):
        """Audio the capture program had already written when the stop arrived."""
        parts = []
        for _ in range(16):
            if not select.select([self._fd], [], [], 0)[0]:
                break
            part = os.read(self._fd, 65536)
            if not part:
                break
            parts.append(part)
        return b"".join(parts)

    def close(self):
        proc = self._proc
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(TERM_WAIT)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        self.returncode = proc.returncode
        proc.stdout.close()
        try:
            self._errfile.seek(0, os.SEEK_END)
            self._errfile.seek(max(0, self._errfile.tell() - STDERR_TAIL))
            self.stderr_tail = self._errfile.read().decode("utf-8", "replace").strip()
        finally:
            self._errfile.close()


def pw_argv(device=None):
    argv = ["pw-record"]
    if device:  # a pinned microphone that is gone must fail, not record from the default one
        argv += ["--target", device, "-P", "node.dont-fallback=true"]
    return argv + ["--rate", str(SAMPLE_RATE), "--channels", "1", "--format", "s16", "-a", "-"]


def ffmpeg_argv(device=None):
    return ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-fflags", "nobuffer",
            "-f", "pulse", "-i", device or "default",
            "-ac", "1", "-ar", str(SAMPLE_RATE), "-f", "s16le", "pipe:1"]


def make_source(spec, device=None, speed=1.0):
    if spec.startswith("file:"):
        return FileSource(spec[len("file:"):], speed)
    if spec == "auto":
        spec = "pw" if shutil.which("pw-record") else "ffmpeg"
    if spec == "pw":
        return ProcessSource(pw_argv(device))
    if spec == "ffmpeg":
        return ProcessSource(ffmpeg_argv(device))
    raise SourceError("unknown source %r (use auto, pw, ffmpeg or file:WAV)" % spec, 2)


def record(out_dir, source, console, stop):
    """Run until the source ends or `stop` is set; return the exit status."""
    writer = ChunkWriter(out_dir, console)
    ended = False
    ready = False
    try:
        while True:
            data = source.read(stop)
            if data is None:
                writer.feed(source.drain())
                break
            if not data:
                ended = True
                break
            if not ready:
                ready = True
                console.say("READY")
            writer.feed(data)
    finally:
        source.close()
        writer.flush()
    console.say("CAPTURED %.3f" % (writer.total_samples / SAMPLE_RATE))
    if ended and source.eof_is_error and not stop.is_set():
        console.warn("%s exited early (code %s): %s"
                     % (source.name, source.returncode, source.stderr_tail or "no error output"))
        return 1
    return 0


def _write_all(fd, data, stop):
    """Write all of `data` to `fd`; False when the reader is gone or `stop` was set while the pipe
    was full. The descriptor is non-blocking (see `record_pcm`), so a reader that stalls cannot
    hold the process past a SIGTERM."""
    view = memoryview(data)
    while view:
        try:
            written = os.write(fd, view)
        except BlockingIOError:
            if stop.is_set():
                return False
            select.select([], [fd], [], 0.2)
            continue
        except (BrokenPipeError, OSError):
            return False
        view = view[written:]
    return True


def record_pcm(source, stop, fd=1):
    """Raw mode: s16le from `source` straight to `fd` until the source ends, `stop` is set or the
    reader closes the pipe. Returns the exit status (0 unless the capture program died)."""
    try:
        os.set_blocking(fd, False)
    except OSError:
        pass
    ended = False
    try:
        while True:
            data = source.read(stop)
            if data is None:
                _write_all(fd, source.drain(), stop)
                break
            if not data:
                ended = True
                break
            if not _write_all(fd, data, stop):
                break
    finally:
        source.close()
    if ended and source.eof_is_error and not stop.is_set():
        Console.warn("%s exited early (code %s): %s"
                     % (source.name, source.returncode, source.stderr_tail or "no error output"))
        return 1
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m localwhisper.recorder",
                                     description="Record 16 kHz mono audio into 1 s WAV chunks.")
    parser.add_argument("outdir", help="directory for chunk_NNN.wav (created when missing); "
                                       "`-` writes the raw s16le stream to stdout instead")
    parser.add_argument("--device", default="", help="PipeWire node.name of the microphone (default: system default)")
    parser.add_argument("--source", default="auto", help="auto, pw, ffmpeg or file:WAV (default auto)")
    parser.add_argument("--speed", type=float, default=1.0,
                        help="replay speed of a file: source relative to real time (default 1)")
    args = parser.parse_args(argv)
    if not args.speed > 0:
        parser.error("--speed must be greater than 0")

    stop = StopFlag()
    stop.install()
    console = Console(stop)
    raw = args.outdir == "-"
    try:
        if not raw:
            os.makedirs(args.outdir, exist_ok=True)
        source = make_source(args.source, args.device or None, args.speed)
    except OSError as exc:
        console.warn("cannot create %s: %s" % (args.outdir, exc))
        return 1
    except SourceError as exc:
        console.warn(str(exc))
        return exc.code
    if raw:
        return record_pcm(source, stop)
    return record(args.outdir, source, console, stop)


# ================================================================== daemon side

_CAPTURED = re.compile(r"CAPTURED\s+([0-9]+(?:\.[0-9]+)?)")
_TAIL_CHARS = 200


class OutputParser:
    """Reads the recorder's stdout as it arrives. A pipe read can split a token
    (`CAPTU` + `RED 100.199`), so matching runs against a rolling tail of 200 characters,
    never against a single read."""

    def __init__(self):
        self.tail = ""
        self.ready = False
        self.captured = None

    def feed(self, text):
        """Add output; return True exactly once, when READY has been seen."""
        self.tail = (self.tail + text)[-_TAIL_CHARS:]
        found = _CAPTURED.search(self.tail)
        if found:
            self.captured = float(found.group(1))
        if not self.ready and "READY" in self.tail:
            self.ready = True
            return True
        return False


def recorder_command(out_dir, device=None, source=None, speed=None):
    argv = [sys.executable, "-m", "localwhisper.recorder", os.fspath(out_dir)]
    if device:
        argv += ["--device", device]
    if source:
        argv += ["--source", source]
    if speed:
        argv += ["--speed", "%g" % speed]
    return argv


class RecorderProcess:
    """One recorder subprocess as the controller sees it (SPEC 4.3, 4.5, 4.6).

    It runs in its own session and process group so that `terminate()` reaches
    `pw-record` too and no orphan holds the microphone. `on_ready(rec)` fires once when
    READY arrives, `on_exit(rec)` once after the process ended and its health line was
    logged. A superseded recorder (`supersede()`) fires neither and logs no health line:
    its output belongs to a dictation that is over (M:2310-2314, M:2343).
    """

    def __init__(self, out_dir, *, device=None, source=None, speed=None, command=None, env=None,
                 on_ready=None, on_exit=None, log=None, clock=time.monotonic, term_grace=2.0):
        self.out_dir = os.fspath(out_dir)
        self._command = list(command) if command else recorder_command(out_dir, device, source, speed)
        self._env = env
        self._on_ready = on_ready
        self._on_exit = on_exit
        self._log = log or _logmod.log
        self._clock = clock
        self._term_grace = term_grace
        self._parser = OutputParser()
        self._proc = None
        self._task = None
        self._kill_timer = None
        self._superseded = False
        self._stderr = ""
        self.started_at = None
        self.ended_at = None
        self.returncode = None

    # ---- state
    @property
    def pid(self):
        return self._proc.pid if self._proc else None

    @property
    def running(self):
        return self._proc is not None and self._proc.returncode is None and self.returncode is None

    @property
    def ready(self):
        return self._parser.ready

    @property
    def captured(self):
        """Seconds reported by the CAPTURED line, or None while it is missing."""
        return self._parser.captured

    @property
    def stderr_tail(self):
        return self._stderr

    @property
    def superseded(self):
        return self._superseded

    def supersede(self):
        self._superseded = True

    # ---- control
    async def start(self):
        if self._proc is not None:
            raise RuntimeError("recorder already started")
        env = dict(os.environ if self._env is None else self._env)
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        env["PYTHONPATH"] = os.pathsep.join(p for p in (root, env.get("PYTHONPATH")) if p)
        self.started_at = self._clock()
        self._proc = await asyncio.create_subprocess_exec(
            *self._command, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, start_new_session=True, env=env)
        self._task = asyncio.ensure_future(self._pump())

    def interrupt(self):
        """SIGINT to the recorder: it flushes its partial chunk and exits 0."""
        if self.running:
            try:
                os.kill(self._proc.pid, signal.SIGINT)
            except ProcessLookupError:
                pass

    def terminate(self):
        """SIGTERM to the whole process group, SIGKILL after `term_grace` seconds."""
        if not self.running:
            return
        self._signal_group(signal.SIGTERM)
        if self._kill_timer is None:
            self._kill_timer = asyncio.get_running_loop().call_later(self._term_grace, self._kill_now)

    async def wait(self):
        """Wait until the process ended and its exit was handled; return the exit code."""
        if self._task is not None:
            await asyncio.shield(self._task)
        return self.returncode

    # ---- measurement
    def chunk_seconds_on_disk(self):
        """What the chunks on disk hold, `(size - 44) / 32000` each (M:2327-2336)."""
        total = 0.0
        for path in chunk_files(self.out_dir):
            try:
                total += max(0, os.path.getsize(path) - HEADER_BYTES) / (SAMPLE_RATE * 2)
            except OSError:
                pass
        return total

    def health_line(self):
        end = self.ended_at if self.ended_at is not None else self._clock()
        wall = end - self.started_at if self.started_at is not None else 0.0
        if self.captured is not None:
            secs, head = self.captured, "recording: captured %.2fs of %.2fs wall (%.0f%%)"
        else:
            secs, head = self.chunk_seconds_on_disk(), "recording: no CAPTURED line - chunks on disk hold %.2fs of %.2fs wall (%.0f%%)"
        return head % (secs, wall, secs / wall * 100 if wall > 0 else 0)

    # ---- internals
    def _signal_group(self, sig):
        try:
            os.killpg(self._proc.pid, sig)
        except (ProcessLookupError, PermissionError):
            pass

    def _kill_now(self):
        self._kill_timer = None
        if self.running:
            self._log("recording: recorder ignored SIGTERM - killing its process group")
            self._signal_group(signal.SIGKILL)

    def _fire(self, callback):
        if callback is None or self._superseded:
            return
        try:
            callback(self)
        except Exception as exc:  # a faulty callback must not stop the pump
            self._log("recording: recorder callback failed: %r" % (exc,))

    async def _read_stdout(self, stream):
        while True:
            data = await stream.read(4096)
            if not data:
                return
            if self._parser.feed(data.decode("utf-8", "replace")):
                self._fire(self._on_ready)

    async def _read_stderr(self, stream):
        while True:
            data = await stream.read(4096)
            if not data:
                return
            self._stderr = (self._stderr + data.decode("utf-8", "replace"))[-STDERR_TAIL:]

    async def _pump(self):
        proc = self._proc
        await asyncio.gather(self._read_stdout(proc.stdout), self._read_stderr(proc.stderr))
        self.returncode = await proc.wait()
        self.ended_at = self._clock()
        if self._kill_timer is not None:
            self._kill_timer.cancel()
            self._kill_timer = None
        self._signal_group(signal.SIGKILL)  # a straggler of the group (the capture child) must not outlive it
        self._log("recording: recorder exited %s" % self.returncode)
        if not self._superseded:
            if self.returncode != 0:
                self._log("recording: ERROR - recorder failed (exit %s): %s"
                          % (self.returncode, self._stderr.strip() or "no error output"))
            if self.returncode == 0 or self.captured is not None:
                self._log(self.health_line())
        self._fire(self._on_exit)


if __name__ == "__main__":
    sys.exit(main())
