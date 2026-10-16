"""Recursive file name search below a directory.

Uses fd (or Debian's fdfind) when installed, which respects .gitignore;
otherwise walks the tree in Python. Results stream back in batches.
"""

import os
import shutil
import subprocess
import threading
import time

from gi.repository import GLib

from .model import Entry, natural_key

LIMIT = 5000
BATCH_SECONDS = 0.1


def fd_command():
    return shutil.which("fd") or shutil.which("fdfind")


def smart_match(query, name):
    if query != query.lower():
        return query in name
    return query in name.lower()


def sort_results(entries):
    """Shallow results first, then by path."""
    entries.sort(key=lambda e: (e.label.count(os.sep), natural_key(e.label)))
    return entries


class Search:
    """One run of a query. on_batch(search, entries) and on_done(search,
    error, truncated) are called on the main loop, never after cancel()."""

    def __init__(self, root, query, everything, dirs_only, on_batch, on_done):
        self.root = root
        self.query = query
        self.everything = everything  # include hidden and ignored files
        self.dirs_only = dirs_only
        self.on_batch = on_batch
        self.on_done = on_done
        self.cancelled = False
        self.proc = None
        self._batch = []
        self._flushed = time.monotonic()
        self._count = 0

    def start(self):
        threading.Thread(target=self._run, daemon=True).start()
        return self

    def cancel(self):
        self.cancelled = True
        proc = self.proc
        if proc and proc.poll() is None:
            proc.kill()

    # -- worker thread ---------------------------------------------------

    def _run(self):
        error = None
        try:
            fd = fd_command()
            if fd:
                self._run_fd(fd)
            else:
                self._run_walk()
        except OSError as e:
            error = e.strerror or str(e)
        self._flush()
        if not self.cancelled:
            GLib.idle_add(self._deliver_done, error, self._count >= LIMIT)

    def _run_fd(self, fd):
        cmd = [fd, "--fixed-strings", "--color=never", "--print0",
               "--max-results", str(LIMIT)]
        if self.everything:
            cmd += ["--hidden", "--no-ignore", "--exclude", ".git"]
        if self.dirs_only:
            cmd += ["--type", "d"]
        cmd += ["--", self.query]
        self.proc = subprocess.Popen(cmd, cwd=self.root, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)
        if self.cancelled:  # cancel() ran before proc was set
            self.proc.kill()
        pending = b""
        while chunk := self.proc.stdout.read1(65536):
            if self.cancelled:
                break
            pending += chunk
            *paths, pending = pending.split(b"\0")
            for raw in paths:
                self._add(os.fsdecode(raw))
        self.proc.stdout.close()
        self.proc.wait()

    def _run_walk(self):
        for directory, dirs, files in os.walk(self.root):
            if self.cancelled or self._count >= LIMIT:
                return
            if not self.everything:
                dirs[:] = [d for d in dirs if not d.startswith(".")]
                files = [f for f in files if not f.startswith(".")]
            dirs.sort()
            names = dirs if self.dirs_only else dirs + sorted(files)
            for name in names:
                if smart_match(self.query, name):
                    self._add(os.path.relpath(os.path.join(directory, name), self.root))
                    if self._count >= LIMIT:
                        return

    def _add(self, rel):
        rel = os.path.normpath(rel.rstrip(os.sep))
        entry = Entry.from_path(os.path.join(self.root, rel))
        if entry is None:
            return
        entry.label = rel
        self._batch.append(entry)
        self._count += 1
        if time.monotonic() - self._flushed >= BATCH_SECONDS:
            self._flush()

    def _flush(self):
        self._flushed = time.monotonic()
        if self._batch and not self.cancelled:
            batch, self._batch = self._batch, []
            GLib.idle_add(self._deliver_batch, batch)

    # -- main loop -------------------------------------------------------

    def _deliver_batch(self, batch):
        if not self.cancelled:
            self.on_batch(self, batch)
        return False

    def _deliver_done(self, error, truncated):
        if not self.cancelled:
            self.on_done(self, error, truncated)
        return False
