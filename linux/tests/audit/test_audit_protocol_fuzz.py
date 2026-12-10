"""Independent audit: hostile or malformed lines on the UI socket (ARCHITECTURE 5). The socket is private to the
user, but a broken extension or a script must not be able to disturb the daemon: every line is answered or
ignored, and nothing may reach the event loop's exception handler (`daemon: unhandled error in the event loop`).
"""

import asyncio
import json
import random

import pytest

from localwhisper import paths
from localwhisper.controller import Timings
from localwhisper.daemon import Daemon, Options
from tests.unit.uiwire import Wire, log_text


@pytest.fixture(autouse=True)
def isolated_tools(monkeypatch, tmp_path):
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))


METHODS = ["ping", "state.get", "settings.get", "settings.set", "settings.cycle", "menu.open", "menu.click",
           "overlay.click", "emergency_stop", "last_insert", "feed", "inject", "no.such.method", "", None, 5]
VALUES = [None, True, 0, -1, 1.5, "", "x", "ru", "../../x", "a\nb", ["a"], {"a": 1}, [], {}, "\u0000", "é" * 300,
          10 ** 30, float("1e308")]


def hostile_messages(rng):
    for _ in range(400):
        method = rng.choice(METHODS)
        params = {k: rng.choice(VALUES) for k in rng.sample(
            ["key", "value", "id", "target", "phase", "focus", "wav", "inserter", "speed", "text"], rng.randint(0, 4))}
        message = {"t": "req", "id": rng.choice([1, 2, 3, "x", None, 1.5, True, [1]]), "method": method,
                   "params": rng.choice([params, params, params, [], "p", None, 3])}
        yield json.dumps(message)


def test_malformed_and_hostile_requests_never_reach_the_loop_exception_handler(run):
    async def body():
        errors = []
        asyncio.get_running_loop().set_exception_handler(lambda _loop, context: errors.append(context))
        d = Daemon(Options(test_hooks=True, hotkey=False), timings=Timings(), focus_active_secs=0.05,
                   focus_idle_secs=0.5)
        await d.start()
        try:
            wire = await Wire.connect()
            await wire.hello(caps=("overlay", "menu", "notify"))
            rng = random.Random(7)
            for line in hostile_messages(rng):
                wire.send_raw(line.encode() + b"\n")
            wire.send_raw(b'{"t":"hello"}\n{"t":"res"}\n{"t":"res","id":"zz","ok":true}\n{"t":null}\n[]\n"str"\n12\nnull\n')
            await wire.writer.drain()
            await asyncio.sleep(0.5)
            answer = await wire.ask(99, "ping")
            assert answer["ok"] is True and answer["result"] == "pong"
            await wire.close()
            await asyncio.sleep(0.1)
            assert errors == [], errors
            assert "unhandled error in the event loop" not in log_text(), log_text()[-2000:]
        finally:
            await d.stop()
    run(body(), timeout=60)


@pytest.mark.xfail(strict=True, raises=AssertionError,
                   reason="AUDIT BUG-4 (uiserver.py:331): json.loads raises RecursionError, which `except ValueError` does not catch")
def test_a_deeply_nested_json_line_is_survivable(run):
    """json.loads raises RecursionError (not ValueError) on this: it must not escape the reader loop."""
    async def body():
        errors = []
        asyncio.get_running_loop().set_exception_handler(lambda _loop, context: errors.append(context))
        d = Daemon(Options(test_hooks=True, hotkey=False), timings=Timings(), focus_active_secs=0.05,
                   focus_idle_secs=0.5)
        await d.start()
        try:
            bad = await Wire.connect()
            await bad.hello()
            bad.send_raw(b"[" * 300000 + b"]" * 300000 + b"\n")
            await bad.writer.drain()
            await asyncio.sleep(0.5)
            good = await Wire.connect()
            await good.hello()
            assert (await good.ask(1, "ping"))["result"] == "pong"
            await good.close()
            await bad.close()
            await asyncio.sleep(0.1)
            assert errors == [], errors
            assert "unhandled error in the event loop" not in log_text(), log_text()[-2000:]
        finally:
            await d.stop()
    run(body(), timeout=60)
