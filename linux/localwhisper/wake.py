"""Voice trigger, daemon side (SPEC 12, port of M:2466-2748).

The listener is optional and off by default. A small classifier (`wake_listener.py`, openWakeWord
on the onnx backend, in its own venv `~/.local-whisper/wake-venv` built by `tools/wake-setup.sh`)
hears one phrase on a raw 16 kHz mono stream that the recorder produces in its stdout mode
(`python -m localwhisper.recorder -`), and asks the daemon to start a dictation exactly as the key
does. This module is the part inside the daemon, standard library only:

  WakePipeline     the recorder and the listener as one unit: two processes joined by a pipe, in one
                   process group. One signal ends both; if either half dies by itself the other is
                   signalled at once, so neither a capture without a listener (the microphone held
                   open for nothing) nor a listener without audio survives.
  WakeSupervisor   what the menu holds as `wake` (`installed`, `status_label()`, `start(reason)`,
                   `stop(reason)`): owns the pipeline, the gates and the trigger.
  SilenceWatch     ends a dictation that the voice started, because there is no key release to do it.

Gates (Mac: M:2497-2509, M:2705-2745). The listener runs only while the machine is on mains power
(no battery at all counts as mains) and the screen is not blanked or locked. The microphone, not the
model, is what costs; on a laptop on battery or with nobody at the screen it stays closed. Power
comes from `/sys/class/power_supply` (what UPower reads), the screen from the screensaver's
`GetActive` over the session bus (`gdbus call`), both polled every 5 s while the voice trigger is
on. A power or screen source that cannot be read leaves that gate open and says so once in the log.
The Mac reacts to events; polling means the listener goes up or down up to 5 s late.

Delivery. The listener connects to the daemon's UI socket and calls `wake.trigger` (ARCHITECTURE 5).
The handler answers at once: it starts the recording on the event loop like a key press and never
waits for anything, the counterpart of the Mac's URL event instead of the blocking `hs` CLI.
"""

import asyncio
import os
import signal
import sys
import time
from dataclasses import dataclass

from . import config, paths
from .log import log
from .runner import run
from .wavutil import chunk_files, wav_rms

LINUX_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

THRESHOLD = 0.95                   # M:2490-2495, see wake_listener.py for the measurement
SILENCE_RMS = 100                  # M:2512-2518: room noise 15-19, quiet dictation seconds 42-141, speech 400-700
SILENCE_SECS = 8                   # M:2519-2525: consecutive quiet seconds that end the dictation
LEAD_SECS = 12                     # M:2526: nobody starts talking at all
MAX_SECS = 600                     # M:2527-2531: stuck-detection backstop
POWER_ROOT = "/sys/class/power_supply"
LISTENER_MODULE = "localwhisper.wake_listener"
RECORDER_MODULE = "localwhisper.recorder"
SETUP_HINT = "tools/wake-setup.sh"

SCREEN_SAVERS = (                  # (bus name, object path, method) tried in this order
    ("org.gnome.ScreenSaver", "/org/gnome/ScreenSaver", "org.gnome.ScreenSaver.GetActive"),
    ("org.freedesktop.ScreenSaver", "/org/freedesktop/ScreenSaver", "org.freedesktop.ScreenSaver.GetActive"),
)


class WakeUnavailable(Exception):
    """The listener cannot be started in this process (the message is for the log)."""


@dataclass
class WakeTimings:
    """Durations the module uses; the defaults are the Mac's and the tests shrink them."""

    silence_secs: float = SILENCE_SECS
    lead_secs: float = LEAD_SECS
    max_secs: float = MAX_SECS
    watch_poll_secs: float = 0.5       # M:2578: the silence watch ticks every 0.5 s
    gate_poll_secs: float = 5.0        # power and screen are looked at this often while the feature is on
    term_grace_secs: float = 2.0       # SIGTERM to SIGKILL for the pipeline's process group
    peer_grace_secs: float = 0.5       # one half ended by itself: how long the other gets to follow before it is signalled


# ================================================================== gate inputs

def _sysfs(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read().strip()
    except OSError:
        return ""


def on_mains_power(root=POWER_ROOT):
    """True when the machine runs on mains power or has no battery, False on battery (the Mac's
    `wakeOnPower`: anything but "Battery Power" counts as plugged in).

    From sysfs: peripherals (`scope` is `Device`: a mouse, a headset) are ignored. With a system
    battery, the machine is on battery when no supply is online, none of the batteries is charging
    and one says `Discharging`.
    A directory that cannot be read counts as mains, because the gate must never turn the
    feature off on a guess."""
    try:
        names = sorted(os.listdir(root))
    except OSError:
        return True
    batteries, online = [], False
    for name in names:
        base = os.path.join(root, name)
        if _sysfs(os.path.join(base, "scope")) == "Device":
            continue
        kind = _sysfs(os.path.join(base, "type"))
        if kind == "Battery":
            batteries.append(_sysfs(os.path.join(base, "status")))
        elif _sysfs(os.path.join(base, "online")) == "1":
            online = True
    if not batteries or online or "Charging" in batteries:
        return True
    return "Discharging" not in batteries


async def screen_is_on(run_command=run, timeout=2.0):
    """True when the screen is lit, False when the screensaver is active (blanked or locked),
    None when no screensaver answers (no gdbus, no session bus, no such service)."""
    for dest, path, method in SCREEN_SAVERS:
        argv = ["gdbus", "call", "--session", "--dest", dest, "--object-path", path, "--method", method]
        try:
            result = await run_command(argv, timeout=timeout)
        except (OSError, TimeoutError):
            return None                 # gdbus missing or stuck: asking the second name will not help
        if not result.ok:
            continue
        text = result.stdout.decode("utf-8", "replace").strip().lower()
        if text.startswith("(true"):
            return False
        if text.startswith("(false"):
            return True
    return None


# ================================================================== the two halves

class WakePipeline:
    """The recorder (`argv` writes raw PCM to stdout) and the listener (reads it on stdin) as one
    unit. They share one process group, so `terminate()` reaches both and the capture program the
    recorder started as well. Either half ending ends the other: the pipe does it by itself (the
    recorder stops when a write fails, the listener on end of input) and the group signal sent
    here when the first half is gone does not depend on that.

    Their stderr is read line by line into `log_line(prefix, text)`. `on_exit(self)` is called once
    after both are gone."""

    def __init__(self, recorder_argv, listener_argv, *, env=None, on_exit=None, log_line=None, term_grace=2.0,
                 peer_grace=0.5):
        self.recorder_argv = list(recorder_argv)
        self.listener_argv = list(listener_argv)
        self._env = env
        self._on_exit = on_exit
        self._log_line = log_line or (lambda prefix, text: log(f"wake: {prefix}{text}"))
        self._term_grace = term_grace
        self._peer_grace = peer_grace
        self._recorder = None
        self._listener = None
        self._task = None
        self._kill_timer = None
        self._stopping = False
        self.exited = False
        self.pgid = None
        self.codes = (None, None)       # (recorder, listener)

    @property
    def running(self):
        return not self.exited

    @property
    def pids(self):
        return [p.pid for p in (self._recorder, self._listener) if p is not None]

    async def start(self):
        read_fd, write_fd = os.pipe()
        try:
            self._recorder = await asyncio.create_subprocess_exec(
                *self.recorder_argv, stdin=asyncio.subprocess.DEVNULL, stdout=write_fd,
                stderr=asyncio.subprocess.PIPE, env=self._env, process_group=0)
            self.pgid = self._recorder.pid
            os.close(write_fd)
            write_fd = None
            self._listener = await asyncio.create_subprocess_exec(
                *self.listener_argv, stdin=read_fd, stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE, env=self._env, process_group=self.pgid)
        except BaseException:
            self._signal_group(signal.SIGKILL)
            if self._recorder is not None:      # reaped in the background: nothing waits for it here
                asyncio.ensure_future(self._recorder.wait())
            raise
        finally:
            os.close(read_fd)
            if write_fd is not None:
                os.close(write_fd)
        self._task = asyncio.ensure_future(self._pump())
        if self._stopping:              # stop() came while the processes were being created
            self._term()

    def terminate(self):
        """SIGTERM to the group, SIGKILL after `term_grace` seconds."""
        self._stopping = True
        if self._task is not None and not self.exited:
            self._term()

    async def wait(self):
        if self._task is not None:
            await asyncio.shield(self._task)
        self.exited = True

    def _term(self):
        self._signal_group(signal.SIGTERM)
        if self._kill_timer is None:
            self._kill_timer = asyncio.get_running_loop().call_later(self._term_grace, self._kill)

    def _kill(self):
        self._kill_timer = None
        if not self.exited:
            self._signal_group(signal.SIGKILL)

    def _signal_group(self, sig):
        if self.pgid is None:
            return
        try:
            os.killpg(self.pgid, sig)
        except (ProcessLookupError, PermissionError):
            pass

    async def _lines(self, stream, prefix):
        while True:
            line = await stream.readline()
            if not line:
                return
            text = line.decode("utf-8", "replace").rstrip()
            if text:
                self._log_line(prefix, text)

    async def _pump(self):
        recorder, listener = self._recorder, self._listener
        readers = [asyncio.ensure_future(self._lines(recorder.stderr, "recorder: ")),
                   asyncio.ensure_future(self._lines(listener.stderr, ""))]
        waits = [asyncio.ensure_future(recorder.wait()), asyncio.ensure_future(listener.wait())]
        await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
        # One half is gone. The pipe takes the other with it within milliseconds (a failed write ends
        # the recorder, end of input ends the listener); the signal is for a half that does not notice.
        await asyncio.wait(waits, timeout=self._peer_grace)
        if not all(w.done() for w in waits):
            self._term()
        await asyncio.gather(*waits)
        await asyncio.gather(*readers, return_exceptions=True)
        if self._kill_timer is not None:
            self._kill_timer.cancel()
            self._kill_timer = None
        self._signal_group(signal.SIGKILL)      # a straggler of the group (the capture program) must not outlive it
        self.codes = (recorder.returncode, listener.returncode)
        self.exited = True
        if self._on_exit is not None:
            try:
                self._on_exit(self)
            except Exception as exc:
                log(f"wake: exit callback failed ({exc.__class__.__name__}: {exc})")


# ================================================================== the silence watch

class SilenceWatch:
    """M:2577-2624. Ticks every `watch_poll_secs` after a voice-started dictation began and ends it
    on silence, because no key release will. Only finished chunks are judged (the second-to-last
    file; the newest is short and would read as silence every time):

      - stops watching when the dictation ended another way or a newer job took over;
      - while the dictation is locked (the pin on the overlay) it resets and waits;
      - at `max_secs` it stops the dictation (`wake: hit the 600s cap, stopping`);
      - RMS of a finished chunk of `SILENCE_RMS` or more marks speech heard and resets the quiet
        timer; `silence_secs` quiet after speech stops the dictation (`wake: Xs of silence`);
      - no speech within `lead_secs` stops it (`wake: nothing was said within 12s, stopping`).

    Tapping the trigger also ends the dictation: the release stops it as for any recording."""

    def __init__(self, controller, *, timings=None, clock=time.monotonic, rms=wav_rms, chunks=chunk_files,
                 log_fn=log):
        self._ctl = controller
        self._t = timings or WakeTimings()
        self._clock = clock
        self._rms = rms
        self._chunks = chunks
        self._log = log_fn
        self._handle = None
        self._job = None
        self._started_at = 0.0
        self._heard = False
        self._quiet_since = None

    @property
    def active(self):
        return self._handle is not None

    def start(self):
        self.stop()
        self._job = self._ctl.pipeline.current
        self._started_at = self._clock()
        self._heard = False
        self._quiet_since = None
        self._arm()

    def stop(self):
        if self._handle is not None:
            self._handle.cancel()
            self._handle = None

    def _arm(self):
        self._handle = asyncio.get_running_loop().call_later(self._t.watch_poll_secs, self._tick)

    def _end(self, why):
        self.stop()
        self._log(why)
        self._ctl.stop_recording()

    def _tick(self):
        self._handle = None
        try:
            if self._step():
                self._arm()
        except Exception as exc:        # a failing tick must not leave a dictation that nothing ends
            self._log(f"wake: silence watch failed ({exc.__class__.__name__}: {exc})")
            self._arm()

    def _step(self):
        """One tick; True while the watch goes on."""
        ctl, job = self._ctl, self._job
        if not (ctl.is_recording or ctl.is_warming_up) or ctl.pipeline.current is not job:
            return False
        if ctl.recording_locked:
            self._quiet_since = None
            self._heard = True
            return True
        now = self._clock()
        elapsed = now - self._started_at
        if elapsed >= self._t.max_secs:
            self._end(f"wake: hit the {self._t.max_secs:g}s cap, stopping")
            return False
        files = self._chunks(job.dir)
        if len(files) >= 2:
            if self._rms(files[-2]) >= SILENCE_RMS:
                self._heard = True
                self._quiet_since = None
            elif self._heard:
                if self._quiet_since is None:
                    self._quiet_since = now
                if now - self._quiet_since >= self._t.silence_secs:
                    self._end(f"wake: {now - self._quiet_since:.1f}s of silence, stopping")
                    return False
        if not self._heard and elapsed >= self._t.lead_secs:
            self._end(f"wake: nothing was said within {self._t.lead_secs:g}s, stopping")
            return False
        return True


# ================================================================== the supervisor

def default_commands(word, device, *, socket_path=None, python=None):
    """(recorder argv, listener argv) of the real pipeline: the daemon's interpreter runs the recorder
    in raw mode, the venv's interpreter runs the listener, both from this source tree."""
    recorder = [sys.executable, "-m", RECORDER_MODULE, "-"]
    if device:
        recorder += ["--device", device]
    listener = [os.fspath(python or paths.wake_python()), "-m", LISTENER_MODULE, "--model", word,
                "--threshold", f"{THRESHOLD:g}", "--socket", os.fspath(socket_path or paths.socket_path()),
                "--parent-pid", str(os.getpid())]
    return recorder, listener


def child_env(base=None):
    env = dict(os.environ if base is None else base)
    env["PYTHONPATH"] = os.pathsep.join(p for p in (LINUX_DIR, env.get("PYTHONPATH")) if p)
    env["PYTHONUNBUFFERED"] = "1"
    return env


class WakeSupervisor:
    """Everything of the voice trigger that lives in the daemon (the `wake` of `menu.Menu`).

    controller()          the Controller (a callable, because the daemon builds it after the menu)
    play_sound(name, vol) the daemon's sound player
    commands(word, device) -> (recorder argv, listener argv); raises WakeUnavailable to refuse
                          (the daemon does under `--test-hooks`, which keeps the microphone alone)
    power_probe()         True on mains, default `on_mains_power`
    screen_probe()        coroutine: True lit, False blanked or locked, None unknown; default `screen_is_on`
    get_mic()             pinned device or None (default `config.get_mic`)
    on_change()           the status shown in the menu changed (the daemon pushes the menu)

    `start(reason)` and `stop(reason)` are what the menu, the gates and the daemon call; both return
    at once. `attach()` starts the gate poll on the running loop, `shutdown()` (coroutine) ends the
    listener first and waits for it (SPEC 13.2).
    """

    def __init__(self, *, controller, play_sound=None, commands=None, power_probe=None, screen_probe=None,
                 get_mic=None, on_change=None, timings=None, socket_path=None, env=None, clock=time.monotonic):
        self._controller = controller
        self._play_sound = play_sound
        self._commands = commands
        self._power_probe = power_probe or on_mains_power
        self._screen_probe = screen_probe or screen_is_on
        self._get_mic = get_mic or config.get_mic
        self._on_change = on_change
        self.timings = timings or WakeTimings()
        self._socket_path = socket_path
        self._env = env
        self._clock = clock
        self.pipeline = None
        self.dying = []
        self.watch = None
        self._tasks = set()
        self._gate_task = None
        self._on_power = True
        self._screen_on = True
        self._screen_warned = False
        self._closed = False

    # ---------------------------------------------------------------- what the menu reads

    @property
    def installed(self):
        python = paths.wake_python()
        return os.path.isfile(python) and os.access(python, os.X_OK)

    @property
    def running(self):
        return self.pipeline is not None and self.pipeline.running

    @property
    def on_power(self):
        return self._on_power

    @property
    def screen_on(self):
        return self._screen_on

    def status_label(self):
        """M:2652-2658: the text after `Voice trigger: `."""
        if not config.get_wake_enabled():
            return "OFF"
        if not self.installed:
            return f"ON \N{EM DASH} run {os.path.basename(SETUP_HINT)}"
        if not self._on_power:
            return "ON \N{MIDDLE DOT} on battery"
        if not self.running:
            return "ON \N{MIDDLE DOT} paused"
        return "ON \N{MIDDLE DOT} " + config.get_wake_word_label()

    # ---------------------------------------------------------------- start and stop

    def start(self, reason):
        """M:2625-2650 `wakeStart`: nothing happens unless the feature is on, installed, on mains
        and the screen is lit, and a listener is not running already."""
        if self._closed or self.running or not config.get_wake_enabled():
            return
        self._on_power = self._read_power()
        if not self._on_power:
            log(f"wake: on battery, listener stays down ({reason})")
            self._changed()
            return
        if not self._screen_on:
            log(f"wake: the screen is off, listener stays down ({reason})")
            self._changed()
            return
        if not self.installed:
            log(f"wake: venv missing at {paths.wake_venv()} \N{EM DASH} run {SETUP_HINT}")
            return
        word = config.get_wake_word()
        try:
            recorder, listener = self._build_commands(word)
        except WakeUnavailable as exc:
            log(f"wake: listener not started ({exc})")
            return
        except Exception as exc:
            log(f"wake: cannot build the listener command ({exc.__class__.__name__}: {exc})")
            return
        log(f"wake: starting listener ({reason}, model={word})")
        pipeline = WakePipeline(recorder, listener, env=child_env(self._env), on_exit=self._pipeline_exited,
                                term_grace=self.timings.term_grace_secs, peer_grace=self.timings.peer_grace_secs)
        self.pipeline = pipeline
        self._spawn(self._launch(pipeline))
        self._changed()

    def stop(self, reason):
        """M:2610-2623 `wakeStop`. The processes are signalled now and reaped in the background."""
        pipeline, self.pipeline = self.pipeline, None
        if pipeline is None:
            return
        if pipeline.running:
            log(f"wake: stopping listener ({reason})")
            self.dying.append(pipeline)
            pipeline.terminate()
        self._changed()

    async def shutdown(self):
        """SPEC 13.2: the listener goes first, so the microphone is released before anything else."""
        self._closed = True
        if self._gate_task is not None:
            self._gate_task.cancel()
            await asyncio.gather(self._gate_task, return_exceptions=True)
            self._gate_task = None
        if self.watch is not None:
            self.watch.stop()
        self.stop("daemon stopping")
        for task in list(self._tasks):
            if not task.done():
                await asyncio.wait([task], timeout=2.0)
        for pipeline in list(self.dying):
            try:
                await asyncio.wait_for(pipeline.wait(), self.timings.term_grace_secs + 2.0)
            except TimeoutError:
                log("wake: the listener did not exit in time")

    def attach(self):
        """Start watching power and screen on the running loop."""
        if self._gate_task is None and not self._closed:
            self._gate_task = asyncio.ensure_future(self._gate_loop())

    # ---------------------------------------------------------------- the pipeline

    def _build_commands(self, word):
        try:
            device = self._get_mic() or None
        except Exception as exc:
            log(f"wake: mic lookup failed ({exc.__class__.__name__}: {exc})")
            device = None
        if self._commands is not None:
            return self._commands(word, device)
        socket_path = self._socket_path() if callable(self._socket_path) else self._socket_path
        return default_commands(word, device, socket_path=socket_path)

    def _spawn(self, coro):
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _launch(self, pipeline):
        try:
            await pipeline.start()
        except Exception as exc:
            log(f"wake: could not start the listener ({exc.__class__.__name__}: {exc})")
            pipeline.exited = True
            if pipeline in self.dying:
                self.dying.remove(pipeline)
            if self.pipeline is pipeline:
                self.pipeline = None
                self._changed()

    def _pipeline_exited(self, pipeline):
        recorder_code, listener_code = pipeline.codes
        log(f"wake: listener exited, code={listener_code}"
            + (f" (capture exited {recorder_code})" if recorder_code not in (0, None) else ""))
        if pipeline in self.dying:
            self.dying.remove(pipeline)
        if self.pipeline is pipeline:
            self.pipeline = None
        self._changed()

    def _changed(self):
        if self._on_change is not None:
            try:
                self._on_change()
            except Exception as exc:
                log(f"wake: menu update failed ({exc.__class__.__name__}: {exc})")

    # ---------------------------------------------------------------- gates

    def _read_power(self):
        try:
            return bool(self._power_probe())
        except Exception as exc:
            log(f"wake: power state unreadable ({exc.__class__.__name__}: {exc})")
            return True

    async def _gate_loop(self):
        while True:
            try:
                await self.gate_tick()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log(f"wake: gate check failed ({exc.__class__.__name__}: {exc})")
            await asyncio.sleep(self.timings.gate_poll_secs)

    async def gate_tick(self):
        """One look at power and screen; acts on a change only (the Mac's battery watcher logs a line
        per percentage tick otherwise)."""
        if self._closed or not config.get_wake_enabled() or not self.installed:
            return
        power = self._read_power()
        if power != self._on_power:
            self._on_power = power
            (self.start if power else self.stop)("power connected" if power else "running on battery")
            self._changed()
        try:
            screen = await self._screen_probe()
        except Exception as exc:
            log(f"wake: screen state unreadable ({exc.__class__.__name__}: {exc})")
            screen = None
        if screen is None:
            if not self._screen_warned:
                self._screen_warned = True
                log("wake: screen state is not available (no screensaver on the session bus) - not gating on the screen")
            return
        if screen != self._screen_on:
            self._screen_on = screen
            (self.start if screen else self.stop)("screen on" if screen else "screen off")
            self._changed()

    # ---------------------------------------------------------------- the trigger

    def voice_trigger(self):
        """M:2689-2701 `voiceTrigger`, called for the `wake.trigger` request: starts a dictation as a
        key press does. Returns what the listener logs: `{"started": bool, "reason": ...}`."""
        if not config.get_wake_enabled():
            return {"started": False, "reason": "disabled"}
        ctl = self._controller()
        if ctl is None:
            return {"started": False, "reason": "not ready"}
        if ctl.is_recording or ctl.is_warming_up:
            log("wake: detection ignored, a dictation is already running")
            return {"started": False, "reason": "busy"}
        log("wake: detected, starting dictation")
        if self._play_sound is not None:
            try:
                self._play_sound("Morse", 0.3)
            except Exception as exc:
                log(f"sound: Morse failed ({exc.__class__.__name__}: {exc})")
        try:
            ctl.start_recording()
        except Exception as exc:
            log(f"wake: could not start the dictation ({exc.__class__.__name__}: {exc})")
            return {"started": False, "reason": "error"}
        if self.watch is None:
            self.watch = SilenceWatch(ctl, timings=self.timings, clock=self._clock)
        self.watch.start()
        return {"started": True}
