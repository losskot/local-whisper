"""A throwaway desktop for the GTK3 fallback tests: a private Xvfb display and a private D-Bus
session bus with the mock StatusNotifierWatcher and notification server (gtk3_dbus_mock.py).

Nothing here touches the live session. The display is the one Xvfb reports on `-displayfd`, the
bus is a `dbus-daemon` on a socket under the test's temporary directory, the child processes get
an explicit environment without `WAYLAND_DISPLAY`, with `GSETTINGS_BACKEND=memory` (no dconf),
`GIO_USE_VFS=local` (no gvfs) and `NO_AT_BRIDGE=1` (no accessibility bus), and the pointer is
driven through XTEST on that display only (`click`).
"""

import ctypes
import json
import os
import re
import select
import shutil
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path

from PIL import Image

LINUX = Path(__file__).resolve().parents[2]
SCREEN = (1024, 768)
LIVE_DISPLAY = os.environ.get("DISPLAY")           # read before any test changes it: never to be used here


def missing_tools():
    """Names of the programs the desktop needs that are not installed (empty when all are)."""
    return [t for t in ("Xvfb", "xwd", "xwininfo", "xprop", "dbus-daemon") if shutil.which(t) is None]


class Desktop:
    def __init__(self, root):
        self.root = Path(root)
        self.display = None
        self.bus = None
        self.xvfb = self.dbus = self.mock = None
        self.events = []                              # everything the mock printed, in order
        self._lock = threading.Lock()
        self._answers = []

    # ------------------------------------------------------------ start and stop

    def start(self):
        self._start_xvfb()
        self._start_bus()
        self._start_mock()
        return self

    def _start_xvfb(self):
        read, write = os.pipe()
        self.xvfb = subprocess.Popen(
            ["Xvfb", "-displayfd", str(write), "-screen", "0", f"{SCREEN[0]}x{SCREEN[1]}x24", "-nolisten", "tcp"],
            pass_fds=(write,), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env={"PATH": os.environ["PATH"]})
        os.close(write)
        ready, _, _ = select.select([read], [], [], 15)
        number = os.read(read, 16).decode().strip() if ready else ""
        os.close(read)
        assert number.isdigit(), "Xvfb did not report a display"
        self.display = f":{number}"
        assert self.display != LIVE_DISPLAY, "the private display is the live one"

    def _start_bus(self):
        sock = self.root / "bus"
        self.bus = f"unix:path={sock}"
        self.dbus = subprocess.Popen(["dbus-daemon", "--session", "--nofork", f"--address={self.bus}"],
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env={"PATH": os.environ["PATH"]})
        for _ in range(100):
            if sock.exists():
                return
            time.sleep(0.05)
        raise AssertionError("the private bus did not come up")

    def _start_mock(self):
        self.mock = subprocess.Popen([sys.executable, str(Path(__file__).with_name("gtk3_dbus_mock.py"))],
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                     env=self.env(), text=True, bufsize=1)
        threading.Thread(target=self._read_mock, daemon=True).start()
        self.wait_event(lambda e: e.get("ev") == "ready", 10)

    def stop(self):
        for proc in (self.mock, self.dbus, self.xvfb):
            if proc is not None and proc.poll() is None:
                proc.terminate()
        for proc in (self.mock, self.dbus, self.xvfb):
            if proc is not None:
                try:
                    proc.wait(5)
                except subprocess.TimeoutExpired:
                    proc.kill()

    def env(self, **extra):
        """The environment of a client of this desktop."""
        home = self.root / "home"
        home.mkdir(exist_ok=True)
        env = {"PATH": os.environ["PATH"], "HOME": str(home), "DISPLAY": self.display,
               "DBUS_SESSION_BUS_ADDRESS": self.bus, "GDK_BACKEND": "x11", "GSETTINGS_BACKEND": "memory",
               "GIO_USE_VFS": "local", "GVFS_DISABLE_FUSE": "1", "NO_AT_BRIDGE": "1", "LANG": "C.UTF-8",
               "XDG_CONFIG_HOME": str(home / "config"), "XDG_CACHE_HOME": str(home / "cache"),
               "XDG_DATA_HOME": str(home / "data"), "PYTHONPATH": str(LINUX)}
        for name in ("LW_HOME", "LW_STATE_DIR", "LW_RUNTIME_DIR"):
            if name in os.environ:
                env[name] = os.environ[name]
        env.update(extra)
        assert "WAYLAND_DISPLAY" not in env and env["DISPLAY"] != LIVE_DISPLAY
        return env

    # ------------------------------------------------------------ the mock services

    def _read_mock(self):
        for line in self.mock.stdout:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            with self._lock:
                self.events.append(event)

    def wait_event(self, predicate, timeout=10.0):
        """The first event of the mock services that satisfies `predicate` (it may already have happened)."""
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            with self._lock:
                hit = next((e for e in self.events if predicate(e)), None)
            if hit is not None:
                return hit
            time.sleep(0.02)
        raise AssertionError(f"no matching event from the mock services; saw {self.events}")

    def ask(self, command, **fields):
        """Send a probe command to the mock panel and return its answer."""
        before = len(self.events)
        self.mock.stdin.write(json.dumps({"cmd": command, **fields}) + "\n")
        self.mock.stdin.flush()
        end = time.monotonic() + 10
        while time.monotonic() < end:
            with self._lock:
                for event in self.events[before:]:
                    if event.get("re") in (command, "error"):
                        return event
            time.sleep(0.02)
        raise AssertionError(f"the mock panel did not answer {command}")

    # ------------------------------------------------------------ the X display

    def screenshot(self):
        """The root window as an RGB image (xwd output parsed here: PIL has no xwd reader)."""
        data = subprocess.run(["xwd", "-root", "-silent", "-display", self.display], capture_output=True,
                              check=True, env={"PATH": os.environ["PATH"]}).stdout
        fields = struct.unpack(">25I", data[:100])
        header, width, height, bpp, per_line, ncolors = fields[0], fields[4], fields[5], fields[11], fields[12], fields[19]
        assert fields[7] == 0 and bpp in (24, 32), f"unexpected xwd layout: {fields}"   # little-endian pixels
        # With a window on another visual than the root's, xwd reports 24 bits per pixel: packed B, G, R
        pixels = data[header + ncolors * 12:header + ncolors * 12 + per_line * height]
        return Image.frombuffer("RGB", (width, height), pixels, "raw", "BGRX" if bpp == 32 else "BGR", per_line, 1)

    def tool(self, *argv):
        return subprocess.run([*argv], capture_output=True, text=True, env={"PATH": os.environ["PATH"]}).stdout

    def find_window(self, title="local-whisper overlay", at=None, timeout=10.0):
        """(id, width, height, x, y) of the first window with this title; with `at=(x, y)` only once it
        stands there (a window is created at 0,0 and moved a moment later when no window manager
        places it). None after the timeout."""
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            tree = self.tool("xwininfo", "-root", "-tree", "-display", self.display)
            match = re.search(rf'(0x[0-9a-f]+) "{re.escape(title)}".*?\s(\d+)x(\d+)\+(-?\d+)\+(-?\d+)', tree)
            if match:
                found = (match.group(1), *(int(g) for g in match.groups()[1:]))
                if at is None or found[3:] == tuple(at):
                    return found
            time.sleep(0.05)
        return None

    def mapped(self, window_id):
        return "IsViewable" in self.tool("xwininfo", "-display", self.display, "-id", window_id)

    def xprop(self, window_id, *names):
        return self.tool("xprop", "-display", self.display, "-id", window_id, *names)

    def _x11(self):
        x11 = ctypes.CDLL("libX11.so.6")
        x11.XOpenDisplay.restype = ctypes.c_void_p
        x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
        x11.XFlush.argtypes = [ctypes.c_void_p]
        x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
        x11.XGetInputFocus.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.c_int)]
        assert self.display != LIVE_DISPLAY
        display = x11.XOpenDisplay(self.display.encode())
        assert display, "cannot open the private display"
        return x11, display

    def input_focus(self):
        """The window that holds the X input focus (1 is PointerRoot, 0 None)."""
        x11, display = self._x11()
        try:
            window, revert = ctypes.c_ulong(), ctypes.c_int()
            x11.XGetInputFocus(display, ctypes.byref(window), ctypes.byref(revert))
            return window.value
        finally:
            x11.XCloseDisplay(display)

    def click(self, x, y, hold=0.08):
        """Press and release button 1 at screen position (x, y) through XTEST on the private display."""
        xtest = ctypes.CDLL("libXtst.so.6")
        xtest.XTestFakeMotionEvent.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_ulong]
        xtest.XTestFakeButtonEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_int, ctypes.c_ulong]
        x11, display = self._x11()
        try:
            xtest.XTestFakeMotionEvent(display, -1, x, y, 0)
            x11.XFlush(display)
            time.sleep(0.05)
            xtest.XTestFakeButtonEvent(display, 1, 1, 0)
            x11.XFlush(display)
            time.sleep(hold)
            xtest.XTestFakeButtonEvent(display, 1, 0, 0)
            x11.XFlush(display)
            time.sleep(0.05)
        finally:
            x11.XCloseDisplay(display)
