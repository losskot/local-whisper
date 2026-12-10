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
  AtspiFocus()      the active window of the focused application through AT-SPI (read-only);
                    needs `toolkit-accessibility`. The lookup runs in a helper process
                    (`atspi_helper.py`, kept alive between calls: about 0.17 s for the first call,
                    about 10 ms after), because libatspi aborts the whole process when the
                    accessibility bus is unreachable. A dead helper means "focus unavailable"
                    (the check is skipped), logged once per outage; the next attempt waits 2 s,
                    doubling up to 60 s.
  FocusChain(...)   the first provider that answers; `default_focus(fetch)` is the chain
                    UiFocus, AtspiFocus.

A signature from one source never equals one from another (the window ids differ), so if the
UI client connects or drops between a key release and the insertion the check reports a moved
focus once; the cost is a manual paste, which SPEC 8.3 accepts for false alarms.
"""

import json
import math
import os
import select
import signal
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from . import config
from .atspi_helper import active_windows
from .log import log
from .textproc import _app_ids, _norm_app_id

SHELL_APP = "gnome-shell"       # AT-SPI reports the Shell itself as an active window as well
HELPER_PATH = Path(__file__).with_name("atspi_helper.py")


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

    def close(self):
        """Release what the provider holds (a child process); a no-op for most."""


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


class HelperError(Exception):
    """The helper gave no usable answer. `fatal`: it never will (gi or Atspi cannot be imported)."""

    def __init__(self, message, fatal=False):
        super().__init__(message)
        self.fatal = fatal


class AtspiHelper:
    """Client of `atspi_helper.py`: one child process that is started at the first query and kept
    until it dies, times out or `close()` is called. `command` and `env` are for tests (a fake
    helper, a dead accessibility bus); `env=None` inherits the daemon's environment.

    `query()` returns `[(app name, pid, path, title), ...]` or raises HelperError. A helper that
    exits (SIGABRT from libatspi included) or does not answer within `startup_secs` (first query)
    or `query_secs` is killed and reaped before the error is raised; the next `query()` starts a
    new one. Calls are serialised by a lock."""

    def __init__(self, command=None, env=None, startup_secs=3.0, query_secs=1.0):
        self.command = list(command) if command else [sys.executable, "-I", str(HELPER_PATH)]
        self.env = env
        self.startup_secs = startup_secs
        self.query_secs = query_secs
        self._proc = None
        self._err = None
        self._buf = b""
        self._lock = threading.Lock()

    @property
    def running(self):
        return self._proc is not None and self._proc.poll() is None

    def query(self):
        with self._lock:
            fresh = not self.running
            if fresh:
                self._spawn()
            try:
                self._proc.stdin.write(b"get\n")
            except OSError:
                pass                    # the helper is gone; its last words or its exit status follow
            line = self._read_line(time.monotonic() + (self.startup_secs if fresh else self.query_secs))
            return self._parse(line)

    def close(self):
        with self._lock:
            proc = self._proc
            if proc is None:
                return
            try:
                proc.stdin.write(b"quit\n")
            except OSError:
                pass
            try:
                proc.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                pass
            self._discard()

    def _spawn(self):
        self._discard()
        self._err = tempfile.TemporaryFile("a+b")      # what libatspi says before it aborts
        self._buf = b""
        try:
            self._proc = subprocess.Popen(self.command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                          stderr=self._err, env=self.env, bufsize=0, close_fds=True)
        except OSError as exc:
            self._discard()
            raise HelperError(f"cannot start the helper ({exc.__class__.__name__}: {exc})")

    def _discard(self):
        """Kill, reap and forget the current helper and its pipes."""
        proc, self._proc = self._proc, None
        if proc is not None:
            if proc.poll() is None:
                proc.kill()
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                pass
            for pipe in (proc.stdin, proc.stdout):
                try:
                    pipe.close()
                except OSError:
                    pass
        if self._err is not None:
            self._err.close()
            self._err = None

    def _read_line(self, deadline):
        fd = self._proc.stdout.fileno()
        while b"\n" not in self._buf:
            left = deadline - time.monotonic()
            if left <= 0:
                self._discard()
                raise HelperError("the helper did not answer in time")
            if not select.select([fd], [], [], left)[0]:
                continue
            chunk = os.read(fd, 65536)
            if not chunk:
                raise HelperError(self._died())
            self._buf += chunk
        line, _, self._buf = self._buf.partition(b"\n")
        return line

    def _died(self):
        """Reap the helper that closed its output and say how it ended, with its last stderr line."""
        proc = self._proc
        try:
            code = proc.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            code = None
        last = ""
        try:
            self._err.seek(0)
            lines = [x.strip() for x in self._err.read().decode("utf-8", "replace").splitlines() if x.strip()]
            last = lines[-1][:200] if lines else ""
        except (OSError, ValueError):
            pass
        self._discard()
        if code is None:
            how = "closed its output"
        elif code < 0:
            try:
                how = f"was killed by {signal.Signals(-code).name}"
            except ValueError:
                how = f"was killed by signal {-code}"
        else:
            how = f"exited with status {code}"
        return f"the helper {how}" + (f": {last}" if last else "")

    def _parse(self, line):
        try:
            reply = json.loads(line.decode("utf-8", "replace"))
        except ValueError:
            self._discard()
            raise HelperError("the helper sent an unreadable answer")
        if not isinstance(reply, dict):
            self._discard()
            raise HelperError("the helper sent an unreadable answer")
        if reply.get("ok") is not True:
            raise HelperError(str(reply.get("error") or "the helper reported an error")[:200],
                              fatal=bool(reply.get("fatal")))
        found = []
        for item in reply.get("windows") if isinstance(reply.get("windows"), list) else []:
            if isinstance(item, list) and len(item) == 4 and isinstance(item[0], str) \
                    and isinstance(item[2], str) and isinstance(item[3], str):
                pid = item[1]
                found.append((item[0], pid if isinstance(pid, int) and not isinstance(pid, bool) else None,
                              item[2], item[3]))
        return found


class AtspiFocus(FocusProvider):
    """The active window through AT-SPI. Normally the lookup runs in the helper process (`helper`
    is an AtspiHelper, built on first use when not given); `atspi` is a module object (a fake in
    tests) and makes the lookup run in this process instead.

    A failed lookup returns None. A helper outage is logged once (`focus: AT-SPI unavailable
    (<why>)`), and while it lasts the helper is tried again after 2 s, 4 s, ... 60 s, so a bus
    that stays down costs one failed start every 60 s at most and no time in between. The end of
    an outage is logged as well. A helper that reports that gi or Atspi cannot be imported is not
    tried again."""

    name = "atspi"
    RETRY_FIRST_SECS = 2.0
    RETRY_MAX_SECS = 60.0

    def __init__(self, atspi=None, helper=None, clock=time.monotonic):
        self._atspi = atspi
        self._helper = helper
        self._clock = clock
        self._warned = False
        self._down = False
        self._delay = 0.0
        self._retry_at = 0.0

    def close(self):
        if self._helper is not None:
            self._helper.close()

    def get(self):
        mode = config.get_focus_check()
        if mode == "off":
            return None
        found = self._lookup_in_process() if self._atspi is not None else self._lookup_in_helper()
        if not found:
            return None
        others = [f for f in found if f[0] != SHELL_APP]
        app_name, pid, path, title = (others or found)[0]
        return Signature(app_id=app_name, atspi_name=app_name, app_name=app_name, pid=pid,
                         window_id=path, title=title, source="atspi", check=mode)

    def _lookup_in_process(self):
        try:
            return self._active_windows(self._atspi)
        except Exception as exc:
            if not self._warned:
                self._warned = True
                log(f"focus: AT-SPI lookup failed ({exc.__class__.__name__}: {exc})")
            return None

    def _lookup_in_helper(self):
        if self._clock() < self._retry_at:
            return None
        if self._helper is None:
            self._helper = AtspiHelper()
        try:
            found = self._helper.query()
        except HelperError as exc:
            self._delay = min(self._delay * 2, self.RETRY_MAX_SECS) if self._delay else self.RETRY_FIRST_SECS
            self._retry_at = math.inf if exc.fatal else self._clock() + self._delay
            if not self._down:
                self._down = True
                log(f"focus: AT-SPI unavailable ({exc})")
            return None
        if self._down:
            self._down = False
            self._delay = 0.0
            log("focus: AT-SPI available again")
        return found

    _active_windows = staticmethod(active_windows)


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

    def close(self):
        for provider in self.providers:
            provider.close()


def default_focus(fetch=None):
    """The signature source of the daemon: the UI client when `fetch` is given, else AT-SPI."""
    return FocusChain(UiFocus(fetch) if fetch is not None else None, AtspiFocus())
