"""The UI socket server (ARCHITECTURE 5, PLAN T11): handshake, snapshots, requests in both
directions with response matching and the 2 s limit, several clients, capability gating.

Every test talks to a real `UiServer` over a real Unix socket in the temporary runtime directory
(`LW_RUNTIME_DIR`, set by conftest); the clients are the `Wire` helper below.
"""

import asyncio
import contextlib
import json
import os
import stat

import pytest

from localwhisper import __version__, paths
from localwhisper.uiserver import (CAPS, MAX_LINE, PROTO, UiDisconnected, UiRequestFailed, UiServer, UiTimeout,
                                   encode)
from tests.unit.uiwire import Wire, answer, log_text, until


SNAPSHOTS = [{"t": "overlay", "visible": False, "text": "x"}, {"t": "menu", "icon": "idle", "items": []},
             {"t": "state", "recording": False}]


@contextlib.asynccontextmanager
async def serving(**kwargs):
    paths.ensure_dirs()
    server = UiServer(**kwargs)
    await server.start()
    wires = []

    class Ctx:
        pass

    ctx = Ctx()
    ctx.server = server

    async def connect():
        wire = await Wire.connect()
        wires.append(wire)
        return wire
    ctx.connect = connect
    try:
        yield ctx
    finally:
        for wire in wires:
            await wire.close()
        await server.stop()


# ================================================================ handshake and snapshots

def test_hello_is_answered_with_the_protocol_and_the_daemon_version_then_the_snapshots_follow(run):
    async def body():
        async with serving(snapshot=lambda: list(SNAPSHOTS)) as s:
            wire = await s.connect()
            wire.send(t="hello", client="shell", proto=1, caps=["overlay", "menu", "notify"])
            first = await wire.recv()
            assert first == {"t": "hello", "proto": PROTO, "daemon": __version__}
            assert [(await wire.recv())["t"] for _ in range(3)] == ["overlay", "menu", "state"]
            assert [c.kind for c in s.server.clients] == ["shell"]
            assert s.server.clients[0].caps == {"overlay", "menu", "notify"}
    run(body())


def test_snapshots_go_only_to_clients_that_announced_the_matching_capability(run):
    async def body():
        async with serving(snapshot=lambda: list(SNAPSHOTS)) as s:
            plain, overlay_only = await s.connect(), await s.connect()
            await plain.hello("cli", caps=[])
            await overlay_only.hello("gtk", caps=["overlay"])
            await plain.recv_until("state")
            await overlay_only.recv_until("state")
            assert [m["t"] for m in plain.inbox] == ["hello", "state"]
            assert [m["t"] for m in overlay_only.inbox] == ["hello", "overlay", "state"]
    run(body())


def test_a_hello_with_another_protocol_or_unknown_capabilities_is_served_all_the_same(run):
    async def body():
        async with serving() as s:
            wire = await s.connect()
            reply = await wire.hello("future", caps=["overlay", "teleport"], proto=7)
            assert reply["proto"] == PROTO
            assert s.server.clients[0].caps == {"overlay"} and s.server.clients[0].proto == 7
            text = log_text()
            assert "protocol 7" in text and "teleport" in text
            assert (await wire.ask(1, "ping"))["ok"] is False          # no handler registered here, but it is answered
    run(body())


def test_a_second_hello_is_ignored_and_logged_once(run):
    async def body():
        async with serving() as s:
            wire = await s.connect()
            await wire.hello("shell", caps=["focus"])
            wire.send(t="hello", client="other", proto=1, caps=["keys"])
            wire.send(t="hello", client="other", proto=1, caps=["keys"])
            await asyncio.sleep(0.05)
            client = s.server.clients[0]
            assert client.kind == "shell" and client.caps == {"focus"}
            assert log_text().count("second hello") == 1
    run(body())


def test_a_request_before_the_hello_is_refused_with_an_error(run):
    async def body():
        async with serving() as s:
            s.server.register("ping", lambda client, params: "pong")
            wire = await s.connect()
            reply = await wire.ask(1, "ping")
            assert reply == {"t": "res", "id": 1, "ok": False, "error": "hello first"}
            await wire.hello("cli")
            assert (await wire.ask(2, "ping"))["result"] == "pong"
    run(body())


# ================================================================ requests from a client

def test_requests_get_a_result_or_an_error_and_are_matched_by_id(run):
    async def body():
        async with serving() as s:
            srv = s.server

            @srv.register("echo")
            def echo(client, params):
                return params

            @srv.register("refuse")
            def refuse(client, params):
                raise UiRequestFailed("not today")

            @srv.register("crash")
            def crash(client, params):
                raise KeyError("boom")

            wire = await s.connect()
            await wire.hello("test")
            assert await wire.ask(5, "echo", a=1) == {"t": "res", "id": 5, "ok": True, "result": {"a": 1}}
            assert await wire.ask(6, "refuse") == {"t": "res", "id": 6, "ok": False, "error": "not today"}
            crashed = await wire.ask(7, "crash")
            assert crashed["ok"] is False and "KeyError" in crashed["error"]
            assert (await wire.ask(8, "nope"))["error"] == "unknown method 'nope'"
            assert log_text().count("ui: crash failed") == 1
    run(body())


def test_a_slow_coroutine_handler_does_not_hold_up_the_connection_and_answers_arrive_by_id(run):
    async def body():
        async with serving() as s:
            gate = asyncio.Event()

            @s.server.register("slow")
            async def slow(client, params):
                await gate.wait()
                return "late"

            s.server.register("fast", lambda client, params: "quick")
            wire = await s.connect()
            await wire.hello("test")
            wire.send(t="req", id=1, method="slow", params={})
            wire.send(t="req", id=2, method="fast", params={})
            first = await wire.recv_until("res")
            assert first["id"] == 2 and first["result"] == "quick"
            gate.set()
            second = await wire.recv_until("res")
            assert second["id"] == 1 and second["result"] == "late"
    run(body())


def test_a_failing_coroutine_handler_answers_with_an_error(run):
    async def body():
        async with serving() as s:
            @s.server.register("bad")
            async def bad(client, params):
                raise UiRequestFailed("nope")

            wire = await s.connect()
            await wire.hello("test")
            assert (await wire.ask(1, "bad")) == {"t": "res", "id": 1, "ok": False, "error": "nope"}
    run(body())


def test_plain_handlers_run_in_the_order_the_requests_arrived(run):
    async def body():
        async with serving() as s:
            seen = []
            s.server.register("overlay.click", lambda client, params: seen.append((params["target"], params["phase"])))
            wire = await s.connect()
            await wire.hello("shell")
            for i, phase in enumerate(("down", "up", "down", "up"), 1):
                wire.send(t="req", id=i, method="overlay.click", params={"target": "lock", "phase": phase})
            for _ in range(4):
                await wire.recv_until("res")
            assert seen == [("lock", "down"), ("lock", "up"), ("lock", "down"), ("lock", "up")]
    run(body())


def test_params_that_are_not_an_object_become_empty_and_a_request_without_an_integer_id_is_ignored(run):
    async def body():
        async with serving() as s:
            s.server.register("echo", lambda client, params: params)
            wire = await s.connect()
            await wire.hello("test")
            wire.send(t="req", id=True, method="echo", params={})
            wire.send(t="req", id="7", method="echo", params={})
            wire.send(t="req", id=3, method="echo", params=[1, 2])
            reply = await wire.recv_until("res")
            assert reply["id"] == 3 and reply["result"] == {}
            assert log_text().count("without an integer id") == 1
    run(body())


# ================================================================ requests to a client

def test_a_request_to_a_client_returns_its_result_and_an_error_answer_raises(run):
    async def body():
        async with serving() as s:
            wire = await s.connect()
            await wire.hello("shell", caps=["focus", "clipboard"])
            task = answer(wire, lambda m, p: {"typed": 3} if m == "text.type" else (_ for _ in ()).throw(ValueError("no")))
            client = s.server.client_with("focus")
            assert await client.request("text.type", {"text": "abc"}) == {"typed": 3}
            with pytest.raises(UiRequestFailed, match="no"):
                await client.request("clipboard.set", {"text": "x", "primary": True})
            task.cancel()
    run(body())


def test_the_request_envelope_the_client_sees(run):
    async def body():
        async with serving() as s:
            wire = await s.connect()
            await wire.hello("shell", caps=["keys"])
            client = s.server.client_with("keys")
            pending = asyncio.ensure_future(client.request("keys.send", {"codes": [29, 47], "delay_ms": 10}))
            message = await wire.recv_until("req")
            assert message == {"t": "req", "id": message["id"], "method": "keys.send",
                               "params": {"codes": [29, 47], "delay_ms": 10}}
            wire.send(t="res", id=message["id"], ok=True, result=True)
            assert await pending is True
    run(body())


def test_answers_that_come_back_out_of_order_are_matched_by_id(run):
    async def body():
        async with serving() as s:
            wire = await s.connect()
            await wire.hello("shell", caps=["focus"])
            client = s.server.client_with("focus")
            first = asyncio.ensure_future(client.request("focus.get"))
            second = asyncio.ensure_future(client.request("focus.get"))
            third = asyncio.ensure_future(client.request("focus.get"))
            seen = [await wire.recv_until("req") for _ in range(3)]
            assert len({m["id"] for m in seen}) == 3
            for message, value in zip(reversed(seen), ("c", "b", "a")):
                wire.send(t="res", id=message["id"], ok=True, result=value)
            assert [await first, await second, await third] == ["a", "b", "c"]
    run(body())


def test_a_request_times_out_after_the_limit_and_a_late_answer_is_dropped(run):
    async def body():
        async with serving() as s:
            wire = await s.connect()
            await wire.hello("shell", caps=["focus"])
            client = s.server.client_with("focus")
            started = asyncio.get_running_loop().time()
            with pytest.raises(UiTimeout, match="focus.get timed out after 0.1s"):
                await client.request("focus.get", timeout=0.1)
            assert 0.08 <= asyncio.get_running_loop().time() - started < 1.0
            late = await wire.recv_until("req")
            wire.send(t="res", id=late["id"], ok=True, result="too late")
            await asyncio.sleep(0.05)
            assert client._pending == {}                        # nothing is left waiting for it
            task = answer(wire, lambda m, p: "fresh")
            assert await client.request("focus.get") == "fresh"        # and the connection still works
            task.cancel()
    run(body())


def test_the_default_limit_is_two_seconds(run):
    from localwhisper import uiserver
    assert uiserver.REQUEST_TIMEOUT == 2.0
    import inspect
    assert inspect.signature(uiserver.UiClient.request).parameters["timeout"].default == 2.0


def test_a_disconnect_fails_the_requests_that_are_waiting(run):
    async def body():
        async with serving() as s:
            wire = await s.connect()
            await wire.hello("shell", caps=["focus"])
            client = s.server.client_with("focus")
            pending = asyncio.ensure_future(client.request("focus.get", timeout=5))
            await wire.recv_until("req")
            await wire.close()
            with pytest.raises(UiDisconnected):
                await pending
            await until(lambda: s.server.clients == [])
            assert s.server.client_with("focus") is None
            with pytest.raises(UiDisconnected):
                await client.request("focus.get")
            assert "ui: shell disconnected" in log_text()
    run(body())


# ================================================================ several clients and capability gating

def test_client_with_returns_the_latest_client_that_announced_the_capability(run):
    async def body():
        async with serving() as s:
            old, new, other = await s.connect(), await s.connect(), await s.connect()
            await old.hello("shell", caps=["keys", "focus"])
            await new.hello("test", caps=["keys"])
            await other.hello("gtk", caps=["overlay"])
            assert s.server.client_with("keys").kind == "test"
            assert s.server.client_with("focus").kind == "shell"
            assert s.server.client_with("clipboard") is None
            assert s.server.client_with("type") is None
            await new.close()
            await until(lambda: s.server.client_with("keys").kind == "shell")
    run(body())


def test_a_client_is_never_sent_a_request_for_a_capability_it_did_not_announce(run):
    async def body():
        async with serving() as s:
            wire = await s.connect()
            await wire.hello("gtk", caps=["overlay", "menu"])
            for cap in ("clipboard", "keys", "type", "focus"):
                assert s.server.client_with(cap) is None
            await asyncio.sleep(0.05)
            assert [m["t"] for m in wire.inbox] == ["hello"]               # nothing but the answer to the hello
    run(body())


def test_broadcast_reaches_every_client_that_may_receive_the_event_and_only_those(run):
    async def body():
        async with serving() as s:
            shell, gtk, cli = await s.connect(), await s.connect(), await s.connect()
            await shell.hello("shell", caps=["overlay", "menu", "notify", "focus"])
            await gtk.hello("gtk", caps=["overlay"])
            await cli.hello("cli", caps=[])
            assert s.server.broadcast({"t": "overlay", "visible": True, "text": "hi"}) == 2
            assert s.server.broadcast({"t": "menu", "icon": "idle", "items": []}) == 1
            assert s.server.broadcast({"t": "state", "recording": True}) == 3
            assert s.server.notify("local-whisper", "Stopped") is True
            assert (await shell.recv_until("overlay"))["text"] == "hi"
            assert (await gtk.recv_until("overlay"))["text"] == "hi"
            assert (await shell.recv_until("notify")) == {"t": "notify", "title": "local-whisper", "body": "Stopped"}
            await cli.recv_until("state")
            await gtk.recv_until("state")
            assert [m["t"] for m in cli.inbox] == ["hello", "state"]
            assert [m["t"] for m in gtk.inbox] == ["hello", "overlay", "state"]
    run(body())


def test_notify_reports_whether_any_client_took_it(run):
    async def body():
        async with serving() as s:
            wire = await s.connect()
            await wire.hello("gtk", caps=["overlay"])
            assert s.server.notify("t", "b") is False
    run(body())


def test_several_clients_can_make_requests_at_the_same_time(run):
    async def body():
        async with serving() as s:
            s.server.register("who", lambda client, params: client.kind)
            wires = [await s.connect() for _ in range(3)]
            for i, wire in enumerate(wires):
                await wire.hello(f"c{i}")
            replies = await asyncio.gather(*(w.ask(1, "who") for w in wires))
            assert [r["result"] for r in replies] == ["c0", "c1", "c2"]
    run(body())


# ================================================================ bad input

def test_unknown_types_and_lines_that_are_not_json_are_ignored_and_logged_once(run):
    async def body():
        async with serving() as s:
            s.server.register("ping", lambda client, params: "pong")
            wire = await s.connect()
            await wire.hello("test")
            wire.send(t="telemetry", x=1)
            wire.send(t="telemetry", x=2)
            wire.send_raw(b"this is not json\n")
            wire.send_raw(b"this is not json either\n")
            wire.send_raw(b"[1, 2]\n")
            wire.send_raw(b"\n")
            assert (await wire.ask(1, "ping"))["result"] == "pong"       # the connection is still fine
            text = log_text()
            assert text.count("unknown message type 'telemetry'") == 1
            assert text.count("not JSON") == 1 and text.count("not an object") == 1
    run(body())


def test_a_line_over_one_mebibyte_drops_the_client(run):
    async def body():
        async with serving() as s:
            wire = await s.connect()
            await wire.hello("test")
            wire.send_raw(b"x" * (MAX_LINE + 4096) + b"\n")
            assert await wire.eof()
            await until(lambda: s.server.clients == [])
            assert "over 1048576 bytes" in log_text()
    run(body())


def test_a_client_that_never_reads_is_dropped_when_its_buffer_is_full(run):
    async def body():
        async with serving() as s:
            wire = await s.connect()
            await wire.hello("stuck", caps=["overlay"])
            payload = {"t": "overlay", "text": "y" * (MAX_LINE - 1024)}
            for _ in range(24):
                s.server.broadcast(payload)
                if not s.server.clients:
                    break
                await asyncio.sleep(0)
            await until(lambda: s.server.clients == [])
            assert "does not read - dropped" in log_text()
    run(body())


def test_messages_with_newlines_and_unicode_stay_on_one_line():
    line = encode({"t": "notify", "body": "line one\nline two\r\n  Привіт"})
    assert line.endswith(b"\n") and line.count(b"\n") == 1 and b"\r" not in line
    assert json.loads(line)["body"].startswith("line one\nline two")
    assert "Привіт".encode() in line                      # not escaped: UTF-8 on the wire


# ================================================================ the socket itself

def test_the_socket_is_private_to_the_user(run):
    async def body():
        async with serving():
            sock = paths.socket_path()
            assert stat.S_IMODE(os.stat(sock).st_mode) == 0o600
            assert stat.S_IMODE(os.stat(sock.parent).st_mode) == 0o700
    run(body())


def test_a_socket_file_left_by_a_dead_daemon_is_replaced(run):
    async def body():
        import socket
        paths.ensure_dirs()
        path = paths.socket_path()
        dead = socket.socket(socket.AF_UNIX)
        dead.bind(str(path))
        dead.close()                                    # the file stays, nothing listens
        assert os.path.exists(path)
        async with serving() as s:
            wire = await s.connect()
            assert (await wire.hello("test"))["t"] == "hello"
        assert "removed a stale socket" in log_text()
    run(body())


def test_a_live_socket_is_refused_and_left_alone(run):
    async def body():
        async with serving() as first:
            second = UiServer()
            with pytest.raises(OSError, match="another daemon is listening"):
                await second.start()
            await second.stop()                          # a refused server must not remove the live socket
            assert os.path.exists(paths.socket_path())
            wire = await first.connect()
            assert (await wire.hello("test"))["t"] == "hello"
    run(body())


def test_stop_closes_every_client_and_removes_the_socket(run):
    async def body():
        paths.ensure_dirs()
        server = UiServer()
        await server.start()
        wire = await Wire.connect()
        await wire.hello("shell", caps=["overlay"])
        await server.stop()
        assert await wire.eof()
        assert not os.path.exists(paths.socket_path())
        await wire.close()
    run(body())


def test_the_caps_of_the_protocol():
    assert CAPS == {"overlay", "menu", "clipboard", "keys", "type", "focus", "notify"}
