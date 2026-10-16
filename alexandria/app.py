"""Application entry point."""

import argparse
import os
import sys

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("GdkPixbuf", "2.0")

from gi.repository import Adw, Gdk, Gio, Gtk  # noqa: E402

from . import __version__  # noqa: E402

APP_ID = "dev.alexandria.Alexandria"
CSS_PATH = os.path.join(os.path.dirname(__file__), "style.css")


class Application(Adw.Application):
    def __init__(self, path, cwd_file):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.NON_UNIQUE)
        self.path = path
        self.cwd_file = cwd_file

    def do_startup(self):
        Adw.Application.do_startup(self)
        display = Gdk.Display.get_default()
        icons = os.path.join(os.path.dirname(os.path.dirname(__file__)), "data", "icons")
        if os.path.isdir(icons):
            Gtk.IconTheme.get_for_display(display).add_search_path(icons)
        Gtk.Window.set_default_icon_name(APP_ID)
        provider = Gtk.CssProvider()
        provider.load_from_path(CSS_PATH)
        Gtk.StyleContext.add_provider_for_display(
            Gdk.Display.get_default(), provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
        )

    def do_activate(self):
        from .window import Window

        win = Window(self, self.path, self.cwd_file)
        win.present()


def main(argv=None):
    parser = argparse.ArgumentParser(prog="alexandria", description="A yazi-style GTK4 file manager")
    parser.add_argument("path", nargs="?", default=os.getcwd(), help="directory (or file) to open")
    parser.add_argument("--cwd-file", help="write the last directory to this file on exit")
    parser.add_argument("--version", action="version", version=__version__)
    args = parser.parse_args(argv)

    path = os.path.abspath(os.path.expanduser(args.path))
    if not os.path.isdir(path):
        path = os.path.dirname(path) if os.path.exists(path) else os.path.expanduser("~")

    app = Application(path, args.cwd_file)
    return app.run([sys.argv[0]])
