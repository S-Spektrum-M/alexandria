"""org.freedesktop.FileManager1 service: "Show in folder" from Firefox, VS Code,
download notifications… opens Alexandria instead of Nautilus.

Alexandria is NON_UNIQUE (picker and --cwd-file runs need a process per window),
so every call launches a new `alexandria` window, like the portal backend does.
See data/filemanager1/ for the files that register it on the session bus.
"""

import os
import sys

from gi.repository import Gio, GLib

from .portal import picker_command

BUS_NAME = "org.freedesktop.FileManager1"
OBJECT_PATH = "/org/freedesktop/FileManager1"

_METHOD_ARGS = """
      <arg type="as" name="URIs" direction="in"/>
      <arg type="s" name="StartupId" direction="in"/>
"""
INTROSPECTION = Gio.DBusNodeInfo.new_for_xml(f"""
<node>
  <interface name="org.freedesktop.FileManager1">
    <method name="ShowFolders">{_METHOD_ARGS}</method>
    <method name="ShowItems">{_METHOD_ARGS}</method>
    <method name="ShowItemProperties">{_METHOD_ARGS}</method>
  </interface>
</node>
""")
(IFACE,) = INTROSPECTION.interfaces


def uri_path(uri):
    """Local path for a file:// URI on this machine, else None."""
    try:
        path, host = GLib.filename_from_uri(uri)
    except GLib.Error:
        return None
    if host not in (None, "", "localhost", GLib.get_host_name()):
        return None
    return os.path.normpath(path)


def local_paths(uris):
    """Existing local paths for the URIs, in order, without duplicates."""
    out = []
    for uri in uris:
        path = uri_path(uri)
        if path and os.path.lexists(path) and path not in out:
            out.append(path)
    return out


def first_per_folder(paths):
    """One item per parent folder (the first one asked for), in order."""
    seen = {}
    for path in paths:
        seen.setdefault(os.path.dirname(path), path)
    return list(seen.values())


def command_args(method, uris):
    """alexandria arguments for a call, or None if there's nothing local to show."""
    paths = local_paths(uris)
    if not paths:
        return None
    if method == "ShowFolders":
        return ["--", *paths]
    # ShowItems, and ShowItemProperties since there's no properties dialog.
    return ["--select", "--", *first_per_folder(paths)]


class FileManager:
    def __init__(self):
        self.loop = GLib.MainLoop()

    def run(self):
        # Queue for the name if Nautilus already has it; we get it when it quits.
        Gio.bus_own_name(
            Gio.BusType.SESSION, BUS_NAME, Gio.BusNameOwnerFlags.REPLACE,
            self._on_bus, self._on_name_acquired, self._on_name_lost,
        )
        self.loop.run()

    def _on_bus(self, conn, _name):
        conn.register_object(OBJECT_PATH, IFACE, self._on_call)

    def _on_name_acquired(self, _conn, name):
        print(f"alexandria-filemanager1: owns {name}", file=sys.stderr)

    def _on_name_lost(self, conn, name):
        if conn is None:
            print("alexandria-filemanager1: lost the session bus", file=sys.stderr)
            self.loop.quit()
            return
        print(f"alexandria-filemanager1: {name} is taken, waiting for it", file=sys.stderr)

    def _on_call(self, _conn, _sender, _path, _iface, method, params, invocation):
        uris, startup_id = params.unpack()
        args = command_args(method, uris)
        if args:
            self.launch(picker_command() + args, startup_id)
        invocation.return_value(None)

    def launch(self, argv, startup_id):
        launcher = Gio.SubprocessLauncher.new(Gio.SubprocessFlags.NONE)
        # GTK hands the token to the compositor when the window is shown, so it
        # gets focus rather than an "is ready" notification.
        for var in ("XDG_ACTIVATION_TOKEN", "DESKTOP_STARTUP_ID"):
            if startup_id:
                launcher.setenv(var, startup_id, True)
            else:
                launcher.unsetenv(var)
        try:
            launcher.spawnv(argv)
        except GLib.Error as e:
            print(f"alexandria-filemanager1: {argv[0]}: {e.message}", file=sys.stderr)


def main():
    FileManager().run()


if __name__ == "__main__":
    main()
