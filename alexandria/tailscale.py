"""Tailscale file transfer (`ct` / `cT`): sending and receiving via Taildrop."""

import os
import shlex
import subprocess

from gi.repository import GLib, Gtk, Pango


class Target:
    """A Taildrop peer returned by `tailscale file cp --targets`."""

    def __init__(self, ip, name, status=""):
        self.ip = ip
        self.name = name or ip
        self.status = status

    @property
    def online(self):
        return not self.status

    @property
    def label(self):
        return f"{self.name} ({self.status})" if self.status else self.name

    @property
    def detail(self):
        return " · ".join(s for s in (self.ip, self.status or "online") if s)

    @property
    def target_arg(self):
        return f"{self.name}:"


def parse_targets(output):
    """Parse tab-separated `tailscale file cp --targets` output.
    Online peers come first so the list defaults to a reachable device."""
    targets = []
    for line in output.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split("\t")
        ip = parts[0].strip()
        name = parts[1].strip() if len(parts) > 1 and parts[1].strip() else ip
        status = parts[2].strip() if len(parts) > 2 else ""
        if ip or name:
            targets.append(Target(ip, name, status))
    targets.sort(key=lambda t: not t.online)
    return targets


def list_targets(env=None):
    """Run `tailscale file cp --targets` and return (targets, error_or_None)."""
    try:
        proc = subprocess.run(
            ["tailscale", "file", "cp", "--targets"],
            capture_output=True, text=True, timeout=5, env=env,
        )
    except FileNotFoundError:
        return [], "tailscale is not installed"
    except (OSError, subprocess.TimeoutExpired) as e:
        return [], f"tailscale: {e}"
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout).strip()
        return [], err or f"tailscale exited with {proc.returncode}"
    return parse_targets(proc.stdout), None


def receive(dest, env=None):
    """Run `tailscale file get --conflict=rename <dest>` and return (new_paths, error_or_None)."""
    try:
        before = set(os.listdir(dest))
    except OSError as e:
        return [], f"{dest}: {e.strerror or e}"
    try:
        proc = subprocess.run(
            ["tailscale", "file", "get", "--conflict=rename", dest],
            capture_output=True, text=True, env=env,
        )
    except FileNotFoundError:
        return [], "tailscale is not installed"
    except OSError as e:
        return [], f"tailscale: {e.strerror or e}"
    try:
        after = set(os.listdir(dest))
    except OSError as e:
        return [], f"{dest}: {e.strerror or e}"
    received = [os.path.join(dest, name) for name in sorted(after - before)]
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout).strip()
        return received, err or f"tailscale exited with {proc.returncode}"
    return received, None


def format_selection(paths):
    """Shell-quoted basenames of selected files for the command preview."""
    return " ".join(shlex.quote(os.path.basename(p)) for p in paths)


def format_command(paths, target):
    """Display string for the shell preview header and status bar."""
    arg = target.target_arg if isinstance(target, Target) else f"{target}:"
    return f"tailscale file cp {format_selection(paths)} {arg}"


class TailscalePanel(Gtk.Box):
    """Centered overlay showing `tailscale file cp <selection> <device>:` above
    a list of Tailscale peers that can be navigated with `j`/`k`."""

    def __init__(self, on_send):
        super().__init__(
            orientation=Gtk.Orientation.VERTICAL, spacing=12,
            halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER, visible=False,
        )
        self.add_css_class("help-panel")
        self.add_css_class("drives-panel")
        self.add_css_class("tailscale-panel")
        self.on_send = on_send
        self.files = []
        self.targets = []

        heading = Gtk.Label(label="Send to Tailscale", xalign=0)
        heading.add_css_class("title-2")

        cmd_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8, valign=Gtk.Align.CENTER)
        cmd_row.add_css_class("tailscale-cmd")

        prefix = Gtk.Label(label="tailscale file cp", xalign=0)
        prefix.add_css_class("monospace")
        prefix.add_css_class("cmd-label")

        self.selection_label = Gtk.Label(
            xalign=0, hexpand=True,
            ellipsize=Pango.EllipsizeMode.MIDDLE, max_width_chars=60,
        )
        self.selection_label.add_css_class("monospace")
        self.selection_label.add_css_class("tailscale-selection")

        for w in (prefix, self.selection_label):
            cmd_row.append(w)

        self.list = Gtk.ListBox(
            selection_mode=Gtk.SelectionMode.SINGLE, activate_on_single_click=True,
        )
        self.list.connect("row-activated", lambda _l, row: self._activate_row(row))

        self.scroll = Gtk.ScrolledWindow(
            child=self.list, hscrollbar_policy=Gtk.PolicyType.NEVER,
            propagate_natural_height=True, max_content_height=320,
        )

        hint = Gtk.Label(label="j/k choose device · Enter send · Esc cancel", xalign=0)
        hint.add_css_class("dim-label")

        for w in (heading, cmd_row, self.scroll, hint):
            self.append(w)

    def _row(self, target):
        box = Gtk.Box(spacing=12)
        box.add_css_class("drive")
        if not target.online:
            box.add_css_class("offline")
        icon_name = "network-transmit-receive-symbolic" if target.online else "network-offline-symbolic"
        box.append(Gtk.Image(icon_name=icon_name, pixel_size=24))
        text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True)
        name = Gtk.Label(label=target.name, xalign=0, ellipsize=Pango.EllipsizeMode.END)
        name.add_css_class("name")
        info = Gtk.Label(label=target.detail, xalign=0, ellipsize=Pango.EllipsizeMode.END)
        info.add_css_class("dim-label")
        text.append(name)
        text.append(info)
        box.append(text)
        return Gtk.ListBoxRow(child=box, focusable=False)

    def _activate_row(self, row):
        if row is not None and 0 <= row.get_index() < len(self.targets):
            self.select(row.get_index())
            self.submit()

    def open(self, files, targets):
        prev = self.selected()
        self.files = list(files)
        self.targets = list(targets)
        sel_text = format_selection(self.files)
        self.selection_label.set_text(sel_text)
        self.selection_label.set_tooltip_text("\n".join(os.path.basename(p) for p in self.files))
        self.list.remove_all()
        for target in self.targets:
            self.list.append(self._row(target))
        index = next((i for i, t in enumerate(self.targets) if prev and t.name == prev.name), 0)
        self.select(index)
        self.set_visible(True)

    def selected(self):
        row = self.list.get_selected_row()
        if row is None or not (0 <= row.get_index() < len(self.targets)):
            return None
        return self.targets[row.get_index()]

    def select(self, index):
        if not self.targets:
            return
        index = max(0, min(index, len(self.targets) - 1))
        row = self.list.get_row_at_index(index)
        self.list.select_row(row)
        if row is not None:
            if self.scroll.get_vadjustment().get_page_size() <= 0:
                GLib.idle_add(self._scroll_to_row, row)
            else:
                self._scroll_to_row(row)

    def _scroll_to_row(self, row):
        adj = self.scroll.get_vadjustment()
        page = adj.get_page_size()
        if page <= 0:
            return False
        ok, bounds = row.compute_bounds(self.list)
        if not ok:
            return False
        top = bounds.get_y()
        bottom = top + bounds.get_height()
        cur = adj.get_value()
        if top < cur:
            adj.set_value(top)
        elif bottom > cur + page:
            adj.set_value(bottom - page)
        return False

    def move(self, d):
        if not self.targets:
            return
        row = self.list.get_selected_row()
        idx = row.get_index() if row is not None else 0
        self.select(idx + d)

    def submit(self):
        target = self.selected()
        if self.files and target is not None:
            self.set_visible(False)
            self.on_send(list(self.files), target)
