"""Sounds (SPEC 13.3): the Mac sound names played from the freedesktop sound theme with
`pw-play`, without waiting for it. Playing never raises: a missing file, a missing `pw-play`
or a failed start is logged once per sound and the dictation goes on (T: "sound: no unguarded
getByFile():play()"). The `sounds` setting (`off` silences everything) is read at each call.

`SoundPlayer` is what the controller takes as `play_sound(name, volume=None)`.
`play_command(name, volume)` is the pure part: the argv or None.
"""

import os

from . import config
from .log import log
from .runner import spawn_detached

SOUND_FILES = {
    "Pop": "message-new-instant.oga",       # recording started
    "Tink": "audio-volume-change.oga",      # recording stopped, warm-up tick (volume 0.15)
    "Glass": "complete.oga",                # text inserted
    "Basso": "dialog-error.oga",            # microphone unavailable
    "Morse": "message.oga",                 # wake detection (volume 0.3)
}
THEME_SUBDIR = os.path.join("sounds", "freedesktop", "stereo")
PLAYER = "pw-play"


def sound_dirs(environ=None):
    """Directories that may hold the theme: the XDG data dirs, then /usr/share."""
    env = os.environ if environ is None else environ
    bases = [d for d in (env.get("XDG_DATA_DIRS") or "").split(":") if d] + ["/usr/local/share", "/usr/share"]
    dirs = []
    for base in bases:
        path = os.path.join(base, THEME_SUBDIR)
        if path not in dirs:
            dirs.append(path)
    return dirs


def sound_path(name, dirs=None):
    """The file of a sound name, or None when the name is unknown or no directory has it."""
    filename = SOUND_FILES.get(name)
    if filename is None:
        return None
    for directory in (sound_dirs() if dirs is None else dirs):
        path = os.path.join(directory, filename)
        if os.path.isfile(path):
            return path
    return None


def play_command(name, volume=None, dirs=None):
    """argv that plays `name` at `volume` (0 to 1, None for the default), or None."""
    path = sound_path(name, dirs)
    if path is None:
        return None
    argv = [PLAYER]
    if volume is not None:
        argv += ["--volume", f"{float(volume):g}"]
    return argv + [path]


class SoundPlayer:
    def __init__(self, *, spawn=spawn_detached, dirs=None, enabled=None):
        self._spawn = spawn
        self._dirs = dirs
        self._enabled = enabled or config.get_sounds
        self._warned = set()

    def __call__(self, name, volume=None) -> bool:
        """Start the sound and return at once; True when a player was started."""
        try:
            if not self._enabled():
                return False
            argv = play_command(name, volume, self._dirs)
            if argv is None:
                self._warn(name, "unknown sound" if name not in SOUND_FILES else "sound file not found")
                return False
            self._spawn(argv)
            return True
        except Exception as exc:                # includes FileNotFoundError when pw-play is missing
            self._warn(name, f"{exc.__class__.__name__}: {exc}")
            return False

    def _warn(self, name, why):
        key = (name, why)
        if key in self._warned:
            return
        self._warned.add(key)
        try:
            log(f"sound: {name} not played ({why})")
        except Exception:
            pass
