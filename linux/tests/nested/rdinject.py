#!/usr/bin/env python3
"""Key injector for the nested GNOME Shell session only (ARCHITECTURE 9.3).

    rdinject.py --address unix:path=/tmp/dbus-XXXX 97            tap evdev key 97 (Right Ctrl)
    rdinject.py --address A 97:down sleep:300 97:up              hold for 300 ms
    rdinject.py --address A 29:down 47 29:up                     Ctrl+V
    rdinject.py --address A --serve                              one session, token lines on stdin

The nested seat has no keyboard until the first key event arrives, and the first event is lost
because the client only binds its keyboard afterwards. A session therefore starts with a priming
tap of Left Shift (an inert key) and a short wait, so every later event reaches the focused
window; the window sees that one Shift_L release. `--no-prime` turns this off.

Opens one connection to the PRIVATE session bus, creates an org.gnome.Mutter.RemoteDesktop
session, starts it (no ScreenCast link is needed) and sends NotifyKeyboardKeycode for each
event. The session lives and dies with the connection, so everything happens in one process.
It refuses any bus address that is not a throwaway `unix:path=/tmp/dbus-*` socket: the live
session bus must never receive synthetic input.
"""

import argparse
import re
import sys
import time

PRIVATE_BUS_RE = re.compile(r"^unix:path=/tmp/dbus-[A-Za-z0-9._-]+(,guid=[0-9a-f]+)?$")
PRIME_KEY = 42  # KEY_LEFTSHIFT
DEST = "org.gnome.Mutter.RemoteDesktop"
ROOT_PATH = "/org/gnome/Mutter/RemoteDesktop"
SESSION_IFACE = "org.gnome.Mutter.RemoteDesktop.Session"


class RefusedBus(ValueError):
    """The bus address is not a private nested-session bus."""


def require_private_bus(address):
    """Return `address` when it is a throwaway /tmp/dbus-* bus, else raise RefusedBus."""
    if not isinstance(address, str) or not PRIVATE_BUS_RE.match(address):
        raise RefusedBus(f"refusing bus address {address!r}: only unix:path=/tmp/dbus-* is allowed")
    return address


def parse_events(tokens, hold_ms=60):
    """Turn CLI tokens into [(kind, value)] with kind in down, up, sleep (seconds)."""
    events = []
    for tok in tokens:
        if tok.startswith("sleep:"):
            events.append(("sleep", int(tok[6:]) / 1000.0))
        elif tok.endswith(":down"):
            events.append(("down", int(tok[:-5])))
        elif tok.endswith(":up"):
            events.append(("up", int(tok[:-3])))
        else:
            code = int(tok)
            events += [("down", code), ("sleep", hold_ms / 1000.0), ("up", code), ("sleep", 0.03)]
    return events


class Injector:
    """One RemoteDesktop session on the private bus; it lives as long as this object."""

    def __init__(self, address, settle=0.3, prime=True):
        require_private_bus(address)
        import gi
        gi.require_version("Gio", "2.0")
        from gi.repository import Gio, GLib
        self._GLib = GLib
        self._conn = Gio.DBusConnection.new_for_address_sync(
            address,
            Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION,
            None, None)
        self._Gio = Gio
        self._pressed = set()
        self._session = self._call(ROOT_PATH, DEST, "CreateSession", None, "(o)").unpack()[0]
        self._call(self._session, SESSION_IFACE, "Start", None, "()")
        time.sleep(settle)
        if prime:
            self.send([("down", PRIME_KEY), ("sleep", 0.05), ("up", PRIME_KEY), ("sleep", 0.4)])

    def _call(self, path, iface, method, params, reply):
        return self._conn.call_sync(DEST, path, iface, method, params,
                                    self._GLib.VariantType(reply) if reply else None,
                                    self._Gio.DBusCallFlags.NONE, 5000, None)

    def send(self, events):
        for kind, value in events:
            if kind == "sleep":
                time.sleep(value)
                continue
            self._call(self._session, SESSION_IFACE, "NotifyKeyboardKeycode",
                       self._GLib.Variant("(ub)", (value, kind == "down")), "()")
            (self._pressed.add if kind == "down" else self._pressed.discard)(value)

    def close(self):
        try:
            for code in sorted(self._pressed):  # never leave a key stuck down in the nested session
                self._call(self._session, SESSION_IFACE, "NotifyKeyboardKeycode",
                           self._GLib.Variant("(ub)", (code, False)), "()")
            self._pressed.clear()
            self._call(self._session, SESSION_IFACE, "Stop", None, "()")
        finally:
            self._conn.close_sync(None)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


def inject(address, events, settle=0.3, prime=True):
    """Send the events through one RemoteDesktop session on the private bus `address`."""
    with Injector(address, settle, prime) as injector:
        injector.send(events)


def serve(address, hold_ms, prime=True, stdin=None, stdout=None):
    """Keep one session open and run one line of tokens per input line; answer `ok` (or
    `error: ...`) after each. This keeps the virtual keyboard attached to the nested seat
    between the calls of a test. `quit` or end of input closes the session."""
    stdin, stdout = stdin or sys.stdin, stdout or sys.stdout
    with Injector(address, prime=prime) as injector:
        print("ready", file=stdout, flush=True)
        for line in stdin:
            line = line.strip()
            if line == "quit":
                break
            try:
                injector.send(parse_events(line.split(), hold_ms))
                print("ok", file=stdout, flush=True)
            except Exception as exc:  # report to the caller, keep the session
                print(f"error: {exc}", file=stdout, flush=True)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--address", required=True, help="private session bus address (unix:path=/tmp/dbus-*)")
    ap.add_argument("--hold-ms", type=int, default=60, help="hold time of a plain tap")
    ap.add_argument("--no-prime", action="store_true", help="skip the priming Left Shift tap")
    ap.add_argument("--serve", action="store_true", help="read token lines from stdin, keep one session open")
    ap.add_argument("keys", nargs="*", help="evdev code, CODE:down, CODE:up or sleep:MS")
    args = ap.parse_args(argv)
    try:
        require_private_bus(args.address)
    except RefusedBus as exc:
        print(f"rdinject: {exc}", file=sys.stderr)
        return 2
    if args.serve:
        serve(args.address, args.hold_ms, prime=not args.no_prime)
    elif args.keys:
        inject(args.address, parse_events(args.keys, args.hold_ms), prime=not args.no_prime)
    else:
        ap.error("give keys or --serve")
    return 0


if __name__ == "__main__":
    sys.exit(main())
