"""The GTK3 fallback UI on a private desktop (PLAN T17, marker `xvfb`): the real client process,
`python3 -m ui_gtk3`, against a stand-in for the daemon's socket (the real `UiServer`, see
gtk3_fake_daemon.py), on a private Xvfb display with a private D-Bus session that has a mock
StatusNotifierWatcher and notification server.

What is checked from outside, as the owner's desktop would show it: an `xwd` screenshot of the
root window sampled with PIL (the strip is 420 x 28, its colours are those of the overlay events),
`xwininfo` and `xprop` for the window geometry and hints (undecorated, above, sticky, out of the
taskbar, input hint False), XTEST clicks on the private display for the mouse, and the mock panel
for the tray: the registration, the icon, the dbusmenu layout and a click on a menu item. The last
test starts the real daemon and waits for it to start the client by itself.

Nothing reaches the live session: Xvfb and the bus are private, the child environment has no
`WAYLAND_DISPLAY`, and the live DISPLAY is never used.
"""

import json
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from localwhisper import paths
from localwhisper.menu import build_menu
from ui_gtk3 import model
from tests.e2e.gtk3_desktop import LINUX, SCREEN, Desktop, missing_tools
from tests.e2e.gtk3_fake_daemon import FakeDaemon, overlay_event

pytestmark = pytest.mark.xvfb

STRIP_AT = ((SCREEN[0] - 420) // 2, 20)               # centred, 20 px below the top of the work area
NOW = time.time()
RECENT = [{"text": "hello there", "time": NOW - 10, "inserted": True}]
TRACK = (0.93, 0.93, 0.95, 0.50)


def over_white(rgba):
    r, g, b, a = rgba
    return tuple(round(255 * (a * c + (1 - a))) for c in (r, g, b))


def stacked(*layers):
    r = g = b = 1.0
    for cr, cg, cb, ca in layers:
        r, g, b = (ca * cr + (1 - ca) * r, ca * cg + (1 - ca) * g, ca * cb + (1 - ca) * b)
    return tuple(round(255 * c) for c in (r, g, b))


def close_to(pixel, want, tolerance=3):
    return all(abs(p - w) <= tolerance for p, w in zip(pixel[:3], want))


def menu_model(recording=False):
    return {"t": "menu", **build_menu(recording, now=NOW, entries=RECENT,
                                      mics=[{"name": "alsa_input.pci", "description": "Built-in Audio"}],
                                      models=["medium", "tiny"])}


class Session:
    """A desktop, a fake daemon and the GTK client connected to it."""

    def __init__(self, desktop, daemon, client):
        self.desktop, self.daemon, self.client = desktop, daemon, client

    def strip(self, timeout=10.0):
        """The strip's pixels (a PIL image of 420 x 28) once its window stands at its place."""
        window = self.desktop.find_window(at=STRIP_AT, timeout=timeout)
        assert window is not None, f"no overlay window at {STRIP_AT}; client output:\n{self.output()}"
        time.sleep(0.25)                                           # a draw after the last push
        x, y = STRIP_AT
        return self.desktop.screenshot().crop((x, y, x + 420, y + 28)), window[0]

    def wait_strip(self, check, what, timeout=8.0):
        """The first strip image for which `check(image)` holds; the failing image is saved for the report."""
        end = time.monotonic() + timeout
        last = None
        while time.monotonic() < end:
            last, _window = self.strip(timeout=3.0)
            if check(last):
                return last
        last.save(paths.runtime_dir() / "last_strip.png")
        raise AssertionError(f"the strip never showed {what}; last image in {paths.runtime_dir()}/last_strip.png")

    def output(self):
        return self.client.output_text()

    def layout(self):
        answer = self.desktop.ask("layout")
        assert "layout" in answer, answer
        return answer["layout"]

    def wait_layout(self, check, what, timeout=8.0):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            layout = self.layout()
            if check(layout):
                return layout
            time.sleep(0.1)
        raise AssertionError(f"the tray menu never showed {what}: {json.dumps(self.layout())[:600]}")


class Client:
    def __init__(self, proc, log_path):
        self.proc, self.log_path = proc, log_path

    def output_text(self):
        try:
            return Path(self.log_path).read_text(errors="replace")[-4000:]
        except OSError:
            return ""


@pytest.fixture()
def desktop(tmp_path_factory):
    missing = missing_tools()
    if missing:
        pytest.fail(f"the xvfb tests need {missing}")
    root = tmp_path_factory.mktemp("xdesk")
    desk = Desktop(root).start()
    try:
        yield desk
    finally:
        desk.stop()


@pytest.fixture()
def session(desktop, tmp_path, request):
    """Parametrize it (`indirect`) with a dict of extra environment variables for the client."""
    daemon = FakeDaemon(str(paths.runtime_dir() / "fake.sock")).start()
    daemon.menu = menu_model()
    log_path = tmp_path / "client.log"
    out = open(log_path, "w")
    proc = subprocess.Popen([sys.executable, "-m", "ui_gtk3", "--socket", daemon.path], cwd=tmp_path,
                            env=desktop.env(**getattr(request, "param", {})), stdout=out, stderr=subprocess.STDOUT)
    try:
        daemon.wait(lambda: daemon.hellos, what="the client's hello")
        yield Session(desktop, daemon, Client(proc, log_path))
    finally:
        proc.terminate()
        try:
            proc.wait(10)
        except subprocess.TimeoutExpired:
            proc.kill()
        out.close()
        daemon.stop()


# ================================================================ the overlay window

def test_the_window_never_takes_the_focus(desktop):
    done = subprocess.run([sys.executable, str(Path(__file__).with_name("gtk3_probe.py"))], env=desktop.env(),
                          capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    facts = json.loads(done.stdout.strip().splitlines()[-1])
    assert facts["display_class"] == "X11Display" and facts["display_name"] == desktop.display
    assert facts["accept_focus"] is False and facts["focus_on_map"] is False
    assert facts["decorated"] is False and facts["resizable"] is False
    assert facts["skip_taskbar"] is True and facts["skip_pager"] is True
    assert facts["type_hint"] == "notification"
    assert facts["area_size"] == [420, 28] and facts["strip"] == [420, 28]
    assert facts["composited"] is False                      # no compositor on Xvfb: the strip is blended by us


def test_the_overlay_window_geometry_and_hints_on_x11(session):
    session.daemon.push(overlay_event(text="Listening..."))
    window = session.desktop.find_window(at=STRIP_AT)
    assert window is not None, session.output()
    wid, width, height, x, y = window
    assert (width, height, (x, y)) == (420, 28, STRIP_AT)
    props = session.desktop.xprop(wid, "WM_HINTS", "_NET_WM_STATE", "_NET_WM_WINDOW_TYPE", "_MOTIF_WM_HINTS", "WM_CLASS")
    assert "Client accepts input or input focus: False" in props                  # the input hint
    for state in ("_NET_WM_STATE_ABOVE", "_NET_WM_STATE_STICKY", "_NET_WM_STATE_SKIP_TASKBAR"):
        assert state in props, props
    assert "_NET_WM_WINDOW_TYPE_NOTIFICATION" in props
    assert "_MOTIF_WM_HINTS(_MOTIF_WM_HINTS) = 0x2, 0x0, 0x0, 0x0, 0x0" in props   # decorations off
    assert '"local-whisper-gtk", "local-whisper"' in props
    assert session.desktop.mapped(wid)


def test_the_strip_shows_the_colours_of_the_overlay_events(session):
    d = session.daemon
    d.push(overlay_event(text="Listening..."))
    strip, _wid = session.strip()
    assert strip.size == (420, 28)
    assert close_to(strip.getpixel((200, 3)), over_white(TRACK)), strip.getpixel((200, 3))    # (246, 246, 249)
    assert strip.getpixel((0, 0))[:3] == (255, 255, 255)                                       # the rounded corner
    text_pixels = [strip.getpixel((x, y)) for x in range(36, 140) for y in range(6, 22)]
    assert any(sum(p) < 300 for p in text_pixels), "no text was drawn"
    assert any(p[0] > p[1] + 60 for p in (strip.getpixel((x, y)) for x in range(366, 407) for y in range(3, 26)))
    assert any(sum(strip.getpixel((x, y))) < 600 for x in range(7, 25) for y in range(5, 23)), "no pin was drawn"

    # recording, 10 s of a 60 s scale, 5 s submitted, 2 s done
    d.push(overlay_event(text="", dot=True, timer="0:10",
                         bars={"rec": 10 / 60, "sub": 5 / 60, "done": 2 / 60, "visible": True}))
    strip = session.wait_strip(lambda im: not close_to(im.getpixel((60, 3)), over_white(TRACK)), "the recording bar")
    assert close_to(strip.getpixel((60, 3)), stacked(TRACK, (1.0, 0.35, 0.15, 0.50)))
    assert close_to(strip.getpixel((30, 3)), stacked(TRACK, (1.0, 0.35, 0.15, 0.50), (0.48, 0.63, 0.74, 0.95)))
    assert close_to(strip.getpixel((12, 3)), stacked(TRACK, (1.0, 0.35, 0.15, 0.50), (0.48, 0.63, 0.74, 0.95),
                                                      (0.62, 0.62, 0.64, 1.0)))
    assert close_to(strip.getpixel((100, 3)), over_white(TRACK))
    assert close_to(strip.getpixel((71, 3)), over_white(TRACK)), "the recording bar is 70 px wide"
    dot = [strip.getpixel((x, y)) for x in range(341, 349) for y in range(10, 18)]
    assert any(p[0] > p[1] + 70 and p[0] > p[2] + 70 for p in dot), "no red dot"
    timer = [strip.getpixel((x, y)) for x in range(265, 332) for y in range(3, 26)]
    assert any(p[0] > p[1] + 80 for p in timer), "no timer text"

    # pinned
    d.push(overlay_event(text="", dot=True, timer="0:10", pinned=True, bg=[0.85, 0.89, 0.97, 0.55],
                         bars={"rec": 10 / 60, "visible": True}))
    strip = session.wait_strip(lambda im: close_to(im.getpixel((200, 3)), over_white((0.85, 0.89, 0.97, 0.55))),
                               "the pinned background")
    assert close_to(strip.getpixel((200, 3)), (234, 240, 251))

    # recording over: no dot, no timer, no pin, the bars frozen
    d.push(overlay_event(text="Transcribing...", dot=False, timer="", pin_visible=False,
                         bars={"rec": 10 / 60, "sub": 10 / 60, "done": 5 / 60, "visible": True}))
    strip = session.wait_strip(lambda im: not any(
        im.getpixel((x, y))[0] > im.getpixel((x, y))[1] + 70 for x in range(341, 349) for y in range(10, 18)),
        "the dot gone")
    assert close_to(strip.getpixel((60, 3)), stacked(TRACK, (1.0, 0.35, 0.15, 0.50), (0.48, 0.63, 0.74, 0.95)))


def test_a_long_text_is_cut_at_the_end_inside_its_box_and_a_short_one_keeps_its_language_tag(session):
    """M4-7: the start of a long text stays visible and its end (with the ` [XX]` tag) is cut with an ellipsis, as
    on the Mac, whose 28 px strip shows only the first wrapped line; a text that fits is shown whole, tag included."""
    d = session.daemon

    def dark_columns(im):
        return [x for x in range(0, 362) if any(sum(im.getpixel((x, y))[:3]) < 300 for y in range(6, 22))]

    d.push(overlay_event(text="Hello world, this is a test of the local transcription of a long sentence. [EN]"))
    strip = session.wait_strip(lambda im: len(dark_columns(im)) > 100, "the long text")
    columns = dark_columns(strip)
    assert min(columns) <= 36 + 6 and 260 - 14 <= max(columns) < 260, (min(columns), max(columns))
    assert not [x for x in columns if x >= 262]

    d.push(overlay_event(text="Hello world. [EN]"))
    strip = session.wait_strip(lambda im: max(dark_columns(im) or [0]) < 150, "the short text")
    d.push(overlay_event(text="Hello world."))
    bare = session.wait_strip(lambda im: max(dark_columns(im) or [999]) < max(dark_columns(strip)) - 15,
                              "the short text without its tag")
    assert max(dark_columns(strip)) - max(dark_columns(bare)) >= 20, "the ` [EN]` tag is not drawn"


def test_hiding_and_showing_the_overlay(session):
    d = session.daemon
    d.push(overlay_event(text="Listening..."))
    _strip, wid = session.strip()
    assert session.desktop.mapped(wid)
    d.push(overlay_event(visible=False))
    deadline = time.monotonic() + 5
    while session.desktop.mapped(wid) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not session.desktop.mapped(wid), "the overlay window stayed mapped after visible=false"
    d.push(overlay_event(text="again"))
    session.strip()
    assert session.desktop.mapped(wid)


def test_the_dot_pulses_locally_between_pushes(session):
    d = session.daemon
    d.push(overlay_event(text="", dot=True, timer="0:01", bars={"rec": 0.1, "visible": True}))
    seen = set()
    end = time.monotonic() + 4
    while time.monotonic() < end and len(seen) < 3:
        strip, _wid = session.strip()
        seen.add(strip.getpixel((345, 14)))
    assert len(seen) >= 3, f"the dot colour never changed with no new push: {seen}"


# ================================================================ the mouse

def test_clicks_on_the_strip_are_sent_to_the_daemon_and_do_not_take_the_focus(session):
    d = session.daemon
    d.push(overlay_event(text="Listening...", dot=True, timer="0:03", bars={"rec": 0.05, "visible": True}))
    session.strip()
    x, y = STRIP_AT
    before = session.desktop.input_focus()

    for name, offset in (("lock", (16, 14)), ("close", (385, 14)), ("bg", (200, 14))):
        count = len(d.calls_of("overlay.click"))
        session.desktop.click(x + offset[0], y + offset[1])
        d.wait(lambda n=count: len(d.calls_of("overlay.click")) >= n + 2, what=f"the {name} click")
        pair = d.calls_of("overlay.click")[count:count + 2]
        assert pair == [{"target": name, "phase": "down"}, {"target": name, "phase": "up"}]

    assert session.desktop.input_focus() == before, "a click on the overlay moved the X input focus"
    assert session.client.proc.poll() is None


def test_a_click_outside_the_strip_sends_nothing(session):
    session.daemon.push(overlay_event(text="Listening..."))
    session.strip()
    x, y = STRIP_AT
    session.desktop.click(x + 450, y + 14)
    session.desktop.click(x + 200, y + 40)
    time.sleep(0.3)
    assert session.daemon.calls_of("overlay.click") == []


# ================================================================ the tray

def test_the_tray_icon_registers_with_the_status_notifier_watcher(session):
    registered = session.desktop.wait_event(lambda e: e.get("ev") == "register")
    assert registered["path"].startswith("/org/ayatana/NotificationItem/")
    item = session.desktop.ask("item")
    assert item["Category"] == "ApplicationStatus" and item["Status"] == "Active"
    assert item["IconName"] == model.ICON_IDLE == "local-whisper-idle-symbolic"
    assert Path(item["IconThemePath"]) == LINUX / "ui_gtk3" / "icons"
    assert (Path(item["IconThemePath"]) / f"{item['IconName']}.svg").is_file()
    session.wait_layout(lambda lay: lay["children"], "a menu")
    title = session.desktop.ask("item")["Title"]
    assert title == "local-whisper - hold right Control"          # from the `state` event
    assert item["Id"] == "local-whisper"


def flat(layout):
    """[(label, type, enabled, toggle_type, toggle_state, [children...])] of the top level."""
    return [(n["label"], n["type"], n["enabled"], n["toggle_type"], n["toggle_state"],
             [(c["label"], c["enabled"], c["toggle_type"], c["toggle_state"]) for c in n["children"]])
            for n in layout["children"]]


def test_the_tray_menu_is_the_model_of_the_daemon(session):
    session.desktop.wait_event(lambda e: e.get("ev") == "register")
    layout = session.wait_layout(lambda lay: len(lay["children"]) > 5, "the full menu")
    entries = model.menu_entries(session.daemon.menu)
    assert len(layout["children"]) == len(entries)
    for node, entry in zip(layout["children"], entries):
        if entry.kind == "separator":
            assert node["type"] == "separator"
            continue
        assert node["label"] == entry.label and node["enabled"] is entry.sensitive, (node, entry)
        if entry.kind == "check":
            assert node["toggle_type"] == "checkmark" and node["toggle_state"] == int(entry.active)
        if entry.kind == "submenu":
            assert node["children_display"] == "submenu"
            assert [(c["label"], c["toggle_type"], c["toggle_state"]) for c in node["children"]] == [
                (c.label, "radio", int(c.active)) for c in entry.children]
    labels = [n["label"] for n in layout["children"]]
    assert labels[0] == "Idle" and not layout["children"][0]["enabled"]
    assert "Language: EN" in labels and "Model: medium" in labels and "Output: PASTE" in labels
    assert "Enter after insert: OFF" in labels and "Mic: System Default" in labels
    assert "Voice trigger: not installed" in labels and "Reload Actions" in labels and labels[-1] == "Emergency Stop"
    assert any(label and label.startswith("⏎ hello there  ") for label in labels)
    ru = next(c for n in layout["children"] if n["label"] == "Language: EN" for c in n["children"] if c["label"] == "RU")
    assert ru["toggle_type"] == "radio" and ru["toggle_state"] == 0 and ru["enabled"]


def test_activating_a_tray_item_sends_menu_click(session):
    session.desktop.wait_event(lambda e: e.get("ev") == "register")
    layout = session.wait_layout(lambda lay: len(lay["children"]) > 5, "the full menu")
    ru = next(c for n in layout["children"] if n["label"] == "Language: EN" for c in n["children"] if c["label"] == "RU")
    emergency = layout["children"][-1]
    toggle = next(n for n in layout["children"] if (n["label"] or "").startswith("Enter after insert"))
    for node, wanted in ((ru, "lang:ru"), (toggle, "enter:toggle"), (emergency, "emergency")):
        session.desktop.ask("click", id=node["id"])
        session.daemon.wait(lambda w=wanted: {"id": w} in session.daemon.calls_of("menu.click"), what=f"click {wanted}")
    header = layout["children"][0]
    before = len(session.daemon.calls_of("menu.click"))
    session.desktop.ask("click", id=header["id"])                  # a disabled item: GTK drops the activation
    time.sleep(0.3)
    assert len(session.daemon.calls_of("menu.click")) == before


def test_a_new_menu_event_rebuilds_the_menu_and_switches_the_icon(session):
    session.desktop.wait_event(lambda e: e.get("ev") == "register")
    session.wait_layout(lambda lay: len(lay["children"]) > 5, "the full menu")
    session.daemon.push(menu_model(recording=True))
    layout = session.wait_layout(lambda lay: lay["children"][0]["label"] == "● Recording...", "the recording header")
    assert session.desktop.ask("item")["IconName"] == "local-whisper-recording"
    assert (LINUX / "ui_gtk3" / "icons" / "local-whisper-recording.svg").is_file()
    assert layout["children"][0]["enabled"] is False
    session.daemon.push(menu_model(recording=False))
    session.wait_layout(lambda lay: lay["children"][0]["label"] == "Idle", "the idle header")
    assert session.desktop.ask("item")["IconName"] == "local-whisper-idle-symbolic"


FAST_REFRESH = {"LW_GTK_MENU_REFRESH_SECS": "0.4"}


@pytest.mark.parametrize("session", [FAST_REFRESH], indirect=True)
def test_the_menu_is_asked_for_again_while_there_are_recent_dictations(session):
    d = session.daemon
    d.wait(lambda: len(d.calls_of("menu.open")) >= 3, timeout=6, what="three periodic menu.open requests")


@pytest.mark.parametrize("session", [FAST_REFRESH], indirect=True)
def test_with_no_recent_dictations_the_menu_is_not_polled(session):
    d = session.daemon
    d.push({"t": "menu", **build_menu(False, now=NOW, entries=[], mics=[], models=["medium"])})
    time.sleep(1.5)
    session.wait_layout(lambda lay: not any((n["label"] or "").startswith("⏎") for n in lay["children"]), "no recent")
    count = len(d.calls_of("menu.open"))
    time.sleep(1.5)
    assert len(d.calls_of("menu.open")) == count, "the client keeps asking although nothing ages"


# ================================================================ notifications and the connection

def test_a_notify_event_is_shown_through_the_notification_service(session):
    session.daemon.push({"t": "notify", "title": "Pasted", "body": "a <b> & c"})
    note = session.desktop.wait_event(lambda e: e.get("ev") == "notify")
    assert note == {"ev": "notify", "app": "local-whisper", "summary": "Pasted", "body": "a &lt;b&gt; &amp; c"}


def test_the_client_announces_the_capabilities_it_can_serve(session):
    assert session.daemon.hellos == [("gtk", ["menu", "notify", "overlay"])]


def test_a_second_client_does_not_start(session, desktop, tmp_path):
    done = subprocess.run([sys.executable, "-m", "ui_gtk3", "--socket", session.daemon.path], cwd=tmp_path,
                          env=desktop.env(), capture_output=True, text=True, timeout=60)
    assert done.returncode == 75 and "already running" in done.stderr


def test_without_a_display_the_client_exits_instead_of_reaching_the_live_session(desktop, tmp_path):
    env = desktop.env()
    env["DISPLAY"] = ":9999"                                       # no such display
    done = subprocess.run([sys.executable, "-m", "ui_gtk3", "--socket", str(tmp_path / "none.sock")], cwd=tmp_path,
                          env=env, capture_output=True, text=True, timeout=60)
    assert done.returncode == 1 and "cannot open the X display" in done.stderr


def test_the_client_reconnects_after_the_daemon_restarts_and_gets_the_snapshot_again(session):
    d = session.daemon
    d.push(overlay_event(text="Listening..."))
    _strip, wid = session.strip()
    session.desktop.wait_event(lambda e: e.get("ev") == "register")
    d.restart()
    deadline = time.monotonic() + 5
    while session.desktop.mapped(wid) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not session.desktop.mapped(wid), "a strip stayed on screen with no daemon behind it"
    session.wait_layout(lambda lay: [n["label"] for n in lay["children"]] == ["local-whisper daemon is not running"],
                        "the offline menu")
    d.wait(lambda: len(d.hellos) == 2, timeout=10, what="the second hello")        # first retry after 0.5 s
    strip, _wid = session.strip()                                   # the snapshot shows the overlay again
    assert close_to(strip.getpixel((200, 3)), over_white(TRACK))
    session.wait_layout(lambda lay: len(lay["children"]) > 5, "the menu again")


# ================================================================ the daemon starts the client

def rpc(path, method, params=None, timeout=5.0):
    """One request to the daemon's socket as a `test` client; returns the result."""
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(timeout)
        sock.connect(str(path))
        sock.sendall((json.dumps({"t": "hello", "client": "test", "proto": 1, "caps": []}) + "\n" +
                      json.dumps({"t": "req", "id": 1, "method": method, "params": params or {}}) + "\n").encode())
        buffer = b""
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                raise AssertionError("the daemon closed the connection")
            buffer += chunk
            for line in buffer.split(b"\n")[:-1]:
                message = json.loads(line)
                if message.get("t") == "res" and message.get("id") == 1:
                    assert message["ok"], message
                    return message["result"]


def other_clients(sock):
    """The kinds of the connected clients, without the `test` connection of this helper."""
    return [c["client"] for c in rpc(sock, "state.get")["clients"] if c["client"] != "test"]


def test_the_daemon_starts_the_gtk_client_after_ten_seconds_without_a_shell_client(desktop, tmp_path):
    env = desktop.env()
    daemon_log = open(tmp_path / "daemon.out", "w")
    daemon = subprocess.Popen([sys.executable, "-m", "localwhisper", "--test-hooks", "--no-hotkey", "--fallback-ui", "on"],
                              cwd=tmp_path, env=env, stdout=daemon_log, stderr=subprocess.STDOUT)
    try:
        sock = paths.socket_path()
        deadline = time.monotonic() + 20
        while not sock.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert sock.exists(), "the daemon did not come up"
        started = time.monotonic()
        time.sleep(4)
        assert other_clients(sock) == [], "a client at 4 s"
        assert desktop.find_window(timeout=0.5) is None

        clients = []
        while time.monotonic() - started < 20 and "gtk" not in clients:
            time.sleep(0.25)
            clients = other_clients(sock)
        waited = time.monotonic() - started
        assert "gtk" in clients, f"no client within 20 s; log:\n{(paths.log_file()).read_text()[-1500:]}"
        assert 9.0 <= waited <= 16.0, f"the client arrived after {waited:.1f} s, not after about 10 s"
        gtk = next(c for c in rpc(sock, "state.get")["clients"] if c["client"] == "gtk")
        assert gtk["caps"] == ["menu", "notify", "overlay"]
        desktop.wait_event(lambda e: e.get("ev") == "register")
        text = paths.log_file().read_text()
        assert "no Shell extension after 10 s - started the GTK fallback UI" in text

        daemon.terminate()
        assert daemon.wait(15) == 0
        end = time.monotonic() + 10
        while time.monotonic() < end and subprocess.run(["pgrep", "-f", "-x", f"{sys.executable} -m ui_gtk3"],
                                                        capture_output=True).returncode == 0:
            time.sleep(0.2)
        assert subprocess.run(["pgrep", "-f", "-x", f"{sys.executable} -m ui_gtk3"],
                              capture_output=True).returncode == 1, "the client outlived the daemon"
    finally:
        if daemon.poll() is None:
            daemon.kill()
        daemon_log.close()
