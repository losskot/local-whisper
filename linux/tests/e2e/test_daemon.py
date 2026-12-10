"""L2 daemon end to end (marker `server`): `python -m localwhisper --test-hooks --no-hotkey` as a real
process against the bare whisper server on 127.0.0.1:8003, a socket client, and `lwctl`.

Everything is isolated: LW_HOME, LW_STATE_DIR and LW_RUNTIME_DIR are temporary directories (conftest),
`--test-hooks` keeps insertion in memory and silences sounds and desktop notifications, `--no-hotkey`
never opens /dev/input, focus comes from no client at all. Port 8002 is never configured: the
provider list of api.json and the local fallback both name 8003.
"""

import asyncio
import json
import os
import signal
import sys
from pathlib import Path

import pytest

from localwhisper import paths
from tests.unit.uiwire import FakeShell, until

pytestmark = pytest.mark.server

LINUX = Path(__file__).resolve().parents[2]
AUDIO = LINUX / "tests" / "audio"
URL = "http://127.0.0.1:8003/inference"
HELLO = "Hello world, this is a test of the local dictation system."


@pytest.fixture(autouse=True)
def settings_for_the_bare_server():
    (paths.lw_home() / "model").write_text("API")
    (paths.lw_home() / "api.json").write_text(json.dumps({
        "providers": [{"kind": "whispercpp", "url": URL, "health_url": "http://127.0.0.1:8003/health"}],
        "local": {"server_url": URL}}))


def child_env():
    return dict(os.environ, PYTHONPATH=str(LINUX))


async def start_daemon(*extra):
    proc = await asyncio.create_subprocess_exec(sys.executable, "-m", "localwhisper", "--test-hooks", "--no-hotkey",
                                                *extra, cwd=LINUX, env=child_env(),
                                                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    for _ in range(300):
        if os.path.exists(paths.socket_path()):
            code, _out, _err = await lwctl("ping")
            if code == 0:
                return proc
        if proc.returncode is not None:
            break
        await asyncio.sleep(0.05)
    _out, err = await proc.communicate() if proc.returncode is not None else (b"", b"still running")
    raise AssertionError(f"the daemon did not come up: {err.decode()}\n" + log_text())


async def lwctl(*args, timeout=120):
    proc = await asyncio.create_subprocess_exec(sys.executable, "-m", "localwhisper.cli", *args, cwd=LINUX,
                                                env=child_env(), stdout=asyncio.subprocess.PIPE,
                                                stderr=asyncio.subprocess.PIPE)
    out, err = await asyncio.wait_for(proc.communicate(), timeout)
    return proc.returncode, out.decode(), err.decode()


def log_text():
    try:
        return paths.log_file().read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""


def recorder_processes():
    """Pids of recorder processes working in this test's archive (their command line names the directory)."""
    mine = str(paths.lw_home())
    found = []
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            cmdline = Path(f"/proc/{entry}/cmdline").read_bytes().decode("utf-8", "replace")
        except OSError:
            continue
        if "localwhisper.recorder" in cmdline and mine in cmdline:
            found.append(int(entry))
    return found


async def stop_daemon(proc):
    if proc.returncode is None:
        proc.send_signal(signal.SIGTERM)
    return await asyncio.wait_for(proc.wait(), 20)


def test_a_dictation_through_the_daemon_from_a_wav_then_a_clean_shutdown(run):
    async def body():
        proc = await start_daemon()
        try:
            shell = await FakeShell.connect(caps=("overlay", "menu", "notify"))
            await until(lambda: shell.of("state") and shell.of("menu") and shell.of("overlay"))
            assert shell.events[0]["t"] == "hello" and shell.events[0]["proto"] == 1

            reply = await shell.ask(1, "feed", 90, wav=str(AUDIO / "en_hello.wav"), speed=50, lang="en")
            assert reply["ok"] is True, reply
            result = reply["result"]
            assert result["text"] == HELLO and result["inserted"] is True and result["segments"] == 1
            assert result["target_ok"] is True and result["mode"] == "paste"

            await until(lambda: shell.texts() and shell.texts()[-1] == HELLO + " [EN]")
            texts = shell.texts()
            assert "Transcribing..." in texts and texts.index("Transcribing...") < len(texts) - 1
            assert any(e["recording"] for e in shell.of("state"))
            assert {m["icon"] for m in shell.of("menu")} == {"idle", "recording"}

            code, out, err = await lwctl("last-insert")
            assert (code, out, err) == (0, HELLO + "\n", "")
            code, out, err = await lwctl("status")
            status = json.loads(out)
            assert code == 0 and status["phase"] == "idle" and status["test_hooks"] is True
            assert any(c["client"] == "shell" for c in status["clients"])

            assert "recording: captured" in log_text() and "ui: listening on" in log_text()
            assert os.path.exists(paths.socket_path())
            await shell.close()
        finally:
            code = await stop_daemon(proc)
        assert code == 0
        assert not os.path.exists(paths.socket_path())
        assert recorder_processes() == []
        text = log_text()
        assert "daemon: received SIGTERM" in text and "daemon: stopped" in text
        assert ":8002" not in text
    run(body(), timeout=180)


def test_lwctl_feed_in_two_languages_and_on_silence_through_the_daemon(run):
    async def body():
        proc = await start_daemon()
        try:
            code, out, err = await lwctl("feed", str(AUDIO / "ru_hello.wav"), "--lang", "ru", "--daemon", "--speed", "50")
            assert code == 0, err
            result = json.loads(out)
            assert "проверка системы локальной диктовки" in result["text"] and result["lang"] == "ru"
            code, out, err = await lwctl("last-insert")
            assert code == 0 and "проверка системы локальной диктовки" in out

            code, out, err = await lwctl("feed", str(AUDIO / "silence_5s.wav"), "--lang", "en", "--daemon", "--speed", "50")
            assert code == 0, err
            result = json.loads(out)
            assert result["text"] == "" and result["inserted"] is False       # `Thank you.` is a hallucination
            code, out, _err = await lwctl("last-insert")
            assert code == 0 and "проверка системы" in out                    # the sink keeps the last insertion
        finally:
            assert await stop_daemon(proc) == 0
    run(body(), timeout=240)


def test_sigterm_during_a_recording_leaves_no_recorder_and_no_socket(run):
    async def body():
        proc = await start_daemon()
        feeding = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "localwhisper.cli", "feed", str(AUDIO / "en_long_70s.wav"), "--daemon", "--speed", "1",
            "--timeout", "100", cwd=LINUX, env=child_env(), stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE)
        try:
            async def recording():
                code, out, _err = await lwctl("status")
                return code == 0 and json.loads(out)["recording"]
            for _ in range(200):
                if await recording():
                    break
                await asyncio.sleep(0.1)
            else:
                raise AssertionError("the daemon never started recording\n" + log_text())
            assert len(recorder_processes()) == 1
            code = await stop_daemon(proc)
            assert code == 0
            assert recorder_processes() == []
            assert not os.path.exists(paths.socket_path())
            out, err = await asyncio.wait_for(feeding.communicate(), 30)
            assert feeding.returncode == 1 and "error" in json.loads(out)         # the daemon went away under it
        finally:
            for child in (feeding, proc):
                if child.returncode is None:
                    child.kill()
            await asyncio.gather(feeding.wait(), proc.wait())
    run(body(), timeout=240)


def test_without_a_daemon_lwctl_status_says_so_and_exits_2(run):
    async def body():
        code, out, err = await lwctl("status")
        assert code == 2 and out == "" and "daemon not running" in err
    run(body())
