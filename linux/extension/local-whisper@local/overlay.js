// The recording overlay (SPEC 10): a 420 x 28 strip at the top centre of the primary monitor,
// 20 px below the top of the work area, drawn from the `overlay` events of the daemon. The
// window itself is the progress bar: the track (bg), three coloured bars over it, then the
// text, the pulsing dot, the timer, the close button and the pin.
//
// Added with `addTopChrome(..., {trackFullscreen: false, affectsStruts: false})`, so it stays
// visible over a fullscreen window while the panel hides, and it takes no space from windows.
// It is a Clutter actor, not a window: a click on it never changes the focused window.
//
// Everything animated runs here: the dot pulse is a 50 ms timer that exists only while the dot
// is visible. The daemon sends one `overlay` event per change and one per second while
// recording (SPEC 10.3), so no high-rate traffic is needed.

import Clutter from 'gi://Clutter';
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import Pango from 'gi://Pango';
import St from 'gi://St';

import * as Main from 'resource:///org/gnome/shell/ui/main.js';

export const WIDTH = 420;
export const HEIGHT = 28;
export const TOP_GAP = 20;

// SPEC 10.2 colours (r, g, b, a)
const BG = [0.93, 0.93, 0.95, 0.50];
const BG_PINNED = [0.85, 0.89, 0.97, 0.55];
const BAR_REC = [1.0, 0.35, 0.15, 0.50];
const BAR_TXN = [0.48, 0.63, 0.74, 0.95];
const BAR_DONE = [0.62, 0.62, 0.64, 1.0];
const DOT = [0.85, 0.10, 0.10, 1.0];
const TIMER = [0.75, 0.15, 0.15, 1.0];
const CLOSE = [0.75, 0.15, 0.15, 0.85];
const TEXT = [0.12, 0.12, 0.14, 1.0];

// SPEC 10.3 pulse of the dot: 0.03 per tick of 50 ms, down to 0.2 or lower, then up to 1.0 or higher.
const PULSE_STEP = 0.03;
const PULSE_LOW = 0.2;
const PULSE_HIGH = 1.0;
const PULSE_MS = 50;

const rgba = ([r, g, b, a]) => `rgba(${Math.round(r * 255)}, ${Math.round(g * 255)}, ${Math.round(b * 255)}, ${a})`;
const isColor = c => Array.isArray(c) && c.length === 4 && c.every(n => Number.isFinite(n));
const clamp01 = n => (Number.isFinite(n) ? Math.min(Math.max(n, 0), 1) : 0);
const fileIcon = path => new Gio.FileIcon({file: Gio.File.new_for_path(path)});

export class OverlayView {
    /**
     * @param {object} options
     * @param {string} options.dir                   the extension directory (pin-on.png, pin-off.png)
     * @param {(target: string, phase: string) => void} options.onClick   target close|lock|bg, phase down|up
     */
    constructor({dir, onClick}) {
        this._onClick = onClick;
        this._pinOn = fileIcon(`${dir}/pin-on.png`);
        this._pinOff = fileIcon(`${dir}/pin-off.png`);
        this._pulseId = 0;
        this._pulseAlpha = 1.0;
        this._pulseFading = true;
        this._pressed = null;
        this._releaseId = 0;
        this._signals = [];
        this._pinState = 'off';
        this._bgStyle = '';
        this._destroyed = false;

        this.actor = new St.Widget({
            name: 'local-whisper-overlay',
            layout_manager: new Clutter.FixedLayout(),
            reactive: true,
            can_focus: false,
            track_hover: false,
            width: WIDTH,
            height: HEIGHT,
            visible: false,
        });
        const bar = (color, name) => {
            const w = new St.Widget({name, x: 0, y: 0, width: 1, height: HEIGHT, visible: false,
                style: `background-color: ${rgba(color)}; border-radius: 8px;`});
            this.actor.add_child(w);
            return w;
        };
        this._rec = bar(BAR_REC, 'local-whisper-bar-rec');
        this._txn = bar(BAR_TXN, 'local-whisper-bar-sub');
        this._done = bar(BAR_DONE, 'local-whisper-bar-done');

        this._text = this._label(36, HEIGHT * 0.14, 224, HEIGHT * 0.72, 'Listening...',
            `font-size: 13px; color: ${rgba(TEXT)};`, Clutter.ActorAlign.START);
        // The Mac canvas word-wraps this text inside the same 224 px box (hs.canvas textLineBreak defaults to
        // wordWrap; init.lua sets none) and the 28 px strip clips everything after the first line: the start of
        // a long text is visible and its end, with the ` [XX]` tag, is not. One line cut at the end with an
        // ellipsis shows the same part (SPEC 10.2); ui_gtk3/paint.py does the same.
        this._text.label.clutter_text.ellipsize = Pango.EllipsizeMode.END;

        this._dot = new St.Widget({name: 'local-whisper-dot', x: 341, y: 10, width: 8, height: 8, visible: false,
            style: `background-color: ${rgba(DOT)}; border-radius: 4px;`});
        this.actor.add_child(this._dot);

        this._timer = this._label(WIDTH * 0.63, HEIGHT * 0.04, WIDTH * 0.16, HEIGHT * 0.92, '',
            `font-size: 20px; color: ${rgba(TIMER)};`, Clutter.ActorAlign.END);
        this._timer.slot.visible = false;

        this._close = this._label(WIDTH * 0.87, HEIGHT * 0.08, WIDTH * 0.10, HEIGHT * 0.84, '✕',
            `font-size: 15px; color: ${rgba(CLOSE)};`, Clutter.ActorAlign.CENTER);
        this._close.slot.reactive = true;

        this._lock = new St.Widget({name: 'local-whisper-pin', layout_manager: new Clutter.BinLayout(),
            x: 7, y: 5, width: 18, height: 18, reactive: true, can_focus: false});
        this._pinIcon = new St.Icon({gicon: this._pinOff, icon_size: 18});
        this._lock.add_child(this._pinIcon);
        this.actor.add_child(this._lock);

        this.actor.connect('button-press-event', (_a, ev) => this._press('bg', ev));
        this._close.slot.connect('button-press-event', (_a, ev) => this._press('close', ev));
        this._lock.connect('button-press-event', (_a, ev) => this._press('lock', ev));

        this._setBg(BG);
        // The Shell destroys its whole uiGroup when it shuts down, without disabling extensions first;
        // from then on no timer or signal of ours may touch the actors.
        this.actor.connect('destroy', () => this._stopAll());
        Main.layoutManager.addTopChrome(this.actor, {trackFullscreen: false, affectsStruts: false});
        this._watch(Main.layoutManager, 'monitors-changed');
        this._watch(global.display, 'workareas-changed');
    }

    _stopAll() {
        this._destroyed = true;
        this._stopPulse();
        this._cancelPress();
        for (const [object, id] of this._signals)
            object.disconnect(id);
        this._signals = [];
    }

    _label(x, y, w, h, text, style, align) {
        const slot = new St.Widget({layout_manager: new Clutter.BinLayout(), x: Math.round(x), y: Math.round(y),
            width: Math.round(w), height: Math.round(h), can_focus: false});
        const label = new St.Label({text, style, x_expand: true, y_expand: true, x_align: align,
            y_align: Clutter.ActorAlign.CENTER});
        slot.add_child(label);
        this.actor.add_child(slot);
        return {slot, label};
    }

    _watch(object, signal) {
        this._signals.push([object, object.connect(signal, () => this._reposition())]);
    }

    // ------------------------------------------------------------ events

    /** Apply an `overlay` event (ARCHITECTURE 5 and overlay_model.py: a field that is missing keeps its default). */
    update(ev) {
        if (this._destroyed)
            return;
        if (!ev?.visible) {
            this.hide();
            return;
        }
        this._reposition();
        this._setBg(isColor(ev.bg) ? ev.bg : (ev.pinned ? BG_PINNED : BG));
        this._text.label.text = String(ev.text ?? '');

        const timer = String(ev.timer ?? '');
        this._timer.label.text = timer;
        this._timer.slot.visible = timer !== '';

        const bars = ev.bars ?? {};
        const show = bars.visible !== false;
        const width = frac => Math.floor(clamp01(frac) * WIDTH);
        this._setBar(this._rec, show, Math.max(1, width(bars.rec)));
        this._setBar(this._txn, show, width(bars.sub));
        this._setBar(this._done, show, width(bars.done));

        this._lock.visible = ev.pin_visible !== false;
        this._pinState = ev.locked ? 'on' : 'off';
        this._pinIcon.gicon = ev.locked ? this._pinOn : this._pinOff;

        const dot = !!ev.dot;
        if (dot !== this._dot.visible) {
            this._dot.visible = dot;
            if (dot)
                this._startPulse();
            else
                this._stopPulse();
        }
        this.actor.show();
    }

    hide() {
        if (this._destroyed)
            return;
        this._stopPulse();
        this._dot.visible = false;
        this._cancelPress();
        this.actor.hide();
    }

    _setBg(color) {
        const style = `background-color: ${rgba(color)}; border-radius: 8px;`;
        if (style !== this._bgStyle) {
            this._bgStyle = style;
            this.actor.style = style;
        }
    }

    _setBar(bar, show, width) {
        bar.visible = show && width > 0;
        if (bar.width !== width)
            bar.width = width;
    }

    _reposition() {
        const monitor = Main.layoutManager.primaryMonitor;
        if (!monitor)
            return;
        const area = Main.layoutManager.getWorkAreaForMonitor(Main.layoutManager.primaryIndex);
        this.actor.set_position(Math.round(monitor.x + (monitor.width - WIDTH) / 2), Math.round(area.y + TOP_GAP));
    }

    // ------------------------------------------------------------ pulse

    _startPulse() {
        this._stopPulse();
        this._pulseAlpha = 1.0;
        this._pulseFading = true;
        this._dot.opacity = 255;
        this._pulseId = GLib.timeout_add(GLib.PRIORITY_DEFAULT, PULSE_MS, () => {
            if (this._pulseFading) {
                this._pulseAlpha -= PULSE_STEP;
                if (this._pulseAlpha <= PULSE_LOW)
                    this._pulseFading = false;
            } else {
                this._pulseAlpha += PULSE_STEP;
                if (this._pulseAlpha >= PULSE_HIGH)
                    this._pulseFading = true;
            }
            this._dot.opacity = Math.round(this._pulseAlpha * 255);
            return GLib.SOURCE_CONTINUE;
        });
        GLib.Source.set_name_by_id(this._pulseId, '[local-whisper] overlay pulse');
    }

    _stopPulse() {
        if (this._pulseId) {
            GLib.source_remove(this._pulseId);
            this._pulseId = 0;
        }
    }

    // ------------------------------------------------------------ clicks

    /** The press is reported at once; the release is watched on the whole stage while the button
     *  is down, so a release that lands outside the strip still ends the click it belongs to. */
    _press(target, ev) {
        if (ev.get_button() !== Clutter.BUTTON_PRIMARY)
            return Clutter.EVENT_PROPAGATE;
        this._cancelPress();
        this._pressed = target;
        this._releaseId = global.stage.connect('captured-event', (_s, event) => {
            if (event.type() === Clutter.EventType.BUTTON_RELEASE && event.get_button() === Clutter.BUTTON_PRIMARY)
                this._release();
            return Clutter.EVENT_PROPAGATE;
        });
        this._onClick(target, 'down');
        return Clutter.EVENT_STOP;
    }

    _release() {
        const target = this._pressed;
        this._cancelPress();
        if (target)
            this._onClick(target, 'up');
    }

    _cancelPress() {
        this._pressed = null;
        if (this._releaseId) {
            global.stage.disconnect(this._releaseId);
            this._releaseId = 0;
        }
    }

    // ------------------------------------------------------------ test and teardown

    /** Geometry and look as the screen shows it, in stage pixels (used by the nested-session tests). */
    describe() {
        if (this._destroyed)
            return null;
        const rect = a => {
            const [x, y] = a.get_transformed_position();
            const [w, h] = a.get_transformed_size();
            return [x, y, w, h].map(Math.round);
        };
        const bar = b => ({visible: b.visible, width: Math.round(b.width)});
        return {
            visible: this.actor.visible,
            rect: rect(this.actor),
            elements: {bg: rect(this.actor), close: rect(this._close.slot), lock: rect(this._lock),
                text: rect(this._text.slot), timer: rect(this._timer.slot), dot: rect(this._dot)},
            text: this._text.label.text,
            // true when the text did not fit the box and ends in an ellipsis (SPEC 10.2: the start stays visible)
            textEllipsized: this._text.label.clutter_text.get_layout().is_ellipsized(),
            timer: this._timer.label.text,
            timerVisible: this._timer.slot.visible,
            dotVisible: this._dot.visible,
            dotOpacity: this._dot.opacity,
            pulsing: this._pulseId !== 0,
            bars: {rec: bar(this._rec), sub: bar(this._txn), done: bar(this._done)},
            pin: this._pinState,
            pinVisible: this._lock.visible,
            bgStyle: this._bgStyle,
        };
    }

    destroy() {
        if (this._destroyed)
            return;
        this._stopAll();
        Main.layoutManager.removeChrome(this.actor);
        this.actor.destroy();
    }
}
