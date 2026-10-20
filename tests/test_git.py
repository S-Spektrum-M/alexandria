import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from alexandria.git import find_root
from alexandria.keymap import KEYMAP, KeyTrie
from alexandria.window import Window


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


if __name__ == "__main__":
    unittest.main()
