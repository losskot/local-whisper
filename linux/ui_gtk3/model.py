"""What the GTK3 fallback draws, as data: the mapping from the protocol (ARCHITECTURE 5) to widgets.
No `gi` import and no display, so every rule here is unit-tested without Gtk.

Overlay (SPEC 10.2). `overlay_view(snapshot, pulse_alpha)` turns an `overlay` event into an
`OverlayView` with one entry per row of the SPEC table, in the table's draw order: bg, bar_rec,
bar_txn, bar_done, text, dot, timer, close, lock. A hidden element is kept with alpha 0, as on the
Mac, so the mapping stays row for row. `hit_test` finds the element under the pointer; the close
and lock regions answer even while the pin is hidden (the Mac's invisible elements still catch
clicks, and the daemon ignores a pin click when nothing is recording). Colours, sizes, the pulse
and the `m:ss` format are the constants of `localwhisper.overlay_model`, not copies of them.

Tray menu (SPEC 11.2). `menu_entries(model)` flattens the `menu` model of `localwhisper.menu`
into `Entry` objects with the widget kind to build: `label` (a header, never clickable), `item`,
`check` (a toggle: the item is `checked`, or its id ends in `:toggle`), `radio` (a child of a
submenu: the checked one is the current value), `submenu`, `separator`.

Notifications (`notify` event): `notify_text` escapes the body, because the notification server
renders markup, as `notify.notify_command` does for `notify-send`.

Clock. The daemon pushes the `m:ss` text once per second while recording. `extrapolate_timer`
keeps it ticking when a push is late (the daemon's loop was busy), so the timer never freezes
while the pulse still runs.

Window. `window_position` puts the strip in the middle of the work area, 20 px under its top.
"""

import html
import math
from dataclasses import dataclass
from typing import Optional

from localwhisper.overlay_model import (BAR_DONE_COLOR, BAR_HEIGHT, BAR_MAX, BAR_REC_COLOR, BAR_TXN_COLOR, DOT_COLOR,
                                        TEXT_COLOR, TIMER_COLOR, Pulse, format_timer)

__all__ = ["Backoff", "Entry", "Fill", "OverlayView", "Pulse", "Text", "extrapolate_timer", "format_timer", "hit_test",
           "icon_name", "icon_svg", "menu_entries", "notify_text", "overlay_view", "window_position"]

STRIP_W, STRIP_H = BAR_MAX, BAR_HEIGHT       # 420 x 28
TOP_MARGIN = 20                              # px between the top of the work area and the strip
RADIUS = 8
CLOSE_COLOR = (0.75, 0.15, 0.15, 0.85)
TIMER_LATE_SECS = 1.5                        # a push older than this is considered late
BACKDROP = (1.0, 1.0, 1.0)                   # what a screen without a compositor shows behind the strip

ICON_IDLE = "local-whisper-idle-symbolic"
ICON_RECORDING = "local-whisper-recording"
ICON_SIZE = 18
ICON_BARS = (0.3, 0.55, 1.0, 0.55, 0.3)      # M:1286: the five bar heights
ICON_RED = "#ff2626"                         # (1.0, 0.15, 0.15)


# ================================================================ overlay

@dataclass(frozen=True)
class Fill:
    """A rounded rectangle (the dot is one with radius 4)."""
    x: float
    y: float
    w: float
    h: float
    radius: float
    rgba: tuple


@dataclass(frozen=True)
class Text:
    text: str
    x: float
    y: float
    w: float
    h: float
    size: float
    rgba: tuple
    align: str                               # left, right or center


@dataclass(frozen=True)
class Pin:
    x: float
    y: float
    w: float
    h: float
    image: str                               # "on" or "off"
    alpha: float


@dataclass(frozen=True)
class OverlayView:
    bg: Fill
    bar_rec: Fill
    bar_txn: Fill
    bar_done: Fill
    text: Text
    dot: Fill
    timer: Text
    close: Text
    lock: Pin

    def layers(self):
        """Everything in SPEC draw order."""
        return (self.bg, self.bar_rec, self.bar_txn, self.bar_done, self.text, self.dot, self.timer, self.close,
                self.lock)


def _alpha(rgba, alpha):
    return (rgba[0], rgba[1], rgba[2], alpha)


def _bar(width, rgba, visible):
    return Fill(0, 0, width, STRIP_H, RADIUS, rgba if visible else _alpha(rgba, 0.0))


def overlay_view(snap, pulse_alpha=1.0, timer=None) -> OverlayView:
    """The view of an `overlay` event. `pulse_alpha` is the dot's current alpha (the client steps
    a `Pulse`); `timer` replaces the pushed timer text (`extrapolate_timer`)."""
    bars = snap.get("bars") or {}
    shown = bool(bars.get("visible"))
    # M:1530-1532: the recording bar is never narrower than one pixel
    rec = max(1, math.floor(bars.get("rec", 0.0) * STRIP_W))
    sub = math.floor(bars.get("sub", 0.0) * STRIP_W)
    done = math.floor(bars.get("done", 0.0) * STRIP_W)
    clock = snap.get("timer", "") if timer is None else timer
    dot_alpha = pulse_alpha if snap.get("dot") else 0.0
    pin_alpha = 1.0 if snap.get("pin_visible", True) else 0.0
    return OverlayView(
        bg=Fill(0, 0, STRIP_W, STRIP_H, RADIUS, tuple(snap.get("bg") or (0.93, 0.93, 0.95, 0.50))),
        bar_rec=_bar(rec, BAR_REC_COLOR, shown),
        bar_txn=_bar(sub, BAR_TXN_COLOR, shown),
        bar_done=_bar(done, BAR_DONE_COLOR, shown),
        text=Text(str(snap.get("text", "")), 36, STRIP_H * 0.14, 224, STRIP_H * 0.72, 13, TEXT_COLOR, "left"),
        dot=Fill(341, 10, 8, 8, 4, _alpha(DOT_COLOR, dot_alpha)),
        timer=Text(clock, STRIP_W * 0.63, STRIP_H * 0.04, STRIP_W * 0.16, STRIP_H * 0.92, 20,
                   TIMER_COLOR if clock else _alpha(TIMER_COLOR, 0.0), "right"),
        close=Text("✕", STRIP_W * 0.87, STRIP_H * 0.08, STRIP_W * 0.10, STRIP_H * 0.84, 15, CLOSE_COLOR, "center"),
        lock=Pin(7, 5, 18, 18, "on" if snap.get("locked") else "off", pin_alpha))


def hit_test(x, y) -> Optional[str]:
    """`close`, `lock` or `bg` for a point of the strip, None outside it. The topmost element
    wins, as in the SPEC table."""
    if not (0 <= x < STRIP_W and 0 <= y < STRIP_H):
        return None
    for name, rect in (("lock", (7, 5, 18, 18)),
                       ("close", (STRIP_W * 0.87, STRIP_H * 0.08, STRIP_W * 0.10, STRIP_H * 0.84))):
        if rect[0] <= x < rect[0] + rect[2] and rect[1] <= y < rect[1] + rect[3]:
            return name
    return "bg"


def extrapolate_timer(pushed, age_secs) -> str:
    """The timer text to show `age_secs` after `pushed` arrived: the pushed text while the push is
    recent, else the pushed time advanced by the whole seconds that passed. An empty or
    unreadable text stays as it is."""
    if not pushed or age_secs < TIMER_LATE_SECS:
        return pushed
    try:
        minutes, seconds = pushed.split(":")
        return format_timer(int(minutes) * 60 + int(seconds) + int(age_secs))
    except ValueError:
        return pushed


def window_position(workarea, width=STRIP_W, top=TOP_MARGIN):
    """(x, y) of the strip for the work area `(x, y, w, h)` of the primary monitor."""
    return workarea[0] + (workarea[2] - width) // 2, workarea[1] + top


# ================================================================ tray menu

@dataclass(frozen=True)
class Entry:
    kind: str                                # label, item, check, radio, submenu, separator
    id: str
    label: str = ""
    active: bool = False
    sensitive: bool = True
    children: tuple = ()


def _entry(node, parent_disabled=False, in_submenu=False) -> Entry:
    kind, node_id = node["type"], node["id"]
    if kind == "separator":
        return Entry("separator", node_id)
    disabled = bool(node["disabled"]) or parent_disabled
    if kind == "header":
        return Entry("label", node_id, node["title"], sensitive=False)
    if kind == "submenu":
        return Entry("submenu", node_id, node["title"], sensitive=not disabled,
                     children=tuple(_entry(c, disabled, True) for c in node["children"]))
    if in_submenu:
        widget = "radio"
    else:
        widget = "check" if node["checked"] or node_id.endswith(":toggle") else "item"
    return Entry(widget, node_id, node["title"], active=bool(node["checked"]), sensitive=not disabled)


def menu_entries(model) -> tuple:
    return tuple(_entry(node) for node in model["items"])


def icon_name(model_icon) -> str:
    """The theme icon for the `icon` of a menu model."""
    return ICON_RECORDING if model_icon == "recording" else ICON_IDLE


def icon_svg(recording) -> str:
    """The 18 x 18 waveform of SPEC 11.1 (M:1286-1313): five bars 2 wide with 1.5 gaps, heights
    `floor(18 * 0.75 * k)`, vertically centred, corner radius 1. The idle icon is a symbolic icon
    (the shell recolours it for the panel); the recording one is red."""
    total = len(ICON_BARS) * 2 + (len(ICON_BARS) - 1) * 1.5
    start = (ICON_SIZE - total) / 2
    rects = []
    for i, k in enumerate(ICON_BARS):
        height = math.floor(ICON_SIZE * 0.75 * k)
        x, y = start + i * 3.5, (ICON_SIZE - height) / 2
        rects.append(f'<rect x="{x:g}" y="{y:g}" width="2" height="{height}" rx="1" ry="1"/>')
    fill = ICON_RED if recording else "#bebebe"
    return ('<?xml version="1.0" encoding="UTF-8"?>\n'
            f'<svg xmlns="http://www.w3.org/2000/svg" width="{ICON_SIZE}" height="{ICON_SIZE}" '
            f'viewBox="0 0 {ICON_SIZE} {ICON_SIZE}" fill="{fill}">\n  ' + "\n  ".join(rects) + "\n</svg>\n")


# ================================================================ connection

RETRY_FIRST, RETRY_CAP = 0.5, 10.0


class Backoff:
    """0.5, 1, 2, 4, 8, 10, 10, ... seconds; `reset()` after a connection that worked."""

    def __init__(self, first=RETRY_FIRST, cap=RETRY_CAP):
        self.first, self.cap, self.delay = first, cap, first

    def next(self):
        current = self.delay
        self.delay = min(self.delay * 2, self.cap)
        return current

    def reset(self):
        self.delay = self.first


# ================================================================ notifications

def notify_text(event):
    """(title, body) for a `notify` event, the body escaped for a markup-rendering server."""
    title = str(event.get("title") or "local-whisper")
    return title, html.escape(str(event.get("body", "")), quote=False)
