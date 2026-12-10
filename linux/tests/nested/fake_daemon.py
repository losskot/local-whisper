"""A stand-in for the daemon's UI socket server (ARCHITECTURE 5, protocol 1), written independently
of `localwhisper/uiserver.py` so that a protocol mistake in either one shows up as a test failure.

It listens on a Unix socket, answers the hello, pushes the snapshots (`overlay`, `menu`, `state`)
to a client that announced the matching capability (as the real server does), serves the client's
requests (`menu.open` returns the current menu model, everything else answers `true` unless a
handler is registered) and records every message it receives. Tests use it from the main thread;
the sockets are served by background threads.

    fake = FakeDaemon(socket_path)
    fake.start()
    fake.wait_hello()                                  # the hello message of the first client
    fake.push({"t": "overlay", "visible": True, ...})  # also remembered for the next client
    fake.wait_for(lambda m: m.get("method") == "menu.click")
    fake.call("focus.get", {})                         # a request to the client; returns its result
    fake.stop(); fake.start()                          # a daemon restart on the same path

`messages()` is cumulative over restarts; `hellos()` lists the hello messages in arrival order.
"""

import json
import os
import socket
import threading
import time
from pathlib import Path

PROTO = 1
CAP_OF_EVENT = {"overlay": "overlay", "menu": "menu", "notify": "notify"}       # state needs none
CAP_OF_METHOD = {"focus.get": "focus", "clipboard.set": "clipboard", "keys.send": "keys", "text.type": "type"}


class FakeError(Exception):
    """A request the fake daemon sent was answered with `ok: false` (or not answered)."""


class _Conn:
    def __init__(self, sock, number):
        self.sock = sock
        self.number = number
        self.caps = frozenset()
        self.kind = "?"
        self.hello = False
        self.lock = threading.Lock()
        self.pending = {}                       # request id -> [event, answer]
        self.next_id = 0

    def send(self, message):
        data = (json.dumps(message, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        with self.lock:
            try:
                self.sock.sendall(data)
                return True
            except OSError:
                return False

    def close(self):
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


class FakeDaemon:
    def __init__(self, path, *, version="fake-1", overlay=None, menu=None, state=None):
        self.path = Path(path)
        self.version = version
        self.snapshot = {"overlay": overlay, "menu": menu, "state": state}     # latest event of each type
        self.handlers = {}                      # method -> fn(params) -> result; raise FakeError for an error answer
        self._log = []                          # (connection number, message), cumulative
        self._cond = threading.Condition()
        self._conns = []
        self._counter = 0
        self._listener = None
        self._thread = None

    # ---------------------------------------------------------------- lifecycle

    def start(self):
        if self._listener is not None:
            raise RuntimeError("already started")
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.path.exists() or self.path.is_symlink():
            self.path.unlink()
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.bind(str(self.path))
        os.chmod(self.path, 0o600)
        listener.listen(8)
        self._listener = listener
        self._thread = threading.Thread(target=self._accept, args=(listener,), daemon=True, name="fake-daemon-accept")
        self._thread.start()
        return self

    def stop(self):
        listener, self._listener = self._listener, None
        if listener is not None:
            try:
                listener.shutdown(socket.SHUT_RDWR)       # wakes accept() on Linux
            except OSError:
                pass
            listener.close()
        with self._cond:
            conns = list(self._conns)
        for conn in conns:
            conn.close()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None
        try:
            self.path.unlink()
        except OSError:
            pass

    def __enter__(self):
        return self.start()

    def __exit__(self, *exc):
        self.stop()

    # ---------------------------------------------------------------- serving

    def _accept(self, listener):
        while True:
            try:
                sock, _ = listener.accept()
            except OSError:
                return
            with self._cond:
                self._counter += 1
                conn = _Conn(sock, self._counter)
                self._conns.append(conn)
            threading.Thread(target=self._serve, args=(conn,), daemon=True, name=f"fake-daemon-{conn.number}").start()

    def _serve(self, conn):
        try:
            with conn.sock.makefile("rb") as reader:
                for line in reader:
                    try:
                        message = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(message, dict):
                        self._on_message(conn, message)
        except OSError:
            pass
        finally:
            conn.close()
            with self._cond:
                if conn in self._conns:
                    self._conns.remove(conn)
                self._cond.notify_all()

    def _on_message(self, conn, message):
        with self._cond:
            self._log.append((conn.number, message))
            self._cond.notify_all()
        kind = message.get("t")
        if kind == "hello":
            conn.kind = str(message.get("client"))
            conn.caps = frozenset(c for c in message.get("caps", []) if isinstance(c, str))
            conn.hello = True
            conn.send({"t": "hello", "proto": PROTO, "daemon": self.version})
            for event_type in ("overlay", "menu", "state"):
                event = self.snapshot.get(event_type)
                if event is not None and self._wants(conn, event_type):
                    conn.send(event)
        elif kind == "req":
            self._answer(conn, message)
        elif kind == "res":
            entry = conn.pending.get(message.get("id"))
            if entry is not None:
                entry[1] = message
                entry[0].set()

    @staticmethod
    def _wants(conn, event_type):
        need = CAP_OF_EVENT.get(event_type)
        return need is None or need in conn.caps

    def _answer(self, conn, message):
        rid, method, params = message.get("id"), message.get("method"), message.get("params") or {}
        if not conn.hello:
            conn.send({"t": "res", "id": rid, "ok": False, "error": "hello first"})
            return
        try:
            if method in self.handlers:
                result = self.handlers[method](params)
            elif method == "menu.open":
                menu = self.snapshot.get("menu") or {"icon": "idle", "items": []}
                result = {k: v for k, v in menu.items() if k != "t"}
            else:
                result = True
        except FakeError as exc:
            conn.send({"t": "res", "id": rid, "ok": False, "error": str(exc)})
            return
        conn.send({"t": "res", "id": rid, "ok": True, "result": result})

    # ---------------------------------------------------------------- what tests do

    def push(self, event):
        """Send an event to the clients that may receive it and remember it for the next client."""
        event_type = event.get("t")
        if event_type in self.snapshot:
            self.snapshot[event_type] = event
        with self._cond:
            conns = [c for c in self._conns if c.hello]
        return sum(c.send(event) for c in conns if self._wants(c, event_type))

    def push_raw(self, data):
        """Write bytes to every client as they are (for tests of a client's tolerance of garbage)."""
        with self._cond:
            conns = [c for c in self._conns if c.hello]
        for conn in conns:
            with conn.lock:
                try:
                    conn.sock.sendall(data)
                except OSError:
                    pass
        return len(conns)

    def call(self, method, params=None, timeout=3.0):
        """Ask the newest client that announced the capability for `method`; returns the result."""
        need = CAP_OF_METHOD.get(method)
        with self._cond:
            candidates = [c for c in self._conns if c.hello and (need is None or need in c.caps)]
        if not candidates:
            raise FakeError(f"no client with the capability for {method}")
        conn = candidates[-1]
        conn.next_id += 1
        rid = conn.next_id
        entry = [threading.Event(), None]
        conn.pending[rid] = entry
        try:
            if not conn.send({"t": "req", "id": rid, "method": method, "params": params or {}}):
                raise FakeError(f"{method}: connection lost")
            if not entry[0].wait(timeout):
                raise FakeError(f"{method}: no answer within {timeout} s")
        finally:
            conn.pending.pop(rid, None)
        answer = entry[1]
        if not answer.get("ok"):
            raise FakeError(str(answer.get("error")))
        return answer.get("result")

    def messages(self, t=None, method=None):
        """Every message received so far (all clients, all restarts), optionally of one type or method."""
        with self._cond:
            found = [m for _, m in self._log]
        return [m for m in found if (t is None or m.get("t") == t) and (method is None or m.get("method") == method)]

    def hellos(self):
        return self.messages("hello")

    def clients(self):
        with self._cond:
            return [(c.number, c.kind, sorted(c.caps)) for c in self._conns if c.hello]

    def wait_for(self, predicate, timeout=10.0, *, since=0):
        """Wait until a received message at or after index `since` satisfies `predicate`; returns it."""
        end = time.monotonic() + timeout
        with self._cond:
            while True:
                for _, message in self._log[since:]:
                    if predicate(message):
                        return message
                left = end - time.monotonic()
                if left <= 0:
                    raise TimeoutError(f"no matching message in {timeout} s; received so far: {[m for _, m in self._log][since:]}")
                self._cond.wait(min(left, 0.25))

    def mark(self):
        """An index to pass as `since` so that only messages received after now count."""
        with self._cond:
            return len(self._log)

    def wait_hello(self, timeout=10.0, since=0):
        return self.wait_for(lambda m: m.get("t") == "hello", timeout, since=since)
