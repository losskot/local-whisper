// Client of the daemon's UI socket (ARCHITECTURE 5, protocol 1): newline-delimited JSON over a
// Unix stream socket, `Gio.SocketClient` plus `Gio.DataInputStream.read_line_async`. Nothing in
// here blocks the compositor: connect, read and write are asynchronous, the only timers are one
// reconnect timer (while there is no connection) and one timeout per request in flight, and
// `stop()` removes every source and closes the socket.
//
// Wire format (see localwhisper/uiserver.py):
//   client -> daemon   {"t":"hello","client":"shell","proto":1,"caps":[...]}      first line
//                      {"t":"req","id":N,"method":"menu.open","params":{...}}
//                      {"t":"res","id":N,"ok":true,"result":...}                   answer to a daemon request
//   daemon -> client   {"t":"hello","proto":1,"daemon":"..."} then the snapshots, and
//                      {"t":"overlay"|"state"|"menu"|"notify", ...}                 events
//                      {"t":"req","id":N,"method":"focus.get","params":{...}}      requests (clipboard.set, ...)
//                      {"t":"res","id":N,"ok":true|false,...}                       answer to a client request
//
// Requests from the daemon are served by handlers registered with `registerRequest(method, cap,
// fn)`; `fn(params)` returns the result or a Promise of it, and a throw becomes an error answer.
// The capabilities announced in the hello are `baseCaps` plus the `cap` of every registered
// handler, so the daemon never sends a request nobody serves.

import Gio from 'gi://Gio';
import GLib from 'gi://GLib';

export const PROTO = 1;
export const RECONNECT_MS = 2000;
export const REQUEST_TIMEOUT_MS = 2000;
const MAX_LINE = 1 << 20;           // bytes; the daemon's limit in both directions
const MAX_QUEUE = 1000;             // unwritten messages before the connection is given up

const encoder = new TextEncoder();

function nameSource(id, name) {
    GLib.Source.set_name_by_id(id, `[local-whisper] ${name}`);
    return id;
}

export class UiClient {
    /**
     * @param {object} options
     * @param {() => string} options.socketPath    where the daemon listens (resolved on every attempt)
     * @param {string[]} options.baseCaps          capabilities of the hello besides those of the handlers
     * @param {(msg: object) => void} options.onEvent       a daemon event (overlay, state, menu, notify, ...)
     * @param {(up: boolean) => void} options.onConnection  the handshake finished (true) or the connection ended (false)
     * @param {string} [options.kind]              `client` field of the hello
     */
    constructor({socketPath, baseCaps, onEvent, onConnection, kind = 'shell'}) {
        this._socketPath = socketPath;
        this._baseCaps = [...baseCaps];
        this._onEvent = onEvent;
        this._onConnection = onConnection;
        this._kind = kind;
        this._handlers = new Map();         // method -> {cap, fn}
        this._session = null;
        this._timer = 0;
        this._stopped = true;
        this._nextId = 0;
        this._lastNote = '';
        this.daemon = '';                   // version string from the daemon's hello
        this.hellos = 0;                    // handshakes completed since start()
    }

    get connected() {
        return !!this._session?.handshaken;
    }

    caps() {
        const caps = new Set(this._baseCaps);
        for (const {cap} of this._handlers.values())
            caps.add(cap);
        return [...caps];
    }

    /** Serve daemon requests of `method`; announces `cap` in the hello (takes effect on the next connection). */
    registerRequest(method, cap, fn) {
        this._handlers.set(method, {cap, fn});
    }

    start() {
        if (!this._stopped)
            return;
        this._stopped = false;
        this._connect();
    }

    stop() {
        this._stopped = true;
        if (this._timer) {
            GLib.source_remove(this._timer);
            this._timer = 0;
        }
        const session = this._session;
        if (session)
            this._end(session, 'stopped');
    }

    /** Fire and forget; false when there is no live connection. */
    send(message) {
        const session = this._session;
        if (!session || !session.conn || session.dead)
            return false;
        let line;
        try {
            line = `${JSON.stringify(message)}\n`;
        } catch (e) {
            console.error(`[local-whisper] cannot encode a message: ${e.message}`);
            return false;
        }
        if (session.queue.length >= MAX_QUEUE) {
            this._end(session, 'the daemon does not read');
            return false;
        }
        session.queue.push(line);
        this._pump(session);
        return true;
    }

    /** Ask the daemon; resolves with the result, rejects on an error answer, on a timeout or when the connection ends. */
    request(method, params = {}, timeoutMs = REQUEST_TIMEOUT_MS) {
        return new Promise((resolve, reject) => {
            const session = this._session;
            if (!session?.handshaken) {
                reject(new Error(`${method}: not connected`));
                return;
            }
            const id = ++this._nextId;
            const entry = {resolve, reject, timer: 0};
            entry.timer = nameSource(GLib.timeout_add(GLib.PRIORITY_DEFAULT, timeoutMs, () => {
                entry.timer = 0;
                session.pending.delete(id);
                reject(new Error(`${method}: no answer within ${timeoutMs} ms`));
                return GLib.SOURCE_REMOVE;
            }), `request ${method}`);
            session.pending.set(id, entry);
            if (!this.send({t: 'req', id, method, params}))
                this._settle(session, id, null, new Error(`${method}: could not write`));
        });
    }

    // ------------------------------------------------------------ connection

    _note(text) {
        if (text !== this._lastNote) {      // the 2 s retry loop must not fill the journal
            this._lastNote = text;
            console.log(`[local-whisper] ${text}`);
        }
    }

    _connect() {
        if (this._stopped || this._session)
            return;
        const session = {
            dead: false, cancellable: new Gio.Cancellable(), conn: null, input: null, output: null,
            queue: [], writing: false, handshaken: false, pending: new Map(),
        };
        this._session = session;
        let path;
        try {
            path = this._socketPath();
            const address = Gio.UnixSocketAddress.new(path);
            new Gio.SocketClient({enable_proxy: false}).connect_async(address, session.cancellable, (client, res) => {
                this._connected(session, path, client, res);
            });
        } catch (e) {
            this._end(session, `cannot connect (${e.message})`);
        }
    }

    _connected(session, path, client, res) {
        let conn;
        try {
            conn = client.connect_finish(res);
        } catch (e) {
            this._end(session, `no daemon at ${path} (${e.message})`);
            return;
        }
        if (session.dead) {                 // stop() or a failure came first
            try {
                conn.get_socket().close();
            } catch (e) {
                // already closed
            }
            return;
        }
        session.conn = conn;
        session.input = new Gio.DataInputStream({base_stream: conn.get_input_stream(), close_base_stream: false});
        session.output = conn.get_output_stream();
        this._note(`connected to ${path}`);
        this.send({t: 'hello', client: this._kind, proto: PROTO, caps: this.caps()});
        this._read(session);
    }

    _end(session, reason) {
        if (session.dead)
            return;
        session.dead = true;
        session.cancellable.cancel();
        if (session.conn) {
            try {
                session.conn.get_socket().close();
            } catch (e) {
                // already closed
            }
        }
        if (this._session === session)
            this._session = null;
        for (const id of [...session.pending.keys()])
            this._settle(session, id, null, new Error(`${reason}`));
        this._note(`${session.handshaken ? 'connection ended' : 'not connected'}: ${reason}`);
        if (session.handshaken) {
            session.handshaken = false;
            this._safely(() => this._onConnection(false));
        }
        this._scheduleReconnect();
    }

    _scheduleReconnect() {
        if (this._stopped || this._timer)
            return;
        this._timer = nameSource(GLib.timeout_add(GLib.PRIORITY_DEFAULT, RECONNECT_MS, () => {
            this._timer = 0;
            this._connect();
            return GLib.SOURCE_REMOVE;
        }), 'reconnect');
    }

    _safely(fn) {
        try {
            fn();
        } catch (e) {
            console.error(`[local-whisper] ${e.message}\n${e.stack ?? ''}`);
        }
    }

    // ------------------------------------------------------------ reading

    _read(session) {
        session.input.read_line_async(GLib.PRIORITY_DEFAULT, session.cancellable, (stream, res) => {
            if (session.dead)
                return;
            let line;
            try {
                [line] = stream.read_line_finish_utf8(res);
            } catch (e) {
                this._end(session, `read failed (${e.message})`);
                return;
            }
            if (line === null) {
                this._end(session, 'closed by the daemon');
                return;
            }
            if (line.length > MAX_LINE) {
                this._end(session, 'a line over the 1 MiB limit');
                return;
            }
            this._safely(() => this._handleLine(session, line));
            this._read(session);
        });
    }

    _handleLine(session, line) {
        if (!line.trim())
            return;
        let msg;
        try {
            msg = JSON.parse(line);
        } catch (e) {
            console.error('[local-whisper] a line from the daemon is not JSON - ignored');
            return;
        }
        if (msg === null || typeof msg !== 'object' || Array.isArray(msg))
            return;
        switch (msg.t) {
        case 'hello':
            if (session.handshaken)
                return;
            session.handshaken = true;
            this.daemon = String(msg.daemon ?? '');
            this.hellos++;
            this._note(`handshake done, daemon ${this.daemon || '?'}, protocol ${msg.proto}`);
            this._onConnection(true);
            break;
        case 'res':
            this._settle(session, msg.id, msg);
            break;
        case 'req':
            this._serve(session, msg);
            break;
        default:
            this._onEvent(msg);
        }
    }

    _settle(session, id, answer, error = null) {
        const entry = session.pending.get(id);
        if (!entry)
            return;                         // a late answer to a request that timed out
        session.pending.delete(id);
        if (entry.timer) {
            GLib.source_remove(entry.timer);
            entry.timer = 0;
        }
        if (error)
            entry.reject(error);
        else if (answer.ok === true)
            entry.resolve(answer.result);
        else
            entry.reject(new Error(String(answer.error ?? 'request failed')));
    }

    // ------------------------------------------------------------ requests from the daemon

    _serve(session, msg) {
        const id = msg.id;
        if (!Number.isInteger(id))
            return;
        const reply = (ok, body) => {
            if (session.dead)
                return;
            this.send(ok ? {t: 'res', id, ok: true, result: body ?? null} : {t: 'res', id, ok: false, error: String(body)});
        };
        const entry = typeof msg.method === 'string' ? this._handlers.get(msg.method) : undefined;
        if (!entry) {
            reply(false, `unknown method ${msg.method}`);
            return;
        }
        const params = msg.params !== null && typeof msg.params === 'object' ? msg.params : {};
        Promise.resolve().then(() => entry.fn(params)).then(
            result => reply(true, result),
            e => {
                console.error(`[local-whisper] ${msg.method} failed: ${e?.message ?? e}`);
                reply(false, e?.message ?? e);
            });
    }

    // ------------------------------------------------------------ writing

    _pump(session) {
        if (session.writing || session.dead || !session.queue.length)
            return;
        session.writing = true;
        const bytes = encoder.encode(session.queue.shift());
        session.output.write_all_async(bytes, GLib.PRIORITY_DEFAULT, session.cancellable, (stream, res) => {
            session.writing = false;
            if (session.dead)
                return;
            try {
                stream.write_all_finish(res);
            } catch (e) {
                this._end(session, `write failed (${e.message})`);
                return;
            }
            this._pump(session);
        });
    }
}
