"""Voice commands for local-whisper dictation (the Linux port of local_whisper_actions.example.lua).

Copy to: ~/.local-whisper/actions.py
All commands start with "voice command" to prevent false matches on normal speech.

The module may define:
  before_insert(ctx)  -> runs before text insertion
  actions = [ ... ]   -> ordered list: a function, or a dict {"name", "run", "when" | "pattern"};
                         "when" is a function of ctx, "pattern" a regular expression matched with
                         re.search against ctx.text_lower
  after_insert(ctx)   -> runs after insertion

Context fields:
  ctx.text, ctx.text_lower, ctx.original_text
  ctx.lang, ctx.output_mode
  ctx.app_name, ctx.app_id (also ctx.app_bundle_id)   -- app that was focused when recording started
  ctx.insert, ctx.inserted, ctx.handled
  ctx.timestamp, ctx.iso_time                          -- when the dictation was recorded

Context methods:
  ctx.set_text("new text")
  ctx.disable_insert(), ctx.enable_insert()
  ctx.launch_app("Firefox")                  -- by application name, from the installed .desktop entries
  ctx.append_to_file(path, line)             -- "~/" is the home directory; True, or a falsy (False, reason)
  ctx.run_shell("command", optional_input)   -- (ok, output, kind, rc); the text goes to stdin, 30 s limit
  ctx.keystroke(["ctrl"], "a")               -- fire a keystroke
  ctx.notify("message"), ctx.log("message")

Set ctx.handled = True in any hook to skip the remaining actions.
The file is reloaded when it changes (or from the tray menu, "Reload Actions").
Hooks run in a worker thread, so a slow command does not freeze dictation.
In a terminal, Ctrl+C interrupts the running program instead of copying.
"""

import re
import string

_END_PUNCT = ".,!?"                                      # Lua [%.%,%!%?]+$
_WORD = r"[^\W_]+"                                       # Lua %w+
_GAP = r"[\s" + re.escape(string.punctuation) + r"]+"    # Lua [%s%p]+
_KEYSTROKES = {"select all": "a", "copy": "c", "copy that": "c", "paste": "v", "paste that": "v", "undo": "z"}


def _content(ctx, words, fallback, gap=_GAP):
    """What follows the first `words` words of the original-case text ("voice command note ...")."""
    original = ctx.text.rstrip(_END_PUNCT)
    lead = r"\s+".join([_WORD] * words)
    found = re.search(lead + gap + r"(.+)$", original, re.DOTALL)
    return found.group(1) if found else fallback


def before_insert(ctx):
    # "voice command cancel/abort" - can appear anywhere in the text
    stripped = ctx.text_lower.rstrip(_END_PUNCT)
    if re.search(r"voice\s+command\s+(?:cancel|abort)\s*$", stripped):
        ctx.disable_insert()
        ctx.notify("Dictation discarded")
        ctx.handled = True
        return

    # All other commands require "voice command" at the start
    found = re.match(r"voice\s+command\s+(.+)$", stripped, re.DOTALL)
    if not found:
        return
    action = found.group(1)

    # "voice command note <anything>" - save to ~/whisper_notes.md
    found = re.match(r"note" + _GAP + r"(.+)$", action, re.DOTALL)
    if found:
        content = _content(ctx, 3, found.group(1))
        ctx.append_to_file("~/whisper_notes.md", "- " + content)
        ctx.disable_insert()
        ctx.notify("Note saved: " + content)
        ctx.handled = True
        return

    # "voice command remind <anything>" - save to ~/whisper_reminders.md
    found = re.match(r"(?:remind|reminder)" + _GAP + r"(.+)$", action, re.DOTALL)
    if found:
        content = _content(ctx, 3, found.group(1))
        ctx.append_to_file("~/whisper_reminders.md", "- " + content)
        ctx.disable_insert()
        ctx.notify("Reminder added: " + content)
        ctx.handled = True
        return

    # "voice command open app <name>" - launch an app
    found = re.match(r"open\s+app\s+(.+)$", action, re.DOTALL)
    if found:
        name = _content(ctx, 4, found.group(1), gap=r"\s+").rstrip()
        if not ctx.launch_app(name):
            ctx.log("open app: could not start " + name)
        ctx.disable_insert()
        ctx.handled = True
        return

    # "voice command select all / copy / paste / undo" - Ctrl+A / C / V / Z
    if action in _KEYSTROKES:
        ctx.disable_insert()
        ctx.keystroke(["ctrl"], _KEYSTROKES[action])
        if action in ("copy", "copy that"):
            ctx.notify("Copied")
        ctx.handled = True


actions = []


def after_insert(ctx):
    app = ctx.app_name or "?"
    if ctx.inserted:
        ctx.log(f"inserted [{app}]: {ctx.text}")
    elif ctx.handled:
        ctx.log(f"command [{app}]: {ctx.original_text}")
