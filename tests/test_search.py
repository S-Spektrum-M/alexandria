import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from gi.repository import GLib

from alexandria import search


class SearchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        for rel in ("Report.pdf", "docs/report-2024.txt", "docs/deep/old_report.md",
                    "docs/other.txt", ".hidden/report.secret", "build/report.o"):
            path = self.root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("x")
        (self.root / "reports").mkdir()
        (self.root / ".gitignore").write_text("build/\n")
        (self.root / ".git").mkdir()  # fd only honours .gitignore inside a repo

    def run_search(self, query, everything=False, dirs_only=False, use_fd=True):
        out = dict(entries=[], done=None)
        def batch(_s, entries):
            out["entries"].extend(entries)
        def done(_s, error, truncated):
            out["done"] = (error, truncated)
        fd = search.fd_command() if use_fd else None
        with patch.object(search, "fd_command", return_value=fd):
            search.Search(str(self.root), query, everything, dirs_only, batch, done).start()
            deadline = time.monotonic() + 5
            while out["done"] is None and time.monotonic() < deadline:
                GLib.MainContext.default().iteration(False)
                time.sleep(0.001)
        self.assertIsNotNone(out["done"], "search didn't finish")
        return sorted(e.label for e in search.sort_results(out["entries"])), out["done"]

    def backends(self):
        yield False
        if search.fd_command():
            yield True

    def test_smart_case_and_relative_labels(self):
        for use_fd in self.backends():
            with self.subTest(fd=use_fd):
                labels, done = self.run_search("report", use_fd=use_fd)
                self.assertEqual(done, (None, False))
                self.assertIn("docs/deep/old_report.md", labels)
                self.assertIn("Report.pdf", labels)
                self.assertIn("reports", labels)
                self.assertNotIn(".hidden/report.secret", labels)
                labels, _ = self.run_search("Report", use_fd=use_fd)
                self.assertEqual(labels, ["Report.pdf"])

    def test_everything_includes_hidden(self):
        for use_fd in self.backends():
            with self.subTest(fd=use_fd):
                labels, _ = self.run_search("report", everything=True, use_fd=use_fd)
                self.assertIn(".hidden/report.secret", labels)
                self.assertIn("build/report.o", labels)

    @unittest.skipUnless(search.fd_command(), "fd not installed")
    def test_fd_respects_gitignore(self):
        labels, _ = self.run_search("report")
        self.assertNotIn("build/report.o", labels)

    def test_dirs_only(self):
        for use_fd in self.backends():
            with self.subTest(fd=use_fd):
                labels, _ = self.run_search("report", dirs_only=True, use_fd=use_fd)
                self.assertEqual(labels, ["reports"])

    def test_limit(self):
        for use_fd in self.backends():
            with self.subTest(fd=use_fd), patch.object(search, "LIMIT", 2):
                labels, done = self.run_search("report", use_fd=use_fd)
                self.assertEqual(len(labels), 2)
                self.assertTrue(done[1])

    def test_cancel_delivers_nothing(self):
        calls = []
        s = search.Search(str(self.root), "report", False, False,
                          lambda *a: calls.append(a), lambda *a: calls.append(a))
        s.cancel()
        s.start()
        deadline = time.monotonic() + 0.5
        while time.monotonic() < deadline:
            GLib.MainContext.default().iteration(False)
            time.sleep(0.001)
        self.assertEqual(calls, [])

    def test_sort_puts_shallow_results_first(self):
        labels = [e.label for e in search.sort_results([
            type("E", (), {"label": p})() for p in ("b/a", "z", "a/b/c", "a")])]
        self.assertEqual(labels, ["a", "z", "b/a", "a/b/c"])


class ContentSearchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "docs").mkdir(parents=True, exist_ok=True)
        (self.root / ".hidden").mkdir(parents=True, exist_ok=True)
        (self.root / "docs" / "alpha.txt").write_text("Hello world\nSpecial target here\nGoodbye")
        (self.root / "docs" / "beta.py").write_text("# comment\ndef target_func():\n    pass")
        (self.root / ".hidden" / "secret.txt").write_text("hidden target value")

    def run_content_search(self, query, everything=False, use_rg=True):
        out = dict(entries=[], done=None)
        def batch(_s, entries):
            out["entries"].extend(entries)
        def done(_s, error, truncated):
            out["done"] = (error, truncated)
        rg = search.rg_command() if use_rg else None
        with patch.object(search, "rg_command", return_value=rg):
            search.ContentSearch(str(self.root), query, everything, batch, done).start()
            deadline = time.monotonic() + 5
            while out["done"] is None and time.monotonic() < deadline:
                GLib.MainContext.default().iteration(False)
                time.sleep(0.001)
        self.assertIsNotNone(out["done"], "content search didn't finish")
        return out["entries"], out["done"]

    def backends(self):
        yield False  # Python walk
        if search.rg_command():
            yield True  # ripgrep

    def test_content_search_finds_matching_files_and_lines(self):
        for use_rg in self.backends():
            with self.subTest(rg=use_rg):
                entries, done = self.run_content_search("target", use_rg=use_rg)
                self.assertEqual(done, (None, False))
                labels = [e.label for e in entries]
                self.assertIn("docs/alpha.txt:2", labels)
                self.assertIn("docs/beta.py:2", labels)
                self.assertNotIn(".hidden/secret.txt:1", labels)

                # Check match_line attribute
                alpha_entry = next(e for e in entries if "alpha.txt" in e.label)
                self.assertEqual(alpha_entry.match_line, 2)
                self.assertEqual(alpha_entry.name, "alpha.txt")

    def test_content_search_everything_includes_hidden(self):
        for use_rg in self.backends():
            with self.subTest(rg=use_rg):
                entries, _ = self.run_content_search("target", everything=True, use_rg=use_rg)
                labels = [e.label for e in entries]
                self.assertIn(".hidden/secret.txt:1", labels)

    def test_content_search_invalid_regex_falls_back_to_literal(self):
        (self.root / "docs" / "literal.txt").write_text("Searching for unclosed [bracket")
        for use_rg in self.backends():
            with self.subTest(rg=use_rg):
                entries, done = self.run_content_search("[bracket", use_rg=use_rg)
                self.assertEqual(done, (None, False))
                self.assertTrue(any("literal.txt" in e.label for e in entries))

    def test_content_search_cancel(self):
        calls = []
        s = search.ContentSearch(str(self.root), "target", False,
                                lambda *a: calls.append(a), lambda *a: calls.append(a))
        s.cancel()
        s.start()
        deadline = time.monotonic() + 0.5
        while time.monotonic() < deadline:
            GLib.MainContext.default().iteration(False)
            time.sleep(0.001)
        self.assertEqual(calls, [])


class SearchKeymapTests(unittest.TestCase):
    def test_keymap_binds_s_and_S_to_search_content(self):
        from alexandria.keymap import KEYMAP, KeyTrie
        trie = KeyTrie(KEYMAP)
        self.assertEqual(trie.lookup(["s"]), ("match", ("search_content", ())))
        self.assertEqual(trie.lookup(["S"]), ("match", ("search_content", ())))

    def test_window_act_search_content_opens_prompt_and_sets_mode(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from alexandria.window import Window, SearchState

        win = SimpleNamespace(
            tab=SimpleNamespace(cwd="/tmp", search=None),
            _in_trash=lambda: False,
            listed_dir=None,
            _show_search=Mock(),
            _run_search=Mock(),
            _end_search=Mock(),
            prompt=Mock(),
            search_source=0,
        )
        Window.act_search_content(win)

        self.assertIsInstance(win.tab.search, SearchState)
        self.assertEqual(win.tab.search.mode, "content")
        win.prompt.assert_called_once()
        self.assertEqual(win.prompt.call_args[0][0], "Ripgrep")

    def test_preview_shows_text_and_scrolls_to_match_line(self):
        from alexandria.preview import Preview
        from alexandria.model import Entry

        with tempfile.NamedTemporaryFile("w+", suffix=".py") as f:
            f.write("def foo():\n    return 42\n" * 20)
            f.flush()

            entry = Entry.from_path(f.name)
            entry.match_line = 10

            preview = Preview()
            preview.show_entry(entry, lambda p: ([], None, 0))

            deadline = time.monotonic() + 3
            while preview.get_visible_child_name() != "text" and time.monotonic() < deadline:
                GLib.MainContext.default().iteration(False)
                time.sleep(0.005)

            self.assertEqual(preview.get_visible_child_name(), "text")
            buf = preview.text_view.get_buffer()
            self.assertIn("return 42", buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False))


if __name__ == "__main__":
    unittest.main()
