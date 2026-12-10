"""Transcription pipeline (SPEC 5): one `Job` per key press, streaming dispatch while the
key is held, tail dispatch and finalization after it is released, the pending queue and the
emergency reset. Port of M:1735-2208 (`pipeJobs`, `pipeNewJob`, `pipeStartJob`,
`pipelineFinalize`, `onPipelineDone`, `dispatchSegment`, `streamCheckAndDispatch`,
`doFinalTranscription`) and of the archive helpers M:189-216.

Everything runs on the event loop thread: the controller calls the synchronous entry points
(`start_job`, `start_streaming`, `finalize`, `reset`, `flush_pending`), and every segment is
an asyncio task that concatenates its chunks (in a worker thread), runs the job's provider
chain (`providers.Backend`) and reports through `on_segment_done`. A job owns its directory,
its results and its backend, and every callback closes over the job, never over the current
one (the upstream bug class "a finished transcript vanished", SPEC 5.3). Settings changes
apply to the next dictation only: model, language, prompt and the Azure config are read once,
at `start_job`.

Collaborators are injected, so the controller (T8a/T8b) and the tests supply their own:

  insert(text, lang, target)   insertTranscribedText: called with a finished dictation
  busy()                       True while the recorder side is active: recording, warming up,
                               finalization pending, or the trigger held (pipeInsertIsSafe)
  recording()                  True while a recording is running (the stream poll's gate)
  ui                           object with set_text(text), hide_overlay(), hide_progress_bar(),
                               progress_changed(), progress_full() and show_error(text); any
                               missing method is a no-op (see NullUi). The counters the bars are
                               drawn from are `submitted_secs` and `transcribed_secs` of the manager.
  clipboard(text)              optional sink for a queued transcript when `reset` finds one
  notify(text)                 the local provider's launch-failure notice, and `Transcription
                               failed: <error>` when every provider failed (SPEC 10.5)
  backend_factory(job)         the job's provider chain; default `Backend.for_job` from the
                               job's snapshot
  is_noise(text)               per-segment rejection (default textproc.is_noise, a superset of
                               the Mac hallucination filter)

Log tags are those of SPEC 5. The em dash and the ellipsis of the upstream strings (M:) are written as
`-` and `...`.
"""

import asyncio
import os
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from . import config, paths
from .log import log
from .providers import Backend
from .textproc import is_noise as _is_noise
from .textproc import normalize_text
from .wavutil import chunk_files, concat_wavs, split_at_silence

FINAL_SEGMENT_SECS = 55        # M:1735
MIN_STREAM_GROUP = 15          # M:2142: a streamed first group shorter than this waits
STREAM_POLL_SECS = 3.0         # M:2237
BAR_FADE_SECS = 0.4            # M:1929: the full bar is hidden this long after the insertion starts


# ================================================================ archive (M:189-216)

def new_archive_path(label, *, archive=None, now=None) -> Path:
    """`<archive>/YYYYmmdd_HHMMSS_<label>`, with `_1`, `_2`, ... appended while the path
    exists (M:189-197). Generation numbers restart on every daemon start, so a recording
    with the same timestamp and label can already be there."""
    stamp = time.strftime("%Y%m%d_%H%M%S", time.localtime(now() if now else time.time()))
    base = Path(archive if archive is not None else paths.archive_dir()) / f"{stamp}_{label}"
    dest, suffix = base, 0
    while os.path.lexists(dest):
        suffix += 1
        dest = Path(f"{base}_{suffix}")
    return dest


def preserve_old_audio(path, label, *, archive=None, now=None) -> Optional[Path]:
    """Move `path` (a file or directory) into the archive as `<stamp>_<label>`. A failed
    move leaves the source where it is and logs `archive: could not move ...` (M:199-205).
    The scratch directory is on tmpfs and the archive is not, so a plain rename can fail
    across devices; `shutil.move` copies then. Returns the new path, or None."""
    path = Path(path)
    if not os.path.lexists(path):
        return None
    dest = new_archive_path(label, archive=archive, now=now)
    try:
        shutil.move(str(path), str(dest))
    except OSError as exc:
        log(f"archive: could not move {path}: {exc}; kept in place")
        return None
    return dest


def recover_leftovers(*, scratch=None, archive=None, now=None) -> list:
    """At start: a leftover `<scratch>/chunks` becomes `<stamp>_recovered_chunks` and any
    `pipe_seg_*` / `pipe_concat_*` scratch file `<stamp>_recovered_<name>` (M:207-216).
    Recorded audio is kept indefinitely. Returns the new paths."""
    scratch = Path(scratch if scratch is not None else paths.scratch_dir())
    moved = [preserve_old_audio(scratch / "chunks", "recovered_chunks", archive=archive, now=now)]
    try:
        names = sorted(os.listdir(scratch))
    except OSError:
        names = []
    for name in names:
        if name.startswith("pipe_seg_") or name.startswith("pipe_concat_"):
            moved.append(preserve_old_audio(scratch / name, "recovered_" + name, archive=archive, now=now))
    return [p for p in moved if p is not None]


# ================================================================ data

@dataclass(eq=False)
class Job:
    """One dictation (SPEC 5.3). Compared by identity."""

    gen: int
    dir: Path                      # archive directory of the recording; replaced per warm-up retry
    model: str                     # snapshot of config.get_model_name() at key-down
    language: str                  # snapshot of config.get_lang()
    prompt: str                    # snapshot of config.read_prompt()
    azure: Optional[dict]          # validated azure.json, only when the model is API
    backend: Optional[Backend] = field(default=None, repr=False)
    results: dict = field(default_factory=dict, repr=False)   # segment number -> text
    lang: Optional[str] = None     # first detected language of any segment
    target: Optional[str] = None   # focus signature taken at key release (set by the controller)
    next_chunk: int = 1            # 1-based index of the first chunk not yet claimed by a segment
    next_seg: int = 1
    total: int = 0                 # fixed when the tail is dispatched
    done: int = 0
    finalizing: bool = False
    inserted: bool = False         # delivered or queued: happens once
    failed_segs: int = 0           # segments every provider of the chain failed for (not silence)
    last_error: Optional[str] = None   # message of the failure that happened last
    abandoned: bool = False
    timer: Optional[object] = field(default=None, repr=False)     # stream poll handle
    tasks: dict = field(default_factory=dict, repr=False)         # segment number -> asyncio task


@dataclass
class Pending:
    """A finished transcript waiting for a safe moment (M:1798)."""

    text: str
    lang: Optional[str]
    target: Optional[str]


class NullUi:
    """The events the pipeline raises towards the overlay; the real overlay model implements
    them. A `ui` that lacks a method is treated as if it had this no-op."""

    def set_text(self, text): ...
    def hide_overlay(self): ...
    def hide_progress_bar(self): ...
    def progress_changed(self): ...     # submitted_secs or transcribed_secs moved
    def progress_full(self): ...        # both bars to the full scale (M:1927-1929)
    def show_error(self, text): ...     # an error text that the overlay hides by itself (SPEC 10.5)


# ================================================================ the manager

class PipelineManager:
    def __init__(self, *, insert=None, busy=None, recording=None, ui=None, clipboard=None, notify=None,
                 backend_factory=None, is_noise=_is_noise, segment_secs=FINAL_SEGMENT_SECS,
                 min_stream_group=MIN_STREAM_GROUP, poll_secs=STREAM_POLL_SECS, bar_fade_secs=BAR_FADE_SECS,
                 now=None, recover=True):
        self.insert = insert or (lambda text, lang, target: None)
        self.busy = busy or (lambda: False)
        self.recording = recording or (lambda: True)
        self.ui = ui if ui is not None else NullUi()
        self.clipboard = clipboard
        self.notify = notify
        self.backend_factory = backend_factory or self._default_backend
        self.is_noise = is_noise
        self.segment_secs = segment_secs
        self.min_stream_group = min_stream_group
        self.poll_secs = poll_secs
        self.bar_fade_secs = bar_fade_secs
        self.now = now
        self.live = {}                  # gen -> Job: every job that can still produce text
        self.pending = []               # [Pending], oldest first
        self.last_gen = 0
        self.current = None             # the dictation the trigger drives (Mac: `pipe`)
        self.submitted_secs = 0         # seconds handed to a provider (progress bar)
        self.transcribed_secs = 0       # seconds fully transcribed (progress bar)
        self._tasks = set()
        paths.ensure_dir(paths.archive_dir())
        paths.ensure_dir(paths.scratch_dir())
        if recover:
            recover_leftovers(now=now)

    # ------------------------------------------------------------ small helpers

    def new_archive_path(self, label) -> Path:
        return new_archive_path(label, now=self.now)

    def _ui(self, name, *args):
        method = getattr(self.ui, name, None)
        if method is None:
            return
        try:
            method(*args)
        except Exception as exc:                # a broken overlay must not lose a dictation
            log(f"pipeline: ui.{name} failed ({exc.__class__.__name__}: {exc})")

    @staticmethod
    def _later(delay, fn, *args):
        try:
            return asyncio.get_running_loop().call_later(delay, fn, *args)
        except RuntimeError:                    # no event loop: nothing to schedule on
            return None

    @staticmethod
    def _stop_timer(job):
        if job.timer is not None:
            job.timer.cancel()
            job.timer = None

    def _default_backend(self, job) -> Backend:
        return Backend.for_job(job.model, gen=job.gen, azure=job.azure, notify=self.notify)

    def _deliver(self, text, lang, target):
        """insertTranscribedText of the controller; an error in it is logged, not raised."""
        try:
            self.insert(text, lang, target)
        except Exception as exc:
            log(f"pipeline: insert failed ({exc.__class__.__name__}: {exc})")

    def reset_progress(self):
        """Both counters to zero; done when the recording indicator starts (M:1542-1543)."""
        self.submitted_secs = 0
        self.transcribed_secs = 0

    # ------------------------------------------------------------ jobs (M:1760-1789, M:1845-1861)

    def _new_job(self) -> Job:
        self.last_gen += 1
        gen = self.last_gen
        model = config.get_model_name()
        job = Job(gen=gen, dir=self.new_archive_path(f"g{gen}"), model=model, language=config.get_lang(),
                  prompt=config.read_prompt(),
                  azure=config.read_azure_config() if model == config.API_MODEL else None)
        job.backend = self.backend_factory(job)
        self.live[gen] = job
        self._mkdir(job.dir)
        return job

    @staticmethod
    def _mkdir(path):
        try:
            paths.ensure_dir(path)
        except OSError as exc:
            log(f"archive: could not create {path}: {exc}")

    def start_job(self) -> Job:
        """Called once per key press, before the recorder starts (pipeStartJob). The previous
        job is detached, not reset: when it still transcribes it keeps its results, its
        directory and its segment files and delivers its own text. The availability probe of
        an API job starts now, in parallel with the capture."""
        previous = self.current
        if previous is not None:
            self._stop_timer(previous)
            if previous.gen in self.live:
                if previous.next_seg > 1 or previous.finalizing:
                    log(f"pipeline: gen {previous.gen} still transcribing - detached, it delivers its own text")
                else:
                    self.pipe_cleanup(previous)         # nothing in flight; the audio stays archived
        job = self._new_job()
        self.current = job
        job.backend.start_probe()
        log(f"pipeline: gen {job.gen} started")
        return job

    def begin_attempt(self, job, attempt) -> Path:
        """Prepare the job directory for warm-up attempt `attempt` (M:2284-2297): a retry gets
        a fresh archive directory `g<gen>_attempt<N>` so a failed attempt's chunks do not mix
        with it; chunk numbering restarts with the directory, so the claim cursors do too."""
        if attempt > 1:
            job.dir = self.new_archive_path(f"g{job.gen}_attempt{attempt}")
        self._mkdir(job.dir)
        job.next_chunk = 1
        job.next_seg = 1
        return job.dir

    def pipe_cleanup(self, job):
        """Release runtime state only; audio and intermediates stay in the archive."""
        self.live.pop(job.gen, None)
        self._stop_timer(job)

    # ------------------------------------------------------------ pending queue (M:1799-1838)

    def take_pending(self):
        """(text, lang, target) of the queued transcripts, oldest first, texts joined by a
        space; or (None, None, None). The queue is emptied. Dictations aimed at different
        places have no single destination: the target becomes "", which matches no focus, so
        the whole batch goes to the clipboard (M:1799-1818)."""
        if not self.pending:
            return None, None, None
        lang, target = None, self.pending[0].target
        for entry in self.pending:
            lang = lang or entry.lang
            if entry.target != target:
                target = ""
        text = " ".join(entry.text for entry in self.pending)
        self.pending.clear()
        return text, lang, target

    def pipe_insert_is_safe(self) -> bool:
        """True when a finished transcript can be inserted right now: nothing is recording,
        warming up or pending finalization, the trigger is not held (the insertion posts
        keystrokes), and the dictation in progress has not claimed the overlay (M:1822-1828)."""
        if self.busy():
            return False
        current = self.live.get(self.current.gen) if self.current is not None else None
        if current is not None and (current.next_seg > 1 or current.finalizing):
            return False
        return True

    def flush_pending(self) -> bool:
        """Insert whatever earlier dictations left queued; True when something was inserted."""
        text, lang, target = self.take_pending()
        if text is None:
            return False
        log(f"pipeline: flushing a queued dictation ({len(text)} chars)")
        self._deliver(text, lang, target)
        return True

    def reset(self) -> Optional[str]:
        """Emergency stop (pipelineReset, M:1846-1861): every live job, including one a newer
        recording detached, is abandoned. Its backend stops, no fallback starts, and a segment
        that comes back later is dropped. A transcript that already finished is not lost: it
        is passed to the `clipboard` sink when there is one, and returned (None when nothing
        was queued). In-flight requests are not cancelled here; see `cancel_inflight`."""
        for gen, job in list(self.live.items()):
            job.abandoned = True
            if job.backend is not None:
                job.backend.abandon()
            log(f"pipeline: gen {gen} abandoned")
            self.pipe_cleanup(job)
        queued, _lang, _target = self.take_pending()
        if queued is None:
            return None
        if self.clipboard is not None:
            try:
                self.clipboard(queued)
            except Exception as exc:
                log(f"pipeline: clipboard sink failed ({exc.__class__.__name__}: {exc})")
        log(f"pipeline: a finished dictation was still queued - handed to the clipboard: '{queued}'", private=True)
        return queued

    def discard(self, job):
        """Drop one dictation that must not produce text, such as a recording cancelled by the
        chord guard (SPEC 4.2): its backend stops, its running segments are cancelled and nothing
        is delivered. Other live jobs are left alone (`reset` abandons them all). The audio
        stays in the archive."""
        if job is None or job.abandoned:
            return
        job.abandoned = True
        if job.backend is not None:
            job.backend.abandon()
        for task in list(job.tasks.values()):
            task.cancel()
        log(f"pipeline: gen {job.gen} discarded")
        self.pipe_cleanup(job)

    def cancel_inflight(self):
        """Cancel every segment task still running (daemon shutdown, or an emergency stop that
        must not leave a whisper-cli running: the local provider kills its process group when
        its task is cancelled). A cancelled segment is not reported through on_segment_done."""
        for task in list(self._tasks):
            task.cancel()

    # ------------------------------------------------------------ streaming (M:2126-2150, M:2237)

    def start_streaming(self, job=None):
        """Start the 3 s poll on `job` (the current one) when the recorder reports READY, and
        reset the progress counters as the recording indicator does (M:2236-2237, M:1542)."""
        job = job or self.current
        if job is None:
            return
        self.reset_progress()
        self._stop_timer(job)
        job.timer = self._later(self.poll_secs, self._poll, job)

    def _poll(self, job):
        job.timer = None
        if job.abandoned or job.finalizing or job.gen not in self.live:
            return
        try:
            self.stream_check_and_dispatch(job)
        except Exception as exc:                 # a poll error must not end the polling
            log(f"stream: gen {job.gen} poll failed ({exc.__class__.__name__}: {exc})")
        if job.timer is None and not job.abandoned and not job.finalizing and job.gen in self.live:
            job.timer = self._later(self.poll_secs, self._poll, job)

    def stream_check_and_dispatch(self, job=None) -> Optional[int]:
        """One poll: dispatch at most one segment when enough unclaimed audio has accumulated
        for splitAtSilence to make a real pause-bounded cut. Returns the segment number or None.

        The newest chunk is left alone (`safe` count). Strictly more than `segment_secs`
        candidates are needed: at exactly that many splitAtSilence hands back the whole,
        still growing list as its trailing group, which is not a silence-bounded cut."""
        job = job or self.current
        if job is None or job.abandoned or job.finalizing or not self.recording():
            return None
        every = chunk_files(job.dir)
        candidates = every[job.next_chunk - 1:len(every) - 1]
        if len(candidates) <= self.segment_secs:
            return None
        groups = split_at_silence(candidates, self.segment_secs)
        first = groups[0] if groups else None
        if not first or len(first) < self.min_stream_group:
            return None
        seg = job.next_seg
        job.next_seg += 1
        job.next_chunk += len(first)
        log(f"stream: gen {job.gen} dispatching seg {seg} live during recording "
            f"({len(first)} chunks, {len(every) - job.next_chunk + 1} still unclaimed)")
        self.dispatch_segment(seg, first, job)
        return seg

    # ------------------------------------------------------------ final transcription (M:2152-2208)

    def finalize(self, job=None):
        """doFinalTranscription: the key is up and the recorder has flushed (or the timers
        gave up waiting). Dispatches the unclaimed tail, fixes the segment total and, when
        every segment is already done, delivers the text at once."""
        job = job or self.current
        if job is None:
            return
        self._stop_timer(job)
        if job.abandoned:
            log(f"final: gen {job.gen} was abandoned, nothing to do")
            return
        if job.finalizing:
            log(f"final: gen {job.gen} is already finalizing")
            return
        every = chunk_files(job.dir)
        log(f"final: gen {job.gen} START - total chunks={len(every)}, already streamed={job.next_seg - 1} seg(s), "
            f"next unclaimed chunk={job.next_chunk}")
        remaining = every[job.next_chunk - 1:]
        if job.next_seg == 1 and len(remaining) < 2:
            log("final: not enough chunks, skipping")
            self._finish_empty(job)
            return
        self._ui("set_text", "Transcribing...")
        if len(remaining) >= 2:
            # Whatever streaming never claimed: the tail, plus anything it was too
            # conservative to take. Still split at silence so the seams stay off mid-word.
            for group in split_at_silence(remaining, self.segment_secs):
                seg = job.next_seg
                job.next_seg += 1
                job.next_chunk += len(group)
                log(f"final: dispatching tail seg {seg} -> {len(group)} chunks")
                self.dispatch_segment(seg, group, job)
        job.total = job.next_seg - 1
        job.finalizing = True
        log(f"final: total={job.total} seg(s), done={job.done}")
        if job.total == 0:
            log("final: no segments at all, skipping")
            self._finish_empty(job)
            return
        left = job.total - job.done
        if left > 0:
            self._ui("set_text", f"Transcribing... ({left} left)")
        else:
            self.pipeline_finalize(job)          # every streamed segment finished before the key came up

    def _finish_empty(self, job):
        """Nothing came of this recording: an earlier dictation waiting on it is inserted now
        rather than sitting in the queue until the next dictation (M:2168-2174)."""
        self.pipe_cleanup(job)
        self._ui("hide_progress_bar")
        if not self.flush_pending():
            self._ui("hide_overlay")

    # ------------------------------------------------------------ segments (M:1969-2122)

    def dispatch_segment(self, seg, group, job=None):
        """Concatenate `group` into `<job dir>/seg_<seg>.wav`, transcribe it through the job's
        backend and report with on_segment_done. Fully asynchronous: several segments of one
        job may be in flight and finish in any order. The job's language and prompt are the
        snapshots taken at key-down. An abandoned job starts nothing."""
        job = job or self.current
        if job.abandoned:
            return None
        group = list(group)
        task = asyncio.ensure_future(self._run_segment(job, seg, group, Path(job.dir)))
        job.tasks[seg] = task
        self._tasks.add(task)
        task.add_done_callback(lambda t, job=job, seg=seg: self._task_done(job, seg, t))
        return task

    def _task_done(self, job, seg, task):
        self._tasks.discard(task)
        if job.tasks.get(seg) is task:
            del job.tasks[seg]

    async def _run_segment(self, job, seg, group, directory):
        count = len(group)
        try:
            text, lang = await self._transcribe_group(job, seg, group, directory / f"seg_{seg}.wav")
        except asyncio.CancelledError:
            log(f"pipeline: gen {job.gen} seg {seg} cancelled")
            raise
        except Exception as exc:                  # the overlay must never stay on "Transcribing..."
            log(f"pipeline: gen {job.gen} seg {seg} ERROR {exc.__class__.__name__}: {exc}")
            text, lang = "", None
        self.on_segment_done(job, seg, text, lang, count)

    async def _transcribe_group(self, job, seg, group, wav):
        """(text, detected language) of one segment. Failures give ("", None); an abandoned
        job gives the same, which on_segment_done then drops."""
        prefix = f"pipeline: gen {job.gen} seg {seg}"
        first, last = os.path.basename(group[0]), os.path.basename(group[-1])
        log(f"{prefix} concat {len(group)} chunks ({first} ... {last})")
        try:
            await asyncio.to_thread(concat_wavs, group, wav)
        except Exception as exc:
            if not job.abandoned:
                log(f"{prefix} concat FAILED ({exc.__class__.__name__}: {exc})")
            return "", None
        if job.abandoned:
            return "", None
        try:
            size = os.path.getsize(wav)
        except OSError:
            size = -1
        log(f"{prefix} concat OK - wav size={size} bytes")
        result = await job.backend.transcribe(wav, job.language, job.prompt, seg=seg,
                                              on_submit=lambda: self._on_submit(job, len(group)))
        if result is None:                        # abandoned while the request was out
            return "", None
        if result.error is not None:              # every provider failed: this is not silence
            job.failed_segs += 1
            job.last_error = result.error
        text, detected = result.text, result.lang
        # The Mac keeps `auto` as the language of a job whose server named none
        # (`effectiveLang == "auto" and detected or effectiveLang`, M:2105); a failed segment
        # reports nothing, as there. Backend returns Result("", None) for a failed local stage.
        if detected is None and job.language == "auto" and text:
            detected = "auto"
        if text and not self.is_noise(text):
            log(f"{prefix} accepted: '{text[:120]}'", private=True)
        else:
            log(f"{prefix} REJECTED (empty or hallucination): '{text[:80]}'", private=True)
            text = ""
        return text, detected

    def _on_submit(self, job, count):
        """The segment first reached a provider: submittedSecs advances once per segment,
        however often it falls down the chain, and only for the dictation in progress."""
        if job is self.current:
            self.submitted_secs += count
            self._ui("progress_changed")

    def on_segment_done(self, job, seg, text, detected, count):
        """onPipelineDone (M:1936-1962). Results are keyed by segment number, so segments
        that finish out of order still concatenate in order."""
        if job.abandoned:
            log(f"pipeline: gen {job.gen} seg {seg} came back after a stop - dropped")
            return
        job.results[seg] = text
        if detected and not job.lang:
            job.lang = detected
        job.done += 1
        # The progress bar and the overlay belong to the dictation in progress; a detached
        # job reporting in must not move them.
        if job is self.current:
            self.transcribed_secs += count or 0
            self._ui("progress_changed")
        log(f"pipeline: gen {job.gen} seg {seg} complete (done={job.done}/{job.total if job.finalizing else '?'})")
        # While recording the overlay belongs to the clock: the countdown only makes sense
        # once the total is known.
        if not job.finalizing:
            return
        left = job.total - job.done
        if left > 0:
            if job is self.current:
                self._ui("set_text", f"Transcribing... ({left} left)")
        else:
            self.pipeline_finalize(job)

    # ------------------------------------------------------------ delivery (M:1865-1932)

    def pipeline_finalize(self, job):
        """Assemble the job's text and deliver, queue or insert it."""
        if job.abandoned or job.inserted:
            return
        job.inserted = True
        parts = [job.results.get(n, "") for n in range(1, job.total + 1)]
        final = normalize_text(" ".join(p for p in parts if p))
        log(f"pipeline: gen {job.gen} finalized {job.total} seg(s): '{final}'", private=True)
        self.pipe_cleanup(job)
        error = self._failure(job, final)

        # This dictation finished behind a newer one. Inserting now would post keystrokes
        # into the trigger combo the user may still hold, and the overlay belongs to the
        # recording in progress, so it is queued; the next insertion carries it, in spoken order.
        if job is not self.current and not self.pipe_insert_is_safe():
            if final:
                self.pending.append(Pending(final, job.lang, job.target))
                log(f"pipeline: gen {job.gen} queued behind the current dictation ({len(self.pending)} pending)")
            elif error:
                self._report_failure(job, error, overlay=False)     # the overlay belongs to the newer dictation
            return

        if job is not self.current:
            # Nothing is recording and nothing else owns the overlay: deliver it on its own.
            log(f"pipeline: gen {job.gen} inserting late - the recorder is idle")
            if final:
                self._deliver(final, job.lang, job.target)
            elif error:
                self._report_failure(job, error, overlay=False)
            return

        # The queued text rides along to this dictation's destination: the user stands in it
        # right now, having just spoken into it. Its own target is dropped.
        queued, queued_lang, _target = self.take_pending()
        if queued is not None:
            final = f"{queued} {final}" if final else queued
            job.lang = job.lang or queued_lang
            log(f"pipeline: prepended a queued dictation ({len(queued)} chars) from an earlier recording")

        if not final:
            self._ui("hide_progress_bar")
            if error:
                self._report_failure(job, error, overlay=True)
            else:
                self._ui("hide_overlay")
            return
        if error:                                # an earlier dictation's text rides along; this one's failed
            self._report_failure(job, error, overlay=False)
        self._ui("progress_full")                # flash the completion bar, then fade it
        self._later(self.bar_fade_secs, self._fade_bar, job)
        self._deliver(final, job.lang, job.target)

    @staticmethod
    def _failure(job, final):
        """The message of the last provider failure when the dictation has no text of its own
        and at least one of its segments failed (a segment that came back empty because the
        audio was silent is not a failure); otherwise None."""
        if final or not job.failed_segs:
            return None
        return job.last_error or "request error"

    def _report_failure(self, job, error, *, overlay):
        """SPEC 10.5, a Linux addition: a dead server must not look like silence. The Mac only
        logs this (Appendix B item 5). A notification `Transcription failed: <error>`, and the
        same text on the overlay for 2.5 s when the overlay is this dictation's to use."""
        text = f"Transcription failed: {error}"
        log(f"pipeline: gen {job.gen} every provider failed - {text}")
        if self.notify is not None:
            try:
                self.notify(text)
            except Exception as exc:
                log(f"pipeline: notify failed ({exc.__class__.__name__}: {exc})")
        if overlay:
            self._ui("show_error", text)

    def _fade_bar(self, job):
        if job is self.current:
            self._ui("hide_progress_bar")
