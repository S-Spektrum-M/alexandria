import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from alexandria import lock
from alexandria.keymap import KEYMAP, KeyTrie
from alexandria.model import Entry, icon_for
from alexandria.preview import Preview
from alexandria.window import Window


def _fake_stat(mode, uid=1000, gid=1000, size=0, mtime=0.0, dev=1, ino=1):
    return SimpleNamespace(
        st_mode=mode, st_uid=uid, st_gid=gid, st_size=size,
        st_mtime=mtime, st_dev=dev, st_ino=ino,
    )


class LockTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.state = str(self.root / "state" / "locks.json")

    def test_is_locked_stat(self):
        self.assertTrue(lock.is_locked_stat(_fake_stat(stat.S_IFREG | 0o000, uid=0)))
        self.assertTrue(lock.is_locked_stat(_fake_stat(stat.S_IFDIR | 0o000, uid=0)))
        # Non-root 0000 is not considered locked
        self.assertFalse(lock.is_locked_stat(_fake_stat(stat.S_IFREG | 0o000, uid=1000)))
        # Root with non-zero mode is not locked
        self.assertFalse(lock.is_locked_stat(_fake_stat(stat.S_IFREG | 0o644, uid=0)))
        # Symlink is never locked
        self.assertFalse(
            lock.is_locked_stat(
                _fake_stat(stat.S_IFREG | 0o000, uid=0),
                _fake_stat(stat.S_IFLNK | 0o777, uid=1000),
            )
        )

    def test_lock_and_unlock_persists_and_restores_metadata(self):
        target = self.root / "secret.txt"
        target.write_text("top secret")
        os.chmod(target, 0o600)
        st = os.lstat(target)

        captured = []

        def fake_runner(cmd, input, text, capture_output):
            req = json.loads(input)
            captured.append(req)
            if req["op"] == "lock":
                return SimpleNamespace(
                    returncode=0,
                    stdout=json.dumps({
                        "results": [{
                            "path": req["items"][0]["path"],
                            "ok": True,
                            "meta": {
                                "uid": st.st_uid,
                                "gid": st.st_gid,
                                "mode": 0o600,
                                "dev": st.st_dev,
                                "ino": st.st_ino,
                            },
                        }]
                    }),
                    stderr="",
                )
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps({
                    "results": [{"path": req["items"][0]["path"], "ok": True}]
                }),
                stderr="",
            )

        with patch("shutil.which", return_value="/usr/bin/pkexec"):
            done, errors = lock.lock_paths([str(target)], state_path=self.state, runner=fake_runner)
        self.assertEqual((done, errors), (1, []))

        saved = lock.load_state(self.state)
        self.assertIn(str(target), saved)
        self.assertEqual(saved[str(target)]["mode"], 0o600)

        with patch("shutil.which", return_value="/usr/bin/pkexec"):
            done, errors = lock.unlock_paths([str(target)], state_path=self.state, runner=fake_runner)
        self.assertEqual((done, errors), (1, []))
        self.assertEqual(captured[-1]["op"], "unlock")
        self.assertEqual(captured[-1]["items"][0]["mode"], 0o600)
        self.assertEqual(captured[-1]["items"][0]["uid"], st.st_uid)
        self.assertEqual(captured[-1]["items"][0]["gid"], st.st_gid)
        self.assertEqual(lock.load_state(self.state), {})

    def test_unlock_matches_by_inode_after_rename(self):
        orig = self.root / "before.txt"
        orig.write_text("hello")
        st = os.lstat(orig)
        lock.save_state({
            str(orig): {
                "uid": 1000, "gid": 1000, "mode": 0o750,
                "dev": st.st_dev, "ino": st.st_ino,
            }
        }, self.state)

        renamed = self.root / "after.txt"
        orig.rename(renamed)

        captured = []

        def fake_runner(cmd, input, text, capture_output):
            req = json.loads(input)
            captured.append(req)
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps({"results": [{"path": req["items"][0]["path"], "ok": True}]}),
                stderr="",
            )

        with patch("shutil.which", return_value="/usr/bin/pkexec"):
            done, errors = lock.unlock_paths([str(renamed)], state_path=self.state, runner=fake_runner)
        self.assertEqual((done, errors), (1, []))
        self.assertEqual(captured[0]["items"][0]["mode"], 0o750)
        # Old key is cleaned up after unlock
        self.assertEqual(lock.load_state(self.state), {})

    def test_unlock_uses_sensible_defaults_without_state(self):
        f = self.root / "file.bin"
        f.write_bytes(b"abc")
        d = self.root / "folder"
        d.mkdir()
        captured = []

        def fake_runner(cmd, input, text, capture_output):
            req = json.loads(input)
            captured.append(req)
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps({
                    "results": [{"path": item["path"], "ok": True} for item in req["items"]]
                }),
                stderr="",
            )

        with patch("shutil.which", return_value="/usr/bin/pkexec"):
            done, errors = lock.unlock_paths([str(f), str(d)], state_path=self.state, runner=fake_runner)
        self.assertEqual((done, errors), (2, []))
        modes = {item["path"]: item["mode"] for item in captured[0]["items"]}
        self.assertEqual(modes[str(f)], 0o644)
        self.assertEqual(modes[str(d)], 0o755)

    def test_pkexec_cancel_raises_auth_cancelled(self):
        f = self.root / "a.txt"
        f.write_text("x")

        def cancelled_runner(*_a, **_kw):
            return SimpleNamespace(returncode=126, stdout="", stderr="Error executing command as another user: Request dismissed")

        with patch("shutil.which", return_value="/usr/bin/pkexec"):
            with self.assertRaises(lock.AuthCancelled):
                lock.lock_paths([str(f)], state_path=self.state, runner=cancelled_runner)

    def test_pkexec_auth_failure_returns_error(self):
        f = self.root / "a.txt"
        f.write_text("x")

        def failed_runner(*_a, **_kw):
            return SimpleNamespace(returncode=127, stdout="", stderr="Not authorized")

        with patch("shutil.which", return_value="/usr/bin/pkexec"):
            done, errors = lock.lock_paths([str(f)], state_path=self.state, runner=failed_runner)
        self.assertEqual(done, 0)
        self.assertEqual(errors, ["Not authorized"])

    def test_refuses_root_and_home(self):
        runner = Mock()
        done, errors = lock.lock_paths(["/", os.path.expanduser("~")], state_path=self.state, runner=runner)
        self.assertEqual(done, 0)
        self.assertEqual(len(errors), 2)
        runner.assert_not_called()

    def test_helper_script_rejects_symlinks(self):
        target = self.root / "real.txt"
        target.write_text("hi")
        link = self.root / "link.txt"
        link.symlink_to(target)

        proc = subprocess.run(
            [sys.executable, "-c", lock._HELPER_SCRIPT],
            input=json.dumps({"op": "lock", "items": [{"path": str(link)}]}),
            text=True,
            capture_output=True,
            check=True,
        )
        out = json.loads(proc.stdout)
        self.assertFalse(out["results"][0]["ok"])
        self.assertIn("symlink", out["results"][0]["error"])

    def test_plan_toggle(self):
        with patch.object(lock, "is_locked", side_effect=lambda p: p.endswith(".locked")):
            self.assertEqual(lock.plan_toggle(["a.txt"]), ("lock", ["a.txt"]))
            self.assertEqual(lock.plan_toggle(["a.locked"]), ("unlock", ["a.locked"]))
            self.assertEqual(
                lock.plan_toggle(["a.locked", "b.txt"]),
                ("lock", ["b.txt"]),
            )
            self.assertEqual(
                lock.plan_toggle(["a.locked", "b.locked"]),
                ("unlock", ["a.locked", "b.locked"]),
            )

    def test_entry_and_preview_for_locked_item(self):
        st = _fake_stat(stat.S_IFDIR | 0o000, uid=0)
        entry = Entry("/tmp/vault", "vault", st, st)
        self.assertTrue(entry.locked)
        self.assertEqual(icon_for(entry).get_names()[0], "changes-prevent-symbolic")

        preview = Preview()
        preview.show_entry(entry, lambda _p: ([], None, 0))
        self.assertEqual(preview.get_visible_child_name(), "info")
        self.assertIn("Locked", preview.info_details.get_text())

    def test_keymap_binds_cl_to_toggle_lock(self):
        trie = KeyTrie(KEYMAP)
        self.assertEqual(trie.lookup(["c", "l"]), ("match", ("toggle_lock", ())))

    def test_window_enter_and_open_block_locked_entry(self):
        st = _fake_stat(stat.S_IFDIR | 0o000, uid=0)
        entry = Entry("/tmp/vault", "vault", st, st)
        win = SimpleNamespace(
            tab=SimpleNamespace(search=None, marks=set()),
            picker=None,
            hovered=lambda: entry,
            cd=Mock(),
            message=Mock(),
            _launch=Mock(),
            act_open=Mock(),
        )
        Window.act_enter(win)
        win.cd.assert_not_called()
        win.message.assert_called_once()
        self.assertIn("locked", win.message.call_args.args[0])

        win.message.reset_mock()
        Window.act_open(win)
        win.cd.assert_not_called()
        win._launch.assert_not_called()
        self.assertIn("locked", win.message.call_args.args[0])

    def test_window_toggle_lock_runs_task_and_handles_cancel(self):
        target = str(self.root / "doc.txt")
        Path(target).write_text("hi")

        tasks = []
        win = SimpleNamespace(
            _refuse_in_trash=lambda: False,
            targets=lambda: [target],
            tab=SimpleNamespace(marks={target}),
            message=Mock(),
            _sync_flags=Mock(),
            run_task=lambda fn, done_msg, then=None: tasks.append((fn, done_msg, then)),
        )

        with patch.object(lock, "lock_paths", side_effect=lock.AuthCancelled):
            Window.act_toggle_lock(win)
            fn, done_msg, then = tasks.pop()
            result = fn()
            self.assertEqual(result, (0, []))
            self.assertEqual(done_msg(0), "Cancelled")
            then(result)
            # Marks preserved on cancel
            self.assertIn(target, win.tab.marks)

        with patch.object(lock, "lock_paths", return_value=(1, [])):
            Window.act_toggle_lock(win)
            fn, done_msg, then = tasks.pop()
            result = fn()
            self.assertEqual(result, (1, []))
            self.assertEqual(done_msg(1), "Locked doc.txt")
            then(result)
            self.assertNotIn(target, win.tab.marks)
            win._sync_flags.assert_called_once()
