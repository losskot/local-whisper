"""The voice-trigger listener (SPEC 12, `localwhisper/wake_listener.py`): frame gating, pre-roll,
threshold over consecutive frames, the refractory window, delivery to the daemon over a socket,
and the process loop, all against fake models. No numpy, no onnxruntime, no microphone.
"""

import array
import io
import json
import socket
import threading
import time
from pathlib import Path

import pytest

from localwhisper import wake_listener as wl
from localwhisper.wavutil import write_wav

WORD = "hey_mycroft"


def frame(amplitude, mark=0):
    """A 1280-sample frame of constant `amplitude`; its RMS is that amplitude. `mark` makes frames of
    the same loudness tell apart in what the model saw: it flips the sign of the first `mark`
    samples, which does not change the RMS."""
    samples = array.array("h", [amplitude] * wl.FRAME_SAMPLES)
    for i in range(mark):
        samples[i] = -amplitude
    return samples.tobytes()


QUIET, LOUD = 10, 1000


class FakeModel:
    """`scores` is a callable on the frame bytes, or a list consumed one entry per call (the
    last entry repeats). Records every frame it was asked about, and the resets."""

    def __init__(self, scores=0.0, word=WORD, extra=None):
        self.word = word
        self.extra = extra or {}
        self._scores = scores
        self.calls = []
        self.resets = 0

    def predict(self, raw):
        index = len(self.calls)
        self.calls.append(raw)
        if callable(self._scores):
            score = self._scores(raw)
        elif isinstance(self._scores, list):
            score = self._scores[min(index, len(self._scores) - 1)]
        else:
            score = self._scores
        return {self.word: score, **self.extra}

    def reset(self):
        self.resets += 1


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def detector(model, **kwargs):
    kwargs.setdefault("clock", Clock())
    return wl.Detector(model, WORD, **kwargs)


# ================================================================ the energy gate

def test_quiet_frames_are_not_evaluated():
    model = FakeModel(1.0)
    det = detector(model)
    assert [det.feed(frame(QUIET)) for _ in range(100)] == [None] * 100
    assert model.calls == [] and det.gated == 100 and det.last_score is None


def test_a_loud_frame_opens_the_gate_for_25_frames_and_then_it_closes():
    model = FakeModel(0.0)
    det = detector(model)
    det.feed(frame(LOUD))
    for _ in range(40):
        det.feed(frame(QUIET))
    assert len(model.calls) == wl.GATE_HOLD_FRAMES == 25     # the loud frame and the 24 after it
    assert det.gated == 41 - 25
    det.feed(frame(QUIET))
    assert len(model.calls) == 25 and det.last_score is None


def test_every_loud_frame_renews_the_hold():
    model = FakeModel(0.0)
    det = detector(model, gate_hold=3)
    for amplitude in (LOUD, QUIET, LOUD, QUIET, QUIET, QUIET, QUIET):
        det.feed(frame(amplitude))
    assert len(model.calls) == 5 and det.gated == 2        # L Q L Q Q are evaluated, the last two Q are not


def test_the_gate_threshold_is_the_frame_rms():
    model = FakeModel(0.0)
    det = detector(model, gate_rms=40.0)
    det.feed(frame(39))
    assert model.calls == []
    det.feed(frame(40))
    assert model.calls == [frame(39), frame(40)]            # the frame under the line is replayed as run-up


def test_with_the_gate_off_every_frame_is_evaluated():
    model = FakeModel(0.0)
    det = detector(model, gate=False)
    for _ in range(30):
        det.feed(frame(QUIET))
    assert len(model.calls) == 30 and det.gated == 0


def test_a_gated_run_stays_deaf_to_a_model_that_scores_high_on_silence():
    model = FakeModel(1.0)
    det = detector(model)
    assert [det.feed(frame(QUIET)) for _ in range(50)] == [None] * 50


# ================================================================ pre-roll

def test_pre_roll_replays_the_last_13_quiet_frames_when_the_room_gets_loud():
    model = FakeModel(0.0)
    det = detector(model)
    quiet = [frame(QUIET, mark=i) for i in range(20)]       # all different, so the order they are seen in shows
    for raw in quiet:
        det.feed(raw)
    assert model.calls == []
    loud = frame(LOUD)
    det.feed(loud)
    assert model.calls == quiet[-13:] + [loud]               # 13 run-up frames in order, then the loud one
    assert len(model.calls) == wl.PREROLL_FRAMES + 1


def test_pre_roll_is_only_replayed_when_the_gate_was_closed():
    model = FakeModel(0.0)
    det = detector(model)
    for _ in range(5):
        det.feed(frame(QUIET))
    det.feed(frame(LOUD))
    assert len(model.calls) == 5 + 1
    det.feed(frame(LOUD))                                    # gate already open: no replay
    assert len(model.calls) == 7
    for _ in range(40):                                      # the gate closes again and starts a new run-up
        det.feed(frame(QUIET))
    calls = len(model.calls)
    det.feed(frame(LOUD))
    assert len(model.calls) == calls + wl.PREROLL_FRAMES + 1


def test_the_scores_of_the_pre_roll_are_not_judged():
    """Only the frame that woke the gate counts: a model that scores 1.0 on the replayed run-up
    must not fire from it."""
    quiet_bytes = {frame(QUIET)}
    model = FakeModel(lambda raw: 1.0 if raw in quiet_bytes else 0.0)
    det = detector(model)
    for _ in range(13):
        det.feed(frame(QUIET))
    assert det.feed(frame(LOUD)) is None
    assert model.resets == 0


def test_the_phrase_is_found_when_it_starts_in_the_pre_roll():
    """A model that needs the run-up (scores high only on the frame that follows a quiet run of 13
    that was replayed) still fires: the replay precedes the judging of the loud frame."""
    seen = []

    def score(raw):
        seen.append(raw)
        return 1.0 if len(seen) >= wl.PREROLL_FRAMES + 1 else 0.0

    det = detector(FakeModel(score))
    for _ in range(30):
        det.feed(frame(QUIET))
    result = det.feed(frame(LOUD))
    assert result is not None and result.word == WORD


# ================================================================ threshold, hold, refractory

def test_the_threshold_is_inclusive_and_a_detection_carries_the_score():
    below = detector(FakeModel(0.949), gate=False)
    assert below.feed(frame(LOUD)) is None
    at = detector(FakeModel(0.95), gate=False)
    result = at.feed(frame(LOUD))
    assert result == wl.Detection(WORD, 0.95, 1)


def test_a_detection_resets_the_model_so_the_phrase_is_forgotten():
    model = FakeModel(1.0)
    det = detector(model, gate=False)
    assert det.feed(frame(LOUD)) is not None
    assert model.resets == 1


def test_the_threshold_has_to_hold_for_the_requested_number_of_consecutive_frames():
    det = detector(FakeModel([1.0, 1.0, 0.5, 1.0, 1.0, 1.0]), gate=False, hold_frames=3)
    results = [det.feed(frame(LOUD)) for _ in range(6)]
    assert [r is not None for r in results] == [False, False, False, False, False, True]
    assert results[-1].frames == 3


def test_a_burst_shorter_than_the_hold_never_fires():
    det = detector(FakeModel([1.0, 1.0, 0.0] * 5), gate=False, hold_frames=3)
    assert all(det.feed(frame(LOUD)) is None for _ in range(15))


def test_one_frame_is_enough_by_default_as_on_the_mac():
    assert wl.DEFAULT_HOLD_FRAMES == 1 and wl.DEFAULT_THRESHOLD == 0.95
    det = detector(FakeModel([0.0, 1.0]), gate=False)
    assert det.feed(frame(LOUD)) is None and det.feed(frame(LOUD)) is not None


def test_a_frame_skipped_by_the_gate_breaks_the_run():
    model = FakeModel(1.0)
    det = detector(model, hold_frames=2, gate_hold=1)
    assert det.feed(frame(LOUD)) is None            # evaluated, run is 1
    assert det.feed(frame(QUIET)) is None           # skipped: the run is over
    assert det.feed(frame(LOUD)) is None            # evaluated, run is 1 again
    assert det.feed(frame(LOUD)) is not None        # run of 2


def test_a_second_detection_inside_the_refractory_window_is_ignored():
    clock = Clock()
    model = FakeModel(1.0)
    det = wl.Detector(model, WORD, gate=False, refractory=3.0, clock=clock)
    assert det.feed(frame(LOUD)) is not None
    clock.now += 2.9
    assert det.feed(frame(LOUD)) is None
    assert model.resets == 1
    clock.now += 0.2
    assert det.feed(frame(LOUD)) is not None
    assert model.resets == 2


def test_only_the_armed_word_counts():
    model = FakeModel(0.0, extra={"hey_jarvis": 1.0, "hey_rhasspy": 1.0})
    det = detector(model, gate=False)
    assert det.feed(frame(LOUD)) is None
    model = FakeModel(1.0, extra={"hey_jarvis": 0.0})
    assert detector(model, gate=False).feed(frame(LOUD)) is not None


def test_a_single_score_under_a_versioned_key_is_used():
    class Versioned:
        def predict(self, raw):
            return {"hey_mycroft_v0.1": 0.99}

        def reset(self):
            pass

    assert detector(Versioned(), gate=False).feed(frame(LOUD)) is not None
    assert detector(FakeModel(0.0, word="other", extra={"x": 1.0}), gate=False).evaluate(frame(LOUD)) == 0.0


def test_decode_turns_the_bytes_into_what_the_model_takes():
    seen = []

    class Recording:
        def predict(self, data):
            seen.append(data)
            return {WORD: 0.0}

        def reset(self):
            pass

    raw = frame(LOUD)
    det = wl.Detector(Recording(), WORD, gate=False, decode=lambda b: ("decoded", len(b)))
    det.feed(raw)
    assert seen == [("decoded", wl.FRAME_BYTES)]


# ================================================================ rms

def test_pcm_rms():
    assert wl.pcm_rms(frame(300)) == pytest.approx(300.0)
    assert wl.pcm_rms(frame(300) + b"\x01") == pytest.approx(300.0)       # a trailing odd byte is dropped
    assert wl.pcm_rms(b"") == 0.0 and wl.pcm_rms(b"\x01") == 0.0
    mixed = array.array("h", [300, -300] * 10).tobytes()
    assert wl.pcm_rms(mixed) == pytest.approx(300.0)


# ================================================================ the model wrapper

class FakeNumpy:
    int16 = "int16"

    @staticmethod
    def frombuffer(raw, dtype):
        return ("array", raw, dtype)


def test_the_real_model_wrapper_arms_one_word_on_the_onnx_backend():
    made = []

    class FakeOwwModule:
        class Model:
            def __init__(self, **kwargs):
                made.append(kwargs)

            def predict(self, frame):
                return {"hey_jarvis": 0.5}

            def reset(self):
                made.append("reset")

    modules = {"numpy": FakeNumpy, "openwakeword.model": FakeOwwModule}
    model = wl.OnnxModel("hey_jarvis", importer=modules.__getitem__)
    assert made == [{"wakeword_models": ["hey_jarvis"], "inference_framework": "onnx"}]
    assert model.predict("x") == {"hey_jarvis": 0.5}
    model.reset()
    assert made[-1] == "reset"
    assert model.decode(b"ab") == ("array", b"ab", "int16")


def test_only_the_three_pretrained_words_can_be_armed():
    assert wl.WORDS == ("hey_mycroft", "hey_jarvis", "hey_rhasspy")
    with pytest.raises(SystemExit):
        wl.build_parser().parse_args(["--model", "alexa"])


# ================================================================ delivery over the socket

class FakeDaemon:
    """A Unix socket server on a thread: records what it reads, answers like `Daemon` does."""

    def __init__(self, path, answer=True, hold=None):
        self.path = str(path)
        self.received = []
        self.answer = answer
        self.hold = hold                    # a threading.Event: do not answer until it is set
        self.connections = 0
        self._server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._server.bind(self.path)
        self._server.listen(4)
        self._server.settimeout(0.1)
        self._stop = False
        self._threads = []
        self._thread = threading.Thread(target=self._accept, daemon=True)
        self._thread.start()

    def _accept(self):
        while not self._stop:
            try:
                conn, _ = self._server.accept()
            except (socket.timeout, OSError):
                continue
            self.connections += 1
            t = threading.Thread(target=self._serve, args=(conn,), daemon=True)
            self._threads.append(t)
            t.start()

    def _serve(self, conn):
        conn.settimeout(3)
        buf = b""
        try:
            while True:
                part = conn.recv(4096)
                if not part:
                    return
                buf += part
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    message = json.loads(line)
                    self.received.append(message)
                    if message.get("t") == "hello":
                        conn.sendall(b'{"t":"hello","proto":1,"daemon":"fake"}\n')
                    elif message.get("t") == "req":
                        if self.hold is not None:
                            self.hold.wait(3)
                        if self.answer is True:
                            reply = {"t": "res", "id": message["id"], "ok": True, "result": {"started": True}}
                        elif self.answer is False:
                            reply = {"t": "res", "id": message["id"], "ok": False, "error": "unknown method"}
                        else:
                            continue                    # never answer
                        conn.sendall((json.dumps(reply) + "\n").encode())
        except (OSError, ValueError):
            return
        finally:
            conn.close()

    def close(self):
        self._stop = True
        self._server.close()


@pytest.fixture
def sock_path():
    import tempfile
    directory = Path(tempfile.mkdtemp(prefix="lwwake-"))
    yield directory / "ui.sock"
    for p in directory.iterdir():
        p.unlink()
    directory.rmdir()


def joined(trigger):
    for t in list(trigger.threads):
        t.join(5)


def test_a_detection_is_delivered_as_hello_and_wake_trigger(sock_path):
    daemon = FakeDaemon(sock_path)
    lines = []
    try:
        trigger = wl.Trigger(sock_path, lines.append)
        trigger.fire(wl.Detection(WORD, 0.99876, 3))
        joined(trigger)
    finally:
        daemon.close()
    assert daemon.received[0] == {"t": "hello", "client": "wake", "proto": 1, "caps": []}
    assert daemon.received[1] == {"t": "req", "id": 1, "method": "wake.trigger",
                                  "params": {"word": WORD, "score": 0.9988}}
    assert lines == ["trigger delivered: dictation started"]


def test_firing_returns_at_once_even_when_the_daemon_never_answers(sock_path):
    daemon = FakeDaemon(sock_path, answer="never")
    lines = []
    try:
        trigger = wl.Trigger(sock_path, lines.append, timeout=0.4)
        begun = time.monotonic()
        trigger.fire(wl.Detection(WORD, 1.0, 1))
        assert time.monotonic() - begun < 0.2           # the caller is the read loop: it must not wait
        joined(trigger)
    finally:
        daemon.close()
    assert lines == ["trigger sent, no answer from the daemon in time"]


def test_a_delivery_in_flight_makes_the_next_one_skip(sock_path):
    hold = threading.Event()
    daemon = FakeDaemon(sock_path, hold=hold)
    lines = []
    try:
        trigger = wl.Trigger(sock_path, lines.append, timeout=3)
        trigger.fire(wl.Detection(WORD, 1.0, 1))
        while not daemon.received or daemon.received[-1].get("t") != "req":
            time.sleep(0.01)
        trigger.fire(wl.Detection(WORD, 1.0, 1))
        joined_second = trigger.threads[1]
        joined_second.join(2)
        assert lines == ["a trigger is still in flight, skipping this one"]
        hold.set()
        joined(trigger)
    finally:
        hold.set()
        daemon.close()
    assert lines[-1] == "trigger delivered: dictation started"
    assert daemon.connections == 1


def test_a_missing_daemon_is_logged_not_raised(sock_path):
    lines = []
    trigger = wl.Trigger(sock_path, lines.append, timeout=0.5)
    trigger.fire(wl.Detection(WORD, 1.0, 1))
    joined(trigger)
    assert len(lines) == 1 and lines[0].startswith("trigger failed: ")


def test_a_refusal_by_the_daemon_is_logged(sock_path):
    daemon = FakeDaemon(sock_path, answer=False)
    lines = []
    try:
        trigger = wl.Trigger(sock_path, lines.append)
        trigger.fire(wl.Detection(WORD, 1.0, 1))
        joined(trigger)
    finally:
        daemon.close()
    assert lines == ["trigger refused by the daemon: unknown method"]


# ================================================================ the process loop

class FakeTrigger:
    def __init__(self, *_args):
        self.fired = []

    def fire(self, detection):
        self.fired.append(detection)


def run_main(frames, argv=(), model=None, **kwargs):
    out, err = io.StringIO(), io.StringIO()
    model = model or FakeModel(lambda raw: 1.0 if wl.pcm_rms(raw) > 500 else 0.0)
    triggers = []

    def make_trigger(path, log):
        triggers.append(FakeTrigger())
        return triggers[0]

    code = wl.main(["--model", WORD, "--socket", "/nonexistent.sock", *argv], stdin=io.BytesIO(b"".join(frames)),
                   stdout=out, stderr=err, model_factory=lambda word: model, trigger_factory=make_trigger,
                   clock=Clock(), **kwargs)
    return code, triggers[0] if triggers else None, out.getvalue(), err.getvalue(), model


def test_the_loop_fires_on_a_loud_phrase_and_exits_at_the_end_of_the_stream():
    frames = [frame(QUIET)] * 30 + [frame(LOUD)] * 3 + [frame(QUIET)] * 5
    code, trigger, _out, err, model = run_main(frames)
    assert code == 0
    assert [d.word for d in trigger.fired] == [WORD]                # the refractory window keeps it to one
    assert "DETECTED hey_mycroft score=1.000 frames=1" in err
    assert err.rstrip().endswith("audio stream closed, exiting")
    assert model.resets == 1


def test_a_partial_last_frame_is_dropped():
    code, trigger, _out, err, model = run_main([frame(LOUD), b"\x01\x02\x03"])
    assert code == 0 and len(trigger.fired) == 1 and "audio stream closed" in err


def test_a_quiet_stream_costs_no_inference_and_fires_nothing():
    code, trigger, _out, err, model = run_main([frame(QUIET)] * 200)
    assert code == 0 and trigger.fired == [] and model.calls == []


def test_scores_mode_prints_scores_and_never_fires_with_the_gate_off():
    model = FakeModel([0.0, 0.5, 0.0, 0.99])
    code, trigger, out, err, _ = run_main([frame(QUIET)] * 4, argv=["--scores"], model=model)
    assert code == 0 and trigger is None
    assert out.split() == ["0.500", "0.990"]                         # only scores above 0.05, and no gating


def test_the_loop_ends_when_the_parent_is_gone():
    frames = [frame(QUIET)] * 100
    code, _trigger, _out, err, model = run_main(frames, argv=["--parent-pid", "4242"], getppid=lambda: 1)
    assert code == 0 and "the daemon is gone, exiting" in err
    assert "audio stream closed" not in err


def test_the_loop_goes_on_while_the_parent_is_alive():
    code, _t, _o, err, _m = run_main([frame(QUIET)] * 30, argv=["--parent-pid", "4242"], getppid=lambda: 4242)
    assert code == 0 and "audio stream closed" in err and "the daemon is gone" not in err


def test_without_a_socket_the_listener_refuses_to_run():
    err = io.StringIO()
    code = wl.main(["--model", WORD], stdin=io.BytesIO(b""), stderr=err, model_factory=lambda w: FakeModel())
    assert code == 2 and "--socket is required" in err.getvalue()


def test_a_model_that_cannot_load_is_reported_not_raised():
    err = io.StringIO()

    def broken(word):
        raise ImportError("No module named 'openwakeword'")

    code = wl.main(["--model", WORD, "--socket", "x"], stdin=io.BytesIO(b""), stderr=err, model_factory=broken)
    assert code == 3 and "cannot load hey_mycroft: ImportError" in err.getvalue()


def test_the_flags_reach_the_detector():
    frames = [frame(LOUD)] * 4
    code, trigger, _o, err, _m = run_main(frames, argv=["--hold-frames", "5"])
    assert trigger.fired == []
    code, trigger, _o, err, _m = run_main(frames, argv=["--hold-frames", "4", "--threshold", "0.5"])
    assert len(trigger.fired) == 1 and trigger.fired[0].frames == 4
    assert "threshold=0.5, hold=4 frame(s)" in err


# ================================================================ scoring a file

def test_score_file_prints_the_peak_and_the_frames_over_the_threshold(tmp_path):
    samples = array.array("h", [0] * 3000 + [LOUD] * 2560 + [0] * 1200)      # 5 frames of 1280, 1 partial
    wav = tmp_path / "clip.wav"
    write_wav(str(wav), samples)
    scores = {0: 0.1, 1: 0.2, 2: 0.97, 3: 0.99}

    class ByRms(FakeModel):
        def predict(self, raw):
            super().predict(raw)
            return {WORD: scores.get(len(self.calls) - 1, 0.0)}

    out = io.StringIO()
    code = wl.main(["--model", WORD, "--score-file", str(wav), "--json"], stdout=out, stderr=io.StringIO(),
                   model_factory=lambda word: ByRms())
    data = json.loads(out.getvalue())
    assert code == 0
    assert data["frames"] == 5 and data["peak"] == 0.99 and data["over_threshold"] == 2
    assert data["scores"] == [0.1, 0.2, 0.97, 0.99, 0.0]


def test_score_file_text_output_and_errors(tmp_path):
    wav = tmp_path / "clip.wav"
    write_wav(str(wav), array.array("h", [0] * 2560))
    out = io.StringIO()
    assert wl.main(["--model", WORD, "--score-file", str(wav)], stdout=out, stderr=io.StringIO(),
                   model_factory=lambda w: FakeModel(0.5)) == 0
    assert out.getvalue().split() == ["hey", "mycroft", "0.500", "0"]
    err = io.StringIO()
    assert wl.main(["--model", WORD, "--score-file", str(tmp_path / "nope.wav")], stderr=err,
                   model_factory=lambda w: FakeModel()) == 2
    assert "cannot score" in err.getvalue()
    stereo = tmp_path / "stereo.wav"
    import wave
    with wave.open(str(stereo), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"\0" * 8000)
    err = io.StringIO()
    assert wl.main(["--model", WORD, "--score-file", str(stereo)], stderr=err, model_factory=lambda w: FakeModel()) == 2
    assert "16 kHz mono" in err.getvalue()
