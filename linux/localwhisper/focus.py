"""Focus signature (SPEC 8.3, ARCHITECTURE 3.7): what is focused now, as a comparable string.

`Signature.__str__` is `app id | pid | window id | window title`; the controller compares the
strings taken at key release, at mouse-down on the overlay and just before insertion
(`Controller.focus_target`), and passes the object itself to the inserter, which reads the
app identifiers from its attributes. Volatile attributes are left out on purpose.

`focus_check` (config.get_focus_check): `title` is the full signature, `window` leaves the
title out (a terminal that retitles on every prompt would otherwise raise a false alarm every
time), `off` makes every provider return None, which makes the controller skip the check.

Providers (`get()` returns a Signature or None, never raises):

  UiFocus(fetch)    `fetch()` is the result of a `focus.get` request to the connected UI client
                    (the Shell extension) as a dict, or None when no client with the `focus`
                    capability is connected or it did not answer in time. The controller calls
                    `get()` on the event loop thread, so `fetch` must not wait for that loop.
  AtspiFocus()      the active window of the focused application through AT-SPI (read-only,
                    about 0.1 s on this machine); needs `toolkit-accessibility`.
  FocusChain(...)   the first provider that answers; `default_focus(fetch)` is the chain
                    UiFocus, AtspiFocus.

A signature from one source never equals one from another (the window ids differ), so if the
UI client connects or drops between a key release and the insertion the check reports a moved
focus once; the cost is a manual paste, which SPEC 8.3 accepts for false alarms.
"""

from dataclasses import dataclass
from typing import Optional

from . import config
from .log import log
from .textproc import _app_ids, _norm_app_id

SHELL_APP = "gnome-shell"       # AT-SPI reports the Shell itself as an active window as well


@dataclass(frozen=True)
class Signature:
    """The focused window. `app_id` is the best application identifier of the source (the
    GTK application id or window class from the extension, the application name from AT-SPI);
    the other identifier fields are what SPEC 7.3 matches the terminal and editor lists against."""

    app_id: str = ""
    wm_class: str = ""
    desktop_id: str = ""
    atspi_name: str = ""
    app_name: str = ""
    pid: Optional[int] = None
    window_id: str = ""
    title: str = ""
    fullscreen: bool = False
    source: str = ""            # "shell" or "atspi"
    check: str = "title"        # the focus_check mode the string form follows

    def __str__(self):
        parts = [self.app_id or self.wm_class, "" if self.pid is None else str(self.pid), self.window_id]
        if self.check != "window":
            parts.append(self.title)
        return " | ".join(parts)

    @classmethod
    def from_ui(cls, result, check="title"):
        """From a `focus.get` result (ARCHITECTURE 5: app_id, wm_class, pid, window_id, title,
        fullscreen); None for a null or malformed result."""
        if not isinstance(result, dict):
            return None
        pid = result.get("pid")
        sig = cls(app_id=_text(result.get("app_id")) or _text(result.get("wm_class")),
                  wm_class=_text(result.get("wm_class")),
                  desktop_id=_text(result.get("desktop_id")),
                  app_name=_text(result.get("app_name")) or _text(result.get("wm_class")),
                  pid=pid if isinstance(pid, int) and not isinstance(pid, bool) else None,
                  window_id=_text(result.get("window_id")),
                  title=_text(result.get("title")),
                  fullscreen=bool(result.get("fullscreen")),
                  source="shell", check=check)
        return sig if sig.is_known() else None

    def is_known(self) -> bool:
        return bool(self.app_id or self.wm_class or self.window_id)

    def idents(self):
        return app_idents(self)


def _text(value) -> str:
    return value if isinstance(value, str) else ""


def app_idents(app):
    """Normalised identifiers (lower case, no `.desktop`, no empties) of an app given as a
    string, a `focus.get` mapping or a Signature."""
    return [i for i in (_norm_app_id(x) for x in _app_ids(app)) if i]


def signature_text(sig_or_result, check=None):
    """The comparable string of a Signature or of a raw `focus.get` result (what the UI
    client sends with `overlay.click`), in the current focus_check mode; None when unknown."""
    mode = check or config.get_focus_check()
    if mode == "off" or sig_or_result is None:
        return None
    sig = sig_or_result if isinstance(sig_or_result, Signature) else Signature.from_ui(sig_or_result, mode)
    return None if sig is None else str(sig)


class FocusProvider:
    """Base class: `get()` returns the current Signature or None."""

    name = "none"

    def get(self) -> Optional[Signature]:
        return None


class UiFocus(FocusProvider):
    name = "shell"

    def __init__(self, fetch):
        self._fetch = fetch

    def get(self):
        mode = config.get_focus_check()
        if mode == "off":
            return None
        try:
            result = self._fetch()
        except Exception as exc:
            log(f"focus: shell lookup failed ({exc.__class__.__name__}: {exc})")
            return None
        return Signature.from_ui(result, mode)


class AtspiFocus(FocusProvider):
    """`atspi` is the `gi.repository.Atspi` module; tests pass a fake. Without it the module
    is imported on first use, and an environment without AT-SPI makes `get()` return None."""

    name = "atspi"
    CALL_TIMEOUT_MS = 300       # a hung application must not stall the event loop for 800 ms each

    def __init__(self, atspi=None):
        self._atspi = atspi
        self._loaded = atspi is not None
        self._warned = False

    def _module(self):
        if not self._loaded:
            self._loaded = True
            try:
                import gi
                gi.require_version("Atspi", "2.0")
                from gi.repository import Atspi
                try:
                    Atspi.set_timeout(self.CALL_TIMEOUT_MS, 3000)
                except Exception:
                    pass
                self._atspi = Atspi
            except Exception as exc:
                self._atspi = None
                log(f"focus: AT-SPI unavailable ({exc.__class__.__name__}: {exc})")
        return self._atspi

    def get(self):
        mode = config.get_focus_check()
        if mode == "off":
            return None
        atspi = self._module()
        if atspi is None:
            return None
        try:
            found = self._active_windows(atspi)
        except Exception as exc:
            if not self._warned:
                self._warned = True
                log(f"focus: AT-SPI lookup failed ({exc.__class__.__name__}: {exc})")
            return None
        if not found:
            return None
        others = [f for f in found if f[0] != SHELL_APP]
        app_name, pid, path, title = (others or found)[0]
        return Signature(app_id=app_name, atspi_name=app_name, app_name=app_name, pid=pid,
                         window_id=path, title=title, source="atspi", check=mode)

    @staticmethod
    def _active_windows(atspi):
        """(application name, pid, object path, title) of every window with the ACTIVE state.
        An application that vanished or does not answer is skipped."""
        active = atspi.StateType.ACTIVE
        desktop = atspi.get_desktop(0)
        found = []
        for i in range(desktop.get_child_count()):
            try:
                app = desktop.get_child_at_index(i)
                if app is None:
                    continue
                for j in range(app.get_child_count()):
                    win = app.get_child_at_index(j)
                    if win is None or not win.get_state_set().contains(active):
                        continue
                    pid = app.get_process_id()
                    found.append((app.get_name() or "", pid if isinstance(pid, int) and pid > 0 else None,
                                  str(getattr(win, "path", "") or ""), win.get_name() or ""))
            except Exception:
                continue
        return found


class FocusChain(FocusProvider):
    name = "chain"

    def __init__(self, *providers):
        self.providers = [p for p in providers if p is not None]

    def get(self):
        for provider in self.providers:
            try:
                sig = provider.get()
            except Exception as exc:
                log(f"focus: {provider.name} lookup failed ({exc.__class__.__name__}: {exc})")
                continue
            if sig is not None:
                return sig
        return None


def default_focus(fetch=None):
    """The signature source of the daemon: the UI client when `fetch` is given, else AT-SPI."""
    return FocusChain(UiFocus(fetch) if fetch is not None else None, AtspiFocus())
