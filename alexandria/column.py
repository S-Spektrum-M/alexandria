"""A single file list column (parent, current or directory preview)."""

import os

from gi.repository import Gdk, Gio, GObject, Gtk, Pango

from .git import GLYPHS
from .model import Entry, human_size, icon_for


def _preferred_action(paths, dest):
    """Move within a filesystem, copy across them, as Nautilus does."""
    if not paths:
        return Gdk.DragAction.COPY
    try:
        dev = os.stat(dest).st_dev
        if all(os.lstat(p).st_dev == dev for p in paths):
            return Gdk.DragAction.MOVE
    except OSError:
        pass
    return Gdk.DragAction.COPY


class EntryRow(Gtk.Box):
    def __init__(self, show_size):
        super().__init__(spacing=8)
        self.add_css_class("entry")
        self.icon = Gtk.Image()
        self.name = Gtk.Label(xalign=0, hexpand=True, ellipsize=Pango.EllipsizeMode.MIDDLE)
        self.name.add_css_class("name")
        self.git = Gtk.Label(visible=False)
        self.git.add_css_class("git")
        self.size = Gtk.Label(xalign=1, visible=show_size)
        self.size.add_css_class("size")
        self.append(self.icon)
        self.append(self.name)
        self.append(self.git)
        self.append(self.size)
        self.git_class = None
        self.entry = None
        self.handlers = []

    def bind(self, entry):
        self.entry = entry
        self.icon.set_from_gicon(icon_for(entry))
        self.name.set_text(entry.label + ("/" if entry.is_dir else ""))
        if entry.is_dir:
            self.size.set_text("" if entry.tree_size is None else human_size(entry.tree_size))
        else:
            self.size.set_text(human_size(entry.size))
        for cls, on in (
            ("dir", entry.is_dir),
            ("exec", entry.is_exec),
            ("link", entry.is_link),
            ("broken", entry.broken),
            ("hidden", entry.hidden),
            ("locked", entry.locked),
        ):
            self._toggle(cls, on)
        self.handlers = [
            entry.connect("notify::marked", self._sync_state),
            entry.connect("notify::cut", self._sync_state),
            entry.connect("notify::git", self._sync_git),
        ]
        self._sync_state()
        self._sync_git()

    def unbind(self):
        if self.entry is not None:
            for h in self.handlers:
                self.entry.disconnect(h)
        self.entry = None
        self.handlers = []

    def _sync_state(self, *_):
        self._toggle("marked", self.entry.marked)
        self._toggle("cut", self.entry.cut)

    def _sync_git(self, *_):
        code = self.entry.git
        if self.git_class:
            self.remove_css_class(self.git_class)
            self.git.remove_css_class(self.git_class)
            self.git_class = None
        self.git.set_visible(bool(code))
        if code:
            self.git_class = f"git-{code}"
            self.add_css_class(self.git_class)
            self.git.add_css_class(self.git_class)
            self.git.set_text(GLYPHS[code])

    def _toggle(self, cls, on):
        if on:
            self.add_css_class(cls)
        else:
            self.remove_css_class(cls)


class FileColumn(Gtk.Box):
    """A ListView of Entry objects with a cursor (the single selection).

    `updating` is True while the cursor is being moved programmatically so
    listeners of `cursor-changed` can tell user clicks from our own updates.
    """

    __gsignals__ = {
        "cursor-changed": (GObject.SignalFlags.RUN_FIRST, None, (int,)),
        "activated": (GObject.SignalFlags.RUN_FIRST, None, (int,)),
    }

    def __init__(self, show_size=False):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.add_css_class("alex-column")
        self.show_size = show_size
        self.updating = False
        self.dnd = None
        self.drop_row = None

        self.store = Gio.ListStore(item_type=Entry)
        self.selection = Gtk.SingleSelection(model=self.store, autoselect=False, can_unselect=True)
        self.selection.connect("notify::selected", self._on_selected)

        factory = Gtk.SignalListItemFactory()
        factory.connect("setup", self._setup)
        factory.connect("bind", lambda _f, li: li.get_child().bind(li.get_item()))
        factory.connect("unbind", lambda _f, li: li.get_child().unbind())

        self.view = Gtk.ListView(model=self.selection, factory=factory)
        self.view.set_focusable(False)
        self.view.connect("activate", lambda _v, pos: self.emit("activated", pos))

        self.scroller = Gtk.ScrolledWindow(
            child=self.view,
            hscrollbar_policy=Gtk.PolicyType.NEVER,
            vexpand=True,
            hexpand=True,
        )
        self.placeholder = Gtk.Label(vexpand=True, wrap=True, justify=Gtk.Justification.CENTER)
        self.placeholder.add_css_class("dim-label")

        self.stack = Gtk.Stack(vexpand=True, hexpand=True)
        self.stack.add_named(self.scroller, "list")
        self.stack.add_named(self.placeholder, "placeholder")
        self.append(self.stack)

    def _setup(self, _factory, li):
        li.set_focusable(False)
        row = EntryRow(self.show_size)
        drag = Gtk.DragSource(actions=Gdk.DragAction.COPY | Gdk.DragAction.MOVE)
        drag.connect("prepare", self._drag_prepare, row)
        row.add_controller(drag)
        li.set_child(row)

    # -- drag and drop ----------------------------------------------------

    def enable_dnd(self, drag_paths, drop_dir, on_drop):
        """Let rows be dragged out and files be dropped in.

        drag_paths(entry) gives the paths a drag of that row carries.
        drop_dir(entry) gives where a drop on that row goes (entry is None
        for empty space), or None to refuse. on_drop(paths, dest, cut)
        does the transfer.
        """
        self.dnd = (drag_paths, drop_dir, on_drop)
        target = Gtk.DropTarget.new(Gdk.FileList, Gdk.DragAction.COPY | Gdk.DragAction.MOVE)
        target.set_preload(True)
        target.connect("motion", self._drop_motion)
        target.connect("leave", lambda *_: self._highlight(None))
        target.connect("drop", self._drop)
        self.view.add_controller(target)

    def _drag_prepare(self, source, x, y, row):
        if self.dnd is None or row.entry is None:
            return None
        paths = self.dnd[0](row.entry)
        if not paths:
            return None
        source.set_icon(Gtk.WidgetPaintable.new(row), int(x), int(y))
        files = Gdk.FileList.new_from_list([Gio.File.new_for_path(p) for p in paths])
        return Gdk.ContentProvider.new_for_value(files)

    def _row_at(self, x, y):
        w = self.view.pick(x, y, Gtk.PickFlags.DEFAULT)
        while w is not None and w is not self.view:
            if isinstance(w, EntryRow):
                return w
            w = w.get_parent()
        return None

    def _resolve_drop(self, value, x, y):
        """Return (dest dir, row to highlight, local source paths) or None."""
        row = self._row_at(x, y)
        entry = row.entry if row else None
        dest = self.dnd[1](entry)
        if dest is None:
            return None
        if not (entry and entry.is_dir and dest == entry.path):
            row = None
        paths = None
        if value is not None:
            paths = [f.get_path() for f in value.get_files()]
            if not paths or None in paths:
                return None
            # Dropping a folder on itself, or files back where they are, does nothing.
            if any(p == dest for p in paths) or all(os.path.dirname(p) == dest for p in paths):
                return None
        return dest, row, paths

    def _drop_motion(self, target, x, y):
        resolved = self._resolve_drop(target.get_value(), x, y)
        if resolved is None:
            self._highlight(None)
            return 0
        dest, row, paths = resolved
        self._highlight(row or self)
        return _preferred_action(paths, dest)

    def _drop(self, target, value, x, y):
        self._highlight(None)
        resolved = self._resolve_drop(value, x, y)
        if resolved is None:
            return False
        dest, _row, paths = resolved
        # Drop.get_actions() is narrowed to a single action once the
        # user's modifiers (Shift move, Ctrl copy) or our preference decided it.
        actions = target.get_current_drop().get_actions()
        if actions not in (Gdk.DragAction.COPY, Gdk.DragAction.MOVE):
            actions = _preferred_action(paths, dest)
        self.dnd[2](paths, dest, actions == Gdk.DragAction.MOVE)
        return True

    def _highlight(self, widget):
        if self.drop_row is not None:
            self.drop_row.remove_css_class("drop-target")
        self.drop_row = widget
        if widget is not None:
            widget.add_css_class("drop-target")

    def _on_selected(self, *_):
        if not self.updating:
            pos = self.selection.get_selected()
            if pos != Gtk.INVALID_LIST_POSITION:
                self.emit("cursor-changed", pos)

    # -- public API -------------------------------------------------------

    def set_entries(self, entries, cursor=0, placeholder=None):
        self.updating = True
        try:
            self.store.splice(0, self.store.get_n_items(), entries)
            if entries:
                self.stack.set_visible_child_name("list")
            else:
                self.placeholder.set_text(placeholder or "empty")
                self.stack.set_visible_child_name("placeholder")
        finally:
            self.updating = False
        self.set_cursor(cursor)

    def append_entries(self, entries):
        """Add rows at the end without moving the cursor."""
        if not entries:
            return
        self.updating = True
        try:
            self.store.splice(self.store.get_n_items(), 0, entries)
            self.stack.set_visible_child_name("list")
        finally:
            self.updating = False

    def clear(self, placeholder=""):
        self.set_entries([], -1, placeholder)

    def set_cursor(self, index):
        self.updating = True
        try:
            n = self.store.get_n_items()
            if index is None or index < 0 or n == 0:
                self.selection.set_selected(Gtk.INVALID_LIST_POSITION)
                return
            index = min(index, n - 1)
            self.selection.set_selected(index)
            self.view.scroll_to(index, Gtk.ListScrollFlags.NONE, None)
        finally:
            self.updating = False

    def visible_rows(self):
        h = self.scroller.get_height()
        return max(1, h // 26)
