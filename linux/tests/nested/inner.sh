#!/bin/bash
# Runs inside the private session bus created by start.sh. Starts the stand-in system bus
# (mandatory: without it gnome-shell talks to the live logind and GDM) and then the nested shell.
NR=${NR:?}
case "${DBUS_SESSION_BUS_ADDRESS:-}" in
  unix:path=/tmp/dbus-*|unix:path="$NR"/*) ;;
  *) echo "inner.sh: refusing, session bus is not private: ${DBUS_SESSION_BUS_ADDRESS:-unset}" >&2; exit 2;;
esac
[ "${XDG_RUNTIME_DIR:-}" = "$NR/rt" ] || { echo "inner.sh: XDG_RUNTIME_DIR is not $NR/rt" >&2; exit 2; }
rm -f "$NR/rt/fake-system-bus"
dbus-daemon --session --nofork --address="unix:path=$NR/rt/fake-system-bus" > "$NR/logs/fakesys.out" 2> "$NR/logs/fakesys.err" &
FAKE=$!
trap 'kill $FAKE 2>/dev/null' EXIT
for _ in $(seq 1 50); do [ -S "$NR/rt/fake-system-bus" ] && break; sleep 0.1; done
[ -S "$NR/rt/fake-system-bus" ] || { echo "inner.sh: stand-in system bus did not come up" >&2; exit 3; }
export DBUS_SYSTEM_BUS_ADDRESS="unix:path=$NR/rt/fake-system-bus"
gnome-shell --headless --wayland --no-x11 --wayland-display=nested-wl-0 --virtual-monitor 1280x800 "$@"
