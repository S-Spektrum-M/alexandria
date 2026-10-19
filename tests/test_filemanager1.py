import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from gi.repository import GLib

from alexandria import filemanager1
from alexandria.app import place


class UriTests(unittest.TestCase):
    def test_local_file_uris(self):
        self.assertEqual(filemanager1.uri_path("file:///home/som/a%20b.pdf"), "/home/som/a b.pdf")
        self.assertEqual(filemanager1.uri_path("file:///tmp/%E2%82%AC"), "/tmp/€")
        self.assertEqual(filemanager1.uri_path("file://localhost/tmp/x"), "/tmp/x")
        self.assertEqual(filemanager1.uri_path(f"file://{GLib.get_host_name()}/tmp/x"), "/tmp/x")
        self.assertEqual(filemanager1.uri_path("file:///tmp/dir/"), "/tmp/dir")

    def test_skips_anything_else(self):
        for uri in ("smb://host/share/x", "https://example.com/x.pdf", "file://otherhost/tmp/x",
                    "file:relative", "/tmp/plain", ""):
            with self.subTest(uri=uri):
                self.assertIsNone(filemanager1.uri_path(uri))


class CommandTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        for rel in ("a/x.pdf", "a/y.pdf", "b/z.txt", "b/sub/w"):
            path = self.root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("x")

    def uri(self, rel):
        return (self.root / rel).as_uri()

    def path(self, rel):
        return str(self.root / rel)

    def test_show_items_one_tab_per_folder(self):
        uris = [self.uri("a/x.pdf"), self.uri("b/z.txt"), self.uri("a/y.pdf"), self.uri("b/sub")]
        self.assertEqual(
            filemanager1.command_args("ShowItems", uris),
            ["--select", "--", self.path("a/x.pdf"), self.path("b/z.txt")],
        )

    def test_item_properties_behaves_like_show_items(self):
        uris = [self.uri("a/x.pdf"), self.uri("a/y.pdf")]
        self.assertEqual(
            filemanager1.command_args("ShowItemProperties", uris),
            filemanager1.command_args("ShowItems", uris),
        )

    def test_show_folders_one_tab_each(self):
        uris = [self.uri("a"), self.uri("b"), self.uri("a") + "/", self.uri("b/sub")]
        self.assertEqual(
            filemanager1.command_args("ShowFolders", uris),
            ["--", self.path("a"), self.path("b"), self.path("b/sub")],
        )

    def test_skips_remote_and_missing(self):
        uris = ["sftp://host/a/x.pdf", self.uri("a/gone.pdf"), self.uri("b/z.txt")]
        self.assertEqual(filemanager1.command_args("ShowItems", uris), ["--select", "--", self.path("b/z.txt")])
        self.assertIsNone(filemanager1.command_args("ShowItems", ["https://example.com/x", self.uri("nope")]))
        self.assertIsNone(filemanager1.command_args("ShowFolders", []))

    def test_place(self):
        self.assertEqual(place(self.path("a")), (self.path("a"), None))
        self.assertEqual(place(self.path("a/x.pdf")), (self.path("a"), "x.pdf"))
        self.assertEqual(place(self.path("b/sub"), select=True), (self.path("b"), "sub"))
        self.assertEqual(place(self.path("a/x.pdf"), select=True), (self.path("a"), "x.pdf"))
        self.assertEqual(place("/", select=True), ("/", None))
        self.assertIsNone(place(self.path("nope")))


class LaunchTests(unittest.TestCase):
    def launched_env(self, startup_id):
        envs = []

        class Launcher:
            def __init__(self):
                self.env = dict(os.environ, XDG_ACTIVATION_TOKEN="stale")

            def setenv(self, var, value, _overwrite):
                self.env[var] = value

            def unsetenv(self, var):
                self.env.pop(var, None)

            def spawnv(self, _argv):
                envs.append(self.env)

        with patch.object(filemanager1.Gio.SubprocessLauncher, "new", lambda _flags: Launcher()):
            filemanager1.FileManager().launch(["alexandria"], startup_id)
        return envs[0]

    def test_startup_id_becomes_activation_token(self):
        env = self.launched_env("gnome-shell/Firefox/1234-0-host_TIME5")
        self.assertEqual(env["XDG_ACTIVATION_TOKEN"], "gnome-shell/Firefox/1234-0-host_TIME5")
        self.assertEqual(env["DESKTOP_STARTUP_ID"], "gnome-shell/Firefox/1234-0-host_TIME5")

    def test_no_startup_id_clears_tokens(self):
        env = self.launched_env("")
        self.assertNotIn("XDG_ACTIVATION_TOKEN", env)
        self.assertNotIn("DESKTOP_STARTUP_ID", env)


if __name__ == "__main__":
    unittest.main()
