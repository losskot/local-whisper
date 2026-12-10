"""One-line-per-event debug log: `[HH:MM:SS] message` (SPEC 2, M:179-185).

The file is opened and appended per line, so `tail -f` and `grep` keep working
and nothing is held open between events. Logging never raises: a failure to
write must not break a dictation.

Size and permissions: `whisper-dictate.log` is rotated to `whisper-dictate.log.1` (the one
older file that is kept, replacing the previous one) before a line would take it over
`MAX_BYTES`, so the two files together hold at most 10 MB. The directory is created 0700,
the files 0600. Every write takes an advisory `flock` on `whisper-dictate.log.lock` for the
size check, the rotation and the append, so the daemon, the GTK client and `lwctl` can write
at the same time without losing lines or rotating twice; a lock that stays busy for
`LOCK_WAIT_SECS` is skipped (the line is appended without a rotation check) rather than
stalling a dictation.

What the journal gets. systemd sets JOURNAL_STREAM for a service whose stderr goes to
journald. Then only the lines that say the program started, stopped or failed are mirrored
to stderr, with a syslog priority prefix (`<5>` notice, `<3>` err, which systemd strips and
records as the entry's priority). The unit sets `LogLevelMax=notice`, so anything written
at info level is dropped by journald as a second barrier. A line that carries what was
dictated, or a window title, is logged with `private=True` and never leaves the file. Which
lines are start, stop or error lines is decided by `journal_priority` from their text, so the
call sites keep their wording.

LW_LOG_STDERR=1 mirrors every full line (private ones included) to stderr for a run in a
terminal.
"""

import fcntl
import os
import re
import sys
import threading
import time
import traceback

from . import paths

MAX_BYTES = 5 * 1024 * 1024          # per file: the log and its one rotated predecessor
LOCK_WAIT_SECS = 0.25
LOCK_SUFFIX = ".lock"
ROTATED_SUFFIX = ".1"

PRIORITY_ERR, PRIORITY_NOTICE = 3, 5

_ERROR = re.compile(r"\b(?:ERROR|FAILED)\b|\b(?:failed|cannot|could not|unhandled|uncaught)\b|\bnot installed\b")
_STARTED_OR_STOPPED = re.compile(
    r"daemon: (?:starting|shutting down|stopped|received|another daemon)|loaded \(|ui: listening|gtk: (?:starting|stopping)")


def journal_priority(text):
    """Syslog priority that a line is mirrored to the journal with, None for a line that stays in the file."""
    if _ERROR.search(text):
        return PRIORITY_ERR
    if _STARTED_OR_STOPPED.match(text):
        return PRIORITY_NOTICE
    return None


def _one_line(msg) -> str:
    return str(msg).replace("\r\n", " ").replace("\r", " ").replace("\n", " ")


def _lock(path):
    """The lock file descriptor, locked; None when it could not be taken in time."""
    try:
        fd = os.open(path + LOCK_SUFFIX, os.O_RDWR | os.O_CREAT, 0o600)
    except OSError:
        return None
    end = time.monotonic() + LOCK_WAIT_SECS
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except OSError:
            if time.monotonic() >= end:
                os.close(fd)
                return None
            time.sleep(0.001)


def _trim_to_tail(path, keep) -> None:
    """Shrink an oversized file (a log written before rotation existed) to its last `keep` bytes,
    from a line start."""
    size = os.stat(path).st_size
    if size <= keep:
        return
    with open(path, "rb") as f:
        f.seek(size - keep)
        tail = f.read(keep)
    newline = tail.find(b"\n")
    tail = tail[newline + 1:] if newline >= 0 else tail
    temp = path + ".tmp"
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, tail)
    finally:
        os.close(fd)
    os.replace(temp, path)


def _rotate_if_full(path, incoming) -> None:
    try:
        size = os.stat(path).st_size
    except OSError:
        return
    if size == 0 or size + incoming <= MAX_BYTES:
        return
    os.replace(path, path + ROTATED_SUFFIX)       # atomic; the previous rotated file is gone
    try:
        _trim_to_tail(path + ROTATED_SUFFIX, MAX_BYTES)
    except OSError:
        pass


def _append(path, data: bytes) -> None:
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    lock = _lock(path)
    try:
        if lock is not None:
            _rotate_if_full(path, len(data))
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            try:
                if os.fstat(fd).st_mode & 0o077:
                    os.fchmod(fd, 0o600)
            except OSError:
                pass
            os.write(fd, data)  # one write call: concurrent lines do not interleave
        finally:
            os.close(fd)
    finally:
        if lock is not None:
            os.close(lock)      # closing releases the flock


def _to_file(text: str) -> None:
    line = f"[{time.strftime('%H:%M:%S')}] {text}\n"
    try:
        _append(str(paths.log_file()), line.encode("utf-8", "replace"))
    except OSError:
        pass


def _foreground() -> bool:
    return os.environ.get("LW_LOG_STDERR", "") in ("1", "on", "true")


def log(msg, *, private=False) -> None:
    """Append one line to the log file. `private=True` marks a line that carries dictated text or a
    window title: it is written to the file only, whatever the environment."""
    text = _one_line(msg)
    _to_file(text)
    try:
        if _foreground():
            sys.stderr.write(f"[{time.strftime('%H:%M:%S')}] {text}\n")
        elif os.environ.get("JOURNAL_STREAM") and not private:
            priority = journal_priority(text)
            if priority is not None:
                sys.stderr.write(f"<{priority}>{text}\n")
    except (OSError, ValueError, AttributeError):
        pass


# ---------------------------------------------------------------- uncaught exceptions

def _report_uncaught(kind, value, tb, where) -> None:
    """The file gets one line; stderr gets the traceback, every line at err priority under journald so
    that the unit's `LogLevelMax=notice` keeps it."""
    lines = "".join(traceback.format_exception(kind, value, tb)).rstrip().splitlines()
    _to_file(f"{where}: uncaught exception - " + " | ".join(line.strip() for line in lines if line.strip()))
    try:
        if os.environ.get("JOURNAL_STREAM") and not _foreground():
            sys.stderr.write("".join(f"<{PRIORITY_ERR}>{line}\n" for line in lines))
        else:
            sys.stderr.write("\n".join(lines) + "\n")
    except (OSError, ValueError, AttributeError):
        pass


def install_excepthooks() -> None:
    """Route uncaught exceptions of the main thread and of threads through `_report_uncaught`, once."""
    if getattr(sys.excepthook, "lw_hook", False):
        return

    def main_hook(kind, value, tb):
        _report_uncaught(kind, value, tb, "daemon")

    def thread_hook(args):
        if args.exc_type is SystemExit:
            return
        _report_uncaught(args.exc_type, args.exc_value, args.exc_traceback,
                         f"thread {args.thread.name if args.thread else '?'}")

    main_hook.lw_hook = True
    sys.excepthook = main_hook
    threading.excepthook = thread_hook
