import errno
import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from alexandria import fileops, undo


class UndoTests(unittest.TestCase):
    def setUp(self):
        # Inside the project rather than /tmp: tmpfs mounts often have no trash.
        self.tmp = tempfile.TemporaryDirectory(prefix=".undo-test-", dir=Path(__file__).parent)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.started = time.time()
        self.addCleanup(self.purge_trash)
        self.stack = undo.UndoStack()
        self.src_dir = self.root / "src"
        self.dest = self.root / "dest"
        self.src_dir.mkdir()
        self.dest.mkdir()
        self.src = self.src_dir / "item"
        self.src.write_text("new")

    def purge_trash(self):
        """Delete whatever these tests left in the trash."""
        for trash, _base in fileops._trash_dirs(self.tmp.name + "/x"):
            info_dir = Path(trash) / "info"
            if not info_dir.is_dir():
                continue
            for info in info_dir.glob("*.trashinfo"):
                recorded = fileops._trashinfo_path(info) or b""
                if os.fsencode(self.tmp.name) in recorded:
                    item = Path(trash) / "files" / info.name[:-len(".trashinfo")]
                    if item.is_dir() and not item.is_symlink():
                        shutil.rmtree(item)
                    elif item.exists() or item.is_symlink():
                        item.unlink()
                    info.unlink()

    def record(self, fn, *args):
        journal = undo.Journal()
        result = fn(*args, journal=journal)
        journal.finish()
        self.stack.push("test", journal.steps)
        return result

    def undo(self):
        group = self.stack.peek()
        done, notes = undo.revert(group, fileops.TransferProgress())
        self.stack.reverted(group, done)
        return done, notes

    def in_trash(self, path):
        return str(path) in fileops.find_in_trash([str(path)], self.started)

    def test_copy(self):
        self.record(fileops.paste, [str(self.src)], str(self.dest), False, False)
        copy = self.dest / "item"
        self.assertEqual(copy.read_text(), "new")
        self.assertEqual(self.undo(), (1, []))
        self.assertFalse(copy.exists())
        self.assertTrue(self.in_trash(copy))
        self.assertTrue(self.src.exists())
        self.assertIsNone(self.stack.peek())

    def test_copy_with_collision_undoes_renamed_copy(self):
        (self.dest / "item").write_text("old")
        self.record(fileops.paste, [str(self.src)], str(self.dest), False, False)
        self.assertEqual(self.undo(), (1, []))
        self.assertEqual((self.dest / "item").read_text(), "old")
        self.assertFalse((self.dest / "item_1").exists())

    def test_move_within_filesystem(self):
        self.record(fileops.paste, [str(self.src)], str(self.dest), True, False)
        self.assertFalse(self.src.exists())
        self.assertEqual(self.undo(), (1, []))
        self.assertEqual(self.src.read_text(), "new")
        self.assertFalse((self.dest / "item").exists())

    def test_move_across_filesystems(self):
        original = fileops.os.rename
        def rename(src, dest):
            if src == str(self.src):
                raise OSError(errno.EXDEV, "cross device")
            return original(src, dest)
        with patch.object(fileops.os, "rename", side_effect=rename):
            self.record(fileops.paste, [str(self.src)], str(self.dest), True, False)
        self.assertIsInstance(self.stack.peek().steps[0], undo.MovedAcross)
        self.assertFalse(self.src.exists())
        self.assertEqual(self.undo(), (1, []))
        self.assertEqual(self.src.read_text(), "new")
        self.assertFalse((self.dest / "item").exists())

    def test_overwrite_restores_replaced_item(self):
        target = self.dest / "item"
        target.mkdir()
        (target / "keep").write_text("old")
        self.record(fileops.paste, [str(self.src)], str(self.dest), False, True)
        self.assertEqual(target.read_text(), "new")
        self.assertEqual([p.name for p in self.dest.iterdir()], ["item"])
        self.assertEqual(self.undo(), (2, []))
        self.assertEqual((target / "keep").read_text(), "old")

    def test_overwrite_without_trash_notes_loss(self):
        (self.dest / "item").write_text("old")
        with patch.object(fileops, "_keep_replaced", return_value=""):
            self.record(fileops.paste, [str(self.src)], str(self.dest), False, True)
        done, notes = self.undo()
        self.assertEqual(done, 2)
        self.assertIn("was deleted", notes[0])
        self.assertFalse((self.dest / "item").exists())

    def test_trash(self):
        self.record(fileops.trash, [str(self.src)])
        self.assertFalse(self.src.exists())
        self.assertEqual(self.undo(), (1, []))
        self.assertEqual(self.src.read_text(), "new")
        self.assertFalse(self.in_trash(self.src))

    def test_trash_refuses_when_original_is_taken(self):
        self.record(fileops.trash, [str(self.src)])
        self.src.write_text("other")
        done, notes = self.undo()
        self.assertEqual(done, 0)
        self.assertIn("something else", notes[0])
        self.assertEqual(self.src.read_text(), "other")
        self.assertIsNotNone(self.stack.peek())

    def test_rename(self):
        new = fileops.rename(str(self.src), "renamed")
        self.stack.push("rename", [undo.Renamed(str(self.src), str(self.src_dir / new))])
        self.assertEqual(self.undo(), (1, []))
        self.assertEqual(self.src.read_text(), "new")

    def test_create_nested(self):
        focus, created = fileops.create(str(self.root), "a/b/c.txt")
        self.assertEqual((focus, created), ("a", str(self.root / "a")))
        self.stack.push("create", [undo.Made(created)])
        self.assertEqual(self.undo(), (1, []))
        self.assertFalse((self.root / "a").exists())

    def test_changed_copy_is_left_alone(self):
        second = self.src_dir / "second"
        second.write_text("2")
        self.record(fileops.paste, [str(self.src), str(second)], str(self.dest), False, False)
        (self.dest / "item").write_text("edited")  # the older of the two steps
        done, notes = self.undo()
        self.assertEqual(done, 1)
        self.assertIn("changed", notes[0])
        self.assertFalse((self.dest / "second").exists())
        self.assertEqual((self.dest / "item").read_text(), "edited")
        self.assertEqual(len(self.stack.peek().steps), 1)

    def test_retrash_of_restored_name(self):
        # gvfs's trash:/// listing lagged here; reading the trash directly doesn't.
        for _ in range(3):
            self.record(fileops.trash, [str(self.src)])
            self.assertEqual(self.undo(), (1, []))
            self.assertEqual(self.src.read_text(), "new")

    def test_same_second_trashes_pick_the_newest(self):
        self.record(fileops.trash, [str(self.src)])
        self.src.write_text("second")
        self.record(fileops.trash, [str(self.src)])
        self.assertEqual(self.undo(), (1, []))
        self.assertEqual(self.src.read_text(), "second")

    def test_irreversible_group(self):
        self.stack.push_irreversible("delete", "nope")
        self.assertEqual(self.stack.peek().irreversible, "nope")


if __name__ == "__main__":
    unittest.main()
