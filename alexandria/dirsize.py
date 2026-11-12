"""Recursive directory sizes, scanned in the background and cached.

A scan walks each root (default `~`) and records every directory's total
disk usage (like `du`: allocated blocks, hard links counted once, other
filesystems skipped) in an SQLite file. The window reads that file to show
folder sizes, sort folders by size, and list the largest folders (`gu`).

Scanning a home folder takes a while, so it runs on a schedule rather than
on demand: data/dirsize/install.sh sets up a systemd user timer that runs

    python3 -m alexandria.dirsize scan

weekly. `python3 -m alexandria.dirsize top [PATH]` prints the largest
folders from the last scan.

Config ($XDG_CONFIG_HOME/alexandria/config.json):

    {"dirsize": {"roots": ["~"], "exclude": ["~/.cache/huge"]}}
"""

import argparse
import fcntl
import itertools
import os
import sqlite3
import stat
import sys
import time

from . import config

LIMIT = 200  # folders listed by `largest`


def cache_file():
    base = os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache")
    return os.path.join(base, "alexandria", "dirsizes.db")


def settings(cfg):
    """(roots, excluded paths) from the config, absolute and normalized."""
    section = cfg.get("dirsize", {})
    if not isinstance(section, dict):
        raise config.ConfigError("dirsize must be an object")

    def paths(key, default):
        value = section.get(key, default)
        if not isinstance(value, list) or not all(isinstance(p, str) for p in value):
            raise config.ConfigError(f"dirsize.{key} must be an array of strings")
        return [os.path.realpath(os.path.expanduser(p)) for p in value]

    roots = paths("roots", ["~"])
    # a root inside another root would be counted twice
    roots = [r for r in roots if not any(_inside(r, o) and r != o for o in roots)]
    return sorted(set(roots)), set(paths("exclude", []))


def _inside(path, root):
    return path == root or path.startswith(root.rstrip("/") + "/")


# ------------------------------------------------------------------ scanning


def walk(root, exclude=(), ids=None, on_dir=None):
    """Yield (id, parent id, path, last, size, apparent, files, own, own_files)
    for every directory below and including root, children before their parent.

    ids are handed out in pre-order (from `ids`, an iterator of ints), so a
    directory's descendants are exactly the ids after its own up to `last`.
    The root's parent id is 0. size is allocated bytes (st_blocks * 512),
    apparent the sum of st_size; both count the directories themselves.
    files counts non-directories. Symlinks aren't followed, other
    filesystems aren't entered, and a file with several hard links is
    counted once. Unreadable directories count as their own size. own and
    own_files are size and files without the subdirectories.
    """
    ids = ids or itertools.count(1)
    try:
        st = os.lstat(root)
    except OSError:
        return
    if not stat.S_ISDIR(st.st_mode):
        return
    dev = st.st_dev
    seen = set()  # (dev, ino) of hard-linked files already counted

    def open_dir(path, st, parent):
        """A frame: [id, parent id, path, subdirs to visit, size, apparent, files, own, own_files]."""
        size, apparent, files, subdirs = st.st_blocks * 512, st.st_size, 0, []
        try:
            with os.scandir(path) as it:
                for de in it:
                    try:
                        s = de.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if stat.S_ISDIR(s.st_mode):
                        if s.st_dev == dev and de.path not in exclude:
                            subdirs.append((de.path, s))
                        continue
                    if s.st_nlink > 1:
                        key = (s.st_dev, s.st_ino)
                        if key in seen:
                            continue
                        seen.add(key)
                    size += s.st_blocks * 512
                    apparent += s.st_size
                    files += 1
        except OSError:
            pass
        if on_dir:
            on_dir(path)
        return [next(ids), parent, path, subdirs, size, apparent, files, size, files]

    stack = [open_dir(root, st, 0)]
    last = stack[0][0]
    while stack:
        frame = stack[-1]
        if frame[3]:
            stack.append(open_dir(*frame[3].pop(), frame[0]))
            last = stack[-1][0]
            continue
        stack.pop()
        id_, parent, path, _, size, apparent, files, own, own_files = frame
        yield id_, parent, path, last, size, apparent, files, own, own_files
        if stack:
            up = stack[-1]
            up[4] += size
            up[5] += apparent
            up[6] += files


# Directories are a tree of ids rather than paths, which keeps the file
# about a seventh the size: a root's name is its whole path (parent 0),
# everyone else's is a single component.
SCHEMA = """
CREATE TABLE dirs (
    id INTEGER PRIMARY KEY,
    parent INTEGER NOT NULL,
    name TEXT NOT NULL,
    last INTEGER NOT NULL,
    size INTEGER NOT NULL,
    apparent INTEGER NOT NULL,
    files INTEGER NOT NULL,
    own INTEGER NOT NULL,
    own_files INTEGER NOT NULL
);
CREATE UNIQUE INDEX dirs_child ON dirs (parent, name);
CREATE TABLE meta (key TEXT PRIMARY KEY, value) WITHOUT ROWID;
"""


class AlreadyRunning(Exception):
    pass


def scan(roots, exclude=(), db=None, on_dir=None):
    """Scan roots into a fresh database, then swap it in for the old one,
    so readers only ever see a complete scan. Returns the number of folders."""
    db = db or cache_file()
    os.makedirs(os.path.dirname(db), exist_ok=True)
    tmp = db + ".new"
    lock = open(db + ".lock", "w")
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise AlreadyRunning(f"another scan is writing {db}") from None
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        started = time.time()
        conn = sqlite3.connect(tmp)
        try:
            conn.executescript("PRAGMA journal_mode=OFF; PRAGMA synchronous=OFF;" + SCHEMA)
            ids = itertools.count(1)
            count = 0
            for root in roots:
                rows = ((i, parent, path if parent == 0 else os.path.basename(path), *rest)
                        for i, parent, path, *rest in walk(root, exclude, ids, on_dir))
                count += conn.executemany("INSERT INTO dirs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                                          rows).rowcount
            conn.executemany("INSERT INTO meta VALUES (?, ?)", [
                ("started", started), ("finished", time.time()), ("roots", "\n".join(roots)),
            ])
            conn.commit()
        finally:
            conn.close()
        os.replace(tmp, db)
        return count
    finally:
        lock.close()


# ------------------------------------------------------------------ reading


class Sizes:
    """Read-only access to the last scan. Open one per thread; every method
    returns empty results when there's no scan yet."""

    def __init__(self, db=None):
        self.db = db or cache_file()
        self.conn = None
        try:
            self.conn = sqlite3.connect(f"file:{self.db}?mode=ro", uri=True)
        except sqlite3.Error:
            pass

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def close(self):
        if self.conn:
            self.conn.close()
            self.conn = None

    def _query(self, sql, args=()):
        if not self.conn:
            return []
        try:
            return self.conn.execute(sql, args).fetchall()
        except sqlite3.Error:
            return []

    def finished(self):
        """When the last scan finished, or None."""
        rows = self._query("SELECT value FROM meta WHERE key = 'finished'")
        return rows[0][0] if rows else None

    def _row(self, path):
        """(id, last, size, files) for a scanned directory, or None."""
        for id_, root in self._query("SELECT id, name FROM dirs WHERE parent = 0"):
            if not _inside(path, root):
                continue
            row = self._query("SELECT id, last, size, files FROM dirs WHERE id = ?", (id_,))
            rest = path[len(root):].strip("/")
            for name in rest.split("/") if rest else ():
                row = self._query("SELECT id, last, size, files FROM dirs WHERE parent = ? AND name = ?",
                                  (row[0][0], name))
                if not row:
                    return None
            return row[0] if row else None
        return None

    def get(self, path):
        """(size, files) for a directory, or None if the scan didn't reach it."""
        row = self._row(path)
        return row[2:] if row else None

    def children(self, path):
        """{path: (size, files)} for the scanned directories directly inside path."""
        row = self._row(path)
        if not row:
            return {}
        return {os.path.join(path, name): (s, f) for name, s, f in
                self._query("SELECT name, size, files FROM dirs WHERE parent = ?", (row[0],))}

    def largest(self, under, limit=LIMIT, own=False):
        """[(path, size, files)] for the biggest directories below `under`
        (not `under` itself), largest first. With `under` above the scanned
        roots, it covers every root inside it. With own, size and files are
        only what's directly inside each directory, so a parent doesn't
        outrank the subdirectory actually holding the data."""
        cols = "own, own_files" if own else "size, files"
        row = self._row(under)
        if row:
            ranges = [(row[0], row[1])]
        else:
            ranges = [(i - 1, last) for i, root, last in
                      self._query("SELECT id, name, last FROM dirs WHERE parent = 0")
                      if _inside(root, under)]
        top = []
        for first, last in ranges:
            top += self._query(f"SELECT id, {cols} FROM dirs WHERE id > ? AND id <= ? "
                               "ORDER BY 2 DESC LIMIT ?", (first, last, limit))
        top.sort(key=lambda r: -r[1])
        return [(self._path(i), s, f) for i, s, f in top[:limit]]

    def _path(self, id_):
        rows = self._query("""
            WITH RECURSIVE up(id, parent, name, depth) AS (
                SELECT id, parent, name, 0 FROM dirs WHERE id = ?
                UNION ALL
                SELECT d.id, d.parent, d.name, up.depth + 1 FROM dirs d JOIN up ON d.id = up.parent
            ) SELECT name FROM up ORDER BY depth DESC""", (id_,))
        return os.path.join(*(r[0] for r in rows))


def annotate(path, entries, sizes=None):
    """Fill in tree_size / tree_files on the directories among entries,
    which were listed from `path`."""
    own = sizes is None
    sizes = sizes or Sizes()
    try:
        known = sizes.children(path)
    finally:
        if own:
            sizes.close()
    if not known:
        return entries
    for e in entries:
        if e.is_dir and not e.is_link:
            hit = known.get(e.path)
            if hit:
                e.tree_size, e.tree_files = hit
    return entries


def age(t, now=None):
    """'3d ago' and the like, for when the last scan finished."""
    secs = max(0, (now or time.time()) - t)
    for unit, n in (("d", 86400), ("h", 3600), ("m", 60)):
        if secs >= n:
            return f"{int(secs // n)}{unit} ago"
    return "just now"


# ------------------------------------------------------------------ CLI


def main(argv=None):
    from .model import collapse_home, human_size

    parser = argparse.ArgumentParser(prog="alexandria-dirsize", description="Scan and query folder sizes")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_scan = sub.add_parser("scan", help="scan the configured roots (or ROOT…) and replace the cache")
    p_scan.add_argument("roots", nargs="*", metavar="ROOT")
    p_scan.add_argument("-q", "--quiet", action="store_true")
    p_top = sub.add_parser("top", help="print the largest folders from the last scan")
    p_top.add_argument("path", nargs="?", default="~")
    p_top.add_argument("-n", type=int, default=20)
    p_top.add_argument("--total", action="store_true",
                       help="rank by total size rather than the files directly inside each folder")
    args = parser.parse_args(argv)

    if args.cmd == "scan":
        try:
            roots, exclude = settings(config.load())
        except config.ConfigError as e:
            print(f"alexandria-dirsize: {e}", file=sys.stderr)
            return 1
        if args.roots:
            roots, _ = settings({"dirsize": {"roots": args.roots}})
        start = time.monotonic()
        try:
            count = scan(roots, exclude)
        except AlreadyRunning as e:
            print(f"alexandria-dirsize: {e}", file=sys.stderr)
            return 1
        if not args.quiet:
            print(f"Scanned {count:,} folders under {', '.join(map(collapse_home, roots))} "
                  f"in {time.monotonic() - start:.0f}s → {cache_file()}")
        return 0

    path = os.path.realpath(os.path.expanduser(args.path))
    with Sizes() as sizes:
        finished = sizes.finished()
        if finished is None:
            print("alexandria-dirsize: no scan yet; run `alexandria-dirsize scan`", file=sys.stderr)
            return 1
        total = sizes.get(path)
        head = f"{collapse_home(path)}: {human_size(total[0])}" if total else collapse_home(path)
        print(f"{head} (scanned {age(finished)})")
        for p, size, files in sizes.largest(path, args.n, own=not args.total):
            print(f"{human_size(size):>8}  {files:>9,} files  {collapse_home(p)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
