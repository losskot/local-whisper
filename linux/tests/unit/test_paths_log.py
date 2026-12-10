"""Directory resolution, log file behaviour and the `python -m localwhisper` entry point."""

import os
import stat
import subprocess
import sys
from pathlib import Path

from localwhisper import __main__ as entry
from localwhisper import __version__, log, paths

LINUX_DIR = Path(__file__).resolve().parents[2]


def test_env_overrides_resolve_at_call_time(lw_dirs, monkeypatch, tmp_path):
    assert paths.lw_home() == lw_dirs.home
    assert paths.state_dir() == lw_dirs.state
    assert paths.runtime_dir() == lw_dirs.runtime
    assert paths.archive_dir() == lw_dirs.home / "voice-archive"
    assert paths.log_file() == lw_dirs.state / "whisper-dictate.log"
    assert paths.socket_path() == lw_dirs.runtime / "local-whisper" / "ui.sock"
    assert paths.scratch_dir() == lw_dirs.runtime / "whisper-dictate"
    monkeypatch.setenv("LW_HOME", str(tmp_path / "elsewhere"))
    assert paths.lw_home() == tmp_path / "elsewhere"


def test_module_constants_follow_the_environment(lw_dirs, monkeypatch, tmp_path):
    assert paths.LW_HOME == lw_dirs.home
    assert paths.STATE_DIR == lw_dirs.state
    assert paths.RUNTIME_DIR == lw_dirs.runtime
    assert paths.ARCHIVE_DIR == paths.archive_dir()
    assert paths.LOG_FILE == paths.log_file()
    assert paths.SOCKET_PATH == paths.socket_path()
    assert paths.SCRATCH_DIR == paths.scratch_dir()
    monkeypatch.setenv("LW_STATE_DIR", str(tmp_path / "other-state"))
    assert paths.LOG_FILE == tmp_path / "other-state" / "whisper-dictate.log"
    from localwhisper.paths import LW_HOME
    assert LW_HOME == lw_dirs.home


def test_unknown_module_attribute_still_raises():
    try:
        paths.NOT_A_PATH
    except AttributeError:
        pass
    else:
        raise AssertionError("expected AttributeError")


def test_defaults_without_overrides(monkeypatch):
    for name in ("LW_HOME", "LW_STATE_DIR", "LW_RUNTIME_DIR"):
        monkeypatch.delenv(name)
    monkeypatch.setenv("XDG_RUNTIME_DIR", "/run/user/4242")
    home = os.environ["HOME"]
    assert paths.lw_home() == Path(home) / ".local-whisper"
    assert paths.state_dir() == Path(home) / ".local/state/local-whisper"
    assert paths.runtime_dir() == Path("/run/user/4242")
    assert paths.socket_path() == Path("/run/user/4242/local-whisper/ui.sock")
    assert paths.scratch_dir() == Path("/run/user/4242/whisper-dictate")


def test_empty_override_counts_as_unset(monkeypatch):
    monkeypatch.setenv("LW_HOME", "")
    assert paths.lw_home() == Path(os.environ["HOME"]) / ".local-whisper"


def test_ensure_dirs_creates_the_layout_with_a_private_socket_dir(lw_dirs):
    paths.ensure_dirs()
    for d in (paths.lw_home(), paths.archive_dir(), paths.state_dir(), paths.socket_dir(), paths.scratch_dir()):
        assert d.is_dir()
    assert stat.S_IMODE(paths.socket_dir().stat().st_mode) == 0o700
    paths.ensure_dirs()  # idempotent


def test_log_creates_the_state_directory_and_appends(lw_dirs, monkeypatch, tmp_path):
    monkeypatch.setenv("LW_STATE_DIR", str(tmp_path / "a" / "b"))
    log.log("one")
    log.log("two")
    assert (tmp_path / "a" / "b" / "whisper-dictate.log").read_text().count("\n") == 2


def test_log_handles_non_text_and_unencodable_input(lw_dirs):
    log.log(42)
    log.log("lone surrogate \ud800 survives")
    lines = paths.log_file().read_bytes().decode("utf-8").splitlines()
    assert lines[0].endswith("] 42")
    assert "lone surrogate" in lines[1]


def test_log_never_raises_when_the_file_is_unwritable(lw_dirs, monkeypatch, tmp_path):
    blocker = tmp_path / "a-file"
    blocker.write_text("x")
    monkeypatch.setenv("LW_STATE_DIR", str(blocker / "sub"))
    log.log("goes nowhere")


def test_log_mirrors_to_stderr_on_request(lw_dirs, monkeypatch, capsys):
    log.log("quiet by default")
    assert capsys.readouterr().err == ""
    monkeypatch.setenv("LW_LOG_STDERR", "1")
    log.log("foreground line")
    err = capsys.readouterr().err
    assert err.startswith("[") and err.endswith("] foreground line\n")


def test_log_mirrors_message_only_under_journald(lw_dirs, monkeypatch, capsys):
    """The message without the timestamp (journald adds its own), with a syslog priority prefix, and only
    for a start, stop or error line (tests/unit/test_log_rotation.py has the full policy)."""
    monkeypatch.setenv("JOURNAL_STREAM", "8:12345")
    log.log("daemon: stopped")
    log.log("an ordinary line stays in the file")
    assert capsys.readouterr().err == "<5>daemon: stopped\n"
    assert "an ordinary line stays in the file" in paths.log_file().read_text()


def test_version_flag(capsys):
    assert entry.main(["--version"]) == 0
    assert capsys.readouterr().out == f"local-whisper {__version__}\n"


def test_module_runs_as_a_script(lw_dirs):
    done = subprocess.run([sys.executable, "-m", "localwhisper", "--version"], cwd=LINUX_DIR,
                          capture_output=True, text=True, timeout=30)
    assert done.returncode == 0
    assert done.stdout == f"local-whisper {__version__}\n"


def test_without_a_daemon_module_the_entry_point_says_so(capsys, monkeypatch):
    import importlib
    real = importlib.import_module

    def fake(name, *a, **k):
        if name == "localwhisper.daemon":
            raise ModuleNotFoundError("no daemon", name=name)
        return real(name, *a, **k)

    monkeypatch.setattr(importlib, "import_module", fake)
    assert entry.main(["--no-hotkey"]) == 2
    assert "no daemon module" in capsys.readouterr().err
