import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from alexandria import fileops, undo
from alexandria.keymap import KEYMAP, KeyTrie
from alexandria.model import Entry
from alexandria.window import Window


class SymlinkTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.src_dir = self.root / "src"
        self.dest_dir = self.root / "dest"
        self.src_dir.mkdir()
        self.dest_dir.mkdir()
        self.file_a = self.src_dir / "hello.txt"
        self.file_a.write_text("hi")
        self.sub = self.src_dir / "folder"
        self.sub.mkdir()

    def test_keymap_binds_symlink_paste_and_follow_link(self):
        trie = KeyTrie(KEYMAP)
        self.assertEqual(trie.lookup(["-"]), ("match", ("paste_symlink", (False,))))
        self.assertEqual(trie.lookup(["_"]), ("match", ("paste_symlink", (True,))))
        self.assertEqual(trie.lookup(["g", "l"]), ("match", ("follow_link", ())))

    def test_symlink_paste_absolute_and_unique_name(self):
        journal = undo.Journal()
        created, errors = fileops.symlink_paste([str(self.file_a)], str(self.dest_dir), relative=False, journal=journal)
        self.assertEqual(errors, [])
        self.assertEqual(len(created), 1)
        link = Path(created[0])
        self.assertTrue(link.is_symlink())
        self.assertEqual(os.readlink(link), str(self.file_a))
        self.assertEqual(len(journal.steps), 1)
        self.assertIsInstance(journal.steps[0], undo.Made)
        self.assertIsNone(journal.steps[0].check())

        # Second symlink in the same directory gets a unique name instead of clobbering
        created2, errors2 = fileops.symlink_paste([str(self.file_a)], str(self.dest_dir), relative=False)
        self.assertEqual(errors2, [])
        self.assertEqual(Path(created2[0]).name, "hello_1.txt")
        self.assertEqual(os.readlink(created2[0]), str(self.file_a))

    def test_symlink_paste_relative_and_missing_source(self):
        missing = self.src_dir / "missing.txt"
        created, errors = fileops.symlink_paste(
            [str(self.file_a), str(missing)], str(self.dest_dir), relative=True
        )
        self.assertEqual(len(created), 1)
        self.assertEqual(os.readlink(created[0]), os.path.relpath(str(self.file_a), str(self.dest_dir)))
        self.assertEqual(len(errors), 1)
        self.assertIn("no longer exists", errors[0])

    def test_act_paste_symlink_records_undo(self):
        stack = undo.UndoStack()
        tasks = []
        win = SimpleNamespace(
            tab=SimpleNamespace(cwd=str(self.dest_dir)),
            pending_operations=0,
            clip_generation=1,
            undo=stack,
            _refuse_in_trash=Mock(return_value=False),
            _operation_started=Mock(),
            _operation_finished=Mock(),
            get_clipboard=Mock(return_value=Mock()),
            message=Mock(),
            run_task=Mock(side_effect=lambda work, label, finished: tasks.append((work, label, finished))),
        )
        with patch(
            "alexandria.window.file_clipboard.read",
            side_effect=lambda _c, cb: cb([str(self.file_a)], False, None),
        ):
            Window.act_paste_symlink(win, relative=False)

        self.assertEqual(len(tasks), 1)
        work, label, finished = tasks[0]
        result = work()
        self.assertEqual(result, (1, []))
        self.assertEqual(label(1), "Created 1 symlink")
        finished(result)
        self.assertEqual(len(stack.groups), 1)
        self.assertEqual(len(stack.groups[0].steps), 1)
        self.assertTrue((self.dest_dir / "hello.txt").is_symlink())

    def test_act_follow_link_jumps_to_file_and_dir_targets(self):
        file_link = self.dest_dir / "link_to_file"
        os.symlink(str(self.file_a), str(file_link))
        dir_link = self.dest_dir / "link_to_dir"
        os.symlink(str(self.sub), str(dir_link))
        broken = self.dest_dir / "broken"
        os.symlink(str(self.src_dir / "gone"), str(broken))

        win = SimpleNamespace(cd=Mock(), message=Mock())

        # File symlink -> parent dir with focus on target
        win.hovered = lambda: Entry.from_path(str(file_link))
        Window.act_follow_link(win)
        win.cd.assert_called_once_with(str(self.src_dir.resolve()), focus="hello.txt")

        # Directory symlink -> into target dir
        win.cd.reset_mock()
        win.hovered = lambda: Entry.from_path(str(dir_link))
        Window.act_follow_link(win)
        win.cd.assert_called_once_with(str(self.sub.resolve()))

        # Broken symlink -> error message
        win.cd.reset_mock()
        win.message.reset_mock()
        win.hovered = lambda: Entry.from_path(str(broken))
        Window.act_follow_link(win)
        win.cd.assert_not_called()
        self.assertTrue(win.message.call_args.kwargs.get("error"))

        # Regular file -> error message
        win.message.reset_mock()
        win.hovered = lambda: Entry.from_path(str(self.file_a))
        Window.act_follow_link(win)
        win.cd.assert_not_called()
        win.message.assert_called_once_with("Not a symbolic link", error=True)


if __name__ == "__main__":
    unittest.main()
