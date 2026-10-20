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
    def __init__(self, places, cwd_file, picker=None, search=None):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.NON_UNIQUE)
        self.places = places
        self.cwd_file = cwd_file
        self.picker = picker
        self.search = search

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

        win = Window(self, self.places, self.cwd_file, self.picker, initial_search=self.search)
        win.present()


def place(path, select=False):
    """(directory, name to put the cursor on) for a command-line path, or None."""
    path = os.path.abspath(os.path.expanduser(path))
    if select and os.path.lexists(path) and path != "/":
        return os.path.split(path)
    if os.path.isdir(path):
        return path, None
    if os.path.lexists(path):
        return os.path.split(path)
    return None


def main(argv=None):
    parser = argparse.ArgumentParser(prog="alexandria", description="A yazi-style GTK4 file manager")
    parser.add_argument("paths", nargs="*", metavar="PATH", help="directories (or files) to open, one tab each")
    parser.add_argument(
        "--select", action="store_true",
        help="open each PATH's parent with the cursor on it, even for directories",
    )
    parser.add_argument("--search", metavar="QUERY", help="open with search query active in the directory")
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
    if args.pick and len(args.paths) > 1:
        parser.error("--pick takes one PATH")

    places = [p for p in (place(p, args.select) for p in args.paths or [os.getcwd()]) if p]
    name = None
    if args.pick == "save" and not places:
        parent, base = os.path.split(os.path.abspath(os.path.expanduser(args.paths[0])))
        if os.path.isdir(parent):
            places, name = [(parent, None)], base
    if not places:
        places = [(os.path.expanduser("~"), None)]
    if args.pick == "save" and name is None:
        name = places[0][1] or ""

    picker = None
    if args.pick:
        picker = Picker(
            args.pick, name, args.filter,
            window_title=args.title, accept_label=args.accept_label, parent_window=args.parent_window,
        )
    app = Application(places, args.cwd_file, picker, search=args.search)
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
