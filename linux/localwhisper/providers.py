"""Transcription providers (SPEC 6).

This module holds the provider interface, the whisper.cpp `/inference` provider of SPEC 6.2
(transcribeViaAPI, M:637-676), the Azure provider of SPEC 6.3 (transcribeViaAzure,
M:695-719) and the OpenAI-style provider of SPEC 6.5. The local providers and the per-job
backend chain are added by later tasks to this file; a provider that api.json can name
registers its `kind` in PROVIDER_FACTORIES. Azure is configured by azure.json, not by
api.json, so it has no kind there (see `load_azure_provider`).

API keys (the Azure `apiKey`, the OpenAI `api_key_file`) travel only in a request header.
They are never put in argv, never logged (netutil masks them in logged server answers) and
never kept in an exception text, a repr or a Result.

A provider's `transcribe` is a coroutine that returns Result(text, lang) or raises
netutil.ProviderError, whose `.message` is the text of `API error: <msg>`. The text is
what the server said (join_api_text of the response, M:624-635) and is neither trimmed nor
filtered: rejecting empty text and hallucinations is the pipeline's job (SPEC 5.6).
"""

import json
import os
import re
from dataclasses import dataclass
from typing import Optional
from urllib.parse import urlsplit

from . import config, netutil
from .log import log
from .netutil import ProviderError
from .textproc import join_api_text, normalize_api_lang

SEGMENT_TIMEOUT = netutil.DEFAULT_TIMEOUT      # LAN segment timeout, 60 s (M:2109)
HEALTH_TIMEOUT = netutil.HEALTH_TIMEOUT        # 2 s (M:53)
AZURE_API_VERSION = "2025-04-01-preview"       # M:707
AZURE_CONNECT_TIMEOUT = 3.0                    # M:697
DEFAULT_OPENAI_MODEL = "whisper-1"             # `model` form field when api.json names none
_RESPONSE_LOG_CHARS = 200
_SAFE_KEY = re.compile(r"[\x21-\x7e]+\Z")      # printable ASCII, no whitespace: fits a header value


@dataclass(frozen=True)
class Result:
    """text as the server returned it; lang is an ISO code or None when it said nothing."""
    text: str
    lang: Optional[str] = None


class Provider:
    """One transcription back end. `name` is the backend label of the log lines (`lan`)."""

    kind = "provider"
    name = "provider"

    async def transcribe(self, wav, lang, prompt, timeout=SEGMENT_TIMEOUT, label=None) -> Result:
        raise NotImplementedError

    async def probe(self, timeout=HEALTH_TIMEOUT) -> bool:
        """Availability check at key-down; a provider without a health URL is assumed up."""
        return True


def origin_of(url) -> str:
    """`scheme://host:port` of a URL."""
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


def health_url_for(url) -> str:
    """The health URL derived from an inference URL: `<origin>/health` (PLAN T4a)."""
    return origin_of(url) + "/health"


def _decoded_answer(body, label, message, redact=()) -> dict:
    """The JSON object of an answer whose `text` is a string (M:666-672, M:710-713), else
    ProviderError("response", message) and a log line with the clipped body. Strings in
    `redact` are masked in that line."""
    try:
        decoded = json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError, RecursionError):
        decoded = None
    if not isinstance(decoded, dict) or not isinstance(decoded.get("text"), str):
        shown = " ".join(body[:_RESPONSE_LOG_CHARS * 4].decode("utf-8", "replace").split())
        for secret in redact:
            if secret:
                shown = shown.replace(secret, "***")
        log(f"{label}: unexpected response: {shown[:_RESPONSE_LOG_CHARS]}")
        raise ProviderError("response", message)
    return decoded


def _scrub(exc, secret):
    """Mask `secret` in the text and body a ProviderError carries, in place."""
    if secret:
        exc.args = tuple(a.replace(secret, "***") if isinstance(a, str) else a for a in exc.args)
        exc.message = exc.message.replace(secret, "***")
        exc.body = exc.body.replace(secret.encode("utf-8"), b"***")
    return exc


def _checked_key(key) -> str:
    """`key` when it can be a header value, else ValueError. The message never repeats it."""
    if not isinstance(key, str) or not _SAFE_KEY.fullmatch(key):
        raise ValueError("invalid API key: expected printable ASCII without spaces")
    return key


async def _post_with_retry(url, fields, wav, *, label, timeout, retry, headers=None, secret=None,
                           connect_timeout=None) -> bytes:
    """POST the form and the WAV through netutil's retry rule (SPEC 6.1) and return the body
    of the 2xx answer. `secret` is masked in what netutil logs and in the ProviderError that
    escapes."""
    def call():
        return netutil.post_multipart(url, fields, {"file": str(wav)}, headers=headers,
                                      timeout=timeout, connect_timeout=connect_timeout)

    try:
        _status, _headers, body = await netutil.with_retry_async(
            call, label=label, redact=(secret,) if secret else (), **retry)
    except ProviderError as exc:
        raise _scrub(exc, secret)
    return body


class WhisperCppProvider(Provider):
    """whisper.cpp `examples/server`: POST `<url>` (`/inference`), GET `health_url`.

    The server has no model field and no model list; it transcribes with whatever it was
    launched with. `retry` overrides the netutil retry settings (max_retries, base, cap,
    retry_after_cap), mainly so tests do not wait."""

    kind = "whispercpp"

    def __init__(self, url, health_url=None, *, name="lan", retry=None):
        self.url = url
        self.health_url = health_url or health_url_for(url)
        self.name = name
        self.retry = dict(retry or {})

    @classmethod
    def from_config(cls, entry, **kwargs):
        """From an api.json `providers` element: {kind, url, health_url?}."""
        return cls(entry["url"], entry.get("health_url"), **kwargs)

    def __repr__(self):
        return f"WhisperCppProvider({self.url!r}, name={self.name!r})"

    def form_fields(self, lang, prompt):
        """The form of M:640-657, in the Mac's order. `language` is always present (`auto`
        included: omitting it makes the server translate to English); `temperature=0` pins the
        decoder; `prompt` only when non-empty."""
        fields = [("response_format", "verbose_json"),
                  ("language", lang or "auto"),
                  ("temperature", "0")]
        if prompt:
            fields.append(("prompt", prompt))
        return fields

    async def probe(self, timeout=HEALTH_TIMEOUT) -> bool:
        ok = await netutil.run_in_thread(netutil.probe_health, self.health_url, timeout)
        if not ok:
            log(f"api({self.name}): health probe failed: {self.health_url}")
        return ok

    async def transcribe(self, wav, lang, prompt, timeout=SEGMENT_TIMEOUT, label=None) -> Result:
        label = label or f"api({self.name})"
        body = await _post_with_retry(self.url, self.form_fields(lang, prompt), wav,
                                      label=label, timeout=timeout, retry=self.retry)
        return self.parse_response(body, label)

    @staticmethod
    def parse_response(body, label="api") -> Result:
        """Result of a verbose_json answer, or ProviderError `unexpected server response`
        (M:666-672: the answer must be a JSON object whose `text` is a string)."""
        decoded = _decoded_answer(body, label, "unexpected server response")
        return Result(join_api_text(decoded), normalize_api_lang(decoded.get("language")))


class AzureProvider(Provider):
    """Azure OpenAI transcription (SPEC 6.3): POST
    `<endpoint>/openai/deployments/<deployment>/audio/transcriptions?api-version=...` with the
    key in the `api-key` header.

    The constructor trusts its arguments (tests point it at a loopback server); production
    code builds it from azure.json through `from_config` / `load_azure_provider`, where
    config.read_azure_config has already restricted the endpoint to Azure host names. The
    key is kept in a private attribute and is not part of `repr`."""

    kind = "azure"

    def __init__(self, endpoint, deployment, api_key, *, name="azure", api_version=AZURE_API_VERSION,
                 connect_timeout=AZURE_CONNECT_TIMEOUT, retry=None):
        self.endpoint = endpoint.rstrip("/")
        self.deployment = deployment
        self.api_version = api_version
        self.name = name
        self.connect_timeout = connect_timeout
        self.retry = dict(retry or {})
        self._api_key = _checked_key(api_key)

    @classmethod
    def from_config(cls, cfg, **kwargs):
        """From a validated azure.json (config.read_azure_config)."""
        return cls(cfg["endpoint"], cfg["deployment"], cfg["apiKey"], **kwargs)

    def __repr__(self):
        return f"AzureProvider({self.endpoint!r}, deployment={self.deployment!r}, name={self.name!r})"

    @property
    def url(self) -> str:
        return (f"{self.endpoint}/openai/deployments/{self.deployment}"
                f"/audio/transcriptions?api-version={self.api_version}")

    def form_fields(self, lang, prompt):
        """M:695-706: `response_format=json`, `model=<deployment>`, `language` only when it
        is not `auto` (mixed-language speech stays in its original languages), `prompt` only
        when non-empty."""
        fields = [("response_format", "json"), ("model", self.deployment)]
        if lang and lang != "auto":
            fields.append(("language", lang))
        if prompt:
            fields.append(("prompt", prompt))
        return fields

    async def transcribe(self, wav, lang, prompt, timeout=SEGMENT_TIMEOUT, label=None) -> Result:
        label = label or f"api({self.name})"
        body = await _post_with_retry(self.url, self.form_fields(lang, prompt), wav, label=label,
                                      timeout=timeout, retry=self.retry, headers={"api-key": self._api_key},
                                      secret=self._api_key, connect_timeout=self.connect_timeout)
        return self.parse_response(body, label, redact=(self._api_key,))

    @staticmethod
    def parse_response(body, label="api", redact=()) -> Result:
        """`text` as the server sent it (the Mac does not join or trim it) and the normalised
        `language`, or ProviderError `unexpected Azure transcription response` (M:710-713)."""
        decoded = _decoded_answer(body, label, "unexpected Azure transcription response", redact)
        return Result(decoded["text"], normalize_api_lang(decoded.get("language")))


class OpenAIProvider(Provider):
    """Any OpenAI-compatible server (SPEC 6.5): POST `url` (the full path, usually ending in
    `/v1/audio/transcriptions`) with `Authorization: Bearer <key>`.

    The key is read from `api_key_file` (mode 600, `~` expanded) at every call, so a rotated
    key needs no restart; without `api_key_file` no Authorization header is sent. A key file
    that is set but unreadable, empty or not a plain token fails the call with
    ProviderError("config", "cannot read API key file") and sends nothing.

    The form asks for `verbose_json`; a server that answers HTTP 400 to it gets the same
    request once more with `json`. `language` is left out for `auto`, as for Azure, so the
    server detects it per segment. `health_url` is optional: without it the provider is
    assumed up."""

    kind = "openai"

    def __init__(self, url, *, health_url=None, api_key_file=None, model=DEFAULT_OPENAI_MODEL,
                 name="openai", retry=None):
        self.url = url
        self.health_url = health_url
        self.api_key_file = api_key_file
        self.model = model or DEFAULT_OPENAI_MODEL
        self.name = name
        self.retry = dict(retry or {})

    @classmethod
    def from_config(cls, entry, **kwargs):
        """From an api.json `providers` element: {kind, url, health_url?, api_key_file?, model?}."""
        return cls(entry["url"], health_url=entry.get("health_url"),
                   api_key_file=entry.get("api_key_file"), model=entry.get("model"), **kwargs)

    def __repr__(self):
        return f"OpenAIProvider({self.url!r}, name={self.name!r})"

    def form_fields(self, lang, prompt, response_format="verbose_json"):
        fields = [("model", self.model), ("response_format", response_format), ("temperature", "0")]
        if lang and lang != "auto":
            fields.append(("language", lang))
        if prompt:
            fields.append(("prompt", prompt))
        return fields

    def read_key(self, label="api") -> Optional[str]:
        """The bearer token, None when no `api_key_file` is configured."""
        if not self.api_key_file:
            return None
        path = os.path.expanduser(self.api_key_file)
        try:
            with open(path, encoding="utf-8") as f:
                key = f.read().strip()
            return _checked_key(key)
        except (OSError, ValueError) as exc:             # UnicodeDecodeError is a ValueError
            what = "unusable content" if isinstance(exc, ValueError) else exc.__class__.__name__
            log(f"{label}: cannot read api_key_file {path} ({what})")
            raise ProviderError("config", "cannot read API key file") from None

    async def probe(self, timeout=HEALTH_TIMEOUT) -> bool:
        if not self.health_url:
            return True
        ok = await netutil.run_in_thread(netutil.probe_health, self.health_url, timeout)
        if not ok:
            log(f"api({self.name}): health probe failed: {self.health_url}")
        return ok

    async def transcribe(self, wav, lang, prompt, timeout=SEGMENT_TIMEOUT, label=None) -> Result:
        label = label or f"api({self.name})"
        key = self.read_key(label)
        headers = {"Authorization": f"Bearer {key}"} if key else None

        async def post(response_format):
            return await _post_with_retry(self.url, self.form_fields(lang, prompt, response_format), wav,
                                          label=label, timeout=timeout, retry=self.retry,
                                          headers=headers, secret=key)

        try:
            body = await post("verbose_json")
        except ProviderError as exc:
            if exc.kind != "http" or exc.status != 400:
                raise
            log(f"{label}: server rejected verbose_json - retrying with json")
            body = await post("json")
        return self.parse_response(body, label, redact=(key,) if key else ())

    @staticmethod
    def parse_response(body, label="api", redact=()) -> Result:
        decoded = _decoded_answer(body, label, "unexpected server response", redact)
        return Result(join_api_text(decoded), normalize_api_lang(decoded.get("language")))


PROVIDER_FACTORIES = {"whispercpp": WhisperCppProvider.from_config,
                      "openai": OpenAIProvider.from_config}


def make_provider(entry, **kwargs) -> Provider:
    """Provider for an api.json `providers` element. Later tasks register further kinds in
    PROVIDER_FACTORIES; an unknown kind raises ValueError."""
    kind = entry.get("kind") if isinstance(entry, dict) else None
    factory = PROVIDER_FACTORIES.get(kind)
    if factory is None:
        raise ValueError(f"unknown provider kind {kind!r}")
    return factory(entry, **kwargs)


def load_providers(api_config=None, **kwargs) -> list:
    """The api.json provider list as provider objects, in chain order. `api_config` defaults
    to config.load_api_config(), which has already replaced an invalid file by the defaults
    (SPEC 6.5), so every element has a known kind."""
    api_config = api_config if api_config is not None else config.load_api_config()
    return [make_provider(entry, **kwargs) for entry in api_config["providers"]]


def load_azure_provider(**kwargs) -> Optional[AzureProvider]:
    """The Azure provider for the current azure.json, None when Azure is not configured or
    the file is invalid (config.read_azure_config logs that)."""
    cfg = config.read_azure_config()
    return AzureProvider.from_config(cfg, **kwargs) if cfg else None


def provider_from_spec(spec, **kwargs) -> Provider:
    """The harness override syntax `whispercpp:<url>` (`--provider`, PLAN T4a). The health
    URL is `<origin>/health`."""
    kind, sep, rest = (spec or "").partition(":")
    if kind != "whispercpp" or not sep or urlsplit(rest).scheme not in ("http", "https") or not urlsplit(rest).hostname:
        raise ValueError(f"unsupported provider spec {spec!r}; expected whispercpp:<http(s) url>")
    return WhisperCppProvider(rest, **kwargs)
