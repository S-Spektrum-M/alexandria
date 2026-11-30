import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import gi
gi.require_version("Gtk", "4.0")
from gi.repository import GLib, Gtk

from alexandria import fileops, tailscale, undo
from alexandria.keymap import KEYMAP, KeyTrie
from alexandria.preview import Preview
from alexandria.window import TrashState, Window


SAMPLE_TARGETS = """\
100.90.224.4\teka\toffline; last seen 11h45m0s ago
100.97.38.1\tarihant
100.87.213.31\tpixel-8\toffline; last seen 1h45m0s ago
100.64.0.2\tlaptop
"""


class TailscaleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.config_home = self.root / "config"
        patcher = patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.config_home)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def pump_until(self, cond, timeout=3.0):
        deadline = time.monotonic() + timeout
        while not cond() and time.monotonic() < deadline:
            GLib.MainContext.default().iteration(False)
            time.sleep(0.002)
        self.assertTrue(cond(), "Condition timed out")

    def flush_idle(self):
        while GLib.MainContext.default().pending():
            GLib.MainContext.default().iteration(False)

    def make_window(self, targets=None):
        preview = Preview()
        sent = []
        win = SimpleNamespace(
            tab=SimpleNamespace(cwd=str(self.root), marks=set(), filter="", search=None, mem={}),
            targets=lambda: list(win.selected_targets),
            selected_targets=list(targets or []),
            hovered=lambda: None,
            _preview_dir_loader=lambda p: ([], None, 0),
            preview=preview,
            picker=None,
            visual_anchor=None,
            find_query="",
            whichkey=Gtk.Box(visible=False),
            help_panel=Gtk.Box(visible=False),
            drives_panel=Gtk.Box(visible=False),
            tailscale_panel=None,
            message=Mock(),
            reload=Mock(),
            _update_status=Mock(),
            _sync_flags=Mock(),
            undo=undo.UndoStack(),
            pending_operations=0,
            operation_spinner=SimpleNamespace(start=Mock(), stop=Mock(), set_visible=Mock()),
            get_application=lambda: SimpleNamespace(hold=Mock(), release=Mock()),
            cwd_file=None,
            closed=False,
            tailscale_gen=0,
            tailscale_discovering=False,
            shell_proc=None,
            shell_gen=0,
            shell_killed=False,
        )
        win._kill_shell_proc = lambda proc: Window._kill_shell_proc(win, proc)
        win._cancel_tailscale = lambda: Window._cancel_tailscale(win)
        win._finish_tailscale_discovery = (
            lambda gen, files, devices, err: Window._finish_tailscale_discovery(win, gen, files, devices, err)
        )
        win._send_tailscale = lambda files, target: Window._send_tailscale(win, files, target)
        win.tailscale_panel = tailscale.TailscalePanel(win._send_tailscale)
        win._in_trash = lambda: Window._in_trash(win)
        win._refuse_in_trash = lambda: Window._refuse_in_trash(win)
        win._operation_started = lambda: Window._operation_started(win)
        win._operation_finished = lambda: Window._operation_finished(win)
        win.run_task = lambda *a, **kw: Window.run_task(win, *a, **kw)
        win.act_tailscale = lambda: Window.act_tailscale(win)
        win.act_tailscale_receive = lambda: Window.act_tailscale_receive(win)
        win.act_escape = lambda: Window.act_escape(win)
        win._on_close = lambda *a: Window._on_close(win, *a)
        win.act_dismiss_shell = lambda: Window.act_dismiss_shell(win)
        preview.on_dismiss_shell = win.act_dismiss_shell
        return win, sent

    def test_keymap_binds_ct_to_tailscale(self):
        trie = KeyTrie(KEYMAP)
        self.assertEqual(trie.lookup(["c", "t"]), ("match", ("tailscale", ())))
        self.assertEqual(trie.lookup(["c", "T"]), ("match", ("tailscale_receive", ())))

    def test_parse_targets_orders_online_first(self):
        targets = tailscale.parse_targets(SAMPLE_TARGETS)
        self.assertEqual([t.name for t in targets], ["arihant", "laptop", "eka", "pixel-8"])
        self.assertEqual([t.online for t in targets], [True, True, False, False])
        self.assertEqual(targets[0].label, "arihant")
        self.assertEqual(targets[0].detail, "100.97.38.1 · online")
        self.assertEqual(targets[0].target_arg, "arihant:")
        self.assertEqual(targets[2].label, "eka (offline; last seen 11h45m0s ago)")
        self.assertEqual(targets[2].detail, "100.90.224.4 · offline; last seen 11h45m0s ago")
        self.assertEqual(targets[2].target_arg, "eka:")

    def test_format_command_quotes_filenames_and_adds_colon(self):
        cmd = tailscale.format_command(["/tmp/a.txt", "/tmp/my file.pdf"], tailscale.Target("100.1.1.1", "arihant"))
        self.assertEqual(cmd, "tailscale file cp a.txt 'my file.pdf' arihant:")

    def test_panel_populates_device_list_and_navigates(self):
        sent = []
        panel = tailscale.TailscalePanel(lambda files, target: sent.append((files, target)))
        targets = tailscale.parse_targets(SAMPLE_TARGETS)
        files = ["/tmp/one.txt", "/tmp/two.txt"]

        panel.open(files, targets)
        self.assertTrue(panel.get_visible())
        self.assertEqual(panel.selection_label.get_text(), "one.txt two.txt")
        self.assertEqual(panel.selected().name, "arihant")

        panel.move(1)
        self.assertEqual(panel.selected().name, "laptop")
        panel.move(10)
        self.assertEqual(panel.selected().name, "pixel-8")
        panel.move(-2)
        self.assertEqual(panel.selected().name, "laptop")

        # Re-opening preserves the previously selected device
        panel.open(["/tmp/three.txt"], targets)
        self.assertEqual(panel.selected().name, "laptop")

        panel.submit()
        self.assertFalse(panel.get_visible())
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0][0], ["/tmp/three.txt"])
        self.assertEqual(sent[0][1].name, "laptop")

    def test_scroll_follows_selected_row(self):
        panel = tailscale.TailscalePanel(lambda *_: None)
        targets = [tailscale.Target(f"100.0.0.{i}", f"dev-{i}") for i in range(10)]
        panel.open(["/tmp/a.txt"], targets)

        adj = panel.scroll.get_vadjustment()
        adj.configure(0, 0, 500, 50, 150, 150)

        row4 = panel.list.get_row_at_index(4)
        bounds = SimpleNamespace(get_y=lambda: 200.0, get_height=lambda: 50.0)
        with patch.object(row4, "compute_bounds", return_value=(True, bounds)):
            panel.select(4)
            self.assertEqual(adj.get_value(), 100.0)  # 250 - 150

        row0 = panel.list.get_row_at_index(0)
        bounds0 = SimpleNamespace(get_y=lambda: 0.0, get_height=lambda: 50.0)
        with patch.object(row0, "compute_bounds", return_value=(True, bounds0)):
            panel.select(0)
            self.assertEqual(adj.get_value(), 0.0)

    def test_act_tailscale_rejects_directories_only(self):
        subdir = self.root / "subdir"
        subdir.mkdir()
        win, _ = self.make_window(targets=[str(subdir)])
        with patch.object(tailscale, "list_targets") as mock_list:
            win.act_tailscale()
            mock_list.assert_not_called()
        self.assertFalse(win.tailscale_panel.get_visible())
        win.message.assert_called_with("Tailscale file cp only sends files, not directories", error=True)

    def test_act_tailscale_rejects_mixed_file_and_directory_selection(self):
        f1 = self.root / "report.pdf"
        f1.write_text("pdf")
        subdir = self.root / "subdir"
        subdir.mkdir()
        win, _ = self.make_window(targets=[str(f1), str(subdir)])
        with patch.object(tailscale, "list_targets") as mock_list:
            win.act_tailscale()
            mock_list.assert_not_called()
        self.assertFalse(win.tailscale_panel.get_visible())
        self.assertEqual(win.tailscale_panel.files, [])
        win.message.assert_called_with("Tailscale file cp only sends files, not directories", error=True)

    def test_act_tailscale_async_discovery_failure_and_empty_targets(self):
        f1 = self.root / "report.pdf"
        f1.write_text("pdf")
        win, _ = self.make_window(targets=[str(f1)])

        main_thread = threading.current_thread()
        worker_threads = []

        def failing_list(env=None):
            worker_threads.append(threading.current_thread())
            return [], "tailscale is not logged in"

        with patch.object(tailscale, "list_targets", side_effect=failing_list):
            win.act_tailscale()
            win.message.assert_any_call("Looking up Tailscale devices…", timeout=0)
            self.pump_until(lambda: not win.tailscale_discovering)
            self.flush_idle()

        self.assertEqual(len(worker_threads), 1)
        self.assertIsNot(worker_threads[0], main_thread)
        self.assertFalse(win.tailscale_panel.get_visible())
        win.message.assert_called_with("tailscale is not logged in", error=True)

        with patch.object(tailscale, "list_targets", return_value=([], None)):
            win.act_tailscale()
            self.pump_until(lambda: not win.tailscale_discovering)
            self.flush_idle()

        self.assertFalse(win.tailscale_panel.get_visible())
        win.message.assert_called_with("No Tailscale devices available", error=True)

    def test_act_tailscale_ignores_stale_results_after_cancellation_close_or_newer_request(self):
        f1 = self.root / "first.txt"
        f2 = self.root / "second.txt"
        f1.write_text("1")
        f2.write_text("2")
        devices1 = [tailscale.Target("100.0.0.1", "dev-one")]
        devices2 = [tailscale.Target("100.0.0.2", "dev-two")]

        # 1. Cancellation via Escape while discovery is in flight
        win, _ = self.make_window(targets=[str(f1)])
        started1 = threading.Event()
        release1 = threading.Event()
        finished1 = threading.Event()

        def slow_list_1(env=None):
            started1.set()
            release1.wait(timeout=3)
            finished1.set()
            return devices1, None

        with patch.object(tailscale, "list_targets", side_effect=slow_list_1):
            win.act_tailscale()
            self.assertTrue(started1.wait(timeout=3))
            self.assertTrue(win.tailscale_discovering)
            win.message.assert_called_with("Looking up Tailscale devices…", timeout=0)

            win.act_escape()
            self.assertFalse(win.tailscale_discovering)
            win.message.assert_called_with("Cancelled")

            release1.set()
            self.assertTrue(finished1.wait(timeout=3))
            time.sleep(0.02)
            self.flush_idle()
            self.assertFalse(win.tailscale_panel.get_visible())

        # 2. Newer discovery request supersedes an in-flight request
        started_a = threading.Event()
        release_a = threading.Event()
        finished_a = threading.Event()
        call_count = 0

        def staggered_list(env=None):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                started_a.set()
                release_a.wait(timeout=3)
                finished_a.set()
                return devices1, None
            return devices2, None

        with patch.object(tailscale, "list_targets", side_effect=staggered_list):
            win.selected_targets = [str(f1)]
            win.act_tailscale()
            self.assertTrue(started_a.wait(timeout=3))

            win.selected_targets = [str(f2)]
            win.act_tailscale()
            self.pump_until(lambda: win.tailscale_panel.get_visible())
            self.assertEqual(win.tailscale_panel.files, [str(f2)])
            self.assertEqual(win.tailscale_panel.selected().name, "dev-two")

            win.tailscale_panel.set_visible(False)
            release_a.set()
            self.assertTrue(finished_a.wait(timeout=3))
            time.sleep(0.02)
            self.flush_idle()
            self.assertFalse(win.tailscale_panel.get_visible())
            self.assertEqual(win.tailscale_panel.files, [str(f2)])

        # 3. Window closure while discovery is in flight
        started_c = threading.Event()
        release_c = threading.Event()
        finished_c = threading.Event()

        def slow_list_close(env=None):
            started_c.set()
            release_c.wait(timeout=3)
            finished_c.set()
            return devices1, None

        with patch.object(tailscale, "list_targets", side_effect=slow_list_close):
            win.act_tailscale()
            self.assertTrue(started_c.wait(timeout=3))
            self.assertFalse(win._on_close())
            release_c.set()
            self.assertTrue(finished_c.wait(timeout=3))
            time.sleep(0.02)
            self.flush_idle()
            self.assertFalse(win.tailscale_panel.get_visible())

    def test_act_tailscale_opens_panel_and_prints_success_on_send(self):
        bindir = self.root / "bin"
        bindir.mkdir()
        fake_ts = bindir / "tailscale"
        fake_ts.write_text(
            "#!/bin/sh\n"
            'if [ "$1" = "file" ] && [ "$2" = "cp" ] && [ "$3" = "--targets" ]; then\n'
            '  printf "100.90.224.4\\teka\\toffline\\n100.97.38.1\\tarihant\\n"\n'
            "  exit 0\n"
            "fi\n"
            'echo "args: $*"\n'
        )
        fake_ts.chmod(0o755)

        f1 = self.root / "report.pdf"
        f2 = self.root / "notes.txt"
        f1.write_text("pdf")
        f2.write_text("txt")

        with patch.dict(os.environ, {"PATH": f"{bindir}:/usr/bin:/bin"}):
            win, _ = self.make_window(targets=[str(f1), str(f2)])
            win.act_tailscale()
            win.message.assert_called_with("Looking up Tailscale devices…", timeout=0)
            self.pump_until(lambda: win.tailscale_panel.get_visible())
            self.assertEqual(win.tailscale_panel.selected().name, "arihant")

            win.tailscale_panel.submit()
            self.assertFalse(win.tailscale_panel.get_visible())
            self.assertTrue(win.preview.shell_active)

            self.pump_until(lambda: win.shell_proc is None)
            self.flush_idle()

        buf = win.preview.shell_view.get_buffer()
        out = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False)
        self.assertEqual(
            out,
            f"args: file cp -- {f1} {f2} arihant:\nSuccessfully sent 2 files to arihant\n",
        )
        win.message.assert_called_with("Sent 2 items to arihant", error=False, timeout=8)

    def test_send_tailscale_uses_pty_for_stderr_progress_bars(self):
        bindir = self._make_fake_tailscale(
            'if [ "$1" = "file" ] && [ "$2" = "cp" ] && [ "$3" = "--targets" ]; then\n'
            '  printf "100.97.38.1\\tarihant\\n"\n'
            "  exit 0\n"
            "fi\n"
            'if [ ! -t 2 ]; then\n'
            '  echo "stderr is not a tty" >&2\n'
            "  exit 1\n"
            "fi\n"
            'if [ -z "$TERM" ] || [ "$TERM" = "dumb" ]; then\n'
            '  echo "bad TERM: $TERM" >&2\n'
            "  exit 1\n"
            "fi\n"
            'printf "\\rreport.pdf  25%% [===         ]" >&2\n'
            'printf "\\rreport.pdf  75%% [=========   ]" >&2\n'
            'printf "\\r\\033[2Kreport.pdf 100%% [============]" >&2\n'
        )
        f1 = self.root / "report.pdf"
        f1.write_text("pdf")

        env = {"PATH": f"{bindir}:/usr/bin:/bin", "TERM": ""}
        with patch.dict(os.environ, env, clear=False):
            win, _ = self.make_window(targets=[str(f1)])
            win._send_tailscale([str(f1)], tailscale.Target("100.97.38.1", "arihant"))
            self.assertTrue(win.preview.shell_active)
            self.pump_until(lambda: win.shell_proc is None)
            self.flush_idle()

        buf = win.preview.shell_view.get_buffer()
        out = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False)
        self.assertEqual(
            out,
            "report.pdf 100% [============]\nSuccessfully sent 1 file to arihant\n",
        )
        win.message.assert_called_with("Sent report.pdf to arihant", error=False, timeout=8)

    def _make_fake_tailscale(self, body):
        bindir = self.root / "bin"
        bindir.mkdir(exist_ok=True)
        fake_ts = bindir / "tailscale"
        fake_ts.write_text("#!/bin/sh\n" + body)
        fake_ts.chmod(0o755)
        return bindir

    def test_receive_pulls_files_with_conflict_rename(self):
        dest = self.root / "dest"
        dest.mkdir()
        existing = dest / "photo.jpg"
        existing.write_text("old")

        args_log = self.root / "args.txt"
        bindir = self._make_fake_tailscale(
            f'printf "%s\\n" "$@" > "{args_log}"\n'
            'target="$4"\n'
            'printf "new1" > "$target/photo (1).jpg"\n'
            'printf "new2" > "$target/notes.txt"\n'
        )

        with patch.dict(os.environ, {"PATH": f"{bindir}:/usr/bin:/bin"}):
            received, err = tailscale.receive(str(dest))

        self.assertIsNone(err)
        self.assertEqual(
            args_log.read_text().splitlines(),
            ["file", "get", "--conflict=rename", str(dest)],
        )
        self.assertEqual(received, [str(dest / "notes.txt"), str(dest / "photo (1).jpg")])
        self.assertEqual(existing.read_text(), "old")

    def test_receive_empty_missing_and_partial_error(self):
        dest = self.root / "dest"
        dest.mkdir()

        # Empty inbox
        bindir = self._make_fake_tailscale("exit 0\n")
        with patch.dict(os.environ, {"PATH": f"{bindir}:/usr/bin:/bin"}):
            self.assertEqual(tailscale.receive(str(dest)), ([], None))

        # Not installed
        with patch.object(tailscale.subprocess, "run", side_effect=FileNotFoundError):
            self.assertEqual(tailscale.receive(str(dest)), ([], "tailscale is not installed"))

        # Partial success before error
        bindir = self._make_fake_tailscale(
            'printf "ok" > "$4/arrived.txt"\n'
            'echo "disk full" >&2\n'
            "exit 1\n"
        )
        with patch.dict(os.environ, {"PATH": f"{bindir}:/usr/bin:/bin"}):
            received, err = tailscale.receive(str(dest))
        self.assertEqual(received, [str(dest / "arrived.txt")])
        self.assertEqual(err, "disk full")

    def test_act_tailscale_receive_pulls_records_undo_and_focuses_new_file(self):
        dest = self.root / "inbox"
        dest.mkdir()
        bindir = self._make_fake_tailscale(
            'printf "hello" > "$4/from-phone.jpg"\n'
        )

        with patch.dict(os.environ, {"PATH": f"{bindir}:/usr/bin:/bin"}):
            win, _ = self.make_window()
            win.tab.cwd = str(dest)
            win.act_tailscale_receive()
            win.message.assert_any_call("Receiving from Taildrop…", timeout=0)
            self.pump_until(lambda: win.pending_operations == 0)
            self.flush_idle()

        new_file = dest / "from-phone.jpg"
        self.assertTrue(new_file.exists())
        win.reload.assert_called_once_with(focus="from-phone.jpg")
        win.message.assert_called_with("Received from-phone.jpg from Taildrop")

        group = win.undo.peek()
        self.assertIsNotNone(group)
        self.assertEqual(group.label, "Taildrop receive of from-phone.jpg")
        self.assertEqual(len(group.steps), 1)
        self.assertIsInstance(group.steps[0], undo.Made)
        self.assertEqual(group.steps[0].path, str(new_file))

        # Undo trashes the received file
        with patch.object(undo, "_trash", side_effect=os.unlink) as mock_trash:
            done, notes = undo.revert(group, fileops.TransferProgress())
        self.assertEqual((done, notes), (1, []))
        mock_trash.assert_called_once_with(str(new_file))
        self.assertFalse(new_file.exists())

    def test_act_tailscale_receive_multiple_empty_trash_and_cwd_change(self):
        dest = self.root / "inbox"
        dest.mkdir()
        other = self.root / "other"
        other.mkdir()

        # Refused in trash view
        win, _ = self.make_window()
        win.tab.cwd = str(dest)
        win.tab.search = TrashState(str(dest))
        with patch.object(tailscale, "receive") as mock_recv:
            win.act_tailscale_receive()
            mock_recv.assert_not_called()
        win.message.assert_called_with(
            "Not in the trash: restore (r) or copy (y) items out first", error=True,
        )

        # Empty inbox: no undo entry, no focus
        win, _ = self.make_window()
        win.tab.cwd = str(dest)
        with patch.object(tailscale, "receive", return_value=([], None)):
            win.act_tailscale_receive()
            self.pump_until(lambda: win.pending_operations == 0)
            self.flush_idle()
        win.message.assert_called_with("No pending Taildrop files")
        win.reload.assert_called_once_with()
        self.assertIsNone(win.undo.peek())

        # Multiple files while user navigates away: undo recorded, mem updated, no focus hijack
        started = threading.Event()
        release = threading.Event()
        f1 = dest / "a.pdf"
        f2 = dest / "b.pdf"

        def slow_receive(d, env=None):
            started.set()
            release.wait(timeout=3)
            f1.write_text("1")
            f2.write_text("2")
            return [str(f1), str(f2)], None

        win, _ = self.make_window()
        win.tab.cwd = str(dest)
        with patch.object(tailscale, "receive", side_effect=slow_receive):
            win.act_tailscale_receive()
            self.assertTrue(started.wait(timeout=3))
            win.tab.cwd = str(other)
            release.set()
            self.pump_until(lambda: win.pending_operations == 0)
            self.flush_idle()

        win.message.assert_called_with("Received 2 items from Taildrop")
        win.reload.assert_called_once_with()
        self.assertEqual(win.tab.mem[str(dest)], "a.pdf")
        group = win.undo.peek()
        self.assertEqual(group.label, "Taildrop receive of 2 items")
        self.assertEqual([s.path for s in group.steps], [str(f1), str(f2)])


if __name__ == "__main__":
    unittest.main()
