# Alexandria

A keyboard-driven GTK4 / libadwaita file manager with [yazi](https://github.com/sxyazi/yazi)-style
Miller columns: **parent │ current │ preview**.

## Run

```sh
python3 -m alexandria [PATH…]         # from this directory; one tab per PATH
pip install --user -e . && alexandria # or install the `alexandria` command
```

Requires GTK ≥ 4.12, libadwaita and PyGObject. `pygments` (optional) enables syntax
highlighting in the preview, `zoxide` (optional) powers `z`, and `fd` (optional) speeds up `?`.

### Shell integration (cd to the last dir on quit)

```sh
a() { local f=$(mktemp); alexandria --cwd-file="$f" "$@"; cd -- "$(cat "$f")"; rm -f -- "$f"; }
```

### Picker mode

`--pick MODE` runs Alexandria as a file chooser. When you choose, it prints the paths (one per line)
and exits 0. If you cancel (`q`, the Cancel button, or `Esc` with nothing left to clear), it exits 1.

| Mode | Picks | Enter |
| --- | --- | --- |
| `file` / `files` | one / several files (`Space`, `v` to select) | enters directories, chooses files |
| `dir` / `dirs` | one / several directories | chooses the hovered directory; `l` descends, `Ctrl-Enter` picks the cwd |
| `save` | a path to save to | prompt opens with the suggested name; `Esc` to browse, `Ctrl-s` to reopen |

```sh
alexandria --pick file ~/Downloads                        # start in a directory
alexandria --pick save ~/Documents/report.pdf             # suggested name report.pdf
alexandria --pick files --filter '*.png' --filter '*.jpg' # F toggles the filter
alexandria --pick dir --chooser-file /tmp/out             # write to a file instead of stdout
```

In save mode, choosing an existing file asks before overwriting. Typing a directory in the prompt
goes there. Nothing is written to the chosen path; that's left to the caller.
Press `Ctrl-v` to jump straight to a path or copied file(s) from the clipboard (in multi-file mode,
all pasted files are selected immediately).

`--title`, `--accept-label` and `--parent-window` exist for the portal backend below.

### As the system file chooser (Chrome, Firefox, Flatpak apps…)

`alexandria.portal` is an [xdg-desktop-portal](https://flatpak.github.io/xdg-desktop-portal/)
FileChooser backend. When an app opens an upload, open or save dialog through the portal,
the backend runs `alexandria --pick` and passes back what you chose. Only the file chooser is
rerouted; every other portal still uses the desktop's own backend.

```sh
data/portal/install.sh              # asks for sudo once, to add the .portal file
data/portal/install.sh --uninstall  # back to the GNOME/KDE dialog
```

The installer:
- adds a systemd user unit and a D-Bus activation file
- copies your desktop's `*-portals.conf` into `~/.config/xdg-desktop-portal/` and adds
  `org.freedesktop.impl.portal.FileChooser=alexandria`
- installs `/usr/share/xdg-desktop-portal/portals/alexandria.portal`, the only place the portal
  looks for backends
- restarts `xdg-desktop-portal`

Then restart Chrome.

Details:
- Type filters (MIME types or globs) become `--filter` globs.
- When the app doesn't suggest a folder, the picker opens in the last folder you picked from.
- If the app gives up on the dialog, the picker window closes.
- On Wayland, the picker attaches to the window that asked for it.
- `SaveFiles` (saving several files at once) asks for a folder.
- Set `ALEXANDRIA_PICKER` in the unit's environment to launch something other than
  `python3 -m alexandria`. Logs: `journalctl --user -u alexandria-portal`.

### As the "Show in folder" file manager (Firefox, VS Code, notifications…)

`alexandria.filemanager1` is an `org.freedesktop.FileManager1` service. Apps call this service
for "Show in folder" / "Reveal in file manager", and Nautilus normally provides it.

```sh
data/filemanager1/install.sh              # no sudo needed
data/filemanager1/install.sh --uninstall  # back to Nautilus
```

| Method | Opens |
| --- | --- |
| `ShowFolders` | each folder in its own tab |
| `ShowItems` | each item's folder, with the cursor on the item; one tab per folder |
| `ShowItemProperties` | same as `ShowItems` (there's no properties dialog) |

Only local `file://` URIs are shown; anything else is skipped, as are items that no longer
exist. Each call opens a new window (Alexandria is one process per window). The caller's startup
id is passed to it as the Wayland activation token, so the window gets focus.

The installer:
- adds a systemd user unit, started with the graphical session, and a D-Bus activation file in
  `~/.local/share/dbus-1/services/`
- installs `dev.alexandria.Alexandria.desktop` into `~/.local/share/applications/` with this
  checkout's path filled in

How it wins over Nautilus:
- **Activation.** Nautilus ships `/usr/share/dbus-1/services/org.freedesktop.FileManager1.service`.
  The session bus reads `~/.local/share` before `/usr/share` and ignores a second file for the
  same name (dbus-broker logs `Ignoring duplicate name`), so when nobody owns the name, a call
  starts Alexandria.
- **A running Nautilus.** Activation only happens while the name is unowned, and any running
  Nautilus (a window, or the search provider in the overview) owns it and won't give it up.
  That's why the service starts with the session: it owns the name first, and a Nautilus started
  later can't take it. If Nautilus got there first, the service waits in the bus queue and takes
  over as soon as Nautilus exits (`nautilus -q`). The installer tells you when that's the case.

The command line does the same thing: `alexandria DIR…` opens one tab per directory, and
`alexandria --select PATH…` opens each path's parent with the cursor on it.
Logs: `journalctl --user -u alexandria-filemanager1`.

### As the GNOME Shell search provider (overview search)

`alexandria.searchprovider` is an `org.gnome.Shell.SearchProvider2` service. When you press `Super`
and type in GNOME Shell, the overview queries Alexandria to search your files.

```sh
data/searchprovider/install.sh              # asks for sudo once, to add the search-provider file
data/searchprovider/install.sh --uninstall  # back to default
```

- Results show the filename, icon, and parent folder path (`~/...`).
- Clicking a result reveals it in Alexandria (`--select` for files, or enters the folder).
- Clicking the Alexandria search section header opens Alexandria in `~` with the query active.
- Uses `fd` (or walks the tree) asynchronously without blocking GNOME Shell.
- The installer registers the search provider in `/usr/local/share/gnome-shell/search-providers/`
  (GNOME Shell ignores `~/.local/share` for these) and sets up a systemd user unit. Logs: `journalctl --user -u alexandria-searchprovider`.

## Keys

Press `~` (or F1) in the app for the full list. Multi-key sequences (`g…`, `c…`, `,…`)
pop up a which-key hint.

| Keys | Action |
| --- | --- |
| `h j k l` / arrows | parent / down / up / enter (opens files) |
| `gg` `G` · `Ctrl-u/d` · `Ctrl-b/f` | top, bottom, half page, page |
| `H` `L` | history back / forward |
| `K` `J` | scroll preview |
| `gh` `gc` `gd` `gt` `g/` `gG` `gS` `gl` · `g Space` · `Ctrl-v` · `z` · `gm` · `gs` | goto home/config/downloads/tmp/root/git root/git changed files/symlink target · path prompt (Tab completes) · jump to clipboard path · zoxide · drives · connect to server |
| `Space` `v` `Ctrl-a` `Ctrl-r` `Esc` | toggle select, visual mode, select all, invert, clear |
| `y` `x` `Ctrl-y` `Ctrl-x` `p` `P` `-` `_` `Y` | yank, cut, append yank/cut, paste, paste-overwrite, paste symlink (abs/rel), cancel yank |
| `d` `D` | trash, delete permanently (confirm) |
| `u` | undo the last copy, move, trash, rename or create |
| `gu` · in it: `R` | folders below here holding the most data, from the last [folder size scan](#folder-sizes) · rescan now |
| `gT` · in the trash: `r` `d`/`D` `E` | open the trash · restore, delete permanently (confirm), empty trash (confirm) |
| `a` `r` | create (`name/` makes a dir, nested paths ok), rename (several selected: bulk rename in `$EDITOR`) |
| `o`/`Enter` `O` `e` | open, open with…, open in `$EDITOR` (jumps to `:line` from `s` search) |
| `V` | open the PDF in [Pergamon](../pergamon) at the page the preview is on (the built-in viewer if Pergamon isn't installed) |
| `I` | view this listing's images in [Pharos](../pharos); its marks come back as the selection (`Q` in Pharos leaves it alone) |
| `;` `Q` | shell command in cwd (selection passed as `$@`, output in preview) · dismiss / kill |
| `T` | open a terminal here (`$ALEXANDRIA_TERMINAL`, default `alacritty`) |
| `cc` `cd` `cf` `cn` · `cl` · `ct` `cT` | copy path / dir / filename / name without ext · lock / unlock (polkit) · send / receive via Taildrop |
| `/` `n` `N` · `?` · `s` · `f` | find in folder (smart-case) · search subfolders by name · search file contents (ripgrep) · live filter |
| `,n ,m ,s ,e` (uppercase = reverse) · `,d` | sort by name/mtime/size/ext · dirs first |
| `.` `R` `=` | hidden files, refresh, git diff in preview |
| `t` `1-9` `[` `]` `Ctrl-c` | new tab, switch, prev/next, close |
| `q` | quit |

File copy/cut uses the desktop clipboard: `y` / `x` can be pasted in other
Alexandria windows or GNOME Files, and `p` / `P` accepts files copied there.
URI-only clipboards are treated as copies; remote URIs are not supported.
`Y` clears Alexandria's own file clipboard without clearing another app's selection.

Transfers stage the new item before replacing an existing destination. Folder
overwrite replaces the whole folder, rather than merging it. A failed replacement
restores the old destination where possible; if recovery fails, the error identifies
the retained backup. This protects against ordinary transfer errors, not power loss.
Transfers show bytes transferred, average copy speed, and remaining selected items.
Use **Cancel transfer** to stop: unfinished copies are removed, existing destinations
are preserved, and completed items stay completed. Committing an item and cleaning
up a move finish before cancellation takes effect. Same-filesystem moves use renames,
so their copy speed is zero. Copies go through `copy_file_range`, so btrfs and XFS share
extents instead of duplicating data, and NFS copies server-side. Preparing large folder transfers can take time.
A spinner indicates an active file operation; closing is blocked until it finishes
or cancellation cleanup completes. File operations run one at a time.

`u` undoes the last change, newest first: it puts trashed items back, moves moved items
back, and trashes copies and created files (so an unwanted undo can be fixed from the trash).
Pasting over an existing item sends the old one to the trash rather than deleting it, so
that can be undone too; note this means overwritten items take up space until the trash is emptied.
Before reversing anything, undo checks the item hasn't changed since and its old
location is still free, and stops with a reason if not. For a folder this only notices
changes directly inside it, not deeper down. Permanent deletes (`D`) can't be undone,
and changes made with `;` or by other programs aren't recorded. History lasts for the
session and is shared by all tabs.

Mouse works too: click to move the cursor, click in the parent/preview column to jump there,
double-click to open. The current directory is watched and refreshes automatically.

Drag and drop works with other apps (browsers, editors, GNOME Files) and between Alexandria
windows. Dragging a selected row drags the whole selection. Drop on a folder row to drop into
that folder, or on empty space to drop into the column's folder. Like GNOME Files, a drop moves
within a filesystem and copies across filesystems; hold Shift to move or Ctrl to copy. Drops go
through the same transfer as paste, with progress, cancel and `u` undo. Dropping files back into
the folder they came from does nothing, and remote URLs (e.g. an image dragged from a web page)
aren't accepted.

## Config

`~/.config/alexandria/config.json` (or `$XDG_CONFIG_HOME/alexandria/config.json`) is optional.
`env.PATH` is a list of directories joined with `:` to form the `PATH` that `;` commands run
with (`~` is expanded). Without it they inherit Alexandria's own `PATH`. The file is reread
for every command.

```json
{"env": {"PATH": ["~/.local/bin", "~/.cargo/bin", "/usr/local/bin", "/usr/bin", "/bin"]}}
```

## Bulk rename

With more than one item selected, `r` opens their names in `$VISUAL` or `$EDITOR` (else the
first of nvim, vim, vi or nano), one per line, inside `$ALEXANDRIA_TERMINAL -e` (default
`alacritty`). Edit the names, then save and quit; quitting without saving changes nothing.
The terminal has to stay open until the editor exits, as `alacritty -e` does.

- Lines are paths relative to the current folder, so `old.txt` → `sub/new.txt` also moves it,
  as long as `sub` exists. In search results the lines are the paths shown in the column.
- Swaps and cycles work (`a` ↔ `b`): every item first gets a temporary name.
- Nothing is renamed if the line count changed, a line is empty, two lines are the same, or a
  new name is already taken by something not being renamed.
- `u` undoes the whole rename at once.

## Trash

`gT` lists everything in the trash, newest first: your home trash and the trash on each mounted
drive. Rows show where each item was trashed from, the status bar shows when, and the preview
works as usual. `h` or `gT` leaves.

- `r` restores the hovered or selected items to where they came from, recreating the folder if
  it's gone. If something else now has that name, the restored item gets a numbered name
  (`notes_1.txt`) instead of overwriting it. `u` undoes a restore by trashing the items again.
- `d` or `D` deletes them permanently, after asking. `E` empties the whole trash, after asking.
  Neither can be undone.
- `y` copies items out of the trash. Pasting, creating and cutting are refused there, and so are
  drops. Dragging an item out with a move takes it out of the trash properly.
- `Enter` opens a trashed file; restore a folder to open it.

## Drives & network shares

`gm` (or the drive button in the header) lists drives: USB sticks, SD cards, other partitions,
and anything gvfs has mounted with a local path, such as a phone or network share. Each row
shows where it's mounted and the free space. `j`/`k` to move, `Enter` or `l` to open (mounting it
first if needed, asking for a password if it's encrypted), `e` to eject or unmount, `s` to connect
to a network server, `Esc` to close. `e` ejects when the drive supports it, which also powers USB
sticks down; otherwise it unmounts.

`gs` (or `s` in the drives panel) prompts for a network server URI to mount (`smb://server/share`,
`sftp://user@host/path`, `davs://...`, `nfs://...`). Typing a URI or UNC path (`//server/share`)
in `g Space` (`cd`) connects to it directly. GIO/GTK handles credential and password prompts. Once
connected, Alexandria jumps to the share, and it appears in `gm` for easy unmounting.

When a drive is mounted while Alexandria is open, the status bar says so. Tabs inside a drive
that is being unmounted or pulled out move to your home folder first, so they don't keep it busy.

## Search

`?` searches file and folder names below the current folder (smart-case, plain text, not a
regex). Results stream into the middle column as you type, shallowest first, labelled
with their path relative to where you started. `Enter` or `l` jumps to a result's folder with
the cursor on it, and `H` comes back. `h` or `Esc` leaves search. Yank, cut, trash, rename,
marks, `f` filtering and `u` all work on results. `.` reruns the search including hidden and
gitignored files. Results stop at 5,000.

`s` searches file contents below the current folder with [ripgrep](https://github.com/BurntSushi/ripgrep)
(`rg`). Results stream in labelled with `path:line` and selecting a result scrolls the preview
directly to the matching line; `e` opens it in `$EDITOR` at that line. `.` toggles hidden and gitignored files. Falls back to a built-in
python text walk if `rg` is not installed.

Uses [fd](https://github.com/sharkdp/fd) when installed (`fd` or `fdfind`), which skips
gitignored files. Without it, a slower built-in walk skips hidden files but not ignored ones.
In picker mode, `Enter` on a result picks it, folder pickers only list folders, and save mode
saves next to the chosen result.

## Folder sizes

Folders show their total size, and `,s` sorts them by it, from a scan that runs in the
background on a schedule (walking a whole home folder is too slow to do on every listing).
The status bar shows the hovered folder's size, file count and how old the scan is.

```sh
data/dirsize/install.sh                    # weekly, Sunday 02:00 (systemd user timer)
data/dirsize/install.sh --at 'Sat 03:30'   # any OnCalendar= spec; 'daily', '*-*-01 02:00'…
data/dirsize/install.sh --uninstall
```

The timer is `Persistent`, so a scan missed while the machine was off or asleep runs soon after
it's next up. Scans run at idle CPU and IO priority. `systemctl --user start alexandria-dirsize`
scans now; logs are in `journalctl --user -u alexandria-dirsize`.

`gu` lists the 200 folders below the current one holding the most data, biggest first, hidden
ones included. Folders are ranked and sized by the files directly inside them, not their
subfolders, so a parent doesn't outrank the folder actually holding the data (`~/.cache` doesn't
sit above `~/.cache/spotify/Data`). Data spread thinly over many small subfolders (a
`node_modules`) won't rank high there; browsing with `,S` finds that. `l`/`Enter` goes into a folder, `h`/`gu`/`Esc` leaves, and the usual operations
(`d`, `y`, `f`…) work on the rows. `R` rescans right away, at low priority, and reloads when
it's done. Without the timer, that's also how to get the first scan.

Sizes are disk usage, like `du`: allocated blocks, hard-linked files counted once, symlinks not
followed, other filesystems (including btrfs subvolumes) not entered. They're as of the last
scan, so they don't include changes since. The cache is `~/.cache/alexandria/dirsizes.db`
(about 12 MB for 200k folders). From the shell:

```sh
python3 -m alexandria.dirsize scan         # or `alexandria-dirsize` once pip-installed
python3 -m alexandria.dirsize top ~ -n 30  # largest folders from the last scan (--total: by total size)
```

The roots (default `~`) and folders to skip go in the [config](#config):

```json
{"dirsize": {"roots": ["~", "/srv"], "exclude": ["~/VMs"]}}
```

## Git status

Inside a git work tree, each row gets a status letter: `M` modified, `A` added, `R` renamed,
`D` deleted, `?` untracked, `!` ignored (also dimmed), `U` conflict. A directory shows the
strongest status of anything inside it. The status bar shows the branch, with ahead/behind counts.

Listings are drawn first. `git status` then runs in a background thread, once per repo, and
the indicators fill in when it returns. Cached results are painted immediately, so moving
around inside a repo doesn't flicker.

Previewing a modified, added, renamed or conflicted text file splits the preview: the file on
top, its `git diff HEAD` below. Drag the divider to resize; `=` toggles the diff.

`gS` lists all modified, staged, conflicted and untracked files in the current repository,
labelled with their repo-relative path. `Enter` jumps to the file, `e` opens it in `$EDITOR`,
`R` refreshes, and `h`/`gS`/`Esc` leaves.

## Layout

```
alexandria/
  app.py       Adw.Application, CLI args, CSS loading
  window.py    main window, keyboard dispatch, all actions
  keymap.py    keybinding table (edit this to rebind)
  column.py    ListView-based file column
  preview.py   text (highlighted) / image / archive / PDF / dir / info preview
  pdf.py       PDF rendering (Poppler / pdftoppm) and the fallback PDF viewer window
  imageview.py the Pharos hand-off: image list and marks files
  model.py     listing, natural sort, Entry object
  git.py       background `git status`, per-repo cache, status lookup
  search.py    recursive name search (fd or a built-in walk)
  dirsize.py   scheduled folder size scan, its SQLite cache and queries
  undo.py      undo journal: recorded steps and their inverses
  fileops.py   copy/move/trash/delete/create/rename
  tailscale.py Taildrop transfer (`ct` / `cT`): send device picker and receive into cwd
  style.css
```
