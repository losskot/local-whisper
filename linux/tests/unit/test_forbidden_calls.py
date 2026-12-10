"""The safety guard of ARCHITECTURE 9.5 / PLAN section 0 (the `forbidden_calls` fixture)."""

import asyncio
import http.server
import os
import socket
import stat
import subprocess
import threading
import urllib.request

import pytest

LIVE_BUS = "unix:path=/run/user/1000/bus"
PRIVATE_BUS = "unix:path=/tmp/dbus-AbCdEf1234"


@pytest.mark.parametrize("argv", [
    ["ydotool", "type", "hello"],
    ["/usr/bin/xdotool", "key", "ctrl+v"],
    ["wtype", "x"],
    ["ydotoold"],
    ["env", "FOO=1", "ydotool", "key", "29:1"],
    ["timeout", "--signal=TERM", "5", "xdotool", "key", "a"],
    ["bash", "-c", "echo ok; wtype x"],
    ["sh", "-lc", "cd /tmp && ydotool key 1"],
    ["gnome-shell", "--replace"],
    ["gnome-shell", "--wayland"],
    ["gnome-extensions", "enable", "local-whisper@local"],
    ["gsettings", "set", "org.gnome.shell", "enabled-extensions", "[]"],
    ["env", "GSETTINGS_BACKEND=keyfile", "gsettings", "set", "a", "b", "c"],
    ["dconf", "write", "/a/b", "1"],
    ["gdbus", "call", "--session", "--dest", "org.gnome.Mutter.RemoteDesktop", "--object-path", "/x", "--method", "m"],
    ["gdbus", "call", "--address", LIVE_BUS, "--dest", "x"],
    ["busctl", "--user", "call", "org.gnome.Mutter.RemoteDesktop", "/x", "i", "m"],
    ["notify-send", "hello"],
    ["systemctl", "--user", "restart", "whisper"],
    ["systemctl", "stop", "pipewire"],
    ["systemd-run", "--user", "x"],
    ["wpctl", "set-default", "55"],
    ["wpctl", "set-volume", "@DEFAULT_AUDIO_SINK@", "0.5"],
    ["pactl", "set-default-sink", "x"],
    ["pactl", "load-module", "module-null-sink"],
    ["pw-cli", "set-param", "1", "Props", "{}"],
    ["pw-metadata", "-n", "default", "0", "default.audio.sink", "{}"],
    ["pw-play", "file.wav"],
    ["pw-play", "--target", "lw_test", "file.wav"],
    ["paplay", "file.wav"],
    ["pkill", "-f", "gnome-shell"],
    ["killall", "-9", "ydotoold"],
    ["pkill", "pipewire"],
])
def test_forbidden_commands_are_refused(forbidden_calls, argv):
    assert forbidden_calls.check(argv, env={"PATH": "/usr/bin:/bin"} | {"DBUS_SESSION_BUS_ADDRESS": LIVE_BUS}) is not None


@pytest.mark.parametrize("argv", [
    ["echo", "ydotool"],                                     # the name as data is fine
    ["python3", "-c", "print(1)"],
    ["gnome-shell", "--headless", "--wayland", "--virtual-monitor", "1280x800"],
    ["gnome-shell", "--version"],
    ["timeout", "--signal=TERM", "--kill-after=5", "60", "env", "-i", "HOME=/tmp/x", "dbus-run-session", "--", "true"],
    ["gdbus", "call", "--address", PRIVATE_BUS, "--dest", "org.gnome.Shell"],
    ["env", f"DBUS_SESSION_BUS_ADDRESS={PRIVATE_BUS}", "gdbus", "call", "--dest", "x"],
    ["env", f"DBUS_SESSION_BUS_ADDRESS={PRIVATE_BUS}", "gnome-extensions", "enable", "local-whisper@local"],
    ["env", "GSETTINGS_BACKEND=keyfile", "XDG_CONFIG_HOME=/tmp/nr/cfg", "gsettings", "set", "a", "b", "c"],
    ["env", "GSETTINGS_BACKEND=memory", "gsettings", "set", "a", "b", "c"],
    ["gsettings", "get", "org.gnome.shell", "enabled-extensions"],
    ["systemctl", "--user", "status", "whisper"],
    ["systemctl", "is-active", "pipewire"],
    ["wpctl", "status"],
    ["wpctl", "inspect", "@DEFAULT_AUDIO_SINK@"],
    ["pactl", "list", "sources", "short"],
    ["pw-dump"],
    ["pw-cli", "create-node", "adapter", "{ node.name=lw_test }"],
    ["pw-cli", "destroy", "55"],
    ["pw-link", "-o"],
    ["pw-play", "-P", "node.autoconnect=false", "file.wav"],
    ["pw-record", "--target", "lw_test", "-a", "-"],
    ["pkill", "-f", "^gnome-shell --headless --wayland --no-x11 --wayland-display=nested-wl-0"],
    ["kill", "-INT", "12345"],
    ["pgrep", "-f", "gnome-shell"],
    ["ffmpeg", "-f", "pulse", "-i", "default", "-f", "s16le", "pipe:1"],
])
def test_ordinary_and_nested_commands_pass(forbidden_calls, argv):
    env = {"PATH": "/usr/bin:/bin", "DBUS_SESSION_BUS_ADDRESS": LIVE_BUS}
    assert forbidden_calls.check(argv, env=env) is None


def test_env_dash_i_cannot_reach_the_live_bus(forbidden_calls):
    assert forbidden_calls.check(["env", "-i", "gdbus", "call", "--dest", "x"], env={"DBUS_SESSION_BUS_ADDRESS": LIVE_BUS}) is None
    assert forbidden_calls.check(["gdbus", "call", "--dest", "x"], env={"DBUS_SESSION_BUS_ADDRESS": LIVE_BUS}) is not None


def test_shell_lines_are_split_into_commands(forbidden_calls):
    assert forbidden_calls.check("echo a && ydotool key 1", shell=True) is not None
    assert forbidden_calls.check("echo a | cat", shell=True) is None
    assert forbidden_calls.check("DBUS_SESSION_BUS_ADDRESS=%s gdbus call --dest x" % PRIVATE_BUS, shell=True) is None
    assert forbidden_calls.check(["sleep 1; xdotool key a"], shell=True) is not None


def test_private_bus_detection(forbidden_calls, tmp_path):
    assert forbidden_calls.is_private_bus(PRIVATE_BUS)
    assert forbidden_calls.is_private_bus(f"unix:path={tmp_path}/rt/fake-system-bus")
    assert not forbidden_calls.is_private_bus(LIVE_BUS)
    assert not forbidden_calls.is_private_bus("unix:path=/var/run/dbus/system_bus_socket")
    assert not forbidden_calls.is_private_bus("")
    assert not forbidden_calls.is_private_bus(None)
    forbidden_calls.assert_private_bus(PRIVATE_BUS)
    with forbidden_calls.expect_refusal():
        forbidden_calls.assert_private_bus(LIVE_BUS)


def _fake_tool(directory, name):
    path = directory / name
    path.write_text("#!/bin/sh\necho fake-$0-$*\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def test_a_fake_created_in_the_temp_dir_is_allowed(forbidden_calls, tmp_path, monkeypatch):
    fake = _fake_tool(tmp_path, "ydotool")
    assert forbidden_calls.check([str(fake), "type", "x"]) is None
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    assert forbidden_calls.check(["ydotool", "type", "x"]) is None
    done = subprocess.run(["ydotool", "key", "1"], capture_output=True, text=True)
    assert done.stdout.startswith("fake-")
    assert forbidden_calls.check(["/usr/bin/ydotool", "type", "x"]) is not None   # a real path is never a fake


def test_subprocess_run_refuses_and_records(forbidden_calls):
    with forbidden_calls.expect_refusal():
        subprocess.run(["ydotool", "type", "x"])
    with forbidden_calls.expect_refusal():
        subprocess.Popen("xdotool key a", shell=True)
    with forbidden_calls.expect_refusal():
        subprocess.check_output(["env", "X=1", "wtype", "a"])
    assert forbidden_calls.blocked == []


def test_a_swallowed_refusal_is_still_recorded(forbidden_calls):
    try:
        subprocess.run(["xdotool", "key", "a"])
    except Exception:
        pass
    assert len(forbidden_calls.blocked) == 1
    forbidden_calls.blocked.clear()


def test_normal_subprocesses_still_work(forbidden_calls):
    assert subprocess.run(["echo", "hi"], capture_output=True, text=True).stdout == "hi\n"
    assert subprocess.run("echo shell", shell=True, capture_output=True, text=True).stdout == "shell\n"
    assert os.system("true") == 0
    assert forbidden_calls.blocked == []


def test_os_level_entry_points_are_guarded(forbidden_calls):
    with forbidden_calls.expect_refusal():
        os.system("ydotool key 1")
    with forbidden_calls.expect_refusal():
        os.posix_spawn("/usr/bin/ydotool", ["ydotool", "key"], {})
    with forbidden_calls.expect_refusal():
        os.execv("/usr/bin/xdotool", ["xdotool", "key", "a"])
    with forbidden_calls.expect_refusal():
        os.execve("/bin/sh", ["sh", "-c", "wtype x"], {})


def test_asyncio_subprocesses_are_guarded(forbidden_calls, run):
    async def good():
        proc = await asyncio.create_subprocess_exec("echo", "hi", stdout=asyncio.subprocess.PIPE)
        out, _ = await proc.communicate()
        return out

    async def bad():
        await asyncio.create_subprocess_exec("xdotool", "key", "a")

    assert run(good()) == b"hi\n"
    with forbidden_calls.expect_refusal():
        run(bad())


class _Quiet(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"mock")

    def log_message(self, *a):
        pass


def test_loopback_mock_servers_and_unix_sockets_work(forbidden_calls, lw_dirs):
    server = http.server.HTTPServer(("127.0.0.1", 0), _Quiet)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        assert urllib.request.urlopen(f"http://127.0.0.1:{server.server_port}/", timeout=5).read() == b"mock"
    finally:
        server.shutdown()
        server.server_close()
    path = str(lw_dirs.runtime / "u.sock")
    listener = socket.socket(socket.AF_UNIX)
    listener.bind(path)
    listener.listen()
    client = socket.socket(socket.AF_UNIX)
    client.connect(path)
    client.close()
    listener.close()
    assert forbidden_calls.blocked == []


def test_port_8002_and_remote_hosts_are_refused(forbidden_calls):
    with forbidden_calls.expect_refusal():
        socket.create_connection(("127.0.0.1", 8002), timeout=1)
    with forbidden_calls.expect_refusal():
        socket.create_connection(("192.168.0.13", 8003), timeout=1)
    with forbidden_calls.expect_refusal():
        socket.create_connection(("93.184.216.34", 80), timeout=1)
    with forbidden_calls.expect_refusal():
        socket.socket().connect_ex(("::ffff:8.8.8.8", 53))
    with forbidden_calls.expect_refusal():
        socket.getaddrinfo("example.com", 80)
    with forbidden_calls.expect_refusal():
        urllib.request.urlopen("http://127.0.0.1:8002/health", timeout=1)


def test_dns_for_numeric_and_local_names_is_allowed(forbidden_calls):
    assert socket.getaddrinfo("127.0.0.1", 8003)
    assert socket.getaddrinfo("localhost", 8003)
    assert socket.getaddrinfo(None, 0)


def test_input_device_streams_and_uinput_are_refused(forbidden_calls):
    evdev = pytest.importorskip("evdev")
    with forbidden_calls.expect_refusal():
        evdev.InputDevice.read_one(None)
    with forbidden_calls.expect_refusal():
        evdev.InputDevice.grab(None)
    with forbidden_calls.expect_refusal():
        evdev.UInput()
    with forbidden_calls.expect_refusal():
        os.open("/dev/uinput", os.O_RDWR)


def test_evdev_listing_stays_allowed(forbidden_calls):
    evdev = pytest.importorskip("evdev")
    assert isinstance(evdev.list_devices(), list)
    assert callable(evdev.InputDevice.active_keys)


def test_run_helper_runs_coroutines_and_bounds_them(run):
    async def double(x):
        await asyncio.sleep(0)
        return x * 2

    assert run(double(21)) == 42

    async def forever():
        await asyncio.sleep(60)

    with pytest.raises(asyncio.TimeoutError):
        run(forever(), timeout=0.05)


def test_temp_dirs_are_isolated(lw_dirs):
    assert os.environ["LW_HOME"] == str(lw_dirs.home)
    assert os.environ["HOME"] == str(lw_dirs.user_home)
    assert str(lw_dirs.home).startswith("/tmp/") and not str(lw_dirs.home).startswith(os.path.expanduser("~/.local-whisper"))
    assert len(str(lw_dirs.runtime / "local-whisper" / "ui.sock")) < 100   # fits sockaddr_un
