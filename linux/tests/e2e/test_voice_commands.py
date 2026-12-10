"""L2 voice commands (marker `server`): the shipped example actions file, copied to
`LW_HOME/actions.py`, against the real bare whisper server on 127.0.0.1:8003. The recordings go
through the real recorder process, pipeline and provider chain; the hooks run in their worker
thread; the text goes to the in-memory sink of the feed harness, notifications to a list. Nothing
is typed, no application is started, and HOME is the temporary directory the conftest sets, so
the notes file lands there.

Port 8002 is the owner's archive proxy and is never used.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from localwhisper import paths

pytestmark = pytest.mark.server

LINUX = Path(__file__).resolve().parents[2]
AUDIO = LINUX / "tests" / "audio"
EXAMPLE = LINUX / "localwhisper" / "data" / "actions.example.py"
PROVIDER = "whispercpp:http://127.0.0.1:8003/inference"
TIMEOUT = 120


def run_cli(*args):
    env = dict(os.environ, PYTHONPATH=str(LINUX))
    return subprocess.run([sys.executable, "-m", "localwhisper.cli", *args], cwd=LINUX, env=env,
                          capture_output=True, text=True, timeout=TIMEOUT)


def feed(name):
    proc = run_cli("feed", str(AUDIO / f"{name}.wav"), "--lang", "en", "--provider", PROVIDER, "--speed", "50")
    assert proc.returncode == 0, proc.stderr + proc.stdout
    lines = proc.stdout.strip().splitlines()
    assert len(lines) == 1, proc.stdout
    return json.loads(lines[0])


@pytest.fixture
def example_actions():
    target = paths.lw_home() / "actions.py"
    target.write_text(EXAMPLE.read_text(encoding="utf-8"), encoding="utf-8")
    return target


def notes_file():
    return Path(os.environ["HOME"]) / "whisper_notes.md"


def test_a_voice_command_note_is_saved_to_the_notes_file_and_nothing_is_inserted(example_actions):
    result = feed("en_voice_note")
    assert result["text"].lower().startswith("voice command note")
    assert result["inserted"] is False and result["mode"] == "paste"
    assert notes_file().read_text(encoding="utf-8") == "- by coffee\n"
    assert "Note saved: by coffee" in result["notifications"]
    assert result["sounds"][-1] == "Glass"
    assert run_cli("last-insert").returncode == 1                             # the memory sink stayed empty
    log = paths.log_file().read_text(encoding="utf-8")
    assert "actions: enabled" in log and f"actions: loaded {example_actions}" in log
    assert "action: command [" in log and "final: insertion disabled by action hooks" in log
    assert "actions:" not in log.replace("actions: enabled", "").replace(f"actions: loaded {example_actions}", "")


def test_voice_command_cancel_discards_the_dictation_and_raises_the_notification(example_actions):
    result = feed("en_voice_cancel")
    assert result["inserted"] is False
    assert "Dictation discarded" in result["notifications"]
    assert run_cli("last-insert").returncode == 1
    assert not notes_file().exists()


def test_a_note_then_a_cancel_in_the_same_settings_directory_keep_the_hooks_working(example_actions):
    assert feed("en_voice_note")["inserted"] is False
    assert feed("en_voice_cancel")["notifications"].count("Dictation discarded") == 1
    assert notes_file().read_text(encoding="utf-8") == "- by coffee\n"


def test_without_an_actions_file_the_same_recording_is_inserted_as_text():
    result = feed("en_voice_note")
    assert result["inserted"] is True and "voice command note" in result["text"].lower()
    assert not notes_file().exists() and "actions: disabled" in paths.log_file().read_text(encoding="utf-8")
