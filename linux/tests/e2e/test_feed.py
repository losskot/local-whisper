"""L2 WAV feed (marker `server`): `python -m localwhisper.cli feed` against the real bare whisper
server on 127.0.0.1:8003. The audio files go in through the real recorder process (`file:`
source), the real pipeline and provider chain, the overlay model and the in-memory inserter,
and the expected text comes out. No audio hardware, no hotkey, no keystroke, no clipboard.

Port 8002 is the owner's archive proxy and is never used: every feed names the 8003 server
(`--provider`), and the fallback of a refused provider is the local server of the default
api.json, which is also 8003 (asserted below).
"""

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from localwhisper import config, paths

pytestmark = pytest.mark.server

LINUX = Path(__file__).resolve().parents[2]
AUDIO = LINUX / "tests" / "audio"
URL = "http://127.0.0.1:8003/inference"
PROVIDER = f"whispercpp:{URL}"
HELLO = "Hello world, this is a test of the local dictation system."
TIMEOUT = 120


def words(text):
    return re.findall(r"[a-z0-9']+", text.lower().replace("’", "'"))


def word_error_rate(reference, hypothesis):
    """Levenshtein distance over words (lower case, punctuation dropped) divided by the
    number of reference words."""
    ref, hyp = words(reference), words(hypothesis)
    row = list(range(len(hyp) + 1))
    for i, ref_word in enumerate(ref, 1):
        diagonal, row[0] = row[0], i
        for j, hyp_word in enumerate(hyp, 1):
            diagonal, row[j] = row[j], min(row[j] + 1, row[j - 1] + 1, diagonal + (ref_word != hyp_word))
    return row[len(hyp)] / len(ref)


def run_cli(*args):
    env = dict(os.environ, PYTHONPATH=str(LINUX))
    return subprocess.run([sys.executable, "-m", "localwhisper.cli", *args], cwd=LINUX, env=env,
                          capture_output=True, text=True, timeout=TIMEOUT)


def feed(name, lang="en", provider=PROVIDER, *extra):
    proc = run_cli("feed", str(AUDIO / f"{name}.wav"), "--lang", lang, "--provider", provider, "--speed", "50", *extra)
    assert proc.returncode == 0, proc.stderr + proc.stdout
    lines = proc.stdout.strip().splitlines()
    assert len(lines) == 1, proc.stdout                              # one JSON line
    return json.loads(lines[0])


def log_text():
    return paths.log_file().read_text(encoding="utf-8")


def archive_dirs():
    return sorted(p for p in paths.archive_dir().iterdir() if p.is_dir())


def assert_one_health_line_and_one_archive_directory():
    assert log_text().count("recording: captured") == 1
    assert len(archive_dirs()) == 1


def test_word_error_rate_counts_substitutions_insertions_and_deletions():
    assert word_error_rate("a b c d", "a b c d") == 0
    assert word_error_rate("a b c d", "a x c d") == 0.25
    assert word_error_rate("a b c d", "a b d") == 0.25
    assert word_error_rate("a b c d", "a b c d e") == 0.25
    assert word_error_rate("Hello, World!", "hello world") == 0
    assert words("The meeting is at 9.30.") == ["the", "meeting", "is", "at", "9", "30"]


def test_the_default_api_json_names_the_bare_server_for_the_local_fallback_and_not_the_proxy():
    assert config.load_api_config()["local"]["server_url"] == URL


def test_english_hello_is_inserted_as_one_segment():
    result = feed("en_hello")
    assert result["text"] == HELLO and result["inserted"] is True and result["segments"] == 1
    assert result["target_ok"] is True and result["lang"] == "en"
    assert result["overlay"][-1] == HELLO + " [EN]" and result["overlay"][:4] == ["Listening...", "...", "... 1/10", ""]
    assert result["sounds"][-1] == "Glass"
    assert_one_health_line_and_one_archive_directory()
    assert run_cli("last-insert").stdout == HELLO + "\n"


def test_russian_hello_contains_the_expected_words():
    result = feed("ru_hello", "ru")
    assert "проверка системы локальной диктовки" in result["text"] and result["inserted"] is True
    assert result["overlay"][-1].endswith(" [RU]")
    assert_one_health_line_and_one_archive_directory()


def test_ukrainian_hello_contains_the_expected_words():
    result = feed("uk_hello", "uk")
    assert "перевірка системи локальної диктовки" in result["text"] and result["inserted"] is True
    assert_one_health_line_and_one_archive_directory()


def test_five_seconds_of_silence_insert_nothing():
    result = feed("silence_5s")
    assert result["text"] == "" and result["inserted"] is False and result["segments"] == 1
    assert "Glass" not in result["sounds"] and result["overlay"][-1] == "Transcribing... (1 left)"
    assert_one_health_line_and_one_archive_directory()
    assert run_cli("last-insert").returncode == 1


def test_fillers_are_removed_with_the_upstream_quirks():
    result = feed("en_filler")
    assert result["text"] == ", so I think, , we should ship it on Friday." and result["inserted"] is True
    assert_one_health_line_and_one_archive_directory()


def test_a_seventy_second_recording_is_split_into_segments_and_stays_under_five_percent_word_errors():
    result = feed("en_long_70s")
    assert result["segments"] >= 2 and result["inserted"] is True
    reference = (AUDIO / "en_long_70s.txt").read_text(encoding="utf-8")
    assert word_error_rate(reference, result["text"]) <= 0.05
    assert "Transcribing... (2 left)" in result["overlay"]
    assert_one_health_line_and_one_archive_directory()


def test_the_voice_note_recording_is_two_chunks_accepted_and_inserted():
    result = feed("en_voice_note")
    assert result["inserted"] is True and "voice command note" in result["text"].lower()
    (directory,) = archive_dirs()
    assert sorted(p.name for p in directory.glob("chunk_*.wav")) == ["chunk_000.wav", "chunk_001.wav"]
    assert "total chunks=2" in log_text() and "seg 1 accepted:" in log_text()


def test_a_refused_first_provider_falls_to_the_local_server_and_still_returns_the_text():
    result = feed("en_hello", provider="whispercpp:http://127.0.0.1:9/inference")
    assert result["text"] == HELLO and result["inserted"] is True
    assert "pipeline: gen 1 seg 1 lan failed: connection refused - using local" in log_text()
    assert_one_health_line_and_one_archive_directory()


def test_feeds_accumulate_one_health_line_and_one_archive_directory_each_and_never_delete():
    for name in ("en_hello", "silence_5s", "en_voice_note"):
        feed(name)
    assert log_text().count("recording: captured") == 3 and len(archive_dirs()) == 3
    assert not any(p.name.startswith("recovered") for p in paths.archive_dir().iterdir())
