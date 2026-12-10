"""The daemon's UI socket from a GLib main loop (ARCHITECTURE 5): JSON lines over a Unix stream
socket, driven by a GLib I/O watch, so the GTK client needs no thread and no asyncio.

`Connection(path, caps, on_message, on_state)`: `start()` connects, sends the hello and keeps the
socket up. A message from the daemon goes to `on_message(dict)` (`hello` and the answers to our
requests are handled here). `on_state(bool)` is called when the connection becomes usable (the
daemon's hello arrived) and when it is lost. A lost or refused connection is retried with an
exponential delay, 0.5 s doubling to 10 s (`Backoff`), for as long as the process lives: a daemon
restarted by systemd is picked up again. `request(method, params, callback)` sends a request; the
callback gets `(ok, result_or_error)`. A request of the daemon that this client cannot serve (it
announces only `overlay`, `menu` and `notify`) is answered with an error, never left to time out.
"""

import json
import socket

from localwhisper.log import log

from .gtkenv import GLib
from .model import Backoff

PROTO = 1
MAX_LINE = 1 << 20


class Connection:
    def __init__(self, path, caps, on_message, on_state=None, kind="gtk"):
        self.path = str(path)
        self.caps = list(caps)
        self.kind = kind
        self.on_message = on_message
        self.on_state = on_state
        self.up = False                          # the daemon's hello arrived
        self._sock = None
        self._watch = 0
        self._out_watch = 0
        self._retry = 0
        self._inbox = b""
        self._outbox = b""
        self._next_id = 0
        self._callbacks = {}
        self._backoff = Backoff()
        self._failures = 0

    # ------------------------------------------------------------ connecting

    def start(self):
        self._connect()

    def _connect(self):
        self._retry = 0
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.connect(self.path)
        except OSError as exc:
            sock.close()
            self._failures += 1
            if self._failures == 1:
                log(f"gtk: the daemon socket {self.path} is not reachable ({exc.__class__.__name__}) - retrying")
            self._schedule_retry()
            return False
        sock.setblocking(False)
        self._sock, self._inbox, self._outbox = sock, b"", b""
        self._watch = GLib.io_add_watch(sock.fileno(), GLib.PRIORITY_DEFAULT,
                                        GLib.IO_IN | GLib.IO_HUP | GLib.IO_ERR, self._readable)
        self.send({"t": "hello", "client": self.kind, "proto": PROTO, "caps": self.caps})
        return False

    def _schedule_retry(self):
        if not self._retry:
            self._retry = GLib.timeout_add(int(self._backoff.next() * 1000), self._connect)

    def close(self):
        """Stop for good (no retry)."""
        if self._retry:
            GLib.source_remove(self._retry)
            self._retry = 0
        self._drop(retry=False)

    def _drop(self, retry=True):
        was_up, self.up = self.up, False
        for source in ("_watch", "_out_watch"):
            if getattr(self, source):
                GLib.source_remove(getattr(self, source))
                setattr(self, source, 0)
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        callbacks, self._callbacks = self._callbacks, {}
        for callback in callbacks.values():
            if callback:
                callback(False, "disconnected")
        if was_up:
            log("gtk: lost the daemon connection")
            if self.on_state:
                self.on_state(False)
        if retry:
            self._schedule_retry()

    # ------------------------------------------------------------ reading

    def _readable(self, _fd, condition):
        if self._sock is None:
            return False
        try:
            data = self._sock.recv(65536) if condition & GLib.IO_IN else b""
        except BlockingIOError:
            return True
        except OSError:
            data = b""
        if not data:
            self._watch = 0
            self._drop()
            return False
        self._inbox += data
        while b"\n" in self._inbox:
            line, self._inbox = self._inbox.split(b"\n", 1)
            try:
                self._line(line)
            except Exception as exc:                 # an exception out of an I/O watch would silently end it
                log(f"gtk: handling a message failed ({exc.__class__.__name__}: {exc})")
            if self._sock is None:                   # a handler closed us
                return False
        if len(self._inbox) > MAX_LINE:
            log("gtk: the daemon sent a line over the limit - reconnecting")
            self._watch = 0
            self._drop()
            return False
        return True

    def _line(self, line):
        try:
            message = json.loads(line)
        except ValueError:
            return
        if not isinstance(message, dict):
            return
        kind = message.get("t")
        if kind == "hello":
            self.up = True
            self._failures = 0
            self._backoff.reset()
            log(f"gtk: connected to daemon {message.get('daemon')} (protocol {message.get('proto')})")
            if self.on_state:
                self.on_state(True)
        elif kind == "res":
            callback = self._callbacks.pop(message.get("id"), None)
            if callback:
                callback(bool(message.get("ok")), message.get("result") if message.get("ok") else message.get("error"))
        elif kind == "req":
            self.send({"t": "res", "id": message.get("id"), "ok": False, "error": "not supported by the gtk client"})
        else:
            self.on_message(message)

    # ------------------------------------------------------------ writing

    def send(self, message) -> bool:
        if self._sock is None:
            return False
        self._outbox += (json.dumps(message, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        return self._flush()

    def _flush(self):
        while self._outbox and self._sock is not None:
            try:
                sent = self._sock.send(self._outbox)
            except BlockingIOError:
                if not self._out_watch:
                    self._out_watch = GLib.io_add_watch(self._sock.fileno(), GLib.PRIORITY_DEFAULT,
                                                        GLib.IO_OUT, self._writable)
                return True
            except OSError:
                self._drop()
                return False
            self._outbox = self._outbox[sent:]
        return True

    def _writable(self, _fd, _condition):
        self._out_watch = 0
        self._flush()
        return False

    def request(self, method, params=None, callback=None) -> bool:
        """Ask the daemon; `callback(ok, result_or_error)` runs when it answers."""
        if not self.up:
            return False
        self._next_id += 1
        self._callbacks[self._next_id] = callback
        if not self.send({"t": "req", "id": self._next_id, "method": method, "params": params or {}}):
            self._callbacks.pop(self._next_id, None)
            return False
        return True
