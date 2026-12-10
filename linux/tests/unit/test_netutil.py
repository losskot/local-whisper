"""netutil: multipart POST, GET, retry with backoff, Retry-After, logging, cancellation."""

import asyncio
import socket
import ssl
import threading
import time

import pytest

from localwhisper import netutil, paths
from localwhisper.netutil import ProviderError
from tests.unit.mockhttp import MockServer, Reply, closed_port, parse_multipart

FAST = dict(base=0.01, cap=0.05)


def log_text():
    try:
        return paths.log_file().read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""


@pytest.fixture
def srv():
    with MockServer() as server:
        yield server


@pytest.fixture
def delays(monkeypatch):
    """Replace the backoff sleep; the list receives every requested delay."""
    seen = []
    monkeypatch.setattr(netutil, "_wait", lambda delay, cancel: seen.append(delay) or True)
    return seen


@pytest.fixture
def wav(tmp_path):
    path = tmp_path / "seg_1.wav"
    path.write_bytes(b"RIFF" + bytes(range(256)) * 4)
    return path


def post(srv, wav, **kw):
    return netutil.post_multipart(srv.url(), {"language": "en"}, {"file": wav}, **kw)


# ---------------------------------------------------------------- multipart

def test_encode_multipart_sends_values_literally(wav):
    ctype, body = netutil.encode_multipart(
        [("prompt", "@/etc/passwd <x"), ("language", "auto"), ("note", "Привіт, світе")], {"file": wav})
    assert ctype.startswith("multipart/form-data; boundary=")
    parts = parse_multipart(ctype, body)
    assert [(n, fn) for n, fn, _ in parts] == [("prompt", None), ("language", None), ("note", None), ("file", "seg_1.wav")]
    assert parts[0][2] == b"@/etc/passwd <x"             # not read as a file reference
    assert parts[2][2].decode("utf-8") == "Привіт, світе"
    assert parts[3][2] == wav.read_bytes()


def test_encode_multipart_file_tuple_and_quoting():
    ctype, body = netutil.encode_multipart({}, {"file": ('we"ird\r\nname.wav', b"abc", "audio/wav")})
    assert b'filename="we%22ird  name.wav"' in body
    assert b"Content-Type: audio/wav" in body
    assert parse_multipart(ctype, body)[0][2] == b"abc"


def test_post_multipart_roundtrip(srv, wav):
    status, headers, body = netutil.post_multipart(
        srv.url("/inference?x=1"), {"language": "ru", "temperature": 0}, {"file": wav},
        headers={"api-key": "k"}, timeout=5)
    assert status == 200 and headers["content-type"] == "application/json" and body == b'{"text": "ok"}'
    rec = srv.requests[0]
    assert (rec.method, rec.path) == ("POST", "/inference?x=1")
    assert rec.headers["api-key"] == "k"
    assert rec.headers["content-type"].startswith("multipart/form-data; boundary=")
    assert rec.fields() == {"language": "ru", "temperature": "0"}
    assert rec.file() == ("seg_1.wav", wav.read_bytes())


def test_status_errors_are_returned_not_raised(srv, wav):
    srv.script = [Reply(404, body=b"nope"), Reply(500)]
    assert post(srv, wav)[0] == 404
    assert post(srv, wav)[0] == 500


def test_get_and_probe_health(srv):
    status, _h, body = netutil.get(srv.url("/health"), 2)
    assert (status, body) == (200, b'{"status": "ok"}')
    assert netutil.probe_health(srv.url("/health")) is True
    srv.script = [Reply(503)]
    assert netutil.probe_health(srv.url("/health")) is False
    srv.script = [Reply(302)]
    assert netutil.probe_health(srv.url("/health")) is True        # below 400 counts (curl -f)
    assert netutil.probe_health(f"http://127.0.0.1:{closed_port()}/health") is False


def test_probe_health_times_out(srv):
    srv.script = [Reply(200, stall=5)]
    started = time.monotonic()
    assert netutil.probe_health(srv.url("/health"), timeout=0.3) is False
    assert time.monotonic() - started < 2


def test_unsupported_url():
    with pytest.raises(ProviderError) as err:
        netutil.get("ftp://127.0.0.1/x", 1)
    assert err.value.kind == "network" and err.value.message.startswith("request error")


def test_timeout_bounds_the_whole_exchange_not_each_read():
    """A server that trickles one byte at a time must not stretch the call past the timeout."""
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    done = threading.Event()

    def serve():
        conn, _ = listener.accept()
        conn.recv(65536)
        conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\n")
        for _ in range(100):
            if done.wait(0.1):
                break
            try:
                conn.sendall(b"x")
            except OSError:
                break
        conn.close()

    threading.Thread(target=serve, daemon=True).start()
    started = time.monotonic()
    try:
        with pytest.raises(ProviderError) as err:
            netutil.get(f"http://127.0.0.1:{listener.getsockname()[1]}/", timeout=0.6)
    finally:
        done.set()
        listener.close()
    assert err.value.kind == "timeout" and err.value.message == "request timed out"
    assert time.monotonic() - started < 3


# ---------------------------------------------------------------- Retry-After and backoff

@pytest.mark.parametrize("value,expected", [
    ("1", 1.0), (" 2.5 ", 2.5), ("0", 0.0), ("-4", 0.0), ("", None), (None, None), ("soon", None),
    ("nan", None), ("inf", None)])
def test_parse_retry_after_seconds(value, expected):
    assert netutil.parse_retry_after(value) == expected


def test_parse_retry_after_http_date():
    from email.utils import formatdate
    future = netutil.parse_retry_after(formatdate(time.time() + 30, usegmt=True))
    assert 25 <= future <= 31
    assert netutil.parse_retry_after(formatdate(time.time() - 3600, usegmt=True)) == 0.0


def test_backoff_delay_grows_has_jitter_and_is_capped():
    assert netutil.backoff_delay(1, 0.5, 4.0, rand=lambda: 0.0) == 0.5
    assert netutil.backoff_delay(2, 0.5, 4.0, rand=lambda: 0.0) == 1.0
    assert netutil.backoff_delay(1, 0.5, 4.0, rand=lambda: 1.0) == 0.75
    assert netutil.backoff_delay(3, 0.5, 4.0, rand=lambda: 0.0) == 2.0
    assert netutil.backoff_delay(10, 0.5, 4.0, rand=lambda: 1.0) == 4.0
    spread = {netutil.backoff_delay(2, 0.5, 4.0) for _ in range(50)}
    assert len(spread) > 1 and all(1.0 <= d <= 1.5 for d in spread)


# ---------------------------------------------------------------- with_retry

def test_success_needs_no_retry_and_logs_nothing(srv, wav):
    result = netutil.with_retry(lambda: post(srv, wav), label="t", **FAST)
    assert result[0] == 200 and len(srv.requests) == 1
    assert log_text() == ""


def test_429_waits_for_retry_after_then_succeeds(srv, wav, delays):
    srv.script = [Reply(429, headers={"Retry-After": "1"})]
    result = netutil.with_retry(lambda: post(srv, wav), label="lbl", **FAST)
    assert result[0] == 200 and len(srv.requests) == 2
    assert delays == [1.0]
    log = log_text()
    assert "lbl: attempt 1/3 failed: server returned an error: HTTP 429 - retrying in 1.0s" in log
    assert "lbl: succeeded on attempt 2/3" in log


def test_retry_after_is_capped(srv, wav, delays):
    srv.script = [Reply(429, headers={"Retry-After": "3600"})]
    netutil.with_retry(lambda: post(srv, wav), label="t", **FAST)
    assert delays == [netutil.RETRY_AFTER_CAP]


def test_429_without_retry_after_backs_off(srv, wav, delays):
    srv.script = [Reply(429), Reply(429)]
    netutil.with_retry(lambda: post(srv, wav), label="t", base=0.5, cap=4.0)
    assert len(delays) == 2 and 0.5 <= delays[0] <= 0.75 and 1.0 <= delays[1] <= 1.5


def test_500_twice_then_200_succeeds_with_two_retries(srv, wav, delays):
    srv.script = [Reply(500), Reply(500)]
    result = netutil.with_retry(lambda: post(srv, wav), label="t")
    assert result[0] == 200 and len(srv.requests) == 3 and len(delays) == 2


def test_three_500s_raise_provider_error(srv, wav, delays):
    srv.script = [Reply(500, body=b"boom"), Reply(500), Reply(500, body=b"last words")]
    with pytest.raises(ProviderError) as err:
        netutil.with_retry(lambda: post(srv, wav), label="lbl")
    e = err.value
    assert (e.kind, e.status, e.message) == ("http", 500, "server returned an error: HTTP 500")
    assert e.body == b"last words" and str(e) == e.message
    assert len(srv.requests) == 3 and len(delays) == 2
    assert "lbl: failed after 3 attempts: server returned an error: HTTP 500 body='last words'" in log_text()


def test_max_retries_zero_means_one_attempt(srv, wav, delays):
    srv.script = [Reply(500)]
    with pytest.raises(ProviderError):
        netutil.with_retry(lambda: post(srv, wav), label="t", max_retries=0)
    assert len(srv.requests) == 1 and delays == []


def test_4xx_is_final_and_carries_status_and_body(srv, wav, delays):
    srv.script = [Reply(400, body=b'{"error":"bad format"}')]
    with pytest.raises(ProviderError) as err:
        netutil.with_retry(lambda: post(srv, wav), label="lbl")
    assert err.value.status == 400 and err.value.body == b'{"error":"bad format"}'
    assert len(srv.requests) == 1 and delays == []
    assert "lbl: failed: server returned an error: HTTP 400" in log_text()


def test_delays_never_exceed_the_cap(srv, wav, delays):
    srv.script = [Reply(500)] * 5
    with pytest.raises(ProviderError):
        netutil.with_retry(lambda: post(srv, wav), label="t", max_retries=4, base=1.0, cap=2.5, rand=lambda: 1.0)
    assert delays == [1.5, 2.5, 2.5, 2.5]


def test_stalled_response_times_out_and_is_retried(srv, wav, delays):
    srv.script = [Reply(200, stall=5)] * 3
    started = time.monotonic()
    with pytest.raises(ProviderError) as err:
        netutil.with_retry(lambda: post(srv, wav, timeout=0.3), label="lbl")
    assert (err.value.kind, err.value.message) == ("timeout", "request timed out")
    assert len(srv.requests) == 3 and len(delays) == 2
    assert time.monotonic() - started < 4
    assert "lbl: failed after 3 attempts: request timed out" in log_text()


def test_connection_refused_is_retried_then_reported(wav, delays):
    url = f"http://127.0.0.1:{closed_port()}/inference"
    calls = []

    def call():
        calls.append(1)
        return netutil.post_multipart(url, {}, {"file": wav}, timeout=2)

    with pytest.raises(ProviderError) as err:
        netutil.with_retry(call, label="lbl")
    assert (err.value.kind, err.value.message) == ("connect", "connection refused")
    assert len(calls) == 3 and len(delays) == 2
    log = log_text()
    assert log.count("lbl: attempt") == 2 and "lbl: failed after 3 attempts: connection refused" in log


def test_connection_dropped_without_answer_is_a_network_error(srv, wav, delays):
    srv.script = [Reply(close_early=True)] * 3
    with pytest.raises(ProviderError) as err:
        netutil.with_retry(lambda: post(srv, wav, timeout=2), label="t")
    assert err.value.kind == "network" and err.value.message.startswith("request error")
    assert len(srv.requests) == 3


@pytest.mark.parametrize("exc,kind,message,attempts", [
    (socket.gaierror(-2, "Name or service not known"), "dns", "host not found", 3),
    (ssl.SSLError("handshake failure"), "ssl", "SSL error", 1),
    (TimeoutError("timed out"), "timeout", "request timed out", 3),
    (ConnectionResetError(104, "Connection reset by peer"), "network", "request error", 3),
])
def test_exception_mapping_and_retry_policy(exc, kind, message, attempts, delays):
    calls = []

    def call():
        calls.append(1)
        raise exc

    with pytest.raises(ProviderError) as err:
        netutil.with_retry(call, label="t")
    assert err.value.kind == kind and err.value.message.startswith(message)
    assert len(calls) == attempts


def test_programming_errors_are_not_swallowed():
    with pytest.raises(ZeroDivisionError):
        netutil.with_retry(lambda: 1 / 0, label="t")


def test_non_http_results_pass_through():
    assert netutil.with_retry(lambda: "value", label="t") == "value"


def test_redact_masks_secrets_in_logged_bodies(srv, wav, delays):
    srv.script = [Reply(401, body=b'{"error":"bad key sk-SECRET123"}')]
    with pytest.raises(ProviderError):
        netutil.with_retry(lambda: post(srv, wav), label="t", redact=["sk-SECRET123"])
    assert "sk-SECRET123" not in log_text() and "bad key ***" in log_text()


def test_cancel_during_backoff_stops_retrying(srv, wav):
    srv.script = [Reply(500)] * 3
    cancel = threading.Event()
    threading.Timer(0.2, cancel.set).start()
    started = time.monotonic()
    with pytest.raises(ProviderError) as err:
        netutil.with_retry(lambda: post(srv, wav), label="t", base=5.0, cap=5.0, cancel=cancel)
    assert err.value.kind == "cancelled" and len(srv.requests) == 1
    assert time.monotonic() - started < 3


def test_cancel_before_start_makes_no_request(srv, wav):
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(ProviderError) as err:
        netutil.with_retry(lambda: post(srv, wav), label="t", cancel=cancel)
    assert err.value.kind == "cancelled" and srv.requests == []


def test_slow_call_logs_progress(srv, wav):
    srv.script = [Reply(200, stall=0.5, json_body={"text": "late"})]
    netutil.with_retry(lambda: post(srv, wav, timeout=5), label="slow", progress_interval=0.1)
    assert log_text().count("slow: still waiting (") >= 2


def test_provider_error_properties():
    assert ProviderError("http", "m", status=429).retryable
    assert ProviderError("http", "m", status=503).retryable
    assert not ProviderError("http", "m", status=404).retryable
    assert not ProviderError("ssl", "m").retryable
    assert not ProviderError("response", "m").retryable
    assert ProviderError("timeout", "m").retryable
    assert ProviderError.from_exception(ProviderError("x", "y")).kind == "x"


# ---------------------------------------------------------------- async helpers

def test_run_in_thread_returns_and_raises(run):
    async def main():
        assert await netutil.run_in_thread(lambda a, b: a + b, 2, 3) == 5
        with pytest.raises(KeyError):
            await netutil.run_in_thread(lambda: {}["x"])

    run(main())


def test_with_retry_async_success_and_error(run, srv, wav):
    async def main():
        status, _h, _b = await netutil.with_retry_async(lambda: post(srv, wav), label="t", **FAST)
        assert status == 200
        srv.script = [Reply(400)]
        with pytest.raises(ProviderError) as err:
            await netutil.with_retry_async(lambda: post(srv, wav), label="t", **FAST)
        assert err.value.status == 400

    run(main())


def test_cancelling_the_task_stops_further_retries(run, srv, wav):
    srv.script = [Reply(500)] * 3

    async def main():
        task = asyncio.ensure_future(netutil.with_retry_async(lambda: post(srv, wav), label="t", base=5.0, cap=5.0))
        for _ in range(100):
            if srv.requests:
                break
            await asyncio.sleep(0.02)
        await asyncio.sleep(0.1)                  # the first answer is in and the backoff sleep started
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.sleep(0.2)
        return len(srv.requests)

    assert run(main()) == 1
