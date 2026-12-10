"""Independent audit of the recording state machine and the insertion flow (SPEC 4, 5.7, 8.1, 10.5).

These are adversarial combinations the unit tests do not pair up: a re-press that is released
before READY, a late provider error after an emergency stop, a hook that edits the text, a
focus that moves while a hook runs, sleep-gap boundaries, overlay text sequences. Each test
names the SPEC section it checks. A failing test here is a deviation from SPEC (or a wrong
reading of it by the auditor, which the report says).
"""

import asyncio
import json

import pytest

from localwhisper import config, paths, recent
from localwhisper.actions import ActionHooks
from localwhisper.controller import IDLE
from localwhisper.pipeline import Pending
from tests.audit.rigs import (Backend, FakeFocus, InsRig, Provider, ProviderError, Result, Rig, Sig, Timings, log_text,
                              pause, scripted_provider, set_setting, settle, until, write_chunks)

@pytest.fixture(autouse=True)
def _clean_recent():
    recent.entries.clear()
    yield
    recent.entries.clear()


SLOW = Timings(warmup_attempt_secs=5.0, finalize_delay_secs=30.0, finalize_watchdog_secs=30.0, click_defer_secs=0.001)


# ------------------------------------------------------------------ 3. re-press during finalization (SPEC 4.4 step 2)

def test_repress_in_the_window_then_release_before_ready_still_delivers_the_old_dictation(run):
    """SPEC 4.4/4.6/5.7: the old job is flushed, the new warm-up is cancelled by the release, and the
    old transcript must still be inserted (late), exactly once."""
    async def body():
        rig = Rig(timings=SLOW)
        rig.provider.gated.add((1, 1))
        await rig.record(4)
        rig.ctl.release()
        await rig.press()                       # re-press inside the 0.3 s window
        assert rig.ctl.is_warming_up
        rig.ctl.release()                       # released before the device was ready
        assert not rig.ctl.is_warming_up
        rig.provider.release(1, 1)
        await until(lambda: rig.inserted)
        await pause(0.05)
        assert rig.inserted == [("g1s1", "en", "A|1|w1|title")]
        assert "inserting late - the recorder is idle" in log_text()
        rig.ctl.shutdown()
    run(body())


def test_repress_in_the_window_queues_the_old_text_and_prepends_it_to_the_new_dictation(run):
    """SPEC 5.7: old job finishes behind the new recording -> pending; the new job's insertion carries it."""
    async def body():
        rig = Rig(timings=Timings(warmup_attempt_secs=5.0, finalize_delay_secs=30.0, finalize_watchdog_secs=30.0,
                                  click_defer_secs=0.001))
        rig.provider.gated.add((1, 1))
        await rig.record(4)
        rig.ctl.release()
        await rig.press()
        rig.rec.ready()
        write_chunks(rig.rec.out_dir, 4)
        rig.provider.release(1, 1)
        await until(lambda: rig.ctl.pipeline.pending)       # queued behind the recording in progress
        rig.focus.sig = Sig("B|2|w2|other")
        rig.ctl.timings.finalize_delay_secs = 0.02
        rig.ctl.release()
        await until(lambda: rig.inserted)
        assert rig.inserted == [("g1s1 g2s1", "en", "B|2|w2|other")]
        assert rig.ctl.pipeline.pending == []
        rig.ctl.shutdown()
    run(body())


# ------------------------------------------------------------------ 4. emergency stop (SPEC 4.7)

def test_a_late_remote_error_after_an_emergency_stop_launches_no_fallback(run):
    """SPEC 4.7 / T: 'emergency stop prevents a remote error from launching fallback'."""
    async def body():
        gate = asyncio.Event()

        class Failing(Provider):
            name, remote = "lan", True
            calls = 0

            async def transcribe(self, wav, lang, prompt, timeout=60, label=None):
                Failing.calls += 1
                await gate.wait()
                raise ProviderError("network", "connection refused")

        fallback = scripted_provider(["rescued"])
        rig = Rig(timings=Timings(warmup_attempt_secs=5.0, finalize_delay_secs=0.02, finalize_watchdog_secs=30.0,
                                  click_defer_secs=0.001))
        rig.ctl.pipeline.backend_factory = lambda job: Backend([Failing(), fallback], gen=job.gen)
        await rig.record(4)
        rig.ctl.release()
        await until(lambda: Failing.calls == 1)
        rig.ctl.emergency_stop()
        gate.set()
        await pause(0.15)
        assert fallback.calls == [] and rig.inserted == []
        rig.ctl.shutdown()
    run(body())


def test_emergency_stop_while_the_hooks_of_a_finished_dictation_run_types_nothing(run):
    """SPEC 4.7: 'a transcript still in the hooks must not be typed after a stop'."""
    async def body():
        set_setting("actions.py", "import time\n\ndef before_insert(ctx):\n    time.sleep(0.3)\n")
        rig = InsRig(hooks=None)
        rig.ctl.hooks = ActionHooks(inserter=rig.mem, notify=rig.notes.append)
        await rig.dictate(4)
        await until(lambda: rig.ctl.inserting)
        rig.ctl.emergency_stop()
        await pause(0.5)
        assert rig.mem.inserts == [] and rig.mem.enters == 0
        rig.ctl.shutdown()
    run(body())


# ------------------------------------------------------------------ 5. misdirected target forces the clipboard (SPEC 8.1)

def test_focus_moved_forces_copy_skips_enter_and_double_chimes(run):
    async def body():
        set_setting("enter", "on")
        rig = InsRig()
        rig.provider.gated.add((1, 1))
        await rig.dictate(4)
        rig.focus.sig = Sig("B|2|w2|other", "other", "Other")
        rig.provider.release(1, 1)
        await rig.finished()
        await pause(0.15)
        assert [(t, m) for t, m, _a in rig.mem.inserts] == [("G1s1", "copy")]
        assert rig.mem.enters == 0
        assert rig.sound_names().count("Glass") == 2
        assert rig.ctl.last_insertion["display"] == "CLIPBOARD: G1s1 [EN]"
        assert rig.ctl.last_insertion["misdirected"] is True
        assert "insert: focus moved since the key was released -- clipboard only" in log_text()
        rig.ctl.shutdown()
    run(body())


def test_an_empty_string_target_matches_no_focus(run):
    """SPEC 5.7 (`target dropped to ""`) + 8.1: "" is a target that never matches, so the text goes to the clipboard."""
    async def body():
        rig = InsRig()
        await rig.record(4)
        rig.ctl.stop_recording("")
        await rig.finished()
        assert [(t, m) for t, m, _a in rig.mem.inserts] == [("G1s1", "copy")]
        rig.ctl.shutdown()
    run(body())


def test_a_missing_signature_on_either_side_skips_the_check(run):
    async def body():
        rig = InsRig(focus=FakeFocus(None))            # unknown at release: target None
        rig.provider.gated.add((1, 1))
        await rig.dictate(4)
        rig.focus.sig = Sig("B|2|w2|other")           # known later
        rig.provider.release(1, 1)
        await rig.finished()
        assert [(t, m) for t, m, _a in rig.mem.inserts] == [("G1s1", "paste")]

        rig2 = InsRig()                                # known at release, unknown at insertion
        rig2.provider.gated.add((1, 1))
        await rig2.dictate(4)
        rig2.focus.sig = None
        rig2.provider.release(1, 1)
        await rig2.finished()
        assert [(t, m) for t, m, _a in rig2.mem.inserts] == [("G1s1", "paste")]
        rig.ctl.shutdown()
        rig2.ctl.shutdown()
    run(body())


@pytest.mark.xfail(strict=True, raises=AssertionError,
                   reason="AUDIT BUG-1 (controller.py:863-880): the focus is compared before the hooks run, not just before the insertion")
def test_the_focus_is_checked_again_after_slow_hooks_just_before_the_insertion(run):
    """SPEC 8.3: the signature is 're-checked immediately before insertion'. A before_insert hook that
    takes a while (the SPEC allows run_shell for 30 s) must not let the text land in a window the focus
    moved to meanwhile."""
    async def body():
        set_setting("actions.py", "import time\n\ndef before_insert(ctx):\n    time.sleep(0.25)\n")
        rig = InsRig()
        rig.ctl.hooks = ActionHooks(inserter=rig.mem, notify=rig.notes.append)
        await rig.dictate(4)
        await until(lambda: rig.ctl.inserting)
        rig.focus.sig = Sig("B|2|w2|other", "other", "Other")     # the user clicked elsewhere during the hook
        await rig.finished()
        assert [(t, m) for t, m, _a in rig.mem.inserts] == [("G1s1", "copy")], rig.mem.inserts
        rig.ctl.shutdown()
    run(body())


# ------------------------------------------------------------------ 9. hallucination filter on the joined text (SPEC 7.2)

def test_the_joined_text_is_filtered_even_when_no_single_segment_is_a_hallucination(run):
    async def body():
        rig = InsRig(provider=scripted_provider(["thanks for", "watching"]))
        rig.ctl.pipeline.segment_secs = 2
        await rig.dictate(4)
        await until(lambda: rig.ctl.pipeline.live == {})
        await settle(30)
        assert "finalized 2 seg(s): 'thanks for watching'" in log_text()
        assert rig.mem.inserts == []
        rig.ctl.shutdown()
    run(body())


def test_a_hallucinated_segment_contributes_nothing_but_its_neighbours_are_kept(run):
    async def body():
        rig = InsRig(provider=scripted_provider(["hello there", "(applause)", "general kenobi"]))
        rig.ctl.pipeline.segment_secs = 2
        await rig.dictate(6)
        await rig.finished()
        assert rig.mem.inserts[0][0] == "Hello there general kenobi"
        assert "seg 2 REJECTED (empty or hallucination): '(applause)'" in log_text()
        rig.ctl.shutdown()
    run(body())


# ------------------------------------------------------------------ 11. overlay text states (SPEC 10.5)

def test_overlay_texts_of_a_two_segment_dictation_follow_spec_10_5(run):
    async def body():
        rig = InsRig(provider=scripted_provider(["first part", "second part"]))
        rig.provider.name = "local"
        rig.ctl.pipeline.segment_secs = 2
        await rig.dictate(4)
        await rig.finished()
        texts = []
        for text in rig.ui.texts():
            if not texts or texts[-1] != text:
                texts.append(text)
        assert texts[:3] == ["...", "... 1/10", ""]
        assert texts[3] == "Transcribing..."
        assert texts[-1] == "First part second part [EN]"
        assert all(t.startswith("Transcribing... (") for t in texts[4:-1])
        rig.ctl.shutdown()
    run(body())


# ------------------------------------------------------------------ 12. sleep-gap recovery (SPEC 4.8)

def test_a_wall_clock_jump_of_exactly_the_threshold_is_not_a_sleep_and_a_bit_more_is(run):
    async def body():
        rig = Rig()
        await rig.record(4)
        ctl = rig.ctl
        rig.wall.advance(3.0)
        assert ctl.check_wake() is False and ctl.is_recording
        rig.wall.advance(3.01)
        assert ctl.check_wake() is True
        assert not ctl.is_recording and ctl.finalization_pending
        assert "system: recording was still active across sleep, forcing stop" in log_text()
        ctl.shutdown()
    run(body())


def test_a_loop_stall_moves_both_clocks_and_is_not_a_sleep(run):
    async def body():
        rig = Rig()
        await rig.record(4)
        rig.wall.advance(60)
        rig.mono.advance(60)
        assert rig.ctl.check_wake() is False and rig.ctl.is_recording
        rig.ctl.shutdown()
    run(body())


def test_a_lost_finalization_timer_is_resumed_on_wake(run):
    async def body():
        rig = Rig(timings=SLOW)
        await rig.record(4)
        rig.ctl.release()
        assert rig.ctl.finalization_pending
        rig.wall.advance(20)
        assert rig.ctl.check_wake() is True
        assert not rig.ctl.finalization_pending and rig.ctl._finalize_timer is None and rig.ctl._finalize_watchdog is None
        await until(lambda: rig.inserted)
        assert "system: finalization timer was lost across sleep, resuming now" in log_text()
        rig.ctl.shutdown()
    run(body())


# ------------------------------------------------------------------ 13. watchdog (SPEC 4.6 step 8)

def test_the_watchdog_is_cancelled_by_the_timer_and_finalization_happens_once(run):
    async def body():
        rig = Rig(timings=Timings(warmup_attempt_secs=0.5, finalize_delay_secs=0.02, finalize_watchdog_secs=0.08,
                                  click_defer_secs=0.001))
        await rig.record(4)
        rig.ctl.release()
        await until(lambda: rig.inserted)
        await pause(0.2)                                   # past the watchdog deadline
        assert len(rig.inserted) == 1
        assert log_text().count("final: gen 1 START") == 1
        assert "recovery: finalization timer delayed" not in log_text()
        rig.ctl.shutdown()
    run(body())


# ------------------------------------------------------------------ 15. silent warm-up failure (SPEC 4.5)

def test_after_a_failed_warm_up_the_next_press_records_normally_and_leaks_no_recorder(run):
    async def body():
        rig = Rig(timings=Timings(warmup_attempt_secs=0.01, finalize_delay_secs=0.02, mic_error_linger_secs=0.05,
                                  click_defer_secs=0.001))
        await rig.press()
        await until(lambda: not rig.ctl.is_warming_up)
        assert len(rig.recorders) == 10 and all(r.terminations == 1 for r in rig.recorders)
        assert rig.ctl.phase == IDLE and rig.ctl.recorder is None
        rig.ctl.timings.warmup_attempt_secs = 5.0
        await pause(0.1)                                   # the error linger is over
        await rig.press()
        assert rig.ctl.is_warming_up and len(rig.recorders) == 11
        rig.rec.ready()
        write_chunks(rig.rec.out_dir, 4)
        rig.ctl.release()
        await until(lambda: rig.inserted)
        assert rig.inserted[0][0] == "g2s1"
        # every failed attempt's directory is kept (archive is never deleted), the retries are numbered
        names = sorted(p.name for p in paths.archive_dir().iterdir())
        assert any(n.endswith("_g1_attempt10") for n in names), names
        rig.ctl.shutdown()
    run(body())


# ------------------------------------------------------------------ 10. recent dictations (SPEC 8.1 step 6, 2)

def test_recent_keeps_ten_newest_first_with_the_documented_fields_and_the_original_text(run):
    async def body():
        set_setting("actions.py", "def before_insert(ctx):\n    ctx.set_text('EDITED ' + ctx.text)\n")
        rig = InsRig(focus=FakeFocus(None))
        rig.ctl.hooks = ActionHooks(inserter=rig.mem, notify=rig.notes.append)
        for n in range(12):
            rig.provider.texts[(n + 1, 1)] = f"dictation {n}"
            await rig.dictate(4)
            await until(lambda n=n: len(rig.mem.inserts) == n + 1)
            await until(lambda: not rig.ctl.inserting and rig.ctl.phase == IDLE)
            await pause(0.06)                              # past the overlay linger
        assert len(recent.entries) == 10
        newest = recent.entries[0]
        assert set(newest) == {"text", "time", "inserted", "app"}
        assert newest["text"] == "Dictation 11" and isinstance(newest["time"], int)
        assert newest["inserted"] is True and newest["app"] == "?"
        assert [e["text"] for e in recent.entries][-1] == "Dictation 2"
        assert rig.mem.inserts[-1][0] == "EDITED Dictation 11"     # the hook edit reached the inserter ...
        saved = json.loads((paths.lw_home() / "recent.json").read_text(encoding="utf-8"))
        assert saved == recent.entries                              # ... but recent keeps the original text
        rig.ctl.shutdown()
    run(body())


def test_a_hook_that_disables_the_insertion_is_recorded_as_not_inserted_without_a_return_key(run):
    async def body():
        recent.entries.clear()
        set_setting("enter", "on")
        set_setting("actions.py", "def before_insert(ctx):\n    ctx.disable_insert()\n")
        rig = InsRig()
        rig.ctl.hooks = ActionHooks(inserter=rig.mem, notify=rig.notes.append)
        await rig.dictate(4)
        await until(lambda: recent.entries)
        await pause(0.1)
        assert rig.mem.inserts == [] and rig.mem.enters == 0
        assert recent.entries[0]["inserted"] is False and recent.entries[0]["text"] == "G1s1"
        assert "final: insertion disabled by action hooks" in log_text()
        rig.ctl.shutdown()
    run(body())


def test_a_text_emptied_by_a_hook_leaves_no_recent_entry_and_no_sound(run):
    async def body():
        recent.entries.clear()
        set_setting("actions.py", "def before_insert(ctx):\n    ctx.set_text('   ')\n")
        rig = InsRig()
        rig.ctl.hooks = ActionHooks(inserter=rig.mem, notify=rig.notes.append)
        await rig.dictate(4)
        await until(lambda: "final: empty text after actions" in log_text())
        assert recent.entries == [] and "Glass" not in rig.sound_names()
        rig.ctl.shutdown()
    run(body())


# ------------------------------------------------------------------ 7. settings read rules (SPEC 2) and the cycles

@pytest.mark.parametrize("raw,expected", [("ru\n", "ru"), ("  uk  ", "uk"), ("AUTO", "en"), ("EN", "en"), ("e n", "en"),
                                          ("", "en"), ("fr", "en"), ("ru\nuk", "en")])
def test_lang_read_rule(raw, expected):
    set_setting("lang", raw)
    assert config.get_lang() == expected


@pytest.mark.parametrize("raw,expected", [("type", "type"), (" copy\n", "copy"), ("TYPE", "paste"), ("", "paste"),
                                          ("paste", "paste"), ("clipboard", "paste")])
def test_output_read_rule(raw, expected):
    set_setting("output", raw)
    assert config.get_output_mode() == expected


@pytest.mark.parametrize("raw,expected", [("on", True), ("on\n", True), (" on ", True), ("ON", False), ("true", False),
                                          ("1", False), ("off", False), ("", False)])
def test_enter_read_rule(raw, expected):
    set_setting("enter", raw)
    assert config.get_enter_mode() is expected


def test_cycles_and_the_exact_bytes_they_write(tmp_path, monkeypatch):
    models = tmp_path / "models"
    models.mkdir()
    for name in ("ggml-small.bin", "ggml-base.bin", "ggml-large-v3.bin.save", "ggml-x.bin.part", "ggml-.bin", "notes.txt"):
        (models / name).write_text("x")
    set_setting("api.json", json.dumps({"local": {"models_dir": str(models)}}))
    assert config.available_models() == ["base", "small"]
    assert [config.cycle_lang() for _ in range(5)] == ["ru", "uk", "auto", "en", "ru"]
    assert (paths.lw_home() / "lang").read_bytes() == b"ru"
    assert [config.cycle_output() for _ in range(4)] == ["type", "copy", "paste", "type"]
    assert (paths.lw_home() / "output").read_bytes() == b"type"
    assert [config.cycle_enter() for _ in range(3)] == ["on", "off", "on"]
    assert (paths.lw_home() / "enter").read_bytes() == b"on"
    # no `model` file: the Mac default is `medium`, which is not installed here, so the cycle starts at models[0]
    assert config.get_model_name() == "medium"
    assert [config.cycle_model() for _ in range(4)] == ["base", "small", "API", "base"]
    assert (paths.lw_home() / "model").read_bytes() == b"base"
    set_setting("model", "API")
    assert config.get_model_name() == "API"
    set_setting("model", "ghost")                      # names a file that does not exist: the default, not the sentinel
    assert config.get_model_name() == "medium"
