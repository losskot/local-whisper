"""The transcription pipeline (SPEC 5, PLAN T7). Test names mirror the upstream `pipeline:`,
`detach:`, `progress:` and `archive:` checks of tests/test_init.lua (sections 8d to 8h).

Chunk files are real WAVs written by `write_chunks`: every sample is +amp or -amp, and the
signs of the first 16 samples spell the chunk's index in binary (so the audio of a segment
says which chunks it holds), while the RMS of every chunk is exactly its amplitude (so a
quiet cut can be placed and ties between loud chunks are real ties).
The provider is a fake with per-(gen, segment) latency gates and failures; no network.
"""

import array
import asyncio
import re
import shutil
import time
from pathlib import Path

import pytest

from localwhisper import config, paths
from localwhisper.netutil import ProviderError
from localwhisper.pipeline import (FINAL_SEGMENT_SECS, Job, Pending, PipelineManager, new_archive_path,
                                   preserve_old_audio, recover_leftovers)
from localwhisper.providers import Backend, Provider, Result
from localwhisper.wavutil import chunk_files, read_wav, write_wav

SAMPLES = 160


# ------------------------------------------------------------------ helpers

def write_chunks(directory, count, *, start=0, quiet=(), loud=1000, quiet_amp=50):
    """chunk_<i>.wav for i in range(start, start + count); `quiet` holds 0-based chunk numbers."""
    for i in range(start, start + count):
        amp = quiet_amp if i in quiet else loud
        bits = [amp if (i >> b) & 1 else -amp for b in range(16)]
        write_wav(Path(directory) / f"chunk_{i:03d}.wav", bits + [amp] * (SAMPLES - 16))


def ids_of(wav):
    """The chunk numbers held by a concatenated segment WAV."""
    samples = array.array("h")
    samples.frombytes(read_wav(wav).pcm)
    return [sum(1 << b for b in range(16) if samples[at + b] > 0) for at in range(0, len(samples), SAMPLES)]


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


async def settle(times=8):
    for _ in range(times):
        await asyncio.sleep(0)


class FakeProvider(Provider):
    """Keys are (gen, seg). `gated` segments wait for `release`; `delays` are seconds;
    `failures` map a key to a list of exceptions raised on its next calls; `texts` and
    `langs` override the default answer `g<gen>s<seg>` / `en`."""

    def __init__(self, name="lan", *, remote=True, gated=(), delays=None, failures=None, texts=None, langs=None):
        self.name = name
        self.remote = remote
        self.gated = set(gated)
        self.delays = delays or {}
        self.failures = {k: list(v) for k, v in (failures or {}).items()}
        self.texts = texts or {}
        self.langs = langs or {}
        self.gates = {}
        self.calls = []

    @staticmethod
    def key(label):
        found = re.search(r"gen (\d+) seg (\d+)", label)
        return int(found.group(1)), int(found.group(2))

    async def transcribe(self, wav, lang, prompt, timeout=60, label=None):
        key = self.key(label)
        self.calls.append({"key": key, "wav": wav, "lang": lang, "prompt": prompt, "ids": ids_of(wav)})
        if key in self.gated:
            await self.gates.setdefault(key, asyncio.Event()).wait()
        if key in self.delays:
            await asyncio.sleep(self.delays[key])
        if self.failures.get(key):
            raise self.failures[key].pop(0)
        return Result(self.texts.get(key, f"g{key[0]}s{key[1]}"), self.langs.get(key, "en"))

    def release(self, gen, seg):
        self.gates.setdefault((gen, seg), asyncio.Event()).set()

    def calls_for(self, gen):
        return {c["key"][1]: c["ids"] for c in self.calls if c["key"][0] == gen}


class FakeUi:
    def __init__(self):
        self.events = []

    def set_text(self, text):
        self.events.append(("set_text", text))

    def hide_overlay(self):
        self.events.append(("hide_overlay",))

    def hide_progress_bar(self):
        self.events.append(("hide_progress_bar",))

    def progress_changed(self):
        self.events.append(("progress_changed",))

    def progress_full(self):
        self.events.append(("progress_full",))

    def texts(self):
        return [e[1] for e in self.events if e[0] == "set_text"]

    def count(self, name):
        return sum(1 for e in self.events if e[0] == name)


class Harness:
    def __init__(self, provider=None, *, stages=None, busy=False, **kw):
        self.provider = provider or FakeProvider()
        self.stages = stages or [self.provider]
        self.inserted = []
        self.clipboard = []
        self.ui = FakeUi()
        self.flags = {"busy": busy, "recording": True}
        kw.setdefault("poll_secs", 0.01)
        kw.setdefault("bar_fade_secs", 0.01)
        self.mgr = PipelineManager(
            insert=lambda text, lang, target: self.inserted.append((text, lang, target)),
            busy=lambda: self.flags["busy"], recording=lambda: self.flags["recording"], ui=self.ui,
            clipboard=self.clipboard.append,
            backend_factory=lambda job: Backend(list(self.stages), gen=job.gen), **kw)

    def job(self, chunks=0, **kw):
        job = self.mgr.start_job()
        if chunks:
            write_chunks(job.dir, chunks, **kw)
        return job


def new_manager(**kw):
    return Harness(**kw)


# ------------------------------------------------------------------ streaming dispatch (M:2126-2150)

def test_nothing_is_dispatched_until_more_than_55_completed_chunks_exist(run):
    async def scenario():
        h = new_manager()
        job = h.job()
        assert FINAL_SEGMENT_SECS == 55
        write_chunks(job.dir, 56)               # 55 completed chunks: the newest is left alone
        assert h.mgr.stream_check_and_dispatch() is None and job.next_seg == 1
        write_chunks(job.dir, 1, start=56)      # 56 completed chunks: a real cut is possible
        assert h.mgr.stream_check_and_dispatch() == 1
        await until(lambda: job.done == 1)
        assert h.provider.calls[0]["ids"] == list(range(55))      # hard end: nothing quiet
        assert job.next_chunk == 56
        assert "stream: gen 1 dispatching seg 1 live during recording (55 chunks, 2 still unclaimed)" in log_text()
    run(scenario())


def test_a_streamed_first_group_shorter_than_15_chunks_waits(run):
    async def scenario():
        h = new_manager(segment_secs=20)         # window 13..20: a quiet chunk 13 gives a 13-chunk group
        job = h.job()
        write_chunks(job.dir, 22, quiet={12})
        assert h.mgr.stream_check_and_dispatch() is None and job.next_seg == 1 and job.next_chunk == 1
        write_chunks(job.dir, 22, quiet={15})    # same files, quiet chunk 16: group of 16
        assert h.mgr.stream_check_and_dispatch() == 1
        await until(lambda: job.done == 1)
        assert h.provider.calls[0]["ids"] == list(range(16)) and job.next_chunk == 17
    run(scenario())


def test_a_segment_is_dispatched_during_recording_at_most_one_per_poll(run):
    async def scenario():
        h = new_manager()
        job = h.job(135)                         # 134 candidates: two segments are ready
        assert h.mgr.stream_check_and_dispatch() == 1
        assert job.next_seg == 2
        assert h.mgr.stream_check_and_dispatch() == 2
        assert job.next_seg == 3
        assert h.mgr.stream_check_and_dispatch() is None     # 24 candidates left
        await until(lambda: job.done == 2)
    run(scenario())


def test_the_poll_timer_dispatches_live_and_stops_at_finalize(run):
    async def scenario():
        h = new_manager()
        job = h.job(135)
        h.mgr.submitted_secs = 7
        h.mgr.start_streaming()
        assert h.mgr.submitted_secs == 0 and job.timer is not None   # the recording indicator resets the bars
        await until(lambda: job.next_seg == 3)
        h.flags["recording"] = False                                # no recording, no dispatch
        write_chunks(job.dir, 100, start=135)
        await asyncio.sleep(0.05)
        assert job.next_seg == 3
        h.flags["recording"] = True
        await until(lambda: job.next_seg == 4)
        h.mgr.finalize()
        assert job.timer is None and job.finalizing
        await until(lambda: h.inserted)
    run(scenario())


def test_streamed_plus_tail_segments_cover_every_chunk_exactly_once_in_order(run):
    async def scenario():
        h = new_manager()
        job = h.job(150, quiet={49, 104})
        while h.mgr.stream_check_and_dispatch() is not None:
            pass
        assert job.next_seg == 3                 # two live segments, cut at the quiet chunks 50 and 105
        h.mgr.finalize()
        assert job.total == 3 and job.finalizing
        await until(lambda: h.inserted)
        calls = h.provider.calls_for(1)
        assert calls[1] == list(range(0, 50))
        assert calls[2] == list(range(50, 105))
        assert calls[3] == list(range(105, 150))
        assert [i for seg in sorted(calls) for i in calls[seg]] == list(range(150))
        assert job.next_chunk == 151 and job.next_seg == 4          # every chunk claimed once
        assert h.inserted == [("g1s1 g1s2 g1s3", "en", None)]
    run(scenario())


@pytest.mark.parametrize("count", [2, 3, 55, 56, 57, 110, 111, 112, 200])
def test_no_segment_is_dispatched_empty(run, count):
    async def scenario():
        h = new_manager()
        job = h.job(count)
        h.mgr.finalize()
        await until(lambda: h.inserted)
        calls = h.provider.calls_for(1)
        assert len(calls) == job.total >= 1
        assert all(len(ids) >= 1 for ids in calls.values())
        assert [i for seg in sorted(calls) for i in calls[seg]] == list(range(count))
    run(scenario())


def test_finalize_dispatches_nothing_for_fewer_than_two_chunks(run):
    async def scenario():
        for count in (0, 1):
            h = new_manager()
            h.job(count)
            h.mgr.finalize()
            await settle()
            assert h.provider.calls == [] and h.inserted == []
            assert "final: not enough chunks, skipping" in log_text()
    run(scenario())


def test_results_are_joined_in_segment_order_when_segments_finish_out_of_order(run):
    async def scenario():
        provider = FakeProvider(gated={(1, 1), (1, 2), (1, 3)})
        h = new_manager(provider=provider)
        job = h.job(120)
        h.mgr.finalize()
        await until(lambda: len(provider.calls) == 3)
        for seg in (3, 1, 2):
            provider.release(1, seg)
            await until(lambda seg=seg: seg in job.results)
        await until(lambda: h.inserted)
        assert h.inserted == [("g1s1 g1s2 g1s3", "en", None)]
        assert "seg 3 complete (done=1/3)" in log_text()
    run(scenario())


def test_finalize_delivers_at_once_when_every_streamed_segment_finished_before_the_key_came_up(run):
    async def scenario():
        h = new_manager()
        job = h.job(3)
        chunks = chunk_files(job.dir)
        h.mgr.dispatch_segment(1, chunks[:2], job)
        job.next_seg, job.next_chunk = 2, 3      # one chunk is left: no tail segment
        await until(lambda: job.done == 1)
        h.mgr.finalize()
        assert h.inserted == [("g1s1", "en", None)]      # synchronously, inside finalize
        assert "final: total=1 seg(s), done=1" in log_text()
    run(scenario())


def test_overlay_text_counts_the_segments_left(run):
    async def scenario():
        provider = FakeProvider(gated={(1, 1), (1, 2), (1, 3)})
        h = new_manager(provider=provider)
        job = h.job(120)
        h.mgr.finalize()
        assert h.ui.texts() == ["Transcribing...", "Transcribing... (3 left)"]
        await until(lambda: len(provider.calls) == 3)
        provider.release(1, 2)
        await until(lambda: job.done == 1)
        provider.release(1, 1)
        provider.release(1, 3)
        await until(lambda: h.inserted)
        assert h.ui.texts() == ["Transcribing...", "Transcribing... (3 left)", "Transcribing... (2 left)",
                                "Transcribing... (1 left)"]
        assert h.ui.count("progress_full") == 1
        await until(lambda: h.ui.count("hide_progress_bar") == 1)    # faded after bar_fade_secs
    run(scenario())


# ------------------------------------------------------------------ detached jobs (M:1845-1932)

def test_a_second_start_job_while_the_first_is_transcribing_detaches_it_and_it_delivers_its_own_text(run):
    async def scenario():
        provider = FakeProvider(gated={(1, 1)})
        h = new_manager(provider=provider)
        first = h.job(3)
        first.target = "target-A"
        h.mgr.finalize()
        await until(lambda: provider.calls)
        second = h.mgr.start_job()
        assert "pipeline: gen 1 still transcribing - detached, it delivers its own text" in log_text()
        assert h.mgr.current is second and first.gen in h.mgr.live and not first.abandoned
        provider.release(1, 1)
        await until(lambda: h.inserted)
        assert h.inserted == [("g1s1", "en", "target-A")]
        assert "pipeline: gen 1 inserting late - the recorder is idle" in log_text()
    run(scenario())


def test_start_job_cleans_up_an_idle_previous_job_without_detaching_it(run):
    async def scenario():
        h = new_manager()
        first = h.job(3)
        second = h.mgr.start_job()
        assert list(h.mgr.live) == [second.gen] and "detached" not in log_text()
        assert chunk_files(first.dir)                      # the audio stays in the archive
        assert first.dir != second.dir
    run(scenario())


def test_a_detached_jobs_segments_never_move_the_current_progress_counters(run):
    async def scenario():
        provider = FakeProvider(gated={(1, 1)})
        h = new_manager(provider=provider)
        first = h.job(4)
        h.mgr.finalize()
        await until(lambda: provider.calls)
        assert h.mgr.submitted_secs == 4 and h.mgr.transcribed_secs == 0
        second = h.mgr.start_job()
        h.mgr.reset_progress()                             # READY of the new recording
        events_before = h.ui.count("progress_changed")
        provider.release(1, 1)
        await until(lambda: first.inserted)
        assert (h.mgr.submitted_secs, h.mgr.transcribed_secs) == (0, 0)
        assert h.ui.count("progress_changed") == events_before
        write_chunks(second.dir, 3)                        # the current job does move them
        h.mgr.finalize()
        await until(lambda: second.inserted)
        assert (h.mgr.submitted_secs, h.mgr.transcribed_secs) == (3, 3)
    run(scenario())


def test_a_finished_detached_job_during_a_recording_is_queued_and_prepended_in_spoken_order(run):
    async def scenario():
        provider = FakeProvider(gated={(1, 1), (2, 1)}, texts={(3, 1): "third"})
        h = new_manager(provider=provider, busy=True)
        first = h.job(3)
        first.target = "T"
        h.mgr.finalize()
        second = h.job(3)
        second.target = "T"
        h.mgr.finalize()
        third = h.mgr.start_job()                          # the recording in progress
        third.target = "T3"
        await until(lambda: len(provider.calls) == 2)
        provider.release(1, 1)
        provider.release(2, 1)
        await until(lambda: first.inserted and second.inserted)
        assert h.inserted == [] and [p.text for p in h.mgr.pending] == ["g1s1", "g2s1"]
        assert "pipeline: gen 2 queued behind the current dictation (2 pending)" in log_text()
        write_chunks(third.dir, 3)
        h.flags["busy"] = False
        h.mgr.finalize()
        await until(lambda: h.inserted)
        assert h.inserted == [("g1s1 g2s1 third", "en", "T3")]      # its own target, not the queued ones
        assert "prepended a queued dictation" in log_text()
    run(scenario())


def test_the_queue_is_emptied_after_use(run):
    async def scenario():
        h = new_manager()
        h.mgr.pending.append(Pending("queued", "ru", "T"))
        job = h.job(3)
        h.mgr.finalize()
        await until(lambda: h.inserted)
        assert h.mgr.pending == [] and h.inserted == [("queued g1s1", "en", None)]
        second = h.job(3)
        h.mgr.finalize()
        await until(lambda: second.inserted)
        assert h.inserted[1] == ("g2s1", "en", None)       # not carried a second time
        assert job.lang == "en"
    run(scenario())


def test_a_queued_dictation_aimed_elsewhere_loses_its_destination():
    h = new_manager()
    h.mgr.pending.extend([Pending("a", None, "T1"), Pending("b", "uk", "T1")])
    assert h.mgr.take_pending() == ("a b", "uk", "T1")
    h.mgr.pending.extend([Pending("a", "ru", "T1"), Pending("b", None, "T2")])
    assert h.mgr.take_pending() == ("a b", "ru", "")
    assert h.mgr.take_pending() == (None, None, None)


def test_a_late_job_with_an_empty_text_queues_nothing(run):
    async def scenario():
        h = new_manager(provider=FakeProvider(texts={(1, 1): "Thank you."}), busy=True)
        h.job(3)
        h.mgr.finalize()
        h.mgr.start_job()
        await until(lambda: h.provider.calls)
        await until(lambda: "finalized 1 seg(s): ''" in log_text())
        assert h.mgr.pending == [] and h.inserted == []
    run(scenario())


def test_pipe_insert_is_safe_follows_the_recorder_and_the_current_job(run):
    async def scenario():
        h = new_manager(provider=FakeProvider(gated={(1, 1)}))
        assert h.mgr.pipe_insert_is_safe()                 # no job at all
        job = h.job(3)
        assert h.mgr.pipe_insert_is_safe()                 # a job that dispatched nothing
        h.flags["busy"] = True                             # recording, warming up, pending finalization, trigger held
        assert not h.mgr.pipe_insert_is_safe()
        h.flags["busy"] = False
        job.next_seg = 2                                   # a segment has been dispatched
        assert not h.mgr.pipe_insert_is_safe()
        job.next_seg, job.finalizing = 1, True
        assert not h.mgr.pipe_insert_is_safe()
        h.mgr.pipe_cleanup(job)                            # no longer live
        assert h.mgr.pipe_insert_is_safe()
    run(scenario())


def test_flush_pending_inserts_the_queue_once(run):
    async def scenario():
        h = new_manager()
        assert h.mgr.flush_pending() is False and h.inserted == []
        h.mgr.pending.extend([Pending("one", "en", "T"), Pending("two", None, "T")])
        assert h.mgr.flush_pending() is True
        assert h.inserted == [("one two", "en", "T")] and h.mgr.pending == []
        assert "pipeline: flushing a queued dictation (7 chars)" in log_text()
    run(scenario())


# ------------------------------------------------------------------ reset (M:1846-1861)

def test_reset_marks_every_job_abandoned_and_late_segments_are_dropped(run):
    async def scenario():
        provider = FakeProvider(gated={(1, 1), (2, 1)})
        h = new_manager(provider=provider)
        first = h.job(3)
        h.mgr.finalize()
        second = h.job(3)
        h.mgr.finalize()
        await until(lambda: len(provider.calls) == 2)
        assert h.mgr.reset() is None
        assert first.abandoned and second.abandoned and h.mgr.live == {}
        provider.release(1, 1)
        provider.release(2, 1)
        await until(lambda: log_text().count("came back after a stop - dropped") == 2)
        assert first.results == {} and second.results == {} and first.done == 0
        assert h.inserted == [] and not first.inserted
        text = log_text()
        assert "pipeline: gen 1 abandoned" in text and "pipeline: gen 2 seg 1 came back after a stop - dropped" in text
    run(scenario())


def test_an_abandoned_job_never_starts_a_new_request(run):
    async def scenario():
        h = new_manager()
        job = h.job(130)
        h.mgr.reset()
        assert h.mgr.dispatch_segment(1, chunk_files(job.dir)[:5], job) is None
        assert h.mgr.stream_check_and_dispatch(job) is None
        h.mgr.finalize(job)
        await settle()
        assert h.provider.calls == [] and "final: gen 1 was abandoned, nothing to do" in log_text()
    run(scenario())


def test_reset_returns_a_queued_transcript_for_the_clipboard(run):
    async def scenario():
        h = new_manager(busy=True)
        first = h.job(3)
        h.mgr.finalize()
        h.mgr.start_job()
        await until(lambda: first.inserted)
        assert [p.text for p in h.mgr.pending] == ["g1s1"]
        assert h.mgr.reset() == "g1s1"
        assert h.clipboard == ["g1s1"] and h.mgr.pending == [] and h.inserted == []
        assert "a finished dictation was still queued" in log_text()
        assert h.mgr.reset() is None
    run(scenario())


def test_cancel_inflight_ends_running_segments_without_reporting_them(run):
    async def scenario():
        provider = FakeProvider(gated={(1, 1)})
        h = new_manager(provider=provider)
        job = h.job(3)
        h.mgr.finalize()
        await until(lambda: provider.calls)
        h.mgr.reset()
        h.mgr.cancel_inflight()
        await until(lambda: not job.tasks and not h.mgr._tasks)
        assert job.done == 0 and "seg 1 cancelled" in log_text()
    run(scenario())


# ------------------------------------------------------------------ progress (M:2068-2082)

def test_provider_retries_never_double_count_submitted_secs(run):
    async def scenario():
        lan = FakeProvider("lan", failures={(1, 1): [ProviderError("connect", "connection refused")]})
        local = FakeProvider("local", remote=False)
        h = new_manager(stages=[lan, local])
        h.job(5)
        h.mgr.finalize()
        await until(lambda: h.inserted)
        assert len(lan.calls) == 1 and len(local.calls) == 1
        assert h.mgr.submitted_secs == 5 and h.mgr.transcribed_secs == 5
        assert h.ui.count("progress_changed") == 2        # one submission, one completion
        assert "pipeline: gen 1 seg 1 lan failed: connection refused - using local" in log_text()
    run(scenario())


def test_a_segment_waits_for_the_probe_before_it_counts_as_submitted(run):
    async def scenario():
        lan = FakeProvider("lan")
        gate = asyncio.Event()

        async def slow_probe(timeout=2.0):
            await gate.wait()
            return True
        lan.probe = slow_probe
        h = new_manager(stages=[lan, FakeProvider("local", remote=False)])
        job = h.job(3)
        h.mgr.finalize()
        await settle(20)
        assert h.mgr.submitted_secs == 0 and lan.calls == []
        gate.set()
        await until(lambda: job.inserted)
        assert h.mgr.submitted_secs == 3 and len(lan.calls) == 1
    run(scenario())


def test_a_detached_jobs_segment_that_reaches_a_provider_late_does_not_count_as_submitted(run):
    async def scenario():
        lan = FakeProvider("lan")
        gate = asyncio.Event()

        async def slow_probe(timeout=2.0):
            await gate.wait()
            return True
        lan.probe = slow_probe
        h = new_manager(stages=[lan, FakeProvider("local", remote=False)])
        first = h.job(3)
        h.mgr.finalize()
        await settle(20)
        assert lan.calls == []                              # the segment still waits for the probe
        h.mgr.start_job()
        h.mgr.reset_progress()
        gate.set()
        await until(lambda: first.inserted)
        assert len(lan.calls) == 1 and (h.mgr.submitted_secs, h.mgr.transcribed_secs) == (0, 0)
    run(scenario())


# ------------------------------------------------------------------ finalize outcomes (M:2152-2208)

def test_not_enough_chunks_skips_and_flushes_the_pending_queue(run):
    async def scenario():
        h = new_manager()
        h.mgr.pending.append(Pending("earlier dictation", "en", "T"))
        job = h.job(1)
        h.mgr.finalize()
        assert h.inserted == [("earlier dictation", "en", "T")]
        assert "final: not enough chunks, skipping" in log_text()
        assert job.gen not in h.mgr.live and h.provider.calls == []
        assert h.ui.count("hide_progress_bar") == 1 and h.ui.count("hide_overlay") == 0   # the insertion owns the overlay
    run(scenario())


def test_not_enough_chunks_with_nothing_queued_hides_the_overlay(run):
    async def scenario():
        h = new_manager()
        h.job(0)
        h.mgr.finalize()
        assert h.inserted == []
        assert ("hide_progress_bar",) in h.ui.events and ("hide_overlay",) in h.ui.events
    run(scenario())


def test_finalize_twice_is_harmless(run):
    async def scenario():
        h = new_manager()
        job = h.job(3)
        h.mgr.finalize()
        h.mgr.finalize()
        await until(lambda: h.inserted)
        assert len(h.provider.calls) == 1 and len(h.inserted) == 1 and job.inserted
        assert "final: gen 1 is already finalizing" in log_text()
    run(scenario())


def test_a_dictation_is_delivered_once(run):
    async def scenario():
        h = new_manager()
        job = h.job(3)
        h.mgr.finalize()
        await until(lambda: h.inserted)
        h.mgr.pipeline_finalize(job)                       # a duplicate completion callback
        h.mgr.on_segment_done(job, 1, "again", "en", 3)
        assert h.inserted == [("g1s1", "en", None)] and job.inserted
    run(scenario())


def test_segments_rejected_as_hallucinations_contribute_nothing(run):
    async def scenario():
        provider = FakeProvider(texts={(1, 1): "Thank you.", (1, 2): "[BLANK_AUDIO]", (1, 3): "the real text"})
        h = new_manager(provider=provider)
        job = h.job(120)
        h.mgr.finalize()
        await until(lambda: h.inserted)
        assert job.results == {1: "", 2: "", 3: "the real text"}
        assert h.inserted == [("the real text", "en", None)]
        assert "seg 1 REJECTED (empty or hallucination): 'Thank you.'" in log_text()
        assert "seg 3 accepted: 'the real text'" in log_text()
    run(scenario())


def test_an_all_rejected_dictation_inserts_nothing_and_hides_the_overlay(run):
    async def scenario():
        h = new_manager(provider=FakeProvider(texts={(1, 1): "."}))
        job = h.job(3)
        h.mgr.finalize()
        await until(lambda: job.inserted)
        assert h.inserted == [] and ("hide_overlay",) in h.ui.events and ("progress_full",) not in h.ui.events
    run(scenario())


def test_a_failed_concat_completes_the_segment_empty_and_the_dictation_continues(run):
    async def scenario():
        h = new_manager()
        job = h.job(4)
        chunks = chunk_files(job.dir)
        h.mgr.dispatch_segment(1, [str(job.dir / "chunk_099.wav")], job)      # not there
        job.next_seg, job.next_chunk = 2, 1
        h.mgr.finalize()                                                      # tail: segment 2 over all four chunks
        await until(lambda: job.inserted)
        assert job.results == {1: "", 2: "g1s2"} and h.inserted == [("g1s2", "en", None)]
        assert "pipeline: gen 1 seg 1 concat FAILED" in log_text() and len(chunks) == 4
    run(scenario())


def test_a_provider_bug_completes_the_segment_empty(run):
    async def scenario():
        class Broken(FakeProvider):
            async def transcribe(self, *a, **kw):
                raise RuntimeError("boom")
        h = new_manager(provider=Broken())
        job = h.job(3)
        h.mgr.finalize()
        await until(lambda: job.inserted)
        assert job.results == {1: ""} and h.inserted == []
        assert "segment left empty" in log_text()
    run(scenario())


def test_the_insert_callback_failing_does_not_break_the_job(run):
    async def scenario():
        h = new_manager()
        h.mgr.insert = lambda *a: 1 / 0
        job = h.job(3)
        h.mgr.finalize()
        await until(lambda: job.inserted)
        await settle()
        assert "pipeline: insert failed (ZeroDivisionError" in log_text()
    run(scenario())


# ------------------------------------------------------------------ the language of a job

def test_the_job_language_is_the_first_one_a_segment_reports(run):
    async def scenario():
        config.set_lang("auto")
        provider = FakeProvider(gated={(1, 1), (1, 2), (1, 3)}, langs={(1, 1): "ru", (1, 2): "uk", (1, 3): "en"})
        h = new_manager(provider=provider)
        job = h.job(120)
        h.mgr.finalize()
        await until(lambda: len(provider.calls) == 3)
        provider.release(1, 2)
        await until(lambda: job.done == 1)
        provider.release(1, 1)
        provider.release(1, 3)
        await until(lambda: h.inserted)
        assert job.lang == "uk" and h.inserted[0][1] == "uk"
        assert [c["lang"] for c in provider.calls] == ["auto"] * 3      # per-segment detection stays on
    run(scenario())


def test_a_server_that_names_no_language_in_auto_mode_gives_auto_like_the_mac(run):
    async def scenario():
        config.set_lang("auto")
        h = new_manager(provider=FakeProvider(langs={(1, 1): None}))
        job = h.job(3)
        h.mgr.finalize()
        await until(lambda: h.inserted)
        assert job.lang == "auto" and h.inserted == [("g1s1", "auto", None)]
    run(scenario())


def test_a_fixed_language_is_reported_as_itself_and_a_failed_segment_reports_none(run):
    async def scenario():
        config.set_lang("uk")
        h = new_manager(provider=FakeProvider(langs={(1, 1): "ru"}))
        job = h.job(3)
        h.mgr.finalize()
        await until(lambda: h.inserted)
        assert job.lang == "uk"
        failing = new_manager(provider=FakeProvider(failures={(1, 1): [ProviderError("exit", "whisper-cli failed")]}))
        bad = failing.job(3)
        failing.mgr.finalize()
        await until(lambda: bad.inserted)
        assert bad.lang is None and bad.results == {1: ""}
    run(scenario())


# ------------------------------------------------------------------ snapshots (SPEC 5.3)

def test_model_language_prompt_and_azure_are_snapshotted_at_start_job(run, monkeypatch):
    async def scenario():
        monkeypatch.setattr(Backend, "start_probe", lambda self: None)       # no health probe in a unit test
        config.set_model("API")
        config.set_lang("ru")
        (paths.lw_home() / "prompt").write_text("a mixed sample  \n", encoding="utf-8")
        (paths.lw_home() / "azure.json").write_text(
            '{"endpoint": "https://x.openai.azure.com", "deployment": "d", "apiKey": "abc-123"}', encoding="utf-8")
        mgr = PipelineManager(poll_secs=0.01)                                  # the default backend factory
        job = mgr.start_job()
        assert (job.model, job.language, job.prompt) == ("API", "ru", "a mixed sample")
        assert job.azure["deployment"] == "d" and "abc-123" not in repr(job)
        assert [p.name for p in job.backend.stages] == ["lan", "azure", "local"]
        config.set_lang("uk")
        (paths.lw_home() / "azure.json").unlink()
        assert (job.language, job.azure["deployment"]) == ("ru", "d")           # a settings change waits for the next dictation
        second = mgr.start_job()
        assert second.language == "uk" and second.azure is None
        assert [p.name for p in second.backend.stages] == ["lan", "local"]
    run(scenario())


def test_a_local_model_gives_a_local_backend_at_once(run):
    async def scenario():
        mgr = PipelineManager()
        job = mgr.start_job()
        assert job.model == config.DEFAULT_MODEL and job.azure is None
        assert job.backend.name == "local" and len(job.backend.stages) == 1
    run(scenario())


def test_the_snapshot_reaches_the_provider(run):
    async def scenario():
        config.set_lang("ru")
        (paths.lw_home() / "prompt").write_text("sample\n", encoding="utf-8")
        h = new_manager()
        job = h.job(3)
        config.set_lang("en")
        h.mgr.finalize()
        await until(lambda: h.inserted)
        assert (h.provider.calls[0]["lang"], h.provider.calls[0]["prompt"]) == ("ru", "sample")
        assert job.language == "ru"
    run(scenario())


# ------------------------------------------------------------------ archive and recovery (M:189-216)

def test_the_archive_directory_name_collides_then_gets_a_numeric_suffix(run):
    async def scenario():
        moment = 1_800_000_000
        stamp = time.strftime("%Y%m%d_%H%M%S", time.localtime(moment))
        archive = paths.archive_dir()
        h = new_manager(now=lambda: moment)
        existing = archive / f"{stamp}_g1"
        existing.mkdir(parents=True)                       # a recording of an earlier run of the daemon
        first = h.mgr.start_job()
        assert first.gen == 1 and first.dir == archive / f"{stamp}_g1_1" and first.dir.is_dir()
        second = h.mgr.start_job()
        assert second.dir == archive / f"{stamp}_g2"
        assert new_archive_path("g1", now=lambda: moment) == archive / f"{stamp}_g1_2"
    run(scenario())


def test_a_warm_up_retry_gets_its_own_directory_and_restarts_the_claim_cursors(run):
    async def scenario():
        h = new_manager()
        job = h.mgr.start_job()
        first_dir = job.dir
        job.next_chunk, job.next_seg = 5, 3
        assert h.mgr.begin_attempt(job, 1) == first_dir and (job.next_chunk, job.next_seg) == (1, 1)
        job.next_chunk, job.next_seg = 5, 3
        retry = h.mgr.begin_attempt(job, 2)
        assert retry != first_dir and retry.name.endswith("_g1_attempt2") and retry.is_dir()
        assert (job.dir, job.next_chunk, job.next_seg) == (retry, 1, 1) and first_dir.is_dir()
    run(scenario())


def test_a_leftover_chunk_directory_at_start_is_moved_into_the_archive_as_recovered_chunks(run):
    async def scenario():
        scratch = paths.ensure_dir(paths.scratch_dir())
        write_chunks(paths.ensure_dir(scratch / "chunks"), 2)
        (scratch / "pipe_seg_3.wav").write_bytes(b"seg audio")
        (scratch / "pipe_concat_2.txt").write_text("file 'x'\n")
        (scratch / "unrelated.txt").write_text("stays")
        h = new_manager()
        names = sorted(p.name for p in paths.archive_dir().iterdir())
        assert len(names) == 3
        chunk_dir = next(paths.archive_dir() / n for n in names if n.endswith("_recovered_chunks"))
        assert [Path(c).name for c in chunk_files(chunk_dir)] == ["chunk_000.wav", "chunk_001.wav"]
        assert any(n.endswith("_recovered_pipe_seg_3.wav") for n in names)
        assert any(n.endswith("_recovered_pipe_concat_2.txt") for n in names)
        assert not (scratch / "chunks").exists() and not (scratch / "pipe_seg_3.wav").exists()
        assert (scratch / "unrelated.txt").read_text() == "stays"
        assert h.mgr.last_gen == 0                          # recovery is not a dictation
    run(scenario())


def test_a_failed_recovery_move_leaves_the_source_and_logs(run, monkeypatch):
    async def scenario():
        scratch = paths.ensure_dir(paths.scratch_dir())
        write_chunks(paths.ensure_dir(scratch / "chunks"), 1)

        def refuse(src, dst):
            raise OSError(18, "Invalid cross-device link")
        monkeypatch.setattr(shutil, "move", refuse)
        assert recover_leftovers() == []
        assert chunk_files(scratch / "chunks")
        assert f"archive: could not move {scratch / 'chunks'}: [Errno 18] Invalid cross-device link; kept in place" in log_text()
        assert preserve_old_audio(scratch / "missing", "x") is None            # nothing there: silent
    run(scenario())


def test_recover_can_be_switched_off_and_runs_again_without_a_leftover(run):
    async def scenario():
        scratch = paths.ensure_dir(paths.scratch_dir())
        write_chunks(paths.ensure_dir(scratch / "chunks"), 1)
        PipelineManager(recover=False)
        assert (scratch / "chunks").exists() and list(paths.archive_dir().iterdir()) == []
        assert len(recover_leftovers()) == 1 and recover_leftovers() == []
    run(scenario())


def test_job_is_compared_by_identity_and_hides_secrets_in_its_repr():
    first = Job(gen=1, dir=Path("/a"), model="API", language="en", prompt="", azure=config.AzureConfig(apiKey="s3cret"))
    second = Job(gen=1, dir=Path("/a"), model="API", language="en", prompt="", azure=None)
    assert first != second and first == first and "s3cret" not in repr(first)
