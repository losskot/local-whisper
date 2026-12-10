"""Tests of the fixes for the M2 audit findings BUG-1, BUG-2, BUG-4 and DEV-5.

The audit tests next to this file are the reproductions; these pin the edges of the fixes: what the
failure notice does not fire on (silence, partial text, an emergency stop), what the chord-guard cancel
leaves behind (no sound, no job, no insertion, a clean next press) and what the second focus check
changes about the insertion. Fakes only: recorders, providers, notifications and the inserter are lists.
"""

import asyncio

import pytest

from localwhisper import recent
from localwhisper.actions import ActionHooks
from localwhisper.controller import IDLE
from localwhisper.hotkey import CANCEL, EvdevReader, HoldTracker, TriggerSpec
from tests.audit.rigs import (Backend, FakeFocus, InsRig, ProviderError, Result, Rig, Sig, Timings, log_text,
                              pause, scripted_provider, set_setting, settle, until, write_chunks)
from tests.unit.test_controller import FakeProvider


@pytest.fixture(autouse=True)
def _clean_recent():
    recent.entries.clear()
    yield
    recent.entries.clear()


REFUSED = ProviderError("connect", "connection refused")
SLOW = Timings(warmup_attempt_secs=5.0, finalize_delay_secs=30.0, finalize_watchdog_secs=30.0, click_defer_secs=0.001)


# ------------------------------------------------------------------ BUG-2: a failed segment is not silence (SPEC 10.5)

def test_backend_marks_the_empty_result_of_a_failed_last_stage_and_equality_ignores_it(run):
    async def body():
        backend = Backend([scripted_provider([REFUSED])], gen=1)
        result = await backend.transcribe("/seg.wav", "en", "", seg=1)
        assert result == Result("", None)                  # the old contract: empty text, no language
        assert result.error == "connection refused"        # the new information
        silent = await Backend([scripted_provider([""])], gen=1).transcribe("/seg.wav", "en", "", seg=1)
        assert silent.error is None
    run(body())


def test_every_provider_failing_notifies_and_shows_the_error_on_the_overlay_for_a_moment(run):
    async def body():
        rig = Rig(provider=scripted_provider([REFUSED]))
        await rig.record(4)
        rig.ctl.release()
        await until(lambda: rig.notes, 5)
        assert rig.notes == ["Transcription failed: connection refused"]
        assert rig.inserted == []
        assert "Transcription failed: connection refused" in rig.ui.texts()
        assert rig.ui.count("hide_overlay") == 0           # still showing the error
        await until(lambda: rig.ui.count("hide_overlay") == 1, 2)   # mic_error_linger_secs of the rig: 0.15 s
        assert rig.ctl.phase == IDLE
        assert "every provider failed - Transcription failed: connection refused" in log_text()
        rig.ctl.shutdown()
    run(body())


def test_a_segment_that_came_back_empty_because_of_silence_does_not_notify(run):
    async def body():
        rig = Rig(provider=scripted_provider([""]))
        await rig.record(4)
        rig.ctl.release()
        await until(lambda: rig.ui.count("hide_overlay") == 1, 5)
        await pause(0.2)
        assert rig.notes == [] and rig.inserted == []
        assert not any("Transcription failed" in text for text in rig.ui.texts())
        rig.ctl.shutdown()
    run(body())


def test_text_from_another_segment_means_no_failure_notice_but_the_text_is_inserted(run):
    async def body():
        rig = Rig(provider=scripted_provider([REFUSED, "second part"]))
        rig.ctl.pipeline.segment_secs = 2
        await rig.record(4)
        rig.ctl.release()
        await until(lambda: rig.inserted, 5)
        assert rig.inserted[0][0] == "second part"
        assert rig.notes == []
        rig.ctl.shutdown()
    run(body())


def test_a_job_whose_segments_all_failed_or_were_silent_still_reports_the_failure(run):
    async def body():
        rig = Rig(provider=scripted_provider(["", REFUSED]))
        rig.ctl.pipeline.segment_secs = 2
        await rig.record(4)
        rig.ctl.release()
        await until(lambda: rig.notes, 5)
        assert rig.notes == ["Transcription failed: connection refused"]
        rig.ctl.shutdown()
    run(body())


def test_a_new_recording_cancels_the_hide_of_the_error_text(run):
    async def body():
        rig = Rig(provider=scripted_provider([REFUSED]), timings=Timings(
            warmup_attempt_secs=5.0, finalize_delay_secs=0.02, finalize_watchdog_secs=0.5, mic_error_linger_secs=0.3,
            click_defer_secs=0.001))
        await rig.record(4)
        rig.ctl.release()
        await until(lambda: rig.notes, 5)
        hides = rig.ui.count("hide_overlay")
        await rig.press()                                   # the next dictation starts while the error is shown
        rig.rec.ready()
        await pause(0.5)                                    # longer than the error linger
        assert rig.ui.count("hide_overlay") == hides        # the stale hide did not kill the new overlay
        assert rig.ctl.is_recording
        rig.ctl.shutdown()
    run(body())


def test_an_emergency_stop_after_a_dead_provider_gives_no_failure_notice(run):
    async def body():
        gate = asyncio.Event()

        class Slow(FakeProvider):
            async def transcribe(self, wav, lang, prompt, timeout=60, label=None):
                await gate.wait()
                raise REFUSED

        rig = Rig(provider=Slow())
        await rig.record(4)
        rig.ctl.release()
        await until(lambda: rig.ctl.pipeline.live and rig.ctl.pipeline.current.finalizing, 5)
        rig.ctl.emergency_stop()
        gate.set()
        await pause(0.2)
        assert [n for n in rig.notes if n.startswith("Transcription failed")] == []
        rig.ctl.shutdown()
    run(body())


# ------------------------------------------------------------------ DEV-5: a chord-guard cancel is silent (SPEC 4.2)

def test_a_chord_cancel_while_recording_is_silent_and_leaves_the_controller_idle(run):
    async def body():
        rig = Rig(timings=SLOW)
        await rig.record(2)
        job = rig.job
        rig.sounds.clear()
        rig.ctl.chord_cancel()
        assert rig.sounds == []                              # no Tink, no Pop, no Glass
        assert not rig.ctl.is_recording and not rig.ctl.is_warming_up and not rig.ctl.finalization_pending
        assert rig.ctl.phase == IDLE
        assert rig.rec.terminations == 1 and rig.rec.interrupts == 0
        assert job.abandoned and job.gen not in rig.ctl.pipeline.live
        assert rig.ui.count("recording_stopped") == 1 and rig.ui.count("hide_overlay") == 1
        await pause(0.1)
        assert rig.provider.calls == [] and rig.inserted == [] and rig.notes == []
        log = log_text()
        assert "final: gen" not in log and "recording: stop" not in log
        assert "recording: cancelled (another key went down right after the trigger)" in log
        rig.ctl.shutdown()
    run(body())


def test_the_release_after_a_chord_cancel_does_nothing_and_the_next_press_records_normally(run):
    async def body():
        rig = Rig(timings=Timings(warmup_attempt_secs=5.0, finalize_delay_secs=0.02, finalize_watchdog_secs=0.5,
                                  click_defer_secs=0.001))
        await rig.record(2)
        rig.ctl.chord_cancel()
        rig.sounds.clear()
        rig.ctl.release()                                    # the trigger key goes up: nothing is recording
        assert rig.sounds == [] and not rig.ctl.finalization_pending
        await rig.record(4)
        assert rig.job.gen == 2
        rig.ctl.release()
        await until(lambda: rig.inserted, 5)
        assert rig.inserted == [("g2s1", "en", "A|1|w1|title")]
        rig.ctl.shutdown()
    run(body())


def test_a_chord_cancel_during_the_warm_up_takes_the_path_of_a_release_before_ready(run):
    async def body():
        rig = Rig(timings=SLOW)
        await rig.press()
        assert rig.ctl.is_warming_up
        rig.ctl.chord_cancel()
        assert not rig.ctl.is_warming_up and rig.rec.terminations == 1
        assert rig.ctl.phase == IDLE
        assert "warmup: cancelled (key released before device ready)" in log_text()
        rig.ctl.shutdown()
    run(body())


def test_a_chord_cancel_is_ignored_while_the_dictation_is_locked_and_when_idle(run):
    async def body():
        rig = Rig(timings=SLOW)
        rig.ctl.chord_cancel()                               # idle: nothing to cancel
        await rig.record(2)
        rig.ctl.toggle_lock()
        assert rig.ctl.recording_locked
        rig.ctl.chord_cancel()
        assert rig.ctl.is_recording and rig.rec.terminations == 0
        rig.ctl.shutdown()
    run(body())


def test_a_chord_cancel_drops_only_its_own_job_an_earlier_one_still_delivers(run):
    async def body():
        rig = Rig(timings=SLOW)
        rig.provider.gated.add((1, 1))
        await rig.record(4)
        rig.ctl.release()
        await rig.press()                                    # re-press inside the window: gen 1 is flushed
        rig.rec.ready()
        write_chunks(rig.rec.out_dir, 2)
        assert rig.job.gen == 2 and rig.ctl.is_recording
        rig.ctl.chord_cancel()                               # Right Ctrl + C
        assert rig.ctl.phase != IDLE                         # gen 1 is still transcribing
        rig.provider.release(1, 1)
        await until(lambda: rig.inserted, 5)
        assert rig.inserted[0][0] == "g1s1"
        assert rig.provider.calls == [(1, 1)]
        rig.ctl.shutdown()
    run(body())


def test_the_chord_cancel_cancels_a_segment_already_streaming(run):
    async def body():
        rig = Rig(timings=SLOW)
        rig.provider.gated.add((1, 1))
        rig.ctl.pipeline.segment_secs = 2
        rig.ctl.pipeline.min_stream_group = 1
        await rig.record(8)
        await until(lambda: rig.provider.calls, 5)           # segment 1 was dispatched while recording
        job = rig.job
        rig.ctl.chord_cancel()
        await settle()
        assert job.tasks == {} and job.abandoned
        rig.provider.release(1, 1)
        await pause(0.1)
        assert rig.inserted == []
        rig.ctl.shutdown()
    run(body())


def test_the_reader_of_the_controller_sends_a_cancel_to_chord_cancel_and_a_release_to_release():
    rig = Rig()
    reader = EvdevReader.for_controller(rig.ctl, HoldTracker(TriggerSpec.parse("rightctrl")))
    assert reader._callbacks[CANCEL] == rig.ctl.chord_cancel
    assert reader._callbacks["release"] == rig.ctl.release and reader._callbacks["press"] == rig.ctl.press
    own = lambda: None                                       # noqa: E731
    assert EvdevReader.for_controller(rig.ctl, HoldTracker(TriggerSpec.parse("rightctrl")),
                                      on_cancel=own)._callbacks[CANCEL] is own


# ------------------------------------------------------------------ BUG-1: the focus is re-checked just before the insertion (SPEC 8.3)

def hooks_sleeping(rig, seconds):
    set_setting("actions.py", f"import time\n\ndef before_insert(ctx):\n    time.sleep({seconds})\n")
    rig.ctl.hooks = ActionHooks(inserter=rig.mem, notify=rig.notes.append)


def test_a_focus_that_moves_during_a_slow_hook_is_treated_like_one_that_moved_before_it(run):
    async def body():
        set_setting("enter", "on")
        rig = InsRig()
        hooks_sleeping(rig, 0.25)
        await rig.dictate(4)
        await until(lambda: rig.ctl.inserting)
        rig.focus.sig = Sig("B|2|w2|other", "other", "Other")
        await rig.finished()
        await pause(0.15)
        assert [(t, m) for t, m, _a in rig.mem.inserts] == [("G1s1", "copy")]
        assert rig.mem.enters == 0                           # Return only follows a real paste
        assert rig.sound_names().count("Glass") == 2
        assert rig.ctl.last_insertion["misdirected"] is True
        assert rig.ctl.last_insertion["display"] == "CLIPBOARD: G1s1 [EN]"
        log = log_text()
        assert log.count("insert: focus moved since the key was released -- clipboard only") == 1
        assert "  target: A|1|w1|title" in log and "  now:    B|2|w2|other" in log
        rig.ctl.shutdown()
    run(body())


def test_a_focus_that_stays_put_during_a_slow_hook_still_pastes(run):
    async def body():
        set_setting("enter", "on")
        rig = InsRig()
        hooks_sleeping(rig, 0.1)
        await rig.dictate(4)
        await rig.finished()
        await pause(0.15)
        assert [(t, m) for t, m, _a in rig.mem.inserts] == [("G1s1", "paste")]
        assert rig.mem.enters == 1
        assert rig.ctl.last_insertion["misdirected"] is False
        assert "focus moved" not in log_text()
        rig.ctl.shutdown()
    run(body())


def test_a_focus_that_moved_and_came_back_during_the_hook_pastes(run):
    """Only the state at the insertion counts: the target is where the text is going to land."""
    async def body():
        rig = InsRig()
        hooks_sleeping(rig, 0.25)
        await rig.dictate(4)
        await until(lambda: rig.ctl.inserting)
        original = rig.focus.sig
        rig.focus.sig = Sig("B|2|w2|other", "other", "Other")
        await pause(0.05)
        rig.focus.sig = original
        await rig.finished()
        assert [(t, m) for t, m, _a in rig.mem.inserts] == [("G1s1", "paste")]
        rig.ctl.shutdown()
    run(body())


def test_copy_mode_makes_no_focus_lookups_at_the_insertion(run):
    async def body():
        set_setting("output", "copy")
        rig = InsRig()
        await rig.dictate(4)
        await rig.finished()
        calls = rig.focus.calls                              # press, release and nothing at the insertion
        assert [(t, m) for t, m, _a in rig.mem.inserts] == [("G1s1", "copy")]
        assert calls <= 3
        rig.ctl.shutdown()
    run(body())
