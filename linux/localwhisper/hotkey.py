"""Hold-to-talk trigger (SPEC 4.2, ARCHITECTURE 3.2, PLAN T9). Port of M:134-173 and M:2754-2802,
where the Mac reads modifier flag changes; here the key state comes from `/dev/input/event*`.

Three parts, from the pure to the physical:

  TriggerSpec   `rightctrl`, `leftctrl+leftalt`, `f9`, ...: the keys that must all be held.
  HoldTracker   pure state machine. It keeps the set of held keys per device, takes the union,
                and turns key events into `press`, `release` and `cancel` decisions. The chord
                guard lives here. Time is an argument, so tests feed scripted events.
  EvdevReader   the device side: discovery by keyboard capabilities, `loop.add_reader` on every
                device, a 5 s rescan for hot-plug, and a 0.1 s `active_keys()` poll while the
                dictation is warming up or recording. It calls `on_press`, `on_release` and
                `on_cancel`, which the daemon wires to `Controller.press`, `Controller.release`
                and `Controller.chord_cancel`.

Reading only. The module never takes an exclusive grab of a device, never creates an input
device, and never writes a key. Whether another program (VocaLinux) holds an exclusive grab on the
physical keyboards makes no difference here: the reader opens every keyboard-like device,
including the `(vocalinux)` clones that program re-emits the keys through, and uses the union of
what they report. With VocaLinux stopped the physical devices deliver the events; with it
running they go quiet, the clones deliver them, and `active_keys()` still reads the real key
state of the physical ones. Only devices named like `ydotoold virtual device` are skipped, so
the daemon's own synthetic keys are never mistaken for the trigger (a `(vocalinux)` clone of
that device is skipped as well, because the match is by substring).

Wiring (the Controller takes the tracker's `trigger_held` at construction, the reader takes the
Controller afterwards):

    tracker = hotkey.tracker_from_config()
    controller = Controller(..., trigger_held=tracker.trigger_held)
    reader = hotkey.EvdevReader.for_controller(controller, tracker)
    reader.start()

Key identities are never logged: log lines name devices and transitions only.

Read-only commands: `python -m localwhisper.hotkey --list` and `--state`.
"""

import argparse
import asyncio
import re
import sys
import time
from dataclasses import dataclass
from typing import Callable, Optional

from . import config
from .log import log

try:
    import evdev
    from evdev import ecodes as _ecodes
except ImportError:                      # the daemon then runs without a hotkey (SPEC 13.1)
    evdev = None
    _ecodes = None

EV_SYN, EV_KEY = 0, 1
SYN_DROPPED = 3
KEY_ENTER, KEY_A, KEY_Z, KEY_SPACE = 28, 30, 44, 57

# name -> evdev code for the eight modifiers; available without python-evdev
MODIFIERS = {
    "leftctrl": 29, "rightctrl": 97,
    "leftalt": 56, "rightalt": 100,
    "leftmeta": 125, "rightmeta": 126,
    "leftshift": 42, "rightshift": 54,
}
MODIFIER_CODES = frozenset(MODIFIERS.values())
MODIFIER_LABELS = {
    "leftctrl": "left Control", "rightctrl": "right Control",
    "leftalt": "left Alt", "rightalt": "right Alt",
    "leftmeta": "left Super", "rightmeta": "right Super",
    "leftshift": "left Shift", "rightshift": "right Shift",
}
KEYBOARD_KEYS = (KEY_A, KEY_Z, KEY_ENTER, KEY_SPACE)   # a device with all four is a keyboard

DEFAULT_TRIGGER = config.DEFAULT_TRIGGER               # `rightctrl`
DEFAULT_CHORD_GUARD_MS = 350
DEFAULT_IGNORE = ("ydotoold virtual device",)         # substring, case-insensitive
RESCAN_SECS = 5.0
POLL_SECS = 0.1

PRESS, RELEASE, CANCEL = "press", "release", "cancel"  # decisions of HoldTracker


# ------------------------------------------------------------------ key names

def key_name(code: int) -> str:
    """`KEY_RIGHTCTRL` for 97. Falls back to the number when python-evdev does not know it."""
    if _ecodes is not None:
        name = _ecodes.KEY.get(code) or _ecodes.BTN.get(code)
        if isinstance(name, (list, tuple)):
            name = name[0] if name else None
        if name:
            return name
    for short, value in MODIFIERS.items():
        if value == code:
            return "KEY_" + short.upper()
    return str(code)


def key_code(name: str) -> int:
    """evdev code of a trigger key name (`rightctrl`, `f9`, `capslock`). ValueError if unknown."""
    if name in MODIFIERS:
        return MODIFIERS[name]
    if not re.fullmatch(r"[a-z0-9_]+", name):
        raise ValueError(f"invalid key name {name!r}")
    if _ecodes is None:
        raise ValueError(f"unknown key {name!r} (python-evdev is not installed; only modifier names work)")
    code = _ecodes.ecodes.get("KEY_" + name.upper())
    if not isinstance(code, int) or name in ("max", "cnt"):
        raise ValueError(f"unknown key {name!r}")
    return code


# ------------------------------------------------------------------ TriggerSpec

@dataclass(frozen=True)
class TriggerSpec:
    """The keys that must all be held. `names` and `codes` are parallel tuples."""

    names: tuple
    codes: tuple

    @classmethod
    def parse(cls, text=None) -> "TriggerSpec":
        """`rightctrl`, `leftctrl+leftalt`. Empty or None gives the default. ValueError on an
        unknown name or an empty part."""
        raw = (text or "").strip().lower() or DEFAULT_TRIGGER
        names, codes = [], []
        for part in raw.split("+"):
            name = part.strip()
            if not name:
                raise ValueError(f"empty key name in trigger {raw!r}")
            code = key_code(name)
            if code not in codes:
                names.append(name)
                codes.append(code)
        return cls(tuple(names), tuple(codes))

    @property
    def keys(self) -> frozenset:
        return frozenset(self.codes)

    @property
    def label(self) -> str:
        """`right Control`, `left Control + left Alt`, `F9` (the notification text of SPEC 11.3)."""
        return " + ".join(MODIFIER_LABELS.get(n) or n.upper() for n in self.names)

    def __str__(self):
        return "+".join(self.names)


def load_spec_checked():
    """`(spec, rejected)`: the trigger of the settings file, and the text of the file when it was
    refused and replaced by the default (None otherwise). Each refusal is logged."""
    text, rejected = config.get_trigger_check()
    try:
        return TriggerSpec.parse(text), rejected
    except ValueError as exc:
        log(f"trigger: invalid trigger {text!r} ({exc}) - using {DEFAULT_TRIGGER}")
        return TriggerSpec.parse(DEFAULT_TRIGGER), rejected or text


def load_spec() -> TriggerSpec:
    """The trigger of the settings file; an unusable value is logged and replaced (SPEC 2)."""
    return load_spec_checked()[0]


# ------------------------------------------------------------------ HoldTracker

class HoldTracker:
    """Pure hold state machine over any number of devices.

    `state` is IDLE (trigger not fully held, armed), ACTIVE (the press was reported) or BLOCKED
    (the trigger is held but must be ignored until none of its keys is down: after a chord guard
    cancel, or because it was already held when a device was first seen). Every method returns
    the list of decisions it produced, in order: `press`, `release`, `cancel`.

    Rules (SPEC 4.2): the trigger fires when every key of the spec is down in the union over the
    devices; keys held earlier that are not part of the spec do not matter; the union releases
    only when every device has released; a device that goes away counts as released; a
    non-modifier key that goes down within `chord_guard_ms` after the trigger went down cancels
    it (the user is typing a shortcut such as Alt+Tab).
    """

    IDLE, ACTIVE, BLOCKED = "idle", "active", "blocked"

    def __init__(self, spec: Optional[TriggerSpec] = None, chord_guard_ms: int = DEFAULT_CHORD_GUARD_MS):
        self.spec = spec or TriggerSpec.parse()
        self.chord_guard_ms = chord_guard_ms
        self._trigger = self.spec.keys
        self._down = {}                  # device id -> set of key codes it reports as down
        self.state = self.IDLE
        self._t_down = None

    # ---- queries

    @property
    def held(self) -> frozenset:
        """Union of the keys held on every device."""
        out = set()
        for keys in self._down.values():
            out |= keys
        return frozenset(out)

    def trigger_held(self) -> bool:
        return self._trigger <= self.held

    @property
    def active(self) -> bool:
        return self.state == self.ACTIVE

    @property
    def devices(self) -> list:
        return list(self._down)

    # ---- inputs

    def add_device(self, dev, held=(), now=0.0) -> list:
        """A device was opened; `held` is its `active_keys()`. A trigger that is already fully
        held is not a press: it is ignored until released."""
        self._down[dev] = set(held)
        return self._evaluate(now, by_event=False)

    def remove_device(self, dev, now=0.0) -> list:
        """The device vanished or was closed: its keys count as released."""
        self._down.pop(dev, None)
        return self._evaluate(now, by_event=False)

    def key(self, dev, code, value, now) -> list:
        """One EV_KEY event: value 1 down, 0 up, 2 autorepeat (ignored)."""
        if dev not in self._down or value not in (0, 1):
            return []
        if value:
            self._down[dev].add(code)
        else:
            self._down[dev].discard(code)
        out = self._evaluate(now, by_event=True)
        if (value and code not in self._trigger and code not in MODIFIER_CODES and self.state == self.ACTIVE
                and self.chord_guard_ms > 0 and (now - self._t_down) * 1000.0 <= self.chord_guard_ms):
            self.state = self.BLOCKED
            out.append(CANCEL)
        return out

    def confirm(self, dev, held, now) -> list:
        """Reconcile with a fresh `active_keys()` of `dev`: keys the device no longer reports as
        down are dropped (a release that was never delivered, for example while another program
        held an exclusive grab). Keys newly reported are not adopted, so a snapshot can never
        start a dictation."""
        if dev not in self._down:
            return []
        keep = self._down[dev] & set(held)
        if keep == self._down[dev]:
            return []
        self._down[dev] = keep
        return self._evaluate(now, by_event=False)

    # ---- state machine

    def _evaluate(self, now, by_event) -> list:
        full = self._trigger <= self.held
        out = []
        if self.state == self.IDLE:
            if full:
                if by_event:
                    self.state = self.ACTIVE
                    self._t_down = now
                    out.append(PRESS)
                else:
                    self.state = self.BLOCKED
        elif self.state == self.ACTIVE:
            if not full:
                self.state = self.IDLE
                self._t_down = None
                out.append(RELEASE)
        elif not (self._trigger & self.held):       # BLOCKED until every trigger key is up
            self.state = self.IDLE
        return out


def tracker_from_config() -> HoldTracker:
    """HoldTracker for the `trigger` file and `chord_guard_ms` of api.json."""
    guard = config.load_api_config().get("chord_guard_ms", DEFAULT_CHORD_GUARD_MS)
    return HoldTracker(load_spec(), guard)


# ------------------------------------------------------------------ discovery

@dataclass(frozen=True)
class DeviceInfo:
    path: str
    name: str
    keys: frozenset            # EV_KEY capability codes

    def has(self, code) -> bool:
        return code in self.keys


def is_ignored(name: str, ignore=DEFAULT_IGNORE) -> bool:
    low = (name or "").lower()
    return any(p.lower() in low for p in ignore)


def is_keyboard(keys, trigger_codes=()) -> bool:
    """A device with the letter keys, Enter and Space, or one that offers a key of the trigger
    (a laptop's hotkey device when the trigger is a media or `prog` key)."""
    keys = set(keys)
    return all(k in keys for k in KEYBOARD_KEYS) or bool(keys & set(trigger_codes))


def _event_order(path: str):
    found = re.search(r"(\d+)$", path)
    return (int(found.group(1)) if found else -1, path)


def _default_lister():
    if evdev is None:
        raise RuntimeError("python-evdev is not installed")
    return evdev.list_devices()


def _default_opener(path):
    if evdev is None:
        raise RuntimeError("python-evdev is not installed")
    return evdev.InputDevice(path)


def scan_keyboards(*, lister=None, opener=None, trigger_codes=(), ignore=DEFAULT_IGNORE, skip=(),
                   on_error=None) -> list:
    """Open every keyboard-like device not in `skip`; returns [(device, DeviceInfo)] and leaves
    closing to the caller. Listing and reading capabilities only. A device that cannot be opened
    is reported through `on_error(path, exc)` and left out."""
    lister = lister or _default_lister
    opener = opener or _default_opener
    found = []
    for path in sorted(lister(), key=_event_order):
        if path in skip:
            continue
        try:
            dev = opener(path)
        except OSError as exc:
            if on_error:
                on_error(path, exc)
            continue
        try:
            name = dev.name
            keys = frozenset(dev.capabilities().get(EV_KEY, ()))
        except OSError as exc:
            _close(dev)
            if on_error:
                on_error(path, exc)
            continue
        if is_ignored(name, ignore) or not is_keyboard(keys, trigger_codes):
            _close(dev)
            continue
        found.append((dev, DeviceInfo(path, name, keys)))
    return found


def _close(dev):
    try:
        dev.close()
    except Exception:
        pass


# ------------------------------------------------------------------ EvdevReader

class _Slot:
    def __init__(self, dev, info):
        self.dev = dev
        self.info = info
        self.path = info.path


class EvdevReader:
    """Reads every keyboard device through the event loop and feeds a HoldTracker.

    `on_press()`, `on_release()` and `on_cancel()` (default: `on_release`) are the decisions of
    the tracker. `is_active()` says whether a dictation is warming up or recording; while it is
    true, or while the trigger is held, every device is re-read each `poll_secs` and keys that
    are no longer down count as released (M:2761-2776). `lister` and `opener` are injectable
    (default: `evdev.list_devices` and `evdev.InputDevice`) so tests use scripted devices.
    """

    def __init__(self, tracker: HoldTracker, on_press: Callable, on_release: Callable, *,
                 on_cancel: Optional[Callable] = None, is_active: Optional[Callable] = None,
                 lister=None, opener=None, ignore=DEFAULT_IGNORE,
                 rescan_secs=RESCAN_SECS, poll_secs=POLL_SECS, clock=time.monotonic):
        self.tracker = tracker
        self._callbacks = {PRESS: on_press, RELEASE: on_release, CANCEL: on_cancel or on_release}
        self._is_active = is_active
        self._lister = lister
        self._opener = opener
        self._ignore = ignore
        self.rescan_secs = rescan_secs
        self.poll_secs = poll_secs
        self._clock = clock
        self._loop = None
        self._slots = {}                 # path -> _Slot
        self._rescan_handle = None
        self._poll_handle = None
        self._seen_names = set()
        self._reported = set()           # paths whose open failure was already logged
        self._warned_empty = False
        self._started = False

    @classmethod
    def for_controller(cls, controller, tracker: HoldTracker, **kw) -> "EvdevReader":
        """Reader wired to `Controller.press`, `Controller.release` and `Controller.chord_cancel`.

        A chord-guard cancel is not a release (SPEC 4.2): the Mac has no chord guard, and on Linux
        the default trigger is a lone modifier, so a quick Right Ctrl + C shortcut is a cancel.
        `chord_cancel` drops the dictation silently, with no sounds, transcription or insertion;
        a release of the trigger still takes the normal stop path."""
        kw.setdefault("on_cancel", controller.chord_cancel)
        return cls(tracker, controller.press, controller.release,
                   is_active=lambda: bool(controller.is_warming_up or controller.is_recording), **kw)

    # ---- lifecycle

    def start(self, loop=None):
        """Attach to the keyboards present now and start the rescan and poll timers."""
        if self._started:
            return
        self._loop = loop or asyncio.get_running_loop()
        self._started = True
        self._rescan(first=True)
        self._rescan_handle = self._loop.call_later(self.rescan_secs, self._on_rescan_timer)
        self._poll_handle = self._loop.call_later(self.poll_secs, self._on_poll_timer)

    def stop(self):
        """Detach everything. No `release` is reported: the controller's shutdown ends a dictation."""
        self._started = False
        for handle in (self._rescan_handle, self._poll_handle):
            if handle is not None:
                handle.cancel()
        self._rescan_handle = self._poll_handle = None
        for path in list(self._slots):
            self._drop(path)

    def trigger_held(self) -> bool:
        return self.tracker.trigger_held()

    @property
    def devices(self) -> list:
        """[(path, name)] of the attached devices."""
        return [(s.path, s.info.name) for s in self._slots.values()]

    # ---- discovery and hot-plug (SPEC 4.2: rescan every 5 s)

    def rescan(self):
        """One discovery pass: attach new keyboards, detach vanished ones, and reconcile the held
        keys of the rest with their `active_keys()`."""
        self._rescan(first=False)

    def _on_rescan_timer(self):
        if not self._started:
            return
        self._rescan_handle = self._loop.call_later(self.rescan_secs, self._on_rescan_timer)
        try:
            self._rescan(first=False)
        except Exception as exc:
            log(f"hotkey: rescan failed ({exc.__class__.__name__}: {exc})")

    def _note_error(self, path, exc):
        if path not in self._reported:
            self._reported.add(path)
            hint = " - is the user in the input group?" if isinstance(exc, PermissionError) else ""
            log(f"hotkey: cannot open {path} ({exc.__class__.__name__}){hint}")

    def _rescan(self, first):
        now = self._clock()
        try:
            listed = list(self._lister() if self._lister else _default_lister())
        except Exception as exc:
            if "list" not in self._reported:
                self._reported.add("list")
                log(f"hotkey: cannot list input devices ({exc.__class__.__name__}: {exc})")
            return
        actions = []
        for path in list(self._slots):                         # vanished devices
            if path not in listed:
                actions += self._detach(path, "device removed")
        for dev, info in scan_keyboards(lister=lambda: listed, opener=self._opener, trigger_codes=self.spec_codes,
                                        ignore=self._ignore, skip=set(self._slots), on_error=self._note_error):
            actions += self._attach(dev, info, now, first)
        for slot in list(self._slots.values()):                # reconcile before looking at snapshots
            actions += self._read(slot)
        for slot in list(self._slots.values()):
            actions += self._snapshot(slot)
        if first:
            names = ", ".join(f"{s.info.name} ({s.path})" for s in self._slots.values())
            log(f"hotkey: trigger={self.tracker.spec} chord_guard={self.tracker.chord_guard_ms}ms, "
                f"reading {len(self._slots)} keyboard(s)" + (f": {names}" if names else ""))
        if not self._slots and not self._warned_empty:
            self._warned_empty = True
            log(f"hotkey: no readable keyboard device found - hold-to-talk does not work until one appears "
                f"(rescan every {self.rescan_secs:g}s)")
        elif self._slots:
            self._warned_empty = False
        self._dispatch(actions)

    @property
    def spec_codes(self):
        return self.tracker.spec.codes

    def _attach(self, dev, info, now, first) -> list:
        try:
            held = dev.active_keys()
            self._loop.add_reader(dev.fd, self._on_readable, info.path)
        except Exception as exc:
            _close(dev)
            self._note_error(info.path, exc)
            return []
        self._slots[info.path] = _Slot(dev, info)
        self._reported.discard(info.path)
        if not first:
            again = info.name in self._seen_names
            log(f"hotkey: {'re-enabling reader for' if again else 'reader attached:'} {info.name} ({info.path})")
        self._seen_names.add(info.name)
        return self.tracker.add_device(info.path, held, now)

    def _detach(self, path, reason) -> list:
        slot = self._slots.get(path)
        if slot is None:
            return []
        log(f"hotkey: reader detached: {slot.info.name} ({path}): {reason}")
        return self._drop(path)

    def _drop(self, path) -> list:
        slot = self._slots.pop(path, None)
        if slot is None:
            return []
        try:
            self._loop.remove_reader(slot.dev.fd)
        except (OSError, ValueError):
            pass
        _close(slot.dev)
        return self.tracker.remove_device(path, self._clock())

    # ---- events

    def _on_readable(self, path):
        slot = self._slots.get(path)
        if slot is not None:
            self._dispatch(self._read(slot))

    def _read(self, slot) -> list:
        """Process every pending event of one device; decisions are returned, not dispatched."""
        actions = []
        dropped = False
        try:
            for ev in slot.dev.read():
                if ev.type == EV_KEY:
                    actions += self.tracker.key(slot.path, ev.code, ev.value, self._clock())
                elif ev.type == EV_SYN and ev.code == SYN_DROPPED:
                    dropped = True                       # the kernel buffer overflowed: events were lost
        except BlockingIOError:
            pass
        except OSError as exc:
            actions += self._detach(slot.path, f"read failed ({exc.__class__.__name__})")
            return actions
        if dropped:
            actions += self._snapshot(slot)
        return actions

    def _snapshot(self, slot) -> list:
        if slot.path not in self._slots:
            return []
        try:
            held = slot.dev.active_keys()
        except OSError as exc:
            return self._detach(slot.path, f"active_keys failed ({exc.__class__.__name__})")
        return self.tracker.confirm(slot.path, held, self._clock())

    # ---- the 0.1 s poller (M:2761-2776)

    def _on_poll_timer(self):
        if not self._started:
            return
        self._poll_handle = self._loop.call_later(self.poll_secs, self._on_poll_timer)
        try:
            if self.tracker.active or (self._is_active is not None and self._is_active()):
                self.poll()
        except Exception as exc:
            log(f"hotkey: poll failed ({exc.__class__.__name__}: {exc})")

    def poll(self):
        """Re-read every device: pending events first, then the live key state."""
        actions = []
        for slot in list(self._slots.values()):
            actions += self._read(slot)
        for slot in list(self._slots.values()):
            actions += self._snapshot(slot)
        self._dispatch(actions)

    # ---- decisions

    def _dispatch(self, actions):
        for action in actions:
            if action == PRESS:
                log("hotkey: trigger down")
            elif action == RELEASE:
                log("hotkey: trigger up")
            else:
                log("hotkey: another key went down right after the trigger - treated as a shortcut, cancelled")
            try:
                self._callbacks[action]()
            except Exception as exc:
                log(f"hotkey: {action} handler failed ({exc.__class__.__name__}: {exc})")


# ------------------------------------------------------------------ read-only commands

def _describe_held(codes, trigger_codes):
    """Names of held modifiers and trigger keys, and the number of other keys held (their
    identity is deliberately not shown)."""
    named = sorted(c for c in codes if c in MODIFIER_CODES or c in trigger_codes)
    return [key_name(c) for c in named], len(set(codes)) - len(named)


def main(argv=None, *, lister=None, opener=None, out=None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m localwhisper.hotkey",
        description="Read-only hotkey diagnostics: lists keyboard devices and the keys held right now. "
                    "Never prints key events and never grabs a device.")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--list", action="store_true", help="one line per keyboard device the daemon would read")
    mode.add_argument("--state", action="store_true", help="snapshot of the held keys (EVIOCGKEY, read-only)")
    args = parser.parse_args(argv)
    out = out or sys.stdout

    if evdev is None and (lister is None or opener is None):
        print("python-evdev is not installed", file=sys.stderr)
        return 2
    try:
        spec = TriggerSpec.parse(config.get_trigger_spec())
    except ValueError:
        spec = TriggerSpec.parse(DEFAULT_TRIGGER)

    def report(path, exc):
        print(f"{path}\tunreadable: {exc.__class__.__name__}", file=sys.stderr)

    try:
        found = scan_keyboards(lister=lister, opener=opener, trigger_codes=spec.codes, on_error=report)
    except Exception as exc:
        print(f"cannot list input devices: {exc.__class__.__name__}: {exc}", file=sys.stderr)
        return 2
    try:
        if args.list:
            for _dev, info in found:
                print(f"{info.path}\t{info.name}\thas_rightctrl={info.has(MODIFIERS['rightctrl'])}"
                      f"\thas_trigger={spec.keys <= info.keys}", file=out)
            return 0 if found else 1
        union = set()
        print(f"trigger={spec} ({spec.label})", file=out)
        for dev, info in found:
            try:
                keys = set(dev.active_keys())
            except OSError as exc:
                print(f"{info.path}\t{info.name}\tunreadable: {exc.__class__.__name__}", file=out)
                continue
            union |= keys
            names, other = _describe_held(keys, spec.keys)
            print(f"{info.path}\t{info.name}\theld=[{', '.join(names)}] other_keys_held={other}", file=out)
        names, other = _describe_held(union, spec.keys)
        print(f"held=[{', '.join(names)}] other_keys_held={other}", file=out)
        print(f"trigger_held={spec.keys <= union}", file=out)
        return 0 if found else 1
    finally:
        for dev, _info in found:
            _close(dev)


if __name__ == "__main__":
    sys.exit(main())
