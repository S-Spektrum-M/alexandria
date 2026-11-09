import os
import tempfile
import unittest
from types import SimpleNamespace

from alexandria import imageview

EXTS = frozenset({"png", "jpg", "jpeg"})


def entry(path, is_dir=False):
    return SimpleNamespace(path=path, is_dir=is_dir)


class ImageViewTests(unittest.TestCase):
    def test_image_paths_keep_order_and_skip_others(self):
        entries = [entry("/d/b.PNG"), entry("/d/pics.png", is_dir=True), entry("/d/notes.txt"),
                   entry("/d/a.jpg"), entry("/d/noext")]
        self.assertEqual(imageview.image_paths(entries, EXTS), ["/d/b.PNG", "/d/a.jpg"])

    def test_round_trip_awkward_names(self):
        names = ["/d/new\nline.png", "/d/space y.jpg", os.fsdecode(b"/d/bad\xffutf8.png")]
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "list")
            imageview.write_paths(path, names)
            self.assertEqual(imageview.read_paths(path), names)
            open(path, "wb").close()
            self.assertEqual(imageview.read_paths(path), [])

    def test_merged_marks(self):
        before = {"/d/a.png", "/d/b.png", "/d/notes.txt", "/elsewhere/x.png"}
        shown = ["/d/a.png", "/d/b.png", "/d/c.png"]
        returned = ["/d/b.png", "/d/c.png"]
        self.assertEqual(imageview.merged_marks(before, shown, returned),
                         {"/d/b.png", "/d/c.png", "/d/notes.txt", "/elsewhere/x.png"})
        # anything Pharos returns that it wasn't shown is ignored
        self.assertEqual(imageview.merged_marks(set(), shown, ["/other.png"]), set())


if __name__ == "__main__":
    unittest.main()
