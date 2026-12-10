"""Controller: the recording state machine (SPEC 4.4 to 4.8) and the overlay interaction rules
(SPEC 10.4). Port of M:2214-2463 (`tryWarmup`, `onRecorderReady`, `startRecording`,
`stopRecording`), M:1606-1631 (`emergencyStop`), M:2804-2822 (sleep recovery) and of the
overlay mouse handler M:1120-1197, against the pipeline of `pipeline.py`.

The controller owns exactly the state of SPEC 4.1: `is_warming_up`, `is_recording`,
`finalization_pending`, `recording_locked`, `overlay_pinned`, the finalize timers, the warm-up
timer and attempt counter, and the recorder handle. Every UI is a view of it. It runs on the
event loop thread; every timer is a `loop.call_later` handle stored on the controller, so an
emergency stop can cancel it. All durations are in `Timings` (defaults from SPEC section 3),
so the tests shrink them to milliseconds.

Entry points: `press()` and `release()` (the hotkey reader, T9), `start_recording()`,
`stop_recording(target=None)`, `emergency_stop()`, `toggle_lock()`, `overlay_click()` (the
UI's `overlay.click` request), `check_wake()` (the sleep detector; `start()` runs it every
second) and `shutdown()`.

Collaborators are injected, none is looked up globally:

  recorder_factory(out_dir, *, device, on_ready, on_exit) -> recorder
        the recorder of `recorder.RecorderProcess`: `start()` (coroutine or plain), `interrupt()`,
        `terminate()`, `supersede()`, `running`, `superseded`. It calls `on_ready(rec)` once when
        READY arrives and `on_exit(rec)` once after it ended, and neither after `supersede()`.
        The default builds a `RecorderProcess` (see `default_recorder_factory`).
  ui    an object with any of the methods of `Ui` below; a missing method is a no-op. It is
        also what the pipeline raises its overlay events through (via an adapter).
  focus object with `get()` -> signature or None (`focus.FocusProvider`, T10). The signature is
        taken as `str(sig)`; `sig.app_id` and `sig.app_name` (or `sig.wm_class`) name the app.
  play_sound(name, volume=None)   sounds; a failure is logged, never raised (T: "sound: no
        unguarded getByFile():play()")
  notify(text)   notifications titled `local-whisper`
  clipboard(text)   rescue of a queued transcript on an emergency stop
  inserter   where the finished text goes (SPEC 8.1): `insert(text, mode, app)` with mode
        `paste`, `copy` or `type`, and `press_enter()`; either may be a coroutine function.
        `MemoryInserter` below is the in-memory sink of the WAV-feed harness and the tests;
        the real one is `insert.Inserter` (T10)
  hooks   the action hooks (SPEC 9, T12): an object that may define `Ctx` (the context class,
        built as `Ctx(text=, lang=, output_mode=, app_name=, app_id=)`), `run_before(ctx)` and
        `run_after(ctx)`, each possibly a coroutine function. Without it the hooks are skipped
        and the plain `InsertCtx` below is used
  insert(text, lang, target)   a replacement for the whole insertion flow of `insert_transcribed_text`
        (the T8a hook); when given, `inserter`, `hooks` and the recent list are not used
  trigger_held()   True while the trigger keys are physically down (the hotkey reader)
  get_mic()   the pinned PipeWire node name or None (default `config.get_mic`)
  pipeline_factory(**callbacks) -> PipelineManager   default `PipelineManager`
  monotonic(), wall()   the clocks of the sleep detector
"""

import asyncio
import inspect
import time
from dataclasses import dataclass, field
from typing import Optional

from . import config, recent
from .log import log
from .pipeline import PipelineManager
from .recorder import RecorderProcess
from .textproc import is_hallucination, normalize_text, post_process

# Phases reported through `Ui.phase` (SPEC 4.1).
IDLE, WARMING, RECORDING, FINALIZING, TRANSCRIBING = "idle", "warming", "recording", "finalizing", "transcribing"

MIC_UNAVAILABLE_TEXT = "Микрофон недоступен"        # hard-coded Russian string, kept (SPEC 4.5)
STOPPED_TEXT = "Stopped"
STOPPED_RESCUED_TEXT = "Stopped - the earlier dictation is on the clipboard"


@dataclass
class Timings:
    """Every duration the controller uses; defaults are SPEC section 3."""

    warmup_attempt_secs: float = 1.0        # M:2217: how long one recorder gets to say READY
    warmup_max_attempts: int = 10           # M:2218
    warmup_tick_volume: float = 0.15        # M:2250: volume of the Tink before each attempt
    finalize_delay_secs: float = 0.3        # M:2446: stop to finalization
    finalize_watchdog_secs: float = 5.0     # M:2453: finalization when the timer above never fires
    mic_error_linger_secs: float = 2.5      # M:2376: the error text stays this long
    click_defer_secs: float = 0.01          # M:1155, M:1171: overlay handlers act after this
    wake_tick_secs: float = 1.0             # SPEC 4.8: sleep detector period
    wake_gap_secs: float = 3.0              # SPEC 4.8: wall minus monotonic jump that means "slept"
    enter_delay_secs: float = 0.15          # M:1684: Return after the insertion
    overlay_linger_secs: float = 0.5        # M:118: the final text stays this long
    misdirected_extra_linger_secs: float = 1.5      # M:1716: a misdirected text stays 0.5 + 1.5 s
    double_chime_gap_secs: float = 0.35     # M:1714: second Glass when nothing was typed


class Ui:
    """The events the controller raises towards the overlay and the menu icon. The real
    overlay model (T8b) subclasses this; a `ui` object that lacks a method is treated as if it
    had the no-op below. `set_text` on a hidden overlay is ignored (M:1215), it never shows it.

    phase(name)            idle, warming, recording, finalizing or transcribing; on change only
    set_text(text)         overlay text (SPEC 10.5)
    show_overlay()         a fresh overlay: pinned and locked are cleared (M:1193)
    hide_overlay()         remove the overlay (the controller has already applied the
                           pinned and recording guards of `hideOverlay`, M:1202)
    recording_started()    startRecordingIndicator (SPEC 10.3): clock, dot, bars from zero
    recording_stopped()    stopRecordingIndicator: freezes the elapsed time, hides dot, timer, pin
    lock_changed(locked)   the pin image flips (recordingLocked)
    pinned_changed(pinned) the background colour flips (overlayPinned)
    progress_changed()     submitted or transcribed seconds moved (from the pipeline)
    progress_full()        both bars to the full scale (from the pipeline)
    hide_progress_bar()    the three bars to alpha 0 (from the pipeline)
    recent_changed()       a dictation was added to the recent list (the menu lists it)
    attach(controller)     optional: called once by the controller, so a model can read the
                           pipeline's progress counters (`overlay_model.OverlayModel` does)
    """

    def phase(self, name): ...
    def set_text(self, text): ...
    def show_overlay(self): ...
    def hide_overlay(self): ...
    def recording_started(self): ...
    def recording_stopped(self): ...
    def lock_changed(self, locked): ...
    def pinned_changed(self, pinned): ...
    def progress_changed(self): ...
    def progress_full(self): ...
    def hide_progress_bar(self): ...
    def recent_changed(self): ...


@dataclass
class InsertCtx:
    """The context of one insertion (SPEC 9.2 names), used when no `hooks.Ctx` is supplied.
    `original_text` is the text as it was when the context was built, before any hook edit
    (the recent-dictations entry is made from it, SPEC 8.1 step 6)."""

    text: str
    lang: Optional[str] = None
    output_mode: str = "paste"
    app_name: Optional[str] = None
    app_id: Optional[str] = None
    insert: bool = True
    inserted: bool = False
    handled: bool = False
    timestamp: float = field(default_factory=time.time)
    original_text: str = field(init=False)

    def __post_init__(self):
        self.original_text = self.text

    @property
    def text_lower(self) -> str:
        return self.text.lower()

    @property
    def app_bundle_id(self):
        return self.app_id

    @property
    def iso_time(self) -> str:
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.timestamp))

    def set_text(self, text):
        if isinstance(text, str):
            self.text = normalize_text(text)

    def disable_insert(self):
        self.insert = False

    def enable_insert(self):
        self.insert = True


class MemoryInserter:
    """An inserter that only remembers. The WAV-feed harness and the tests use it, so no
    keystroke, clipboard or window of the live session is touched. `events` is the ordered
    record: `("insert", text, mode)`, `("enter",)` and `("keystroke", mods, key)`; `inserts` has
    `(text, mode, app)`, `keystrokes` has `(mods, key)`."""

    def __init__(self):
        self.events = []
        self.inserts = []
        self.enters = 0
        self.keystrokes = []

    def insert(self, text, mode, app=None):
        self.inserts.append((text, mode, app))
        self.events.append(("insert", text, mode))

    def press_enter(self):
        self.enters += 1
        self.events.append(("enter",))

    def keystroke(self, mods, key):
        """`ctx.keystroke(mods, key)` of the action hooks (SPEC 9.2); `insert.Inserter` has the
        same method, as a coroutine function."""
        self.keystrokes.append((list(mods), key))
        self.events.append(("keystroke", list(mods), key))

    @property
    def last_text(self) -> Optional[str]:
        return self.inserts[-1][0] if self.inserts else None


def default_recorder_factory(source=None, speed=None, env=None):
    """A factory of `RecorderProcess` for the real daemon (`source` None means the live
    microphone) and for the WAV-feed harness (`source` `file:WAV`, `speed` N)."""
    def make(out_dir, *, device=None, on_ready=None, on_exit=None):
        return RecorderProcess(out_dir, device=device, source=source, speed=speed, env=env,
                               on_ready=on_ready, on_exit=on_exit)
    return make


class _PipelineUi:
    """What the pipeline calls (`PipelineManager.ui`), routed through the controller so the
    soft-hide guards apply and the phase follows."""

    def __init__(self, controller):
        self._c = controller

    def set_text(self, text):
        self._c.set_overlay_text(text)         # no phase change: `finalize` raises it once the job is marked

    def hide_overlay(self):
        self._c.hide_overlay()
        self._c.sync_phase()

    def hide_progress_bar(self):
        self._c._ui("hide_progress_bar")
        self._c.sync_phase()

    def progress_changed(self):
        self._c._ui("progress_changed")

    def progress_full(self):
        self._c._ui("progress_full")
        self._c.sync_phase()

    def show_error(self, text):
        self._c.show_error(text)


class Controller:
    def __init__(self, *, recorder_factory=None, ui=None, focus=None, play_sound=None, notify=None,
                 clipboard=None, insert=None, inserter=None, hooks=None, trigger_held=None, get_mic=None,
                 timings=None, pipeline_factory=None, monotonic=time.monotonic, wall=time.time):
        self.timings = timings or Timings()
        self.recorder_factory = recorder_factory or default_recorder_factory()
        self.ui = ui if ui is not None else Ui()
        self.focus = focus
        self._play_sound = play_sound
        self._notify_fn = notify
        self._clipboard_fn = clipboard
        self._insert_fn = insert
        self.inserter = inserter
        self.hooks = hooks
        self._trigger_held = trigger_held or (lambda: False)
        self._get_mic = get_mic or config.get_mic
        self._mono = monotonic
        self._wall = wall

        # SPEC 4.1 state
        self.is_warming_up = False
        self.is_recording = False
        self.finalization_pending = False
        self.recording_locked = False
        self.overlay_pinned = False
        self.warmup_attempt = 0
        self.recorder = None                    # recorderTask: kept while the process still flushes
        self.captured_app = None                # the focus signature taken by captureActiveApp (M:751)
        self.captured_app_name = None
        self.captured_app_id = None
        self.last_insertion = None              # what the last finishInsertion did (dict), for the harness

        # timers (handles of loop.call_later)
        self._finalize_timer = None
        self._finalize_watchdog = None
        self._warmup_timer = None
        self._error_hide_timer = None
        self._tick_handle = None
        self._linger_timer = None               # the deferred hide after an insertion (M:1717)
        self._late = set()                      # Return key and second chime timers
        self._insertions = set()                # running `finish_insertion` tasks
        self._tasks = set()

        # overlay mouse state (M:1128): the target taken at mouse-down, and "stop on mouse-up"
        self._click_target = None
        self._stop_on_up = False

        self._last_mono = self._mono()
        self._last_wall = self._wall()
        self._phase = IDLE

        factory = pipeline_factory or PipelineManager
        self.pipeline = factory(insert=self.insert_transcribed_text, busy=self.busy,
                                recording=lambda: self.is_recording, ui=_PipelineUi(self),
                                clipboard=self._to_clipboard, notify=self.notify)
        attach = getattr(self.ui, "attach", None)        # the overlay model reads the progress counters
        if callable(attach):
            attach(self)

    # ================================================================ small helpers

    def _ui(self, name, *args):
        method = getattr(self.ui, name, None)
        if method is None:
            return
        try:
            method(*args)
        except Exception as exc:                # a broken overlay must not stop a dictation
            log(f"controller: ui.{name} failed ({exc.__class__.__name__}: {exc})")

    def _sound(self, name, volume=None):
        if self._play_sound is None:
            return
        try:
            if volume is None:
                self._play_sound(name)
            else:
                self._play_sound(name, volume)
        except Exception as exc:
            log(f"sound: {name} failed ({exc.__class__.__name__}: {exc})")

    def notify(self, text):
        if self._notify_fn is None:
            return
        try:
            self._notify_fn(text)
        except Exception as exc:
            log(f"notify: failed ({exc.__class__.__name__}: {exc})")

    def _to_clipboard(self, text):
        if self._clipboard_fn is not None:
            self._clipboard_fn(text)

    @staticmethod
    def _later(delay, fn, *args):
        return asyncio.get_running_loop().call_later(delay, fn, *args)

    def _later_tracked(self, delay, fn, *args):
        """A timer that `shutdown` cancels (the Return key and the second chime)."""
        handle = None

        def fire():
            self._late.discard(handle)
            fn(*args)
        handle = self._later(delay, fire)
        self._late.add(handle)

    @staticmethod
    def _cancel(handle):
        if handle is not None:
            handle.cancel()
        return None

    def _spawn_task(self, coro):
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def busy(self) -> bool:
        """The recorder side is active, so a finished dictation must not be inserted now
        (pipeInsertIsSafe, M:1822-1828: the trigger being held counts, the insertion posts
        keystrokes into the combo)."""
        return bool(self.is_recording or self.is_warming_up or self.finalization_pending or self._trigger_held())

    def trigger_held(self) -> bool:
        return bool(self._trigger_held())

    # ================================================================ phase and state

    def _transcribing(self):
        return [j for j in self.pipeline.live.values() if not j.abandoned and (j.finalizing or j.next_seg > 1)]

    @property
    def phase(self) -> str:
        if self.is_warming_up:
            return WARMING
        if self.is_recording:
            return RECORDING
        if self.finalization_pending:
            return FINALIZING
        if self._transcribing():
            return TRANSCRIBING
        return IDLE

    def sync_phase(self):
        """Raise `ui.phase` when the derived phase changed (it also drives the menu icon)."""
        phase = self.phase
        if phase != self._phase:
            self._phase = phase
            self._ui("phase", phase)

    def state(self) -> dict:
        """The `state` event of the UI protocol (ARCHITECTURE 5); `jobs` counts the dictations
        that have audio in flight."""
        return {"recording": self.is_recording, "warming": self.is_warming_up, "locked": self.recording_locked,
                "jobs": len(self._transcribing()), "phase": self.phase}

    # ================================================================ overlay helpers

    def set_overlay_text(self, text):
        self._ui("set_text", text)

    def show_overlay(self):
        """showOverlay (M:1193): a fresh overlay, neither pinned nor locked. A hide still
        scheduled by the previous dictation's insertion is dropped: on the Mac it would
        delete this overlay during the warm-up, when the isRecording guard does not hold yet."""
        self.overlay_pinned = False
        self.recording_locked = False
        self._linger_timer = self._cancel(self._linger_timer)
        self._ui("show_overlay")

    def hide_overlay(self):
        """hideOverlay (M:1202): a pinned overlay stays, and nothing is torn down mid-dictation
        (a previous dictation's deferred hide would kill the live overlay)."""
        if self.overlay_pinned or self.is_recording:
            return
        self._ui("hide_overlay")

    def force_hide_overlay(self):
        """forceHideOverlay (M:1210): unconditional."""
        self.overlay_pinned = False
        self._linger_timer = self._cancel(self._linger_timer)
        self._ui("hide_overlay")

    def show_error(self, text):
        """An error text on the overlay that goes away by itself after 2.5 s (SPEC 10.5, the
        same timer as the unavailable-microphone text). A new recording cancels the hide."""
        self._error_hide_timer = self._cancel(self._error_hide_timer)
        self._linger_timer = self._cancel(self._linger_timer)
        self.set_overlay_text(text)
        self._error_hide_timer = self._later(self.timings.mic_error_linger_secs, self._hide_error)
        self.sync_phase()

    # ================================================================ focus

    def focus_target(self) -> Optional[str]:
        """focusTargetId (SPEC 8.3): the signature of what is focused now, None when unknown
        (the check is then skipped). `focus.get()` is called synchronously."""
        return self._signature_text(self._focus_now())

    def _focus_now(self):
        if self.focus is None:
            return None
        try:
            return self.focus.get()
        except Exception as exc:
            log(f"focus: lookup failed ({exc.__class__.__name__}: {exc})")
            return None

    @staticmethod
    def _signature_text(sig) -> Optional[str]:
        if sig is None:
            return None
        return sig if isinstance(sig, str) else str(sig)

    def current_focus(self):
        """The focus signature of what is focused now, None when unknown: for callers outside the
        dictation flow (the menu pastes a recent dictation into it)."""
        return self._focus_now()

    def capture_active_app(self):
        """captureActiveApp (M:751): the app focused at the start of the warm-up attempt."""
        sig = self._focus_now()
        app_id = name = None
        if sig is not None:
            app_id = getattr(sig, "app_id", None)
            name = getattr(sig, "app_name", None) or getattr(sig, "wm_class", None)
        self.captured_app = sig
        self.captured_app_id = app_id
        self.captured_app_name = name or app_id

    # ================================================================ hotkey entry points (M:2759-2777)

    def press(self):
        """The trigger went down. A no-op while recording or warming up."""
        try:
            if not self.is_recording:
                self.start_recording()
        except Exception as exc:
            log(f"controller: press failed ({exc.__class__.__name__}: {exc})")

    def release(self):
        """The trigger is no longer fully held. Ignored while the dictation is locked: the pin,
        the X or an emergency stop ends it (a later unlock with the trigger up stops on mouse-up)."""
        try:
            if (self.is_recording or self.is_warming_up) and not self.recording_locked:
                self.stop_recording()
        except Exception as exc:
            log(f"controller: release failed ({exc.__class__.__name__}: {exc})")

    def chord_cancel(self):
        """The hold tracker saw another key go down right after the trigger: the trigger is part
        of a shortcut (Right Ctrl + C), not a dictation (SPEC 4.2 chord guard).

        Deviation from the Mac, which has no chord guard (SPEC 4.2): this is not a release. While
        warming up it takes the path of a key released before the device was ready. While
        recording it is just as silent: the recorder is terminated, the job is dropped without
        a transcription or an insertion, no sound plays and the overlay goes away. The audio
        that was already written stays in the archive, as for every other stop. The controller
        is idle afterwards and the next press starts a normal dictation. Ignored while the
        dictation is locked, as a release is."""
        try:
            if self.recording_locked:
                return
            if self.is_warming_up:
                self.stop_recording()
            elif self.is_recording:
                self._discard_recording()
        except Exception as exc:
            log(f"controller: chord cancel failed ({exc.__class__.__name__}: {exc})")

    def _discard_recording(self):
        self.is_recording = False
        log("recording: cancelled (another key went down right after the trigger) - audio not transcribed")
        self._ui("recording_stopped")
        rec = self.recorder
        if rec is not None and rec.running:
            # terminate, not interrupt, as in an emergency stop: nothing wants the last partial
            # chunk. The handle stays, so the next warm-up can still find a slow exit.
            rec.terminate()
        self.pipeline.discard(self.pipeline.current)
        self.hide_overlay()
        self.pipeline.flush_pending()            # as the warm-up cancel does
        self.sync_phase()

    # ================================================================ startRecording (M:2381-2404)

    def start_recording(self):
        if self.is_recording or self.is_warming_up:
            return
        self._error_hide_timer = self._cancel(self._error_hide_timer)   # a stale "hide the error" would kill this overlay
        if self.finalization_pending:
            # A fast re-press inside the 0.3 s window, or a timer lost over sleep. Flush the old
            # job and fall through: returning here would swallow the key press.
            self.finalization_pending = False
            self._cancel_finalize_timers()
            log("recovery: flushing pending finalization, then starting the new recording")
            self._do_final()
        self.pipeline.start_job()
        self.is_warming_up = True
        self.warmup_attempt = 0
        log("warmup: probing audio device...")
        self.show_overlay()
        self.set_overlay_text("...")
        self.sync_phase()
        self._try_warmup()

    # ================================================================ tryWarmup (M:2257-2379)

    def _try_warmup(self):
        if not self.is_warming_up:
            return
        self.warmup_attempt += 1
        attempt, limit = self.warmup_attempt, self.timings.warmup_max_attempts
        log(f"warmup: attempt {attempt}/{limit}")
        self._sound("Tink", self.timings.warmup_tick_volume)
        self.set_overlay_text(f"... {attempt}/{limit}")

        # A recorder of the previous dictation can still be flushing (stop only sent SIGINT).
        # It writes into its own generation's directory, but it still holds the microphone.
        old = self.recorder
        if old is not None and old.running:
            log("warmup: terminating a still-running recorder from the previous dictation")
            old.supersede()
            old.terminate()
        self.recorder = None

        job = self.pipeline.current
        job_dir = self.pipeline.begin_attempt(job, attempt)     # g<gen>_attempt<N> from attempt 2; cursors back to 1
        self.capture_active_app()
        log(f"recording: app={self.captured_app_name} ({self.captured_app_id})")

        rec = self.recorder_factory(job_dir, device=self._pinned_mic(), on_ready=self._on_recorder_ready,
                                    on_exit=self._on_recorder_exit)
        self.recorder = rec
        self._spawn_task(self._start_recorder(rec))
        self._warmup_timer = self._later(self.timings.warmup_attempt_secs, self._warmup_timeout)

    def _pinned_mic(self):
        try:
            return self._get_mic() or None
        except Exception as exc:
            log(f"warmup: mic lookup failed ({exc.__class__.__name__}: {exc})")
            return None

    async def _start_recorder(self, rec):
        try:
            started = rec.start()
            if inspect.isawaitable(started):
                await started
        except Exception as exc:
            log(f"recording: ERROR - could not start the recorder ({exc.__class__.__name__}: {exc})")
            return
        # Superseded while the process was still being created: terminate() found nothing to
        # signal then, so the process that has just appeared must not live on holding the mic.
        if getattr(rec, "superseded", False):
            rec.terminate()

    def _warmup_timeout(self):
        self._warmup_timer = None
        if not self.is_warming_up:
            return
        # Superseded even when it is not running: a process that is still being created must
        # be terminated when it appears (`_start_recorder`), not left holding the microphone.
        rec = self.recorder
        if rec is not None:
            rec.supersede()
            rec.terminate()
        self.recorder = None
        if self.warmup_attempt < self.timings.warmup_max_attempts:
            log("warmup: no response, retrying...")
            self._try_warmup()
            return
        # Every attempt failed: say so and do NOT record.
        self.is_warming_up = False
        self.warmup_attempt = 0
        log(f"warmup: FAILED after {self.timings.warmup_max_attempts} attempts - audio device unresponsive")
        self.set_overlay_text(MIC_UNAVAILABLE_TEXT)
        self._sound("Basso")
        self._error_hide_timer = self._later(self.timings.mic_error_linger_secs, self._hide_error)
        self.sync_phase()

    def _hide_error(self):
        self._error_hide_timer = None
        self.hide_overlay()

    def _cancel_warmup(self):
        """cancelWarmup (M:2240): the timer stops and the recorder is terminated; its late
        READY, output and exit belong to nothing now."""
        self._warmup_timer = self._cancel(self._warmup_timer)
        rec, self.recorder = self.recorder, None
        if rec is not None:
            rec.supersede()
            rec.terminate()

    # ================================================================ onRecorderReady (M:2221-2238)

    def _on_recorder_ready(self, rec):
        if rec is not self.recorder or not self.is_warming_up:
            return                               # superseded, or the key was released already
        log(f"warmup: device ready on attempt {self.warmup_attempt}")
        self.is_warming_up = False
        self.warmup_attempt = 0
        self.is_recording = True
        self._warmup_timer = self._cancel(self._warmup_timer)
        log("recording: start (audio flowing)")
        self.set_overlay_text("")
        self._ui("recording_started")
        self._sound("Pop")
        self.pipeline.start_streaming()          # also zeroes the progress counters (M:1542)
        self.sync_phase()

    def _on_recorder_exit(self, rec):
        if self.recorder is rec:                 # a slow exit of a predecessor must not clear this handle
            self.recorder = None

    # ================================================================ stopRecording (M:2408-2463)

    def stop_recording(self, target=None):
        """`target` overrides where the text belongs, for a stop that did not come from the
        keyboard (the overlay's pin) and so cannot trust what is focused now."""
        was_locked = self.recording_locked
        self.recording_locked = False
        if was_locked:
            self._ui("lock_changed", False)
        if self.is_warming_up:
            self.is_warming_up = False
            self.warmup_attempt = 0
            self._cancel_warmup()
            log("warmup: cancelled (key released before device ready)")
            self.hide_overlay()
            # Nothing is held any more, so a transcript queued while this recording was starting
            # goes in now instead of waiting for a dictation that may never come.
            self.pipeline.flush_pending()
            self.sync_phase()
            return
        if not self.is_recording:
            return
        self.is_recording = False
        log("recording: stop")

        # Pin down where this dictation is meant to go while the user is still there; it is
        # re-checked just before the insertion.
        job = self.pipeline.current
        pinned = target if target is not None else self.focus_target()
        if job is not None:
            job.target = pinned
        log(f"insert: target at release: {pinned}", private=True)

        self._ui("recording_stopped")
        rec = self.recorder
        if rec is not None and rec.running:
            rec.interrupt()                      # SIGINT: it flushes its last partial chunk and exits 0
        # The handle stays: the process is still flushing, and the next warm-up uses it to find
        # and kill a slow predecessor. `_on_recorder_exit` clears it.

        self.finalization_pending = True
        self._finalize_timer = self._later(self.timings.finalize_delay_secs, self._finalize_timer_fired)
        self._finalize_watchdog = self._later(self.timings.finalize_watchdog_secs, self._finalize_watchdog_fired)
        self._sound("Tink")
        self.sync_phase()

    def _finalize_timer_fired(self):
        self._finalize_timer = None
        if not self.finalization_pending:
            return
        self.finalization_pending = False
        self._finalize_watchdog = self._cancel(self._finalize_watchdog)
        self._do_final()

    def _finalize_watchdog_fired(self):
        self._finalize_watchdog = None
        if not self.finalization_pending:
            return
        self.finalization_pending = False
        self._finalize_timer = self._cancel(self._finalize_timer)
        log("recovery: finalization timer delayed, starting directly")
        self._do_final()

    def _cancel_finalize_timers(self):
        self._finalize_timer = self._cancel(self._finalize_timer)
        self._finalize_watchdog = self._cancel(self._finalize_watchdog)

    def _do_final(self):
        """doFinalTranscription on the current job. An error here is logged: it must neither
        swallow the key press that flushed it nor leave the overlay on `...`."""
        try:
            self.pipeline.finalize()
        except Exception as exc:
            log(f"final: ERROR ({exc.__class__.__name__}: {exc})")
        self.sync_phase()

    # ================================================================ emergency stop (M:1606-1631)

    def emergency_stop(self) -> Optional[str]:
        """Menu item, the overlay X, or the lock logic. Returns the rescued transcript (copied
        to the clipboard by the pipeline) or None."""
        log("emergency stop")
        self.is_recording = False
        self.recording_locked = False
        self._stop_on_up = False
        self.finalization_pending = False
        # Cancel the pending finalization: otherwise the timer armed by stop_recording() still
        # fires and pastes the transcript into whatever is focused after the stop.
        self._cancel_finalize_timers()
        # Port fix (SPEC 4.7): X or the menu during warm-up stops it too, instead of letting
        # the retries go on.
        self._error_hide_timer = self._cancel(self._error_hide_timer)
        was_warming = self.is_warming_up
        self.is_warming_up = False
        self.warmup_attempt = 0
        self._ui("recording_stopped")
        if was_warming:
            self._cancel_warmup()
        elif self.recorder is not None and self.recorder.running:
            # terminate, not interrupt: the transcription is abandoned and the recorded audio
            # stays archived. The handle stays for the exit callback, so a re-press can still
            # detect a slow exit.
            self.recorder.terminate()
        # Every live job is abandoned, one a newer recording detached included; a transcript
        # that already finished is rescued to the clipboard rather than dropped.
        rescued = self.pipeline.reset()
        for task in list(self._insertions):      # a transcript still in the hooks must not be typed after a stop
            task.cancel()
        self.force_hide_overlay()
        self.sync_phase()
        self.pipeline.cancel_inflight()          # killall whisper-cli
        self.notify(STOPPED_RESCUED_TEXT if rescued else STOPPED_TEXT)
        return rescued

    # ================================================================ overlay interaction (SPEC 10.4)

    def toggle_lock(self) -> bool:
        """The pin: only while warming up or recording. Returns the new lock state."""
        if not (self.is_recording or self.is_warming_up):
            return self.recording_locked
        self.recording_locked = not self.recording_locked
        self._ui("lock_changed", self.recording_locked)
        log("overlay: dictation locked (hands-free)" if self.recording_locked else "overlay: dictation unlocked")
        return self.recording_locked

    def set_pinned(self, pinned):
        self.overlay_pinned = bool(pinned)
        self._ui("pinned_changed", self.overlay_pinned)

    def overlay_click(self, target, phase, focus=None):
        """`overlay.click` of the UI protocol: `target` is close, lock or bg, `phase` is down or
        up. `focus` is what the client saw focused at mouse-down (what `focus.get()` returns);
        None asks the provider now. A mouse-down records the destination first, while the
        window under the pointer is still the user's. Handing the focus back after the click is
        the client's job (the overlay is non-activating)."""
        if phase == "down":
            self._click_target = self._signature_text(focus) if focus is not None else self.focus_target()
        if target == "close":
            if phase == "down":
                self._close_down()
            return
        if target == "lock":
            if phase == "up":
                if self._stop_on_up:
                    self._stop_on_up = False
                    self._later(self.timings.click_defer_secs, self._stop_from_click, self._click_target)
                return
            if self.is_recording or self.is_warming_up:
                locked = self.toggle_lock()
                # Unlocking is the release, unless the trigger is still held: then its
                # release ends the dictation as usual.
                self._stop_on_up = not locked and not self.trigger_held()
            return
        if target == "bg" and phase == "up":
            self.set_pinned(not self.overlay_pinned)
            if self.overlay_pinned:
                log("overlay pinned")
            else:
                log("overlay unpinned")
                if not self.is_recording:
                    self.hide_overlay()

    def _close_down(self):
        log("overlay: X close")
        self._ui("hide_overlay")                 # at once; the rest is deferred, as on the Mac
        self._later(self.timings.click_defer_secs, self._close_deferred)

    def _close_deferred(self):
        self.overlay_pinned = False
        if self.is_recording or self.is_warming_up:
            self.emergency_stop()

    def _stop_from_click(self, target):
        try:
            self.stop_recording(target)
        except Exception as exc:
            log(f"controller: stop from the pin failed ({exc.__class__.__name__}: {exc})")

    # ================================================================ sleep recovery (SPEC 4.8)

    def start(self):
        """Start the sleep detector (needs the running loop)."""
        self._last_mono = self._mono()
        self._last_wall = self._wall()
        self._tick_handle = self._cancel(self._tick_handle)
        self._tick_handle = self._later(self.timings.wake_tick_secs, self._tick)

    def _tick(self):
        self._tick_handle = None
        try:
            self.check_wake()
            self.sync_phase()
        except Exception as exc:
            log(f"system: wake check failed ({exc.__class__.__name__}: {exc})")
        self._tick_handle = self._later(self.timings.wake_tick_secs, self._tick)

    def check_wake(self) -> bool:
        """The monotonic clock stops during suspend and the wall clock does not, so a wall
        advance beyond the monotonic one by more than `wake_gap_secs` means the machine slept
        (a loop stall moves both alike). Returns True when it handled a wake."""
        mono, wall = self._mono(), self._wall()
        gap = (wall - self._last_wall) - (mono - self._last_mono)
        self._last_mono, self._last_wall = mono, wall
        if gap <= self.timings.wake_gap_secs:
            return False
        self.on_wake()
        return True

    def on_wake(self):
        log("system: woke from sleep")
        if self.finalization_pending:
            self.finalization_pending = False
            self._cancel_finalize_timers()
            log("system: finalization timer was lost across sleep, resuming now")
            self._do_final()
        elif self.is_recording:
            log("system: recording was still active across sleep, forcing stop")
            self.stop_recording()

    # ================================================================ insertion (SPEC 8.1, M:1638-1731)

    @property
    def inserting(self) -> bool:
        """True while a finished dictation is still going through the hooks and the inserter."""
        return bool(self._insertions)

    def insert_transcribed_text(self, text, lang, target):
        """insertTranscribedText (M:1720-1731): called by the pipeline with a finished
        dictation. An empty or hallucinated text only hides the overlay; otherwise the app-aware
        post-processing runs and `finish_insertion` takes over as a task that starts at once,
        so a synchronous inserter has finished when this returns. Returns that task or None."""
        if self._insert_fn is not None:
            self._insert_fn(text, lang, target)
            return None
        if text == "" or is_hallucination(text):
            self.hide_overlay()
            return None
        text = post_process(text, self.captured_app if self.captured_app is not None else self.captured_app_id)
        if text == "":
            self.hide_overlay()
            return None
        task = asyncio.Task(self._finish_logged(text, lang, target), loop=asyncio.get_running_loop(), eager_start=True)
        if not task.done():
            self._insertions.add(task)
            task.add_done_callback(self._insertions.discard)
        return task

    async def _finish_logged(self, text, lang, target):
        try:
            await self.finish_insertion(text, lang, target)
        except asyncio.CancelledError:
            log("final: insertion cancelled")
            raise
        except Exception as exc:                 # the overlay must not stay on "Transcribing..."
            log(f"final: ERROR in the insertion ({exc.__class__.__name__}: {exc})")
            self.hide_overlay()

    def _focus_moved(self, target) -> bool:
        """True when what is focused now differs from `target` (SPEC 8.3); a missing signature
        on either side skips the check. Logs the two signatures when it moved."""
        if target is None:
            return False
        now = self.focus_target()
        if now is None or now == target:
            return False
        log("insert: focus moved since the key was released -- clipboard only\n"
            f"  target: {target}\n  now:    {now}")
        return True

    async def finish_insertion(self, text, lang, target):
        """finishInsertion (M:1652-1717). `target` is the focus signature taken when the key
        was released; when what is focused now differs, nothing is typed and the text goes to
        the clipboard (`misdirected`, two chimes, a longer overlay). An empty string as target
        matches no focus: it marks a batch of dictations aimed at different places."""
        mode, misdirected = config.get_output_mode(), False
        if mode != "copy" and self._focus_moved(target):
            misdirected = True
            mode = "copy"

        ctx = self._make_ctx(normalize_text(text), lang or config.get_lang(), mode)
        await self._run_hook("run_before", ctx)

        final_text = normalize_text(ctx.text)
        if final_text == "":
            log("final: empty text after actions")
            self.hide_overlay()
            return

        if ctx.insert:
            # SPEC 8.3: re-checked immediately before the insertion. The hooks above can take a
            # while (a shell command may run for 30 s), and the user may have moved on meanwhile.
            if ctx.output_mode != "copy" and self._focus_moved(target):
                misdirected = True
                ctx.output_mode = "copy"
            ctx.inserted = await self._insert_at_cursor(final_text, ctx.output_mode)
            if config.get_enter_mode() and ctx.output_mode != "copy":
                self._later_tracked(self.timings.enter_delay_secs, self._press_enter)
        else:
            log("final: insertion disabled by action hooks")

        ctx.text = final_text
        await self._run_hook("run_after", ctx)

        recent.add({"text": ctx.original_text, "time": int(time.time()), "inserted": ctx.inserted,
                    "app": self.captured_app_name or "?"})
        self._ui("recent_changed")

        display = final_text
        if lang:
            display += f" [{lang.upper()}]"
        if misdirected:
            display = "CLIPBOARD: " + display
        self.last_insertion = {"text": final_text, "lang": lang, "mode": ctx.output_mode,
                               "misdirected": misdirected, "inserted": ctx.inserted, "display": display}
        self.set_overlay_text(display)
        self._sound("Glass")
        if misdirected:
            # Two chimes, not one: nothing was typed, the text is waiting on the clipboard.
            self._later_tracked(self.timings.double_chime_gap_secs, self._sound, "Glass")
        linger = self.timings.overlay_linger_secs
        if misdirected:
            linger += self.timings.misdirected_extra_linger_secs
        self._linger_timer = self._cancel(self._linger_timer)
        self._linger_timer = self._later(linger, self._linger_done)

    def _linger_done(self):
        self._linger_timer = None
        self.hide_overlay()

    def _make_ctx(self, text, lang, mode):
        factory = getattr(self.hooks, "Ctx", None) or InsertCtx
        return factory(text=text, lang=lang, output_mode=mode, app_name=self.captured_app_name,
                       app_id=self.captured_app_id)

    async def _run_hook(self, name, ctx):
        """beforeInsert plus the actions list, or afterInsert: under pcall on the Mac, so a
        hook that raises is logged and the dictation goes on."""
        hook = getattr(self.hooks, name, None)
        if hook is None:
            return
        try:
            result = hook(ctx)
            if inspect.isawaitable(result):
                await result
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log(f"actions: {name} failed ({exc.__class__.__name__}: {exc})")

    async def _insert_at_cursor(self, text, mode) -> bool:
        """insertTextAtCursor (M:1638-1649). The inserter does the work for `paste`, `copy`
        and `type`; a failure puts the text on the clipboard sink instead of losing it."""
        if self.inserter is None:
            log("insert: no inserter configured")
            self._to_clipboard(text)
            return False
        app = self.captured_app if self.captured_app is not None else self.captured_app_id
        try:
            result = self.inserter.insert(text, mode, app)
            if inspect.isawaitable(result):
                await result
            return True
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log(f"insert: failed ({exc.__class__.__name__}: {exc}) - text copied instead")
            self._to_clipboard(text)
            return False

    def _press_enter(self):
        """Return after the insertion, when enter mode is on (M:1684)."""
        press = getattr(self.inserter, "press_enter", None)
        if press is None:
            return
        try:
            result = press()
            if inspect.isawaitable(result):
                self._spawn_task(self._guard("insert: Return key failed", result))
        except Exception as exc:
            log(f"insert: Return key failed ({exc.__class__.__name__}: {exc})")

    @staticmethod
    async def _guard(label, awaitable):
        try:
            await awaitable
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log(f"{label} ({exc.__class__.__name__}: {exc})")

    # ================================================================ shutdown (SPEC 13.2)

    def shutdown(self):
        """Stop timers, terminate the recorder and cancel running segments (a local whisper-cli
        dies with its task). Recorded audio is already on disk."""
        self._cancel_finalize_timers()
        self._warmup_timer = self._cancel(self._warmup_timer)
        self._error_hide_timer = self._cancel(self._error_hide_timer)
        self._tick_handle = self._cancel(self._tick_handle)
        self._linger_timer = self._cancel(self._linger_timer)
        for handle in list(self._late):
            handle.cancel()
        self._late.clear()
        for task in list(self._insertions):
            task.cancel()
        if self.recorder is not None:
            self.recorder.supersede()
            self.recorder.terminate()
        self.pipeline.cancel_inflight()
