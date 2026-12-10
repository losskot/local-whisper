"""The voice trigger with the real openWakeWord model (marker `wake`, PLAN T19).

Skipped unless LW_TEST_WAKE_VENV names a venv built by `tools/wake-setup.sh` (point LW_WAKE_VENV at a
scratch directory when building it; these tests never look at `~/.local-whisper/wake-venv`). The
microphone is never opened: audio comes from WAV files through the recorder's `file:` source.

What is asserted is what holds for any model that loads and runs: scores exist for every frame and lie
in [0, 1], the existing speech and silence files in tests/audio never reach the threshold, and the
gated chain (recorder in raw mode -> pipe -> listener -> socket) agrees with the ungated scores of the
same file. Whether a synthetic "hey mycroft" reaches 0.95 is reported, not required: the numbers are
printed (`pytest -s`) and collected in the PLAN T19 report.

LW_TEST_WAKE_CLIPS may name a directory of extra WAV clips (16 kHz mono); every one is scored with
every word and printed.
"""

import asyncio
import json
import os
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from localwhisper import config, paths
from localwhisper.wake import WakePipeline, WakeTimings, child_env, default_commands
from tests.conftest import wake_venv_python
from tests.unit.mockhttp import MockServer
from tests.unit.test_daemon import point_at, running, says
from tests.unit.test_wake_listener import FakeDaemon
from tests.unit.uiwire import log_text, until

pytestmark = pytest.mark.wake

LINUX = Path(__file__).resolve().parents[2]
AUDIO = LINUX / "tests" / "audio"
WORDS = config.WAKE_WORDS
THRESHOLD = 0.95
PHRASES = {"hey_mycroft": AUDIO / "en_hey_mycroft.wav", "hey_jarvis": AUDIO / "en_hey_jarvis.wav"}
SPEECH = AUDIO / "en_speech_then_silence.wav"


@pytest.fixture(autouse=True)
def no_tools_on_path(tmp_path, monkeypatch):
    """No pw-dump, gdbus or notify-send of this machine is reachable by name."""
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))


def venv_python():
    python = wake_venv_python()
    assert python is not None
    return str(python)


def score_file(wav, word):
    """The listener's own `--score-file` mode in the venv: the model scores every frame, no gate."""
    env = dict(os.environ, PYTHONPATH=str(LINUX))
    done = subprocess.run([venv_python(), "-m", "localwhisper.wake_listener", "--model", word, "--score-file", str(wav),
                           "--json"], capture_output=True, text=True, env=env, timeout=300, cwd=tempfile.gettempdir())
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout.strip().splitlines()[-1])


def score_all(wavs, words=WORDS):
    jobs = [(wav, word) for wav in wavs for word in words]
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(lambda job: score_file(*job), jobs))
    return {(wav.name, word): result for (wav, word), result in zip(jobs, results)}


def other_audio():
    return sorted(p for p in AUDIO.glob("*.wav") if p not in PHRASES.values())


# ================================================================ the model

def test_every_word_loads_on_the_onnx_backend_and_scores_a_clip_in_range():
    table = score_all([PHRASES["hey_mycroft"], PHRASES["hey_jarvis"]])
    print()
    print("%-22s %-14s %7s %6s %s" % ("clip", "word", "peak", "frames", "frames >= 0.95"))
    for (name, word), result in sorted(table.items()):
        print("%-22s %-14s %7.3f %6d %d" % (name, word, result["peak"], result["frames"], result["over_threshold"]))
        assert result["frames"] == len(result["scores"]) > 40
        assert all(0.0 <= s <= 1.0 for s in result["scores"])
        assert result["word"] == word and result["threshold"] == THRESHOLD


def test_the_existing_audio_never_triggers_any_word():
    table = score_all(other_audio())
    print()
    for (name, word), result in sorted(table.items()):
        print("%-26s %-14s peak %.3f" % (name, word, result["peak"]))
        assert all(0.0 <= s <= 1.0 for s in result["scores"])
        assert result["over_threshold"] == 0, f"{name} would have triggered {word}"
    assert len({name for name, _ in table}) == len(other_audio()) >= 8


def test_extra_clips_from_the_environment_are_scored_and_reported():
    clips = os.environ.get("LW_TEST_WAKE_CLIPS")
    if not clips or not Path(clips).is_dir():
        pytest.skip("LW_TEST_WAKE_CLIPS is not set")
    wavs = sorted(Path(clips).glob("*.wav"))
    table = score_all(wavs)
    print()
    print("%-52s" % "clip" + "".join("%-22s" % w for w in WORDS))
    for wav in wavs:
        print("%-52s" % wav.name + "".join("%-22s" % ("peak %.3f over %d" % (table[wav.name, w]["peak"],
                                                                           table[wav.name, w]["over_threshold"]))
                                           for w in WORDS))
        assert all(0.0 <= s <= 1.0 for w in WORDS for s in table[wav.name, w]["scores"])


def score_table(*args, extra_env=None):
    env = dict(os.environ, LW_WAKE_VENV=os.environ["LW_TEST_WAKE_VENV"], LW_HOME=tempfile.mkdtemp(prefix="lwhome-"),
               PATH="/usr/bin:/bin")                                  # the script needs awk, date, mktemp; no pw-dump is used
    env.update(extra_env or {})
    done = subprocess.run(["/bin/bash", str(LINUX / "tools" / "wake-score.sh"), *args], capture_output=True, text=True, env=env,
                          timeout=300)
    assert done.returncode == 0, done.stderr
    rows = {}
    for line in done.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 4 and parts[0] == "hey" and parts[1] in ("mycroft", "jarvis", "rhasspy"):
            rows["hey_" + parts[1]] = (float(parts[2]), int(parts[3]), " ".join(parts[4:]))
    return rows


def test_the_score_script_prints_a_row_per_word_for_a_file_and_for_a_recording(tmp_path):
    rows = score_table(str(PHRASES["hey_mycroft"]))
    assert sorted(rows) == sorted(WORDS)
    assert all(0.0 <= peak <= 1.0 for peak, _over, _verdict in rows.values())
    print("\nwake-score.sh on en_hey_mycroft.wav:", rows)
    # the recording branch, with a file standing in for the microphone (the raw recorder feeds the scorer)
    rows = score_table("6", extra_env={"LW_RECORD_SOURCE": f"file:{PHRASES['hey_jarvis']}"})
    assert sorted(rows) == sorted(WORDS) and all(0.0 <= peak <= 1.0 for peak, _o, _v in rows.values())
    print("wake-score.sh recording of en_hey_jarvis.wav:", rows)


# ================================================================ the chain with the real model

async def run_pipeline(wav, word, sock):
    """recorder (raw, file source) | the real listener, as the daemon runs them; returns the triggers the
    fake daemon received and the stderr lines of the pipeline."""
    recorder, listener = default_commands(word, None, socket_path=sock, python=venv_python())
    lines = []
    pipeline = WakePipeline(recorder + ["--source", f"file:{wav}", "--speed", "50"], listener, env=child_env(),
                            log_line=lambda prefix, text: lines.append(prefix + text), peer_grace=1.0)
    await pipeline.start()
    await asyncio.wait_for(pipeline.wait(), 120)
    return pipeline, lines


def triggers_of(daemon):
    return [m for m in daemon.received if m.get("method") == "wake.trigger"]


@pytest.fixture
def fake_daemon():
    directory = Path(tempfile.mkdtemp(prefix="lwwake-"))
    daemon = FakeDaemon(directory / "ui.sock")
    yield daemon
    daemon.close()
    for p in directory.iterdir():
        p.unlink()
    directory.rmdir()


@pytest.mark.parametrize("word", ["hey_mycroft", "hey_jarvis"])
def test_the_gated_chain_triggers_exactly_when_the_ungated_scores_say_so(run, fake_daemon, word):
    async def body():
        wav = PHRASES[word]
        peak = score_file(wav, word)["peak"]
        pipeline, lines = await run_pipeline(wav, word, fake_daemon.path)
        await asyncio.sleep(0.3)
        got = triggers_of(fake_daemon)
        print(f"\n{word}: ungated peak {peak:.3f}, triggers delivered {len(got)}; listener said: {lines}")
        assert pipeline.codes[1] == 0                                  # the listener ended on the end of the stream
        expected = 1 if peak >= THRESHOLD else 0
        assert len(got) == expected                                    # the gate and the pre-roll lose nothing
        if got:
            assert got[0]["params"]["word"] == word and 0.95 <= got[0]["params"]["score"] <= 1.0
    run(body(), timeout=240)


def test_another_word_does_not_trigger_the_armed_one(run, fake_daemon):
    async def body():
        pipeline, lines = await run_pipeline(PHRASES["hey_jarvis"], "hey_mycroft", fake_daemon.path)
        await asyncio.sleep(0.3)
        assert triggers_of(fake_daemon) == []
        assert not any("DETECTED" in line for line in lines)
    run(body(), timeout=240)


@pytest.mark.parametrize("name", ["en_hello", "en_long_70s", "silence_noise_5s", "ru_hello"])
def test_speech_and_silence_through_the_chain_trigger_nothing(run, fake_daemon, name):
    async def body():
        pipeline, lines = await run_pipeline(AUDIO / f"{name}.wav", "hey_mycroft", fake_daemon.path)
        await asyncio.sleep(0.3)
        assert triggers_of(fake_daemon) == [] and pipeline.codes[1] == 0
    run(body(), timeout=240)


# ================================================================ in the daemon

def test_the_daemon_starts_a_dictation_when_the_real_model_hears_the_phrase(run, monkeypatch, tmp_path):
    """The venv at LW_TEST_WAKE_VENV stands in for ~/.local-whisper/wake-venv; the recorder of the voice
    trigger replays the clip, the daemon's own recorder replays a speech file."""
    async def body():
        monkeypatch.setenv("LW_WAKE_VENV", os.environ["LW_TEST_WAKE_VENV"])
        wav = PHRASES["hey_mycroft"]
        peak = score_file(wav, "hey_mycroft")["peak"]
        config.set_wake_enabled(True)

        def commands(word, device):
            recorder, listener = default_commands(word, device, socket_path=paths.socket_path(), python=paths.wake_python())
            return recorder + ["--source", f"file:{wav}", "--speed", "10"], listener

        options = {"commands": commands, "power_probe": lambda: True, "screen_probe": _lit,
                   "timings": WakeTimings(watch_poll_secs=0.05, lead_secs=30, silence_secs=0.4, max_secs=60,
                                          term_grace_secs=1.0, gate_poll_secs=60.0)}
        with MockServer(default=says("hello")) as srv:
            point_at(srv)
            async with running(wake_options=options, wav=SPEECH, speed=4) as d:
                if peak >= THRESHOLD:
                    await until(lambda: d.memory.inserts, timeout=60)
                    assert d.memory.inserts[0][0].lower() == "hello"
                    assert log_text().count("wake: detected, starting dictation") == 1
                else:
                    await until(lambda: "wake: listener exited" in log_text(), timeout=60)
                    assert "wake: detected" not in log_text()
                print(f"\ndaemon chain: ungated peak {peak:.3f}; log lines of the voice trigger:")
                print("\n".join(line for line in log_text().splitlines() if "wake:" in line))
    run(body(), timeout=240)


async def _lit():
    return True
