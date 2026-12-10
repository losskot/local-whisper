#!/usr/bin/env bash
# local-whisper for Linux: uninstaller, the reverse of install.sh (ARCHITECTURE section 10).
#
# Removes only what install.sh put there, and only when it is still that: the systemd user unit
# (after `systemctl --user disable --now local-whisper.service`), the extension symlink and the
# lwctl symlink. ~/.local-whisper (settings, recent dictations, the voice archive) and the log
# directory are kept.
#
# What it never does: touch VocaLinux, call gnome-extensions, restart or reload GNOME Shell, write
# dconf or gsettings, use sudo. The extension stays loaded in the running session until the next
# login; the command that unloads it earlier is printed, not run. Every location is derived from
# $HOME alone, as in install.sh.
set -euo pipefail

EXT_UUID="local-whisper@local"
UNIT_NAME="local-whisper.service"

usage() {
  cat <<'EOF'
Usage: uninstall.sh [-h|--help]

Stops and disables local-whisper.service, removes the unit, the extension symlink and the lwctl
symlink that install.sh created. ~/.local-whisper is kept.
EOF
}

say() { printf '%s\n' "$*"; }
warn() { printf 'warning: %s\n' "$*" >&2; }
die() { printf 'error: %s\n' "$1" >&2; exit "${2:-1}"; }
have() { command -v "$1" >/dev/null 2>&1; }

while [ $# -gt 0 ]; do
  case "$1" in
    -h | --help) usage; exit 0 ;;
    *) printf 'unknown option: %s\n' "$1" >&2; usage >&2; exit 2 ;;
  esac
  shift
done

if [ -z "${HOME:-}" ] || [ "$HOME" = "/" ] || [ ! -d "$HOME" ]; then die "HOME is not set to a usable directory" 2; fi

CONFIG_DIR="$HOME/.local-whisper"
STATE_DIR="$HOME/.local/state/local-whisper"
UNIT="$HOME/.config/systemd/user/$UNIT_NAME"
EXT_LINK="$HOME/.local/share/gnome-shell/extensions/$EXT_UUID"
LWCTL_LINK="$HOME/.local/bin/lwctl"

remove_unit() {
  if [ ! -e "$UNIT" ] && [ ! -L "$UNIT" ]; then
    say "absent     $UNIT"
    return
  fi
  if [ -L "$UNIT" ] || ! grep -q -- '-m localwhisper' "$UNIT"; then
    warn "$UNIT is not the unit install.sh writes; left alone"
    return
  fi
  if have systemctl; then
    if systemctl --user disable --now "$UNIT_NAME"; then
      say "stopped    $UNIT_NAME and disabled it"
    else
      warn "systemctl --user disable --now $UNIT_NAME failed"
    fi
  else
    warn "systemctl not found: the unit file is removed but nothing was stopped"
  fi
  rm -f "$UNIT"
  say "removed    $UNIT"
  if have systemctl; then
    if systemctl --user daemon-reload; then
      say "reloaded   systemd user manager"
    else
      warn "systemctl --user daemon-reload failed"
    fi
  fi
}

remove_link() {  # remove_link LINK SUFFIX: remove LINK when it is a symlink whose target ends in SUFFIX
  local link=$1 suffix=$2
  if [ -L "$link" ]; then
    local current
    current=$(readlink "$link")
    case $current in
      */"$suffix")
        rm -f "$link"
        say "removed    $link -> $current" ;;
      *) warn "$link points to $current, not to a local-whisper checkout; left alone" ;;
    esac
  elif [ -e "$link" ]; then
    warn "$link is not a symlink; left alone"
  else
    say "absent     $link"
  fi
}

remove_unit
remove_link "$EXT_LINK" "extension/$EXT_UUID"
remove_link "$LWCTL_LINK" "bin/lwctl"

cat <<EOF

Kept: $CONFIG_DIR (settings, recent dictations, voice archive) and $STATE_DIR (log).
VocaLinux was not touched.
A running GNOME Shell keeps the extension loaded until the next login. To unload it now:
  gnome-extensions disable $EXT_UUID
EOF
