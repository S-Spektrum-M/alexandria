"""Git status indicators.

Listings are shown first; `git status` then runs in a worker thread per repo
and the indicators are filled in when it finishes (the "second pass").
"""

import os
import shutil
import subprocess
import threading

from gi.repository import GLib

# When a directory folds its children into one indicator, the highest wins.
PRIORITY = {
    "ignored": 0,
    "untracked": 1,
    "added": 2,
    "renamed": 3,
    "deleted": 4,
    "modified": 5,
    "conflict": 6,
}

GLYPHS = {
    "modified": "M",
    "added": "A",
    "deleted": "D",
    "renamed": "R",
    "untracked": "?",
    "ignored": "!",
    "conflict": "U",
}

_CONFLICTS = {"DD", "AU", "UD", "UA", "DU", "AA", "UU"}


def find_root(path):
    """The work tree containing path, or None. Lexical walk, no subprocess."""
    p = os.path.abspath(path)
    try:
        dev = os.stat(p).st_dev
    except OSError:
        return None
    while True:
        if os.path.basename(p) == ".git":
            return None
        if os.path.exists(os.path.join(p, ".git")):
            return p
        up = os.path.dirname(p)
        if up == p:
            return None
        try:
            if os.stat(up).st_dev != dev:
                return None
        except OSError:
            return None
        p = up


def _classify(xy):
    if xy == "??":
        return "untracked"
    if xy == "!!":
        return "ignored"
    if xy in _CONFLICTS:
        return "conflict"
    if "D" in xy:
        return "deleted"
    if xy[0] in "RC":
        return "renamed"
    if xy[0] == "A":
        return "added"
    return "modified"


def _parse_branch(line):
    # "main...origin/main [ahead 1, behind 2]", "No commits yet on main", "HEAD (no branch)"
    head, _, track = line.partition(" [")
    if head.startswith("No commits yet on "):
        head = head[len("No commits yet on "):]
    elif head.startswith("HEAD (no branch)"):
        head = "detached"
    head = head.split("...", 1)[0]
    track = track.rstrip("]")
    for part in track.split(", ") if track else ():
        kind, _, n = part.partition(" ")
        if kind == "ahead":
            head += f" ↑{n}"
        elif kind == "behind":
            head += f" ↓{n}"
    return head


class RepoStatus:
    def __init__(self, root, branch, files):
        self.root = root
        self.branch = branch
        self.files = files  # repo-relative path -> code (dirs without trailing "/")
        self.dirs = {}  # repo-relative dir -> strongest code among descendants
        for rel, code in files.items():
            if code == "ignored":
                continue  # a dir holding ignored files isn't itself ignored
            d = os.path.dirname(rel)
            while True:
                key = d or "."
                old = self.dirs.get(key)
                if old is not None and PRIORITY[old] >= PRIORITY[code]:
                    break  # ancestors already carry something at least as strong
                self.dirs[key] = code
                if not d:
                    break
                d = os.path.dirname(d)

    def lookup(self, path, is_dir):
        rel = os.path.relpath(path, self.root)
        if rel.startswith(".."):
            return ""
        if rel == ".git" or rel.startswith(".git" + os.sep):
            return ""
        code = self.files.get(rel)
        if code:
            return code
        if is_dir:
            code = self.dirs.get(rel)
            if code:
                return code
        # inside an untracked/ignored directory that git reported as a whole
        d = os.path.dirname(rel)
        while d:
            code = self.files.get(d)
            if code in ("untracked", "ignored"):
                return code
            d = os.path.dirname(d)
        return ""

    def changed(self):
        """Return [(rel_path, code), ...] for non-ignored items, highest priority first."""
        items = [(rel, code) for rel, code in self.files.items() if code != "ignored"]
        items.sort(key=lambda pair: (-PRIORITY[pair[1]], pair[0].lower()))
        return items


def read_status(root):
    """Run git status for the work tree at root. Returns RepoStatus or None."""
    try:
        p = subprocess.run(
            ["git", "--no-optional-locks", "-C", root, "status",
             "--porcelain=v1", "-z", "--branch", "--ignored=matching", "-unormal"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if p.returncode != 0:
        return None

    branch = ""
    files = {}
    records = iter(os.fsdecode(p.stdout).split("\0"))
    for rec in records:
        if len(rec) < 4:
            continue
        if rec.startswith("## "):
            branch = _parse_branch(rec[3:])
            continue
        xy, path = rec[:2], rec[3:]
        if xy[0] in "RC":
            next(records, None)  # the original path of a rename/copy
        files[path.rstrip("/")] = _classify(xy)
    return RepoStatus(root, branch, files)


# Codes whose working-tree file has something to diff against HEAD.
DIFFABLE = {"modified", "added", "renamed", "conflict"}
DIFF_MAX_BYTES = 256 * 1024


def read_diff(path):
    """`git diff HEAD` for one file, from the first hunk on. None if there's
    nothing textual to show (no repo, no changes, binary, git failure)."""
    root = find_root(os.path.dirname(path))
    if not root:
        return None
    rel = os.path.relpath(path, root)
    base = ["git", "--no-optional-locks", "-C", root, "diff",
            "--no-color", "--no-ext-diff", "--no-textconv"]
    # HEAD is missing before the first commit; then diff the index instead.
    for cmd in (base + ["HEAD", "--", rel], base + ["--cached", "--", rel]):
        try:
            p = subprocess.run(
                cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, timeout=10,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        if p.returncode == 0:
            break
    else:
        return None
    out = p.stdout[:DIFF_MAX_BYTES].decode("utf-8", errors="replace")
    start = out.find("\n@@")
    if start < 0:
        return None  # empty, or "Binary files … differ"
    return out[start + 1:]


class GitTracker:
    """Caches one RepoStatus per repo root and refreshes it off the main thread.

    on_update(root) is called on the main loop whenever a root's status lands.
    Refreshes requested while one is running are coalesced into a single rerun.
    """

    def __init__(self, on_update):
        self.on_update = on_update
        self.enabled = shutil.which("git") is not None
        self.cache = {}
        self.running = set()
        self.stale = set()

    def get(self, root):
        return self.cache.get(root) if root else None

    def known(self, root):
        return root in self.cache or root in self.running

    def refresh(self, root):
        if not (self.enabled and root):
            return
        if root in self.running:
            self.stale.add(root)
            return
        self.running.add(root)

        def work():
            status = read_status(root)
            GLib.idle_add(self._done, root, status)

        threading.Thread(target=work, daemon=True).start()

    def _done(self, root, status):
        self.running.discard(root)
        if status is None:
            self.cache.pop(root, None)
        else:
            self.cache[root] = status
        self.on_update(root)
        if root in self.stale:
            self.stale.discard(root)
            self.refresh(root)
        return False
