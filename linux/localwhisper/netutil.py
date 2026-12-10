"""Shared HTTP client with retry, backoff and progress logging (SPEC 6.1, ARCHITECTURE 7).

Every provider talks to its server through this module, so the owner's rules for
rate-limited APIs are written once:

  * 429 and 5xx answers, timeouts and network errors are retried with exponential backoff
    plus jitter, a capped delay and a bounded count (default two retries); `Retry-After`
    is honoured (capped at 10 s); a 4xx other than 429 is not retried;
  * every retry, every final failure and every call that is still waiting after 30 s is
    written to the debug log under the caller's label;
  * the retried requests are transcription POSTs and health GETs. Neither has a side
    effect, so a retry after a 5xx checks nothing first.

The functions here are blocking. Async code calls `with_retry_async`, which runs the
blocking call on a daemon thread so that cancelling the awaiting task never stalls the
interpreter at exit, and so that no further retry starts once the task is cancelled.
A request that is already on the wire when the task is cancelled finishes or times out
on its thread and its result is dropped.

Exceptions: transport failures and unusable answers surface as ProviderError(kind,
message). `message` is the text for `API error: <message>` (textproc.provider_error_message).
"""

import asyncio
import http.client
import math
import os
import random
import socket
import ssl
import threading
import time
import uuid
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit

from .log import log
from .textproc import provider_error_message

DEFAULT_TIMEOUT = 60.0          # LAN and Azure segment timeout (M:2109, M:697)
MAX_RETRIES = 2                 # SPEC 6.1
RETRY_BASE = 0.5                # seconds before the first retry, doubled for each further one
RETRY_CAP = 4.0                 # no backoff delay is longer than this
RETRY_AFTER_CAP = 10.0          # nor is a server-requested Retry-After wait
PROGRESS_INTERVAL = 30.0        # a call that takes longer than this logs a "still waiting" line
HEALTH_TIMEOUT = 2.0            # M:53
_BODY_LOG_CHARS = 200
# What `call` may raise to mean "no answer arrived". Other OSErrors (a missing file) are bugs and propagate.
_TRANSPORT_ERRORS = (ConnectionError, TimeoutError, socket.gaierror, ssl.SSLError, http.client.HTTPException)
_READ_BLOCK = 65536


# ---------------------------------------------------------------- errors

class ProviderError(Exception):
    """A failed provider call.

    kind     timeout | connect | dns | ssl | network   transport failures (no answer)
             http                                      the server answered with status >= 400
             response                                  the answer was not what the protocol promises
             cancelled                                 the awaiting task was cancelled
    message  final text for `API error: <message>`
    status   HTTP status for kind `http`
    body     bytes of the error answer (kind `http`), for the log
    retry_after  seconds the server asked to wait, when it said so
    """

    RETRYABLE_KINDS = frozenset({"timeout", "connect", "dns", "network"})

    def __init__(self, kind, message, *, status=None, body=b"", retry_after=None):
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.status = status
        self.body = body
        self.retry_after = retry_after

    def __str__(self):
        return self.message

    @property
    def retryable(self) -> bool:
        if self.kind == "http":
            return self.status == 429 or (self.status is not None and self.status >= 500)
        return self.kind in self.RETRYABLE_KINDS

    @classmethod
    def from_exception(cls, exc):
        """The ProviderError for a socket, TLS or http.client exception."""
        if isinstance(exc, ProviderError):
            return exc
        if isinstance(exc, ssl.SSLError):
            kind = "ssl"
        elif isinstance(exc, socket.gaierror):
            kind = "dns"
        elif isinstance(exc, ConnectionRefusedError):
            kind = "connect"
        elif isinstance(exc, TimeoutError):
            kind = "timeout"
        else:
            kind = "network"
        return cls(kind, provider_error_message(exc))

    @classmethod
    def from_status(cls, status, headers=None, body=b""):
        return cls("http", provider_error_message(status), status=status, body=body,
                   retry_after=parse_retry_after((headers or {}).get("retry-after")))


def parse_retry_after(value):
    """Seconds from a Retry-After header (delta-seconds or an HTTP date); None when absent
    or unreadable. Never negative."""
    if not value:
        return None
    value = value.strip()
    try:
        seconds = float(value)
    except ValueError:
        try:
            when = parsedate_to_datetime(value)
        except (TypeError, ValueError, IndexError):
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        seconds = (when - datetime.now(timezone.utc)).total_seconds()
    if not math.isfinite(seconds):
        return None
    return max(0.0, seconds)


# ---------------------------------------------------------------- HTTP

def _quote(value) -> str:
    """A name or file name inside a Content-Disposition header (WHATWG form encoding)."""
    return str(value).replace("\r", " ").replace("\n", " ").replace('"', "%22")


def _pairs(items):
    if not items:
        return []
    return list(items.items()) if hasattr(items, "items") else list(items)


def encode_multipart(fields, files):
    """(content_type, body) of a multipart/form-data payload.

    `fields` is a dict or a list of (name, value) pairs; every value is sent as a literal
    string, so a prompt that starts with `@` or `<` is data, never a file reference (the
    `--form-string` of the Mac's curl). `files` maps a field name to a path, or to
    (filename, bytes) / (filename, bytes, content_type)."""
    boundary = "lwform" + uuid.uuid4().hex
    out = []
    for name, value in _pairs(fields):
        out.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{_quote(name)}"\r\n\r\n'.encode("utf-8"))
        out.append(str(value).encode("utf-8"))
        out.append(b"\r\n")
    for name, spec in _pairs(files):
        if isinstance(spec, (str, os.PathLike)):
            path = os.fspath(spec)
            with open(path, "rb") as f:
                data = f.read()
            filename, ctype = os.path.basename(path), "audio/wav" if path.lower().endswith(".wav") else "application/octet-stream"
        else:
            filename, data, *rest = spec
            ctype = rest[0] if rest else "application/octet-stream"
        out.append((f'--{boundary}\r\nContent-Disposition: form-data; name="{_quote(name)}"; '
                    f'filename="{_quote(filename)}"\r\nContent-Type: {ctype}\r\n\r\n').encode("utf-8"))
        out.append(data)
        out.append(b"\r\n")
    out.append(f"--{boundary}--\r\n".encode("ascii"))
    return f"multipart/form-data; boundary={boundary}", b"".join(out)


def _remaining(deadline) -> float:
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError("timed out")
    return left


def _request(method, url, body, headers, timeout, connect_timeout):
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ProviderError("network", f"request error: unsupported URL {url!r}")
    target = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
    deadline = time.monotonic() + timeout          # `timeout` bounds the whole exchange, like curl -m
    factory = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
    conn = factory(parts.hostname, parts.port, timeout=min(connect_timeout or timeout, timeout))
    try:
        conn.connect()
        sock = conn.sock                           # getresponse() drops conn.sock when the server closes
        sock.settimeout(_remaining(deadline))
        conn.request(method, target, body=body, headers=headers)
        sock.settimeout(_remaining(deadline))
        response = conn.getresponse()
        chunks = []
        while not response.isclosed():             # the response closes itself (and the socket) at its last byte
            sock.settimeout(_remaining(deadline))
            chunk = response.read1(_READ_BLOCK)        # one recv at a time, so the deadline is re-checked
            if not chunk:
                break
            chunks.append(chunk)
        reply_headers = {k.lower(): v for k, v in response.getheaders()}
        return response.status, reply_headers, b"".join(chunks)
    except ProviderError:
        raise
    except (OSError, http.client.HTTPException) as exc:
        raise ProviderError.from_exception(exc) from exc
    finally:
        conn.close()


def post_multipart(url, fields, files, headers=None, timeout=DEFAULT_TIMEOUT, connect_timeout=None):
    """POST a multipart form. Returns (status, headers, body) for any HTTP status (header
    names lower-cased); raises ProviderError only when no answer arrived."""
    content_type, payload = encode_multipart(fields, files)
    send = {"Content-Type": content_type, "Content-Length": str(len(payload)), "Connection": "close"}
    send.update(headers or {})
    return _request("POST", url, payload, send, timeout, connect_timeout)


def get(url, timeout=DEFAULT_TIMEOUT, headers=None, connect_timeout=None):
    """GET. Returns (status, headers, body) for any HTTP status; raises ProviderError only
    when no answer arrived."""
    send = {"Connection": "close"}
    send.update(headers or {})
    return _request("GET", url, None, send, timeout, connect_timeout)


def probe_health(url, timeout=HEALTH_TIMEOUT) -> bool:
    """True when GET `url` answers with a status below 400 within `timeout` seconds (the
    `curl -f -s -m 2` of the Mac, M:723-736). One attempt, no retry: the probe itself is
    the bounded check, and a failure moves the chain on."""
    try:
        status, _headers, _body = get(url, timeout=timeout)
    except ProviderError:
        return False
    return status < 400


# ---------------------------------------------------------------- retry

def _wait(delay, cancel) -> bool:
    """Sleep `delay` seconds; False when `cancel` was set meanwhile."""
    if cancel is None:
        time.sleep(delay)
        return True
    return not cancel.wait(delay)


def _clip(body, redact) -> str:
    text = " ".join(body[:_BODY_LOG_CHARS * 4].decode("utf-8", "replace").split())
    for secret in redact:
        if secret:
            text = text.replace(secret, "***")
    return text[:_BODY_LOG_CHARS]


class _Heartbeat:
    """Logs `<label>: still waiting (Ns)` every `interval` seconds while a call is running."""

    def __init__(self, label, interval):
        self.label, self.interval = label, interval
        self._stop = threading.Event()
        self._started = time.monotonic()

    def __enter__(self):
        if self.interval and self.interval > 0:
            threading.Thread(target=self._run, daemon=True, name="lw-net-progress").start()
        return self

    def __exit__(self, *_exc):
        self._stop.set()

    def _run(self):
        while not self._stop.wait(self.interval):
            log(f"{self.label}: still waiting ({time.monotonic() - self._started:.0f}s)")


def _result_error(result):
    """ProviderError for an (status, headers, body) result with status >= 400, else None."""
    if isinstance(result, tuple) and len(result) == 3 and isinstance(result[0], int) and result[0] >= 400:
        return ProviderError.from_status(result[0], result[1], result[2])
    return None


def backoff_delay(attempt, base=RETRY_BASE, cap=RETRY_CAP, rand=random.random) -> float:
    """Exponential delay before retry number `attempt` (1-based) with up to 50 percent
    jitter, never longer than `cap`."""
    return min(cap, base * 2 ** (attempt - 1) * (1 + 0.5 * rand()))


def with_retry(call, *, label, max_retries=MAX_RETRIES, base=RETRY_BASE, cap=RETRY_CAP,
               retry_after_cap=RETRY_AFTER_CAP, cancel=None, redact=(),
               progress_interval=PROGRESS_INTERVAL, rand=random.random):
    """Run `call()` until it succeeds, a failure is not retryable, or the retries are spent.

    `call` returns a value or an (status, headers, body) tuple from post_multipart or get
    and may raise ProviderError or a socket exception. A tuple with a status below 400 is
    returned as is. Otherwise the failure is retried when it is a 429, a 5xx, a timeout or a
    network error (an SSL error and every other 4xx are final): the wait is `Retry-After`
    seconds when the server named them (capped at `retry_after_cap`), else exponential with
    jitter (`backoff_delay`). `max_retries` extra attempts at most. When they are spent, or
    the failure is final, the ProviderError is raised (its `.status` and `.body` tell the
    caller about a 4xx). Each retry, the final failure, a success after a retry and a call
    that is still waiting every `progress_interval` seconds are logged under `label`;
    `redact` lists strings (a key) to mask in logged server bodies. When the `cancel` event
    is set no further attempt starts and ProviderError("cancelled") is raised."""
    attempts = max_retries + 1
    started = time.monotonic()
    with _Heartbeat(label, progress_interval):
        for attempt in range(1, attempts + 1):
            if cancel is not None and cancel.is_set():
                raise ProviderError("cancelled", "cancelled")
            try:
                result = call()
                error = _result_error(result)
            except ProviderError as exc:
                result, error = None, exc
            except _TRANSPORT_ERRORS as exc:
                result, error = None, ProviderError.from_exception(exc)
            if error is None:
                if attempt > 1:
                    log(f"{label}: succeeded on attempt {attempt}/{attempts} after {time.monotonic() - started:.1f}s")
                return result
            cancelled = cancel is not None and cancel.is_set()
            if attempt == attempts or not error.retryable or cancelled:
                tail = f" body='{_clip(error.body, redact)}'" if error.body else ""
                spent = f" after {attempt} attempts" if attempt > 1 else ""
                log(f"{label}: failed{spent}: {error.message}{tail}")
                raise error
            if error.retry_after is not None:
                delay = min(error.retry_after, retry_after_cap)
            else:
                delay = backoff_delay(attempt, base, cap, rand)
            log(f"{label}: attempt {attempt}/{attempts} failed: {error.message} - retrying in {delay:.1f}s")
            if not _wait(delay, cancel):
                raise ProviderError("cancelled", "cancelled")
    raise AssertionError("unreachable")          # pragma: no cover - the loop always returns or raises


async def run_in_thread(fn, *args, cancel=None):
    """`fn(*args)` on a daemon thread, awaited. Cancelling the awaiting task sets `cancel`
    (an Event the callee polls, see with_retry) and re-raises CancelledError at once; the
    thread finishes on its own and its result is dropped."""
    loop = asyncio.get_running_loop()
    future = loop.create_future()

    def settle(result, exc):
        if future.done():
            return
        if exc is not None:
            future.set_exception(exc)
        else:
            future.set_result(result)

    def work():
        try:
            result, exc = fn(*args), None
        except BaseException as caught:      # noqa: BLE001 - handed to the awaiting task
            result, exc = None, caught
        try:
            loop.call_soon_threadsafe(settle, result, exc)
        except RuntimeError:                  # the loop closed while we were working
            pass

    threading.Thread(target=work, daemon=True, name="lw-net").start()
    try:
        return await future
    except asyncio.CancelledError:
        if cancel is not None:
            cancel.set()
        raise


async def with_retry_async(call, **kwargs):
    """with_retry on a daemon thread; cancelling the awaiting task stops further retries."""
    cancel = threading.Event()
    return await run_in_thread(lambda: with_retry(call, cancel=cancel, **kwargs), cancel=cancel)
