# Alexandria

A keyboard-driven GTK4 / libadwaita file manager with [yazi](https://github.com/sxyazi/yazi)-style
Miller columns: **parent │ current │ preview**.

## Run

```sh
python3 -m alexandria [PATH]          # from this directory
pip install --user -e . && alexandria # or install the `alexandria` command
```

Requires GTK ≥ 4.12, libadwaita and PyGObject. `pygments` (optional) enables syntax
highlighting in the preview, and `zoxide` (optional) powers `z`.

### Shell integration (cd to the last dir on quit)

```sh
a() { local f=$(mktemp); alexandria --cwd-file="$f" "$@"; cd -- "$(cat "$f")"; rm -f -- "$f"; }
```

## Keys

Press `~` (or F1) in the app for the full list. Multi-key sequences (`g…`, `c…`, `,…`)
pop up a which-key hint.

| Keys | Action |
| --- | --- |
| `h j k l` / arrows | parent / down / up / enter (opens files) |
| `gg` `G` · `Ctrl-u/d` · `Ctrl-b/f` | top, bottom, half page, page |
| `H` `L` | history back / forward |
| `K` `J` | scroll preview |
| `gh` `gc` `gd` `gt` `g/` · `g Space` · `z` | goto home/config/downloads/tmp/root · path prompt (Tab completes) · zoxide |
| `Space` `v` `Ctrl-a` `Ctrl-r` `Esc` | toggle select, visual mode, select all, invert, clear |
| `y` `x` `p` `P` `Y` | yank, cut, paste, paste-overwrite, cancel yank |
| `d` `D` | trash, delete permanently (confirm) |
| `a` `r` | create (`name/` makes a dir, nested paths ok), rename |
| `o`/`Enter` `O` | open, open with… |
| `V` | open in built-in PDF viewer |
| `;` | shell command in cwd, selection passed as `$@` |
| `T` | open a terminal here (`$ALEXANDRIA_TERMINAL`, default `alacritty`) |
| `cc` `cd` `cf` `cn` | copy path / dir / filename / name without ext |
| `/` `?` `n` `N` · `f` | find (smart-case) · live filter |
| `,n ,m ,s ,e` (uppercase = reverse) · `,d` | sort by name/mtime/size/ext · dirs first |
| `.` `R` | hidden files, refresh |
| `t` `1-9` `[` `]` `Ctrl-c` | new tab, switch, prev/next, close |
| `q` | quit |

Mouse works too: click to move the cursor, click in the parent/preview column to jump there,
double-click to open. The current directory is watched and refreshes automatically.

## Git status

Inside a git work tree, each row gets a status letter: `M` modified, `A` added, `R` renamed,
`D` deleted, `?` untracked, `!` ignored (also dimmed), `U` conflict. A directory shows the
strongest status of anything inside it. The status bar shows the branch, with ahead/behind counts.

Listings are drawn first. `git status` then runs in a background thread, once per repo, and
the indicators fill in when it returns. Cached results are painted immediately, so moving
around inside a repo doesn't flicker.

## Layout

```
alexandria/
  app.py       Adw.Application, CLI args, CSS loading
  window.py    main window, keyboard dispatch, all actions
  keymap.py    keybinding table (edit this to rebind)
  column.py    ListView-based file column
  preview.py   text (highlighted) / image / archive / PDF / dir / info preview
  pdf.py       PDF rendering (Poppler / pdftoppm) and standalone PDF viewer window
  model.py     listing, natural sort, Entry object
  git.py       background `git status`, per-repo cache, status lookup
  fileops.py   copy/move/trash/delete/create/rename
  style.css
```
