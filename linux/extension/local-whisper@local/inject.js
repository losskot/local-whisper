// The insertion primitives of the daemon's `shell` backend (ARCHITECTURE 3.3 and 5): what the daemon
// asks of the Shell because only the compositor can do it on Wayland.
//
//   clipboard.set  {"text", "primary"}        -> true          CLIPBOARD (and PRIMARY when `primary`)
//   keys.send      {"codes":[29,47],"delay_ms":10} -> true     evdev codes, pressed in order, released in reverse
//   text.type      {"text"}                   -> {"typed": n}  one key symbol per character
//
// Keys go through one virtual keyboard of the Shell's seat (`seat.create_virtual_device`). `keys.send`
// uses `notify_key` with the evdev code, which is what a physical key sends, so the chord is the same
// under every layout (SPEC 8.2). `text.type` uses `notify_keyval` with the key symbol of each character
// (`Clutter.unicode_to_keysym`).
//
// The keyboard is created when the extension is enabled, not at the first key: a Wayland client binds
// `wl_keyboard` only once the seat has a keyboard, and a key sent in the same instant as the device is
// created is lost (a headless session has no other keyboard; a real one already has).
//
// What `text.type` can and cannot do: mutter looks the key symbol up in the keymap of the ACTIVE layout
// and drops it, without any report, when it is not there. Latin text under `us` is typed; Cyrillic
// under `us` is dropped (verified in the nested session, tests/nested/test_extension_inject.py), and so
// is Latin under `ua`. `typed` is the number of characters sent, because nothing in the Shell API says
// which of them the layout had; a character beyond Latin-1 is logged so the loss is not silent.
// The daemon (insert.py) does not rely on it for non-ASCII text: in `type` mode such a text goes
// through clipboard.set and keys.send, and `text.type` is only asked for ASCII.
//
// Nothing here blocks the compositor: a sequence is a chain of promises with a short GLib timer between
// events, sequences run one after the other, and a failure rejects the promise (the client turns that
// into an error answer) after every key still held has been released. destroy() cancels the timers,
// releases held keys and drops the virtual keyboard.

import Clutter from 'gi://Clutter';
import GLib from 'gi://GLib';
import St from 'gi://St';

export const KEY_MAX = 0x2ff;                   // linux/input-event-codes.h
export const MAX_CHORD = 8;                     // keys in one keys.send
export const DEFAULT_KEY_DELAY_MS = 10;         // between two events of a chord (the daemon sends the same)
export const MAX_KEY_DELAY_MS = 200;
export const TYPE_TICK_MS = 4;                  // between two typed characters
export const READBACK_TIMEOUT_MS = 1000;        // the clipboard read-back after clipboard.set

const KEYVAL_TAB = 0xff09;
const KEYVAL_RETURN = 0xff0d;

/** Key symbol that types `ch` (one code point), or 0 when it cannot be typed (control characters). */
export function keyvalFor(ch) {
    if (ch === '\n')
        return KEYVAL_RETURN;
    if (ch === '\t')
        return KEYVAL_TAB;
    const cp = ch.codePointAt(0);
    if (cp < 0x20 || (cp >= 0x7f && cp < 0xa0))
        return 0;
    return Clutter.unicode_to_keysym(cp) >>> 0;
}

function checkedCodes(value) {
    if (!Array.isArray(value) || value.length === 0 || value.length > MAX_CHORD)
        throw new Error(`keys.send: codes must be a list of 1 to ${MAX_CHORD} key codes`);
    for (const code of value) {
        if (!Number.isInteger(code) || code < 1 || code > KEY_MAX)
            throw new Error(`keys.send: ${JSON.stringify(code)} is not an evdev key code (1 to ${KEY_MAX})`);
    }
    return [...value];
}

function checkedDelay(value) {
    if (value === undefined || value === null)
        return DEFAULT_KEY_DELAY_MS;
    if (typeof value !== 'number' || !Number.isFinite(value) || value < 0)
        throw new Error('keys.send: delay_ms must be a number of milliseconds');
    return Math.min(Math.round(value), MAX_KEY_DELAY_MS);
}

export class Injector {
    constructor() {
        this._keyboard = null;
        this._down = [];                        // evdev codes held by notify_key and not yet released, in press order
        this._timers = new Set();               // {id, reject}: one per pending sleep or read-back
        this._tail = Promise.resolve();         // the last queued key sequence
        this._destroyed = false;
    }

    /** Create the virtual keyboard now; a failure is logged and retried at the first key request. */
    warm() {
        try {
            this._device();
        } catch (e) {
            console.error(`[local-whisper] virtual keyboard: ${e.message}`);
        }
    }

    // ------------------------------------------------------------ clipboard

    /** Set CLIPBOARD (and PRIMARY) and resolve `true` once CLIPBOARD reads back as `text`. */
    setClipboard(params) {
        this._alive();
        const text = params.text;
        if (typeof text !== 'string')
            throw new Error('clipboard.set: text must be a string');
        const clipboard = St.Clipboard.get_default();
        clipboard.set_text(St.ClipboardType.CLIPBOARD, text);
        if (params.primary) {
            try {
                clipboard.set_text(St.ClipboardType.PRIMARY, text);
            } catch (e) {
                console.error(`[local-whisper] clipboard.set: PRIMARY not set: ${e.message}`);
            }
        }
        return this._readBack(clipboard, text);
    }

    _readBack(clipboard, text) {
        return new Promise((resolve, reject) => {
            const entry = this._track(reject, READBACK_TIMEOUT_MS, () =>
                reject(new Error(`clipboard.set: no read-back within ${READBACK_TIMEOUT_MS} ms`)));
            clipboard.get_text(St.ClipboardType.CLIPBOARD, (_clipboard, got) => {
                if (!this._timers.has(entry))
                    return;                     // timed out or destroyed first
                this._untrack(entry);
                if ((got ?? '') === text)
                    resolve(true);
                else
                    reject(new Error('clipboard.set: the clipboard does not hold the text that was set'));
            });
        });
    }

    // ------------------------------------------------------------ keys

    /** Press `codes` in order, release them in reverse, `delay_ms` between two events. */
    sendKeys(params) {
        this._alive();
        const codes = checkedCodes(params.codes);
        const delay = checkedDelay(params.delay_ms);
        return this._sequence(async () => {
            try {
                for (let i = 0; i < codes.length; i++) {
                    if (i > 0 && delay > 0)
                        await this._sleep(delay);
                    this._press(codes[i]);
                }
                for (let i = codes.length - 1; i >= 0; i--) {
                    if (delay > 0)
                        await this._sleep(delay);
                    this._release(codes[i]);
                }
            } finally {
                this._releaseAll();
            }
            return true;
        });
    }

    /** Type `text`, one key symbol per code point. Resolves `{typed}`: the characters that were sent;
     *  control characters other than Tab and Return are not typed. */
    typeText(params) {
        this._alive();
        const text = params.text;
        if (typeof text !== 'string')
            throw new Error('text.type: text must be a string');
        return this._sequence(async () => {
            let typed = 0, beyondLatin1 = 0;
            for (const ch of text) {
                const keyval = keyvalFor(ch);
                if (!keyval)
                    continue;
                if (ch.codePointAt(0) > 0xff)
                    beyondLatin1++;
                if (typed > 0)
                    await this._sleep(TYPE_TICK_MS);
                const keyboard = this._device();
                keyboard.notify_keyval(GLib.get_monotonic_time(), keyval, Clutter.KeyState.PRESSED);
                keyboard.notify_keyval(GLib.get_monotonic_time(), keyval, Clutter.KeyState.RELEASED);
                typed++;
            }
            if (beyondLatin1 > 0)
                console.log(`[local-whisper] text.type: ${beyondLatin1} of ${typed} characters are beyond Latin-1; mutter drops the ones the active layout does not have`);
            return {typed};
        });
    }

    // ------------------------------------------------------------ internals

    _alive() {
        if (this._destroyed)
            throw new Error('the extension is disabled');
    }

    /** Run `job` after every earlier sequence finished; one failing sequence does not stop the next. */
    _sequence(job) {
        const run = this._tail.then(() => {
            this._alive();
            return job();
        });
        this._tail = run.catch(() => {});
        return run;
    }

    _device() {
        this._alive();
        if (!this._keyboard) {
            const seat = global.stage.context.get_backend().get_default_seat();
            this._keyboard = seat.create_virtual_device(Clutter.InputDeviceType.KEYBOARD_DEVICE);
            if (!this._keyboard)
                throw new Error('the compositor did not create a virtual keyboard');
        }
        return this._keyboard;
    }

    _press(code) {
        this._device().notify_key(GLib.get_monotonic_time(), code, Clutter.KeyState.PRESSED);
        this._down.push(code);
    }

    _release(code) {
        const at = this._down.lastIndexOf(code);
        if (at >= 0)
            this._down.splice(at, 1);
        this._device().notify_key(GLib.get_monotonic_time(), code, Clutter.KeyState.RELEASED);
    }

    /** Release what is still held, newest first; never throws (it runs while an error propagates). */
    _releaseAll() {
        while (this._down.length) {
            const code = this._down.pop();
            try {
                this._keyboard?.notify_key(GLib.get_monotonic_time(), code, Clutter.KeyState.RELEASED);
            } catch (e) {
                console.error(`[local-whisper] releasing key ${code}: ${e.message}`);
            }
        }
    }

    _sleep(ms) {
        return new Promise((resolve, reject) => {
            if (this._destroyed) {
                reject(new Error('the extension is disabled'));
                return;
            }
            this._track(reject, ms, resolve);
        });
    }

    /** One GLib timer that runs `fn` and is cancelled by destroy(), which rejects the promise with `reject`. */
    _track(reject, ms, fn) {
        const entry = {id: 0, reject};
        entry.id = GLib.timeout_add(GLib.PRIORITY_DEFAULT, Math.max(1, ms), () => {
            this._timers.delete(entry);
            try {
                fn();
            } catch (e) {
                console.error(`[local-whisper] ${e.message}`);
            }
            return GLib.SOURCE_REMOVE;
        });
        GLib.Source.set_name_by_id(entry.id, '[local-whisper] inject');
        this._timers.add(entry);
        return entry;
    }

    _untrack(entry) {
        if (this._timers.delete(entry))
            GLib.source_remove(entry.id);
    }

    /** disable(): cancel every timer (their promises reject), release held keys, drop the keyboard. */
    destroy() {
        this._destroyed = true;
        const timers = [...this._timers];
        this._timers.clear();
        for (const entry of timers) {
            GLib.source_remove(entry.id);
            entry.reject(new Error('the extension is disabled'));
        }
        this._releaseAll();
        const keyboard = this._keyboard;
        this._keyboard = null;
        if (keyboard) {
            try {
                keyboard.run_dispose();
            } catch (e) {
                console.error(`[local-whisper] releasing the virtual keyboard: ${e.message}`);
            }
        }
    }
}
