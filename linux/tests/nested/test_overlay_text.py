"""M4-7: what the overlay strip of the Shell extension shows of a text that is longer than its box.

The Mac canvas word-wraps the text inside the same 224 px box (`textLineBreak` defaults to `wordWrap` and
init.lua sets none) and the 28 px strip clips everything after the first line, so the start of a long text is
visible and its end, with the ` [XX]` tag, is not. The extension keeps one line and cuts it at the end with an
ellipsis (SPEC 10.2), which shows the same part. These tests pin that, and that a text which fits, tag
included, is shown whole. The same for the GTK3 fallback is in tests/unit/test_gtk3_model.py.

The extension runs in the nested headless shell on its private bus (tests/nested), pointed at a FakeDaemon;
`State()` of the test hook reports whether the label ended in an ellipsis (`textEllipsized`) and screenshots
give the pixels.

Run: python3 -m pytest tests/nested/test_overlay_text.py -m nested -q
"""

import pytest

from localwhisper import config, menu
from tests.nested import shellharness as H
from tests.nested.extprobe import EXTENSION, ExtensionProbe
from tests.nested.fake_daemon import FakeDaemon

pytestmark = pytest.mark.nested

LONG = "Hello world, this is a test of the local transcription of a long sentence. [EN]"
FITS = "Hello world, this is a test. [EN]"
NO_TAG = "Hello world, this is a test."
DARK = 60                                   # the text colour is (31, 31, 36); the strip and the desktop are lighter


def event(text, timer=""):
    return {"t": "overlay", "visible": True, "text": text, "timer": timer, "dot": bool(timer),
            "bars": {"visible": False}}


class Strip:
    def __init__(self, shell, fake, probe):
        self.shell, self.fake, self.probe = shell, fake, probe

    def show(self, text, timer=""):
        before = self.probe.state()["events"]
        self.fake.push(event(text, timer))
        return self.probe.wait_state(
            lambda s: s["events"] > before and s["overlay"]["visible"] and s["overlay"]["text"] == text
            and None not in s["overlay"]["rect"] and None not in s["overlay"]["elements"]["text"],
            what=f"overlay text {text!r}")["overlay"]

    def ink_columns(self, overlay):
        """The screen columns of the strip that hold a dark text pixel, and the box of the text element."""
        shot = H.load_png(self.shell.screenshot())
        left, top, width, height = overlay["rect"]
        columns = [x for x in range(left, left + width)
                   if any(max(shot.getpixel((x, y))) < DARK for y in range(top + 2, top + height - 2))]
        return columns, overlay["elements"]["text"]


@pytest.fixture
def strip(make_nested_shell, lw_dirs):
    config.set_lang("en")
    model = menu.build_menu(False, now=1_700_000_000, entries=[], mics=[], models=["medium"])
    fake = FakeDaemon(lw_dirs.runtime / "local-whisper" / "ui.sock", menu={"t": "menu", **model},
                      state={"t": "state", "recording": False})
    fake.start()
    try:
        shell = make_nested_shell(extensions=[EXTENSION],
                                  extra_env={"LW_TEST": "1", "LW_RUNTIME_DIR": str(lw_dirs.runtime)})
        probe = ExtensionProbe(shell)
        fake.wait_hello(20)
        probe.wait_state(lambda s: s["connected"], what="the extension to connect")
        yield Strip(shell, fake, probe)
    finally:
        fake.stop()


def test_a_long_text_is_cut_at_the_end_with_an_ellipsis_inside_its_box_and_its_start_stays_visible(strip):
    overlay = strip.show(LONG)
    assert overlay["textEllipsized"] is True
    assert overlay["text"] == LONG                                  # the model text is whole; only the drawing is cut
    columns, (bx, _by, bw, _bh) = strip.ink_columns(overlay)
    box_left, box_right = bx, bx + bw
    inside = [x for x in columns if box_left <= x < box_right]
    assert inside and min(inside) <= box_left + 6, "the start of the text is not at the left edge of its box"
    assert max(inside) >= box_right - 14, "the text stops short of the box: the ellipsis is not at its right end"
    # nothing of the text leaks past its box towards the timer, the dot or the close button
    close_left = overlay["elements"]["close"][0]
    assert not [x for x in columns if box_right <= x < close_left - 2], "text pixels outside the text box"


def test_a_text_that_fits_is_shown_whole_with_its_language_tag(strip):
    fits = strip.show(FITS)
    assert fits["textEllipsized"] is False
    with_tag, (bx, _by, bw, _bh) = strip.ink_columns(fits)
    bare = strip.show(NO_TAG)
    assert bare["textEllipsized"] is False
    without_tag, _box = strip.ink_columns(bare)
    assert max(with_tag) < bx + bw
    assert max(with_tag) - max(without_tag) >= 20, "the ` [EN]` tag is not drawn after the sentence"


def test_the_text_box_ends_before_the_timer_while_recording(strip):
    overlay = strip.show(LONG, timer="0:07")
    assert overlay["textEllipsized"] is True and overlay["timerVisible"]
    columns, (bx, _by, bw, _bh) = strip.ink_columns(overlay)
    timer_left = overlay["elements"]["timer"][0]
    assert bx + bw <= timer_left
    assert not [x for x in columns if bx + bw <= x < timer_left], "text pixels between the text box and the timer"
