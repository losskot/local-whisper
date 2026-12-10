"""UI socket server (ARCHITECTURE 5, protocol version 1): the channel between the daemon and the
programs that show it (the Shell extension, the GTK fallback, `lwctl`, test clients).

Transport. A Unix stream socket, one JSON object per line, UTF-8, at most 1 MiB per line. The
socket directory is mode 0700 (see `paths.ensure_dirs`), the socket itself is made 0600. Several
clients may be connected. Unknown message types are ignored and logged once per client and type,
so versions may differ.

Envelope. The architecture document fixes the field `t` (the type) and the `id` of requests and
responses, but not the type of a request. This module uses

    request   {"t": "req", "id": N, "method": "focus.get", "params": {...}}
    response  {"t": "res", "id": N, "ok": true, "result": ...}
              {"t": "res", "id": N, "ok": false, "error": "..."}
    events    {"t": "hello" | "state" | "overlay" | "menu" | "notify", ...}

in both directions: the client asks the daemon for `menu.click`, `settings.set`, ... and the daemon
asks the client for `focus.get`, `clipboard.set`, `keys.send`, `text.type`. `id` is unique per
sender, so the two numbering spaces never meet. The parameters are nested under `params` because
the id of a menu item (`menu.click {"id": "lang:ru"}`) would collide with the request id.

Handshake. The client sends `{"t": "hello", "client": "shell|gtk|cli|test", "proto": 1,
"caps": [...]}`; `caps` is a subset of `CAPS`. The daemon answers `{"t": "hello", "proto": 1,
"daemon": "<version>"}` and then pushes the snapshots it is given (`snapshot()`), each only to a
client that announced the matching capability: `overlay` events need `overlay`, `menu` events need
`menu`, `notify` events need `notify`, every other event (`state`) goes to every client. A request
before the hello is answered with an error. A client whose `proto` differs is served all the
same. A client never receives a request of a kind it did not announce: `client_with(cap)` is the
only way the daemon picks the client for a `clipboard`, `keys`, `type` or `focus` request.

Requests towards the client (`UiClient.request`) are answered within `REQUEST_TIMEOUT` (2 s) or
fail with `UiTimeout`; a response that arrives later is dropped. Requests from the client are
dispatched to handlers registered with `register(method, fn)`; `fn(client, params)` returns the
result, plainly or as a coroutine, and raises `UiRequestFailed` (or any exception) for an error
response. A plain function runs inside the reader loop, so the requests of one connection reach
it in the order they were sent (an `overlay.click` down always precedes its up); a coroutine runs
as a task.
"""

import asyncio
import errno
import itertools
import json
import os
from pathlib import Path
from typing import Callable, Optional

from . import __version__, paths
from .log import log

PROTO = 1
MAX_LINE = 1 << 20                  # bytes per line, both directions
MAX_WRITE_BUFFER = 8 << 20          # a client that lets this much pile up is dropped
REQUEST_TIMEOUT = 2.0               # seconds a request to a client may take
PROBE_TIMEOUT = 0.5                 # seconds to wait for a live daemon behind an old socket file

CAPS = frozenset(("overlay", "menu", "clipboard", "keys", "type", "focus", "notify"))
EVENT_CAPS = {"overlay": "overlay", "menu": "menu", "notify": "notify"}     # event type -> capability it needs


class UiError(Exception):
    """A request to or from a UI client failed."""


class UiTimeout(UiError, TimeoutError):
    """The client did not answer within the time limit."""


class UiRequestFailed(UiError):
    """The other side answered `ok: false`; the message is its `error`."""


class UiDisconnected(UiError, ConnectionError):
    """The connection ended before the answer."""


def encode(message) -> bytes:
    """One protocol line. `json.dumps` escapes every control character inside strings, so the
    only newline in the result is the terminator."""
    return (json.dumps(message, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")


class UiClient:
    """One connected program, as the server sees it."""

    def __init__(self, server, writer, number):
        self.server = server
        self.number = number
        self._writer = writer
        self.kind = "?"                     # `client` of the hello
        self.proto = None
        self.caps = frozenset()
        self.said_hello = False
        self.order = 0                      # position in the hello order: the latest client wins `client_with`
        self.closed = False
        self._next_id = 0
        self._pending = {}                  # request id -> future
        self._tasks = set()                 # handler tasks of this connection
        self._warned = set()                # message types already logged as unknown

    def __repr__(self):
        return f"<UiClient #{self.number} {self.kind} caps={sorted(self.caps)}>"

    def has(self, cap) -> bool:
        return cap in self.caps

    # ------------------------------------------------------------ sending

    def send(self, message) -> bool:
        """Write one message; False when the connection is gone or the message is unusable. A
        client that does not read (its buffer holds `MAX_WRITE_BUFFER` bytes) is dropped."""
        if self.closed:
            return False
        try:
            line = encode(message)
        except (TypeError, ValueError) as exc:
            log(f"ui: cannot encode a message for {self.kind} ({exc.__class__.__name__}: {exc})")
            return False
        if len(line) > MAX_LINE:
            log(f"ui: message of {len(line)} bytes is over the line limit - not sent to {self.kind}")
            return False
        try:
            if self._writer.is_closing():
                return False
            self._writer.write(line)
            if self._writer.transport.get_write_buffer_size() > MAX_WRITE_BUFFER:
                log(f"ui: {self.kind} does not read - dropped")
                self.close()
                return False
        except (OSError, RuntimeError):
            return False
        return True

    async def request(self, method, params=None, timeout=REQUEST_TIMEOUT):
        """Ask the client and wait for the answer: the result, `UiRequestFailed` for an error
        response, `UiTimeout` after `timeout` seconds, `UiDisconnected` when the connection ends."""
        if self.closed:
            raise UiDisconnected(f"{method}: {self.kind} is not connected")
        self._next_id += 1
        rid = self._next_id
        future = asyncio.get_running_loop().create_future()
        self._pending[rid] = future
        try:
            if not self.send({"t": "req", "id": rid, "method": method, "params": params or {}}):
                raise UiDisconnected(f"{method}: could not write to {self.kind}")
            try:
                return await asyncio.wait_for(future, timeout)
            except TimeoutError:
                raise UiTimeout(f"{method} timed out after {timeout:g}s") from None
        finally:
            self._pending.pop(rid, None)

    def close(self):
        """Close the connection; every request still waiting fails with `UiDisconnected`."""
        if self.closed:
            return
        self.closed = True
        for future in list(self._pending.values()):
            if not future.done():
                future.set_exception(UiDisconnected(f"{self.kind} disconnected"))
        self._pending.clear()
        for task in list(self._tasks):
            task.cancel()
        try:
            self._writer.close()
        except (OSError, RuntimeError):
            pass

    # ------------------------------------------------------------ receiving

    def _resolve(self, message):
        future = self._pending.get(message.get("id"))
        if future is None or future.done():
            return                          # a late answer to a request that timed out
        if message.get("ok") is True:
            future.set_result(message.get("result"))
        else:
            future.set_exception(UiRequestFailed(str(message.get("error") or "request failed")))

    def reply(self, rid, *, result=None, error=None):
        if error is None:
            self.send({"t": "res", "id": rid, "ok": True, "result": result})
        else:
            self.send({"t": "res", "id": rid, "ok": False, "error": str(error)})

    def warn_once(self, key, text):
        if key not in self._warned:
            self._warned.add(key)
            log(text)


class UiServer:
    """The listening side. `snapshot()` returns the events a client receives after its hello;
    `on_hello(client)` and `on_close(client)` are optional notifications."""

    def __init__(self, path=None, *, snapshot: Optional[Callable] = None, on_hello: Optional[Callable] = None,
                 on_close: Optional[Callable] = None, version=__version__):
        self._path = Path(path) if path is not None else None
        self._snapshot = snapshot
        self._on_hello = on_hello
        self._on_close = on_close
        self.version = version
        self._handlers = {}
        self._clients = []
        self._server = None
        self._numbers = itertools.count(1)
        self._orders = itertools.count(1)

    # ------------------------------------------------------------ registry

    @property
    def path(self) -> Path:
        return self._path if self._path is not None else paths.socket_path()

    @property
    def clients(self) -> list:
        """The connected clients that completed the hello, oldest first."""
        return [c for c in self._clients if c.said_hello and not c.closed]

    def register(self, method, fn=None):
        """`server.register("ping", fn)` or `@server.register("ping")`."""
        if fn is None:
            return lambda f: self.register(method, f)
        self._handlers[method] = fn
        return fn

    def client_with(self, cap) -> Optional[UiClient]:
        """The client that announced `cap` and connected last (a test client or a restarted
        extension takes over from an older one), or None."""
        found = [c for c in self.clients if cap in c.caps]
        return max(found, key=lambda c: c.order) if found else None

    def broadcast(self, message, cap=None) -> int:
        """Send an event to every client that may receive it: those with `cap`, or with the
        capability its type needs (`EVENT_CAPS`), or every client for a type that needs none.
        Returns the number of clients written to."""
        need = cap if cap is not None else EVENT_CAPS.get(message.get("t"))
        sent = 0
        for client in self.clients:
            if need is None or need in client.caps:
                sent += client.send(message)
        return sent

    def notify(self, title, body) -> bool:
        """A `notify` event to every client with the capability; True when one took it."""
        return self.broadcast({"t": "notify", "title": str(title), "body": str(body)}, cap="notify") > 0

    # ------------------------------------------------------------ lifecycle

    async def start(self):
        """Bind the socket. A file left by a dead daemon is replaced; one with a live daemon
        behind it raises OSError(EADDRINUSE)."""
        path = self.path
        paths.ensure_dir(path.parent)
        if os.path.lexists(path):
            if await self._alive(path):
                raise OSError(errno.EADDRINUSE, "another daemon is listening on the UI socket", str(path))
            os.unlink(path)
            log(f"ui: removed a stale socket {path}")
        self._server = await asyncio.start_unix_server(self._serve, path=str(path), limit=MAX_LINE)
        os.chmod(path, 0o600)
        log(f"ui: listening on {path}")

    @staticmethod
    async def _alive(path) -> bool:
        try:
            _reader, writer = await asyncio.wait_for(asyncio.open_unix_connection(str(path)), PROBE_TIMEOUT)
        except (OSError, TimeoutError):
            return False
        writer.close()
        return True

    async def stop(self):
        """Close the listener and every client, remove the socket file."""
        server, self._server = self._server, None
        if server is not None:
            server.close()
        for client in list(self._clients):
            client.close()
        if server is not None:
            try:
                await asyncio.wait_for(server.wait_closed(), 2.0)
            except TimeoutError:
                log("ui: a client connection did not close in time")
        if server is not None:                  # never remove the socket of a daemon we did not start
            try:
                os.unlink(self.path)
            except OSError:
                pass

    # ------------------------------------------------------------ one connection

    async def _serve(self, reader, writer):
        client = UiClient(self, writer, next(self._numbers))
        self._clients.append(client)
        try:
            while not client.closed:
                try:
                    line = await reader.readline()
                except ValueError:                  # a line over MAX_LINE
                    log(f"ui: {client.kind} sent a line over {MAX_LINE} bytes - dropped")
                    break
                except (ConnectionError, OSError):
                    break
                if not line or not line.endswith(b"\n"):
                    break
                self._on_line(client, line)
        finally:
            was_open = not client.closed
            client.close()
            if client in self._clients:
                self._clients.remove(client)
            if client.said_hello:
                log(f"ui: {client.kind} disconnected")
                if self._on_close is not None:
                    try:
                        self._on_close(client)
                    except Exception as exc:
                        log(f"ui: close callback failed ({exc.__class__.__name__}: {exc})")
            if was_open:
                try:
                    await writer.wait_closed()
                except (OSError, RuntimeError):
                    pass

    def _on_line(self, client, line):
        text = line.strip()
        if not text:
            return
        try:
            message = json.loads(text)
        except ValueError:
            client.warn_once("json", f"ui: {client.kind} sent a line that is not JSON - ignored")
            return
        except RecursionError:        # a line of 300000 `[` fits in the line limit and is not a ValueError
            client.warn_once("nested", f"ui: {client.kind} sent a line nested too deeply - ignored")
            return
        if not isinstance(message, dict):
            client.warn_once("shape", f"ui: {client.kind} sent a message that is not an object - ignored")
            return
        kind = message.get("t")
        if kind == "hello":
            self._hello(client, message)
        elif kind == "req":
            self._request(client, message)
        elif kind == "res":
            client._resolve(message)
        else:
            client.warn_once(("type", kind), f"ui: {client.kind} sent an unknown message type {kind!r} - ignored")

    def _hello(self, client, message):
        if client.said_hello:
            client.warn_once("hello", f"ui: {client.kind} sent a second hello - ignored")
            return
        kind = message.get("client")
        client.kind = kind[:32] if isinstance(kind, str) and kind else "?"
        client.proto = message.get("proto")
        caps = message.get("caps")
        announced = {c for c in caps if isinstance(c, str)} if isinstance(caps, list) else set()
        unknown = announced - CAPS
        client.caps = frozenset(announced & CAPS)
        client.said_hello = True
        client.order = next(self._orders)
        client.send({"t": "hello", "proto": PROTO, "daemon": self.version})
        note = f", protocol {client.proto} (this daemon speaks {PROTO})" if client.proto != PROTO else ""
        if unknown:
            note += f", ignored capabilities {sorted(unknown)}"
        log(f"ui: {client.kind} connected, caps {','.join(sorted(client.caps)) or 'none'}{note}")
        if self._snapshot is not None:
            try:
                events = self._snapshot()
            except Exception as exc:
                log(f"ui: snapshot failed ({exc.__class__.__name__}: {exc})")
                events = []
            for event in events:
                need = EVENT_CAPS.get(event.get("t"))
                if need is None or need in client.caps:
                    client.send(event)
        if self._on_hello is not None:
            try:
                self._on_hello(client)
            except Exception as exc:
                log(f"ui: hello callback failed ({exc.__class__.__name__}: {exc})")

    def _request(self, client, message):
        rid, method = message.get("id"), message.get("method")
        if not isinstance(rid, int) or isinstance(rid, bool):
            client.warn_once("rid", f"ui: {client.kind} sent a request without an integer id - ignored")
            return
        if not client.said_hello:
            client.reply(rid, error="hello first")
            return
        handler = self._handlers.get(method) if isinstance(method, str) else None
        if handler is None:
            client.reply(rid, error=f"unknown method {method!r}")
            return
        params = message.get("params")
        if not isinstance(params, dict):
            params = {}
        try:
            outcome = handler(client, params)
        except UiRequestFailed as exc:
            client.reply(rid, error=str(exc))
            return
        except Exception as exc:
            log(f"ui: {method} failed ({exc.__class__.__name__}: {exc})")
            client.reply(rid, error=f"{exc.__class__.__name__}: {exc}")
            return
        if asyncio.iscoroutine(outcome):
            task = asyncio.ensure_future(self._finish(client, rid, method, outcome))
            client._tasks.add(task)
            task.add_done_callback(client._tasks.discard)
        else:
            client.reply(rid, result=outcome)

    @staticmethod
    async def _finish(client, rid, method, coro):
        try:
            result = await coro
        except asyncio.CancelledError:
            raise
        except UiRequestFailed as exc:
            client.reply(rid, error=str(exc))
        except Exception as exc:
            log(f"ui: {method} failed ({exc.__class__.__name__}: {exc})")
            client.reply(rid, error=f"{exc.__class__.__name__}: {exc}")
        else:
            client.reply(rid, result=result)
