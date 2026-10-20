"""org.gnome.Shell.SearchProvider2 service for GNOME Shell Overview search.

Typing file or directory names in the GNOME Shell overview queries Alexandria,
which searches with `fd` (or walks the tree) and displays matching files.
Clicking a result reveals it in Alexandria; clicking the section header launches
Alexandria with the search query active.

See data/searchprovider/ for installation and registration files.
"""

import os
import subprocess
import sys
import threading

from gi.repository import Gio, GLib

from .model import collapse_home
from .portal import picker_command
from .search import fd_command

BUS_NAME = "dev.alexandria.SearchProvider"
OBJECT_PATH = "/dev/alexandria/SearchProvider"
MAX_RESULTS = 10

INTROSPECTION = Gio.DBusNodeInfo.new_for_xml("""
<node>
  <interface name="org.gnome.Shell.SearchProvider2">
    <method name="GetInitialResultSet">
      <arg type="as" name="terms" direction="in"/>
      <arg type="as" name="results" direction="out"/>
    </method>
    <method name="GetSubsearchResultSet">
      <arg type="as" name="previous_results" direction="in"/>
      <arg type="as" name="terms" direction="in"/>
      <arg type="as" name="results" direction="out"/>
    </method>
    <method name="GetResultMetas">
      <arg type="as" name="identifiers" direction="in"/>
      <arg type="aa{sv}" name="metas" direction="out"/>
    </method>
    <method name="ActivateResult">
      <arg type="s" name="identifier" direction="in"/>
      <arg type="as" name="terms" direction="in"/>
      <arg type="u" name="timestamp" direction="in"/>
    </method>
    <method name="LaunchSearch">
      <arg type="as" name="terms" direction="in"/>
      <arg type="u" name="timestamp" direction="in"/>
    </method>
  </interface>
</node>
""")
(IFACE,) = INTROSPECTION.interfaces


def search_paths(terms, max_results=MAX_RESULTS):
    """Find local files/directories matching all terms under home."""
    if not terms:
        return []
    cleaned = [t.strip() for t in terms if t.strip()]
    if not cleaned:
        return []
    root = os.path.expanduser("~")
    fd = fd_command()
    if fd:
        return _search_fd(fd, root, cleaned, max_results)
    return _search_walk(root, cleaned, max_results)


def _search_fd(fd, root, terms, max_results):
    cmd = [
        fd, "-i", "-p", "--fixed-strings", "--color=never", "--print0",
        "--max-results", str(max_results),
    ]
    cmd += [terms[0]]
    for t in terms[1:]:
        cmd += ["--and", t]
    cmd += [root]
    try:
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=3)
        raw = proc.stdout
        if not raw:
            return []
        paths = [p for p in raw.decode("utf-8", errors="replace").split("\0") if p]
        return paths[:max_results]
    except (subprocess.TimeoutExpired, OSError):
        return []


def _search_walk(root, terms, max_results):
    terms_lower = [t.lower() for t in terms]
    results = []
    for dirpath, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        for name in dirs + files:
            if name.startswith("."):
                continue
            full = os.path.join(dirpath, name)
            full_lower = full.lower()
            if all(t in full_lower for t in terms_lower):
                results.append(full)
                if len(results) >= max_results:
                    return results
    return results


def subsearch(previous_results, terms, max_results=MAX_RESULTS):
    """Filter previous results by new terms, or re-run if empty."""
    if not previous_results or not terms:
        return search_paths(terms, max_results)
    cleaned = [t.strip().lower() for t in terms if t.strip()]
    if not cleaned:
        return previous_results[:max_results]
    matching = []
    for p in previous_results:
        p_lower = p.lower()
        if all(t in p_lower for t in cleaned) and os.path.lexists(p):
            matching.append(p)
    return matching[:max_results]


def get_metas(identifiers):
    """Build metadata dictionaries for each path in identifiers."""
    metas = []
    for path in identifiers:
        if not os.path.lexists(path):
            continue
        name = os.path.basename(path) or path
        parent = os.path.dirname(path)
        desc = collapse_home(parent) if parent else ""

        gfile = Gio.File.new_for_path(path)
        try:
            info = gfile.query_info(
                "standard::icon,standard::display-name",
                Gio.FileQueryInfoFlags.NONE,
                None,
            )
            icon = info.get_icon()
            icon_str = icon.to_string() if icon else "text-x-generic"
            disp_name = info.get_display_name() or name
        except GLib.Error:
            icon_str = "folder" if os.path.isdir(path) else "text-x-generic"
            disp_name = name

        metas.append({
            "id": GLib.Variant("s", path),
            "name": GLib.Variant("s", disp_name),
            "description": GLib.Variant("s", desc),
            "gicon": GLib.Variant("s", icon_str),
        })
    return metas


def activate_result(identifier, timestamp=0):
    if not os.path.lexists(identifier):
        return
    if os.path.isdir(identifier):
        args = ["--", identifier]
    else:
        args = ["--select", "--", identifier]
    launch(picker_command() + args, timestamp)


def launch_search(terms, timestamp=0):
    query = " ".join(terms) if terms else ""
    if query:
        args = ["--search", query, "--", os.path.expanduser("~")]
    else:
        args = ["--", os.path.expanduser("~")]
    launch(picker_command() + args, timestamp)


def launch(argv, timestamp=0):
    launcher = Gio.SubprocessLauncher.new(Gio.SubprocessFlags.NONE)
    if timestamp:
        launcher.setenv("DESKTOP_STARTUP_ID", str(timestamp), True)
    try:
        launcher.spawnv(argv)
    except GLib.Error as e:
        print(f"alexandria-searchprovider: {argv[0]}: {e.message}", file=sys.stderr)


class SearchProvider:
    def __init__(self):
        self.loop = GLib.MainLoop()

    def run(self):
        Gio.bus_own_name(
            Gio.BusType.SESSION,
            BUS_NAME,
            Gio.BusNameOwnerFlags.NONE,
            self._on_bus,
            self._on_name_acquired,
            self._on_name_lost,
        )
        self.loop.run()

    def _on_bus(self, conn, _name):
        conn.register_object(OBJECT_PATH, IFACE, self._on_call)

    def _on_name_acquired(self, _conn, name):
        print(f"alexandria-searchprovider: owns {name}", file=sys.stderr)

    def _on_name_lost(self, conn, name):
        if conn is None:
            print("alexandria-searchprovider: lost session bus", file=sys.stderr)
            self.loop.quit()
            return
        print(f"alexandria-searchprovider: {name} is taken", file=sys.stderr)

    def _on_call(self, _conn, _sender, _path, _iface, method, params, invocation):
        if method == "GetInitialResultSet":
            (terms,) = params.unpack()

            def work():
                res = search_paths(terms)
                GLib.idle_add(lambda: invocation.return_value(GLib.Variant("(as)", (res,))))

            threading.Thread(target=work, daemon=True).start()

        elif method == "GetSubsearchResultSet":
            previous_results, terms = params.unpack()

            def work():
                res = subsearch(previous_results, terms)
                GLib.idle_add(lambda: invocation.return_value(GLib.Variant("(as)", (res,))))

            threading.Thread(target=work, daemon=True).start()

        elif method == "GetResultMetas":
            (identifiers,) = params.unpack()
            metas = get_metas(identifiers)
            invocation.return_value(GLib.Variant("(aa{sv})", (metas,)))

        elif method == "ActivateResult":
            identifier, terms, timestamp = params.unpack()
            activate_result(identifier, timestamp)
            invocation.return_value(None)

        elif method == "LaunchSearch":
            terms, timestamp = params.unpack()
            launch_search(terms, timestamp)
            invocation.return_value(None)

        else:
            invocation.return_error_literal(
                Gio.dbus_error_quark(),
                Gio.DBusError.UNKNOWN_METHOD,
                f"Unknown method {method}",
            )


def main():
    SearchProvider().run()


if __name__ == "__main__":
    main()
