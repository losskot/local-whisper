"""Test-side handle on the local-whisper extension running in a nested shell (tests/nested only).

The extension exports `org.localwhisper.Test` on the shell's private bus when the shell was started
with `LW_TEST=1` (extension/local-whisper@local/testhook.js): `State()` returns what the extension
shows as JSON (overlay, panel button and menu, in stage pixels) and `Click(x, y)` clicks there with
the extension's own virtual pointer. Every call goes through `NestedShell.gdbus`, which refuses any
bus that is not a throwaway `unix:path=/tmp/dbus-*` one.
"""

import ast
import json
import time

from tests.nested.shellharness import NestedError

EXTENSION = "local-whisper@local"
DEST = "org.gnome.Shell"
OBJECT = "/org/localwhisper/Test"
IFACE = "org.localwhisper.Test"


def centre(rect):
    x, y, w, h = rect
    return x + w // 2, y + h // 2


class ExtensionProbe:
    def __init__(self, shell):
        self.shell = shell

    def state(self):
        out = self.shell.gdbus(DEST, OBJECT, f"{IFACE}.State")
        return json.loads(ast.literal_eval(out.strip())[0])

    def click(self, x, y):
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
