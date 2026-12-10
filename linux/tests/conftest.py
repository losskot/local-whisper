"""Shared pytest infrastructure for the Linux port.

Provides, for every test (autouse):
  lw_dirs          LW_HOME, LW_STATE_DIR, LW_RUNTIME_DIR and HOME point into temporary
                   directories, so no test can touch the owner's settings, archive or log
  forbidden_calls  the safety guard of ARCHITECTURE 9.5 / PLAN section 0; it also refuses an
                   AT-SPI helper (`focus.AtspiHelper`) that could reach the live accessibility
                   bus (`dead_bus_env` builds the one environment that may run the real helper)

and on request:
  run              `run(coro, timeout=30)`: asyncio.run with a hang guard (pytest-asyncio
                   is not installed). Also importable as `from tests.conftest import run`.

Marker policy: `oracle`, `server` and `wake` tests are skipped when their prerequisite is missing,
unless the marker is named in `-m`, in which case a missing prerequisite fails the test. `wake`
needs a throwaway venv with openWakeWord (LW_TEST_WAKE_VENV, built by `tools/wake-setup.sh` with
LW_WAKE_VENV pointing outside the owner's home); the real `~/.local-whisper/wake-venv` is never used.
`pipewire`, `nested` and `xvfb` tests touch the live machine's audio or display stack, so
they run only when named in `-m`.
"""

import asyncio
import contextlib
import ctypes
import ipaddress
import os
import re
import shlex
import shutil
import socket
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

import pytest

SERVER_ADDR = ("127.0.0.1", 8003)
OPT_IN_MARKERS = ("pipewire", "nested", "xvfb")
WAKE_VENV_ENV = "LW_TEST_WAKE_VENV"


# ------------------------------------------------------------------ coroutine helper

def run(coro, timeout=30):
    """Run a coroutine to completion on a fresh event loop; fail instead of hanging."""
    async def _bounded():
        return await asyncio.wait_for(coro, timeout) if timeout else await coro
    return asyncio.run(_bounded())


@pytest.fixture(name="run")
def _run_fixture():
    return run


# ------------------------------------------------------------------ markers

def _marker_selected(config, marker):
    expr = config.getoption("-m") or ""
    return re.search(rf"(?<!not )\b{marker}\b", expr) is not None


def _server_up():
    try:
        with socket.create_connection(SERVER_ADDR, timeout=0.5):
            return True
    except OSError:
        return False


def _lua_available():
    try:
        ctypes.CDLL("liblua5.3.so.0")
        return True
    except OSError:
        return False


def wake_venv_python():
    """The interpreter of the venv named by LW_TEST_WAKE_VENV, or None when it is not set or has none."""
    venv = os.environ.get(WAKE_VENV_ENV)
    python = Path(venv) / "bin" / "python" if venv else None
    return python if python is not None and python.is_file() and os.access(python, os.X_OK) else None


def _mac_history_available():
    """The upstream Lua is read with `git show <commit>:hammerspoon/init.lua`, so it needs the history."""
    from tests.oracle import lua_oracle
    return lua_oracle.commit_available()


def pytest_collection_modifyitems(config, items):
    cache = {}
    checks = {"server": _server_up, "lua": _lua_available, "history": _mac_history_available,
              "wake": lambda: wake_venv_python() is not None}

    def available(kind):
        if kind not in cache:
            cache[kind] = checks[kind]()
        return cache[kind]

    for item in items:
        for marker in OPT_IN_MARKERS:
            if item.get_closest_marker(marker) and not _marker_selected(config, marker):
                item.add_marker(pytest.mark.skip(reason=f"opt-in: run with -m {marker}"))
        for marker, kind, why in (("server", "server", "no whisper server on 127.0.0.1:8003"),
                                  ("oracle", "lua", "reference Lua not available: liblua5.3.so.0 is not installed"),
                                  ("oracle", "history", "reference Lua not available: needs git history with 6321b2c"),
                                  ("wake", "wake", f"no wake-word venv: set {WAKE_VENV_ENV} to one built by tools/wake-setup.sh")):
            if item.get_closest_marker(marker) and not _marker_selected(config, marker) and not available(kind):
                item.add_marker(pytest.mark.skip(reason=why))


# ------------------------------------------------------------------ temporary directories

@dataclass
class LwDirs:
    home: Path      # LW_HOME
    state: Path     # LW_STATE_DIR
    runtime: Path   # LW_RUNTIME_DIR (short path: unix sockets are limited to about 107 bytes)
    user_home: Path  # HOME


@pytest.fixture(autouse=True)
def lw_dirs(tmp_path, monkeypatch):
    dirs = LwDirs(
        home=tmp_path / "lw-home",
        state=tmp_path / "lw-state",
        runtime=Path(tempfile.mkdtemp(prefix="lwrt-")),
        user_home=tmp_path / "user-home",
    )
    for d in (dirs.home, dirs.state, dirs.user_home):
        d.mkdir()
    monkeypatch.setenv("LW_HOME", str(dirs.home))
    monkeypatch.setenv("LW_STATE_DIR", str(dirs.state))
    monkeypatch.setenv("LW_RUNTIME_DIR", str(dirs.runtime))
    monkeypatch.setenv("HOME", str(dirs.user_home))
    monkeypatch.delenv("LW_LOG_STDERR", raising=False)
    monkeypatch.delenv("JOURNAL_STREAM", raising=False)
    try:
        yield dirs
    finally:
        shutil.rmtree(dirs.runtime, ignore_errors=True)


# ------------------------------------------------------------------ forbidden calls

def dead_bus_env(directory):
    """The environment of an AT-SPI helper that cannot reach any accessibility bus: the session bus
    and the accessibility bus both point at sockets that do not exist inside `directory`, and no
    display or runtime directory is given (libatspi would otherwise look the bus up there)."""
    return {"PATH": "/usr/bin:/bin",
            "DBUS_SESSION_BUS_ADDRESS": f"unix:path={directory}/no-session-bus",
            "AT_SPI_BUS_ADDRESS": f"unix:path={directory}/no-a11y-bus"}


class ForbiddenCall(AssertionError):
    """A test tried to do something PLAN section 0 reserves for the owner."""


_KEY_TOOLS = {"ydotool", "ydotoold", "xdotool", "wtype", "dotool", "dotoolc", "dotoold"}
_PLAYERS = {"aplay", "paplay", "ffplay", "mpv", "play", "speaker-test", "canberra-gtk-play",
            "spd-say", "espeak", "espeak-ng", "mplayer", "cvlc", "vlc", "gst-play-1.0"}
_BUS_TOOLS = {"gdbus", "busctl", "dbus-send", "qdbus", "qdbus6", "qdbus-qt5", "dbus-monitor",
              "notify-send"}
_SYSTEMCTL_READONLY = {"status", "show", "is-active", "is-enabled", "is-failed", "list-units",
                       "list-unit-files", "list-sockets", "list-timers", "list-dependencies",
                       "cat", "help", "show-environment", "get-default", "--version", "--help"}
_PROTECTED = ("gnome-shell", "gnome-session", "mutter", "xwayland", "xorg", "gdm", "pipewire",
              "wireplumber", "ydotoold", "vocalinux", "whisper-server", "whisper-cli",
              "llama-server", "dbus-daemon", "systemd")
_SHELLS = {"sh", "bash", "dash", "zsh", "ksh"}
_SKIP_OPTION_WRAPPERS = {"sudo", "nohup", "setsid", "stdbuf", "nice", "ionice", "time", "command",
                         "exec", "xvfb-run", "chrt", "taskset", "unbuffer"}
_NESTED_MARKERS = ("nested-wl-", "--headless")


def _env_dict(env):
    """exec-style environments are mappings or lists of NAME=value; None stays None."""
    if env is None:
        return None
    try:
        items = env.items() if hasattr(env, "items") else (os.fsdecode(e).partition("=")[::2] for e in env)
        return {os.fsdecode(k): os.fsdecode(v) for k, v in items}
    except (TypeError, ValueError):
        return None


def _tmp_root():
    return os.path.realpath(tempfile.gettempdir())


def is_private_bus(address):
    """True for a bus address of a throwaway session: a socket under /tmp/dbus-* or
    anywhere below the system temp directory (the nested session of ARCHITECTURE 9.3)."""
    match = re.match(r"unix:(?:path|abstract)=([^,;]+)", address or "")
    if not match:
        return False
    target = match.group(1)
    return target.startswith("/tmp/dbus-") or os.path.realpath(target).startswith(_tmp_root() + os.sep)


def _is_test_fake(name, env):
    """A command that resolves into the temp directory is a fake created by the test."""
    found = name if "/" in name else shutil.which(name, path=(env if env is not None else os.environ).get("PATH") or os.defpath)
    return bool(found) and os.path.realpath(found).startswith(_tmp_root() + os.sep)


def _unwrap(argv, env):
    """Strip wrappers (env, timeout, sudo, ...) from the front of argv, tracking the
    environment assignments they make. Returns (argv, env, inner_script) where
    inner_script is the string of a `sh -c` to scan as a shell line."""
    env = dict(os.environ if env is None else env)
    for _ in range(12):
        if not argv:
            break
        name = os.path.basename(argv[0])
        rest = argv[1:]
        if name == "env":
            while rest:
                tok = rest[0]
                if tok in ("-i", "--ignore-environment"):
                    env = {}
                elif tok == "-u" and len(rest) > 1:
                    env.pop(rest[1], None)
                    rest = rest[1:]
                elif re.match(r"[A-Za-z_][A-Za-z0-9_]*=", tok):
                    key, _, value = tok.partition("=")
                    env[key] = value
                elif tok.startswith("-"):
                    pass
                else:
                    break
                rest = rest[1:]
            argv = rest
        elif name == "timeout":
            while rest and rest[0].startswith("-"):
                rest = rest[2:] if rest[0] in ("-s", "-k") and len(rest) > 1 else rest[1:]
            argv = rest[1:] if rest else []
        elif name == "dbus-run-session":
            env["DBUS_SESSION_BUS_ADDRESS"] = "unix:path=/tmp/dbus-run-session"
            if "--" in rest:
                rest = rest[rest.index("--") + 1:]
            else:
                while rest and rest[0].startswith("-"):
                    rest = rest[1:]
            argv = rest
        elif name in _SKIP_OPTION_WRAPPERS:
            while rest and rest[0].startswith("-"):
                rest = rest[1:]
            argv = rest
        elif name in _SHELLS:
            for i, tok in enumerate(rest):
                if re.fullmatch(r"-[a-zA-Z]*c[a-zA-Z]*", tok) and i + 1 < len(rest):
                    return [], env, rest[i + 1]
            break
        else:
            break
    return argv, env, None


def _split_shell(script):
    commands = []
    for part in re.split(r"[;&|\n()`]|\$\(", script):
        try:
            words = shlex.split(part)
        except ValueError:
            words = part.split()
        if words:
            commands.append(words)
    return commands


def _verbs(args):
    return [a for a in args if not a.startswith("-")]


def _check_one(argv, env):
    """Reason string when this single command is forbidden, else None."""
    if not argv:
        return None
    name = os.path.basename(argv[0])
    args = argv[1:]
    if name in _KEY_TOOLS:
        return f"{name} injects keystrokes into the live session"
    if name == "gnome-shell":
        if "--replace" in args or not any(a in ("--headless", "--nested", "--version", "--help") for a in args):
            return "gnome-shell may only be started nested (--headless); never touch the live shell"
        return None
    if name in _BUS_TOOLS or name in ("gnome-extensions", "gsettings", "dconf"):
        verbs = _verbs(args)
        first = verbs[0] if verbs else ""
        address = None
        for i, a in enumerate(args):
            if a.startswith("--address=") or a.startswith("--bus="):
                address = a.split("=", 1)[1]
            elif a == "--address" and i + 1 < len(args):
                address = args[i + 1]
        if "--system" in args:
            address = "system"
        if address is None:
            address = env.get("DBUS_SESSION_BUS_ADDRESS")
        if name in _BUS_TOOLS:
            if not is_private_bus(address) and not (address is None and not env):  # env -i reaches no bus
                return f"{name} on a bus that is not a private /tmp/dbus-* session"
        elif name == "gnome-extensions":
            if first in {"enable", "disable", "install", "uninstall", "reset", "prefs"} and not is_private_bus(address):
                return "gnome-extensions changes need a private session bus"
        elif name == "gsettings":
            if first in {"set", "reset", "reset-recursively", "writable"}:
                backend = env.get("GSETTINGS_BACKEND")
                if backend not in ("memory", "keyfile"):
                    return "gsettings writes need GSETTINGS_BACKEND=memory or keyfile"
                if backend == "keyfile" and not env.get("XDG_CONFIG_HOME"):
                    return "gsettings keyfile backend needs XDG_CONFIG_HOME pointing at a scratch dir"
        elif first in {"write", "reset", "load", "update"}:
            return "dconf writes the live settings database"
        return None
    if name == "systemctl" or name == "systemd-run" or name == "loginctl":
        verbs = _verbs(args)
        if name == "systemctl" and (not verbs or verbs[0] in _SYSTEMCTL_READONLY or "--version" in args):
            return None
        if name == "loginctl" and verbs[:1] and verbs[0] in {"list-sessions", "show-session", "session-status",
                                                             "show-user", "user-status", "list-users"}:
            return None
        return f"{name} {' '.join(verbs[:1])} would change a live service or session"
    if name == "wpctl":
        verbs = _verbs(args)
        if verbs[:1] and verbs[0] in {"set-default", "set-volume", "set-mute", "set-profile", "set-route",
                                      "set-persistent", "clear-default"}:
            return "wpctl would change audio defaults or volume"
        return None
    if name == "pactl":
        verbs = _verbs(args)
        if verbs[:1] and (verbs[0].startswith("set-") or verbs[0].startswith("move-") or verbs[0].startswith("suspend-")
                          or verbs[0] in {"load-module", "unload-module", "play-sample", "upload-sample", "exit"}):
            return "pactl would change audio state"
        return None
    if name == "pw-cli":
        verbs = _verbs(args)
        if verbs[:1] and verbs[0] in {"set-param", "sp", "load-module", "lm", "unload-module", "um", "create-link", "cl"}:
            return "pw-cli would reconfigure PipeWire"
        return None
    if name == "pw-metadata":
        for i, a in enumerate(args):
            if a.startswith("default.") and "audio" in a and i + 1 < len(args):
                return "pw-metadata would change the default audio device"
        return None
    if name in ("pw-play", "pw-cat", "paplay") or name in _PLAYERS:
        if name in ("pw-play", "pw-cat") and any("node.autoconnect=false" in a for a in args):
            return None
        if name == "pw-cat" and not any(a in ("-p", "--playback") for a in args):
            return None
        return f"{name} would play to the default sink; use the manual-link recipe of ARCHITECTURE 8.3"
    if name in ("kill", "killall", "pkill"):
        text = " ".join(a.lower() for a in args if not re.fullmatch(r"-\d+|-[A-Z]+", a))
        if any(p in text for p in _PROTECTED) and not any(m in text for m in _NESTED_MARKERS):
            return f"{name} aimed at a protected live process"
    return None


class Guard:
    """Decides whether a command or network target is forbidden and records every refusal."""

    Error = ForbiddenCall

    def __init__(self):
        self.blocked = []

    def is_private_bus(self, address):
        return is_private_bus(address)

    def assert_private_bus(self, address):
        """For in-process D-Bus clients (nested-session helpers): refuse any live bus."""
        if not is_private_bus(address):
            self._refuse(f"D-Bus address {address!r} is not a private /tmp/dbus-* session")

    def check(self, argv, shell=False, env=None, executable=None):
        """Return the reason a command is forbidden, or None. `argv` is a list or,
        with shell=True, a shell line. A test-created fake in the temp dir passes."""
        if isinstance(argv, (str, bytes, os.PathLike)):
            argv = os.fsdecode(argv)
            commands = _split_shell(argv) if shell else [[argv]]
        elif shell and argv:
            commands = _split_shell(os.fsdecode(argv[0]))  # Popen([...], shell=True) runs sh -c argv[0]
        else:
            commands = [[os.fsdecode(a) for a in argv]]
            if executable is not None and commands[0]:
                commands[0][0] = os.fsdecode(executable)
        pending = [(c, env) for c in commands]
        while pending:
            command, base_env = pending.pop(0)
            command, call_env, script = _unwrap(command, base_env)
            if script is not None:
                pending.extend((c, call_env) for c in _split_shell(script))
                continue
            if not command:
                continue
            leading = 0
            while leading < len(command) and re.match(r"[A-Za-z_][A-Za-z0-9_]*=", command[leading]):
                key, _, value = command[leading].partition("=")
                call_env[key] = value
                leading += 1
            command = command[leading:]
            if not command or _is_test_fake(command[0], call_env):
                continue
            reason = _check_one(command, call_env)
            if reason:
                return reason
        return None

    def check_address(self, sock, address):
        """Reason a socket connect is forbidden, or None. Unix sockets are always fine."""
        if sock.family not in (socket.AF_INET, socket.AF_INET6) or not isinstance(address, tuple):
            return None
        host, port = address[0], address[1]
        if port == 8002:
            return "port 8002 is the archive proxy that can forward audio to the cloud; use 8003"
        if isinstance(host, bytes):
            host = host.decode("ascii", "replace")
        if host in ("localhost", ""):
            return None
        try:
            if ipaddress.ip_address(host.split("%")[0]).is_loopback:
                return None
        except ValueError:
            pass
        return f"connection to {host}:{port}: tests may only use loopback"

    @contextlib.contextmanager
    def expect_refusal(self):
        """Assert that the block raises ForbiddenCall, then forget the recorded refusal."""
        with pytest.raises(ForbiddenCall):
            yield
        self.blocked.clear()

    def _refuse(self, reason):
        self.blocked.append(reason)
        raise ForbiddenCall(reason)

    def enforce(self, argv, shell=False, env=None, executable=None):
        reason = self.check(argv, shell=shell, env=env, executable=executable)
        if reason:
            self._refuse(f"forbidden command {argv!r}: {reason}")


@pytest.fixture(autouse=True)
def forbidden_calls(monkeypatch):
    """Make the owner-only operations of PLAN section 0 raise ForbiddenCall (a failed
    refusal is also recorded, so a test that swallows the exception still fails at
    teardown). A test that provokes a refusal on purpose clears `guard.blocked`."""
    guard = Guard()

    real_popen_init = subprocess.Popen.__init__

    def popen_init(self, args, *a, **kw):
        guard.enforce(args, shell=kw.get("shell", False), env=kw.get("env"), executable=kw.get("executable"))
        return real_popen_init(self, args, *a, **kw)

    monkeypatch.setattr(subprocess.Popen, "__init__", popen_init)

    real_system = os.system
    monkeypatch.setattr(os, "system", lambda cmd: (guard.enforce(cmd, shell=True), real_system(cmd))[1])

    def wrap_exec(real, argv_index, env_index=None):
        def wrapper(*a, **kw):
            argv = a[argv_index] if len(a) > argv_index else kw.get("argv", kw.get("args"))
            env = a[env_index] if env_index is not None and len(a) > env_index else kw.get("env")
            if argv is not None:
                guard.enforce(list(argv), env=_env_dict(env), executable=a[0] if a else None)
            return real(*a, **kw)
        return wrapper

    for fname, argv_i, env_i in (("posix_spawn", 1, 2), ("posix_spawnp", 1, 2),
                                 ("execv", 1, None), ("execve", 1, 2), ("execvp", 1, None), ("execvpe", 1, 2)):
        if hasattr(os, fname):
            monkeypatch.setattr(os, fname, wrap_exec(getattr(os, fname), argv_i, env_i))

    real_connect, real_connect_ex = socket.socket.connect, socket.socket.connect_ex

    def connect(self, address):
        reason = guard.check_address(self, address)
        if reason:
            guard._refuse(reason)
        return real_connect(self, address)

    def connect_ex(self, address):
        reason = guard.check_address(self, address)
        if reason:
            guard._refuse(reason)
        return real_connect_ex(self, address)

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)

    real_getaddrinfo = socket.getaddrinfo

    def getaddrinfo(host, *a, **kw):
        if isinstance(host, (str, bytes)) and host not in ("localhost", ""):
            name = host.decode() if isinstance(host, bytes) else host
            try:
                ipaddress.ip_address(name.split("%")[0])
            except ValueError:
                guard._refuse(f"DNS lookup of {name!r}: tests may only use loopback")
        return real_getaddrinfo(host, *a, **kw)

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)

    real_os_open = os.open

    def os_open(path, *a, **kw):
        if os.fsdecode(path) == "/dev/uinput":
            guard._refuse("/dev/uinput: tests must not create input devices")
        return real_os_open(path, *a, **kw)

    monkeypatch.setattr(os, "open", os_open)

    from localwhisper import focus as focus_module
    real_helper_init = focus_module.AtspiHelper.__init__

    def helper_init(self, command=None, env=None, *a, **kw):
        # The real helper (command=None) asks libatspi for the owner's windows. It may run in a test only
        # with an explicit environment that cannot reach the live accessibility bus: no display, no
        # XDG_RUNTIME_DIR, and the session and accessibility bus addresses inside the temp directory.
        if command is None:
            e = env or {}
            if (not env or any(k in e for k in ("DISPLAY", "WAYLAND_DISPLAY", "XDG_RUNTIME_DIR"))
                    or not is_private_bus(e.get("DBUS_SESSION_BUS_ADDRESS"))
                    or ("AT_SPI_BUS_ADDRESS" in e and not is_private_bus(e["AT_SPI_BUS_ADDRESS"]))):
                guard._refuse("AT-SPI helper without a dead-bus env: tests must not read the live accessibility "
                              "bus (use a fake focus provider, a fake helper command or tests.conftest.dead_bus_env)")
        return real_helper_init(self, command, env, *a, **kw)

    monkeypatch.setattr(focus_module.AtspiHelper, "__init__", helper_init)

    try:
        import evdev
    except ImportError:
        evdev = None
    if evdev is not None:
        def no_event_io(*_a, **_kw):
            guard._refuse("tests must not read or grab /dev/input event streams")

        for attr in ("read", "read_one", "read_loop", "async_read_loop", "async_read", "grab"):
            monkeypatch.setattr(evdev.InputDevice, attr, no_event_io, raising=False)

        def no_uinput(*_a, **_kw):
            guard._refuse("tests must not create uinput devices")

        monkeypatch.setattr(evdev.UInput, "__init__", no_uinput)

    yield guard
    leaked = list(guard.blocked)
    guard.blocked.clear()
    if leaked:
        pytest.fail("forbidden call attempted during the test: " + "; ".join(leaked), pytrace=False)

