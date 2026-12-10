"""The controller (SPEC 4.4 to 4.8, 10.4, PLAN T8a). Test names mirror the upstream behaviours
(`warmup:`, `startRecording:`, `emergency stop:`, `lock:`, `recovery:`, `system:` of
tests/test_init.lua).

Everything is fake: the recorder (a class with the interface of `RecorderProcess`), the
provider (per-(gen, segment) gates, latency, failures), the focus provider, the sounds, the
notifications and the clocks. `Timings` are shrunk to milliseconds. One test at the end runs
the real `RecorderProcess` on a WAV file (`file:` source), which needs no audio hardware.
"""

import asyncio
import re
import time
from dataclasses import dataclass
from functools import partial
from pathlib import Path

import pytest

from localwhisper import paths
from localwhisper.controller import (IDLE, FINALIZING, RECORDING, TRANSCRIBING, WARMING, Controller, Timings, Ui,
                                     default_recorder_factory)
from localwhisper.pipeline import Pending, PipelineManager
from localwhisper.providers import Backend, Provider, Result
from localwhisper.wavutil import write_wav

LINUX = Path(__file__).resolve().parents[2]
EN_HELLO = LINUX / "tests" / "audio" / "en_hello.wav"
SAMPLES = 160


# ------------------------------------------------------------------ helpers

def write_chunks(directory, count):
    for i in range(count):
        write_wav(Path(directory) / f"chunk_{i:03d}.wav", [1000 if i % 2 else -1000] * SAMPLES)


def log_text():
    try:
        return paths.log_file().read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""


async def until(predicate, timeout=5.0):
    end = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > end:
            raise AssertionError("condition not reached in time; log:\n" + log_text())
        await asyncio.sleep(0.002)


async def settle(times=10):
    for _ in range(times):
        await asyncio.sleep(0)


async def pause(seconds):
    await asyncio.sleep(seconds)


class Clock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, secs):
        self.now += secs


class FakeRecorder:
    """The interface of recorder.RecorderProcess. `running` turns True when `start()` has run;
    `terminate()` acts only on a running process, like the real one. The callbacks are
    suppressed after `supersede()`, as the real one does; `force_*` bypass that, to prove the
    controller ignores a stale recorder by itself."""

    def __init__(self, out_dir, device, on_ready, on_exit, start_delay=0.0):
        self.out_dir = Path(out_dir)
        self.device = device
        self.on_ready, self.on_exit = on_ready, on_exit
        self.start_delay = start_delay
        self.running = False
        self.superseded = False
        self.interrupts = 0
        self.terminations = 0

    async def start(self):
        if self.start_delay:
            await asyncio.sleep(self.start_delay)
        self.running = True

    def interrupt(self):
        if self.running:
            self.interrupts += 1

    def terminate(self):
        if self.running:
            self.terminations += 1
            self.running = False

    def supersede(self):
        self.superseded = True

    def ready(self):
        if not self.superseded:
            self.on_ready(self)

    def exit(self):
        self.running = False
        if not self.superseded:
            self.on_exit(self)

    def force_ready(self):
        self.on_ready(self)

    def force_exit(self):
        self.running = False
        self.on_exit(self)


class FakeProvider(Provider):
    """Keys are (gen, seg). `gated` segments wait for `release`; `delays` are seconds."""

    def __init__(self, *, gated=(), delays=None, texts=None):
        self.name = "local"
        self.remote = False
        self.gated = set(gated)
        self.delays = delays or {}
        self.texts = texts or {}
        self.gates = {}
        self.calls = []

    async def transcribe(self, wav, lang, prompt, timeout=60, label=None):
        found = re.search(r"gen (\d+) seg (\d+)", label)
        key = (int(found.group(1)), int(found.group(2)))
        self.calls.append(key)
        if key in self.gated:
            await self.gates.setdefault(key, asyncio.Event()).wait()
        if key in self.delays:
            await asyncio.sleep(self.delays[key])
        return Result(self.texts.get(key, f"g{key[0]}s{key[1]}"), "en")

    def release(self, gen, seg):
        self.gates.setdefault((gen, seg), asyncio.Event()).set()


@dataclass
class Sig:
    text: str
    app_id: str = "app"
    app_name: str = "App"

    def __str__(self):
        return self.text


class FakeFocus:
    def __init__(self, sig="default"):
        self.sig = Sig("A|1|w1|title") if sig == "default" else sig
        self.calls = 0

    def get(self):
        self.calls += 1
        return self.sig


class FakeUi(Ui):
    def __init__(self):
        self.events = []

    def phase(self, name): self.events.append(("phase", name))
    def set_text(self, text): self.events.append(("set_text", text))
    def show_overlay(self): self.events.append(("show_overlay",))
    def hide_overlay(self): self.events.append(("hide_overlay",))
    def recording_started(self): self.events.append(("recording_started",))
    def recording_stopped(self): self.events.append(("recording_stopped",))
    def lock_changed(self, locked): self.events.append(("lock_changed", locked))
    def pinned_changed(self, pinned): self.events.append(("pinned_changed", pinned))
    def progress_changed(self): self.events.append(("progress_changed",))
    def progress_full(self): self.events.append(("progress_full",))
    def hide_progress_bar(self): self.events.append(("hide_progress_bar",))

    def names(self):
        return [e[0] for e in self.events]

    def count(self, name):
        return self.names().count(name)

    def texts(self):
        return [e[1] for e in self.events if e[0] == "set_text"]

    def phases(self):
        return [e[1] for e in self.events if e[0] == "phase"]


FAST = Timings(warmup_attempt_secs=0.03, finalize_delay_secs=0.02, finalize_watchdog_secs=0.5,
               mic_error_linger_secs=0.15, click_defer_secs=0.001, wake_tick_secs=0.01)


class Rig:
    def __init__(self, *, timings=FAST, provider=None, focus=None, **kw):
        self.provider = provider or FakeProvider()
        self.ui = FakeUi()
        self.focus = focus if focus is not None else FakeFocus()
        self.recorders = []
        self.sounds = []
        self.notes = []
        self.clipboard = []
        self.inserted = []
        self.flags = {"held": False}
        self.mono = Clock(1000.0)
        self.wall = Clock(1_700_000_000.0)
        self.start_delay = 0.0
        pipeline = partial(PipelineManager, poll_secs=0.01, bar_fade_secs=0.01,
                           backend_factory=lambda job: Backend([self.provider], gen=job.gen))
        self.ctl = Controller(recorder_factory=self.make_recorder, ui=self.ui, focus=self.focus,
                              play_sound=lambda *a: self.sounds.append(a), notify=self.notes.append,
                              clipboard=self.clipboard.append,
                              insert=lambda text, lang, target: self.inserted.append((text, lang, target)),
                              trigger_held=lambda: self.flags["held"], get_mic=lambda: None, timings=timings,
                              pipeline_factory=pipeline, monotonic=self.mono, wall=self.wall, **kw)

    def make_recorder(self, out_dir, *, device=None, on_ready=None, on_exit=None):
        rec = FakeRecorder(out_dir, device, on_ready, on_exit, self.start_delay)
        self.recorders.append(rec)
        return rec

    @property
    def rec(self):
        return self.recorders[-1]

    @property
    def job(self):
        return self.ctl.pipeline.current

    async def press(self):
        self.ctl.press()
        await settle()

    async def record(self, chunks=4):
        """A dictation that is recording: pressed, READY seen, `chunks` chunks on disk."""
        await self.press()
        self.rec.ready()
        write_chunks(self.rec.out_dir, chunks)

    def sound_names(self):
        return [s[0] for s in self.sounds]


# ------------------------------------------------------------------ defaults

def test_timings_defaults_are_the_spec_constants():
    t = Timings()
    assert (t.warmup_attempt_secs, t.warmup_max_attempts, t.warmup_tick_volume) == (1.0, 10, 0.15)
    assert (t.finalize_delay_secs, t.finalize_watchdog_secs, t.mic_error_linger_secs) == (0.3, 5.0, 2.5)
    assert t.wake_gap_secs == 3.0


# ------------------------------------------------------------------ warm-up (M:2214-2379)

def test_a_press_starts_a_job_shows_the_overlay_and_the_first_attempt(run):
    async def body():
        rig = Rig()
        await rig.press()
        ctl = rig.ctl
        assert ctl.is_warming_up and not ctl.is_recording and ctl.warmup_attempt == 1
        assert ctl.pipeline.current.gen == 1 and ctl.phase == WARMING
        assert rig.ui.texts() == ["...", "... 1/10"]
        assert rig.ui.names()[:2] == ["show_overlay", "set_text"]
        assert rig.sounds == [("Tink", 0.15)]
        assert len(rig.recorders) == 1 and rig.rec.running and rig.rec.out_dir == ctl.pipeline.current.dir
        log = log_text()
        assert "warmup: probing audio device..." in log and "warmup: attempt 1/10" in log
        assert "recording: app=App (app)" in log
        ctl.shutdown()
    run(body())


def test_ready_starts_the_recording_and_the_stream_poll(run):
    async def body():
        rig = Rig()
        await rig.press()
        rig.rec.ready()
        ctl = rig.ctl
        assert ctl.is_recording and not ctl.is_warming_up and ctl.warmup_attempt == 0
        assert ctl._warmup_timer is None and ctl.pipeline.current.timer is not None
        assert rig.ui.texts()[-1] == "" and rig.ui.count("recording_started") == 1
        assert rig.sound_names() == ["Tink", "Pop"]
        log = log_text()
        assert log.index("warmup: device ready on attempt 1") < log.index("recording: start (audio flowing)")
        await pause(0.1)                                  # the warm-up timer would have fired by now
        assert len(rig.recorders) == 1 and ctl.is_recording
        ctl.shutdown()
    run(body())


def test_the_phase_follows_the_dictation_from_idle_to_idle(run):
    async def body():
        rig = Rig()
        await rig.record(4)
        assert rig.ctl.state() == {"recording": True, "warming": False, "locked": False, "jobs": 0, "phase": RECORDING}
        rig.ctl.release()
        assert rig.ctl.phase == FINALIZING
        await until(lambda: rig.inserted)
        await until(lambda: rig.ctl.phase == IDLE)
        assert rig.ui.phases() == [WARMING, RECORDING, FINALIZING, TRANSCRIBING, IDLE]
        assert rig.inserted == [("g1s1", "en", "A|1|w1|title")]
        rig.ctl.shutdown()
    run(body())


def test_key_released_during_warm_up_cancels_it_terminates_the_recorder_and_flushes_a_queued_dictation(run):
    async def body():
        rig = Rig()
        rig.ctl.pipeline.pending.append(Pending("earlier words", "en", "T|2|w|t"))
        await rig.press()
        rec = rig.rec
        assert rec.running
        rig.ctl.release()
        assert not rig.ctl.is_warming_up and rig.ctl.warmup_attempt == 0 and rig.ctl._warmup_timer is None
        assert rec.terminations == 1 and rec.superseded and rig.ctl.recorder is None
        assert "warmup: cancelled (key released before device ready)" in log_text()
        assert rig.ui.count("hide_overlay") == 1
        assert rig.inserted == [("earlier words", "en", "T|2|w|t")]     # the queued transcript goes in now
        assert rig.ctl.pipeline.pending == []
        await pause(0.15)                                 # the cancelled warm-up never retries
        assert len(rig.recorders) == 1 and not rig.ctl.is_recording
        rig.ctl.shutdown()
    run(body())


def test_a_late_ready_after_the_key_was_released_starts_nothing(run):
    async def body():
        rig = Rig()
        await rig.press()
        rig.ctl.release()
        rig.rec.force_ready()                             # even a recorder that ignores its supersede
        ctl = rig.ctl
        assert not ctl.is_recording and not ctl.is_warming_up
        assert rig.ui.count("recording_started") == 0 and "Pop" not in rig.sound_names()
        assert ctl.pipeline.current.timer is None
        assert "recording: start" not in log_text()
        ctl.shutdown()
    run(body())


def test_ten_silent_warm_ups_show_the_mic_error_play_basso_and_hide_after_the_linger(run):
    async def body():
        rig = Rig()
        await rig.press()
        await until(lambda: not rig.ctl.is_warming_up)
        ctl = rig.ctl
        assert len(rig.recorders) == 10
        assert all(r.superseded and r.terminations == 1 for r in rig.recorders)
        assert rig.ui.texts()[-11:] == [f"... {n}/10" for n in range(1, 11)] + ["Микрофон недоступен"]
        assert rig.sound_names().count("Tink") == 10 and rig.sound_names()[-1] == "Basso"
        assert ctl.warmup_attempt == 0 and not ctl.is_recording
        log = log_text()
        assert log.count("warmup: no response, retrying...") == 9
        assert "warmup: FAILED after 10 attempts - audio device unresponsive" in log
        assert rig.ui.count("hide_overlay") == 0           # the error stays for the linger
        await until(lambda: rig.ui.count("hide_overlay") == 1)
        ctl.shutdown()
    run(body())


def test_a_press_during_the_error_linger_is_not_hidden_by_the_old_timer(run):
    async def body():
        rig = Rig(timings=Timings(warmup_attempt_secs=0.005, finalize_delay_secs=0.02, mic_error_linger_secs=0.1,
                                  click_defer_secs=0.001))
        await rig.press()
        await until(lambda: not rig.ctl.is_warming_up)
        rig.ctl.timings.warmup_attempt_secs = 5.0         # the second dictation keeps warming up
        await rig.press()                                 # inside the linger window
        assert rig.ctl.is_warming_up and rig.ctl._error_hide_timer is None
        await pause(0.2)                                  # the old timer would have fired by now
        assert rig.ctl.is_warming_up and rig.ui.count("hide_overlay") == 0
        rig.ctl.shutdown()
    run(body())


def test_a_retry_attempt_uses_the_directory_g_gen_attempt_n(run):
    async def body():
        rig = Rig()
        await rig.press()
        first = rig.rec
        job = rig.job
        job.next_chunk, job.next_seg = 5, 3               # claims of a failed attempt
        await until(lambda: len(rig.recorders) >= 2)
        second = rig.recorders[1]
        assert re.search(r"_g1$", first.out_dir.name)
        assert re.search(r"_g1_attempt2$", second.out_dir.name)
        assert second.out_dir.is_dir() and job.dir == second.out_dir
        assert (job.next_chunk, job.next_seg) == (1, 1)    # the cursors restart with the directory
        assert first.superseded and first.terminations == 1
        await until(lambda: len(rig.recorders) >= 3)
        assert re.search(r"_g1_attempt3$", rig.recorders[2].out_dir.name)
        assert "warmup: attempt 3/10" in log_text()
        rig.ctl.shutdown()
    run(body())


def test_press_while_recording_or_warming_is_a_no_op(run):
    async def body():
        rig = Rig()
        await rig.press()
        await rig.press()                                 # warming
        assert len(rig.recorders) == 1 and rig.ctl.warmup_attempt == 1 and rig.ctl.pipeline.last_gen == 1
        rig.rec.ready()
        await rig.press()                                 # recording
        assert len(rig.recorders) == 1 and rig.ctl.is_recording and rig.ctl.pipeline.last_gen == 1
        assert rig.sound_names() == ["Tink", "Pop"]
        rig.ctl.shutdown()
    run(body())


def test_release_while_idle_does_nothing(run):
    async def body():
        rig = Rig()
        rig.ctl.release()
        assert rig.ui.events == [] and rig.recorders == [] and rig.sounds == []
    run(body())


def test_a_recorder_from_the_previous_dictation_is_terminated_at_warm_up_and_its_late_output_ignored(run):
    async def body():
        rig = Rig()
        await rig.record(0)
        old = rig.rec
        rig.ctl.release()
        assert old.interrupts == 1 and old.terminations == 0     # SIGINT: still flushing its last chunk
        await until(lambda: not rig.ctl.finalization_pending)
        assert rig.ctl.recorder is old                     # the handle is kept while it may still run
        await rig.press()
        new = rig.rec
        assert new is not old
        assert old.terminations == 1 and old.superseded
        assert "warmup: terminating a still-running recorder from the previous dictation" in log_text()
        assert rig.ctl.recorder is new
        old.force_ready()                                  # a late READY of the old process
        assert rig.ctl.is_warming_up and not rig.ctl.is_recording
        old.force_exit()                                   # its slow exit must not clear the new handle
        assert rig.ctl.recorder is new
        new.ready()
        assert rig.ctl.is_recording
        rig.ctl.shutdown()
    run(body())


def test_a_recorder_that_is_still_being_created_when_the_warm_up_is_cancelled_is_terminated_when_it_appears(run):
    async def body():
        rig = Rig()
        rig.start_delay = 0.05
        rig.ctl.press()
        rec = rig.rec
        assert not rec.running                              # the process does not exist yet
        rig.ctl.release()
        assert rec.superseded and rec.terminations == 0
        await until(lambda: rec.terminations == 1)
        assert not rec.running
        rig.ctl.shutdown()
    run(body())


def test_a_recorder_that_cannot_start_is_logged_and_the_warm_up_goes_on(run):
    async def body():
        rig = Rig()

        class Broken(FakeRecorder):
            async def start(self):
                raise FileNotFoundError("pw-record")

        broken = [True]

        def factory(out_dir, *, device=None, on_ready=None, on_exit=None):
            cls = Broken if broken[0] else FakeRecorder
            rec = cls(out_dir, device, on_ready, on_exit)
            rig.recorders.append(rec)
            return rec

        rig.ctl.recorder_factory = factory
        await rig.press()
        assert "recording: ERROR - could not start the recorder (FileNotFoundError: pw-record)" in log_text()
        broken[0] = False
        await until(lambda: len(rig.recorders) >= 2 and rig.recorders[1].running)
        rig.recorders[1].ready()
        assert rig.ctl.is_recording
        rig.ctl.shutdown()
    run(body())


# ------------------------------------------------------------------ stop and finalization (M:2408-2463)

def test_stop_pins_the_target_interrupts_the_recorder_and_arms_the_finalization(run):
    async def body():
        rig = Rig()
        await rig.record(4)
        rig.focus.sig = Sig("firefox|7|w3|Page", "firefox", "Firefox")
        rig.ctl.release()
        ctl = rig.ctl
        assert not ctl.is_recording and ctl.finalization_pending
        assert rig.job.target == "firefox|7|w3|Page"
        assert rig.rec.interrupts == 1 and rig.rec.terminations == 0
        assert ctl._finalize_timer is not None and ctl._finalize_watchdog is not None
        assert rig.ui.count("recording_stopped") == 1 and rig.sound_names()[-1] == "Tink"
        assert "recording: stop" in log_text() and "insert: target at release: firefox|7|w3|Page" in log_text()
        await until(lambda: not ctl.finalization_pending)
        assert ctl._finalize_timer is None and ctl._finalize_watchdog is None   # the watchdog died with the timer
        await until(lambda: rig.inserted)
        ctl.shutdown()
    run(body())


def test_an_explicit_target_overrides_the_focus_at_release(run):
    async def body():
        rig = Rig()
        await rig.record(4)
        rig.ctl.stop_recording("pinned|1|w1|x")
        assert rig.job.target == "pinned|1|w1|x"
        assert rig.focus.calls == 1                        # only the capture at warm-up
        rig.ctl.shutdown()
    run(body())


def test_an_unknown_focus_leaves_the_target_unset_so_the_check_is_skipped(run):
    async def body():
        rig = Rig(focus=FakeFocus(None))
        await rig.record(4)
        rig.ctl.release()
        assert rig.job.target is None and "insert: target at release: None" in log_text()
        rig.ctl.shutdown()
    run(body())


def test_the_app_captured_at_the_last_attempt_is_the_one_kept(run):
    async def body():
        rig = Rig()
        await rig.press()
        rig.focus.sig = Sig("term|2|w9|sh", "gnome-terminal-server", "Terminal")
        await until(lambda: len(rig.recorders) >= 2)
        assert rig.ctl.captured_app_id == "gnome-terminal-server" and rig.ctl.captured_app_name == "Terminal"
        assert "recording: app=Terminal (gnome-terminal-server)" in log_text()
        rig.ctl.shutdown()
    run(body())


def test_the_5_s_watchdog_finalizes_when_the_0_3_s_timer_never_fires(run):
    async def body():
        rig = Rig(timings=Timings(warmup_attempt_secs=0.5, finalize_delay_secs=30.0, finalize_watchdog_secs=0.05,
                                  click_defer_secs=0.001))
        await rig.record(4)
        rig.ctl.release()
        assert rig.ctl.finalization_pending
        await until(lambda: "recovery: finalization timer delayed, starting directly" in log_text())
        ctl = rig.ctl
        assert not ctl.finalization_pending and ctl._finalize_timer is None and ctl._finalize_watchdog is None
        await until(lambda: rig.inserted)
        assert "final: dispatching tail seg 1 -> 4 chunks" in log_text()
        ctl.shutdown()
    run(body())


def test_a_re_press_inside_the_0_3_s_window_flushes_the_pending_finalization_and_still_starts_recording(run):
    async def body():
        rig = Rig(timings=Timings(warmup_attempt_secs=0.5, finalize_delay_secs=30.0, finalize_watchdog_secs=30.0,
                                  click_defer_secs=0.001))
        rig.provider.gated.add((1, 1))
        await rig.record(4)
        old_job = rig.job
        rig.ctl.release()
        assert rig.ctl.finalization_pending
        await rig.press()                                  # inside the window
        ctl = rig.ctl
        log = log_text()
        assert "recovery: flushing pending finalization, then starting the new recording" in log
        assert old_job.finalizing and old_job.total == 1
        await until(lambda: (1, 1) in rig.provider.calls)   # the segment goes out (concat runs in a thread)
        assert not ctl.finalization_pending and ctl._finalize_timer is None and ctl._finalize_watchdog is None
        assert ctl.is_warming_up and ctl.pipeline.current.gen == 2 and len(rig.recorders) == 2
        assert log.index("recovery: flushing") < log.index("pipeline: gen 2 started")
        assert "detached, it delivers its own text" in log
        rig.provider.release(1, 1)
        await until(lambda: old_job.inserted)
        assert [p.text for p in ctl.pipeline.pending] == ["g1s1"]      # queued behind the new recording
        assert rig.inserted == []
        ctl.shutdown()
    run(body())


def test_a_failing_flush_does_not_swallow_the_key_press(run):
    async def body():
        rig = Rig(timings=Timings(warmup_attempt_secs=0.5, finalize_delay_secs=30.0, finalize_watchdog_secs=30.0,
                                  click_defer_secs=0.001))
        await rig.record(4)
        rig.ctl.release()

        def boom(job=None):
            raise RuntimeError("finalize exploded")

        rig.ctl.pipeline.finalize = boom
        await rig.press()
        assert rig.ctl.is_warming_up and len(rig.recorders) == 2
        assert "final: ERROR (RuntimeError: finalize exploded)" in log_text()
        rig.ctl.shutdown()
    run(body())


def test_a_sound_that_fails_never_breaks_the_flow(run):
    async def body():
        rig = Rig()

        def broken(*args):
            raise OSError("no pw-play")

        rig.ctl._play_sound = broken
        await rig.record(4)
        rig.ctl.release()
        await until(lambda: rig.inserted)
        assert "sound: Pop failed (OSError: no pw-play)" in log_text()
        rig.ctl.shutdown()
    run(body())


# ------------------------------------------------------------------ emergency stop (M:1606-1631)

def test_emergency_stop_clears_both_timers_abandons_every_job_rescues_the_queue_and_never_inserts_afterwards(run):
    async def body():
        rig = Rig(timings=Timings(warmup_attempt_secs=0.5, finalize_delay_secs=0.03, finalize_watchdog_secs=0.1,
                                  click_defer_secs=0.001))
        rig.provider.gated.add((1, 1))
        await rig.record(4)
        first_rec, first_job = rig.rec, rig.job
        rig.ctl.release()
        await until(lambda: first_job.finalizing)           # gen 1 is transcribing (gated)
        await rig.press()                                   # gen 2 takes over; gen 1 is detached
        second_job = rig.job
        rig.rec.ready()
        write_chunks(rig.rec.out_dir, 4)
        rig.ctl.pipeline.pending.append(Pending("done earlier", "en", "T|1|w|t"))
        rig.ctl.release()                                   # finalization of gen 2 is armed
        ctl = rig.ctl
        assert ctl.finalization_pending and ctl._finalize_timer is not None and ctl._finalize_watchdog is not None
        second_rec = rig.rec

        rescued = ctl.emergency_stop()

        assert rescued == "done earlier" and rig.clipboard == ["done earlier"]
        assert not ctl.finalization_pending and ctl._finalize_timer is None and ctl._finalize_watchdog is None
        assert not ctl.is_recording and not ctl.recording_locked
        assert first_job.abandoned and second_job.abandoned and ctl.pipeline.live == {}
        assert rig.notes == ["Stopped - the earlier dictation is on the clipboard"]
        assert rig.ui.count("hide_overlay") >= 1
        log = log_text()
        assert log.index("emergency stop") < log.index("pipeline: gen 1 abandoned")
        rig.provider.release(1, 1)
        await pause(0.25)                                   # past the timer and the watchdog
        assert rig.inserted == []                           # nothing was inserted afterwards
        assert "final: gen 2 START" not in log_text()
        assert "gen 1 seg 1 cancelled" in log_text()            # the running request is cancelled too
        assert first_rec.terminations == 1 and second_rec.terminations == 1   # the first at warm-up, the second now
        ctl.shutdown()
    run(body())


def test_emergency_stop_terminates_the_running_recorder_and_reports_a_plain_stop(run):
    async def body():
        rig = Rig()
        await rig.record(4)
        rec = rig.rec
        job = rig.job
        assert rig.ctl.emergency_stop() is None
        assert rec.terminations == 1 and rec.interrupts == 0
        assert rig.ctl.recorder is rec                      # the handle stays until the exit callback
        assert job.abandoned and job.timer is None
        assert rig.notes == ["Stopped"] and rig.ui.count("recording_stopped") == 1
        assert rig.ctl.phase == IDLE
        rec.exit()
        assert rig.ctl.recorder is None
        await pause(0.1)
        assert rig.inserted == []
        rig.ctl.shutdown()
    run(body())


def test_a_segment_that_comes_back_after_an_emergency_stop_is_dropped(run):
    async def body():
        rig = Rig(provider=FakeProvider(delays={(1, 1): 0.05}))
        await rig.record(4)
        rig.ctl.release()
        await until(lambda: (1, 1) in rig.provider.calls)
        rig.ctl.emergency_stop()
        await pause(0.12)
        assert rig.inserted == [] and rig.ctl.pipeline.live == {}
        rig.ctl.shutdown()
    run(body())


def test_the_next_dictation_works_after_an_emergency_stop(run):
    async def body():
        rig = Rig()
        await rig.record(4)
        rig.ctl.emergency_stop()
        await rig.record(4)
        assert rig.ctl.is_recording and rig.job.gen == 2
        rig.ctl.release()
        await until(lambda: rig.inserted)
        assert rig.inserted[0][0] == "g2s1"
        rig.ctl.shutdown()
    run(body())


# ------------------------------------------------------------------ lock and overlay (M:1120-1197)

def test_lock_ignores_the_release_until_unlock(run):
    async def body():
        rig = Rig()
        rig.flags["held"] = True
        await rig.record(4)
        ctl = rig.ctl
        ctl.overlay_click("lock", "down")
        ctl.overlay_click("lock", "up")
        assert ctl.recording_locked and ("lock_changed", True) in rig.ui.events
        assert "overlay: dictation locked (hands-free)" in log_text()
        ctl.release()                                       # the trigger comes up: ignored
        rig.flags["held"] = False
        ctl.release()
        assert ctl.is_recording and "recording: stop" not in log_text()
        assert ctl.state()["locked"] is True
        # unlocking with the trigger still down leaves the stop to the trigger
        rig.flags["held"] = True
        ctl.overlay_click("lock", "down")
        ctl.overlay_click("lock", "up")
        await pause(0.02)
        assert not ctl.recording_locked and ctl.is_recording
        assert "overlay: dictation unlocked" in log_text()
        ctl.release()
        assert not ctl.is_recording and ctl.finalization_pending
        ctl.shutdown()
    run(body())


def test_unlock_while_the_trigger_is_up_stops_on_mouse_up_with_the_mouse_down_target(run):
    async def body():
        rig = Rig()
        rig.flags["held"] = True
        await rig.record(4)
        ctl = rig.ctl
        ctl.overlay_click("lock", "down")
        ctl.overlay_click("lock", "up")
        rig.flags["held"] = False
        ctl.release()
        assert ctl.is_recording and ctl.recording_locked    # still locked, the release was ignored

        rig.focus.sig = "A|1|w1|title"
        ctl.overlay_click("lock", "down")                   # unlock: the target is taken now
        assert not ctl.recording_locked and ctl.is_recording
        rig.focus.sig = "overlay-host|9|w0|x"               # the click pulled the focus away
        ctl.overlay_click("lock", "up")
        assert ctl.is_recording                             # not at once: after the defer
        await until(lambda: not ctl.is_recording)
        assert rig.job.target == "A|1|w1|title"
        assert "insert: target at release: A|1|w1|title" in log_text()
        assert ctl.finalization_pending
        ctl.shutdown()
    run(body())


def test_the_lock_click_uses_the_focus_the_client_reported_at_mouse_down(run):
    async def body():
        rig = Rig()
        await rig.record(4)
        ctl = rig.ctl
        ctl.overlay_click("lock", "down", focus="X|5|w5|chat")
        ctl.overlay_click("lock", "up")                     # locked: nothing stops
        ctl.overlay_click("lock", "down", focus=Sig("Y|6|w6|doc"))
        ctl.overlay_click("lock", "up")
        await until(lambda: not ctl.is_recording)
        assert rig.job.target == "Y|6|w6|doc"
        ctl.shutdown()
    run(body())


def test_the_pin_does_nothing_when_nothing_is_recording(run):
    async def body():
        rig = Rig()
        rig.ctl.overlay_click("lock", "down")
        rig.ctl.overlay_click("lock", "up")
        assert not rig.ctl.recording_locked and ("lock_changed", True) not in rig.ui.events
    run(body())


def test_x_during_warm_up_cancels_it(run):
    async def body():
        rig = Rig()
        await rig.press()
        rec = rig.rec
        rig.ctl.overlay_click("close", "down")
        assert rig.ui.count("hide_overlay") == 1            # hidden at once
        assert "overlay: X close" in log_text()
        await until(lambda: not rig.ctl.is_warming_up)
        ctl = rig.ctl
        assert rec.superseded and not rec.running and ctl._warmup_timer is None and ctl.recorder is None
        assert rig.notes == ["Stopped"] and rig.job.abandoned
        await pause(0.12)                                   # no retry follows
        assert len(rig.recorders) == 1 and not ctl.is_recording
        ctl.shutdown()
    run(body())


def test_x_while_recording_is_an_emergency_stop_and_while_idle_only_hides(run):
    async def body():
        rig = Rig()
        await rig.record(4)
        rec = rig.rec
        rig.ctl.overlay_click("close", "down")
        await until(lambda: not rig.ctl.is_recording)
        assert rec.terminations == 1 and rig.notes == ["Stopped"] and not rig.ctl.overlay_pinned
        rig.notes.clear()
        rig.ctl.overlay_click("close", "down")              # idle now: no emergency stop
        await pause(0.02)
        assert rig.notes == []
        rig.ctl.shutdown()
    run(body())


def test_the_background_pins_the_overlay_and_unpinning_mid_recording_keeps_it(run):
    async def body():
        rig = Rig()
        await rig.record(4)
        ctl = rig.ctl
        ctl.overlay_click("bg", "down")
        assert not ctl.overlay_pinned                       # only the release toggles
        ctl.overlay_click("bg", "up")
        assert ctl.overlay_pinned and ("pinned_changed", True) in rig.ui.events and "overlay pinned" in log_text()
        ctl.overlay_click("bg", "up")                       # unpin while recording
        assert not ctl.overlay_pinned and "overlay unpinned" in log_text()
        assert rig.ui.count("hide_overlay") == 0            # the overlay stays on screen
        ctl.release()
        ctl.overlay_click("bg", "up")                       # pin after the stop...
        assert ctl.overlay_pinned
        ctl.hide_overlay()                                  # ...survives a soft hide
        assert rig.ui.count("hide_overlay") == 0
        ctl.overlay_click("bg", "up")                       # unpin, not recording: hides
        assert rig.ui.count("hide_overlay") == 1
        ctl.shutdown()
    run(body())


def test_a_new_overlay_clears_pinned_and_locked(run):
    async def body():
        rig = Rig()
        await rig.record(4)
        rig.ctl.emergency_stop()
        rig.ctl.overlay_pinned = rig.ctl.recording_locked = True
        await rig.press()
        assert not rig.ctl.overlay_pinned and not rig.ctl.recording_locked
        assert rig.ui.count("show_overlay") == 2
        rig.ctl.shutdown()
    run(body())


# ------------------------------------------------------------------ sleep recovery (M:2804-2822)

def test_a_wall_clock_gap_with_a_pending_finalization_finalizes(run):
    async def body():
        rig = Rig(timings=Timings(warmup_attempt_secs=0.5, finalize_delay_secs=30.0, finalize_watchdog_secs=30.0,
                                  click_defer_secs=0.001))
        await rig.record(4)
        rig.ctl.release()
        assert rig.ctl.finalization_pending
        rig.mono.advance(0.5)
        rig.wall.advance(60.0)                              # the machine slept for a minute
        assert rig.ctl.check_wake() is True
        ctl = rig.ctl
        log = log_text()
        assert "system: woke from sleep" in log
        assert "system: finalization timer was lost across sleep, resuming now" in log
        assert not ctl.finalization_pending and ctl._finalize_timer is None and ctl._finalize_watchdog is None
        await until(lambda: rig.inserted)
        ctl.shutdown()
    run(body())


def test_a_wall_clock_gap_while_recording_forces_a_stop(run):
    async def body():
        rig = Rig()
        await rig.record(4)
        rig.ctl.recording_locked = True                     # even a locked dictation ends
        rig.wall.advance(10.0)
        assert rig.ctl.check_wake() is True
        assert not rig.ctl.is_recording and rig.ctl.finalization_pending
        assert "system: recording was still active across sleep, forcing stop" in log_text()
        await until(lambda: rig.inserted)
        rig.ctl.shutdown()
    run(body())


def test_a_gap_of_3_s_or_less_and_a_stalled_loop_are_not_a_sleep(run):
    async def body():
        rig = Rig()
        await rig.record(4)
        for mono, wall in ((1.0, 1.0), (1.0, 4.0), (30.0, 30.0), (0.0, 0.0)):
            rig.mono.advance(mono)
            rig.wall.advance(wall)
            assert rig.ctl.check_wake() is False            # gap exactly 3 s, or both clocks moved alike
        assert rig.ctl.is_recording and "woke from sleep" not in log_text()
        rig.wall.advance(3.5)
        assert rig.ctl.check_wake() is True
        rig.ctl.shutdown()
    run(body())


def test_a_wake_with_nothing_running_only_logs_it(run):
    async def body():
        rig = Rig()
        rig.wall.advance(100.0)
        assert rig.ctl.check_wake() is True
        assert "system: woke from sleep" in log_text() and "forcing stop" not in log_text()
    run(body())


def test_the_ticker_runs_the_sleep_detector(run):
    async def body():
        rig = Rig()
        await rig.record(4)
        rig.ctl.start()
        rig.wall.advance(30.0)
        await until(lambda: "system: recording was still active across sleep, forcing stop" in log_text())
        assert not rig.ctl.is_recording
        rig.ctl.shutdown()
        assert rig.ctl._tick_handle is None
    run(body())


# ------------------------------------------------------------------ shutdown and the real recorder

def test_shutdown_terminates_the_recorder_and_cancels_the_timers(run):
    async def body():
        rig = Rig()
        await rig.record(4)
        rec = rig.rec
        rig.ctl.release()
        rig.ctl.start()
        rig.ctl.shutdown()
        assert rec.terminations == 1 and rec.superseded
        assert rig.ctl._finalize_timer is None and rig.ctl._finalize_watchdog is None and rig.ctl._tick_handle is None
        await pause(0.1)
        assert rig.inserted == []
    run(body())


def test_the_real_recorder_process_drives_a_dictation_end_to_end_without_audio_hardware(run):
    async def body():
        rig = Rig(timings=Timings(warmup_attempt_secs=5.0, finalize_delay_secs=0.3, finalize_watchdog_secs=5.0))
        rig.ctl.recorder_factory = default_recorder_factory(source=f"file:{EN_HELLO}", speed=50)
        rig.ctl.press()
        recorder = rig.ctl.recorder                         # the file ends fast: it may exit before the key is up
        await until(lambda: rig.ctl.is_recording, timeout=10)
        await recorder.wait()                               # the whole file has been cut into chunks
        rig.ctl.release()
        await until(lambda: rig.inserted, timeout=10)
        assert rig.inserted[0][0] == "g1s1"
        assert any(p.name.startswith("chunk_") for p in rig.job.dir.iterdir())
        assert "recording: captured" in log_text() and rig.ctl.recorder is None
        rig.ctl.shutdown()
    run(body())
