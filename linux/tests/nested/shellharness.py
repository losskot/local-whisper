"""Nested headless GNOME Shell harness (ARCHITECTURE 9.3), the L4 test layer.

`NestedShell` starts `gnome-shell --headless` through start.sh on its own private D-Bus
session, with its own settings, runtime directory and stand-in system bus. Nothing in this
module talks to the live session: every D-Bus command goes through `NestedShell.gdbus`,
which refuses any address that is not a throwaway `unix:path=/tmp/dbus-*` bus, and teardown
signals only processes whose environment or command line names this shell's scratch directory.

Safety bookkeeping: `live_shells()` snapshots every gnome-shell process on the machine
(pid plus start time) before the nested shell starts. `stop()` returns once nothing that
belongs to the scratch directory is alive, and `assert_live_shell_unchanged()` compares the
snapshot with the present.
"""

import ast
import json
import os
import re
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from tests.nested.rdinject import RefusedBus, require_private_bus

NESTED_DIR = Path(__file__).resolve().parent
LINUX_DIR = NESTED_DIR.parents[1]
START_SH = NESTED_DIR / "start.sh"
PBUS_SH = NESTED_DIR / "pbus.sh"
RDINJECT = NESTED_DIR / "rdinject.py"
TESTWIN_JS = NESTED_DIR / "testwin.js"
WAYLAND_DISPLAY = "nested-wl-0"
HARNESS_EXTENSION = "harness@test"
SAFE_PATH = "/usr/local/bin:/usr/bin:/bin"

SCREEN_SIZE = (1280, 800)


class NestedError(RuntimeError):
    """The nested session did not start, did not stop, or broke an isolation rule."""


# ------------------------------------------------------------------ /proc helpers

def _read(path):
    try:
        with open(path, "rb") as fh:
            return fh.read()
    except OSError:
        return b""


@dataclass(frozen=True)
class Proc:
    pid: int
    start: int      # field 22 of /proc/PID/stat: identifies the process even if the pid is reused
    comm: str
    cmdline: str

    def __str__(self):
        return f"{self.pid} {self.comm}: {self.cmdline[:120]}"


def _stat(pid):
    """(comm, state, starttime) of a live process, None when gone or unreadable."""
    raw = _read(f"/proc/{pid}/stat").decode("utf-8", "replace")
    head, sep, tail = raw.rpartition(")")
    if not sep:
        return None
    fields = tail.split()
    if len(fields) < 20:
        return None
    return head.partition("(")[2], fields[0], int(fields[19])


def _procs():
    for entry in os.listdir("/proc"):
        if entry.isdigit() and int(entry) != os.getpid():
            info = _stat(int(entry))
            if info and info[1] not in ("Z", "X"):
                yield int(entry), info


def _owned_by_me(pid):
    try:
        return os.stat(f"/proc/{pid}").st_uid == os.getuid()
    except OSError:
        return False


def live_shells():
    """Every gnome-shell process of this user as a frozenset of (pid, start time)."""
    return frozenset((pid, info[2]) for pid, info in _procs() if info[0] == "gnome-shell" and _owned_by_me(pid))


def session_shells():
    """The gnome-shell processes of this user that are not nested headless sessions: the live desktop's.
    Another nested session (a second test run at the same time) comes and goes and says nothing about it."""
    def nested(pid):
        return b"--headless" in _read(f"/proc/{pid}/cmdline").split(b"\0")
    return frozenset((pid, info[2]) for pid, info in _procs()
                     if info[0] == "gnome-shell" and _owned_by_me(pid) and not nested(pid))


def processes_of(nr):
    """Processes that belong to the nested session in scratch directory `nr`: their runtime
    directory is `nr/rt` or `nr` appears in their command line (e.g. the stand-in bus)."""
    nr = str(nr)
    marker = f"XDG_RUNTIME_DIR={nr}/rt".encode()
    found = []
    for pid, (comm, _state, start) in _procs():
        cmdline = _read(f"/proc/{pid}/cmdline").replace(b"\0", b" ").decode("utf-8", "replace").strip()
        if marker in _read(f"/proc/{pid}/environ").split(b"\0") or nr in cmdline:
            found.append(Proc(pid, start, comm, cmdline))
    return found


def _signal(proc, sig):
    """Signal a process only if it is still the one that was scanned (same pid and start time)."""
    info = _stat(proc.pid)
    if info and info[2] == proc.start:
        try:
            os.kill(proc.pid, sig)
        except ProcessLookupError:
            pass


# ------------------------------------------------------------------ private bus and commands

def _clean_env(**extra):
    env = {"PATH": SAFE_PATH, "LANG": "C.UTF-8"}
    env.update(extra)
    return env


def parse_gvariant_bool_string(text):
    """Parse the `(true, 'value')` text printed by `gdbus call` for a (bs) reply."""
    m = re.match(r"^\((true|false), (.*)\)\s*$", text.strip(), re.S)
    if not m:
        raise NestedError(f"unexpected gdbus reply: {text!r}")
    return m.group(1) == "true", ast.literal_eval(m.group(2))


class TestWindow:
    """A Gtk4 window (testwin.js) inside the nested session; its log records keys and text."""

    __test__ = False  # not a pytest class

    def __init__(self, proc, log_path):
        self.proc = proc
        self.log_path = Path(log_path)

    def lines(self):
        return self.log_path.read_text().splitlines() if self.log_path.exists() else []

    def wait_for(self, predicate, timeout=10.0):
        """Poll the log until predicate(lines) is truthy; return its value or raise NestedError."""
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            value = predicate(self.lines())
            if value:
                return value
            if self.proc.poll() is not None:
                break
            time.sleep(0.05)
        raise NestedError(f"test window log never satisfied the wait; log so far: {self.lines()}")

    def wait_ready(self, timeout=15.0):
        self.wait_for(lambda ls: "READY" in ls, timeout)
        return self

    def keys(self):
        """[(phase, keyval, keycode)] of the key events seen so far."""
        out = []
        for line in self.lines():
            m = re.match(r"KEY (press|release) keyval=0x([0-9a-f]+) keycode=(\d+)", line)
            if m:
                out.append((m.group(1), int(m.group(2), 16), int(m.group(3))))
        return out

    def text(self):
        """The latest entry text."""
        for line in reversed(self.lines()):
            if line.startswith("TEXT "):
                return json.loads(line[5:])
        return ""


class NestedShell:
    """One nested headless GNOME Shell with its private bus. Use as a context manager or call
    start() and stop().

    extensions       uuids enabled in the nested session (harness@test is always first);
                     the directory of each is looked up in tests/nested/<uuid> then
                     linux/extension/<uuid>, or given in extension_dirs
    extra_env        LW_* variables passed into the shell (for example {"LW_TEST": "1"})
    """

    def __init__(self, extensions=(), extension_dirs=None, extra_env=None, shell_args=(),
                 timeout=120, name="run", keep=False):
        self.extensions = [HARNESS_EXTENSION] + [e for e in extensions if e != HARNESS_EXTENSION]
        self.extension_dirs = {k: Path(v) for k, v in (extension_dirs or {}).items()}
        self.extra_env = dict(extra_env or {})
        bad = [k for k in self.extra_env if not re.fullmatch(r"LW_[A-Z0-9_]+", k)]
        if bad:
            raise NestedError(f"only LW_* variables may enter the nested shell, not {bad}")
        self.shell_args = list(shell_args)
        self.timeout = timeout
        self.name = name
        self.keep = keep or bool(os.environ.get("LW_NESTED_KEEP"))
        self.nr = None
        self.proc = None
        self.live_before = frozenset()
        self.session_before = frozenset()
        self.command_log = []     # argv of every command this harness ran against a bus
        self._clients = []
        self._injector = None     # persistent rdinject.py --serve process
        self._shots = 0
        self._bus = None

    # ---------------------------------------------------------------- paths
    @property
    def rt(self):
        return self.nr / "rt"

    @property
    def wayland_socket(self):
        return self.rt / WAYLAND_DISPLAY

    @property
    def logs(self):
        return self.nr / "logs"

    @property
    def bus_address(self):
        """The private session bus address, from pbus.sh (which refuses non-private buses)."""
        if self._bus is None:
            res = subprocess.run([str(PBUS_SH)], env=_clean_env(NR=str(self.nr)),
                                 capture_output=True, text=True, timeout=10)
            if res.returncode != 0:
                raise NestedError(f"pbus.sh: {res.stderr.strip()}")
            self._bus = require_private_bus(res.stdout.strip())
        return self._bus

    # ---------------------------------------------------------------- lifecycle
    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *exc):
        self.stop()
        return False

    def start(self, ready_timeout=30.0):
        if self.proc is not None:
            raise NestedError("already started")
        self.live_before = live_shells()
        self.session_before = session_shells()
        base = tempfile.gettempdir()
        if len(base) > 40:        # keep NR/rt/nested-wl-0 far below the 107-byte socket path limit
            base = "/tmp"
        self.nr = Path(tempfile.mkdtemp(prefix="lwn-", dir=base))
        try:
            for sub in ("home", "cfg", "data", "cache", "state", "logs", "shots"):
                (self.nr / sub).mkdir()
            (self.nr / "rt").mkdir(mode=0o700)
            self._install_extensions()
            self._configure_settings()
            env = _clean_env(NR=str(self.nr), **self.extra_env)
            if self.extra_env:
                env["NESTED_FORWARD"] = " ".join(self.extra_env)
            with open(self.logs / "start.stderr", "wb") as stderr:
                self.proc = subprocess.Popen([str(START_SH), str(self.timeout), self.name, *self.shell_args],
                                             env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                             stderr=stderr, start_new_session=True)
            self._wait_ready(ready_timeout)
        except BaseException:
            self.stop()
            raise
        return self

    def _install_extensions(self):
        target = self.nr / "data" / "gnome-shell" / "extensions"
        target.mkdir(parents=True)
        for uuid in self.extensions:
            src = self.extension_dirs.get(uuid)
            if src is None:
                src = next((d for d in (NESTED_DIR / uuid, LINUX_DIR / "extension" / uuid) if d.is_dir()), None)
            if src is None or not (Path(src) / "metadata.json").is_file():
                raise NestedError(f"extension {uuid} not found (no metadata.json)")
            (target / uuid).symlink_to(Path(src).resolve())

    def _gsettings_set(self, schema, key, value):
        """Write the nested session's private keyfile database; never the live dconf."""
        env = _clean_env(GSETTINGS_BACKEND="keyfile", XDG_CONFIG_HOME=str(self.nr / "cfg"),
                         XDG_DATA_HOME=str(self.nr / "data"), HOME=str(self.nr / "home"))
        assert env["GSETTINGS_BACKEND"] == "keyfile" and env["XDG_CONFIG_HOME"].startswith(str(self.nr))
        res = subprocess.run(["gsettings", "set", schema, key, value], env=env,
                             capture_output=True, text=True, timeout=15)
        if res.returncode != 0:
            raise NestedError(f"gsettings set {schema} {key}: {res.stderr.strip()}")

    def _configure_settings(self):
        enabled = "[" + ", ".join(f"'{u}'" for u in self.extensions) + "]"
        self._gsettings_set("org.gnome.shell", "enabled-extensions", enabled)
        self._gsettings_set("org.gnome.desktop.session", "idle-delay", "uint32 0")
        self._gsettings_set("org.gnome.desktop.screensaver", "lock-enabled", "false")
        self._gsettings_set("org.gnome.desktop.notifications", "show-banners", "false")  # no unsafe-mode banner in screenshots
        # A virtual pointer is created at (0, 0), which is the hot corner: with the corner on, the first
        # click of a test sometimes opened the Overview (it took the keyboard focus and the click).
        self._gsettings_set("org.gnome.desktop.interface", "enable-hot-corners", "false")

    def _wait_ready(self, timeout):
        """Wait for the Wayland socket, the private bus and unsafe mode (harness extension loaded)."""
        end = time.monotonic() + timeout
        stage = "wayland socket"
        while time.monotonic() < end:
            if self.proc.poll() is not None:
                raise NestedError(f"start.sh exited with {self.proc.returncode} while waiting for the {stage}\n{self.log_tail()}")
            if self.wayland_socket.exists():
                stage = "private bus"
                try:
                    self.bus_address
                except NestedError:
                    time.sleep(0.1)
                    continue
                stage = "unsafe mode (harness extension)"
                try:
                    ok, value = self.eval_js("global.context.unsafe_mode", timeout=5)
                    if ok and value is True:
                        stage = "end of shell start-up and the start-up overview"
                        if self._desktop_settled():
                            return
                except (NestedError, subprocess.SubprocessError):
                    pass
            time.sleep(0.1)
        raise NestedError(f"nested shell not ready after {timeout}s (stuck at: {stage})\n{self.log_tail()}")

    def _desktop_settled(self):
        """True once the shell finished starting and the Overview that GNOME shows at login is
        gone (so windows get focus and screenshots show the plain desktop). Asks the shell to
        hide the Overview while it is visible."""
        ok, state = self.eval_js(
            "(() => { const m = lwHarness.Main; "
            "if (m.layoutManager._startingUp) return 'starting'; "
            "if (m.overview.visible || m.overview.animationInProgress) { m.overview.hide(); return 'overview'; } "
            "return 'ready'; })()")
        return ok and state == "ready"

    def stop(self, grace=8.0):
        """Terminate the clients, the shell and everything else that belongs to this scratch
        directory; raise NestedError when something survives."""
        if self.nr is None:
            return
        self._close_injector()
        for client in self._clients:
            if client.poll() is None:
                client.terminate()
        for client in self._clients:
            try:
                client.wait(timeout=3)
            except subprocess.TimeoutExpired:
                client.kill()
                client.wait()
        self._clients.clear()
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()      # `timeout` forwards SIGTERM to its whole process group
            try:
                self.proc.wait(timeout=grace)
            except subprocess.TimeoutExpired:
                pass
        end = time.monotonic() + grace
        while processes_of(self.nr) and time.monotonic() < end:
            time.sleep(0.1)
        for sig, wait in ((signal.SIGTERM, 3.0), (signal.SIGKILL, 3.0)):
            left = processes_of(self.nr)
            if not left:
                break
            for proc in left:
                _signal(proc, sig)
            end = time.monotonic() + wait
            while processes_of(self.nr) and time.monotonic() < end:
                time.sleep(0.1)
        if self.proc is not None:
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        left = processes_of(self.nr)
        nr = self.nr
        self._bus = None
        if left:
            raise NestedError("processes survived the teardown: " + "; ".join(map(str, left)))
        self._unmount_leftovers(nr)
        if not self.keep:
            shutil.rmtree(nr, ignore_errors=True)
        self.nr = None

    @staticmethod
    def _unmount_leftovers(nr):
        """gvfsd-fuse can leave a stale mount below NR/rt; unmount only paths under NR."""
        for line in _read("/proc/self/mountinfo").decode("utf-8", "replace").splitlines():
            parts = line.split()
            if len(parts) > 4 and parts[4].startswith(str(nr) + "/"):
                subprocess.run(["fusermount3", "-u", "-z", parts[4]], capture_output=True, timeout=10)

    def log_tail(self, lines=15):
        chunks = []
        for f in sorted(self.logs.glob("*.err")) + sorted(self.logs.glob("*.stderr")):
            text = f.read_text(errors="replace").splitlines()[-lines:]
            chunks.append(f"--- {f.name}\n" + "\n".join(text))
        return "\n".join(chunks)

    def assert_live_shell_unchanged(self):
        """The gnome-shell processes of the desktop session that existed before start are the ones that
        exist now. A nested headless shell of another test run is not part of the comparison."""
        now = session_shells() - {(p.pid, p.start) for p in (processes_of(self.nr) if self.nr else [])}
        if now != self.session_before:
            raise NestedError(f"live gnome-shell changed: before {sorted(self.session_before)}, after {sorted(now)}")

    # ---------------------------------------------------------------- D-Bus on the private bus
    def gdbus(self, dest, path, method, *args, timeout=20):
        """`gdbus call` on the private bus; returns stdout. Refuses any non-private address."""
        address = require_private_bus(self.bus_address)
        argv = ["gdbus", "call", "--address", address, "--dest", dest, "--object-path", path,
                "--method", method, *map(str, args)]
        self.command_log.append(argv)
        res = subprocess.run(argv, env=_clean_env(), capture_output=True, text=True, timeout=timeout)
        if res.returncode != 0:
            raise NestedError(f"{method} failed: {res.stderr.strip() or res.stdout.strip()}")
        return res.stdout

    def eval_js(self, code, timeout=20):
        """Evaluate a JavaScript expression in the nested shell (needs the harness extension).
        Returns (ok, result); the shell reports the result as JSON, which is decoded here
        (`undefined` becomes None). On failure the result is the error text."""
        ok, raw = parse_gvariant_bool_string(
            self.gdbus("org.gnome.Shell", "/org/gnome/Shell", "org.gnome.Shell.Eval", code, timeout=timeout))
        if not ok:
            return False, raw
        try:
            return True, json.loads(raw) if raw else None
        except ValueError:
            return True, raw

    def screenshot(self, name=None):
        """Full-screen PNG of the nested session; returns its path under the scratch directory."""
        self._shots += 1
        out = self.nr / "shots" / (name or f"shot{self._shots}.png")
        reply = self.gdbus("org.gnome.Shell.Screenshot", "/org/gnome/Shell/Screenshot",
                           "org.gnome.Shell.Screenshot.Screenshot", "false", "false", str(out))
        ok, path = parse_gvariant_bool_string(reply)
        if not ok or not Path(path).is_file():
            raise NestedError(f"screenshot failed: {reply.strip()}")
        return Path(path)

    # ---------------------------------------------------------------- clients and input
    def client_env(self):
        """Environment for a client program that must connect to the nested session only."""
        return _clean_env(HOME=str(self.nr / "home"), XDG_RUNTIME_DIR=str(self.rt),
                          XDG_CONFIG_HOME=str(self.nr / "cfg"), XDG_DATA_HOME=str(self.nr / "data"),
                          XDG_CACHE_HOME=str(self.nr / "cache"), XDG_STATE_HOME=str(self.nr / "state"),
                          WAYLAND_DISPLAY=WAYLAND_DISPLAY, GDK_BACKEND="wayland", NO_AT_BRIDGE="1",
                          DBUS_SESSION_BUS_ADDRESS=self.bus_address, GSETTINGS_BACKEND="keyfile",
                          XDG_SESSION_TYPE="wayland")

    def spawn(self, argv, **kw):
        """Start a client inside the nested session; it is terminated by stop()."""
        if not self.wayland_socket.exists():
            raise NestedError("nested Wayland socket is missing")
        kw.setdefault("stdin", subprocess.DEVNULL)
        proc = subprocess.Popen(argv, env=self.client_env(), start_new_session=True, **kw)
        self._clients.append(proc)
        return proc

    def start_testwin(self, ready_timeout=15.0):
        """Open the Gtk4 test window and wait until it logged READY."""
        log = self.nr / "logs" / f"testwin{len(self._clients)}.log"
        log.write_text("")
        proc = self.spawn(["gjs", "-m", str(TESTWIN_JS), str(log)],
                          stdout=open(self.logs / "testwin.out", "ab"), stderr=subprocess.STDOUT)
        return TestWindow(proc, log).wait_ready(ready_timeout)

    def _ensure_injector(self):
        """The persistent RemoteDesktop session (rdinject.py --serve) on the private bus. It
        stays open between calls so the virtual keyboard stays attached to the nested seat."""
        if self._injector is None or self._injector.poll() is not None:
            argv = [sys.executable, str(RDINJECT), "--address", require_private_bus(self.bus_address), "--serve"]
            self.command_log.append(argv)
            self._injector = subprocess.Popen(argv, env=self.client_env(), stdin=subprocess.PIPE,
                                              stdout=subprocess.PIPE, bufsize=0, start_new_session=True)
            self._clients.append(self._injector)
            self._injector_reply(30)    # "ready"
        return self._injector

    def _injector_reply(self, timeout):
        proc, buf, end = self._injector, b"", time.monotonic() + timeout
        while not buf.endswith(b"\n"):
            left = end - time.monotonic()
            if left <= 0 or not select.select([proc.stdout], [], [], left)[0]:
                raise NestedError("rdinject.py did not answer in time")
            chunk = os.read(proc.stdout.fileno(), 4096)
            if not chunk:
                raise NestedError("rdinject.py exited unexpectedly")
            buf += chunk
        return buf.decode().strip()

    def _close_injector(self):
        proc, self._injector = self._injector, None
        if proc is not None and proc.poll() is None:
            try:
                proc.stdin.write(b"quit\n")
                proc.stdin.close()
                proc.wait(timeout=5)
            except (OSError, subprocess.TimeoutExpired):
                pass

    def inject_keys(self, *tokens, timeout=30):
        """Press evdev keys in the nested session through rdinject.py. Tokens as on its command
        line: `97` taps a key, `97:down` / `97:up` hold and release, `sleep:200` waits (ms)."""
        proc = self._ensure_injector()
        line = " ".join(map(str, tokens))
        self.command_log.append(["rdinject-serve", line])
        proc.stdin.write(line.encode() + b"\n")
        reply = self._injector_reply(timeout)
        if reply != "ok":
            raise NestedError(f"rdinject failed: {reply}")


# ------------------------------------------------------------------ PNG pixel sampling (PIL)

def load_png(path):
    from PIL import Image
    img = Image.open(path)
    img.load()
    return img.convert("RGB")


def png_size(path):
    return load_png(path).size


def sample_pixels(path, points):
    """[(r, g, b)] at the given (x, y) points of a PNG."""
    img = load_png(path)
    return [img.getpixel(p) for p in points]


def region_colors(path, box):
    """Set of distinct (r, g, b) in the box (left, top, right, bottom), right and bottom excluded."""
    img = load_png(path).crop(box)
    return set(getattr(img, "get_flattened_data", img.getdata)())


def distinct_colors(path, step=4):
    """Distinct colours on a sparse grid of the whole image (cheap 'not one flat colour' check)."""
    img = load_png(path)
    return {img.getpixel((x, y)) for x in range(0, img.width, step) for y in range(0, img.height, step)}


__all__ = ["NestedShell", "NestedError", "RefusedBus", "TestWindow", "live_shells", "session_shells", "processes_of",
           "load_png", "png_size", "sample_pixels", "region_colors", "distinct_colors", "SCREEN_SIZE"]
