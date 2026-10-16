import errno
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from alexandria import fileops


class ProgressTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.src = self.root / 'file'
        self.src.write_bytes(b'x' * (3 * 1024 * 1024))
        self.dest = self.root / 'dest'
        self.dest.mkdir()
        self.target = self.dest / 'file'
        self.target.write_text('old')
        self.progress = fileops.TransferProgress()

    def transfer(self, cut=False):
        return fileops.paste([str(self.src)], str(self.dest), cut, True, self.progress)

    def cancel_after_chunk(self):
        original = self.progress.advance
        def advance(count):
            original(count)
            self.progress.cancel.set()
        self.progress.advance = advance

    def test_cancel_copy_preserves_both_files(self):
        self.cancel_after_chunk()
        self.assertEqual(self.transfer(), (0, []))
        self.assertTrue(self.progress.cancelled)
        self.assertEqual(self.target.read_text(), 'old')
        self.assertEqual(self.src.stat().st_size, 3 * 1024 * 1024)
        self.assertEqual(list(self.dest.iterdir()), [self.target])

    def test_cancel_cross_device_move_keeps_source(self):
        original = fileops.os.rename
        def rename(src, target):
            if src == str(self.src):
                raise OSError(errno.EXDEV, 'cross device')
            return original(src, target)
        self.cancel_after_chunk()
        with patch.object(fileops.os, 'rename', side_effect=rename):
            self.assertEqual(self.transfer(True), (0, []))
        self.assertTrue(self.src.exists())
        self.assertEqual(self.target.read_text(), 'old')

    def test_cancel_staged_rename_restores_source(self):
        original = fileops.os.rename
        def rename(src, target):
            result = original(src, target)
            if src == str(self.src):
                self.progress.cancel.set()
            return result
        with patch.object(fileops.os, 'rename', side_effect=rename):
            self.assertEqual(self.transfer(True), (0, []))
        self.assertTrue(self.src.exists())
        self.assertEqual(self.target.read_text(), 'old')

    def test_cancel_preparation(self):
        self.progress.cancel.set()
        self.assertEqual(self.transfer(), (0, []))
        self.assertTrue(self.progress.cancelled)
        self.assertEqual(self.target.read_text(), 'old')

    def test_copy_totals(self):
        self.assertEqual(self.transfer(), (1, []))
        state = self.progress.snapshot()
        self.assertEqual(state['copied_bytes'], self.src.stat().st_size)
        self.assertEqual(state['total_bytes'], state['copied_bytes'])
        self.assertEqual(state['finished_items'], 1)
        self.assertEqual(self.target.read_bytes(), self.src.read_bytes())

    def test_copy_uses_copy_file_range(self):
        original = fileops.os.copy_file_range
        with patch.object(fileops.os, 'copy_file_range', side_effect=original) as cfr:
            self.assertEqual(self.transfer(), (1, []))
        self.assertTrue(cfr.called)
        self.assertEqual(self.target.read_bytes(), self.src.read_bytes())
        self.assertEqual(self.progress.snapshot()['copied_bytes'], self.src.stat().st_size)

    def test_copy_falls_back_when_copy_file_range_unsupported(self):
        error = OSError(errno.EXDEV, 'cross device')
        with patch.object(fileops.os, 'copy_file_range', side_effect=error):
            self.assertEqual(self.transfer(), (1, []))
        self.assertEqual(self.target.read_bytes(), self.src.read_bytes())
        self.assertEqual(self.progress.snapshot()['copied_bytes'], self.src.stat().st_size)

    def test_copy_falls_back_midway(self):
        original = fileops.os.copy_file_range
        calls = []
        def partial(src, dest, count):
            calls.append(count)
            if len(calls) > 1:
                raise OSError(errno.EINVAL, 'unsupported')
            return original(src, dest, 1024 * 1024)
        with patch.object(fileops.os, 'copy_file_range', side_effect=partial):
            self.assertEqual(self.transfer(), (1, []))
        self.assertEqual(self.target.read_bytes(), self.src.read_bytes())
        self.assertEqual(self.progress.snapshot()['copied_bytes'], self.src.stat().st_size)

    def test_copy_file_range_error_aborts_and_keeps_destination(self):
        with patch.object(fileops.os, 'copy_file_range', side_effect=OSError(errno.ENOSPC, 'full')):
            done, errors = self.transfer()
        self.assertEqual(done, 0)
        self.assertTrue(errors)
        self.assertEqual(self.target.read_text(), 'old')
        self.assertEqual(list(self.dest.iterdir()), [self.target])

    def test_move_totals(self):
        self.assertEqual(self.transfer(True), (1, []))
        state = self.progress.snapshot()
        self.assertEqual(state['renamed_bytes'], state['total_bytes'])
        self.assertEqual(state['copied_bytes'], 0)

    def test_cancel_directory_cleans_entire_staged_tree(self):
        self.src.unlink()
        self.src.mkdir()
        (self.src / 'large').write_bytes(b'x' * (2 * 1024 * 1024))
        (self.src / 'link').symlink_to('large')
        self.cancel_after_chunk()
        self.assertEqual(self.transfer(), (0, []))
        self.assertEqual(self.target.read_text(), 'old')
        self.assertEqual(list(self.dest.iterdir()), [self.target])

    def test_directory_copy_preserves_symlinks_and_metadata(self):
        self.src.unlink()
        self.src.mkdir()
        (self.src / 'data').write_bytes(b'hello')
        (self.src / 'data').chmod(0o751)
        (self.src / 'link').symlink_to('data')
        self.assertEqual(self.transfer(), (1, []))
        self.assertEqual((self.target / 'data').stat().st_mode & 0o777, 0o751)
        self.assertTrue((self.target / 'link').is_symlink())
        self.assertEqual(self.progress.snapshot()['copied_bytes'], 5)

    def test_cancel_batch_keeps_completed_items(self):
        second = self.root / 'second'
        second.write_bytes(b'second')
        original = fileops.os.replace
        def replace(src, target):
            result = original(src, target)
            self.progress.cancel.set()
            return result
        with patch.object(fileops.os, 'replace', side_effect=replace):
            result = fileops.paste([str(self.src), str(second)], str(self.dest),
                                   False, True, self.progress)
        self.assertEqual(result, (1, []))
        self.assertTrue(self.progress.cancelled)
        self.assertEqual(self.target.read_bytes(), self.src.read_bytes())
        self.assertFalse((self.dest / 'second').exists())

    def test_transfer_ui_finishes_after_cancellation(self):
        from alexandria.app import Application
        from alexandria.window import Window
        from gi.repository import GLib
        from types import SimpleNamespace
        from unittest.mock import Mock
        import time
        app = Mock()
        window = SimpleNamespace(pending_operations=0, operation_spinner=Mock(),
                                 transfer_cancel=Mock(), transfer_bar=Mock(), transfer_box=Mock(),
                                 get_application=lambda: app, message=Mock(), reload=Mock())
        window._operation_started = lambda: Window._operation_started(window)
        window._operation_finished = lambda: Window._operation_finished(window)
        window._refresh_transfer = lambda: Window._refresh_transfer(window)
        self.progress.cancel.set()
        Window.run_task(window, self.transfer, str, progress=self.progress)
        deadline = time.monotonic() + 3
        while window.pending_operations and time.monotonic() < deadline:
            GLib.MainContext.default().iteration(False)
            time.sleep(0.001)
        self.assertEqual(window.pending_operations, 0)
        self.assertIsNone(window.transfer_progress)
        window.transfer_box.set_visible.assert_called_with(False)
        window.message.assert_called_with('Transfer cancelled; 0 item(s) completed', timeout=8)
        app.release.assert_called_once()


if __name__ == '__main__':
    unittest.main()
