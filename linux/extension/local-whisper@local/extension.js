// local-whisper: the GNOME Shell side of the dictation daemon. It holds no logic of its own:
//
//   * a client of the daemon's UI socket (client.js) that reconnects every 2 s,
//   * the overlay strip (overlay.js) drawn from the `overlay` events,
//   * the panel button and menu (indicator.js) drawn from the `menu` and `state` events,
//   * the requests the daemon makes of it, registered on the client with `registerRequest`: the four
//     primitives of the `shell` insertion backend (inject.js: clipboard.set, keys.send, text.type; and
//     focus.get from focus.js); the hello announces their capabilities by itself,
//   * the `notify` events, shown with Main.notify.
//
// Every failure is logged with console.error and contained: the Shell never sees an exception
// from this extension, and disable() removes every actor, timer, signal handler and socket.

import GLib from 'gi://GLib';

import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';

import {UiClient} from './client.js';
import {focusInfo} from './focus.js';
import {Injector} from './inject.js';
import {Indicator} from './indicator.js';
import {OverlayView} from './overlay.js';
import {TestHook} from './testhook.js';

// `clipboard`, `keys`, `type` and `focus` are announced by the handlers registered in enable().
const BASE_CAPS = ['overlay', 'menu', 'notify'];

/** $LW_RUNTIME_DIR or $XDG_RUNTIME_DIR, then local-whisper/ui.sock (paths.py in the daemon). */
function socketPath() {
    const base = GLib.getenv('LW_RUNTIME_DIR') || GLib.get_user_runtime_dir();
    return GLib.build_filenamev([base, 'local-whisper', 'ui.sock']);
}

function contained(what, fn) {
    try {
        return fn();
    } catch (e) {
        console.error(`[local-whisper] ${what}: ${e.message}\n${e.stack ?? ''}`);
        return undefined;
    }
}

export default class LocalWhisperExtension extends Extension {
    enable() {
        this._client = null;
        this._overlay = null;
        this._indicator = null;
        this._injector = null;
        this._hook = null;
        this._events = 0;
        try {
            this._client = new UiClient({
                socketPath,
                baseCaps: BASE_CAPS,
                onEvent: msg => contained('event', () => this._onEvent(msg)),
                onConnection: up => contained('connection', () => this._onConnection(up)),
            });
            this._overlay = new OverlayView({dir: this.path, onClick: (target, phase) => this._overlayClick(target, phase)});
            this._indicator = new Indicator({
                dir: this.path,
                onOpen: () => this._menuOpened(),
                onActivate: id => this._menuActivated(id),
            });
            Main.panel.addToStatusArea(this.uuid, this._indicator);
            this._injector = new Injector();
            this._injector.warm();
            this._registerRequests(this._injector);
            if (GLib.getenv('LW_TEST') === '1')
                this._hook = new TestHook(() => this._describe());
            this._client.start();
        } catch (e) {
            console.error(`[local-whisper] enable failed: ${e.message}\n${e.stack ?? ''}`);
            this.disable();
        }
    }

    disable() {
        const client = this._client, hook = this._hook, overlay = this._overlay, indicator = this._indicator;
        const injector = this._injector;
        this._client = this._hook = this._overlay = this._indicator = this._injector = null;
        if (client)
            contained('stopping the client', () => client.stop());
        if (injector)
            contained('stopping the key injector', () => injector.destroy());
        if (hook)
            contained('removing the test hook', () => hook.destroy());
        if (overlay)
            contained('removing the overlay', () => overlay.destroy());
        if (indicator)
            contained('removing the panel button', () => indicator.destroy());
    }

    // ------------------------------------------------------------ daemon -> extension

    _onEvent(msg) {
        this._events++;
        switch (msg.t) {
        case 'overlay':
            this._overlay?.update(msg);
            break;
        case 'menu':
            this._indicator?.setModel(msg);
            this._indicator?.setIcon(msg.icon);
            break;
        case 'state':
            this._indicator?.setIcon(msg.recording ? 'recording' : 'idle');
            break;
        case 'notify':
            this._notify(msg);
            break;
        default:
            // a newer daemon's event
            break;
        }
    }

    _notify(msg) {
        const title = typeof msg.title === 'string' && msg.title ? msg.title : 'local-whisper';
        Main.notify(title, typeof msg.body === 'string' ? msg.body : '');
    }

    _onConnection(up) {
        if (up)
            return;                             // the daemon pushes its snapshots right after the hello
        this._overlay?.hide();
        this._indicator?.setModel(null);
        this._indicator?.setIcon('idle');
    }

    /** The daemon's requests (ARCHITECTURE 5). A handler that throws or rejects is answered with an error. */
    _registerRequests(injector) {
        this._client.registerRequest('clipboard.set', 'clipboard', params => injector.setClipboard(params));
        this._client.registerRequest('keys.send', 'keys', params => injector.sendKeys(params));
        this._client.registerRequest('text.type', 'type', params => injector.typeText(params));
        this._client.registerRequest('focus.get', 'focus', () => focusInfo());
    }

    // ------------------------------------------------------------ extension -> daemon

    _call(method, params) {
        if (!this._client?.connected)           // nobody to ask (the menu says so): not an error worth logging
            return Promise.resolve(undefined);
        return this._client.request(method, params).catch(e => {
            console.error(`[local-whisper] ${e.message}`);
            return undefined;
        });
    }

    _overlayClick(target, phase) {
        // the focused window is taken now, before the click can change anything (SPEC 10.4)
        const focus = contained('focus', focusInfo) ?? null;
        this._call('overlay.click', {target, phase, focus});
    }

    _menuOpened() {
        this._call('menu.open', {}).then(model => {
            if (model && this._indicator)
                this._indicator.setModel(model);
        });
    }

    _menuActivated(id) {
        this._call('menu.click', {id});
    }

    // ------------------------------------------------------------ test

    _describe() {
        const monitor = Main.layoutManager.primaryMonitor;
        const area = Main.layoutManager.getWorkAreaForMonitor(Main.layoutManager.primaryIndex);
        return {
            connected: this._client.connected,
            hellos: this._client.hellos,
            events: this._events,
            daemon: this._client.daemon,
            caps: this._client.caps(),
            socket: socketPath(),
            monitor: monitor ? [monitor.x, monitor.y, monitor.width, monitor.height] : null,
            workArea: [area.x, area.y, area.width, area.height],
            panel: {visible: Main.layoutManager.panelBox.visible, height: Math.round(Main.panel.height)},
            focus: focusInfo(),
            overlay: this._overlay.describe(),
            button: this._indicator.describe(),
        };
    }
}
