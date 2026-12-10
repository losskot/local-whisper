"""The tray icon and its menu (SPEC 11) through AyatanaAppIndicator3, which is what the
`ubuntu-appindicators` extension of GNOME shows (a StatusNotifierItem plus a dbusmenu).

`Tray.show_model(model)` takes the `menu` model of the daemon (`localwhisper.menu`), flattens it
with `model.menu_entries` and builds a fresh `Gtk.Menu` from it; an unchanged model is not
rebuilt. The icon follows the model's `icon` (idle: the symbolic waveform that the shell recolours;
recording: the red one). Activating an item calls `on_click(id)`; the daemon answers with a new
`menu` event when the click changed a setting, so the check marks are never edited here.

The menu is rebuilt on every `menu` event. A panel's opening of the menu cannot be hooked: the
dbusmenu bridge of the appindicator answers the host's `AboutToShow` itself and does not show the
GTK menu (checked against a mock host: the `show` signal fires once after each `set_menu`, never on
an open), so the client asks the daemon for a fresh model periodically instead (`__main__`), which
keeps the ages of the recent dictations current.
"""

from pathlib import Path

from . import model
from .gtkenv import AppIndicator, Gtk

ICONS = Path(__file__).resolve().parent / "icons"
APP_ID = "local-whisper"
OFFLINE = "local-whisper daemon is not running"


class Tray:
    def __init__(self, on_click):
        self.on_click = on_click
        self.model = None
        self.indicator = AppIndicator.Indicator.new_with_path(
            APP_ID, model.ICON_IDLE, AppIndicator.IndicatorCategory.APPLICATION_STATUS, str(ICONS))
        self.indicator.set_title("local-whisper")
        self.indicator.set_status(AppIndicator.IndicatorStatus.ACTIVE)
        self.show_offline()

    # ------------------------------------------------------------ the model

    def show_model(self, menu_model):
        """A `menu` event (or the answer of `menu.open`); a model without items is ignored."""
        if menu_model == self.model or not isinstance(menu_model.get("items"), list):
            return
        self.model = menu_model
        self.indicator.set_icon_full(model.icon_name(menu_model.get("icon")), "local-whisper")
        self._install(self._build(model.menu_entries(menu_model)))

    def show_offline(self):
        """No daemon: one disabled line, the idle icon."""
        self.model = None
        self.indicator.set_icon_full(model.ICON_IDLE, "local-whisper")
        self._install(self._build((model.Entry("label", "offline", OFFLINE, sensitive=False),)))

    def set_title(self, title):
        self.indicator.set_title(title)

    # ------------------------------------------------------------ widgets

    def _install(self, menu):
        previous = self.indicator.get_menu()
        self.indicator.set_menu(menu)
        menu.show_all()
        if previous is not None:
            previous.destroy()

    def _build(self, entries):
        menu = Gtk.Menu()
        for entry in entries:
            menu.append(self._widget(entry))
        return menu

    def _widget(self, entry):
        if entry.kind == "separator":
            return Gtk.SeparatorMenuItem()
        if entry.kind in ("check", "radio"):
            item = Gtk.CheckMenuItem(label=entry.label)
            item.set_draw_as_radio(entry.kind == "radio")
            item.set_active(entry.active)                    # before the handler: building is not a click
        else:
            item = Gtk.MenuItem(label=entry.label)
        item.set_sensitive(entry.sensitive)
        if entry.kind == "submenu":
            sub = Gtk.Menu()
            for child in entry.children:
                sub.append(self._widget(child))
            item.set_submenu(sub)
        elif entry.kind != "label":
            item.connect("activate", lambda _item, ident=entry.id: self.on_click(ident))
        return item
