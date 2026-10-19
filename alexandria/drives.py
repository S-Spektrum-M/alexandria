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
        return self.mount.get_root().get_path() if self.mount else None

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


def list_items(monitor):
    items = [Item(volume=v) for v in monitor.get_volumes()]
    for m in monitor.get_mounts():
        if m.get_volume() is None and not m.is_shadowed() and m.get_root().get_path():
            items.append(Item(mount=m))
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
        hint = Gtk.Label(label="Enter open (mounts if needed) · e eject / unmount · Esc close", xalign=0)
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
