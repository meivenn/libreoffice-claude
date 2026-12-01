#!/usr/bin/env python3
"""The Claude chat window: a small GTK window around a WebKit view of the
chat page served by the extension (chatserver.py).

Usage: window.py <url> [title] [icon]
Single instance: launching again just loads the new URL and raises the window.
Falls back to Chrome/Chromium app mode if WebKitGTK isn't available."""

import os
import shutil
import subprocess
import sys


def fallback(url: str) -> None:
    for exe in ("google-chrome-stable", "google-chrome", "chromium", "brave"):
        path = shutil.which(exe)
        if path:
            subprocess.Popen([path, f"--app={url}", "--window-size=480,820"],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return
    import webbrowser
    webbrowser.open(url)


def main() -> None:
    url = sys.argv[1]
    title = sys.argv[2] if len(sys.argv) > 2 else "Claude"
    icon = sys.argv[3] if len(sys.argv) > 3 else ""
    try:
        import gi
        gi.require_version("Gtk", "3.0")
        gi.require_version("WebKit2", "4.1")
        from gi.repository import GLib
        GLib.set_prgname("claude-libreoffice")  # Wayland app id / window class
        GLib.set_application_name(title)
        from gi.repository import Gio, Gtk, WebKit2
    except (ImportError, ValueError):
        fallback(url)
        return

    try:  # follow the desktop's dark preference
        scheme = subprocess.run(["gsettings", "get", "org.gnome.desktop.interface", "color-scheme"],
                                capture_output=True, text=True, timeout=2).stdout
        if "dark" in scheme:
            Gtk.Settings.get_default().set_property("gtk-application-prefer-dark-theme", True)
    except Exception:
        pass

    app = Gtk.Application(application_id="io.github.meivenn.claudelo.chat",
                          flags=Gio.ApplicationFlags.HANDLES_COMMAND_LINE)
    state = {"win": None, "view": None, "url": None}

    def build():
        win = Gtk.ApplicationWindow(application=app, title=title)
        win.set_default_size(480, 820)
        if icon and os.path.isfile(icon):
            try:
                win.set_icon_from_file(icon)
            except Exception:
                pass
        ctx = WebKit2.WebContext.new_ephemeral()
        view = WebKit2.WebView.new_with_context(ctx)
        s = view.get_settings()
        s.set_enable_developer_extras(False)
        s.set_enable_write_console_messages_to_stdout(True)

        def policy(v, decision, kind):
            # links in answers open in the normal browser, not in the chat window
            if kind == WebKit2.PolicyDecisionType.NAVIGATION_ACTION:
                req = decision.get_navigation_action().get_request()
                uri = req.get_uri()
                if state["url"] and not uri.startswith(state["url"].split("?")[0]):
                    decision.ignore()
                    Gtk.show_uri_on_window(win, uri, Gtk.get_current_event_time())
                    return True
            elif kind == WebKit2.PolicyDecisionType.NEW_WINDOW_ACTION:
                uri = decision.get_navigation_action().get_request().get_uri()
                decision.ignore()
                Gtk.show_uri_on_window(win, uri, Gtk.get_current_event_time())
                return True
            return False

        view.connect("decide-policy", policy)
        win.add(view)
        win.show_all()
        state["win"], state["view"] = win, view

    def on_command_line(app_, cmdline):
        args = cmdline.get_arguments()
        new_url = args[1] if len(args) > 1 else url
        if state["win"] is None:
            build()
        if new_url != state["url"]:
            state["url"] = new_url
            state["view"].load_uri(new_url)
        state["win"].present()
        return 0

    app.connect("command-line", on_command_line)
    app.run(sys.argv)


if __name__ == "__main__":
    main()
