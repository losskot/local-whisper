"""The GTK3 fallback UI without a display (PLAN T17): the mapping from the protocol to widgets
(`ui_gtk3.model`) and the drawing of the strip onto an image surface (`ui_gtk3.paint`, cairo and
Pango only). No test here opens an X display or touches Gtk; the last test proves it by importing
both modules in a process that has no `DISPLAY`.
"""

import math
import os
import subprocess
import sys
from pathlib import Path

import cairo
import pytest

from localwhisper import menu as menu_module
from localwhisper.menu import build_menu, validate_model
from localwhisper.overlay_model import BG_PINNED, BG_UNPINNED, OverlayModel
from ui_gtk3 import model, paint

LINUX = Path(__file__).resolve().parents[2]
ICONS = LINUX / "ui_gtk3" / "icons"
NOW = 1_800_000_000.0
WHITE = model.BACKDROP


def snap(**fields):
    """A complete `overlay` event with `fields` replaced (`bars` is merged)."""
    event = {"t": "overlay", "visible": True, "text": "Listening...", "timer": "", "dot": False, "locked": False,
             "pinned": False, "pin_visible": True, "bg": [0.93, 0.93, 0.95, 0.50],
             "bars": {"rec": 0.0, "sub": 0.0, "done": 0.0, "visible": False, "scale_secs": 60}}
    bars = fields.pop("bars", {})
    event.update(fields)
    event["bars"] = {**event["bars"], **bars}
    return event


# ================================================================ overlay view (SPEC 10.2)

def test_a_fresh_overlay_has_the_rows_of_the_spec_table_in_draw_order():
    view = model.overlay_view(snap())
    assert [type(item).__name__ for item in view.layers()] == ["Fill", "Fill", "Fill", "Fill", "Text", "Fill", "Text",
                                                               "Text", "Pin"]
    assert (view.bg.x, view.bg.y, view.bg.w, view.bg.h, view.bg.radius) == (0, 0, 420, 28, 8)
    assert view.bg.rgba == (0.93, 0.93, 0.95, 0.50)
    assert view.text.text == "Listening..."
    assert (view.text.x, view.text.w, view.text.size, view.text.align) == (36, 224, 13, "left")
    assert view.text.y == pytest.approx(28 * 0.14) and view.text.h == pytest.approx(28 * 0.72)
    assert view.text.rgba == (0.12, 0.12, 0.14, 1.0)
    assert view.close.text == "✕" and view.close.size == 15 and view.close.align == "center"
    assert view.close.x == pytest.approx(420 * 0.87) and view.close.w == pytest.approx(42)
    assert view.close.rgba == (0.75, 0.15, 0.15, 0.85)
    assert (view.lock.x, view.lock.y, view.lock.w, view.lock.h, view.lock.image) == (7, 5, 18, 18, "off")
    assert view.lock.alpha == 1.0


def test_everything_that_belongs_to_recording_is_invisible_until_recording_starts():
    view = model.overlay_view(snap())
    assert view.bar_rec.rgba[3] == view.bar_txn.rgba[3] == view.bar_done.rgba[3] == 0.0
    assert view.dot.rgba[3] == 0.0
    assert view.timer.text == "" and view.timer.rgba[3] == 0.0


def test_recording_view_has_the_mac_colours_sizes_and_widths():
    view = model.overlay_view(snap(dot=True, timer="0:10", bars={"rec": 10 / 60, "sub": 5 / 60, "done": 2 / 60,
                                                                    "visible": True}), pulse_alpha=0.5)
    assert view.bar_rec.rgba == (1.0, 0.35, 0.15, 0.50) and view.bar_rec.w == 70
    assert view.bar_txn.rgba == (0.48, 0.63, 0.74, 0.95) and view.bar_txn.w == 35
    assert view.bar_done.rgba == (0.62, 0.62, 0.64, 1.0) and view.bar_done.w == 14
    assert all(bar.h == 28 and bar.radius == 8 and bar.x == 0 for bar in (view.bar_rec, view.bar_txn, view.bar_done))
    assert (view.dot.x, view.dot.y, view.dot.w, view.dot.h, view.dot.radius) == (341, 10, 8, 8, 4)
    assert view.dot.rgba == (0.85, 0.10, 0.10, 0.5)
    assert view.timer.text == "0:10" and view.timer.rgba == (0.75, 0.15, 0.15, 1.0)
    assert (view.timer.size, view.timer.align) == (20, "right")
    assert view.timer.x == pytest.approx(420 * 0.63) and view.timer.w == pytest.approx(420 * 0.16)


def test_bar_widths_use_the_macs_floor_and_the_one_pixel_minimum():
    def widths(rec, sub, done):
        view = model.overlay_view(snap(bars={"rec": rec, "sub": sub, "done": done, "visible": True}))
        return view.bar_rec.w, view.bar_txn.w, view.bar_done.w
    assert widths(0.0, 0.0, 0.0) == (1, 0, 0)                  # M:1530: max(1, ...) for the recording bar only
    assert widths(1 / 420 - 1e-9, 0.9999, 1.0) == (1, 419, 420)
    assert widths(0.5, 0.25, 0.125) == (210, 105, 52)          # 52.5 floors


def test_the_widths_equal_those_of_the_overlay_model_through_a_recording():
    class Clock:
        now = 100.0
        __call__ = lambda self: self.now          # noqa: E731
    clock, shown = Clock(), []
    overlay = OverlayModel(emit=shown.append, clock=clock)
    overlay.show_overlay()
    overlay.recording_started()
    for secs, submitted, transcribed in ((10, 0, 0), (30, 20, 5), (55, 40, 30), (90, 70, 60)):
        clock.now = 100.0 + secs
        overlay.submitted_secs, overlay.transcribed_secs = submitted, transcribed
        overlay.tick()
        event = overlay.snapshot()
        view = model.overlay_view(event)
        want = overlay.widths()
        assert (view.bar_rec.w, view.bar_txn.w, view.bar_done.w) == (want["rec"], want["sub"], want["done"])
    assert event["bars"]["scale_secs"] == 120                  # the scale bounced at 55 s


def test_pinned_and_unpinned_backgrounds_come_from_the_event():
    assert model.overlay_view(snap(bg=list(BG_PINNED))).bg.rgba == BG_PINNED == (0.85, 0.89, 0.97, 0.55)
    assert model.overlay_view(snap(bg=list(BG_UNPINNED))).bg.rgba == (0.93, 0.93, 0.95, 0.38)


def test_the_pin_follows_locked_and_pin_visible():
    assert model.overlay_view(snap(locked=True)).lock.image == "on"
    assert model.overlay_view(snap(locked=False)).lock.image == "off"
    assert model.overlay_view(snap(pin_visible=False)).lock.alpha == 0.0      # M:1594: imageAlpha 0 after recording


def test_the_dot_is_hidden_when_the_event_says_so_whatever_the_pulse_does():
    assert model.overlay_view(snap(dot=False), pulse_alpha=0.7).dot.rgba[3] == 0.0
    assert model.overlay_view(snap(dot=True), pulse_alpha=0.7).dot.rgba[3] == 0.7


def test_an_explicit_timer_replaces_the_pushed_one():
    assert model.overlay_view(snap(dot=True, timer="0:05"), timer="0:07").timer.text == "0:07"


@pytest.mark.parametrize("x, y, target", [
    (10, 10, "lock"), (24.9, 22.9, "lock"), (25, 10, "bg"), (7, 4.9, "bg"),
    (366, 14, "close"), (407, 14, "close"), (407.4, 14, "bg"), (366, 2, "bg"), (366, 25.7, "close"), (366, 25.9, "bg"),
    (200, 14, "bg"), (0, 0, "bg"), (419.9, 27.9, "bg"),
    (-1, 5, None), (420, 5, None), (5, 28, None)])
def test_hit_regions_follow_the_spec_frames(x, y, target):
    assert model.hit_test(x, y) == target


# ================================================================ the clock and the window

@pytest.mark.parametrize("pushed, age, shown", [
    ("0:05", 0.2, "0:05"), ("0:05", 1.4, "0:05"), ("0:05", 1.5, "0:06"), ("0:58", 3.7, "1:01"),
    ("", 9, ""), ("garbage", 9, "garbage"), ("9:59", 2.0, "10:01")])
def test_a_late_timer_push_is_extrapolated(pushed, age, shown):
    assert model.extrapolate_timer(pushed, age) == shown


def test_the_pulse_is_the_macs():
    pulse, alphas = model.Pulse(), []
    for _ in range(60):
        alphas.append(pulse.step())
    assert alphas[0] == pytest.approx(0.97) and min(alphas) <= 0.2 and max(alphas) >= 1.0 - 1e-9
    assert model.Pulse.PERIOD_SECS == 0.05


def test_window_position_is_centred_20_px_below_the_top_of_the_work_area():
    assert model.window_position((0, 0, 1920, 1080)) == (750, 20)
    assert model.window_position((0, 32, 1920, 1048)) == (750, 52)         # under a 32 px panel
    assert model.window_position((1920, 0, 1280, 1024)) == (1920 + 430, 20)  # a second monitor on the right


def test_format_timer_is_the_macs():
    assert [model.format_timer(s) for s in (0, 9, 59, 60, 125)] == ["0:00", "0:09", "0:59", "1:00", "2:05"]


# ================================================================ the tray menu

def full_model(**kwargs):
    kwargs.setdefault("mics", [{"name": "alsa_input.pci", "description": "Built-in Audio"}])
    kwargs.setdefault("models", ["medium", "tiny"])
    kwargs.setdefault("now", NOW)
    kwargs.setdefault("entries", [{"text": "hello there", "time": NOW - 10, "inserted": True},
                                  {"text": "x" * 60, "time": NOW - 7200, "inserted": False}])
    return build_menu(**kwargs)


def test_every_node_of_a_real_menu_model_becomes_an_entry():
    built = full_model()
    validate_model(built)
    entries = model.menu_entries(built)
    assert [e.id for e in entries] == [n["id"] for n in built["items"]]
    by_id = {e.id: e for e in entries}
    assert by_id["status"].kind == "label" and by_id["status"].label == "Idle" and not by_id["status"].sensitive
    assert by_id["separator:1"].kind == "separator"
    assert by_id["recent-header"].kind == "label"
    assert by_id["recent:0"].kind == "item" and by_id["recent:0"].label == "⏎ hello there  just now"
    assert by_id["recent:1"].label.startswith("⚡ " + "x" * 37 + "...  2h ago")
    assert by_id["actions:reload"].kind == "item" and by_id["emergency"].kind == "item"


def test_toggles_are_check_items_and_submenu_children_are_radio_items():
    for enter_on in (False, True):
        from localwhisper import config
        config.set_enter_mode(enter_on)
        by_id = {e.id: e for e in model.menu_entries(full_model())}
        assert by_id["enter:toggle"].kind == "check" and by_id["enter:toggle"].active is enter_on
        assert by_id["enter:toggle"].label == f"Enter after insert: {'ON' if enter_on else 'OFF'}"
    lang = {e.id: e for e in by_id["lang"].children}
    assert by_id["lang"].kind == "submenu" and by_id["lang"].label == "Language: EN"
    assert [(c.id, c.label, c.kind, c.active) for c in by_id["lang"].children] == [
        ("lang:en", "EN", "radio", True), ("lang:ru", "RU", "radio", False),
        ("lang:uk", "UK", "radio", False), ("lang:auto", "AUTO", "radio", False)]
    assert lang["lang:en"].sensitive
    assert [c.id for c in by_id["model"].children] == ["model:medium", "model:tiny", "model:API"]
    assert by_id["model"].children[-1].label == "API (auto-fallback)"
    assert [c.id for c in by_id["mic"].children] == ["mic:", "mic:alsa_input.pci"]
    assert by_id["mic"].children[0].label == "System Default" and by_id["mic"].children[0].active


def test_a_menu_without_the_wake_feature_shows_the_two_items_disabled():
    by_id = {e.id: e for e in model.menu_entries(full_model())}
    assert by_id["wake:toggle"].label == "Voice trigger: not installed"
    assert by_id["wake:toggle"].kind == "check" and not by_id["wake:toggle"].sensitive and not by_id["wake:toggle"].active
    assert by_id["wakeword"].label == "Wake word: hey mycroft" and not by_id["wakeword"].sensitive
    assert all(not c.sensitive for c in by_id["wakeword"].children)
    assert [c.label for c in by_id["wakeword"].children] == ["hey mycroft", "hey jarvis", "hey rhasspy"]


def test_a_disabled_submenu_disables_its_children_even_when_they_say_otherwise():
    built = {"icon": "idle", "items": [
        {"id": "m", "type": "submenu", "title": "M", "checked": False, "disabled": True,
         "children": [{"id": "m:a", "type": "item", "title": "A", "checked": True, "disabled": False}]}]}
    (parent,) = model.menu_entries(built)
    assert not parent.sensitive and not parent.children[0].sensitive


def test_the_recording_menu_has_the_recording_header_and_icon():
    built = full_model(recording=True)
    assert model.menu_entries(built)[0].label == "● Recording..."
    assert model.icon_name(built["icon"]) == model.ICON_RECORDING
    assert model.icon_name(full_model()["icon"]) == model.ICON_IDLE


def test_only_items_carry_ids_that_the_daemon_accepts_as_clicks():
    """Everything the tray connects to a click is an id that `Menu.click` knows."""
    clickable = []

    def walk(entries):
        for e in entries:
            if e.kind in ("item", "check", "radio") and e.sensitive:
                clickable.append(e.id)
            walk(e.children)
    walk(model.menu_entries(full_model()))
    known = ("lang:", "model:", "output:", "mic:", "recent:")
    assert clickable and all(c in ("enter:toggle", "actions:reload", "emergency") or c.startswith(known)
                             for c in clickable)
    assert "status" not in clickable and "recent-header" not in clickable


def test_the_menu_ids_stay_the_ones_the_menu_module_documents():
    docs = menu_module.__doc__
    for needed in ("status", "lang", "model", "output", "enter:toggle", "mic", "wake:toggle", "wakeword",
                   "recent-header", "actions:reload", "emergency"):
        assert needed in docs
        assert needed in {e.id for e in model.menu_entries(full_model())}


# ================================================================ icons, notifications, reconnecting

def test_the_icon_files_are_what_the_generator_writes():
    assert (ICONS / "local-whisper-idle-symbolic.svg").read_text() == model.icon_svg(False)
    assert (ICONS / "local-whisper-recording.svg").read_text() == model.icon_svg(True)


def test_the_waveform_is_the_one_of_spec_11_1():
    svg = model.icon_svg(True)
    heights = [int(h) for h in __import__("re").findall(r'height="(\d+)" rx', svg)]
    assert heights == [math.floor(18 * 0.75 * k) for k in (0.3, 0.55, 1.0, 0.55, 0.3)] == [4, 7, 13, 7, 4]
    xs = [float(x) for x in __import__("re").findall(r'<rect x="([\d.]+)"', svg)]
    assert xs == [1, 4.5, 8, 11.5, 15]                                   # bar width 2 plus gap 1.5, centred in 18
    assert 'fill="#ff2626"' in svg and 'fill="#bebebe"' in model.icon_svg(False)
    assert 'viewBox="0 0 18 18"' in svg


def test_notification_text_is_escaped_for_a_markup_server():
    assert model.notify_text({"title": "Pasted", "body": "a <b>&</b> c"}) == ("Pasted", "a &lt;b&gt;&amp;&lt;/b&gt; c")
    assert model.notify_text({"body": "x"}) == ("local-whisper", "x")


def test_the_reconnect_delay_doubles_to_a_cap_and_resets():
    delay = model.Backoff()
    assert [delay.next() for _ in range(7)] == [0.5, 1.0, 2.0, 4.0, 8.0, 10.0, 10.0]
    delay.reset()
    assert delay.next() == 0.5


# ================================================================ painting onto an image surface

def render(view, backdrop=WHITE):
    surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, 420, 28)
    paint.paint(cairo.Context(surface), view, backdrop)
    data = surface.get_data()

    def pixel(x, y):
        offset = y * surface.get_stride() + x * 4
        b, g, r, a = data[offset:offset + 4]
        return r, g, b, a
    return pixel


def over_white(rgba):
    r, g, b, a = rgba
    return tuple(round(255 * (a * c + (1 - a))) for c in (r, g, b))


def close_to(pixel, want, tolerance=2):
    return all(abs(p - w) <= tolerance for p, w in zip(pixel[:3], want))


def test_the_track_is_blended_over_the_backdrop_and_the_corners_stay_backdrop():
    pixel = render(model.overlay_view(snap()))
    assert close_to(pixel(200, 3), over_white((0.93, 0.93, 0.95, 0.50)))      # (246, 246, 249)
    assert pixel(0, 0)[:3] == (255, 255, 255)                                    # outside the radius-8 corner
    assert pixel(419, 27)[:3] == (255, 255, 255)
    assert close_to(pixel(8, 14), over_white((0.93, 0.93, 0.95, 0.50)))


def test_the_bars_stack_in_the_spec_order_with_their_alphas():
    view = model.overlay_view(snap(dot=True, timer="0:10", bars={"rec": 10 / 60, "sub": 5 / 60, "done": 2 / 60,
                                                                    "visible": True}))
    pixel = render(view)
    track = (0.93, 0.93, 0.95, 0.50)

    def stack(*layers):
        """White, then each layer source-over in turn."""
        r = g = b = 1.0
        for cr, cg, cb, ca in layers:
            r, g, b = (ca * cr + (1 - ca) * r, ca * cg + (1 - ca) * g, ca * cb + (1 - ca) * b)
        return tuple(round(255 * c) for c in (r, g, b))
    assert close_to(pixel(60, 3), stack(track, (1.0, 0.35, 0.15, 0.50)))                 # recording only
    assert close_to(pixel(30, 3), stack(track, (1.0, 0.35, 0.15, 0.50), (0.48, 0.63, 0.74, 0.95)))
    assert close_to(pixel(12, 3), stack(track, (1.0, 0.35, 0.15, 0.50), (0.48, 0.63, 0.74, 0.95),
                                        (0.62, 0.62, 0.64, 1.0)))
    assert close_to(pixel(100, 3), stack(track))                                          # past the recording bar
    assert close_to(pixel(345, 14), over_white((0.85, 0.10, 0.10, 1.0)), tolerance=40)    # the dot, on the track


def test_the_pinned_background_is_drawn_in_its_colour():
    pixel = render(model.overlay_view(snap(bg=list(BG_PINNED), pinned=True)))
    assert close_to(pixel(200, 3), over_white(BG_PINNED))


def test_text_and_the_close_button_leave_dark_and_red_pixels():
    pixel = render(model.overlay_view(snap(text="Hello world")))
    dark = [pixel(x, y) for x in range(36, 120) for y in range(6, 22) if sum(pixel(x, y)[:3]) < 300]
    assert dark, "no text pixel was drawn"
    red = [pixel(x, y) for x in range(366, 407) for y in range(3, 26) if pixel(x, y)[0] > pixel(x, y)[1] + 60]
    assert red, "no close-button pixel was drawn"


def test_a_long_text_is_cut_inside_its_box_and_never_reaches_the_timer():
    view = model.overlay_view(snap(text="word " * 80, dot=True, timer="0:10"))
    pixel = render(view)
    gap = [pixel(x, y) for x in range(262, 266) for y in range(3, 26)]
    assert all(close_to(p, over_white((0.93, 0.93, 0.95, 0.50))) for p in gap)   # nothing between the box and the timer


LONG_TEXT = "Hello world, this is a test of the local transcription of a long sentence. [EN]"


def dark_columns(pixel, first=0, last=420):
    """The columns of the strip that hold a dark (text) pixel."""
    return [x for x in range(first, last) if any(sum(pixel(x, y)[:3]) < 300 for y in range(6, 22))]


def test_a_long_text_is_cut_at_the_end_with_an_ellipsis_and_its_start_stays_visible():
    """M4-7. The Mac word-wraps the text in the same 224 px box and the 28 px strip shows only the first line, so
    the start of a long text is visible and its end and ` [XX]` tag are not; one line with an end ellipsis shows
    the same part (SPEC 10.2). The Shell extension does the same (tests/nested/test_overlay_text.py)."""
    long_view = render(model.overlay_view(snap(text=LONG_TEXT)))
    columns = dark_columns(long_view, 0, 362)
    assert min(columns) <= 36 + 6, "the text does not start at the left edge of its box"
    assert 260 - 14 <= max(columns) < 260, "the line does not fill its box up to the ellipsis, or it leaves the box"
    assert not dark_columns(long_view, 262, 362)                           # nothing between the box and the close button
    prefix = render(model.overlay_view(snap(text="Hello world, this is a")))
    for x in range(36, 100):                                               # the first words are the same pixels
        assert all(close_to(long_view(x, y), prefix(x, y)[:3], tolerance=4) for y in range(6, 22)), x


def test_a_text_that_fits_is_drawn_whole_with_its_language_tag():
    with_tag = dark_columns(render(model.overlay_view(snap(text="Hello world, this is a test. [EN]"))), 0, 362)
    without = dark_columns(render(model.overlay_view(snap(text="Hello world, this is a test."))), 0, 362)
    assert max(with_tag) < 260
    assert max(with_tag) - max(without) >= 20, "the ` [EN]` tag is not drawn after the sentence"


def test_the_pin_is_drawn_only_while_visible_and_differs_between_on_and_off():
    shown = render(model.overlay_view(snap()))
    locked = render(model.overlay_view(snap(locked=True)))
    hidden = render(model.overlay_view(snap(pin_visible=False)))
    area = [(x, y) for x in range(7, 25) for y in range(5, 23)]
    assert any(shown(x, y) != hidden(x, y) for x, y in area)
    assert any(shown(x, y) != locked(x, y) for x, y in area)
    assert all(close_to(hidden(x, y), over_white((0.93, 0.93, 0.95, 0.50))) for x, y in area)


def test_without_a_backdrop_the_surface_stays_transparent_where_nothing_is_drawn():
    surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, 420, 28)
    paint.paint(cairo.Context(surface), model.overlay_view(snap()), None)
    data = surface.get_data()
    assert data[3] == 0                                                  # corner (0, 0): alpha 0
    middle = 3 * surface.get_stride() + 200 * 4
    assert data[middle + 3] == pytest.approx(128, abs=2)                 # the track: alpha 0.5, premultiplied


def test_the_drawing_modules_need_no_display_and_no_gtk():
    code = ("import sys; from ui_gtk3 import model, paint; "
            "assert 'gi.repository.Gtk' not in sys.modules and 'ui_gtk3.gtkenv' not in sys.modules; print('ok')")
    env = {"PATH": os.environ["PATH"], "PYTHONPATH": str(LINUX), "HOME": "/nonexistent"}
    done = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0 and done.stdout.strip() == "ok", done.stderr
