"""Log rotation, permissions and the journal policy of `localwhisper.log` (O6 of the M2 report).

Rotation runs with a shrunken `MAX_BYTES`; the concurrent writers are real processes (the daemon and
the CLI both log), each a `python -c` child that imports the package from this checkout. Nothing here
touches the owner's log: conftest points LW_STATE_DIR at a temporary directory.
"""

import asyncio
import fcntl
import os
import re
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from localwhisper import log as lwlog
from localwhisper import paths
from tests.unit.test_pipeline import FakeProvider, Harness, until

LINUX = Path(__file__).resolve().parents[2]
UNIT = LINUX / "systemd" / "local-whisper.service"
LINE = re.compile(r"^\[\d\d:\d\d:\d\d\] (w\d+) line (\d+) ")


def files():
    """Names in the state directory."""
    return sorted(p.name for p in paths.state_dir().iterdir())


def mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


@pytest.fixture
def small(monkeypatch):
    monkeypatch.setattr(lwlog, "MAX_BYTES", 2000)


# ---------------------------------------------------------------- rotation

def test_the_log_rotates_to_one_older_file_and_each_file_stays_within_the_limit(small):
    for n in range(200):
        lwlog.log(f"w0 line {n} " + "x" * 40)
    log = paths.log_file()
    older = Path(str(log) + ".1")
    assert files() == ["whisper-dictate.log", "whisper-dictate.log.1", "whisper-dictate.log.lock"]
    assert 0 < log.stat().st_size <= 2000 and 1800 < older.stat().st_size <= 2000
    numbers = [int(LINE.match(line).group(2)) for p in (older, log) for line in p.read_text().splitlines()]
    assert numbers == list(range(numbers[0], 200)), "the retained lines are the newest ones, in order, none torn"


def test_rotation_replaces_the_older_file_and_never_leaves_a_third(small):
    for n in range(1000):
        lwlog.log(f"w0 line {n} " + "y" * 60)
    assert files() == ["whisper-dictate.log", "whisper-dictate.log.1", "whisper-dictate.log.lock"]
    assert "line 999 " in paths.log_file().read_text()
    assert "line 0 " not in Path(str(paths.log_file()) + ".1").read_text()


def test_a_line_is_never_split_across_the_rotation_and_a_line_over_the_limit_still_lands(small):
    lwlog.log("w0 line 0 " + "a" * 1900)
    lwlog.log("w0 line 1 " + "b" * 1900)                    # does not fit next to line 0: it opens a new file
    older = Path(str(paths.log_file()) + ".1")
    assert older.read_text().count("\n") == 1 and paths.log_file().read_text().count("\n") == 1
    lwlog.log("w0 line 2 " + "c" * 5000)                    # larger than the limit by itself: kept whole, alone in its file
    assert paths.log_file().read_text().count("\n") == 1 and "c" * 5000 in paths.log_file().read_text()


def test_the_directory_is_created_0700_and_the_files_0600_whatever_the_umask(monkeypatch, tmp_path, small):
    monkeypatch.setenv("LW_STATE_DIR", str(tmp_path / "fresh" / "state"))
    old = os.umask(0)
    try:
        for n in range(60):
            lwlog.log(f"w0 line {n} " + "z" * 50)
    finally:
        os.umask(old)
    state = paths.state_dir()
    assert mode(state) == 0o700
    assert {p.name: mode(p) for p in state.iterdir()} == {
        "whisper-dictate.log": 0o600, "whisper-dictate.log.1": 0o600, "whisper-dictate.log.lock": 0o600}


def test_an_existing_log_with_open_permissions_is_closed_to_0600():
    path = paths.log_file()
    path.write_text("[00:00:00] from an older version\n")
    os.chmod(path, 0o644)
    lwlog.log("w0 line 0 now")
    assert mode(path) == 0o600


def test_a_log_that_is_over_the_limit_from_before_rotation_existed_is_cut_to_its_last_lines(small):
    path = paths.log_file()
    path.write_text("".join(f"[00:00:00] w9 line {n} {'o' * 30}\n" for n in range(500)))      # about 20 kB
    lwlog.log("w0 line 0 first new line")
    older = Path(str(path) + ".1")
    kept = older.read_text().splitlines()
    assert 0 < older.stat().st_size <= 2000 and kept[-1].startswith("[00:00:00] w9 line 499 ")
    assert all(line.startswith("[00:00:00] w9 line ") for line in kept), "the cut starts at a line boundary"
    assert path.read_text().endswith("first new line\n")


def test_a_lock_that_stays_busy_does_not_stall_or_lose_the_line(monkeypatch, small):
    monkeypatch.setattr(lwlog, "LOCK_WAIT_SECS", 0.05)
    lwlog.log("w0 line 0 before")
    holder = os.open(str(paths.log_file()) + ".lock", os.O_RDWR)
    fcntl.flock(holder, fcntl.LOCK_EX)
    try:
        started = time.monotonic()
        lwlog.log("w0 line 1 while the lock is held")
        assert time.monotonic() - started < 1.0
    finally:
        os.close(holder)
    assert "w0 line 1 while the lock is held" in paths.log_file().read_text()


# ---------------------------------------------------------------- concurrent writers

WRITER = """
import sys, time
from localwhisper import log
log.MAX_BYTES = {max_bytes}
name, count, start = sys.argv[1], int(sys.argv[2]), float(sys.argv[3])
while time.time() < start:
    pass
for n in range(count):
    log.log("%s line %d " % (name, n) + "p" * 50)
"""


def test_processes_and_threads_writing_at_once_lose_no_line_and_rotate_without_clobbering(monkeypatch):
    env = {**os.environ, "PYTHONPATH": str(LINUX)}
    count, procs, limit = 1500, 4, 6000
    monkeypatch.setattr(lwlog, "MAX_BYTES", limit)
    start = time.time() + 1.0                                       # every writer starts together
    children = [subprocess.Popen([sys.executable, "-c", WRITER.format(max_bytes=limit), f"w{i}", str(count), str(start)],
                                 env=env, cwd=LINUX) for i in range(1, procs + 1)]

    def in_process():                                               # the daemon's own writes, from this process
        while time.time() < start:
            pass
        for n in range(count):
            lwlog.log(f"w0 line {n} " + "p" * 50)

    thread = threading.Thread(target=in_process)
    thread.start()
    thread.join()
    assert [c.wait(timeout=180) for c in children] == [0] * procs

    log = paths.log_file()
    older = Path(str(log) + ".1")
    assert files() == ["whisper-dictate.log", "whisper-dictate.log.1", "whisper-dictate.log.lock"]
    assert log.stat().st_size <= limit and older.stat().st_size <= limit
    assert older.stat().st_size > limit - 100, "a double rotation would have replaced the full older file with a short one"
    seen = {}
    for p in (older, log):
        for line in p.read_text().splitlines():
            found = LINE.match(line)
            assert found and line.endswith("p" * 50), f"torn or interleaved line: {line!r}"
            seen.setdefault(found.group(1), []).append(int(found.group(2)))
    assert sum(len(v) for v in seen.values()) > 60
    for name, numbers in seen.items():          # what is kept is each writer's newest lines, with none missing in between
        assert numbers == list(range(numbers[0], count)), f"{name}: lines lost in the middle or out of order"


# ---------------------------------------------------------------- the journal

def test_under_journald_only_start_stop_and_error_lines_reach_stderr_with_a_priority(monkeypatch, capsys):
    monkeypatch.setenv("JOURNAL_STREAM", "8:12345")
    lwlog.log("daemon: starting local-whisper 0.1 (pid 4)")
    lwlog.log("pipeline: gen 3 seg 1 complete (done=1/1)")
    lwlog.log("insert: shell failed (ConnectionError: gone) - skipped for 30s")
    lwlog.log("pipeline: gen 3 finalized 1 seg(s): 'hello world'", private=True)
    lwlog.log("daemon: stopped")
    assert capsys.readouterr().err == ("<5>daemon: starting local-whisper 0.1 (pid 4)\n"
                                       "<3>insert: shell failed (ConnectionError: gone) - skipped for 30s\n"
                                       "<5>daemon: stopped\n")
    text = paths.log_file().read_text()
    assert "complete (done=1/1)" in text and "finalized 1 seg(s): 'hello world'" in text, "the file keeps every line"


def test_a_private_line_never_reaches_stderr_even_when_it_looks_like_an_error(monkeypatch, capsys):
    monkeypatch.setenv("JOURNAL_STREAM", "8:12345")
    lwlog.log("action: the user said 'launch failed'", private=True)
    assert capsys.readouterr().err == ""
    assert "launch failed" in paths.log_file().read_text()


def test_a_foreground_run_mirrors_every_line_including_private_ones(monkeypatch, capsys):
    monkeypatch.setenv("LW_LOG_STDERR", "1")
    monkeypatch.setenv("JOURNAL_STREAM", "8:12345")
    lwlog.log("plain line")
    lwlog.log("heard: 'secret words'", private=True)
    err = capsys.readouterr().err.splitlines()
    assert len(err) == 2 and err[0].endswith("] plain line") and err[1].endswith("] heard: 'secret words'")


@pytest.mark.parametrize("text, priority", [
    ("daemon: starting local-whisper 0.1 (pid 4, test hooks on)", 5),
    ("daemon: shutting down", 5), ("daemon: stopped", 5), ("daemon: received SIGTERM", 5),
    ("daemon: another daemon is already running - exiting", 5),
    ("loaded (trigger=Alt_R, lang=en, output=paste, model=medium, mic=default)", 5),
    ("ui: listening on /run/user/1000/local-whisper/ui.sock", 5),
    ("gtk: starting (display :0, caps overlay)", 5), ("gtk: stopping", 5),
    ("daemon: cannot start (OSError: boom)", 3), ("daemon: unhandled error in the event loop: x None", 3),
    ("recording: ERROR - could not start the recorder (OSError: x)", 3),
    ("local: whisper FAILED: no result after 60s - killed", 3),
    ("controller: press failed (ValueError: x)", 3), ("hotkey: cannot open /dev/input/event3 (PermissionError)", 3),
    ("hotkey: python-evdev is not installed - hold-to-talk is off", 3),
    ("pipeline: gen 1 seg 2 complete (done=2/3)", None), ("insert: paste via shell (13 chars, keys 29+47)", None),
    ("ui: shell connected, caps clipboard,keys", None), ("settings: lang = en", None),
    ("recording: start (audio flowing)", None), ("emergency stop", None),
])
def test_journal_priority_of_representative_lines(text, priority):
    assert lwlog.journal_priority(text) == priority


def test_uncaught_exceptions_reach_the_journal_at_err_priority_and_the_file(monkeypatch, capsys):
    saved = sys.excepthook, threading.excepthook
    monkeypatch.setenv("JOURNAL_STREAM", "8:12345")
    try:
        sys.excepthook = sys.__excepthook__
        lwlog.install_excepthooks()
        lwlog.install_excepthooks()                                 # installed once
        try:
            raise ValueError("boom")
        except ValueError:
            sys.excepthook(*sys.exc_info())
        err = capsys.readouterr().err.splitlines()
        assert err[0] == "<3>Traceback (most recent call last):" and err[-1] == "<3>ValueError: boom"
        assert all(line.startswith("<3>") for line in err)
        assert "daemon: uncaught exception - Traceback" in paths.log_file().read_text()
        thread = threading.Thread(target=lambda: 1 / 0, name="lw-test-thread")
        thread.start()
        thread.join()
        assert "<3>ZeroDivisionError: division by zero" in capsys.readouterr().err
        assert "thread lw-test-thread: uncaught exception" in paths.log_file().read_text()
    finally:
        sys.excepthook, threading.excepthook = saved


def test_a_real_daemon_process_under_journald_writes_only_start_and_stop_lines_to_stderr():
    """The daemon as a child (in-memory insertion, no hotkey, no UI): every stderr line carries a
    priority, and a clean run has exactly the start, the listening and the stop lines."""
    env = {**os.environ, "PYTHONPATH": str(LINUX), "JOURNAL_STREAM": "8:99999"}
    proc = subprocess.Popen([sys.executable, "-m", "localwhisper", "--test-hooks", "--no-hotkey"], cwd=LINUX, env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        end = time.monotonic() + 30
        while not paths.socket_path().exists() and proc.poll() is None and time.monotonic() < end:
            time.sleep(0.05)
        assert paths.socket_path().exists(), "the daemon did not start"
        proc.terminate()
        out, err = proc.communicate(timeout=30)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate()
    lines = err.splitlines()
    assert lines and all(line.startswith(("<5>", "<3>")) for line in lines), err
    assert any(line.startswith("<5>daemon: starting local-whisper") for line in lines)
    assert "<5>daemon: stopped" in lines and not any(line.startswith("<3>") for line in lines), err
    assert "hotkey: disabled by --no-hotkey" in paths.log_file().read_text(), "the file has more than the journal"


# ---------------------------------------------------------------- the transcript stays out of the journal

SECRET = "my secret dictation about the quarterly budget"


def test_a_dictation_through_the_pipeline_puts_the_transcript_in_the_file_and_not_on_stderr(monkeypatch, capsys, run):
    """With JOURNAL_STREAM set (the unit's situation) a complete dictation is transcribed, joined and
    handed to the inserter; the words are in the log file and nowhere on stderr."""
    monkeypatch.setenv("JOURNAL_STREAM", "8:12345")

    async def scenario():
        h = Harness(FakeProvider(texts={(1, 1): SECRET}))
        job = h.job(3)
        h.mgr.finalize()
        await until(lambda: h.inserted)
        assert h.inserted[0][0] == SECRET
    run(scenario())
    assert SECRET in paths.log_file().read_text()
    err = capsys.readouterr().err
    assert "quarterly" not in err and "secret" not in err, err


def test_a_rejected_segment_is_private_too(monkeypatch, capsys, run):
    monkeypatch.setenv("JOURNAL_STREAM", "8:12345")

    async def scenario():
        h = Harness(FakeProvider(texts={(1, 1): "Thank you."}))
        h.job(3)
        h.mgr.finalize()
        await asyncio.sleep(0.2)
    run(scenario())
    assert "REJECTED (empty or hallucination): 'Thank you.'" in paths.log_file().read_text()
    assert capsys.readouterr().err == ""


def test_what_a_voice_command_logs_stays_in_the_file_while_its_failures_reach_the_journal(monkeypatch, capsys, lw_dirs, run):
    """`ctx.log("heard " + ctx.text)` is the documented way to trace a hook, so it is private; the
    module's own `keystroke failed` line is not."""
    from tests.unit.test_actions import Rig
    monkeypatch.setenv("JOURNAL_STREAM", "8:12345")

    async def body():
        rig = Rig(lw_dirs, """
            def before_insert(ctx):
                ctx.log("heard " + ctx.text)
                ctx.keystroke(["ctrl"], "nonsense")
        """)
        rig.inserter.keystroke = None                                  # the backend cannot send keys
        try:
            await rig.say("a very private remark")
        finally:
            rig.ctl.shutdown()
    run(body())
    err = capsys.readouterr().err
    assert err == "<3>action: keystroke: the insertion backend cannot send keys\n"
    assert "action: heard a very private remark" in paths.log_file().read_text()


# ---------------------------------------------------------------- the unit

def test_the_unit_drops_info_level_lines_from_the_journal_and_forwards_stderr_to_it():
    text = UNIT.read_text()
    settings = dict(line.split("=", 1) for line in text.splitlines() if "=" in line and not line.lstrip().startswith("#"))
    assert settings["LogLevelMax"] == "notice"
    assert settings.get("StandardError", "journal") == "journal" and settings.get("SyslogLevelPrefix", "yes") == "yes"
