"""Main window: three Miller columns, a status bar and a command line."""

import codecs
import fcntl
import os
import pty
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time

from gi.repository import Adw, Gdk, Gio, GLib, GObject, Gtk, Pango

from . import clipboard as file_clipboard
from . import config, dirsize, drives, fileops, lock, search, tailscale, undo
from .column import FileColumn
from .git import GitTracker, find_root, read_status
from .keymap import KEYMAP, KeyTrie, picker_keymap, pretty_seq, with_overrides
from .model import (
    SORT_LABELS,
    Entry,
    collapse_home,
    format_mode,
    format_mtime,
    human_size,
    list_dir,
    local_file,
    sort_entries,
)
from . import imageview
from .pdf import PdfViewerWindow, is_pdf
from .preview import Preview
from .search import smart_match, sort_results

TYPE_FILTER_SHOWN = 4  # globs listed in the status bar before "+N more"


def describe_globs(globs, limit=TYPE_FILTER_SHOWN):
    """Space-joined globs, cut to the first few so the status bar stays narrow."""
    if len(globs) <= limit:
        return " ".join(globs)
    return " ".join(globs[:limit]) + f" +{len(globs) - limit}"

SPECIAL_KEYS = {
    "Return": "<Enter>", "KP_Enter": "<Enter>", "Escape": "<Esc>",
    "BackSpace": "<BackSpace>", "Tab": "<Tab>", "ISO_Left_Tab": "<S-Tab>",
    "Up": "<Up>", "Down": "<Down>", "Left": "<Left>", "Right": "<Right>",
    "Home": "<Home>", "End": "<End>", "Page_Up": "<Page_Up>", "Page_Down": "<Page_Down>",
    "Delete": "<Delete>", "F1": "<F1>", "space": "<Space>",
}


def key_name(keyval, state):
    if state & Gdk.ModifierType.ALT_MASK:
        return None
    name = Gdk.keyval_name(keyval)
    if name is None:
        return None
    if state & Gdk.ModifierType.CONTROL_MASK:
        base = Gdk.keyval_name(Gdk.keyval_to_lower(keyval))
        return f"<C-{base}>"
    if name in SPECIAL_KEYS:
        return SPECIAL_KEYS[name]
    uc = Gdk.keyval_to_unicode(keyval)
    if uc and chr(uc).isprintable():
        return chr(uc)
    return None


def _count(paths):
    return os.path.basename(paths[0]) if len(paths) == 1 else f"{len(paths)} items"


class Tab:
    def __init__(self, cwd, mem=None):
        self.cwd = cwd
        self.back = []
        self.fwd = []
        self.mem = dict(mem or {})  # dir -> name of the hovered entry
        self.marks = set()
        self.filter = ""
        self.search = None  # SearchState while showing recursive search results


class SearchState:
    def __init__(self, root, query="", mode="name"):
        self.root = root
        self.query = query
        self.mode = mode  # "name" or "content"
        self.results = []  # every result so far, before the filter
        self.job = None
        self.running = False
        self.error = None
        self.truncated = False

    def stop(self):
        if self.job:
            self.job.cancel()
            self.job = None
        self.running = False


class TrashState(SearchState):
    """The trash, shown like search results: rows are the trashed items,
    labelled with where they came from."""


class LargestState(SearchState):
    """The largest folders below `root` from the last dirsize scan, ranked
    (and sized) by the files directly inside them, so a parent doesn't
    outrank the subfolder actually holding the data. Rows are labelled with
    their path relative to root."""

    def __init__(self, root):
        super().__init__(root, mode="largest")


class GitStatusState(SearchState):
    """Changed and untracked items in the current git work tree, labelled
    with their path relative to the repo root."""

    def __init__(self, root):
        super().__init__(root, mode="git_status")


def _git_status_entries(root):
    status = read_status(root)
    if status is None:
        return []
    entries = []
    for rel, code in status.changed():
        e = Entry.from_path(os.path.join(root, rel))
        if e:
            e.label = rel
            e.git = code
            entries.append(e)
    return entries


def _largest_entries(root):
    entries = []
    with dirsize.Sizes() as sizes:
        for path, size, files in sizes.largest(root, own=True):
            e = Entry.from_path(path)
            if e and e.is_dir:
                e.label = os.path.relpath(path, root)
                e.tree_size, e.tree_files = size, files
                entries.append(e)
    return entries


def _trash_entries(items):
    entries = []
    for item in items:
        e = Entry.from_path(item.trashed)
        if e:
            e.label = collapse_home(item.original)
            e.trash = item
            entries.append(e)
    return entries


class Window(Adw.ApplicationWindow):
    def __init__(self, app, places, cwd_file=None, picker=None, initial_search=None):
        super().__init__(application=app, title="Alexandria", default_width=1280, default_height=760)
        self.cwd_file = cwd_file
        self.picker = picker
        self.type_filter_on = bool(picker and picker.filters)

        self.show_hidden = False
        self.sort_by = "natural"
        self.sort_reverse = False
        self.dirs_first = True

        self.tabs = [Tab(path, {path: focus} if focus else None) for path, focus in places]
        self.tab_index = 0
        self.yanked = []
        self.yank_cut = False
        self.file_clip_provider = None
        self.clip_generation = 0
        self.pending_operations = 0
        self.bulk_renaming = False
        self.transfer_progress = None
        self.undo = undo.UndoStack()

        self.entries = []
        self.cursor = 0
        self.listed_dir = None
        self.list_gen = 0
        self.shown_gen = 0
        self.visual_anchor = None
        self.visual_base = set()
        self.find_query = ""

        self.keymap = with_overrides(KEYMAP, picker_keymap(picker)) if picker else KEYMAP
        self.trie = KeyTrie(self.keymap)
        self.keybuf = []
        self.prompt_state = None
        self.confirm_cb = None

        self.monitor = None
        self.reload_source = 0
        self.search_source = 0
        self.msg_source = 0
        self.shell_proc = None
        self.shell_gen = 0
        self.shell_killed = False
        self.tailscale_gen = 0
        self.tailscale_discovering = False
        self.closed = False

        self.git = GitTracker(self._on_git_update)
        self.git_root = None  # work tree of the cwd, for the status bar
        self.sizes_finished = None  # when the last dirsize scan finished
        self.dirsize_proc = None

        self.volumes = Gio.VolumeMonitor.get()
        self._build_ui()
        self.get_clipboard().connect("changed", self._clipboard_changed)
        handlers = [
            self.volumes.connect(sig, lambda *_: self._drives_changed())
            for sig in ("volume-added", "volume-removed", "volume-changed", "mount-changed")
        ]
        handlers += [
            self.volumes.connect("mount-added", self._on_mount_added),
            # Leave before the unmount so it isn't busy, and again if a drive is pulled out.
            self.volumes.connect("mount-pre-unmount", self._on_mount_gone),
            self.volumes.connect("mount-removed", self._on_mount_gone),
        ]
        self.connect("destroy", lambda *_: [self.volumes.disconnect(h) for h in handlers])

        keys = Gtk.EventControllerKey(propagation_phase=Gtk.PropagationPhase.CAPTURE)
        keys.connect("key-pressed", self._on_key)
        self.add_controller(keys)
        self.connect("close-request", self._on_close)

        self.load_tab()

        if picker:
            self.set_title(picker.title)
            if picker.parent_window:
                self.connect("realize", self._attach_to_parent)
            if picker.mode == "save":
                GLib.idle_add(self.act_save_prompt)
            else:
                hint = "Ctrl-Enter picks the current directory" if picker.wants_dir else "Enter to choose"
                self.message(f"{hint} · q to cancel", timeout=8)

        if initial_search:
            GLib.idle_add(lambda: self.act_search(initial_search))

    # ------------------------------------------------------------------ UI

    def _build_ui(self):
        header = Adw.HeaderBar()
        self.operation_spinner = Gtk.Spinner(tooltip_text="File operation in progress")
        header.pack_end(self.operation_spinner)
        self.path_label = Gtk.Label(ellipsize=Pango.EllipsizeMode.START)
        self.path_label.add_css_class("alex-path")
        header.set_title_widget(self.path_label)
        self.tabs_box = Gtk.Box(spacing=4)
        header.pack_start(self.tabs_box)
        if self.picker:
            cancel_btn = Gtk.Button(label="Cancel", focusable=False)
            cancel_btn.connect("clicked", lambda *_: self.close())
            header.pack_start(cancel_btn)
            pick_btn = Gtk.Button(label=self.picker.button_label, focusable=False)
            pick_btn.add_css_class("suggested-action")
            pick_btn.connect("clicked", self._on_pick_button)
            header.pack_end(pick_btn)
        help_btn = Gtk.Button(icon_name="input-keyboard-symbolic", tooltip_text="Keybindings (~)", focusable=False)
        help_btn.connect("clicked", lambda *_: self.act_help())
        header.pack_end(help_btn)
        drives_btn = Gtk.Button(icon_name="drive-harddisk-symbolic", tooltip_text="Drives (gm)", focusable=False)
        drives_btn.connect("clicked", lambda *_: self.act_drives())
        header.pack_end(drives_btn)
        hidden_btn = Gtk.ToggleButton(icon_name="view-reveal-symbolic", tooltip_text="Show hidden files (.)", focusable=False)
        hidden_btn.connect("toggled", lambda b: self._set_hidden(b.get_active()))
        self.hidden_btn = hidden_btn
        header.pack_end(hidden_btn)

        self.parent_col = FileColumn()
        self.parent_col.add_css_class("pane-parent")
        self.parent_col.connect("cursor-changed", self._on_parent_clicked)

        self.cur_col = FileColumn(show_size=True)
        self.cur_col.add_css_class("pane-current")
        self.cur_col.connect("cursor-changed", self._on_current_clicked)
        self.cur_col.connect("activated", self._on_current_activated)

        self.preview = Preview()
        self.preview.add_css_class("pane-preview")
        self.preview.dir_column.connect("cursor-changed", self._on_preview_clicked)
        self.preview.on_open_pdf = self.open_pdf_viewer
        self.preview.on_dir_shown = self._git_preview_shown
        self.preview.on_dismiss_shell = self.act_dismiss_shell

        cur_drop = self._drop_into(lambda: self.tab.cwd)
        self.cur_col.enable_dnd(self._drag_paths, lambda e: None if self._in_trash() else cur_drop(e),
                                self._on_drop)
        self.parent_col.enable_dnd(
            lambda e: [e.path],
            self._drop_into(lambda: os.path.dirname(self.tab.cwd) if self.tab.cwd != "/" else None),
            self._on_drop,
        )
        self.preview.dir_column.enable_dnd(lambda e: [e.path], self._drop_into(self._preview_dir), self._on_drop)

        grid = Gtk.Grid(column_homogeneous=True, vexpand=True, hexpand=True)
        grid.attach(self.parent_col, 0, 0, 1, 1)
        grid.attach(self.cur_col, 1, 0, 4, 1)
        grid.attach(self.preview, 5, 0, 3, 1)

        overlay = Gtk.Overlay(child=grid, vexpand=True)
        self.help_panel = self._build_help()
        overlay.add_overlay(self.help_panel)
        self.drives_panel = drives.DrivesPanel(self.volumes, self._open_drive, self._eject_drive)
        overlay.add_overlay(self.drives_panel)
        self.tailscale_panel = tailscale.TailscalePanel(self._send_tailscale)
        overlay.add_overlay(self.tailscale_panel)
        self.whichkey = Gtk.Grid(
            column_spacing=12, row_spacing=2, visible=False,
            halign=Gtk.Align.END, valign=Gtk.Align.END,
        )
        self.whichkey.add_css_class("whichkey")
        overlay.add_overlay(self.whichkey)

        status = Gtk.Box(spacing=10)
        status.add_css_class("alex-status")
        self.mode_label = Gtk.Label(label="NORMAL")
        self.mode_label.add_css_class("mode")
        self.info_label = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END)
        self.info_label.add_css_class("info")
        self.msg_label = Gtk.Label(xalign=0, hexpand=True, ellipsize=Pango.EllipsizeMode.END)
        self.msg_label.add_css_class("msg")
        # trims from the start, keeping the position counter at the end in view
        self.right_label = Gtk.Label(xalign=1, ellipsize=Pango.EllipsizeMode.START)
        self.right_label.add_css_class("info")
        for w in (self.mode_label, self.info_label, self.msg_label, self.right_label):
            status.append(w)

        self.cmd_box = Gtk.Box(spacing=8, visible=False)
        self.cmd_box.add_css_class("alex-cmd")
        self.cmd_label = Gtk.Label()
        self.cmd_label.add_css_class("cmd-label")
        self.cmd_entry = Gtk.Entry(hexpand=True)
        self.cmd_entry.connect("activate", self._on_prompt_submit)
        self.cmd_entry.connect("changed", self._on_prompt_changed)
        self.cmd_box.append(self.cmd_label)
        self.cmd_box.append(self.cmd_entry)

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        root.append(header)
        root.append(overlay)
        self.transfer_box = Gtk.Box(spacing=12, visible=False,
                                    margin_start=12, margin_end=12,
                                    margin_top=6, margin_bottom=6)
        self.transfer_bar = Gtk.ProgressBar(hexpand=True, show_text=True)
        self.transfer_cancel = Gtk.Button(label="Cancel transfer", focusable=False)
        self.transfer_cancel.connect("clicked", self._cancel_transfer)
        self.transfer_box.append(self.transfer_bar)
        self.transfer_box.append(self.transfer_cancel)
        root.append(self.transfer_box)
        root.append(self.cmd_box)
        root.append(status)
        self.set_content(root)

    def _build_help(self):
        groups = {}
        for seqs, action, _args, desc, group in self.keymap:
            if desc is None:
                continue
            label = "1 … 9" if action == "tab_switch" else "  ".join(pretty_seq(s) for s in seqs)
            groups.setdefault(group, []).append((label, desc))

        flow = Gtk.FlowBox(
            selection_mode=Gtk.SelectionMode.NONE, max_children_per_line=3,
            min_children_per_line=1, column_spacing=32, row_spacing=16, homogeneous=False,
        )
        for group, rows in groups.items():
            g = Gtk.Grid(column_spacing=16, row_spacing=3, valign=Gtk.Align.START)
            title = Gtk.Label(label=group, xalign=0)
            title.add_css_class("heading")
            g.attach(title, 0, 0, 2, 1)
            for i, (keys, desc) in enumerate(rows, start=1):
                k = Gtk.Label(label=keys, xalign=0)
                k.add_css_class("key")
                d = Gtk.Label(label=desc, xalign=0)
                g.attach(k, 0, i, 1, 1)
                g.attach(d, 1, i, 1, 1)
            child = Gtk.FlowBoxChild(child=g, focusable=False)
            flow.append(child)

        heading = Gtk.Label(label="Keybindings", xalign=0)
        heading.add_css_class("title-2")
        hint = Gtk.Label(label="Esc / q / ~ to close", xalign=0)
        hint.add_css_class("dim-label")
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        box.append(heading)
        box.append(flow)
        box.append(hint)

        self.help_scroll = Gtk.ScrolledWindow(
            child=box, hscrollbar_policy=Gtk.PolicyType.NEVER,
            propagate_natural_height=True, propagate_natural_width=True,
        )
        panel = Gtk.Box(halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER, visible=False)
        panel.add_css_class("help-panel")
        panel.append(self.help_scroll)
        return panel

    # --------------------------------------------------------------- state

    @property
    def tab(self):
        return self.tabs[self.tab_index]

    def hovered(self):
        if 0 <= self.cursor < len(self.entries):
            return self.entries[self.cursor]
        return None

    def targets(self):
        if self.tab.marks:
            return sorted(self.tab.marks)
        h = self.hovered()
        return [h.path] if h else []

    def _scan(self, path):
        entries, err = list_dir(path, self.show_hidden)
        dirsize.annotate(path, entries)
        sort_entries(entries, self.sort_by, self.sort_reverse, self.dirs_first)
        return entries, err

    def _flag(self, entries):
        marks = self.tab.marks
        cut = set(self.yanked) if self.yank_cut else ()
        for e in entries:
            if e.path in marks:
                e.marked = True
            if e.path in cut:
                e.cut = True
        return entries

    def _list(self, path):
        entries, err = self._scan(path)
        return self._flag(entries), err

    def _preview_dir_loader(self, path):
        entries, err = self._list(path)
        remembered = self.tab.mem.get(path)
        cursor = 0
        if remembered:
            for i, e in enumerate(entries):
                if e.name == remembered:
                    cursor = i
                    break
        return entries, err, cursor

    def load_tab(self):
        self.listed_dir = None
        self.visual_anchor = None
        self.reload()
        self._watch()
        self._update_tabs()

    def reload(self, focus=None):
        """List the cwd and its parent in a worker thread, then apply on the main loop.

        Each call bumps list_gen so results from superseded listings are dropped.
        """
        cwd = self.tab.cwd
        parent = os.path.dirname(cwd)
        self.list_gen += 1
        gen = self.list_gen

        if self.listed_dir != cwd:
            # The old directory's entries must not stay actionable (trash, open,
            # rename...) while the new one loads.
            self.entries = []
            self.listed_dir = None
            self.path_label.set_text(collapse_home(cwd))
            GLib.timeout_add(150, self._show_loading, gen)

        view = self.tab.search if isinstance(self.tab.search, (TrashState, LargestState, GitStatusState)) else None

        def work():
            cur = self._scan(cwd)
            par = self._scan(parent) if parent != cwd else None
            with dirsize.Sizes() as sizes:
                self.sizes_finished = sizes.finished()
            if isinstance(view, TrashState):
                results = _trash_entries(fileops.list_trash())
            elif isinstance(view, LargestState):
                results = _largest_entries(view.root)
            elif isinstance(view, GitStatusState):
                results = _git_status_entries(view.root)
            else:
                results = None
            GLib.idle_add(self._apply_listing, gen, cwd, cur, par, focus, view, results)

        threading.Thread(target=work, daemon=True).start()

    def _show_loading(self, gen):
        # Only for slow listings, so fast ones don't flicker.
        if gen == self.list_gen and gen != self.shown_gen:
            self.cur_col.clear("loading…")
            self.preview.show_entry(None, self._preview_dir_loader)
        return False

    def _apply_listing(self, gen, cwd, cur, par, focus, view=None, results=None):
        if gen != self.list_gen:
            return False
        self.shown_gen = gen
        tab = self.tab
        if view is not None and tab.search is view:
            view.results = results
        # Read at apply time so cursor moves made during the listing are kept.
        prev = self.hovered()
        same_dir = self.listed_dir == cwd

        if tab.search:
            entries, err = self._search_entries(), None
            if focus is None and same_dir and prev:
                focus = prev.path
            index = next((i for i, e in enumerate(entries) if e.path == focus), None)
        else:
            entries, err = cur
            self._flag(entries)
            entries = self._visible(entries)
            if focus is None:
                focus = prev.name if (same_dir and prev) else tab.mem.get(cwd)
            index = next((i for i, e in enumerate(entries) if e.name == focus), None)
        self.entries = entries

        if index is None:
            index = min(self.cursor, len(entries) - 1) if same_dir else 0
        self.cursor = max(0, index)
        self.listed_dir = cwd

        if tab.search:
            placeholder = self._search_placeholder()
        else:
            placeholder = err or ("no matches" if tab.filter or self.type_filter_on else "empty")
        self.cur_col.set_entries(entries, self.cursor if entries else -1, placeholder)

        if par is None:
            self.parent_col.clear()
        else:
            p_entries, p_err = par
            self._flag(p_entries)
            name = os.path.basename(cwd)
            index = next((i for i, e in enumerate(p_entries) if e.name == name), -1)
            self.parent_col.set_entries(p_entries, index, p_err)

        self._cursor_moved(scroll=False)
        self.path_label.set_text(collapse_home(cwd))
        self._update_tabs()
        self._git_pass(cwd, parent=par is not None)
        return False

    def _visible(self, entries):
        """Apply the live filter and the picker's file type filter."""
        if self.tab.filter:
            entries = [e for e in entries if smart_match(self.tab.filter, e.label if self.tab.search else e.name)]
        if self.type_filter_on:
            entries = [e for e in entries if e.is_dir or self.picker.matches(e.name)]
        return entries

    def _cursor_moved(self, scroll=True):
        if scroll:
            self.cur_col.set_cursor(self.cursor)
        h = self.hovered()
        if h and not self.tab.search:
            self.tab.mem[self.tab.cwd] = h.name
        if self.visual_anchor is not None:
            self._apply_visual()
        self.preview.show_entry(h, self._preview_dir_loader)
        self._update_status()

    def _sync_flags(self):
        marks = self.tab.marks
        cut = set(self.yanked) if self.yank_cut else set()
        for col in (self.parent_col, self.cur_col, self.preview.dir_column):
            store = col.store
            for i in range(store.get_n_items()):
                e = store.get_item(i)
                m = e.path in marks
                if e.marked != m:
                    e.marked = m
                c = e.path in cut
                if e.cut != c:
                    e.cut = c

    def cd(self, path, focus=None, push=True):
        path = os.path.abspath(os.path.expanduser(path))
        if not os.path.isdir(path):
            self.message(f"Not a directory: {collapse_home(path)}", error=True)
            return
        tab = self.tab
        if tab.search:
            tab.search.stop()
            tab.search = None
            self.listed_dir = None  # search rows must not survive into the listing
        if path == tab.cwd:
            if focus:
                self.reload(focus=focus)
            return
        h = self.hovered()
        if h and os.path.dirname(h.path) == tab.cwd:
            tab.mem[tab.cwd] = h.name
        if push:
            tab.back.append(tab.cwd)
            tab.fwd.clear()
        tab.cwd = path
        tab.filter = ""
        self.visual_anchor = None
        if focus:
            tab.mem[path] = focus
        self.reload()
        self._watch()
        self._zoxide_add(path)

    # ------------------------------------------------------------------ git

    def _git_pass(self, cwd, parent):
        """Second pass after a listing is on screen: paint cached git status
        right away, then rerun `git status` in the background for fresh data."""
        if not self.git.enabled:
            return
        self.git_root = find_root(cwd)
        roots = {self.git_root}
        if parent:
            roots.add(find_root(os.path.dirname(cwd)))
        self._git_apply_all()
        for root in roots - {None}:
            self.git.refresh(root)

    def _git_preview_shown(self):
        if not self.git.enabled:
            return
        root = self._git_apply(self.preview.dir_column)
        if root and not self.git.known(root):
            self.git.refresh(root)

    def _on_git_update(self, _root):
        self._git_apply_all()
        self._update_status()
        # Status often lands after the preview: load (or drop) its diff now.
        h = self.hovered()
        if h and self.preview.wants_diff_refresh(h):
            self.preview.show_entry(h, self._preview_dir_loader)

    def _git_apply_all(self):
        cols = [self.parent_col, self.cur_col]
        if self.preview.visible_dir_column():
            cols.append(self.preview.dir_column)
        for col in cols:
            self._git_apply(col)

    def _git_apply(self, col):
        """Set Entry.git for every row of col. Returns the column's repo root."""
        store = col.store
        n = store.get_n_items()
        if n == 0:
            return None
        root = find_root(os.path.dirname(store.get_item(0).path))
        status = self.git.get(root)
        for i in range(n):
            e = store.get_item(i)
            code = status.lookup(e.path, e.is_dir) if status else ""
            if e.git != code:
                e.git = code
        return root

    # ------------------------------------------------------------- watching

    def _watch(self):
        if self.monitor:
            self.monitor.cancel()
            self.monitor = None
        try:
            self.monitor = Gio.File.new_for_path(self.tab.cwd).monitor_directory(
                Gio.FileMonitorFlags.WATCH_MOVES, None
            )
            self.monitor.connect("changed", self._schedule_reload)
        except GLib.Error:
            pass

    def _schedule_reload(self, *_):
        if not self.reload_source:
            self.reload_source = GLib.timeout_add(150, self._do_reload)

    def _do_reload(self):
        self.reload_source = 0
        self.reload()
        return False

    def _zoxide_add(self, path):
        if shutil.which("zoxide"):
            try:
                subprocess.Popen(
                    ["zoxide", "add", "--", path],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                )
            except OSError:
                pass

    # --------------------------------------------------------------- status

    def message(self, text, error=False, timeout=4):
        self.msg_label.set_text(text)
        if error:
            self.msg_label.add_css_class("error")
        else:
            self.msg_label.remove_css_class("error")
        if self.msg_source:
            GLib.source_remove(self.msg_source)
            self.msg_source = 0
        if timeout:
            self.msg_source = GLib.timeout_add_seconds(timeout, self._clear_message)

    def _clear_message(self):
        self.msg_source = 0
        self.msg_label.set_text("")
        return False

    def _update_status(self):
        visual = self.visual_anchor is not None
        self.mode_label.set_text("VISUAL" if visual else "TRASH" if self._in_trash()
                                 else "LARGEST" if self._in_largest()
                                 else "GIT" if self._in_git_status()
                                 else "RIPGREP" if (self.tab.search and self.tab.search.mode == "content")
                                 else "SEARCH" if self.tab.search else "NORMAL")
        if visual:
            self.mode_label.add_css_class("visual")
        else:
            self.mode_label.remove_css_class("visual")

        h = self.hovered()
        if h:
            parts = [format_mode(h.mode), "" if h.is_dir else human_size(h.size), format_mtime(h.mtime)]
            if h.tree_size is not None:
                parts[1] = f"{human_size(h.tree_size)} in {h.tree_files:,} files"
                if self.sizes_finished:
                    parts[1] += f" (scanned {dirsize.age(self.sizes_finished)})"
            if h.is_link:
                parts.append(f"→ {h.link_target}")
            item = getattr(h, "trash", None)
            if item and item.deleted:
                parts.append(f"deleted {format_mtime(item.deleted)}")
            self.info_label.set_text("  ".join(p for p in parts if p))
        else:
            self.info_label.set_text("")

        right = []
        tab = self.tab
        if self._in_trash():
            right.append("r restore · d delete · E empty")
        elif self._in_largest():
            if self.dirsize_proc:
                right.append("scanning folder sizes …")
            elif self.sizes_finished:
                right.append(f"largest · scanned {dirsize.age(self.sizes_finished)}")
        elif self._in_git_status():
            right.append("git status · Enter jump · e edit")
        elif tab.search:
            state = tab.search
            prefix = "rg" if state.mode == "content" else "search"
            text = f"{prefix}: {state.query}" if state.query else prefix
            if state.running:
                text += " …"
            elif state.truncated:
                text += f" (first {search.LIMIT})"
            right.append(text)
        if tab.marks:
            right.append(f"{len(tab.marks)} selected")
        if self.yanked:
            right.append(f"{len(self.yanked)} {'cut' if self.yank_cut else 'yanked'}")
        if tab.filter:
            right.append(f"filter: {tab.filter}")
        if self.picker and self.picker.filters:
            right.append("type: " + (describe_globs(self.picker.filters) if self.type_filter_on else "all"))
        if self.show_hidden:
            right.append("hidden")
        status = self.git.get(self.git_root) if self.listed_dir else None
        if status and status.branch:
            right.append(f"⎇ {status.branch}")
        if not tab.search:  # results keep their own order
            arrow = "↓" if self.sort_reverse else "↑"
            right.append(f"{SORT_LABELS[self.sort_by]} {arrow}")
        right.append(f"{self.cursor + 1 if self.entries else 0}/{len(self.entries)}")
        self.right_label.set_text("   ".join(right))

    def _update_tabs(self):
        child = self.tabs_box.get_first_child()
        while child:
            nxt = child.get_next_sibling()
            self.tabs_box.remove(child)
            child = nxt
        if len(self.tabs) < 2:
            return
        for i, t in enumerate(self.tabs):
            name = os.path.basename(t.cwd) or "/"
            lbl = Gtk.Label(label=f"{i + 1} {name}")
            lbl.add_css_class("tab")
            if i == self.tab_index:
                lbl.add_css_class("active")
            click = Gtk.GestureClick()
            click.connect("released", lambda *_a, i=i: self.act_tab_switch(i))
            lbl.add_controller(click)
            self.tabs_box.append(lbl)

    # ---------------------------------------------------------------- mouse

    def _on_current_clicked(self, _col, pos):
        self.cursor = pos
        self._cursor_moved(scroll=False)

    def _on_current_activated(self, _col, pos):
        self.cursor = pos
        self._cursor_moved(scroll=False)
        h = self.hovered()
        if self.picker and h and h.is_dir:
            self.cd(h.path)  # double-click descends even when picking directories
        else:
            self.act_open()

    def _on_parent_clicked(self, col, pos):
        e = col.store.get_item(pos)
        if e.is_dir:
            self.cd(e.path)
        else:
            self.cd(os.path.dirname(e.path), focus=e.name)

    def _on_preview_clicked(self, col, pos):
        h = self.hovered()
        e = col.store.get_item(pos)
        if h and h.is_dir:
            self.cd(h.path, focus=e.name)

    # ------------------------------------------------------------- keyboard

    def _on_key(self, _ctrl, keyval, _keycode, state):
        key = key_name(keyval, state)

        if self.prompt_state:
            if key == "<Esc>":
                self._close_prompt(cancel=True)
                return True
            if key == "<Tab>" and self.prompt_state.get("complete"):
                self._complete_path()
                return True
            return False

        if key is None:
            return False

        if self.confirm_cb:
            cb, self.confirm_cb = self.confirm_cb, None
            self.cmd_box.set_visible(False)
            self.cmd_entry.set_visible(True)
            if key in ("y", "Y"):
                cb()
            else:
                self.message("Cancelled")
            return True

        if self.help_panel.get_visible():
            if key in ("<Esc>", "q", "~", "<F1>"):
                self.help_panel.set_visible(False)
            elif key in ("j", "<Down>", "k", "<Up>"):
                adj = self.help_scroll.get_vadjustment()
                adj.set_value(adj.get_value() + (40 if key in ("j", "<Down>") else -40))
            return True

        if self.drives_panel.get_visible():
            if key in ("<Esc>", "q", "h", "<Left>"):
                self.drives_panel.set_visible(False)
            elif key in ("j", "<Down>", "k", "<Up>"):
                self.drives_panel.move(1 if key in ("j", "<Down>") else -1)
            elif key in ("<Enter>", "l", "o", "<Right>"):
                if self.drives_panel.selected():
                    self._open_drive(self.drives_panel.selected())
            elif key == "e":
                if self.drives_panel.selected():
                    self._eject_drive(self.drives_panel.selected())
            elif key == "s":
                self.drives_panel.set_visible(False)
                self.act_connect_server()
            return True

        if self.tailscale_panel.get_visible():
            if key in ("<Esc>", "q", "h", "<Left>"):
                self._cancel_tailscale()
            elif key in ("j", "<Down>", "<Tab>"):
                self.tailscale_panel.move(1)
            elif key in ("k", "<Up>", "<S-Tab>"):
                self.tailscale_panel.move(-1)
            elif key in ("<Enter>", "l", "o", "<Right>"):
                self.tailscale_panel.submit()
            return True

        if key == "<Esc>" and self.keybuf:
            self._reset_keybuf()
            return True

        self.keybuf.append(key)
        kind, result = self.trie.lookup(self.keybuf)
        if kind == "prefix":
            self._show_whichkey(result)
            return True
        self._reset_keybuf()
        if kind == "match":
            action, args = result
            getattr(self, "act_" + action)(*args)
        return True

    def _reset_keybuf(self):
        self.keybuf = []
        self.whichkey.set_visible(False)

    def _show_whichkey(self, hints):
        child = self.whichkey.get_first_child()
        while child:
            nxt = child.get_next_sibling()
            self.whichkey.remove(child)
            child = nxt
        prefix = "".join(self.keybuf)
        for i, (rest, desc) in enumerate(hints):
            k = Gtk.Label(label=prefix + pretty_seq("".join(rest)), xalign=0)
            k.add_css_class("key")
            d = Gtk.Label(label=desc, xalign=0)
            self.whichkey.attach(k, (i % 2) * 2, i // 2, 1, 1)
            self.whichkey.attach(d, (i % 2) * 2 + 1, i // 2, 1, 1)
        self.whichkey.set_visible(True)

    # --------------------------------------------------------------- prompt

    def prompt(self, label, text="", on_submit=None, on_change=None, on_cancel=None,
               select=None, complete=False):
        self.prompt_state = None  # suppress on_change while seeding text
        self.cmd_label.set_text(label)
        self.cmd_entry.set_text(text)
        self.cmd_box.set_visible(True)
        self.cmd_entry.grab_focus()
        if select is not None:
            self.cmd_entry.select_region(*select)
        else:
            self.cmd_entry.set_position(-1)
        self.prompt_state = dict(
            on_submit=on_submit, on_change=on_change, on_cancel=on_cancel, complete=complete
        )

    def _close_prompt(self, cancel=False):
        state = self.prompt_state
        self.prompt_state = None
        self.cmd_box.set_visible(False)
        self.set_focus(None)
        if cancel and state and state["on_cancel"]:
            state["on_cancel"]()

    def _on_prompt_submit(self, entry):
        state = self.prompt_state
        text = entry.get_text()
        self._close_prompt()
        if state and state["on_submit"]:
            state["on_submit"](text)

    def _on_prompt_changed(self, entry):
        if self.prompt_state and self.prompt_state["on_change"]:
            self.prompt_state["on_change"](entry.get_text())

    def confirm(self, label, on_yes):
        self.cmd_label.set_text(label + "  (y/N)")
        self.cmd_entry.set_visible(False)
        self.cmd_box.set_visible(True)
        self.confirm_cb = on_yes

    def _complete_path(self):
        text = self.cmd_entry.get_text()
        expanded = os.path.expanduser(text)
        if not os.path.isabs(expanded):
            expanded = os.path.join(self.tab.cwd, expanded)
        directory, prefix = os.path.split(expanded)
        try:
            names = sorted(
                n for n in os.listdir(directory)
                if n.startswith(prefix) and os.path.isdir(os.path.join(directory, n))
                and (self.show_hidden or prefix.startswith(".") or not n.startswith("."))
            )
        except OSError:
            return
        if not names:
            return
        common = os.path.commonprefix(names)
        completion = common[len(prefix):]
        if len(names) == 1:
            completion += "/"
        elif len(names) > 1 and not completion:
            self.message("  ".join(names[:30]), timeout=6)
        self.cmd_entry.set_text(text + completion)
        self.cmd_entry.set_position(-1)

    # ------------------------------------------------------- running tasks

    def _operation_started(self):
        self.pending_operations += 1
        self.operation_spinner.start()
        self.get_application().hold()

    def _operation_finished(self):
        self.pending_operations -= 1
        if not self.pending_operations:
            self.operation_spinner.stop()
        self.get_application().release()

    def _cancel_transfer(self, *_):
        if self.transfer_progress:
            self.transfer_progress.cancel.set()
            self.transfer_cancel.set_sensitive(False)
            self.transfer_bar.set_text("Cancelling — finishing cleanup…")

    def _refresh_transfer(self):
        progress = self.transfer_progress
        if progress is None:
            return False
        state = progress.snapshot()
        if progress.cancel.is_set():
            self.transfer_bar.set_text("Cancelling — finishing cleanup…")
            return True
        copied, total = state["copied_bytes"], state["total_bytes"]
        finished, count = state["finished_items"], state["total_items"]
        if state["phase"] == "Preparing":
            self.transfer_bar.pulse()
            text = f"Preparing — {state['name']}"
        else:
            processed = copied + state["renamed_bytes"]
            fraction = processed / total if total else finished / max(count, 1)
            self.transfer_bar.set_fraction(min(fraction, 1.0))
            speed = copied / max(time.monotonic() - state["started"], 0.001)
            text = (f"{state['phase']} — {state['name']} · "
                    f"{human_size(processed)} / {human_size(total)} transferred · "
                    f"{human_size(speed)}/s · {count - finished} items remaining")
        self.transfer_bar.set_text(text)
        return True

    def run_task(self, fn, done_msg, then=None, progress=None, focus=None):
        if self.pending_operations:
            self.message("Wait for the current file operation to finish", error=True)
            return
        self._operation_started()
        timer = None
        if progress:
            self.transfer_progress = progress
            self.transfer_cancel.set_sensitive(True)
            self.transfer_bar.set_fraction(0)
            self.transfer_box.set_visible(True)
            self._refresh_transfer()
            timer = GLib.timeout_add(100, self._refresh_transfer)

        def worker():
            try:
                result = fn()
            except Exception as e:
                result = (0, [str(e)])
            GLib.idle_add(finish, result)

        def finish(result):
            if timer is not None:
                GLib.source_remove(timer)
                self.transfer_box.set_visible(False)
                self.transfer_progress = None
            self._operation_finished()
            done, errors = result
            if errors:
                extra = f" (+{len(errors) - 1} more)" if len(errors) > 1 else ""
                self.message(f"{errors[0]}{extra}", error=True, timeout=8)
            elif progress and progress.cancelled:
                self.message(f"Transfer cancelled; {done} item(s) completed", timeout=8)
            else:
                self.message(done_msg(done))
            if then:
                then(result)
            target = focus(result) if callable(focus) else focus
            if target is not None:
                self.reload(focus=target)
            else:
                self.reload()
            return False

        threading.Thread(target=worker, daemon=False).start()

    # ============================================================= actions

    def act_move(self, n):
        if not self.entries:
            return
        self.cursor = max(0, min(len(self.entries) - 1, self.cursor + n))
        self._cursor_moved()

    def act_half_page(self, d):
        self.act_move(d * max(1, self.cur_col.visible_rows() // 2))

    def act_page(self, d):
        self.act_move(d * self.cur_col.visible_rows())

    def act_top(self):
        self.act_move(-len(self.entries))

    def act_bottom(self):
        self.act_move(len(self.entries))

    def act_leave(self):
        if self.tab.search:
            self._end_search()
            return
        cwd = self.tab.cwd
        parent = os.path.dirname(cwd)
        if parent != cwd:
            self.cd(parent, focus=os.path.basename(cwd))

    def act_enter(self):
        h = self.hovered()
        if not h:
            return
        if self.tab.search:
            self._jump(h)
        elif h.locked:
            self.message(f"{h.name} is locked · press cl to unlock")
        elif h.is_dir:
            self.cd(h.path)
        else:
            self.act_open()

    def act_open(self):
        if self.picker:
            self.act_pick()
            return
        h = self.hovered()
        if not h:
            return
        if self.tab.search and not self.tab.marks:
            self._jump(h)
            return
        if h.locked and not self.tab.marks:
            self.message(f"{h.name} is locked · press cl to unlock")
            return
        if h.is_dir and not self.tab.marks:
            self.cd(h.path)
            return
        files = [p for p in self.targets() if not os.path.isdir(p) and not lock.is_locked(p)]
        if not files:
            if h.locked:
                self.message(f"{h.name} is locked · press cl to unlock")
                return
            files = [h.path]
        for p in files:
            self._launch(p, ask=False)

    def act_open_with(self):
        h = self.hovered()
        if h:
            if h.locked:
                self.message(f"{h.name} is locked · press cl to unlock")
                return
            self._launch(h.path, ask=True)

    def act_edit(self):
        """Open the hovered or marked files in $EDITOR inside $ALEXANDRIA_TERMINAL."""
        h = self.hovered()
        if not self.tab.marks:
            if not h:
                return
            if h.locked:
                self.message(f"{h.name} is locked · press cl to unlock")
                return
            if h.is_dir:
                self.message(f"{h.name} is a directory")
                return
            files = [h.path]
        else:
            unlocked = [p for p in self.targets() if not lock.is_locked(p)]
            if not unlocked:
                self.message("Selection is locked · press cl to unlock")
                return
            files = [p for p in unlocked if not os.path.isdir(p)]
            if not files:
                self.message("No files in selection")
                return

        line = None
        if len(files) == 1:
            if h and h.path == files[0]:
                line = getattr(h, "match_line", None)
            else:
                for e in self.entries:
                    if e.path == files[0]:
                        line = getattr(e, "match_line", None)
                        break

        try:
            env = config.shell_env(config.load())
        except config.ConfigError as e:
            self.message(str(e), error=True)
            return
        editor = config.editor_command(env)
        if not editor:
            self.message("Set $EDITOR to edit files", error=True)
            return

        term = env.get("ALEXANDRIA_TERMINAL") or "alacritty"
        cmd = [term, "-e", *editor]
        if line:
            cmd.append(f"+{line}")
        cmd.extend(files)

        try:
            subprocess.Popen(
                cmd, cwd=self.tab.cwd, start_new_session=True,
                env={**env, "ALEXANDRIA_LAUNCHED": "1"},
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        except OSError as e:
            self.message(f"{term}: {e.strerror or e}", error=True)
            return

        editor_name = os.path.basename(editor[0])
        if len(files) == 1:
            target = f"{os.path.basename(files[0])}:{line}" if line else os.path.basename(files[0])
            self.message(f"Editing {target} in {editor_name}")
        else:
            self.message(f"Editing {len(files)} files in {editor_name}")

    def _launch(self, path, ask):
        launcher = Gtk.FileLauncher.new(local_file(path))
        launcher.set_always_ask(ask)

        def done(l, res):
            try:
                l.launch_finish(res)
            except GLib.Error as e:
                if not e.matches(Gtk.dialog_error_quark(), Gtk.DialogError.DISMISSED):
                    self.message(e.message, error=True)

        launcher.launch(self, None, done)
        self.message(f"Opening {os.path.basename(path)}")

    def act_view_pdf(self):
        h = self.hovered()
        if not h:
            return
        if not is_pdf(h.path):
            self.message(f"Not a PDF: {h.name}", error=True)
            return
        page = (
            self.preview.current_pdf_page
            if (
                self.preview.get_visible_child_name() == "pdf"
                and self.preview.current_pdf_entry
                and self.preview.current_pdf_entry.path == h.path
            )
            else 0
        )
        self.open_pdf_viewer(h.path, page)

    def act_view_images(self):
        """Show this listing's images in Pharos; its marks come back as the selection."""
        shown = imageview.image_paths(self.entries)
        if not shown:
            self.message("No images here", error=True)
            return
        if not shutil.which("pharos"):
            h = self.hovered()
            self.message("Pharos isn't installed (pharos/data/install.sh)", error=True)
            if h and h.path in shown:
                self._launch(h.path, ask=False)
            return
        h = self.hovered()
        start = h.path if h and h.path in shown else shown[0]
        tab = self.tab
        before = set(tab.marks)
        try:
            fd, listing = tempfile.mkstemp(prefix="alexandria-pharos-list-")
            os.close(fd)
            fd, marks = tempfile.mkstemp(prefix="alexandria-pharos-marks-")
            os.close(fd)
            imageview.write_paths(listing, shown)
            imageview.write_paths(marks, [p for p in shown if p in before])
            proc = Gio.Subprocess.new(
                ["pharos", "-0", "--files-from", listing, "--start", start, "--marks-file", marks],
                Gio.SubprocessFlags.NONE)
        except (OSError, GLib.Error) as e:
            self.message(f"Can't start Pharos: {getattr(e, 'message', None) or e}", error=True)
            return

        def done(proc, result):
            try:
                proc.wait_finish(result)
                ok = proc.get_if_exited() and proc.get_exit_status() == 0
                returned = imageview.read_paths(marks) if ok else None
            except (OSError, GLib.Error) as e:
                self.message(f"Pharos: {getattr(e, 'message', None) or e}", error=True)
                returned = None
            finally:
                for p in (listing, marks):
                    try:
                        os.unlink(p)
                    except OSError:
                        pass
            if returned is None:
                return  # Q (cancel), a crash, or an error: the selection stays as it was
            # The marks are absolute paths, so they apply even if the tab has
            # moved on; they go to the tab Pharos was opened from.
            tab.marks.clear()
            tab.marks.update(imageview.merged_marks(before, shown, returned))
            if tab is self.tab:
                self._sync_flags()
                self._update_status()
            n = len(set(returned) & set(shown))
            self.message(f"{n} image{'s' * (n != 1)} selected in Pharos")

        proc.wait_async(None, done)
        self.message(f"Viewing {len(shown)} image{'s' * (len(shown) != 1)} in Pharos")

    def open_pdf_viewer(self, path, page_idx=0):
        """In Pergamon when it's installed, at the page the preview is on;
        else in the built-in viewer."""
        if shutil.which("pergamon"):
            try:
                Gio.Subprocess.new(["pergamon", "-P", str(page_idx + 1), path], Gio.SubprocessFlags.NONE)
            except GLib.Error as e:
                self.message(f"Can't start Pergamon: {e.message}", error=True)
            else:
                self.message(f"Opening {os.path.basename(path)} in Pergamon")
            return
        try:
            viewer = PdfViewerWindow(self, path, initial_page=page_idx)
            viewer.present()
        except Exception as e:
            self.message(f"Error opening PDF: {e}", error=True)

    def act_history(self, d):
        tab = self.tab
        if d < 0:
            if not tab.back:
                return
            tab.fwd.append(tab.cwd)
            path = tab.back.pop()
        else:
            if not tab.fwd:
                return
            tab.back.append(tab.cwd)
            path = tab.fwd.pop()
        self.cd(path, push=False)

    def act_preview_scroll(self, n):
        self.preview.scroll(n)

    # goto

    def act_goto(self, path):
        self.cd(path)

    def act_git_root(self):
        root = find_root(self.tab.cwd)
        if root:
            self.cd(root)
        else:
            self.message("Not in a git repository", error=True)

    def _in_git_status(self):
        return isinstance(self.tab.search, GitStatusState)

    def act_git_status(self):
        tab = self.tab
        if self._in_git_status():
            self._end_search()
            return
        if not self.git.enabled:
            self.message("git is not installed", error=True)
            return
        root = find_root(tab.cwd)
        if not root:
            self.message("Not in a git repository", error=True)
            return
        if tab.search:
            tab.search.stop()
        tab.search = GitStatusState(root)
        self.listed_dir = None
        self.visual_anchor = None
        self.reload()
        self.message("Git changed files · Enter jump · e edit · = toggle diff · h leave", timeout=8)

    def act_follow_link(self):
        h = self.hovered()
        if not h or not h.is_link:
            self.message("Not a symbolic link", error=True)
            return
        target = os.path.realpath(h.path)
        if not os.path.lexists(target):
            self.message(f"Broken link → {h.link_target}", error=True)
            return
        if os.path.isdir(target):
            self.cd(target)
        else:
            self.cd(os.path.dirname(target), focus=os.path.basename(target))
        self.message(f"→ {collapse_home(target)}")

    def act_cd_prompt(self):
        start = collapse_home(self.tab.cwd).rstrip("/") + "/"

        def submit(text):
            t = text.strip()
            if not t:
                return
            if t.startswith(("//", "\\\\")) or any(t.startswith(s) for s in ("smb://", "sftp://", "nfs://", "dav://", "davs://", "ftp://")):
                self.connect_server(t)
                return
            p = os.path.expanduser(t)
            if not os.path.isabs(p):
                p = os.path.join(self.tab.cwd, p)
            p = os.path.normpath(p)
            if os.path.isfile(p):
                self.cd(os.path.dirname(p), focus=os.path.basename(p))
            else:
                self.cd(p)

        self.prompt("cd", start, on_submit=submit, complete=True)

    def act_paste_path(self):
        def received(paths, error):
            if error and not paths:
                self.message(error, error=True)
                return
            self._jump_to_paths(paths)

        file_clipboard.read_paths(self.get_clipboard(), received)

    def _jump_to_paths(self, paths):
        picker = self.picker
        if picker and picker.mode == "save":
            if not paths:
                self.message("Clipboard has no valid path", error=True)
                return
            p = paths[0]
            if os.path.isdir(p):
                self.cd(p)
                self.act_save_prompt()
                return
            parent = os.path.dirname(p)
            if os.path.isdir(parent):
                name = os.path.basename(p)
                if name.startswith(".") and not self.show_hidden:
                    self.show_hidden = True
                self.cd(parent, focus=name if os.path.lexists(p) else None)
                self.act_save_prompt(name)
                return
            self.message(f"No such directory: {collapse_home(parent)}", error=True)
            return

        existing = [p for p in paths if os.path.lexists(p)]
        if not existing:
            self.message("Clipboard has no existing local path", error=True)
            return

        # Make sure pasted hidden or filtered targets are visible in the listing.
        if not self.show_hidden and any(os.path.basename(p).startswith(".") for p in existing):
            self.show_hidden = True
        if picker and self.type_filter_on and any(
            not os.path.isdir(p) and not picker.matches(os.path.basename(p)) for p in existing
        ):
            self.type_filter_on = False

        if picker and picker.multiple and len(existing) > 1:
            matched = [p for p in existing if os.path.isdir(p) == picker.wants_dir]
            if not matched:
                self.message(f"No {'directories' if picker.wants_dir else 'files'} on clipboard", error=True)
                return
            self.tab.marks = set(matched)
            first = matched[0]
            parent = os.path.dirname(first)
            if parent != first:
                self.cd(parent, focus=os.path.basename(first))
            else:
                self.cd(first)
            self._refresh_marks()
            self.message(f"Selected {len(matched)} items from clipboard (Enter to choose)")
            return

        p = existing[0]
        if os.path.isdir(p):
            parent = os.path.dirname(p)
            if picker and picker.wants_dir and parent != p:
                self.cd(parent, focus=os.path.basename(p))
            else:
                self.cd(p)
        else:
            self.cd(os.path.dirname(p), focus=os.path.basename(p))

        if picker:
            self.message(f"Ready: {os.path.basename(p) or p} (Enter to choose)")
        else:
            self.message(f"Jumped to {collapse_home(p)}")

    def act_zoxide(self):
        if not shutil.which("zoxide"):
            self.message("zoxide is not installed", error=True)
            return

        def submit(text):
            words = text.split()
            if not words:
                return
            try:
                out = subprocess.run(
                    ["zoxide", "query", "--exclude", self.tab.cwd, "--", *words],
                    capture_output=True, text=True, timeout=3,
                )
            except (OSError, subprocess.TimeoutExpired) as e:
                self.message(str(e), error=True)
                return
            path = out.stdout.strip()
            if out.returncode == 0 and path:
                self.cd(path)
            else:
                self.message(f"zoxide: no match for “{text}”", error=True)

        self.prompt("zoxide", on_submit=submit)

    # selection

    def act_toggle_mark(self):
        h = self.hovered()
        if not h:
            return
        marks = self.tab.marks
        if h.path in marks:
            marks.discard(h.path)
        else:
            marks.add(h.path)
        h.marked = h.path in marks
        self.act_move(1)
        self._update_status()

    def act_visual(self):
        if self.visual_anchor is None:
            if not self.entries:
                return
            self.visual_anchor = self.cursor
            self.visual_base = set(self.tab.marks)
            self._apply_visual()
        else:
            self.visual_anchor = None
        self._update_status()

    def _apply_visual(self):
        lo, hi = sorted((self.visual_anchor, self.cursor))
        hi = min(hi, len(self.entries) - 1)
        self.tab.marks = self.visual_base | {self.entries[i].path for i in range(lo, hi + 1)}
        self._sync_flags()

    def act_mark_all(self):
        self.tab.marks |= {e.path for e in self.entries}
        self._sync_flags()
        self._update_status()

    def act_invert_marks(self):
        self.tab.marks ^= {e.path for e in self.entries}
        self._sync_flags()
        self._update_status()

    def act_escape(self):
        if getattr(self, "tailscale_discovering", False) or (
            getattr(self, "tailscale_panel", None) is not None and self.tailscale_panel.get_visible()
        ):
            was_discovering = getattr(self, "tailscale_discovering", False)
            Window._cancel_tailscale(self)
            if was_discovering:
                self.message("Cancelled")
            return
        tab = self.tab
        if self.picker and not (self.visual_anchor is not None or tab.marks or tab.filter
                                or tab.search or self.find_query):
            self.close()  # nothing left to clear: Esc cancels, like a dialog
            return
        if self.visual_anchor is not None:
            self.visual_anchor = None
        elif tab.marks:
            tab.marks.clear()
            self._sync_flags()
        elif tab.filter:
            tab.filter = ""
            self.reload()
        elif tab.search:
            self._end_search()
        elif self.find_query:
            self.find_query = ""
        self.whichkey.set_visible(False)
        self._update_status()

    # operations

    def _clipboard_changed(self, clipboard):
        self.clip_generation += 1
        if clipboard.get_content() != self.file_clip_provider:
            self.file_clip_provider = None
            self.yanked = []
            self.yank_cut = False
            self._sync_flags()
            self._update_status()

    def act_yank(self, cut, append=False):
        if cut and self._refuse_in_trash():
            return
        targets = self.targets()
        if not targets:
            return
        if append and self.yanked:
            if self.yank_cut != cut:
                self.message("Cannot mix cut and yank (Y clears)", error=True)
                return
            combined = list(self.yanked)
            seen = set(combined)
            added = 0
            for p in targets:
                if p not in seen:
                    combined.append(p)
                    seen.add(p)
                    added += 1
            paths = combined
        else:
            paths = list(targets)
            added = len(paths)
        try:
            self.file_clip_provider = file_clipboard.publish(self.get_clipboard(), paths, cut)
        except ValueError as e:
            self.message(str(e), error=True)
            return
        self.yanked = paths
        self.yank_cut = cut
        self.visual_anchor = None
        self.tab.marks.clear()
        self._sync_flags()
        if append and len(paths) > added:
            if added == 0:
                self.message(f"Already {'cut' if cut else 'yanked'} ({len(paths)} total)")
            else:
                self.message(f"Added {added} to {'cut' if cut else 'yank'} ({len(paths)} total)")
        else:
            self.message(f"{'Cut' if cut else 'Yanked'} {len(paths)} item(s)")
        self._update_status()

    def act_unyank(self):
        if self.file_clip_provider is not None and self.get_clipboard().get_content() == self.file_clip_provider:
            self.get_clipboard().set_content(None)
        self.yanked = []
        self.yank_cut = False
        self._sync_flags()
        self.message("Yank cleared")
        self._update_status()

    def act_paste(self, overwrite):
        if self._refuse_in_trash():
            return
        if self.pending_operations:
            self.message("Wait for the current file operation to finish", error=True)
            return
        dest = self.tab.cwd
        generation = self.clip_generation
        # Also guard closing/repeated paste while the asynchronous read runs.
        self._operation_started()

        def received(sources, cut, error):
            self._operation_finished()
            if generation != self.clip_generation:
                self.message("Clipboard changed; paste again", error=True)
                return
            if error or not sources:
                self.message(error or "No files on clipboard", error=True)
                return

            def then():
                if cut and generation == self.clip_generation:
                    # Retain failed sources for retry, without reusing moved paths.
                    remaining = [p for p in sources if os.path.lexists(p)]
                    if remaining:
                        self.file_clip_provider = file_clipboard.publish(self.get_clipboard(), remaining, True)
                        self.yanked, self.yank_cut = remaining, True
                    else:
                        self.get_clipboard().set_content(None)
                        self.yanked, self.yank_cut = [], False

            self._transfer(sources, dest, cut, overwrite, then)

        file_clipboard.read(self.get_clipboard(), received)

    def act_paste_symlink(self, relative=False):
        if self._refuse_in_trash():
            return
        if self.pending_operations:
            self.message("Wait for the current file operation to finish", error=True)
            return
        dest = self.tab.cwd
        generation = self.clip_generation
        self._operation_started()

        def received(sources, _cut, error):
            self._operation_finished()
            if generation != self.clip_generation:
                self.message("Clipboard changed; paste again", error=True)
                return
            if error or not sources:
                self.message(error or "No files on clipboard", error=True)
                return

            journal = undo.Journal()
            created = []

            def work():
                paths, errors = fileops.symlink_paste(sources, dest, relative=relative, journal=journal)
                created.extend(paths)
                return len(paths), errors

            def finished(_result):
                if created:
                    self.undo.push(f"symlink of {_count(created)}", journal.steps)

            kind = "relative symlink" if relative else "symlink"
            self.run_task(
                work,
                lambda n: f"Created {n} {kind}{'s' * (n != 1)}",
                finished,
            )

        file_clipboard.read(self.get_clipboard(), received)

    def _transfer(self, sources, dest, cut, overwrite=False, then=None):
        """Copy or move sources into dest with progress, recording undo."""
        progress = fileops.TransferProgress()
        journal = undo.Journal()
        verb = "Moved" if cut else "Copied"
        label = f"{'move' if cut else 'copy'} of {_count(sources)}"

        def work():
            result = fileops.paste(sources, dest, cut, overwrite, progress, journal)
            journal.finish()
            return result

        def finished(_result):
            self.undo.push(label, journal.steps)
            if then:
                then()

        self.message(f"{'Moving' if cut else 'Copying'} {len(sources)} item(s)…", timeout=0)
        self.run_task(
            work,
            lambda n: f"{verb} {n} item{'s' * (n != 1)}",
            finished,
            progress=progress,
        )

    # drag and drop

    def _drag_paths(self, entry):
        """A drag from the current column carries the selection if it includes the row."""
        if entry.path in self.tab.marks:
            return sorted(self.tab.marks)
        return [entry.path]

    def _drop_into(self, fallback):
        def dest(entry):
            if entry is not None and entry.is_dir:
                return entry.path
            return fallback()
        return dest

    def _preview_dir(self):
        h = self.hovered()
        return h.path if h and h.is_dir else None

    def _on_drop(self, paths, dest, cut):
        # Moving an item out of the trash takes it out of the trash's records too.
        infos = {p: fileops.trashinfo_for(p) for p in paths} if cut else {}

        def then():
            if cut:
                self.tab.marks.difference_update(paths)
            for p, info in infos.items():
                if info and not os.path.lexists(p):
                    try:
                        os.unlink(info)
                    except OSError:
                        pass

        self._transfer(paths, dest, cut, then=then)

    # the trash view

    def _in_trash(self):
        return isinstance(self.tab.search, TrashState)

    def _refuse_in_trash(self):
        if self._in_trash():
            self.message("Not in the trash: restore (r) or copy (y) items out first", error=True)
            return True
        return False

    def act_trash_view(self):
        if self.picker:
            self.message("The trash isn't available while picking", error=True)
            return
        tab = self.tab
        if self._in_trash():
            self._end_search()
            return
        if tab.search:
            tab.search.stop()
        tab.search = TrashState(tab.cwd)
        self.listed_dir = None
        self.visual_anchor = None
        self.reload()
        self.message("r restore · d/D delete permanently · E empty trash · h leave", timeout=8)

    def _trash_targets(self):
        targets = set(self.targets())
        return [e.trash for e in self.tab.search.results if e.path in targets]

    def _restore(self):
        items = self._trash_targets()
        if not items:
            return
        self.visual_anchor = None
        self.tab.marks.clear()
        restored = []

        def work():
            done, errors, paths = fileops.restore(items)
            restored.extend(paths)
            return done, errors

        def finished(_result):
            self.undo.push(f"restore of {_count([i.original for i in items])}",
                           [undo.Made(p) for p in restored])
            renamed = [p for p, i in zip(restored, items) if p != i.original]
            if renamed:
                self.message(f"Restored; {os.path.basename(renamed[0])} got a new name because "
                             f"the original spot was taken" + (f" (+{len(renamed) - 1} more)" if len(renamed) > 1 else ""),
                             timeout=8)

        self.run_task(work, lambda n: f"Restored {n} item{'s' * (n != 1)}", finished)

    def _delete_trashed(self):
        items = self._trash_targets()
        if not items:
            return
        what = os.path.basename(items[0].original) if len(items) == 1 else f"{len(items)} items"

        def yes():
            self.visual_anchor = None
            self.tab.marks.clear()

            def deleted(result):
                if result[0]:
                    self.undo.push_irreversible(f"permanent delete of {what}",
                                                "permanent deletes can't be undone")

            self.run_task(lambda: fileops.delete_from_trash(items),
                          lambda n: f"Deleted {n} item{'s' * (n != 1)}", deleted)

        self.confirm(f"Permanently delete {what}?", yes)

    def act_empty_trash(self):
        if not self._in_trash():
            self.message("Open the trash (gT) to empty it", error=True)
            return
        n = len(self.tab.search.results)
        if not n:
            self.message("Trash is empty")
            return

        def yes():
            self.visual_anchor = None
            self.tab.marks.clear()

            def emptied(result):
                if result[0]:
                    self.undo.push_irreversible("emptying of the trash", "permanent deletes can't be undone")

            self.run_task(fileops.empty_trash, lambda n: f"Emptied the trash ({n} item{'s' * (n != 1)})",
                          emptied)

        self.confirm(f"Permanently delete all {n} item{'s' * (n != 1)} in the trash?", yes)

    def act_trash(self):
        if self._in_trash():
            self._delete_trashed()
            return
        targets = self.targets()
        if not targets:
            return
        self.visual_anchor = None
        self.tab.marks.clear()
        journal = undo.Journal()

        def work():
            result = fileops.trash(targets, journal)
            journal.finish()
            return result

        self.run_task(work, lambda n: f"Trashed {n} item{'s' * (n != 1)}",
                      lambda _r: self.undo.push(f"trash of {_count(targets)}", journal.steps))

    def act_delete(self):
        if self._in_trash():
            self._delete_trashed()
            return
        targets = self.targets()
        if not targets:
            return
        what = os.path.basename(targets[0]) if len(targets) == 1 else f"{len(targets)} items"

        def yes():
            self.visual_anchor = None
            self.tab.marks.clear()
            def deleted(result):
                if result[0]:
                    self.undo.push_irreversible(f"permanent delete of {_count(targets)}",
                                                "permanent deletes can't be undone")

            self.run_task(lambda: fileops.delete(targets), lambda n: f"Deleted {n} item{'s' * (n != 1)}",
                          deleted)

        self.confirm(f"Permanently delete {what}?", yes)

    def act_create(self):
        if self._refuse_in_trash():
            return

        def submit(name):
            name = name.strip()
            if not name:
                return
            try:
                focus, created = fileops.create(self.tab.cwd, name)
            except OSError as e:
                self.message(str(e.strerror or e), error=True)
                return
            self.undo.push(f"creation of {name}", [undo.Made(created)])
            self.reload(focus=focus)
            self.message(f"Created {name}")

        self.prompt("Create", on_submit=submit)

    def act_rename(self):
        if self._in_trash():
            self._restore()
            return
        if len(self.targets()) > 1:
            self._bulk_rename(self.targets())
            return
        h = self.hovered()
        if not h:
            return
        stem, _ = os.path.splitext(h.name)
        end = len(stem) if stem and not h.is_dir else len(h.name)

        def submit(new):
            new = new.strip()
            if not new or new == h.name:
                return
            try:
                focus = fileops.rename(h.path, new)
            except OSError as e:
                self.message(str(e.strerror or e), error=True)
                return
            renamed = os.path.join(os.path.dirname(h.path), focus)
            self.undo.push(f"rename of {h.name}", [undo.Renamed(h.path, renamed)])
            if self.tab.search:
                self._search_replace(h.path, renamed)
                self.reload(focus=renamed)
            else:
                self.reload(focus=focus)

        self.prompt("Rename", h.name, on_submit=submit, select=(0, end))

    def _bulk_rename(self, paths):
        """Edit the names in $EDITOR in a terminal, then rename to match."""
        if self.bulk_renaming:
            self.message("Already editing names; finish in the editor first", error=True)
            return
        if any("\n" in p for p in paths):
            self.message("Can't bulk rename names containing a newline", error=True)
            return
        base = self.tab.cwd
        try:
            env = config.shell_env(config.load())
        except config.ConfigError as e:
            self.message(str(e), error=True)
            return
        editor = config.editor_command(env)
        if not editor:
            self.message("Set $EDITOR to bulk rename", error=True)
            return
        original = "".join(os.path.relpath(p, base) + "\n" for p in paths)
        fd, tmp = tempfile.mkstemp(prefix="alexandria-rename-", suffix=".txt")
        with os.fdopen(fd, "w") as f:
            f.write(original)
        term = os.environ.get("ALEXANDRIA_TERMINAL", "alacritty")
        tab = self.tab
        self.bulk_renaming = True
        self.message(f"Renaming {len(paths)} items in {os.path.basename(editor[0])}: "
                     "save and quit to apply, quit without saving to cancel", timeout=0)

        def worker():
            error = text = None
            try:
                subprocess.run([term, "-e", *editor, tmp], env=env, start_new_session=True,
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL)
                with open(tmp) as f:
                    text = f.read()
            except OSError as e:
                error = f"{term}: {e.strerror or e}"
            finally:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
            GLib.idle_add(edited, text, error)

        def edited(text, error):
            self.bulk_renaming = False
            if error:
                self.message(error, error=True)
                return False
            if text == original:
                self.message("No names changed")
                return False
            try:
                pairs = fileops.plan_bulk_rename(paths, text, base)
            except ValueError as e:
                self.message(str(e), error=True, timeout=8)
                return False
            if not pairs:
                self.message("No names changed")
                return False
            done = []

            def work():
                renamed, errors = fileops.bulk_rename(pairs)
                done.extend(renamed)
                return len(renamed), errors

            def finished(_result):
                if done:
                    self.undo.push(f"rename of {len(done)} items", [undo.BulkRenamed(done)])
                if tab.search and not self._in_trash():
                    for old, new in done:
                        self._search_replace(old, new)
                tab.marks.difference_update(old for old, _new in done)

            self.run_task(work, lambda n: f"Renamed {n} item{'s' * (n != 1)}", finished)
            return False

        threading.Thread(target=worker, daemon=True).start()

    def act_undo(self):
        if self.pending_operations:
            self.message("Wait for the current file operation to finish", error=True)
            return
        group = self.undo.peek()
        if group is None:
            self.message("Nothing to undo")
            return
        if group.irreversible:
            self.undo.groups.remove(group)
            self.message(f"Can't undo the {group.label}: {group.irreversible}. "
                         "Press u again to undo earlier changes.", error=True, timeout=8)
            return
        total = len(group.steps)
        progress = fileops.TransferProgress()

        def done_msg(n):
            return f"Undid the {group.label}" if n == total else f"Undid {n} of {total} steps of the {group.label}"

        self.run_task(lambda: undo.revert(group, progress), done_msg,
                      lambda result: self.undo.reverted(group, result[0]),
                      progress=progress if group.needs_progress() else None)

    def _kill_shell_proc(self, proc):
        if proc is None or proc.poll() is not None:
            return
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        except OSError:
            try:
                proc.terminate()
            except OSError:
                pass
        def force_kill():
            try:
                proc.wait(timeout=0.2)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                except OSError:
                    try:
                        proc.kill()
                    except OSError:
                        pass
        threading.Thread(target=force_kill, daemon=True).start()

    def _run_shell_process(
        self, argv, cmd, cwd=None, env=None, done_msg=None, success_output=None, use_pty=False,
    ):
        if self.shell_proc is not None and self.shell_proc.poll() is None:
            self._kill_shell_proc(self.shell_proc)
            self.shell_proc = None

        self.shell_gen += 1
        gen = self.shell_gen
        self.shell_killed = False
        self.preview.show_shell(cmd)
        self.message(f"$ {cmd}", timeout=0)

        master_fd = None
        slave_fd = None
        proc_env = env
        if use_pty:
            try:
                master_fd, slave_fd = pty.openpty()
                cols = self.preview.shell_columns()
                fcntl.ioctl(slave_fd, termios.TIOCSWINSZ, struct.pack("HHHH", 24, cols, 0, 0))
            except OSError:
                if master_fd is not None:
                    os.close(master_fd)
                if slave_fd is not None:
                    os.close(slave_fd)
                master_fd = slave_fd = None
            else:
                proc_env = dict(os.environ if env is None else env)
                if proc_env.get("TERM", "") in ("", "dumb"):
                    proc_env["TERM"] = "xterm-256color"

        try:
            proc = subprocess.Popen(
                argv, cwd=cwd, env=proc_env,
                stdin=subprocess.DEVNULL,
                stdout=slave_fd if slave_fd is not None else subprocess.PIPE,
                stderr=slave_fd if slave_fd is not None else subprocess.STDOUT,
                start_new_session=True,
            )
        except OSError as e:
            if master_fd is not None:
                os.close(master_fd)
            if slave_fd is not None:
                os.close(slave_fd)
            msg = str(e)
            self.preview.append_shell_output(msg + "\n")
            self.preview.finish_shell(None, error=msg)
            self.message(msg, error=True)
            return

        if slave_fd is not None:
            os.close(slave_fd)

        self.shell_proc = proc

        def worker():
            read_fd = master_fd if master_fd is not None else proc.stdout.fileno()
            decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
            try:
                while True:
                    chunk = os.read(read_fd, 4096)
                    if not chunk:
                        break
                    text = decoder.decode(chunk)
                    if text:
                        GLib.idle_add(on_chunk, gen, text)
            except OSError:
                pass
            finally:
                tail = decoder.decode(b"", final=True)
                if tail:
                    GLib.idle_add(on_chunk, gen, tail)
                try:
                    if master_fd is not None:
                        os.close(master_fd)
                    else:
                        proc.stdout.close()
                except OSError:
                    pass
                rc = proc.wait()
                GLib.idle_add(on_done, gen, proc, rc)

        def on_chunk(g, text):
            if g == self.shell_gen and self.preview.shell_active:
                self.preview.append_shell_output(text)
            return False

        def on_done(g, p, rc):
            if self.shell_proc is p:
                self.shell_proc = None
            if g != self.shell_gen or not self.preview.shell_active:
                return False
            killed = self.shell_killed
            if not killed and rc == 0 and success_output:
                if self.preview.shell_has_partial_line():
                    self.preview.append_shell_output("\n")
                self.preview.append_shell_output(success_output)
            self.preview.finish_shell(rc, killed=killed)
            if killed:
                self.message(f"Killed: {cmd}", error=True, timeout=4)
            else:
                msg = f"exit {rc}: {cmd}" if rc else (done_msg or f"Done: {cmd}")
                self.message(msg, error=rc != 0, timeout=8)
            return False

        threading.Thread(target=worker, daemon=True).start()

    def act_shell(self):
        targets = self.targets()
        cwd = self.tab.cwd

        def submit(cmd):
            if not cmd.strip():
                return
            try:
                env = config.shell_env(config.load())
            except config.ConfigError as e:
                self.message(str(e), error=True)
                return
            Window._run_shell_process(
                self, ["/bin/sh", "-c", cmd, "sh", *targets], cmd, cwd=cwd, env=env,
            )

        self.prompt("Shell  ($@ = selection)", on_submit=submit)

    def act_dismiss_shell(self):
        proc = self.shell_proc
        running = proc is not None and proc.poll() is None
        if not running and not self.preview.shell_active:
            return
        self.shell_gen += 1
        if running:
            self.shell_killed = True
            self.shell_proc = None
            self._kill_shell_proc(proc)
            self.message("Shell command killed")
        else:
            self.message("")
        self.preview.hide_shell()
        self.preview.show_entry(self.hovered(), self._preview_dir_loader)

    def act_terminal(self):
        term = os.environ.get("ALEXANDRIA_TERMINAL", "alacritty")
        try:
            subprocess.Popen(
                [term], cwd=self.tab.cwd, start_new_session=True,
                env={**os.environ, "ALEXANDRIA_LAUNCHED": "1"},
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        except OSError as e:
            self.message(f"{term}: {e.strerror or e}", error=True)
            return
        self.message(f"Opened {term} in {collapse_home(self.tab.cwd)}")

    def act_copy_path(self, kind):
        targets = self.targets()
        if not targets:
            return
        if kind == "dir":
            items = [self.tab.cwd]
        elif kind == "name":
            items = [os.path.basename(p) for p in targets]
        elif kind == "stem":
            items = [os.path.splitext(os.path.basename(p))[0] for p in targets]
        else:
            items = targets
        text = "\n".join(items)
        value = GObject.Value(GObject.TYPE_STRING, text)
        self.get_clipboard().set_content(Gdk.ContentProvider.new_for_value(value))
        self.message(f"Copied: {text if len(items) == 1 else f'{len(items)} paths'}")

    def act_toggle_lock(self):
        if self._refuse_in_trash():
            return
        targets = self.targets()
        if not targets:
            return
        op, paths = lock.plan_toggle(targets)
        verb = "Locking" if op == "lock" else "Unlocking"
        past = "Locked" if op == "lock" else "Unlocked"
        cancelled = False

        def work():
            nonlocal cancelled
            try:
                if op == "lock":
                    return lock.lock_paths(paths)
                return lock.unlock_paths(paths)
            except lock.AuthCancelled:
                cancelled = True
                return 0, []

        def done_msg(n):
            if cancelled:
                return "Cancelled"
            return f"{past} {_count(paths)}" if n == len(paths) else f"{past} {n} item{'s' * (n != 1)}"

        def then(result):
            done, _errors = result
            if done:
                self.tab.marks.difference_update(paths)
                self._sync_flags()

        self.message(f"{verb} {_count(paths)}…", timeout=0)
        self.run_task(work, done_msg, then=then)

    def _cancel_tailscale(self):
        self.tailscale_gen = getattr(self, "tailscale_gen", 0) + 1
        self.tailscale_discovering = False
        if getattr(self, "tailscale_panel", None) is not None:
            self.tailscale_panel.set_visible(False)

    def _finish_tailscale_discovery(self, gen, files, devices, err):
        if getattr(self, "closed", False) or gen != getattr(self, "tailscale_gen", 0):
            return False
        self.tailscale_discovering = False
        if err:
            self.message(err, error=True)
            return False
        if not devices:
            self.message("No Tailscale devices available", error=True)
            return False
        self.message("")
        self.help_panel.set_visible(False)
        self.drives_panel.set_visible(False)
        self.tailscale_panel.open(files, devices)
        return False

    def act_tailscale(self):
        if self.tailscale_panel.get_visible():
            Window._cancel_tailscale(self)
            return
        Window._cancel_tailscale(self)
        targets = self.targets()
        if not targets:
            self.message("No files selected", error=True)
            return
        if any(os.path.isdir(p) for p in targets):
            self.message("Tailscale file cp only sends files, not directories", error=True)
            return
        try:
            env = config.shell_env(config.load())
        except config.ConfigError as e:
            self.message(str(e), error=True)
            return
        files = list(targets)
        gen = self.tailscale_gen
        self.tailscale_discovering = True
        self.message("Looking up Tailscale devices…", timeout=0)

        def worker():
            devices, err = tailscale.list_targets(env=env)
            GLib.idle_add(Window._finish_tailscale_discovery, self, gen, files, devices, err)

        threading.Thread(target=worker, daemon=True).start()

    def _send_tailscale(self, files, target):
        if not files or target is None:
            return
        try:
            env = config.shell_env(config.load())
        except config.ConfigError as e:
            self.message(str(e), error=True)
            return
        cmd = tailscale.format_command(files, target)
        argv = ["tailscale", "file", "cp", "--", *files, target.target_arg]
        n = len(files)
        Window._run_shell_process(
            self, argv, cmd, cwd=self.tab.cwd, env=env,
            done_msg=f"Sent {_count(files)} to {target.name}",
            success_output=f"Successfully sent {n} file{'s' * (n != 1)} to {target.name}\n",
            use_pty=True,
        )

    def act_tailscale_receive(self):
        if self._refuse_in_trash():
            return
        if self.pending_operations:
            self.message("Wait for the current file operation to finish", error=True)
            return
        try:
            env = config.shell_env(config.load())
        except config.ConfigError as e:
            self.message(str(e), error=True)
            return
        dest = self.tab.cwd
        tab = self.tab
        received = []

        def work():
            paths, err = tailscale.receive(dest, env=env)
            received.extend(paths)
            return len(paths), [err] if err else []

        def done_msg(n):
            if not n:
                return "No pending Taildrop files"
            return f"Received {_count(received)} from Taildrop"

        def then(_result):
            if received:
                self.undo.push(
                    f"Taildrop receive of {_count(received)}",
                    [undo.Made(p) for p in received],
                )

        def focus(_result):
            if not received:
                return None
            name = os.path.basename(received[0])
            if self.tab is tab and self.tab.cwd == dest and not self.tab.search:
                return name
            tab.mem[dest] = name
            return None

        self.message("Receiving from Taildrop…", timeout=0)
        self.run_task(work, done_msg, then=then, focus=focus)

    # find & filter

    def _find(self, query, direction, start):
        n = len(self.entries)
        if not query or not n:
            return None
        for step in range(n):
            i = (start + direction * step) % n
            if smart_match(query, self.entries[i].name):
                return i
        return None

    def act_find(self):
        origin = self.cursor

        def change(q):
            i = self._find(q, 1, origin)
            if i is not None:
                self.cursor = i
                self._cursor_moved()

        def submit(q):
            self.find_query = q

        def cancel():
            self.cursor = origin
            self._cursor_moved()

        self.prompt("Find", on_submit=submit, on_change=change, on_cancel=cancel)

    def act_find_next(self, d):
        if not self.find_query:
            return
        i = self._find(self.find_query, d, self.cursor + d)
        if i is None:
            self.message(f"No match for “{self.find_query}”", error=True)
            return
        self.cursor = i
        self._cursor_moved()

    def act_search(self, initial_query=""):
        tab = self.tab
        if self._in_trash():
            tab.search = None
            self.listed_dir = None
        state = tab.search
        fresh = state is None or state.mode != "name"
        if fresh:
            if state:
                state.stop()
            state = tab.search = SearchState(tab.cwd, mode="name")
            self._show_search()
        original = initial_query or state.query

        def change(q):
            if self.search_source:
                GLib.source_remove(self.search_source)
            self.search_source = GLib.timeout_add(150, run, q)

        def run(q):
            self.search_source = 0
            if tab.search is state:
                self._run_search(q)
            return False

        def submit(q):
            if self.search_source:  # submitted before the debounce fired
                GLib.source_remove(self.search_source)
                run(q)
            if not q.strip() and tab.search is state:
                self._end_search()

        def cancel():
            if self.search_source:
                GLib.source_remove(self.search_source)
                self.search_source = 0
            if tab.search is not state:
                return
            if fresh:
                self._end_search()
            elif state.query != original:
                self._run_search(original)

        self.prompt("Search", original, on_submit=submit, on_change=change, on_cancel=cancel)
        if initial_query:
            self._run_search(initial_query)

    def act_search_content(self, initial_query=""):
        tab = self.tab
        if self._in_trash():
            tab.search = None
            self.listed_dir = None
        state = tab.search
        fresh = state is None or state.mode != "content"
        if fresh:
            if state:
                state.stop()
            state = tab.search = SearchState(tab.cwd, mode="content")
            self._show_search()
        original = initial_query or state.query

        def change(q):
            if self.search_source:
                GLib.source_remove(self.search_source)
            self.search_source = GLib.timeout_add(150, run, q)

        def run(q):
            self.search_source = 0
            if tab.search is state:
                self._run_search(q)
            return False

        def submit(q):
            if self.search_source:  # submitted before the debounce fired
                GLib.source_remove(self.search_source)
                run(q)
            if not q.strip() and tab.search is state:
                self._end_search()

        def cancel():
            if self.search_source:
                GLib.source_remove(self.search_source)
                self.search_source = 0
            if tab.search is not state:
                return
            if fresh:
                self._end_search()
            elif state.query != original:
                self._run_search(original)

        self.prompt("Ripgrep", original, on_submit=submit, on_change=change, on_cancel=cancel)
        if initial_query:
            self._run_search(initial_query)

    def _run_search(self, query):
        state = self.tab.search
        state.stop()
        state.query = query
        state.results = []
        state.error = None
        state.truncated = False
        if query:
            state.running = True
            if state.mode == "content":
                state.job = search.ContentSearch(state.root, query, self.show_hidden,
                                                 self._search_batch, self._search_done).start()
            else:
                dirs_only = bool(self.picker and self.picker.wants_dir)
                state.job = search.Search(state.root, query, self.show_hidden, dirs_only,
                                          self._search_batch, self._search_done).start()
        self._show_search()

    def _show_search(self):
        self.entries = self._search_entries()
        self.cursor = 0
        self.listed_dir = self.tab.cwd
        self.cur_col.set_entries(self.entries, 0 if self.entries else -1, self._search_placeholder())
        self._cursor_moved(scroll=False)

    def _search_entries(self):
        """The current tab's results still on disk, flagged and filtered.
        Missing ones are hidden rather than dropped, so undoing a trash
        brings them back."""
        results = [e for e in self.tab.search.results if os.path.lexists(e.path)]
        return self._visible(self._flag(results))

    def _search_placeholder(self):
        state = self.tab.search
        if isinstance(state, TrashState):
            return "Trash is empty"
        if isinstance(state, LargestState):
            if self.dirsize_proc:
                return "scanning folder sizes…"
            if not self.sizes_finished:
                return "No folder sizes yet: R scans now"
            return "No scanned folders below here (R rescans)"
        if isinstance(state, GitStatusState):
            return "Working tree clean"
        if state.error:
            return state.error
        if not state.query:
            return "type to search file contents" if state.mode == "content" else "type to search below this folder"
        return "searching…" if state.running else "no results"

    def _search_state(self, job):
        return next((t.search for t in self.tabs if t.search and t.search.job is job), None)

    def _search_batch(self, job, batch):
        state = self._search_state(job)
        if state is None:
            return
        state.results.extend(batch)
        if state is not self.tab.search:
            return
        rows = self._visible(self._flag(batch))
        first = not self.entries
        self.entries.extend(rows)
        self.cur_col.append_entries(rows)
        if first and self.entries:
            self.cursor = 0
            self.cur_col.set_cursor(0)
            self._cursor_moved(scroll=False)
        else:
            self._update_status()

    def _search_done(self, job, error, truncated):
        state = self._search_state(job)
        if state is None:
            return
        state.job = None
        state.running = False
        state.error = error
        state.truncated = truncated
        sort_results(state.results)
        if state is not self.tab.search:
            return
        h = self.hovered()
        self.entries = self._search_entries()
        self.cursor = next((i for i, e in enumerate(self.entries) if h and e.path == h.path), 0)
        self.cur_col.set_entries(self.entries, self.cursor if self.entries else -1,
                                 self._search_placeholder())
        self._cursor_moved(scroll=False)
        self._git_apply(self.cur_col)

    def _search_replace(self, old, new):
        state = self.tab.search
        for i, e in enumerate(state.results):
            if e.path == old:
                entry = Entry.from_path(new)
                if entry:
                    entry.label = os.path.join(os.path.dirname(e.label), entry.name)
                    state.results[i] = entry
                return

    def _end_search(self):
        tab = self.tab
        tab.search.stop()
        tab.search = None
        self.listed_dir = None
        self.reload()

    def _jump(self, entry):
        """Leave search for the result's folder, with the cursor on it."""
        if self._in_trash():
            if entry.is_dir:
                self.message("Restore it (r) to open it")
            else:
                self._launch(entry.path, ask=False)
            return
        largest = self._in_largest()
        self.tab.search.stop()
        self.tab.search = None
        self.listed_dir = None
        if largest:
            self.cd(entry.path)  # into the folder, to see what's taking the space
        else:
            self.cd(os.path.dirname(entry.path), focus=entry.name)

    def act_filter(self):
        tab = self.tab
        original = tab.filter

        def change(q):
            tab.filter = q
            self.reload()

        def cancel():
            tab.filter = original
            self.reload()

        self.prompt("Filter", tab.filter, on_change=change, on_cancel=cancel)

    # sort & view

    def act_sort(self, by, reverse):
        self.sort_by = by
        self.sort_reverse = reverse
        self.reload()
        self.message(f"Sort: {SORT_LABELS[by]}{' (reverse)' if reverse else ''}")

    def act_toggle_dirs_first(self):
        self.dirs_first = not self.dirs_first
        self.reload()
        self.message(f"Directories first: {'on' if self.dirs_first else 'off'}")

    def act_toggle_hidden(self):
        self.hidden_btn.set_active(not self.show_hidden)

    def _set_hidden(self, on):
        if on == self.show_hidden:
            return
        self.show_hidden = on
        if self.tab.search and self.tab.search.query:
            self._run_search(self.tab.search.query)
        self.reload()
        self.message("Showing hidden files" if on else "Hiding hidden files")

    def act_toggle_diff(self):
        self.preview.show_diff = not self.preview.show_diff
        h = self.hovered()
        if h and not h.is_dir:
            self.preview.show_entry(h, self._preview_dir_loader)
        self.message("Showing git diffs" if self.preview.show_diff else "Hiding git diffs")

    def act_refresh(self):
        if self._in_largest():
            self._rescan_sizes()
            return
        self.reload()
        self.message("Refreshed")

    # folder sizes

    def _in_largest(self):
        return isinstance(self.tab.search, LargestState)

    def act_largest(self):
        tab = self.tab
        if self._in_largest():
            self._end_search()
            return
        if tab.search:
            tab.search.stop()
        tab.search = LargestState(tab.cwd)
        self.listed_dir = None
        self.visual_anchor = None
        self.reload()
        self.message("Folders holding the most data directly inside them · l enter · R rescan · h leave",
                     timeout=8)

    def _rescan_sizes(self):
        """Run `alexandria.dirsize scan` at low priority, then reload."""
        if self.dirsize_proc:
            self.message("Already scanning folder sizes")
            return
        argv = [sys.executable, "-m", "alexandria.dirsize", "scan", "-q"]
        if shutil.which("ionice"):
            argv = ["ionice", "-c", "3"] + argv
        if shutil.which("nice"):
            argv = ["nice", "-n", "19"] + argv
        launcher = Gio.SubprocessLauncher.new(Gio.SubprocessFlags.STDERR_PIPE)
        package_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        launcher.setenv("PYTHONPATH", os.pathsep.join(
            p for p in (package_root, os.environ.get("PYTHONPATH")) if p), True)
        try:
            proc = launcher.spawnv(argv)
        except GLib.Error as e:
            self.message(f"Can't scan folder sizes: {e.message}", error=True)
            return
        self.dirsize_proc = proc
        started = time.monotonic()

        def done(proc, result):
            try:
                _, _, err = proc.communicate_utf8_finish(result)
                ok = proc.get_if_exited() and proc.get_exit_status() == 0
            except GLib.Error as e:
                ok, err = False, e.message
            self.dirsize_proc = None
            if ok:
                self.message(f"Scanned folder sizes in {time.monotonic() - started:.0f}s")
            else:
                self.message(f"Folder size scan failed: {(err or '').strip()}", error=True)
            self.reload()

        proc.communicate_utf8_async(None, None, done)
        self.message("Scanning folder sizes in the background…")
        self.reload()

    # tabs

    def _save_cursor(self):
        h = self.hovered()
        if h and not self.tab.search:
            self.tab.mem[self.tab.cwd] = h.name

    def act_tab_new(self):
        self._save_cursor()
        self.tabs.insert(self.tab_index + 1, Tab(self.tab.cwd, self.tab.mem))
        self.tab_index += 1
        self.load_tab()

    def act_tab_close(self):
        if len(self.tabs) == 1:
            self.act_quit()
            return
        if self.tab.search:
            self.tab.search.stop()
        del self.tabs[self.tab_index]
        self.tab_index = min(self.tab_index, len(self.tabs) - 1)
        self.load_tab()

    def act_tab_switch(self, i):
        if i >= len(self.tabs) or i == self.tab_index:
            return
        self._save_cursor()
        self.tab_index = i
        self.load_tab()

    def act_tab_cycle(self, d):
        if len(self.tabs) > 1:
            self.act_tab_switch((self.tab_index + d) % len(self.tabs))

    # picker

    def act_pick(self):
        picker = self.picker
        if not picker:
            return
        h = self.hovered()
        if picker.mode == "save":
            if h and h.is_dir:
                self.cd(h.path)
            else:
                if h and self.tab.search:
                    self._jump(h)  # save next to the result, not in the search root
                self.act_save_prompt(h.name if h else None)
            return
        marks = self.tab.marks
        if marks:
            paths = [p for p in sorted(marks) if os.path.isdir(p) == picker.wants_dir]
            if not paths:
                self.message(f"No {'directories' if picker.wants_dir else 'files'} selected", error=True)
                return
            self._finish_pick(paths)
        elif picker.wants_dir:
            self._finish_pick([h.path if h and h.is_dir else self.tab.cwd])
        elif h and h.is_dir:
            self.cd(h.path)
        elif h:
            self._finish_pick([h.path])

    def act_pick_cwd(self):
        self._finish_pick([self.tab.cwd])

    def act_save_prompt(self, name=None):
        picker = self.picker
        if name is None:
            name = picker.name
        stem = os.path.splitext(name)[0]

        def submit(text):
            text = text.strip()
            if not text:
                return
            path = os.path.normpath(os.path.join(self.tab.cwd, os.path.expanduser(text)))
            if os.path.isdir(path):
                self.cd(path)
                self.act_save_prompt()  # typed a folder: go there, keep asking for the name
                return
            parent = os.path.dirname(path)
            if not os.path.isdir(parent):
                self.message(f"No such directory: {collapse_home(parent)}", error=True)
                self.act_save_prompt(text)
                return
            picker.name = os.path.basename(path)
            if os.path.lexists(path):
                self.confirm(f"Overwrite {picker.name}?", lambda: self._finish_pick([path]))
            else:
                self._finish_pick([path])

        def cancel():
            # Keep what was typed for the next Ctrl-s.
            picker.name = self.cmd_entry.get_text().strip() or picker.name
            self.message("Ctrl-s to save · q to cancel")

        self.prompt("Save as", name, on_submit=submit, on_cancel=cancel,
                    select=(0, len(stem)), complete=True)

    def _finish_pick(self, paths):
        if len(paths) > 1 and not self.picker.multiple:
            self.message("Only one item can be chosen (Esc clears the selection)", error=True)
            return
        self.picker.result = paths
        self.close()

    def _attach_to_parent(self, *_):
        """Make the picker transient for the app that asked (Wayland, via xdg-foreign)."""
        kind, _, handle = self.picker.parent_window.partition(":")
        if kind != "wayland" or not handle:
            return
        try:
            import gi

            gi.require_version("GdkWayland", "4.0")
            from gi.repository import GdkWayland

            surface = self.get_surface()
            if isinstance(surface, GdkWayland.WaylandToplevel):
                surface.set_transient_for_exported(handle)
        except (ImportError, ValueError):
            pass

    def _on_pick_button(self, *_):
        if self.prompt_state:
            self._on_prompt_submit(self.cmd_entry)
        elif self.confirm_cb:
            return
        elif self.picker.mode == "save":
            self.act_save_prompt()
        else:
            self.act_pick()

    def act_toggle_type_filter(self):
        self.type_filter_on = not self.type_filter_on
        self.reload()
        self.message("File type filter " + ("on" if self.type_filter_on else "off"))

    # app

    def act_help(self):
        self.drives_panel.set_visible(False)
        self._cancel_tailscale()
        self.help_panel.set_visible(not self.help_panel.get_visible())

    # drives

    def act_drives(self):
        if self.drives_panel.get_visible():
            self.drives_panel.set_visible(False)
            return
        self.help_panel.set_visible(False)
        self._cancel_tailscale()
        self.drives_panel.refresh()
        self.drives_panel.set_visible(True)

    def act_connect_server(self):
        self.help_panel.set_visible(False)
        self.drives_panel.set_visible(False)
        self._cancel_tailscale()

        def submit(uri):
            self.connect_server(uri)

        self.prompt("server", "smb://", on_submit=submit)

    def connect_server(self, uri):
        norm = drives.normalize_uri(uri)
        if not norm:
            return
        self.message(f"Connecting to {norm}…", timeout=0)

        def done(path, error):
            if error:
                self.message(f"Couldn't connect: {error}", error=True, timeout=8)
            elif path:
                self._clear_message()
                self.cd(path)
            else:
                self.message("Cancelled")

        drives.mount_uri(norm, self, done)

    def _drives_changed(self):
        if self.drives_panel.get_visible():
            self.drives_panel.refresh()

    def _open_drive(self, item):
        if item.path:
            self.drives_panel.set_visible(False)
            self.cd(item.path)
            return
        if not (item.volume and item.volume.can_mount()):
            self.message(f"{item.name} can't be mounted", error=True)
            return
        self.message(f"Mounting {item.name}…", timeout=0)

        def done(path, error):
            if error:
                self.message(f"Couldn't mount {item.name}: {error}", error=True, timeout=8)
            elif path:
                self._clear_message()
                self.drives_panel.set_visible(False)
                self.cd(path)
            else:
                self.message("Cancelled")

        drives.mount(item.volume, self, done)

    def _eject_drive(self, item):
        method = item.eject_method()
        if method is None:
            self.message(f"{item.name} isn't mounted", error=True)
            return
        ejecting = method[1] == "eject_with_operation"
        self.message(f"{'Ejecting' if ejecting else 'Unmounting'} {item.name}…", timeout=0)

        def done(error):
            if error:
                self.message(f"Couldn't {'eject' if ejecting else 'unmount'} {item.name}: {error}",
                             error=True, timeout=8)
            elif ejecting:
                self.message(f"{item.name} can be safely removed", timeout=8)
            else:
                self.message(f"Unmounted {item.name}")

        drives.eject(item, self, done)

    def _on_mount_added(self, _monitor, mount):
        self._drives_changed()
        path = mount.get_root().get_path()
        if path and not mount.is_shadowed() and not self.drives_panel.get_visible():
            self.message(f"{mount.get_name()} mounted at {collapse_home(path)} · gm to open", timeout=8)

    def _on_mount_gone(self, _monitor, mount):
        self._drives_changed()
        root = mount.get_root().get_path()
        if not root:
            return
        home = os.path.expanduser("~")

        def inside(path):
            return path == root or path.startswith(root.rstrip(os.sep) + os.sep)

        for i, tab in enumerate(self.tabs):
            tab.marks = {p for p in tab.marks if not inside(p)}
            if not inside(tab.cwd):
                continue
            if i == self.tab_index:
                self.cd(home)
            else:
                if tab.search:
                    tab.search.stop()
                    tab.search = None
                tab.back.append(tab.cwd)
                tab.cwd = home
        self._update_tabs()

    def act_quit(self):
        self.close()

    def _on_close(self, *_):
        if self.pending_operations:
            self.message("A file operation is still running. Wait for it to finish before closing.", timeout=0)
            return True
        Window._cancel_tailscale(self)
        self.closed = True
        if self.cwd_file:
            try:
                with open(self.cwd_file, "w") as f:
                    f.write(self.tab.cwd)
            except OSError:
                pass
        return False
