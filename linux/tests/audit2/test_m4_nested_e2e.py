"""M4 audit, step 3: the whole product in a nested GNOME Shell, nothing mocked except the network.

  * a nested headless GNOME Shell 50 on a private bus (tests/nested harness) with the real
    extension local-whisper@local loaded;
  * the real daemon as a separate process (`python -m localwhisper --test-hooks --no-hotkey
    --inserter real --fallback-ui off`) with the real UiServer and the real `shell` inserter;
  * a Gtk4 test window with one entry as the focused client;
  * the trigger is simulated by the daemon's own `feed` request (press, replay of a WAV through the
    real recorder `file:` source, release), not by evdev;
  * the model is `API` and `api.json` points at a loopback relay to the bare whisper server on
    127.0.0.1:8003 (never 8002); the relay can delay the answer so the transcribing phase lasts;
  * PATH of the daemon starts with fake ydotool, wl-copy, xclip, xdotool, wtype, notify-send and
    pw-play that log and fail, so if the shell backend ever fell through, nothing could reach the
    live desktop, and the log of the fakes is asserted empty.

Screenshots of every overlay phase and of the open panel menu are written to
docs/test-reports/screens/. Run:

    python3 -m pytest tests/audit2/test_m4_nested_e2e.py -m nested -q -s
"""

import http.client
import http.server
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from tests.nested import shellharness as H
from tests.nested.extprobe import EXTENSION, ExtensionProbe

pytestmark = [pytest.mark.nested, pytest.mark.server]

LINUX = Path(__file__).resolve().parents[2]
AUDIO = LINUX / "tests" / "audio"
SCREENS = Path(os.environ.get("LW_M4_SCREENS") or LINUX / "docs" / "test-reports" / "screens")
HELLO = "Hello world, this is a test of the local dictation system."
RU = "Привет! Это проверка системы локальной диктовки."
SHELL_CAPS = {"overlay", "menu", "notify", "clipboard", "keys", "type", "focus"}
FAKE_TOOLS = ("ydotool", "ydotoold", "wl-copy", "wl-paste", "xclip", "xsel", "xdotool", "wtype", "dotool",
              "notify-send", "pw-play", "paplay", "canberra-gtk-play")


# ---------------------------------------------------------------- loopback relay with a delay

class Relay(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), _Handler)
        self.delay = 0.0
        self.requests = []          # (method, path, bytes)

    @property
    def base(self):
        return f"http://127.0.0.1:{self.server_address[1]}"


class _Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _forward(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else None
        self.server.requests.append((self.command, self.path, length))
        if self.path.startswith("/inference"):
            time.sleep(self.server.delay)
        conn = http.client.HTTPConnection("127.0.0.1", 8003, timeout=90)       # the only upstream: the bare server
        headers = {k: v for k, v in self.headers.items() if k.lower() not in ("host", "connection")}
        conn.request(self.command, self.path, body, headers)
        resp = conn.getresponse()
        data = resp.read()
        self.send_response(resp.status)
        for k, v in resp.getheaders():
            if k.lower() not in ("transfer-encoding", "connection", "content-length"):
                self.send_header(k, v)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
        conn.close()

    do_GET = do_POST = _forward

    def log_message(self, *args):
        pass


# ---------------------------------------------------------------- rig

class Rig:
    def __init__(self, lw_dirs, tmp_path):
        self.dirs = lw_dirs
        self.fakes = tmp_path / "fakes"
        self.fakes.mkdir()
        self.calls = self.fakes / "calls.log"
        for name in FAKE_TOOLS:
            f = self.fakes / name
            f.write_text(f'#!/bin/sh\necho "{name} $*" >> "{self.calls}"\nexit 1\n')
            f.chmod(0o755)
        self.relay = Relay()
        threading.Thread(target=self.relay.serve_forever, daemon=True).start()
        self.env = {"PATH": f"{self.fakes}:/usr/bin:/bin", "HOME": str(lw_dirs.user_home), "LANG": "C.UTF-8",
                    "PYTHONPATH": str(LINUX), "PYTHONUNBUFFERED": "1", "NO_AT_BRIDGE": "1",
                    "LW_HOME": str(lw_dirs.home), "LW_STATE_DIR": str(lw_dirs.state),
                    "LW_RUNTIME_DIR": str(lw_dirs.runtime)}
        (lw_dirs.home / "model").write_text("API")
        (lw_dirs.home / "api.json").write_text(json.dumps({
            "providers": [{"kind": "whispercpp", "url": self.relay.base + "/inference", "health_url": self.relay.base + "/health"}],
            "local": {"server_url": "http://127.0.0.1:8003/inference"}}))
        self.daemon = None

    def start_daemon(self):
        self.daemon = subprocess.Popen(
            [sys.executable, "-m", "localwhisper", "--test-hooks", "--no-hotkey", "--inserter", "real", "--fallback-ui", "off"],
            env=self.env, cwd=str(self.dirs.user_home), stdin=subprocess.DEVNULL,
            stdout=open(self.dirs.state / "daemon.out", "wb"), stderr=open(self.dirs.state / "daemon.err", "wb"))
        sock = self.dirs.runtime / "local-whisper" / "ui.sock"
        end = time.monotonic() + 15
        while not sock.exists() and time.monotonic() < end:
            assert self.daemon.poll() is None, (self.dirs.state / "daemon.err").read_text()
            time.sleep(0.1)
        assert sock.exists()

    def lwctl(self, *args, timeout=180):
        res = subprocess.run([sys.executable, "-m", "localwhisper.cli", *args], env=self.env, cwd=str(self.dirs.user_home),
                             capture_output=True, text=True, timeout=timeout)
        return res.returncode, res.stdout, res.stderr

    def feed_popen(self, wav, lang, speed=1.0):
        return subprocess.Popen([sys.executable, "-m", "localwhisper.cli", "feed", str(wav), "--lang", lang,
                                 "--speed", str(speed), "--daemon", "--timeout", "120"],
                                env=self.env, cwd=str(self.dirs.user_home), stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def status(self):
        code, out, err = self.lwctl("status")
        assert code == 0, err
        return json.loads(out)

    def log(self):
        p = self.dirs.state / "whisper-dictate.log"
        return p.read_text(errors="replace") if p.exists() else ""

    def stop(self):
        if self.daemon is not None and self.daemon.poll() is None:
            self.daemon.terminate()
            try:
                self.daemon.wait(timeout=15)
            except subprocess.TimeoutExpired:
                self.daemon.kill()
                self.daemon.wait()
        self.relay.shutdown()
        self.relay.server_close()


def clipboard(shell, kind="CLIPBOARD", timeout=5.0):
    shell.eval_js("globalThis.lwClip = undefined")
    ok, value = shell.eval_js(
        f"imports.gi.St.Clipboard.get_default().get_text(imports.gi.St.ClipboardType.{kind}, "
        "(c, t) => { globalThis.lwClip = (t === null ? '<null>' : t); })")
    assert ok, value
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        ok, value = shell.eval_js("globalThis.lwClip")
        if ok and value is not None:
            return value
        time.sleep(0.05)
    raise AssertionError("clipboard read-back never came")


def ui_request(rig, method, params, timeout=5.0):
    """One request to the daemon over its UI socket as a throwaway `test` client. The overlay clicks of
    scenario A go this way and not through the harness's virtual pointer: creating that pointer makes the
    nested seat change its capabilities and the Gtk window can lose the keyboard focus (see the report)."""
    import socket
    sock = socket.socket(socket.AF_UNIX)
    sock.settimeout(timeout)
    sock.connect(str(rig.dirs.runtime / "local-whisper" / "ui.sock"))
    f = sock.makefile("rwb")
    try:
        f.write((json.dumps({"t": "hello", "client": "test", "proto": 1, "caps": []}) + "\n").encode())
        f.write((json.dumps({"t": "req", "id": 1, "method": method, "params": params}) + "\n").encode())
        f.flush()
        while True:
            line = f.readline()
            assert line, "the daemon closed the connection"
            msg = json.loads(line)
            if msg.get("t") == "res" and msg.get("id") == 1:
                assert msg["ok"], msg
                return msg.get("result")
    finally:
        sock.close()


def words(text):
    """Lower-case letters and digits only, split on everything else: whisper adds quotes and varies punctuation."""
    return re.findall(r"[\w]+", text.lower())


def wait_until(predicate, timeout=10.0, what="the awaited state"):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        value = predicate()
        if value:
            return value
        time.sleep(0.05)
    raise AssertionError(f"timed out waiting for {what}")


class Shots:
    """Crops of nested-session screenshots, saved under docs/test-reports/screens/."""

    def __init__(self, shell):
        self.shell = shell
        self.saved = {}
        SCREENS.mkdir(parents=True, exist_ok=True)

    def take(self, name, box):
        src = self.shell.screenshot(name + ".raw.png")
        img = H.load_png(src).crop(box)
        out = SCREENS / f"{name}.png"
        img.save(out, optimize=True)
        self.saved[name] = out
        return img


def shell_problems(logs):
    text = (logs / "run.err").read_text(errors="replace")
    return [l for l in text.splitlines()
            if re.search(r"Gjs-CRITICAL|JS ERROR|\[local-whisper\]", l) and "-Message" not in l]


@pytest.fixture
def rig(lw_dirs, tmp_path):
    r = Rig(lw_dirs, tmp_path)
    try:
        yield r
    finally:
        r.stop()


def test_nested_session_end_to_end_with_screenshots(make_nested_shell, rig, lw_dirs):
    rig.start_daemon()
    shell = make_nested_shell(extensions=[EXTENSION], extra_env={"LW_TEST": "1", "LW_RUNTIME_DIR": str(lw_dirs.runtime)})
    probe = ExtensionProbe(shell)
    probe.wait_state(lambda s: s["connected"], what="the extension to connect")
    wait_until(lambda: {c["client"] for c in rig.status()["clients"]} >= {"shell"}, 10, "the shell client in lwctl status")
    status = rig.status()
    shell_client = [c for c in status["clients"] if c["client"] == "shell"][0]
    assert set(shell_client["caps"]) == SHELL_CAPS, shell_client
    assert status["inserter"] == "real"

    win = shell.start_testwin()
    win.wait_for(lambda ls: "FOCUS in" in ls, 10)
    focus = wait_until(lambda: probe.state()["focus"], 10, "the extension to report the focus")
    assert focus["wm_class"] == "test.localwhisper.TestWin"

    shots = Shots(shell)
    TOP = (0, 0, 1280, 110)
    states = {}

    # ------------------------------------------------------------ scenario A: English, pinned overlay, delayed server
    rig.relay.delay = 3.0
    feed = rig.feed_popen(AUDIO / "en_hello.wav", "en")
    pending = {"listening": lambda s: s["overlay"]["visible"] and s["overlay"]["dotVisible"] and s["overlay"]["timer"] in ("0:02", "0:03"),
               "transcribing": lambda s: s["overlay"]["visible"] and s["overlay"]["text"].startswith("Transcribing")}
    pinned = False
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline and (feed.poll() is None or "final" not in shots.saved):
        try:
            st = probe.state()
        except H.NestedError:
            continue
        ov = st["overlay"]
        if not pinned and ov["visible"] and ov["dotVisible"]:
            for phase in ("down", "up"):                         # a click on the strip background toggles the pin
                ui_request(rig, "overlay.click", {"target": "bg", "phase": phase})
            pinned = True
        for name, pred in list(pending.items()):
            if pred(st):
                shots.take(name, TOP)
                states[name] = ov
                del pending[name]
        if feed.poll() is not None and not pending and "final" not in shots.saved:
            st = wait_until(lambda: (lambda s: s if s["overlay"]["visible"] and HELLO[:20] in s["overlay"]["text"] else None)(probe.state()),
                            5, "the final text on the overlay")
            time.sleep(0.2)
            shots.take("final", TOP)
            states["final"] = st["overlay"]
        time.sleep(0.03)
    out, err = feed.communicate(timeout=30)
    assert feed.returncode == 0, (out, err, rig.log()[-3000:])
    result = json.loads(out.strip().splitlines()[-1])
    assert result["text"] == HELLO and result["inserted"] is True and result["mode"] == "paste" and result["target_ok"] is True, result
    win.wait_for(lambda ls: win.text() == HELLO, 10)
    assert win.text() == HELLO
    assert set(shots.saved) >= {"listening", "transcribing", "final"}, (shots.saved, states)
    assert "overlay pinned" in rig.log() or pinned, "the pin click did not register"
    assert clipboard(shell, "CLIPBOARD") == HELLO and clipboard(shell, "PRIMARY") == HELLO
    # unpin: the strip goes away
    st = probe.state()
    assert st["overlay"]["visible"], "the pinned overlay vanished"
    for phase in ("down", "up"):
        ui_request(rig, "overlay.click", {"target": "bg", "phase": phase})
    probe.wait_state(lambda s: not s["overlay"]["visible"], 10, what="the overlay to hide after unpinning")

    # ------------------------------------------------------------ scenario B: Russian, normal linger
    rig.relay.delay = 0.0
    code, out, err = rig.lwctl("feed", str(AUDIO / "ru_hello.wav"), "--lang", "ru", "--speed", "10", "--daemon", "--timeout", "120")
    assert code == 0, (out, err, rig.log()[-3000:])
    result = json.loads(out.strip().splitlines()[-1])
    assert words(result["text"]) == words(RU), result
    ru_text = result["text"]
    win.wait_for(lambda ls: win.text() == HELLO + ru_text, 10)

    # ------------------------------------------------------------ scenario C: focus moves while the text is on its way
    rig.relay.delay = 6.0
    feed = rig.feed_popen(AUDIO / "en_hello.wav", "en", speed=10)
    wait_until(lambda: probe.state()["overlay"]["text"].startswith("Transcribing"), 30, "the transcribing phase")
    win2 = shell.start_testwin()                                  # takes the focus from window 1
    win2.wait_for(lambda ls: "FOCUS in" in ls, 10)
    clip_shot_taken = False
    deadline = time.monotonic() + 40
    while time.monotonic() < deadline and not clip_shot_taken:
        st = probe.state()
        if st["overlay"]["visible"] and st["overlay"]["text"].startswith("CLIPBOARD:"):
            shots.take("clipboard_prefix", TOP)
            states["clipboard_prefix"] = st["overlay"]
            clip_shot_taken = True
        time.sleep(0.03)
    out, err = feed.communicate(timeout=60)
    result = json.loads(out.strip().splitlines()[-1])
    assert clip_shot_taken, (result, rig.log()[-2500:])
    assert result["target_ok"] is False and result["mode"] == "copy" and result["inserted"] is True, result
    assert win.text() == HELLO + ru_text and win2.text() == "", "a misdirected dictation reached a window"
    assert clipboard(shell, "CLIPBOARD") == HELLO
    assert "focus moved since the key was released" in rig.log()

    # ------------------------------------------------------------ the panel menu, opened
    probe.wait_state(lambda s: not s["overlay"]["visible"], 10, what="the clipboard-prefix overlay to hide after its 2 s linger")
    st = probe.state()
    probe.click_rect(st["button"]["rect"])
    st = probe.wait_state(lambda s: s["button"]["open"] and s["button"]["items"][0]["visible"], what="menu open")
    time.sleep(0.4)
    shots.take("menu_open", (640, 0, 1280, 700))
    states["menu_titles"] = [i.get("title") or "---" for i in st["button"]["items"] if i["visible"]]
    probe.click_rect(st["button"]["rect"])
    probe.wait_state(lambda s: not s["button"]["open"], what="menu closed")

    # ------------------------------------------------------------ settled state and hygiene
    assert rig.status()["phase"] == "idle"
    calls = rig.calls.read_text() if rig.calls.exists() else ""
    assert calls == "", "a fake external tool was called: " + calls
    log = rig.log()
    assert "Traceback" not in log and "insert: no backend" not in log
    assert "insert: paste via shell" in log
    assert shell_problems(shell.logs) == []
    (SCREENS / "m4_states.json").write_text(json.dumps(states, ensure_ascii=False, indent=1))
    print("SHOTS", {k: str(v) for k, v in shots.saved.items()})
    print("MENU", states["menu_titles"])
    print("APPLINES\n" + "\n".join(l for l in log.splitlines() if "recording: app=" in l or "target at release" in l))
    print("LOG-TAIL\n" + "\n".join(log.splitlines()[-40:]))


def test_daemon_restart_and_crash_while_the_extension_is_loaded(make_nested_shell, rig, lw_dirs):
    """`systemctl --user restart local-whisper` (and Restart=on-failure after a crash) with the extension loaded:
    the panel client reconnects by itself, the stale socket of a killed daemon is replaced, and the next
    dictation reaches the focused window through the shell backend."""
    import signal
    rig.start_daemon()
    shell = make_nested_shell(extensions=[EXTENSION], extra_env={"LW_TEST": "1", "LW_RUNTIME_DIR": str(lw_dirs.runtime)})
    probe = ExtensionProbe(shell)
    probe.wait_state(lambda s: s["connected"], what="the first connection")
    win = shell.start_testwin()
    win.wait_for(lambda ls: "FOCUS in" in ls, 10)
    texts = []

    def dictate_and_check(round_name):
        code, out, err = rig.lwctl("feed", str(AUDIO / "en_hello.wav"), "--lang", "en", "--speed", "20", "--daemon", "--timeout", "120")
        assert code == 0, (round_name, out, err, rig.log()[-2000:])
        texts.append(json.loads(out.strip().splitlines()[-1])["text"])
        win.wait_for(lambda ls: win.text() == HELLO * len(texts), 10)

    dictate_and_check("first start")
    hellos = probe.state()["hellos"]

    # orderly restart
    rig.daemon.send_signal(signal.SIGTERM)
    assert rig.daemon.wait(timeout=15) == 0
    probe.wait_state(lambda s: not s["connected"], 10, what="the extension to notice the daemon is gone")
    assert not probe.state()["overlay"]["visible"], "an overlay stayed on screen without a daemon"
    t0 = time.monotonic()
    rig.start_daemon()
    probe.wait_state(lambda s: s["connected"] and s["hellos"] > hellos, 15, what="the reconnection after a restart")
    reconnect_secs = time.monotonic() - t0
    wait_until(lambda: {c["client"] for c in rig.status()["clients"]} >= {"shell"}, 10, "the shell client after the restart")
    dictate_and_check("after restart")
    hellos = probe.state()["hellos"]

    # crash: SIGKILL leaves the socket file and the lock behind
    rig.daemon.send_signal(signal.SIGKILL)
    rig.daemon.wait(timeout=10)
    assert (lw_dirs.runtime / "local-whisper" / "ui.sock").exists(), "expected a stale socket after SIGKILL"
    probe.wait_state(lambda s: not s["connected"], 10, what="the extension to notice the crash")
    t0 = time.monotonic()
    rig.start_daemon()
    probe.wait_state(lambda s: s["connected"] and s["hellos"] > hellos, 15, what="the reconnection after a crash")
    crash_reconnect_secs = time.monotonic() - t0
    dictate_and_check("after crash")
    log = rig.log()
    assert "removed a stale socket" in log
    assert shell_problems(shell.logs) == []
    assert (rig.calls.read_text() if rig.calls.exists() else "") == ""
    print(f"RECONNECT restart={reconnect_secs:.1f}s crash={crash_reconnect_secs:.1f}s")
