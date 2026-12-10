#!/bin/bash
# Start a nested headless GNOME Shell on its own private D-Bus session (ARCHITECTURE 9.3).
#
#   NR=<scratch dir> start.sh <timeout-seconds> <logname> [extra gnome-shell args]
#
# Everything the shell can reach is private: `env -i` drops the live session's variables,
# `dbus-run-session` provides a throwaway session bus and inner.sh provides a stand-in system
# bus, so logind, GDM and the live session bus are never contacted. Never start gnome-shell
# outside this script and never remove `env -i`.
set -u
NR=${NR:?NR (scratch directory) must be set}
[ -d "$NR" ] || { echo "start.sh: NR=$NR is not a directory" >&2; exit 2; }
case "$NR" in /*) ;; *) echo "start.sh: NR must be an absolute path" >&2; exit 2;; esac
if [ "$#" -lt 2 ]; then set -- "${1:-60}" "${2:-run}"; fi
T=$1; LOG=$2; shift 2
HERE=$(cd "$(dirname "$0")" && pwd)
mkdir -p "$NR/home" "$NR/cfg" "$NR/data" "$NR/cache" "$NR/state" "$NR/logs" "$NR/rt"
chmod 700 "$NR/rt"
# Only variables named LW_* and listed in NESTED_FORWARD cross the `env -i` barrier (for example LW_TEST=1).
EXTRA=()
for v in ${NESTED_FORWARD:-}; do
  case "$v" in LW_[A-Z0-9_]*) [ -n "${!v+x}" ] && EXTRA+=("$v=${!v}");; esac
done
exec timeout --signal=TERM --kill-after=5 "$T" env -i \
  HOME="$NR/home" PATH=/usr/local/bin:/usr/bin:/bin LANG=C.UTF-8 NR="$NR" \
  XDG_CONFIG_HOME="$NR/cfg" XDG_DATA_HOME="$NR/data" XDG_CACHE_HOME="$NR/cache" XDG_STATE_HOME="$NR/state" \
  XDG_RUNTIME_DIR="$NR/rt" XDG_DATA_DIRS=/usr/local/share:/usr/share XDG_CONFIG_DIRS=/etc/xdg \
  GSETTINGS_BACKEND=keyfile XDG_SESSION_TYPE=wayland XDG_CURRENT_DESKTOP=GNOME NO_AT_BRIDGE=1 SHELL_NESTED=1 \
  "${EXTRA[@]}" \
  dbus-run-session -- "$HERE/inner.sh" "$@" > "$NR/logs/$LOG.out" 2> "$NR/logs/$LOG.err"
