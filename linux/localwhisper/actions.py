"""Action hooks and voice commands (SPEC 9; Mac: M:803-986 and docs/VOICE_COMMANDS.md).

The user's hook file is Python: `LW_HOME/actions.py` (`~/.local-whisper/actions.py`), a module
with optional `before_insert(ctx)`, `actions` (a list) and `after_insert(ctx)`. Elements of
`actions` are a callable (runs unconditionally) or a dict `{"name", "run", "when" | "pattern"}`:
`when(ctx)` decides, or `pattern` is a regular expression applied with `re.search` to
`ctx.text_lower`; with neither the action always runs. The loop stops as soon as `ctx.handled`
is true. `data/actions.example.py` is the shipped example (the port of the Mac example).

The controller's finish step (`Controller.finish_insertion`, SPEC 8.1) takes an object with
`Ctx(text=, lang=, output_mode=, app_name=, app_id=)`, `run_before(ctx)` and `run_after(ctx)`;
`ActionHooks` below is that object, with its collaborators injected:

    hooks = ActionHooks(inserter=inserter, notify=notifier)
    controller = Controller(..., inserter=inserter, hooks=hooks)

The module-level `Ctx`, `load_hooks`, `run_before`, `run_after` and `reload` work on one default
`ActionHooks` (`default()`, filled by `configure(...)`), so the module itself also satisfies that
interface.

Hooks run in a worker thread (a daemon thread per run), so a slow `ctx.run_shell` or a hook
that sleeps never freezes the event loop. `ctx.keystroke` and `ctx.notify` hand their call back
to the event loop and wait for it. The file is reloaded when its modification time (or size)
changes, checked each time hooks run, or by `reload()` (the "Reload Actions" menu item). Every
hook runs under a try: an exception logs `actions: <label> failed: ...` and the dictation goes
on. Transcribed text is data: it reaches a shell command only through stdin, never through the
command string.
"""

import asyncio
import inspect
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import types
from collections.abc import Mapping
from pathlib import Path
from typing import NamedTuple

from . import paths
from .log import log
from .textproc import normalize_text

ACTIONS_NAME = "actions.py"
MODULE_NAME = "local_whisper_user_actions"
RUN_SHELL_TIMEOUT = 30.0             # SPEC 9.2: run_shell gives up after this many seconds
LOOP_CALL_TIMEOUT = 5.0              # how long a worker thread waits for keystroke() or notify() on the loop
KILL_GRACE_SECS = 5.0                # after SIGKILL of a timed-out command


class Failure(tuple):
    """What `append_to_file` returns on failure: `(False, reason)`. It is falsy, so
    `if ctx.append_to_file(...):` is right, and it unpacks as `ok, reason`. Success is `True`."""

    def __new__(cls, reason):
        return super().__new__(cls, (False, reason))

    def __bool__(self):
        return False

    @property
    def reason(self):
        return self[1]


class ShellResult(NamedTuple):
    """`run_shell`: `ok` (exit code 0), `output` (stdout and stderr), `kind` (`exit`, `signal`,
    `timeout`, `invalid command` or `error: ...`) and `rc` (exit code, signal number, 124 after a
    timeout)."""

    ok: bool
    output: str
    kind: str
    rc: int


def _describe(exc, path=None):
    """`ExcName: message`, plus `(file:line)` of the innermost frame inside the user's file."""
    text = f"{exc.__class__.__name__}: {exc}"
    if path is not None and exc.__traceback__ is not None:
        frames = [f for f in traceback.extract_tb(exc.__traceback__) if f.filename == str(path)]
        if frames:
            text += f" ({Path(path).name}:{frames[-1].lineno})"
    return text


def expand_path(path):
    """A leading `~/` means the home directory (`$HOME`, so tests can redirect it); None for a
    value that is not a usable path (M:349-353)."""
    if isinstance(path, os.PathLike):
        path = os.fspath(path)
    if not isinstance(path, str) or path == "":
        return None
    if path.startswith("~/"):
        return (os.environ.get("HOME") or os.path.expanduser("~")) + path[1:]
    return path


# ================================================================ running commands

def _kill_group(proc):
    try:
        os.killpg(proc.pid, signal.SIGKILL)      # start_new_session=True: the group id is the pid
    except (ProcessLookupError, PermissionError):
        proc.kill()


def execute(argv, data, timeout):
    """Run `argv` with `data` on stdin (a temp file) and the combined output in another temp
    file, in its own session, so a timeout kills the command and what it started, and a
    daemonised grandchild cannot keep the call waiting on a pipe. Blocks; returns ShellResult."""
    try:
        with tempfile.TemporaryFile() as stdin, tempfile.TemporaryFile() as out:
            stdin.write(data.encode("utf-8", "replace"))
            stdin.seek(0)
            proc = subprocess.Popen(argv, stdin=stdin, stdout=out, stderr=subprocess.STDOUT,
                                    start_new_session=True, close_fds=True)
            kind = "exit"
            try:
                rc = proc.wait(timeout)
            except subprocess.TimeoutExpired:
                _kill_group(proc)
                try:
                    proc.wait(KILL_GRACE_SECS)
                except subprocess.TimeoutExpired:
                    pass
                kind, rc = "timeout", 124
            out.seek(0)
            output = out.read().decode("utf-8", "replace")
    except (OSError, ValueError) as exc:
        return ShellResult(False, "", f"error: {exc.__class__.__name__}: {exc}", 127)
    if kind == "exit" and rc < 0:
        kind, rc = "signal", -rc
    return ShellResult(kind == "exit" and rc == 0, output, kind, rc)


# ================================================================ launching applications

def _name_key(text):
    """Letters and digits only, case-folded: `Google Chrome`, `google-chrome` and `googlechrome` agree."""
    return re.sub(r"[\W_]+", "", (text or "").casefold())


def _app_names(app):
    """The normalised names an application answers to: (strong, weak). Strong: display name,
    desktop-file id (with and without the reverse-DNS prefix) and executable; weak: the
    generic name and keywords."""
    ident = (app.get_id() or "")
    ident = ident[:-8] if ident.endswith(".desktop") else ident
    executable = os.path.basename(app.get_executable() or "")
    strong = {_name_key(app.get_name()), _name_key(ident), _name_key(ident.rsplit(".", 1)[-1]),
              _name_key(executable)}
    weak = {_name_key(app.get_generic_name())}
    keywords = getattr(app, "get_keywords", lambda: None)() or []
    weak.update(_name_key(k) for k in keywords)
    strong.discard("")
    weak.discard("")
    return strong, weak


def find_app(name, apps):
    """The best installed application for a spoken `name`, or None. `apps` are
    `Gio.DesktopAppInfo`-like objects (`get_id`, `get_name`, `get_executable`,
    `get_generic_name`, `get_keywords`, `should_show`). Rank: an exact strong name, an exact weak
    name, a display name that starts with the query, one that contains it (the last two need at
    least 3 characters); ties go to the shorter name, then the id. Hidden entries are skipped."""
    query = _name_key(name)
    if not query:
        return None
    best, best_key = None, None
    for app in apps:
        try:
            if not app.should_show():
                continue
            strong, weak = _app_names(app)
            display = _name_key(app.get_name())
        except Exception:
            continue
        if query in strong:
            rank = 0
        elif query in weak:
            rank = 1
        elif len(query) >= 3 and display.startswith(query):
            rank = 2
        elif len(query) >= 3 and query in display:
            rank = 3
        else:
            continue
        key = (rank, len(display), app.get_id() or "")
        if best_key is None or key < best_key:
            best, best_key = app, key
    return best


def launch_desktop_app(name):
    """Resolve a `.desktop` entry by name through Gio and launch it (Mac: launchOrFocus). The
    name is only a lookup key: it is never run or passed to anything. Returns whether it started."""
    if not isinstance(name, str) or not name.strip():
        return False
    try:
        import gi
        gi.require_version("Gio", "2.0")
        from gi.repository import Gio
    except (ImportError, ValueError) as exc:
        log(f"actions: launch_app unavailable ({exc.__class__.__name__}: {exc})")
        return False
    app = find_app(name, Gio.AppInfo.get_all())
    if app is None:
        log(f"actions: launch_app: no application named {name!r}")
        return False
    try:
        return bool(app.launch([], None))
    except Exception as exc:
        log(f"actions: launch_app: {app.get_id()} failed to start ({exc.__class__.__name__}: {exc})")
        return False


# ================================================================ the context

class Ctx:
    """The context of one insertion (SPEC 9.1, 9.2). Built by `ActionHooks.Ctx`; `original_text`
    is the text as it was when the context was built, before any hook edit.

    Fields: text, text_lower (always the lower case of `text`), original_text, lang,
    output_mode (`paste`, `type` or `copy`), app_name, app_bundle_id and app_id (the same value:
    the Linux app id, under the Mac name too so ported hooks keep working), insert, inserted,
    handled, timestamp (epoch seconds), iso_time (UTC `%Y-%m-%dT%H:%M:%SZ`).
    """

    def __init__(self, text="", lang=None, output_mode="paste", app_name=None, app_id=None, *,
                 hooks=None, timestamp=None):
        self.text = text
        self.lang = lang
        self.output_mode = output_mode
        self.app_name = app_name
        self.app_id = app_id
        self.insert = True
        self.inserted = False
        self.handled = False
        self.timestamp = int(time.time() if timestamp is None else timestamp)
        self.original_text = text
        self._hooks = hooks
        self._loop = None               # the event loop of the run, set by ActionHooks
        self._cancelled = False         # the dictation was abandoned (emergency stop) while a hook ran

    @property
    def text_lower(self):
        return str(self.text).lower()

    @property
    def app_bundle_id(self):
        return self.app_id

    @property
    def iso_time(self):
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.timestamp))

    @property
    def _h(self):
        return self._hooks if self._hooks is not None else default()

    # ---- text and insertion

    def set_text(self, text):
        """Replace the text (normalised); anything but a string is ignored."""
        if isinstance(text, str):
            self.text = normalize_text(text)

    def disable_insert(self):
        self.insert = False

    def enable_insert(self):
        self.insert = True

    # ---- side effects

    def launch_app(self, name):
        """Start an installed application by name (a `.desktop` entry, found through Gio).
        Returns whether it started; an empty name is False."""
        if not isinstance(name, str) or not name.strip():
            return False
        if self._cancelled:
            return False
        try:
            return bool(self._h.launcher(name))
        except Exception as exc:
            self._problem(f"launch_app failed: {_describe(exc)}")
            return False

    def append_to_file(self, path, line=None):
        """Append `line` (default: the text) and a newline to `path`; a leading `~/` is the home
        directory and parent directories are created. Returns True, or a falsy
        `(False, reason)`."""
        resolved = expand_path(path)
        if not resolved:
            return Failure("invalid path")
        try:
            parent = os.path.dirname(resolved)
            if parent:
                os.makedirs(parent, exist_ok=True)
        except OSError:
            return Failure("mkdir failed")
        try:
            with open(resolved, "a", encoding="utf-8") as f:
                f.write(f"{self.text if line is None else line}\n")
        except OSError:
            return Failure("open failed")
        return True

    def run_shell(self, cmd, input=None):
        """Run a command and wait (30 s at most). A string is run by `/bin/sh -c`; a list is run
        as an argument vector without a shell. `input` (default: `ctx.text`) is the command's
        stdin, through a temp file, so the text is never part of the command line. Returns
        `(ok, output, kind, rc)`."""
        if isinstance(cmd, (list, tuple)):
            argv = [str(a) for a in cmd]
        elif isinstance(cmd, str) and cmd != "":
            argv = ["/bin/sh", "-c", cmd]
        else:
            argv = []
        if not argv or argv[0] == "":
            return ShellResult(False, "", "invalid command", 1)
        if self._cancelled:
            return ShellResult(False, "", "cancelled", 1)
        return execute(argv, str(self.text if input is None else input), self._h.shell_timeout)

    def keystroke(self, mods, key):
        """Send a key chord through the insertion backend, e.g. `ctx.keystroke(["ctrl"], "a")`.
        Returns whether it was sent."""
        if isinstance(mods, str):
            mods = [mods]
        mods = list(mods or [])
        if not all(isinstance(m, str) for m in mods) or not isinstance(key, str) or key == "":
            self._problem("keystroke: needs a list of modifier names and a key name")
            return False
        if self._cancelled:
            return False
        send = getattr(self._h.inserter, "keystroke", None)
        if send is None:
            self._problem("keystroke: the insertion backend cannot send keys")
            return False
        try:
            self._on_loop(send, mods, key)
        except Exception as exc:
            self._problem(f"keystroke failed: {_describe(exc)}")
            return False
        return True

    def notify(self, message):
        """A desktop notification titled `local-whisper`."""
        send = self._h.notify_fn
        if send is None:
            return
        try:
            self._on_loop(send, str(message))
        except Exception as exc:
            self._problem(f"notify failed: {_describe(exc)}")

    def log(self, message):
        """`ctx:log` of a voice command: its text is the author's, often the transcript itself
        (`ctx:log("matched: " .. ctx.text)`), so it stays in the file."""
        log(f"action: {message}", private=True)

    def _problem(self, message):
        """A line of this module about a failed call; it names no dictated text."""
        log(f"action: {message}")

    # ---- the event loop

    def _on_loop(self, fn, *args):
        """Call `fn(*args)` on the daemon's event loop and wait for it. A coroutine result is
        awaited there. Called on the loop thread itself it cannot wait: the call is made at once
        and a coroutine is left running as a task. Without any loop (a context used by hand) the
        call is plain."""
        loop = self._loop
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if loop is None:
            loop = running

        async def call():
            result = fn(*args)
            if inspect.isawaitable(result):
                result = await result
            return result

        if loop is None:
            return asyncio.run(call())
        if running is loop:
            result = fn(*args)
            if inspect.isawaitable(result):
                self._h.keep(loop.create_task(_await(result)))
            return result
        return asyncio.run_coroutine_threadsafe(call(), loop).result(LOOP_CALL_TIMEOUT)


async def _await(awaitable):
    try:
        return await awaitable
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log(f"actions: background call failed: {_describe(exc)}")


# ================================================================ loading and running

class ActionHooks:
    """The loader and runner of the user's hook file, with its collaborators:

    inserter   object with `keystroke(mods, key)` (a coroutine function or plain), what
               `ctx.keystroke` calls; settable later (`hooks.inserter = ...`)
    notify     `notify(text)`, what `ctx.notify` and `reload` call; stored as `notify_fn`
    path       the hook file; default `LW_HOME/actions.py`, resolved at each use
    launcher   `launcher(name) -> bool`; default `launch_desktop_app` (Gio)
    shell_timeout   seconds `ctx.run_shell` waits (30)
    """

    def __init__(self, *, inserter=None, notify=None, path=None, launcher=None, shell_timeout=RUN_SHELL_TIMEOUT):
        self.inserter = inserter
        self.notify_fn = notify
        self._path = Path(path) if path is not None else None
        self.launcher = launcher or launch_desktop_app
        self.shell_timeout = shell_timeout
        self._lock = threading.Lock()
        self._config = None             # the loaded module
        self._stamp = None              # (mtime_ns, size) of the file the state below belongs to
        self._error = None              # the log line of a failed load of that file
        self._background = set()

    @property
    def path(self) -> Path:
        return self._path if self._path is not None else paths.lw_home() / ACTIONS_NAME

    def keep(self, task):
        """Hold a reference to a fire-and-forget task until it ends."""
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    # ---- the controller's interface

    def Ctx(self, **fields):
        """A context bound to this object (what `Controller._make_ctx` calls)."""
        return Ctx(hooks=self, **fields)

    async def run_before(self, ctx):
        """beforeInsert, then the actions list unless `ctx.handled` (SPEC 9.1)."""
        await self._run(ctx, self._before)

    async def run_after(self, ctx):
        """afterInsert; it runs whenever the config is loaded, handled or not."""
        await self._run(ctx, self._after)

    # ---- loading

    def load(self, relog=True):
        """The loaded hook module, or None when there is no file or it failed to load
        (SPEC 9.1). Thread-safe; re-reads the file when its modification time or size changed.
        A load error that was already logged for this version of the file is logged again at
        every call with `relog` (the Mac does at every dictation), without running the file again."""
        with self._lock:
            path = self.path
            try:
                st = path.stat()
            except OSError:
                self._config = self._stamp = self._error = None
                return None
            stamp = (st.st_mtime_ns, st.st_size)
            if stamp == self._stamp:
                if relog and self._config is None and self._error:
                    log(self._error)
                return self._config
            self._config, self._error = self._import(path)
            self._stamp = stamp
            if self._error:
                log(self._error)
            else:
                log(f"actions: loaded {path}")
            return self._config

    @staticmethod
    def _import(path):
        """Compile and execute the file as a fresh module: (module, None) or (None, log line)."""
        try:
            code = compile(path.read_bytes(), str(path), "exec")
        except (OSError, SyntaxError, ValueError) as exc:         # ValueError: a NUL byte, bad encoding
            return None, f"actions: could not load config: {_describe(exc, path)}"
        module = types.ModuleType(MODULE_NAME)
        module.__file__ = str(path)
        sys.modules[MODULE_NAME] = module
        try:
            exec(code, module.__dict__)
        except (Exception, SystemExit) as exc:
            sys.modules.pop(MODULE_NAME, None)
            return None, f"actions: config execution failed: {_describe(exc, path)}"
        listed = getattr(module, "actions", None)
        if listed is not None and not isinstance(listed, (list, tuple)):
            log("actions: config 'actions' must be a list, ignoring it")
        return module, None

    def reload(self, announce=True) -> bool:
        """The "Reload Actions" menu item: forget what was loaded, load again, and say so
        (`Action hooks reloaded` or `No action hook config found`). Returns whether hooks are on."""
        with self._lock:
            self._config = self._stamp = self._error = None
        cfg = self.load()
        if announce and self.notify_fn is not None:
            try:
                self.notify_fn("Action hooks reloaded" if cfg is not None else "No action hook config found")
            except Exception as exc:
                log(f"actions: notify failed: {_describe(exc)}")
        return cfg is not None

    def log_startup(self) -> bool:
        """The start-up line `actions: enabled` or `actions: disabled` (SPEC 13.1)."""
        enabled = self.load() is not None
        log("actions: " + ("enabled" if enabled else "disabled"))
        return enabled

    # ---- running

    async def _run(self, ctx, work):
        if not self.path.is_file():                 # no config: nothing to run, and no thread for it
            with self._lock:
                self._config = self._stamp = self._error = None
            return
        ctx._loop = asyncio.get_running_loop()
        try:
            await self._in_thread(work, ctx)
        except asyncio.CancelledError:
            ctx._cancelled = True                   # the thread cannot be stopped; what it may still do is
            raise

    @staticmethod
    def _in_thread(fn, *args):
        """A future that resolves with `fn(*args)` run in a daemon thread (a runaway hook must
        not hold up the exit of the daemon the way an executor thread would)."""
        loop = asyncio.get_running_loop()
        future = loop.create_future()

        def deliver(setter, value):
            if not future.done():                   # cancelled meanwhile
                setter(value)

        def work():
            try:
                outcome = (future.set_result, fn(*args))
            except BaseException as exc:
                outcome = (future.set_exception, exc)
            try:
                loop.call_soon_threadsafe(deliver, *outcome)
            except RuntimeError:                    # the loop is closed: the daemon is going down
                pass

        threading.Thread(target=work, name="lw-actions", daemon=True).start()
        return future

    def _before(self, ctx):
        cfg = self.load()
        if cfg is None:
            return
        hook = getattr(cfg, "before_insert", None)
        if callable(hook):
            self._safe("before_insert", hook, ctx)
        if not ctx.handled:
            self._run_list(getattr(cfg, "actions", None), ctx)

    def _after(self, ctx):
        cfg = self.load(relog=False)        # `_before` of this dictation has just logged a failure
        if cfg is None:
            return
        hook = getattr(cfg, "after_insert", None)
        if callable(hook):
            self._safe("after_insert", hook, ctx)

    def _safe(self, label, fn, ctx):
        """safeHookCall (M:810): an exception is logged and the dictation goes on. A hook
        written as `async def` is run to its end on a private loop of this thread."""
        try:
            result = fn(ctx)
            if inspect.iscoroutine(result):
                asyncio.run(result)
        except (Exception, SystemExit) as exc:
            log(f"actions: {label} failed: {_describe(exc, self.path)}")

    def _run_list(self, actions, ctx):
        """runActionList (M:926-962)."""
        if not isinstance(actions, (list, tuple)):
            return
        for i, action in enumerate(actions):
            if ctx.handled:
                break
            if callable(action):
                self._safe(f"actions[{i}]", action, ctx)
            elif isinstance(action, Mapping) and callable(action.get("run")):
                name = str(action.get("name") or f"actions[{i}]")
                if self._should_run(name, action, ctx):
                    self._safe(name, action["run"], ctx)

    def _should_run(self, name, action, ctx):
        when, pattern = action.get("when"), action.get("pattern")
        if callable(when):
            try:
                return bool(when(ctx))
            except (Exception, SystemExit) as exc:
                log(f"actions: {name}.when failed: {_describe(exc, self.path)}")
                return False
        if isinstance(pattern, (str, re.Pattern)):
            try:
                return re.search(pattern, ctx.text_lower) is not None
            except re.error as exc:
                log(f"actions: {name}.pattern failed: {exc}")
                return False
        return True


# ================================================================ the default instance

_default = None
_default_lock = threading.Lock()


def default() -> ActionHooks:
    """The instance behind the module-level functions."""
    global _default
    with _default_lock:
        if _default is None:
            _default = ActionHooks()
        return _default


def configure(*, inserter=None, notify=None, path=None, launcher=None, shell_timeout=None) -> ActionHooks:
    """Set the collaborators of the default instance (only the ones given)."""
    hooks = default()
    if inserter is not None:
        hooks.inserter = inserter
    if notify is not None:
        hooks.notify_fn = notify
    if path is not None:
        hooks._path = Path(path)
    if launcher is not None:
        hooks.launcher = launcher
    if shell_timeout is not None:
        hooks.shell_timeout = shell_timeout
    return hooks


def load_hooks():
    """The loaded hook module of the default instance, or None."""
    return default().load()


async def run_before(ctx):
    await default().run_before(ctx)


async def run_after(ctx):
    await default().run_after(ctx)


def reload(announce=True) -> bool:
    """"Reload Actions" on the default instance."""
    return default().reload(announce)
