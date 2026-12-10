"""The overlay strip as a GTK3 window (SPEC 10), on the X11 backend (XWayland on GNOME).

The window is a 420 x 28 strip that must never take the keyboard focus from the application being
dictated into: undecorated, type hint NOTIFICATION, kept above, on every workspace, out of the
taskbar and pager, `accept_focus` False (which sets the WM input hint to False) and
`focus_on_map` False. It is placed in the middle of the primary monitor's work area, 20 px below
its top, every time it is shown. Mutter keeps it below a full-screen window (ARCHITECTURE 3.4);
that is the documented limit of the fallback, the Shell extension does not have it.

`apply(snapshot)` takes an `overlay` event. The dot pulse is local (`model.Pulse` every 50 ms
while the dot is shown, M:1559-1569) and so is the clock between pushes (`extrapolate_timer`); the
daemon pushes at most once per second. A screen without a compositor shows no window alpha, so
there the strip is blended over `model.BACKDROP` before it is handed to the server.

Clicks: a press on the close, lock or background region is reported as `on_click(target, "down")`
and the release as `on_click(target, "up")` with the target of the press (the click handler of
SPEC 10.4 runs in the daemon). The window never takes the focus, so there is nothing to hand back.
"""

import time

from . import model
from .gtkenv import Gdk, GLib, Gtk
from .paint import paint

PULSE_MS = int(model.Pulse.PERIOD_SECS * 1000)
TITLE = "local-whisper overlay"


class OverlayWindow(Gtk.Window):
    def __init__(self, on_click, clock=time.monotonic):
        super().__init__(type=Gtk.WindowType.TOPLEVEL, title=TITLE)
        self.on_click = on_click
        self.clock = clock
        self.snap = None
        self.view = model.overlay_view({"text": "", "bg": (0.93, 0.93, 0.95, 0.50)})
        self.pulse = model.Pulse()
        self.composited = False
        self._pushed_at = 0.0
        self._pressed = None
        self._ticker = 0

        self.set_decorated(False)
        self.set_resizable(False)
        self.set_type_hint(Gdk.WindowTypeHint.NOTIFICATION)
        self.set_keep_above(True)
        self.stick()
        self.set_skip_taskbar_hint(True)
        self.set_skip_pager_hint(True)
        self.set_accept_focus(False)
        self.set_focus_on_map(False)
        self.set_role("overlay")
        self.set_app_paintable(True)
        self.connect("screen-changed", lambda *_: self._choose_visual())
        self.connect("composited-changed", lambda *_: self._choose_visual())
        self._choose_visual()

        self.area = Gtk.DrawingArea()
        self.area.set_size_request(model.STRIP_W, model.STRIP_H)
        self.area.add_events(Gdk.EventMask.BUTTON_PRESS_MASK | Gdk.EventMask.BUTTON_RELEASE_MASK)
        self.area.connect("draw", self._draw)
        self.area.connect("button-press-event", self._pressed_event)
        self.area.connect("button-release-event", self._released_event)
        self.add(self.area)
        self.set_default_size(model.STRIP_W, model.STRIP_H)

    # ------------------------------------------------------------ drawing

    def _choose_visual(self):
        screen = self.get_screen()
        live = screen is not None and screen.is_composited()
        rgba = screen.get_rgba_visual() if live else None
        if rgba is not None and not self.get_realized():
            self.set_visual(rgba)
        visual = self.get_visual()
        self.composited = bool(live and visual is not None and visual.get_depth() == 32)

    def _draw(self, _area, cr):
        paint(cr, self.view, None if self.composited else model.BACKDROP)
        return False

    def _render(self):
        if self.snap is None:
            return
        alpha = self.pulse.alpha if self.snap.get("dot") else 1.0
        timer = model.extrapolate_timer(self.snap.get("timer", ""), self.clock() - self._pushed_at) \
            if self.snap.get("dot") else None
        view = model.overlay_view(self.snap, alpha, timer)
        if view != self.view:
            self.view = view
            self.area.queue_draw()

    # ------------------------------------------------------------ events from the daemon

    def apply(self, snap):
        """An `overlay` event."""
        was_dot = bool(self.snap and self.snap.get("dot") and self.snap.get("visible"))
        self.snap, self._pushed_at = snap, self.clock()
        if not snap.get("visible"):
            self._stop_ticker()
            self.hide()
            return
        if snap.get("dot") and not was_dot:
            self.pulse = model.Pulse()                      # M:1545: a recording starts at full alpha, fading
        self._render()
        if not self.get_visible():
            self.place()
            self.show_all()
        if snap.get("dot"):
            self._start_ticker()
        else:
            self._stop_ticker()

    def place(self):
        display = Gdk.Display.get_default()
        monitor = display.get_primary_monitor() or display.get_monitor(0)
        area = monitor.get_workarea()
        self.move(*model.window_position((area.x, area.y, area.width, area.height)))

    def _start_ticker(self):
        if not self._ticker:
            self._ticker = GLib.timeout_add(PULSE_MS, self._tick)

    def _stop_ticker(self):
        if self._ticker:
            GLib.source_remove(self._ticker)
            self._ticker = 0

    def _tick(self):
        if not (self.snap and self.snap.get("visible") and self.snap.get("dot")):
            self._ticker = 0
            return False
        self.pulse.step()
        self._render()
        return True

    # ------------------------------------------------------------ the mouse

    def _pressed_event(self, _area, event):
        if event.button != 1:
            return False
        self._pressed = model.hit_test(event.x, event.y)
        if self._pressed is not None:
            self.on_click(self._pressed, "down")
        return True

    def _released_event(self, _area, event):
        target, self._pressed = self._pressed, None
        if event.button != 1 or target is None:
            return False
        self.on_click(target, "up")
        return True
