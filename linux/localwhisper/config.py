"""Settings files with the Mac read rules (SPEC 2).

Every function reads its file at the moment it is needed (the Mac caches nothing),
so a manual edit takes effect on the next use. Writes are plain truncating
writes. Citations `M:n` are lines of hammerspoon/init.lua at 6321b2c.
"""

import copy
import json
import os
import re
import subprocess
from pathlib import Path

from . import paths
from .log import log

LANGS = ("en", "ru", "uk", "auto")
OUTPUT_MODES = ("paste", "type", "copy")
API_MODEL = "API"                 # sentinel stored in the `model` file (M:45)
DEFAULT_MODEL = "medium"          # M:82
DEFAULT_TRIGGER = "rightctrl"
SYSTEM_DEFAULT_MIC = "System Default"
WAKE_WORDS = ("hey_mycroft", "hey_jarvis", "hey_rhasspy")     # M:2482, `alexa` is left out on purpose (SPEC 12)

_WS = " \t\n\r\f\v"               # Lua %s in the C locale
_WS_RUN = re.compile(r"[ \t\n\r\f\v]+")
_WS_TAIL = re.compile(r"[ \t\n\r\f\v]+\Z")
_MODEL_FILE = re.compile(r"ggml-(.+)\.bin\Z", re.DOTALL)   # M:61 ^ggml%-(.+)%.bin$
_MODEL_NAME = re.compile(r"[A-Za-z0-9._-]+\Z")

# SPEC 6.5. Deep-copied on every use so callers may mutate the result.
API_DEFAULTS = {
    "providers": [
        {
            "kind": "whispercpp",
            "url": "http://127.0.0.1:8002/inference",
            "health_url": "http://127.0.0.1:8002/health",
        }
    ],
    "local": {
        "whisper_cli": None,
        "models_dir": None,
        "server_url": "http://127.0.0.1:8003/inference",
        "fallback_model": "large-v3-turbo",
    },
    "chord_guard_ms": 350,
}
PROVIDER_KINDS = ("whispercpp", "openai")
_LOCAL_STRING_KEYS = ("whisper_cli", "models_dir")        # may be null
_LOCAL_REQUIRED_KEYS = ("server_url", "fallback_model")   # must be non-empty strings


# ---------------------------------------------------------------- file helpers

def setting_path(name):
    return paths.lw_home() / name


def _read(name) -> str:
    """Content of a settings file, "" when it is missing or unreadable (readFile, M:258)."""
    try:
        with open(setting_path(name), encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return ""


def _squash(text) -> str:
    """Remove every whitespace character, as the Mac does with gsub("%s+", "")."""
    return _WS_RUN.sub("", text)


def _write(name, value) -> None:
    paths.ensure_dir(paths.lw_home())
    with open(setting_path(name), "w", encoding="utf-8") as f:
        f.write(value)


# ------------------------------------------------------------------- read rules

def get_lang() -> str:
    """M:273-277."""
    lang = _squash(_read("lang"))
    return lang if lang in LANGS else "en"


def get_output_mode() -> str:
    """M:279-284."""
    mode = _squash(_read("output"))
    return mode if mode in ("type", "copy") else "paste"


def get_enter_mode() -> bool:
    """M:286-289: on only for exactly `on`."""
    return _squash(_read("enter")) == "on"


FOCUS_CHECK_MODES = ("title", "window", "off")


def get_focus_check() -> str:
    """Linux only (SPEC 8.3): `title` (default, Mac parity), `window` (signature without the
    window title) or `off`; anything else is `title`."""
    mode = _squash(_read("focus_check"))
    return mode if mode in FOCUS_CHECK_MODES else "title"


def get_sounds() -> bool:
    """Linux only (SPEC 13.3): sounds are on unless the file says exactly `off`."""
    return _squash(_read("sounds")) != "off"


def read_prompt() -> str:
    """M:607-609: trailing whitespace stripped, nothing else."""
    return _WS_TAIL.sub("", _read("prompt"))


def models_dir():
    """Directory that holds ggml-<name>.bin: api.json `local.models_dir` when set,
    else the first existing of ~/models/whisper and ~/whisper.cpp/models (SPEC 6.5).
    When none exists the Mac location is returned, so the listing is empty."""
    configured = load_api_config()["local"].get("models_dir")
    if configured:
        return Path(os.path.abspath(os.path.expanduser(configured)))
    candidates = [Path(os.path.expanduser(p)) for p in ("~/models/whisper", "~/whisper.cpp/models")]
    for candidate in candidates:
        if candidate.is_dir():
            return candidate
    return candidates[-1]


def available_models() -> list:
    """Model names from `ggml-<name>.bin` files, sorted (M:58-68). `.save` leftovers
    and every other name are ignored. The API sentinel is not part of this list."""
    try:
        names = os.listdir(models_dir())
    except OSError:
        return []
    models = []
    for entry in names:
        match = _MODEL_FILE.match(entry)
        if match:
            models.append(match.group(1))
    return sorted(models)


def get_model_name() -> str:
    """M:71-83: `API` is the sentinel; any other saved name must have its
    ggml file, else the default."""
    saved = _squash(_read("model"))
    if saved == API_MODEL:
        return API_MODEL
    if saved and "/" not in saved and (models_dir() / f"ggml-{saved}.bin").exists():
        return saved
    return DEFAULT_MODEL


def is_api_mode() -> bool:
    return get_model_name() == API_MODEL


def get_model_path():
    return models_dir() / f"ggml-{get_model_name()}.bin"


def parse_pw_dump(text) -> list:
    """Capture devices from `pw-dump` JSON: nodes whose media.class starts with
    Audio/Source, sink monitors excluded (SPEC 13.4). Returns [{name, description}]."""
    try:
        objects = json.loads(text)
    except ValueError:
        return []
    if not isinstance(objects, list):
        return []
    mics = []
    for obj in objects:
        if not isinstance(obj, dict) or obj.get("type") != "PipeWire:Interface:Node":
            continue
        info = obj.get("info")
        props = info.get("props") if isinstance(info, dict) else None
        if not isinstance(props, dict):
            continue
        media_class = props.get("media.class")
        name = props.get("node.name")
        if not isinstance(media_class, str) or not media_class.startswith("Audio/Source"):
            continue
        if not isinstance(name, str) or not name or name.endswith(".monitor"):
            continue
        description = props.get("node.description") or props.get("node.nick") or name
        mics.append({"name": name, "description": str(description)})
    return mics


def list_mics() -> list:
    """Currently connected capture devices; [] when pw-dump is unavailable."""
    try:
        done = subprocess.run(["pw-dump"], capture_output=True, text=True, timeout=3, check=False)
    except (OSError, subprocess.SubprocessError):
        return []
    return parse_pw_dump(done.stdout) if done.returncode == 0 else []


def get_mic(mics=None):
    """PipeWire node.name of the pinned microphone, None for "System Default".
    A saved name that is not connected counts as unset (M:294-299). `mics` is a device list
    already fetched with `list_mics()`, so a caller that needs several answers asks pw-dump once."""
    saved = _squash(_read("mic"))
    if not saved:
        return None
    devices = list_mics() if mics is None else mics
    return saved if any(m["name"] == saved for m in devices) else None


def get_mic_label(mics=None) -> str:
    devices = list_mics() if mics is None else mics
    pinned = get_mic(devices)
    if pinned is None:
        return SYSTEM_DEFAULT_MIC
    for mic in devices:
        if mic["name"] == pinned:
            return mic["description"]
    return SYSTEM_DEFAULT_MIC


def _trigger_name_known(name) -> bool:
    if not re.fullmatch(r"[a-z0-9_]+", name):
        return False
    try:
        from evdev import ecodes
    except ImportError:
        return True
    return ("KEY_" + name.upper()) in ecodes.ecodes


def get_trigger_check():
    """`(spec, rejected)`: the trigger of the `trigger` file as `get_trigger_spec` returns it, and the
    text of the file when it was refused (None when the file is fine or empty)."""
    raw = _squash(_read("trigger"))
    if not raw:
        return DEFAULT_TRIGGER, None
    spec = raw.lower()
    names = spec.split("+")
    if all(_trigger_name_known(n) for n in names):
        return "+".join(names), None
    log(f"trigger: invalid trigger {raw!r} - using {DEFAULT_TRIGGER}")
    return DEFAULT_TRIGGER, raw


def get_trigger_spec() -> str:
    """Trigger key names joined by `+` (SPEC 4.2); an invalid value is logged and
    replaced by `rightctrl`. The parsed form is hotkey.TriggerSpec.parse."""
    return get_trigger_check()[0]


# ------------------------------------------------------------------- voice trigger settings

def get_wake_enabled() -> bool:
    """M:2535: the `wake` file says exactly `on`."""
    return _squash(_read("wake")) == "on"


def get_wake_word() -> str:
    """M:2538-2543: the saved word when it is one of WAKE_WORDS, else the first."""
    saved = _squash(_read("wake-model"))
    return saved if saved in WAKE_WORDS else WAKE_WORDS[0]


def get_wake_word_label() -> str:
    """M:2545: the word with spaces instead of underscores (`hey mycroft`)."""
    return get_wake_word().replace("_", " ")


# ------------------------------------------------------------------- api.json

def default_api_config() -> dict:
    return copy.deepcopy(API_DEFAULTS)


def _api_config_error(data):
    """Reason the parsed api.json is unusable, or None."""
    if not isinstance(data, dict):
        return "top level is not an object"
    providers = data.get("providers", [])
    if not isinstance(providers, list):
        return "providers is not a list"
    for i, provider in enumerate(providers):
        if not isinstance(provider, dict):
            return f"providers[{i}] is not an object"
        if provider.get("kind") not in PROVIDER_KINDS:
            return f"providers[{i}] has unknown kind {provider.get('kind')!r}"
        if not isinstance(provider.get("url"), str) or not provider["url"]:
            return f"providers[{i}] has no url"
        for key in ("health_url", "api_key_file", "model"):
            if key in provider and provider[key] is not None and not isinstance(provider[key], str):
                return f"providers[{i}].{key} is not a string"
    local = data.get("local", {})
    if not isinstance(local, dict):
        return "local is not an object"
    for key in _LOCAL_STRING_KEYS:
        if local.get(key) is not None and not isinstance(local.get(key), str):
            return f"local.{key} is not a string"
    for key in _LOCAL_REQUIRED_KEYS:
        if key in local and (not isinstance(local[key], str) or not local[key]):
            return f"local.{key} is not a non-empty string"
    guard = data.get("chord_guard_ms", 0)
    if isinstance(guard, bool) or not isinstance(guard, int) or guard < 0:
        return "chord_guard_ms is not a non-negative integer"
    return None


def load_api_config() -> dict:
    """api.json merged over the SPEC 6.5 defaults. Absent file: defaults, no log.
    Invalid content: one log line, then the defaults."""
    path = setting_path("api.json")
    try:
        with open(path, encoding="utf-8") as f:
            raw = f.read()
    except FileNotFoundError:
        return default_api_config()
    except (OSError, UnicodeDecodeError) as exc:
        log(f"api: cannot read api.json ({exc.__class__.__name__}) - using defaults")
        return default_api_config()
    try:
        data = json.loads(raw)
    except ValueError as exc:
        log(f"api: invalid api.json ({exc}) - using defaults")
        return default_api_config()
    reason = _api_config_error(data)
    if reason:
        log(f"api: invalid api.json ({reason}) - using defaults")
        return default_api_config()
    config = default_api_config()
    if "providers" in data:
        config["providers"] = copy.deepcopy(data["providers"])
    config["local"].update(data.get("local", {}))
    if "chord_guard_ms" in data:
        config["chord_guard_ms"] = data["chord_guard_ms"]
    return config


def ensure_api_json() -> bool:
    """Write the default api.json on first start (SPEC 2). True when it was created."""
    path = setting_path("api.json")
    if path.exists():
        return False
    paths.ensure_dir(paths.lw_home())
    with open(path, "w", encoding="utf-8") as f:
        json.dump(API_DEFAULTS, f, indent=2)
        f.write("\n")
    return True


# ------------------------------------------------------------------- azure.json

# SPEC 6.3 (readAzureConfig, M:678-692). Lua %w is ASCII alphanumeric in the C locale, so the
# classes are spelled out: \w and str.isalnum would also accept Cyrillic and other digits.
_AZURE_ENDPOINT = re.compile(r"https://[A-Za-z0-9.\-]+\.(?:openai|cognitiveservices)\.azure\.com/?\Z")
_AZURE_DEPLOYMENT = re.compile(r"[A-Za-z0-9._\-]+\Z")
_AZURE_KEY = re.compile(r"[A-Za-z0-9_\-]+\Z")


class AzureConfig(dict):
    """A validated azure.json: {endpoint, deployment, apiKey}. A plain dict whose repr hides
    the key, so a log line or traceback that shows the object cannot leak it."""

    def __repr__(self):
        shown = {k: ("***" if k == "apiKey" else v) for k, v in self.items()}
        return f"AzureConfig({shown!r})"


def _azure_config_valid(cfg) -> bool:
    if not isinstance(cfg, dict):
        return False
    endpoint, deployment, key = cfg.get("endpoint"), cfg.get("deployment"), cfg.get("apiKey")
    return (isinstance(endpoint, str) and _AZURE_ENDPOINT.fullmatch(endpoint) is not None
            and isinstance(deployment, str) and _AZURE_DEPLOYMENT.fullmatch(deployment) is not None
            and isinstance(key, str) and _AZURE_KEY.fullmatch(key) is not None)


def read_azure_config():
    """The validated Azure settings, or None when Azure is not configured (SPEC 6.3).

    A missing azure.json is silent. An unreadable or invalid one logs
    `azure: invalid azure.json - skipping cloud fallback` and also counts as not configured.
    The log line never carries a value from the file. Trailing slashes are stripped from the
    endpoint. Read fresh on every call; the pipeline snapshots the result per dictation."""
    try:
        with open(setting_path("azure.json"), encoding="utf-8") as f:
            raw = f.read()
        cfg = json.loads(raw)
    except FileNotFoundError:
        return None
    except (OSError, ValueError, RecursionError):    # unreadable, not UTF-8 (a ValueError), not JSON
        cfg = None
    if not _azure_config_valid(cfg):
        log("azure: invalid azure.json - skipping cloud fallback")
        return None
    return AzureConfig(endpoint=cfg["endpoint"].rstrip("/"), deployment=cfg["deployment"], apiKey=cfg["apiKey"])


# ------------------------------------------------------------------- writes

def set_lang(value) -> str:
    if value not in LANGS:
        raise ValueError(f"unsupported language {value!r}")
    _write("lang", value)
    return value


def set_output_mode(value) -> str:
    if value not in OUTPUT_MODES:
        raise ValueError(f"unsupported output mode {value!r}")
    _write("output", value)
    return value


def set_enter_mode(on) -> str:
    value = "on" if on else "off"
    _write("enter", value)
    return value


def set_model(value) -> str:
    if value != API_MODEL and not (isinstance(value, str) and _MODEL_NAME.match(value)):
        raise ValueError(f"invalid model name {value!r}")
    _write("model", value)
    return value


def set_mic(value) -> str:
    """Pin a capture device by node.name; None or "" selects the system default."""
    value = value or ""
    if any(c in _WS for c in value):
        raise ValueError(f"invalid device name {value!r}")
    _write("mic", value)
    return value


def set_wake_enabled(on) -> str:
    value = "on" if on else "off"
    _write("wake", value)
    return value


def set_wake_word(value) -> str:
    if value not in WAKE_WORDS:
        raise ValueError(f"unsupported wake word {value!r}")
    _write("wake-model", value)
    return value


# ------------------------------------------------------------------- cycling

def cycle_lang() -> str:
    """M:499-504: en, ru, uk, auto, en."""
    following = {"en": "ru", "ru": "uk", "uk": "auto", "auto": "en"}
    return set_lang(following.get(get_lang(), "en"))


def cycle_model() -> str:
    """M:506-521: installed models in sorted order, then API, then around again."""
    models = available_models() + [API_MODEL]
    current = get_model_name()
    following = models[0]
    for i, name in enumerate(models):
        if name == current and i + 1 < len(models):
            following = models[i + 1]
            break
    return set_model(following)


def cycle_output() -> str:
    """M:523-528: paste, type, copy, paste."""
    following = {"paste": "type", "type": "copy"}.get(get_output_mode(), "paste")
    return set_output_mode(following)


def cycle_enter() -> str:
    """M:530-534."""
    return set_enter_mode(not get_enter_mode())
