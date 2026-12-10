"""A scriptable UI client for the tests of the daemon's socket (ARCHITECTURE 5): `Wire` is a raw
line client, `FakeShell` plays the Shell extension (it answers `focus.get`, `clipboard.set`,
`keys.send` and `text.type` and keeps every event it was sent)."""

import asyncio
import contextlib
import json

from localwhisper import paths
from localwhisper.uiserver import MAX_LINE, PROTO, encode


def log_text():
    try:
        return paths.log_file().read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""


async def until(predicate, timeout=3.0):
    end = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() > end:
            raise AssertionError("condition not reached in time; log:\n" + log_text())
        await asyncio.sleep(0.005)


class Wire:
    """A raw client of the socket: lines in, lines out."""

    def __init__(self, reader, writer):
        self.reader, self.writer = reader, writer
        self.inbox = []

    @classmethod
    async def connect(cls, path=None):
        reader, writer = await asyncio.open_unix_connection(str(path or paths.socket_path()), limit=MAX_LINE * 2)
        return cls(reader, writer)

    def send(self, **message):
        self.writer.write(encode(message))

    def send_raw(self, data: bytes):
        self.writer.write(data)

    async def recv(self, timeout=2.0):
        line = await asyncio.wait_for(self.reader.readline(), timeout)
        assert line, "the server closed the connection"
        message = json.loads(line)
        self.inbox.append(message)
        return message

    async def recv_until(self, t, timeout=2.0):
        while True:
            message = await self.recv(timeout)
            if message.get("t") == t:
                return message

    async def hello(self, kind="test", caps=(), proto=PROTO):
        self.send(t="hello", client=kind, proto=proto, caps=list(caps))
        return await self.recv_until("hello")

    async def ask(self, rid, method, **params):
        self.send(t="req", id=rid, method=method, params=params)
        while True:
            message = await self.recv()
            if message.get("t") == "res" and message.get("id") == rid:
                return message

    async def eof(self, timeout=2.0):
        """True when the server closes the connection (after discarding what is still queued)."""
        end = asyncio.get_running_loop().time() + timeout
        while asyncio.get_running_loop().time() < end:
            line = await asyncio.wait_for(self.reader.readline(), timeout)
            if not line:
                return True
        return False

    async def close(self):
        self.writer.close()
        with contextlib.suppress(OSError, RuntimeError):
            await self.writer.wait_closed()


def answer(wire, handler):
    """Serve the daemon's requests on `wire`: `handler(method, params)` returns the result
    (or raises to answer with an error). Returns the serving task."""
    async def loop():
        while True:
            try:
                message = await wire.recv(timeout=30)
            except (asyncio.CancelledError, AssertionError):
                return
            if message.get("t") != "req":
                continue
            try:
                result = handler(message["method"], message["params"])
                if asyncio.iscoroutine(result):
                    result = await result
                wire.send(t="res", id=message["id"], ok=True, result=result)
            except Exception as exc:
                wire.send(t="res", id=message["id"], ok=False, error=str(exc))
    return asyncio.ensure_future(loop())


class FakeShell:
    """The extension as the daemon sees it: connect, say hello, answer requests in the background.
    `focus` is what `focus.get` returns (a dict, or None for "no window"); `requests` is every
    request the daemon made, as (method, params); `events` every event."""

    def __init__(self, wire, focus=None):
        self.wire = wire
        self.focus = focus
        self.requests = []
        self.events = []
        self.hang = set()                  # methods that are never answered
        self.typed_limit = None
        self._task = None

    @classmethod
    async def connect(cls, caps=("overlay", "menu", "notify", "focus", "clipboard", "keys", "type"), kind="shell",
                      focus=None):
        wire = await Wire.connect()
        self = cls(wire, focus)
        wire.send(t="hello", client=kind, proto=PROTO, caps=list(caps))
        self._task = asyncio.ensure_future(self._serve())
        await until(lambda: any(e["t"] == "hello" for e in self.events))
        return self

    async def _serve(self):
        while True:
            line = await self.wire.reader.readline()
            if not line:
                return
            message = json.loads(line)
            if message.get("t") != "req":
                self.events.append(message)
                continue
            method, params = message["method"], message["params"]
            self.requests.append((method, params))
            if method in self.hang:
                continue
            if method == "focus.get":
                result = self.focus
            elif method == "text.type":
                result = {"typed": len(params["text"]) if self.typed_limit is None else self.typed_limit}
            else:
                result = True
            self.wire.send(t="res", id=message["id"], ok=True, result=result)

    def of(self, kind):
        return [e for e in self.events if e["t"] == kind]

    def texts(self):
        """The overlay texts shown so far, consecutive duplicates removed."""
        out = []
        for event in self.of("overlay"):
            if event["visible"] and (not out or out[-1] != event["text"]):
                out.append(event["text"])
        return out

    def calls(self, method):
        return [p for m, p in self.requests if m == method]

    async def ask(self, rid, method, _wait=5.0, **params):
        """A request of the client to the daemon; the answer is picked out of the event stream
        (`_wait` seconds at most)."""
        self.wire.send(t="req", id=rid, method=method, params=params)
        await until(lambda: any(e["t"] == "res" and e["id"] == rid for e in self.events), _wait)
        return next(e for e in self.events if e["t"] == "res" and e["id"] == rid)

    async def close(self):
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        await self.wire.close()
