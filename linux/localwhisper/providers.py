"""Transcription providers (SPEC 6).

This module holds the provider interface, the whisper.cpp `/inference` provider of SPEC 6.2
(transcribeViaAPI, M:637-676), the Azure provider of SPEC 6.3 (transcribeViaAzure,
M:695-719), the OpenAI-style provider of SPEC 6.5, the two local providers of SPEC 6.4 and
6.5 (`LocalCliProvider` runs whisper-cli, `LocalServerProvider` posts to the bare local
server) and `Backend`, the per-job chain of SPEC 6.1 that probes at key-down, falls down
`lan` to `azure` to `local` and re-runs a failed segment. A provider that api.json can name
registers its `kind` in PROVIDER_FACTORIES. Azure is configured by azure.json, not by
api.json, so it has no kind there (see `load_azure_provider`); the local providers are
chosen by `make_local_provider`.

API keys (the Azure `apiKey`, the OpenAI `api_key_file`) travel only in a request header.
They are never put in argv, never logged (netutil masks them in logged server answers) and
never kept in an exception text, a repr or a Result.

A provider's `transcribe` is a coroutine that returns Result(text, lang) or raises
netutil.ProviderError, whose `.message` is the text of `API error: <msg>`. The text is
what the server said (join_api_text of the response, M:624-635) and is neither trimmed nor
filtered: rejecting empty text and hallucinations is the pipeline's job (SPEC 5.6).
"""

import asyncio
import json
import os
import re
import shutil
import signal
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit

from . import config, netutil
from .log import log
from .netutil import ProviderError
from .textproc import join_api_text, normalize_api_lang, normalize_text, strip_timestamps

SEGMENT_TIMEOUT = netutil.DEFAULT_TIMEOUT      # LAN segment timeout, 60 s (M:2109)
HEALTH_TIMEOUT = netutil.HEALTH_TIMEOUT        # 2 s (M:53)
AZURE_API_VERSION = "2025-04-01-preview"       # M:707
AZURE_CONNECT_TIMEOUT = 3.0                    # M:697
DEFAULT_OPENAI_MODEL = "whisper-1"             # `model` form field when api.json names none
_RESPONSE_LOG_CHARS = 200
_SAFE_KEY = re.compile(r"[\x21-\x7e]+\Z")      # printable ASCII, no whitespace: fits a header value
LOCAL_TIMEOUT = 180.0                          # whisper-cli per segment; the Mac sets none (see LocalCliProvider)
DEFAULT_WHISPER_CLI = "~/whisper.cpp/build/bin/whisper-cli"      # M:27
LOCAL_LAUNCH_NOTICE = ("Local transcription could not start. "
                       "Check the whisper-cli installation; audio is saved.")   # M:2062
_AUTO_DETECTED = re.compile(r"auto-detected language:[ \t\n\r\f\v]*([A-Za-z0-9]+)")   # M:2048
_MODEL_NAME = re.compile(r"[A-Za-z0-9._-]+\Z")


@dataclass(frozen=True)
class Result:
    """text as the server returned it; lang is an ISO code or None when it said nothing.
    `error` is set only by `Backend.transcribe`, on the empty Result of a segment that every
    provider of the chain failed for (the message of the last failure, `provider_error_message`):
    the empty text is then a failure, not silence. It is left out of comparisons."""
    text: str
    lang: Optional[str] = None
    error: Optional[str] = field(default=None, compare=False)


class Provider:
    """One transcription back end. `name` is the backend label of the log lines (`lan`)."""

    kind = "provider"
    name = "provider"
    remote = True          # False for the local providers: their log label is the bare job prefix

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
        log(f"{label}: unexpected response: {shown[:_RESPONSE_LOG_CHARS]}", private=True)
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


# ================================================================ local providers (SPEC 6.4, 6.5)

def find_whisper_cli(configured=None) -> Optional[str]:
    """Path of the whisper-cli binary (SPEC 6.5): `configured` (api.json `local.whisper_cli`)
    when set, else `~/whisper.cpp/build/bin/whisper-cli` when it is executable, else
    `whisper-cli` on PATH, else None. A configured path is returned as written (`~` expanded)
    even when it does not exist: the launch failure then tells the owner, with the
    notification of SPEC 6.4, that the setting is wrong, instead of the setting being ignored
    silently."""
    if configured:
        return os.path.expanduser(configured)
    default = os.path.expanduser(DEFAULT_WHISPER_CLI)
    if os.path.isfile(default) and os.access(default, os.X_OK):
        return default
    return shutil.which("whisper-cli")


def _kill_group(proc):
    """SIGKILL the child's process group (it was started with start_new_session), so a script
    wrapper cannot leave the real whisper-cli running."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        try:
            proc.kill()
        except ProcessLookupError:
            pass


class LocalCliProvider(Provider):
    """whisper-cli (SPEC 6.4, M:2031-2066): `-m <model> -f <wav> -l <lang>`, plus `--no-prints`
    when the language is not `auto`, plus `--prompt <text>` when the prompt is non-empty. The
    prompt travels in argv, never through a shell. Timestamps stay on (no `-nt`): they keep the
    decoder moving through a pause; the `[...]` markers are stripped from the output. For
    `auto` the detected language is read from stderr, for a fixed language it is the requested
    one.

    Failures raise ProviderError and the chain leaves the segment empty (Backend):
      kind `exit`     non-zero exit status (the message carries the stderr tail)
      kind `launch`   the process could not be started (missing, not executable, wrong format);
                      `notify(LOCAL_LAUNCH_NOTICE)` is called first (M:2062)
      kind `timeout`  still running after `timeout` seconds (a stalled launch, a hung model
                      load): the process group is killed. The Mac sets no limit; a segment is
                      at most 55 s of audio, so LOCAL_TIMEOUT only fires on a real stall.
    Cancelling the awaiting task kills the process group as well, so no whisper-cli outlives an
    abandoned dictation. `label` is the log prefix (`pipeline: gen G seg N`)."""

    kind = "local-cli"
    name = "local"
    remote = False

    def __init__(self, binary, model_path, *, model=None, notify=None, timeout=LOCAL_TIMEOUT, name="local"):
        self.binary = os.fspath(binary)
        self.model_path = os.fspath(model_path)
        self.model = model or re.sub(r"^ggml-|\.bin$", "", os.path.basename(self.model_path))
        self.notify = notify
        self.timeout = timeout
        self.name = name

    def __repr__(self):
        return f"LocalCliProvider({self.binary!r}, model={self.model!r})"

    def arguments(self, wav, lang, prompt):
        """The argv after the binary name, in the Mac's order (M:2033-2035)."""
        args = ["-m", self.model_path, "-f", os.fspath(wav), "-l", lang]
        if lang != "auto":
            args.append("--no-prints")
        if prompt:
            args += ["--prompt", prompt]
        return args

    def _notify_launch_failure(self):
        if self.notify is None:
            return
        try:
            self.notify(LOCAL_LAUNCH_NOTICE)
        except Exception as exc:                       # a broken UI must not break the segment
            log(f"local: notification failed ({exc.__class__.__name__})")

    async def transcribe(self, wav, lang, prompt, timeout=None, label=None) -> Result:
        label = label or "whisper-cli"
        lang = lang or "auto"
        timeout = timeout or self.timeout
        log(f"{label} starting whisper lang={lang} model={self.model}")
        try:
            proc = await asyncio.create_subprocess_exec(
                self.binary, *self.arguments(wav, lang, prompt), stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, start_new_session=True)
        except (OSError, ValueError) as exc:           # ENOENT, EACCES, ENOEXEC; ValueError: NUL in an argument
            log(f"{label} whisper FAILED to start: {self.binary}")
            self._notify_launch_failure()
            reason = exc.strerror if isinstance(exc, OSError) and exc.strerror else exc.__class__.__name__
            raise ProviderError("launch", f"could not start {self.binary}: {reason}") from None
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout)
        except TimeoutError:
            _kill_group(proc)
            await proc.wait()
            log(f"{label} whisper FAILED: no result after {timeout:.0f}s - killed")
            raise ProviderError("timeout", f"whisper-cli did not finish within {timeout:.0f}s") from None
        except BaseException:                          # cancelled: the dictation was abandoned
            _kill_group(proc)
            try:
                await proc.wait()
            except BaseException:                      # noqa: BLE001 - a second cancel must not mask the first
                pass
            raise
        text = out.decode("utf-8", "replace")
        stderr = err.decode("utf-8", "replace")
        log(f"{label} whisper({lang}) exit={proc.returncode} outlen={len(out)}")
        if proc.returncode != 0:
            tail = " ".join(stderr.split())[-_RESPONSE_LOG_CHARS:]
            log(f"{label} whisper FAILED: {tail}")
            raise ProviderError("exit", f"whisper-cli exited with status {proc.returncode}: {tail}" if tail
                                else f"whisper-cli exited with status {proc.returncode}")
        detected = lang
        if lang == "auto":
            match = _AUTO_DETECTED.search(stderr)
            detected = match.group(1) if match else None
            log(f"{label} auto-detected: {detected}")
        return Result(strip_timestamps(text), detected)


class LocalServerProvider(WhisperCppProvider):
    """The bare local whisper server (`local.server_url`, SPEC 6.5), used for local mode when
    there is no whisper-cli. The request is the whisper.cpp one of SPEC 6.2. The server has no
    model field: it transcribes with the model it was launched with, so `model` is only
    recorded for the log."""

    kind = "local-server"
    remote = False

    def __init__(self, url, health_url=None, *, name="local", retry=None, model=None):
        super().__init__(url, health_url, name=name, retry=retry)
        self.model = model

    def __repr__(self):
        return f"LocalServerProvider({self.url!r}, name={self.name!r})"


def _local_models_dir(local_cfg) -> Path:
    configured = local_cfg.get("models_dir")
    if configured:
        return Path(os.path.abspath(os.path.expanduser(configured)))
    return config.models_dir()


def make_local_provider(model, *, api_config=None, notify=None, retry=None) -> Provider:
    """The provider for local mode (SPEC 6.5): whisper-cli with `<models_dir>/ggml-<model>.bin`
    when a binary is found (`find_whisper_cli`), else the bare server at `local.server_url`.
    `model` is a real model name; the API-mode fallback name is chosen by `Backend.for_job`."""
    api_config = api_config if api_config is not None else config.load_api_config()
    local_cfg = api_config["local"]
    if not isinstance(model, str) or not _MODEL_NAME.fullmatch(model):
        fallback = config.API_DEFAULTS["local"]["fallback_model"]
        log(f"local: invalid model name {model!r} - using {fallback}")
        model = fallback
    binary = find_whisper_cli(local_cfg.get("whisper_cli"))
    if binary:
        return LocalCliProvider(binary, _local_models_dir(local_cfg) / f"ggml-{model}.bin",
                                model=model, notify=notify)
    return LocalServerProvider(local_cfg["server_url"], retry=retry, model=model)


# ================================================================ the per-job chain (SPEC 6.1)

_READ_NOW = object()          # `azure=` default of build_chain: read azure.json now


def _unique_names(providers):
    """Give every provider of the chain a distinct log name (`lan`, `lan2`, ...)."""
    seen = {}
    for provider in providers:
        base = provider.name
        seen[base] = seen.get(base, 0) + 1
        if seen[base] > 1:
            provider.name = f"{base}{seen[base]}"
    return providers


def build_chain(model, *, api_config=None, azure=_READ_NOW, notify=None, retry=None) -> list:
    """The providers of one dictation in fall-down order (SPEC 6.1, 6.5).

    A local model name gives `[local]`. The sentinel `API` gives the api.json provider list
    (`lan`, further elements numbered `lan2`...), then Azure when `azure` (a validated
    azure.json, config.read_azure_config; by default it is read now) is not None, then
    `local` with `local.fallback_model` (FALLBACK_MODEL). `retry` overrides the netutil
    retry settings of every HTTP provider (tests shrink the backoff)."""
    api_config = api_config if api_config is not None else config.load_api_config()
    if model != config.API_MODEL:
        return [make_local_provider(model, api_config=api_config, notify=notify, retry=retry)]
    chain = _unique_names([make_provider(entry, retry=retry) for entry in api_config["providers"]])
    cfg = config.read_azure_config() if azure is _READ_NOW else azure
    if cfg:
        try:
            chain.append(AzureProvider.from_config(cfg, retry=retry))
        except (KeyError, ValueError):
            log("azure: invalid azure.json - skipping cloud fallback")
    chain.append(make_local_provider(api_config["local"]["fallback_model"], api_config=api_config,
                                     notify=notify, retry=retry))
    return chain


class Backend:
    """The provider chain of one dictation (SPEC 6.1, M:723-736, M:2068-2114).

    A job owns one Backend, created from the job's snapshot of the model and the configs
    (`for_job`). With one stage (a local model) the stage is chosen at once. With more, the
    pipeline calls `start_probe()` at key-down: stage 0 is probed (`Provider.probe`, 2 s) and
    stage 0 is chosen when it answers, else stage 1 (Azure when configured, else local). A
    segment that becomes ready before the probe resolves waits for it (`waiting` counts such
    segments) and is never sent to a provider optimistically. Each Backend probes at most
    once, and a result that arrives when a stage is already chosen is ignored.

    When a remote stage fails a segment, the chosen stage moves down one step, but only if it
    is still the stage that failed, so concurrent failures can only move it downwards and a
    late stage-0 failure cannot move `local` back up. The same audio is then re-run through
    the stage now chosen. The last stage (`local`) never falls further: its failure leaves the
    segment empty. Later segments use the stage the job has reached and never probe again.

    `abandon()` (emergency stop, reset) makes the job inert: no new provider call starts, a
    waiting segment is released, a late error launches no fallback, and `transcribe` returns
    None for every segment of it.

    `start_probe` and `transcribe` must run on the event loop; the object itself can be created anywhere."""

    def __init__(self, stages, *, gen=0, model=None, probe_timeout=HEALTH_TIMEOUT):
        if not stages:
            raise ValueError("a Backend needs at least one stage")
        self.stages = list(stages)
        self.gen = gen
        self.model = model
        self.probe_timeout = probe_timeout
        self.index = 0 if len(self.stages) == 1 else None
        self.abandoned = False
        self.probe_count = 0
        self._chosen = asyncio.Event()
        if self.index is not None:
            self._chosen.set()
        self._probe_task = None
        self._waiting = 0

    @classmethod
    def for_job(cls, model, *, gen=0, api_config=None, azure=_READ_NOW, notify=None, retry=None,
                probe_timeout=HEALTH_TIMEOUT) -> "Backend":
        """The Backend for a dictation that snapshots `model` (a model name or `API`), the
        api.json content and the azure.json content at key-down. `notify(text)` is called
        for the launch-failure notification of the local provider."""
        stages = build_chain(model, api_config=api_config, azure=azure, notify=notify, retry=retry)
        local_model = getattr(stages[-1], "model", None)
        return cls(stages, gen=gen, model=local_model if model == config.API_MODEL else model,
                   probe_timeout=probe_timeout)

    def __repr__(self):
        return f"Backend(gen={self.gen}, stages={[p.name for p in self.stages]}, at={self.name})"

    @property
    def name(self) -> Optional[str]:
        """Log name of the chosen stage (`lan`, `azure`, `local`), None until chosen."""
        return None if self.index is None else self.stages[self.index].name

    @property
    def provider(self) -> Optional[Provider]:
        return None if self.index is None else self.stages[self.index]

    @property
    def waiting(self) -> int:
        """Segments waiting for the probe (Mac: `#job.backendWaiters`)."""
        return self._waiting

    def start_probe(self):
        """Probe stage 0 in the background (call at key-down). A no-op when a stage is already
        chosen, the probe already started or the job is abandoned."""
        if self.index is not None or self.abandoned or self._probe_task is not None:
            return
        self.probe_count += 1
        self._probe_task = asyncio.ensure_future(self._run_probe())

    async def _run_probe(self):
        try:
            healthy = bool(await asyncio.wait_for(self.stages[0].probe(self.probe_timeout), self.probe_timeout + 1.0))
        except asyncio.CancelledError:
            raise
        except Exception as exc:                       # a probe that cannot run counts as down
            log(f"pipeline: gen {self.gen} probe failed ({exc.__class__.__name__})")
            healthy = False
        self._probe_task = None
        if self.abandoned or self.index is not None:
            return
        self.index = 0 if healthy else 1
        log(f"pipeline: gen {self.gen} selected {self.name}")
        self._chosen.set()

    def abandon(self):
        """Stop the job: cancel the probe and release every waiting segment (they return None)."""
        self.abandoned = True
        if self._probe_task is not None:
            self._probe_task.cancel()
            self._probe_task = None
        self._chosen.set()

    async def _wait_chosen(self):
        self._waiting += 1
        try:
            await self._chosen.wait()
        finally:
            self._waiting -= 1

    async def transcribe(self, wav, lang, prompt, *, seg=None, timeout=None, on_submit=None) -> Optional[Result]:
        """Transcribe one segment through the chain.

        Returns Result(text, lang) with whitespace normalised (M:2098); `lang` is `lang` itself
        when it is not `auto`, else the language the stage detected (None when it said nothing).
        A failure of the last stage returns Result("", None, error=<message>): the segment
        completes empty, and `error` tells the pipeline it was a failure and not silence.
        Returns None when the job is abandoned; the caller drops it. `on_submit()` is called
        once, when the segment first reaches a provider (after the probe wait), never again on
        a re-run: `submittedSecs` advances once per segment however often it falls down.
        `timeout` overrides the provider's own default (60 s remote, LOCAL_TIMEOUT for
        whisper-cli)."""
        prefix = f"pipeline: gen {self.gen}" + (f" seg {seg}" if seg is not None else "")
        lang = lang or "auto"
        submitted = False
        while True:
            if self.abandoned:
                return None
            if self.index is None:
                self.start_probe()
                await self._wait_chosen()
                continue
            if not submitted:
                submitted = True
                if on_submit is not None:
                    try:
                        on_submit()
                    except Exception as exc:           # a progress bar must not lose the segment
                        log(f"{prefix} on_submit failed ({exc.__class__.__name__}: {exc})")
            at = self.index
            provider = self.stages[at]
            kwargs = {"label": f"{prefix} {provider.name}" if getattr(provider, "remote", True) else prefix}
            if timeout is not None:
                kwargs["timeout"] = timeout
            try:
                result = await provider.transcribe(wav, lang, prompt, **kwargs)
            except Exception as exc:                   # ProviderError, or a provider bug: both fall down
                if self.abandoned:
                    return None
                error = ProviderError.from_exception(exc)
                if at == len(self.stages) - 1:
                    log(f"{prefix} {provider.name} failed: {error.message} - segment left empty")
                    return Result("", None, error=error.message)
                if self.index == at:                   # only if the failed stage is still the chosen one
                    self.index = at + 1
                log(f"{prefix} {provider.name} failed: {error.message} - using {self.name}")
                continue
            if self.abandoned:
                return None
            return Result(normalize_text(result.text), result.lang if lang == "auto" else lang)
