"""Recursive file name search below a directory.

Uses fd (or Debian's fdfind) when installed, which respects .gitignore;
otherwise walks the tree in Python. Results stream back in batches.
"""

import os
import re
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


def rg_command():
    return shutil.which("rg")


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


class ContentSearch:
    """Search file contents below a directory using ripgrep (rg) or Python walk fallback.
    on_batch(search, entries) and on_done(search, error, truncated) are called on the
    main loop, never after cancel()."""

    def __init__(self, root, query, everything, on_batch, on_done):
        self.root = root
        self.query = query
        self.everything = everything  # include hidden and ignored files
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
            rg = rg_command()
            if rg:
                error = self._run_rg(rg)
            else:
                self._run_walk()
        except OSError as e:
            error = e.strerror or str(e)
        self._flush()
        if not self.cancelled:
            GLib.idle_add(self._deliver_done, error, self._count >= LIMIT)

    def _run_rg(self, rg):
        try:
            re.compile(self.query)
            is_regex = True
        except re.error:
            is_regex = False

        cmd = [rg, "--null", "--line-number", "--no-heading", "--color=never",
               "--max-count", "1", "--max-filesize", "10M"]
        if not is_regex:
            cmd.append("-F")
        else:
            cmd.append("--smart-case")
        if self.everything:
            cmd += ["--hidden", "--no-ignore", "--glob", "!.git"]
        cmd += ["--", self.query]

        self.proc = subprocess.Popen(cmd, cwd=self.root, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, stdin=subprocess.DEVNULL)
        if self.cancelled:
            self.proc.kill()

        pending = b""
        while chunk := self.proc.stdout.read1(65536):
            if self.cancelled or self._count >= LIMIT:
                break
            pending += chunk
            *lines, pending = pending.split(b"\n")
            for line in lines:
                if not line or self._count >= LIMIT:
                    continue
                path_bytes, sep, rest = line.partition(b"\0")
                if not sep:
                    continue
                line_no_bytes, _, line_text = rest.partition(b":")
                rel = os.fsdecode(path_bytes)
                line_no = int(line_no_bytes) if line_no_bytes.isdigit() else None
                self._add(rel, line_no, line_text.decode("utf-8", errors="replace"))

        if not self.cancelled and pending and self._count < LIMIT:
            path_bytes, sep, rest = pending.partition(b"\0")
            if sep:
                line_no_bytes, _, line_text = rest.partition(b":")
                rel = os.fsdecode(path_bytes)
                line_no = int(line_no_bytes) if line_no_bytes.isdigit() else None
                self._add(rel, line_no, line_text.decode("utf-8", errors="replace"))

        self.proc.stdout.close()
        stderr_bytes = self.proc.stderr.read()
        self.proc.stderr.close()
        rc = self.proc.wait()
        if rc == 2 and not self.cancelled:
            err_msg = stderr_bytes.decode("utf-8", errors="replace").strip()
            if is_regex:
                return self._run_rg_fixed(rg)
            return err_msg or "ripgrep error"
        return None

    def _run_rg_fixed(self, rg):
        cmd = [rg, "--null", "--line-number", "--no-heading", "--color=never",
               "--max-count", "1", "--max-filesize", "10M", "-F"]
        if self.everything:
            cmd += ["--hidden", "--no-ignore", "--glob", "!.git"]
        cmd += ["--", self.query]
        self.proc = subprocess.Popen(cmd, cwd=self.root, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, stdin=subprocess.DEVNULL)
        if self.cancelled:
            self.proc.kill()
        pending = b""
        while chunk := self.proc.stdout.read1(65536):
            if self.cancelled or self._count >= LIMIT:
                break
            pending += chunk
            *lines, pending = pending.split(b"\n")
            for line in lines:
                if not line or self._count >= LIMIT:
                    continue
                path_bytes, sep, rest = line.partition(b"\0")
                if not sep:
                    continue
                line_no_bytes, _, line_text = rest.partition(b":")
                rel = os.fsdecode(path_bytes)
                line_no = int(line_no_bytes) if line_no_bytes.isdigit() else None
                self._add(rel, line_no, line_text.decode("utf-8", errors="replace"))

        if not self.cancelled and pending and self._count < LIMIT:
            path_bytes, sep, rest = pending.partition(b"\0")
            if sep:
                line_no_bytes, _, line_text = rest.partition(b":")
                rel = os.fsdecode(path_bytes)
                line_no = int(line_no_bytes) if line_no_bytes.isdigit() else None
                self._add(rel, line_no, line_text.decode("utf-8", errors="replace"))

        self.proc.stdout.close()
        self.proc.stderr.close()
        self.proc.wait()
        return None

    def _run_walk(self):
        try:
            rx = re.compile(self.query, re.IGNORECASE if self.query == self.query.lower() else 0)
        except re.error:
            rx = None
        literal = self.query.lower() if self.query == self.query.lower() else self.query

        for directory, dirs, files in os.walk(self.root):
            if self.cancelled or self._count >= LIMIT:
                return
            if not self.everything:
                dirs[:] = [d for d in dirs if not d.startswith(".")]
                files = [f for f in files if not f.startswith(".")]
            dirs.sort()
            for name in sorted(files):
                if self.cancelled or self._count >= LIMIT:
                    return
                path = os.path.join(directory, name)
                try:
                    with open(path, "rb") as f:
                        head = f.read(1024 * 1024)
                    if b"\0" in head:
                        continue
                    text = head.decode("utf-8", errors="replace")
                    line_no = 0
                    for line in text.splitlines():
                        line_no += 1
                        matched = False
                        if rx:
                            matched = bool(rx.search(line))
                        elif literal in (line.lower() if self.query == self.query.lower() else line):
                            matched = True
                        if matched:
                            rel = os.path.relpath(path, self.root)
                            self._add(rel, line_no, line)
                            break
                except OSError:
                    continue

    def _add(self, rel, line_no=None, line_text=""):
        rel = os.path.normpath(rel.rstrip(os.sep))
        entry = Entry.from_path(os.path.join(self.root, rel))
        if entry is None:
            return
        if line_no is not None:
            entry.label = f"{rel}:{line_no}"
            entry.match_line = line_no
            entry.match_text = line_text
        else:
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
