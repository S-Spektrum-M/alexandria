"""Picker mode: run Alexandria as a file chooser and report what was picked."""

import fnmatch
from dataclasses import dataclass, field

MODES = ("file", "files", "dir", "dirs", "save")

# mode -> (window title, label of the confirm button)
TITLES = {
    "file": ("Open File", "Open"),
    "files": ("Open Files", "Open"),
    "dir": ("Choose Folder", "Select"),
    "dirs": ("Choose Folders", "Select"),
    "save": ("Save File", "Save"),
}


@dataclass
class Picker:
    mode: str
    name: str = ""  # suggested file name in save mode
    filters: list = field(default_factory=list)  # globs; files matching none are hidden
    window_title: str = ""
    accept_label: str = ""
    parent_window: str = ""  # "wayland:<xdg-foreign handle>", from the portal
    result: list | None = None  # chosen paths; None means cancelled

    @property
    def multiple(self):
        return self.mode in ("files", "dirs")

    @property
    def wants_dir(self):
        return self.mode in ("dir", "dirs")

    @property
    def title(self):
        return self.window_title or TITLES[self.mode][0]

    @property
    def button_label(self):
        return self.accept_label or TITLES[self.mode][1]

    def matches(self, name):
        name = name.lower()
        return any(fnmatch.fnmatchcase(name, g.lower()) for g in self.filters)
