"""A stand-in for the daemon's UI socket, for the GTK3 fallback tests: the real `UiServer`
(localwhisper/uiserver.py) in a background thread, with the handlers the client calls and a list
of every call it made. The test code stays synchronous: `push` and `wait` are thread safe.

    daemon = FakeDaemon(path); daemon.start()
    daemon.overlay = {...}; daemon.menu = {...}     # what a client receives right after its hello
    daemon.push(daemon.overlay_event(visible=True, text="hi"))
    daemon.wait(lambda: daemon.calls_of("overlay.click"))
"""

import asyncio
import threading
import time

from localwhisper.uiserver import UiServer

BG = [0.93, 0.93, 0.95, 0.50]


def overlay_event(**fields):
    """A complete `overlay` event as `OverlayModel.snapshot()` builds it, with `fields` replaced."""
    event = {"t": "overlay", "visible": True, "text": "Listening...", "timer": "", "dot": False, "locked": False,
             "pinned": False, "pin_visible": True, "bg": list(BG),
             "bars": {"rec": 0.0, "sub": 0.0, "done": 0.0, "visible": False, "scale_secs": 60}}
    bars = fields.pop("bars", None)
    event.update(fields)
    if bars:
        event["bars"] = {**event["bars"], **bars}
    return event


class FakeDaemon:
    def __init__(self, path):
        self.path = path
        self.calls = []                                   # (method, params) of every request of a client
        self.overlay = overlay_event(visible=False)
        self.menu = None                                  # the `menu` event sent with the snapshot
        self.state = {"t": "state", "recording": False, "warming": False, "locked": False, "jobs": 0,
                      "phase": "idle", "trigger_label": "right Control"}
        self.hellos = []                                  # (kind, caps) of each client, in order
        self.loop = None
        self.server = None
        self._thread = None

    # ------------------------------------------------------------ the thread

    def start(self):
        ready = threading.Event()
        self._thread = threading.Thread(target=self._run, args=(ready,), daemon=True)
        self._thread.start()
        assert ready.wait(10), "the fake daemon did not start"
        return self

    def _run(self, ready):
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        self.loop.run_until_complete(self._open())
        ready.set()
        self.loop.run_forever()

    async def _open(self):
        self.server = UiServer(self.path, snapshot=self._snapshot, on_hello=lambda c: self.hellos.append((c.kind, sorted(c.caps))))
        for method in ("menu.open", "menu.click", "overlay.click", "emergency_stop", "ping"):
            self.server.register(method, self._handler(method))
        await self.server.start()

    def _snapshot(self):
        events = [self.overlay]
        if self.menu is not None:
            events.append(self.menu)
        return events + [self.state]

    def _handler(self, method):
        def handle(_client, params):
            self.calls.append((method, params))
            if method == "menu.open":
                return {k: v for k, v in (self.menu or {}).items() if k != "t"}
            return True
        return handle

    def _call(self, fn):
        done = threading.Event()

        def run():
            try:
                fn()
            finally:
                done.set()
        self.loop.call_soon_threadsafe(run)
        assert done.wait(10), "the fake daemon loop is stuck"

    def stop(self):
        if self.loop is None:
            return
        try:
            asyncio.run_coroutine_threadsafe(self.server.stop(), self.loop).result(10)
        finally:
            self.loop.call_soon_threadsafe(self.loop.stop)
            self._thread.join(10)
            self.loop = None

    def restart(self):
        """Close the socket and every connection, then listen again on the same path."""
        asyncio.run_coroutine_threadsafe(self.server.stop(), self.loop).result(10)
        asyncio.run_coroutine_threadsafe(self._open(), self.loop).result(10)

    # ------------------------------------------------------------ pushing and observing

    def push(self, event):
        """Broadcast an event to the clients; the overlay and menu events are also kept as the snapshot."""
        if event.get("t") == "overlay":
            self.overlay = event
        elif event.get("t") == "menu":
            self.menu = event
        self._call(lambda: self.server.broadcast(event))

    def clients(self):
        out = []
        self._call(lambda: out.extend((c.kind, sorted(c.caps)) for c in self.server.clients))
        return out

    def calls_of(self, method):
        return [p for m, p in self.calls if m == method]

    def wait(self, predicate, timeout=10.0, what="the condition"):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            value = predicate()
            if value:
                return value
            time.sleep(0.02)
        raise AssertionError(f"{what} was not reached in {timeout:g}s; calls so far: {self.calls}")
