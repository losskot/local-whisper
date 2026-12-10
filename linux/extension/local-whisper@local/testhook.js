// Test-only D-Bus object, exported only when the shell was started with LW_TEST=1 (the nested
// session of tests/nested; never set in a real session). It lets a test
//   * read what the extension shows (`State`: JSON of the overlay, the panel button and the menu
//     in stage pixels), and
//   * click at a stage position with the extension's own virtual pointer (`Click`), so the real
//     event path (pointer motion, press, release, picking, signals) is what runs.
//
//   gdbus call --address <private bus> --dest org.gnome.Shell --object-path /org/localwhisper/Test \
//        --method org.localwhisper.Test.Click 640 40
//
// The shell owns org.gnome.Shell on its bus, so an object exported on its connection is reached
// through that name.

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
  <method name="State">
    <arg type="s" direction="out" name="json"/>
  </method>
</interface>
</node>`;

// The first motion of a fresh virtual pointer only gives the stage a pointer position; a press that
// follows too soon is lost, so the motion is repeated and the press waits for it to be processed.
const MOVE_TO_PRESS_MS = 120;
const PRESS_TO_RELEASE_MS = 60;

export class TestHook {
    /** @param {() => object} describe  what `State` returns, as a plain object */
    constructor(describe) {
        this._describe = describe;
        this._pointer = null;
        this._timers = new Set();
        this._export = Gio.DBusExportedObject.wrapJSObject(XML, this);
        this._export.export(Gio.DBus.session, OBJECT_PATH);
    }

    State() {
        return JSON.stringify(this._describe());
    }

    Click(x, y) {
        if (!this._pointer) {
            const seat = global.stage.context.get_backend().get_default_seat();
            this._pointer = seat.create_virtual_device(Clutter.InputDeviceType.POINTER_DEVICE);
        }
        const pointer = this._pointer;
        const now = () => GLib.get_monotonic_time();
        pointer.notify_absolute_motion(now(), x, y);
        this._later(MOVE_TO_PRESS_MS / 2, () => pointer.notify_absolute_motion(now(), x, y));
        this._later(MOVE_TO_PRESS_MS, () => {
            pointer.notify_button(now(), Clutter.BUTTON_PRIMARY, Clutter.ButtonState.PRESSED);
            this._later(PRESS_TO_RELEASE_MS, () =>
                pointer.notify_button(now(), Clutter.BUTTON_PRIMARY, Clutter.ButtonState.RELEASED));
        });
        return true;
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
    }

    destroy() {
        for (const id of this._timers)
            GLib.source_remove(id);
        this._timers.clear();
        this._export?.unexport();
        this._export = null;
        this._pointer = null;
    }
}
