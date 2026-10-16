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


if __name__ == "__main__":
    unittest.main()
