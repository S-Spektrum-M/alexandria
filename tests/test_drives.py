import unittest

import gi
gi.require_version("Gtk", "4.0")
from gi.repository import Gio

from alexandria import drives


class Root:
    def __init__(self, path):
        self.path = path

    def get_path(self):
        return self.path


class Mount:
    def __init__(self, name, path, volume=None, shadowed=False, eject=False, unmount=True):
        self.name, self.root, self.volume = name, Root(path), volume
        self.shadowed, self.eject, self.unmount = shadowed, eject, unmount

    def get_name(self): return self.name
    def get_symbolic_icon(self): return Gio.ThemedIcon.new("drive-harddisk-symbolic")
    def get_root(self): return self.root
    def get_volume(self): return self.volume
    def is_shadowed(self): return self.shadowed
    def can_eject(self): return self.eject
    def can_unmount(self): return self.unmount


class Volume:
    def __init__(self, name, mount=None, eject=False):
        self.name, self.mount, self.eject = name, mount, eject
        if mount:
            mount.volume = self

    def get_name(self): return self.name
    def get_symbolic_icon(self): return Gio.ThemedIcon.new("drive-removable-media-symbolic")
    def get_mount(self): return self.mount
    def can_eject(self): return self.eject


class Monitor:
    def __init__(self, volumes, mounts):
        self.volumes, self.mounts = volumes, mounts

    def get_volumes(self): return self.volumes
    def get_mounts(self): return self.mounts


class Listing(unittest.TestCase):
    def test_volumes_then_loose_mounts(self):
        usb_mount = Mount("USB", "/run/media/me/USB", eject=True)
        usb = Volume("USB", usb_mount, eject=True)
        windows = Volume("Windows")
        phone = Mount("Pixel", "/run/user/1000/gvfs/mtp:host=Pixel")
        remote = Mount("sftp", None)  # no FUSE path: can't be browsed
        hidden = Mount("Shadowed", "/x", shadowed=True)
        items = drives.list_items(Monitor([usb, windows], [usb_mount, phone, remote, hidden]))
        self.assertEqual([i.name for i in items], ["USB", "Windows", "Pixel"])
        self.assertEqual([i.path for i in items], ["/run/media/me/USB", None, phone.root.path])

    def test_eject_preferred_over_unmount(self):
        m = Mount("USB", "/m", eject=True)
        self.assertEqual(drives.Item(volume=Volume("USB", m)).eject_method(), (m, "eject_with_operation"))
        fixed = Mount("Data", "/data")
        self.assertEqual(drives.Item(volume=Volume("Data", fixed)).eject_method(),
                         (fixed, "unmount_with_operation"))

    def test_unmounted_volume(self):
        sd = Volume("SD", eject=True)
        self.assertEqual(drives.Item(volume=sd).eject_method(), (sd, "eject_with_operation"))
        self.assertIsNone(drives.Item(volume=Volume("Windows")).eject_method())

    def test_free_space_skips_gvfs(self):
        self.assertEqual(drives.free_space("/run/user/1000/gvfs/mtp:host=x"), "")
        self.assertIn("free of", drives.free_space("/"))

    def test_normalize_uri(self):
        self.assertEqual(drives.normalize_uri("//server/share"), "smb://server/share")
        self.assertEqual(drives.normalize_uri(r"\\server\share"), "smb://server/share")
        self.assertEqual(drives.normalize_uri("user@host:path/sub"), "sftp://user@host/path/sub")
        self.assertEqual(drives.normalize_uri("192.168.1.10/data"), "smb://192.168.1.10/data")
        self.assertEqual(drives.normalize_uri("smb://nas/files"), "smb://nas/files")
        self.assertEqual(drives.normalize_uri("sftp://user@server/home"), "sftp://user@server/home")
        self.assertEqual(drives.normalize_uri("   "), "")

    def test_mount_uri_empty(self):
        called = []
        drives.mount_uri("", None, lambda path, err: called.append((path, err)))
        self.assertEqual(called, [(None, None)])



if __name__ == "__main__":
    unittest.main()
