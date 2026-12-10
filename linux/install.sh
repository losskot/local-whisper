#!/usr/bin/env bash
# local-whisper for Linux: installer (ARCHITECTURE section 10, PLAN T18).
#
# What it does, every step idempotent (a second run changes nothing and says "unchanged"):
#   - creates ~/.local-whisper and ~/.local/state/local-whisper;
#   - writes api.json, model (API) and a seeded prompt there, only where the file does not exist;
#   - installs systemd/local-whisper.service into ~/.config/systemd/user with @LINUX_DIR@ replaced
#     by the absolute path of this directory, then runs `systemctl --user daemon-reload`;
#   - symlinks the GNOME Shell extension into ~/.local/share/gnome-shell/extensions;
#   - symlinks bin/lwctl into ~/.local/bin;
#   - prints the steps that need a human.
#
# What it never does: stop, disable or reconfigure VocaLinux or any other program; restart,
# reload or log out of GNOME Shell; write dconf or gsettings; use sudo; enable the unit at login
# unless --enable is given. Every location is derived from $HOME alone (XDG_* and LW_* variables
# are ignored on purpose), so `HOME=$(mktemp -d) ./install.sh` stays inside that directory.
set -euo pipefail

EXT_UUID="local-whisper@local"
UNIT_NAME="local-whisper.service"

usage() {
  cat <<'EOF'
Usage: install.sh [--no-start] [--enable] [-h|--help]

  (no option)  install the files and reload the systemd user manager. If the running GNOME
               Shell already knows the extension, `gnome-extensions enable` is run for it.
               The unit is neither enabled nor started.
  --no-start   no gnome-extensions call and the unit is not started; `systemctl --user
               daemon-reload` still runs, and with --enable the unit is enabled.
  --enable     enable the unit at every login (`systemctl --user enable`) and start it now
               (`systemctl --user start`, skipped by --no-start).

Run `./uninstall.sh` to reverse the installation; ~/.local-whisper is kept.
EOF
}

say() { printf '%s\n' "$*"; }
warn() { printf 'warning: %s\n' "$*" >&2; }
die() { printf 'error: %s\n' "$1" >&2; exit "${2:-1}"; }
have() { command -v "$1" >/dev/null 2>&1; }
py_has() { PYTHONDONTWRITEBYTECODE=1 python3 -c "$1" >/dev/null 2>&1; }

START=1
ENABLE=0
while [ $# -gt 0 ]; do
  case "$1" in
    --no-start) START=0 ;;
    --enable) ENABLE=1 ;;
    -h | --help) usage; exit 0 ;;
    *) printf 'unknown option: %s\n' "$1" >&2; usage >&2; exit 2 ;;
  esac
  shift
done

# ---------------------------------------------------------------- locations

if [ -z "${HOME:-}" ] || [ "$HOME" = "/" ] || [ ! -d "$HOME" ]; then die "HOME is not set to a usable directory" 2; fi
LINUX_DIR=$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)
case $LINUX_DIR in
  *[!A-Za-z0-9._/@+-]*)
    die "the path $LINUX_DIR has characters a systemd unit cannot carry unquoted; use a plain path" ;;
esac

CONFIG_DIR="$HOME/.local-whisper"
STATE_DIR="$HOME/.local/state/local-whisper"
UNIT_DIR="$HOME/.config/systemd/user"
UNIT="$UNIT_DIR/$UNIT_NAME"
EXT_DIR="$HOME/.local/share/gnome-shell/extensions"
EXT_LINK="$EXT_DIR/$EXT_UUID"
EXT_TARGET="$LINUX_DIR/extension/$EXT_UUID"
BIN_DIR="$HOME/.local/bin"
LWCTL_LINK="$BIN_DIR/lwctl"
LWCTL_TARGET="$LINUX_DIR/bin/lwctl"

[ -f "$LINUX_DIR/systemd/$UNIT_NAME" ] || die "missing $LINUX_DIR/systemd/$UNIT_NAME"
[ -d "$EXT_TARGET" ] || die "missing $EXT_TARGET"
if [ -e "$EXT_LINK" ] && [ ! -L "$EXT_LINK" ]; then
  die "$EXT_LINK exists and is not a symlink; nothing was changed. Move it away and run again."
fi

# ---------------------------------------------------------------- checks (information only)

check_prereqs() {
  say "Checks (information only):"
  have python3 || die "python3 is not installed"
  py_has 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' \
    || die "python3 3.11 or newer is required (found $(python3 -c 'import platform; print(platform.python_version())'))"
  say "  ok       python3 $(python3 -c 'import platform; print(platform.python_version())')"
  if PYTHONPATH="$LINUX_DIR" py_has 'import localwhisper'; then
    say "  ok       the localwhisper package imports from $LINUX_DIR"
  else
    warn "the localwhisper package does not import from $LINUX_DIR"
  fi
  if py_has 'import evdev'; then
    say "  ok       python-evdev"
  else
    warn "python-evdev is missing: the daemon runs but hold-to-talk is off"
  fi
  case " $(id -nG) " in
    *" input "*) say "  ok       user is in the input group" ;;
    *) warn "user is not in the input group (or the group is not active in this session): /dev/input cannot be read, so hold-to-talk is off" ;;
  esac
  if have pw-record; then
    say "  ok       recorder: pw-record"
  elif have ffmpeg; then
    say "  ok       recorder: ffmpeg"
  else
    warn "neither pw-record nor ffmpeg is installed: nothing can be recorded"
  fi
  if have wl-copy; then
    say "  ok       clipboard writer for the ydotool path: wl-copy"
  elif have xclip; then
    say "  ok       clipboard writer for the ydotool path: xclip"
  else
    warn "neither wl-copy nor xclip is installed: without the Shell extension nothing can be pasted"
  fi
  have ydotool || warn "ydotool is not installed: without the Shell extension nothing can be pasted"
  have notify-send || warn "notify-send is not installed: notifications are limited to the UI clients"
  have pw-play || warn "pw-play is not installed: no sounds"
  if py_has "import gi; gi.require_version('Gtk', '3.0'); gi.require_version('AyatanaAppIndicator3', '0.1')"; then
    say "  ok       GTK3 and AyatanaAppIndicator3 (fallback UI)"
  else
    warn "GTK3 or AyatanaAppIndicator3 is missing: no fallback tray icon and overlay until the Shell extension is loaded"
  fi
  if [ -e "$HOME/.config/autostart/vocalinux.desktop" ] || pgrep -f 'vocalinux\.main' >/dev/null 2>&1; then
    say "  note     VocaLinux is present (autostart entry or running process); this script leaves it alone"
  fi
}

# ---------------------------------------------------------------- files

write_if_absent() {
  local path=$1
  if [ -e "$path" ] || [ -L "$path" ]; then
    cat >/dev/null
    say "kept       $path (already exists)"
  else
    cat >"$path"
    say "created    $path"
  fi
}

write_defaults() {
  mkdir -p -m 700 "$CONFIG_DIR"
  mkdir -p "$CONFIG_DIR/voice-archive" "$STATE_DIR"
  say "ready      $CONFIG_DIR and $STATE_DIR"

  # Same content the daemon writes on its first start (localwhisper.config.API_DEFAULTS).
  write_if_absent "$CONFIG_DIR/api.json" <<'EOF'
{
  "providers": [
    {
      "kind": "whispercpp",
      "url": "http://127.0.0.1:8002/inference",
      "health_url": "http://127.0.0.1:8002/health"
    }
  ],
  "local": {
    "whisper_cli": null,
    "models_dir": null,
    "server_url": "http://127.0.0.1:8003/inference",
    "fallback_model": "large-v3-turbo"
  },
  "chord_guard_ms": 350
}
EOF

  # Without this file the model setting reads `medium`, which is a local model name, not the API.
  write_if_absent "$CONFIG_DIR/model" <<'EOF'
API
EOF

  # A writing sample of the owner's language mix, not an instruction (SPEC 6.4).
  write_if_absent "$CONFIG_DIR/prompt" <<'EOF'
Привет, это проверка диктовки. Привіт, це перевірка диктування. Let's deploy the API to the server, потім перевіримо логи в Telegram.
EOF
}

render_unit() {  # the unit text with @LINUX_DIR@ replaced; a trailing "x" keeps the final newline
  local text
  text=$(cat "$LINUX_DIR/systemd/$UNIT_NAME"; printf x)
  printf '%s' "${text//@LINUX_DIR@/"$LINUX_DIR"}"
}

UNIT_TMP=""

install_unit() {
  mkdir -p "$UNIT_DIR"
  local want current=""
  want=$(render_unit)
  if [ -f "$UNIT" ] && [ ! -L "$UNIT" ]; then
    current=$(cat "$UNIT"; printf x)
  fi
  if [ "$want" = "$current" ]; then
    say "unchanged  $UNIT"
    return
  fi
  local verb=created
  if [ -e "$UNIT" ] || [ -L "$UNIT" ]; then verb=updated; fi
  UNIT_TMP="$UNIT_DIR/.$UNIT_NAME.$$"
  trap 'rm -f "$UNIT_TMP"' EXIT
  printf '%s' "${want%x}" >"$UNIT_TMP"
  chmod 644 "$UNIT_TMP"
  mv -f "$UNIT_TMP" "$UNIT"
  say "$verb    $UNIT"
}

link_to() {  # link_to LINK TARGET: create or repair a symlink; never replaces a real file
  local link=$1 target=$2
  if [ -L "$link" ]; then
    local current
    current=$(readlink "$link")
    if [ "$current" = "$target" ]; then
      say "unchanged  $link -> $target"
    else
      ln -sfn "$target" "$link"
      say "updated    $link -> $target (was $current)"
    fi
  elif [ -e "$link" ]; then
    warn "$link exists and is not a symlink; left alone"
  else
    ln -s "$target" "$link"
    say "created    $link -> $target"
  fi
}

# ---------------------------------------------------------------- session steps

reload_systemd() {
  if ! have systemctl; then
    warn "systemctl not found: the unit is installed but nothing was reloaded"
    return
  fi
  if systemctl --user daemon-reload; then
    say "reloaded   systemd user manager"
  else
    warn "systemctl --user daemon-reload failed (no user session bus?)"
  fi
}

enable_unit() {
  have systemctl || { warn "--enable needs systemctl"; return; }
  if systemctl --user enable "$UNIT_NAME"; then
    say "enabled    $UNIT_NAME (starts at every login)"
  else
    warn "systemctl --user enable $UNIT_NAME failed"
    return
  fi
  if [ "$START" = 1 ]; then
    if systemctl --user start "$UNIT_NAME"; then
      say "started    $UNIT_NAME"
    else
      warn "systemctl --user start $UNIT_NAME failed; see: journalctl --user -u local-whisper -n 30"
    fi
  fi
}

activate_extension() {
  have gnome-extensions || { say "extension  gnome-extensions not found; skipped"; return; }
  local known
  known=$(gnome-extensions list 2>/dev/null || true)
  case $'\n'"$known"$'\n' in
    *$'\n'"$EXT_UUID"$'\n'*)
      if gnome-extensions enable "$EXT_UUID"; then
        say "enabled    extension $EXT_UUID in the running GNOME Shell"
      else
        warn "gnome-extensions enable $EXT_UUID failed"
      fi ;;
    *) say "extension  the running GNOME Shell does not know $EXT_UUID yet (Wayland loads it at the next login)" ;;
  esac
}

# ---------------------------------------------------------------- run

check_prereqs
write_defaults
install_unit
mkdir -p "$EXT_DIR" "$BIN_DIR"
link_to "$EXT_LINK" "$EXT_TARGET"
link_to "$LWCTL_LINK" "$LWCTL_TARGET"
reload_systemd
if [ "$ENABLE" = 1 ]; then enable_unit; fi
if [ "$START" = 1 ]; then activate_extension; fi

cat <<EOF

Installed. The steps below are for you; this script did none of them.

  1. VocaLinux and this daemon both read the keyboard. For the first test stop VocaLinux:
       systemctl --user stop 'app-gnome-vocalinux-*.scope'
  2. Start the daemon (add --enable to ./install.sh to start it at every login as well):
       systemctl --user start $UNIT_NAME
  3. Hold the trigger key (right Control unless $CONFIG_DIR/trigger names another), speak, release.
  4. For the top-bar icon and the overlay of the Shell extension, log out and log back in once
     (GNOME on Wayland cannot load a new extension into a running session), then run:
       gnome-extensions enable $EXT_UUID
     Until then the GTK3 fallback shows a tray icon and the overlay.

Checklist: $LINUX_DIR/docs/MORNING_CHECKLIST.md
EOF
