import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from alexandria import config, dirsize
from alexandria.model import list_dir, sort_entries


def apparent(*sizes):
    return sum(sizes)


class DirSizeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "root"
        self.db = str(Path(self.tmp.name) / "cache" / "dirsizes.db")
        for rel, size in (("a/big.bin", 300_000), ("a/deep/x.bin", 100_000),
                          ("b/small.txt", 10), ("c/skip/huge.bin", 900_000), ("top.txt", 5)):
            path = self.root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(os.urandom(size))  # random, so nothing compresses it away
        (self.root / "empty").mkdir()

    def scan(self, exclude=()):
        return dirsize.scan([str(self.root)], set(exclude), db=self.db)

    def du(self, path):
        """The allocated bytes `du` reports, for comparison."""
        out = subprocess.run(["du", "-s", "-B1", "-x", str(path)], capture_output=True, text=True, check=True)
        return int(out.stdout.split()[0])

    def test_totals_match_du(self):
        self.assertEqual(self.scan(), 7)
        with dirsize.Sizes(self.db) as sizes:
            for rel in ("", "a", "a/deep", "c"):
                with self.subTest(rel=rel):
                    path = str(self.root / rel) if rel else str(self.root)
                    size, _ = sizes.get(path)
                    self.assertEqual(size, self.du(path))
            self.assertEqual(sizes.get(str(self.root))[1], 5)
            self.assertEqual(sizes.get(str(self.root / "a"))[1], 2)
            self.assertIsNone(sizes.get(str(self.root / "nope")))
            self.assertIsNotNone(sizes.finished())

    def test_hard_links_count_once(self):
        os.link(self.root / "a/big.bin", self.root / "b/big-link.bin")
        self.scan()
        with dirsize.Sizes(self.db) as sizes:
            self.assertEqual(sizes.get(str(self.root))[0], self.du(self.root))
            self.assertEqual(sizes.get(str(self.root))[1], 5)

    def test_symlinks_not_followed(self):
        (self.root / "b/loop").symlink_to(self.root)
        self.scan()
        with dirsize.Sizes(self.db) as sizes:
            self.assertIsNone(sizes.get(str(self.root / "b/loop")))
            self.assertEqual(sizes.get(str(self.root / "b"))[1], 2)  # the link is one file

    def test_largest_below_a_folder(self):
        self.scan()
        with dirsize.Sizes(self.db) as sizes:
            names = [os.path.relpath(p, self.root) for p, _, _ in sizes.largest(str(self.root))]
            self.assertEqual(names[:4], ["c", "c/skip", "a", "a/deep"])
            self.assertNotIn(".", names)
            below_a = [os.path.relpath(p, self.root) for p, _, _ in sizes.largest(str(self.root / "a"))]
            self.assertEqual(below_a, ["a/deep"])
            # above the scanned root, every root inside it is included
            above = [p for p, _, _ in sizes.largest(self.tmp.name, limit=1)]
            self.assertEqual(above, [str(self.root)])

    def test_largest_by_own_files(self):
        self.scan()
        with dirsize.Sizes(self.db) as sizes:
            ranked = sizes.largest(str(self.root), own=True)
            names = [os.path.relpath(p, self.root) for p, _, _ in ranked]
            # c holds nothing itself, so its subfolder comes first and it drops down
            self.assertEqual(names[:3], ["c/skip", "a", "a/deep"])
            self.assertLess(names.index("a"), names.index("c"))
            _, own, own_files = ranked[1]
            total, _ = sizes.get(str(self.root / "a"))
            self.assertEqual(own_files, 1)
            self.assertEqual(own, total - sizes.get(str(self.root / "a/deep"))[0])

    def test_exclude(self):
        self.scan(exclude={str(self.root / "c/skip")})
        with dirsize.Sizes(self.db) as sizes:
            self.assertIsNone(sizes.get(str(self.root / "c/skip")))
            self.assertLess(sizes.get(str(self.root / "c"))[0], 900_000)

    def test_rescan_replaces_the_old_one(self):
        self.scan()
        (self.root / "a/big.bin").unlink()
        self.scan()
        with dirsize.Sizes(self.db) as sizes:
            self.assertLess(sizes.get(str(self.root / "a"))[0], 300_000)
        self.assertFalse(os.path.exists(self.db + ".new"))

    def test_no_scan_yet(self):
        with dirsize.Sizes(self.db) as sizes:
            self.assertIsNone(sizes.finished())
            self.assertIsNone(sizes.get(str(self.root)))
            self.assertEqual(sizes.largest(str(self.root)), [])
        self.assertFalse(os.path.exists(self.db))  # reading doesn't create it

    def test_annotate_and_sort_by_size(self):
        self.scan()
        entries, _ = list_dir(str(self.root), False)
        with dirsize.Sizes(self.db) as sizes:
            dirsize.annotate(str(self.root), entries, sizes)
        by_name = {e.name: e for e in entries}
        self.assertEqual(by_name["a"].tree_files, 2)
        self.assertIsNone(by_name["top.txt"].tree_size)
        order = [e.name for e in sort_entries(entries, "size", reverse=True, dirs_first=False)]
        self.assertEqual(order[:2], ["c", "a"])

    def test_settings(self):
        home = os.path.realpath(os.path.expanduser("~"))
        self.assertEqual(dirsize.settings({}), ([home], set()))
        roots, _ = dirsize.settings({"dirsize": {"roots": ["~", "~/Documents"]}})
        self.assertEqual(roots, [home])  # nested roots would count twice
        with self.assertRaises(config.ConfigError):
            dirsize.settings({"dirsize": {"roots": "~"}})

    def test_cli(self):
        env = dict(os.environ, XDG_CACHE_HOME=str(Path(self.tmp.name) / "xdg"),
                   PYTHONPATH=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        run = lambda *a: subprocess.run([sys.executable, "-m", "alexandria.dirsize", *a],
                                        capture_output=True, text=True, env=env)
        self.assertEqual(run("top", str(self.root)).returncode, 1)
        self.assertEqual(run("scan", "-q", str(self.root)).returncode, 0)
        out = run("top", str(self.root), "-n", "2")
        self.assertEqual(out.returncode, 0, out.stderr)
        lines = out.stdout.splitlines()
        self.assertEqual(len(lines), 3)
        self.assertTrue(lines[1].endswith("/c/skip"))


if __name__ == "__main__":
    unittest.main()
