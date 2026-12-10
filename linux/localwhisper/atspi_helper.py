"""AT-SPI lookup in a child process (M4-1): the part of `focus.AtspiFocus` that must not run in the daemon.

`Atspi.get_desktop(0)` ends the whole interpreter with SIGABRT (`dbind-ERROR: AT-SPI: Couldn't
connect to accessibility bus`) when the accessibility bus is unreachable, and no `except` clause
catches that. The daemon therefore starts this file as a separate process; if the process dies, the
daemon reads that as "focus unavailable" and carries on.

Protocol on stdin and stdout, one line each way, strictly request and reply:

  request  `get`       the active windows now
           `quit`      exit (end of input does the same)
  reply    `{"ok": true, "windows": [[app name, pid or null, object path, title], ...]}`
           `{"ok": false, "error": "<Class>: <message>"}`          the lookup raised
           `{"ok": false, "fatal": true, "error": "..."}`          gi or Atspi cannot be imported
                                                                    (the process exits after it)

The module is run by path with `python3 -I`, so it imports nothing from the `localwhisper` package;
`focus.AtspiFocus` imports `active_windows` from it for in-process use with a fake Atspi in tests.
"""

import json
import sys

CALL_TIMEOUT_MS = 300       # a hung application must not stall one lookup for 800 ms
BUS_TIMEOUT_MS = 3000


def active_windows(atspi):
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


def load_atspi():
    """The `gi.repository.Atspi` module with the per-call timeouts set. Importing does not touch
    the accessibility bus; the first `get_desktop` does."""
    import gi
    gi.require_version("Atspi", "2.0")
    from gi.repository import Atspi
    try:
        Atspi.set_timeout(CALL_TIMEOUT_MS, BUS_TIMEOUT_MS)
    except Exception:
        pass
    return Atspi


def _send(out, reply):
    out.write(json.dumps(reply) + "\n")            # ASCII only: the stream encoding depends on the locale
    out.flush()


def _describe(exc):
    return f"{exc.__class__.__name__}: {exc}"


def serve(stdin, stdout, load=load_atspi):
    """Answer requests until `quit` or the end of input; returns the exit status. The module is
    loaded at the first `get`, so a daemon that never asks never pays for it."""
    atspi = None
    while True:
        line = stdin.readline()
        if not line:
            return 0
        request = line.strip()
        if request == "quit":
            return 0
        if request != "get":
            _send(stdout, {"ok": False, "error": f"unknown request {request[:40]!r}"})
            continue
        if atspi is None:
            try:
                atspi = load()
            except Exception as exc:
                _send(stdout, {"ok": False, "fatal": True, "error": _describe(exc)})
                return 0
        try:
            windows = active_windows(atspi)
        except Exception as exc:
            _send(stdout, {"ok": False, "error": _describe(exc)})
            continue
        _send(stdout, {"ok": True, "windows": [list(w) for w in windows]})


def main():
    try:
        import resource
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))    # the abort is expected: no core file, no crash report
    except (ImportError, ValueError, OSError):
        pass
    return serve(sys.stdin, sys.stdout)


if __name__ == "__main__":
    raise SystemExit(main())
