// The top-bar button and its menu (SPEC 11). The daemon owns the menu: it sends a model
// (localwhisper/menu.py describes it), this file only draws it and reports the id of the item
// that was activated. The menu is refreshed from the daemon every time it opens, as the Mac
// builds its menu lazily; the model of the last `menu` event is shown until the answer arrives.
//
// Icons: the idle waveform is a `-symbolic` SVG that the Shell recolours to the panel colour,
// the recording waveform is a plain SVG with red bars (SPEC 11.1).

import Gio from 'gi://Gio';
import GObject from 'gi://GObject';
import St from 'gi://St';

import * as PanelMenu from 'resource:///org/gnome/shell/ui/panelMenu.js';
import * as PopupMenu from 'resource:///org/gnome/shell/ui/popupMenu.js';

const ICON_SIZE = 18;

export const Indicator = GObject.registerClass(
class LocalWhisperIndicator extends PanelMenu.Button {
    /**
     * @param {object} options
     * @param {string} options.dir                       the extension directory (icons/)
     * @param {() => void} options.onOpen                the menu was opened: ask the daemon for a fresh model
     * @param {(id: string) => void} options.onActivate  an item was activated
     */
    _init({dir, onOpen, onActivate}) {
        super._init(0.5, 'local-whisper', false);
        this._onOpen = onOpen;
        this._onActivate = onActivate;
        this._icons = {
            idle: new Gio.FileIcon({file: Gio.File.new_for_path(`${dir}/icons/local-whisper-idle-symbolic.svg`)}),
            recording: new Gio.FileIcon({file: Gio.File.new_for_path(`${dir}/icons/local-whisper-recording.svg`)}),
        };
        this._iconName = 'idle';
        this._icon = new St.Icon({gicon: this._icons.idle, style_class: 'system-status-icon', icon_size: ICON_SIZE});
        this.add_child(this._icon);
        this._modelKey = null;
        this._model = null;
        this._items = [];                       // [{node, item, depth}] of the menu as drawn, for describe()
        this._destroyed = false;
        this.connect('destroy', () => {         // the Shell may destroy the panel at shutdown
            this._destroyed = true;
        });

        this.menu.connect('open-state-changed', (_menu, open) => {
            if (open)
                this._onOpen();
        });
        this.setModel(null);
    }

    /** 'idle' or 'recording' */
    setIcon(name) {
        if (this._destroyed)
            return;
        const key = name === 'recording' ? 'recording' : 'idle';
        if (key === this._iconName)
            return;
        this._iconName = key;
        this._icon.gicon = this._icons[key];
    }

    /** Draw a model ({icon, items}, see menu.py); null shows that no daemon is connected. */
    setModel(model) {
        if (this._destroyed)
            return;
        const key = model ? JSON.stringify({icon: model.icon, items: model.items}) : null;
        if (key !== null && key === this._modelKey)
            return;
        this._modelKey = key;
        this._model = model;
        this.menu.removeAll();
        this._items = [];
        if (!model || !Array.isArray(model.items)) {
            const item = new PopupMenu.PopupMenuItem('local-whisper: daemon not connected');
            item.setSensitive(false);
            this.menu.addMenuItem(item);
            this._items.push({node: {id: 'disconnected', type: 'header', title: 'local-whisper: daemon not connected',
                checked: false, disabled: true}, item, depth: 0});
            return;
        }
        this._addNodes(this.menu, model.items, 0);
    }

    _addNodes(menu, nodes, depth) {
        const anyChecked = nodes.some(n => n.checked);
        for (const node of nodes) {
            switch (node.type) {
            case 'separator': {
                const item = new PopupMenu.PopupSeparatorMenuItem();
                menu.addMenuItem(item);
                this._items.push({node, item, depth});
                break;
            }
            case 'submenu': {
                const item = new PopupMenu.PopupSubMenuMenuItem(node.title);
                menu.addMenuItem(item);
                this._items.push({node, item, depth});
                this._addNodes(item.menu, node.children ?? [], depth + 1);
                if (node.disabled)
                    item.setSensitive(false);
                break;
            }
            default: {                          // item, header
                const item = new PopupMenu.PopupMenuItem(node.title);
                item.setOrnament(node.checked ? PopupMenu.Ornament.CHECK
                    : (anyChecked ? PopupMenu.Ornament.NONE : PopupMenu.Ornament.HIDDEN));
                if (node.disabled || node.type === 'header')
                    item.setSensitive(false);
                else
                    item.connect('activate', () => this._onActivate(node.id));
                menu.addMenuItem(item);
                this._items.push({node, item, depth});
            }
            }
        }
    }

    // ------------------------------------------------------------ test

    describe() {
        if (this._destroyed)
            return null;
        const rect = a => {
            const [x, y] = a.get_transformed_position();
            const [w, h] = a.get_transformed_size();
            return [x, y, w, h].map(Math.round);
        };
        return {
            icon: this._iconName,
            iconFile: this._icon.gicon?.get_file?.().get_basename() ?? null,
            rect: rect(this),
            iconRect: rect(this._icon),
            open: this.menu.isOpen,
            items: this._items.map(({node, item, depth}) => ({
                id: node.id, type: node.type, title: node.title, depth,
                checked: item._ornamentIcon?.icon_name === 'ornament-check-symbolic' && item._ornamentIcon.visible,
                ornament: item._ornament ?? null,
                sensitive: item.sensitive,
                visible: item.visible && item.mapped,
                rect: item.mapped ? rect(item) : null,
            })),
        };
    }
});
