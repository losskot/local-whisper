// What is focused now, in the shape of the `focus.get` result of the UI protocol (ARCHITECTURE 5):
// {"app_id","wm_class","pid","window_id","title","fullscreen"} or null. The overlay sends it with
// every click so the daemon knows the dictation target before the click can change anything.

export function focusInfo() {
    const win = global.display.focus_window;
    if (!win)
        return null;
    const pid = win.get_pid();
    return {
        app_id: win.get_gtk_application_id() || win.get_sandboxed_app_id() || '',
        wm_class: win.get_wm_class() || '',
        pid: pid > 0 ? pid : null,
        window_id: String(win.get_id()),
        title: win.get_title() || '',
        fullscreen: win.is_fullscreen(),
    };
}
