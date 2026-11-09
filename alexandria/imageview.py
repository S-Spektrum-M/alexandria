"""Viewing the current listing in Pharos and taking its marks back as the selection.

Pharos's side of the contract (see its README): `pharos -0 --files-from LIST
--start PATH --marks-file MARKS` shows exactly LIST, in order. Paths already in
MARKS start marked. On quit it writes the marked paths back to MARKS and exits
0, or exits 1 for "cancel" (Q) without touching MARKS.
"""

import os

_exts = None


def image_extensions():
    """Lowercased extensions an installed GdkPixbuf loader reads (Pharos's rule)."""
    global _exts
    if _exts is None:
        import gi

        gi.require_version("GdkPixbuf", "2.0")
        from gi.repository import GdkPixbuf

        _exts = frozenset(
            e.lower()
            for f in GdkPixbuf.Pixbuf.get_formats()
            if not f.is_disabled()
            for e in f.get_extensions()
        )
    return _exts


def is_image(name, exts=None):
    ext = os.path.splitext(name)[1][1:].lower()
    return bool(ext) and ext in (image_extensions() if exts is None else exts)


def image_paths(entries, exts=None):
    """The image files among entries (objects with .path and .is_dir), in order."""
    return [e.path for e in entries if not e.is_dir and is_image(e.path, exts)]


def write_paths(path, paths):
    """NUL-separated, as bytes, so any file name survives."""
    with open(path, "wb") as f:
        f.write(b"".join(os.fsencode(p) + b"\0" for p in paths))


def read_paths(path):
    with open(path, "rb") as f:
        data = f.read()
    return [os.fsdecode(p) for p in data.split(b"\0") if p]


def merged_marks(before, shown, returned):
    """The selection after Pharos: the shown images are marked exactly as
    Pharos left them; anything else that was selected stays selected."""
    shown = set(shown)
    return (set(before) - shown) | (set(returned) & shown)
