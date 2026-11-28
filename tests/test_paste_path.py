import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from gi.repository import Gio, GLib

from alexandria import clipboard
from alexandria.keymap import KEYMAP, KeyTrie, picker_keymap, with_overrides
from alexandria.picker import Picker
from alexandria.window import Window


class PastePathTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.sub = self.root / "sub"
        self.sub.mkdir()
        self.file_a = self.sub / "report.pdf"
        self.file_a.write_text("pdf")
        self.file_b = self.sub / "notes.txt"
        self.file_b.write_text("notes")
        self.hidden = self.sub / ".env"
        self.hidden.write_text("SECRET=1")

    def make_window(self, picker=None, show_hidden=False):
        tab = SimpleNamespace(cwd=str(self.root), marks=set())
        win = SimpleNamespace(
            tab=tab,
            picker=picker,
            show_hidden=show_hidden,
            type_filter_on=bool(picker and picker.filters),
            cd=Mock(),
            message=Mock(),
            act_save_prompt=Mock(),
            _refresh_marks=Mock(),
        )
        win._jump_to_paths = lambda paths: Window._jump_to_paths(win, paths)
        win.act_paste_path = lambda: Window.act_paste_path(win)
        return win

    def test_keymap_binds_ctrl_v(self):
        self.assertEqual(KeyTrie(KEYMAP).lookup(["<C-v>"]), ("match", ("paste_path", ())))
        picker = Picker("file")
        trie = KeyTrie(with_overrides(KEYMAP, picker_keymap(picker)))
        self.assertEqual(trie.lookup(["<C-v>"]), ("match", ("paste_path", ())))

    def test_parse_paths_text_handles_plain_quoted_tilde_and_uris(self):
        uri = Gio.File.new_for_path(str(self.file_a)).get_uri()
        text = "\n".join([
            "",
            f"  '{self.file_a}'  ",
            f'"{self.file_b}"',
            uri,  # duplicate of file_a
            "not a path",
            "~/somefile",
        ])
        parsed = clipboard.parse_paths_text(text)
        self.assertEqual(
            parsed,
            [
                str(self.file_a),
                str(self.file_b),
                os.path.normpath(os.path.expanduser("~/somefile")),
            ],
        )

    def test_read_paths_prefers_file_clipboard_and_falls_back_to_text(self):
        clip = Mock()
        seen = []
        with patch.object(clipboard, "read", side_effect=lambda _c, cb: cb([str(self.file_a)], False, None)):
            clipboard.read_paths(clip, lambda paths, err: seen.append((paths, err)))
        self.assertEqual(seen, [([str(self.file_a)], None)])
        clip.read_text_async.assert_not_called()

        seen.clear()
        clip.read_text_finish.return_value = f"{self.file_b}\n"
        clip.read_text_async.side_effect = lambda _cancel, cb: cb(clip, object())
        with patch.object(clipboard, "read", side_effect=lambda _c, cb: cb([], False, "no file format")):
            clipboard.read_paths(clip, lambda paths, err: seen.append((paths, err)))
        self.assertEqual(seen, [([str(self.file_b)], None)])

    def test_read_paths_reports_text_error(self):
        clip = Mock()
        clip.read_text_finish.side_effect = GLib.Error("empty")
        clip.read_text_async.side_effect = lambda _cancel, cb: cb(clip, object())
        seen = []
        with patch.object(clipboard, "read", side_effect=lambda _c, cb: cb([], False, "no file format")):
            clipboard.read_paths(clip, lambda paths, err: seen.append((paths, err)))
        self.assertEqual(seen, [([], "empty")])

    def test_normal_mode_jumps_to_file_and_dir(self):
        win = self.make_window()
        win._jump_to_paths([str(self.file_a)])
        win.cd.assert_called_once_with(str(self.sub), focus="report.pdf")

        win.cd.reset_mock()
        win._jump_to_paths([str(self.sub)])
        win.cd.assert_called_once_with(str(self.sub))

    def test_picker_file_enables_hidden_and_disables_blocking_filter(self):
        win = self.make_window(picker=Picker("file", filters=["*.png"]), show_hidden=False)
        win._jump_to_paths([str(self.hidden)])
        self.assertTrue(win.show_hidden)
        self.assertFalse(win.type_filter_on)
        win.cd.assert_called_once_with(str(self.sub), focus=".env")

    def test_picker_files_marks_multiple_pasted_files(self):
        win = self.make_window(picker=Picker("files"))
        win._jump_to_paths([str(self.file_a), str(self.file_b)])
        self.assertEqual(win.tab.marks, {str(self.file_a), str(self.file_b)})
        win.cd.assert_called_once_with(str(self.sub), focus="report.pdf")
        win._refresh_marks.assert_called_once()

    def test_picker_dir_focuses_folder_in_parent(self):
        win = self.make_window(picker=Picker("dir"))
        win._jump_to_paths([str(self.sub)])
        win.cd.assert_called_once_with(str(self.root), focus="sub")

    def test_picker_save_accepts_new_filename_in_existing_dir(self):
        win = self.make_window(picker=Picker("save", name="untitled.txt"))
        target = self.sub / "new_output.csv"
        win._jump_to_paths([str(target)])
        win.cd.assert_called_once_with(str(self.sub), focus=None)
        win.act_save_prompt.assert_called_once_with("new_output.csv")

    def test_missing_path_shows_error(self):
        win = self.make_window()
        win._jump_to_paths([str(self.root / "nope.txt")])
        win.cd.assert_not_called()
        win.message.assert_called_once()
        self.assertTrue(win.message.call_args.kwargs.get("error"))


if __name__ == "__main__":
    unittest.main()
