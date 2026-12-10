"""T15: the GNOME Shell extension (socket client, overlay, panel menu) in the nested session.

The extension runs in the nested headless shell of tests/nested (private bus, private HOME), pointed
by LW_RUNTIME_DIR at a `FakeDaemon`. What it shows is read back two ways: pixels from screenshots,
and the `State()` JSON of the test hook that the extension exports when LW_TEST=1 (extprobe.py).
Clicks are made with the extension's own virtual pointer, so the real event path runs.

Run: python3 -m pytest tests/nested/test_extension_ui.py -m nested -q
"""

import asyncio
import json
import re
import shutil
import threading
import time
from dataclasses import dataclass

import pytest

from localwhisper import config, menu
from localwhisper.overlay_model import OverlayModel
from localwhisper.uiserver import UiServer
from tests.nested import shellharness as H
from tests.nested.extprobe import EXTENSION, ExtensionProbe, without_shell_shutdown_noise
from tests.nested.fake_daemon import FakeDaemon, FakeError

pytestmark = pytest.mark.nested

NOW = 1_700_000_000
STRIP = (420, 28)
GAP = 20                                    # px between the panel and the strip (SPEC 10.1)
BG, ORANGE, GRAYBLUE, GRAY = (237, 237, 242), (255, 89, 38), (122, 161, 189), (158, 158, 163)
SHELL_CAPS = ["overlay", "menu", "notify", "clipboard", "keys", "type", "focus"]       # T16 added the last five

EVENT = {"t": "overlay", "visible": True, "text": "Transcribing...", "timer": "0:07", "dot": True,
         "bars": {"rec": 0.5, "sub": 0.25, "done": 0.1}}
HIDDEN = {"t": "overlay", "visible": False}


def make_model(recording=False, lang="en"):
    """The real menu model (menu.py) with a fixed list of dictations, models and no microphones."""
    config.set_lang(lang)
    config.set_enter_mode(True)             # a checked top-level item
    entries = [{"text": "hello there", "time": NOW - 400, "inserted": True},
               {"text": "second one", "time": NOW - 7200, "inserted": False}]
    model = menu.build_menu(recording, now=NOW, entries=entries, mics=[], models=["medium", "tiny"])
    menu.validate_model(model)
    return {"t": "menu", **model}


@dataclass
class Ui:
    shell: object
    fake: FakeDaemon
    probe: ExtensionProbe

    def state(self, **kw):
        return self.probe.wait_state(lambda s: s["connected"], **kw)

    def show(self, event=EVENT):
        """Push an overlay event and wait until the extension has applied it."""
        before = self.probe.state()["events"]
        self.fake.push(event)
        want = event.get("text")
        return self.probe.wait_state(                         # allocated: the rects are numbers once the first frame is laid out
            lambda s: s["events"] > before and s["overlay"]["visible"] and s["overlay"]["text"] == want
            and None not in s["overlay"]["rect"], what=f"overlay text {want!r}")

    def shot(self):
        return H.load_png(self.shell.screenshot())

    def settled_shot(self, box=(0, 0, 1280, 120), tries=8):
        """A screenshot whose `box` equals the previous one's (a window that just changed size repaints a frame later)."""
        previous = self.shot()
        for _ in range(tries):
            time.sleep(0.2)
            current = self.shot()
            if current.crop(box).tobytes() == previous.crop(box).tobytes():
                return current
            previous = current
        raise AssertionError("the screen never settled")


@pytest.fixture
def ui(make_nested_shell, lw_dirs):
    fake = FakeDaemon(lw_dirs.runtime / "local-whisper" / "ui.sock", menu=make_model(), state={"t": "state", "recording": False})
    fake.start()
    try:
        shell = make_nested_shell(extensions=[EXTENSION],
                                  extra_env={"LW_TEST": "1", "LW_RUNTIME_DIR": str(lw_dirs.runtime)})
        probe = ExtensionProbe(shell)
        fake.wait_hello(20)
        yield Ui(shell, fake, probe)
    finally:
        fake.stop()


def log_problems(logs):
    """Lines of the nested shell's stderr that report a GLib or JavaScript problem: a critical from gjs, a JS
    error, or anything that mentions this extension other than its own notes (`-Message` lines). The
    environment's colord, logind and GDM noise mentions none of these."""
    text = (logs / "run.err").read_text(errors="replace")
    return without_shell_shutdown_noise([line for line in text.splitlines()
                                         if re.search(r"Gjs-CRITICAL|JS ERROR|local-whisper", line) and "-Message" not in line])


def blend(top, alpha, under):
    return tuple(round(t * alpha + u * (1 - alpha)) for t, u in zip(top, under))


def near(a, b, tol=3):
    return all(abs(x - y) <= tol for x, y in zip(a, b))


def differs(a, b, tol=2):
    return not near(a, b, tol)


# ---------------------------------------------------------------- 1. connection

def test_extension_connects_and_says_hello(ui):
    hello = ui.fake.hellos()[0]
    assert hello["t"] == "hello" and hello["client"] == "shell" and hello["proto"] == 1
    assert {"overlay", "menu"} <= set(hello["caps"])
    state = ui.state()
    assert state["hellos"] == 1 and state["daemon"] == "fake-1" and state["caps"] == SHELL_CAPS
    assert state["socket"] == str(ui.fake.path)
    assert [c[1] for c in ui.fake.clients()] == ["shell"]


# ---------------------------------------------------------------- 2. overlay geometry and colours

def test_overlay_strip_is_420x28_centred_20px_under_the_panel_with_the_progress_colours(ui):
    base = ui.shot()
    panel_h = ui.state()["panel"]["height"]
    state = ui.show()
    ov = state["overlay"]
    left, top = (1280 - STRIP[0]) // 2, panel_h + GAP
    assert ov["rect"] == [left, top, *STRIP]
    shot = ui.shot()
    assert shot.size == H.SCREEN_SIZE

    # the strip as the screen shows it: every pixel of the middle row and of a clear column that differs from the bare desktop
    mid = top + STRIP[1] // 2
    xs = [x for x in range(shot.width) if differs(shot.getpixel((x, mid)), base.getpixel((x, mid)))]
    assert (xs[0], xs[-1]) == (left, left + STRIP[0] - 1)
    col = left + 300
    ys = [y for y in range(shot.height) if differs(shot.getpixel((col, y)), base.getpixel((col, y)))]
    assert (ys[0], ys[-1]) == (top, top + STRIP[1] - 1)
    assert near(shot.getpixel((100, panel_h - 1)), shot.getpixel((100, 2)), 2) and max(shot.getpixel((100, 2))) < 16   # panel above
    assert differs(shot.getpixel((100, panel_h)), shot.getpixel((100, 2)))                                           # desktop below

    # colours on the row two pixels above the bottom edge, where no text, pin or dot is drawn
    row = top + STRIP[1] - 2

    def expect(x_off, *layers):
        under = base.getpixel((left + x_off, row))
        for colour, alpha in layers:
            under = blend(colour, alpha, under)
        return under

    track = [(BG, 0.5)]
    rec = track + [(ORANGE, 0.5)]
    cases = [(30, "done", rec + [(GRAYBLUE, 0.95), (GRAY, 1.0)]),       # 0..42 px: completed, over submitted, over recorded
             (70, "submitted", rec + [(GRAYBLUE, 0.95)]),               # 42..105 px
             (150, "recorded", rec),                                    # 105..210 px: orange
             (300, "track", track)]                                     # 210..420 px: the light track
    for x_off, name, layers in cases:
        got, want = shot.getpixel((left + x_off, row)), expect(x_off, *layers)
        assert near(got, want), f"{name} region at x+{x_off}: {got} != {want}"
    # the three bars are widths 210, 105 and 42 of 420 (rec 0.5, sub 0.25, done 0.1)
    assert [ov["bars"][k]["width"] for k in ("rec", "sub", "done")] == [210, 105, 42]
    assert ov["text"] == "Transcribing..." and ov["timer"] == "0:07" and ov["timerVisible"] and ov["dotVisible"]


def dark_pixels(shot, rect, limit=60):
    x, y, w, h = rect
    return sum(1 for i in range(x, x + w) for j in range(y, y + h) if max(shot.getpixel((i, j))) < limit)


def test_pin_dot_timer_and_background_follow_the_event(ui):
    state = ui.show({**EVENT, "locked": False})
    pin = state["overlay"]["elements"]["lock"]
    assert state["overlay"]["pin"] == "off" and dark_pixels(ui.shot(), pin) == 0         # outlined gray pin
    state = ui.show({**EVENT, "locked": True, "pinned": True})
    ov = state["overlay"]
    assert ov["pin"] == "on" and ov["pinVisible"] and "0.55" in ov["bgStyle"]            # pinned colour, alpha 0.55
    assert dark_pixels(ui.shot(), pin) >= 20                                              # filled dark pin
    ov = ui.show({**EVENT, "text": "after", "timer": "", "dot": False, "pin_visible": False, "locked": False,
                  "bg": [0.93, 0.93, 0.95, 0.38], "bars": {"rec": 0, "sub": 0, "done": 0, "visible": False}})["overlay"]
    assert not ov["timerVisible"] and not ov["dotVisible"] and not ov["pinVisible"] and ov["pin"] == "off"
    assert "0.38" in ov["bgStyle"]                                                      # unpinned colour (SPEC 10.2)
    assert not any(ov["bars"][k]["visible"] for k in ("rec", "sub", "done"))
    ov = ui.show({**EVENT, "text": "x" * 300})["overlay"]                               # long text is ellipsized, not widened
    assert ov["rect"][2] == STRIP[0] and ov["elements"]["text"][2] == 224
    ui.fake.push(HIDDEN)
    ui.probe.wait_state(lambda s: not s["overlay"]["visible"], what="overlay hidden")


def test_dot_pulses_locally_between_two_events(ui):
    ui.show()
    seen = []
    end = time.monotonic() + 3.0
    while time.monotonic() < end:
        seen.append(ui.probe.state()["overlay"]["dotOpacity"])
    assert ui.probe.state()["overlay"]["pulsing"]
    assert len(set(seen)) > 5, f"the dot opacity never changed: {sorted(set(seen))}"
    assert min(seen) >= round(0.2 * 255) - 9 and max(seen) <= 255                     # SPEC 10.3: between about 0.2 and 1.0
    assert [m["t"] for m in ui.fake.messages()] == ["hello"]                           # three seconds of pulsing, no traffic
    ui.show({**EVENT, "dot": False, "text": "stopped"})
    assert not ui.probe.state()["overlay"]["pulsing"]


# ---------------------------------------------------------------- 3. fullscreen

def test_strip_stays_visible_over_a_fullscreen_window_while_the_panel_hides(ui):
    win = ui.shell.start_testwin()
    ui.probe.wait_state(lambda s: s["focus"] and s["focus"]["title"] == "lw-testwin", what="test window focused")
    ok, _ = ui.shell.eval_js("global.display.focus_window.make_fullscreen()")
    assert ok
    ui.probe.wait_state(lambda s: s["focus"]["fullscreen"] and not s["panel"]["visible"],
                        what="fullscreen window and hidden panel")
    ui.fake.push(HIDDEN)
    ui.probe.wait_state(lambda s: not s["overlay"]["visible"])
    base = ui.settled_shot()
    state = ui.show()
    assert state["overlay"]["rect"][1] == 32 + GAP                                    # still where it is below the panel
    shot = ui.shot()
    left, top = state["overlay"]["rect"][:2]
    row = top + STRIP[1] - 2
    assert differs(shot.getpixel((left + 150, row)), base.getpixel((left + 150, row)), 10)         # the strip is drawn
    want = blend(ORANGE, 0.5, blend(BG, 0.5, base.getpixel((left + 150, row))))
    assert near(shot.getpixel((left + 150, row)), want)
    want_track = blend(BG, 0.5, base.getpixel((left + 300, row)))
    assert near(shot.getpixel((left + 300, row)), want_track)
    # the panel is gone: the rows where it was show the window's own pixels (its header bar), not the black panel
    assert not state["panel"]["visible"]
    assert max(shot.getpixel((4, 4))) > 200 and shot.getpixel((20, 4)) == base.getpixel((20, 4))
    assert "FOCUS out" not in win.lines()


# ---------------------------------------------------------------- 4. clicks and focus

def until(predicate, what, timeout=10.0):
    """Poll a condition of the test process (a list the real server's handlers fill) until it holds."""
    end = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < end, f"timed out waiting for {what}"
        time.sleep(0.02)


def clicks(fake, skip=0):
    return [(m["params"]["target"], m["params"]["phase"]) for m in fake.messages(method="overlay.click")][skip:]


def wait_click(fake, target, phase):
    return fake.wait_for(lambda m: m.get("method") == "overlay.click" and m["params"]["target"] == target
                         and m["params"]["phase"] == phase)


def test_click_on_the_pin_and_close_reaches_the_daemon_and_keeps_the_focus(ui):
    win = ui.shell.start_testwin()
    ui.probe.wait_state(lambda s: s["focus"] and s["focus"]["title"] == "lw-testwin", what="test window focused")
    ui.probe.prime()                                                                   # the pointer exists and rests on a neutral spot
    state = ui.show()
    elements = state["overlay"]["elements"]
    assert ui.probe.focused_title() == "lw-testwin"

    left, top = state["overlay"]["rect"][:2]
    ui.probe.click_rect(elements["lock"])
    wait_click(ui.fake, "lock", "up")
    ui.probe.click_rect(elements["close"])
    wait_click(ui.fake, "close", "up")
    ui.probe.click(left + 300, top + 14)                                              # the track itself
    wait_click(ui.fake, "bg", "up")

    assert clicks(ui.fake) == [("lock", "down"), ("lock", "up"), ("close", "down"), ("close", "up"),
                               ("bg", "down"), ("bg", "up")]
    first = ui.fake.messages(method="overlay.click")[0]["params"]
    assert first["focus"]["title"] == "lw-testwin" and first["focus"]["pid"] > 0           # the target taken at mouse down
    assert first["focus"]["app_id"] == "test.localwhisper.TestWin" and first["focus"]["window_id"].isdigit()
    assert ui.probe.focused_title() == "lw-testwin"                                         # focus was not stolen
    assert "FOCUS out" not in win.lines()
    assert [m["t"] for m in ui.fake.messages(method="overlay.click")] == ["req"] * 6


def test_a_click_beside_the_strip_does_nothing(ui):
    state = ui.show()
    ui.probe.prime()
    ui.probe.click(100, 300)                                                           # each call returns when the stage has seen its release
    ui.probe.click(1000, 90)
    ui.probe.click_rect(state["overlay"]["elements"]["lock"])                          # the sentinel: messages arrive in order, so nothing
    wait_click(ui.fake, "lock", "up")                                                  # before it means the two clicks beside the strip sent none
    assert clicks(ui.fake) == [("lock", "down"), ("lock", "up")]


# ---------------------------------------------------------------- 5. panel button and menu

def red_pixels(shot, rect):
    x, y, w, h = rect
    return sum(1 for i in range(x, x + w) for j in range(y, y + h)
               if (lambda p: p[0] > 200 and p[1] < 90 and p[2] < 90)(shot.getpixel((i, j))))


def light_pixels(shot, rect):
    x, y, w, h = rect
    return sum(1 for i in range(x, x + w) for j in range(y, y + h) if min(shot.getpixel((i, j))) > 150)


def test_panel_button_shows_the_idle_icon_then_the_red_icon_while_recording(ui):
    state = ui.state()
    assert state["button"]["icon"] == "idle" and state["button"]["iconFile"] == "local-whisper-idle-symbolic.svg"
    rect = state["button"]["iconRect"]
    shot = ui.shot()
    assert red_pixels(shot, rect) == 0 and light_pixels(shot, rect) >= 10                 # panel-coloured waveform

    ui.fake.push({"t": "state", "recording": True})
    state = ui.probe.wait_state(lambda s: s["button"]["icon"] == "recording")
    assert state["button"]["iconFile"] == "local-whisper-recording.svg"
    shot = ui.shot()
    assert red_pixels(shot, state["button"]["iconRect"]) >= 10                            # red bars, not recoloured

    ui.fake.push({"t": "state", "recording": False})
    ui.probe.wait_state(lambda s: s["button"]["icon"] == "idle")
    ui.fake.push({"t": "menu", **{k: v for k, v in make_model(True).items() if k != "t"}})   # the menu event carries the icon too
    ui.probe.wait_state(lambda s: s["button"]["icon"] == "recording" and s["button"]["items"][0]["title"] == "● Recording...")


def flatten(nodes, depth=0):
    for node in nodes:
        yield node, depth
        for child in node.get("children", []):
            yield from flatten([child], depth + 1)


def open_menu(ui):
    mark = ui.fake.mark()
    state = ui.state()
    if state["button"]["open"]:
        return state
    ui.probe.click_rect(state["button"]["rect"])
    ui.fake.wait_for(lambda m: m.get("method") == "menu.open", since=mark)
    return ui.probe.wait_state(lambda s: s["button"]["open"] and s["button"]["items"][0]["visible"], what="menu open")


def settled(ui, item_id, timeout=10.0):
    """The rect of a menu item once it is on screen and has not moved for a moment (the menu and its
    submenus slide open; a click at the rect of the first frame misses)."""
    return ui.probe.settled_rect(lambda s: (ExtensionProbe.items(s).get(item_id) or {}).get("rect"), timeout,
                                 what=f"menu item {item_id}")


def test_menu_open_asks_the_daemon_and_renders_the_model(ui):
    model = make_model()
    state = open_menu(ui)
    assert [m["params"] for m in ui.fake.messages(method="menu.open")] == [{}]
    drawn = state["button"]["items"]
    flat = list(flatten(model["items"]))
    assert [(i["id"], i["type"], i["depth"]) for i in drawn] == [(n["id"], n["type"], d) for n, d in flat]
    assert [i["title"] for i in drawn if i["type"] != "separator"] == [n["title"] for n, _ in flat if n["type"] != "separator"]
    by_id = {i["id"]: i for i in drawn}
    # check marks: the current language, model, output and mic, and the toggle that is on
    checked = {i["id"] for i in drawn if i["checked"]}
    assert checked == {n["id"] for n, _ in flat if n.get("checked")} == {"lang:en", "model:medium", "output:paste", "enter:toggle", "mic:", "wakeword:hey_mycroft"}
    assert not by_id["lang:ru"]["checked"] and by_id["lang:en"]["checked"]
    # structure: submenus own their children, separators are separators, the header is disabled
    assert [i["id"] for i in drawn if i["type"] == "submenu"] == ["lang", "model", "output", "mic", "wakeword"]
    assert [c["id"] for c in drawn if c["depth"] == 1 and c["id"].startswith("model:")] == ["model:medium", "model:tiny", "model:API"]
    assert sum(1 for i in drawn if i["type"] == "separator") == sum(1 for n, _ in flat if n["type"] == "separator") == 4
    assert by_id["status"]["type"] == "header" and by_id["status"]["sensitive"] is False and by_id["status"]["title"] == "Idle"
    assert by_id["recent-header"]["sensitive"] is False
    assert [by_id[k]["sensitive"] for k in ("wake:toggle", "wakeword", "lang", "enter:toggle", "emergency")] == [False, False, True, True, True]
    # the Mac's recent-dictation titles: icon, preview, two spaces, age
    assert by_id["recent:0"]["title"] == "⏎ hello there  6m ago" and by_id["recent:1"]["title"] == "⚡ second one  2h ago"
    # drawn on screen: the visible top-level rows are stacked below the panel inside the popup
    rows = [i["rect"] for i in drawn if i["depth"] == 0 and i["rect"]]
    assert len(rows) == len([i for i in drawn if i["depth"] == 0]) and all(r[1] >= 32 for r in rows)
    assert rows == sorted(rows, key=lambda r: r[1])


def test_menu_is_rebuilt_from_the_daemon_answer_each_time_it_opens(ui):
    open_menu(ui)
    fresh = make_model(lang="ru")
    ui.fake.handlers["menu.open"] = lambda params: {k: v for k, v in fresh.items() if k != "t"}
    ui.probe.click_rect(ui.state()["button"]["rect"])                                    # closes it
    ui.probe.wait_state(lambda s: not s["button"]["open"], what="menu closed")
    ui.probe.click_rect(ui.state()["button"]["rect"])                                    # opens it again
    state = ui.probe.wait_state(lambda s: s["button"]["open"] and ExtensionProbe.items(s)["lang"]["title"] == "Language: RU",
                                what="menu refreshed")
    items = ExtensionProbe.items(state)
    assert items["lang:ru"]["checked"] and not items["lang:en"]["checked"]
    assert len(ui.fake.messages(method="menu.open")) == 2


def test_activating_menu_items_sends_menu_click_with_the_id(ui):
    open_menu(ui)
    mark = ui.fake.mark()
    ui.probe.click_rect(settled(ui, "wake:toggle"))                                     # disabled: nothing is sent
    ui.probe.click_rect(settled(ui, "status"))
    assert ui.state()["button"]["open"]

    ui.probe.click_rect(settled(ui, "enter:toggle"))                                    # a plain item: sent, menu closes
    got = ui.fake.wait_for(lambda m: m.get("method") == "menu.click", since=mark)
    assert got["params"] == {"id": "enter:toggle"} and got["t"] == "req"                # the first menu.click is this one: the two before sent none
    ui.probe.wait_state(lambda s: not s["button"]["open"], what="menu closed after the click")

    open_menu(ui)
    ui.probe.click_rect(settled(ui, "lang"))                                           # a submenu opens, it does not send
    rect = settled(ui, "lang:ru")
    assert ExtensionProbe.items(ui.probe.state())["lang:ru"]["visible"]
    ui.probe.click_rect(rect)
    got = ui.fake.wait_for(lambda m: m.get("method") == "menu.click" and m["params"]["id"] == "lang:ru", since=mark)
    assert got["params"] == {"id": "lang:ru"}
    ui.probe.wait_state(lambda s: not s["button"]["open"], what="menu closed after the submenu click")

    open_menu(ui)
    ui.probe.click_rect(settled(ui, "recent:1"))
    ui.fake.wait_for(lambda m: m.get("method") == "menu.click" and m["params"]["id"] == "recent:1", since=mark)
    assert [m["params"]["id"] for m in ui.fake.messages(method="menu.click")] == ["enter:toggle", "lang:ru", "recent:1"]


# ---------------------------------------------------------------- 6. reconnecting

def test_extension_reconnects_within_5_seconds_after_the_daemon_restarts_and_says_hello_again(ui):
    ui.show()
    assert len(ui.fake.hellos()) == 1
    ui.fake.stop()                                                                       # the daemon goes away
    state = ui.probe.wait_state(lambda s: not s["connected"], timeout=5, what="disconnect noticed")
    assert not state["overlay"]["visible"]                                               # a dead daemon leaves no stale strip
    assert [i["title"] for i in state["button"]["items"]] == ["local-whisper: daemon not connected"]
    time.sleep(2.5)                                                                      # a retry or two with nobody listening
    assert ui.shell.eval_js("1")[0]                                                      # the shell is fine

    mark, started = ui.fake.mark(), time.monotonic()
    ui.fake.start()
    hello = ui.fake.wait_hello(5, since=mark)
    assert time.monotonic() - started <= 5.0
    assert hello["client"] == "shell" and hello["proto"] == 1 and {"overlay", "menu"} <= set(hello["caps"])
    state = ui.probe.wait_state(lambda s: s["connected"] and s["hellos"] == 2 and s["overlay"]["visible"], what="state restored from the snapshot")
    assert state["overlay"]["text"] == "Transcribing..." and state["button"]["items"][0]["title"] == "Idle"
    assert len(ui.fake.hellos()) == 2


# ---------------------------------------------------------------- tolerance

def test_garbage_unknown_events_and_odd_field_types_do_not_break_the_extension(ui):
    ui.fake.push_raw(b"this is not json\n\n[1, 2, 3]\n42\n{\"t\":\"zzz\",\"x\":1}\n{\"no_type\":true}\n")
    ui.fake.push({"t": "notify", "title": "t", "body": "b"})
    ui.fake.push({"t": "overlay", "visible": True, "text": None, "timer": 5, "bars": None, "bg": "red", "dot": "yes", "locked": None})
    ui.fake.push({"t": "menu", "icon": "idle", "items": [{"id": "x", "type": "item", "title": "X"}, {"id": "y", "type": "submenu", "title": "Y"}]})
    ui.fake.push({"t": "state"})
    ui.fake.push_raw(b'{"t":"req","id":"nope","method":"focus.get"}\n{"t":"req","id":7}\n{"t":"res","id":999,"ok":true}\n')
    state = ui.show({**EVENT, "text": "still alive"})
    assert state["connected"] and state["hellos"] == 1 and len(ui.fake.hellos()) == 1
    assert [i["id"] for i in state["button"]["items"]] == ["x", "y"]
    reply = ui.fake.wait_for(lambda m: m.get("t") == "res" and m.get("id") == 7)
    assert reply["ok"] is False and "unknown method" in reply["error"]


def test_a_request_for_a_method_the_extension_does_not_serve_gets_an_error_answer(ui):
    with pytest.raises(FakeError, match="unknown method"):
        ui.fake.call("nothing.here", {"a": 1})
    assert ui.state()["connected"]


# ---------------------------------------------------------------- teardown

def count_ui(shell):
    ok, value = shell.eval_js(
        "(() => { const M = lwHarness.Main; return {"
        f"button: !!M.panel.statusArea['{EXTENSION}'], "
        "overlay: M.layoutManager.uiGroup.get_children().filter(a => a.name === 'local-whisper-overlay').length}; })()")
    assert ok, value
    return value


def test_disable_removes_every_actor_timer_and_socket_and_enable_restores_one_of_each(ui):
    ui.show()
    assert count_ui(ui.shell) == {"button": True, "overlay": 1}
    assert ui.shell.eval_js(f"lwHarness.Main.extensionManager.disableExtension('{EXTENSION}')") == (True, True)
    end = time.monotonic() + 8
    while ui.fake.clients() and time.monotonic() < end:
        time.sleep(0.1)
    assert ui.fake.clients() == [], "the extension kept its socket after disable()"
    assert count_ui(ui.shell) == {"button": False, "overlay": 0}
    with pytest.raises(H.NestedError):
        ui.probe.state()                                                                  # the test hook is unexported
    mark = ui.fake.mark()
    time.sleep(3.5)                                                                       # longer than the 2 s reconnect interval
    assert ui.fake.mark() == mark and len(ui.fake.hellos()) == 1                          # nobody came back
    assert ui.shell.eval_js("1")[0]                                                       # and the shell is fine

    assert ui.shell.eval_js(f"lwHarness.Main.extensionManager.enableExtension('{EXTENSION}')") == (True, True)
    ui.fake.wait_hello(10, since=mark)
    state = ui.probe.wait_state(lambda s: s["connected"] and s["overlay"]["visible"], what="re-enabled and drawn from the snapshot")
    assert count_ui(ui.shell) == {"button": True, "overlay": 1}
    assert state["hellos"] == 1                                                           # a fresh client, a fresh count
    assert json.dumps(state["caps"]) == json.dumps(SHELL_CAPS)


def test_shell_shutdown_with_a_pulsing_overlay_and_open_menu_logs_nothing_critical(ui):
    ui.show()                                                                            # the dot pulses on a 50 ms timer
    open_menu(ui)
    assert ui.probe.state()["overlay"]["pulsing"]
    assert log_problems(ui.shell.logs) == []                                             # everything so far was clean
    shell, nr = ui.shell, ui.shell.nr
    shell.keep = True                                                                    # read the log after the shell is gone
    try:
        shell.stop()
        assert log_problems(nr / "logs") == []
    finally:
        shutil.rmtree(nr, ignore_errors=True)


def test_actors_destroyed_by_the_shell_are_survived_without_a_critical(ui):
    """At shutdown the Shell destroys its uiGroup and panel while extension timers and the socket still run."""
    ui.show()
    assert ui.probe.state()["overlay"]["pulsing"]
    ok, value = ui.shell.eval_js(
        "(() => { const M = lwHarness.Main; "
        "M.layoutManager.uiGroup.get_children().find(a => a.name === 'local-whisper-overlay').destroy(); "
        f"M.panel.statusArea['{EXTENSION}'].destroy(); return true; }})()")
    assert ok and value is True
    for event in (HIDDEN, EVENT, {"t": "state", "recording": True}, make_model(True)):
        ui.fake.push(event)
        time.sleep(0.2)
    time.sleep(0.5)                                                                      # several pulse periods
    state = ui.probe.state()
    assert state["connected"] and state["overlay"] is None and state["button"] is None
    assert log_problems(ui.shell.logs) == []


# ---------------------------------------------------------------- the real server and overlay model

class LoopThread:
    """An asyncio loop on a thread, so the real `UiServer` can run while the test waits on the nested shell."""

    def __init__(self):
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True, name="real-ui-server")
        self.thread.start()

    def run(self, coro, timeout=10):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    def call(self, fn, *args):
        async def runner():
            return fn(*args)
        return self.run(runner())

    def close(self):
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(timeout=5)
        self.loop.close()


def test_extension_works_against_the_real_ui_server_and_overlay_model(make_nested_shell, lw_dirs):
    """The fake daemon is only as good as its likeness: the same checks against localwhisper.uiserver,
    the real menu model and the real overlay snapshots (which carry `bg` and `scale_secs` as well)."""
    model = make_model()
    clicks_seen, menu_clicks = [], []
    overlay = OverlayModel()
    server = UiServer(lw_dirs.runtime / "local-whisper" / "ui.sock",
                      snapshot=lambda: [overlay.snapshot(), {"t": "menu", **model}, {"t": "state", "recording": False}])
    server.register("menu.open", lambda client, params: {k: v for k, v in model.items() if k != "t"})
    server.register("menu.click", lambda client, params: menu_clicks.append(params) or True)
    server.register("overlay.click", lambda client, params: clicks_seen.append(params) or True)
    overlay.emit = server.broadcast
    loop = LoopThread()
    try:
        loop.run(server.start())
        shell = make_nested_shell(extensions=[EXTENSION], extra_env={"LW_TEST": "1", "LW_RUNTIME_DIR": str(lw_dirs.runtime)})
        probe = ExtensionProbe(shell)
        probe.wait_state(lambda s: s["connected"], what="handshake with the real server")
        assert server.client_with("overlay") is not None and server.client_with("menu") is not None
        assert [c.kind for c in server.clients] == ["shell"] and server.clients[0].caps == set(SHELL_CAPS)
        assert [i.get("title") for i in probe.state()["button"]["items"]][:3] == ["Idle", None, "Language: EN"]

        loop.call(overlay.show_overlay)
        state = probe.wait_state(lambda s: s["overlay"]["visible"] and s["overlay"]["text"] == "Listening...")
        assert state["overlay"]["pinVisible"] and not state["overlay"]["dotVisible"] and "0.5" in state["overlay"]["bgStyle"]
        loop.call(overlay.recording_started)
        loop.call(overlay.set_text, "")
        state = probe.wait_state(lambda s: s["overlay"]["dotVisible"] and s["overlay"]["bars"]["rec"]["visible"]
                                 and None not in s["overlay"]["rect"], what="recording look")
        assert state["overlay"]["pulsing"] and state["overlay"]["bars"]["rec"]["width"] == 1       # at least one pixel (M:1530)

        probe.prime()
        probe.click_rect(state["overlay"]["elements"]["lock"])
        until(lambda: len(clicks_seen) >= 2, "the two overlay.click requests of the pin")
        assert [(c["target"], c["phase"]) for c in clicks_seen] == [("lock", "down"), ("lock", "up")]
        assert all(set(c) == {"target", "phase", "focus"} and c["focus"] is None for c in clicks_seen)   # no window in the nested session

        probe.click_rect(state["button"]["rect"])
        probe.wait_state(lambda s: s["button"]["open"] and s["button"]["items"][0]["visible"], what="menu open")
        probe.click_rect(probe.settled_rect(lambda s: ExtensionProbe.items(s)["emergency"]["rect"], what="the emergency item"))
        until(lambda: menu_clicks, "the menu.click request of the emergency item")
        assert menu_clicks == [{"id": "emergency"}]

        loop.call(overlay.hide_overlay)
        probe.wait_state(lambda s: not s["overlay"]["visible"], what="overlay hidden by the real model")
    finally:
        loop.call(overlay.shutdown)
        loop.run(server.stop())
        loop.close()
