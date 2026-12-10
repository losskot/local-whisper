"""Draws an `OverlayView` (model.py) with cairo and Pango. Needs no display: the unit tests paint
onto an image surface and read the pixels back.

`paint(cr, view, backdrop)`: with `backdrop` None the surface is cleared to transparent first (a
composited screen blends the window itself); with a colour `(r, g, b)` the surface is filled with
it and the strip is blended over it here, which is what a screen without a compositor needs
(`model.BACKDROP`). Elements are drawn in the SPEC order of `OverlayView.layers()`.
"""

import math
from pathlib import Path

import cairo
import gi

gi.require_version("Pango", "1.0")
gi.require_version("PangoCairo", "1.0")
from gi.repository import Pango, PangoCairo  # noqa: E402

ICONS = Path(__file__).resolve().parent / "icons"
FONT = "Sans"
_ALIGN = {"left": Pango.Alignment.LEFT, "right": Pango.Alignment.RIGHT, "center": Pango.Alignment.CENTER}
_pins = {}


def _rounded_rect(cr, x, y, w, h, radius):
    r = min(radius, w / 2, h / 2)                  # the radii never exceed half a side (CoreGraphics does the same)
    cr.new_sub_path()
    cr.arc(x + w - r, y + r, r, -math.pi / 2, 0)
    cr.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
    cr.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
    cr.arc(x + r, y + r, r, math.pi, 3 * math.pi / 2)
    cr.close_path()


def _fill(cr, fill):
    if fill.rgba[3] <= 0 or fill.w <= 0:
        return
    _rounded_rect(cr, fill.x, fill.y, fill.w, fill.h, fill.radius)
    cr.set_source_rgba(*fill.rgba)
    cr.fill()


def _text(cr, item):
    if item.rgba[3] <= 0 or not item.text:
        return
    layout = PangoCairo.create_layout(cr)
    font = Pango.FontDescription(FONT)
    font.set_absolute_size(item.size * Pango.SCALE)
    layout.set_font_description(font)
    layout.set_width(int(item.w * Pango.SCALE))
    layout.set_alignment(_ALIGN[item.align])
    # The Mac word-wraps this text in the same box and its 28 px strip shows only the first line: the start of a long
    # text is visible, the end (and the ` [XX]` tag) is not. One line cut at the end shows the same (SPEC 10.2).
    layout.set_ellipsize(Pango.EllipsizeMode.END)
    layout.set_height(-1)                          # one line
    layout.set_single_paragraph_mode(True)
    layout.set_text(item.text, -1)
    _width, height = layout.get_pixel_size()
    cr.save()
    cr.rectangle(item.x, 0, item.w, 28)            # never over a neighbour, whatever the font's height
    cr.clip()
    cr.set_source_rgba(*item.rgba)
    cr.move_to(item.x, item.y + (item.h - height) / 2)
    PangoCairo.show_layout(cr, layout)
    cr.restore()


def _pin(cr, pin):
    if pin.alpha <= 0:
        return
    surface = _pins.get(pin.image)
    if surface is None:
        surface = _pins[pin.image] = cairo.ImageSurface.create_from_png(str(ICONS / f"pin-{pin.image}.png"))
    cr.save()
    cr.translate(pin.x, pin.y)
    cr.scale(pin.w / surface.get_width(), pin.h / surface.get_height())
    cr.set_source_surface(surface, 0, 0)
    cr.get_source().set_filter(cairo.FILTER_BEST)
    cr.paint_with_alpha(pin.alpha)
    cr.restore()


def paint(cr, view, backdrop=None):
    cr.save()
    cr.set_operator(cairo.OPERATOR_SOURCE)
    cr.set_source_rgba(*(backdrop if backdrop is not None else (0, 0, 0)), 1.0 if backdrop is not None else 0.0)
    cr.paint()
    cr.restore()
    for item in view.layers():
        kind = type(item).__name__
        if kind == "Fill":
            _fill(cr, item)
        elif kind == "Text":
            _text(cr, item)
        else:
            _pin(cr, item)
