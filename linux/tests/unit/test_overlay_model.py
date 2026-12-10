"""The overlay and state model (SPEC 10), the insertion flow (SPEC 8.1) and the feed harness
pieces that need no server (PLAN T8b).

The first half drives `OverlayModel` alone with a fake clock. The second half runs a real
`Controller` with the model as its `ui`, the in-memory inserter, a fake provider and a fake
recorder, so the text states, the bars and `finishInsertion` are observed end to end.
"""

import asyncio
import json
import math
import re
from functools import partial

import pytest

from localwhisper import config, paths, recent
from localwhisper.controller import Controller, InsertCtx, MemoryInserter, Timings
from localwhisper.netutil import ProviderError
from localwhisper.overlay_model import (BAR_MAX, BG_COLOR, BG_PINNED, BG_UNPINNED, INITIAL_TEXT, OverlayModel, Pulse,
                                        format_timer)
from localwhisper.pipeline import PipelineManager
from localwhisper.providers import Backend, Provider
from tests.unit.test_controller import (Clock, FakeFocus, FakeProvider, FakeRecorder, Sig, log_text, pause, settle,
                                        until, write_chunks)


# ================================================================ the model alone

class Model:
    """A model with a fake clock and the list of every emitted snapshot."""

    def __init__(self):
        self.clock = Clock(500.0)
        self.emitted = []
        self.m = OverlayModel(emit=self.emitted.append, clock=self.clock)

    def recording(self):
        self.m.show_overlay()
        self.m.recording_started()
        return self.m

    def at(self, secs):
        """Advance to `secs` of recording and run the clock tick."""
        self.clock.now = 500.0 + secs
        self.m.tick()

    @property
    def bars(self):
        return self.m.snapshot()["bars"]


def test_a_fresh_overlay_is_the_mac_createOverlay_state():
    h = Model()
    h.m.show_overlay()
    snap = h.m.snapshot()
    assert snap == {"t": "overlay", "visible": True, "text": INITIAL_TEXT, "timer": "", "dot": False, "locked": False,
                    "pinned": False, "pin_visible": True, "bg": list(BG_COLOR),
                    "bars": {"rec": 0.0, "sub": 0.0, "done": 0.0, "visible": False, "scale_secs": 60}}
    assert INITIAL_TEXT == "Listening..."
    assert h.m.widths() == {"rec": 1, "sub": 0, "done": 0}          # the recording bar is never narrower than a pixel


def test_the_snapshot_has_the_shape_of_the_overlay_event_of_the_ui_protocol():
    h = Model()
    snap = h.recording() and h.m.snapshot()
    assert {"t", "visible", "text", "timer", "dot", "locked", "pinned", "pin_visible", "bars"} <= set(snap)
    assert {"rec", "sub", "done", "visible"} <= set(snap["bars"])
    json.dumps(snap)                                                # it goes over the socket as JSON


def test_bars_at_10_seconds_are_a_tenth_over_sixty_and_the_scale_grows_at_55_and_115():
    h = Model()
    h.recording()
    h.at(10)
    assert h.bars["rec"] == pytest.approx(10 / 60) and h.bars["scale_secs"] == 60 and h.bars["visible"] is True
    assert h.m.widths()["rec"] == math.floor(10 / 60 * BAR_MAX) == 70
    h.at(54)
    assert h.bars["scale_secs"] == 60
    h.at(55)                                                        # elapsed >= scale - 5: 60 becomes 120
    assert h.bars["scale_secs"] == 120 and h.bars["rec"] == pytest.approx(55 / 120)
    h.at(114)
    assert h.bars["scale_secs"] == 120
    h.at(115)                                                       # then 120 becomes 180
    assert h.bars["scale_secs"] == 180 and h.bars["rec"] == pytest.approx(115 / 180)
    h.at(175)
    assert h.bars["scale_secs"] == 240


def test_the_scale_grows_once_per_update_even_after_a_stall():
    h = Model()
    h.recording()
    h.at(200)                                                       # a stalled loop: no ticks for 200 s
    assert h.bars["scale_secs"] == 120 and h.bars["rec"] == 1.0     # one step per updateProgressBar (an `if`, M:1521)
    h.at(201)
    assert h.bars["scale_secs"] == 180


def test_after_stop_the_scale_and_the_rec_fraction_are_frozen():
    h = Model()
    h.recording()
    h.at(54)
    h.clock.now = 500.0 + 54.9
    h.m.recording_stopped()
    assert h.m.recorded_secs == pytest.approx(54.9)
    h.m.progress_changed()
    drawn = (h.bars["scale_secs"], h.bars["rec"])
    assert drawn == (60, pytest.approx(54.9 / 60))                  # drawn from the frozen elapsed time
    h.clock.now += 500                                              # transcription takes a long time
    for _ in range(5):
        h.m.progress_changed()
        h.m.tick()
    assert (h.bars["scale_secs"], h.bars["rec"]) == drawn


def test_a_stop_after_the_threshold_but_before_the_tick_grows_the_scale_exactly_once():
    h = Model()
    h.recording()
    h.at(50)
    h.clock.now = 500.0 + 56                                        # 56 s: past 55, the tick has not fired yet
    h.m.recording_stopped()
    h.m.progress_changed()
    assert h.bars["scale_secs"] == 120
    h.m.progress_changed()
    h.m.progress_changed()
    assert h.bars["scale_secs"] == 120                              # frozen elapsed is below 115: no further growth
    assert h.bars["rec"] == pytest.approx(56 / 120)


@pytest.mark.parametrize("secs,text", [(1, "0:01"), (9.9, "0:09"), (59.99, "0:59"), (65, "1:05"), (600, "10:00"), (3725, "62:05")])
def test_the_timer_is_m_ss_of_the_whole_elapsed_seconds(secs, text):
    h = Model()
    h.recording()
    h.at(secs)
    assert h.m.snapshot()["timer"] == text == format_timer(secs)


def test_the_timer_is_empty_until_the_first_tick_and_the_dot_shows_from_the_start():
    h = Model()
    h.recording()
    assert h.m.snapshot()["timer"] == "" and h.m.snapshot()["dot"] is True


def test_stopping_hides_the_dot_the_timer_text_and_the_pin():
    h = Model()
    h.recording()
    h.at(7)
    assert h.m.snapshot()["timer"] == "0:07" and h.m.snapshot()["pin_visible"] is True
    h.m.recording_stopped()
    snap = h.m.snapshot()
    assert snap["dot"] is False and snap["timer"] == "" and snap["pin_visible"] is False
    h.at(30)                                                        # no more clock after the stop
    assert h.m.snapshot()["timer"] == ""


def test_the_pin_follows_the_lock_and_is_shown_again_by_a_lock_event():
    h = Model()
    h.recording()
    h.m.lock_changed(True)
    assert (h.m.snapshot()["locked"], h.m.snapshot()["pin_visible"]) == (True, True)
    h.m.lock_changed(False)
    assert h.m.snapshot()["locked"] is False
    h.m.recording_stopped()
    assert h.m.snapshot()["pin_visible"] is False
    h.m.show_overlay()                                              # a new overlay starts neither pinned nor locked
    assert (h.m.snapshot()["locked"], h.m.snapshot()["pin_visible"]) == (False, True)


def test_pinned_and_unpinned_backgrounds_are_data_and_unpinned_is_not_the_fresh_alpha():
    assert BG_COLOR == (0.93, 0.93, 0.95, 0.50)
    assert BG_PINNED == (0.85, 0.89, 0.97, 0.55)
    assert BG_UNPINNED == (0.93, 0.93, 0.95, 0.38)
    h = Model()
    h.m.show_overlay()
    h.m.pinned_changed(True)
    assert h.m.snapshot()["pinned"] is True and h.m.snapshot()["bg"] == list(BG_PINNED)
    h.m.pinned_changed(False)
    assert h.m.snapshot()["pinned"] is False and h.m.snapshot()["bg"] == list(BG_UNPINNED)
    h.m.show_overlay()
    assert h.m.snapshot()["bg"] == list(BG_COLOR) and h.m.snapshot()["pinned"] is False


def test_set_text_is_ignored_without_an_overlay_and_a_hidden_overlay_keeps_nothing_to_draw():
    h = Model()
    h.m.set_text("lost")
    h.m.recording_started()                                         # M:1539 `if not overlay then return end`
    assert h.m.snapshot()["text"] == INITIAL_TEXT and h.m.snapshot()["dot"] is False and h.emitted == []
    h.m.show_overlay()
    h.m.set_text("kept")
    h.m.hide_overlay()
    assert h.m.snapshot()["visible"] is False
    h.m.set_text("after hide")
    assert h.m.snapshot()["text"] == "kept"


def test_progress_full_flashes_both_bars_to_the_scale_and_hide_progress_bar_hides_them():
    h = Model()
    h.recording()
    h.at(20)
    h.m.recording_stopped()
    h.m.progress_full()
    assert (h.bars["sub"], h.bars["done"]) == (1.0, 1.0) and h.bars["visible"] is True
    assert h.m.widths()["sub"] == h.m.widths()["done"] == BAR_MAX
    h.m.hide_progress_bar()
    assert h.bars["visible"] is False and (h.bars["sub"], h.bars["done"]) == (1.0, 1.0)     # colours stay, alpha 0


def test_submitted_and_done_bars_are_their_counters_over_the_scale_capped_at_one():
    h = Model()
    h.recording()
    h.m.submitted_secs, h.m.transcribed_secs = 12, 6
    h.m.progress_changed()
    assert (h.bars["sub"], h.bars["done"]) == (pytest.approx(12 / 60), pytest.approx(6 / 60))
    h.m.submitted_secs = 500
    h.m.progress_changed()
    assert h.bars["sub"] == 1.0


def test_a_new_recording_starts_from_zero_with_the_scale_back_at_sixty():
    h = Model()
    h.recording()
    h.at(60)
    h.m.recording_stopped()
    h.m.hide_overlay()
    h.clock.now += 1000
    h.m.show_overlay()
    h.m.recording_started()
    assert h.bars["scale_secs"] == 60 and h.bars["rec"] == 0.0 and h.m.recorded_secs is None
    assert (h.m.submitted_secs, h.m.transcribed_secs) == (0, 0)


def test_emission_is_on_change_only_and_every_tick_while_recording():
    h = Model()
    h.m.show_overlay()
    h.m.set_text("a")
    h.m.set_text("a")                                               # unchanged: nothing is sent
    assert [e["text"] for e in h.emitted] == [INITIAL_TEXT, "a"]
    h.m.recording_started()
    sent = len(h.emitted)
    for s in (1, 2, 3):
        h.at(s)
    assert len(h.emitted) == sent + 3                               # one per second: the timer text changes
    h.m.phase("recording")                                          # a phase change is not an overlay change
    assert len(h.emitted) == sent + 3
    h.m.refresh()                                                   # a client that just connected gets the state
    assert len(h.emitted) == sent + 4 and h.emitted[-1] == h.m.snapshot()


def test_a_broken_emit_callback_never_stops_the_model():
    m = OverlayModel(emit=lambda snap: 1 / 0, clock=Clock(0.0))
    m.show_overlay()
    m.set_text("still works")
    assert m.snapshot()["text"] == "still works" and "overlay: emit failed" in log_text()


def test_the_pulse_steps_by_003_between_one_and_02(run):
    p = Pulse()
    seen = [p.step() for _ in range(40)]
    assert seen[0] == pytest.approx(0.97) and min(seen) <= 0.2 + 1e-9 and max(seen) <= 1.0
    assert seen.index(min(seen)) == 26                              # 1.0 - 27 * 0.03 = 0.19 <= 0.2: turns around
    assert seen[27] == pytest.approx(seen[26] + 0.03)
    assert Pulse.PERIOD_SECS == 0.05


def test_the_clock_timer_runs_on_the_loop_and_stops_with_the_recording(run):
    async def body():
        m = OverlayModel(emit=lambda snap: None, clock_secs=0.01)
        m.show_overlay()
        m.recording_started()
        assert m._clock_handle is not None
        await pause(0.08)
        assert m.snapshot()["timer"] == "0:00"                      # real clock: well under a second elapsed
        m.recording_stopped()
        assert m._clock_handle is None
        m.shutdown()
    run(body())


# ================================================================ the model with a controller

FAST = Timings(warmup_attempt_secs=0.05, finalize_delay_secs=0.02, finalize_watchdog_secs=0.5,
               mic_error_linger_secs=0.15, click_defer_secs=0.001, wake_tick_secs=0.01,
               enter_delay_secs=0.03, overlay_linger_secs=0.05, misdirected_extra_linger_secs=0.15,
               double_chime_gap_secs=0.03)
HELLO = "Hello there."


class FailingProvider(Provider):
    """A remote stage that always fails."""

    name = "lan"
    remote = True

    async def transcribe(self, wav, lang, prompt, timeout=60, label=None):
        raise ProviderError("http", "server returned an error: HTTP 500")


class Hooks:
    """Stands in for `actions` (T12): records the calls and applies the given edits."""

    def __init__(self, before=None, after=None):
        self.before, self.after = before, after
        self.calls = []

    def run_before(self, ctx):
        self.calls.append(("before", ctx.text))
        if self.before:
            return self.before(ctx)

    def run_after(self, ctx):
        self.calls.append(("after", ctx.text, ctx.inserted))
        if self.after:
            return self.after(ctx)


@pytest.fixture(autouse=True)
def clean_recent():
    recent.entries.clear()
    yield
    recent.entries.clear()


class Flow:
    """A Controller with the overlay model as its ui and the memory inserter as its inserter."""

    def __init__(self, *, texts=None, provider=None, stages=None, focus=None, hooks=None, timings=FAST, **kw):
        self.provider = provider or FakeProvider(texts=texts if texts is not None else {(1, 1): HELLO, (2, 1): "Second."})
        self.clock = Clock(1000.0)
        self.texts = []
        self.overlay = OverlayModel(emit=self._emitted, clock=self.clock, clock_secs=3600)
        self.sink = MemoryInserter()
        self.focus = focus if focus is not None else FakeFocus()
        self.recorders, self.sounds, self.notes, self.clipboard = [], [], [], []
        self.flags = {"held": False}
        self.start_delay = 0.0
        chain = stages if stages is not None else [self.provider]
        pipeline = partial(PipelineManager, poll_secs=0.01, bar_fade_secs=0.01,
                           backend_factory=lambda job: Backend(list(chain), gen=job.gen))
        self.ctl = Controller(recorder_factory=self.make_recorder, ui=self.overlay, inserter=self.sink,
                              focus=self.focus, hooks=hooks, play_sound=lambda *a: self.sounds.append(a[0]),
                              notify=self.notes.append, clipboard=self.clipboard.append, get_mic=lambda: None,
                              trigger_held=lambda: self.flags["held"], timings=timings, pipeline_factory=pipeline, **kw)

    def _emitted(self, snap):
        if snap["visible"] and (not self.texts or self.texts[-1] != snap["text"]):
            self.texts.append(snap["text"])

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

    async def record(self, chunks=4):
        self.ctl.press()
        await settle()
        self.rec.ready()
        write_chunks(self.rec.out_dir, chunks)

    async def dictate(self, chunks=4):
        """A whole dictation up to the insertion."""
        await self.record(chunks)
        self.ctl.release()
        await until(lambda: self.ctl.last_insertion is not None)

    def finish(self):
        self.ctl.shutdown()
        self.overlay.shutdown()


# ---- text states

def test_text_per_phase_from_the_first_press_to_the_final_text_with_the_language(run):
    async def body():
        f = Flow(provider=FakeProvider(gated={(1, 1)}, texts={(1, 1): HELLO}))
        f.ctl.press()
        await settle()
        assert f.overlay.text == "... 1/10"
        f.rec.ready()
        assert f.overlay.text == ""                                 # nothing is shown while recording
        write_chunks(f.rec.out_dir, 4)
        f.ctl.release()
        await until(lambda: f.overlay.text == "Transcribing... (1 left)")
        f.provider.release(1, 1)
        await until(lambda: f.sink.inserts)
        assert f.texts == [INITIAL_TEXT, "...", "... 1/10", "", "Transcribing...", "Transcribing... (1 left)", HELLO + " [EN]"]
        f.finish()
    run(body())


def test_the_attempt_counter_shows_until_the_recorder_answers(run):
    async def body():
        f = Flow()
        f.ctl.press()
        await until(lambda: len(f.recorders) == 3)
        assert f.overlay.text == "... 3/10"
        f.rec.ready()
        assert f.overlay.text == ""
        f.ctl.release()
        f.finish()
    run(body())


def test_the_countdown_names_how_many_segments_are_left(run):
    async def body():
        f = Flow(provider=FakeProvider(gated={(1, 1), (1, 2)}, texts={(1, 1): "One.", (1, 2): "Two."}))
        f.ctl.pipeline.segment_secs = 3
        f.ctl.pipeline.min_stream_group = 1
        await f.record(5)
        f.ctl.release()
        await until(lambda: "Transcribing... (2 left)" in f.texts)
        f.provider.release(1, 1)
        await until(lambda: "Transcribing... (1 left)" in f.texts)
        f.provider.release(1, 2)
        await until(lambda: f.sink.inserts)
        assert f.texts[-1] == "One. Two. [EN]"
        f.finish()
    run(body())


def test_an_unknown_language_has_no_suffix_and_the_text_is_post_processed(run):
    async def body():
        f = Flow()
        f.ctl.show_overlay()
        f.ctl.insert_transcribed_text("um so it works", None, None)
        assert f.sink.inserts[0][0] == "So it works"                # the filler is removed, the first letter capitalised
        assert f.overlay.text == "So it works" and f.ctl.last_insertion["lang"] is None
        f.finish()
    run(body())


def test_an_auto_language_job_shows_the_tag_the_pipeline_reports(run):
    async def body():
        f = Flow()
        f.ctl.show_overlay()
        f.ctl.insert_transcribed_text("Hello.", "auto", None)
        assert f.overlay.text == "Hello. [AUTO]"                    # the Mac upper-cases whatever lang the job carries
        f.finish()
    run(body())


# ---- finishInsertion

def test_a_normal_insertion_pastes_once_rings_once_and_hides_after_the_linger(run):
    async def body():
        f = Flow()
        await f.dictate()
        assert f.sink.inserts == [(HELLO, "paste", f.focus.sig)]
        assert f.sounds.count("Glass") == 1 and f.ctl.last_insertion["misdirected"] is False
        assert f.overlay.snapshot()["visible"] is True
        await until(lambda: not f.overlay.snapshot()["visible"], timeout=1)
        await pause(0.1)
        assert f.sounds.count("Glass") == 1
        f.finish()
    run(body())


def test_a_changed_focus_signature_forces_copy_logs_both_signatures_and_chimes_twice(run):
    async def body():
        f = Flow()
        await f.record()
        f.ctl.release()                                             # the destination is pinned here
        f.focus.sig = Sig("B|2|w9|other")                           # the user clicked elsewhere
        await until(lambda: f.ctl.last_insertion)
        assert f.sink.inserts == [(HELLO, "copy", f.ctl.captured_app)]
        assert f.ctl.last_insertion["misdirected"] is True
        assert f.overlay.text == f"CLIPBOARD: {HELLO} [EN]"
        log = log_text()
        assert "insert: focus moved since the key was released -- clipboard only" in log
        assert re.search(r"target: A\|1\|w1\|title\s+now:\s+B\|2\|w9\|other", log)
        await until(lambda: f.sounds.count("Glass") == 2)
        f.finish()
    run(body())


def test_a_misdirected_text_stays_on_screen_longer_than_a_normal_one(run):
    async def body():
        f = Flow()
        await f.record()
        f.ctl.release()
        f.focus.sig = Sig("B|2|w9|other")
        await until(lambda: f.ctl.last_insertion)
        await pause(FAST.overlay_linger_secs + 0.06)               # a normal text would be gone by now
        assert f.overlay.snapshot()["visible"] is True
        await until(lambda: not f.overlay.snapshot()["visible"], timeout=1)
        f.finish()
    run(body())


def test_a_missing_signature_at_insertion_skips_the_check(run):
    async def body():
        f = Flow()
        await f.record()
        f.ctl.release()
        f.focus.sig = None                                          # the focus provider has nothing now
        await until(lambda: f.ctl.last_insertion)
        assert f.sink.inserts[0][1] == "paste" and f.ctl.last_insertion["misdirected"] is False
        f.finish()
    run(body())


def test_no_target_at_all_skips_the_check_and_an_empty_target_matches_no_focus(run):
    async def body():
        f = Flow()
        f.ctl.insert_transcribed_text("One.", "en", None)           # no target: the check is skipped
        f.ctl.insert_transcribed_text("Two.", "en", "")             # a batch aimed at several places
        await until(lambda: len(f.sink.inserts) == 2)
        assert [i[1] for i in f.sink.inserts] == ["paste", "copy"]
        f.finish()
    run(body())


def test_copy_output_mode_never_checks_the_focus_and_is_not_misdirected(run):
    async def body():
        config.set_output_mode("copy")
        f = Flow()
        f.ctl.show_overlay()
        f.ctl.insert_transcribed_text("Hello.", "en", "A|1|w1|title")
        assert f.sink.inserts[0][1] == "copy" and f.focus.calls == 0
        assert f.ctl.last_insertion["misdirected"] is False and f.overlay.text == "Hello. [EN]"
        f.finish()
    run(body())


def test_original_text_is_captured_before_the_hooks_and_goes_to_the_recent_list(run):
    async def body():
        hooks = Hooks(before=lambda ctx: ctx.set_text("rewritten by a hook"))
        f = Flow(hooks=hooks)
        await f.dictate()
        assert f.sink.inserts[0][0] == "rewritten by a hook"
        entry = recent.entries[0]
        assert entry["text"] == HELLO and entry["inserted"] is True and entry["app"] == "App"
        assert isinstance(entry["time"], int)
        assert json.loads((paths.lw_home() / "recent.json").read_text(encoding="utf-8"))[0]["text"] == HELLO
        assert hooks.calls == [("before", HELLO), ("after", "rewritten by a hook", True)]
        assert f.overlay.text == "rewritten by a hook [EN]"
        f.finish()
    run(body())


def test_empty_text_after_the_hooks_inserts_nothing_adds_no_entry_and_rings_nothing(run):
    async def body():
        hooks = Hooks(before=lambda ctx: ctx.set_text("   "))
        f = Flow(hooks=hooks)
        await f.record()
        f.ctl.release()
        await until(lambda: "final: empty text after actions" in log_text())
        assert f.sink.inserts == [] and recent.entries == [] and "Glass" not in f.sounds
        assert hooks.calls == [("before", HELLO)]                   # afterInsert does not run either
        assert f.ctl.last_insertion is None
        await until(lambda: not f.overlay.snapshot()["visible"], timeout=1)
        f.finish()
    run(body())


def test_a_hook_that_disables_the_insertion_still_records_the_dictation(run):
    async def body():
        hooks = Hooks(before=lambda ctx: ctx.disable_insert())
        f = Flow(hooks=hooks)
        await f.dictate()
        assert f.sink.inserts == [] and "final: insertion disabled by action hooks" in log_text()
        assert recent.entries[0]["inserted"] is False
        assert hooks.calls[-1] == ("after", HELLO, False)
        assert f.sounds.count("Glass") == 1 and f.ctl.last_insertion["inserted"] is False
        f.finish()
    run(body())


def test_hooks_may_be_coroutines_and_a_failing_hook_does_not_stop_the_dictation(run):
    async def body():
        async def slow(ctx):
            await asyncio.sleep(0.02)
            ctx.set_text("after a pause")

        def broken(ctx):
            raise RuntimeError("boom")
        f = Flow(hooks=Hooks(before=slow, after=broken))
        await f.dictate()
        assert f.sink.inserts[0][0] == "after a pause" and "actions: run_after failed (RuntimeError: boom)" in log_text()
        assert recent.entries
        f.finish()
    run(body())


def test_the_output_mode_a_hook_sets_is_the_one_used(run):
    async def body():
        f = Flow(hooks=Hooks(before=lambda ctx: setattr(ctx, "output_mode", "type")))
        await f.dictate()
        assert f.sink.inserts[0][1] == "type" and f.ctl.last_insertion["mode"] == "type"
        f.finish()
    run(body())


def test_enter_mode_presses_return_after_the_insertion_and_never_in_copy_mode(run):
    async def body():
        config.set_enter_mode(True)
        f = Flow()
        await f.dictate()
        assert f.sink.enters == 0                                   # not yet: 0.15 s on the Mac, 0.03 s here
        await until(lambda: f.sink.enters == 1)
        assert [e[0] for e in f.sink.events] == ["insert", "enter"]
        f.finish()
        config.set_output_mode("copy")
        g = Flow()
        g.ctl.insert_transcribed_text("Copied.", "en", None)
        await pause(0.1)
        assert g.sink.enters == 0
        g.finish()
        config.set_output_mode("paste")
        config.set_enter_mode(False)
        h = Flow()
        h.ctl.insert_transcribed_text("Plain.", "en", None)
        await pause(0.1)
        assert h.sink.enters == 0 and h.sink.inserts
        h.finish()
    run(body())


def test_the_default_timings_are_the_spec_constants():
    t = Timings()
    assert (t.enter_delay_secs, t.overlay_linger_secs, t.misdirected_extra_linger_secs,
            t.double_chime_gap_secs) == (0.15, 0.5, 1.5, 0.35)


def test_a_hallucination_or_an_empty_text_only_hides_the_overlay(run):
    async def body():
        f = Flow()
        f.ctl.show_overlay()
        f.ctl.insert_transcribed_text("Thank you.", "en", None)
        assert not f.overlay.snapshot()["visible"] and f.sink.inserts == []
        f.ctl.show_overlay()
        f.ctl.insert_transcribed_text("", "en", None)
        assert not f.overlay.snapshot()["visible"]
        f.ctl.show_overlay()
        f.ctl.insert_transcribed_text("Uh", "en", None)             # the whole text is a filler
        assert not f.overlay.snapshot()["visible"] and recent.entries == []
        f.finish()
    run(body())


def test_a_failing_inserter_puts_the_text_on_the_clipboard_instead_of_losing_it(run):
    async def body():
        f = Flow()
        f.sink.insert = lambda *a: 1 / 0
        f.ctl.insert_transcribed_text("Important.", "en", None)
        assert f.clipboard == ["Important."] and recent.entries[0]["inserted"] is False
        assert "insert: failed (ZeroDivisionError" in log_text()
        f.finish()
    run(body())


def test_without_an_inserter_the_text_goes_to_the_clipboard_sink(run):
    async def body():
        f = Flow()
        f.ctl.inserter = None
        f.ctl.insert_transcribed_text("Alone.", "en", None)
        assert f.clipboard == ["Alone."] and "insert: no inserter configured" in log_text()
        f.finish()
    run(body())


def test_an_async_inserter_is_awaited_before_the_overlay_text_and_the_chime(run):
    async def body():
        f = Flow()
        order = []

        async def slow_insert(text, mode, app):
            await asyncio.sleep(0.03)
            order.append("inserted")
        f.sink.insert = slow_insert
        task = f.ctl.insert_transcribed_text("Slow.", "en", None)
        assert f.ctl.inserting and f.sounds == [] and f.ctl.last_insertion is None
        await task
        order.append("done")
        assert order == ["inserted", "done"] and f.sounds.count("Glass") == 1 and not f.ctl.inserting
        f.finish()
    run(body())


def test_an_emergency_stop_cancels_a_dictation_that_is_still_in_the_hooks(run):
    async def body():
        async def stall(ctx):
            await asyncio.sleep(5)
        f = Flow(hooks=Hooks(before=stall))
        await f.record()
        f.ctl.release()
        await until(lambda: f.ctl.inserting)
        f.ctl.emergency_stop()
        await pause(0.05)
        assert not f.ctl.inserting and f.sink.inserts == [] and recent.entries == []
        assert "final: insertion cancelled" in log_text()
        f.finish()
    run(body())


def test_a_hide_scheduled_by_the_previous_dictation_does_not_kill_the_next_overlay(run):
    async def body():
        f = Flow(timings=Timings(**{**FAST.__dict__, "overlay_linger_secs": 0.15}))
        await f.dictate()
        f.ctl.press()                                               # the user is quick: inside the linger
        await settle()
        assert f.ctl.is_warming_up
        await pause(0.2)                                            # the old linger would have hidden it by now
        assert f.overlay.snapshot()["visible"] is True
        f.finish()
    run(body())


# ---- the bars with a controller

def test_the_bars_follow_a_dictation_and_bar_txn_advances_once_per_segment_even_when_it_falls_down_the_chain(run):
    async def body():
        local = FakeProvider(gated={(1, 1)}, texts={(1, 1): HELLO})
        f = Flow(stages=[FailingProvider(), local])
        await f.record(4)
        assert f.overlay.snapshot()["bars"]["visible"] is True and f.overlay.snapshot()["bars"]["sub"] == 0.0
        f.ctl.release()
        await until(lambda: local.calls)                            # lan failed, the same audio went to local
        assert f.job.next_seg == 2
        sub = f.overlay.snapshot()["bars"]["sub"]
        assert sub == pytest.approx(4 / 60) and f.ctl.pipeline.submitted_secs == 4
        assert "seg 1 lan failed: server returned an error: HTTP 500 - using local" in log_text()
        await pause(0.05)
        assert f.overlay.snapshot()["bars"]["sub"] == sub and f.ctl.pipeline.submitted_secs == 4
        assert f.overlay.snapshot()["bars"]["done"] == 0.0
        local.release(1, 1)
        await until(lambda: f.ctl.last_insertion)
        assert f.overlay.snapshot()["bars"]["done"] == 1.0          # the completion flash precedes the insertion
        f.finish()
    run(body())


def test_the_completion_flash_fills_both_bars_then_hides_them(run):
    async def body():
        f = Flow()
        await f.dictate()
        assert f.overlay.snapshot()["bars"]["sub"] == 1.0 and f.overlay.snapshot()["bars"]["done"] == 1.0
        await until(lambda: not f.overlay.snapshot()["bars"]["visible"], timeout=1)
        f.finish()
    run(body())


def test_a_detached_job_never_changes_the_bars_of_the_dictation_in_progress(run):
    async def body():
        f = Flow(provider=FakeProvider(gated={(1, 1)}, texts={(1, 1): "First.", (2, 1): "Second."}))
        await f.record(5)
        f.ctl.release()
        await until(lambda: f.job.finalizing)                       # gen 1 is transcribing, its segment is gated
        f.ctl.press()                                               # a second dictation starts: gen 1 is detached
        await settle()
        f.rec.ready()
        before = dict(f.overlay.snapshot()["bars"])
        assert (f.ctl.pipeline.submitted_secs, f.ctl.pipeline.transcribed_secs) == (0, 0)
        f.provider.release(1, 1)                                    # the detached job finishes now
        await until(lambda: f.ctl.pipeline.pending)
        assert f.overlay.snapshot()["bars"] == before
        assert (f.ctl.pipeline.submitted_secs, f.ctl.pipeline.transcribed_secs) == (0, 0)
        f.ctl.emergency_stop()
        f.finish()
    run(body())


def test_after_the_key_is_released_the_scale_and_the_rec_fraction_stay_while_the_bars_catch_up(run):
    async def body():
        f = Flow(provider=FakeProvider(gated={(1, 1)}, texts={(1, 1): HELLO}))
        await f.record(4)
        f.clock.advance(56)                                         # 56 s of speech, no tick yet
        f.overlay.tick()
        assert f.overlay.snapshot()["bars"]["scale_secs"] == 120
        f.clock.advance(2)
        f.ctl.release()
        await until(lambda: f.ctl.pipeline.submitted_secs == 4)     # the segment reached its provider
        frozen = (f.overlay.snapshot()["bars"]["scale_secs"], f.overlay.snapshot()["bars"]["rec"])
        assert frozen == (120, pytest.approx(58 / 120))             # drawn from the frozen 58 s
        f.clock.advance(1000)
        f.provider.release(1, 1)
        await until(lambda: f.ctl.last_insertion)
        assert (f.overlay.snapshot()["bars"]["scale_secs"], f.overlay.snapshot()["bars"]["rec"]) == frozen
        f.finish()
    run(body())


# ---- the interaction state

def test_the_overlay_clicks_drive_pinned_locked_and_the_pin_visibility(run):
    async def body():
        f = Flow()
        await f.record()
        f.ctl.overlay_click("lock", "down")
        assert f.overlay.snapshot()["locked"] is True and f.ctl.recording_locked
        f.ctl.overlay_click("bg", "up")
        snap = f.overlay.snapshot()
        assert snap["pinned"] is True and snap["bg"] == list(BG_PINNED)
        f.ctl.overlay_click("bg", "up")
        assert f.overlay.snapshot()["bg"] == list(BG_UNPINNED)
        f.ctl.overlay_click("lock", "down")                         # unlock; the trigger is up, so mouse-up stops
        f.ctl.overlay_click("lock", "up")
        await until(lambda: not f.ctl.is_recording)
        assert f.overlay.snapshot()["pin_visible"] is False and f.overlay.snapshot()["dot"] is False
        f.finish()
    run(body())


def test_the_phase_events_reach_the_model(run):
    async def body():
        f = Flow()
        await f.dictate()
        await until(lambda: f.overlay.current_phase == "idle")
        f.finish()
    run(body())


def test_insert_ctx_has_the_names_of_the_hook_api():
    ctx = InsertCtx(text="Hello World", lang="en", output_mode="paste", app_name="Terminal", app_id="org.gnome.Terminal")
    assert ctx.original_text == "Hello World" and ctx.text_lower == "hello world"
    assert ctx.app_bundle_id == "org.gnome.Terminal" and re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", ctx.iso_time)
    ctx.set_text("  new   text ")
    ctx.set_text(None)
    assert ctx.text == "new text" and ctx.original_text == "Hello World"
    ctx.disable_insert()
    assert ctx.insert is False
    ctx.enable_insert()
    assert ctx.insert is True and ctx.handled is False and ctx.inserted is False
