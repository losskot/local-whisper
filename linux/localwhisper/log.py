"""One-line-per-event debug log: `[HH:MM:SS] message` (SPEC 2, M:179-185).

The file is opened and appended per line, so `tail -f` and `grep` keep working
and nothing is held open between events. Logging never raises: a failure to
write must not break a dictation.

Mirror to the journal: systemd sets JOURNAL_STREAM for a service whose stderr
goes to journald, and then each message is also written to stderr (journald adds
its own timestamp). LW_LOG_STDERR=1 mirrors the full line to stderr for
foreground runs.
"""

import os
import sys
import time

from . import paths


def _one_line(msg) -> str:
    return str(msg).replace("\r\n", " ").replace("\r", " ").replace("\n", " ")


def _append(path, data: bytes) -> None:
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(fd, data)  # one write call: concurrent lines do not interleave
    finally:
        os.close(fd)


def log(msg) -> None:
    text = _one_line(msg)
    line = f"[{time.strftime('%H:%M:%S')}] {text}\n"
    try:
        _append(paths.log_file(), line.encode("utf-8", "replace"))
    except OSError:
        pass
    try:
        if os.environ.get("LW_LOG_STDERR", "") in ("1", "on", "true"):
            sys.stderr.write(line)
        elif os.environ.get("JOURNAL_STREAM"):
            sys.stderr.write(text + "\n")
    except (OSError, ValueError, AttributeError):
        pass
