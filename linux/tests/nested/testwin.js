// Gtk4 test window for the nested session (ARCHITECTURE 9.3).
//
//   gjs -m testwin.js LOGFILE
//
// A window with one Entry. Every key press and release the window sees and every change of the
// entry text is appended to LOGFILE, one line each:
//   READY
//   KEY press   keyval=0xffe4 keycode=105 state=0x0
//   KEY release keyval=0xffe4 keycode=105 state=0x4
//   TEXT 'hello'
//   FOCUS in | FOCUS out
// This is how key injection (rdinject.py) and clipboard paste are verified.
import Gtk from 'gi://Gtk?version=4.0';
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';

const logPath = ARGV[0];
if (!logPath) {
    printerr('usage: gjs -m testwin.js LOGFILE');
    imports.system.exit(2);
}

const logStream = Gio.File.new_for_path(logPath).append_to(Gio.FileCreateFlags.NONE, null);
const encoder = new TextEncoder();

function log(line) {
    logStream.write_all(encoder.encode(`${line}\n`), null);
    logStream.flush(null);
}

const hex = n => `0x${n.toString(16)}`;

const app = new Gtk.Application({
    application_id: 'test.localwhisper.TestWin',
    flags: Gio.ApplicationFlags.NON_UNIQUE,
});

app.connect('activate', () => {
    const win = new Gtk.ApplicationWindow({
        application: app,
        title: 'lw-testwin',
        default_width: 480,
        default_height: 120,
    });
    const entry = new Gtk.Entry({hexpand: true, vexpand: true, margin_top: 16, margin_bottom: 16, margin_start: 16, margin_end: 16});
    win.set_child(entry);

    const keys = new Gtk.EventControllerKey({propagation_phase: Gtk.PropagationPhase.CAPTURE});
    keys.connect('key-pressed', (_c, keyval, keycode, state) => {
        log(`KEY press keyval=${hex(keyval)} keycode=${keycode} state=${hex(state)}`);
        return false;
    });
    keys.connect('key-released', (_c, keyval, keycode, state) => {
        log(`KEY release keyval=${hex(keyval)} keycode=${keycode} state=${hex(state)}`);
    });
    win.add_controller(keys);

    entry.connect('notify::text', () => log(`TEXT ${JSON.stringify(entry.get_text())}`));
    win.connect('notify::is-active', () => log(`FOCUS ${win.is_active ? 'in' : 'out'}`));
    win.connect('map', () => GLib.idle_add(GLib.PRIORITY_DEFAULT_IDLE, () => {
        entry.grab_focus();
        log('READY');
        return GLib.SOURCE_REMOVE;
    }));
    win.present();
});

app.run([]);
