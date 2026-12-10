#!/bin/bash
# Print the private session bus address of the nested shell that belongs to scratch dir $NR,
# and refuse anything that is not a throwaway /tmp/dbus-* bus (never print the live bus).
NR=${NR:?NR (scratch directory) must be set}
A=
for P in $(pgrep -u "$(id -u)" -f '^gnome-shell --headless --wayland --no-x11 --wayland-display=nested-wl-0'); do
  if tr '\0' '\n' < "/proc/$P/environ" 2>/dev/null | grep -qx "XDG_RUNTIME_DIR=$NR/rt"; then
    A=$(tr '\0' '\n' < "/proc/$P/environ" | grep '^DBUS_SESSION_BUS_ADDRESS=' | cut -d= -f2-)
    break
  fi
done
case "$A" in unix:path=/tmp/dbus-*) echo "$A";; *) echo "refusing: ${A:-no nested shell for $NR}" >&2; exit 2;; esac
