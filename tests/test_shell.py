import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from gi.repository import GLib

from alexandria.keymap import KEYMAP, KeyTrie
from alexandria.preview import Preview
from alexandria.window import Window


class ShellPreviewTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.config_home = self.root / "config"
        patcher = patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.config_home)})
        patcher.start()
        self.addCleanup(patcher.stop)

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

    def shell_output(self, win, cmd):
        win.act_shell()
        win.prompt.call_args.kwargs["on_submit"](cmd)
        self.pump_until(lambda: win.shell_proc is None)
        while GLib.MainContext.default().pending():
            GLib.MainContext.default().iteration(False)
        buf = win.preview.shell_view.get_buffer()
        return buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False)

    def write_config(self, data):
        (self.config_home / "alexandria").mkdir(parents=True)
        (self.config_home / "alexandria" / "config.json").write_text(json.dumps(data))

    def test_shell_command_uses_path_from_config(self):
        bindir = self.root / "bin"
        bindir.mkdir()
        tool = bindir / "alexandria-test-tool"
        tool.write_text("#!/bin/sh\necho from-config\n")
        tool.chmod(0o755)
        self.write_config({"env": {"PATH": [str(bindir), "/usr/bin", "/bin"]}})

        win = self.make_window()
        out = self.shell_output(win, 'alexandria-test-tool; echo "$PATH"')
        self.assertEqual(out, f"from-config\n{bindir}:/usr/bin:/bin\n")

    def test_invalid_config_reports_error_and_runs_nothing(self):
        self.write_config({"env": {"PATH": "/usr/bin"}})
        win = self.make_window()
        win.act_shell()
        win.prompt.call_args.kwargs["on_submit"]("echo hi")
        self.assertIsNone(win.shell_proc)
        self.assertFalse(win.preview.shell_active)
        win.message.assert_called_with("env.PATH must be an array of strings", error=True)

    def test_shell_preview_updates_carriage_return_and_ansi_progress_in_place(self):
        preview = Preview()
        preview.show_shell("tailscale file cp big.iso laptop:")

        preview.append_shell_output("starting\r")
        preview.append_shell_output("\n")
        preview.append_shell_output("big.iso  10% [==        ]")
        preview.append_shell_output("\rbig.iso  50% [=====     ]")
        # Split ANSI escape sequence across chunks
        preview.append_shell_output("\r\x1b[")
        preview.append_shell_output("2K\x1b[32mdone\x1b[0m\x1b[K\n")

        buf = preview.shell_view.get_buffer()
        text = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False)
        self.assertEqual(text, "starting\ndone\n")


if __name__ == "__main__":
    unittest.main()
