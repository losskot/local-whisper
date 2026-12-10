"""Recent dictations: `recent.json`, newest first, at most 10 (SPEC 2, M:1254-1278).

Entries are `{text, time, inserted, app}` dicts. The list is populated in place
and never rebound, so every holder of `entries` sees the current content (the
upstream bug class "recent dictations not persisting").
"""

import json

from . import paths
from .log import log

MAX_RECENT = 10

entries = []


def path():
    return paths.lw_home() / "recent.json"


def load():
    """Read recent.json into `entries`. A missing file means empty; undecodable
    content is ignored and leaves the list as it is. Returns `entries`."""
    try:
        with open(path(), encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        entries.clear()
        return entries
    except (OSError, ValueError):
        return entries
    if isinstance(data, list):
        entries[:] = [e for e in data if isinstance(e, dict)][:MAX_RECENT]
    return entries


def save():
    try:
        paths.ensure_dir(paths.lw_home())
        with open(path(), "w", encoding="utf-8") as f:
            json.dump(entries, f, ensure_ascii=False)
    except (OSError, TypeError, ValueError) as exc:
        log(f"recent: could not save recent.json ({exc.__class__.__name__})")


def add(entry):
    """Insert at the front, keep MAX_RECENT, persist."""
    entries.insert(0, entry)
    del entries[MAX_RECENT:]
    save()
