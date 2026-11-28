"""Yazi-style keybindings.

Each binding is (keys, action, args, description, group). `keys` is a list of
alternative sequences; a sequence is a string such as "gg", "<C-d>" or
"g<Space>" and is split into individual keys by `parse_seq`.
"""

import re

KEYMAP = [
    # Navigation
    (["k", "<Up>"], "move", (-1,), "Move cursor up", "Navigation"),
    (["j", "<Down>"], "move", (1,), "Move cursor down", "Navigation"),
    (["h", "<Left>", "<BackSpace>"], "leave", (), "Go to parent directory", "Navigation"),
    (["l", "<Right>"], "enter", (), "Enter directory / open file", "Navigation"),
    (["<Enter>", "o"], "open", (), "Open", "Navigation"),
    (["O"], "open_with", (), "Open with…", "Navigation"),
    (["e"], "edit", (), "Open in $EDITOR", "Navigation"),
    (["gg", "<Home>"], "top", (), "Go to top", "Navigation"),
    (["G", "<End>"], "bottom", (), "Go to bottom", "Navigation"),
    (["<C-u>"], "half_page", (-1,), "Half page up", "Navigation"),
    (["<C-d>"], "half_page", (1,), "Half page down", "Navigation"),
    (["<C-b>", "<Page_Up>"], "page", (-1,), "Page up", "Navigation"),
    (["<C-f>", "<Page_Down>"], "page", (1,), "Page down", "Navigation"),
    (["H"], "history", (-1,), "Back in history", "Navigation"),
    (["L"], "history", (1,), "Forward in history", "Navigation"),
    (["K"], "preview_scroll", (-5,), "Scroll preview up", "Navigation"),
    (["J"], "preview_scroll", (5,), "Scroll preview down", "Navigation"),
    # Goto
    (["gh"], "goto", ("~",), "Go home", "Goto"),
    (["gc"], "goto", ("~/.config",), "Go to ~/.config", "Goto"),
    (["gd"], "goto", ("~/Downloads",), "Go to ~/Downloads", "Goto"),
    (["gt"], "goto", ("/tmp",), "Go to /tmp", "Goto"),
    (["g/"], "goto", ("/",), "Go to /", "Goto"),
    (["gG"], "git_root", (), "Go to git root", "Goto"),
    (["gS"], "git_status", (), "Git changed files", "Goto"),
    (["gl"], "follow_link", (), "Go to symlink target", "Goto"),
    (["g<Space>"], "cd_prompt", (), "Jump to a path", "Goto"),
    (["<C-v>"], "paste_path", (), "Jump to path from clipboard", "Goto"),
    (["z"], "zoxide", (), "Jump with zoxide", "Goto"),
    (["gm"], "drives", (), "Drives and mounts", "Goto"),
    (["gs"], "connect_server", (), "Connect to server", "Goto"),
    (["gT"], "trash_view", (), "Trash (r restore, d delete)", "Goto"),
    (["gu"], "largest", (), "Largest folders (R rescans)", "Goto"),
    # Selection
    (["<Space>"], "toggle_mark", (), "Toggle selection", "Selection"),
    (["v"], "visual", (), "Visual mode", "Selection"),
    (["<C-a>"], "mark_all", (), "Select all", "Selection"),
    (["<C-r>"], "invert_marks", (), "Invert selection", "Selection"),
    (["<Esc>"], "escape", (), "Exit visual / clear selection & filter", "Selection"),
    # Operations
    (["y"], "yank", (False,), "Yank (copy)", "Operations"),
    (["x"], "yank", (True,), "Yank (cut)", "Operations"),
    (["<C-y>"], "yank", (False, True), "Append to yank (copy)", "Operations"),
    (["<C-x>"], "yank", (True, True), "Append to cut", "Operations"),
    (["p"], "paste", (False,), "Paste", "Operations"),
    (["P"], "paste", (True,), "Paste (overwrite)", "Operations"),
    (["-"], "paste_symlink", (False,), "Paste symlink (absolute)", "Operations"),
    (["_"], "paste_symlink", (True,), "Paste symlink (relative)", "Operations"),
    (["Y", "X"], "unyank", (), "Cancel yank", "Operations"),
    (["d"], "trash", (), "Move to trash", "Operations"),
    (["D"], "delete", (), "Delete permanently", "Operations"),
    (["u"], "undo", (), "Undo last change", "Operations"),
    (["E"], "empty_trash", (), "Empty trash (in the trash)", "Operations"),
    (["a"], "create", (), "Create file (end with / for dir)", "Operations"),
    (["r"], "rename", (), "Rename (several selected: in $EDITOR)", "Operations"),
    ([";"], "shell", (), "Run shell command", "Operations"),
    (["Q"], "dismiss_shell", (), "Dismiss / kill shell command", "Operations"),
    (["T"], "terminal", (), "Open terminal here", "Operations"),
    (["cc"], "copy_path", ("path",), "Copy path", "Operations"),
    (["cd"], "copy_path", ("dir",), "Copy directory path", "Operations"),
    (["cf"], "copy_path", ("name",), "Copy filename", "Operations"),
    (["cn"], "copy_path", ("stem",), "Copy filename without extension", "Operations"),
    (["cl"], "toggle_lock", (), "Lock / unlock", "Operations"),
    (["ct"], "tailscale", (), "Send to Tailscale device", "Operations"),
    (["cT"], "tailscale_receive", (), "Receive from Taildrop", "Operations"),
    (["V"], "view_pdf", (), "Open in Pergamon at the previewed page", "Operations"),
    (["I"], "view_images", (), "View images in Pharos (marks come back as the selection)", "Operations"),
    # Find
    (["/"], "find", (), "Find", "Find & filter"),
    (["?"], "search", (), "Search subfolders by name", "Find & filter"),
    (["s", "S"], "search_content", (), "Search file contents (ripgrep)", "Find & filter"),
    (["n"], "find_next", (1,), "Next match", "Find & filter"),
    (["N"], "find_next", (-1,), "Previous match", "Find & filter"),
    (["f"], "filter", (), "Filter", "Find & filter"),
    # Sorting & view
    ([",n"], "sort", ("natural", False), "Sort by name", "Sort & view"),
    ([",N"], "sort", ("natural", True), "Sort by name (reverse)", "Sort & view"),
    ([",m"], "sort", ("mtime", False), "Sort by modified", "Sort & view"),
    ([",M"], "sort", ("mtime", True), "Sort by modified (reverse)", "Sort & view"),
    ([",s"], "sort", ("size", False), "Sort by size", "Sort & view"),
    ([",S"], "sort", ("size", True), "Sort by size (reverse)", "Sort & view"),
    ([",e"], "sort", ("ext", False), "Sort by extension", "Sort & view"),
    ([",E"], "sort", ("ext", True), "Sort by extension (reverse)", "Sort & view"),
    ([",d"], "toggle_dirs_first", (), "Toggle directories first", "Sort & view"),
    (["."], "toggle_hidden", (), "Toggle hidden files", "Sort & view"),
    (["R"], "refresh", (), "Refresh", "Sort & view"),
    (["="], "toggle_diff", (), "Toggle git diff in preview", "Sort & view"),
    # Tabs
    (["t"], "tab_new", (), "New tab", "Tabs"),
    (["<C-c>"], "tab_close", (), "Close tab", "Tabs"),
    (["["], "tab_cycle", (-1,), "Previous tab", "Tabs"),
    (["]"], "tab_cycle", (1,), "Next tab", "Tabs"),
] + [
    ([str(i)], "tab_switch", (i - 1,), "Switch to tab 1–9" if i == 1 else None, "Tabs")
    for i in range(1, 10)
] + [
    (["~", "<F1>"], "help", (), "Help", "App"),
    (["q"], "quit", (), "Quit", "App"),
]

_seq_re = re.compile(r"<[^>]+>|.")


def parse_seq(s):
    return tuple(_seq_re.findall(s))


class KeyTrie:
    def __init__(self, keymap):
        self.bindings = {}
        self.prefixes = {}  # prefix -> [(next key, description)]
        for seqs, action, args, desc, _group in keymap:
            for s in seqs:
                keys = parse_seq(s)
                self.bindings[keys] = (action, args)
                for i in range(1, len(keys)):
                    self.prefixes.setdefault(keys[:i], []).append((keys[i:], desc or action))

    def lookup(self, keys):
        """Return ("match", (action, args)), ("prefix", hints) or ("none", None)."""
        keys = tuple(keys)
        if keys in self.bindings:
            return "match", self.bindings[keys]
        if keys in self.prefixes:
            return "prefix", self.prefixes[keys]
        return "none", None


PRETTY = {
    "<Up>": "↑", "<Down>": "↓", "<Left>": "←", "<Right>": "→",
    "<Enter>": "Enter", "<Esc>": "Esc", "<Space>": "Space", "<BackSpace>": "Backspace",
    "<Page_Up>": "PgUp", "<Page_Down>": "PgDn", "<Home>": "Home", "<End>": "End",
    "<F1>": "F1",
}


def pretty_seq(seq):
    out = []
    for k in parse_seq(seq):
        if k in PRETTY:
            out.append(PRETTY[k])
        elif k.startswith("<C-"):
            out.append("Ctrl+" + k[3:-1])
        else:
            out.append(k)
    return " ".join(out) if len(out) > 1 and any(len(x) > 1 for x in out) else "".join(out)


def picker_keymap(picker):
    """Bindings that replace the defaults while running as a file chooser."""
    if picker.mode == "save":
        enter = "Enter directory / save over file"
    elif picker.wants_dir:
        enter = "Choose hovered (or current) directory"
    else:
        enter = "Enter directory / choose file"
    keys = [
        (["<Enter>", "o"], "pick", (), enter, "Picker"),
        (["<C-v>"], "paste_path", (), "Jump to & select path from clipboard", "Picker"),
        (["q"], "quit", (), "Cancel", "Picker"),
    ]
    if picker.wants_dir:
        keys.append((["<C-Return>"], "pick_cwd", (), "Choose the current directory", "Picker"))
    if picker.mode == "save":
        keys.append((["<C-s>"], "save_prompt", (), "Save as…", "Picker"))
    if picker.filters:
        keys.append((["F"], "toggle_type_filter", (), "Toggle file type filter", "Picker"))
    return keys


def with_overrides(keymap, overrides):
    """overrides first, then keymap minus any sequences the overrides take."""
    taken = {s for seqs, *_ in overrides for s in seqs}
    out = list(overrides)
    for seqs, *rest in keymap:
        seqs = [s for s in seqs if s not in taken]
        if seqs:
            out.append((seqs, *rest))
    return out
