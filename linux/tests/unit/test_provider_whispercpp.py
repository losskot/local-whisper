"""WhisperCppProvider (SPEC 6.2) against a stdlib mock server on loopback."""

import asyncio
import time

import pytest

from localwhisper import netutil, paths
from localwhisper import providers
from localwhisper.netutil import ProviderError
from localwhisper.providers import Result, WhisperCppProvider
from localwhisper.wavutil import write_wav
from tests.unit.mockhttp import MockServer, Reply, closed_port

FAST = {"base": 0.01, "cap": 0.05}
VERBOSE = {"text": "Hello\nworld.", "language": "english",
           "segments": [{"id": 0, "text": " Hello wor"}, {"id": 1, "text": "ld. How are"}, {"id": 2, "text": " you?"}]}


def log_text():
    try:
        return paths.log_file().read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""


@pytest.fixture
def srv():
    with MockServer(default=Reply(200, json_body=VERBOSE)) as server:
        yield server


@pytest.fixture
def wav(tmp_path):
    path = tmp_path / "seg_1.wav"
    write_wav(path, [100, -100] * 8000)
    return path


def provider(srv, **kw):
    kw.setdefault("retry", FAST)
    return WhisperCppProvider(srv.url(), **kw)


# ---------------------------------------------------------------- request

def test_request_fields(run, srv, wav):
    result = run(provider(srv).transcribe(wav, "en", "", 5))
    assert isinstance(result, Result)
    rec = srv.requests[0]
    assert (rec.method, rec.path) == ("POST", "/inference")
    assert rec.fields() == {"response_format": "verbose_json", "language": "en", "temperature": "0"}
    assert "prompt" not in rec.fields()
    assert rec.file() == ("seg_1.wav", wav.read_bytes())


@pytest.mark.parametrize("lang,sent", [("auto", "auto"), ("ru", "ru"), ("uk", "uk"), (None, "auto"), ("", "auto")])
def test_language_is_always_sent(run, srv, wav, lang, sent):
    run(provider(srv).transcribe(wav, lang, "", 5))
    assert srv.requests[0].fields()["language"] == sent


def test_prompt_only_when_non_empty_and_literal(run, srv, wav):
    run(provider(srv).transcribe(wav, "en", "@/etc/hostname <x and Привіт, світе", 5))
    assert srv.requests[0].fields()["prompt"] == "@/etc/hostname <x and Привіт, світе"
    assert srv.requests[0].file() == ("seg_1.wav", wav.read_bytes())      # `@` did not attach anything
    run(provider(srv).transcribe(wav, "en", None, 5))
    assert "prompt" not in srv.requests[1].fields()


def test_form_fields_order_matches_the_mac():
    p = WhisperCppProvider("http://127.0.0.1:1/inference")
    assert p.form_fields("auto", "p") == [("response_format", "verbose_json"), ("language", "auto"),
                                          ("temperature", "0"), ("prompt", "p")]


# ---------------------------------------------------------------- response

def test_segments_are_joined_without_a_separator(run, srv, wav):
    result = run(provider(srv).transcribe(wav, "en", "", 5))
    assert result == Result(" Hello world. How are you?", "en")          # raw: the leading space stays


def test_language_names_become_iso_codes(run, srv, wav):
    for name, code in (("russian", "ru"), ("ukrainian", "uk"), ("English", "en"), ("klingon", "klingon")):
        srv.script = [Reply(200, json_body={"text": "x", "language": name})]
        assert run(provider(srv).transcribe(wav, "auto", "", 5)).lang == code
    srv.script = [Reply(200, json_body={"text": "x"})]
    assert run(provider(srv).transcribe(wav, "auto", "", 5)) == Result("x", None)


def test_text_field_used_when_segments_are_missing_or_unusable(run, srv, wav):
    srv.script = [Reply(200, json_body={"text": "a\nb\r\nc"}),
                  Reply(200, json_body={"text": "ab", "segments": []}),
                  Reply(200, json_body={"text": "keep", "segments": [{"id": 1}, "x"]})]
    assert [run(provider(srv).transcribe(wav, "en", "", 5)).text for _ in range(3)] == ["abc", "ab", "keep"]


@pytest.mark.parametrize("body", [
    b'{"segments": []}', b'{"text": 5}', b'{"text": null}', b"[]", b'"text"', b"not json", b"", b"\xff\xfe",
    b"<html>502</html>"])
def test_unexpected_response(run, srv, wav, body):
    srv.script = [Reply(200, body=body)]
    with pytest.raises(ProviderError) as err:
        run(provider(srv).transcribe(wav, "en", "", 5))
    assert (err.value.kind, err.value.message) == ("response", "unexpected server response")
    assert len(srv.requests) == 1                                        # a bad answer is final, not retried
    assert "api(lan): unexpected response:" in log_text()


def test_empty_text_is_returned_not_filtered(run, srv, wav):
    srv.script = [Reply(200, json_body={"text": "", "language": "english", "segments": []})]
    assert run(provider(srv).transcribe(wav, "en", "", 5)) == Result("", "en")


# ---------------------------------------------------------------- retries and errors

def test_429_with_retry_after_is_retried_then_succeeds(run, srv, wav):
    srv.script = [Reply(429, headers={"Retry-After": "1"})]
    started = time.monotonic()
    result = run(provider(srv).transcribe(wav, "en", "", 5))
    assert result.text == " Hello world. How are you?"
    assert len(srv.requests) == 2
    assert 0.9 <= time.monotonic() - started < 3                          # the server's one second was honoured
    assert "api(lan): attempt 1/3 failed: server returned an error: HTTP 429 - retrying in 1.0s" in log_text()


def test_500_twice_then_200_succeeds_after_two_retries(run, srv, wav):
    srv.script = [Reply(500), Reply(503)]
    assert run(provider(srv).transcribe(wav, "en", "", 5)).lang == "en"
    assert len(srv.requests) == 3
    log = log_text()
    assert log.count("api(lan): attempt") == 2 and "api(lan): succeeded on attempt 3/3" in log


def test_three_500s_raise_provider_error(run, srv, wav):
    srv.script = [Reply(500)] * 3
    with pytest.raises(ProviderError) as err:
        run(provider(srv).transcribe(wav, "en", "", 5))
    assert (err.value.kind, err.value.status, err.value.message) == ("http", 500, "server returned an error: HTTP 500")
    assert len(srv.requests) == 3
    assert "api(lan): failed after 3 attempts: server returned an error: HTTP 500" in log_text()


def test_stalled_response_raises_request_timed_out(run, srv, wav):
    srv.script = [Reply(200, stall=5)] * 3
    started = time.monotonic()
    with pytest.raises(ProviderError) as err:
        run(provider(srv).transcribe(wav, "en", "", 0.3))
    assert err.value.message == "request timed out" and err.value.kind == "timeout"
    assert time.monotonic() - started < 4
    assert "api(lan): failed after 3 attempts: request timed out" in log_text()


def test_closed_port_gives_connection_refused(run, wav):
    p = WhisperCppProvider(f"http://127.0.0.1:{closed_port()}/inference", retry=FAST)
    with pytest.raises(ProviderError) as err:
        run(p.transcribe(wav, "en", "", 5))
    assert (err.value.kind, err.value.message) == ("connect", "connection refused")
    assert "api(lan): failed after 3 attempts: connection refused" in log_text()


def test_missing_wav_is_a_programming_error_not_a_provider_failure(run, srv, tmp_path):
    with pytest.raises(FileNotFoundError):
        run(provider(srv).transcribe(tmp_path / "nope.wav", "en", "", 5))
    assert srv.requests == []


def test_label_override_appears_in_every_log_line(run, srv, wav):
    srv.script = [Reply(500), Reply(500), Reply(500)]
    with pytest.raises(ProviderError):
        run(WhisperCppProvider(srv.url(), retry=FAST).transcribe(wav, "en", "", 5, label="pipeline: gen 3 seg 2"))
    lines = [l for l in log_text().splitlines() if "failed" in l]
    assert len(lines) == 3 and all("pipeline: gen 3 seg 2:" in l for l in lines)


def test_cancelling_a_transcription_stops_its_retries(run, srv, wav):
    srv.script = [Reply(500)] * 3

    async def main():
        task = asyncio.ensure_future(WhisperCppProvider(srv.url(), retry={"base": 5.0, "cap": 5.0}).transcribe(wav, "en", "", 5))
        for _ in range(100):
            if srv.requests:
                break
            await asyncio.sleep(0.02)
        await asyncio.sleep(0.1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.sleep(0.2)

    run(main())
    assert len(srv.requests) == 1


# ---------------------------------------------------------------- health probe

def test_probe_uses_the_health_url_of_the_origin(run, srv):
    assert run(provider(srv).probe()) is True
    assert (srv.requests[0].method, srv.requests[0].path) == ("GET", "/health")


def test_probe_explicit_health_url_and_failures(run, srv):
    srv.script = [Reply(503)]
    assert run(WhisperCppProvider(srv.url(), srv.url("/other-health")).probe()) is False
    assert srv.requests[0].path == "/other-health"
    assert "health probe failed: " + srv.url("/other-health") in log_text()
    assert run(WhisperCppProvider(f"http://127.0.0.1:{closed_port()}/inference").probe()) is False


def test_probe_gives_up_after_its_timeout(run, srv):
    srv.script = [Reply(200, stall=5)]
    started = time.monotonic()
    assert run(provider(srv).probe(0.3)) is False
    assert time.monotonic() - started < 2
    assert len(srv.requests) == 1                                          # the probe is a single attempt


# ---------------------------------------------------------------- URLs and factories

def test_health_url_derivation():
    assert providers.health_url_for("http://127.0.0.1:8003/inference") == "http://127.0.0.1:8003/health"
    assert providers.health_url_for("https://example.org/a/b/inference?x=1") == "https://example.org/health"
    assert providers.origin_of("http://h:1/p") == "http://h:1"
    assert WhisperCppProvider("http://h:9/inference").health_url == "http://h:9/health"


def test_provider_from_spec():
    p = providers.provider_from_spec("whispercpp:http://127.0.0.1:8003/inference")
    assert isinstance(p, WhisperCppProvider)
    assert (p.url, p.health_url, p.name) == ("http://127.0.0.1:8003/inference", "http://127.0.0.1:8003/health", "lan")
    assert providers.provider_from_spec("whispercpp:http://127.0.0.1:9/inference", name="x").name == "x"


@pytest.mark.parametrize("spec", ["", None, "whispercpp", "whispercpp:", "whispercpp:127.0.0.1:8003", "whispercpp:file:///x",
                                  "openai:http://127.0.0.1/x", "http://127.0.0.1:8003/inference", "whispercpp:http://"])
def test_provider_from_spec_rejects(spec):
    with pytest.raises(ValueError):
        providers.provider_from_spec(spec)


def test_make_provider_from_api_json_entry():
    p = providers.make_provider({"kind": "whispercpp", "url": "http://127.0.0.1:8002/inference",
                                 "health_url": "http://127.0.0.1:8002/ping"})
    assert (p.url, p.health_url) == ("http://127.0.0.1:8002/inference", "http://127.0.0.1:8002/ping")
    for bad in ({"kind": "nope", "url": "x"}, {}, None):
        with pytest.raises(ValueError):
            providers.make_provider(bad)


def test_default_provider_class_is_always_available_and_probes_true(run):
    assert run(providers.Provider().probe()) is True
    with pytest.raises(NotImplementedError):
        run(providers.Provider().transcribe("x.wav", "en", "", 1))


def test_retry_settings_default_to_the_spec():
    assert (netutil.MAX_RETRIES, netutil.RETRY_CAP, netutil.RETRY_AFTER_CAP) == (2, 4.0, 10.0)
    assert providers.SEGMENT_TIMEOUT == 60 and providers.HEALTH_TIMEOUT == 2
