"""`tools/wake-setup.sh` and `tools/wake-score.sh` (PLAN T19), as far as they can be checked without a
network and without a venv: syntax, argument and prerequisite errors, and that a refusal creates nothing.
The scripts themselves are exercised with a real venv by the `wake` tests (test_wake_real.py)."""

import os
import re
import subprocess
from pathlib import Path

import pytest

LINUX = Path(__file__).resolve().parents[2]
SETUP = LINUX / "tools" / "wake-setup.sh"
SCORE = LINUX / "tools" / "wake-score.sh"


def run_script(script, *args, env=None):
    base = {"PATH": os.environ["PATH"], "HOME": os.environ["HOME"]}
    base.update(env or {})
    return subprocess.run(["bash", str(script), *args], capture_output=True, text=True, env=base, timeout=60)


@pytest.mark.parametrize("script", [SETUP, SCORE])
def test_the_scripts_are_executable_and_parse(script):
    assert os.access(script, os.X_OK)
    assert subprocess.run(["bash", "-n", str(script)], capture_output=True).returncode == 0


def test_setup_without_the_interpreter_stops_before_creating_anything(tmp_path):
    venv = tmp_path / "somewhere" / "wake-venv"
    done = run_script(SETUP, env={"LW_WAKE_VENV": str(venv), "LW_WAKE_PYTHON": str(tmp_path / "no-python")})
    assert done.returncode == 1 and "not found (set LW_WAKE_PYTHON)" in done.stderr
    assert not venv.exists() and not venv.parent.exists()


def test_setup_puts_the_venv_where_the_daemon_looks(tmp_path):
    text = SETUP.read_text()
    assert 'VENV="${LW_WAKE_VENV:-${LW_HOME:-$HOME/.local-whisper}/wake-venv}"' in text
    from localwhisper import paths
    assert paths.wake_venv() == paths.lw_home() / "wake-venv"            # the same two variables, the same default


def test_setup_installs_openwakeword_without_dependencies_and_last():
    """openWakeWord 0.6.0 requires tflite-runtime on Linux, which has no wheel for current Python: the
    onnx-side requirements are named, openWakeWord goes in with --no-deps after them (the reason is in the
    script header), the onnx backend is the one that is verified, and the three words are the ones the
    daemon offers."""
    text = SETUP.read_text()
    lines = [line for line in text.splitlines() if "pip" in line and "install" in line and not line.startswith("#")]
    assert any("--no-deps openwakeword" in line for line in lines)
    assert lines.index(next(line for line in lines if "--no-deps openwakeword" in line)) == len(lines) - 1
    assert any("onnxruntime" in line and "--no-deps" not in line for line in lines)
    assert 'inference_framework="onnx"' in text
    words = re.search(r'WORDS="([^"]+)"', text).group(1).split()
    from localwhisper import config
    assert tuple(words) == config.WAKE_WORDS


def test_score_without_a_venv_says_what_to_run(tmp_path):
    done = run_script(SCORE, "5", env={"LW_WAKE_VENV": str(tmp_path / "none")})
    assert done.returncode == 1 and "run tools/wake-setup.sh first" in done.stderr


def test_score_refuses_an_argument_that_is_neither_seconds_nor_a_file(tmp_path):
    venv = tmp_path / "venv" / "bin"
    venv.mkdir(parents=True)
    (venv / "python").write_text("#!/bin/sh\n")
    (venv / "python").chmod(0o755)
    done = run_script(SCORE, "abc", env={"LW_WAKE_VENV": str(tmp_path / "venv")})
    assert done.returncode == 1 and "give a number of seconds or a WAV file" in done.stderr
