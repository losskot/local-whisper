"""Shared pieces of the independent audit (tests/audit): the controller rig of the unit tests,
but with the real insertion flow (`Controller.finish_insertion`) wired to the in-memory sink, so
the misdirected-target, hook, enter-key and recent-dictation rules of SPEC 8.1 run for real.

Nothing here touches the live session: recorders and providers are fakes, the inserter is
`MemoryInserter`, sounds and notifications are lists.
"""

import asyncio
import json
import time
from pathlib import Path

from localwhisper import paths
from localwhisper.controller import MemoryInserter, Timings
from localwhisper.providers import Backend, Provider, Result
from localwhisper.netutil import ProviderError
from tests.unit.test_controller import (FakeFocus, FakeProvider, FakeRecorder, FakeUi, Rig, Sig, pause, settle,
                                        until, write_chunks)

__all__ = ["InsRig", "Rig", "FakeFocus", "FakeProvider", "FakeRecorder", "FakeUi", "Sig", "Timings", "Backend",
           "Provider", "Result", "ProviderError", "pause", "settle", "until", "write_chunks", "log_text",
           "set_setting", "scripted_provider", "FAST_INS"]

LINUX = Path(__file__).resolve().parents[2]
AUDIO = LINUX / "tests" / "audio"

FAST_INS = Timings(warmup_attempt_secs=0.5, finalize_delay_secs=0.02, finalize_watchdog_secs=0.5,
                   mic_error_linger_secs=0.15, click_defer_secs=0.001, wake_tick_secs=0.01,
                   enter_delay_secs=0.01, overlay_linger_secs=0.03, misdirected_extra_linger_secs=0.06,
                   double_chime_gap_secs=0.02)


def log_text():
    try:
        return paths.log_file().read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""


def set_setting(name, value):
    paths.ensure_dir(paths.lw_home())
    (paths.lw_home() / name).write_text(value)


class InsRig(Rig):
    """`Rig` whose finished dictations go through the controller's own insertion flow into
    `self.mem` (a MemoryInserter) instead of the `insert=` shortcut of the unit-test rig."""

    def __init__(self, *, timings=FAST_INS, **kw):
        super().__init__(timings=timings, **kw)
        self.mem = MemoryInserter()
        self.ctl._insert_fn = None
        self.ctl.inserter = self.mem

    async def dictate(self, chunks=4):
        """press, READY, `chunks` chunks, release; returns when the finalization was dispatched."""
        await self.record(chunks)
        self.ctl.release()

    async def finished(self, timeout=5.0):
        await until(lambda: self.mem.inserts or self.ctl.last_insertion is not None, timeout)
        await until(lambda: not self.ctl.inserting, timeout)


def scripted_provider(texts, lang="en", name="local"):
    """A provider that answers segment N of any job with `texts[N-1]` (a string) or raises it
    when it is an exception instance."""

    class Scripted(Provider):
        def __init__(self):
            self.name = name
            self.remote = False
            self.calls = []

        async def transcribe(self, wav, lang_, prompt, timeout=60, label=None):
            import re
            seg = int(re.search(r"seg (\d+)", label).group(1))
            self.calls.append(seg)
            item = texts[seg - 1]
            if isinstance(item, BaseException):
                raise item
            return Result(item, lang)

    return Scripted()
