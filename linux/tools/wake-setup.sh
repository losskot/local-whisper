#!/usr/bin/env bash
# Builds the Python environment of the voice-trigger listener (SPEC 12, port of tools/lw-wake-setup.sh).
#
# The listener is the only part of local-whisper that needs numpy and onnxruntime, so it gets a
# venv of its own at ~/.local-whisper/wake-venv and the daemon itself stays standard library.
# Two places can be redirected: LW_WAKE_VENV names the venv directory outright, LW_HOME replaces
# ~/.local-whisper (the daemon reads the same two variables). LW_WAKE_PYTHON picks the interpreter
# (default python3).
#
# openWakeWord 0.6.0 lists tflite-runtime as a Linux requirement, and tflite-runtime has no wheel
# for current Python versions, so a plain `pip install openwakeword` either fails or quietly picks
# the much older 0.4.0. The listener forces the onnx backend, which needs neither, so openWakeWord
# is installed without its dependencies and the ones the onnx path uses are named here. The
# requirements go in first and openWakeWord last, with --no-warn-conflicts on the first call: pip
# would otherwise end every later call with an "ERROR: pip's dependency resolver" paragraph about
# the tflite-runtime that is deliberately absent. `pip check` reports the same thing; it is expected.
#
# The script creates nothing outside the venv directory and the models inside it. It needs the
# network (PyPI for the packages, GitHub for the pretrained models) and about 400 MB.
set -euo pipefail

VENV="${LW_WAKE_VENV:-${LW_HOME:-$HOME/.local-whisper}/wake-venv}"
PYTHON="${LW_WAKE_PYTHON:-python3}"
WORDS="hey_mycroft hey_jarvis hey_rhasspy"

say() { printf '%s\n' "$*"; }
die() { printf 'error: %s\n' "$1" >&2; exit 1; }

command -v "$PYTHON" >/dev/null 2>&1 || die "$PYTHON not found (set LW_WAKE_PYTHON)"

say "==> creating venv at $VENV"
mkdir -p "$(dirname "$VENV")"
"$PYTHON" -m venv "$VENV" || die "python3 -m venv failed (on Debian and Ubuntu: apt install python3-venv)"

say "==> installing openwakeword and its onnx-side requirements"
"$VENV/bin/pip" install --quiet --upgrade pip
"$VENV/bin/pip" install --quiet --no-warn-conflicts onnxruntime numpy scipy scikit-learn tqdm requests
"$VENV/bin/pip" install --quiet --no-deps openwakeword

say "==> downloading the pretrained models ($WORDS) and the shared feature models"
WORDS="$WORDS" "$VENV/bin/python" - <<'PY'
import os
import openwakeword.utils as u
u.download_models(os.environ["WORDS"].split())
print("models downloaded")
PY

say "==> verifying that every word loads on the onnx backend"
WORDS="$WORDS" "$VENV/bin/python" - <<'PY'
import os
import numpy as np
from openwakeword.model import Model
for word in os.environ["WORDS"].split():
    m = Model(wakeword_models=[word], inference_framework="onnx")
    m.predict(np.zeros(1280, dtype=np.int16))
    print("OK - loaded:", word, list(m.models.keys()))
PY

say
say "done. Enable it from the local-whisper menu: Voice trigger."
