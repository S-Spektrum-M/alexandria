import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from alexandria.git import RepoStatus, find_root
from alexandria.keymap import KEYMAP, KeyTrie
from alexandria.window import GitStatusState, Window, _git_status_entries


class GitRootTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_keymap_binds_gG_to_git_root(self):
        trie = KeyTrie(KEYMAP)
        self.assertEqual(trie.lookup(["g", "G"]), ("match", ("git_root", ())))

    def test_find_root_locates_enclosing_repo(self):
        repo = self.root / "repo"
        sub = repo / "a" / "b"
        sub.mkdir(parents=True)
        (repo / ".git").mkdir()

        self.assertEqual(find_root(str(sub)), str(repo))
        self.assertEqual(find_root(str(repo)), str(repo))

    def test_find_root_returns_none_outside_repo(self):
        outside = self.root / "outside" / "nested"
        outside.mkdir(parents=True)

        real_stat = os.stat
        root_dev = real_stat(str(self.root)).st_dev

        def fake_stat(p, *args, **kwargs):
            st = real_stat(p, *args, **kwargs)
            # Treat self.root's parent as a different filesystem so any outer
            # repo above tmpdir cannot interfere.
            if Path(p) == self.root.parent:
                return SimpleNamespace(st_dev=root_dev + 1)
            return st

        with patch("alexandria.git.os.stat", side_effect=fake_stat):
            self.assertIsNone(find_root(str(outside)))

    def test_find_root_stops_at_filesystem_boundary(self):
        repo = self.root / "repo"
        mount = repo / "mnt"
        inside = mount / "sub"
        inside.mkdir(parents=True)
        (repo / ".git").mkdir()

        real_stat = os.stat

        def fake_stat(p, *args, **kwargs):
            st = real_stat(p, *args, **kwargs)
            path_obj = Path(p)
            if path_obj == mount or mount in path_obj.parents:
                return SimpleNamespace(st_dev=st.st_dev + 100)
            return st

        with patch("alexandria.git.os.stat", side_effect=fake_stat):
            self.assertIsNone(find_root(str(inside)))
            self.assertIsNone(find_root(str(mount)))
            self.assertEqual(find_root(str(repo)), str(repo))

    def test_act_git_root_changes_directory_when_in_repo(self):
        repo = self.root / "repo"
        sub = repo / "src"
        sub.mkdir(parents=True)
        (repo / ".git").mkdir()

        win = SimpleNamespace(
            tab=SimpleNamespace(cwd=str(sub)),
            cd=Mock(),
            message=Mock(),
        )
        Window.act_git_root(win)

        win.cd.assert_called_once_with(str(repo))
        win.message.assert_not_called()

    def test_act_git_root_shows_error_when_outside_repo(self):
        win = SimpleNamespace(
            tab=SimpleNamespace(cwd=str(self.root)),
            cd=Mock(),
            message=Mock(),
        )
        with patch("alexandria.window.find_root", return_value=None):
            Window.act_git_root(win)

        win.cd.assert_not_called()
        win.message.assert_called_once_with("Not in a git repository", error=True)


class GitStatusViewTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_keymap_binds_gS_to_git_status(self):
        trie = KeyTrie(KEYMAP)
        self.assertEqual(trie.lookup(["g", "S"]), ("match", ("git_status", ())))

    def test_repo_status_changed_excludes_ignored_and_orders_by_priority(self):
        status = RepoStatus(
            str(self.root),
            "main",
            {
                "ignored.log": "ignored",
                "z_untracked.txt": "untracked",
                "b_mod.py": "modified",
                "a_mod.py": "modified",
                "conflict.py": "conflict",
                "added.py": "added",
            },
        )
        self.assertEqual(
            status.changed(),
            [
                ("conflict.py", "conflict"),
                ("a_mod.py", "modified"),
                ("b_mod.py", "modified"),
                ("added.py", "added"),
                ("z_untracked.txt", "untracked"),
            ],
        )

    def test_git_status_entries_builds_labelled_entries_and_skips_missing(self):
        repo = self.root / "repo"
        (repo / "src").mkdir(parents=True)
        mod = repo / "src" / "app.py"
        mod.write_text("print(1)\n")
        untracked = repo / "notes.txt"
        untracked.write_text("hi\n")

        fake_status = RepoStatus(
            str(repo),
            "main",
            {
                "src/app.py": "modified",
                "deleted.py": "deleted",
                "notes.txt": "untracked",
                "build.log": "ignored",
            },
        )
        with patch("alexandria.window.read_status", return_value=fake_status):
            entries = _git_status_entries(str(repo))

        self.assertEqual([(e.label, e.git, e.path) for e in entries], [
            ("src/app.py", "modified", str(mod)),
            ("notes.txt", "untracked", str(untracked)),
        ])

    def test_act_git_status_enters_and_toggles_view(self):
        repo = self.root / "repo"
        sub = repo / "src"
        sub.mkdir(parents=True)
        (repo / ".git").mkdir()

        tab = SimpleNamespace(cwd=str(sub), search=None)
        win = SimpleNamespace(
            tab=tab,
            git=SimpleNamespace(enabled=True),
            listed_dir=str(sub),
            visual_anchor=1,
            reload=Mock(),
            message=Mock(),
            _end_search=Mock(),
        )
        win._in_git_status = lambda: Window._in_git_status(win)

        Window.act_git_status(win)
        self.assertIsInstance(tab.search, GitStatusState)
        self.assertEqual(tab.search.root, str(repo))
        self.assertIsNone(win.listed_dir)
        self.assertIsNone(win.visual_anchor)
        win.reload.assert_called_once()

        # Pressing gS again leaves the view
        Window.act_git_status(win)
        win._end_search.assert_called_once()

    def test_act_git_status_outside_repo_errors(self):
        tab = SimpleNamespace(cwd=str(self.root), search=None)
        win = SimpleNamespace(
            tab=tab,
            git=SimpleNamespace(enabled=True),
            reload=Mock(),
            message=Mock(),
        )
        win._in_git_status = lambda: Window._in_git_status(win)
        with patch("alexandria.window.find_root", return_value=None):
            Window.act_git_status(win)
        self.assertIsNone(tab.search)
        win.reload.assert_not_called()
        win.message.assert_called_once_with("Not in a git repository", error=True)


if __name__ == "__main__":
    unittest.main()
