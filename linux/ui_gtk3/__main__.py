"""`python3 -m ui_gtk3 [--socket PATH]`: the GTK3 fallback UI (PLAN T17). It connects to the
daemon's UI socket as client `gtk` with the capabilities it can serve (`overlay` always, `menu`
with a tray icon when AyatanaAppIndicator3 is installed, `notify` when libnotify is), draws the
overlay strip and the tray menu from the daemon's events, and sends back clicks. It holds no
state of its own; it needs the X11 display (`GDK_BACKEND=x11`, so XWayland on GNOME) and, for the
tray, the session bus. One instance per user (a lock next to the socket).

The daemon starts it when no Shell extension has connected within 10 seconds of the daemon's
start (daemon.FallbackUi) and ends it when the extension connects or the daemon stops.
"""

import argparse
import fcntl
import os
import signal
import sys

from localwhisper import paths
from localwhisper.log import log

# A fresh menu model while recent dictations age (see tray.py); LW_GTK_MENU_REFRESH_SECS shortens it for tests.
REFRESH_SECS = float(os.environ.get("LW_GTK_MENU_REFRESH_SECS", "30"))
EX_TEMPFAIL = 75


def take_lock():
    """The single-instance lock; None when another client holds it."""
    paths.ensure_dir(paths.socket_dir())
    fd = os.open(paths.socket_dir() / "gtk.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    return fd


class App:
    def __init__(self, socket_path):
        from .client import Connection
        from .gtkenv import AppIndicator, GLib, Notify
        from .overlay import OverlayWindow
        from .tray import Tray

        self.GLib = GLib
        self.overlay = OverlayWindow(self._overlay_click)
        self.tray = Tray(self._menu_click) if AppIndicator is not None else None
        self.notify = Notify if Notify is not None and Notify.init("local-whisper") else None
        caps = ["overlay"] + (["menu"] if self.tray else []) + (["notify"] if self.notify else [])
        log(f"gtk: starting (display {os.environ.get('DISPLAY')}, caps {','.join(caps)}"
            f"{'' if self.tray else ', no tray: AyatanaAppIndicator3 is missing'})")
        self.connection = Connection(socket_path, caps, self._message, self._state)
        self._refresh = 0

    def run(self):
        from .gtkenv import GLib, Gtk, signal_add
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal_add(GLib.PRIORITY_DEFAULT, sig, self._quit)
        self.connection.start()
        Gtk.main()

    def _quit(self):
        from .gtkenv import Gtk
        log("gtk: stopping")
        self.connection.close()
        Gtk.main_quit()
        return False

    # ------------------------------------------------------------ the daemon

    def _message(self, message):
        kind = message.get("t")
        if kind == "overlay":
            self.overlay.apply(message)
        elif kind == "menu" and self.tray:
            self.tray.show_model({k: v for k, v in message.items() if k != "t"})
        elif kind == "state" and self.tray and message.get("trigger_label"):
            self.tray.set_title(f"local-whisper - hold {message['trigger_label']}")
        elif kind == "notify" and self.notify:
            self._notify(message)

    def _state(self, up):
        if up:
            self._refresh = self.GLib.timeout_add(int(REFRESH_SECS * 1000), self._refresh_menu)
            return
        if self._refresh:
            self.GLib.source_remove(self._refresh)
            self._refresh = 0
        self.overlay.apply({"visible": False})                  # a dead daemon must not leave a frozen strip
        if self.tray:
            self.tray.show_offline()

    def _refresh_menu(self):
        if self.tray and self.tray.model and any(n["id"].startswith("recent:") for n in self.tray.model["items"]):
            self._request_menu()
        return True

    def _notify(self, message):
        from .model import notify_text
        title, body = notify_text(message)
        try:
            self.notify.Notification.new(title, body, None).show()
        except self.GLib.Error as exc:
            log(f"gtk: notification not shown ({exc.message})")

    # ------------------------------------------------------------ the user

    def _overlay_click(self, target, phase):
        self.connection.request("overlay.click", {"target": target, "phase": phase})

    def _menu_click(self, item_id):
        def answered(ok, detail):
            if not ok:
                log(f"gtk: menu click {item_id} failed ({detail})")
        self.connection.request("menu.click", {"id": item_id}, answered)

    def _request_menu(self):
        def answered(ok, result):
            if ok and isinstance(result, dict):
                self.tray.show_model(result)
        self.connection.request("menu.open", {}, answered)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python3 -m ui_gtk3", description="local-whisper GTK3 fallback UI")
    parser.add_argument("--socket", default=None, help="the daemon's UI socket (default: the runtime directory's)")
    args = parser.parse_args(argv)

    from .gtkenv import Gdk, GLib                                # sets GDK_BACKEND=x11 before Gtk starts
    if Gdk.Display.get_default() is None:
        print("local-whisper gtk: cannot open the X display (DISPLAY is not set or not reachable)", file=sys.stderr)
        log("gtk: no X display - not starting")
        return 1
    lock = take_lock()
    if lock is None:
        print("local-whisper gtk: already running", file=sys.stderr)
        return EX_TEMPFAIL
    GLib.set_prgname("local-whisper-gtk")
    Gdk.set_program_class("local-whisper")
    GLib.set_application_name("local-whisper")
    App(args.socket or paths.socket_path()).run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
