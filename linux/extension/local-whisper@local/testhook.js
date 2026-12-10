// Test-only D-Bus object, exported only when the shell was started with LW_TEST=1 (the nested
// session of tests/nested; never set in a real session). It lets a test
//   * read what the extension shows (`State`: JSON of the overlay, the panel button and the menu
//     in stage pixels), and
//   * move and click with the extension's own virtual pointer (`Move`, `Click`), so the real
//     event path (pointer motion, press, release, picking, signals) is what runs.
//
//   gdbus call --address <private bus> --dest org.gnome.Shell --object-path /org/localwhisper/Test \
//        --method org.localwhisper.Test.Click 640 40
//
// The shell owns org.gnome.Shell on its bus, so an object exported on its connection is reached
// through that name.
//
// `Move` and `Click` answer when the input has been handed to the shell, not when it was started:
// `Move` when the shell reports the pointer at the target (polled, with a timeout that fails the
// call), `Click` after the press, the hold and the release have all been queued, in that order,
// behind its own move. Two calls in a row therefore never overlap (the earlier version answered at
// once and the press of one click could land on the position of the next). Events are processed in
// the order they were queued, which is what makes a click that follows a move reliable. A fresh
// virtual pointer starts at (0, 0), which is the hot corner; the nested session has hot corners
// switched off (tests/nested/shellharness.py), otherwise the first click opened the Overview.

import Clutter from 'gi://Clutter';
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';

export const OBJECT_PATH = '/org/localwhisper/Test';

const XML = `<node>
<interface name="org.localwhisper.Test">
  <method name="Click">
    <arg type="i" direction="in" name="x"/>
    <arg type="i" direction="in" name="y"/>
    <arg type="b" direction="out" name="ok"/>
  </method>
  <method name="Move">
    <arg type="i" direction="in" name="x"/>
    <arg type="i" direction="in" name="y"/>
    <arg type="b" direction="out" name="ok"/>
  </method>
  <method name="State">
    <arg type="s" direction="out" name="json"/>
  </method>
</interface>
</node>`;

const PRESS_TO_RELEASE_MS = 60;           // a click as a person makes it: the button is held for a moment
const POLL_MS = 5;
const POINTER_TIMEOUT_MS = 5000;          // a pointer that has not arrived by then is lost

export class TestHook {
    /** @param {() => object} describe  what `State` returns, as a plain object */
    constructor(describe) {
        this._describe = describe;
        this._pointer = null;
        this._timers = new Set();
        this._destroyed = false;
        this._export = Gio.DBusExportedObject.wrapJSObject(XML, this);
        this._export.export(Gio.DBus.session, OBJECT_PATH);
    }

    State() {
        return JSON.stringify(this._describe());
    }

    ClickAsync([x, y], invocation) {
        this._answer(invocation, () => this._click(x, y));
    }

    MoveAsync([x, y], invocation) {
        this._answer(invocation, () => this._moveTo(x, y));
    }

    _answer(invocation, job) {
        job().then(() => invocation.return_value(new GLib.Variant('(b)', [true])), e => {
            console.error(`[local-whisper] test hook: ${e.message}`);
            invocation.return_dbus_error('org.localwhisper.Test.Failed', e.message);
        });
    }

    async _click(x, y) {
        await this._moveTo(x, y);
        this._button(Clutter.ButtonState.PRESSED);
        await this._sleep(PRESS_TO_RELEASE_MS);
        this._button(Clutter.ButtonState.RELEASED);
    }

    /** Move the pointer and resolve once the shell reports it at (x, y). */
    async _moveTo(x, y) {
        this._device().notify_absolute_motion(GLib.get_monotonic_time(), x, y);
        await this._until(() => {
            const [px, py] = global.get_pointer();
            return px === x && py === y;
        }, `the pointer did not reach ${x},${y}`);
    }

    _device() {
        if (this._destroyed)
            throw new Error('the test hook is destroyed');
        if (!this._pointer) {
            const seat = global.stage.context.get_backend().get_default_seat();
            this._pointer = seat.create_virtual_device(Clutter.InputDeviceType.POINTER_DEVICE);
        }
        return this._pointer;
    }

    _button(state) {
        this._device().notify_button(GLib.get_monotonic_time(), Clutter.BUTTON_PRIMARY, state);
    }

    _until(check, failure) {
        return new Promise((resolve, reject) => {
            const end = GLib.get_monotonic_time() + POINTER_TIMEOUT_MS * 1000;
            const poll = () => {
                if (check())
                    resolve();
                else if (GLib.get_monotonic_time() > end)
                    reject(new Error(failure));
                else
                    this._later(POLL_MS, poll);
            };
            poll();
        });
    }

    _sleep(ms) {
        return new Promise(resolve => this._later(ms, resolve));
    }

    _later(ms, fn) {
        const id = GLib.timeout_add(GLib.PRIORITY_DEFAULT, ms, () => {
            this._timers.delete(id);
            try {
                fn();
            } catch (e) {
                console.error(`[local-whisper] test hook: ${e.message}`);
            }
            return GLib.SOURCE_REMOVE;
        });
        GLib.Source.set_name_by_id(id, '[local-whisper] test click');
        this._timers.add(id);
        return id;
    }

    destroy() {
        this._destroyed = true;
        for (const id of this._timers)
            GLib.source_remove(id);
        this._timers.clear();
        this._export?.unexport();
        this._export = null;
        this._pointer = null;
    }
}
