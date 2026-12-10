#!/usr/bin/env bash
# Scores every pretrained wake word against your own voice (port of tools/lw-wake-score.sh).
#
# Which word suits a voice is not something the code can decide and not something you can tell by
# ear: the model matches sound, and a word that feels close can score zero rather than "slightly too
# low". This records you saying the candidates, or reads a WAV file, and prints what the model made of
# each one. It deliberately does not transcribe: a transcript is text, and whisper turns whatever it
# hears into the nearest familiar word, so it says nothing about the sounds you produced.
#
# Usage: tools/wake-score.sh [SECONDS | FILE.wav]     (default 30)
#
# Say each candidate a few times, with a pause between them, then read the table. A file must be
# 16 kHz mono 16-bit PCM. The microphone is the one pinned in ~/.local-whisper/mic, else the system
# default; LW_RECORD_SOURCE (for example file:clip.wav) replaces it, which is how the script is tested.
# Needs the venv of tools/wake-setup.sh (LW_WAKE_VENV or LW_HOME redirect it, as for the daemon).
set -euo pipefail

ARG="${1:-30}"
HOME_DIR="${LW_HOME:-$HOME/.local-whisper}"
VENV="${LW_WAKE_VENV:-$HOME_DIR/wake-venv}"
LINUX_DIR=$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/.." && pwd)
WORDS="hey_mycroft hey_jarvis hey_rhasspy"
THRESHOLD=0.95

die() { printf 'error: %s\n' "$1" >&2; exit 1; }

[ -x "$VENV/bin/python" ] || die "run tools/wake-setup.sh first (no venv at $VENV)"

WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT

if [ -f "$ARG" ]; then
  WAV="$ARG"
else
  case $ARG in
    '' | *[!0-9.]*) die "give a number of seconds or a WAV file, not '$ARG'" ;;
  esac
  MIC=$(cat "$HOME_DIR/mic" 2>/dev/null || true)
  SOURCE="${LW_RECORD_SOURCE:-auto}"
  echo "Recording ${ARG}s. Say each of: \"hey mycroft\", \"hey jarvis\", \"hey rhasspy\""
  echo "a few times each, pausing between them."
  echo
  # Raw mode of the recorder: the s16le stream on stdout, the same one the listener reads.
  PYTHONPATH="$LINUX_DIR" python3 -m localwhisper.recorder - --source "$SOURCE" ${MIC:+--device "$MIC"} \
    > "$WORK/in.raw" 2> "$WORK/rec.err" &
  REC=$!
  # A file source ends by itself; a microphone runs for the requested time.
  END=$(($(date +%s) + ${ARG%.*} + 1))
  while kill -0 "$REC" 2>/dev/null && [ "$(date +%s)" -lt "$END" ]; do sleep 0.2; done
  kill -TERM "$REC" 2>/dev/null || true
  wait "$REC" 2>/dev/null || true
  [ -s "$WORK/in.raw" ] || die "nothing was recorded: $(cat "$WORK/rec.err")"
  python3 - "$WORK/in.raw" "$WORK/in.wav" <<'PY'
import sys
import wave

raw = open(sys.argv[1], "rb").read()
with wave.open(sys.argv[2], "wb") as w:
    w.setnchannels(1)
    w.setsampwidth(2)
    w.setframerate(16000)
    w.writeframes(raw[:len(raw) // 2 * 2])
PY
  WAV="$WORK/in.wav"
fi

echo "Scoring..."
echo
printf '%-14s%8s%16s   %s\n' word peak "frames >=$THRESHOLD" verdict
printf -- '-%.0s' $(seq 1 58); echo
for word in $WORDS; do
  PYTHONPATH="$LINUX_DIR" "$VENV/bin/python" -m localwhisper.wake_listener --model "$word" --threshold "$THRESHOLD" \
    --score-file "$WAV" 2> /dev/null |
    awk '{ over = $NF; peak = $(NF - 1); word = $1 " " $2
           # a solid detection holds for several frames in a row; one frame over the line is a coin flip
           verdict = over >= 5 ? "solid" : over >= 1 ? "marginal" : "not recognised"
           printf "%-14s%8.3f%16d   %s\n", word, peak, over, verdict }'
done
echo
echo "Pick a 'solid' word. Switch it from the menu: Wake word."
