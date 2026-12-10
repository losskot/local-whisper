"""The voice-trigger listener (SPEC 12, port of `tools/lw-wake.py` at 6321b2c).

    python -m localwhisper.wake_listener --model hey_mycroft --socket PATH [options]   (stdin: raw PCM)

It runs in its own venv (`~/.local-whisper/wake-venv`, built by `tools/wake-setup.sh`), because it is
the only part of local-whisper that needs numpy and onnxruntime; the daemon never imports it. Apart
from `load_model()` this module uses the standard library only, so its logic is unit-tested with
fake models. The daemon starts it behind `python -m localwhisper.recorder -` in one process group
(`wake.WakePipeline`), so the capture and the classifier die together.

Audio is raw 16 kHz mono s16le on stdin. The listener answers one yes or no question, "was the
phrase just said", and never transcribes. openWakeWord is armed with the one selected word only
(`Model(wakeword_models=[word])`), on the onnx backend: its default tflite backend has no wheel for
current Python versions and the onnx one is what the Mac measurements were made with.

Per 80 ms frame (1280 samples, what openWakeWord expects):

  energy gate   a frame whose RMS is below `--gate-rms` (40, between the measured room noise of
                15-19 and speech at 400-700) is not evaluated; inference runs for 25 frames after
                the last frame that crossed it. The skipped frames are not dropped: the last 13
                of them (about 1 s) are replayed into the model when the room gets loud, so
                "hey mycroft" is not met with an empty history.
  score         the model's score for the selected word. A detection needs `--threshold` (0.95 by
                default; owner measurement: two false frames at 0.564 and 0.900 in 85,500 frames,
                a real phrase 0.998 to 1.000 for 8 consecutive frames) on `--hold-frames`
                consecutive evaluated frames (default 1, as on the Mac). A skipped frame breaks
                the run.
  refractory    one utterance scores high for a while and must start one dictation only: a
                second detection within `--refractory` seconds (3) is ignored, and the model's
                feature buffer is reset after every detection.

A detection is delivered to the daemon over its UI socket (`wake.trigger`, ARCHITECTURE 5) from a
thread, with a connect and read timeout, never from the read loop: the frames keep arriving every
80 ms and a stall would make the listener deaf at the moment the user repeats the word. A second
detection while one delivery is still in flight is skipped.

`--parent-pid N` ends the listener when its parent is no longer N (the daemon was killed), which
also ends the capture behind it. `--scores` prints every score above 0.05 instead of triggering,
gate off; `--score-file WAV` scores a file (gate off) and prints the peak and the number of frames
over the threshold (`--json` for a machine-readable line).

Diagnostics go to stderr, one line each, without timestamp: the daemon copies them into the log
with the prefix `wake: `.
"""

import argparse
import array
import collections
import importlib
import json
import math
import os
import socket
import sys
import threading
import time
import wave
from dataclasses import dataclass

FRAME_SAMPLES = 1280                # 80 ms at 16 kHz
FRAME_BYTES = FRAME_SAMPLES * 2
GATE_HOLD_FRAMES = 25               # about 2 s of inference after any sound crosses the gate
PREROLL_FRAMES = 13                 # about 1 s of context replayed on the way in
PARENT_CHECK_FRAMES = 12            # the parent is looked at about once a second

WORDS = ("hey_mycroft", "hey_jarvis", "hey_rhasspy")    # `alexa` is deliberately absent (SPEC 12)
DEFAULT_THRESHOLD = 0.95
DEFAULT_HOLD_FRAMES = 1
DEFAULT_REFRACTORY = 3.0
DEFAULT_GATE_RMS = 40.0
SCORE_PRINT_MIN = 0.05              # `--scores` prints only frames above this
TRIGGER_METHOD = "wake.trigger"
FIRE_TIMEOUT = 5.0                  # seconds for connect plus answer; the read loop never waits for it
SAMPLE_RATE = 16000


# ================================================================== pure logic

def pcm_rms(raw):
    """RMS of little-endian s16 samples (a trailing odd byte is ignored); 0.0 for no samples."""
    samples = array.array("h")
    samples.frombytes(raw[:len(raw) // 2 * 2])
    if sys.byteorder == "big":
        samples.byteswap()
    if not samples:
        return 0.0
    sumprod = getattr(math, "sumprod", None)
    total = sumprod(samples, samples) if sumprod is not None else sum(s * s for s in samples)
    return math.sqrt(total / len(samples))


@dataclass(frozen=True)
class Detection:
    word: str
    score: float            # the score of the frame that completed the run
    frames: int             # consecutive frames over the threshold at that moment


class Detector:
    """Energy gate, pre-roll, threshold over consecutive frames and refractory window around any
    `model` with `predict(frame) -> {word: score}` and `reset()`.

    `feed(raw)` takes one frame of `FRAME_BYTES` bytes and returns a `Detection` or None. After it,
    `last_score` is the score of that frame (None when the gate skipped it). `decode(raw)` turns the
    bytes into what the model wants (numpy int16 for openWakeWord; the default passes the bytes on).
    With `gate=False` every frame is evaluated (tuning and file scoring).
    """

    def __init__(self, model, word, *, threshold=DEFAULT_THRESHOLD, hold_frames=DEFAULT_HOLD_FRAMES,
                 refractory=DEFAULT_REFRACTORY, gate_rms=DEFAULT_GATE_RMS, gate=True,
                 gate_hold=GATE_HOLD_FRAMES, preroll=PREROLL_FRAMES, rms=pcm_rms, decode=None,
                 clock=time.monotonic):
        self.model = model
        self.word = word
        self.threshold = threshold
        self.hold_frames = max(1, int(hold_frames))
        self.refractory = refractory
        self.gate_rms = gate_rms
        self.gate = gate
        self.gate_hold = gate_hold
        self._rms = rms
        self._decode = decode or (lambda raw: raw)
        self._clock = clock
        self._preroll = collections.deque(maxlen=preroll)
        self._active = 0                # frames of inference still owed after the last loud frame
        self._run = 0                   # consecutive evaluated frames at or over the threshold
        self._last_fire = None
        self.last_score = None
        self.frames = 0                 # for the statistics line: frames seen, skipped by the gate
        self.gated = 0

    def evaluate(self, raw):
        """The model's score for `raw`, whatever the gate says."""
        scores = self.model.predict(self._decode(raw))
        if self.word in scores:
            return float(scores[self.word])
        if len(scores) == 1:            # a model file whose key carries a version suffix
            return float(next(iter(scores.values())))
        return 0.0

    def feed(self, raw):
        self.frames += 1
        self.last_score = None
        if self.gate:
            if self._rms(raw) >= self.gate_rms:
                if self._active == 0 and self._preroll:
                    # Coming out of silence: give the model the run-up it missed before judging
                    # the frame that woke the gate. These scores are not looked at.
                    for old in self._preroll:
                        self.model.predict(self._decode(old))
                    self._preroll.clear()
                self._active = self.gate_hold
            if self._active == 0:
                self._preroll.append(raw)
                self.gated += 1
                self._run = 0
                return None
            self._active -= 1

        score = self.evaluate(raw)
        self.last_score = score
        self._run = self._run + 1 if score >= self.threshold else 0
        if self._run < self.hold_frames:
            return None
        now = self._clock()
        if self._last_fire is not None and now - self._last_fire < self.refractory:
            return None
        self._last_fire = now
        run, self._run = self._run, 0
        # The model's feature buffer still holds the phrase that just fired; without a reset the
        # next frames keep scoring high and the refractory window is all that stands between one
        # word and many dictations.
        self.model.reset()
        return Detection(self.word, score, run)


# ================================================================== delivery to the daemon

class Trigger:
    """Delivers a detection to the daemon: `hello` and `wake.trigger` over its UI socket, on a
    thread. `fire()` returns at once. One delivery at a time; one that arrives while another is in
    flight is skipped and logged."""

    def __init__(self, socket_path, log, *, timeout=FIRE_TIMEOUT, connect=None):
        self.path = os.fspath(socket_path)
        self._log = log
        self._timeout = timeout
        self._connect = connect or self._unix_connect
        self._lock = threading.Lock()
        self.threads = []

    def _unix_connect(self):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self._timeout)
        sock.connect(self.path)
        return sock

    def fire(self, detection):
        thread = threading.Thread(target=self._run, args=(detection,), daemon=True, name="wake-fire")
        self.threads.append(thread)
        thread.start()
        return thread

    def _run(self, detection):
        if not self._lock.acquire(blocking=False):
            self._log("a trigger is still in flight, skipping this one")
            return
        try:
            self._deliver(detection)
        except (OSError, ValueError) as exc:
            self._log(f"trigger failed: {exc.__class__.__name__}: {exc}")
        finally:
            self._lock.release()

    def _deliver(self, detection):
        sock = self._connect()
        try:
            hello = {"t": "hello", "client": "wake", "proto": 1, "caps": []}
            request = {"t": "req", "id": 1, "method": TRIGGER_METHOD,
                       "params": {"word": detection.word, "score": round(detection.score, 4)}}
            data = "".join(json.dumps(m, separators=(",", ":")) + "\n" for m in (hello, request))
            sock.sendall(data.encode("utf-8"))
            end = time.monotonic() + self._timeout
            buffer = b""
            while True:
                while b"\n" in buffer:
                    line, buffer = buffer.split(b"\n", 1)
                    message = _parse(line)
                    if message.get("t") == "res" and message.get("id") == 1:
                        self._log_answer(message)
                        return
                left = end - time.monotonic()
                if left <= 0:
                    self._log("trigger sent, no answer from the daemon in time")
                    return
                sock.settimeout(left)
                try:
                    part = sock.recv(65536)
                except socket.timeout:
                    self._log("trigger sent, no answer from the daemon in time")
                    return
                if not part:
                    self._log("trigger sent, the daemon closed the connection without an answer")
                    return
                buffer += part
        finally:
            try:
                sock.close()
            except OSError:
                pass

    def _log_answer(self, message):
        if message.get("ok") is True:
            result = message.get("result")
            started = isinstance(result, dict) and result.get("started")
            self._log("trigger delivered: dictation started" if started else
                      f"trigger delivered: not started ({result.get('reason') if isinstance(result, dict) else result})")
        else:
            self._log(f"trigger refused by the daemon: {message.get('error')}")


def _parse(line):
    try:
        message = json.loads(line)
    except ValueError:
        return {}
    return message if isinstance(message, dict) else {}


# ================================================================== the real model

class OnnxModel:
    """openWakeWord armed with one word, onnx backend. numpy and openWakeWord are imported here
    and nowhere else, so the module loads in an interpreter that has neither."""

    def __init__(self, word, importer=importlib.import_module):
        self.word = word
        self._np = importer("numpy")
        module = importer("openwakeword.model")
        self._model = module.Model(wakeword_models=[word], inference_framework="onnx")

    def predict(self, frame):
        return self._model.predict(frame)

    def reset(self):
        self._model.reset()

    def decode(self, raw):
        return self._np.frombuffer(raw, dtype=self._np.int16)


# ================================================================== the process

def build_parser():
    parser = argparse.ArgumentParser(prog="python -m localwhisper.wake_listener", allow_abbrev=False,
                                     description="voice-trigger listener: raw 16 kHz mono PCM on stdin")
    parser.add_argument("--model", choices=WORDS, default=WORDS[0], help="the one word to arm")
    parser.add_argument("--threshold", type=float, default=DEFAULT_THRESHOLD)
    parser.add_argument("--hold-frames", type=int, default=DEFAULT_HOLD_FRAMES,
                        help="consecutive frames over the threshold that make a detection (default 1)")
    parser.add_argument("--refractory", type=float, default=DEFAULT_REFRACTORY)
    parser.add_argument("--gate-rms", type=float, default=DEFAULT_GATE_RMS)
    parser.add_argument("--socket", default="", help="UI socket of the daemon (required unless scoring)")
    parser.add_argument("--parent-pid", type=int, default=0, help="exit when the parent is no longer this pid")
    parser.add_argument("--scores", action="store_true", help="print every score above 0.05, do not trigger")
    parser.add_argument("--score-file", default="", metavar="WAV", help="score a 16 kHz mono WAV and exit")
    parser.add_argument("--json", action="store_true", help="with --score-file: one JSON line")
    return parser


def make_log(stream):
    lock = threading.Lock()

    def log(message):
        with lock:
            try:
                stream.write(message + "\n")
                stream.flush()
            except (OSError, ValueError):
                pass                    # a closed stderr must never take the listener down
    return log


def _read_frame(stdin):
    """One frame, or None at the end of the stream (a partial last frame is dropped)."""
    buf = b""
    while len(buf) < FRAME_BYTES:
        part = stdin.read(FRAME_BYTES - len(buf))
        if not part:
            return None
        buf += part
    return buf


def read_wav_frames(path):
    """The frames of a 16 kHz mono 16-bit WAV."""
    with wave.open(path, "rb") as w:
        if (w.getnchannels(), w.getframerate(), w.getsampwidth()) != (1, SAMPLE_RATE, 2):
            raise ValueError(f"{path} must be 16 kHz mono 16-bit PCM")
        raw = w.readframes(w.getnframes())
    return [raw[i:i + FRAME_BYTES] for i in range(0, len(raw) - FRAME_BYTES + 1, FRAME_BYTES)]


def score_file(path, detector, emit_json, out):
    scores = [detector.evaluate(frame) for frame in read_wav_frames(path)]
    peak = max(scores, default=0.0)
    over = sum(1 for s in scores if s >= detector.threshold)
    if emit_json:
        out.write(json.dumps({"word": detector.word, "frames": len(scores), "peak": peak,
                              "over_threshold": over, "threshold": detector.threshold,
                              "scores": scores}) + "\n")
    else:
        out.write(f"{detector.word.replace('_', ' '):<14}{peak:>8.3f}{over:>16}\n")
    out.flush()
    return 0


def main(argv=None, *, stdin=None, stdout=None, stderr=None, model_factory=None, trigger_factory=None,
         clock=time.monotonic, getppid=os.getppid):
    args = build_parser().parse_args(argv)
    stdin = stdin if stdin is not None else sys.stdin.buffer
    stdout = stdout if stdout is not None else sys.stdout
    log = make_log(stderr if stderr is not None else sys.stderr)
    scoring = bool(args.score_file or args.scores)
    if not scoring and not args.socket:
        log("--socket is required")
        return 2

    try:
        model = (model_factory or OnnxModel)(args.model)
    except Exception as exc:            # no numpy, no openwakeword, no model files: all end here
        log(f"cannot load {args.model}: {exc.__class__.__name__}: {exc}")
        return 3
    detector = Detector(model, args.model, threshold=args.threshold, hold_frames=args.hold_frames,
                        refractory=args.refractory, gate_rms=args.gate_rms, gate=not scoring,
                        decode=getattr(model, "decode", None), clock=clock)
    log(f"loaded {args.model} (onnx), threshold={args.threshold}, hold={detector.hold_frames} frame(s)")

    if args.score_file:
        try:
            return score_file(args.score_file, detector, args.json, stdout)
        except (OSError, ValueError, wave.Error, EOFError) as exc:
            log(f"cannot score {args.score_file}: {exc}")
            return 2

    trigger = None if args.scores else (trigger_factory or Trigger)(args.socket, log)
    seen = 0
    while True:
        raw = _read_frame(stdin)
        if raw is None:
            log("audio stream closed, exiting")
            return 0
        seen += 1
        if args.parent_pid and seen % PARENT_CHECK_FRAMES == 0 and getppid() != args.parent_pid:
            log("the daemon is gone, exiting")
            return 0
        detection = detector.feed(raw)
        if args.scores:
            if detector.last_score is not None and detector.last_score > SCORE_PRINT_MIN:
                stdout.write(f"{detector.last_score:.3f}\n")
                stdout.flush()
            continue
        if detection is not None:
            log(f"DETECTED {detection.word} score={detection.score:.3f} frames={detection.frames}")
            trigger.fire(detection)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(0)
