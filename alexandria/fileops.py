"""Blocking file operations. Callers run these in a worker thread."""

import errno
import os
import shutil
import tempfile
import stat
import threading
import time

from gi.repository import Gio, GLib


class Cancelled(Exception):
    """Cooperative cancellation before an item is committed."""


class TransferProgress:
    def __init__(self):
        self.cancel = threading.Event()
        self.lock = threading.Lock()
        self.state = dict(phase="Preparing", name="", total_bytes=0, copied_bytes=0,
                          renamed_bytes=0, total_items=0, finished_items=0, started=time.monotonic())
        self.cancelled = False

    def update(self, **values):
        with self.lock:
            self.state.update(values)

    def advance(self, count):
        with self.lock:
            self.state["copied_bytes"] += count

    def snapshot(self):
        with self.lock:
            return dict(self.state)

    def check(self):
        if self.cancel.is_set():
            raise Cancelled()

    def measure(self, path):
        self.check()
        info = os.lstat(path)
        if stat.S_ISDIR(info.st_mode):
            with os.scandir(path) as entries:
                return sum(self.measure(entry.path) for entry in entries)
        return info.st_size if stat.S_ISREG(info.st_mode) else 0

    def copy_file(self, src, dest):
        self.check()
        info = os.lstat(src)
        if stat.S_ISLNK(info.st_mode):
            return shutil.copy2(src, dest, follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode):
            raise OSError(f"Cannot copy special file: {src}")
        with open(src, "rb") as source, open(dest, "xb") as target:
            self._copy_range(source.fileno(), target.fileno())
            # Finishes whatever copy_file_range left: everything if it is
            # unsupported here, nothing if it reached the end.
            while True:
                self.check()
                chunk = source.read(1024 * 1024)
                if not chunk:
                    break
                target.write(chunk)
                self.advance(len(chunk))
        shutil.copystat(src, dest, follow_symlinks=False)
        return dest

    def _copy_range(self, src_fd, dest_fd):
        """Copy in the kernel, which can share extents (btrfs, XFS) or copy
        server-side (NFS). Chunked so cancellation and progress still work."""
        while True:
            self.check()
            try:
                n = os.copy_file_range(src_fd, dest_fd, COPY_RANGE_CHUNK)
            except OSError as e:
                if e.errno in COPY_RANGE_UNSUPPORTED:
                    return
                raise
            if not n:
                return
            self.advance(n)


COPY_RANGE_CHUNK = 32 * 1024 * 1024
COPY_RANGE_UNSUPPORTED = {errno.EXDEV, errno.EINVAL, errno.ENOSYS, errno.EOPNOTSUPP, errno.EBADF, errno.EPERM}


def unique_target(path):
    if not os.path.lexists(path):
        return path
    parent, name = os.path.split(path)
    stem, ext = os.path.splitext(name)
    if not stem:  # dotfile like ".bashrc"
        stem, ext = name, ""
    i = 1
    while True:
        candidate = os.path.join(parent, f"{stem}_{i}{ext}")
        if not os.path.lexists(candidate):
            return candidate
        i += 1


def _remove(path):
    if os.path.isdir(path) and not os.path.islink(path):
        shutil.rmtree(path)
    else:
        os.unlink(path)


def _keep_replaced(backup, target, stage_dir):
    """Trash a replaced item under its own name. Returns the path it was
    trashed from (to find it in the trash later), or "" if it couldn't be."""
    named = os.path.join(stage_dir, os.path.basename(target))
    try:
        os.rename(backup, named)
        Gio.File.new_for_path(named).trash(None)
    except (OSError, GLib.Error):
        return ""  # the caller's cleanup deletes it, as without keep_replaced
    return named


def _transfer(src, target, cut, progress=None, item_size=0, keep_replaced=False):
    """Stage a complete item before replacement; retain recoverable backups.

    Returns (moved, replaced): moved is True when src was renamed into place.
    replaced is None if target didn't exist, else the path the old target was
    trashed from (keep_replaced), or "" if it was deleted."""
    if progress:
        progress.check()
    stage_dir = tempfile.mkdtemp(prefix=".alexandria-transfer-", dir=os.path.dirname(target))
    staged = os.path.join(stage_dir, "new")
    backup = os.path.join(stage_dir, "previous")
    moved = False
    committed = False
    replaced = None
    try:
        if cut:
            try:
                os.rename(src, staged)
                moved = True
            except OSError as e:
                if e.errno != errno.EXDEV:
                    raise
        if not moved:
            if os.path.isdir(src) and not os.path.islink(src):
                if progress:
                    def ignore(directory, names):
                        progress.check()
                        return []
                    shutil.copytree(src, staged, symlinks=True,
                                    copy_function=progress.copy_file, ignore=ignore)
                else:
                    shutil.copytree(src, staged, symlinks=True)
            else:
                if progress:
                    progress.copy_file(src, staged)
                else:
                    shutil.copy2(src, staged, follow_symlinks=False)
        if progress:
            progress.check()
            progress.update(phase="Finishing item")
        # Commit and cleanup are deliberately not cancellable. Finish this
        # item before honoring cancellation, so moves never lose their source.
        # Keep the old tree until the new one is installed. Unlike deleting
        # first, this also supports replacing nonempty directories safely.
        if os.path.lexists(target):
            os.rename(target, backup)
        try:
            os.replace(staged, target)
            committed = True
            if moved and progress:
                progress.update(renamed_bytes=progress.snapshot()["renamed_bytes"] + item_size)
        except OSError:
            if os.path.lexists(backup):
                os.rename(backup, target)
            raise
        if cut and not moved:
            _remove(src)  # cross-device move: only after destination is complete
    except Exception:
        if moved and os.path.lexists(staged):
            try:
                os.rename(staged, src)
            except OSError as e:
                raise OSError(f"Source recovery needed at {staged}: {e}") from e
        raise
    finally:
        # Never erase a backup after a failed commit/rollback, or a source
        # which could not be restored. Surface its location for recovery.
        if os.path.lexists(backup) and not committed:
            raise OSError(f"Replacement failed; original destination retained at {backup}")
        if moved and os.path.lexists(staged):
            pass
        else:
            if committed and os.path.lexists(backup):
                replaced = _keep_replaced(backup, target, stage_dir) if keep_replaced else ""
            shutil.rmtree(stage_dir)
    return moved, replaced


def paste(sources, dest_dir, cut, overwrite, progress=None, journal=None):
    """Copy or move sources into dest_dir. Returns (done, errors).

    With a journal (see undo.Journal), replaced items go to the trash
    instead of being deleted, and each finished item is recorded."""
    done, errors = 0, []
    sizes = {}
    if progress:
        progress.update(total_items=len(sources))
        total = 0
        try:
            for src in sources:
                progress.update(name=os.path.basename(src))
                try:
                    sizes[src] = progress.measure(src)
                    total += sizes[src]
                except OSError:
                    pass  # the operation reports the actual per-item error
            progress.update(total_bytes=total, phase="Transferring", started=time.monotonic())
        except Cancelled:
            progress.cancelled = True
            return done, errors
    for index, src in enumerate(sources):
        name = os.path.basename(src.rstrip(os.sep))
        target = os.path.join(dest_dir, name)
        try:
            if progress:
                progress.check()
                progress.update(name=name, phase="Transferring")
            real_src = os.path.realpath(src)
            if os.path.isdir(src) and not os.path.islink(src):
                if os.path.commonpath([real_src, os.path.realpath(dest_dir)]) == real_src:
                    raise OSError("cannot paste a directory into itself")
            same = os.path.lexists(target) and os.path.realpath(target) == real_src
            if cut and same:
                continue
            if os.path.lexists(target) and (not overwrite or same):
                target = unique_target(target)
            if os.path.isdir(target) and not os.path.islink(target):
                if os.path.commonpath([real_src, os.path.realpath(target)]) == os.path.realpath(target):
                    raise OSError("cannot overwrite a source's ancestor")
            moved, replaced = _transfer(src, target, cut, progress, sizes.get(src, 0),
                                        keep_replaced=journal is not None)
            done += 1
            if journal is not None:
                journal.transferred(src, target, cut, moved, replaced)
        except Cancelled:
            progress.cancelled = True
            break
        except (OSError, shutil.Error) as e:
            errors.append(f"{name}: {e}")
        finally:
            if progress:
                progress.update(finished_items=index + 1)
    return done, errors


def trash(paths, journal=None):
    done, errors = 0, []
    for p in paths:
        try:
            Gio.File.new_for_path(p).trash(None)
            done += 1
            if journal is not None:
                journal.trashed(p)
        except GLib.Error as e:
            errors.append(f"{os.path.basename(p)}: {e.message}")
    return done, errors


def delete(paths):
    done, errors = 0, []
    for p in paths:
        try:
            _remove(p)
            done += 1
        except OSError as e:
            errors.append(f"{os.path.basename(p)}: {e.strerror or e}")
    return done, errors


def create(cwd, name):
    """Create a file, or a directory if name ends with '/'. Returns the
    first path component (to focus) and the outermost path this created,
    and raises OSError on failure."""
    is_dir = name.endswith("/")
    path = os.path.normpath(os.path.join(cwd, os.path.expanduser(name)))
    if os.path.lexists(path):
        raise FileExistsError(f"{name} already exists")
    created = path
    while not os.path.lexists(os.path.dirname(created)):
        created = os.path.dirname(created)
    if is_dir:
        os.makedirs(path)
    else:
        parent = os.path.dirname(path)
        os.makedirs(parent, exist_ok=True)
        with open(path, "x"):
            pass
    rel = os.path.relpath(path, cwd)
    return rel.split(os.sep)[0], created


def restore_from_trash(uri, dest):
    """Move a trashed item (a trash:// URI) back to dest, never overwriting."""
    try:
        Gio.File.new_for_uri(uri).move(
            Gio.File.new_for_path(dest), Gio.FileCopyFlags.NOFOLLOW_SYMLINKS, None, None, None
        )
    except GLib.Error as e:
        raise OSError(e.message) from None


def find_in_trash(paths, since):
    """Map each original path to the trash:// URI of its newest copy in the
    trash deleted at or after `since` (a Unix time). Missing paths are left out."""
    wanted = set(paths)
    found = {}
    root = Gio.File.new_for_uri("trash:///")
    try:
        children = root.enumerate_children(
            "standard::name,trash::orig-path,trash::deletion-date",
            Gio.FileQueryInfoFlags.NONE, None,
        )
        for info in children:
            orig = info.get_attribute_byte_string("trash::orig-path")
            if orig not in wanted:
                continue
            date = info.get_deletion_date()
            when = date.to_unix() if date else 0
            # Deletion dates have one-second resolution.
            if when >= int(since) - 1 and when >= found.get(orig, (-1, None))[0]:
                found[orig] = (when, root.get_child(info.get_name()).get_uri())
    except GLib.Error:
        pass
    return {orig: uri for orig, (_when, uri) in found.items()}


def rename(path, new_name):
    target = os.path.join(os.path.dirname(path), new_name)
    if os.path.lexists(target) and os.path.realpath(target) != os.path.realpath(path):
        raise FileExistsError(f"{new_name} already exists")
    os.rename(path, target)
    return os.path.basename(target)
