"""The one place where Gtk is imported. `GDK_BACKEND` is set to `x11` first, so on a Wayland
desktop the windows go through XWayland, where position and stacking can be chosen (ARCHITECTURE
3.4), and a process with no `DISPLAY` fails instead of reaching a Wayland compositor. The
AyatanaAppIndicator3 and Notify typelibs are optional: `AppIndicator` and `Notify` are None when
a typelib is missing, and the client then runs without a tray icon or without notifications
(and does not announce the capability)."""

import importlib
import os

os.environ["GDK_BACKEND"] = "x11"

import gi  # noqa: E402

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, GLib, Gtk  # noqa: E402,F401


def _optional(namespace, version):
    try:
        gi.require_version(namespace, version)
        return importlib.import_module(f"gi.repository.{namespace}")
    except (ValueError, ImportError):
        return None


AppIndicator = _optional("AyatanaAppIndicator3", "0.1")
Notify = _optional("Notify", "0.7")


try:                                    # GLib.unix_signal_add is deprecated in new PyGObject
    gi.require_version("GLibUnix", "2.0")
    from gi.repository.GLibUnix import signal_add  # noqa: E402
except (ValueError, ImportError):
    signal_add = GLib.unix_signal_add
