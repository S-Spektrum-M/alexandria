"""Drives and mounts: listing them from GIO and the `gm` panel."""

import os

from gi.repository import Gio, GLib, Gtk, Pango

from .model import collapse_home, human_size


class Item:
    """One row: a volume (mounted or not), or a mount without a volume
    (e.g. a phone or network share that gvfs exposes through FUSE)."""

    def __init__(self, volume=None, mount=None):
        self.volume = volume
        self.mount = mount if mount is not None else (volume.get_mount() if volume else None)
        src = volume or mount
        self.name = src.get_name()
        self.icon = src.get_symbolic_icon()

    @property
    def path(self):
        if not self.mount:
            return None
        root = self.mount.get_root()
        if hasattr(root, "get_path"):
            p = root.get_path()
            if p:
                return p
        return resolve_mount_path(root, self.mount)

    def eject_method(self):
        """(object, method name) that removes this item, or None.
        Ejecting is preferred, since it also powers down USB sticks."""
        if self.mount:
            if self.mount.can_eject():
                return self.mount, "eject_with_operation"
            if self.mount.can_unmount():
                return self.mount, "unmount_with_operation"
        elif self.volume and self.volume.can_eject():
            return self.volume, "eject_with_operation"
        return None


def normalize_uri(uri):
    """Normalize user input to a valid network URI."""
    uri = uri.strip()
    if not uri:
        return ""
    if uri.startswith(("//", "\\\\")):
        return "smb://" + uri[2:].replace("\\", "/")
    if ":" in uri and "://" not in uri and "@" in uri:
        user_host, path = uri.split(":", 1)
        path = "/" + path.lstrip("/")
        return f"sftp://{user_host}{path}"
    if "://" not in uri:
        return "smb://" + uri.lstrip("/")
    return uri


def resolve_mount_path(gfile_or_root, mount=None):
    """Try to find the local POSIX path for a GFile/GMount (including GVfs FUSE)."""
    if gfile_or_root is None and mount is None:
        return None

    # Try GFile get_path
    if gfile_or_root is not None:
        try:
            path = gfile_or_root.get_path()
            if path and os.path.exists(path):
                return path
        except Exception:
            pass

    # Try enclosing mount root get_path
    if mount is None and gfile_or_root is not None:
        try:
            mount = gfile_or_root.find_enclosing_mount(None)
        except Exception:
            pass

    if mount is not None:
        try:
            root = mount.get_root()
            root_path = root.get_path()
            if root_path and os.path.exists(root_path):
                if gfile_or_root is not None:
                    root_uri = getattr(root, "get_uri", lambda: None)()
                    file_uri = getattr(gfile_or_root, "get_uri", lambda: None)()
                    if file_uri and root_uri and file_uri.startswith(root_uri):
                        rel = file_uri[len(root_uri):].lstrip("/")
                        full = os.path.join(root_path, rel) if rel else root_path
                        if os.path.exists(full):
                            return full
                return root_path
        except Exception:
            pass

    # Fallback to inspecting GVFS FUSE directory
    uid = os.getuid()
    runtime = os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{uid}")
    gvfs_dir = os.path.join(runtime, "gvfs")
    if os.path.isdir(gvfs_dir) and mount is not None:
        try:
            root_uri = getattr(mount.get_root(), "get_uri", lambda: "")() or ""
            scheme = root_uri.split(":", 1)[0] if ":" in root_uri else ""
            if scheme:
                for entry in os.listdir(gvfs_dir):
                    if entry.startswith(scheme):
                        cand = os.path.join(gvfs_dir, entry)
                        if os.path.isdir(cand):
                            return cand
        except Exception:
            pass

    return None


def list_items(monitor):
    items = [Item(volume=v) for v in monitor.get_volumes()]
    for m in monitor.get_mounts():
        if m.get_volume() is None and not m.is_shadowed():
            item = Item(mount=m)
            if item.path:
                items.append(item)
    return items


def free_space(path):
    """'12 GB free of 64 GB', or "" for gvfs FUSE paths, where statvfs can stall."""
    if path.startswith("/run/user/"):
        return ""
    try:
        st = os.statvfs(path)
    except OSError:
        return ""
    return f"{human_size(st.f_bavail * st.f_frsize)} free of {human_size(st.f_blocks * st.f_frsize)}"


def is_handled(error):
    """True for errors the user already saw, e.g. cancelling a password prompt."""
    return error.matches(Gio.io_error_quark(), Gio.IOErrorEnum.FAILED_HANDLED)


class DrivesPanel(Gtk.Box):
    """Overlay listing drives. The window drives it from the keyboard;
    clicks call on_open(item) / on_eject(item)."""

    def __init__(self, monitor, on_open, on_eject):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                         halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER, visible=False)
        self.add_css_class("help-panel")
        self.add_css_class("drives-panel")
        self.monitor = monitor
        self.on_open = on_open
        self.on_eject = on_eject
        self.items = []

        heading = Gtk.Label(label="Drives", xalign=0)
        heading.add_css_class("title-2")
        self.list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.SINGLE, activate_on_single_click=True)
        self.list.connect("row-activated", lambda _l, row: self.on_open(self.items[row.get_index()]))
        self.empty = Gtk.Label(label="No drives", xalign=0)
        self.empty.add_css_class("dim-label")
        hint = Gtk.Label(label="Enter open (mounts if needed) · e eject / unmount · s connect to server · Esc close", xalign=0)
        hint.add_css_class("dim-label")
        for w in (heading, self.list, self.empty, hint):
            self.append(w)

    def refresh(self):
        current = self.selected()
        self.items = list_items(self.monitor)
        self.list.remove_all()
        for item in self.items:
            self.list.append(self._row(item))
        self.empty.set_visible(not self.items)
        index = next((i for i, it in enumerate(self.items)
                      if current and it.name == current.name), 0)
        self.select(index)

    def _row(self, item):
        box = Gtk.Box(spacing=12)
        box.add_css_class("drive")
        box.append(Gtk.Image(gicon=item.icon, pixel_size=24))
        text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True)
        name = Gtk.Label(label=item.name, xalign=0, ellipsize=Pango.EllipsizeMode.END)
        name.add_css_class("name")
        path = item.path
        detail = "not mounted" if path is None else " · ".join(
            s for s in (collapse_home(path), free_space(path)) if s)
        info = Gtk.Label(label=detail, xalign=0, ellipsize=Pango.EllipsizeMode.MIDDLE)
        info.add_css_class("dim-label")
        text.append(name)
        text.append(info)
        box.append(text)
        if item.eject_method():
            btn = Gtk.Button(icon_name="media-eject-symbolic", focusable=False, valign=Gtk.Align.CENTER,
                             tooltip_text="Eject (e)" if item.eject_method()[1] == "eject_with_operation"
                             else "Unmount (e)")
            btn.add_css_class("flat")
            btn.connect("clicked", lambda *_: self.on_eject(item))
            box.append(btn)
        return Gtk.ListBoxRow(child=box, focusable=False)

    def selected(self):
        row = self.list.get_selected_row()
        return self.items[row.get_index()] if row is not None else None

    def select(self, index):
        if not self.items:
            return
        index = max(0, min(index, len(self.items) - 1))
        self.list.select_row(self.list.get_row_at_index(index))

    def move(self, d):
        row = self.list.get_selected_row()
        self.select((row.get_index() if row is not None else 0) + d)


def mount(volume, window, callback):
    """Mount volume, then callback(path, error message or None)."""
    def done(vol, result):
        try:
            vol.mount_finish(result)
        except GLib.Error as e:
            callback(None, None if is_handled(e) else e.message)
            return
        m = vol.get_mount()
        callback(m.get_root().get_path() if m else None, None)

    volume.mount(Gio.MountMountFlags.NONE, Gtk.MountOperation.new(window), None, done)


def eject(item, window, callback):
    """Eject or unmount item, then callback(error message or None)."""
    obj, method = item.eject_method()
    finish = getattr(obj, method.replace("_with_operation", "_with_operation_finish"))

    def done(o, result):
        try:
            finish(result)
        except GLib.Error as e:
            callback(None if is_handled(e) else e.message)
            return
        callback(None)

    getattr(obj, method)(Gio.MountUnmountFlags.NONE, Gtk.MountOperation.new(window), None, done)


def mount_uri(uri, window, callback):
    """Mount a network location URI, then callback(path, error message or None)."""
    norm_uri = normalize_uri(uri)
    if not norm_uri:
        callback(None, None)
        return

    try:
        gfile = Gio.File.new_for_uri(norm_uri)
    except Exception as e:
        callback(None, str(e))
        return

    mount_op = Gtk.MountOperation.new(window) if window else None

    def done(source, result):
        try:
            source.mount_enclosing_volume_finish(result)
        except GLib.Error as e:
            if e.matches(Gio.io_error_quark(), Gio.IOErrorEnum.ALREADY_MOUNTED):
                pass
            else:
                callback(None, None if is_handled(e) else e.message)
                return

        path = resolve_mount_path(source)
        if path and os.path.exists(path):
            callback(path, None)
            return

        # FUSE mapping might take a few milliseconds
        retries = [6]

        def check_path():
            p = resolve_mount_path(source)
            if p and os.path.exists(p):
                callback(p, None)
                return GLib.SOURCE_REMOVE
            retries[0] -= 1
            if retries[0] > 0:
                return GLib.SOURCE_CONTINUE
            # Report success but note path wasn't found
            try:
                m = source.find_enclosing_mount(None)
                name = m.get_name() if m else norm_uri
            except Exception:
                name = norm_uri
            callback(None, f"Mounted {name}, but local path could not be resolved.")
            return GLib.SOURCE_REMOVE

        GLib.timeout_add(100, check_path)

    try:
        gfile.mount_enclosing_volume(
            Gio.MountMountFlags.NONE,
            mount_op,
            None,
            done,
        )
    except GLib.Error as e:
        callback(None, None if is_handled(e) else e.message)

