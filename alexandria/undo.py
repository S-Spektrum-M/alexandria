"""Undo: what each file operation actually did, and how to reverse it.

Operations record facts while they run (the final name after collision
renaming, where the trash put an item) rather than what was asked for.
Undo reverses the newest group first. Each step checks that nothing has
changed since before it acts, and stops with a reason instead of guessing.
"""

import os
import stat
import time

from gi.repository import Gio, GLib

from . import fileops
from .model import collapse_home

MAX_GROUPS = 100


def fingerprint(path):
    try:
        st = os.lstat(path)
    except OSError:
        return None
    # A directory's size tracks its entry blocks; its mtime already covers that.
    size = 0 if stat.S_ISDIR(st.st_mode) else st.st_size
    return st.st_dev, st.st_ino, size, st.st_mtime_ns


def _name(path):
    return os.path.basename(path) or path


def _unchanged(path, print_):
    now = fingerprint(path)
    if now is None:
        return f"{_name(path)} no longer exists"
    if now != print_:
        return f"{_name(path)} has changed since"
    return None


def _free(path):
    if os.path.lexists(path):
        return f"something else is now at {collapse_home(path)}"
    if not os.path.isdir(os.path.dirname(path)):
        return f"{collapse_home(os.path.dirname(path))} no longer exists"
    return None


def _trash(path):
    try:
        Gio.File.new_for_path(path).trash(None)
    except GLib.Error as e:
        raise OSError(e.message) from None


class Renamed:
    """A rename, or a move within one filesystem."""

    def __init__(self, old, new):
        self.old, self.new = old, new
        self.print = fingerprint(new)

    def check(self):
        return _unchanged(self.new, self.print) or _free(self.old)

    def revert(self, progress):
        os.rename(self.new, self.old)


class BulkRenamed:
    """A bulk rename. Reverted all at once, since swaps can't be undone one at a time."""

    def __init__(self, pairs):
        self.pairs = pairs
        self.prints = [fingerprint(new) for _old, new in pairs]
        self.path = pairs[0][1]

    def check(self):
        news = {new for _old, new in self.pairs}
        for (old, new), print_ in zip(self.pairs, self.prints):
            reason = _unchanged(new, print_) or (None if old in news else _free(old))
            if reason:
                return reason
        return None

    def revert(self, progress):
        done, errors = fileops.bulk_rename([(new, old) for old, new in self.pairs])
        if errors:
            raise OSError(errors[0])


class MovedAcross:
    """A move between filesystems: copied over, then the source removed."""

    def __init__(self, old, new):
        self.old, self.new = old, new
        self.print = fingerprint(new)

    def check(self):
        return _unchanged(self.new, self.print) or _free(self.old)

    def revert(self, progress):
        fileops._transfer(self.new, self.old, True, progress)


class Made:
    """A copy or a newly created file or folder. Undone by trashing it,
    so an unwanted undo can be fixed from the trash."""

    def __init__(self, path):
        self.path = path
        self.print = fingerprint(path)

    def check(self):
        return _unchanged(self.path, self.print)

    def revert(self, progress):
        _trash(self.path)


class Trashed:
    """An item in the trash, to be put back at dest. trashed_from is the
    path it had when trashed, used to find it there (see Journal.finish)."""

    def __init__(self, dest, trashed_from=None):
        self.dest = dest
        self.trashed_from = trashed_from or dest
        self.item = None  # (trashed item, .trashinfo file)

    def check(self):
        if self.item is None or not os.path.lexists(self.item[0]):
            return f"{_name(self.dest)} is no longer in the trash"
        return _free(self.dest)

    def revert(self, progress):
        fileops.restore_from_trash(self.item, self.dest)


class Lost:
    """An item that was replaced but couldn't be kept in the trash."""

    def __init__(self, path):
        self.path = path

    def check(self):
        return None

    def revert(self, progress):
        return f"the replaced {_name(self.path)} was deleted, so it wasn't restored"


class Journal:
    """Steps recorded by one operation, oldest first. Filled from a worker
    thread; call finish() there too, before handing it to the main loop."""

    def __init__(self):
        self.steps = []
        self.started = time.time()

    def transferred(self, src, target, cut, moved, replaced):
        if replaced == "":
            self.steps.append(Lost(target))
        elif replaced:
            self.steps.append(Trashed(target, replaced))
        if not cut:
            self.steps.append(Made(target))
        elif moved:
            self.steps.append(Renamed(src, target))
        else:
            self.steps.append(MovedAcross(src, target))

    def trashed(self, path):
        self.steps.append(Trashed(path))

    def made(self, path):
        self.steps.append(Made(path))

    def finish(self):
        """Look up where the trash put each trashed item, in one pass."""
        pending = [s for s in self.steps if isinstance(s, Trashed)]
        if pending:
            items = fileops.find_in_trash([s.trashed_from for s in pending], self.started)
            for s in pending:
                s.item = items.get(s.trashed_from)
        return self


class Group:
    def __init__(self, label, steps, irreversible=None):
        self.label = label
        self.steps = list(steps)
        self.irreversible = irreversible

    def needs_progress(self):
        return any(isinstance(s, MovedAcross) for s in self.steps)


class UndoStack:
    def __init__(self):
        self.groups = []

    def push(self, label, steps):
        if steps:
            self._push(Group(label, steps))

    def push_irreversible(self, label, reason):
        self._push(Group(label, [], irreversible=reason))

    def _push(self, group):
        self.groups.append(group)
        del self.groups[:-MAX_GROUPS]

    def peek(self):
        return self.groups[-1] if self.groups else None

    def reverted(self, group, count):
        """Drop the newest `count` steps of group, and the group once empty."""
        if count:
            del group.steps[-count:]
        if not group.steps and group in self.groups:
            self.groups.remove(group)


def revert(group, progress):
    """Reverse group's steps newest first. Runs in a worker thread.
    Returns (steps reverted, messages); stops at the first step that can't
    be reverted, leaving it and the older steps for a later undo."""
    done, notes = 0, []
    steps = list(reversed(group.steps))
    progress.update(phase="Undoing", total_items=len(steps))
    for step in steps:
        try:
            progress.check()
            reason = step.check()
            if reason:
                notes.append(f"Stopped: {reason}")
                break
            name = getattr(step, "new", None) or getattr(step, "path", None) or step.dest
            progress.update(name=_name(name))
            note = step.revert(progress)
        except fileops.Cancelled:
            progress.cancelled = True
            break
        except OSError as e:
            notes.append(f"Stopped: {e.strerror or e}")
            break
        done += 1
        progress.update(finished_items=done)
        if note:
            notes.append(note)
    return done, notes
