"""Test-side handle on the local-whisper extension running in a nested shell (tests/nested only).

The extension exports `org.localwhisper.Test` on the shell's private bus when the shell was started
with `LW_TEST=1` (extension/local-whisper@local/testhook.js): `State()` returns what the extension
shows as JSON (overlay, panel button and menu, in stage pixels), `Move(x, y)` and `Click(x, y)` move
and click there with the extension's own virtual pointer, and answer when the shell has seen the
pointer arrive or the press and the release (so two calls never overlap). Every call goes through
`NestedShell.gdbus`, which refuses any bus that is not a throwaway `unix:path=/tmp/dbus-*` one.
"""

import ast
import json
import re
import time

from tests.nested.shellharness import NestedError

EXTENSION = "local-whisper@local"
DEST = "org.gnome.Shell"
OBJECT = "/org/localwhisper/Test"
IFACE = "org.localwhisper.Test"


PRIME_AT = (1000, 600)          # a neutral spot: not the panel, the strip, the menu or a corner


_STAMP = re.compile(r"Gjs-CRITICAL \*\*: (\d\d:\d\d:\d\d\.\d+): ")


def without_shell_shutdown_noise(lines):
    """`lines` minus the criticals that GNOME Shell's own quick-settings toggle for background apps causes while
    the shell shuts down. Now and then (about once in fifty shutdowns here) its update runs after the shell
    destroyed the menu, and gjs reports the disposed toggle and the St and popup-menu items it touches, all in
    the same millisecond. The tests that read the shell's stderr after a shutdown look for problems of this
    extension, which these are not. A critical at any other instant is kept."""
    noisy = {m.group(1) for line in lines if "Gjs_status_backgroundApps_BackgroundAppsToggle" in line
             for m in [_STAMP.search(line)] if m}
    return [line for line in lines if not ((m := _STAMP.search(line)) and m.group(1) in noisy)]


def centre(rect):
    x, y, w, h = rect
    return x + w // 2, y + h // 2


class ExtensionProbe:
    def __init__(self, shell):
        self.shell = shell
        self._primed = False

    def state(self):
        out = self.shell.gdbus(DEST, OBJECT, f"{IFACE}.State")
        return json.loads(ast.literal_eval(out.strip())[0])

    def pointer(self):
        """Where the shell says the pointer is, [x, y]."""
        ok, value = self.shell.eval_js("global.get_pointer().slice(0, 2)")
        if not ok:
            raise NestedError(f"pointer query failed: {value}")
        return value

    def move(self, x, y):
        out = self.shell.gdbus(DEST, OBJECT, f"{IFACE}.Move", int(x), int(y))
        if out.strip() != "(true,)":
            raise NestedError(f"move refused: {out!r}")

    def prime(self, at=PRIME_AT):
        """Create the virtual pointer and put it on a neutral spot, and return when the shell reports
        it there. A fresh virtual pointer starts in the corner and a first click made from there
        was the one that got lost under load."""
        self.move(*at)
        end = time.monotonic() + 5.0
        while self.pointer() != list(at):
            if time.monotonic() > end:
                raise NestedError(f"the pointer never reached {at}: {self.pointer()}")
            time.sleep(0.02)
        self._primed = True

    def click(self, x, y):
        """Click at (x, y) and return when the stage has seen the press and the release. The pointer is
        primed first, once."""
        if not self._primed:
            self.prime()
        out = self.shell.gdbus(DEST, OBJECT, f"{IFACE}.Click", int(x), int(y))
        if out.strip() != "(true,)":
            raise NestedError(f"click refused: {out!r}")

    def click_rect(self, rect):
        self.click(*centre(rect))

    def wait_state(self, predicate, timeout=10.0, what="the awaited state"):
        """Poll `State()` until `predicate(state)` is truthy; returns that state."""
        end = time.monotonic() + timeout
        state = None
        while time.monotonic() < end:
            try:
                state = self.state()
            except NestedError:
                state = None
            if state is not None and predicate(state):
                return state
            time.sleep(0.05)
        raise NestedError(f"timed out waiting for {what}; last state: {json.dumps(state)[:1500]}")

    def settled_rect(self, find, timeout=10.0, still_for=0.25, what="the element"):
        """The rect that `find(state)` returns once it has not changed for `still_for` seconds (a menu
        slides open and an overlay moves while it animates, and a click at an early rect misses)."""
        end = time.monotonic() + timeout
        rect, since = None, 0.0
        while time.monotonic() < end:
            try:
                found = find(self.state())
            except NestedError:
                found = None
            if found and None not in found:
                if found == rect:
                    if time.monotonic() - since >= still_for:
                        return found
                else:
                    rect, since = found, time.monotonic()
            else:
                rect = None
            time.sleep(0.05)
        raise NestedError(f"{what} never settled; last rect {rect}")

    def focused_title(self):
        """Title of the focused window of the nested session (None when nothing is focused)."""
        ok, value = self.shell.eval_js("global.display.focus_window ? global.display.focus_window.get_title() : null")
        if not ok:
            raise NestedError(f"focus query failed: {value}")
        return value

    @staticmethod
    def items(state):
        """The menu items of a state by id."""
        return {item["id"]: item for item in state["button"]["items"]}
