"""Independent audit: a Right Ctrl shortcut typed while the trigger is `rightctrl` (SPEC 4.2 chord guard).

The daemon runs with its real `EvdevReader` over scripted fake devices (tests/unit/test_hotkey.py `Bus`), the
real recorder subprocess on a `file:` source and an in-memory inserter. SPEC 4.2: a non-modifier key that goes
down within 350 ms of the trigger cancels it *silently*, "same path as key released before device ready:
hide overlay, delete nothing already archived", and the trigger is ignored until fully released.
"""

import asyncio
import dataclasses

import pytest

from localwhisper.controller import IDLE, Timings, default_recorder_factory
from localwhisper.daemon import Daemon, Options
from localwhisper.hotkey import EvdevReader
from tests.unit.test_hotkey import RCTRL, Bus
from tests.unit.uiwire import FakeShell, log_text, until
from tests.audit.test_audit_failures import AUDIO, FAST, HELLO

KEY_C = 46


@pytest.fixture(autouse=True)
def isolated_tools(monkeypatch, tmp_path):
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))


def reader_for(bus):
    return lambda ctl, tracker: EvdevReader.for_controller(ctl, tracker, lister=bus.lister, opener=bus.opener,
                                                           rescan_secs=60.0, poll_secs=0.01)


@pytest.mark.xfail(strict=True, raises=AssertionError,
                   reason="AUDIT DEV-5 (hotkey.py:385, daemon.py:328): a chord-guard cancel after READY takes the normal "
                          "stop path (Pop, Tink, finalization) instead of the silent warm-up-cancel path of SPEC 4.2")
def test_a_quick_right_ctrl_shortcut_cancels_the_dictation_without_inserting_or_transcribing(run):
    async def body():
        bus = Bus()
        kb = bus.add("AT keyboard")
        timings = dataclasses.replace(FAST, warmup_attempt_secs=5.0)
        d = Daemon(Options(test_hooks=True, hotkey=True), timings=timings, hotkey_factory=reader_for(bus),
                   recorder_factory=default_recorder_factory(source=f"file:{HELLO}", speed=1),
                   focus_active_secs=0.01, focus_idle_secs=0.01)
        await d.start()
        try:
            shell = await FakeShell.connect(caps=("overlay", "menu", "notify"))
            ctl = d.controller
            kb.press(RCTRL)
            await until(lambda: ctl.is_recording, 10)           # READY came before the chord key
            kb.press(KEY_C)                                      # Ctrl+C with the right Ctrl
            kb.release(KEY_C)
            await until(lambda: ctl.phase == IDLE, 10)
            kb.release(RCTRL)
            await asyncio.sleep(0.6)
            assert d.memory.inserts == []
            assert not ctl.is_recording and not ctl.is_warming_up
            log = log_text()
            assert "another key went down right after the trigger - treated as a shortcut, cancelled" in log
            sounds = list(d.sounds)
            print("AUDIT chord-after-READY: sounds=%s overlay=%s log_tail=%s" % (
                sounds, shell.texts(), [line for line in log.splitlines() if "final:" in line or "recording:" in line]))
            # SPEC 4.2: silently. A shortcut must not play the stop chime or run a finalization.
            assert "final: gen" not in log and sounds.count("Tink") <= 1 and "Glass" not in sounds
            await shell.close()
        finally:
            bus.close_all()
            await d.stop()
    run(body(), timeout=60)
