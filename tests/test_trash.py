import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from alexandria import fileops


class TrashView(unittest.TestCase):
    """Builds a trash by hand, so nothing touches the real one."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.trash = self.root / "Trash"
        (self.trash / "files").mkdir(parents=True)
        (self.trash / "info").mkdir()
        self.home = self.root / "home"
        self.home.mkdir()
        p = patch.object(fileops, "all_trash_dirs", return_value=[(str(self.trash), None)])
        p.start()
        self.addCleanup(p.stop)

    def put(self, original, trashed_name=None, when="2026-10-19T12:00:00", is_dir=False, path_line=None):
        name = trashed_name or os.path.basename(original)
        item = self.trash / "files" / name
        if is_dir:
            item.mkdir()
            (item / "inside.txt").write_text("x")
        else:
            item.write_text(name)
        quoted = path_line or str(original).replace(" ", "%20")
        (self.trash / "info" / f"{name}.trashinfo").write_text(
            f"[Trash Info]\nPath={quoted}\nDeletionDate={when}\n")
        return item

    def test_lists_newest_first_with_original_paths(self):
        self.put(self.home / "old.txt", when="2026-01-01T00:00:00")
        self.put(self.home / "with space.txt", when="2026-10-19T12:00:00")
        (self.trash / "files" / "orphan").write_text("no info")
        (self.trash / "info" / "gone.trashinfo").write_text("[Trash Info]\nPath=/x/gone\n")
        items = fileops.list_trash()
        self.assertEqual([i.original for i in items],
                         [str(self.home / "with space.txt"), str(self.home / "old.txt")])
        self.assertEqual(items[0].deleted, time.mktime(time.strptime("2026-10-19T12:00:00", "%Y-%m-%dT%H:%M:%S")))

    def test_relative_paths_resolve_against_the_mount(self):
        with patch.object(fileops, "all_trash_dirs", return_value=[(str(self.trash), "/media/usb")]):
            self.put("photos/a.jpg", "a.jpg", path_line="photos/a.jpg")
            self.assertEqual(fileops.list_trash()[0].original, "/media/usb/photos/a.jpg")

    def test_restore_recreates_folder_and_avoids_overwriting(self):
        self.put(self.home / "gone" / "deep" / "a.txt")
        self.put(self.home / "b.txt")
        (self.home / "b.txt").write_text("newer")
        items = {os.path.basename(i.original): i for i in fileops.list_trash()}
        done, errors, restored = fileops.restore([items["a.txt"], items["b.txt"]])
        self.assertEqual((done, errors), (2, []))
        self.assertEqual(restored, [str(self.home / "gone" / "deep" / "a.txt"), str(self.home / "b_1.txt")])
        self.assertEqual((self.home / "b.txt").read_text(), "newer")
        self.assertEqual(fileops.list_trash(), [])
        self.assertEqual(list((self.trash / "info").iterdir()), [])

    def test_delete_from_trash(self):
        self.put(self.home / "d", is_dir=True)
        self.put(self.home / "keep.txt")
        d = next(i for i in fileops.list_trash() if i.original.endswith("/d"))
        self.assertEqual(fileops.delete_from_trash([d]), (1, []))
        self.assertEqual([os.path.basename(i.original) for i in fileops.list_trash()], ["keep.txt"])

    def test_empty_removes_everything_including_orphans(self):
        self.put(self.home / "a.txt")
        self.put(self.home / "d", is_dir=True)
        (self.trash / "files" / "orphan").write_text("no info")
        (self.trash / "directorysizes").write_text("")
        done, errors = fileops.empty_trash()
        self.assertEqual((done, errors), (3, []))
        self.assertEqual(list((self.trash / "files").iterdir()), [])
        self.assertEqual(list((self.trash / "info").iterdir()), [])
        self.assertFalse((self.trash / "directorysizes").exists())

    def test_trashinfo_for(self):
        item = self.put(self.home / "a.txt")
        self.assertEqual(fileops.trashinfo_for(str(item)), str(self.trash / "info" / "a.txt.trashinfo"))
        self.assertIsNone(fileops.trashinfo_for(str(self.home / "a.txt")))


if __name__ == "__main__":
    unittest.main()
