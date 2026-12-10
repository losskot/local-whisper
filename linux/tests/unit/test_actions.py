"""Action hooks and voice commands (SPEC 9, PLAN T12): the loader, the context, the runner and the
shipped example file, driven through the real `Controller.finish_insertion` with a fake inserter
that records keystrokes. Nothing is typed, launched or notified on the live session: keystrokes
and notifications go to lists, applications to a fake launcher, files to the temporary HOME.
"""

import asyncio
import os
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest

from localwhisper import actions, paths, recent
from localwhisper.actions import ActionHooks, Ctx, Failure, ShellResult, find_app
from localwhisper.controller import Controller, Timings
from tests.unit.test_controller import log_text, until

FAST = Timings(overlay_linger_secs=0.01, enter_delay_secs=0.01, misdirected_extra_linger_secs=0.01,
               double_chime_gap_secs=0.01)
EXAMPLE = Path(actions.__file__).resolve().parent / "data" / "actions.example.py"
OLD = 1_700_000_000


class FakeInserter:
    """The insertion backend: records inserts, Return presses and keystrokes (with the thread
    each arrived on)."""

    def __init__(self):
        self.inserts, self.keys, self.key_threads, self.enters = [], [], [], 0

    def insert(self, text, mode, app=None):
        self.inserts.append((text, mode))

    def press_enter(self):
        self.enters += 1

    def keystroke(self, mods, key):
        self.keys.append((mods, key))
        self.key_threads.append(threading.get_ident())


class AsyncKeysInserter(FakeInserter):
    async def keystroke(self, mods, key):
        await asyncio.sleep(0)
        FakeInserter.keystroke(self, mods, key)


class Rig:
    """A controller with the hooks of `LW_HOME/actions.py` and the fake inserter."""

    def __init__(self, lw_dirs, source=None, inserter=None, **kw):
        self.file = lw_dirs.home / "actions.py"
        self.user_home = lw_dirs.user_home
        self.inserter = inserter or FakeInserter()
        self.notes, self.clipboard = [], []
        self.hooks = ActionHooks(inserter=self.inserter, notify=self.notes.append, **kw)
        self.ctl = Controller(inserter=self.inserter, hooks=self.hooks, notify=self.notes.append,
                              clipboard=self.clipboard.append, timings=FAST)
        self.ctl.captured_app_name, self.ctl.captured_app_id = "Firefox", "firefox"
        self._version = 0
        if source is not None:
            self.write(source)

    def write(self, source):
        """Write the hook file with a modification time newer than the last write."""
        self.file.write_text(textwrap.dedent(source), encoding="utf-8")
        self._version += 1
        os.utime(self.file, (OLD + self._version, OLD + self._version))

    def use_example(self):
        self.write(EXAMPLE.read_text(encoding="utf-8"))

    async def say(self, text, lang="en"):
        await self.ctl.finish_insertion(text, lang, None)
        return self.ctl.last_insertion

    @property
    def inserted(self):
        return [text for text, _mode in self.inserter.inserts]


@pytest.fixture
def make_rig(lw_dirs):
    rigs = []

    def make(source=None, **kw):
        rig = Rig(lw_dirs, source, **kw)
        rigs.append(rig)
        return rig
    yield make
    for rig in rigs:
        rig.ctl.shutdown()


@pytest.fixture(autouse=True)
def clean_recent():
    recent.entries.clear()
    yield
    recent.entries.clear()


# ================================================================ the runner

def test_without_a_hook_file_the_dictation_is_inserted_unchanged(make_rig, run):
    async def body():
        rig = make_rig()
        result = await rig.say("Hello there.")
        assert rig.inserted == ["Hello there."] and result["inserted"] is True
        assert "actions:" not in log_text()
        assert not any(t.name == "lw-actions" for t in threading.enumerate())
    run(body())


def test_before_insert_runs_before_the_actions_and_after_insert_runs_last(make_rig, run):
    async def body():
        rig = make_rig("""
            order = []
            def before_insert(ctx): order.append("before"); ctx.log("order " + ",".join(order))
            def second(ctx): order.append("action"); ctx.log("order " + ",".join(order))
            actions = [second]
            def after_insert(ctx): order.append("after"); ctx.log("order " + ",".join(order))
        """)
        await rig.say("Hello there.")
        text = log_text()
        assert "action: order before\n" in text and "action: order before,action\n" in text
        assert "action: order before,action,after\n" in text
        assert rig.inserted == ["Hello there."]
    run(body())


def test_handled_in_before_insert_skips_the_actions_but_after_insert_still_runs(make_rig, run):
    async def body():
        rig = make_rig("""
            def before_insert(ctx): ctx.handled = True; ctx.disable_insert()
            actions = [lambda ctx: ctx.log("must not run")]
            def after_insert(ctx): ctx.log(f"after handled={ctx.handled} inserted={ctx.inserted}")
        """)
        result = await rig.say("Hello there.")
        assert "must not run" not in log_text() and "action: after handled=True inserted=False" in log_text()
        assert rig.inserted == [] and result["inserted"] is False
    run(body())


def test_handled_stops_the_actions_list_in_order(make_rig, run):
    async def body():
        rig = make_rig("""
            def first(ctx): ctx.log("first")
            def stop(ctx): ctx.log("stop"); ctx.handled = True
            actions = [first, {"name": "stopper", "run": stop}, lambda ctx: ctx.log("third")]
        """)
        await rig.say("Hello there.")
        text = log_text()
        assert "action: first\n" in text and "action: stop\n" in text and "action: third" not in text
        assert text.index("action: first") < text.index("action: stop")
    run(body())


def test_a_when_that_raises_logs_and_skips_the_action_but_the_list_goes_on(make_rig, run):
    async def body():
        rig = make_rig("""
            def boom(ctx): raise RuntimeError("nope")
            actions = [
                {"name": "grumpy", "when": boom, "run": lambda ctx: ctx.set_text("ran")},
                {"name": "second", "run": lambda ctx: ctx.log("second ran")},
            ]
        """)
        await rig.say("Hello there.")
        assert "actions: grumpy.when failed: RuntimeError: nope" in log_text()
        assert rig.inserted == ["Hello there."] and "action: second ran" in log_text()
    run(body())


def test_when_decides_and_pattern_is_a_regular_expression_searched_in_the_lower_case_text(make_rig, run):
    async def body():
        rig = make_rig(r"""
            def mark(label): return lambda ctx: ctx.log("ran " + label)
            actions = [
                {"name": "yes", "when": lambda ctx: ctx.lang == "en", "run": mark("when-yes")},
                {"name": "no", "when": lambda ctx: False, "run": mark("when-no")},
                {"name": "pat", "pattern": r"\bship\s+it\b", "run": mark("pattern-yes")},
                {"name": "miss", "pattern": r"^friday", "run": mark("pattern-no")},
                {"name": "both", "when": lambda ctx: False, "pattern": "ship", "run": mark("when-wins")},
                {"name": "plain", "run": mark("plain")},
                {"name": "broken", "pattern": "(", "run": mark("broken")},
            ]
        """)
        await rig.say("We should SHIP it on Friday.")
        ran = [line.split("action: ran ")[1] for line in log_text().splitlines() if "action: ran " in line]
        assert ran == ["when-yes", "pattern-yes", "plain"]
        assert "actions: broken.pattern failed:" in log_text()
    run(body())


def test_a_dict_whose_run_is_not_callable_is_ignored_and_a_callable_without_a_condition_always_runs(make_rig, run):
    async def body():
        rig = make_rig("""
            actions = [{"name": "no run"}, {"run": "text"}, 42, lambda ctx: ctx.log("callable ran")]
        """)
        await rig.say("Hello there.")
        assert "action: callable ran" in log_text() and "actions[" not in log_text()
    run(body())


def test_a_hook_that_raises_logs_its_label_and_the_dictation_continues(make_rig, run):
    async def body():
        rig = make_rig("""
            def before_insert(ctx): raise RuntimeError("boom before")
            def broken(ctx): raise ValueError("boom list")
            actions = [lambda ctx: ctx.log("ok"), broken, {"name": "named", "run": broken}]
            def after_insert(ctx): raise KeyError("boom after")
        """)
        result = await rig.say("Hello there.")
        text = log_text()
        assert "actions: before_insert failed: RuntimeError: boom before (actions.py:2)" in text
        assert "actions: actions[1] failed: ValueError: boom list" in text
        assert "actions: named failed: ValueError: boom list" in text
        assert "actions: after_insert failed: KeyError: 'boom after'" in text
        assert rig.inserted == ["Hello there."] and result["inserted"] is True
    run(body())


def test_a_hook_that_exits_the_interpreter_is_logged_like_any_other_failure(make_rig, run):
    async def body():
        rig = make_rig("""
            import sys
            def before_insert(ctx): sys.exit(3)
        """)
        await rig.say("Hello there.")
        assert "actions: before_insert failed: SystemExit: 3" in log_text() and rig.inserted == ["Hello there."]
    run(body())


def test_an_async_def_hook_is_run_to_its_end(make_rig, run):
    async def body():
        rig = make_rig("""
            import asyncio
            async def before_insert(ctx):
                await asyncio.sleep(0)
                ctx.set_text("from a coroutine")
        """)
        await rig.say("Hello there.")
        assert rig.inserted == ["from a coroutine"]
    run(body())


# ================================================================ loading and reloading

def test_a_syntax_error_logs_could_not_load_config_and_disables_hooks_until_the_file_is_touched(make_rig, run):
    async def body():
        rig = make_rig("def before_insert(ctx:\n    pass\n")
        await rig.say("First one.")
        assert "actions: could not load config: SyntaxError:" in log_text()
        assert rig.inserted == ["First one."]
        assert rig.hooks.load() is None
        rig.write("def before_insert(ctx): ctx.set_text('fixed')\n")             # fixed and touched
        await rig.say("Second one.")
        assert rig.inserted == ["First one.", "fixed"] and f"actions: loaded {rig.file}" in log_text()
    run(body())


def test_a_failure_to_load_is_logged_again_at_every_dictation_without_running_the_file_again(make_rig, run, lw_dirs):
    async def body():
        counter = lw_dirs.home / "runs.txt"
        rig = make_rig(f"with open({str(counter)!r}, 'a') as f:\n    f.write('x')\nraise RuntimeError('at import')\n")
        for text in ("One.", "Two."):
            await rig.say(text)
        assert log_text().count("actions: config execution failed: RuntimeError: at import (actions.py:3)") == 2
        assert counter.read_text() == "x" and rig.inserted == ["One.", "Two."]
    run(body())


def test_a_file_that_is_not_python_text_is_a_load_error(make_rig, run):
    async def body():
        rig = make_rig()
        rig.file.write_bytes(b"x = 1\x00\n")
        await rig.say("Hello there.")
        assert "actions: could not load config:" in log_text() and rig.inserted == ["Hello there."]
    run(body())


def test_the_file_is_read_again_only_when_its_modification_time_changes(make_rig, run, lw_dirs):
    async def body():
        counter = lw_dirs.home / "runs.txt"
        source = (f"with open({str(counter)!r}, 'a') as f:\n    f.write('x')\n"
                  "def before_insert(ctx): ctx.set_text('v%d')\n")
        rig = make_rig(source % 1)
        await rig.say("One.")
        await rig.say("Two.")
        assert counter.read_text() == "x" and rig.inserted == ["v1", "v1"]
        rig.write(source % 2)
        await rig.say("Three.")
        assert counter.read_text() == "xx" and rig.inserted[-1] == "v2"
    run(body())


def test_removing_the_file_disables_the_hooks_and_putting_it_back_enables_them(make_rig, run):
    async def body():
        rig = make_rig("def before_insert(ctx): ctx.set_text('hooked')\n")
        await rig.say("One.")
        rig.file.unlink()
        await rig.say("Two.")
        rig.write("def before_insert(ctx): ctx.set_text('again')\n")
        await rig.say("Three.")
        assert rig.inserted == ["hooked", "Two.", "again"]
    run(body())


def test_reload_posts_the_menu_notifications_and_picks_up_a_change_with_the_same_modification_time(make_rig):
    rig = make_rig()
    assert rig.hooks.reload() is False and rig.notes == ["No action hook config found"]
    rig.write("VALUE = 1\n")
    assert rig.hooks.reload() is True and rig.notes[-1] == "Action hooks reloaded"
    assert rig.hooks.load().VALUE == 1
    stat = rig.file.stat()
    rig.file.write_text("VALUE = 2\n", encoding="utf-8")                       # same size, same time
    os.utime(rig.file, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    assert rig.hooks.load().VALUE == 1
    assert rig.hooks.reload(announce=False) is True and rig.hooks.load().VALUE == 2
    assert rig.notes.count("Action hooks reloaded") == 1


def test_the_start_up_line_says_enabled_or_disabled(make_rig):
    rig = make_rig()
    assert rig.hooks.log_startup() is False and "actions: disabled" in log_text()
    rig.write("actions = []\n")
    assert rig.hooks.log_startup() is True and "actions: enabled" in log_text()


def test_a_config_whose_actions_is_not_a_list_is_loaded_but_the_value_is_ignored(make_rig, run):
    async def body():
        rig = make_rig("actions = {'run': lambda ctx: ctx.log('no')}\ndef after_insert(ctx): ctx.log('after ran')\n")
        await rig.say("Hello there.")
        assert "actions: config 'actions' must be a list, ignoring it" in log_text()
        assert "action: after ran" in log_text() and rig.inserted == ["Hello there."]
    run(body())


# ================================================================ the context

def test_the_fields_of_a_context_follow_spec_9():
    ctx = Ctx(text="Hello World", lang="en", output_mode="paste", app_name="Firefox", app_id="firefox",
              timestamp=1_700_000_000)
    assert (ctx.text, ctx.text_lower, ctx.original_text) == ("Hello World", "hello world", "Hello World")
    assert (ctx.lang, ctx.output_mode, ctx.app_name) == ("en", "paste", "Firefox")
    assert ctx.app_id == ctx.app_bundle_id == "firefox"
    assert (ctx.insert, ctx.inserted, ctx.handled) == (True, False, False)
    assert ctx.timestamp == 1_700_000_000 and ctx.iso_time == "2023-11-14T22:13:20Z"
    ctx.text = "Changed By Hand"
    assert ctx.text_lower == "changed by hand"                                 # always fresh
    assert 0 <= int(time.time()) - Ctx(text="x").timestamp <= 2


def test_set_text_normalises_and_ignores_anything_but_a_string_and_original_text_never_changes():
    ctx = Ctx(text="Hello World")
    ctx.set_text("  Hello \n\t  there   world  ")
    assert ctx.text == "Hello there world" and ctx.text_lower == "hello there world"
    ctx.set_text(None)
    ctx.set_text(42)
    assert ctx.text == "Hello there world" and ctx.original_text == "Hello World"
    ctx.disable_insert()
    assert ctx.insert is False
    ctx.enable_insert()
    assert ctx.insert is True


def test_set_text_in_a_hook_changes_what_is_inserted_but_the_recent_entry_keeps_the_original(make_rig, run):
    async def body():
        rig = make_rig("""
            def before_insert(ctx): ctx.set_text("  rewritten   by a hook ")
            def after_insert(ctx): ctx.log(f"original={ctx.original_text!r} text={ctx.text!r}")
        """)
        await rig.say("Hello there.")
        assert rig.inserted == ["rewritten by a hook"]
        assert "action: original='Hello there.' text='rewritten by a hook'" in log_text()
        assert recent.entries[0]["text"] == "Hello there." and recent.entries[0]["inserted"] is True
    run(body())


def test_a_context_from_the_controller_carries_language_mode_and_app(make_rig, run):
    async def body():
        rig = make_rig("""
            def before_insert(ctx):
                ctx.log(f"{ctx.lang} {ctx.output_mode} {ctx.app_name} {ctx.app_id} {ctx.app_bundle_id} "
                        f"{ctx.insert} {ctx.inserted} {ctx.handled} {ctx.iso_time[-1]} {type(ctx.timestamp).__name__}")
        """)
        await rig.say("Hello there.", lang="uk")
        assert "action: uk paste Firefox firefox firefox True False False Z int" in log_text()
    run(body())


def test_after_insert_sees_inserted_true_after_an_insertion_and_false_when_a_hook_disabled_it(make_rig, run):
    async def body():
        rig = make_rig("""
            def before_insert(ctx):
                if "skip" in ctx.text_lower: ctx.disable_insert()
            def after_insert(ctx): ctx.log(f"seen inserted={ctx.inserted}")
        """)
        await rig.say("Insert this.")
        await rig.say("Please skip this.")
        seen = [line.split("action: ")[1] for line in log_text().splitlines() if "action: seen" in line]
        assert seen == ["seen inserted=True", "seen inserted=False"]
        assert rig.inserted == ["Insert this."] and "final: insertion disabled by action hooks" in log_text()
    run(body())


def test_text_emptied_by_a_hook_inserts_nothing_and_skips_after_insert(make_rig, run):
    async def body():
        rig = make_rig("""
            def before_insert(ctx): ctx.set_text("")
            def after_insert(ctx): ctx.log("after ran")
        """)
        await rig.say("Hello there.")
        assert rig.inserted == [] and "final: empty text after actions" in log_text() and "after ran" not in log_text()
    run(body())


def test_log_lines_of_a_hook_are_prefixed_with_action(make_rig, run):
    async def body():
        rig = make_rig("def before_insert(ctx): ctx.log('hello from a hook')\n")
        await rig.say("Hello there.")
        assert "] action: hello from a hook" in log_text()
    run(body())


# ================================================================ append_to_file

def test_append_to_file_expands_the_home_prefix_creates_parents_and_appends(lw_dirs):
    ctx = Ctx(text="the text")
    assert ctx.append_to_file("~/notes/deep/n.md", "- one") is True
    assert ctx.append_to_file("~/notes/deep/n.md") is True                    # no line: the text
    target = lw_dirs.user_home / "notes" / "deep" / "n.md"
    assert target.read_text(encoding="utf-8") == "- one\nthe text\n"
    absolute = lw_dirs.user_home / "abs.txt"
    assert ctx.append_to_file(str(absolute), "Привіт, світе") is True
    assert absolute.read_text(encoding="utf-8") == "Привіт, світе\n"


def test_append_to_file_failures_are_falsy_and_carry_a_reason(lw_dirs):
    ctx = Ctx(text="x")
    for bad in ("", None, 7):
        result = ctx.append_to_file(bad, "x")
        assert not result and result == (False, "invalid path") and isinstance(result, Failure)
    blocker = lw_dirs.user_home / "file"
    blocker.write_text("x")
    result = ctx.append_to_file(str(blocker / "child" / "n.md"), "x")
    assert not result and result.reason == "mkdir failed"
    result = ctx.append_to_file(str(lw_dirs.user_home), "x")                 # a directory
    ok, reason = result
    assert ok is False and reason == "open failed"


# ================================================================ run_shell

def test_run_shell_feeds_the_text_to_stdin_and_returns_ok_output_kind_and_rc():
    ctx = Ctx(text="Hello world")
    assert ctx.run_shell("cat") == (True, "Hello world", "exit", 0)
    assert ctx.run_shell("cat", "other input") == (True, "other input", "exit", 0)
    assert ctx.run_shell("cat", "") == (True, "", "exit", 0)
    result = ctx.run_shell("echo out; echo err >&2; exit 3")
    assert result == ShellResult(False, "out\nerr\n", "exit", 3) and result.ok is False
    assert ctx.run_shell("tr a-z A-Z") == (True, "HELLO WORLD", "exit", 0)
    assert ctx.run_shell("cat", "Привіт") == (True, "Привіт", "exit", 0)


def test_run_shell_never_puts_the_text_into_the_command_line(lw_dirs):
    marker = lw_dirs.user_home / "pwned"
    nasty = f"$(touch {marker}) `touch {marker}` ' \" ; touch {marker} & | > {marker}"
    ctx = Ctx(text=nasty)
    assert ctx.run_shell("cat") == (True, nasty, "exit", 0)
    assert ctx.run_shell(["cat"]) == (True, nasty, "exit", 0)
    assert not marker.exists()


def test_run_shell_with_a_list_runs_the_arguments_without_a_shell():
    ctx = Ctx(text="x")
    assert ctx.run_shell(["printf", "%s|%s", "a b", "$HOME;c"]) == (True, "a b|$HOME;c", "exit", 0)


def test_run_shell_reports_a_signal_a_missing_program_and_an_invalid_command():
    ctx = Ctx(text="x")
    assert ctx.run_shell("kill -TERM $$") == (False, "", "signal", 15)
    result = ctx.run_shell(["/nonexistent/program-x"])
    assert result.ok is False and result.kind.startswith("error: FileNotFoundError") and result.rc == 127
    for bad in ("", None, [], 5, [""]):
        assert ctx.run_shell(bad) == (False, "", "invalid command", 1)


def _alive(pid):
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False


def test_run_shell_times_out_and_kills_the_command_and_what_it_started(lw_dirs):
    pids = lw_dirs.user_home / "pids"
    ctx = Ctx(text="x", hooks=ActionHooks(shell_timeout=0.5))
    started = time.monotonic()
    result = ctx.run_shell(f"echo $$ > {pids}; sleep 30 & echo $! >> {pids}; wait")
    assert time.monotonic() - started < 5
    assert result.ok is False and result.kind == "timeout" and result.rc == 124
    shell_pid, child_pid = (int(p) for p in pids.read_text().split())
    end = time.monotonic() + 3
    while (_alive(shell_pid) or _alive(child_pid)) and time.monotonic() < end:
        time.sleep(0.02)
    assert not _alive(shell_pid) and not _alive(child_pid)


def test_the_default_run_shell_limit_is_thirty_seconds():
    assert actions.RUN_SHELL_TIMEOUT == 30 and ActionHooks().shell_timeout == 30


# ================================================================ threads and the event loop

def test_a_slow_hook_does_not_block_the_event_loop(make_rig, run):
    async def body():
        rig = make_rig("""
            import time
            def before_insert(ctx): time.sleep(0.5)
        """)
        ticks = 0

        async def heartbeat():
            nonlocal ticks
            while True:
                await asyncio.sleep(0.01)
                ticks += 1

        beat = asyncio.ensure_future(heartbeat())
        started = time.monotonic()
        await rig.say("Hello there.")
        beat.cancel()
        assert time.monotonic() - started >= 0.5 and ticks >= 20
        assert rig.inserted == ["Hello there."]
    run(body())


def test_hooks_run_in_a_worker_thread_not_on_the_loop_thread(make_rig, run):
    async def body():
        rig = make_rig("""
            import threading
            def before_insert(ctx): ctx.log("thread " + threading.current_thread().name)
        """)
        await rig.say("Hello there.")
        assert "action: thread lw-actions" in log_text()
    run(body())


@pytest.mark.parametrize("inserter_class", [FakeInserter, AsyncKeysInserter])
def test_keystroke_reaches_the_inserter_on_the_event_loop_thread(make_rig, run, inserter_class):
    async def body():
        rig = make_rig("""
            def before_insert(ctx):
                ctx.log("sent " + str(ctx.keystroke(["ctrl", "shift"], "v")))
                ctx.keystroke("alt", "tab")
                ctx.keystroke(None, "f5")
                ctx.disable_insert()
        """, inserter=inserter_class())
        await rig.say("Hello there.")
        assert rig.inserter.keys == [(["ctrl", "shift"], "v"), (["alt"], "tab"), ([], "f5")]
        assert set(rig.inserter.key_threads) == {threading.get_ident()}
        assert "action: sent True" in log_text() and rig.inserted == []
    run(body())


def test_keystroke_returns_false_with_a_log_line_when_it_cannot_be_sent(make_rig, run):
    async def body():
        rig = make_rig("""
            def before_insert(ctx):
                ctx.log("bad mods " + str(ctx.keystroke([1], "a")))
                ctx.log("bad key " + str(ctx.keystroke(["ctrl"], "")))
                ctx.log("bad key type " + str(ctx.keystroke(["ctrl"], None)))
        """)
        await rig.say("Hello there.")
        assert "action: bad mods False" in log_text() and "action: bad key False" in log_text()
        assert "action: bad key type False" in log_text() and rig.inserter.keys == []
    run(body())


def test_keystroke_without_a_capable_inserter_or_with_a_failing_one_returns_false(make_rig, run):
    class Mute:
        def insert(self, text, mode, app=None):
            pass

    class Failing(FakeInserter):
        def keystroke(self, mods, key):
            raise OSError("no uinput")

    async def body():
        source = "def before_insert(ctx): ctx.log('result ' + str(ctx.keystroke(['ctrl'], 'a')))\n"
        for inserter in (Mute(), Failing(), None):
            rig = make_rig(source, inserter=inserter)
            rig.hooks.inserter = inserter
            await rig.say("Hello there.")
        results = [line for line in log_text().splitlines() if "action: result" in line]
        assert len(results) == 3 and all(line.endswith("result False") for line in results)
        assert "keystroke: the insertion backend cannot send keys" in log_text()
        assert "action: keystroke failed: OSError: no uinput" in log_text()
    run(body())


def test_notify_goes_through_the_event_loop_thread(make_rig, run):
    async def body():
        seen = []
        rig = make_rig("def before_insert(ctx): ctx.notify('Hello'); ctx.notify(42)\n")
        rig.hooks.notify_fn = lambda text: seen.append((text, threading.get_ident()))
        await rig.say("Hello there.")
        assert seen == [("Hello", threading.get_ident()), ("42", threading.get_ident())]
    run(body())


def test_notify_without_a_notifier_or_with_a_failing_one_does_not_stop_the_hook(make_rig, run):
    async def body():
        rig = make_rig("def before_insert(ctx): ctx.notify('x'); ctx.log('went on')\n")
        rig.hooks.notify_fn = None
        await rig.say("One.")
        rig.hooks.notify_fn = lambda text: 1 / 0
        await rig.say("Two.")
        assert log_text().count("action: went on") == 2 and "action: notify failed: ZeroDivisionError" in log_text()
    run(body())


def test_keystroke_and_notify_work_on_the_loop_thread_and_without_any_loop():
    inserter, notes = FakeInserter(), []
    ctx = Ctx(text="x", hooks=ActionHooks(inserter=inserter, notify=notes.append))
    assert ctx.keystroke(["ctrl"], "a") is True                             # no loop at all: plain calls
    ctx.notify("plain")
    assert inserter.keys == [(["ctrl"], "a")] and notes == ["plain"]

    async def on_the_loop():
        ctx._loop = asyncio.get_running_loop()
        assert ctx.keystroke(["ctrl"], "b") is True                         # on the loop thread: no waiting
        ctx.notify("inline")
    asyncio.run(on_the_loop())
    assert inserter.keys[-1] == (["ctrl"], "b") and notes[-1] == "inline"


def test_an_emergency_stop_during_a_hook_stops_the_side_effects_it_would_start_later(make_rig, run, lw_dirs):
    async def body():
        flag, result = lw_dirs.user_home / "go", lw_dirs.user_home / "result"
        rig = make_rig(f"""
            import os, time
            def before_insert(ctx):
                while not os.path.exists({str(flag)!r}):
                    time.sleep(0.01)
                outcome = [ctx.keystroke(["ctrl"], "a"), ctx.launch_app("Firefox"), ctx.run_shell("echo hi").kind]
                with open({str(result) + ".tmp"!r}, "w") as f:
                    f.write(repr(outcome))
                os.replace({str(result) + ".tmp"!r}, {str(result)!r})          # the test sees the whole file or none
        """, launcher=lambda name: True)
        task = rig.ctl.insert_transcribed_text("Hello there.", "en", None)
        try:
            assert task is not None and rig.ctl.inserting
            rig.ctl.emergency_stop()
            await asyncio.sleep(0.05)
            assert task.cancelled() and not rig.ctl.inserting
        finally:
            flag.write_text("go")
        await until(lambda: result.exists())
        assert result.read_text() == "[False, False, 'cancelled']"
        assert rig.inserter.keys == [] and rig.inserted == []
    run(body())


# ================================================================ launching applications

def test_launch_app_hands_the_name_to_the_launcher_and_an_empty_name_is_false():
    launched = []
    ctx = Ctx(text="x", hooks=ActionHooks(launcher=lambda name: launched.append(name) or True))
    assert ctx.launch_app("Firefox") is True and launched == ["Firefox"]
    for bad in ("", "   ", None, 3):
        assert ctx.launch_app(bad) is False
    assert launched == ["Firefox"]


def test_launch_app_returns_false_when_the_launcher_fails_or_declines():
    def boom(name):
        raise RuntimeError("no display")
    assert Ctx(text="x", hooks=ActionHooks(launcher=boom)).launch_app("Firefox") is False
    assert Ctx(text="x", hooks=ActionHooks(launcher=lambda name: False)).launch_app("Firefox") is False
    assert "action: launch_app failed: RuntimeError: no display" in log_text()


class App:
    def __init__(self, ident, name, exe="", generic="", keywords=(), show=True):
        self.ident, self.name, self.exe, self.generic, self.keywords, self.show = ident, name, exe, generic, keywords, show

    def get_id(self):
        return self.ident

    def get_name(self):
        return self.name

    def get_executable(self):
        return self.exe

    def get_generic_name(self):
        return self.generic

    def get_keywords(self):
        return list(self.keywords)

    def should_show(self):
        return self.show


def test_find_app_matches_names_ids_executables_and_generic_names_in_rank_order():
    apps = [
        App("org.mozilla.firefox.desktop", "Firefox Web Browser", "/usr/bin/firefox", "Web Browser"),
        App("google-chrome.desktop", "Google Chrome", "/opt/google/chrome/chrome", "Web Browser"),
        App("org.gnome.Nautilus.desktop", "Files", "nautilus", "Files"),
        App("org.gnome.Terminal.desktop", "Terminal", "gnome-terminal", "Terminal Emulator", ["shell", "prompt"]),
        App("firefox-esr.desktop", "Firefox ESR", "firefox-esr"),
        App("hidden.desktop", "Hidden Thing", "hidden", show=False),
        App("zoom-client_zoom-client.desktop", "Zoom Workplace", "/snap/bin/zoom-client"),
    ]

    def ident(name):
        found = find_app(name, apps)
        return found.get_id() if found else None

    assert ident("Firefox") == "org.mozilla.firefox.desktop"            # exact executable beats the longer ESR name
    assert ident("firefox esr") == "firefox-esr.desktop"
    assert ident("google chrome") == ident("Google-Chrome") == ident("chrome") == "google-chrome.desktop"
    assert ident("nautilus") == ident("files") == "org.gnome.Nautilus.desktop"
    assert ident("terminal") == "org.gnome.Terminal.desktop"
    assert ident("prompt") == "org.gnome.Terminal.desktop"              # a keyword
    assert ident("web browser") == "google-chrome.desktop"              # generic name: tie goes to the shorter name
    assert ident("zoom") == "zoom-client_zoom-client.desktop"           # a prefix of the display name
    assert ident("workplace") == "zoom-client_zoom-client.desktop"      # a part of the display name
    assert ident("hidden") is None and ident("hidden thing") is None
    assert ident("ox") is None and ident("") is None and ident("   ") is None and ident("no such app") is None


def test_launch_desktop_app_answers_false_without_launching_for_an_empty_or_unknown_name():
    assert actions.launch_desktop_app("") is False and actions.launch_desktop_app(None) is False
    assert actions.launch_desktop_app("zzz-no-such-application-4f1e9") is False


# ================================================================ the module-level interface

def test_the_module_itself_satisfies_the_controller_hook_interface(lw_dirs, monkeypatch, run):
    monkeypatch.setattr(actions, "_default", None)

    async def body():
        inserter, notes = FakeInserter(), []
        actions.configure(inserter=inserter, notify=notes.append)
        (lw_dirs.home / "actions.py").write_text(
            "def before_insert(ctx):\n    ctx.keystroke(['ctrl'], 'z'); ctx.notify('done'); ctx.set_text('via module')\n",
            encoding="utf-8")
        assert actions.load_hooks() is not None
        ctl = Controller(inserter=inserter, hooks=actions, notify=notes.append, timings=FAST)
        try:
            await ctl.finish_insertion("Hello there.", "en", None)
        finally:
            ctl.shutdown()
        assert inserter.inserts == [("via module", "paste")] and inserter.keys == [(["ctrl"], "z")]
        assert notes == ["done"]
        assert actions.reload() is True and notes[-1] == "Action hooks reloaded"
    run(body())


# ================================================================ the shipped example

def example_rig(make_rig, **kw):
    rig = make_rig(**kw)
    rig.use_example()
    return rig


def test_the_example_file_loads_and_defines_the_three_hooks(make_rig):
    rig = example_rig(make_rig)
    cfg = rig.hooks.load()
    assert callable(cfg.before_insert) and cfg.actions == [] and callable(cfg.after_insert)
    assert "could not load" not in log_text()


@pytest.mark.parametrize("spoken", ["Voice command cancel.", "voice command abort", "Voice command cancel!",
                                    "Hello, voice command cancel ?", "  VOICE   COMMAND   ABORT. "])
def test_the_example_discards_a_dictation_that_ends_with_voice_command_cancel(make_rig, run, spoken):
    async def body():
        rig = example_rig(make_rig)
        result = await rig.say(spoken)
        assert rig.inserted == [] and result["inserted"] is False
        assert rig.notes == ["Dictation discarded"] and not (rig.user_home / "whisper_notes.md").exists()
        assert recent.entries[0]["inserted"] is False
    run(body())


@pytest.mark.parametrize("spoken, saved", [
    ("Voice command note by coffee.", "by coffee"),
    ("Voice command note: Buy Milk, then call Anna!", "Buy Milk, then call Anna"),
    ("voice command note   remember   the  boat", "remember the boat"),
])
def test_the_example_saves_a_note_with_the_original_case_and_inserts_nothing(make_rig, run, spoken, saved):
    async def body():
        rig = example_rig(make_rig)
        result = await rig.say(spoken)
        assert (rig.user_home / "whisper_notes.md").read_text(encoding="utf-8") == f"- {saved}\n"
        assert rig.notes == [f"Note saved: {saved}"] and rig.inserted == [] and result["inserted"] is False
        assert f"action: command [Firefox]: {' '.join(spoken.split())}" in log_text()
    run(body())


@pytest.mark.parametrize("spoken", ["Voice command remind call mom at five.", "Voice command reminder: call mom at five"])
def test_the_example_appends_a_reminder_to_the_reminders_file(make_rig, run, spoken):
    async def body():
        rig = example_rig(make_rig)
        await rig.say(spoken)
        assert (rig.user_home / "whisper_reminders.md").read_text(encoding="utf-8") == "- call mom at five\n"
        assert rig.notes == ["Reminder added: call mom at five"] and rig.inserted == []
        assert not (rig.user_home / "whisper_notes.md").exists()
    run(body())


def test_the_example_launches_the_app_named_after_open_app(make_rig, run):
    async def body():
        launched = []
        rig = example_rig(make_rig, launcher=lambda name: launched.append(name) or name != "Nothing")
        await rig.say("Voice command open app Firefox.")
        await rig.say("Voice command open app text   editor")
        await rig.say("Voice command open app Nothing")
        assert launched == ["Firefox", "text editor", "Nothing"]
        assert rig.inserted == [] and "action: open app: could not start Nothing" in log_text()
    run(body())


@pytest.mark.parametrize("spoken, key, note", [
    ("Voice command select all.", "a", None), ("Voice command copy", "c", "Copied"),
    ("Voice command copy that!", "c", "Copied"), ("Voice command paste", "v", None),
    ("Voice command paste that.", "v", None), ("Voice command undo", "z", None),
])
def test_the_example_sends_ctrl_chords_for_the_editing_commands(make_rig, run, spoken, key, note):
    async def body():
        rig = example_rig(make_rig)
        await rig.say(spoken)
        assert rig.inserter.keys == [(["ctrl"], key)] and rig.inserted == []
        assert rig.notes == ([note] if note else [])
    run(body())


@pytest.mark.parametrize("spoken", ["I told them to copy the file.", "Voice command dance.", "Please voice command note this.",
                                    "Voice command select everything", "Voice command"])
def test_the_example_leaves_ordinary_text_and_unknown_commands_alone(make_rig, run, spoken):
    async def body():
        rig = example_rig(make_rig)
        result = await rig.say(spoken)
        assert rig.inserted == [spoken] and result["inserted"] is True
        assert rig.inserter.keys == [] and rig.notes == []
        assert f"action: inserted [Firefox]: {spoken}" in log_text()
    run(body())


def test_the_example_logs_an_unknown_app_as_a_question_mark(make_rig, run):
    async def body():
        rig = example_rig(make_rig)
        rig.ctl.captured_app_name = None
        await rig.say("Hello there.")
        assert "action: inserted [?]: Hello there." in log_text()
    run(body())


def test_the_example_does_not_use_lua_or_hammerspoon_names():
    source = EXAMPLE.read_text(encoding="utf-8")
    for name in ("hs.", "ctx:", "textLower", "appBundleID", "osascript", "beforeInsert"):
        assert name not in source
