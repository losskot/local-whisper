"""The daemon (`python -m localwhisper`, ARCHITECTURE 4 and 5, SPEC 13): one asyncio process that
owns the hotkey, the recording state machine, the pipeline, the insertion and the UI socket.

Wiring (each collaborator is built here and handed to the next, none is looked up globally):

    evdev keyboards -> hotkey.EvdevReader -> Controller.press / release
    Controller -> RecorderProcess (recorder.py), PipelineManager (providers chain), InserterSwitch
                  (insert.Inserter or the in-memory sink), ActionHooks, SoundPlayer, Notifier
    Controller.ui = DaemonUi (the overlay model) -> UiServer.broadcast -> every client
    UiServer requests -> Daemon handlers (state, settings, menu, overlay clicks, feed, ...)
    UiFocus fetches from FocusCache, which polls the focus-capable client (see there)

Start-up order (SPEC 13.1): create the directories (the archive among them) and take the single
instance lock, write a default api.json when there is none, build the controller (which moves a
leftover scratch directory into the archive), load the recent dictations and the action hooks
(`actions: enabled|disabled`), open the UI socket, start the sleep detector and the hotkey, log
`loaded (trigger=..., lang=..., output=..., model=..., mic=...)` and post the Loaded notification.
Shutdown (SPEC 13.2): stop the hotkey, cancel the timers, terminate the recorder and wait until it
is gone, close the clients, remove the socket and release the lock. SIGTERM, SIGINT and SIGHUP
all do that and the exit code is 0.

Single instance: an exclusive `flock` on `daemon.lock` in the socket directory, held for the life
of the process. A second daemon exits with status 75 (`systemd/local-whisper.service` does not
restart that). A socket file left by a crashed daemon is replaced.

Options: `--test-hooks` enables the requests `feed` and `inject` (ARCHITECTURE 9.1) and keeps the
daemon away from the desktop: the default inserter is the in-memory sink, sounds are only
recorded, notifications go to UI clients with the `notify` capability and nowhere else, and focus
comes from the UI client only (no AT-SPI). `--inserter real` brings the real insertion back for a
nested-session test. `--no-hotkey` does not read `/dev/input`.

Protocol methods served (ARCHITECTURE 5 plus what T11 needs): `ping`, `state.get`, `settings.get`,
`settings.set`, `settings.cycle`, `menu.open`, `menu.click`, `overlay.click`, `emergency_stop`,
`last_insert`, `wake.trigger`, and with `--test-hooks` `feed` and `inject`. Events pushed: `state`, `overlay`,
`menu`, `notify`. The menu model and the click handling are `menu.py`; the daemon pushes a `menu`
event on a change of the icon, after every setting change and menu click that wrote a file, when a
dictation is added to the recent list, and on every `menu.open` (which also answers with the model). Requests made to clients: `focus.get` (polled), `clipboard.set`, `keys.send`,
`text.type` (the shell insertion backend).

Voice trigger (optional, SPEC 12, `wake.py`): the daemon supervises the listener pipeline (the recorder
in raw mode piped into `wake_listener` of the venv `~/.local-whisper/wake-venv`) from the menu item
`Voice trigger`, gates it on mains power and a lit screen, and serves the request `wake.trigger` that
the listener calls to start a dictation like a key press. The listener is stopped first at shutdown.
Under `--test-hooks` the real pipeline is never started (the microphone is the owner's).

Fallback UI: when no `shell` client is connected 10 s after start (or after the last one left),
`FallbackUi` starts `python3 -m ui_gtk3` (the GTK3 tray and overlay client) and ends it when a
`shell` client connects or the daemon stops. `--fallback-ui off` disables it; it is off under
`--test-hooks` unless `--fallback-ui on` says otherwise.
"""

import argparse
import asyncio
import contextlib
import dataclasses
import fcntl
import inspect
import os
import signal
import subprocess
import sys
import threading
import time
import types
from collections import deque
from dataclasses import dataclass
from typing import Optional

from . import __version__, config, hotkey, paths, recent
from .actions import ActionHooks
from .cli import FeedError, drive_dictation, feed_result, override_backend_factory, recording_factory
from .controller import IDLE, Controller, MemoryInserter, Timings, default_recorder_factory
from .focus import FocusChain, UiFocus, default_focus, signature_text
from .insert import Inserter
from .log import log
from .menu import Menu, MenuError
from .notify import TITLE, Notifier
from .overlay_model import OverlayModel
from .sounds import SoundPlayer
from .uiserver import PROTO, UiRequestFailed, UiServer
from .wake import WakeSupervisor, WakeUnavailable

EX_TEMPFAIL = 75                    # "already running": the unit does not restart on it
LOCK_NAME = "daemon.lock"
RECORDER_EXIT_SECS = 4.0            # how long shutdown waits for the recorder to be gone
FEED_WARMUP_SECS = 5.0              # a `file:` recorder needs a moment to start: one warm-up attempt, not ten
FALLBACK_UI_DELAY_SECS = 10.0        # no Shell extension this long after start: the GTK fallback UI is started
HISTORY = 100                       # notifications and sounds remembered for `feed` and debugging

SETTINGS_READ = {
    "lang": config.get_lang,
    "model": config.get_model_name,
    "output": config.get_output_mode,
    "enter": lambda: "on" if config.get_enter_mode() else "off",
    "mic": lambda: config.get_mic() or "",
    "trigger": config.get_trigger_spec,
}


def _no_listener(word, device):
    """`WakeSupervisor` commands under `--test-hooks`: the real listener opens the microphone."""
    raise WakeUnavailable("disabled under --test-hooks")


async def _no_screen_probe():
    return None


class AlreadyRunning(Exception):
    """Another daemon holds the lock."""


@dataclass
class Options:
    test_hooks: bool = False
    hotkey: bool = True
    inserter: Optional[str] = None          # "real" or "memory"; None: memory under --test-hooks, else real
    fallback_ui: bool = False               # start the GTK fallback UI (`main` turns it on; off for in-process daemons)

    def inserter_kind(self) -> str:
        return self.inserter or ("memory" if self.test_hooks else "real")


# ================================================================ pieces

def acquire_lock(path):
    """The single-instance lock: an exclusive `flock` on `path`, held until the returned file
    descriptor is closed (the process ends). Raises AlreadyRunning."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        raise AlreadyRunning(str(path)) from None
    os.ftruncate(fd, 0)
    os.write(fd, f"{os.getpid()}\n".encode())
    return fd


class InserterSwitch:
    """What the controller and the action hooks hold as `inserter`: the real `insert.Inserter` or
    the in-memory sink, switchable at run time (`inject`). It remembers the last successful
    insertion for `last_insert`, and gives the controller a `clipboard(text)` rescue that works
    for both targets. Every other attribute (`press_enter`, `keystroke`, `copy`) is the target's."""

    def __init__(self, target, rescue):
        self.target = target
        self.last = None                    # {"text", "mode", "time"}
        self._rescue = rescue

    async def insert(self, text, mode="paste", app=None):
        result = self.target.insert(text, mode, app)
        if inspect.isawaitable(result):
            result = await result
        self.last = {"text": text, "mode": mode, "time": time.time()}
        return result

    def clipboard(self, text):
        fn = getattr(self.target, "clipboard", None)
        if fn is None:
            self._rescue(text)
        else:
            fn(text)

    def __getattr__(self, name):
        return getattr(self.__dict__["target"], name)


class FocusCache:
    """`fetch()` for `focus.UiFocus`. The controller asks for the focus on the event loop thread
    and must not wait for the client, so the daemon keeps the last `focus.get` answer of the
    focus-capable client and refreshes it by polling: every `active_secs` while a dictation is
    under way or the trigger is held, else every `idle_secs`. An answer older than `max_age`, or
    no client with the capability, gives None (the provider chain then falls to AT-SPI). The
    value is therefore at most one poll interval plus a round trip old: 0.1 s from the key press
    to the end of the insertion, which is where the focus signature of SPEC 8.3 is compared."""

    def __init__(self, server, *, is_active=lambda: False, active_secs=0.1, idle_secs=0.5, max_age=2.0,
                 clock=time.monotonic):
        self.server = server
        self.is_active = is_active
        self.active_secs = active_secs
        self.idle_secs = idle_secs
        self.max_age = max_age
        self._clock = clock
        self._value = None
        self._stamp = None
        self._wake = asyncio.Event()
        self._warned = False

    def fetch(self):
        if self.server.client_with("focus") is None or self._stamp is None:
            return None
        return self._value if self._clock() - self._stamp <= self.max_age else None

    def kick(self):
        """Poll now (a focus-capable client just connected)."""
        self._wake.set()

    async def refresh(self):
        client = self.server.client_with("focus")
        if client is None or config.get_focus_check() == "off":
            return
        try:
            self._value = await client.request("focus.get", {})
            self._stamp = self._clock()
            self._warned = False
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if not self._warned:
                self._warned = True
                log(f"focus: the UI client did not answer focus.get ({exc.__class__.__name__}: {exc})")

    async def run(self):
        while True:
            self._wake.clear()
            await self.refresh()
            delay = self.active_secs if self.is_active() else self.idle_secs
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), delay)


class FallbackUi:
    """Starts the GTK3 fallback UI (`linux/ui_gtk3`, PLAN T17) when no Shell extension is
    connected `delay` seconds after the daemon started, or after the last one left, and ends it
    when an extension connects, so the two never draw two overlays. Nothing starts while a `gtk`
    client is already connected (one started by hand). A process that exits is only logged, not
    restarted: a desktop with no X display would otherwise be retried for ever. `spawn(argv, env,
    cwd)` returns a Popen-like object; tests replace it."""

    LINUX_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    def __init__(self, server, *, delay=FALLBACK_UI_DELAY_SECS, spawn=None, enabled=True):
        self.server = server
        self.delay = delay
        self.enabled = enabled
        self._spawn = spawn or self._popen
        self._timer = None
        self._stopped = False
        self.proc = None

    @staticmethod
    def _popen(argv, env, cwd):
        return subprocess.Popen(argv, env=env, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, close_fds=True)

    def start(self):
        self._arm()

    def stop(self):
        self._stopped = True
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        self._end_child()

    def client_connected(self, client):
        if client.kind == "shell":
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
            if self.proc is not None and self.proc.poll() is None:
                log("ui: a Shell extension connected - stopping the GTK fallback UI")
            self._end_child()

    def client_closed(self, client):
        if client.kind == "shell":
            self._arm()

    def _arm(self):
        if self.enabled and not self._stopped and self._timer is None:
            self._timer = asyncio.get_running_loop().call_later(self.delay, self._fire)

    def _fire(self):
        self._timer = None
        if any(c.kind in ("shell", "gtk") for c in self.server.clients):
            return
        if self.proc is not None and self.proc.poll() is None:
            return
        env = dict(os.environ)
        env["PYTHONPATH"] = self.LINUX_DIR + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        try:
            self.proc = self._spawn([sys.executable, "-m", "ui_gtk3"], env, self.LINUX_DIR)
        except OSError as exc:
            log(f"ui: could not start the GTK fallback UI ({exc.__class__.__name__}: {exc})")
            return
        log(f"ui: no Shell extension after {self.delay:g} s - started the GTK fallback UI (pid {self.proc.pid})")
        threading.Thread(target=self._reap, args=(self.proc,), daemon=True, name="lw-gtk-reap").start()

    @staticmethod
    def _reap(proc):
        try:
            log(f"ui: the GTK fallback UI exited (status {proc.wait()})")
        except Exception:                       # a fake without wait(): nothing to reap
            pass

    def _end_child(self):
        proc, self.proc = self.proc, None
        if proc is not None and proc.poll() is None:
            proc.terminate()


class DaemonUi(OverlayModel):
    """The overlay model of the controller, plus the pushes that depend on its events: the
    `state` event on a phase or lock change and the `menu` event when its icon changes or a
    dictation joins the recent list."""

    def __init__(self, daemon):
        super().__init__(emit=daemon.emit_overlay)
        self._daemon = daemon

    def phase(self, name):
        super().phase(name)
        self._daemon.phase_changed()

    def lock_changed(self, locked):
        super().lock_changed(locked)
        self._daemon.push_state()

    def recent_changed(self):
        self._daemon.push_menu()


# ================================================================ the daemon

class Daemon:
    """`start()`, then `stop()`; `serve()` is both around a stop signal. The injectable parts
    (`recorder_factory`, `hotkey_factory(controller, tracker)`, `focus`, `timings`, `spawn` for
    sounds and notifications, `runner` for the insertion commands, `socket_path`, `wake_options` for the
    voice trigger) are what the tests replace; the defaults are the real ones."""

    def __init__(self, options=None, *, recorder_factory=None, hotkey_factory=None, focus=None, timings=None,
                 spawn=None, runner=None, socket_path=None, focus_active_secs=0.1, focus_idle_secs=0.5,
                 fallback_delay=FALLBACK_UI_DELAY_SECS, fallback_spawn=None, wake_options=None):
        self.options = options or Options()
        self._recorder_factory = recorder_factory
        self._hotkey_factory = hotkey_factory
        self._focus = focus
        self._timings = timings
        self._spawn = spawn
        self._runner = runner
        self._socket_path = socket_path
        self._focus_secs = (focus_active_secs, focus_idle_secs)
        self._fallback = (fallback_delay, fallback_spawn)
        self._wake_options = dict(wake_options or {})      # WakeSupervisor keywords (tests: commands, probes, timings)
        self.fallback = None
        self.wake = None
        self.focus_provider = None
        self.server = None
        self.controller = None
        self.ui = None
        self.hooks = None
        self.menu = None
        self.inserter = None            # the InserterSwitch
        self.memory = None              # the in-memory sink
        self.real_inserter = None
        self.tracker = None
        self.spec = None
        self.reader = None
        self.focus_cache = None
        self.notifications = deque(maxlen=HISTORY)     # {"title", "text"}
        self.sounds = deque(maxlen=HISTORY)
        self.clipboard_log = []                        # rescued transcripts when the sink has no clipboard
        self.started = False
        self._lock_fd = None
        self._poll_task = None
        self._notifier = None
        self._player = None
        self._last_state = None
        self._last_icon = None
        self._feeding = False
        self._feed_overlay = None          # while a feed runs: what the overlay showed, the sounds, the notifications
        self._feed_sounds = None
        self._feed_notes = None
        self._stopped = False

    # ------------------------------------------------------------ start and stop

    async def start(self):
        if self.started:
            raise RuntimeError("the daemon is already started")
        paths.ensure_dirs()
        self._lock_fd = self._take_lock()
        try:
            await self._start()
        except BaseException:
            await self._teardown()
            raise
        self.started = True

    def _take_lock(self):
        try:
            return acquire_lock(paths.socket_dir() / LOCK_NAME)
        except AlreadyRunning:
            log("daemon: another daemon is already running - exiting")
            raise

    async def _start(self):
        opts = self.options
        log(f"daemon: starting local-whisper {__version__} (pid {os.getpid()}"
            f"{', test hooks on' if opts.test_hooks else ''})")
        try:
            if config.ensure_api_json():
                log("api: wrote the default api.json")
        except OSError as exc:
            log(f"api: could not write api.json ({exc.__class__.__name__})")

        self.server = UiServer(self._socket_path, snapshot=self.snapshot, on_hello=self._on_hello,
                               on_close=self._on_close, version=__version__)
        self._register_handlers()
        self._notifier = Notifier(ui_send=self.server.notify, **({"spawn": self._spawn} if self._spawn else {}))
        self._player = SoundPlayer(**({"spawn": self._spawn} if self._spawn else {}))

        self.memory = MemoryInserter()
        extra = {"runner": self._runner} if self._runner else {}
        self.real_inserter = Inserter(self.server, notify=self.notify, **extra)
        self.inserter = InserterSwitch(self.memory if opts.inserter_kind() == "memory" else self.real_inserter,
                                       self.clipboard_log.append)
        self.hooks = ActionHooks(inserter=self.inserter, notify=self.notify)
        wake_options = dict(self._wake_options)
        if opts.test_hooks:
            wake_options.setdefault("commands", _no_listener)
            wake_options.setdefault("screen_probe", _no_screen_probe)
        self.wake = WakeSupervisor(controller=lambda: self.controller, play_sound=self.play_sound,
                                   on_change=self._wake_changed, socket_path=lambda: self.server.path,
                                   **wake_options)
        self.menu = Menu(is_recording=lambda: bool(self.controller and self.controller.is_recording),
                         paste=self._paste_recent, notify=self.notify, emergency_stop=lambda: self.controller.emergency_stop(),
                         reload_actions=self.hooks.reload, wake=self.wake)

        self.spec, rejected = hotkey.load_spec_checked()
        if rejected is not None:
            # The Mac posts this and stops (M:156); a daemon that cannot take a key press is no use
            # to anybody, so here it says the same and carries on with the default trigger.
            text = f"ERROR: Invalid TRIGGER_KEY: {rejected}"
            log(f"trigger: {text} - using {self.spec.label}")
            self.notify(text)
        self.tracker = hotkey.HoldTracker(self.spec, config.load_api_config().get(
            "chord_guard_ms", hotkey.DEFAULT_CHORD_GUARD_MS))
        self.ui = DaemonUi(self)
        active_secs, idle_secs = self._focus_secs
        self.focus_cache = FocusCache(self.server, is_active=self._focus_active, active_secs=active_secs,
                                      idle_secs=idle_secs)
        if self._focus is not None:
            focus = self._focus
        elif opts.test_hooks:
            focus = FocusChain(UiFocus(self.focus_cache.fetch))      # never the live accessibility bus
        else:
            focus = default_focus(self.focus_cache.fetch)
        self.focus_provider = focus
        self.controller = Controller(
            recorder_factory=self._recorder_factory or default_recorder_factory(), ui=self.ui, focus=focus,
            play_sound=self.play_sound, notify=self.notify, clipboard=self.inserter.clipboard,
            inserter=self.inserter, hooks=self.hooks, trigger_held=self.tracker.trigger_held,
            timings=self._timings)

        recent.load()
        actions_on = self.hooks.log_startup()
        await self.server.start()
        delay, spawn = self._fallback
        self.fallback = FallbackUi(self.server, delay=delay, spawn=spawn, enabled=opts.fallback_ui)
        self.fallback.start()
        self._poll_task = asyncio.ensure_future(self.focus_cache.run())
        self.controller.start()
        if opts.hotkey:
            factory = self._hotkey_factory or (lambda ctl, tracker: hotkey.EvdevReader.for_controller(ctl, tracker))
            self.reader = factory(self.controller, self.tracker)
            if hotkey.evdev is None and self._hotkey_factory is None:
                log("hotkey: python-evdev is not installed - hold-to-talk is off")
            self.reader.start()
        else:
            log("hotkey: disabled by --no-hotkey")

        log(f"loaded (trigger={self.spec}, lang={config.get_lang()}, output={config.get_output_mode()}, "
            f"model={config.get_model_name()}, mic={config.get_mic_label()})")
        self.notify(self.loaded_text(actions_on))
        self._last_icon = self.menu.icon()
        self._push_state()
        self.wake.attach()
        if config.get_wake_enabled():
            self.wake.start("enabled at load")

    def loaded_text(self, actions_on) -> str:
        """The start-up notification (SPEC 11.3, M:2856)."""
        enter = "⏎" if config.get_enter_mode() else ""
        flag = " +actions" if actions_on else ""
        return (f"Loaded ({config.get_lang().upper()} / {config.get_output_mode().upper()}{enter} / "
                f"{config.get_model_name()}{flag}) - hold {self.spec.label}")

    @staticmethod
    def _loop_error(_loop, context):
        log(f"daemon: unhandled error in the event loop: {context.get('message')} {context.get('exception')!r}")

    async def stop(self):
        """Shutdown (SPEC 13.2). Safe to call twice."""
        if self._stopped:
            return
        self._stopped = True
        log("daemon: shutting down")
        await self._teardown()
        log("daemon: stopped")

    async def _teardown(self):
        if self.wake is not None:
            await self.wake.shutdown()              # SPEC 13.2: the listener first, it holds the microphone
        if self.fallback is not None:
            self.fallback.stop()
        if self.reader is not None:
            self.reader.stop()
        if self._poll_task is not None:
            self._poll_task.cancel()
            await asyncio.gather(self._poll_task, return_exceptions=True)
            self._poll_task = None
        ctl = self.controller
        if ctl is not None:
            rec = ctl.recorder
            ctl.shutdown()
            pending = list(ctl._tasks)                     # a recorder still being started is terminated when it appears
            if pending:
                await asyncio.wait(pending, timeout=RECORDER_EXIT_SECS)
            if rec is not None:
                try:
                    await asyncio.wait_for(rec.wait(), RECORDER_EXIT_SECS)
                except TimeoutError:
                    log("daemon: the recorder did not exit in time")
        self._close_focus()
        if self.menu is not None:
            self.menu.shutdown()
        if self.ui is not None:
            self.ui.shutdown()
        if self.server is not None:
            await self.server.stop()
        if self._lock_fd is not None:
            os.close(self._lock_fd)
            self._lock_fd = None

    def _close_focus(self):
        """End what the focus provider holds: the AT-SPI helper is a child process and must not
        outlive the daemon."""
        provider, self.focus_provider = self.focus_provider, None
        close = getattr(provider, "close", None)
        if close is None:
            return
        try:
            close()
        except Exception as exc:
            log(f"daemon: closing the focus provider failed ({exc.__class__.__name__}: {exc})")

    async def serve(self):
        """Run until SIGTERM, SIGINT or SIGHUP, then shut down."""
        loop = asyncio.get_running_loop()
        stop = asyncio.Event()

        def handler(sig):
            log(f"daemon: received {signal.Signals(sig).name}")
            stop.set()

        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            loop.add_signal_handler(sig, handler, sig)
        loop.set_exception_handler(self._loop_error)
        try:
            await self.start()
            await stop.wait()
        finally:
            for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
                loop.remove_signal_handler(sig)
            if self.started:
                await self.stop()

    # ------------------------------------------------------------ notifications and sounds

    def notify(self, text, title=TITLE):
        """`notify(text)` of the controller. Under `--test-hooks` it only reaches UI clients that
        announced `notify` and is remembered; otherwise a client with the capability or `notify-send`."""
        self.notifications.append({"title": title, "text": str(text)})
        if self._feed_notes is not None:
            self._feed_notes.append(str(text))
        if self.options.test_hooks:
            self.server.notify(title, text)
        else:
            self._notifier(text, title)

    def play_sound(self, name, volume=None):
        """`play_sound(name, volume)` of the controller; only recorded under `--test-hooks`."""
        self.sounds.append(name)
        if self._feed_sounds is not None:
            self._feed_sounds.append(name)
        if not self.options.test_hooks:
            self._player(name, volume)

    # ------------------------------------------------------------ events towards the clients

    def state_event(self) -> dict:
        s = self.controller.state()
        return {"t": "state", "recording": s["recording"], "warming": s["warming"], "locked": s["locked"],
                "jobs": s["jobs"], "phase": s["phase"], "trigger_label": self.spec.label}

    def menu_model(self) -> dict:
        """The menu of SPEC 11.2 (`menu.py` describes the shape)."""
        return self.menu.build()

    def menu_event(self, model=None) -> dict:
        return {"t": "menu", **(model if model is not None else self.menu_model())}

    def snapshot(self) -> list:
        """What a client gets right after its hello."""
        return [self.ui.snapshot(), self.menu_event(), self.state_event()]

    def emit_overlay(self, snap):
        self.server.broadcast(snap)
        shown = self._feed_overlay
        if shown is not None and snap["visible"] and (not shown or shown[-1] != snap["text"]):
            shown.append(snap["text"])

    def _push_state(self):
        event = self.state_event()
        if event != self._last_state:
            self._last_state = event
            self.server.broadcast(event)

    push_state = _push_state

    def push_menu(self, model=None):
        event = self.menu_event(model)
        self._last_icon = event["icon"]
        self.server.broadcast(event)

    def phase_changed(self):
        self._push_state()
        if self.controller is not None and self.menu is not None and self.menu.icon() != self._last_icon:
            self.push_menu()

    def _on_hello(self, client):
        if self.fallback is not None:
            self.fallback.client_connected(client)
        if client.has("focus"):
            self.focus_cache.kick()

    def _on_close(self, client):
        if self.fallback is not None:
            self.fallback.client_closed(client)

    def _wake_changed(self):
        """The voice trigger started, stopped or paused: the menu shows its status."""
        if self.controller is not None and self.menu is not None and not self._stopped:
            self.push_menu()

    def _focus_active(self) -> bool:
        ctl = self.controller
        return bool(ctl is not None and (ctl.phase != IDLE or ctl.trigger_held() or ctl.inserting))

    # ------------------------------------------------------------ status

    def status(self) -> dict:
        """`state.get` and `lwctl status`: the state event without its type, plus facts about the process."""
        event = self.state_event()
        del event["t"]
        event.update({"daemon": __version__, "proto": PROTO, "pid": os.getpid(), "trigger": str(self.spec),
                      "test_hooks": self.options.test_hooks,
                      "inserter": "memory" if self.inserter.target is self.memory else "real",
                      "keyboards": len(getattr(self.reader, "devices", ())),
                      "wake": {"installed": self.wake.installed, "enabled": config.get_wake_enabled(),
                               "running": self.wake.running},
                      "clients": [{"client": c.kind, "caps": sorted(c.caps)} for c in self.server.clients]})
        return event

    # ------------------------------------------------------------ requests from the clients

    def _register_handlers(self):
        reg = self.server.register
        reg("ping", lambda client, params: "pong")
        reg("state.get", lambda client, params: self.status())
        reg("settings.get", self._settings_get)
        reg("settings.set", self._settings_set)
        reg("settings.cycle", self._settings_cycle)
        reg("menu.open", self._menu_open)
        reg("menu.click", self._menu_click)
        reg("overlay.click", self._overlay_click)
        reg("emergency_stop", self._emergency_stop)
        reg("last_insert", self._last_insert)
        reg("wake.trigger", self._wake_trigger)
        reg("feed", self._feed)
        reg("inject", self._inject)

    def _settings_get(self, client, params):
        key = params.get("key")
        if key not in SETTINGS_READ:
            raise UiRequestFailed(f"unknown setting {key!r}")
        return SETTINGS_READ[key]()

    def _settings_set(self, client, params):
        key, value = params.get("key"), params.get("value")
        try:
            if key == "lang":
                new = config.set_lang(value)
            elif key == "model":
                new = config.set_model(value)
            elif key == "output":
                new = config.set_output_mode(value)
            elif key == "enter":
                if value not in ("on", "off", True, False):
                    raise ValueError(f"enter takes on or off, not {value!r}")
                new = config.set_enter_mode(value in ("on", True))
            elif key == "mic":
                new = config.set_mic(value)
            else:
                raise UiRequestFailed(f"setting {key!r} cannot be set")
        except ValueError as exc:
            raise UiRequestFailed(str(exc)) from None
        self._settings_changed(key, new)
        return new

    def _settings_cycle(self, client, params):
        key = params.get("key")
        cycles = {"lang": config.cycle_lang, "model": config.cycle_model, "output": config.cycle_output,
                  "enter": config.cycle_enter}
        if key not in cycles:
            raise UiRequestFailed(f"setting {key!r} cannot be cycled")
        new = cycles[key]()
        self._settings_changed(key, new)
        return new

    def _settings_changed(self, key, value):
        log(f"settings: {key} = {value}")
        self.push_menu()

    def _menu_open(self, client, params):
        """A client opens the menu: it gets a model built now (the Mac builds it lazily on open)
        and every client with the capability gets the same as a `menu` event."""
        model = self.menu_model()
        self.push_menu(model)
        return model

    def _menu_click(self, client, params):
        return self.menu_click(params.get("id"))

    def menu_click(self, item_id) -> bool:
        """A click on a menu item (`menu.Menu.click`); a click that wrote a settings file pushes
        the new menu, as the Mac calls `updateMenuBar()` after it."""
        try:
            changed = self.menu.click(item_id)
        except MenuError as exc:
            raise UiRequestFailed(str(exc)) from None
        if changed:
            self.push_menu()
        return True

    async def _paste_recent(self, text):
        """`recent:<n>` of the menu: paste into whatever is focused now. The focus is asked of
        the client again, because the poll behind `focus_target()` can be half a second old and
        the menu has just been open; it decides between Ctrl+V and the terminal chord."""
        await self.focus_cache.refresh()
        await self.inserter.insert(text, "paste", self.controller.current_focus())

    def _overlay_click(self, client, params):
        target, phase = params.get("target"), params.get("phase")
        if target not in ("close", "lock", "bg") or phase not in ("down", "up"):
            raise UiRequestFailed("overlay.click needs target close, lock or bg and phase down or up")
        focus = params.get("focus")
        self.controller.overlay_click(target, phase, focus=signature_text(focus) if focus is not None else None)
        return True

    def _emergency_stop(self, client, params):
        return {"rescued": self.controller.emergency_stop() is not None}

    def _wake_trigger(self, client, params):
        """`wake.trigger {"word", "score"}` from the listener: a voice-started dictation. Answers at
        once, the recording is started by the same call a key press makes."""
        return self.wake.voice_trigger()

    def _last_insert(self, client, params):
        last = self.inserter.last
        return {"text": last["text"], "mode": last["mode"], "time": last["time"]} if last else {"text": None}

    # ------------------------------------------------------------ test hooks (ARCHITECTURE 9.1)

    def _require_test_hooks(self, method):
        if not self.options.test_hooks:
            raise UiRequestFailed(f"{method} needs a daemon started with --test-hooks")

    def _inject(self, client, params):
        """Replace the insertion backend: `{"inserter": "memory"}` (the in-memory sink, what
        `last_insert` then reports) or `"real"`."""
        self._require_test_hooks("inject")
        kind = params.get("inserter", "memory")
        if kind not in ("memory", "real"):
            raise UiRequestFailed("inserter must be memory or real")
        self.inserter.target = self.memory if kind == "memory" else self.real_inserter
        log(f"daemon: inserter is now {kind}")
        return {"inserter": kind}

    async def _feed(self, client, params):
        """`feed {"wav", "speed", "press_ms", "lang", "provider", "timeout"}`: press the trigger,
        replay the file through the `file:` recorder, release, and answer with the JSON line of
        `lwctl feed`. The controller, pipeline and inserter are the daemon's own."""
        self._require_test_hooks("feed")
        wav = params.get("wav")
        if not isinstance(wav, str) or not os.path.isfile(wav):
            raise UiRequestFailed(f"no such file: {wav}")
        try:
            speed = float(params.get("speed", 50.0))
            timeout = float(params.get("timeout", 180.0))
            press_ms = None if params.get("press_ms") is None else float(params["press_ms"])
        except (TypeError, ValueError):
            raise UiRequestFailed("speed, timeout and press_ms must be numbers") from None
        lang = params.get("lang")
        if lang is not None and lang not in config.LANGS:
            raise UiRequestFailed(f"unsupported language {lang!r}")
        ctl = self.controller
        if self._feeding or ctl.phase != IDLE or ctl.inserting:
            raise UiRequestFailed("busy: a dictation is in progress")
        override = None
        if params.get("provider"):
            try:
                override = override_backend_factory(params["provider"], types.SimpleNamespace(append=self.notify))
            except ValueError as exc:
                raise UiRequestFailed(str(exc)) from None

        self._feeding = True
        recorders, shown, sounds, notes = [], [], [], []
        saved = (ctl.recorder_factory, ctl.timings, ctl.pipeline.backend_factory)
        try:
            if lang is not None:
                config.set_lang(lang)
            ctl.recorder_factory = recording_factory(default_recorder_factory(source=f"file:{wav}", speed=speed),
                                                     recorders)
            ctl.timings = dataclasses.replace(ctl.timings, warmup_attempt_secs=FEED_WARMUP_SECS)
            if override is not None:
                ctl.pipeline.backend_factory = override
            ctl.last_insertion = None
            self._feed_overlay, self._feed_sounds, self._feed_notes = shown, sounds, notes
            try:
                job = await drive_dictation(ctl, recorders, timeout=timeout, press_ms=press_ms)
            except FeedError as exc:
                if ctl.phase != IDLE:
                    ctl.emergency_stop()                    # do not leave a recording behind
                raise UiRequestFailed(str(exc)) from None
            except asyncio.CancelledError:
                # The client closed its connection (UiClient.close cancels its handler tasks): nobody
                # waits for the result, and the dictation was started on its behalf. Stop it the way
                # the menu's emergency stop does instead of leaving the controller RECORDING.
                if ctl.phase != IDLE or ctl.inserting:
                    log("daemon: feed: the client disconnected mid-dictation - emergency stop")
                    ctl.emergency_stop()
                raise
            return feed_result(ctl, job, overlay=shown, sounds=sounds, notifications=notes)
        finally:
            ctl.recorder_factory, ctl.timings, ctl.pipeline.backend_factory = saved
            self._feed_overlay = self._feed_sounds = self._feed_notes = None
            self._feeding = False


# ================================================================ entry point

def build_parser():
    parser = argparse.ArgumentParser(prog="python -m localwhisper", allow_abbrev=False,
                                     description="local-whisper dictation daemon")
    parser.add_argument("--test-hooks", action="store_true",
                        help="enable the feed and inject requests; in-memory insertion, no sounds, no desktop notifications")
    parser.add_argument("--no-hotkey", action="store_true", help="do not read /dev/input")
    parser.add_argument("--fallback-ui", choices=("auto", "on", "off"), default="auto",
                        help="start the GTK fallback UI when no Shell extension connects within 10 s "
                             "(default auto: on, except with --test-hooks)")
    parser.add_argument("--inserter", choices=("real", "memory"), default=None,
                        help="insertion backend (default: memory with --test-hooks, else real)")
    return parser


async def run(options):
    await Daemon(options).serve()


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    options = Options(test_hooks=args.test_hooks, hotkey=not args.no_hotkey, inserter=args.inserter,
                      fallback_ui=args.fallback_ui == "on" or (args.fallback_ui == "auto" and not args.test_hooks))
    try:
        asyncio.run(run(options))
    except AlreadyRunning as exc:
        print(f"local-whisper: another daemon is already running (lock {exc})", file=sys.stderr)
        return EX_TEMPFAIL
    except OSError as exc:
        log(f"daemon: cannot start ({exc.__class__.__name__}: {exc})")
        print(f"local-whisper: cannot start: {exc}", file=sys.stderr)
        return 1
    return 0
