"""Filesystem locations (ARCHITECTURE 4.3).

Three environment variables redirect the directories, which is how every test
keeps away from the owner's real settings, archive and log:

  LW_HOME         replaces ~/.local-whisper (settings, recent.json, voice-archive/)
  LW_STATE_DIR    replaces ~/.local/state/local-whisper (holds whisper-dictate.log)
  LW_RUNTIME_DIR  replaces $XDG_RUNTIME_DIR as the base of the socket and scratch
                  directories: <base>/local-whisper/ui.sock, <base>/whisper-dictate/
  LW_WAKE_VENV    replaces <LW_HOME>/wake-venv, the environment of the voice-trigger listener

The functions resolve the environment at call time. The upper-case names
(LW_HOME, STATE_DIR, RUNTIME_DIR, ARCHIVE_DIR, LOG_FILE, SOCKET_PATH,
SCRATCH_DIR) are module attributes computed on access through __getattr__, so
they never go stale when a test changes the environment.
"""

import os
import tempfile
from pathlib import Path

LOG_NAME = "whisper-dictate.log"


def _env(name):
    value = os.environ.get(name)
    return value if value else None


def lw_home() -> Path:
    """Settings directory (`~/.local-whisper` unless LW_HOME is set)."""
    return Path(os.path.abspath(os.path.expanduser(_env("LW_HOME") or "~/.local-whisper")))


def state_dir() -> Path:
    """Directory that holds the debug log."""
    return Path(os.path.abspath(os.path.expanduser(_env("LW_STATE_DIR") or "~/.local/state/local-whisper")))


def runtime_dir() -> Path:
    """Base of the volatile directories: LW_RUNTIME_DIR, else XDG_RUNTIME_DIR,
    else /run/user/<uid>, else a per-user directory under the system temp dir."""
    configured = _env("LW_RUNTIME_DIR") or _env("XDG_RUNTIME_DIR")
    if configured:
        return Path(os.path.abspath(os.path.expanduser(configured)))
    run_user = Path("/run/user") / str(os.getuid())
    if run_user.is_dir():
        return run_user
    return Path(tempfile.gettempdir()) / f"local-whisper-run-{os.getuid()}"


def archive_dir() -> Path:
    """Permanent audio archive; nothing in the program ever deletes from it."""
    return lw_home() / "voice-archive"


def wake_venv() -> Path:
    """The voice-trigger listener's virtual environment, built by `tools/wake-setup.sh`."""
    configured = _env("LW_WAKE_VENV")
    if configured:
        return Path(os.path.abspath(os.path.expanduser(configured)))
    return lw_home() / "wake-venv"


def wake_python() -> Path:
    return wake_venv() / "bin" / "python"


def log_file() -> Path:
    return state_dir() / LOG_NAME


def socket_dir() -> Path:
    """Directory of the UI socket; ensure_dirs() makes it mode 0700."""
    return runtime_dir() / "local-whisper"


def socket_path() -> Path:
    return socket_dir() / "ui.sock"


def scratch_dir() -> Path:
    """Concat files and request payloads (the Mac's $TMPDIR/whisper-dictate)."""
    return runtime_dir() / "whisper-dictate"


_CONSTANTS = {
    "LW_HOME": lw_home,
    "STATE_DIR": state_dir,
    "RUNTIME_DIR": runtime_dir,
    "ARCHIVE_DIR": archive_dir,
    "LOG_FILE": log_file,
    "SOCKET_PATH": socket_path,
    "SCRATCH_DIR": scratch_dir,
}


def __getattr__(name):
    resolver = _CONSTANTS.get(name)
    if resolver is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return resolver()


def __dir__():
    return sorted(list(globals()) + list(_CONSTANTS))


def ensure_dir(path, mode=0o700) -> Path:
    """Create a directory (and parents) when missing; an existing one is left alone."""
    path = Path(path)
    os.makedirs(path, mode=mode, exist_ok=True)
    return path


def ensure_dirs() -> None:
    """Create every directory the daemon writes into (SPEC 13.1). The socket
    directory is forced to 0700 because that is its access control."""
    ensure_dir(lw_home())
    ensure_dir(archive_dir())
    ensure_dir(state_dir())
    sock = ensure_dir(socket_dir())
    os.chmod(sock, 0o700)
    ensure_dir(scratch_dir())
