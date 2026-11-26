"""Directory listing, sorting and the Entry object shown in every column."""

import os
import re
import stat
import time

from gi.repository import Gio, GObject

from .lock import is_locked_stat


class Entry(GObject.Object):
    __gtype_name__ = "AlexandriaEntry"

    marked = GObject.Property(type=bool, default=False)
    cut = GObject.Property(type=bool, default=False)
    git = GObject.Property(type=str, default="")  # filled in by the git pass

    def __init__(self, path, name, st, lst):
        super().__init__()
        self.path = path
        self.name = name
        self.label = name  # what columns show; search results use a relative path
        self.is_link = stat.S_ISLNK(lst.st_mode)
        self.broken = st is None
        st = st or lst
        self.is_dir = stat.S_ISDIR(st.st_mode)
        self.mode = st.st_mode
        self.uid = st.st_uid
        self.locked = is_locked_stat(st, lst)
        self.size = st.st_size
        # a directory's total and file count from the last dirsize scan
        self.tree_size = None
        self.tree_files = None
        self.mtime = st.st_mtime
        self.hidden = name.startswith(".")
        self.is_exec = (not self.is_dir) and bool(st.st_mode & 0o111)
        stem, ext = os.path.splitext(name)
        self.ext = ext[1:].lower() if stem else ""

    @classmethod
    def from_path(cls, path):
        try:
            lst = os.lstat(path)
        except OSError:
            return None
        try:
            st = os.stat(path)
        except OSError:
            st = None
        return cls(path, os.path.basename(path) or path, st, lst)

    @property
    def sort_size(self):
        """Folders sort by their scanned total when there is one."""
        return self.size if self.tree_size is None else self.tree_size

    @property
    def link_target(self):
        try:
            return os.readlink(self.path)
        except OSError:
            return None


def list_dir(path, show_hidden):
    """Return (entries, error_message)."""
    entries = []
    try:
        with os.scandir(path) as it:
            for de in it:
                if not show_hidden and de.name.startswith("."):
                    continue
                try:
                    lst = de.stat(follow_symlinks=False)
                except OSError:
                    continue
                st = lst
                if stat.S_ISLNK(lst.st_mode):
                    try:
                        st = de.stat(follow_symlinks=True)
                    except OSError:
                        st = None
                entries.append(Entry(de.path, de.name, st, lst))
    except PermissionError:
        return [], "Permission denied"
    except FileNotFoundError:
        return [], "Directory not found"
    except NotADirectoryError:
        return [], "Not a directory"
    except OSError as e:
        return [], e.strerror or str(e)
    return entries, None


_num_re = re.compile(r"(\d+)")


def natural_key(s):
    # re.split with a capture group alternates text/number, so positions
    # always compare str-with-str and int-with-int.
    return [int(t) if i % 2 else t for i, t in enumerate(_num_re.split(s.casefold()))]


SORT_LABELS = {
    "natural": "name",
    "mtime": "modified",
    "size": "size",
    "ext": "extension",
}


def sort_entries(entries, by="natural", reverse=False, dirs_first=True):
    if by == "mtime":
        key = lambda e: (e.mtime, natural_key(e.name))
    elif by == "size":
        key = lambda e: (e.sort_size, natural_key(e.name))
    elif by == "ext":
        key = lambda e: (e.ext, natural_key(e.name))
    else:
        key = lambda e: natural_key(e.name)
    entries.sort(key=key, reverse=reverse)
    if dirs_first:
        # stable sort keeps the order above within each group
        entries.sort(key=lambda e: not e.is_dir)
    return entries


def human_size(n):
    for unit in "BKMGTP":
        if n < 1024 or unit == "P":
            return f"{n:.0f}{unit}" if unit == "B" else f"{n:.1f}{unit}"
        n /= 1024


def format_mtime(t):
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(t))


def format_mode(mode):
    return stat.filemode(mode)


_icon_cache = {}


def icon_for(entry):
    if entry.locked:
        return _themed("changes-prevent-symbolic")
    if entry.is_dir:
        return _themed("folder-symbolic")
    if entry.broken:
        return _themed("dialog-warning-symbolic")
    key = entry.ext or entry.name
    icon = _icon_cache.get(key)
    if icon is None:
        ctype, _ = Gio.content_type_guess(entry.name, None)
        icon = Gio.content_type_get_symbolic_icon(ctype)
        _icon_cache[key] = icon
    return icon


def _themed(name):
    icon = _icon_cache.get(name)
    if icon is None:
        icon = _icon_cache[name] = Gio.ThemedIcon.new(name)
    return icon


def collapse_home(path):
    home = os.path.expanduser("~")
    if path == home:
        return "~"
    if path.startswith(home + os.sep):
        return "~" + path[len(home):]
    return path


def on_gvfs(path):
    """True for gvfs FUSE paths (network shares, phones), where reads can be slow."""
    return path.startswith("/run/user/") and "/gvfs/" in path


def local_file(path):
    """A native GFile for path. Gio.File.new_for_path maps gvfs FUSE paths back to
    smb://, mtp:// and so on, which the OpenURI portal can't open."""
    return Gio.Vfs.get_local().get_file_for_path(path)
