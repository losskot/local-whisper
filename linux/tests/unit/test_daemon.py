"""The daemon (PLAN T11): start-up sequence, single instance, socket requests, hotkey to insertion,
the focus poll, test hooks, shutdown, `lwctl`, and the systemd unit.

Everything runs against temporary `LW_*` directories. The recorder is the real recorder process on
a `file:` source, the transcription server is a mock on a loopback port, the hotkey is the real
`EvdevReader` over scripted fake devices, the UI client is `FakeShell` over the real socket, and
insertion is the in-memory sink (or the real `Inserter` talking to `FakeShell`). Nothing reaches
ydotool, a clipboard, speakers, notifications or the owner's input devices.
"""

import asyncio
import contextlib
import json
import os
import shutil
import signal
import subprocess
import sys
import wave
from pathlib import Path

import pytest

from localwhisper import cli, config, paths, recent
from localwhisper.controller import Timings, default_recorder_factory
from localwhisper.daemon import AlreadyRunning, Daemon, FocusCache, Options, acquire_lock
from localwhisper.focus import FocusProvider
from localwhisper.hotkey import EvdevReader
from tests.unit.mockhttp import MockServer, Reply
from tests.unit.test_hotkey import RCTRL, Bus
from tests.unit.uiwire import FakeShell, Wire, log_text, until

LINUX = Path(__file__).resolve().parents[2]
SYSTEMD_ANALYZE = shutil.which("systemd-analyze")        # resolved now: the autouse fixture empties PATH
ORIGINAL_PATH = os.environ.get("PATH", os.defpath)
AUDIO = LINUX / "tests" / "audio"
HELLO_WAV = AUDIO / "en_hello.wav"
UNIT_FILE = LINUX / "systemd" / "local-whisper.service"
SPEED = 100                      # replay speed of the `file:` recorder: the 3.5 s file takes 35 ms
FAST = Timings(warmup_attempt_secs=5.0, finalize_delay_secs=0.05, finalize_watchdog_secs=2.0,
               overlay_linger_secs=0.05, misdirected_extra_linger_secs=0.1, double_chime_gap_secs=0.02)
WINDOW_A = {"app_id": "org.gnome.gedit", "wm_class": "gedit", "pid": 111, "window_id": "w1", "title": "notes",
            "fullscreen": False}
WINDOW_B = {"app_id": "org.gnome.Nautilus", "wm_class": "nautilus", "pid": 222, "window_id": "w2", "title": "files",
            "fullscreen": False}


@pytest.fixture(autouse=True)
def isolated_tools(monkeypatch, tmp_path):
    """The local provider must be the server of api.json even on a machine with whisper-cli."""
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))


def says(text, language="english", **kwargs):
    return Reply(200, json_body={"text": text, "language": language}, **kwargs)


def point_at(server, model="API"):
    """Settings that send every segment to the mock server."""
    (paths.lw_home() / "model").write_text(model)
    (paths.lw_home() / "api.json").write_text(json.dumps({
        "providers": [{"kind": "whispercpp", "url": server.url(), "health_url": server.url("/health")}],
        "local": {"server_url": server.url()}}))


@contextlib.asynccontextmanager
async def running(options=None, *, wav=HELLO_WAV, speed=SPEED, **kwargs):
    kwargs.setdefault("timings", FAST)
    kwargs.setdefault("focus_active_secs", 0.01)
    kwargs.setdefault("focus_idle_secs", 0.01)
    if wav is not None:
        kwargs.setdefault("recorder_factory", default_recorder_factory(source=f"file:{wav}", speed=speed))
    daemon = Daemon(options or Options(test_hooks=True, hotkey=False), **kwargs)
    await daemon.start()
    try:
        yield daemon
    finally:
        await daemon.stop()


async def lwctl(*args):
    """The `lwctl` command line as a child process: (exit code, stdout, stderr)."""
    env = dict(os.environ, PYTHONPATH=str(LINUX))
    proc = await asyncio.create_subprocess_exec(sys.executable, "-m", "localwhisper.cli", *args, cwd=LINUX, env=env,
                                                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    out, err = await asyncio.wait_for(proc.communicate(), 60)
    return proc.returncode, out.decode(), err.decode()


class NoFocus(FocusProvider):
    pass


class Spawned:
    """Stands for `spawn_detached`: remembers the commands instead of starting them."""

    def __init__(self):
        self.argv = []

    def __call__(self, argv):
        self.argv.append(list(argv))


# ================================================================ start-up (SPEC 13.1)

def test_startup_follows_the_spec_order_and_posts_the_loaded_notification(run):
    async def body():
        (paths.lw_home() / "enter").write_text("on")
        (paths.lw_home() / "lang").write_text("ru")
        (paths.lw_home() / "output").write_text("type")
        (paths.lw_home() / "model").write_text("API")
        (paths.lw_home() / "actions.py").write_text("actions = []\n")
        async with running() as d:
            text = log_text()
            order = ["daemon: starting local-whisper", "actions: loaded", "actions: enabled", "ui: listening on",
                     "hotkey: disabled by --no-hotkey",
                     "loaded (trigger=rightctrl, lang=ru, output=type, model=API, mic=System Default)"]
            positions = [text.index(item) for item in order]
            assert positions == sorted(positions)
            assert d.notifications[-1] == {"title": "local-whisper",
                                           "text": "Loaded (RU / TYPE⏎ / API +actions) - hold right Control"}
    run(body())


def test_loaded_notification_of_a_plain_setup_and_the_actions_disabled_line(run):
    async def body():
        async with running() as d:
            assert "actions: disabled" in log_text()
            assert d.notifications[-1]["text"] == "Loaded (EN / PASTE / medium) - hold right Control"
    run(body())


def test_a_configured_trigger_shows_in_the_log_and_the_notification(run):
    async def body():
        (paths.lw_home() / "trigger").write_text("leftctrl+leftalt")
        async with running() as d:
            assert "loaded (trigger=leftctrl+leftalt," in log_text()
            assert d.notifications[-1]["text"].endswith("hold left Control + left Alt")
    run(body())


def test_first_start_writes_the_default_api_json_and_an_existing_one_is_kept(run):
    async def body():
        path = paths.lw_home() / "api.json"
        assert not path.exists()
        async with running():
            pass
        assert json.loads(path.read_text())["providers"][0]["kind"] == "whispercpp"
        assert "api: wrote the default api.json" in log_text()
        path.write_text('{"providers": []}')
        async with running():
            pass
        assert path.read_text() == '{"providers": []}'
    run(body())


def test_a_leftover_scratch_directory_is_moved_into_the_archive_at_start(run):
    async def body():
        leftover = paths.scratch_dir() / "chunks"
        leftover.mkdir(parents=True)
        (leftover / "chunk_000.wav").write_bytes(b"RIFFdata")
        async with running():
            moved = [p for p in paths.archive_dir().iterdir() if p.name.endswith("_recovered_chunks")]
            assert len(moved) == 1 and (moved[0] / "chunk_000.wav").read_bytes() == b"RIFFdata"
            assert not leftover.exists()
    run(body())


def test_the_recent_dictations_are_loaded_at_start(run):
    async def body():
        (paths.lw_home() / "recent.json").write_text(json.dumps([{"text": "before", "time": 1, "inserted": True,
                                                                  "app": "x"}]))
        recent.entries.clear()
        async with running():
            assert [e["text"] for e in recent.entries] == ["before"]
    run(body())


# ================================================================ single instance and the socket

def test_a_second_daemon_is_refused_while_the_first_runs_and_the_lock_is_free_after_stop(run):
    async def body():
        async with running():
            second = Daemon(Options(test_hooks=True, hotkey=False))
            with pytest.raises(AlreadyRunning):
                await second.start()
            assert "another daemon is already running" in log_text()
            wire = await Wire.connect()                          # the first one still answers
            assert (await wire.hello("cli"))["t"] == "hello"
            await wire.close()
        async with running():
            pass
    run(body())


def test_acquire_lock_is_exclusive_per_file_and_records_the_pid(run):
    paths.ensure_dirs()
    path = paths.socket_dir() / "x.lock"
    fd = acquire_lock(path)
    assert path.read_text().strip() == str(os.getpid())
    with pytest.raises(AlreadyRunning):
        acquire_lock(path)
    os.close(fd)
    os.close(acquire_lock(path))


def test_a_second_process_exits_with_75_and_says_so(run):
    async def body():
        async with running():
            env = dict(os.environ, PYTHONPATH=str(LINUX))
            proc = await asyncio.create_subprocess_exec(sys.executable, "-m", "localwhisper", "--test-hooks",
                                                        "--no-hotkey", cwd=LINUX, env=env,
                                                        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
            out, err = await asyncio.wait_for(proc.communicate(), 30)
            assert proc.returncode == 75 and "already running" in err.decode()
    run(body())


def test_a_socket_file_left_by_a_crashed_daemon_does_not_stop_the_next_start(run):
    async def body():
        import socket
        paths.ensure_dirs()
        dead = socket.socket(socket.AF_UNIX)
        dead.bind(str(paths.socket_path()))
        dead.close()
        async with running():
            wire = await Wire.connect()
            assert (await wire.hello("cli"))["t"] == "hello"
            await wire.close()
    run(body())


# ================================================================ requests from clients

def test_the_hello_is_followed_by_the_overlay_menu_and_state_snapshots(run):
    async def body():
        async with running():
            shell = await FakeShell.connect()
            await until(lambda: shell.of("state") and shell.of("menu") and shell.of("overlay"))
            assert [e["t"] for e in shell.events[:4]] == ["hello", "overlay", "menu", "state"]
            assert shell.events[0]["daemon"] and shell.events[0]["proto"] == 1
            assert shell.of("overlay")[0]["visible"] is False
            assert shell.of("state")[0] == {"t": "state", "recording": False, "warming": False, "locked": False,
                                            "jobs": 0, "phase": "idle", "trigger_label": "right Control"}
            assert shell.of("menu")[0]["icon"] == "idle"
            await shell.close()
    run(body())


def test_state_get_reports_the_state_and_facts_about_the_process(run):
    async def body():
        async with running():
            shell = await FakeShell.connect(caps=("overlay",))
            reply = await shell.ask(1, "state.get")
            status = reply["result"]
            assert reply["ok"] is True
            assert status["recording"] is False and status["phase"] == "idle" and status["jobs"] == 0
            assert status["trigger"] == "rightctrl" and status["trigger_label"] == "right Control"
            assert status["pid"] == os.getpid() and status["test_hooks"] is True and status["inserter"] == "memory"
            assert status["clients"] == [{"client": "shell", "caps": ["overlay"]}]
            assert (await shell.ask(2, "ping"))["result"] == "pong"
            await shell.close()
    run(body())


def test_settings_can_be_read_written_and_cycled_and_the_menu_is_pushed(run):
    async def body():
        async with running():
            shell = await FakeShell.connect()
            assert (await shell.ask(1, "settings.get", key="lang"))["result"] == "en"
            assert (await shell.ask(2, "settings.set", key="lang", value="uk"))["result"] == "uk"
            assert config.get_lang() == "uk"
            assert (await shell.ask(3, "settings.cycle", key="lang"))["result"] == "auto"
            assert (await shell.ask(4, "settings.set", key="output", value="copy"))["result"] == "copy"
            assert (await shell.ask(5, "settings.set", key="model", value="API"))["result"] == "API"
            assert (await shell.ask(6, "settings.get", key="model"))["result"] == "API"
            assert (await shell.ask(7, "settings.set", key="enter", value="on"))["result"] == "on"
            assert config.get_enter_mode() is True
            assert (await shell.ask(8, "settings.cycle", key="enter"))["result"] == "off"
            assert (await shell.ask(9, "settings.set", key="mic", value=""))["result"] == ""
            assert (await shell.ask(10, "settings.get", key="trigger"))["result"] == "rightctrl"
            assert len(shell.of("menu")) >= 1 + 7               # the snapshot, then one push per change
            for rid, params in ((11, {"key": "lang", "value": "de"}), (12, {"key": "trigger", "value": "f9"}),
                                (13, {"key": "enter", "value": "maybe"}), (14, {"key": "nope", "value": "x"})):
                reply = await shell.ask(rid, "settings.set", **params)
                assert reply["ok"] is False and reply["error"]
            assert (await shell.ask(15, "settings.get", key="nope"))["ok"] is False
            assert (await shell.ask(16, "settings.cycle", key="mic"))["ok"] is False
            assert config.get_lang() == "auto"                     # a refused value changed nothing
            await shell.close()
    run(body())


def test_menu_open_returns_a_fresh_model_and_the_clicks_that_exist_are_handled(run):
    async def body():
        (paths.lw_home() / "actions.py").write_text("actions = []\n")
        async with running() as d:
            shell = await FakeShell.connect()
            model = (await shell.ask(1, "menu.open"))["result"]
            assert model["icon"] == "idle"
            ids = [item["id"] for item in model["items"] if item["type"] != "separator"]
            assert ids[0] == "status" and ids[-2:] == ["actions:reload", "emergency"]
            assert model["items"][0]["title"] == "Idle" and model["items"][0]["disabled"] is True
            assert (await shell.ask(2, "menu.click", id="actions:reload"))["result"] is True
            assert d.notifications[-1]["text"] == "Action hooks reloaded"
            (paths.lw_home() / "actions.py").unlink()
            await shell.ask(3, "menu.click", id="actions:reload")
            assert d.notifications[-1]["text"] == "No action hook config found"
            assert (await shell.ask(4, "menu.click", id="emergency"))["result"] is True
            assert d.notifications[-1]["text"] == "Stopped"
            assert (await shell.ask(5, "menu.click", id="lang:xx"))["ok"] is False
            await shell.close()
    run(body())


def test_notifications_reach_a_client_with_the_notify_capability(run):
    async def body():
        async with running() as d:
            shell = await FakeShell.connect()
            d.notify("Copied", title="Pasted")
            await until(lambda: shell.of("notify"))
            assert shell.of("notify")[-1] == {"t": "notify", "title": "Pasted", "body": "Copied"}
            await shell.close()
    run(body())


def test_outside_test_hooks_notifications_and_sounds_use_the_players_and_a_client_with_the_capability_takes_over(run):
    async def body():
        spawned = Spawned()
        async with running(Options(test_hooks=False, hotkey=False), focus=NoFocus(), spawn=spawned) as d:
            assert [a[0] for a in spawned.argv] == ["notify-send"]               # the Loaded notification
            assert spawned.argv[0][-2:] == ["local-whisper", "Loaded (EN / PASTE / medium) - hold right Control"]
            d.play_sound("Glass")
            assert spawned.argv[-1][0] == "pw-play" and spawned.argv[-1][-1].endswith("complete.oga")
            shell = await FakeShell.connect(caps=("notify",))
            d.notify("Stopped")
            await until(lambda: shell.of("notify"))
            assert len(spawned.argv) == 2                                       # not sent twice
            await shell.close()
    run(body())


def test_under_test_hooks_sounds_and_notifications_are_only_recorded(run):
    async def body():
        spawned = Spawned()
        async with running(spawn=spawned) as d:
            d.play_sound("Pop")
            d.notify("x")
            assert spawned.argv == [] and list(d.sounds) == ["Pop"]
            assert [n["text"] for n in d.notifications][-1] == "x"
    run(body())


# ================================================================ a dictation through the hotkey

def hotkey_factory(bus):
    return lambda ctl, tracker: EvdevReader.for_controller(ctl, tracker, lister=bus.lister, opener=bus.opener,
                                                           rescan_secs=60.0, poll_secs=0.01)


def test_a_dictation_from_the_hotkey_inserts_the_text_and_streams_the_overlay_to_the_client(run):
    async def body():
        with MockServer(default=says(" Hello world, this is a test.")) as srv:
            point_at(srv)
            bus = Bus()
            kb = bus.add("AT keyboard")
            async with running(Options(test_hooks=True, hotkey=True), hotkey_factory=hotkey_factory(bus)) as d:
                shell = await FakeShell.connect(focus=WINDOW_A)
                ctl = d.controller
                assert d.status()["keyboards"] == 1
                await until(lambda: shell.calls("focus.get"))
                await until(lambda: ctl.focus_target() is not None)
                kb.press(RCTRL)
                await until(lambda: ctl.is_recording)
                await until(lambda: ctl.recorder is None)               # the file has been replayed
                kb.release(RCTRL)
                await until(lambda: d.memory.inserts and not ctl.inserting and ctl.phase == "idle")
                bus.close_all()
                text, mode, app = d.memory.inserts[0]
                assert (text, mode) == ("Hello world, this is a test.", "paste")
                assert app.app_id == "org.gnome.gedit"                  # the focus Signature went with it
                await until(lambda: shell.texts() and shell.texts()[-1].endswith("[EN]"))
                await until(lambda: shell.of("state")[-1]["phase"] == "idle")
                texts = shell.texts()
                assert texts[:3] == ["Listening...", "...", "... 1/10"] and "Transcribing..." in texts
                assert texts[-1] == "Hello world, this is a test. [EN]"
                phases = [(e["recording"], e["phase"]) for e in shell.of("state")]
                assert (True, "recording") in phases and phases[-1] == (False, "idle")
                assert [m["icon"] for m in shell.of("menu")][:3] == ["idle", "recording", "idle"]
                assert list(d.sounds)[:2] == ["Tink", "Pop"] and "Glass" in d.sounds
                assert recent.entries[0]["text"] == "Hello world, this is a test." and recent.entries[0]["app"] == "gedit"
                assert d.inserter.last["text"] == "Hello world, this is a test."
                log = log_text()
                assert "hotkey: trigger down" in log and "hotkey: trigger up" in log
                assert "recording: captured" in log and "pipeline: gen 1 finalized 1 seg(s)" in log
                await shell.close()
    run(body())


class SilentRecorder:
    """A recorder that never says READY (the warm-up of a dead microphone)."""

    def __init__(self, out_dir, *, device=None, on_ready=None, on_exit=None):
        self.running = False
        self.superseded = False
        self.terminations = 0

    async def start(self):
        self.running = True

    def interrupt(self):
        pass

    def terminate(self):
        self.terminations += 1
        self.running = False

    def supersede(self):
        self.superseded = True


def test_releasing_the_key_during_the_warm_up_cancels_it_and_the_clients_see_the_states(run):
    async def body():
        bus = Bus()
        kb = bus.add("AT keyboard")
        made = []

        def factory(out_dir, **kwargs):
            made.append(SilentRecorder(out_dir, **kwargs))
            return made[-1]

        async with running(Options(test_hooks=True, hotkey=True), hotkey_factory=hotkey_factory(bus),
                           recorder_factory=factory) as d:
            shell = await FakeShell.connect()
            kb.press(RCTRL)
            await until(lambda: d.controller.is_warming_up)
            await until(lambda: shell.of("state")[-1]["warming"] is True)
            assert shell.texts()[-2:] == ["...", "... 1/10"]
            kb.release(RCTRL)
            await until(lambda: not d.controller.is_warming_up)
            await until(lambda: shell.of("state")[-1]["phase"] == "idle")
            assert made[0].terminations == 1 and made[0].superseded
            assert "warmup: cancelled (key released before device ready)" in log_text()
            assert shell.of("overlay")[-1]["visible"] is False
            bus.close_all()
            await shell.close()
    run(body())


# ================================================================ the focus poll and the misdirected insertion

def test_the_focus_poll_gives_the_controller_the_window_and_none_without_a_client(run):
    async def body():
        async with running() as d:
            assert d.controller.focus_target() is None
            shell = await FakeShell.connect(focus=WINDOW_A)
            await until(lambda: d.controller.focus_target() is not None)
            assert d.controller.focus_target() == "org.gnome.gedit | 111 | w1 | notes"
            shell.focus = WINDOW_B
            await until(lambda: d.controller.focus_target() == "org.gnome.Nautilus | 222 | w2 | files")
            shell.focus = None                                           # no focused window: the check is skipped
            await until(lambda: d.controller.focus_target() is None)
            shell.focus = WINDOW_A
            await until(lambda: d.controller.focus_target() is not None)
            await shell.close()
            await until(lambda: d.controller.focus_target() is None)     # the client left: no stale answer
    run(body())


def test_a_stale_focus_answer_is_not_used_and_a_hung_client_does_not_stall_the_daemon(run):
    async def body():
        async with running() as d:
            shell = await FakeShell.connect(focus=WINDOW_A)
            await until(lambda: d.controller.focus_target() is not None)
            shell.hang.add("focus.get")
            d.focus_cache.max_age = 0.05
            await until(lambda: d.controller.focus_target() is None)
            assert (await shell.ask(1, "ping"))["result"] == "pong"
            await shell.close()
    run(body())


def test_a_window_change_between_release_and_insertion_forces_copy_mode(run):
    async def body():
        with MockServer(default=says(" Moved text.", stall=0.4)) as srv:
            point_at(srv)
            async with running() as d:
                shell = await FakeShell.connect(focus=WINDOW_A)
                await until(lambda: d.controller.focus_target() is not None)
                ctl = d.controller
                ctl.press()
                await until(lambda: ctl.is_recording)
                await until(lambda: ctl.recorder is None)
                ctl.release()
                assert ctl.pipeline.current.target == "org.gnome.gedit | 111 | w1 | notes"
                shell.focus = WINDOW_B                                   # the user moved on while it transcribes
                await until(lambda: d.memory.inserts and not ctl.inserting)
                assert d.memory.inserts[0][:2] == ("Moved text.", "copy")
                assert ctl.last_insertion["misdirected"] is True
                await until(lambda: shell.texts() and shell.texts()[-1].startswith("CLIPBOARD: "))
                assert shell.texts()[-1] == "CLIPBOARD: Moved text. [EN]"
                assert "insert: focus moved since the key was released -- clipboard only" in log_text()
                await until(lambda: list(d.sounds).count("Glass") == 2)         # the double chime
                await shell.close()
    run(body())


def test_overlay_click_hands_the_controller_the_signature_text_of_the_focus_the_client_saw(run):
    async def body():
        async with running() as d:
            calls = []
            d.controller.overlay_click = lambda target, phase, focus=None: calls.append((target, phase, focus))
            shell = await FakeShell.connect()
            await shell.ask(1, "overlay.click", target="close", phase="down", focus=WINDOW_B)
            await shell.ask(2, "overlay.click", target="lock", phase="up")
            await shell.ask(3, "overlay.click", target="bg", phase="up", focus=None)
            assert calls == [("close", "down", "org.gnome.Nautilus | 222 | w2 | files"), ("lock", "up", None),
                             ("bg", "up", None)]
            (paths.lw_home() / "focus_check").write_text("window")
            await shell.ask(4, "overlay.click", target="close", phase="down", focus=WINDOW_B)
            assert calls[-1][2] == "org.gnome.Nautilus | 222 | w2"
            for rid, params in ((5, {"target": "x", "phase": "down"}), (6, {"target": "lock", "phase": "sideways"}),
                                (7, {})):
                assert (await shell.ask(rid, "overlay.click", **params))["ok"] is False
            await shell.close()
    run(body())


def test_overlay_clicks_lock_the_recording_and_close_it(run):
    async def body():
        async with running(speed=1) as d:                                # a 3.5 s recording
            shell = await FakeShell.connect(focus=WINDOW_A)
            ctl = d.controller
            ctl.press()
            await until(lambda: ctl.is_recording)
            await shell.ask(1, "overlay.click", target="lock", phase="down", focus=WINDOW_A)
            await shell.ask(2, "overlay.click", target="lock", phase="up", focus=WINDOW_A)
            assert ctl.recording_locked is True
            await until(lambda: shell.of("state")[-1]["locked"] is True)
            assert shell.of("overlay")[-1]["locked"] is True
            ctl.release()                                                # the key goes up: ignored while locked
            assert ctl.is_recording
            await shell.ask(3, "overlay.click", target="close", phase="down", focus=WINDOW_A)
            await until(lambda: not ctl.is_recording and "Stopped" == d.notifications[-1]["text"])
            await until(lambda: shell.of("state")[-1]["phase"] == "idle")
            assert shell.of("overlay")[-1]["visible"] is False
            assert shell.of("state")[-1] == {"t": "state", "recording": False, "warming": False, "locked": False,
                                             "jobs": 0, "phase": "idle", "trigger_label": "right Control"}
            await shell.close()
    run(body())


def test_the_emergency_stop_request_stops_a_recording_and_reports_no_rescue(run):
    async def body():
        async with running(speed=1) as d:
            shell = await FakeShell.connect()
            d.controller.press()
            await until(lambda: d.controller.is_recording)
            reply = await shell.ask(1, "emergency_stop")
            assert reply["result"] == {"rescued": False}
            assert not d.controller.is_recording and d.notifications[-1]["text"] == "Stopped"
            await shell.close()
    run(body())


# ================================================================ insertion through the shell client

def test_the_real_inserter_sets_the_clipboard_then_sends_the_paste_keys_through_the_shell_client(run):
    async def body():
        with MockServer(default=says(" Pasted words.")) as srv:
            point_at(srv)
            async with running(Options(test_hooks=True, hotkey=False, inserter="real"), runner=_no_runner) as d:
                shell = await FakeShell.connect(focus=WINDOW_A)
                assert d.status()["inserter"] == "real"
                result = (await shell.ask(1, "feed", wav=str(HELLO_WAV), speed=SPEED))["result"]
                assert result["text"] == "Pasted words." and result["inserted"] is True and result["mode"] == "paste"
                assert shell.calls("clipboard.set") == [{"text": "Pasted words.", "primary": True}]
                assert shell.calls("keys.send") == [{"codes": [29, 47], "delay_ms": 10}]
                order = [m for m, _ in shell.requests if m in ("clipboard.set", "keys.send")]
                assert order == ["clipboard.set", "keys.send"]
                last = (await shell.ask(2, "last_insert"))["result"]
                assert last["text"] == "Pasted words." and last["mode"] == "paste"
                await shell.close()
    run(body())


async def _no_runner(argv, **kwargs):
    raise AssertionError(f"a process was started: {argv}")


def test_a_terminal_gets_the_ctrl_shift_v_chord_through_the_shell_client(run):
    async def body():
        with MockServer(default=says(" In a terminal.")) as srv:
            point_at(srv)
            async with running(Options(test_hooks=True, hotkey=False, inserter="real"), runner=_no_runner) as d:
                terminal = dict(WINDOW_A, app_id="org.gnome.Ptyxis", wm_class="org.gnome.Ptyxis", window_id="w9")
                shell = await FakeShell.connect(focus=terminal)
                await until(lambda: d.controller.focus_target() is not None)
                await shell.ask(1, "feed", wav=str(HELLO_WAV), speed=SPEED)
                assert shell.calls("keys.send") == [{"codes": [29, 42, 47], "delay_ms": 10}]
                await shell.close()
    run(body())


# ================================================================ test hooks

def test_feed_and_inject_need_test_hooks(run):
    async def body():
        async with running(Options(test_hooks=False, hotkey=False), focus=NoFocus(), spawn=Spawned()):
            shell = await FakeShell.connect()
            for rid, method in ((1, "feed"), (2, "inject")):
                reply = await shell.ask(rid, method, wav=str(HELLO_WAV))
                assert reply["ok"] is False and "--test-hooks" in reply["error"]
            await shell.close()
    run(body())


def test_inject_switches_the_insertion_backend(run):
    async def body():
        async with running() as d:
            shell = await FakeShell.connect()
            assert d.inserter.target is d.memory
            assert (await shell.ask(1, "inject", inserter="real"))["result"] == {"inserter": "real"}
            assert d.inserter.target is d.real_inserter and d.status()["inserter"] == "real"
            assert (await shell.ask(2, "inject"))["result"] == {"inserter": "memory"}
            assert d.inserter.target is d.memory and d.hooks.inserter is d.inserter
            assert (await shell.ask(3, "inject", inserter="cloud"))["ok"] is False
            await shell.close()
    run(body())


def test_feed_runs_a_whole_dictation_and_answers_with_the_json_of_lwctl_feed(run):
    async def body():
        with MockServer(default=says(" Hello world, this is a test.")) as srv:
            point_at(srv)
            async with running() as d:
                shell = await FakeShell.connect()
                reply = await shell.ask(1, "feed", wav=str(HELLO_WAV), speed=SPEED, lang="en")
                result = reply["result"]
                assert result["text"] == "Hello world, this is a test." and result["inserted"] is True
                assert result["segments"] == 1 and result["target_ok"] is True and result["lang"] == "en"
                assert result["overlay"][:3] == ["Listening...", "...", "... 1/10"]
                assert result["overlay"][-1] == "Hello world, this is a test. [EN]"
                assert result["sounds"] == ["Tink", "Pop", "Tink", "Glass"] and result["notifications"] == []
                assert d.memory.last_text == "Hello world, this is a test."
                assert (await shell.ask(2, "last_insert"))["result"]["text"] == "Hello world, this is a test."
                assert d.controller.timings == FAST                       # the feed's own timings are gone again
                await until(lambda: "Transcribing..." in shell.texts())
                await shell.close()
    run(body())


def test_feed_with_a_provider_override_and_a_refused_stage_falls_to_the_local_server(run):
    async def body():
        from tests.unit.mockhttp import closed_port
        with MockServer(default=says(" From local.")) as local:
            (paths.lw_home() / "api.json").write_text(json.dumps({"local": {"server_url": local.url()}}))
            async with running() as d:
                shell = await FakeShell.connect()
                dead = f"whispercpp:http://127.0.0.1:{closed_port()}/inference"
                result = (await shell.ask(1, "feed", wav=str(HELLO_WAV), speed=SPEED, provider=dead))["result"]
                assert result["text"] == "From local."
                assert "seg 1 lan failed: connection refused - using local" in log_text()
                assert d.controller.pipeline.backend_factory == d.controller.pipeline._default_backend
                await shell.close()
    run(body())


def test_feed_press_ms_releases_the_trigger_early(run):
    async def body():
        with MockServer(default=says(" Short.")) as srv:
            point_at(srv)
            async with running(speed=1) as d:                            # the file would take 3.5 s
                shell = await FakeShell.connect()
                reply = await shell.ask(1, "feed", wav=str(HELLO_WAV), speed=1, press_ms=1500)
                assert reply["result"]["text"] == "Short." and reply["result"]["inserted"] is True
                with wave.open(str(HELLO_WAV)) as src:
                    full = src.getnframes()
                posted = srv.requests[-1].file()[1]
                assert 44 + 2 * 12000 < len(posted) < 44 + 2 * full         # about 1.5 s of audio, not all of it
                await shell.close()
    run(body())


def test_feed_refuses_bad_parameters_and_a_second_dictation_while_one_runs(run):
    async def body():
        async with running(speed=1) as d:
            shell = await FakeShell.connect()
            assert "no such file" in (await shell.ask(1, "feed", wav="/nonexistent.wav"))["error"]
            assert "unsupported language" in (await shell.ask(2, "feed", wav=str(HELLO_WAV), lang="de"))["error"]
            assert "numbers" in (await shell.ask(3, "feed", wav=str(HELLO_WAV), speed="fast"))["error"]
            assert "unsupported provider spec" in (await shell.ask(4, "feed", wav=str(HELLO_WAV),
                                                                   provider="azure:x"))["error"]
            d.controller.press()
            await until(lambda: d.controller.is_recording)
            assert "busy" in (await shell.ask(5, "feed", wav=str(HELLO_WAV)))["error"]
            d.controller.emergency_stop()
            await shell.close()
    run(body())


def test_a_feed_that_cannot_finish_leaves_no_recording_behind(run):
    async def body():
        async with running(speed=1) as d:
            shell = await FakeShell.connect()
            reply = await shell.ask(1, "feed", wav=str(HELLO_WAV), speed=1, timeout=0.3)
            assert reply["ok"] is False and "did not finish in time" in reply["error"]
            assert d.controller.phase == "idle" and not d.controller.is_recording
            await shell.close()
    run(body())


# ================================================================ shutdown (SPEC 13.2)

def test_shutdown_terminates_the_recorder_closes_the_clients_and_removes_the_socket(run):
    async def body():
        d = Daemon(Options(test_hooks=True, hotkey=False), timings=FAST,
                   recorder_factory=default_recorder_factory(source=f"file:{HELLO_WAV}", speed=1))
        await d.start()
        shell = await FakeShell.connect()
        d.controller.press()
        await until(lambda: d.controller.is_recording)
        rec = d.controller.recorder
        pid = rec.pid
        assert rec.running
        await d.stop()
        assert not rec.running and rec.returncode is not None
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
        assert not os.path.exists(paths.socket_path())
        await until(lambda: shell._task.done())                          # the client saw the end of the stream
        assert d.controller._tick_handle is None and d.controller._warmup_timer is None
        assert "daemon: shutting down" in log_text() and "daemon: stopped" in log_text()
        await d.stop()                                                    # a second stop is harmless
        async with running():                                             # the lock is free again
            pass
        await shell.close()
    run(body())


def test_a_hotkey_reader_is_stopped_at_shutdown(run):
    async def body():
        bus = Bus()
        bus.add("AT keyboard")
        d = Daemon(Options(test_hooks=True, hotkey=True), timings=FAST, hotkey_factory=hotkey_factory(bus))
        await d.start()
        reader = d.reader
        assert reader.devices
        await d.stop()
        assert reader.devices == []
        bus.close_all()
    run(body())


def test_the_sleep_detector_is_armed_while_the_daemon_runs(run):
    async def body():
        async with running() as d:
            assert d.controller._tick_handle is not None
    run(body())


def test_a_signal_shuts_the_daemon_down_cleanly(run):
    async def body():
        d = Daemon(Options(test_hooks=True, hotkey=False), timings=FAST)
        served = asyncio.ensure_future(d.serve())
        await until(lambda: d.started)
        os.kill(os.getpid(), signal.SIGTERM)
        await asyncio.wait_for(served, 10)
        assert not os.path.exists(paths.socket_path())
        assert "daemon: received SIGTERM" in log_text() and "daemon: stopped" in log_text()
    run(body())


# ================================================================ lwctl against a running daemon

def test_lwctl_without_a_daemon_says_so_and_exits_2(capsys):
    for command in (["status"], ["ping"], ["get", "lang"], ["set", "lang", "ru"], ["cycle", "lang"], ["emergency-stop"]):
        assert cli.main(command) == 2, command
        captured = capsys.readouterr()
        assert captured.out == "" and "daemon not running" in captured.err
    assert cli.main(["feed", str(HELLO_WAV), "--daemon"]) == 2
    assert "daemon not running" in capsys.readouterr().err


def test_lwctl_status_prints_the_state_json(run):
    async def body():
        async with running():
            code, out, err = await lwctl("status")
            assert code == 0 and err == ""
            status = json.loads(out)
            assert status["phase"] == "idle" and status["recording"] is False and status["trigger_label"] == "right Control"
            assert len(out.strip().splitlines()) == 1
    run(body())


def test_lwctl_get_set_cycle_ping_and_emergency_stop(run):
    async def body():
        async with running() as d:
            assert await lwctl("ping") == (0, "pong\n", "")
            assert await lwctl("get", "lang") == (0, "en\n", "")
            assert await lwctl("set", "lang", "uk") == (0, "uk\n", "")
            assert await lwctl("cycle", "lang") == (0, "auto\n", "")
            assert config.get_lang() == "auto"
            assert await lwctl("set", "enter", "on") == (0, "on\n", "")
            assert await lwctl("get", "enter") == (0, "on\n", "")
            assert await lwctl("get", "trigger") == (0, "rightctrl\n", "")
            code, out, err = await lwctl("set", "lang", "de")
            assert code == 1 and out == "" and "unsupported language" in err
            assert await lwctl("emergency-stop") == (0, "stopped\n", "")
            assert d.notifications[-1]["text"] == "Stopped"
    run(body())


def test_lwctl_feed_and_last_insert_go_through_the_daemon(run):
    async def body():
        with MockServer(default=says(" Hello world, this is a test.")) as srv:
            point_at(srv)
            async with running():
                code, out, err = await lwctl("last-insert")
                assert code == 1 and "nothing was inserted" in err
                code, out, err = await lwctl("feed", str(HELLO_WAV), "--speed", "100")
                assert code == 0, err
                result = json.loads(out)
                assert result["text"] == "Hello world, this is a test." and result["inserted"] is True
                assert list(result)[:4] == ["text", "inserted", "segments", "target_ok"]
                assert await lwctl("last-insert") == (0, "Hello world, this is a test.\n", "")
                assert not (paths.scratch_dir() / "last-insert.json").exists()      # the daemon's sink, not the offline file
    run(body())


def test_lwctl_feed_against_a_daemon_without_test_hooks_is_refused(run):
    async def body():
        async with running(Options(test_hooks=False, hotkey=False), focus=NoFocus(), spawn=Spawned()):
            code, out, err = await lwctl("feed", str(HELLO_WAV))
            assert code == 1 and "--test-hooks" in json.loads(out)["error"]
    run(body())


def test_last_insert_without_a_daemon_reads_the_file_of_the_last_offline_feed(capsys):
    assert cli.main(["last-insert"]) == 1
    capsys.readouterr()
    paths.ensure_dir(paths.scratch_dir())
    cli.last_insert_path().write_text(json.dumps({"text": "offline words", "mode": "paste"}))
    assert cli.main(["last-insert"]) == 0 and capsys.readouterr().out == "offline words\n"


# ================================================================ the unit file and the wrapper

def unit_lines():
    return [line.strip() for line in UNIT_FILE.read_text().splitlines() if line.strip() and not line.startswith("#")]


def test_the_systemd_unit_has_the_settings_of_the_architecture():
    lines = unit_lines()
    for wanted in ("ExecStart=/usr/bin/python3 -m localwhisper", "Restart=on-failure", "RestartSec=2",
                   "After=graphical-session.target", "PartOf=graphical-session.target",
                   "WantedBy=graphical-session.target", "Environment=PYTHONPATH=@LINUX_DIR@",
                   "RestartPreventExitStatus=75", "SuccessExitStatus=75"):
        assert wanted in lines, wanted
    assert "[Unit]" in lines and "[Service]" in lines and "[Install]" in lines


@pytest.mark.skipif(SYSTEMD_ANALYZE is None, reason="systemd-analyze is not installed")
def test_the_systemd_unit_passes_systemd_analyze_verify(tmp_path):
    copy = tmp_path / "local-whisper.service"
    copy.write_text(UNIT_FILE.read_text().replace("@LINUX_DIR@", str(LINUX)))
    done = subprocess.run([SYSTEMD_ANALYZE, "--user", "verify", str(copy)], capture_output=True, text=True,
                          timeout=60, env=dict(os.environ, PATH=ORIGINAL_PATH, SYSTEMD_LOG_LEVEL="warning"))
    mine = [line for line in (done.stdout + done.stderr).splitlines() if "local-whisper" in line]
    assert done.returncode == 0 and mine == [], done.stdout + done.stderr


def test_the_lwctl_wrapper_runs_the_cli(tmp_path):
    wrapper = LINUX / "bin" / "lwctl"
    assert os.access(wrapper, os.X_OK)
    done = subprocess.run([str(wrapper), "status"], capture_output=True, text=True, timeout=30,
                          env={**{k: v for k, v in os.environ.items() if k != "PYTHONPATH"}, "PATH": ORIGINAL_PATH})
    assert done.returncode == 2 and "daemon not running" in done.stderr


# ================================================================ the focus cache by itself

def test_focus_cache_fetch_needs_a_client_a_first_answer_and_a_fresh_one(run):
    async def body():
        from localwhisper.uiserver import UiServer
        paths.ensure_dirs()
        server = UiServer()
        await server.start()
        clock = [100.0]
        cache = FocusCache(server, clock=lambda: clock[0], max_age=2.0)
        assert cache.fetch() is None
        shell = await FakeShell.connect(focus=WINDOW_A)
        assert cache.fetch() is None                                     # connected but never asked
        await cache.refresh()
        assert cache.fetch() == WINDOW_A
        clock[0] += 2.5
        assert cache.fetch() is None                                     # too old
        await cache.refresh()
        assert cache.fetch() == WINDOW_A
        await shell.close()
        await until(lambda: server.client_with("focus") is None)
        assert cache.fetch() is None
        await server.stop()
    run(body())
