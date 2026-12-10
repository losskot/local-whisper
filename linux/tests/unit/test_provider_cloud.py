"""Azure and OpenAI-style providers (SPEC 6.3, 6.5; PLAN T4b) against a mock server on loopback.

Every key below is a made-up string; nothing here talks to Azure, OpenAI or any host but
127.0.0.1. The Azure endpoint check lives in config.read_azure_config, so the provider tests
build AzureProvider directly with the mock server's origin.
"""

import json
import traceback
from pathlib import Path

import pytest

from localwhisper import config, netutil, paths, providers
from localwhisper.config import AzureConfig, read_azure_config
from localwhisper.netutil import ProviderError
from localwhisper.providers import (AzureProvider, OpenAIProvider, Result, WhisperCppProvider,
                                    load_azure_provider, load_providers, make_provider)
from localwhisper.wavutil import write_wav
from tests.unit.mockhttp import MockServer, Reply

FAST = {"base": 0.01, "cap": 0.05}
KEY = "fakeKey-0123_ABCxyz"
DEPLOYMENT = "my-whisper.1"
INVALID_LINE = "azure: invalid azure.json - skipping cloud fallback"
ANSWER = {"text": "Hello world.", "language": "english"}
VERBOSE = {"text": "Hello\nworld.", "language": "russian",
           "segments": [{"id": 0, "text": " Hello wor"}, {"id": 1, "text": "ld. How are"}, {"id": 2, "text": " you?"}]}


def log_text():
    try:
        return paths.log_file().read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""


def put(lw_dirs, name, text):
    (lw_dirs.home / name).write_text(text, encoding="utf-8")


def error_texts(exc):
    """Every textual rendering of an exception a caller might log or display."""
    return [str(exc), repr(exc), "".join(traceback.format_exception(exc)), str(exc.args),
            exc.message, exc.body.decode("utf-8", "replace")]


@pytest.fixture
def srv():
    with MockServer(default=Reply(200, json_body=ANSWER)) as server:
        yield server


@pytest.fixture
def wav(tmp_path):
    path = tmp_path / "seg_1.wav"
    write_wav(path, [100, -100] * 8000)
    return path


def azure(srv, **kw):
    kw.setdefault("retry", FAST)
    return AzureProvider(srv.origin, DEPLOYMENT, KEY, **kw)


def openai(srv, **kw):
    kw.setdefault("retry", FAST)
    return OpenAIProvider(srv.url("/v1/audio/transcriptions"), **kw)


@pytest.fixture
def key_file(lw_dirs):
    path = lw_dirs.user_home / "openai.key"
    path.write_text(KEY + "\n", encoding="utf-8")
    path.chmod(0o600)
    return "~/openai.key"


# ================================================================ read_azure_config (SPEC 6.3)

GOOD = {"endpoint": "https://res-1.openai.azure.com", "deployment": DEPLOYMENT, "apiKey": KEY}


def write_azure(lw_dirs, **overrides):
    cfg = dict(GOOD, **overrides)
    put(lw_dirs, "azure.json", json.dumps({k: v for k, v in cfg.items() if v is not None}))


def test_valid_azure_json_is_read(lw_dirs):
    write_azure(lw_dirs)
    cfg = read_azure_config()
    assert cfg == GOOD and isinstance(cfg, AzureConfig)
    assert INVALID_LINE not in log_text()


@pytest.mark.parametrize("endpoint,expected", [
    ("https://res-1.openai.azure.com", "https://res-1.openai.azure.com"),
    ("https://res-1.openai.azure.com/", "https://res-1.openai.azure.com"),
    ("https://a.b-c.cognitiveservices.azure.com/", "https://a.b-c.cognitiveservices.azure.com"),
    ("https://UPPER9.cognitiveservices.azure.com", "https://UPPER9.cognitiveservices.azure.com"),
])
def test_valid_endpoints_lose_their_trailing_slash(lw_dirs, endpoint, expected):
    write_azure(lw_dirs, endpoint=endpoint)
    assert read_azure_config()["endpoint"] == expected


@pytest.mark.parametrize("overrides", [
    {"endpoint": "https://evil.example.com"},
    {"endpoint": "https://res.openai.azure.com.evil.com"},
    {"endpoint": "https://evilopenai.azure.com.example.org"},
    {"endpoint": "http://res.openai.azure.com"},                 # not https
    {"endpoint": "https://openai.azure.com"},                    # no resource label
    {"endpoint": "https://res.openai.azure.com//"},
    {"endpoint": "https://res.openai.azure.com/openai"},         # a path
    {"endpoint": "https://res.openai.azure.com:8443"},           # a port
    {"endpoint": "https://user@res.openai.azure.com"},
    {"endpoint": "https://res one.openai.azure.com"},
    {"endpoint": "https://rés.openai.azure.com"},           # non-ASCII letter: Lua %w is ASCII only
    {"endpoint": "https://res.openai.azure.com\n"},
    {"endpoint": 5},
    {"endpoint": None},                                          # key absent
    {"deployment": "my deployment"},                             # a space
    {"deployment": "a/b"},
    {"deployment": ""},
    {"deployment": 7},
    {"deployment": "dép"},
    {"apiKey": "key with space"},
    {"apiKey": "key+plus"},
    {"apiKey": "key=="},
    {"apiKey": "kéy"},
    {"apiKey": "٣٣"},                                  # Arabic-Indic digits: str.isalnum is true, Lua %w is not
    {"apiKey": ""},
    {"apiKey": 123},
    {"apiKey": None},
])
def test_invalid_azure_json_is_rejected_with_the_spec_log_line(lw_dirs, overrides):
    write_azure(lw_dirs, **overrides)
    assert read_azure_config() is None
    lines = log_text().splitlines()
    assert len(lines) == 1 and lines[0].endswith("] " + INVALID_LINE)


@pytest.mark.parametrize("content", ["", "{broken", "[]", "null", '"text"', "5", json.dumps([GOOD]), "\xff"])
def test_unparseable_azure_json_is_rejected(lw_dirs, content):
    put(lw_dirs, "azure.json", content)
    assert read_azure_config() is None
    assert INVALID_LINE in log_text()


def test_non_utf8_azure_json_is_rejected(lw_dirs):
    (lw_dirs.home / "azure.json").write_bytes(b'{"apiKey": "\xff\xfe"}')
    assert read_azure_config() is None
    assert INVALID_LINE in log_text()


def test_unreadable_azure_json_is_rejected(lw_dirs):
    (lw_dirs.home / "azure.json").mkdir()                        # reading a directory fails with an OSError
    assert read_azure_config() is None
    assert INVALID_LINE in log_text()


def test_absent_azure_json_means_no_azure_and_no_log(lw_dirs):
    assert read_azure_config() is None
    assert log_text() == ""


def test_rejected_file_never_reaches_the_log(lw_dirs):
    write_azure(lw_dirs, apiKey="secret key with space", endpoint="https://evil.example.com")
    read_azure_config()
    assert "secret" not in log_text() and "evil" not in log_text()


def test_extra_keys_are_ignored_and_the_key_is_masked_in_repr(lw_dirs):
    put(lw_dirs, "azure.json", json.dumps(dict(GOOD, note="x", region="y")))
    cfg = read_azure_config()
    assert sorted(cfg) == ["apiKey", "deployment", "endpoint"]
    assert KEY not in repr(cfg) and KEY not in str(cfg) and KEY not in f"{cfg}"
    assert cfg["apiKey"] == KEY


def test_azure_file_is_read_fresh_each_time(lw_dirs):
    write_azure(lw_dirs)
    assert read_azure_config()["deployment"] == DEPLOYMENT
    write_azure(lw_dirs, deployment="other")
    assert read_azure_config()["deployment"] == "other"
    write_azure(lw_dirs, deployment="bad one")
    assert read_azure_config() is None


def test_invalid_azure_json_means_azure_is_not_configured(lw_dirs):
    write_azure(lw_dirs, deployment="has a space")
    assert load_azure_provider() is None
    assert INVALID_LINE in log_text()


def test_load_azure_provider_builds_from_the_file(lw_dirs):
    write_azure(lw_dirs, endpoint="https://res-1.openai.azure.com/")
    provider = load_azure_provider(retry=FAST)
    assert isinstance(provider, AzureProvider) and provider.name == "azure"
    assert provider.url == ("https://res-1.openai.azure.com/openai/deployments/my-whisper.1"
                            "/audio/transcriptions?api-version=2025-04-01-preview")
    assert KEY not in repr(provider)
    assert provider.retry == FAST


# ================================================================ AzureProvider

def test_azure_request_matches_the_spec(run, srv, wav):
    result = run(azure(srv).transcribe(wav, "ru", "", 5))
    assert result == Result("Hello world.", "en")
    rec = srv.requests[0]
    assert rec.method == "POST"
    assert rec.path == "/openai/deployments/my-whisper.1/audio/transcriptions?api-version=2025-04-01-preview"
    assert rec.headers["api-key"] == KEY
    assert "authorization" not in rec.headers
    assert rec.headers["content-type"].startswith("multipart/form-data; boundary=")
    assert rec.fields() == {"response_format": "json", "model": DEPLOYMENT, "language": "ru"}
    assert rec.file() == ("seg_1.wav", wav.read_bytes())


def test_azure_url_property_and_trailing_slash():
    provider = AzureProvider("https://x.openai.azure.com/", "d", KEY)
    assert provider.url == "https://x.openai.azure.com/openai/deployments/d/audio/transcriptions?api-version=2025-04-01-preview"
    assert providers.AZURE_API_VERSION == "2025-04-01-preview"


@pytest.mark.parametrize("lang", ["auto", None, ""])
def test_azure_omits_language_for_auto(run, srv, wav, lang):
    run(azure(srv).transcribe(wav, lang, "", 5))
    assert "language" not in srv.requests[0].fields()


@pytest.mark.parametrize("lang", ["en", "ru", "uk"])
def test_azure_sends_a_fixed_language(run, srv, wav, lang):
    run(azure(srv).transcribe(wav, lang, "", 5))
    assert srv.requests[0].fields()["language"] == lang


def test_azure_prompt_only_when_non_empty_and_literal(run, srv, wav):
    run(azure(srv).transcribe(wav, "en", "@/etc/hostname <x Привіт", 5))
    assert srv.requests[0].fields()["prompt"] == "@/etc/hostname <x Привіт"
    assert srv.requests[0].file() == ("seg_1.wav", wav.read_bytes())
    run(azure(srv).transcribe(wav, "en", "", 5))
    assert "prompt" not in srv.requests[1].fields()


def test_azure_sends_no_temperature(run, srv, wav):
    run(azure(srv).transcribe(wav, "en", "p", 5))
    assert "temperature" not in srv.requests[0].fields()


def test_azure_timeouts_are_60_total_and_3_connect(run, srv, wav, monkeypatch):
    seen = {}
    real = netutil.post_multipart

    def spy(*args, **kwargs):
        seen.update(kwargs)
        return real(*args, **kwargs)

    monkeypatch.setattr(netutil, "post_multipart", spy)
    run(azure(srv).transcribe(wav, "en", ""))
    assert (seen["timeout"], seen["connect_timeout"]) == (60.0, 3.0)


def test_azure_text_is_taken_as_sent_and_language_normalised(run, srv, wav):
    srv.script = [Reply(200, json_body={"text": " Привіт\nсвіте ", "language": "ukrainian"}),
                  Reply(200, json_body={"text": "x"}),
                  Reply(200, json_body={"text": "whole", "segments": [{"text": "part"}]}),
                  Reply(200, json_body={"text": "", "language": 5})]
    results = [run(azure(srv).transcribe(wav, "auto", "", 5)) for _ in range(4)]
    assert results == [Result(" Привіт\nсвіте ", "uk"), Result("x", None), Result("whole", None), Result("", None)]


@pytest.mark.parametrize("body", [b'{"segments": []}', b'{"text": 5}', b"[]", b"not json", b"", b"\xff\xfe", b"<html>"])
def test_azure_unexpected_response(run, srv, wav, body):
    srv.script = [Reply(200, body=body)]
    with pytest.raises(ProviderError) as err:
        run(azure(srv).transcribe(wav, "en", "", 5))
    assert (err.value.kind, err.value.message) == ("response", "unexpected Azure transcription response")
    assert len(srv.requests) == 1
    assert "api(azure): unexpected response:" in log_text()


def test_azure_retries_429_and_5xx_through_the_shared_helper(run, srv, wav):
    srv.script = [Reply(429, headers={"Retry-After": "0"}), Reply(503)]
    assert run(azure(srv).transcribe(wav, "en", "", 5)).text == "Hello world."
    assert len(srv.requests) == 3
    log = log_text()
    assert "api(azure): attempt 1/3 failed: server returned an error: HTTP 429 - retrying in 0.0s" in log
    assert "api(azure): attempt 2/3 failed: server returned an error: HTTP 503" in log
    assert "api(azure): succeeded on attempt 3/3" in log


def test_azure_three_500s_raise_and_log_with_the_label(run, srv, wav):
    srv.script = [Reply(500)] * 3
    with pytest.raises(ProviderError) as err:
        run(azure(srv).transcribe(wav, "en", "", 5, label="pipeline: gen 4 seg 1"))
    assert (err.value.kind, err.value.status) == ("http", 500)
    assert len(srv.requests) == 3
    assert "pipeline: gen 4 seg 1: failed after 3 attempts: server returned an error: HTTP 500" in log_text()


@pytest.mark.parametrize("status", [400, 401, 403, 404])
def test_azure_4xx_is_final(run, srv, wav, status):
    srv.script = [Reply(status)]
    with pytest.raises(ProviderError) as err:
        run(azure(srv).transcribe(wav, "en", "", 5))
    assert err.value.status == status and err.value.message == f"server returned an error: HTTP {status}"
    assert len(srv.requests) == 1


def test_azure_probe_needs_no_network(run, srv):
    assert run(azure(srv).probe()) is True
    assert srv.requests == []


@pytest.mark.parametrize("key", ["", "bad key", "k\nx", "k\r\nInjected: 1", "kéy", None, 5])
def test_azure_rejects_an_unusable_key_without_echoing_it(key):
    with pytest.raises(ValueError) as err:
        AzureProvider("https://x.openai.azure.com", "d", key)
    assert "invalid API key" in str(err.value)
    if isinstance(key, str) and key:
        assert key not in str(err.value) and key not in repr(err.value)


# ---------------------------------------------------------------- the key stays out of every sink

def test_azure_key_never_reaches_logs_errors_argv_or_reprs(run, srv, wav):
    echo = json.dumps({"error": f"invalid subscription key {KEY}"}).encode()
    srv.script = [Reply(401, body=echo),                           # final 4xx
                  Reply(500, body=echo), Reply(502, body=echo), Reply(503, body=echo),   # retried, then raised
                  Reply(200, body=b"<html>" + KEY.encode() + b"</html>")]                # unusable answer
    provider = azure(srv)
    raised = []
    for _ in range(3):
        with pytest.raises(ProviderError) as err:
            run(provider.transcribe(wav, "en", "", 5))
        raised.append(err.value)
    assert [e.status for e in raised[:2]] == [401, 503] and raised[2].kind == "response"
    assert all(rec.headers["api-key"] == KEY for rec in srv.requests)   # it was sent, in a header only
    assert KEY not in log_text()
    assert "***" in log_text()                                          # the masked body is what was logged
    for exc in raised:
        for text in error_texts(exc):
            assert KEY not in text
    assert KEY not in repr(provider) and KEY not in provider.url
    assert KEY.encode() not in Path("/proc/self/cmdline").read_bytes()


def test_azure_key_in_a_successful_answer_is_not_logged(run, srv, wav):
    srv.script = [Reply(500, body=KEY.encode()), Reply(200, json_body=ANSWER)]
    run(azure(srv).transcribe(wav, "en", "", 5))
    assert KEY not in log_text()


# ================================================================ OpenAIProvider

def test_openai_request_matches_the_spec(run, srv, wav, key_file):
    srv.default = Reply(200, json_body=VERBOSE)
    result = run(openai(srv, api_key_file=key_file, model="whisper-large").transcribe(wav, "ru", "", 5))
    assert result == Result(" Hello world. How are you?", "ru")
    rec = srv.requests[0]
    assert (rec.method, rec.path) == ("POST", "/v1/audio/transcriptions")
    assert rec.headers["authorization"] == f"Bearer {KEY}"
    assert "api-key" not in rec.headers
    assert rec.fields() == {"model": "whisper-large", "response_format": "verbose_json",
                            "temperature": "0", "language": "ru"}
    assert rec.file() == ("seg_1.wav", wav.read_bytes())


def test_openai_default_model_and_no_auth_without_a_key_file(run, srv, wav):
    run(openai(srv).transcribe(wav, "en", "", 5))
    rec = srv.requests[0]
    assert rec.fields()["model"] == "whisper-1"
    assert "authorization" not in rec.headers


@pytest.mark.parametrize("lang", ["auto", None, ""])
def test_openai_omits_language_for_auto(run, srv, wav, lang):
    run(openai(srv).transcribe(wav, lang, "", 5))
    assert "language" not in srv.requests[0].fields()


def test_openai_prompt_only_when_non_empty_and_literal(run, srv, wav):
    run(openai(srv).transcribe(wav, "en", "@x <y Привіт", 5))
    assert srv.requests[0].fields()["prompt"] == "@x <y Привіт"
    run(openai(srv).transcribe(wav, "en", "", 5))
    assert "prompt" not in srv.requests[1].fields()


def test_openai_key_is_read_at_every_call_and_stripped(run, srv, wav, lw_dirs, key_file):
    provider = openai(srv, api_key_file=key_file)
    run(provider.transcribe(wav, "en", "", 5))
    (lw_dirs.user_home / "openai.key").write_text("  rotated-key  \n\n")
    run(provider.transcribe(wav, "en", "", 5))
    assert [r.headers["authorization"] for r in srv.requests] == [f"Bearer {KEY}", "Bearer rotated-key"]


def test_openai_absolute_key_file_path(run, srv, wav, tmp_path):
    path = tmp_path / "k"
    path.write_text(KEY)
    run(openai(srv, api_key_file=str(path)).transcribe(wav, "en", "", 5))
    assert srv.requests[0].headers["authorization"] == f"Bearer {KEY}"


@pytest.mark.parametrize("content", [None, b"", b"  \n", b"two words", b"line1\nline2", b"k\xffy", b"tab\there"])
def test_openai_unusable_key_file_fails_the_call_and_sends_nothing(run, srv, wav, lw_dirs, content):
    path = lw_dirs.user_home / "bad.key"
    if content is not None:
        path.write_bytes(content)
    with pytest.raises(ProviderError) as err:
        run(openai(srv, api_key_file="~/bad.key").transcribe(wav, "en", "", 5))
    assert (err.value.kind, err.value.message) == ("config", "cannot read API key file")
    assert not err.value.retryable
    assert srv.requests == []
    log = log_text()
    assert "api(openai): cannot read api_key_file" in log and "two words" not in log and "line2" not in log


def test_openai_400_to_verbose_json_retries_once_with_json(run, srv, wav, key_file):
    srv.script = [Reply(400, body=b'{"error": "response_format verbose_json is not supported"}'),
                  Reply(200, json_body={"text": "Plain answer.", "language": "ukrainian"})]
    result = run(openai(srv, api_key_file=key_file).transcribe(wav, "auto", "p", 5))
    assert result == Result("Plain answer.", "uk")
    assert [r.fields()["response_format"] for r in srv.requests] == ["verbose_json", "json"]
    assert [r.headers["authorization"] for r in srv.requests] == [f"Bearer {KEY}"] * 2
    first, second = (r.fields() for r in srv.requests)
    assert {k: v for k, v in first.items() if k != "response_format"} == {k: v for k, v in second.items() if k != "response_format"}
    assert "api(openai): server rejected verbose_json - retrying with json" in log_text()


def test_openai_fallback_happens_once_per_call(run, srv, wav):
    srv.script = [Reply(400), Reply(400)]
    with pytest.raises(ProviderError) as err:
        run(openai(srv).transcribe(wav, "en", "", 5))
    assert err.value.status == 400
    assert [r.fields()["response_format"] for r in srv.requests] == ["verbose_json", "json"]


@pytest.mark.parametrize("status", [401, 403, 404, 422])
def test_openai_other_4xx_is_final_without_fallback(run, srv, wav, status):
    srv.script = [Reply(status)]
    with pytest.raises(ProviderError) as err:
        run(openai(srv).transcribe(wav, "en", "", 5))
    assert err.value.status == status
    assert len(srv.requests) == 1


def test_openai_5xx_is_retried_with_the_same_format_and_never_falls_back(run, srv, wav):
    srv.script = [Reply(500)] * 3
    with pytest.raises(ProviderError) as err:
        run(openai(srv).transcribe(wav, "en", "", 5))
    assert err.value.status == 500
    assert [r.fields()["response_format"] for r in srv.requests] == ["verbose_json"] * 3
    assert "api(openai): failed after 3 attempts" in log_text()


def test_openai_429_then_success(run, srv, wav):
    srv.script = [Reply(429, headers={"Retry-After": "0"})]
    assert run(openai(srv).transcribe(wav, "en", "", 5)).text == "Hello world."
    assert len(srv.requests) == 2


def test_openai_segments_joined_and_language_normalised(run, srv, wav):
    srv.default = Reply(200, json_body=VERBOSE)
    assert run(openai(srv).transcribe(wav, "auto", "", 5)) == Result(" Hello world. How are you?", "ru")


def test_openai_text_only_answer(run, srv, wav):
    srv.default = Reply(200, json_body={"text": "a\nb"})
    assert run(openai(srv).transcribe(wav, "auto", "", 5)) == Result("ab", None)


@pytest.mark.parametrize("body", [b'{"segments": []}', b'{"text": null}', b"[]", b"nope", b""])
def test_openai_unexpected_response(run, srv, wav, body):
    srv.default = Reply(200, body=body)
    with pytest.raises(ProviderError) as err:
        run(openai(srv).transcribe(wav, "en", "", 5))
    assert (err.value.kind, err.value.message) == ("response", "unexpected server response")
    assert len(srv.requests) == 1
    assert "api(openai): unexpected response:" in log_text()


def test_openai_health_probe(run, srv):
    assert run(openai(srv).probe()) is True and srv.requests == []              # no health_url: assumed up
    provider = openai(srv, health_url=srv.url("/health"))
    assert run(provider.probe()) is True
    assert (srv.requests[0].method, srv.requests[0].path) == ("GET", "/health")
    assert "authorization" not in srv.requests[0].headers                       # the key does not go to the health URL
    srv.script = [Reply(503)]
    assert run(provider.probe()) is False
    assert f"api(openai): health probe failed: {srv.url('/health')}" in log_text()


def test_openai_key_never_reaches_logs_errors_argv_or_reprs(run, srv, wav, key_file):
    echo = json.dumps({"error": f"Incorrect API key provided: {KEY}"}).encode()
    srv.script = [Reply(401, body=echo),
                  Reply(500, body=echo), Reply(500, body=echo), Reply(500, body=echo),
                  Reply(400, body=echo), Reply(400, body=echo),                          # verbose_json, then json
                  Reply(200, body=KEY.encode())]
    provider = openai(srv, api_key_file=key_file)
    raised = []
    for _ in range(4):
        with pytest.raises(ProviderError) as err:
            run(provider.transcribe(wav, "en", "", 5))
        raised.append(err.value)
    assert [e.status for e in raised[:3]] == [401, 500, 400] and raised[3].kind == "response"
    assert all(r.headers["authorization"] == f"Bearer {KEY}" for r in srv.requests)
    assert KEY not in log_text() and "***" in log_text()
    for exc in raised:
        for text in error_texts(exc):
            assert KEY not in text
    assert KEY not in repr(provider)
    assert KEY.encode() not in Path("/proc/self/cmdline").read_bytes()


# ================================================================ provider list (api.json)

def test_make_provider_knows_openai(lw_dirs):
    provider = make_provider({"kind": "openai", "url": "http://127.0.0.1:9/v1/audio/transcriptions",
                              "health_url": "http://127.0.0.1:9/health", "api_key_file": "~/k", "model": "m"},
                             retry=FAST)
    assert isinstance(provider, OpenAIProvider)
    assert (provider.url, provider.health_url, provider.api_key_file, provider.model, provider.name) == (
        "http://127.0.0.1:9/v1/audio/transcriptions", "http://127.0.0.1:9/health", "~/k", "m", "openai")
    assert provider.retry == FAST
    assert make_provider({"kind": "openai", "url": "http://127.0.0.1:9/x"}).model == "whisper-1"


def test_azure_is_not_an_api_json_kind():
    with pytest.raises(ValueError):
        make_provider({"kind": "azure", "url": "https://x.openai.azure.com"})


def test_load_providers_follows_the_api_json_order(lw_dirs):
    put(lw_dirs, "api.json", json.dumps({"providers": [
        {"kind": "openai", "url": "http://127.0.0.1:9/v1/audio/transcriptions", "api_key_file": "~/k"},
        {"kind": "whispercpp", "url": "http://127.0.0.1:9/inference", "health_url": "http://127.0.0.1:9/ping"},
    ]}))
    chain = load_providers()
    assert [type(p) for p in chain] == [OpenAIProvider, WhisperCppProvider]
    assert chain[1].health_url == "http://127.0.0.1:9/ping"
    assert log_text() == ""


def test_load_providers_default_file_is_the_single_whispercpp_entry(lw_dirs):
    chain = load_providers()
    assert [(type(p), p.url, p.health_url) for p in chain] == [
        (WhisperCppProvider, "http://127.0.0.1:8002/inference", "http://127.0.0.1:8002/health")]


@pytest.mark.parametrize("content", [
    json.dumps({"providers": [{"kind": "azure", "url": "https://x.openai.azure.com"}]}),
    json.dumps({"providers": [{"kind": "openai-compatible", "url": "http://127.0.0.1:9/x"}]}),
    json.dumps({"providers": [{"url": "http://127.0.0.1:9/x"}]}),
    json.dumps({"providers": [{"kind": "openai", "url": "http://127.0.0.1:9/x", "api_key_file": 5}]}),
    "{not json", "",
])
def test_invalid_api_json_logs_and_falls_back_to_the_defaults(lw_dirs, content):
    put(lw_dirs, "api.json", content)
    chain = load_providers()
    assert [(type(p), p.url) for p in chain] == [(WhisperCppProvider, "http://127.0.0.1:8002/inference")]
    assert "api: invalid api.json" in log_text()
    assert config.load_api_config() == config.API_DEFAULTS
