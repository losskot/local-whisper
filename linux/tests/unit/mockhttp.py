"""A scriptable HTTP server on a loopback port for the provider tests (stdlib only).

    with MockServer() as srv:
        srv.script = [Reply(429, headers={"Retry-After": "1"}), Reply(200, json_body={...})]
        ...
        srv.requests            # every request received, in order

Each request takes the next Reply of `script`; when the script is empty the `default` reply
is used. `GET /health` answers `{"status":"ok"}` unless a reply is scripted for it.
Import it as `from tests.unit.mockhttp import MockServer, Reply, parse_multipart`.
"""

import json
import threading
from dataclasses import dataclass, field
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


@dataclass
class Reply:
    status: int = 200
    body: bytes = b""
    json_body: object = None
    headers: dict = field(default_factory=dict)
    stall: float = 0.0               # seconds to wait before answering (0 = answer at once)
    close_early: bool = False        # drop the connection without an answer


@dataclass
class Recorded:
    method: str
    path: str
    headers: dict                    # lower-cased names
    body: bytes

    def form(self):
        """[(name, filename, bytes)] of a multipart body."""
        return parse_multipart(self.headers.get("content-type", ""), self.body)

    def fields(self):
        """{name: str} of the non-file parts (last one wins)."""
        return {n: d.decode("utf-8") for n, fn, d in self.form() if fn is None}

    def file(self, name="file"):
        for n, fn, data in self.form():
            if n == name and fn is not None:
                return fn, data
        return None


def parse_multipart(content_type, body):
    msg = BytesParser().parsebytes(b"Content-Type: " + content_type.encode("ascii") + b"\r\nMIME-Version: 1.0\r\n\r\n" + body)
    parts = []
    for part in msg.get_payload():
        disposition = part.get("Content-Disposition", "")
        name = part.get_param("name", header="content-disposition")
        filename = part.get_filename()
        parts.append((name, filename, part.get_payload(decode=True) or b""))
        assert disposition.startswith("form-data")
    return parts


class MockServer:
    def __init__(self, default=None):
        self.script = []
        self.default = default or Reply(200, json_body={"text": "ok"})
        self.requests = []
        self.release = threading.Event()
        self._lock = threading.Lock()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args):
                pass

            def _serve(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                with outer._lock:
                    outer.requests.append(Recorded(self.command, self.path,
                                                   {k.lower(): v for k, v in self.headers.items()}, body))
                    if outer.script:
                        reply = outer.script.pop(0)
                    elif self.command == "GET" and self.path.split("?")[0] == "/health":
                        reply = Reply(200, json_body={"status": "ok"})
                    else:
                        reply = outer.default
                try:
                    if reply.stall and outer.release.wait(reply.stall):
                        return
                    if reply.close_early:
                        self.close_connection = True
                        return
                    payload = json.dumps(reply.json_body).encode() if reply.json_body is not None else reply.body
                    self.send_response(reply.status)
                    for key, value in reply.headers.items():
                        self.send_header(key, value)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(payload)
                    self.close_connection = True
                except (BrokenPipeError, ConnectionResetError):
                    pass

            do_GET = do_POST = _serve

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.thread = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)

    @property
    def port(self):
        return self.httpd.server_address[1]

    @property
    def origin(self):
        return f"http://127.0.0.1:{self.port}"

    def url(self, path="/inference"):
        return self.origin + path

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_exc):
        self.release.set()
        self.httpd.shutdown()
        self.httpd.server_close()


def closed_port() -> int:
    """A loopback port nothing listens on (bound and released a moment ago)."""
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]
