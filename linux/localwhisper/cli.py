"""Command line of the harness: `python -m localwhisper.cli feed WAV` and `last-insert`
(PLAN T8b; the daemon commands `status`, `get`, `set`, ... of T11 are added to this module).

    python -m localwhisper.cli feed FILE.wav [--lang en|ru|uk|auto] [--provider whispercpp:URL]
                                             [--speed N] [--timeout SECS] [--require-text]
    python -m localwhisper.cli last-insert

`feed` simulates one dictation without hardware: it builds a `Controller` with the real
pipeline, the real `RecorderProcess` on a `file:` source (the file is replayed `--speed` times
faster than real time), the overlay model, the action hooks of `LW_HOME/actions.py` (when that
file exists; their notifications are listed in the result, their keystrokes go nowhere) and an
in-memory inserter, presses the trigger,
waits until the file has been cut into chunks, releases the trigger, waits for the dictation
to finish and prints one JSON line:

    {"text": str, "inserted": bool, "segments": int, "target_ok": bool, "lang": str|null,
     "mode": str|null, "overlay": [texts shown, in order], "sounds": [names], "notifications": [...]}

Nothing leaves the process except the HTTP requests of the provider chain: the text goes to
the in-memory sink, sounds are only recorded, the clipboard is a list. Because the run still
writes the language setting, the voice archive, `recent.json` and the log, it refuses to start
unless LW_HOME, LW_STATE_DIR and LW_RUNTIME_DIR are all set (to temporary directories).

`--provider whispercpp:<url>` replaces the api.json provider list by that one server and keeps
the local fallback of api.json behind it. The named stage is not health-probed: it is chosen at
key-down whatever its `/health` says (the derived health URL is `<origin>/health`), so a
refused connection shows up as a failed segment and the chain falls down, as it does when a
probed server dies mid-dictation. Without the option the chain comes from the settings
directory, as in the daemon.

`last-insert` prints the text the last `feed` put into the in-memory sink; the file it is read
from is `last-insert.json` in the scratch directory. Exit codes: 0 done (also when the
dictation produced nothing), 1 `--require-text` without text, or the dictation did not
complete, 2 bad usage or the environment guard.
"""

import argparse
import asyncio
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

REQUIRED_ENV = ("LW_HOME", "LW_STATE_DIR", "LW_RUNTIME_DIR")
LAST_INSERT_NAME = "last-insert.json"
DEFAULT_SPEED = 50.0
DEFAULT_TIMEOUT = 180.0
READY_TIMEOUT = 20.0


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


async def _until(predicate, timeout, what):
    end = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > end:
            raise FeedError(what)
        await asyncio.sleep(0.01)


async def run_feed(wav, *, lang="en", provider=None, speed=DEFAULT_SPEED, timeout=DEFAULT_TIMEOUT,
                   timings=None) -> dict:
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

    def recorder_factory(out_dir, **kwargs):
        rec = base_factory(out_dir, **kwargs)
        recorders.append(rec)
        return rec

    pipeline_kwargs = {}
    if provider:
        pipeline_kwargs["backend_factory"] = override_backend_factory(provider, notes)
    ctl = Controller(recorder_factory=recorder_factory, ui=overlay, inserter=sink, hooks=hooks,
                     play_sound=lambda name, volume=None: sounds.append(name), notify=notes.append,
                     clipboard=clipboard.append, get_mic=lambda: None,
                     timings=timings or Timings(warmup_attempt_secs=5.0),
                     pipeline_factory=partial(PipelineManager, **pipeline_kwargs))
    try:
        ctl.press()
        job = ctl.pipeline.current
        await _until(lambda: ctl.is_recording or not ctl.is_warming_up, READY_TIMEOUT,
                     "the recorder never reported READY")
        if not ctl.is_recording:
            raise FeedError("warm-up failed: the recorder never became ready")
        await asyncio.wait_for(recorders[-1].wait(), timeout)       # the file is cut into chunks
        ctl.release()
        await _until(lambda: ctl.phase == IDLE and not ctl.inserting, timeout, "the dictation did not finish")
    except asyncio.TimeoutError:
        raise FeedError("the recorder did not finish in time") from None
    finally:
        ctl.shutdown()
        overlay.shutdown()
    done = ctl.last_insertion
    result = {"text": done["text"] if done else "",
              "inserted": bool(done and done["inserted"]),
              "segments": job.total,
              "target_ok": not (done and done["misdirected"]),
              "lang": done["lang"] if done else None,
              "mode": done["mode"] if done else None,
              "overlay": shown, "sounds": sounds, "notifications": notes}
    record = {"text": sink.last_text, "mode": sink.inserts[-1][1] if sink.inserts else None, "time": time.time()}
    try:
        paths.ensure_dir(paths.scratch_dir())
        last_insert_path().write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
    except OSError as exc:
        log(f"feed: could not write {LAST_INSERT_NAME} ({exc.__class__.__name__})")
    return result


def cmd_feed(args) -> int:
    missing = [name for name in REQUIRED_ENV if not os.environ.get(name)]
    if missing:
        print("feed: refusing to run, it writes settings, archive and log; set " + ", ".join(missing)
              + " to temporary directories", file=sys.stderr)
        return 2
    try:
        if args.provider:
            provider_from_spec(args.provider)
        result = asyncio.run(run_feed(args.wav, lang=args.lang, provider=args.provider, speed=args.speed,
                                      timeout=args.timeout))
    except ValueError as exc:
        print(f"feed: {exc}", file=sys.stderr)
        return 2
    except FeedError as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["inserted"] or not args.require_text else 1


def cmd_last_insert(_args) -> int:
    try:
        record = json.loads(last_insert_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        record = {}
    text = record.get("text")
    if text is None:
        print("last-insert: nothing was inserted", file=sys.stderr)
        return 1
    print(text)
    return 0


def build_parser():
    parser = argparse.ArgumentParser(prog="python -m localwhisper.cli", description="local-whisper harness commands")
    sub = parser.add_subparsers(dest="command", required=True)
    feed = sub.add_parser("feed", help="dictate a WAV file through the whole pipeline into an in-memory sink")
    feed.add_argument("wav", help="16 kHz mono WAV file")
    feed.add_argument("--lang", choices=config.LANGS, default="en")
    feed.add_argument("--provider", metavar="whispercpp:URL", help="use this server first, then the local fallback")
    feed.add_argument("--speed", type=float, default=DEFAULT_SPEED, help="replay speed of the file (default 50)")
    feed.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT, help="seconds to wait for the dictation")
    feed.add_argument("--require-text", action="store_true", help="exit 1 when nothing was inserted")
    feed.set_defaults(func=cmd_feed)
    last = sub.add_parser("last-insert", help="print the text of the last feed")
    last.set_defaults(func=cmd_last_insert)
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
