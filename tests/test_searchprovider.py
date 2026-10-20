import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from alexandria import searchprovider


class SearchProviderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        for rel in ("doc.pdf", "notes.txt", "project/code.py", "project/sub/data.csv"):
            p = self.root / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("content")

    def test_search_walk(self):
        results = searchprovider._search_walk(str(self.root), ["code"], max_results=10)
        self.assertEqual(len(results), 1)
        self.assertTrue(results[0].endswith("code.py"))

        results = searchprovider._search_walk(str(self.root), ["project", "data"], max_results=10)
        self.assertEqual(len(results), 1)
        self.assertTrue(results[0].endswith("data.csv"))

    def test_subsearch(self):
        prev = [str(self.root / "doc.pdf"), str(self.root / "notes.txt"), str(self.root / "project/code.py")]
        filtered = searchprovider.subsearch(prev, ["notes"])
        self.assertEqual(filtered, [str(self.root / "notes.txt")])

        filtered = searchprovider.subsearch(prev, ["code"])
        self.assertEqual(filtered, [str(self.root / "project/code.py")])

    def test_get_metas(self):
        sample = str(self.root / "doc.pdf")
        metas = searchprovider.get_metas([sample])
        self.assertEqual(len(metas), 1)
        m = metas[0]
        self.assertEqual(m["id"].unpack(), sample)
        self.assertEqual(m["name"].unpack(), "doc.pdf")
        self.assertIn("gicon", m)

    def test_activate_result_file(self):
        sample = str(self.root / "notes.txt")
        spawns = []
        with patch.object(searchprovider, "launch", lambda argv, ts: spawns.append((argv, ts))):
            searchprovider.activate_result(sample, timestamp=42)
        self.assertEqual(len(spawns), 1)
        argv, ts = spawns[0]
        self.assertIn("--select", argv)
        self.assertEqual(argv[-1], sample)
        self.assertEqual(ts, 42)

    def test_activate_result_dir(self):
        sample = str(self.root / "project")
        spawns = []
        with patch.object(searchprovider, "launch", lambda argv, ts: spawns.append((argv, ts))):
            searchprovider.activate_result(sample, timestamp=100)
        self.assertEqual(len(spawns), 1)
        argv, ts = spawns[0]
        self.assertNotIn("--select", argv)
        self.assertEqual(argv[-1], sample)
        self.assertEqual(ts, 100)

    def test_launch_search(self):
        spawns = []
        with patch.object(searchprovider, "launch", lambda argv, ts: spawns.append((argv, ts))):
            searchprovider.launch_search(["report", "pdf"], timestamp=200)
        self.assertEqual(len(spawns), 1)
        argv, ts = spawns[0]
        self.assertIn("--search", argv)
        self.assertIn("report pdf", argv)
        self.assertEqual(ts, 200)


if __name__ == "__main__":
    unittest.main()
