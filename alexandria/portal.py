"""xdg-desktop-portal FileChooser backend: answers file dialogs (Chrome, Firefox,
Flatpak apps…) by running `alexandria --pick` and returning what was picked.

Owns org.freedesktop.impl.portal.desktop.alexandria on the session bus. See
data/portal/ for the files that register it with xdg-desktop-portal.
"""

import fnmatch
import os
import shlex
import sys

from gi.repository import Gio, GLib

BUS_NAME = "org.freedesktop.impl.portal.desktop.alexandria"
OBJECT_PATH = "/org/freedesktop/portal/desktop"

RESPONSE_OK, RESPONSE_CANCELLED, RESPONSE_OTHER = 0, 1, 2

_METHOD_ARGS = """
      <arg type="o" name="handle" direction="in"/>
      <arg type="s" name="app_id" direction="in"/>
      <arg type="s" name="parent_window" direction="in"/>
      <arg type="s" name="title" direction="in"/>
      <arg type="a{sv}" name="options" direction="in"/>
      <arg type="u" name="response" direction="out"/>
      <arg type="a{sv}" name="results" direction="out"/>
"""
INTROSPECTION = Gio.DBusNodeInfo.new_for_xml(f"""
<node>
  <interface name="org.freedesktop.impl.portal.FileChooser">
    <method name="OpenFile">{_METHOD_ARGS}</method>
    <method name="SaveFile">{_METHOD_ARGS}</method>
    <method name="SaveFiles">{_METHOD_ARGS}</method>
  </interface>
  <interface name="org.freedesktop.impl.portal.Request">
    <method name="Close"/>
  </interface>
</node>
""")
CHOOSER_IFACE, REQUEST_IFACE = INTROSPECTION.interfaces


def picker_command():
    """How to launch Alexandria; $ALEXANDRIA_PICKER overrides (e.g. a venv)."""
    custom = os.environ.get("ALEXANDRIA_PICKER")
    return shlex.split(custom) if custom else [sys.executable, "-m", "alexandria"]


def state_file():
    base = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
    return os.path.join(base, "alexandria", "portal-last-dir")


def load_last_dir():
    try:
        with open(state_file()) as f:
            path = f.read().strip()
        return path if os.path.isdir(path) else None
    except OSError:
        return None


def save_last_dir(path):
    try:
        os.makedirs(os.path.dirname(state_file()), exist_ok=True)
        with open(state_file(), "w") as f:
            f.write(path)
    except OSError:
        pass


def bytes_path(value):
    """Portal paths are NUL-terminated byte arrays (`ay`)."""
    if not value:
        return ""
    return os.fsdecode(bytes(value).rstrip(b"\0"))


_mime_globs = None


def mime_globs(pattern):
    """Glob patterns for a MIME type such as image/png or image/*, from shared-mime-info."""
    global _mime_globs
    if _mime_globs is None:
        _mime_globs = {}
        dirs = [os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")]
        dirs += (os.environ.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share").split(":")
        for d in dirs:
            try:
                with open(os.path.join(d, "mime", "globs2")) as f:
                    for line in f:
                        if line.startswith("#"):
                            continue
                        parts = line.rstrip("\n").split(":")
                        if len(parts) >= 3:
                            _mime_globs.setdefault(parts[1], set()).add(parts[2])
            except OSError:
                continue
    out = set()
    for mime, globs in _mime_globs.items():
        if fnmatch.fnmatchcase(mime, pattern):
            out |= globs
    return out


def filter_globs(options):
    """Globs for the selected filter (or the first one); [] means show everything."""
    chosen = options.get("current_filter")
    if not chosen:
        filters = options.get("filters") or []
        chosen = filters[0] if filters else None
    if not chosen:
        return []
    _name, rules = chosen
    globs = set()
    for kind, pattern in rules:
        globs |= {pattern} if kind == 0 else mime_globs(pattern)
    if not globs or "*" in globs:
        return []
    return sorted(globs)


class Request:
    def __init__(self, portal, conn, handle, invocation, method, options):
        self.portal = portal
        self.conn = conn
        self.handle = handle
        self.invocation = invocation
        self.method = method
        self.options = options
        self.proc = None
        self.reg_id = 0
        try:
            self.reg_id = conn.register_object(handle, REQUEST_IFACE, self._on_close_call)
        except GLib.Error:
            pass  # the handle is optional to honour; we just can't be closed early

    def start(self, argv):
        try:
            self.proc = Gio.Subprocess.new(argv, Gio.SubprocessFlags.STDOUT_PIPE)
        except GLib.Error as e:
            print(f"alexandria-portal: {argv[0]}: {e.message}", file=sys.stderr)
            self.finish(RESPONSE_OTHER)
            return
        self.proc.communicate_utf8_async(None, None, self._on_done)

    def _on_close_call(self, _conn, _sender, _path, _iface, _method, _params, invocation):
        if self.proc:
            self.proc.force_exit()
        invocation.return_value(None)

    def _on_done(self, proc, res):
        try:
            _ok, out, _err = proc.communicate_utf8_finish(res)
        except GLib.Error:
            out = ""
        paths = [p for p in (out or "").split("\n") if p]
        if not (proc.get_if_exited() and proc.get_exit_status() == 0 and paths):
            self.finish(RESPONSE_CANCELLED)
            return
        if self.method == "SaveFiles":
            # Picked a directory; the app's file names go inside it.
            folder = paths[0]
            names = [os.path.basename(bytes_path(f)) for f in self.options.get("files", [])]
            remember = folder
            paths = [os.path.join(folder, n) for n in names]
        else:
            remember = paths[0] if self.options.get("directory") else os.path.dirname(paths[0])
        save_last_dir(remember)
        uris = [Gio.File.new_for_path(p).get_uri() for p in paths]
        self.finish(RESPONSE_OK, {"uris": GLib.Variant("as", uris)})

    def finish(self, response, results=None):
        if self.reg_id:
            self.conn.unregister_object(self.reg_id)
            self.reg_id = 0
        self.invocation.return_value(GLib.Variant("(ua{sv})", (response, results or {})))
        self.portal.requests.discard(self)


class Portal:
    def __init__(self):
        self.requests = set()
        self.loop = GLib.MainLoop()

    def run(self):
        Gio.bus_own_name(
            Gio.BusType.SESSION, BUS_NAME, Gio.BusNameOwnerFlags.NONE,
            self._on_bus, None, self._on_name_lost,
        )
        self.loop.run()

    def _on_bus(self, conn, _name):
        conn.register_object(OBJECT_PATH, CHOOSER_IFACE, self._on_call)

    def _on_name_lost(self, _conn, name):
        print(f"alexandria-portal: could not own {name}", file=sys.stderr)
        self.loop.quit()

    def _on_call(self, conn, _sender, _path, _iface, method, params, invocation):
        handle, _app_id, parent_window, title, options = params.unpack()
        args, path = self.picker_args(method, options)
        argv = picker_command() + args
        if title:
            argv += ["--title", title]
        if options.get("accept_label"):
            argv += ["--accept-label", options["accept_label"].replace("_", "")]  # strip mnemonic
        if parent_window:
            argv += ["--parent-window", parent_window]
        argv += ["--", path]
        req = Request(self, conn, handle, invocation, method, options)
        self.requests.add(req)
        req.start(argv)

    def picker_args(self, method, options):
        """(alexandria options, start path) for a portal call."""
        folder = bytes_path(options.get("current_folder"))
        if not os.path.isdir(folder):
            folder = load_last_dir() or os.path.expanduser("~")

        if method == "OpenFile":
            multiple = options.get("multiple", False)
            if options.get("directory"):
                mode = "dirs" if multiple else "dir"
            else:
                mode = "files" if multiple else "file"
            args = ["--pick", mode]
            for g in filter_globs(options):
                args += ["--filter", g]
            return args, folder

        if method == "SaveFile":
            target = bytes_path(options.get("current_file"))
            if not target:
                name = options.get("current_name", "")
                target = os.path.join(folder, name) if name else folder
            return ["--pick", "save"], target

        # SaveFiles: choose the directory the files go in.
        return ["--pick", "dir"], folder


def main():
    Portal().run()


if __name__ == "__main__":
    main()
