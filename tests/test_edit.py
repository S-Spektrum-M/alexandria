import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from alexandria.keymap import KEYMAP, KeyTrie
from alexandria.model import Entry
from alexandria.window import Window


class EditActionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.config_home = self.root / "config"
        self.html = self.root / "index.html"
        self.html.write_text("<h1>hi</h1>\n")
        self.dotfile = self.root / ".bashrc"
        self.dotfile.write_text("export FOO=1\n")
        self.subdir = self.root / "sub"
        self.subdir.mkdir()
        self.nested = self.subdir / "notes.md"
        self.nested.write_text("line1\nline2\nmatch\n")

        self.env_patcher = patch.dict(
            os.environ,
            {
                "XDG_CONFIG_HOME": str(self.config_home),
                "VISUAL": "",
                "EDITOR": "nvim",
                "ALEXANDRIA_TERMINAL": "ghostty",
            },
            clear=False,
        )
        self.env_patcher.start()
        self.addCleanup(self.env_patcher.stop)

    def make_entry(self, path, match_line=None, locked=False):
        e = Entry.from_path(str(path))
        self.assertIsNotNone(e)
        if match_line is not None:
            e.match_line = match_line
        e.locked = locked
        return e

    def make_window(self, entries, cursor=0, marks=None):
        tab = SimpleNamespace(cwd=str(self.root), marks=set(marks or ()))
        win = SimpleNamespace(
            tab=tab,
            entries=list(entries),
            cursor=cursor,
            message=Mock(),
        )
        win.hovered = lambda: Window.hovered(win)
        win.targets = lambda: Window.targets(win)
        win.act_edit = lambda: Window.act_edit(win)
        return win

    def test_keymap_binds_e_to_edit(self):
        trie = KeyTrie(KEYMAP)
        self.assertEqual(trie.lookup(["e"]), ("match", ("edit", ())))

    @patch("alexandria.window.subprocess.Popen")
    def test_edit_hovered_file(self, popen):
        win = self.make_window([self.make_entry(self.html)])
        win.act_edit()

        popen.assert_called_once()
        cmd = popen.call_args.args[0]
        kwargs = popen.call_args.kwargs
        self.assertEqual(cmd, ["ghostty", "-e", "nvim", str(self.html)])
        self.assertEqual(kwargs["cwd"], str(self.root))
        self.assertTrue(kwargs["start_new_session"])
        self.assertEqual(kwargs["env"]["ALEXANDRIA_LAUNCHED"], "1")
        self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
        win.message.assert_called_with("Editing index.html in nvim")

    @patch("alexandria.window.subprocess.Popen")
    def test_edit_search_result_passes_match_line(self, popen):
        entry = self.make_entry(self.nested, match_line=42)
        win = self.make_window([entry])
        win.act_edit()

        popen.assert_called_once()
        cmd = popen.call_args.args[0]
        self.assertEqual(cmd, ["ghostty", "-e", "nvim", "+42", str(self.nested)])
        win.message.assert_called_with("Editing notes.md:42 in nvim")

    @patch("alexandria.window.subprocess.Popen")
    def test_edit_single_marked_search_result_carries_match_line(self, popen):
        e1 = self.make_entry(self.html, match_line=7)
        e2 = self.make_entry(self.nested, match_line=19)
        # Cursor on e1, but only e2 is marked
        win = self.make_window([e1, e2], cursor=0, marks={str(self.nested)})
        win.act_edit()

        popen.assert_called_once()
        cmd = popen.call_args.args[0]
        self.assertEqual(cmd, ["ghostty", "-e", "nvim", "+19", str(self.nested)])
        win.message.assert_called_with("Editing notes.md:19 in nvim")

    @patch("alexandria.window.subprocess.Popen")
    def test_edit_marked_files_skips_dirs_and_omits_line(self, popen):
        e1 = self.make_entry(self.dotfile, match_line=3)
        e2 = self.make_entry(self.html, match_line=10)
        e3 = self.make_entry(self.subdir)
        win = self.make_window(
            [e1, e2, e3],
            cursor=0,
            marks={str(self.html), str(self.dotfile), str(self.subdir)},
        )
        win.act_edit()

        popen.assert_called_once()
        cmd = popen.call_args.args[0]
        expected_files = sorted([str(self.dotfile), str(self.html)])
        self.assertEqual(cmd, ["ghostty", "-e", "nvim", *expected_files])
        win.message.assert_called_with("Editing 2 files in nvim")

    @patch("alexandria.window.subprocess.Popen")
    def test_edit_refuses_hovered_directory(self, popen):
        win = self.make_window([self.make_entry(self.subdir)])
        win.act_edit()

        popen.assert_not_called()
        win.message.assert_called_with("sub is a directory")

    @patch("alexandria.window.subprocess.Popen")
    def test_edit_refuses_locked_hovered_file(self, popen):
        win = self.make_window([self.make_entry(self.html, locked=True)])
        win.act_edit()

        popen.assert_not_called()
        win.message.assert_called_with("index.html is locked · press cl to unlock")

    @patch("alexandria.window.subprocess.Popen")
    @patch("alexandria.window.lock.is_locked")
    def test_edit_skips_locked_in_marked_selection(self, is_locked, popen):
        is_locked.side_effect = lambda p: p == str(self.html)
        e1 = self.make_entry(self.html, locked=True)
        e2 = self.make_entry(self.dotfile, locked=False)
        win = self.make_window([e1, e2], marks={str(self.html), str(self.dotfile)})
        win.act_edit()

        popen.assert_called_once()
        self.assertEqual(popen.call_args.args[0], ["ghostty", "-e", "nvim", str(self.dotfile)])

    @patch("alexandria.window.subprocess.Popen")
    def test_edit_splits_editor_args_and_defaults_terminal(self, popen):
        with patch.dict(os.environ, {"VISUAL": "nvim -u NONE", "ALEXANDRIA_TERMINAL": ""}):
            win = self.make_window([self.make_entry(self.dotfile, match_line=5)])
            win.act_edit()

        popen.assert_called_once()
        self.assertEqual(
            popen.call_args.args[0],
            ["alacritty", "-e", "nvim", "-u", "NONE", "+5", str(self.dotfile)],
        )

    @patch("alexandria.window.subprocess.Popen")
    def test_edit_reports_missing_editor(self, popen):
        empty_path = str(self.root / "empty-bin")
        with patch.dict(os.environ, {"VISUAL": "", "EDITOR": "", "PATH": empty_path}):
            win = self.make_window([self.make_entry(self.html)])
            win.act_edit()

        popen.assert_not_called()
        win.message.assert_called_with("Set $EDITOR to edit files", error=True)

    @patch("alexandria.window.subprocess.Popen", side_effect=FileNotFoundError(2, "No such file or directory"))
    def test_edit_reports_terminal_spawn_error(self, popen):
        win = self.make_window([self.make_entry(self.html)])
        win.act_edit()

        popen.assert_called_once()
        win.message.assert_called_with("ghostty: No such file or directory", error=True)


if __name__ == "__main__":
    unittest.main()
