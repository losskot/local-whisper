"""Mock session services for the GTK3 fallback tests (run as a subprocess on a PRIVATE bus; it
refuses to start on any other bus address):

  org.kde.StatusNotifierWatcher   the host that a tray icon registers with (the role of the
                                  `ubuntu-appindicators` extension)
  org.freedesktop.Notifications   a notification server that only records

It also plays the panel: given a command on stdin it reads the registered item's properties,
fetches its dbusmenu layout or clicks a menu item, like a StatusNotifierHost does. Commands are
JSON lines `{"cmd": "item" | "layout" | "click" | "about", "id": N}` and every answer is one JSON
line `{"re": <cmd>, ...}`; unrequested events are `{"ev": "register" | "notify", ...}`.
"""

import json
import os
import re
import sys
import threading
import warnings

import gi

gi.require_version("Gio", "2.0")
from gi.repository import Gio, GLib  # noqa: E402

warnings.simplefilter("ignore")

WATCHER = """<node><interface name="org.kde.StatusNotifierWatcher">
  <method name="RegisterStatusNotifierItem"><arg type="s" direction="in"/></method>
  <method name="RegisterStatusNotifierHost"><arg type="s" direction="in"/></method>
  <property name="RegisteredStatusNotifierItems" type="as" access="read"/>
  <property name="IsStatusNotifierHostRegistered" type="b" access="read"/>
  <property name="ProtocolVersion" type="i" access="read"/>
  <signal name="StatusNotifierItemRegistered"><arg type="s"/></signal>
</interface></node>"""
NOTIFICATIONS = """<node><interface name="org.freedesktop.Notifications">
  <method name="Notify"><arg type="s" direction="in"/><arg type="u" direction="in"/><arg type="s" direction="in"/>
    <arg type="s" direction="in"/><arg type="s" direction="in"/><arg type="as" direction="in"/>
    <arg type="a{sv}" direction="in"/><arg type="i" direction="in"/><arg type="u" direction="out"/></method>
  <method name="GetCapabilities"><arg type="as" direction="out"/></method>
  <method name="CloseNotification"><arg type="u" direction="in"/></method>
  <method name="GetServerInformation"><arg type="s" direction="out"/><arg type="s" direction="out"/>
    <arg type="s" direction="out"/><arg type="s" direction="out"/></method>
</interface></node>"""

items = []                      # (bus name, object path) of the registered items
counter = [0]


def emit(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def watcher_call(conn, sender, path, iface, method, params, invocation):
    if method == "RegisterStatusNotifierItem":
        service = params.unpack()[0]
        items.append((sender, service))
        emit({"ev": "register", "sender": sender, "path": service})
    invocation.return_value(None)


def watcher_get(conn, sender, path, iface, name):
    return {"IsStatusNotifierHostRegistered": GLib.Variant("b", True), "ProtocolVersion": GLib.Variant("i", 0),
            "RegisteredStatusNotifierItems": GLib.Variant("as", [p for _s, p in items])}[name]


def notifications_call(conn, sender, path, iface, method, params, invocation):
    if method == "Notify":
        app, _replaces, _icon, summary, body = params.unpack()[:5]
        counter[0] += 1
        emit({"ev": "notify", "app": app, "summary": summary, "body": body})
        invocation.return_value(GLib.Variant("(u)", (counter[0],)))
    elif method == "GetCapabilities":
        invocation.return_value(GLib.Variant("(as)", (["body", "body-markup"],)))
    elif method == "GetServerInformation":
        invocation.return_value(GLib.Variant("(ssss)", ("mock", "test", "1", "1.2")))
    else:
        invocation.return_value(None)


def proxy(name, path, iface):
    return Gio.DBusProxy.new_for_bus_sync(Gio.BusType.SESSION, Gio.DBusProxyFlags.NONE, None, name, path, iface, None)


def node(layout):
    ident, props, children = layout
    return {"id": ident, "label": props.get("label"), "enabled": props.get("enabled", True),
            "visible": props.get("visible", True), "type": props.get("type", "standard"),
            "toggle_type": props.get("toggle-type", ""), "toggle_state": props.get("toggle-state", -1),
            "children_display": props.get("children-display", ""), "children": [node(c) for c in children]}


def handle(command):
    cmd = command.get("cmd")
    if not items:
        emit({"re": cmd, "error": "no item registered"})
        return
    name, path = items[-1]
    sni = proxy(name, path, "org.kde.StatusNotifierItem")
    prop = lambda key: (sni.get_cached_property(key).unpack() if sni.get_cached_property(key) is not None else None)  # noqa: E731
    menu_path = prop("Menu")
    if cmd == "item":
        emit({"re": cmd, "bus_name": name, "path": path, **{k: prop(k) for k in
              ("Id", "Title", "Category", "Status", "IconName", "IconThemePath", "Menu")}})
        return
    menu = proxy(name, menu_path, "com.canonical.dbusmenu")
    if cmd == "layout":
        revision, layout = menu.call_sync("GetLayout", GLib.Variant("(iias)", (0, -1, [])),
                                          Gio.DBusCallFlags.NONE, 3000, None).unpack()
        emit({"re": cmd, "revision": revision, "layout": node(layout)})
    elif cmd == "click":
        menu.call_sync("Event", GLib.Variant("(isvu)", (int(command["id"]), "clicked", GLib.Variant("i", 0), 0)),
                       Gio.DBusCallFlags.NONE, 3000, None)
        emit({"re": cmd, "id": command["id"]})
    elif cmd == "about":
        shown = menu.call_sync("AboutToShow", GLib.Variant("(i)", (0,)), Gio.DBusCallFlags.NONE, 3000, None).unpack()
        emit({"re": cmd, "need_update": shown[0]})


def on_line(line):
    try:
        handle(json.loads(line))
    except Exception as exc:                        # a failing probe is an answer, not a crash
        emit({"re": "error", "error": f"{exc.__class__.__name__}: {exc}"})
    return False


def read_stdin(loop):
    for line in sys.stdin:
        GLib.idle_add(on_line, line)
    GLib.idle_add(loop.quit)


def main():
    address = os.environ.get("DBUS_SESSION_BUS_ADDRESS", "")
    if not re.match(r"unix:path=(/tmp/|/var/tmp/)", address):
        sys.exit(f"refusing to run on a bus that is not a private one under /tmp: {address!r}")
    loop = GLib.MainLoop()
    watcher, notes = Gio.DBusNodeInfo.new_for_xml(WATCHER), Gio.DBusNodeInfo.new_for_xml(NOTIFICATIONS)

    owned = []

    def watcher_up(conn, _name):
        conn.register_object("/StatusNotifierWatcher", watcher.interfaces[0], watcher_call, watcher_get, None)

    def notifications_up(conn, _name):
        conn.register_object("/org/freedesktop/Notifications", notes.interfaces[0], notifications_call, None, None)

    def acquired(_conn, name):
        owned.append(name)
        if len(owned) == 2:
            emit({"ev": "ready"})

    Gio.bus_own_name(Gio.BusType.SESSION, "org.kde.StatusNotifierWatcher", Gio.BusNameOwnerFlags.NONE,
                     watcher_up, acquired, None)
    Gio.bus_own_name(Gio.BusType.SESSION, "org.freedesktop.Notifications", Gio.BusNameOwnerFlags.NONE,
                     notifications_up, acquired, None)
    threading.Thread(target=read_stdin, args=(loop,), daemon=True).start()
    loop.run()


if __name__ == "__main__":
    main()
