"""Command line of the daemon and of the WAV-feed harness (`lwctl`).

    python -m localwhisper.cli status                       state of the running daemon, one JSON line
    python -m localwhisper.cli get KEY                      lang, model, output, enter, mic or trigger
    python -m localwhisper.cli set KEY VALUE                lang, model, output, enter or mic
    python -m localwhisper.cli cycle KEY                    lang, model, output or enter: the next value
    python -m localwhisper.cli emergency-stop               SPEC 4.7, the same as the menu item
    python -m localwhisper.cli ping                         prints `pong`
    python -m localwhisper.cli last-insert                  the text that was inserted last
    python -m localwhisper.cli feed FILE.wav [--lang en|ru|uk|auto] [--provider whispercpp:URL]
                                             [--speed N] [--timeout SECS] [--require-text]
                                             [--press-ms MS] [--offline | --daemon]

The daemon commands speak the UI protocol of `uiserver.py` over the socket of `paths.socket_path()`
(so LW_RUNTIME_DIR redirects them). Without a daemon behind the socket they print `daemon not
running` on stderr and exit 2; a request the daemon refuses exits 1 with its message on stderr.

`feed` simulates one dictation without hardware and prints one JSON line:

    {"text": str, "inserted": bool, "segments": int, "target_ok": bool, "lang": str|null,
     "mode": str|null, "overlay": [texts shown, in order], "sounds": [names], "notifications": [...]}

Offline (the default when no daemon answers, or `--offline`) it builds a `Controller` with the real
pipeline, the real `RecorderProcess` on a `file:` source (the file is replayed `--speed` times
faster than real time), the overlay model, the action hooks of `LW_HOME/actions.py` (when that
file exists; their notifications are listed in the result, their keystrokes go nowhere) and an
in-memory inserter, presses the trigger, waits until the file has been cut into chunks, releases
the trigger and waits for the dictation to finish. Nothing leaves the process except the HTTP
requests of the provider chain: the text goes to the in-memory sink, sounds are only recorded,
the clipboard is a list. Because the run still writes the language setting, the voice archive,
`recent.json` and the log, it refuses to start unless LW_HOME, LW_STATE_DIR and LW_RUNTIME_DIR
are all set (to temporary directories).

With a daemon (`--daemon` requires one) the same dictation runs through the daemon's own
controller; that needs the daemon to be started with `--test-hooks` (the request is `feed` of
ARCHITECTURE 9.1). `--press-ms` releases the trigger that many milliseconds after the recorder
is ready instead of when the file ends.

`--provider whispercpp:<url>` replaces the api.json provider list by that one server and keeps
the local fallback of api.json behind it. The named stage is not health-probed: it is chosen at
key-down whatever its `/health` says (the derived health URL is `<origin>/health`), so a
refused connection shows up as a failed segment and the chain falls down, as it does when a
probed server dies mid-dictation. Without the option the chain comes from the settings
directory, as in the daemon.

`last-insert` prints the text the daemon inserted last (the in-memory sink of a `--test-hooks`
daemon holds it); without a daemon it prints what the last offline `feed` put into its sink, read
from `last-insert.json` in the scratch directory. Exit codes: 0 done (also when the dictation
produced nothing), 1 `--require-text` without text, a refused request, or the dictation did not
complete, 2 bad usage, the environment guard, or no daemon.
"""

import argparse
import asyncio
import contextlib
import json
import os
import sys
import time
from functools import partial
from pathlib import Path

from . import config, paths, recent
from .actions import ActionHooks
from .controller import IDLE, Controller, MemoryInserter, Timings, default_recorder_factory
from .log import log
from .overlay_model import OverlayModel
from .pipeline import PipelineManager
from .providers import Backend, WhisperCppProvider, make_local_provider, provider_from_spec
from .uiserver import MAX_LINE, PROTO, encode

REQUIRED_ENV = ("LW_HOME", "LW_STATE_DIR", "LW_RUNTIME_DIR")
LAST_INSERT_NAME = "last-insert.json"
DEFAULT_SPEED = 50.0
DEFAULT_TIMEOUT = 180.0
READY_TIMEOUT = 20.0
REQUEST_TIMEOUT = 5.0           # seconds an ordinary daemon command may take
GET_KEYS = ("lang", "model", "output", "enter", "mic", "trigger")
SET_KEYS = ("lang", "model", "output", "enter", "mic")
CYCLE_KEYS = ("lang", "model", "output", "enter")


class FeedError(Exception):
    """The dictation could not be run to its end."""


class UnprobedProvider(WhisperCppProvider):
    """The `--provider` stage: named by the caller, so it is assumed up (SPEC 6.1 probes the
    first stage of an api.json chain; a harness override is chosen outright)."""

    async def probe(self, timeout=0.0) -> bool:
        return True


def last_insert_path() -> Path:
    return paths.scratch_dir() / LAST_INSERT_NAME


def override_backend_factory(spec, notes):
    """`backend_factory(job)` for `--provider SPEC`: [the named server, the api.json local
    stage]. Raises ValueError for a spec `provider_from_spec` does not accept."""
    named = provider_from_spec(spec)

    def factory(job):
        api_config = config.load_api_config()
        local = make_local_provider(api_config["local"]["fallback_model"], api_config=api_config, notify=notes.append)
        stages = [UnprobedProvider(named.url, named.health_url, name="lan"), local]
        return Backend(stages, gen=job.gen, model=getattr(local, "model", None))
    return factory


# ================================================================ driving one dictation (offline and in the daemon)

async def _until(predicate, timeout, what):
    end = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > end:
            raise FeedError(what)
        await asyncio.sleep(0.01)


def recording_factory(base, recorders):
    """`recorder_factory` that remembers every recorder it made (a warm-up retry makes several)."""
    def factory(out_dir, **kwargs):
        rec = base(out_dir, **kwargs)
        recorders.append(rec)
        return rec
    return factory


async def drive_dictation(ctl, recorders, *, timeout=DEFAULT_TIMEOUT, press_ms=None):
    """Press the trigger of `ctl`, wait until the `file:` recorder (made through `recorders`, see
    `recording_factory`) has cut the file into chunks, or `press_ms` milliseconds after READY,
    release, and wait until the dictation is over. Returns the job. FeedError when it never
    gets that far. The caller sets up the controller and takes the result from it."""
    ctl.press()
    job = ctl.pipeline.current
    await _until(lambda: ctl.is_recording or not ctl.is_warming_up, READY_TIMEOUT, "the recorder never reported READY")
    if not ctl.is_recording:
        raise FeedError("warm-up failed: the recorder never became ready")
    try:
        if press_ms is None:
            await asyncio.wait_for(recorders[-1].wait(), timeout)       # the file is cut into chunks
        else:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(asyncio.shield(recorders[-1].wait()), press_ms / 1000)
    except TimeoutError:
        raise FeedError("the recorder did not finish in time") from None
    ctl.release()
    await _until(lambda: ctl.phase == IDLE and not ctl.inserting, timeout, "the dictation did not finish")
    return job


def feed_result(ctl, job, *, overlay, sounds, notifications) -> dict:
    """The JSON line of `feed`, from what the controller did last."""
    done = ctl.last_insertion
    return {"text": done["text"] if done else "",
            "inserted": bool(done and done["inserted"]),
            "segments": job.total,
            "target_ok": not (done and done["misdirected"]),
            "lang": done["lang"] if done else None,
            "mode": done["mode"] if done else None,
            "overlay": overlay, "sounds": sounds, "notifications": notifications}


async def run_feed(wav, *, lang="en", provider=None, speed=DEFAULT_SPEED, timeout=DEFAULT_TIMEOUT,
                   timings=None, press_ms=None) -> dict:
    """One simulated dictation of `wav`; returns the result dict printed by `feed`."""
    wav = Path(wav).resolve()
    if not wav.is_file():
        raise FeedError(f"no such file: {wav}")
    config.set_lang(lang)
    recent.load()                                  # as at daemon start: the list of this settings directory
    notes, sounds, clipboard, shown, recorders = [], [], [], [], []

    def overlay_emitted(snap):
        if snap["visible"] and (not shown or shown[-1] != snap["text"]):
            shown.append(snap["text"])

    overlay = OverlayModel(emit=overlay_emitted)
    sink = MemoryInserter()
    hooks = ActionHooks(inserter=sink, notify=notes.append)     # LW_HOME/actions.py, when the file exists
    hooks.log_startup()
    base_factory = default_recorder_factory(source=f"file:{wav}", speed=speed)

    pipeline_kwargs = {}
    if provider:
        pipeline_kwargs["backend_factory"] = override_backend_factory(provider, notes)
    ctl = Controller(recorder_factory=recording_factory(base_factory, recorders), ui=overlay, inserter=sink,
                     hooks=hooks, play_sound=lambda name, volume=None: sounds.append(name), notify=notes.append,
                     clipboard=clipboard.append, get_mic=lambda: None,
                     timings=timings or Timings(warmup_attempt_secs=5.0),
                     pipeline_factory=partial(PipelineManager, **pipeline_kwargs))
    try:
        job = await drive_dictation(ctl, recorders, timeout=timeout, press_ms=press_ms)
    finally:
        ctl.shutdown()
        overlay.shutdown()
    result = feed_result(ctl, job, overlay=shown, sounds=sounds, notifications=notes)
    record = {"text": sink.last_text, "mode": sink.inserts[-1][1] if sink.inserts else None, "time": time.time()}
    try:
        paths.ensure_dir(paths.scratch_dir())
        last_insert_path().write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
    except OSError as exc:
        log(f"feed: could not write {LAST_INSERT_NAME} ({exc.__class__.__name__})")
    return result


# ================================================================ talking to the daemon

class DaemonNotRunning(Exception):
    """Nothing listens on the UI socket."""


class DaemonError(Exception):
    """The daemon answered with an error, or the conversation broke down."""


async def call_daemon(method, params=None, *, timeout=REQUEST_TIMEOUT, path=None):
    """One request to the daemon: connect, hello as client `cli` without capabilities, ask, wait
    for the answer (the snapshots the daemon pushes meanwhile are skipped) and return its result.
    DaemonNotRunning when nothing listens, DaemonError for an error answer or a lost connection."""
    path = str(path or paths.socket_path())
    try:
        reader, writer = await asyncio.open_unix_connection(path, limit=MAX_LINE)
    except (FileNotFoundError, ConnectionRefusedError):
        raise DaemonNotRunning(path) from None
    except OSError as exc:
        raise DaemonError(f"cannot connect to {path}: {exc.strerror or exc}") from None

    async def converse():
        writer.write(encode({"t": "hello", "client": "cli", "proto": PROTO, "caps": []}))
        writer.write(encode({"t": "req", "id": 1, "method": method, "params": params or {}}))
        await writer.drain()
        while True:
            line = await reader.readline()
            if not line:
                raise DaemonError("the daemon closed the connection")
            try:
                message = json.loads(line)
            except ValueError:
                continue
            if isinstance(message, dict) and message.get("t") == "res" and message.get("id") == 1:
                if message.get("ok") is True:
                    return message.get("result")
                raise DaemonError(str(message.get("error") or "request failed"))

    try:
        return await asyncio.wait_for(converse(), timeout)
    except TimeoutError:
        raise DaemonError(f"{method} timed out after {timeout:g}s") from None
    except (ConnectionError, ValueError) as exc:
        raise DaemonError(f"connection to the daemon failed: {exc}") from None
    finally:
        writer.close()
        with contextlib.suppress(OSError, RuntimeError):
            await writer.wait_closed()


def ask_daemon(command, method, params=None, *, timeout=REQUEST_TIMEOUT):
    """(exit code, result) of one daemon request; messages go to stderr."""
    try:
        return 0, asyncio.run(call_daemon(method, params, timeout=timeout))
    except DaemonNotRunning:
        print("daemon not running", file=sys.stderr)
        return 2, None
    except DaemonError as exc:
        print(f"{command}: {exc}", file=sys.stderr)
        return 1, None


def _scalar(value):
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


# ================================================================ commands

def cmd_status(_args) -> int:
    code, result = ask_daemon("status", "state.get")
    if code == 0:
        print(json.dumps(result, ensure_ascii=False))
    return code


def cmd_ping(_args) -> int:
    code, result = ask_daemon("ping", "ping")
    if code == 0:
        print(_scalar(result))
    return code


def cmd_get(args) -> int:
    code, result = ask_daemon("get", "settings.get", {"key": args.key})
    if code == 0:
        print(_scalar(result))
    return code


def cmd_set(args) -> int:
    code, result = ask_daemon("set", "settings.set", {"key": args.key, "value": args.value})
    if code == 0:
        print(_scalar(result))
    return code


def cmd_cycle(args) -> int:
    code, result = ask_daemon("cycle", "settings.cycle", {"key": args.key})
    if code == 0:
        print(_scalar(result))
    return code


def cmd_emergency_stop(_args) -> int:
    code, result = ask_daemon("emergency-stop", "emergency_stop")
    if code == 0:
        rescued = isinstance(result, dict) and result.get("rescued")
        print("stopped - the earlier dictation is on the clipboard" if rescued else "stopped")
    return code


def cmd_feed(args) -> int:
    wav = Path(args.wav).resolve()
    if not args.offline:
        params = {"wav": str(wav), "lang": args.lang, "speed": args.speed, "timeout": args.timeout}
        if args.provider:
            params["provider"] = args.provider
        if args.press_ms is not None:
            params["press_ms"] = args.press_ms
        try:
            result = asyncio.run(call_daemon("feed", params, timeout=args.timeout + 30))
        except DaemonNotRunning:
            if args.daemon:
                print("daemon not running", file=sys.stderr)
                return 2
            result = None                                   # no daemon: feed offline
        except DaemonError as exc:
            print(json.dumps({"error": str(exc)}, ensure_ascii=False))
            return 1
        if result is not None:
            print(json.dumps(result, ensure_ascii=False))
            return 0 if result.get("inserted") or not args.require_text else 1
    missing = [name for name in REQUIRED_ENV if not os.environ.get(name)]
    if missing:
        print("feed: refusing to run, it writes settings, archive and log; set " + ", ".join(missing)
              + " to temporary directories", file=sys.stderr)
        return 2
    try:
        if args.provider:
            provider_from_spec(args.provider)
        result = asyncio.run(run_feed(wav, lang=args.lang, provider=args.provider, speed=args.speed,
                                      timeout=args.timeout, press_ms=args.press_ms))
    except ValueError as exc:
        print(f"feed: {exc}", file=sys.stderr)
        return 2
    except FeedError as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["inserted"] or not args.require_text else 1


def _last_insert_from_file():
    try:
        record = json.loads(last_insert_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        record = {}
    return record.get("text")


def cmd_last_insert(_args) -> int:
    try:
        reply = asyncio.run(call_daemon("last_insert"))
        text = reply.get("text") if isinstance(reply, dict) else None
    except DaemonNotRunning:
        text = _last_insert_from_file()
    except DaemonError as exc:
        print(f"last-insert: {exc}", file=sys.stderr)
        return 1
    if text is None:
        print("last-insert: nothing was inserted", file=sys.stderr)
        return 1
    print(text)
    return 0


def build_parser():
    parser = argparse.ArgumentParser(prog="python -m localwhisper.cli",
                                     description="local-whisper daemon and harness commands")
    sub = parser.add_subparsers(dest="command", required=True)
    feed = sub.add_parser("feed", help="dictate a WAV file through the whole pipeline into an in-memory sink")
    feed.add_argument("wav", help="16 kHz mono WAV file")
    feed.add_argument("--lang", choices=config.LANGS, default="en")
    feed.add_argument("--provider", metavar="whispercpp:URL", help="use this server first, then the local fallback")
    feed.add_argument("--speed", type=float, default=DEFAULT_SPEED, help="replay speed of the file (default 50)")
    feed.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT, help="seconds to wait for the dictation")
    feed.add_argument("--require-text", action="store_true", help="exit 1 when nothing was inserted")
    feed.add_argument("--press-ms", type=float, default=None, metavar="MS",
                      help="release the trigger this long after the recorder is ready (default: when the file ends)")
    where = feed.add_mutually_exclusive_group()
    where.add_argument("--offline", action="store_true", help="never use a daemon; run in this process")
    where.add_argument("--daemon", action="store_true", help="require a daemon started with --test-hooks")
    feed.set_defaults(func=cmd_feed)
    last = sub.add_parser("last-insert", help="print the text that was inserted last")
    last.set_defaults(func=cmd_last_insert)
    sub.add_parser("status", help="state of the running daemon (JSON)").set_defaults(func=cmd_status)
    sub.add_parser("ping", help="check that the daemon answers").set_defaults(func=cmd_ping)
    sub.add_parser("emergency-stop", help="stop recording and abandon every dictation").set_defaults(
        func=cmd_emergency_stop)
    get = sub.add_parser("get", help="read a setting from the daemon")
    get.add_argument("key", choices=GET_KEYS)
    get.set_defaults(func=cmd_get)
    setter = sub.add_parser("set", help="write a setting through the daemon")
    setter.add_argument("key", choices=SET_KEYS)
    setter.add_argument("value", help="the new value (`enter` takes on or off; `mic` takes a node name or empty)")
    setter.set_defaults(func=cmd_set)
    cycle = sub.add_parser("cycle", help="switch a setting to its next value")
    cycle.add_argument("key", choices=CYCLE_KEYS)
    cycle.set_defaults(func=cmd_cycle)
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
