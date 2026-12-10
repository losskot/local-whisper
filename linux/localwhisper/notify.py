"""Notifications (SPEC 11.3): `notify-send` with the app name `local-whisper`, started without
waiting. `Notifier` is what the controller takes as `notify(text)`; a second argument gives the
title (`Pasted`). The daemon passes `ui_send(title, text)`, which hands the notification to a
UI client that announced the `notify` capability and returns True when one took it; otherwise
(and when that raises) `notify-send` runs. Notifying never raises.
"""

import html

from .log import log
from .runner import spawn_detached

APP_NAME = "local-whisper"
TITLE = "local-whisper"


def notify_command(text, title=TITLE):
    """argv of `notify-send`; the body is escaped because the server renders markup."""
    return ["notify-send", f"--app-name={APP_NAME}", "--", title, html.escape(str(text), quote=False)]


class Notifier:
    def __init__(self, *, spawn=spawn_detached, ui_send=None):
        self._spawn = spawn
        self._ui_send = ui_send

    def __call__(self, text, title=TITLE) -> bool:
        try:
            if self._ui_send is not None:
                try:
                    if self._ui_send(title, str(text)):
                        return True
                except Exception as exc:
                    log(f"notify: UI client failed ({exc.__class__.__name__}: {exc}) - using notify-send")
            self._spawn(notify_command(text, title))
            return True
        except Exception as exc:
            log(f"notify: not shown ({exc.__class__.__name__}: {exc})")
            return False
