"""Process helpers shared by the insertion backends, the sounds and the notifications.

`run(argv, ...)` is the injectable runner of `insert.Inserter`: a coroutine that starts a
process, feeds it an optional stdin, waits for it with a timeout and returns a `RunResult`.
A process that is still running when the timeout expires (or when the caller is cancelled) is
killed. A missing executable raises `FileNotFoundError`, a timeout raises `TimeoutError`.
Tests replace it with a recording fake, or put fake executables first on PATH.

`spawn_detached(argv)` starts a fire-and-forget process (a sound, a notification) and reaps
it from a daemon thread, so nothing is awaited and no zombie is left behind.
"""

import asyncio
import subprocess
import threading
from dataclasses import dataclass


@dataclass
class RunResult:
    returncode: int
    stdout: bytes = b""
    stderr: bytes = b""

    @property
    def ok(self) -> bool:
        return self.returncode == 0

    def error_text(self) -> str:
        """The first line of stderr, for log lines (never the stdin that was sent)."""
        text = self.stderr.decode("utf-8", "replace").strip().splitlines()
        return text[0][:200] if text else ""


async def run(argv, *, input=None, timeout=2.0, capture=True, env=None) -> RunResult:
    """Run `argv`; `input` (bytes) goes to stdin. With `capture` False stdout and stderr go to
    /dev/null, which a clipboard writer needs: `wl-copy` and `xclip` leave a child behind that
    serves the selection and would keep a pipe open until the timeout."""
    stdin = subprocess.PIPE if input is not None else subprocess.DEVNULL
    out = subprocess.PIPE if capture else subprocess.DEVNULL
    proc = await asyncio.create_subprocess_exec(*argv, stdin=stdin, stdout=out, stderr=out, env=env)
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(input), timeout)
    except BaseException:                       # timeout, cancellation: never leave the process running
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        await asyncio.shield(_reap(proc))
        raise
    return RunResult(proc.returncode, stdout or b"", stderr or b"")


async def _reap(proc):
    try:
        await asyncio.wait_for(proc.wait(), 1.0)
    except (TimeoutError, ProcessLookupError):
        pass


def spawn_detached(argv, *, popen=subprocess.Popen):
    """Start `argv` without waiting. Raises OSError when it cannot start; the caller decides
    what that means (sounds and notifications log it and carry on)."""
    proc = popen(list(argv), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                 stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True)
    threading.Thread(target=_wait_quietly, args=(proc,), daemon=True, name="lw-reap").start()
    return proc


def _wait_quietly(proc):
    try:
        proc.wait()
    except Exception:                           # a fake without wait(): nothing to reap
        pass
