"""Text insertion (SPEC 8.1 to 8.2, ARCHITECTURE 3.3): the real `Inserter` of the controller.

Interface (the controller awaits any result that is awaitable):

  await insert(text, mode, app)   mode `paste`, `copy` or `type` (anything else types); `app`
                                  is the focus Signature, an app id string or None
  await press_enter()             Return, the controller calls it 0.15 s after an insertion
  await keystroke(mods, key)      one chord for the action hooks, e.g. (["ctrl", "shift"], "v")
  await copy(text)                clipboard only
  clipboard(text)                 the same, synchronous and fire-and-forget: the controller's
                                  `clipboard=` rescue (it cannot await)

Backends are tried in this order, each with a 2 s limit; one that fails or times out is flagged
unhealthy and skipped for 30 s, then tried again:

  shell     the Shell extension through the UI socket: `clipboard.set` (CLIPBOARD and PRIMARY),
            `keys.send` with evdev codes, `text.type`. Needs a UI client with the matching
            capability, otherwise it is simply not there (not a failure).
  ydotool   a clipboard writer (`wl-copy`, then `xclip`; the first that works is remembered)
            plus `ydotool key` for the chord, `ydotool type` for ASCII.
  clipboard when no backend can send the chord the text is left on the clipboard, the
            notification `Copied - paste manually` is shown and `insert` raises `InsertError`,
            which the controller turns into "not inserted" (log, recent list).

The paste chord is sent as evdev key codes, so it is the same under the `us` and `ua` layouts:
Ctrl+V, Ctrl+Shift+V for terminals, Shift+Insert from `~/.local-whisper/paste_rules`.
`type` mode: a text with any non-ASCII character is inserted through the paste path (clipboard
and chord) and the log says so, because mutter silently drops a key symbol the active layout lacks
(Cyrillic under `us` arrives as nothing while the extension still answers `typed: 6`) and
`ydotool type` sends US-layout codes. Pure ASCII is typed through the extension, or through
`ydotool type` without it; when the extension's `typed` count is lower than the number of characters
it is meant to send (`typeable_count`), the text is pasted instead and the log says so. `ydotool
type` under the `ua` layout still comes out as Cyrillic (ARCHITECTURE 3.3, ydotool issue 249) and the
extension cannot report what the layout dropped, so `paste` stays the dependable mode.

UI duck type (`ui`, supplied by the daemon): `ui.client_with(cap)` returns the connected client
that announced capability `cap` (`clipboard`, `keys`, `type`) or None; `await client.request(method,
params)` returns the result or raises. Commands are built by the pure functions below and run
through an injectable runner (`runner.run`), so tests assert argv and never run `ydotool`.

paste_rules, one rule per line, `#` starts a comment:

    <app id or prefix*>  <ctrl+v | ctrl+shift+v | shift+insert | default>  [delay_ms]

`=` or `:` after the app id are ignored, `delay=800` may replace the bare number, and a line may
carry only a delay (`royal-tsx delay=800`). `delay_ms` is the wait between setting the clipboard
and sending the chord for clients that sync the clipboard late (the Mac's Royal TSX case, 800);
it comes before the Return key because the controller sends that after `insert` returned.
"""

import asyncio
import re
import time
from dataclasses import dataclass
from typing import Optional

from . import config
from .focus import app_idents
from .log import log
from .runner import run as run_process

# ---------------------------------------------------------------- key codes (linux/input-event-codes.h)

KEY_ENTER, KEY_CTRL, KEY_SHIFT, KEY_ALT, KEY_SUPER = 28, 29, 42, 56, 125
KEY_V, KEY_INSERT = 47, 110

CHORDS = {
    "ctrl+v": (KEY_CTRL, KEY_V),
    "ctrl+shift+v": (KEY_CTRL, KEY_SHIFT, KEY_V),
    "shift+insert": (KEY_SHIFT, KEY_INSERT),
}
_CHORD_PARTS = {frozenset(name.split("+")): name for name in CHORDS}

MODIFIERS = {
    "ctrl": KEY_CTRL, "control": KEY_CTRL, "cmd": KEY_CTRL, "command": KEY_CTRL,     # cmd: a ported Mac hook
    "shift": KEY_SHIFT, "alt": KEY_ALT, "option": KEY_ALT, "opt": KEY_ALT,
    "super": KEY_SUPER, "meta": KEY_SUPER, "win": KEY_SUPER, "windows": KEY_SUPER,
}


def _key_table():
    table = {}
    for row, first in (("qwertyuiop", 16), ("asdfghjkl", 30), ("zxcvbnm", 44)):
        table.update({ch: first + i for i, ch in enumerate(row)})
    table.update({ch: 2 + i for i, ch in enumerate("1234567890")})
    table.update({f"f{n}": 58 + n for n in range(1, 11)})
    table.update({"f11": 87, "f12": 88})
    table.update({
        "esc": 1, "escape": 1, "backspace": 14, "tab": 15, "enter": 28, "return": 28, "space": 57,
        "home": 102, "up": 103, "pageup": 104, "left": 105, "right": 106, "end": 107, "down": 108,
        "pagedown": 109, "insert": 110, "delete": 111, "del": 111,
        "minus": 12, "-": 12, "equal": 13, "=": 13, "leftbracket": 26, "[": 26, "rightbracket": 27, "]": 27,
        "semicolon": 39, ";": 39, "apostrophe": 40, "'": 40, "grave": 41, "`": 41,
        "backslash": 43, "\\": 43, "comma": 51, ",": 51, "period": 52, ".": 52, "slash": 53, "/": 53,
    })
    return table


KEY_CODES = _key_table()


def resolve_keystroke(mods, key):
    """evdev codes of a chord for `keystroke(mods, key)`: modifiers in the given order, then the
    key. Names are case-insensitive. ValueError for a name that is not known."""
    if isinstance(mods, str):
        mods = [mods]
    codes = []
    for mod in mods or []:
        code = MODIFIERS.get(str(mod).strip().lower())
        if code is None:
            raise ValueError(f"unknown modifier {mod!r}")
        if code not in codes:
            codes.append(code)
    name = str(key).strip().lower()
    code = KEY_CODES.get(name, MODIFIERS.get(name))
    if code is None:
        raise ValueError(f"unknown key {key!r}")
    if code not in codes:
        codes.append(code)
    return codes


# ---------------------------------------------------------------- paste chord and terminals

# SPEC 7.3: the terminal subset of the no-capitalise list, plus hyper.
TERMINAL_APPS = frozenset(s.lower() for s in (
    "gnome-terminal-server", "org.gnome.Terminal", "org.gnome.Ptyxis", "ptyxis", "kitty", "alacritty",
    "foot", "wezterm", "org.wezfurlong.wezterm", "konsole", "xterm", "tilix", "com.gexperts.Tilix",
    "terminator", "guake", "hyper",
))


def is_terminal(app) -> bool:
    return any(ident in TERMINAL_APPS for ident in app_idents(app))


def canonical_rule(rule) -> Optional[str]:
    """`Ctrl+Shift+V`, `shift + ctrl + v` and so on to the key of CHORDS; None when unknown."""
    parts = frozenset(p for p in re.split(r"[\s+]+", str(rule or "").lower().replace("control", "ctrl")) if p)
    return _CHORD_PARTS.get(parts)


def chord_for(app=None, rule=None):
    """evdev codes of the paste chord: the rule when it names a known chord, else Ctrl+Shift+V
    for a terminal and Ctrl+V for everything else. Pure: the rules file is read by `paste_rule_for`."""
    name = canonical_rule(rule) if rule else None
    if name is None:
        name = "ctrl+shift+v" if is_terminal(app) else "ctrl+v"
    return list(CHORDS[name])


@dataclass(frozen=True)
class PasteRule:
    chord: Optional[str] = None         # a key of CHORDS, None for the default of the app
    delay_ms: int = 0


PASTE_RULES_FILE = "paste_rules"
_DELAY_KEYS = ("delay", "delay_ms", "paste_delay_ms")


def parse_paste_rules(text):
    """(exact, prefixes): dicts of lower-case app id to PasteRule and of prefix (from `name*`)
    to PasteRule. A bad line is logged and skipped."""
    exact, prefixes = {}, {}
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        tokens = re.sub(r"[=:,]", " ", line).split()
        app, rest = tokens[0].lower(), [t.lower() for t in tokens[1:]]
        chord, delay = None, 0
        try:
            if rest and rest[0] in _DELAY_KEYS:
                delay = int(rest[1])
            elif rest:
                if rest[0] != "default":
                    chord = canonical_rule(rest[0])
                    if chord is None:
                        raise ValueError(f"unknown chord {rest[0]!r}")
                rest = rest[1:]
                if rest and rest[0] in _DELAY_KEYS:
                    rest = rest[1:]
                if rest:
                    delay = int(rest[0])
            else:
                raise ValueError("no chord or delay")
            if delay < 0:
                raise ValueError("negative delay")
        except (ValueError, IndexError) as exc:
            log(f"insert: {PASTE_RULES_FILE} line {number} ignored ({exc})")
            continue
        rule = PasteRule(chord, delay)
        if app.endswith("*"):
            prefixes[app[:-1].removesuffix(".desktop")] = rule
        else:
            exact[app.removesuffix(".desktop")] = rule
    return exact, prefixes


def paste_rule_for(app, text=None) -> Optional[PasteRule]:
    """The rule of the focused app from the rules file (read at each call), or None.
    `text` replaces the file content for tests."""
    if text is None:
        try:
            with open(config.setting_path(PASTE_RULES_FILE), encoding="utf-8", errors="replace") as f:
                text = f.read()
        except OSError:
            return None
    exact, prefixes = parse_paste_rules(text)
    for ident in app_idents(app):
        if ident in exact:
            return exact[ident]
        for prefix, rule in prefixes.items():
            if ident.startswith(prefix):
                return rule
    return None


# ---------------------------------------------------------------- command builders (pure)

CLIPBOARD_MIME = "text/plain;charset=utf-8"


def wl_copy_argv(primary=False):
    return ["wl-copy", *(["--primary"] if primary else []), "--type", CLIPBOARD_MIME]


def xclip_argv(primary=False):
    return ["xclip", "-selection", "primary" if primary else "clipboard"]


CLIPBOARD_WRITERS = (("wl-copy", wl_copy_argv), ("xclip", xclip_argv))


def key_events(codes):
    """`29:1 47:1 47:0 29:0`: press in order, release in reverse."""
    return [f"{c}:1" for c in codes] + [f"{c}:0" for c in reversed(codes)]


def ydotool_key_argv(codes):
    return ["ydotool", "key", *key_events(codes)]


def ydotool_type_argv(text):
    return ["ydotool", "type", "--", text]


def typeable_count(text) -> int:
    """How many characters of `text` the extension's `text.type` sends (`typed` of its reply):
    every character except the control characters other than Tab and Newline (inject.js `keyvalFor`)."""
    return sum(1 for ch in text if ch in "\t\n" or not (ord(ch) < 0x20 or 0x7f <= ord(ch) < 0xa0))


# ---------------------------------------------------------------- backends

class BackendError(Exception):
    """One backend could not do what was asked (timeout, refusal, missing tool)."""


class InsertError(Exception):
    """No backend could insert the text; it may be on the clipboard instead."""


async def _exec(runner, argv, *, input=None, timeout, capture=True):
    try:
        result = await runner(argv, input=input, timeout=timeout, capture=capture)
    except FileNotFoundError:
        raise BackendError(f"{argv[0]} is not installed") from None
    except TimeoutError:
        raise BackendError(f"{argv[0]} timed out") from None
    except OSError as exc:
        raise BackendError(f"{argv[0]}: {exc}") from None
    if result.returncode != 0:
        detail = result.error_text()
        raise BackendError(f"{argv[0]} exited {result.returncode}" + (f": {detail}" if detail else ""))
    return result


class ClipboardWriters:
    """`wl-copy`, then `xclip`: sets CLIPBOARD and PRIMARY (so Shift+Insert and a middle click agree
    with Ctrl+V). The writer that worked is tried first the next time."""

    def __init__(self, runner, timeout=2.0):
        self._runner = runner
        self._timeout = timeout
        self._first = 0
        self.last = None            # name of the writer that worked last

    async def set(self, text):
        data = text.encode("utf-8")
        order = [(self._first + i) % len(CLIPBOARD_WRITERS) for i in range(len(CLIPBOARD_WRITERS))]
        errors = []
        for index in order:
            name, build = CLIPBOARD_WRITERS[index]
            try:
                await _exec(self._runner, build(False), input=data, timeout=self._timeout, capture=False)
            except BackendError as exc:
                errors.append(str(exc))
                continue
            self._first, self.last = index, name
            try:
                await _exec(self._runner, build(True), input=data, timeout=self._timeout, capture=False)
            except BackendError as exc:
                log(f"insert: {name} did not set PRIMARY ({exc})")
            return name
        raise BackendError("no clipboard writer worked: " + "; ".join(errors))


class ShellBackend:
    """The Shell extension, reached through the UI socket (ARCHITECTURE 5)."""

    name = "shell"
    KEY_DELAY_MS = 10
    flag_on_clipboard_failure = True        # one channel: a request that fails marks the whole backend

    def __init__(self, ui):
        self.ui = ui

    def _client(self, cap):
        find = getattr(self.ui, "client_with", None)
        return find(cap) if find is not None else None

    def supports(self, op) -> bool:
        return self._client(op) is not None

    async def _call(self, cap, method, params):
        client = self._client(cap)
        if client is None:
            raise BackendError(f"no UI client with {cap}")
        return await client.request(method, params)

    async def set_clipboard(self, text):
        if await self._call("clipboard", "clipboard.set", {"text": text, "primary": True}) is False:
            raise BackendError("clipboard.set refused")

    async def send_keys(self, codes):
        if await self._call("keys", "keys.send", {"codes": list(codes), "delay_ms": self.KEY_DELAY_MS}) is False:
            raise BackendError("keys.send refused")

    async def type_text(self, text) -> int:
        result = await self._call("type", "text.type", {"text": text})
        typed = result.get("typed") if isinstance(result, dict) else None
        return typed if isinstance(typed, int) and not isinstance(typed, bool) else len(text)


class YdotoolBackend:
    """Clipboard writers for the text and `ydotool` for the keys: below the compositor, so it
    works without the extension."""

    name = "ydotool"
    flag_on_clipboard_failure = False       # a missing `wl-copy` says nothing about `ydotool key`

    def __init__(self, runner, writers, timeout=2.0):
        self._runner = runner
        self._timeout = timeout
        self.writers = writers

    def supports(self, op) -> bool:
        return op in ("clipboard", "keys", "type")

    async def set_clipboard(self, text):
        await self.writers.set(text)

    async def send_keys(self, codes):
        await _exec(self._runner, ydotool_key_argv(codes), timeout=self._timeout)

    async def type_text(self, text) -> int:
        await _exec(self._runner, ydotool_type_argv(text), timeout=self._timeout + 0.025 * len(text))
        return len(text)


class _Health:
    def __init__(self, clock):
        self._clock = clock
        self._until = None          # None: never failed; else the monotonic time of the retry

    def usable(self) -> bool:
        return self._until is None or self._clock() >= self._until

    def failed(self, secs):
        self._until = self._clock() + secs

    def worked(self) -> bool:
        """True when this success follows a failure (worth a log line)."""
        recovered = self._until is not None
        self._until = None
        return recovered


def _why(exc) -> str:
    return f"{exc.__class__.__name__}: {exc}" if str(exc) else exc.__class__.__name__


class Inserter:
    SETTLE_SECS = 0.05              # between the clipboard and the chord (SPEC 8.2)
    TIMEOUT_SECS = 2.0              # per backend call (ARCHITECTURE 3.3)
    UNHEALTHY_SECS = 30.0
    COPIED_TEXT = "Copied - paste manually"

    def __init__(self, ui=None, *, runner=None, notify=None, clock=time.monotonic, sleep=asyncio.sleep,
                 timeout=TIMEOUT_SECS, unhealthy_secs=UNHEALTHY_SECS, settle_secs=SETTLE_SECS):
        runner = runner or run_process
        self.timeout = timeout
        self.unhealthy_secs = unhealthy_secs
        self.settle_secs = settle_secs
        self._notify = notify
        self._sleep = sleep
        self.writers = ClipboardWriters(runner, timeout)
        self.shell = ShellBackend(ui)
        self.ydotool = YdotoolBackend(runner, self.writers, timeout)
        self.backends = [self.shell, self.ydotool]
        self._health = {b.name: _Health(clock) for b in self.backends}
        self._lock = asyncio.Lock()            # one insertion at a time: a paste is two steps
        self._tasks = set()

    # ------------------------------------------------------------ public interface

    async def insert(self, text, mode="paste", app=None):
        """Insert `text` as `mode` (SPEC 8.1 insertTextAtCursor). Returns the name of the way
        that worked; raises InsertError when the text could only be left on the clipboard."""
        if not text:
            return None
        async with self._lock:
            if mode == "copy":
                return await self._copy(text)
            if mode == "paste":
                return await self._paste(text, app)
            return await self._type(text, app)

    async def press_enter(self):
        async with self._lock:
            return await self._send_keys([KEY_ENTER])

    async def keystroke(self, mods, key):
        """One chord for the action hooks. ValueError for an unknown key name; InsertError when
        no backend could send it."""
        codes = resolve_keystroke(mods, key)
        async with self._lock:
            return await self._send_keys(codes)

    async def copy(self, text):
        async with self._lock:
            return await self._copy(text)

    def clipboard(self, text):
        """Synchronous clipboard rescue for `Controller(clipboard=...)`: starts `copy` and returns."""
        coro = self._copy_logged(text)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            asyncio.run(coro)
            return
        task = loop.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    # ------------------------------------------------------------ flows

    async def _paste(self, text, app):
        rule = paste_rule_for(app)
        chord = chord_for(app, rule.chord if rule else None)
        wait = self.settle_secs + (rule.delay_ms / 1000 if rule else 0)
        for backend in self._usable("clipboard", "keys"):
            step = "clipboard"
            try:
                await self._timed(backend.set_clipboard(text))
                step = "keys"
                await self._sleep(wait)
                await self._timed(backend.send_keys(chord))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._fail(backend, exc, flag=step == "keys" or backend.flag_on_clipboard_failure)
                continue
            self._worked(backend)
            log(f"insert: paste via {backend.name} ({len(text)} chars, keys {'+'.join(map(str, chord))})")
            return backend.name
        return await self._left_on_clipboard(text)

    async def _type(self, text, app):
        if not text.isascii():
            beyond = sum(1 for ch in text if ord(ch) > 0x7f)
            log(f"insert: type mode - {beyond} of {len(text)} characters are not ASCII and typing sends "
                "the key symbols of the active layout - using paste instead")
            return await self._paste(text, app)
        shell = self.shell
        if shell.supports("type") and self._health[shell.name].usable():
            expected = typeable_count(text)
            try:
                typed = await self._timed(shell.type_text(text), 0.01 * len(text))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._fail(shell, exc)
            else:
                self._worked(shell)
                if typed >= expected:
                    log(f"insert: type via shell ({len(text)} chars)")
                    return shell.name
                log(f"insert: type via shell delivered {typed} of {expected} characters - using paste instead")
                return await self._paste(text, app)
        ydotool = self.ydotool
        if self._health[ydotool.name].usable():
            try:
                await self._timed(ydotool.type_text(text), 0.025 * len(text))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._fail(ydotool, exc)
            else:
                self._worked(ydotool)
                log(f"insert: type via ydotool ({len(text)} chars)")
                return ydotool.name
        return await self._paste(text, app)

    async def _send_keys(self, codes):
        for backend in self._usable("keys"):
            try:
                await self._timed(backend.send_keys(codes))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._fail(backend, exc)
                continue
            self._worked(backend)
            return backend.name
        raise InsertError("no backend could send keys")

    async def _copy(self, text):
        """Clipboard only: the extension when it is connected and healthy, else a clipboard writer."""
        shell = self.shell
        if shell.supports("clipboard") and self._health[shell.name].usable():
            try:
                await self._timed(shell.set_clipboard(text))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._fail(shell, exc)
            else:
                self._worked(shell)
                log(f"insert: copy via shell ({len(text)} chars)")
                return shell.name
        try:
            await self._timed(self.writers.set(text))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            raise InsertError(f"no clipboard writer worked ({_why(exc)})") from None
        log(f"insert: copy via {self.writers.last} ({len(text)} chars)")
        return self.writers.last

    async def _left_on_clipboard(self, text):
        how = await self._copy(text)
        self._tell(self.COPIED_TEXT)
        log(f"insert: no backend could send the paste keys - text left on the clipboard via {how}")
        raise InsertError(f"no backend could send the paste keys; text copied via {how}")

    async def _copy_logged(self, text):
        try:
            await self.copy(text)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log(f"insert: clipboard copy failed ({_why(exc)})")

    # ------------------------------------------------------------ helpers

    def _usable(self, *ops):
        """Backends that have every operation now (a shell backend needs a connected client)
        and are not flagged unhealthy, in order."""
        return [b for b in self.backends if all(b.supports(op) for op in ops) and self._health[b.name].usable()]

    async def _timed(self, awaitable, extra=0.0):
        return await asyncio.wait_for(awaitable, self.timeout + extra)

    def _fail(self, backend, exc, flag=True):
        if flag:
            self._health[backend.name].failed(self.unhealthy_secs)
            log(f"insert: {backend.name} failed ({_why(exc)}) - skipped for {self.unhealthy_secs:g}s")
        else:
            log(f"insert: {backend.name} failed ({_why(exc)})")

    def _worked(self, backend):
        if self._health[backend.name].worked():
            log(f"insert: {backend.name} works again")

    def _tell(self, text):
        if self._notify is None:
            return
        try:
            self._notify(text)
        except Exception as exc:
            log(f"insert: notification failed ({_why(exc)})")
