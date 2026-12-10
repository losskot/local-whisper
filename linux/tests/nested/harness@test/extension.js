// Test-only extension for the nested headless GNOME Shell (ARCHITECTURE 9.3).
//
// Shell 50 has no --unsafe-mode flag; org.gnome.Shell.Eval and the Screenshot D-Bus API need
// global.context.unsafe_mode, which this extension switches on while it is enabled. It also
// exposes the shell's `Main` module as globalThis.lwHarness.Main so that code sent through
// Eval can reach the UI (Main.overview, Main.layoutManager, Main.panel, ...).
import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';

export default class HarnessExtension extends Extension {
    enable() {
        global.context.unsafe_mode = true;
        globalThis.lwHarness = {Main};
    }

    disable() {
        global.context.unsafe_mode = false;
        delete globalThis.lwHarness;
    }
}
