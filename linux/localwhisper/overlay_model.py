"""The overlay as data (SPEC 10): what the strip shows, with no drawing. Port of the state
that the Mac keeps in canvas elements: `createOverlay`, `setOverlayText`, `hideProgressBar`,
`startRecordingIndicator`, `updateProgressBar`, `stopRecordingIndicator` (M:1030-1210,
M:1513-1594).

`OverlayModel` implements the `controller.Ui` events. Whatever draws the strip (the Shell
extension, the GTK fallback, a test) is a view of `snapshot()`, which has the shape of the
`overlay` event of the UI protocol (ARCHITECTURE 5) plus the fields a renderer needs to
reproduce the Mac exactly:

  {"t": "overlay", "visible": bool, "text": str, "timer": "m:ss" or "", "dot": bool,
   "locked": bool, "pinned": bool, "pin_visible": bool,
   "bars": {"rec": 0..1, "sub": 0..1, "done": 0..1, "visible": bool, "scale_secs": int},
   "bg": [r, g, b, a]}

The bar fractions are the Mac's `recFrac`, `submittedFrac` and `doneFrac`; `widths()` turns
them into pixels with the Mac's rounding (the recording bar is at least one pixel wide).
`bg` is the background colour: `BG_COLOR` on a fresh overlay, `BG_PINNED` when pinned,
`BG_UNPINNED` after unpinning (alpha 0.38, not the fresh 0.50: M:1183, M:1186).

The model emits a snapshot through `emit(snapshot)` when something changed, and every second
while recording (the clock tick of SPEC 10.3 changes the timer text and the bars). The pulse
of the dot is not emitted: renderers animate it themselves with `Pulse`, so no high-rate
traffic exists.

The progress counters (`submittedSecs`, `transcribedSecs` of the Mac) belong to the pipeline.
`attach(controller)`, called by the controller when the model is its `ui`, reads and writes
them there; a model used alone keeps its own `submitted_secs` and `transcribed_secs`.
"""

import asyncio
import math
import time
from typing import Callable, Optional

from .log import log

# SPEC 10.2 colours (r, g, b, a) and geometry.
BG_COLOR = (0.93, 0.93, 0.95, 0.50)
BG_PINNED = (0.85, 0.89, 0.97, 0.55)
BG_UNPINNED = (0.93, 0.93, 0.95, 0.38)
BAR_REC_COLOR = (1.0, 0.35, 0.15, 0.50)
BAR_TXN_COLOR = (0.48, 0.63, 0.74, 0.95)
BAR_DONE_COLOR = (0.62, 0.62, 0.64, 1.0)
DOT_COLOR = (0.85, 0.10, 0.10, 1.0)
TIMER_COLOR = (0.75, 0.15, 0.15, 1.0)
TEXT_COLOR = (0.12, 0.12, 0.14, 1.0)

BAR_MAX = 420                 # px, the window width (M:1515)
BAR_HEIGHT = 28
BAR_SCALE_SECS = 60           # M:1522 initial scale; grows by this much
BAR_EXPAND_MARGIN = 5         # grows when elapsed >= scale - 5 (M:1521)
CLOCK_SECS = 1.0              # M:1572
INITIAL_TEXT = "Listening..."  # M:1073


class Pulse:
    """The dot's alpha, stepped as in M:1559-1569: 0.03 per tick (every 0.05 s) down to 0.2
    or lower, then up to 1.0 or higher."""

    STEP = 0.03
    LOW = 0.2
    HIGH = 1.0
    PERIOD_SECS = 0.05

    def __init__(self):
        self.alpha = 1.0
        self.fading = True

    def step(self) -> float:
        if self.fading:
            self.alpha -= self.STEP
            if self.alpha <= self.LOW:
                self.fading = False
        else:
            self.alpha += self.STEP
            if self.alpha >= self.HIGH:
                self.fading = True
        return self.alpha


def format_timer(elapsed_secs) -> str:
    """`%d:%02d` of the whole elapsed seconds (M:1573-1576)."""
    whole = int(math.floor(elapsed_secs))
    return f"{whole // 60}:{whole % 60:02d}"


class OverlayModel:
    """The state of the overlay strip. Every method is a `controller.Ui` event."""

    def __init__(self, *, emit: Optional[Callable[[dict], None]] = None, clock=time.monotonic,
                 clock_secs=CLOCK_SECS):
        self.emit = emit
        self.clock = clock
        self.clock_secs = clock_secs
        self.current_phase = "idle"
        self.visible = False
        self.text = INITIAL_TEXT
        self.timer_text = ""
        self.dot_visible = False
        self.locked = False
        self.pinned = False
        self.pin_visible = True
        self.bg = BG_COLOR
        self.bars_visible = False
        self.rec_frac = self.sub_frac = self.done_frac = 0.0
        # the recording indicator
        self.recording_start = None
        self.recorded_secs = None            # frozen elapsed time once recording stopped
        self.bar_max_secs = BAR_SCALE_SECS
        self.submitted_secs = 0
        self.transcribed_secs = 0
        self._read_counters = self._own_counters
        self._write_counters = self._set_own_counters
        self._clock_handle = None
        self._last = None

    # ------------------------------------------------------------ progress counters

    def _own_counters(self):
        return self.submitted_secs, self.transcribed_secs

    def _set_own_counters(self, submitted, transcribed):
        self.submitted_secs, self.transcribed_secs = submitted, transcribed

    def bind_counters(self, read, write):
        """`read() -> (submitted, transcribed)` and `write(submitted, transcribed)`."""
        self._read_counters, self._write_counters = read, write

    def attach(self, controller):
        """Read and write the progress counters of the controller's pipeline."""
        pipeline = controller.pipeline

        def write(submitted, transcribed):
            pipeline.submitted_secs, pipeline.transcribed_secs = submitted, transcribed
        self.bind_counters(lambda: (pipeline.submitted_secs, pipeline.transcribed_secs), write)

    # ------------------------------------------------------------ the view

    def widths(self, bar_max=BAR_MAX) -> dict:
        """Pixel widths of the three bars (M:1530-1532): the recording bar never narrower than 1."""
        return {"rec": max(1, math.floor(self.rec_frac * bar_max)),
                "sub": math.floor(self.sub_frac * bar_max),
                "done": math.floor(self.done_frac * bar_max)}

    def snapshot(self) -> dict:
        return {"t": "overlay", "visible": self.visible, "text": self.text, "timer": self.timer_text,
                "dot": self.dot_visible, "locked": self.locked, "pinned": self.pinned,
                "pin_visible": self.pin_visible,
                "bars": {"rec": self.rec_frac, "sub": self.sub_frac, "done": self.done_frac,
                         "visible": self.bars_visible, "scale_secs": self.bar_max_secs},
                "bg": list(self.bg)}

    def refresh(self):
        """Emit the current snapshot unconditionally (a client that just connected)."""
        self._last = self.snapshot()
        self._send(self._last)

    def _changed(self):
        snap = self.snapshot()
        if snap != self._last:
            self._last = snap
            self._send(snap)

    def _send(self, snap):
        if self.emit is None:
            return
        try:
            self.emit(snap)
        except Exception as exc:               # a broken client must not stop a dictation
            log(f"overlay: emit failed ({exc.__class__.__name__}: {exc})")

    # ------------------------------------------------------------ the clock

    def _elapsed(self) -> float:
        if self.recorded_secs is not None:
            return self.recorded_secs
        if self.recording_start is None:
            return 0.0
        return self.clock() - self.recording_start

    def update_progress_bar(self):
        """updateProgressBar (M:1513-1529). `elapsed` is frozen once recording stopped, so the
        scale stops growing then. The scale grows at most once per call."""
        if not self.visible:
            return
        submitted, transcribed = self._read_counters()
        self.submitted_secs, self.transcribed_secs = submitted, transcribed
        elapsed = self._elapsed()
        if elapsed >= self.bar_max_secs - BAR_EXPAND_MARGIN:
            self.bar_max_secs += BAR_SCALE_SECS
        scale = self.bar_max_secs
        self.rec_frac = min(elapsed / scale, 1.0)
        self.sub_frac = min(submitted / scale, 1.0)
        self.done_frac = min(transcribed / scale, 1.0)

    def tick(self):
        """The clock timer (M:1572-1579): timer text, then the bars."""
        if not self.visible or self.recording_start is None or self.recorded_secs is not None:
            return                             # no overlay, or the clock was stopped with the recording
        self.timer_text = format_timer(self.clock() - self.recording_start)
        self.update_progress_bar()
        self._changed()

    def _start_clock(self):
        self._stop_clock()
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:                   # no loop: tests call tick() themselves
            return
        self._clock_handle = loop.call_later(self.clock_secs, self._clock_fired)

    def _clock_fired(self):
        self._clock_handle = None
        self.tick()
        if self.recorded_secs is None and self.visible and self.recording_start is not None:
            self._start_clock()        # re-armed after each tick; stopped by recording_stopped or hide_overlay

    def _stop_clock(self):
        if self._clock_handle is not None:
            self._clock_handle.cancel()
            self._clock_handle = None

    def shutdown(self):
        self._stop_clock()

    # ------------------------------------------------------------ controller.Ui events

    def phase(self, name):
        """idle, warming, recording, finalizing or transcribing (the menu icon follows it)."""
        self.current_phase = name

    def show_overlay(self):
        """A fresh overlay (M:1193): text `Listening...`, bars and dot hidden, not pinned,
        not locked, the pin shown."""
        self._stop_clock()
        self.visible = True
        self.text = INITIAL_TEXT
        self.timer_text = ""
        self.dot_visible = False
        self.locked = False
        self.pinned = False
        self.pin_visible = True
        self.bg = BG_COLOR
        self.bars_visible = False
        self.rec_frac = self.sub_frac = self.done_frac = 0.0
        self._changed()

    def hide_overlay(self):
        self._stop_clock()
        self.visible = False
        self._changed()

    def set_text(self, text):
        """setOverlayText (M:1215): ignored while there is no overlay."""
        if not self.visible:
            return
        self.text = text
        self._changed()

    def recording_started(self):
        """startRecordingIndicator (M:1538-1580)."""
        if not self.visible:
            return
        self.recording_start = self.clock()
        self.recorded_secs = None
        self._write_counters(0, 0)
        self.bar_max_secs = BAR_SCALE_SECS
        self.dot_visible = True
        self.bars_visible = True
        self.update_progress_bar()
        self._start_clock()
        self._changed()

    def recording_stopped(self):
        """stopRecordingIndicator (M:1582-1597): freeze the elapsed time, stop the clock, hide
        the dot, the timer text and the pin."""
        if self.recording_start is not None:
            self.recorded_secs = self.clock() - self.recording_start
        self._stop_clock()
        if self.visible:
            self.dot_visible = False
            self.timer_text = ""
            self.pin_visible = False
        self._changed()

    def lock_changed(self, locked):
        """setLockLook (M:1034): the pin image on or off, fully opaque."""
        self.locked = bool(locked)
        self.pin_visible = True
        self._changed()

    def pinned_changed(self, pinned):
        self.pinned = bool(pinned)
        self.bg = BG_PINNED if self.pinned else BG_UNPINNED
        self._changed()

    def progress_changed(self):
        self.update_progress_bar()
        self._changed()

    def progress_full(self):
        """Both bars to the full scale (M:1927-1929): the completion flash."""
        self._write_counters(self.bar_max_secs, self.bar_max_secs)
        self.update_progress_bar()
        self._changed()

    def hide_progress_bar(self):
        """hideProgressBar (M:1531): the bars go to alpha 0, their colours stay."""
        if not self.visible:
            return
        self.bars_visible = False
        self._changed()
