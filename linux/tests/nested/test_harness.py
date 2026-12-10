"""T14: the nested-session harness itself (ARCHITECTURE 9.3).

Tests marked `nested` start a real `gnome-shell --headless` on a private bus and run only with
`-m nested`; the others check the safety helpers and the PNG sampler and always run.
"""

import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest
from PIL import Image

from tests.nested import shellharness as H
from tests.nested.rdinject import RefusedBus, require_private_bus

LIVE_BUS = "unix:path=/run/user/1000/bus"
PRIVATE_BUS = "unix:path=/tmp/dbus-AbCdEf1234,guid=0123456789abcdef0123456789abcdef"
NESTED = Path(H.__file__).parent

# GNOME Shell 50.1 panel in the nested session: black, while the empty desktop behind it is blue.
PANEL_COLOUR_MAX = 16


# ---------------------------------------------------------------- always-on helper tests

@pytest.mark.parametrize("address", [
    LIVE_BUS, "unix:path=/run/user/1000/bus,guid=ab", "unix:abstract=/tmp/dbus-xyz", "unix:path=/tmp/other",
    "unix:path=/tmp/dbus-xyz;unix:path=/run/user/1000/bus", "unix:path=/tmp/dbus-../run/user/1000/bus",
    "unix:path=/tmp/dbus-x y", "tcp:host=127.0.0.1,port=1", "", None,
])
def test_private_bus_check_refuses_everything_but_tmp_dbus(address):
    with pytest.raises(RefusedBus):
        require_private_bus(address)


def test_private_bus_check_accepts_a_throwaway_session():
    assert require_private_bus(PRIVATE_BUS) == PRIVATE_BUS
    assert require_private_bus("unix:path=/tmp/dbus-HhgnQE3oYe") == "unix:path=/tmp/dbus-HhgnQE3oYe"


def test_rdinject_cli_refuses_the_live_bus_without_connecting(forbidden_calls):
    res = subprocess.run([sys.executable, str(NESTED / "rdinject.py"), "--address", LIVE_BUS, "97"],
                         capture_output=True, text=True, timeout=20)
    assert res.returncode == 2
    assert "refusing" in res.stderr
    res = subprocess.run([sys.executable, str(NESTED / "rdinject.py"), "--address", LIVE_BUS, "--serve"],
                         capture_output=True, text=True, timeout=20, input="97\n")
    assert res.returncode == 2 and res.stdout == ""


def test_harness_gdbus_refuses_a_non_private_address():
    shell = H.NestedShell()
    shell._bus = LIVE_BUS
    with pytest.raises(RefusedBus):
        shell.gdbus("org.gnome.Shell", "/org/gnome/Shell", "org.gnome.Shell.Eval", "1")
    with pytest.raises(RefusedBus):
        shell.inject_keys(97)
    assert shell.command_log == []


def test_only_lw_variables_cross_into_the_nested_shell():
    with pytest.raises(H.NestedError):
        H.NestedShell(extra_env={"DBUS_SESSION_BUS_ADDRESS": LIVE_BUS})
    assert H.NestedShell(extra_env={"LW_TEST": "1"}).extra_env == {"LW_TEST": "1"}


def test_scripts_keep_the_isolation_recipe():
    start = (NESTED / "start.sh").read_text()
    assert "env -i" in start and "dbus-run-session" in start and 'XDG_RUNTIME_DIR="$NR/rt"' in start
    inner = (NESTED / "inner.sh").read_text()
    assert inner.index("DBUS_SYSTEM_BUS_ADDRESS") < inner.index("gnome-shell --headless")
    assert "fake-system-bus" in inner
    assert "unix:path=/tmp/dbus-" in (NESTED / "pbus.sh").read_text()
    res = subprocess.run([str(NESTED / "pbus.sh")], env={"PATH": "/usr/bin:/bin", "NR": "/tmp/lwn-none"},
                         capture_output=True, text=True, timeout=10)
    assert res.returncode == 2 and "refusing" in res.stderr and res.stdout == ""


def test_failed_start_leaves_nothing_behind(forbidden_calls):
    shell = H.NestedShell(extensions=["missing-extension@nowhere"])
    before = set(Path("/tmp").glob("lwn-*"))
    with pytest.raises(H.NestedError, match="missing-extension@nowhere"):
        shell.start()
    assert shell.nr is None and shell.proc is None
    assert set(Path("/tmp").glob("lwn-*")) == before


def test_parse_gvariant_bool_string():
    assert H.parse_gvariant_bool_string("(true, 'x')\n") == (True, "x")
    assert H.parse_gvariant_bool_string("(false, 'it\\'s')") == (False, "it's")
    assert H.parse_gvariant_bool_string('(true, \'"ab"\')') == (True, '"ab"')
    with pytest.raises(H.NestedError):
        H.parse_gvariant_bool_string("garbage")


def test_processes_of_a_scratch_dir_nobody_uses_is_empty():
    assert H.processes_of(f"/tmp/lwn-unused-{os.urandom(6).hex()}") == []
    assert all(isinstance(pid, int) for pid, _ in H.live_shells())


def test_session_shells_are_the_desktop_ones_and_never_a_nested_headless_session():
    """Another test run may have its own nested shell while this one runs; the check that the desktop's
    shell is untouched must not see it."""
    session = H.session_shells()
    assert session <= H.live_shells()
    for pid, _start in session:
        assert b"--headless" not in Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")


def test_the_shutdown_noise_filter_drops_only_the_criticals_of_the_background_apps_instant():
    from tests.nested.extprobe import without_shell_shutdown_noise as keep
    stamp = "(gnome-shell:1): Gjs-CRITICAL **: 12:40:44.%03d: Object %s (0x1), has been already disposed"
    toggle = stamp % (622, "Gjs_status_backgroundApps_BackgroundAppsToggle")
    fallout = [stamp % (622, "St.BoxLayout"), stamp % (622, "Gjs_ui_popupMenu_PopupMenuItem")]
    later = stamp % (623, "Gjs_ui_popupMenu_PopupMenuItem")
    other = "(gnome-shell:1): Gjs-CRITICAL **: 12:41:00.100: Object St.Widget (0x3), has been already disposed"
    assert keep([toggle, *fallout]) == []
    assert keep([later, toggle, other, "JS ERROR: boom", *fallout]) == [later, other, "JS ERROR: boom"]
    assert keep([later, other]) == [later, other], "without the toggle's critical nothing is dropped"


def test_png_pixel_sampler(tmp_path):
    img = Image.new("RGB", (40, 30), (0, 0, 0))
    for x in range(10, 20):
        img.putpixel((x, 5), (255, 255, 255))
    path = tmp_path / "t.png"
    img.save(path)
    assert H.png_size(path) == (40, 30)
    assert H.sample_pixels(path, [(0, 0), (10, 5), (39, 29)]) == [(0, 0, 0), (255, 255, 255), (0, 0, 0)]
    assert H.region_colors(path, (0, 0, 8, 4)) == {(0, 0, 0)}
    assert H.region_colors(path, (8, 4, 12, 6)) == {(0, 0, 0), (255, 255, 255)}
    assert H.distinct_colors(path, step=1) == {(0, 0, 0), (255, 255, 255)}


# ---------------------------------------------------------------- nested session tests

@pytest.mark.nested
def test_nested_shell_starts_on_a_private_bus(nested_shell):
    shell = nested_shell
    assert shell.wayland_socket.exists()
    assert shell.bus_address.startswith("unix:path=/tmp/dbus-")
    assert shell.eval_js("global.context.unsafe_mode") == (True, True)      # harness extension loaded
    assert shell.eval_js("lwHarness.Main.overview.visible") == (True, False)  # start-up overview dismissed
    mine = [p for p in H.processes_of(shell.nr) if p.comm == "gnome-shell"]
    assert len(mine) == 1 and "--headless" in mine[0].cmdline
    keyfile = (shell.nr / "cfg" / "glib-2.0" / "settings" / "keyfile").read_text()
    assert "enabled-extensions=['harness@test']" in keyfile              # private settings, not dconf


@pytest.mark.nested
def test_screenshot_is_a_1280x800_png_with_the_panel_on_top(nested_shell):
    png = nested_shell.screenshot()
    assert png.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
    assert H.png_size(png) == H.SCREEN_SIZE == (1280, 800)
    left = H.region_colors(png, (0, 0, 8, 8))
    right = H.region_colors(png, (1272, 0, 1280, 8))
    assert len(left) == 1 and left == right                                   # one panel colour, edge to edge
    panel = next(iter(left))
    assert max(panel) < PANEL_COLOUR_MAX
    assert H.sample_pixels(png, [(640, 400)])[0] != panel                     # the desktop below is not the panel colour
    assert len(H.distinct_colors(png)) > 1                                    # not one flat colour
    assert any(min(c) > 200 for c in H.region_colors(png, (0, 0, 1280, 31)))  # white pill and clock text in the panel


@pytest.mark.nested
def test_rdinject_reaches_the_gtk_window_as_control_r(nested_shell):
    win = nested_shell.start_testwin()
    nested_shell.inject_keys(97)                       # evdev KEY_RIGHTCTRL
    keys = win.wait_for(lambda _: [k for k in win.keys() if k[1] == 0xFFE4 and k[0] == "release"])
    assert ("press", 0xFFE4, 105) in win.keys()        # Control_R, hardware code 97 + 8
    assert keys[0] == ("release", 0xFFE4, 105)


@pytest.mark.nested
def test_typing_reaches_the_entry_in_either_start_order(make_nested_shell):
    shell = make_nested_shell()
    shell.inject_keys("sleep:10")                      # session first, window second
    win = shell.start_testwin()
    shell.inject_keys(30, 48)                          # a, b
    win.wait_for(lambda _: win.text() == "ab")
    shell.inject_keys("29:down", 47, "29:up")          # Ctrl+V: a chord reaches the window with its modifier state
    win.wait_for(lambda ls: "KEY release keyval=0x76 keycode=55 state=0x4" in ls)
    assert ("press", 0xFFE3, 37) in win.keys()         # Control_L, hardware code 29 + 8
    assert "KEY press keyval=0x76 keycode=55 state=0x4" in win.lines()
    assert win.text() == "ab"


@pytest.mark.nested
def test_start_and_stop_three_times_in_a_row(forbidden_calls):
    before = H.live_shells()
    started = time.monotonic()
    for _ in range(3):
        shell = H.NestedShell()
        shell.start()
        nr = shell.nr
        assert shell.eval_js("global.context.unsafe_mode") == (True, True)
        shell.stop()
        shell.stop()                                    # idempotent
        assert H.processes_of(nr) == []
        assert not nr.exists()
        assert H.live_shells() == before
    assert time.monotonic() - started < 40


@pytest.mark.nested
def test_teardown_after_the_shell_was_killed(make_nested_shell):
    shell = make_nested_shell()
    nr = shell.nr
    victims = [p for p in H.processes_of(nr) if p.comm == "gnome-shell"]
    assert len(victims) == 1
    assert (victims[0].pid, victims[0].start) not in shell.live_before     # never the live shell
    os.kill(victims[0].pid, signal.SIGKILL)          # only the nested shell, found through its scratch directory
    shell.stop()
    assert H.processes_of(nr) == []


@pytest.mark.nested
def test_live_shell_untouched_and_no_child_left(make_nested_shell):
    before = H.live_shells()
    assert before, "the test needs the live gnome-shell to compare against"
    shell = make_nested_shell()
    nr = shell.nr
    during = H.live_shells()
    assert before < during and len(during - before) == 1                        # exactly the nested shell was added
    shell.stop()
    assert H.live_shells() == before                                            # same pids and start times
    assert H.processes_of(nr) == []                                             # no gnome-shell, dbus-daemon or helper left
    for pid, start in before:
        assert os.path.exists(f"/proc/{pid}")


@pytest.mark.nested
def test_every_bus_command_stayed_on_the_private_bus(nested_shell, forbidden_calls):
    nested_shell.screenshot()
    nested_shell.eval_js("1 + 1")
    nested_shell.inject_keys("sleep:10")
    live = os.environ.get("DBUS_SESSION_BUS_ADDRESS")
    gdbus_calls = [c for c in nested_shell.command_log if c[0] == "gdbus"]
    assert gdbus_calls
    for argv in gdbus_calls:
        address = argv[argv.index("--address") + 1]
        assert re.match(r"^unix:path=/tmp/dbus-", address)
    flat = json.dumps(nested_shell.command_log)
    assert "/run/user/" not in flat and (not live or live not in flat)
    assert forbidden_calls.blocked == []
