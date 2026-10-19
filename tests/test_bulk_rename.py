import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from alexandria import config, fileops, undo


class BulkRename(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        for name in ("a.txt", "b.txt", "c.txt"):
            (self.base / name).write_text(name)
        (self.base / "sub").mkdir()
        self.paths = [str(self.base / n) for n in ("a.txt", "b.txt", "c.txt")]

    def plan(self, text, paths=None):
        return fileops.plan_bulk_rename(paths or self.paths, text, str(self.base))

    def contents(self):
        return {p.name: p.read_text() for p in self.base.iterdir() if p.is_file()}

    def test_only_changed_lines_are_planned(self):
        pairs = self.plan("a.txt\nB.md\nc.txt\n")
        self.assertEqual(pairs, [(self.paths[1], str(self.base / "B.md"))])

    def test_rejections(self):
        cases = {
            "a.txt\nb.txt\n": "Expected 3 lines",
            "a.txt\n\nc.txt\n": "is empty",
            "x\nx\nc.txt\n": "both x",
            "c2\nsub\nc.txt\n": "sub already exists",
            "a.txt\nnope/b.txt\nc.txt\n": "doesn't exist",
        }
        for text, why in cases.items():
            with self.subTest(text=text), self.assertRaisesRegex(ValueError, why):
                self.plan(text)

    def test_into_itself(self):
        with self.assertRaisesRegex(ValueError, "into itself"):
            self.plan("sub/sub\n", [str(self.base / "sub")])

    def test_swap_and_move_into_subfolder(self):
        pairs = self.plan("b.txt\na.txt\nsub/c.txt\n")
        done, errors = fileops.bulk_rename(pairs)
        self.assertEqual((len(done), errors), (3, []))
        self.assertEqual(self.contents(), {"a.txt": "b.txt", "b.txt": "a.txt"})
        self.assertEqual((self.base / "sub" / "c.txt").read_text(), "c.txt")
        self.assertFalse([p for p in os.listdir(self.base) if p.startswith(".alexandria")])

    def test_undo_reverses_a_swap(self):
        done, _ = fileops.bulk_rename(self.plan("b.txt\na.txt\nC.txt\n"))
        step = undo.BulkRenamed(done)
        self.assertIsNone(step.check())
        step.revert(None)
        self.assertEqual(self.contents(), {"a.txt": "a.txt", "b.txt": "b.txt", "c.txt": "c.txt"})

    def test_undo_stops_if_a_name_was_taken(self):
        done, _ = fileops.bulk_rename(self.plan("a.txt\nb.txt\nC.txt\n"))
        step = undo.BulkRenamed(done)
        (self.base / "c.txt").write_text("someone else")
        self.assertIn("something else", step.check())

    def test_failed_first_phase_restores_names(self):
        real = os.rename
        calls = []

        def flaky(src, dst):
            calls.append(src)
            if len(calls) == 2:
                raise PermissionError(13, "Permission denied")
            real(src, dst)

        with patch.object(fileops.os, "rename", flaky):
            done, errors = fileops.bulk_rename(self.plan("x\ny\nc.txt\n"))
        self.assertEqual(done, [])
        self.assertTrue(errors)
        self.assertEqual(self.contents(), {"a.txt": "a.txt", "b.txt": "b.txt", "c.txt": "c.txt"})


class Editor(unittest.TestCase):
    def test_visual_then_editor_then_path(self):
        self.assertEqual(config.editor_command({"VISUAL": "code --wait", "EDITOR": "vi"}), ["code", "--wait"])
        self.assertEqual(config.editor_command({"EDITOR": "nano"}), ["nano"])
        with tempfile.TemporaryDirectory() as d:
            vim = Path(d) / "vim"
            vim.write_text("#!/bin/sh\n")
            vim.chmod(0o755)
            self.assertEqual(config.editor_command({"PATH": d}), [str(vim)])
            self.assertIsNone(config.editor_command({"PATH": str(Path(d) / "empty")}))


if __name__ == "__main__":
    unittest.main()
