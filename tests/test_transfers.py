import errno
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import gi
gi.require_version("Gdk", "4.0")
from alexandria import fileops, clipboard


class Transfers(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.src = self.root / "source" / "item"
        self.src.parent.mkdir()
        self.dest = self.root / "dest"
        self.dest.mkdir()
        self.target = self.dest / "item"
        self.src.write_text("new")
        self.target.write_text("old")

    def test_failed_copy_keeps_destination(self):
        with patch.object(fileops.shutil, "copy2", side_effect=OSError("disk full")):
            done, errors = fileops.paste([str(self.src)], str(self.dest), False, True)
        self.assertEqual(done, 0)
        self.assertTrue(errors)
        self.assertEqual(self.target.read_text(), "old")
        self.assertEqual(self.src.read_text(), "new")
        self.assertEqual(list(self.dest.iterdir()), [self.target])

    def test_failed_commit_restores_both_sides_of_move(self):
        with patch.object(fileops.os, "replace", side_effect=OSError("commit failure")):
            done, errors = fileops.paste([str(self.src)], str(self.dest), True, True)
        self.assertEqual(done, 0)
        self.assertTrue(errors)
        self.assertEqual(self.target.read_text(), "old")
        self.assertEqual(self.src.read_text(), "new")

    def test_move_and_copy_overwrite(self):
        for cut in (False, True):
            self.assertEqual(fileops.paste([str(self.src)], str(self.dest), cut, True), (1, []))
            self.assertEqual(self.target.read_text(), "new")
        self.assertFalse(self.src.exists())

    def test_directory_replacement(self):
        self.src.unlink(); self.target.unlink()
        self.src.mkdir(); self.target.mkdir()
        (self.src / "new").write_text("new")
        (self.target / "old").write_text("old")
        self.assertEqual(fileops.paste([str(self.src)], str(self.dest), False, True), (1, []))
        self.assertEqual([p.name for p in self.target.iterdir()], ["new"])

    def test_cross_device_failure_preserves_source_and_destination(self):
        original = fileops.os.rename
        def rename(src, dest):
            if src == str(self.src):
                raise OSError(errno.EXDEV, "cross device")
            return original(src, dest)
        with patch.object(fileops.os, "rename", side_effect=rename), patch.object(fileops.shutil, "copy2", side_effect=OSError("disk full")):
            done, errors = fileops.paste([str(self.src)], str(self.dest), True, True)
        self.assertEqual(done, 0)
        self.assertTrue(errors)
        self.assertEqual(self.src.read_text(), "new")
        self.assertEqual(self.target.read_text(), "old")

    def test_copy_collision_and_symlink(self):
        self.assertEqual(fileops.paste([str(self.src)], str(self.dest), False, False), (1, []))
        self.assertEqual(self.target.read_text(), "old")
        self.assertEqual((self.dest / "item_1").read_text(), "new")
        self.src.unlink(); self.src.symlink_to("missing")
        self.assertEqual(fileops.paste([str(self.src)], str(self.dest), False, True), (1, []))
        self.assertTrue(self.target.is_symlink())

    def test_ancestor_overwrite_rejected(self):
        self.src.unlink(); self.src.mkdir()
        nested = self.src / "item"
        nested.mkdir()
        (nested / "keep").write_text("safe")
        done, errors = fileops.paste([str(nested)], str(self.src.parent), False, True)
        self.assertEqual(done, 0)
        self.assertTrue(errors)
        self.assertTrue((nested / "keep").exists())

    def test_failed_rollback_retains_old_destination(self):
        original = fileops.os.rename
        def rename(src, dest):
            if str(src).endswith("/previous"):
                raise OSError("rollback failure")
            return original(src, dest)
        with patch.object(fileops.os, "rename", side_effect=rename), patch.object(fileops.os, "replace", side_effect=OSError("commit failure")):
            done, errors = fileops.paste([str(self.src)], str(self.dest), True, True)
        self.assertEqual(done, 0)
        backup = next(self.dest.glob(".alexandria-transfer-*/previous"))
        self.assertEqual(backup.read_text(), "old")
        self.assertEqual(self.src.read_text(), "new")
        self.assertIn(str(backup), errors[0])

    def test_successful_cross_device_move(self):
        original = fileops.os.rename
        def rename(src, dest):
            if src == str(self.src):
                raise OSError(errno.EXDEV, "cross device")
            return original(src, dest)
        with patch.object(fileops.os, "rename", side_effect=rename):
            self.assertEqual(fileops.paste([str(self.src)], str(self.dest), True, True), (1, []))
        self.assertFalse(self.src.exists())
        self.assertEqual(self.target.read_text(), "new")


class Clipboard(unittest.TestCase):
    def test_round_trip_special_names(self):
        paths = ["/tmp/a space", "/tmp/é#%\nfile"]
        for cut in (True, False):
            payloads = clipboard.payloads(paths, cut)
            self.assertEqual(clipboard.parse(payloads[clipboard.GNOME_FILES], clipboard.GNOME_FILES), (paths, cut))
            self.assertEqual(clipboard.parse(payloads[clipboard.URI_LIST], clipboard.URI_LIST), (paths, False))

    def test_remote_rejected(self):
        with self.assertRaises(ValueError):
            clipboard.parse(b"copy\nsftp://host/file", clipboard.GNOME_FILES)

    def test_async_stream_read(self):
        from gi.repository import Gio, GLib
        from types import SimpleNamespace
        import time
        stream = Gio.MemoryInputStream.new_from_bytes(GLib.Bytes.new(b"cut\nfile:///tmp/a%20b"))
        clip = SimpleNamespace(read_finish=lambda result: (stream, clipboard.GNOME_FILES))
        clip.read_async = lambda types, priority, cancel, callback: callback(clip, None)
        results = []
        clipboard.read(clip, lambda *args: results.append(args))
        deadline = time.monotonic() + 3
        while not results and time.monotonic() < deadline:
            GLib.MainContext.default().iteration(False)
            time.sleep(0.001)
        self.assertEqual(results, [(["/tmp/a b"], True, None)])


class Lifecycle(unittest.TestCase):
    def test_close_is_blocked_while_busy(self):
        from alexandria.app import Application
        from alexandria.window import Window
        from types import SimpleNamespace
        from unittest.mock import Mock
        window = SimpleNamespace(pending_operations=1, cwd_file=None, message=Mock())
        self.assertTrue(Window._on_close(window))
        window.pending_operations = 0
        self.assertFalse(Window._on_close(window))

    def test_worker_exception_releases_application(self):
        from alexandria.app import Application
        from alexandria.window import Window
        from gi.repository import GLib
        from types import SimpleNamespace
        from unittest.mock import Mock
        import time
        app = Mock()
        window = SimpleNamespace(pending_operations=0, operation_spinner=Mock(),
                                 get_application=lambda: app, message=Mock(), reload=Mock())
        window._operation_started = lambda: Window._operation_started(window)
        window._operation_finished = lambda: Window._operation_finished(window)
        def fail():
            raise RuntimeError("unexpected failure")
        Window.run_task(window, fail, str)
        deadline = time.monotonic() + 3
        while window.pending_operations and time.monotonic() < deadline:
            GLib.MainContext.default().iteration(False)
            time.sleep(0.001)
        self.assertEqual(window.pending_operations, 0)
        app.hold.assert_called_once()
        app.release.assert_called_once()
        window.message.assert_called_once_with("unexpected failure", error=True, timeout=8)
        window.reload.assert_called_once()


if __name__ == "__main__":
    unittest.main()
