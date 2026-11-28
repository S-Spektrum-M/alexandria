import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from alexandria.keymap import KEYMAP, KeyTrie
from alexandria.window import Window


class YankAppendTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.dir_a = self.root / "a"
        self.dir_b = self.root / "b"
        self.dir_a.mkdir()
        self.dir_b.mkdir()
        self.file_a = self.dir_a / "one.txt"
        self.file_b = self.dir_b / "two.txt"
        self.file_c = self.dir_b / "three.txt"
        self.file_a.write_text("1")
        self.file_b.write_text("2")
        self.file_c.write_text("3")

    def make_window(self, targets):
        win = SimpleNamespace(
            tab=SimpleNamespace(cwd=str(self.dir_a), marks=set()),
            yanked=[],
            yank_cut=False,
            visual_anchor=None,
            file_clip_provider=None,
            targets=Mock(return_value=list(targets)),
            _refuse_in_trash=Mock(return_value=False),
            get_clipboard=Mock(return_value=Mock()),
            _sync_flags=Mock(),
            _update_status=Mock(),
            message=Mock(),
        )
        return win

    def test_keymap_binds_ctrl_y_and_ctrl_x(self):
        trie = KeyTrie(KEYMAP)
        self.assertEqual(trie.lookup(["<C-y>"]), ("match", ("yank", (False, True))))
        self.assertEqual(trie.lookup(["<C-x>"]), ("match", ("yank", (True, True))))

    @patch("alexandria.window.file_clipboard.publish", side_effect=lambda _c, p, cut: (tuple(p), cut))
    def test_append_yank_accumulates_across_directories_and_deduplicates(self, publish):
        win = self.make_window([str(self.file_a)])
        Window.act_yank(win, False)
        self.assertEqual(win.yanked, [str(self.file_a)])
        self.assertFalse(win.yank_cut)

        # Move to another directory and append two files (plus a duplicate of file_a)
        win.targets.return_value = [str(self.file_a), str(self.file_b), str(self.file_c)]
        Window.act_yank(win, False, append=True)

        self.assertEqual(win.yanked, [str(self.file_a), str(self.file_b), str(self.file_c)])
        self.assertFalse(win.yank_cut)
        self.assertEqual(publish.call_args.args[1], [str(self.file_a), str(self.file_b), str(self.file_c)])
        win.message.assert_called_with("Added 2 to yank (3 total)")

        # Appending an already-yanked item keeps list unchanged
        win.targets.return_value = [str(self.file_b)]
        Window.act_yank(win, False, append=True)
        self.assertEqual(win.yanked, [str(self.file_a), str(self.file_b), str(self.file_c)])
        win.message.assert_called_with("Already yanked (3 total)")

    @patch("alexandria.window.file_clipboard.publish", side_effect=lambda _c, p, cut: (tuple(p), cut))
    def test_append_cut_accumulates_and_refuses_mixing_with_copy(self, publish):
        win = self.make_window([str(self.file_a)])
        Window.act_yank(win, True)
        self.assertTrue(win.yank_cut)

        win.targets.return_value = [str(self.file_b)]
        Window.act_yank(win, True, append=True)
        self.assertEqual(win.yanked, [str(self.file_a), str(self.file_b)])
        self.assertTrue(win.yank_cut)
        win.message.assert_called_with("Added 1 to cut (2 total)")

        # Mixing copy-append with an active cut is refused
        publish.reset_mock()
        win.targets.return_value = [str(self.file_c)]
        Window.act_yank(win, False, append=True)
        publish.assert_not_called()
        self.assertEqual(win.yanked, [str(self.file_a), str(self.file_b)])
        win.message.assert_called_with("Cannot mix cut and yank (Y clears)", error=True)

    @patch("alexandria.window.file_clipboard.publish", side_effect=lambda _c, p, cut: (tuple(p), cut))
    def test_append_when_empty_acts_like_normal_yank(self, publish):
        win = self.make_window([str(self.file_a)])
        Window.act_yank(win, False, append=True)
        self.assertEqual(win.yanked, [str(self.file_a)])
        win.message.assert_called_with("Yanked 1 item(s)")


if __name__ == "__main__":
    unittest.main()
