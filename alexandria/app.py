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
from .picker import MODES, Picker  # noqa: E402

APP_ID = "dev.alexandria.Alexandria"
CSS_PATH = os.path.join(os.path.dirname(__file__), "style.css")


class Application(Adw.Application):
    def __init__(self, path, cwd_file, picker=None, focus=None):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.NON_UNIQUE)
        self.path = path
        self.cwd_file = cwd_file
        self.picker = picker
        self.focus = focus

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

        win = Window(self, self.path, self.cwd_file, self.picker, self.focus)
        win.present()


def main(argv=None):
    parser = argparse.ArgumentParser(prog="alexandria", description="A yazi-style GTK4 file manager")
    parser.add_argument("path", nargs="?", default=os.getcwd(), help="directory (or file) to open")
    parser.add_argument("--cwd-file", help="write the last directory to this file on exit")
    parser.add_argument(
        "--pick", choices=MODES,
        help="run as a file chooser and print the chosen path(s); in save mode PATH may name the file",
    )
    parser.add_argument("--chooser-file", help="with --pick: write chosen paths here, one per line, instead of stdout")
    parser.add_argument(
        "--filter", action="append", default=[], metavar="GLOB",
        help="with --pick: only show files matching GLOB (repeatable, F toggles)",
    )
    parser.add_argument("--title", default="", help="with --pick: window title")
    parser.add_argument("--accept-label", default="", help="with --pick: label of the confirm button")
    parser.add_argument(
        "--parent-window", default="", metavar="HANDLE",
        help="with --pick: attach to this window (portal handle, e.g. wayland:…)",
    )
    parser.add_argument("--version", action="version", version=__version__)
    args = parser.parse_args(argv)
    picker_only = (args.chooser_file, args.filter, args.title, args.accept_label, args.parent_window)
    if not args.pick and any(picker_only):
        parser.error("--chooser-file, --filter, --title, --accept-label and --parent-window need --pick")

    path = os.path.abspath(os.path.expanduser(args.path))
    focus = name = None
    if not os.path.isdir(path):
        parent, base = os.path.split(path)
        if os.path.exists(path):
            path, focus = parent, base
        elif args.pick == "save" and os.path.isdir(parent):
            path, name = parent, base
        else:
            path = os.path.expanduser("~")
    if args.pick == "save" and not name:
        name = focus or ""

    picker = None
    if args.pick:
        picker = Picker(
            args.pick, name, args.filter,
            window_title=args.title, accept_label=args.accept_label, parent_window=args.parent_window,
        )
    app = Application(path, args.cwd_file, picker, focus)
    status = app.run([sys.argv[0]])
    if picker is None:
        return status
    if picker.result is None:
        return 1  # cancelled
    out = "".join(p + "\n" for p in picker.result)
    if args.chooser_file:
        try:
            with open(args.chooser_file, "w") as f:
                f.write(out)
        except OSError as e:
            print(f"alexandria: {args.chooser_file}: {e.strerror}", file=sys.stderr)
            return 1
    else:
        sys.stdout.write(out)
    return 0
