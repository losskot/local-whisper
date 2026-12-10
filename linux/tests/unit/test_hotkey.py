"""The hotkey (SPEC 4.2, ARCHITECTURE 3.2, PLAN T9): TriggerSpec, the pure HoldTracker, and the
EvdevReader driven by scripted fake devices.

No test opens a real /dev/input device. A `Bus` holds fake hardware; its `lister` and `opener`
replace `evdev.list_devices` and `evdev.InputDevice`. A handle has a real file descriptor (a
pipe) so the reader's `loop.add_reader` path runs for real. Hardware can be "grabbed by another
program" (VocaLinux): its key state still changes and `active_keys()` still reports it, but no
events are delivered. A handle's `grab()` records the call and raises, and every rig asserts at
the end that nothing grabbed a device.
"""

import asyncio
import contextlib
import errno
import io
import os
import re
import time
from pathlib import Path

import pytest

from localwhisper import hotkey, paths
from localwhisper.controller import Controller, Timings
from localwhisper.hotkey import (CANCEL, PRESS, RELEASE, EvdevReader, HoldTracker, TriggerSpec)

LOCALWHISPER = Path(hotkey.__file__).resolve().parent

# evdev codes
A, C, ENTER, SPACE, Z = 30, 46, 28, 57, 44
LCTRL, RCTRL, LALT, RALT, LSHIFT, RSHIFT, LMETA, RMETA = 29, 97, 56, 100, 42, 54, 125, 126
F9, CAPSLOCK = 67, 58
BTN_LEFT = 272
KEYBOARD_CAPS = frozenset({A, C, Z, ENTER, SPACE, LCTRL, RCTRL, LALT, RALT, LSHIFT, RSHIFT, LMETA, RMETA, F9, CAPSLOCK})
MOUSE_CAPS = frozenset({BTN_LEFT, 273, 274})
HEADSET_CAPS = frozenset({113, 114, 115, 164, 165})
POWER_CAPS = frozenset({116})


def log_text():
    try:
        return paths.log_file().read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""


async def until(predicate, timeout=3.0):
    end = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > end:
            raise AssertionError("condition not reached in time; log:\n" + log_text())
        await asyncio.sleep(0.002)


async def flush(secs=0.03):
    await asyncio.sleep(secs)


# ------------------------------------------------------------------ fake hardware

class Event:
    def __init__(self, code, value, type=1):
        self.type, self.code, self.value = type, code, value


class Hardware:
    """One device on the bus. `down` is its true key state (what EVIOCGKEY reports)."""

    def __init__(self, bus, path, name, keys):
        self.bus, self.path, self.name, self.keys = bus, path, name, frozenset(keys)
        self.down = set()
        self.handles = []
        self.gone = False
        self.denied = False
        self.grabbed_by_other = False       # another program holds an exclusive grab: no events for us

    def _deliver(self, code, value):
        if self.grabbed_by_other:
            return
        for handle in self.handles:
            handle.push(Event(code, value))

    def press(self, code):
        self.down.add(code)
        self._deliver(code, 1)

    def release(self, code):
        self.down.discard(code)
        self._deliver(code, 0)

    def repeat(self, code):
        self._deliver(code, 2)

    def overflow(self):
        """The kernel's event buffer overflowed: the next read starts with SYN_DROPPED."""
        for handle in self.handles:
            handle.push(Event(3, 0, type=0))

    def unplug(self):
        """The device disappears with keys possibly down; open handles become readable and fail."""
        self.gone = True
        for handle in self.handles:
            handle.wake()


class Handle:
    """What `evdev.InputDevice(path)` returns: the methods and attributes the reader may use."""

    def __init__(self, hw):
        self.hw = hw
        self.path, self.name = hw.path, hw.name
        self._r, self._w = os.pipe()
        os.set_blocking(self._r, False)
        os.set_blocking(self._w, False)
        self.fd = self._r
        self._queue = []
        self.reads = 0
        self.snapshots = 0
        self.closed = False
        hw.handles.append(self)

    def push(self, event):
        self._queue.append(event)
        self.wake()

    def wake(self):
        if not self.closed:
            with contextlib.suppress(BlockingIOError):
                os.write(self._w, b"x")

    def capabilities(self):
        return {0: [0, 1], 1: sorted(self.hw.keys)}

    def read(self):
        self.reads += 1
        if self.hw.gone:
            raise OSError(errno.ENODEV, "No such device")
        with contextlib.suppress(BlockingIOError):
            os.read(self._r, 4096)
        if not self._queue:
            raise BlockingIOError(errno.EAGAIN, "no events")
        events, self._queue = self._queue, []
        yield from events

    def active_keys(self):
        self.snapshots += 1
        if self.hw.gone:
            raise OSError(errno.ENODEV, "No such device")
        return sorted(self.hw.down)

    def close(self):
        if self.closed:
            return
        self.closed = True
        for fd in (self._r, self._w):
            with contextlib.suppress(OSError):
                os.close(fd)
        if self in self.hw.handles:
            self.hw.handles.remove(self)

    def grab(self, *a, **kw):
        self.hw.bus.grab_calls.append(self.path)
        raise AssertionError("a device must never be grabbed")

    ungrab = grab


class Bus:
    def __init__(self):
        self.hardware = {}
        self.grab_calls = []
        self._next = 2

    def add(self, name, keys=KEYBOARD_CAPS, path=None):
        if path is None:
            path = f"/dev/input/event{self._next}"
            self._next += 1
        hw = Hardware(self, path, name, keys)
        self.hardware[path] = hw
        return hw

    def remove(self, hw):
        hw.unplug()
        self.hardware.pop(hw.path, None)

    def lister(self):
        return [p for p, hw in self.hardware.items() if not hw.gone]

    def opener(self, path):
        hw = self.hardware.get(path)
        if hw is None or hw.gone:
            raise FileNotFoundError(errno.ENOENT, "no such device", path)
        if hw.denied:
            raise PermissionError(errno.EACCES, "permission denied", path)
        return Handle(hw)

    def close_all(self):
        for hw in self.hardware.values():
            for handle in list(hw.handles):
                handle.close()


class Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


class Rig:
    def __init__(self, spec="rightctrl", guard=350, *, rescan=60.0, poll=60.0, active=None, **kw):
        self.bus = Bus()
        self.clk = Clock()
        self.calls = []
        self.tracker = HoldTracker(TriggerSpec.parse(spec), guard)
        self.reader = EvdevReader(
            self.tracker, lambda: self.calls.append(PRESS), lambda: self.calls.append(RELEASE),
            on_cancel=lambda: self.calls.append(CANCEL), is_active=active,
            lister=self.bus.lister, opener=self.bus.opener, rescan_secs=rescan, poll_secs=poll,
            clock=self.clk, **kw)

    @contextlib.asynccontextmanager
    async def running(self):
        self.reader.start()
        try:
            yield self
        finally:
            self.reader.stop()
            self.bus.close_all()
            assert self.bus.grab_calls == [], "the reader grabbed a device"

    async def at(self, t, hw, action, code):
        """Perform `action` ('press', 'release') on `hw` with the clock at `t`, then let the loop run."""
        self.clk.now = t
        getattr(hw, action)(code)
        await flush()


# ================================================================== TriggerSpec

def test_trigger_default_is_rightctrl():
    for text in (None, "", "   "):
        spec = TriggerSpec.parse(text)
        assert spec.names == ("rightctrl",) and spec.codes == (RCTRL,)
        assert spec.label == "right Control" and str(spec) == "rightctrl"


def test_trigger_parses_a_plus_combo_and_labels_it():
    spec = TriggerSpec.parse("leftctrl+leftalt")
    assert spec.codes == (LCTRL, LALT) and spec.keys == {LCTRL, LALT}
    assert spec.label == "left Control + left Alt" and str(spec) == "leftctrl+leftalt"


def test_trigger_accepts_every_modifier_name():
    codes = {n: TriggerSpec.parse(n).codes[0] for n in hotkey.MODIFIERS}
    assert codes == {"leftctrl": 29, "rightctrl": 97, "leftalt": 56, "rightalt": 100,
                     "leftmeta": 125, "rightmeta": 126, "leftshift": 42, "rightshift": 54}


def test_trigger_accepts_any_evdev_key_name_case_and_spaces_tolerated():
    spec = TriggerSpec.parse(" LeftCtrl + F9 ")
    assert spec.names == ("leftctrl", "f9") and spec.codes == (LCTRL, F9) and spec.label == "left Control + F9"
    assert TriggerSpec.parse("capslock").codes == (CAPSLOCK,)


@pytest.mark.parametrize("bad", ["banana", "rightctrl+", "+rightctrl", "rightctrl++leftalt", "key_a", "right ctrl",
                                 "max", "cnt", "rightctrl;rm"])
def test_trigger_rejects_unknown_names_and_empty_parts(bad):
    with pytest.raises(ValueError):
        TriggerSpec.parse(bad)


def test_trigger_drops_a_repeated_key():
    assert TriggerSpec.parse("rightctrl+rightctrl").names == ("rightctrl",)


def test_load_spec_reads_the_trigger_file_and_falls_back_with_a_log_line(lw_dirs):
    (lw_dirs.home / "trigger").write_text("leftalt\n")
    assert hotkey.load_spec().codes == (LALT,)
    (lw_dirs.home / "trigger").write_text("not-a-key\n")        # config rejects it
    assert hotkey.load_spec().codes == (RCTRL,)
    (lw_dirs.home / "trigger").write_text("max\n")               # config accepts it, the parser does not
    assert hotkey.load_spec().codes == (RCTRL,)
    assert "trigger: invalid trigger 'max'" in log_text()


def test_tracker_from_config_takes_the_chord_guard_from_api_json(lw_dirs):
    assert hotkey.tracker_from_config().chord_guard_ms == 350
    (lw_dirs.home / "api.json").write_text('{"chord_guard_ms": 0}')
    assert hotkey.tracker_from_config().chord_guard_ms == 0


# ================================================================== HoldTracker (pure)

def tracker(spec="rightctrl", guard=350, devices=("kb",)):
    t = HoldTracker(TriggerSpec.parse(spec), guard)
    for dev in devices:
        assert t.add_device(dev, (), 0.0) == []
    return t


def test_rightctrl_alone_triggers():
    t = tracker()
    assert t.key("kb", RCTRL, 1, 1.0) == [PRESS]
    assert t.trigger_held() and t.active
    assert t.key("kb", RCTRL, 2, 1.1) == []                       # autorepeat is not a second press
    assert t.key("kb", RCTRL, 0, 2.0) == [RELEASE]
    assert not t.trigger_held() and t.state == HoldTracker.IDLE


def test_a_combo_triggers_only_when_both_keys_are_down_and_not_on_either_alone():
    t = tracker("leftctrl+leftalt")
    assert t.key("kb", LCTRL, 1, 1.0) == []
    assert not t.trigger_held()
    assert t.key("kb", LCTRL, 0, 1.1) == []
    assert t.key("kb", LALT, 1, 2.0) == []
    assert t.key("kb", LALT, 0, 2.1) == []
    assert t.key("kb", LCTRL, 1, 3.0) == [] and t.key("kb", LALT, 1, 3.1) == [PRESS]
    assert t.key("kb", LCTRL, 0, 4.0) == [RELEASE]                # either key going up ends it
    assert t.key("kb", LALT, 0, 4.1) == []
    assert t.key("kb", LALT, 1, 5.0) == [] and t.key("kb", LCTRL, 1, 5.1) == [PRESS]   # the other order too


def test_the_right_hand_twin_of_a_left_hand_trigger_does_not_fire():
    t = tracker("leftctrl")
    assert t.key("kb", RCTRL, 1, 1.0) == []
    assert not t.trigger_held() and not t.active
    assert t.key("kb", RCTRL, 0, 1.2) == []
    t = tracker("rightalt")
    assert t.key("kb", LALT, 1, 1.0) == [] and not t.trigger_held()


def test_unrelated_keys_held_at_the_same_time_do_not_block():
    t = tracker()
    assert t.key("kb", A, 1, 0.0) == []                           # held before the trigger
    assert t.key("kb", RCTRL, 1, 5.0) == [PRESS]
    assert t.key("kb", A, 2, 5.05) == []                          # its autorepeat inside the guard window is not a new key
    assert t.key("kb", A, 0, 5.1) == []                           # releasing it is not a chord either
    assert t.active
    assert t.key("kb", RCTRL, 0, 6.0) == [RELEASE]


def test_the_chord_guard_cancels_when_a_non_modifier_goes_down_within_350_ms_and_ignores_the_hold_until_released():
    t = tracker()
    assert t.key("kb", RCTRL, 1, 10.0) == [PRESS]
    assert t.key("kb", C, 1, 10.1) == [CANCEL]
    assert t.state == HoldTracker.BLOCKED and t.trigger_held()    # still physically held
    assert t.key("kb", C, 0, 10.2) == []
    assert t.key("kb", A, 1, 10.3) == [] and t.key("kb", A, 0, 10.4) == []
    assert t.key("kb", RCTRL, 0, 11.0) == []                      # the cancel was the release: no second one
    assert t.state == HoldTracker.IDLE
    assert t.key("kb", RCTRL, 1, 12.0) == [PRESS]                 # armed again


def test_the_chord_guard_hold_is_ignored_until_every_trigger_key_is_up():
    t = tracker("leftctrl+leftalt")
    t.key("kb", LCTRL, 1, 0.0)
    assert t.key("kb", LALT, 1, 0.01) == [PRESS]
    assert t.key("kb", C, 1, 0.05) == [CANCEL]
    assert t.key("kb", LALT, 0, 0.5) == []
    assert t.key("kb", LALT, 1, 0.6) == []                        # ctrl is still down: still the same hold
    assert t.key("kb", LALT, 0, 0.7) == [] and t.key("kb", LCTRL, 0, 0.8) == []
    assert t.key("kb", LCTRL, 1, 1.0) == [] and t.key("kb", LALT, 1, 1.1) == [PRESS]


def test_the_chord_guard_window_is_350_ms_from_the_trigger_going_down():
    t = tracker()
    t.key("kb", RCTRL, 1, 50.0)
    assert t.key("kb", C, 1, 50.351) == []                        # too late: an ordinary Ctrl+key after the window
    assert t.active
    assert t.key("kb", RCTRL, 0, 51.0) == [RELEASE]
    t = tracker()
    t.key("kb", RCTRL, 1, 0.0)
    assert t.key("kb", C, 1, 0.35) == [CANCEL]                    # exactly 350 ms is still inside
    t = tracker()
    t.key("kb", RCTRL, 1, 70.0)
    assert t.key("kb", C, 1, 70.349) == [CANCEL]


def test_the_chord_guard_ignores_modifier_keys_and_can_be_disabled():
    t = tracker()
    t.key("kb", RCTRL, 1, 0.0)
    for code in (LSHIFT, RSHIFT, LALT, RALT, LCTRL, LMETA, RMETA):
        assert t.key("kb", code, 1, 0.1) == []
    assert t.active
    t = tracker(guard=0)
    t.key("kb", RCTRL, 1, 0.0)
    assert t.key("kb", C, 1, 0.01) == [] and t.active


def test_a_non_modifier_key_that_belongs_to_the_trigger_is_not_a_chord():
    t = tracker("leftctrl+f9")
    assert t.key("kb", LCTRL, 1, 0.0) == []
    assert t.key("kb", F9, 1, 0.05) == [PRESS]
    assert t.key("kb", C, 1, 0.1) == [CANCEL]                     # any other key still is
    t = tracker("capslock")
    assert t.key("kb", CAPSLOCK, 1, 0.0) == [PRESS]


def test_a_second_keyboard_holding_the_key_keeps_the_union_held():
    t = tracker(devices=("kb1", "kb2"))
    assert t.key("kb1", RCTRL, 1, 1.0) == [PRESS]
    assert t.key("kb2", RCTRL, 1, 1.1) == []
    assert t.held == {RCTRL}
    assert t.key("kb1", RCTRL, 0, 2.0) == [] and t.trigger_held() and t.active
    assert t.key("kb2", RCTRL, 0, 3.0) == [RELEASE]


def test_the_union_releases_only_when_every_device_has_released():
    t = tracker("leftctrl+leftalt", devices=("kb1", "kb2"))
    assert t.key("kb1", LCTRL, 1, 1.0) == []
    assert t.key("kb2", LALT, 1, 1.1) == [PRESS]                  # a combo may span two devices
    assert t.key("kb2", LALT, 0, 2.0) == [RELEASE]
    assert t.key("kb1", LCTRL, 0, 2.1) == []


def test_device_removal_while_held_counts_as_released():
    t = tracker(devices=("kb1", "kb2"))
    t.key("kb1", RCTRL, 1, 1.0)
    assert t.remove_device("kb1", 2.0) == [RELEASE]
    assert not t.trigger_held() and t.devices == ["kb2"]
    t.key("kb1", RCTRL, 1, 3.0)                                   # events of a removed device are ignored
    assert not t.trigger_held()
    assert t.remove_device("nope", 4.0) == []                     # unknown device: harmless


def test_removal_of_one_of_two_holders_does_not_release():
    t = tracker(devices=("kb1", "kb2"))
    t.key("kb1", RCTRL, 1, 1.0)
    t.key("kb2", RCTRL, 1, 1.1)
    assert t.remove_device("kb1", 2.0) == [] and t.active
    assert t.remove_device("kb2", 2.1) == [RELEASE]


def test_a_trigger_already_held_when_a_device_appears_is_not_a_press():
    t = HoldTracker(TriggerSpec.parse("rightctrl"))
    assert t.add_device("kb", [RCTRL], 1.0) == []
    assert t.state == HoldTracker.BLOCKED and t.trigger_held()
    assert t.key("kb", RCTRL, 0, 2.0) == [] and t.state == HoldTracker.IDLE
    assert t.key("kb", RCTRL, 1, 3.0) == [PRESS]


def test_a_device_that_appears_during_a_hold_changes_nothing():
    t = tracker(devices=("kb1",))
    t.key("kb1", RCTRL, 1, 1.0)
    assert t.add_device("kb2", [RCTRL], 1.5) == [] and t.active
    assert t.add_device("kb3", [], 1.6) == [] and t.active
    assert t.key("kb1", RCTRL, 0, 2.0) == [] and t.active          # kb2 still holds it
    assert t.remove_device("kb2", 3.0) == [RELEASE]


def test_confirm_drops_keys_the_device_no_longer_reports_and_never_adopts_new_ones():
    t = tracker()
    t.key("kb", RCTRL, 1, 1.0)
    assert t.confirm("kb", [RCTRL], 1.1) == []                    # still down
    assert t.confirm("kb", [], 1.2) == [RELEASE]                  # the release was never delivered
    assert t.confirm("kb", [RCTRL], 1.3) == [] and not t.trigger_held()    # a snapshot cannot start a hold
    assert t.state == HoldTracker.IDLE
    assert t.confirm("ghost", [], 1.4) == []


def test_events_for_an_unknown_device_are_ignored():
    t = HoldTracker(TriggerSpec.parse("rightctrl"))
    assert t.key("kb", RCTRL, 1, 1.0) == [] and not t.trigger_held()


# ================================================================== discovery

def test_discovery_picks_keyboards_by_capabilities_and_skips_ydotoold():
    bus = Bus()
    bus.add("AT Raw Set 2 keyboard")
    bus.add("Logitech M720 Triathlon", KEYBOARD_CAPS | MOUSE_CAPS)
    bus.add("Generic USB mouse", MOUSE_CAPS)
    bus.add("Generic AB13X USB Audio", HEADSET_CAPS)
    bus.add("Power Button", POWER_CAPS)
    bus.add("ydotoold virtual device", KEYBOARD_CAPS)
    bus.add("HD-Audio Generic Rear Mic", ())
    found = hotkey.scan_keyboards(lister=bus.lister, opener=bus.opener)
    assert [info.name for _dev, info in found] == ["AT Raw Set 2 keyboard", "Logitech M720 Triathlon"]
    bus.close_all()
    assert all(not hw.handles for hw in bus.hardware.values()), "rejected devices were left open"


def test_discovery_also_takes_a_device_that_offers_a_trigger_key():
    bus = Bus()
    bus.add("Power Button", POWER_CAPS)
    bus.add("Asus WMI hotkeys", {113, 114, 115})
    names = lambda codes: [i.name for _d, i in hotkey.scan_keyboards(lister=bus.lister, opener=bus.opener, trigger_codes=codes)]
    assert names(()) == []
    assert names((116,)) == ["Power Button"]
    assert names((114,)) == ["Asus WMI hotkeys"]


def test_discovery_keeps_the_vocalinux_clones_and_the_physical_keyboards_but_not_a_ydotoold_clone():
    bus = Bus()
    bus.add("AT Raw Set 2 keyboard")
    bus.add("AT Raw Set 2 keyboard (vocalinux)")
    bus.add("ydotoold virtual device")
    bus.add("ydotoold virtual device (vocalinux)")
    names = [i.name for _d, i in hotkey.scan_keyboards(lister=bus.lister, opener=bus.opener)]
    assert names == ["AT Raw Set 2 keyboard", "AT Raw Set 2 keyboard (vocalinux)"]
    bus.close_all()


def test_discovery_orders_by_event_number_and_reports_devices_it_cannot_open():
    bus = Bus()
    bus.add("kb10", path="/dev/input/event10")
    bus.add("kb2", path="/dev/input/event2")
    bus.add("locked", path="/dev/input/event5").denied = True
    seen = []
    found = hotkey.scan_keyboards(lister=bus.lister, opener=bus.opener, on_error=lambda p, e: seen.append((p, type(e))))
    assert [i.path for _d, i in found] == ["/dev/input/event2", "/dev/input/event10"]
    assert seen == [("/dev/input/event5", PermissionError)]
    bus.close_all()


# ================================================================== EvdevReader: events

def test_a_real_event_stream_through_add_reader_presses_and_releases(run):
    async def body():
        rig = Rig()
        kb = rig.bus.add("AT Raw Set 2 keyboard")
        async with rig.running():
            await rig.at(1.0, kb, "press", RCTRL)
            assert rig.calls == [PRESS] and rig.reader.trigger_held()
            await rig.at(2.0, kb, "release", RCTRL)
            assert rig.calls == [PRESS, RELEASE] and not rig.reader.trigger_held()
    run(body())


def test_rightctrl_alone_triggers_but_unrelated_keys_and_the_left_twin_do_not(run):
    async def body():
        rig = Rig()
        kb = rig.bus.add("kb")
        async with rig.running():
            for code in (A, LCTRL, LALT, RALT, RSHIFT):
                await rig.at(1.0, kb, "press", code)
                await rig.at(1.1, kb, "release", code)
            assert rig.calls == []
            await rig.at(2.0, kb, "press", A)                  # held while the trigger goes down
            await rig.at(3.0, kb, "press", RCTRL)
            assert rig.calls == [PRESS]
    run(body())


def test_a_combo_trigger_across_two_keyboards_through_the_reader(run):
    async def body():
        rig = Rig("leftctrl+leftalt")
        kb1, kb2 = rig.bus.add("kb one"), rig.bus.add("kb two")
        async with rig.running():
            await rig.at(1.0, kb1, "press", LCTRL)
            assert rig.calls == []
            await rig.at(1.1, kb2, "press", LALT)
            assert rig.calls == [PRESS]
            await rig.at(2.0, kb1, "release", LCTRL)
            assert rig.calls == [PRESS, RELEASE]
    run(body())


def test_the_chord_guard_cancels_through_the_reader_and_ignores_the_hold(run):
    async def body():
        rig = Rig()
        kb = rig.bus.add("kb")
        async with rig.running():
            await rig.at(10.0, kb, "press", RCTRL)
            await rig.at(10.1, kb, "press", C)
            assert rig.calls == [PRESS, CANCEL]
            await rig.at(10.2, kb, "release", C)
            await rig.at(11.0, kb, "release", RCTRL)
            assert rig.calls == [PRESS, CANCEL]                # no release after the cancel
            await rig.at(12.0, kb, "press", RCTRL)
            assert rig.calls == [PRESS, CANCEL, PRESS]
    run(body())


def test_a_cancel_reaches_on_release_when_no_on_cancel_is_given(run):
    async def body():
        calls = []
        bus, clk = Bus(), Clock()
        reader = EvdevReader(HoldTracker(TriggerSpec.parse("rightctrl")), lambda: calls.append("p"),
                             lambda: calls.append("r"), lister=bus.lister, opener=bus.opener,
                             rescan_secs=60, poll_secs=60, clock=clk)
        kb = bus.add("kb")
        reader.start()
        try:
            kb.press(RCTRL)
            await flush()
            kb.press(C)
            await flush()
            assert calls == ["p", "r"]
        finally:
            reader.stop()
            bus.close_all()
    run(body())


def test_a_trigger_already_held_at_start_does_not_start_a_dictation(run):
    async def body():
        rig = Rig()
        kb = rig.bus.add("kb")
        kb.down.add(RCTRL)
        async with rig.running():
            assert rig.calls == [] and rig.reader.trigger_held()
            await rig.at(2.0, kb, "release", RCTRL)
            assert rig.calls == []
            await rig.at(3.0, kb, "press", RCTRL)
            assert rig.calls == [PRESS]
    run(body())


def test_every_event_handler_failure_is_logged_and_the_reader_keeps_going(run):
    async def body():
        rig = Rig()
        calls = []

        def boom():
            calls.append("boom")
            raise RuntimeError("controller exploded")
        rig.reader._callbacks[PRESS] = boom
        kb = rig.bus.add("kb")
        async with rig.running():
            await rig.at(1.0, kb, "press", RCTRL)
            await rig.at(2.0, kb, "release", RCTRL)
            await rig.at(3.0, kb, "press", RCTRL)
            assert calls == ["boom", "boom"] and rig.calls == [RELEASE]
        assert "hotkey: press handler failed (RuntimeError: controller exploded)" in log_text()
    run(body())


def test_log_lines_name_devices_and_transitions_but_never_keys(run):
    async def body():
        rig = Rig()
        kb = rig.bus.add("AT Raw Set 2 keyboard")
        async with rig.running():
            await rig.at(1.0, kb, "press", A)
            await rig.at(1.1, kb, "release", A)
            await rig.at(2.0, kb, "press", RCTRL)
            await rig.at(2.1, kb, "press", C)
            await rig.at(3.0, kb, "release", RCTRL)
        text = log_text()
        assert "hotkey: trigger=rightctrl chord_guard=350ms, reading 1 keyboard(s): AT Raw Set 2 keyboard" in text
        assert "hotkey: trigger down" in text and "hotkey: another key went down right after the trigger" in text
        assert "KEY_" not in text and not re.search(r"\bcode\b|keycode", text)
    run(body())


# ================================================================== EvdevReader: VocaLinux, hot-plug, vanishing devices

def test_with_vocalinux_stopped_the_physical_keyboard_delivers_the_events(run):
    async def body():
        rig = Rig()
        physical = rig.bus.add("AT Raw Set 2 keyboard")
        async with rig.running():
            assert [n for _p, n in rig.reader.devices] == ["AT Raw Set 2 keyboard"]
            await rig.at(1.0, physical, "press", RCTRL)
            await rig.at(2.0, physical, "release", RCTRL)
            assert rig.calls == [PRESS, RELEASE]
    run(body())


def test_with_vocalinux_running_the_clone_delivers_the_events_and_the_quiet_physical_device_does_no_harm(run):
    async def body():
        rig = Rig()
        physical = rig.bus.add("AT Raw Set 2 keyboard")
        physical.grabbed_by_other = True                       # VocaLinux holds the exclusive grab
        clone = rig.bus.add("AT Raw Set 2 keyboard (vocalinux)")
        async with rig.running():
            assert len(rig.reader.devices) == 2                # both are read; neither is grabbed by us
            physical.down.add(RCTRL)                           # the real key goes down: no event for us ...
            await rig.at(1.0, clone, "press", RCTRL)           # ... but VocaLinux re-emits it on the clone
            assert rig.calls == [PRESS]
            physical.down.discard(RCTRL)
            await rig.at(2.0, clone, "release", RCTRL)
            assert rig.calls == [PRESS, RELEASE]
            await rig.at(3.0, clone, "press", C)               # ordinary typing through the clone is not a trigger
            assert rig.calls == [PRESS, RELEASE]
    run(body())


def test_vocalinux_starting_while_the_daemon_runs_is_picked_up_by_the_rescan(run):
    async def body():
        rig = Rig()
        physical = rig.bus.add("AT Raw Set 2 keyboard")
        async with rig.running():
            await rig.at(1.0, physical, "press", RCTRL)
            await rig.at(2.0, physical, "release", RCTRL)
            assert rig.calls == [PRESS, RELEASE]
            physical.grabbed_by_other = True                   # VocaLinux starts: grabs ...
            clone = rig.bus.add("AT Raw Set 2 keyboard (vocalinux)")   # ... and creates its clone
            rig.reader.rescan()
            assert {n for _p, n in rig.reader.devices} == {"AT Raw Set 2 keyboard", "AT Raw Set 2 keyboard (vocalinux)"}
            await rig.at(3.0, clone, "press", RCTRL)
            await rig.at(4.0, clone, "release", RCTRL)
            assert rig.calls == [PRESS, RELEASE, PRESS, RELEASE]
        assert "reader attached: AT Raw Set 2 keyboard (vocalinux)" in log_text()
    run(body())


def test_vocalinux_stopping_while_the_trigger_is_held_releases_it_and_the_physical_keyboard_takes_over(run):
    async def body():
        rig = Rig()
        physical = rig.bus.add("AT Raw Set 2 keyboard")
        physical.grabbed_by_other = True
        clone = rig.bus.add("AT Raw Set 2 keyboard (vocalinux)")
        async with rig.running():
            await rig.at(1.0, clone, "press", RCTRL)
            physical.down.add(RCTRL)                           # the real key is down too, but its event was not delivered
            assert rig.calls == [PRESS]
            rig.bus.remove(clone)                              # VocaLinux exits: the clone vanishes, the grab is dropped
            physical.grabbed_by_other = False
            await until(lambda: rig.calls == [PRESS, RELEASE])  # a vanished device counts as released
            await rig.at(2.0, physical, "release", RCTRL)
            assert rig.calls == [PRESS, RELEASE]
            await rig.at(3.0, physical, "press", RCTRL)        # the physical device delivers events again
            await rig.at(4.0, physical, "release", RCTRL)
            assert rig.calls == [PRESS, RELEASE, PRESS, RELEASE]
    run(body())


def test_the_poll_catches_a_release_that_an_exclusive_grab_swallowed(run):
    async def body():
        rig = Rig(poll=0.01)
        physical = rig.bus.add("AT Raw Set 2 keyboard")
        async with rig.running():
            await rig.at(1.0, physical, "press", RCTRL)
            assert rig.calls == [PRESS]
            physical.grabbed_by_other = True                   # another program grabs mid-hold
            physical.release(RCTRL)                            # the release event is lost to us
            await until(lambda: rig.calls == [PRESS, RELEASE])
            assert not rig.reader.trigger_held()
    run(body())


def test_the_poll_runs_only_while_the_dictation_is_active_or_the_trigger_is_held(run):
    async def body():
        state = {"active": False}
        rig = Rig(poll=0.01, active=lambda: state["active"])
        kb = rig.bus.add("kb")
        async with rig.running():
            handle = kb.handles[0]
            await flush(0.1)
            idle_reads = handle.snapshots
            await flush(0.1)
            assert handle.snapshots == idle_reads             # idle: nothing re-read every 0.1 s
            state["active"] = True                             # warming up or recording
            await until(lambda: handle.snapshots > idle_reads + 3)
            state["active"] = False
            await flush(0.05)
            after = handle.snapshots
            await flush(0.1)
            assert handle.snapshots == after
            await rig.at(1.0, kb, "press", RCTRL)              # a held trigger polls as well
            held_base = handle.snapshots
            await until(lambda: handle.snapshots > held_base + 3)
    run(body())


def test_syn_dropped_reconciles_with_the_live_key_state(run):
    async def body():
        rig = Rig()                                            # poll off: only the SYN_DROPPED can notice
        kb = rig.bus.add("kb")
        async with rig.running():
            await rig.at(1.0, kb, "press", RCTRL)
            assert rig.calls == [PRESS]
            kb.grabbed_by_other = True
            kb.release(RCTRL)                                  # lost
            kb.grabbed_by_other = False
            kb.overflow()
            await until(lambda: rig.calls == [PRESS, RELEASE])
    run(body())


def test_a_device_that_fails_while_the_trigger_is_held_counts_as_released(run):
    async def body():
        rig = Rig()
        kb = rig.bus.add("kb")
        other = rig.bus.add("other kb")
        async with rig.running():
            await rig.at(1.0, kb, "press", RCTRL)
            assert rig.calls == [PRESS]
            kb.unplug()                                         # fd becomes readable, read() fails with ENODEV
            await until(lambda: rig.calls == [PRESS, RELEASE])
            assert [n for _p, n in rig.reader.devices] == ["other kb"]
            assert other.handles
        assert "reader detached: kb (/dev/input/event2): read failed (OSError)" in log_text()
    run(body())


def test_a_device_missing_from_the_rescan_counts_as_released(run):
    async def body():
        rig = Rig()
        kb = rig.bus.add("kb")
        async with rig.running():
            await rig.at(1.0, kb, "press", RCTRL)
            kb.gone = True                                      # unplugged without waking the fd
            rig.reader.rescan()
            assert rig.calls == [PRESS, RELEASE] and rig.reader.devices == []
        assert "device removed" in log_text()
    run(body())


def test_active_keys_failing_in_the_poll_detaches_the_device_and_releases(run):
    async def body():
        rig = Rig(poll=0.01)
        kb = rig.bus.add("kb")
        async with rig.running():
            await rig.at(1.0, kb, "press", RCTRL)
            kb.gone = True
            await until(lambda: rig.calls == [PRESS, RELEASE])
    run(body())


def test_a_keyboard_plugged_in_later_is_attached_by_the_timer_rescan(run):
    async def body():
        rig = Rig(rescan=0.02)
        async with rig.running():
            assert rig.reader.devices == []
            kb = rig.bus.add("Logitech K400 Plus")
            await until(lambda: rig.reader.devices == [(kb.path, "Logitech K400 Plus")])
            await rig.at(1.0, kb, "press", RCTRL)
            assert rig.calls == [PRESS]
            rig.bus.remove(kb)
            await until(lambda: rig.calls == [PRESS, RELEASE])
            again = rig.bus.add("Logitech K400 Plus", path="/dev/input/event9")
            await until(lambda: rig.reader.devices == [(again.path, "Logitech K400 Plus")])
        text = log_text()
        assert "reader attached: Logitech K400 Plus (/dev/input/event2)" in text
        assert "re-enabling reader for Logitech K400 Plus (/dev/input/event9)" in text
    run(body())


def test_no_keyboard_at_start_is_logged_once_and_reading_starts_when_one_appears(run):
    async def body():
        rig = Rig()
        async with rig.running():
            rig.reader.rescan()
            rig.reader.rescan()
            assert log_text().count("no readable keyboard device found") == 1
            kb = rig.bus.add("kb")
            rig.reader.rescan()
            await rig.at(1.0, kb, "press", RCTRL)
            assert rig.calls == [PRESS]
    run(body())


def test_an_unreadable_device_is_logged_once_and_the_others_still_work(run):
    async def body():
        rig = Rig()
        locked = rig.bus.add("locked keyboard")
        locked.denied = True
        kb = rig.bus.add("kb")
        async with rig.running():
            rig.reader.rescan()
            rig.reader.rescan()
            await rig.at(1.0, kb, "press", RCTRL)
            assert rig.calls == [PRESS]
        text = log_text()
        assert text.count(f"cannot open {locked.path} (PermissionError) - is the user in the input group?") == 1
    run(body())


def test_a_listing_failure_is_logged_once_and_does_not_stop_the_reader(run):
    async def body():
        rig = Rig()
        kb = rig.bus.add("kb")
        async with rig.running():
            real = rig.bus.lister
            rig.reader._lister = lambda: (_ for _ in ()).throw(OSError("boom"))
            rig.reader.rescan()
            rig.reader.rescan()
            assert log_text().count("cannot list input devices") == 1
            rig.reader._lister = real
            await rig.at(1.0, kb, "press", RCTRL)
            assert rig.calls == [PRESS]
    run(body())


def test_ydotoold_devices_are_never_read_so_synthetic_keys_never_trigger(run):
    async def body():
        rig = Rig()
        kb = rig.bus.add("kb")
        ydotool = rig.bus.add("ydotoold virtual device")
        async with rig.running():
            assert [n for _p, n in rig.reader.devices] == ["kb"] and not ydotool.handles
            ydotool.press(RCTRL)
            await flush()
            assert rig.calls == []
    run(body())


def test_stop_detaches_every_device_and_reports_nothing_more(run):
    async def body():
        rig = Rig()
        kb = rig.bus.add("kb")
        rig.reader.start()
        await rig.at(1.0, kb, "press", RCTRL)
        handle = kb.handles[0]
        rig.reader.stop()
        assert handle.closed and rig.reader.devices == []
        kb.press(C)
        await flush()
        assert rig.calls == [PRESS]
        rig.bus.close_all()
    run(body())


# ================================================================== wiring to the real Controller

class _Recorder:
    def __init__(self, out_dir, device, on_ready, on_exit):
        self.out_dir, self.on_ready, self.on_exit = out_dir, on_ready, on_exit
        self.running = False
        self.superseded = False
        self.terminations = 0

    async def start(self):
        self.running = True

    def interrupt(self):
        pass

    def terminate(self):
        if self.running:
            self.terminations += 1
            self.running = False

    def supersede(self):
        self.superseded = True

    def ready(self):
        self.on_ready(self)


class ControllerRig(Rig):
    def __init__(self, **kw):
        super().__init__(**kw)
        self.recorders = []

        def factory(out_dir, *, device=None, on_ready=None, on_exit=None):
            rec = _Recorder(out_dir, device, on_ready, on_exit)
            self.recorders.append(rec)
            return rec
        timings = Timings(warmup_attempt_secs=5.0, finalize_delay_secs=5.0, finalize_watchdog_secs=9.0)
        self.controller = Controller(recorder_factory=factory, play_sound=lambda *a: None, notify=lambda t: None,
                                     get_mic=lambda: None, trigger_held=self.tracker.trigger_held, timings=timings)
        self.reader = EvdevReader.for_controller(self.controller, self.tracker, lister=self.bus.lister,
                                                 opener=self.bus.opener, rescan_secs=60.0, poll_secs=60.0,
                                                 clock=self.clk)

    @contextlib.asynccontextmanager
    async def running(self):
        try:
            async with super().running():
                yield self
        finally:
            self.controller.shutdown()


def test_the_reader_drives_the_controller_press_then_release_cancels_the_warm_up(run):
    async def body():
        rig = ControllerRig()
        kb = rig.bus.add("kb")
        async with rig.running():
            await rig.at(1.0, kb, "press", RCTRL)
            await until(lambda: rig.controller.is_warming_up)
            assert rig.controller.trigger_held()
            await rig.at(1.2, kb, "release", RCTRL)
            assert not rig.controller.is_warming_up and not rig.controller.trigger_held()
            assert rig.recorders[0].terminations == 1
        assert "warmup: cancelled (key released before device ready)" in log_text()
    run(body())


def test_the_chord_guard_cancels_a_warm_up_through_the_controller(run):
    async def body():
        rig = ControllerRig()
        kb = rig.bus.add("kb")
        async with rig.running():
            await rig.at(1.0, kb, "press", RCTRL)
            await until(lambda: rig.controller.is_warming_up)
            await rig.at(1.1, kb, "press", C)                  # Ctrl+C: a shortcut, not a dictation
            assert not rig.controller.is_warming_up
            assert rig.controller.trigger_held()               # the key is still physically down
            await rig.at(1.5, kb, "release", RCTRL)
            await rig.at(2.0, kb, "release", C)
            await rig.at(3.0, kb, "press", RCTRL)              # the next clean press records again
            await until(lambda: rig.controller.is_warming_up)
        assert log_text().count("warmup: cancelled (key released before device ready)") == 1
    run(body())


def test_a_recording_follows_the_hold_and_stops_on_release(run):
    async def body():
        rig = ControllerRig()
        kb = rig.bus.add("kb")
        async with rig.running():
            await rig.at(1.0, kb, "press", RCTRL)
            await until(lambda: rig.controller.is_warming_up)
            rig.recorders[-1].ready()
            assert rig.controller.is_recording
            await rig.at(5.0, kb, "release", RCTRL)
            assert not rig.controller.is_recording and rig.controller.finalization_pending
    run(body())


def test_a_locked_recording_ignores_the_release_and_a_later_press_is_a_no_op(run):
    async def body():
        rig = ControllerRig()
        kb = rig.bus.add("kb")
        async with rig.running():
            await rig.at(1.0, kb, "press", RCTRL)
            await until(lambda: rig.controller.is_warming_up)
            rig.recorders[-1].ready()
            rig.controller.toggle_lock()
            assert rig.controller.recording_locked
            await rig.at(5.0, kb, "release", RCTRL)
            assert rig.controller.is_recording and not rig.controller.trigger_held()
            await rig.at(6.0, kb, "press", RCTRL)              # press while recording: a no-op
            await rig.at(7.0, kb, "release", RCTRL)
            assert rig.controller.is_recording and rig.controller.recording_locked
    run(body())


# ================================================================== read-only commands

def run_main(argv, bus):
    buf = io.StringIO()
    code = hotkey.main(argv, lister=bus.lister, opener=bus.opener, out=buf)
    return code, buf.getvalue()


def test_list_prints_one_line_per_keyboard_with_path_name_and_has_rightctrl_and_never_reads_events():
    bus = Bus()
    bus.add("AT Raw Set 2 keyboard", path="/dev/input/event2")
    bus.add("Logitech M720 Triathlon", KEYBOARD_CAPS | MOUSE_CAPS, path="/dev/input/event5")
    bus.add("Power Button", POWER_CAPS, path="/dev/input/event0")
    no_ctrl = bus.add("Tiny keyboard", {A, C, Z, ENTER, SPACE}, path="/dev/input/event7")
    code, out = run_main(["--list"], bus)
    assert code == 0
    assert out.splitlines() == [
        "/dev/input/event2\tAT Raw Set 2 keyboard\thas_rightctrl=True\thas_trigger=True",
        "/dev/input/event5\tLogitech M720 Triathlon\thas_rightctrl=True\thas_trigger=True",
        "/dev/input/event7\tTiny keyboard\thas_rightctrl=False\thas_trigger=False",
    ]
    assert all(h.reads == 0 for hw in bus.hardware.values() for h in hw.handles) and not no_ctrl.handles
    assert bus.grab_calls == []


def test_list_excludes_devices_named_ydotoold_virtual_device():
    bus = Bus()
    bus.add("AT Raw Set 2 keyboard")
    bus.add("ydotoold virtual device")
    bus.add("AT Raw Set 2 keyboard (vocalinux)")
    code, out = run_main(["--list"], bus)
    assert "ydotoold" not in out
    assert [line.split("\t")[1] for line in out.splitlines()] == ["AT Raw Set 2 keyboard", "AT Raw Set 2 keyboard (vocalinux)"]


def test_list_exits_1_when_no_keyboard_is_readable(capsys):
    bus = Bus()
    bus.add("locked", path="/dev/input/event3").denied = True
    code, out = run_main(["--list"], bus)
    assert code == 1 and out == ""
    assert "/dev/input/event3\tunreadable: PermissionError" in capsys.readouterr().err


def test_state_is_read_only_and_prints_held_modifiers_and_trigger_keys_by_name_but_other_keys_only_as_a_count():
    bus = Bus()
    kb = bus.add("AT Raw Set 2 keyboard", path="/dev/input/event2")
    code, out = run_main(["--state"], bus)
    assert code == 0
    assert out.splitlines() == [
        "trigger=rightctrl (right Control)",
        "/dev/input/event2\tAT Raw Set 2 keyboard\theld=[] other_keys_held=0",
        "held=[] other_keys_held=0",
        "trigger_held=False",
    ]
    kb.down.update({RCTRL, LSHIFT, A})
    code, out = run_main(["--state"], bus)
    assert out.splitlines()[-2:] == ["held=[KEY_LEFTSHIFT, KEY_RIGHTCTRL] other_keys_held=1", "trigger_held=True"]
    assert "KEY_A" not in out
    assert all(h.reads == 0 for hw in bus.hardware.values() for h in hw.handles)
    assert all(not hw.handles for hw in bus.hardware.values()), "handles were left open"


def test_state_unions_the_devices(lw_dirs):
    (lw_dirs.home / "trigger").write_text("leftctrl+leftalt\n")
    bus = Bus()
    bus.add("kb one").down.add(LCTRL)
    bus.add("kb two").down.add(LALT)
    code, out = run_main(["--state"], bus)
    assert "held=[KEY_LEFTCTRL, KEY_LEFTALT] other_keys_held=0" in out.splitlines()
    assert out.rstrip().endswith("trigger_held=True")


def test_main_requires_a_mode():
    with pytest.raises(SystemExit):
        hotkey.main([], lister=lambda: [], opener=lambda p: None)


# ================================================================== no exclusive grab, no uinput (grep test)

GRAB_PATTERN = re.compile("|".join(["EVIOC" + "GRAB", r"\.grab\(", r"\.ungrab\(", "grab" + "_context"]), re.IGNORECASE)
UINPUT_PATTERN = re.compile("uin" + "put", re.IGNORECASE)


def _matches(source, pattern):
    return [f"{source.name}:{n}: {line.strip()}" for n, line in enumerate(source.read_text(encoding="utf-8").splitlines(), 1)
            if pattern.search(line)]


def test_no_module_of_the_package_takes_an_exclusive_grab():
    offenders = []
    for source in sorted(LOCALWHISPER.glob("*.py")):
        offenders += _matches(source, GRAB_PATTERN)
    assert offenders == []


def test_the_hotkey_module_never_touches_uinput():
    assert _matches(LOCALWHISPER / "hotkey.py", UINPUT_PATTERN) == []


def test_the_grep_patterns_do_catch_a_grab_call_and_a_virtual_device(tmp_path):
    sample = tmp_path / "sample.py"
    sample.write_text("dev.grab()\nfcntl.ioctl(fd, EVIOCGRAB, 1)\nwith dev.grab_context():\nfrom evdev import UInput\nopen('/dev/uinput')\n")
    assert len(_matches(sample, GRAB_PATTERN)) == 3
    assert len(_matches(sample, UINPUT_PATTERN)) == 2


def test_the_reader_never_calls_grab_on_any_device_it_opens(run):
    async def body():
        rig = Rig(poll=0.01, rescan=0.02)
        for name in ("a", "b", "c (vocalinux)"):
            rig.bus.add(name)
        async with rig.running():
            await flush(0.15)
            for hw in list(rig.bus.hardware.values()):
                await rig.at(1.0, hw, "press", RCTRL)
                await rig.at(1.1, hw, "release", RCTRL)
        assert rig.bus.grab_calls == []
    run(body())
