"""Run by the Xvfb test inside the private desktop: builds the overlay window (no daemon, no
socket) and prints, as one JSON line, the window properties that keep it from taking the focus
and the facts about the display it opened."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from ui_gtk3 import model  # noqa: E402
from ui_gtk3.gtkenv import Gdk, Gtk  # noqa: E402
from ui_gtk3.overlay import OverlayWindow  # noqa: E402

window = OverlayWindow(lambda *args: None)
display = Gdk.Display.get_default()
print(json.dumps({
    "display_class": type(display).__name__,
    "display_name": display.get_name(),
    "accept_focus": window.get_accept_focus(),
    "focus_on_map": window.get_focus_on_map(),
    "decorated": window.get_decorated(),
    "resizable": window.get_resizable(),
    "skip_taskbar": window.get_skip_taskbar_hint(),
    "skip_pager": window.get_skip_pager_hint(),
    "type_hint": window.get_type_hint().value_nick,
    "area_size": list(window.area.get_size_request()),
    "composited": window.composited,
    "strip": [model.STRIP_W, model.STRIP_H],
    "is_toplevel": isinstance(window, Gtk.Window),
}))
