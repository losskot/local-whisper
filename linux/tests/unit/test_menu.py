"""The menu of the top-bar icon (PLAN T13, SPEC 11.2): the model, the clicks, the recent
dictations, and the daemon serving it over the socket.

Everything runs against temporary `LW_*` directories and `HOME`. Capture devices come from a
fixture shaped like this machine's `pw-dump` (or are injected), the recorder is the real recorder
process on a `file:` source, the UI client is `FakeShell`, and a pasted recent dictation goes to
the in-memory sink or through the real `Inserter` to `FakeShell` with a runner that refuses to
start any process. Nothing reaches a clipboard, a keyboard, a notification daemon or a speaker.
"""

import asyncio
import json
import time
from pathlib import Path

import pytest

from localwhisper import config, menu, paths, recent
from localwhisper.daemon import Options
from localwhisper.menu import Menu, MenuError, age_text, build_menu, recent_title, validate_model
from tests.unit.mockhttp import MockServer
from tests.unit.test_daemon import HELLO_WAV, SPEED, WINDOW_A, WINDOW_B, point_at, running, says
from tests.unit.uiwire import FakeShell, log_text, until

PW_DUMP_SAMPLE = Path(__file__).with_name("pw_dump_sample.json")
NOW = 1_800_000_000.0
ALL_IDS = ("lang", "model", "output", "mic", "wakeword")


@pytest.fixture(autouse=True)
def clean_state(tmp_path, monkeypatch):
    """No process of this machine is found by name (no pw-dump, no whisper-cli) and the
    module-level recent list starts and ends empty."""
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    recent.entries.clear()
    yield
    recent.entries.clear()


def pw_dump_objects():
    return json.loads(PW_DUMP_SAMPLE.read_text(encoding="utf-8"))


def node(obj_id, media_class, name, description=None):
    props = {"media.class": media_class, "node.name": name}
    if description:
        props["node.description"] = description
    return {"id": obj_id, "type": "PipeWire:Interface:Node", "info": {"props": props}}


MICS = config.parse_pw_dump(json.dumps(pw_dump_objects()))
PCI_MIC, USB_MIC = (m["name"] for m in MICS)


def entry(text, ago=10, inserted=True, app="gedit"):
    return {"text": text, "time": int(NOW - ago), "inserted": inserted, "app": app}


def put(name, content):
    (paths.lw_home() / name).write_text(content, encoding="utf-8")


def stored(name):
    return (paths.lw_home() / name).read_bytes()


def flat(model):
    """id -> node for every node of the tree."""
    found = {}
    for top in model["items"]:
        found[top["id"]] = top
        for child in top.get("children", ()):
            found[child["id"]] = child
    return found


def shown(model):
    """The ids of the nodes that are not separators, top level only."""
    return [i["id"] for i in model["items"] if i["type"] != "separator"]


def checked(model, parent):
    return [c["id"] for c in flat(model)[parent]["children"] if c["checked"]]


def make_models(lw_dirs, *names):
    folder = lw_dirs.user_home / "models" / "whisper"
    folder.mkdir(parents=True, exist_ok=True)
    for name in names:
        (folder / name).write_bytes(b"")


class FakeWake:
    def __init__(self, installed=True, status="OFF"):
        self.installed = installed
        self.status = status
        self.calls = []

    def status_label(self):
        return self.status

    def start(self, reason):
        self.calls.append(("start", reason))

    def stop(self, reason):
        self.calls.append(("stop", reason))


class Rig:
    """A `Menu` with recording callbacks."""

    def __init__(self, **kwargs):
        self.pasted, self.notes, self.stops, self.reloads = [], [], [], []
        kwargs.setdefault("paste", self.pasted.append)
        kwargs.setdefault("paste_delay", 0)
        self.menu = Menu(notify=lambda text, title: self.notes.append((title, text)),
                         emergency_stop=lambda: self.stops.append(1), reload_actions=lambda: self.reloads.append(1),
                         mics=lambda: MICS, clock=lambda: NOW, **kwargs)


# ================================================================ the model: the plan's acceptance and the structure

def test_the_first_eight_titles_are_the_ones_of_the_plan():
    model = build_menu(recording=False, mics=[], models=[])
    assert [i["title"] for i in model["items"] if i["type"] != "separator"][:8] == [
        "Idle", "Language: EN", "Model: medium", "Output: PASTE", "Enter after insert: OFF", "Mic: System Default",
        "Voice trigger: not installed", "Wake word: hey mycroft"]


def test_the_structure_without_recent_dictations_follows_the_spec_order():
    model = build_menu(mics=MICS, models=[])
    assert [i["id"] for i in model["items"]] == [
        "status", "separator:1", "lang", "model", "output", "enter:toggle", "mic", "wake:toggle", "wakeword",
        "separator:2", "actions:reload", "separator:3", "emergency"]
    assert [i["type"] for i in model["items"]] == [
        "header", "separator", "submenu", "submenu", "submenu", "item", "submenu", "item", "submenu",
        "separator", "item", "separator", "item"]
    assert [i["title"] for i in model["items"] if i["id"] in ("actions:reload", "emergency")] == [
        "Reload Actions", "Emergency Stop"]


def test_the_recent_dictations_come_after_the_wake_items_with_a_separator_and_a_caption():
    model = build_menu(mics=[], models=[], now=NOW, entries=[entry("one"), entry("two", 70)])
    assert [i["id"] for i in model["items"]][8:] == [
        "wakeword", "separator:2", "recent-header", "recent:0", "recent:1", "separator:3", "actions:reload",
        "separator:4", "emergency"]
    caption = flat(model)["recent-header"]
    assert (caption["type"], caption["title"], caption["disabled"]) == ("header", "Recent Dictations", True)
    assert not any(i["id"].startswith("recent") for i in build_menu(mics=[], models=[], entries=[])["items"])


def test_the_recording_icon_and_header_replace_idle():
    idle, rec = build_menu(False, mics=[], models=[]), build_menu(True, mics=[], models=[])
    assert (idle["icon"], flat(idle)["status"]["title"]) == ("idle", "Idle")
    assert (rec["icon"], flat(rec)["status"]["title"]) == ("recording", "● Recording...")
    assert flat(rec)["status"]["disabled"] is True and flat(rec)["status"]["type"] == "header"
    assert menu.icon_name(True) == "recording" and menu.icon_name(False) == "idle"


def test_every_variant_of_the_model_passes_the_shape_check_and_is_plain_json(lw_dirs):
    make_models(lw_dirs, "ggml-small.bin", "ggml-tiny.bin")
    put("model", "API")
    put("mic", PCI_MIC)
    put("enter", "on")
    wake = FakeWake()
    variants = [
        build_menu(),
        build_menu(True, mics=MICS),
        build_menu(mics=MICS, entries=[entry("a" * 90, ago=4000, inserted=False), entry("b")], now=NOW),
        build_menu(mics=MICS, wake=wake),
        build_menu(mics=[], models=[], wake=FakeWake(installed=False)),
    ]
    for model in variants:
        validate_model(model)
        assert json.loads(json.dumps(model, ensure_ascii=False)) == model
        ids = [i["id"] for i in model["items"]] + [c["id"] for i in model["items"] for c in i.get("children", ())]
        assert len(ids) == len(set(ids))


def test_validate_model_rejects_what_a_client_could_not_draw():
    good = build_menu(mics=[], models=[])
    validate_model(good)

    def broken(change):
        model = json.loads(json.dumps(good))
        change(model)
        with pytest.raises(ValueError):
            validate_model(model)

    broken(lambda m: m.update(icon="red"))
    broken(lambda m: m.update(items=[]))
    broken(lambda m: m["items"][0].update(disabled=False))                        # a header is disabled
    broken(lambda m: m["items"][0].pop("checked"))
    broken(lambda m: m["items"][1].update(title="-"))                             # a separator has two keys
    broken(lambda m: m["items"][2].update(id="status"))                           # ids repeat
    broken(lambda m: m["items"][2].update(children=[]))
    broken(lambda m: m["items"][2].update(checked=True))
    broken(lambda m: m["items"][2]["children"][0].update(type="submenu"))
    broken(lambda m: m["items"][5].update(children=[]))                           # only a submenu has children
    broken(lambda m: m["items"][5].update(title=""))
    broken(lambda m: m["items"][5].update(checked="yes"))
    broken(lambda m: m["items"][5].update(type="button"))
    broken(lambda m: m["items"][3]["children"].append(dict(m["items"][3]["children"][0])))


# ================================================================ the model: the submenus and their check marks

def test_the_language_submenu_checks_the_current_value_and_an_invalid_file_means_en():
    model = build_menu(mics=[], models=[])
    assert [(c["id"], c["title"]) for c in flat(model)["lang"]["children"]] == [
        ("lang:en", "EN"), ("lang:ru", "RU"), ("lang:uk", "UK"), ("lang:auto", "AUTO")]
    assert checked(model, "lang") == ["lang:en"]
    put("lang", "uk\n")
    model = build_menu(mics=[], models=[])
    assert flat(model)["lang"]["title"] == "Language: UK" and checked(model, "lang") == ["lang:uk"]
    put("lang", "klingon")
    assert flat(build_menu(mics=[], models=[]))["lang"]["title"] == "Language: EN"


def test_the_model_submenu_lists_installed_models_sorted_then_api_and_checks_the_current_one(lw_dirs):
    make_models(lw_dirs, "ggml-small.bin", "ggml-large-v3.bin", "ggml-large-v3-turbo.bin.save", "ggml-tiny.bin", "notes.txt")
    put("model", "small")
    model = build_menu(mics=[])
    assert [(c["id"], c["title"]) for c in flat(model)["model"]["children"]] == [
        ("model:large-v3", "large-v3"), ("model:small", "small"), ("model:tiny", "tiny"),
        ("model:API", "API (auto-fallback)")]
    assert flat(model)["model"]["title"] == "Model: small" and checked(model, "model") == ["model:small"]


def test_api_mode_shows_the_auto_fallback_label_and_checks_the_api_entry(lw_dirs):
    make_models(lw_dirs, "ggml-small.bin")
    put("model", "API\n")
    model = build_menu(mics=[])
    assert flat(model)["model"]["title"] == "Model: API (auto-fallback)"
    assert checked(model, "model") == ["model:API"]


def test_a_saved_model_that_is_not_installed_shows_the_default_and_checks_nothing(lw_dirs):
    make_models(lw_dirs, "ggml-small.bin")
    put("model", "gone")
    model = build_menu(mics=[])
    assert flat(model)["model"]["title"] == "Model: medium" and checked(model, "model") == []


def test_the_output_submenu_and_the_enter_toggle():
    model = build_menu(mics=[], models=[])
    assert [(c["id"], c["title"]) for c in flat(model)["output"]["children"]] == [
        ("output:paste", "PASTE"), ("output:type", "TYPE"), ("output:copy", "COPY")]
    assert checked(model, "output") == ["output:paste"]
    enter = flat(model)["enter:toggle"]
    assert (enter["title"], enter["checked"], enter["type"]) == ("Enter after insert: OFF", False, "item")
    put("output", "copy")
    put("enter", "on")
    model = build_menu(mics=[], models=[])
    assert flat(model)["output"]["title"] == "Output: COPY" and checked(model, "output") == ["output:copy"]
    enter = flat(model)["enter:toggle"]
    assert (enter["title"], enter["checked"]) == ("Enter after insert: ON", True)


def test_the_mic_submenu_lists_the_default_then_every_capture_device_and_checks_the_pinned_one():
    model = build_menu(mics=MICS, models=[])
    assert [(c["id"], c["title"]) for c in flat(model)["mic"]["children"]] == [
        ("mic:", "System Default"), (f"mic:{PCI_MIC}", "Ryzen HD Audio Controller Analog Stereo"),
        (f"mic:{USB_MIC}", "AB13X Headset Adapter Mono")]
    assert flat(model)["mic"]["title"] == "Mic: System Default" and checked(model, "mic") == ["mic:"]
    put("mic", USB_MIC + "\n")
    model = build_menu(mics=MICS, models=[])
    assert flat(model)["mic"]["title"] == "Mic: AB13X Headset Adapter Mono"
    assert checked(model, "mic") == [f"mic:{USB_MIC}"]


def test_a_pinned_device_that_is_unplugged_counts_as_the_system_default():
    put("mic", "alsa_input.unplugged")
    model = build_menu(mics=MICS, models=[])
    assert flat(model)["mic"]["title"] == "Mic: System Default" and checked(model, "mic") == ["mic:"]


def test_the_menu_asks_pipewire_once_per_build(monkeypatch):
    calls = []
    monkeypatch.setattr(config, "list_mics", lambda: calls.append(1) or MICS)
    put("mic", PCI_MIC)
    build_menu(models=[])
    assert len(calls) == 1


# ================================================================ the wake items

def test_without_a_listener_the_wake_items_are_disabled_and_say_not_installed():
    for wake in (None, FakeWake(installed=False)):
        model = build_menu(mics=[], models=[], wake=wake)
        trigger, word = flat(model)["wake:toggle"], flat(model)["wakeword"]
        assert (trigger["title"], trigger["disabled"], trigger["checked"]) == ("Voice trigger: not installed", True, False)
        assert (word["title"], word["disabled"]) == ("Wake word: hey mycroft", True)
        assert [(c["id"], c["title"], c["disabled"]) for c in word["children"]] == [
            ("wakeword:hey_mycroft", "hey mycroft", True), ("wakeword:hey_jarvis", "hey jarvis", True),
            ("wakeword:hey_rhasspy", "hey rhasspy", True)]


def test_a_file_that_says_on_does_not_check_a_voice_trigger_that_is_not_installed():
    put("wake", "on")
    assert flat(build_menu(mics=[], models=[]))["wake:toggle"]["checked"] is False


def test_with_a_listener_the_wake_items_are_live_and_follow_the_files():
    wake = FakeWake(status="OFF")
    model = build_menu(mics=[], models=[], wake=wake)
    trigger, word = flat(model)["wake:toggle"], flat(model)["wakeword"]
    assert (trigger["title"], trigger["disabled"], trigger["checked"]) == ("Voice trigger: OFF", False, False)
    assert word["disabled"] is False and all(not c["disabled"] for c in word["children"])
    put("wake", "on")
    put("wake-model", "hey_jarvis")
    wake.status = "ON · hey jarvis"
    model = build_menu(mics=[], models=[], wake=wake)
    assert (flat(model)["wake:toggle"]["title"], flat(model)["wake:toggle"]["checked"]) == ("Voice trigger: ON · hey jarvis", True)
    assert flat(model)["wakeword"]["title"] == "Wake word: hey jarvis" and checked(model, "wakeword") == ["wakeword:hey_jarvis"]


def test_wake_settings_follow_the_mac_read_rules():
    assert config.get_wake_enabled() is False and config.get_wake_word() == "hey_mycroft"
    put("wake", " on \n")
    put("wake-model", "hey_rhasspy\n")
    assert config.get_wake_enabled() is True
    assert (config.get_wake_word(), config.get_wake_word_label()) == ("hey_rhasspy", "hey rhasspy")
    put("wake", "ON")
    put("wake-model", "alexa")
    assert config.get_wake_enabled() is False and config.get_wake_word() == "hey_mycroft"
    assert config.set_wake_enabled(True) == "on" and stored("wake") == b"on"
    assert config.set_wake_word("hey_jarvis") == "hey_jarvis" and stored("wake-model") == b"hey_jarvis"
    with pytest.raises(ValueError):
        config.set_wake_word("alexa")
    assert stored("wake-model") == b"hey_jarvis"


# ================================================================ recent dictations: titles

@pytest.mark.parametrize("ago, age", [(0, "just now"), (59, "just now"), (60, "1m ago"), (300, "5m ago"),
                                      (3599, "59m ago"), (3600, "1h ago"), (3 * 3600 + 5, "3h ago"),
                                      (49 * 3600, "49h ago"), (-5, "just now")])
def test_the_age_strings_use_integer_division(ago, age):
    assert age_text(ago) == age


def test_a_recent_title_has_the_icon_the_preview_and_two_spaces_before_the_age():
    assert recent_title(entry("Hello world", 5), NOW) == "⏎ Hello world  just now"
    assert recent_title(entry("Hello world", 300), NOW) == "⏎ Hello world  5m ago"
    assert recent_title(entry("Hello world", 3 * 3600), NOW) == "⏎ Hello world  3h ago"
    assert recent_title(entry("Not typed", 5, inserted=False), NOW) == "⚡ Not typed  just now"
    assert recent_title({"text": "x", "time": int(NOW), "app": "y"}, NOW) == "⚡ x  just now"      # no `inserted`


def test_the_title_is_the_item_title_in_the_model_with_the_index_in_the_id():
    model = build_menu(mics=[], models=[], now=NOW, entries=[entry("newest", 5), entry("older", 300, False)])
    assert (flat(model)["recent:0"]["title"], flat(model)["recent:1"]["title"]) == ("⏎ newest  just now", "⚡ older  5m ago")
    assert flat(model)["recent:0"]["type"] == "item" and flat(model)["recent:0"]["disabled"] is False


def test_a_41_character_text_is_cut_to_37_characters_plus_dots_and_a_40_character_text_is_not():
    text41 = "".join(chr(ord("a") + i % 26) for i in range(41))
    title = recent_title(entry(text41), NOW)
    assert title == f"⏎ {text41[:37]}...  just now" and len(text41[:37]) == 37
    assert recent_title(entry(text41[:40]), NOW) == f"⏎ {text41[:40]}  just now"
    cyrillic = "ж" * 41                                                # characters, not UTF-8 bytes
    assert recent_title(entry(cyrillic), NOW) == f"⏎ {'ж' * 37}...  just now"
    assert recent_title(entry("ж" * 40), NOW) == f"⏎ {'ж' * 40}  just now"


def test_unusable_entries_are_left_out_and_the_others_keep_their_index():
    entries = [entry("good"), {"time": 1}, {"text": "", "time": 1}, {"text": "no time"}, {"text": 5, "time": 1},
               {"text": "bool time", "time": True}, "junk", None, entry("also good")]
    model = build_menu(mics=[], models=[], now=NOW, entries=entries)
    assert [i["id"] for i in model["items"] if i["id"].startswith("recent:")] == ["recent:0", "recent:8"]


# ================================================================ recent.json

def test_recent_json_is_capped_at_ten_on_add_and_on_load():
    for i in range(13):
        recent.add(entry(f"text {i}"))
    assert len(recent.entries) == 10 and recent.entries[0]["text"] == "text 12" and recent.entries[-1]["text"] == "text 3"
    assert len(json.loads(stored("recent.json"))) == 10
    put("recent.json", json.dumps([entry(f"file {i}") for i in range(12)]))
    recent.load()
    assert len(recent.entries) == 10 and recent.entries[0]["text"] == "file 0"


def test_recent_json_survives_a_corrupt_file_and_keeps_what_was_loaded():
    recent.add(entry("kept"))
    for bad in ("{not json", "", '{"a": 1}', "42", b"\xff\xfe\x00".decode("latin-1")):
        put("recent.json", bad)
        assert [e["text"] for e in recent.load()] == ["kept"]
    recent.entries.clear()
    put("recent.json", "{not json")
    assert recent.load() == []
    assert build_menu(mics=[], models=[])["items"][-1]["id"] == "emergency"          # the menu still builds
    put("recent.json", json.dumps([entry("ok"), "junk", 3, None]))
    assert [e["text"] for e in recent.load()] == ["ok"]
    (paths.lw_home() / "recent.json").unlink()
    assert recent.load() == []


def test_recent_json_round_trips_cyrillic_text_unescaped():
    recent.add(entry("Привіт, світе"))
    assert "Привіт, світе" in stored("recent.json").decode("utf-8")
    recent.entries.clear()
    assert recent.load()[0]["text"] == "Привіт, світе"
    assert recent.entries is recent.load()                 # populated in place, never rebound


# ================================================================ pw-dump

def test_the_pw_dump_parser_keeps_audio_sources_and_leaves_out_monitors_and_streams():
    objects = pw_dump_objects()
    objects += [
        node(200, "Audio/Source", "alsa_output.pci-0000_c5_00.6.analog-stereo.monitor", "Monitor of Ryzen"),
        node(201, "Audio/Source/Virtual", "lw_test"),
        node(202, "Stream/Input/Audio", "pw-record"),                      # the daemon's own capture stream
        node(203, "Video/Source", "v4l2_input.pci-0000_00_14.0-usb-0_1"),
        {"id": 204, "type": "PipeWire:Interface:Device", "info": {"props": {"media.class": "Audio/Source", "node.name": "dev"}}},
        {"id": 205, "type": "PipeWire:Interface:Node", "info": {"props": {"media.class": "Audio/Source"}}},      # no name
        {"id": 206, "type": "PipeWire:Interface:Node", "info": None},
    ]
    parsed = config.parse_pw_dump(json.dumps(objects))
    assert parsed == [
        {"name": PCI_MIC, "description": "Ryzen HD Audio Controller Analog Stereo"},
        {"name": USB_MIC, "description": "AB13X Headset Adapter Mono"},
        {"name": "lw_test", "description": "lw_test"},
    ]
    assert not any(m["name"].endswith(".monitor") for m in parsed)
    assert config.parse_pw_dump("not json") == [] and config.parse_pw_dump('{"a": 1}') == []


def test_the_sample_is_shaped_like_this_machines_pw_dump():
    kinds = {(o["type"], o["info"]["props"].get("media.class")) for o in pw_dump_objects()}
    assert ("PipeWire:Interface:Node", "Audio/Source") in kinds and ("PipeWire:Interface:Node", "Audio/Sink") in kinds
    assert [m["name"] for m in MICS] == [PCI_MIC, USB_MIC] and PCI_MIC.startswith("alsa_input.")


def test_get_mic_with_a_device_list_does_not_run_pw_dump(monkeypatch):
    monkeypatch.setattr(config, "list_mics", lambda: pytest.fail("pw-dump was asked"))
    put("mic", PCI_MIC)
    assert config.get_mic(MICS) == PCI_MIC
    assert config.get_mic_label(MICS) == "Ryzen HD Audio Controller Analog Stereo"
    assert config.get_mic([]) is None and config.get_mic_label([]) == "System Default"


# ================================================================ clicks: the settings files

def click(rig, item_id):
    return rig.menu.click(item_id)


def test_clicking_a_language_writes_it_in_the_mac_format():
    rig = Rig()
    assert click(rig, "lang:ru") is True
    assert stored("lang") == b"ru" and config.get_lang() == "ru"
    for value in ("uk", "auto", "en"):
        click(rig, f"lang:{value}")
        assert stored("lang") == value.encode()


def test_clicking_the_api_entry_writes_the_sentinel_and_clicking_a_model_writes_its_name(lw_dirs):
    make_models(lw_dirs, "ggml-small.bin")
    rig = Rig()
    click(rig, "model:API")
    assert stored("model") == b"API" and config.is_api_mode()
    click(rig, "model:small")
    assert stored("model") == b"small" and config.get_model_name() == "small"


def test_clicking_an_output_mode_writes_it():
    rig = Rig()
    for value in ("type", "copy", "paste"):
        click(rig, f"output:{value}")
        assert stored("output") == value.encode()


def test_the_enter_toggle_flips_the_file_between_on_and_off():
    rig = Rig()
    assert config.get_enter_mode() is False
    assert click(rig, "enter:toggle") is True and stored("enter") == b"on" and config.get_enter_mode() is True
    click(rig, "enter:toggle")
    assert stored("enter") == b"off" and config.get_enter_mode() is False


def test_clicking_the_system_default_mic_writes_an_empty_file_and_a_device_writes_its_node_name():
    rig = Rig()
    put("mic", PCI_MIC)
    assert click(rig, "mic:") is True
    assert (paths.lw_home() / "mic").exists() and stored("mic") == b""
    click(rig, f"mic:{USB_MIC}")
    assert stored("mic") == USB_MIC.encode()
    assert config.get_mic(MICS) == USB_MIC


def test_a_click_that_the_settings_layer_refuses_changes_nothing():
    rig = Rig()
    put("lang", "ru")
    put("mic", PCI_MIC)
    put("model", "API")
    for bad in ("lang:xx", "lang:", "lang:EN", "output:shout", "model:", "model:a b", "model:../x", "mic:two words"):
        with pytest.raises(MenuError):
            click(rig, bad)
    assert (stored("lang"), stored("mic"), stored("model")) == (b"ru", PCI_MIC.encode(), b"API")
    assert not (paths.lw_home() / "output").exists() and not (paths.lw_home() / "enter").exists()


@pytest.mark.parametrize("bad", ["", "nope", "status", "lang", "model", "mic", "output", "wakeword", "recent-header",
                                 "separator:1", "recent:", "recent:x", "recent:-1", "recent:1.5", "enter", "enter:on",
                                 "emergency:now", "actions", "actions:other", None, 5, ["lang:ru"]])
def test_an_id_that_is_not_a_click_target_is_refused(bad):
    rig = Rig()
    with pytest.raises(MenuError):
        click(rig, bad)
    assert not list(paths.lw_home().iterdir()) and rig.stops == [] and rig.reloads == [] and rig.pasted == []


def test_the_emergency_stop_and_the_reload_call_their_callbacks_and_write_nothing():
    rig = Rig()
    assert click(rig, "emergency") is False and rig.stops == [1]
    assert click(rig, "actions:reload") is False and rig.reloads == [1]
    assert not list(paths.lw_home().iterdir())
    bare = Menu()
    for item_id in ("emergency", "actions:reload", "recent:0"):
        with pytest.raises(MenuError):
            bare.click(item_id)


def test_every_id_of_the_model_is_clickable_or_documented_as_not(lw_dirs):
    """Each `item` of a full model is accepted by `click`; headers, separators and submenu
    parents are refused. Pasting needs a loop, so that one runs inside one."""
    make_models(lw_dirs, "ggml-small.bin")
    recent.add(entry("a recent one"))
    rig = Rig(wake=FakeWake())

    async def body():
        model = rig.menu.build()
        validate_model(model)
        for top in model["items"]:
            nodes = top.get("children") or [top]
            for n in nodes:
                if n["type"] == "item":
                    click(rig, n["id"])
                elif n["type"] != "submenu":
                    with pytest.raises(MenuError):
                        click(rig, n["id"])
            if top["type"] == "submenu":
                with pytest.raises(MenuError):
                    click(rig, top["id"])
        await asyncio.sleep(0.01)
    asyncio.run(body())
    assert rig.pasted == ["a recent one"] and rig.stops == [1] and rig.reloads == [1]


# ================================================================ clicks: the wake items

def test_clicking_the_voice_trigger_toggles_the_file_and_starts_or_stops_the_listener():
    wake = FakeWake()
    rig = Rig(wake=wake)
    assert click(rig, "wake:toggle") is True
    assert stored("wake") == b"on" and wake.calls == [("start", "enabled from menu")]
    click(rig, "wake:toggle")
    assert stored("wake") == b"off" and wake.calls[-1] == ("stop", "disabled from menu")


def test_clicking_a_wake_word_writes_it_and_restarts_the_listener_only_when_it_is_on():
    wake = FakeWake()
    rig = Rig(wake=wake)
    click(rig, "wakeword:hey_jarvis")
    assert stored("wake-model") == b"hey_jarvis" and wake.calls == []
    put("wake", "on")
    click(rig, "wakeword:hey_rhasspy")
    assert stored("wake-model") == b"hey_rhasspy"
    assert wake.calls == [("stop", "switching wake word"), ("start", "wake word changed to hey_rhasspy")]
    with pytest.raises(MenuError):
        click(rig, "wakeword:alexa")
    assert stored("wake-model") == b"hey_rhasspy"


def test_the_wake_clicks_are_refused_while_nothing_is_installed():
    for wake in (None, FakeWake(installed=False)):
        rig = Rig(wake=wake)
        for item_id in ("wake:toggle", "wakeword:hey_jarvis"):
            with pytest.raises(MenuError, match="not installed"):
                click(rig, item_id)
        assert not (paths.lw_home() / "wake").exists() and not (paths.lw_home() / "wake-model").exists()


# ================================================================ clicks: recent dictations

def test_clicking_a_recent_dictation_pastes_it_and_then_notifies_pasted_with_the_text(run):
    recent.add(entry("older"))
    recent.add(entry("Привіт, світе"))
    rig = Rig()

    async def body():
        assert click(rig, "recent:0") is False
        assert rig.pasted == [] and rig.notes == []                  # a task: nothing happens inside the click
        await until(lambda: rig.notes)
    run(body())
    assert rig.pasted == ["Привіт, світе"] and rig.notes == [("Pasted", "Привіт, світе")]


def test_the_paste_waits_for_the_panel_to_give_the_focus_back(run):
    recent.add(entry("later"))
    rig = Rig(paste_delay=0.2)

    async def body():
        started = time.monotonic()
        click(rig, "recent:0")
        await asyncio.sleep(0.05)
        assert rig.pasted == []
        await until(lambda: rig.notes)
        assert time.monotonic() - started >= 0.19
    run(body())


def test_a_coroutine_paste_is_awaited_before_the_notification(run):
    recent.add(entry("slow"))
    order = []

    async def paste(text):
        order.append("start")
        await asyncio.sleep(0.02)
        order.append("done")

    rig = Rig(paste=paste)
    rig.menu._notify = lambda text, title: order.append(f"notify {title}")

    async def body():
        click(rig, "recent:0")
        await until(lambda: len(order) == 3)
    run(body())
    assert order == ["start", "done", "notify Pasted"]


def test_a_failed_paste_is_logged_and_does_not_claim_success(run):
    recent.add(entry("lost"))

    def paste(text):
        raise RuntimeError("no keys")

    rig = Rig(paste=paste)

    async def body():
        click(rig, "recent:0")
        await until(lambda: "menu: pasting a recent dictation failed (RuntimeError: no keys)" in log_text())
        await asyncio.sleep(0.02)
    run(body())
    assert rig.notes == []


def test_a_recent_index_that_does_not_exist_or_is_unusable_is_refused(run):
    recent.entries.extend([entry("only"), {"text": "", "time": 1}])
    rig = Rig()

    async def body():
        for bad in ("recent:2", "recent:99", "recent:1"):
            with pytest.raises(MenuError, match="no recent dictation"):
                click(rig, bad)
        await asyncio.sleep(0.01)
    run(body())
    assert rig.pasted == []


def test_a_recent_id_names_the_entry_of_the_list_as_it_is_now(run):
    """A dictation that arrives after the menu was drawn shifts the indices (see the module docstring)."""
    recent.add(entry("first"))
    rig = Rig()
    recent.add(entry("second"))

    async def body():
        click(rig, "recent:1")
        await until(lambda: rig.notes)
    run(body())
    assert rig.pasted == ["first"]


def test_shutdown_cancels_a_paste_that_has_not_started(run):
    recent.add(entry("never"))
    rig = Rig(paste_delay=5)

    async def body():
        click(rig, "recent:0")
        rig.menu.shutdown()
        await asyncio.sleep(0.05)
        assert not rig.menu._tasks
    run(body())
    assert rig.pasted == [] and rig.notes == []


# ================================================================ the daemon serves the menu

def menu_titles(model):
    return [i["title"] for i in model["items"] if i["type"] != "separator"]


def test_menu_open_answers_with_the_real_menu_and_pushes_it_to_the_clients(run):
    async def body():
        async with running() as d:
            shell = await FakeShell.connect()
            await until(lambda: shell.of("menu"))
            before = len(shell.of("menu"))
            reply = await shell.ask(1, "menu.open")
            model = reply["result"]
            assert reply["ok"] is True
            validate_model(model)
            assert menu_titles(model)[:8] == [
                "Idle", "Language: EN", "Model: medium", "Output: PASTE", "Enter after insert: OFF",
                "Mic: System Default", "Voice trigger: not installed", "Wake word: hey mycroft"]
            await until(lambda: len(shell.of("menu")) == before + 1)
            assert {k: v for k, v in shell.of("menu")[-1].items() if k != "t"} == model
            assert shell.of("menu")[0]["items"] == shell.of("menu")[-1]["items"]
            await shell.close()
    run(body())


def test_the_hello_snapshot_carries_the_real_menu(run):
    async def body():
        recent.add(entry("before the client came"))
        async with running():
            shell = await FakeShell.connect()
            await until(lambda: shell.of("menu"))
            snapshot = shell.of("menu")[0]
            assert snapshot["t"] == "menu" and snapshot["icon"] == "idle"
            validate_model(snapshot)
            assert "Recent Dictations" in menu_titles(snapshot)
            await shell.close()
    run(body())


def test_menu_open_while_recording_shows_the_recording_header_and_icon(run):
    async def body():
        async with running(speed=1) as d:
            shell = await FakeShell.connect()
            d.controller.press()
            await until(lambda: d.controller.is_recording)
            model = (await shell.ask(1, "menu.open"))["result"]
            assert model["icon"] == "recording" and menu_titles(model)[0] == "● Recording..."
            d.controller.emergency_stop()
            await until(lambda: not d.controller.is_recording)
            assert (await shell.ask(2, "menu.open"))["result"]["icon"] == "idle"
            await shell.close()
    run(body())


def test_menu_clicks_write_the_mac_files_and_push_the_new_menu(run):
    async def body():
        async with running() as d:
            shell = await FakeShell.connect()
            await until(lambda: shell.of("menu"))
            rid = 0

            async def click_and_get_menu(item_id):
                nonlocal rid
                rid += 1
                count = len(shell.of("menu"))
                reply = await shell.ask(rid, "menu.click", id=item_id)
                assert reply["ok"] is True and reply["result"] is True
                await until(lambda: len(shell.of("menu")) > count)
                return shell.of("menu")[-1]

            pushed = await click_and_get_menu("lang:ru")
            assert stored("lang") == b"ru" and flat(pushed)["lang"]["title"] == "Language: RU"
            assert checked(pushed, "lang") == ["lang:ru"]
            pushed = await click_and_get_menu("model:API")
            assert stored("model") == b"API" and flat(pushed)["model"]["title"] == "Model: API (auto-fallback)"
            assert checked(pushed, "model") == ["model:API"]
            pushed = await click_and_get_menu("output:type")
            assert stored("output") == b"type" and checked(pushed, "output") == ["output:type"]
            pushed = await click_and_get_menu("enter:toggle")
            assert stored("enter") == b"on" and flat(pushed)["enter:toggle"]["checked"] is True
            pushed = await click_and_get_menu("enter:toggle")
            assert stored("enter") == b"off" and flat(pushed)["enter:toggle"]["checked"] is False
            pushed = await click_and_get_menu("mic:")
            assert stored("mic") == b"" and checked(pushed, "mic") == ["mic:"]
            assert (config.get_lang(), config.get_output_mode(), config.get_model_name()) == ("ru", "type", "API")
            assert "menu: click lang:ru" in log_text()
            await shell.close()
    run(body())


def test_a_mic_click_names_the_node_and_the_menu_shows_it_checked(run, monkeypatch):
    monkeypatch.setattr(config, "list_mics", lambda: MICS)

    async def body():
        async with running() as d:
            shell = await FakeShell.connect()
            await until(lambda: shell.of("menu"))
            assert [c["id"] for c in flat(shell.of("menu")[0])["mic"]["children"]][1:] == [f"mic:{PCI_MIC}", f"mic:{USB_MIC}"]
            await shell.ask(1, "menu.click", id=f"mic:{USB_MIC}")
            assert stored("mic") == USB_MIC.encode()
            await until(lambda: checked(shell.of("menu")[-1], "mic") == [f"mic:{USB_MIC}"])
            assert flat(shell.of("menu")[-1])["mic"]["title"] == "Mic: AB13X Headset Adapter Mono"
            await shell.close()
    run(body())


def test_a_refused_click_is_an_error_answer_changes_nothing_and_pushes_nothing(run):
    async def body():
        async with running() as d:
            shell = await FakeShell.connect()
            await until(lambda: shell.of("menu"))
            put("lang", "uk")
            count = len(shell.of("menu"))
            for rid, item_id in enumerate(("lang:xx", "separator:1", "status", "wake:toggle", "recent:3", "nope"), 1):
                reply = await shell.ask(rid, "menu.click", id=item_id)
                assert reply["ok"] is False and reply["error"], item_id
            assert (await shell.ask(20, "menu.click"))["ok"] is False
            assert stored("lang") == b"uk" and len(shell.of("menu")) == count
            await shell.close()
    run(body())


def test_settings_requests_also_refresh_the_checks_of_the_menu(run):
    async def body():
        async with running():
            shell = await FakeShell.connect()
            await until(lambda: shell.of("menu"))
            await shell.ask(1, "settings.set", key="lang", value="uk")
            await until(lambda: checked(shell.of("menu")[-1], "lang") == ["lang:uk"])
            await shell.ask(2, "settings.cycle", key="enter")
            await until(lambda: flat(shell.of("menu")[-1])["enter:toggle"]["checked"] is True)
            await shell.close()
    run(body())


def test_the_emergency_and_reload_items_work_through_the_daemon(run):
    async def body():
        (paths.lw_home() / "actions.py").write_text("actions = []\n")
        async with running() as d:
            shell = await FakeShell.connect()
            await until(lambda: shell.of("menu"))
            count = len(shell.of("menu"))
            assert (await shell.ask(1, "menu.click", id="actions:reload"))["result"] is True
            assert d.notifications[-1]["text"] == "Action hooks reloaded"
            assert (await shell.ask(2, "menu.click", id="emergency"))["result"] is True
            assert d.notifications[-1]["text"] == "Stopped"
            assert len(shell.of("menu")) == count                      # nothing was written, nothing is pushed
            await shell.close()
    run(body())


def test_a_recent_click_pastes_into_the_focused_window_and_notifies_pasted(run):
    async def body():
        recent.add(entry("From the list."))
        async with running() as d:
            d.menu.paste_delay = 0
            shell = await FakeShell.connect(focus=WINDOW_A)
            await until(lambda: d.controller.focus_target() is not None)
            assert (await shell.ask(1, "menu.click", id="recent:0"))["result"] is True
            await until(lambda: d.memory.inserts and d.notifications[-1]["title"] == "Pasted")
            text, mode, app = d.memory.inserts[-1]
            assert (text, mode) == ("From the list.", "paste") and app.app_id == "org.gnome.gedit"
            assert d.notifications[-1] == {"title": "Pasted", "text": "From the list."}
            await until(lambda: shell.of("notify") and shell.of("notify")[-1]["title"] == "Pasted")
            assert shell.of("notify")[-1] == {"t": "notify", "title": "Pasted", "body": "From the list."}
            await shell.close()
    run(body())


def test_a_recent_click_asks_the_client_for_the_focus_again(run):
    async def body():
        recent.add(entry("Where am I."))
        async with running() as d:
            d.menu.paste_delay = 0
            d.focus_cache.idle_secs = d.focus_cache.active_secs = 30       # the poll will not do it for us
            shell = await FakeShell.connect(focus=WINDOW_A)
            await until(lambda: d.controller.focus_target() is not None)
            await asyncio.sleep(0.05)                                      # the poll is now in its long wait
            shell.focus = WINDOW_B
            assert d.controller.focus_target() == "org.gnome.gedit | 111 | w1 | notes"      # the cache is behind
            await shell.ask(1, "menu.click", id="recent:0")
            await until(lambda: d.memory.inserts)
            assert d.memory.inserts[-1][2].app_id == "org.gnome.Nautilus"
            await shell.close()
    run(body())


async def _no_runner(argv, **kwargs):
    raise AssertionError(f"a process was started: {argv}")


def test_with_the_real_inserter_a_recent_click_goes_through_the_shell_clipboard_and_paste_chord(run):
    async def body():
        recent.add(entry("Привіт, світе"))
        async with running(Options(test_hooks=True, hotkey=False, inserter="real"), runner=_no_runner) as d:
            d.menu.paste_delay = 0
            terminal = dict(WINDOW_A, app_id="org.gnome.Ptyxis", wm_class="org.gnome.Ptyxis", window_id="w9")
            shell = await FakeShell.connect(focus=terminal)
            await shell.ask(1, "menu.click", id="recent:0")
            await until(lambda: shell.calls("keys.send") and d.notifications[-1]["title"] == "Pasted")
            assert shell.calls("clipboard.set") == [{"text": "Привіт, світе", "primary": True}]
            assert shell.calls("keys.send") == [{"codes": [29, 42, 47], "delay_ms": 10}]       # Ctrl+Shift+V
            await shell.close()
    run(body())


def test_a_paste_that_cannot_send_keys_leaves_the_text_on_the_clipboard_and_does_not_say_pasted(run):
    async def body():
        recent.add(entry("Stays copied."))
        async with running(Options(test_hooks=True, hotkey=False, inserter="real"), runner=_no_runner) as d:
            d.menu.paste_delay = 0
            shell = await FakeShell.connect(caps=("overlay", "menu", "notify", "clipboard"), focus=None)
            await shell.ask(1, "menu.click", id="recent:0")
            await until(lambda: "menu: pasting a recent dictation failed" in log_text())
            assert shell.calls("clipboard.set") == [{"text": "Stays copied.", "primary": True}]
            assert [n["title"] for n in d.notifications if n["title"] == "Pasted"] == []
            assert d.notifications[-1]["text"] == "Copied - paste manually"
            await shell.close()
    run(body())


def test_a_finished_dictation_joins_the_menu_and_a_menu_event_says_so(run):
    async def body():
        with MockServer(default=says(" Hello world, this is a test.")) as srv:
            point_at(srv)
            async with running() as d:
                shell = await FakeShell.connect(focus=WINDOW_A)
                await until(lambda: shell.of("menu"))
                assert "Recent Dictations" not in menu_titles(shell.of("menu")[-1])
                await shell.ask(1, "feed", wav=str(HELLO_WAV), speed=SPEED)
                await until(lambda: "Recent Dictations" in menu_titles(shell.of("menu")[-1]))
                last = shell.of("menu")[-1]
                assert flat(last)["recent:0"]["title"] == "⏎ Hello world, this is a test.  just now"
                assert json.loads(stored("recent.json"))[0]["text"] == "Hello world, this is a test."
                validate_model(last)
                await shell.close()
    run(body())


def test_the_icon_event_does_not_rebuild_the_whole_menu_on_every_phase_change(run):
    async def body():
        async with running(speed=1) as d:
            built = []
            real_build = d.menu.build
            d.menu.build = lambda: built.append(1) or real_build()
            d.controller.press()
            await until(lambda: d.controller.is_recording)
            assert len(built) == 1                                      # the icon change pushed one model
            d.controller.emergency_stop()
            await until(lambda: not d.controller.is_recording)
    run(body())
