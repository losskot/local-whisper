"""Settings layer: read rules of SPEC section 2 (T1)."""

import json
import re

import pytest

from localwhisper import config as c
from localwhisper import log as lw_log
from localwhisper import paths, recent


def put(lw_dirs, name, text):
    (lw_dirs.home / name).write_text(text, encoding="utf-8")


def make_models(lw_dirs, *files):
    d = lw_dirs.user_home / "models" / "whisper"
    d.mkdir(parents=True, exist_ok=True)
    for name in files:
        (d / name).write_bytes(b"x")
    return d


# ------------------------------------------------------------------ defaults

def test_defaults_without_any_file():
    assert (c.get_lang(), c.get_output_mode(), c.get_enter_mode(), c.get_model_name()) == ("en", "paste", False, "medium")
    assert c.read_prompt() == ""
    assert c.get_mic() is None
    assert c.get_trigger_spec() == "rightctrl"
    assert c.is_api_mode() is False


# ------------------------------------------------------------------ lang

@pytest.mark.parametrize("raw,expected", [
    ("en", "en"), ("ru\n", "ru"), (" uk \n", "uk"), ("auto", "auto"),
    ("fr", "en"), ("EN", "en"), ("", "en"), ("e n", "en"), ("ru uk", "en"),
])
def test_lang_read_rule(lw_dirs, raw, expected):
    put(lw_dirs, "lang", raw)
    assert c.get_lang() == expected


def test_settings_are_read_fresh(lw_dirs):
    put(lw_dirs, "lang", "ru")
    assert c.get_lang() == "ru"
    put(lw_dirs, "lang", "uk")
    assert c.get_lang() == "uk"
    (lw_dirs.home / "lang").unlink()
    assert c.get_lang() == "en"


# ------------------------------------------------------------------ output / enter

@pytest.mark.parametrize("raw,expected", [
    ("paste", "paste"), ("type\n", "type"), ("copy", "copy"),
    ("TYPE", "paste"), ("clipboard", "paste"), ("", "paste"),
])
def test_output_read_rule(lw_dirs, raw, expected):
    put(lw_dirs, "output", raw)
    assert c.get_output_mode() == expected


@pytest.mark.parametrize("raw,expected", [
    ("on", True), ("on\n", True), (" on ", True),
    ("ON", False), ("off", False), ("yes", False), ("1", False), ("", False), ("onon", False),
])
def test_enter_is_on_only_for_exactly_on(lw_dirs, raw, expected):
    put(lw_dirs, "enter", raw)
    assert c.get_enter_mode() is expected


# ------------------------------------------------------------------ model

def test_model_api_sentinel_needs_no_file(lw_dirs):
    put(lw_dirs, "model", "API\n")
    assert c.get_model_name() == "API"
    assert c.is_api_mode() is True


def test_api_sentinel_is_case_sensitive(lw_dirs):
    put(lw_dirs, "model", "api")
    assert c.get_model_name() == "medium"


def test_saved_model_without_its_file_falls_back_to_medium(lw_dirs):
    make_models(lw_dirs, "ggml-small.bin")
    put(lw_dirs, "model", "base")
    assert c.get_model_name() == "medium"


def test_saved_model_with_its_file_is_used(lw_dirs):
    d = make_models(lw_dirs, "ggml-small.bin", "ggml-large-v3-turbo.bin")
    put(lw_dirs, "model", "large-v3-turbo")
    assert c.get_model_name() == "large-v3-turbo"
    assert c.get_model_path() == d / "ggml-large-v3-turbo.bin"


def test_model_name_cannot_escape_the_models_dir(lw_dirs):
    make_models(lw_dirs, "ggml-small.bin")
    (lw_dirs.user_home / "models" / "ggml-evil.bin").write_bytes(b"x")
    put(lw_dirs, "model", "../ggml-evil")
    assert c.get_model_name() == "medium"


def test_empty_model_file_is_the_default(lw_dirs):
    put(lw_dirs, "model", "  \n")
    assert c.get_model_name() == "medium"


def test_models_dir_from_api_json(lw_dirs, tmp_path):
    custom = tmp_path / "custom-models"
    custom.mkdir()
    (custom / "ggml-tiny.bin").write_bytes(b"x")
    make_models(lw_dirs, "ggml-small.bin")
    put(lw_dirs, "api.json", json.dumps({"local": {"models_dir": str(custom)}}))
    assert c.available_models() == ["tiny"]
    put(lw_dirs, "model", "tiny")
    assert c.get_model_name() == "tiny"


def test_models_dir_prefers_the_first_existing_candidate(lw_dirs):
    make_models(lw_dirs, "ggml-small.bin")
    other = lw_dirs.user_home / "whisper.cpp" / "models"
    other.mkdir(parents=True)
    (other / "ggml-tiny.bin").write_bytes(b"x")
    assert c.available_models() == ["small"]


def test_models_dir_falls_through_to_whisper_cpp(lw_dirs):
    other = lw_dirs.user_home / "whisper.cpp" / "models"
    other.mkdir(parents=True)
    (other / "ggml-tiny.bin").write_bytes(b"x")
    assert c.available_models() == ["tiny"]


def test_available_models_ignores_leftovers_and_sorts(lw_dirs):
    make_models(lw_dirs, "ggml-large-v3-turbo.bin.save", "ggml-small.bin", "ggml-base.bin",
                "ggml-large-v3-turbo.bin", "ggml-medium.bin.bak", "readme.txt", "ggml-.bin", "model.bin")
    assert c.available_models() == ["base", "large-v3-turbo", "small"]


def test_available_models_when_no_directory_exists(lw_dirs):
    assert c.available_models() == []


# ------------------------------------------------------------------ cycling

def test_cycle_lang_order(lw_dirs):
    seen = [c.cycle_lang() for _ in range(5)]
    assert seen == ["ru", "uk", "auto", "en", "ru"]
    assert (lw_dirs.home / "lang").read_text() == "ru"


def test_cycle_lang_from_garbage_goes_to_ru(lw_dirs):
    put(lw_dirs, "lang", "klingon")
    assert c.cycle_lang() == "ru"


def test_cycle_model_appends_api_last_and_wraps(lw_dirs):
    make_models(lw_dirs, "ggml-small.bin", "ggml-base.bin")
    # no saved model: the default `medium` is not in the list, so the cycle starts at the first
    assert [c.cycle_model() for _ in range(5)] == ["base", "small", "API", "base", "small"]
    assert (lw_dirs.home / "model").read_text() == "small"


def test_cycle_model_with_no_models_stays_on_api(lw_dirs):
    assert c.cycle_model() == "API"
    assert c.cycle_model() == "API"


def test_cycle_output_and_enter(lw_dirs):
    assert [c.cycle_output() for _ in range(4)] == ["type", "copy", "paste", "type"]
    assert c.cycle_enter() == "on"
    assert c.get_enter_mode() is True
    assert c.cycle_enter() == "off"
    assert c.get_enter_mode() is False
    assert (lw_dirs.home / "enter").read_text() == "off"


# ------------------------------------------------------------------ writes

def test_setters_write_the_mac_file_format(lw_dirs):
    c.set_lang("uk")
    c.set_output_mode("copy")
    c.set_enter_mode(True)
    c.set_model("API")
    c.set_mic("alsa_input.usb-X.mono")
    got = {n: (lw_dirs.home / n).read_text() for n in ("lang", "output", "enter", "model", "mic")}
    assert got == {"lang": "uk", "output": "copy", "enter": "on", "model": "API", "mic": "alsa_input.usb-X.mono"}
    c.set_mic("")
    assert (lw_dirs.home / "mic").read_text() == ""
    assert c.set_mic(None) == ""


def test_setters_create_the_home_directory(lw_dirs, monkeypatch, tmp_path):
    fresh = tmp_path / "not-yet" / "home"
    monkeypatch.setenv("LW_HOME", str(fresh))
    c.set_lang("ru")
    assert (fresh / "lang").read_text() == "ru"


@pytest.mark.parametrize("setter,value", [
    (c.set_lang, "fr"), (c.set_output_mode, "clipboard"), (c.set_model, "a b"), (c.set_model, "../x"),
    (c.set_model, ""), (c.set_mic, "two words"), (c.set_mic, "a\nb"),
])
def test_setters_reject_invalid_values(lw_dirs, setter, value):
    with pytest.raises(ValueError):
        setter(value)
    assert list(lw_dirs.home.iterdir()) == []


# ------------------------------------------------------------------ prompt

def test_prompt_strips_only_trailing_whitespace(lw_dirs):
    put(lw_dirs, "prompt", "  Привіт, як справи? Hello.\n\n \t")
    assert c.read_prompt() == "  Привіт, як справи? Hello."


# ------------------------------------------------------------------ mic

PW_DUMP = json.dumps([
    {"id": 1, "type": "PipeWire:Interface:Core", "info": {}},
    {"id": 40, "type": "PipeWire:Interface:Node", "info": {"props": {
        "media.class": "Audio/Sink", "node.name": "alsa_output.pci-0000_c5_00.6.analog-stereo"}}},
    {"id": 41, "type": "PipeWire:Interface:Node", "info": {"props": {
        "media.class": "Audio/Source", "node.name": "alsa_input.pci-0000_c5_00.6.analog-stereo",
        "node.description": "Ryzen HD Audio Controller Analog Stereo"}}},
    {"id": 42, "type": "PipeWire:Interface:Node", "info": {"props": {
        "media.class": "Audio/Source", "node.name": "alsa_output.pci-0000_c5_00.6.analog-stereo.monitor"}}},
    {"id": 43, "type": "PipeWire:Interface:Node", "info": {"props": {
        "media.class": "Stream/Output/Audio", "node.name": "FreeRDP"}}},
    {"id": 44, "type": "PipeWire:Interface:Node", "info": {"props": {
        "media.class": "Audio/Source/Virtual", "node.name": "lw_test"}}},
    {"id": 45, "type": "PipeWire:Interface:Device", "info": {"props": {"media.class": "Audio/Source", "node.name": "x"}}},
])


def test_parse_pw_dump_keeps_sources_only():
    assert c.parse_pw_dump(PW_DUMP) == [
        {"name": "alsa_input.pci-0000_c5_00.6.analog-stereo", "description": "Ryzen HD Audio Controller Analog Stereo"},
        {"name": "lw_test", "description": "lw_test"},
    ]
    assert c.parse_pw_dump("not json") == []
    assert c.parse_pw_dump("{}") == []


def test_get_mic_requires_a_connected_device(lw_dirs, monkeypatch):
    monkeypatch.setattr(c, "list_mics", lambda: c.parse_pw_dump(PW_DUMP))
    put(lw_dirs, "mic", "alsa_input.pci-0000_c5_00.6.analog-stereo\n")
    assert c.get_mic() == "alsa_input.pci-0000_c5_00.6.analog-stereo"
    assert c.get_mic_label() == "Ryzen HD Audio Controller Analog Stereo"
    put(lw_dirs, "mic", "alsa_input.unplugged")
    assert c.get_mic() is None
    assert c.get_mic_label() == "System Default"
    put(lw_dirs, "mic", "")
    assert c.get_mic() is None


def test_list_mics_survives_a_missing_pw_dump(monkeypatch):
    def boom(*a, **k):
        raise FileNotFoundError("pw-dump")
    monkeypatch.setattr(c.subprocess, "run", boom)
    assert c.list_mics() == []


# ------------------------------------------------------------------ trigger

@pytest.mark.parametrize("raw,expected", [
    ("", "rightctrl"), ("rightctrl", "rightctrl"), ("RightCtrl\n", "rightctrl"),
    ("leftalt", "leftalt"), ("leftctrl+leftalt", "leftctrl+leftalt"), ("capslock", "capslock"),
    (" right ctrl ", "rightctrl"),
])
def test_trigger_valid_values(lw_dirs, raw, expected):
    put(lw_dirs, "trigger", raw)
    assert c.get_trigger_spec() == expected
    assert not (lw_dirs.state / "whisper-dictate.log").exists()


@pytest.mark.parametrize("raw", ["banana", "ctrl+", "+a", "a++b", "right-ctrl", "btn_left"])
def test_trigger_invalid_value_logs_and_falls_back(lw_dirs, raw):
    put(lw_dirs, "trigger", raw)
    assert c.get_trigger_spec() == "rightctrl"
    assert "trigger: invalid trigger" in (lw_dirs.state / "whisper-dictate.log").read_text()


# ------------------------------------------------------------------ api.json

def test_api_config_defaults_when_absent(lw_dirs):
    cfg = c.load_api_config()
    assert cfg == c.API_DEFAULTS
    assert cfg is not c.API_DEFAULTS
    cfg["providers"].clear()
    cfg["local"]["server_url"] = "changed"
    assert c.load_api_config() == c.API_DEFAULTS
    assert not (lw_dirs.state / "whisper-dictate.log").exists()


def test_api_config_merges_a_partial_file(lw_dirs):
    put(lw_dirs, "api.json", json.dumps({
        "providers": [{"kind": "openai", "url": "http://127.0.0.1:9/v1/audio/transcriptions", "api_key_file": "~/k"}],
        "local": {"server_url": "http://127.0.0.1:8003/inference", "whisper_cli": "/opt/whisper-cli"},
        "chord_guard_ms": 0,
    }))
    cfg = c.load_api_config()
    assert cfg["providers"][0]["kind"] == "openai"
    assert cfg["local"]["whisper_cli"] == "/opt/whisper-cli"
    assert cfg["local"]["fallback_model"] == "large-v3-turbo"     # untouched keys keep their defaults
    assert cfg["chord_guard_ms"] == 0


def test_api_config_empty_provider_list_is_allowed(lw_dirs):
    put(lw_dirs, "api.json", json.dumps({"providers": []}))
    assert c.load_api_config()["providers"] == []


@pytest.mark.parametrize("content", [
    "{not json", "[]", "null",
    json.dumps({"providers": [{"kind": "ftp", "url": "x"}]}),
    json.dumps({"providers": [{"kind": "whispercpp"}]}),
    json.dumps({"providers": "whispercpp"}),
    json.dumps({"local": []}),
    json.dumps({"local": {"models_dir": 5}}),
    json.dumps({"local": {"server_url": ""}}),
    json.dumps({"chord_guard_ms": -1}),
    json.dumps({"chord_guard_ms": True}),
])
def test_api_config_invalid_logs_and_uses_defaults(lw_dirs, content):
    put(lw_dirs, "api.json", content)
    assert c.load_api_config() == c.API_DEFAULTS
    assert "api: invalid api.json" in (lw_dirs.state / "whisper-dictate.log").read_text()


def test_ensure_api_json_writes_defaults_once(lw_dirs):
    assert c.ensure_api_json() is True
    assert json.loads((lw_dirs.home / "api.json").read_text()) == c.API_DEFAULTS
    put(lw_dirs, "api.json", json.dumps({"chord_guard_ms": 100}))
    assert c.ensure_api_json() is False
    assert json.loads((lw_dirs.home / "api.json").read_text()) == {"chord_guard_ms": 100}


# ------------------------------------------------------------------ recent.json

def test_recent_round_trip(lw_dirs):
    recent.entries.clear()
    first = {"text": "Привіт, світе", "time": 1765000000, "inserted": True, "app": "org.gnome.Terminal"}
    second = {"text": "Hello", "time": 1765000100, "inserted": False, "app": ""}
    recent.add(first)
    recent.add(second)
    on_disk = json.loads((lw_dirs.home / "recent.json").read_text(encoding="utf-8"))
    assert on_disk == [second, first]
    holder = recent.entries                 # a holder of the list must see reloads
    recent.entries.clear()
    assert recent.load() is holder
    assert holder == [second, first]


def test_recent_is_capped_at_ten_newest_first(lw_dirs):
    recent.entries.clear()
    for i in range(14):
        recent.add({"text": f"t{i}", "time": i, "inserted": True, "app": ""})
    assert [e["text"] for e in recent.entries] == [f"t{i}" for i in range(13, 3, -1)]
    assert len(json.loads((lw_dirs.home / "recent.json").read_text())) == 10


def test_recent_missing_file_is_empty_and_corrupt_file_is_ignored(lw_dirs):
    recent.entries[:] = [{"text": "stale"}]
    assert recent.load() == []
    recent.entries[:] = [{"text": "kept"}]
    put(lw_dirs, "recent.json", "{ this is not json")
    assert recent.load() == [{"text": "kept"}]
    put(lw_dirs, "recent.json", json.dumps({"a": 1}))
    assert recent.load() == [{"text": "kept"}]
    put(lw_dirs, "recent.json", json.dumps([{"text": "ok"}, "junk", 3]))
    assert recent.load() == [{"text": "ok"}]


# ------------------------------------------------------------------ log format

LOG_LINE = re.compile(r"^\[\d\d:\d\d:\d\d\] ")


def test_log_line_format(lw_dirs):
    lw_log.log("loaded (trigger=rightctrl, lang=en)")
    lw_log.log("second\nline with newline")
    lines = (lw_dirs.state / "whisper-dictate.log").read_text().splitlines()
    assert len(lines) == 2
    assert all(LOG_LINE.match(line) for line in lines)
    assert lines[0].endswith("] loaded (trigger=rightctrl, lang=en)")
    assert lines[1].endswith("] second line with newline")
