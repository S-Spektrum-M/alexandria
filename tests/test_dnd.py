import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, Gio, Gtk

from alexandria import column
from alexandria.model import Entry


def file_list(*paths):
    return Gdk.FileList.new_from_list([Gio.File.new_for_path(str(p)) for p in paths])


class Drop(unittest.TestCase):
    def setUp(self):
        if not Gtk.init_check():
            self.skipTest("no display")
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cwd = Path(self.tmp.name)
        (self.cwd / "sub").mkdir()
        (self.cwd / "a.txt").write_text("a")
        self.col = column.FileColumn()
        self.col.enable_dnd(lambda e: [e.path], lambda e: e.path if e and e.is_dir else str(self.cwd),
                            lambda *a: None)

    def resolve(self, value, row_path=None):
        row = None
        if row_path is not None:
            row = column.EntryRow(False)
            row.entry = Entry(str(row_path), Path(row_path).name, os.stat(row_path), os.lstat(row_path))
        with patch.object(self.col, "_row_at", return_value=row):
            return self.col._resolve_drop(value, 0, 0)

    def test_file_onto_folder_row_targets_folder(self):
        dest, row, paths = self.resolve(file_list(self.cwd / "a.txt"), self.cwd / "sub")
        self.assertEqual(dest, str(self.cwd / "sub"))
        self.assertIsNotNone(row)
        self.assertEqual(paths, [str(self.cwd / "a.txt")])

    def test_drop_back_into_same_folder_is_refused(self):
        self.assertIsNone(self.resolve(file_list(self.cwd / "a.txt")))
        self.assertIsNone(self.resolve(file_list(self.cwd / "a.txt"), self.cwd / "a.txt"))

    def test_folder_onto_itself_is_refused(self):
        self.assertIsNone(self.resolve(file_list(self.cwd / "sub"), self.cwd / "sub"))

    def test_remote_files_are_refused(self):
        remote = Gdk.FileList.new_from_list([Gio.File.new_for_uri("https://example.com/x.png")])
        self.assertIsNone(self.resolve(remote))

    def test_external_files_land_in_column_folder(self):
        with tempfile.TemporaryDirectory() as other:
            dest, row, _ = self.resolve(file_list(Path(other)))
        self.assertEqual(dest, str(self.cwd))
        self.assertIsNone(row)

    def test_same_filesystem_moves(self):
        action = column._preferred_action([str(self.cwd / "a.txt")], str(self.cwd / "sub"))
        self.assertEqual(action, Gdk.DragAction.MOVE)
        self.assertEqual(column._preferred_action(None, str(self.cwd)), Gdk.DragAction.COPY)


if __name__ == "__main__":
    unittest.main()
