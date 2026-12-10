"""The menu of the top-bar icon (SPEC 11.2, M:1350-1498) as data, and the handler of its clicks.

The daemon builds the menu, the UI clients (the Shell extension, the GTK3 tray) only draw it and
send back the id of what was activated. Nothing about the menu structure lives in a client.

The model (`build_menu`, served by `menu.open` and pushed as the `menu` event, ARCHITECTURE 5)::

    {"icon": "idle" | "recording",            # which of the two waveform icons the panel shows
     "items": [Node, ...]}                    # the `menu` event adds "t": "menu"

    Node = Separator | Leaf | Submenu
    Separator  {"id": "separator:<n>", "type": "separator"}                       only these two keys
    Leaf       {"id", "type": "item" | "header", "title": str, "checked": bool, "disabled": bool}
    Submenu    {"id", "type": "submenu", "title": str, "checked": False, "disabled": bool,
                "children": [Leaf of type "item", ...]}                           one level deep

Every node that is not a separator always carries all of `id`, `type`, `title`, `checked` and
`disabled`; a `children` list exists exactly on the nodes of type `submenu`, and is never empty.
`validate_model` checks all of this. A client must not assume more than that: titles are final
display strings (nothing is composed from several fields), the order is the order to draw.

Meaning. `header` is a caption, never clickable, always disabled. `item` is a click target.
`checked` draws a check mark (the current value of a submenu, or "on" of a toggle); a submenu
parent is never checked. `disabled` draws the node greyed out and not activatable (the Shell's
`reactive: false`); a disabled submenu parent disables its children. `separator` draws a rule.
Ids are unique in the whole tree; a client sends back exactly the id of an `item` as
`menu.click {"id": ...}` and ignores clicks on anything else. The ids of nodes that are not click
targets (`status`, `lang`, `model`, `output`, `mic`, `wakeword`, `recent-header`, `separator:<n>`)
never contain `:` followed by a value, so they cannot be mistaken for one.

The tree, top to bottom (the titles are what the Mac shows, with the Linux additions marked)::

    status          header    "● Recording..." while recording, else "Idle"
    separator:1
    lang            submenu   "Language: EN"; children lang:en lang:ru lang:uk lang:auto
                              titled EN RU UK AUTO, the current one checked
    model           submenu   "Model: medium", or "Model: API (auto-fallback)"; children
                              model:<name> for every installed ggml model, sorted, then model:API
                              titled "API (auto-fallback)"; the current one checked
    output          submenu   "Output: PASTE"; children output:paste output:type output:copy
    enter:toggle    item      "Enter after insert: ON" / "OFF", checked when ON
    mic             submenu   "Mic: System Default" or the device description; children mic:
                              ("System Default", checked while nothing is pinned or the pinned
                              device is gone) then mic:<node.name> for every capture device,
                              titled with its description
    wake:toggle     item      "Voice trigger: not installed" and disabled while no wake-word
                              listener exists (Linux addition); with one, "Voice trigger:
                              <status>" checked while the `wake` file says on
    wakeword        submenu   "Wake word: hey mycroft"; children wakeword:hey_mycroft
                              wakeword:hey_jarvis wakeword:hey_rhasspy titled with spaces; the
                              saved one checked; disabled together with the voice trigger
    -- only when there are recent dictations --
    separator:2
    recent-header   header    "Recent Dictations"
    recent:<n>      item      one per dictation, newest first, n the index in recent.json
    -- always --
    separator:<n>
    actions:reload  item      "Reload Actions"
    separator:<n>
    emergency       item      "Emergency Stop"

A dictation's title is `<icon> <preview>  <age>` with two spaces before the age. The icon is `⏎`
when the text was inserted and `⚡` when it was not. The preview is the text, or its first 37
characters plus `...` when it is longer than 40 characters (the Mac counts bytes, this counts
characters). The age is `just now` under 60 s, `Nm ago` under an hour, else `Nh ago`, all by
integer division. An entry without a text or a time is left out and keeps its index for the others.

Clicks (`Menu.click`) write the settings files in the Mac formats (SPEC 2) through `config`:
`lang:<v>`, `output:<v>`, `model:<name>` write the value, `mic:<node.name>` writes the device (an
empty name writes an empty file, the system default), `enter:toggle` flips `on` and `off`,
`wake:toggle` flips the `wake` file and starts or stops the listener, `wakeword:<v>` writes
`wake-model` and restarts a running listener. `recent:<n>` pastes that dictation into the focused
window and then notifies `Pasted` with the text. `actions:reload` reloads the action hooks and
`emergency` is the emergency stop. A click on an unknown or disabled id, or on a value that the
settings layer refuses, raises `MenuError` and changes nothing. After a click that wrote a file the
daemon pushes a fresh `menu` event, which is the Mac's `updateMenuBar()`.

`recent:<n>` means "entry n of the list as it is now": a dictation that finishes while the menu is
open shifts the indices. The daemon pushes a `menu` event for every new dictation, so a client that
redraws on each `menu` event always has the list the next click is resolved against.

The wake-word listener is optional and not part of this module. `wake` is anything with
`installed` (bool), `status_label()` (the text after `Voice trigger: `: `OFF`, `ON · hey mycroft`,
...), `start(reason)` and `stop(reason)`; None means not installed.
"""

import asyncio
import inspect
import re
import time

from . import config, recent
from .log import log

ICON_IDLE, ICON_RECORDING = "idle", "recording"
NODE_TYPES = ("item", "header", "submenu", "separator")
LANG_ORDER = ("en", "ru", "uk", "auto")
API_TITLE = "API (auto-fallback)"           # M:1397: how the `API` sentinel is shown
NOT_INSTALLED = "not installed"
RECENT_PREVIEW_MAX = 40                     # M:1470: longer texts are cut to 37 characters plus the dots
RECENT_PREVIEW_CUT = 37
PASTED_TITLE = "Pasted"                    # M:1483
PASTE_DELAY_SECS = 0.15                     # the menu closes and the focus goes back before the chord is sent

_INDEX = re.compile(r"[0-9]+\Z")


class MenuError(Exception):
    """A click that cannot be carried out; the message is for the client."""


# ================================================================ the model

def icon_name(recording) -> str:
    return ICON_RECORDING if recording else ICON_IDLE


def age_text(seconds) -> str:
    """M:1459-1463: `just now` below a minute (also for a time in the future), minutes below an
    hour, else hours."""
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        return f"{int(seconds // 60)}m ago"
    return f"{int(seconds // 3600)}h ago"


def recent_title(entry, now):
    """The menu title of one recent dictation, or None when the entry is unusable."""
    if not isinstance(entry, dict):
        return None
    text, stamp = entry.get("text"), entry.get("time")
    if not isinstance(text, str) or not text or isinstance(stamp, bool) or not isinstance(stamp, (int, float)):
        return None
    preview = text[:RECENT_PREVIEW_CUT] + "..." if len(text) > RECENT_PREVIEW_MAX else text
    icon = "⏎" if entry.get("inserted") else "⚡"
    return f"{icon} {preview}  {age_text(now - stamp)}"


def _node(node_id, title, *, kind="item", checked=False, disabled=False, children=None):
    node = {"id": node_id, "type": kind, "title": title, "checked": bool(checked), "disabled": bool(disabled)}
    if children is not None:
        node["children"] = children
    return node


def _choices(prefix, options, current, disabled=False):
    """Children of a submenu: `options` is [(value, title)], the one equal to `current` is checked."""
    return [_node(f"{prefix}:{value}", title, checked=value == current, disabled=disabled) for value, title in options]


def build_menu(recording=False, *, now=None, entries=None, mics=None, models=None, wake=None) -> dict:
    """The menu model (see the module docstring). Settings are read from the files now, as the
    Mac builds the menu each time it opens. `entries` (default `recent.entries`), `mics` (default
    `config.list_mics()`), `models` (default `config.available_models()`) and `now` (default the
    wall clock) are there for tests and for a caller that has them already."""
    now = time.time() if now is None else now
    entries = recent.entries if entries is None else entries
    devices = config.list_mics() if mics is None else mics
    installed = list(config.available_models() if models is None else models)
    separators = iter(range(1, 100))

    def separator():
        return {"id": f"separator:{next(separators)}", "type": "separator"}

    lang = config.get_lang()
    model = config.get_model_name()
    output = config.get_output_mode()
    enter_on = config.get_enter_mode()
    pinned = config.get_mic(devices)

    model_options = [(name, name) for name in installed] + [(config.API_MODEL, API_TITLE)]
    mic_options = [("", config.SYSTEM_DEFAULT_MIC)] + [(m["name"], m["description"]) for m in devices]

    wake_on = wake is not None and bool(wake.installed)
    wake_status = wake.status_label() if wake_on else NOT_INSTALLED

    items = [
        _node("status", "● Recording..." if recording else "Idle", kind="header", disabled=True),
        separator(),
        _node("lang", f"Language: {lang.upper()}", kind="submenu",
              children=_choices("lang", [(v, v.upper()) for v in config.LANGS], lang)),
        _node("model", f"Model: {API_TITLE if model == config.API_MODEL else model}", kind="submenu",
              children=_choices("model", model_options, model)),
        _node("output", f"Output: {output.upper()}", kind="submenu",
              children=_choices("output", [(v, v.upper()) for v in config.OUTPUT_MODES], output)),
        _node("enter:toggle", f"Enter after insert: {'ON' if enter_on else 'OFF'}", checked=enter_on),
        _node("mic", f"Mic: {config.get_mic_label(devices)}", kind="submenu",
              children=_choices("mic", mic_options, pinned or "")),
        _node("wake:toggle", f"Voice trigger: {wake_status}", checked=wake_on and config.get_wake_enabled(),
              disabled=not wake_on),
        _node("wakeword", f"Wake word: {config.get_wake_word_label()}", kind="submenu", disabled=not wake_on,
              children=_choices("wakeword", [(w, w.replace("_", " ")) for w in config.WAKE_WORDS],
                                config.get_wake_word(), disabled=not wake_on)),
    ]

    shown = [(i, recent_title(entry, now)) for i, entry in enumerate(entries)]
    shown = [(i, title) for i, title in shown if title is not None]
    if shown:
        items += [separator(), _node("recent-header", "Recent Dictations", kind="header", disabled=True)]
        items += [_node(f"recent:{i}", title) for i, title in shown]

    items += [separator(), _node("actions:reload", "Reload Actions"),
              separator(), _node("emergency", "Emergency Stop")]
    return {"icon": icon_name(recording), "items": items}


def validate_model(model):
    """Raise ValueError when `model` breaks the shape described in the module docstring. For the
    tests of this module and of every client that fakes a daemon."""
    if not isinstance(model, dict) or model.get("icon") not in (ICON_IDLE, ICON_RECORDING):
        raise ValueError("the model needs an icon of idle or recording")
    if not isinstance(model.get("items"), list) or not model["items"]:
        raise ValueError("the model needs a non-empty items list")
    seen = set()

    def check(node, where, depth):
        if not isinstance(node, dict) or node.get("type") not in NODE_TYPES:
            raise ValueError(f"{where}: not a node of a known type")
        node_id = node.get("id")
        if not isinstance(node_id, str) or not node_id or node_id in seen:
            raise ValueError(f"{where}: missing or repeated id {node_id!r}")
        seen.add(node_id)
        kind = node["type"]
        if kind == "separator":
            if set(node) != {"id", "type"}:
                raise ValueError(f"{where}: a separator has only id and type")
            return
        expected = {"id", "type", "title", "checked", "disabled"} | ({"children"} if kind == "submenu" else set())
        if set(node) != expected:
            raise ValueError(f"{where}: keys {sorted(node)} instead of {sorted(expected)}")
        if not isinstance(node["title"], str) or not node["title"]:
            raise ValueError(f"{where}: no title")
        if not isinstance(node["checked"], bool) or not isinstance(node["disabled"], bool):
            raise ValueError(f"{where}: checked and disabled are booleans")
        if kind == "header" and not node["disabled"]:
            raise ValueError(f"{where}: a header is disabled")
        if kind == "submenu":
            if node["checked"] or depth:
                raise ValueError(f"{where}: a submenu is never checked and not nested")
            if not isinstance(node["children"], list) or not node["children"]:
                raise ValueError(f"{where}: a submenu has children")
            for child in node["children"]:
                if not isinstance(child, dict) or child.get("type") != "item":
                    raise ValueError(f"{where}: the children of a submenu are items")
                check(child, f"{where}/{child.get('id')}", depth + 1)

    for i, node in enumerate(model["items"]):
        check(node, f"items[{i}]", 0)


# ================================================================ the clicks

class Menu:
    """Builds the model and carries out clicks, against injected collaborators.

    is_recording()          the recorder is running (the icon and the header)
    paste(text)             puts `text` into the focused window (plain or coroutine function);
                            the daemon gives it `Inserter.insert(text, "paste", focus)`
    notify(text, title)     the notification sink
    emergency_stop()        the controller's emergency stop
    reload_actions()        `ActionHooks.reload`
    wake                    the optional wake-word listener (see the module docstring)
    mics()                  the capture devices, default `config.list_mics`
    clock()                 the wall clock for the ages of the recent dictations

    `click` runs on the event loop thread. It does its work at once, except `recent:<n>`: the
    paste is a task that starts `paste_delay` seconds later, because the panel closes the menu
    and hands the focus back to the window only after the click was reported. `shutdown` cancels
    such a task.
    """

    def __init__(self, *, is_recording=lambda: False, paste=None, notify=None, emergency_stop=None,
                 reload_actions=None, wake=None, mics=None, clock=time.time, paste_delay=PASTE_DELAY_SECS):
        self._is_recording = is_recording
        self._paste = paste
        self._notify = notify
        self._emergency_stop = emergency_stop
        self._reload_actions = reload_actions
        self.wake = wake
        self._mics = mics or config.list_mics
        self._clock = clock
        self.paste_delay = paste_delay
        self._tasks = set()

    def icon(self) -> str:
        return icon_name(self._is_recording())

    def build(self) -> dict:
        return build_menu(bool(self._is_recording()), now=self._clock(), mics=self._mics(), wake=self.wake)

    # ------------------------------------------------------------ clicks

    def click(self, item_id) -> bool:
        """Carry out a click. Returns True when a settings file was written (the menu is now
        different and should be pushed again); raises MenuError otherwise when it cannot."""
        if not isinstance(item_id, str):
            raise MenuError("menu.click needs an id")
        try:
            changed = self._dispatch(item_id)
        except ValueError as exc:                     # the settings layer refused the value
            raise MenuError(str(exc)) from None
        log(f"menu: click {item_id}")
        return changed

    def _dispatch(self, item_id) -> bool:
        prefix, colon, value = item_id.partition(":")
        if item_id == "emergency":
            self._need(self._emergency_stop, "the emergency stop")()
            return False
        if item_id == "actions:reload":
            self._need(self._reload_actions, "reloading the actions")()
            return False
        if item_id == "enter:toggle":
            config.cycle_enter()
        elif not colon:
            raise MenuError(f"unknown menu item {item_id!r}")
        elif prefix == "lang":
            config.set_lang(value)
        elif prefix == "output":
            config.set_output_mode(value)
        elif prefix == "model":
            config.set_model(value)
        elif prefix == "mic":
            config.set_mic(value)
        elif item_id == "wake:toggle":
            self._wake_toggle()
        elif prefix == "wakeword":
            self._wake_word(value)
        elif prefix == "recent" and _INDEX.match(value):
            self._paste_recent(int(value))
            return False
        else:
            raise MenuError(f"unknown menu item {item_id!r}")
        return True

    @staticmethod
    def _need(fn, what):
        if fn is None:
            raise MenuError(f"{what} is not available")
        return fn

    def _installed_wake(self):
        if self.wake is None or not self.wake.installed:
            raise MenuError("the voice trigger is not installed")
        return self.wake

    def _wake_toggle(self):
        wake = self._installed_wake()
        on = not config.get_wake_enabled()
        config.set_wake_enabled(on)
        (wake.start if on else wake.stop)("enabled from menu" if on else "disabled from menu")

    def _wake_word(self, word):
        wake = self._installed_wake()
        config.set_wake_word(word)
        if config.get_wake_enabled():
            wake.stop("switching wake word")
            wake.start(f"wake word changed to {config.get_wake_word()}")

    # ------------------------------------------------------------ recent dictations

    def _paste_recent(self, index):
        paste = self._need(self._paste, "pasting")
        entries = recent.entries
        title = recent_title(entries[index], self._clock()) if index < len(entries) else None
        if title is None:
            raise MenuError(f"no recent dictation {index}")
        task = asyncio.get_running_loop().create_task(self._paste_task(paste, entries[index]["text"]))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _paste_task(self, paste, text):
        try:
            if self.paste_delay:
                await asyncio.sleep(self.paste_delay)
            result = paste(text)
            if inspect.isawaitable(result):
                await result
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log(f"menu: pasting a recent dictation failed ({exc.__class__.__name__}: {exc})")
            return
        if self._notify is not None:
            self._notify(text, PASTED_TITLE)

    def shutdown(self):
        for task in list(self._tasks):
            task.cancel()
