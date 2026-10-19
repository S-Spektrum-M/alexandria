import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from gi.repository import GLib

from alexandria.keymap import KEYMAP, KeyTrie
from alexandria.preview import Preview
from alexandria.window import Window


class ShellPreviewTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def make_window(self):
        preview = Preview()
        win = SimpleNamespace(
            tab=SimpleNamespace(cwd=str(self.root), marks=set()),
            targets=lambda: [],
            hovered=lambda: None,
            _preview_dir_loader=lambda p: ([], None, 0),
            preview=preview,
            message=Mock(),
            prompt=Mock(),
            shell_proc=None,
            shell_gen=0,
            shell_killed=False,
        )
        win._kill_shell_proc = lambda proc: Window._kill_shell_proc(win, proc)
        win.act_shell = lambda: Window.act_shell(win)
        win.act_dismiss_shell = lambda: Window.act_dismiss_shell(win)
        preview.on_dismiss_shell = win.act_dismiss_shell
        return win

    def pump_until(self, cond, timeout=3.0):
        deadline = time.monotonic() + timeout
        while not cond() and time.monotonic() < deadline:
            GLib.MainContext.default().iteration(False)
            time.sleep(0.002)
        self.assertTrue(cond(), "Condition timed out")

    def test_keymap_binds_uppercase_q_to_dismiss_shell(self):
        trie = KeyTrie(KEYMAP)
        self.assertEqual(trie.lookup(["Q"]), ("match", ("dismiss_shell", ())))

    def test_shell_command_displays_output_in_preview_and_dismisses_with_Q(self):
        win = self.make_window()
        win.act_shell()
        submit = win.prompt.call_args.kwargs["on_submit"]

        submit("printf 'hello\\nworld\\n'")
        self.assertTrue(win.preview.shell_active)
        self.assertEqual(win.preview.get_visible_child_name(), "shell")

        self.pump_until(lambda: win.shell_proc is None)
        # Flush any remaining idle callbacks
        while GLib.MainContext.default().pending():
            GLib.MainContext.default().iteration(False)

        buf = win.preview.shell_view.get_buffer()
        text = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False)
        self.assertEqual(text, "hello\nworld\n")
        self.assertIn("exit 0", win.preview.shell_status_label.get_text())

        # Normal preview updates are suppressed while shell output is active
        win.preview.show_entry(None, win._preview_dir_loader)
        self.assertEqual(win.preview.get_visible_child_name(), "shell")

        # Pressing Q dismisses the shell preview and restores normal preview
        win.act_dismiss_shell()
        self.assertFalse(win.preview.shell_active)
        self.assertEqual(win.preview.get_visible_child_name(), "empty")

    def test_dismiss_shell_kills_running_command(self):
        win = self.make_window()
        win.act_shell()
        submit = win.prompt.call_args.kwargs["on_submit"]

        submit("echo started; sleep 30")
        self.assertTrue(win.preview.shell_active)
        proc = win.shell_proc
        self.assertIsNotNone(proc)
        self.assertIsNone(proc.poll())

        # Wait until 'started' arrives in output
        def has_started():
            buf = win.preview.shell_view.get_buffer()
            return "started" in buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False)

        self.pump_until(has_started)

        # Pressing Q kills the running process and dismisses the shell preview
        win.act_dismiss_shell()
        self.assertFalse(win.preview.shell_active)
        self.assertIsNone(win.shell_proc)

        self.pump_until(lambda: proc.poll() is not None)
        win.message.assert_called_with("Shell command killed")


if __name__ == "__main__":
    unittest.main()
