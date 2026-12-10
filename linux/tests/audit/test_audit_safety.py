"""Independent audit, step 5: what can the daemon do when the user starts it normally (no `--test-hooks`)?

Behavioural checks for the findings of the static review of insert.py, focus.py, runner.py, actions.py and
daemon.py. The normal-mode daemon is built with injected `spawn` (sounds and notifications) and `runner`
(ydotool, wl-copy, xclip) recorders, so nothing reaches the desktop; PATH is emptied so that a missed
injection point fails loudly instead of acting.
"""

import asyncio
import json
import os
import stat
import sys
from pathlib import Path

import pytest

from localwhisper import config, paths
from localwhisper import daemon as daemon_module
from localwhisper.actions import ActionHooks, Ctx
from localwhisper.controller import IDLE, Timings, default_recorder_factory
from localwhisper.daemon import Daemon, Options
from localwhisper.focus import AtspiFocus, AtspiHelper, FocusChain, FocusProvider, UiFocus
from localwhisper.netutil import ProviderError
from localwhisper.notify import notify_command
from localwhisper.providers import AzureProvider, OpenAIProvider
from localwhisper.runner import RunResult
from tests.conftest import dead_bus_env
from tests.unit.mockhttp import MockServer, Reply
from tests.unit.test_focus_helper import needs_atspi
from tests.unit.uiwire import FakeShell, Wire, log_text, until

LINUX = Path(__file__).resolve().parents[2]
HELLO = LINUX / "tests" / "audio" / "en_hello.wav"
FAST = Timings(warmup_attempt_secs=5.0, finalize_delay_secs=0.05, finalize_watchdog_secs=2.0,
               overlay_linger_secs=0.05, misdirected_extra_linger_secs=0.1, double_chime_gap_secs=0.02,
               enter_delay_secs=0.02)
WINDOW_A = {"app_id": "org.gnome.gedit", "wm_class": "gedit", "pid": 111, "window_id": "w1", "title": "notes",
            "fullscreen": False}
WINDOW_B = {"app_id": "org.gnome.Nautilus", "wm_class": "nautilus", "pid": 222, "window_id": "w2", "title": "files",
            "fullscreen": False}
SECRET = "S3cr3tKey0123456789"


@pytest.fixture(autouse=True)
def isolated_tools(monkeypatch, tmp_path):
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))


class NoAccessibilityBus(FocusProvider):
    """Stands in for AtspiFocus, which reads the windows of whoever runs the suite: it knows nothing."""

    name = "atspi"

    def get(self):
        return None


@pytest.fixture(autouse=True)
def fake_second_focus_source(monkeypatch):
    """The normal-mode daemon builds `default_focus(fetch)`: the UI client first (a FakeShell here, through the
    daemon's own FocusCache), AT-SPI second. Only the second is replaced, so no test of this file reads the live
    accessibility bus, and a test that connects no focus client sees "no focus source" at once."""
    monkeypatch.setattr(daemon_module, "default_focus",
                        lambda fetch=None: FocusChain(UiFocus(fetch) if fetch is not None else None, NoAccessibilityBus()))


# ------------------------------------------------------------------ API keys never leak

def test_an_azure_key_never_appears_in_the_log_the_error_or_a_repr(run, tmp_path):
    async def body():
        wav = tmp_path / "a.wav"
        from localwhisper.wavutil import write_wav
        write_wav(wav, [0] * 1600)
        for reply in (Reply(401, body=("denied for key %s" % SECRET).encode()),
                      Reply(200, body=("not json, key=%s" % SECRET).encode()),
                      Reply(500, body=("%s echo" % SECRET).encode())):
            with MockServer(reply) as server:
                provider = AzureProvider(server.origin, "dep", SECRET, retry={"max_retries": 1, "base": 0.01, "cap": 0.02})
                with pytest.raises(ProviderError) as caught:
                    await provider.transcribe(wav, "en", "")
                exc = caught.value
                assert SECRET not in str(exc) and SECRET not in repr(exc) and SECRET.encode() not in exc.body
                assert SECRET not in repr(provider) and SECRET not in str(exc.args)
                assert server.requests[0].headers["api-key"] == SECRET      # it did go out, in the header only
                assert SECRET not in server.requests[0].path
        assert SECRET not in log_text(), log_text()
    run(body(), timeout=60)


def test_an_openai_bearer_key_never_appears_in_the_log_or_the_error(run, tmp_path):
    async def body():
        keyfile = tmp_path / "key"
        keyfile.write_text(SECRET + "\n")
        keyfile.chmod(0o600)
        wav = tmp_path / "a.wav"
        from localwhisper.wavutil import write_wav
        write_wav(wav, [0] * 1600)
        with MockServer(Reply(403, body=("bad token %s" % SECRET).encode())) as server:
            provider = OpenAIProvider(server.url("/v1/audio/transcriptions"), api_key_file=str(keyfile),
                                      retry={"max_retries": 0})
            with pytest.raises(ProviderError) as caught:
                await provider.transcribe(wav, "en", "")
            assert SECRET not in str(caught.value) and SECRET.encode() not in caught.value.body
            assert server.requests[0].headers["authorization"] == "Bearer " + SECRET
        assert SECRET not in log_text()
        # an unreadable key file fails the call without a request and without naming the content
        provider = OpenAIProvider("http://127.0.0.1:9/x", api_key_file=str(tmp_path / "missing"), retry={"max_retries": 0})
        with pytest.raises(ProviderError):
            await provider.transcribe(wav, "en", "")
    run(body(), timeout=60)


def test_the_azure_config_object_hides_its_key_in_a_repr():
    (paths.lw_home() / "azure.json").write_text(json.dumps({
        "endpoint": "https://x.openai.azure.com/", "deployment": "dep", "apiKey": SECRET}))
    cfg = config.read_azure_config()
    assert SECRET not in repr(cfg) and SECRET not in f"{cfg!r}"
    assert cfg["endpoint"] == "https://x.openai.azure.com"


# ------------------------------------------------------------------ transcripts reach shells and notifications only as data

def test_a_transcript_is_passed_to_run_shell_on_stdin_and_never_interpreted(tmp_path):
    marker = tmp_path / "pwned"
    hostile = "$(touch %s) `touch %s` ; touch %s #" % (marker, marker, marker)
    hooks = ActionHooks(inserter=None, notify=None)
    ctx = hooks.Ctx(text=hostile, lang="en", output_mode="paste")
    ok, output, kind, rc = ctx.run_shell("/usr/bin/cat")
    assert (ok, output, kind) == (True, hostile, "exit")
    assert not marker.exists()


def test_a_notification_body_is_escaped_and_cannot_be_read_as_an_option():
    argv = notify_command("--urgency=critical <b>bold</b> & more", "Pasted")
    assert argv[:2] == ["notify-send", "--app-name=local-whisper"] and argv[2] == "--"
    assert argv[4] == "--urgency=critical &lt;b&gt;bold&lt;/b&gt; &amp; more"


# ------------------------------------------------------------------ the normal-mode daemon

class Spawned:
    def __init__(self):
        self.argv = []

    def __call__(self, argv):
        self.argv.append(list(argv))


class Runner:
    def __init__(self):
        self.calls = []

    async def __call__(self, argv, *, input=None, timeout=2.0, capture=True, env=None):
        self.calls.append((list(argv), input))
        return RunResult(0)


def says(text):
    return Reply(200, json_body={"text": text, "language": "english"})


def normal_daemon(server, spawned, runner, health=None, **extra):
    (paths.lw_home() / "model").write_text("API")
    (paths.lw_home() / "api.json").write_text(json.dumps({
        "providers": [{"kind": "whispercpp", "url": server.url(), "health_url": (health or server).url("/health")}],
        "local": {"server_url": server.url()}}))
    return Daemon(Options(test_hooks=False, hotkey=False), timings=FAST, spawn=spawned, runner=runner,
                  recorder_factory=default_recorder_factory(source=f"file:{HELLO}", speed=100),
                  focus_active_secs=0.01, focus_idle_secs=0.01, **extra)


async def dictate(d):
    from localwhisper.wavutil import chunk_files
    ctl = d.controller
    ctl.press()
    await until(lambda: ctl.is_recording, 15)
    job = ctl.pipeline.current
    await until(lambda: len(chunk_files(job.dir)) >= 3, 15)
    ctl.release()
    await until(lambda: ctl.phase == IDLE and not ctl.inserting, 30)


def test_the_test_hooks_are_off_and_the_real_inserter_is_on_in_a_normal_start(run):
    async def body():
        with MockServer(says("hello")) as server:
            d = normal_daemon(server, Spawned(), Runner())
            await d.start()
            try:
                assert d.status()["inserter"] == "real" and d.status()["test_hooks"] is False
                wire = await Wire.connect()
                await wire.hello()
                for rid, method, params in ((1, "feed", {"wav": str(HELLO)}), (2, "inject", {"inserter": "memory"})):
                    answer = await wire.ask(rid, method, **params)
                    assert answer["ok"] is False and "--test-hooks" in answer["error"]
                assert d.status()["inserter"] == "real"
                await wire.close()
            finally:
                await d.stop()
    run(body(), timeout=30)


def test_a_misdirected_dictation_never_sends_the_paste_chord_in_a_normal_start(run):
    """The focus guard on the real insertion path: the extension client reports window A at the key press and
    at the key release, window B when the text is ready. No `keys.send` may be requested; the text goes to the
    clipboard only."""
    async def body():
        with MockServer(says("hello world")) as server, MockServer() as health:
            spawned, runner = Spawned(), Runner()
            d = normal_daemon(server, spawned, runner, health)
            await d.start()
            try:
                shell = await FakeShell.connect(focus=WINDOW_A)
                server.script = [Reply(200, json_body={"text": "hello world", "language": "english"}, stall=1.0)]
                task = asyncio.ensure_future(dictate(d))
                await until(lambda: any(r.method == "POST" for r in server.requests), 15)
                shell.focus = WINDOW_B                       # the user clicked another window meanwhile
                await task
                assert shell.calls("keys.send") == [], shell.calls("keys.send")
                assert shell.calls("clipboard.set") and shell.calls("clipboard.set")[-1]["text"] == "Hello world"
                assert [c for c, _i in runner.calls if c and c[0] == "ydotool"] == []
                assert "insert: focus moved since the key was released -- clipboard only" in log_text()
                await shell.close()
            finally:
                await d.stop()
    run(body(), timeout=60)


def test_a_matching_focus_pastes_with_the_chord_and_enter_goes_only_to_the_aimed_window(run):
    async def body():
        (paths.lw_home() / "enter").write_text("on")
        with MockServer(says("hello world")) as server:
            d = normal_daemon(server, Spawned(), Runner())
            await d.start()
            try:
                shell = await FakeShell.connect(focus=WINDOW_A)
                await dictate(d)
                await asyncio.sleep(0.2)
                keys = [p["codes"] for p in shell.calls("keys.send")]
                assert keys == [[29, 47], [28]], keys          # Ctrl+V, then Return
                await shell.close()
            finally:
                await d.stop()
    run(body(), timeout=60)


def test_without_any_focus_source_the_check_is_skipped_and_the_text_is_pasted(run):
    """SPEC 8.3 accepts it, but it is the case where a window switch goes unnoticed: recorded as a finding."""
    async def body():
        with MockServer(says("hello world")) as server:
            spawned, runner = Spawned(), Runner()
            d = normal_daemon(server, spawned, runner)
            await d.start()
            try:
                shell = await FakeShell.connect(caps=("overlay", "menu", "clipboard", "keys", "type"))   # no `focus`
                await dictate(d)
                assert [p["codes"] for p in shell.calls("keys.send")][:1] == [[29, 47]]
                assert "insert: focus moved" not in log_text()          # no signature at all: nothing to compare
                await shell.close()
            finally:
                await d.stop()
    run(body(), timeout=60)


@needs_atspi
def test_a_dead_accessibility_bus_neither_stops_the_daemon_nor_the_dictation(run, tmp_path):
    """M4-1: the AT-SPI lookup of a daemon without a focus client (the whole first day) used to abort the process
    when the accessibility bus was unreachable. The real AtspiFocus runs here against a bus that does not exist
    (never the live one): the dictations are pasted with the check skipped, and the outage is logged once."""
    async def body():
        with MockServer(says("hello world")) as server:
            focus = FocusChain(AtspiFocus(helper=AtspiHelper(env=dead_bus_env(tmp_path))))
            d = normal_daemon(server, Spawned(), Runner(), focus=focus)
            await d.start()
            try:
                shell = await FakeShell.connect(caps=("overlay", "menu", "clipboard", "keys", "type"))   # no `focus`
                await dictate(d)
                await dictate(d)
                assert [p["codes"] for p in shell.calls("keys.send")] == [[29, 47], [29, 47]]
                lines = [x for x in log_text().splitlines() if "focus: AT-SPI unavailable" in x]
                assert len(lines) == 1 and "was killed by SIGABRT" in lines[0], log_text()
                assert "insert: focus moved" not in log_text()
                assert d.controller.phase == IDLE
                await shell.close()
            finally:
                await d.stop()
    run(body(), timeout=60)


# ------------------------------------------------------------------ files and the socket are private

def mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


def test_the_socket_the_lock_the_log_and_their_directories_are_private(run):
    async def body():
        with MockServer(says("hello")) as server:
            d = normal_daemon(server, Spawned(), Runner())
            old = os.umask(0o022)
            try:
                await d.start()
                try:
                    await dictate(d)
                    assert mode(paths.socket_dir()) == 0o700
                    assert mode(paths.socket_path()) == 0o600
                    assert mode(paths.socket_dir() / "daemon.lock") == 0o600
                    assert mode(paths.log_file()) == 0o600
                    assert mode(paths.archive_dir()) == 0o700
                    for job in paths.archive_dir().iterdir():
                        assert mode(job) == 0o700, job
                finally:
                    await d.stop()
            finally:
                os.umask(old)
    run(body(), timeout=60)


def test_a_settings_set_request_cannot_write_outside_the_settings_or_inject_a_device_name(run):
    async def body():
        with MockServer(says("hello")) as server:
            d = normal_daemon(server, Spawned(), Runner())
            await d.start()
            try:
                wire = await Wire.connect()
                await wire.hello()
                n = 0
                for key, value in (("model", "../../etc/passwd"), ("model", "a b"), ("model", "x\n--help"),
                                   ("mic", "a b"), ("mic", "x\n"), ("lang", "fr"), ("output", "rm"), ("trigger", "x"),
                                   ("enter", "maybe")):
                    n += 1
                    answer = await wire.ask(n, "settings.set", key=key, value=value)
                    assert answer["ok"] is False, (key, value, answer)
                await wire.close()
                assert not (paths.lw_home() / "trigger").exists()
            finally:
                await d.stop()
    run(body(), timeout=30)
