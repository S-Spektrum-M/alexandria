"""The right-hand preview pane: directory listing, text, image or file info."""

import os
import tarfile
import threading
import zipfile

from gi.repository import Adw, Gdk, GdkPixbuf, Gio, GLib, Gtk, Pango

from .column import FileColumn
from .git import DIFFABLE, read_diff
from .model import format_mode, format_mtime, human_size, icon_for, on_gvfs
from .pdf import PdfDocument, is_pdf

try:
    from pygments.lexers import get_lexer_for_filename
    from pygments.token import Token
    from pygments.util import ClassNotFound
except ImportError:  # highlighting is optional
    get_lexer_for_filename = None

MAX_BYTES = 128 * 1024
MAX_LINES = 2500
IMAGE_MAX = 1600
# Images and PDFs bigger than this aren't rendered off network shares: poppler
# reads most of a PDF to show page one, which takes ~20 s for 40 MB over smb.
REMOTE_RENDER_MAX = 8 * 1024 * 1024

# token -> (light, dark)
PALETTE = [
    ("comment", "Comment", "#8a8a8a", "#8b8f98"),
    ("string", "Literal.String", "#2e7d32", "#a6d189"),
    ("number", "Literal.Number", "#b5520a", "#ef9f76"),
    ("keyword", "Keyword", "#8e24aa", "#ca9ee6"),
    ("builtin", "Name.Builtin", "#c2185b", "#f4b8e4"),
    ("function", "Name.Function", "#1565c0", "#8caaee"),
    ("class", "Name.Class", "#00838f", "#81c8be"),
    ("decorator", "Name.Decorator", "#b26a00", "#e5c890"),
    ("tag", "Name.Tag", "#1565c0", "#8caaee"),
    ("attribute", "Name.Attribute", "#b26a00", "#e5c890"),
    ("operator", "Operator", "#5d4037", "#99d1db"),
    ("heading", "Generic.Heading", "#1565c0", "#8caaee"),
    ("subheading", "Generic.Subheading", "#00838f", "#81c8be"),
    ("inserted", "Generic.Inserted", "#2e7d32", "#a6d189"),
    ("deleted", "Generic.Deleted", "#c62828", "#e78284"),
]


def _token_types():
    if get_lexer_for_filename is None:
        return []
    out = []
    for tag, dotted, *_ in PALETTE:
        t = Token
        for part in dotted.split("."):
            t = getattr(t, part)
        out.append((t, tag))
    return out


TOKEN_TAGS = _token_types()


def diff_spans(text):
    """Highlight spans for unified diff text, one tag per line."""
    spans = []
    pos = 0
    for line in text.split("\n"):
        end = pos + len(line)
        if line.startswith("@@"):
            spans.append((pos, end, "subheading"))
        elif line.startswith("+"):
            spans.append((pos, end, "inserted"))
        elif line.startswith("-"):
            spans.append((pos, end, "deleted"))
        elif line.startswith("\\"):
            spans.append((pos, end, "comment"))
        pos = end + 1
    return spans


def highlight_spans(name, text):
    """Return [(start_char, end_char, tag)] for text, or [] if unknown."""
    if get_lexer_for_filename is None:
        return []
    try:
        lexer = get_lexer_for_filename(name, stripnl=False, ensurenl=False)
    except (ClassNotFound, Exception):
        return []
    spans = []
    pos = 0
    try:
        for ttype, value in lexer.get_tokens(text):
            end = pos + len(value)
            for t, tag in TOKEN_TAGS:
                if ttype in t:
                    spans.append((pos, end, tag))
                    break
            pos = end
    except Exception:
        return []
    return spans


def _read_text(path):
    with open(path, "rb") as f:
        head = f.read(MAX_BYTES)
    return head


def _truncate_lines(text):
    lines = text.split("\n")
    if len(lines) > MAX_LINES:
        return "\n".join(lines[:MAX_LINES]) + "\n…"
    return text


def _archive_listing(path, mime):
    names = []
    if mime == "application/zip" or zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as z:
            for info in z.infolist()[:MAX_LINES]:
                size = "" if info.is_dir() else human_size(info.file_size)
                names.append(f"{size:>8}  {info.filename}")
        return "\n".join(names)
    if tarfile.is_tarfile(path):
        with tarfile.open(path) as t:
            for i, m in enumerate(t):
                if i >= MAX_LINES:
                    break
                size = "" if m.isdir() else human_size(m.size)
                names.append(f"{size:>8}  {m.name}{'/' if m.isdir() else ''}")
        return "\n".join(names)
    return None


ARCHIVE_MIMES = {
    "application/zip",
    "application/x-tar",
    "application/x-compressed-tar",
    "application/x-bzip-compressed-tar",
    "application/x-xz-compressed-tar",
    "application/gzip",
    "application/java-archive",
}


def load_file(entry):
    """Runs in a worker thread. Returns a tuple describing what to show."""
    path = entry.path
    try:
        head = _read_text(path)
    except OSError as e:
        return ("info", e.strerror or str(e))

    ctype, _ = Gio.content_type_guess(entry.name, head)
    mime = Gio.content_type_get_mime_type(ctype) or ctype

    if entry.size > REMOTE_RENDER_MAX and on_gvfs(path) and (mime.startswith("image/") or is_pdf(path, mime)):
        return ("info", f"{Gio.content_type_get_description(ctype)}\nnot previewed on a network share")

    if mime.startswith("image/"):
        try:
            pb = GdkPixbuf.Pixbuf.new_from_file_at_scale(path, IMAGE_MAX, IMAGE_MAX, True)
            pb = pb.apply_embedded_orientation() or pb
            fmt = Gdk.MemoryFormat.R8G8B8A8 if pb.get_has_alpha() else Gdk.MemoryFormat.R8G8B8
            texture = Gdk.MemoryTexture.new(
                pb.get_width(), pb.get_height(), fmt, pb.read_pixel_bytes(), pb.get_rowstride()
            )
            fmt_info = GdkPixbuf.Pixbuf.get_file_info(path)
            w, h = (fmt_info[1], fmt_info[2]) if fmt_info and fmt_info[0] else (pb.get_width(), pb.get_height())
            return ("image", texture, f"{w}×{h}  ·  {mime}  ·  {human_size(entry.size)}")
        except (GLib.Error, TypeError):
            pass

    if is_pdf(path, mime):
        try:
            doc = PdfDocument(path)
            texture, w, h = doc.render_page(0, max_size=IMAGE_MAX)
            caption = f"{w}×{h} pt  ·  {doc.n_pages} page{'s' if doc.n_pages != 1 else ''}  ·  {human_size(entry.size)}"
            return ("pdf", doc, 0, texture, caption, w, h)
        except Exception:
            pass

    if mime in ARCHIVE_MIMES or entry.ext in ("zip", "jar", "tar", "tgz", "gz", "xz", "bz2"):
        try:
            listing = _archive_listing(path, mime)
            if listing is not None:
                return ("text", listing or "(empty archive)", [])
        except (OSError, zipfile.BadZipFile, tarfile.TarError, EOFError):
            pass

    if not head:
        return ("info", "empty file")

    if b"\0" not in head[:8192]:
        text = head.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
        text = _truncate_lines(text)
        return ("text", text, highlight_spans(entry.name, text))

    return ("info", Gio.content_type_get_description(ctype))


class _ShellLineBuffer:
    """Tracks the active terminal line so carriage returns and ANSI line-erase
    sequences update progress bars in place inside the shell TextView."""

    def __init__(self):
        self.reset()

    def reset(self):
        self.line = ""
        self.col = 0
        self.esc = ""

    def _write_text(self, s):
        if not s:
            return
        if self.col > len(self.line):
            self.line += " " * (self.col - len(self.line))
        end = self.col + len(s)
        self.line = self.line[:self.col] + s + self.line[end:]
        self.col = end

    def _handle_csi(self, params, final):
        if final == "K":  # EL - Erase in Line
            mode = int(params) if params.isdigit() else 0
            if mode == 0:
                self.line = self.line[:self.col]
            elif mode == 1:
                self.line = (" " * min(self.col, len(self.line))) + self.line[self.col:]
            elif mode == 2:
                self.line = ""
        elif final == "G":  # CHA - Cursor Horizontal Absolute (1-based)
            n = int(params) if params.isdigit() and int(params) > 0 else 1
            self.col = n - 1
        elif final == "C":  # CUF - Cursor Forward
            n = int(params) if params.isdigit() and int(params) > 0 else 1
            self.col += n
        elif final == "D":  # CUB - Cursor Back
            n = int(params) if params.isdigit() and int(params) > 0 else 1
            self.col = max(0, self.col - n)

    def feed(self, text):
        """Process a chunk of terminal output and return (committed_lines, current_line)."""
        data = self.esc + text
        self.esc = ""
        committed = []
        i = 0
        n = len(data)
        while i < n:
            ch = data[i]
            if ch == "\x1b":
                if i + 1 >= n:
                    self.esc = data[i:]
                    break
                nxt = data[i + 1]
                if nxt == "[":  # CSI sequence
                    j = i + 2
                    while j < n and not (0x40 <= ord(data[j]) <= 0x7E):
                        j += 1
                    if j >= n:
                        self.esc = data[i:]
                        break
                    self._handle_csi(data[i + 2:j], data[j])
                    i = j + 1
                elif nxt == "]":  # OSC sequence (BEL or ST terminated)
                    j = i + 2
                    while j < n:
                        if data[j] == "\x07":
                            j += 1
                            break
                        if data[j] == "\x1b" and j + 1 < n and data[j + 1] == "\\":
                            j += 2
                            break
                        j += 1
                    else:
                        self.esc = data[i:]
                        break
                    i = j
                else:
                    i += 2
            elif ch == "\r":
                self.col = 0
                i += 1
            elif ch == "\n":
                committed.append(self.line + "\n")
                self.line = ""
                self.col = 0
                i += 1
            elif ch == "\b":
                self.col = max(0, self.col - 1)
                i += 1
            else:
                j = i + 1
                while j < n and data[j] not in "\x1b\r\n\b":
                    j += 1
                self._write_text(data[i:j])
                i = j
        return "".join(committed), self.line


class Preview(Gtk.Stack):
    def __init__(self):
        super().__init__(hexpand=True, vexpand=True)
        self.add_css_class("alex-preview")
        self.set_transition_type(Gtk.StackTransitionType.NONE)
        self.gen = 0
        self.loaded_gen = 0

        self.dir_column = FileColumn(show_size=False)
        self.add_named(self.dir_column, "dir")

        self.text_view = Gtk.TextView(
            editable=False,
            cursor_visible=False,
            monospace=True,
            wrap_mode=Gtk.WrapMode.NONE,
            left_margin=10,
            right_margin=10,
            top_margin=6,
            bottom_margin=6,
            focusable=False,
        )
        self.text_view.add_css_class("alex-text")
        self.text_scroll = Gtk.ScrolledWindow(child=self.text_view, vexpand=True, hexpand=True)

        # Git diff of the previewed file, split below its contents.
        self.show_diff = True
        self.diff_entry = None  # (path, git code) the current diff was made for
        self._split_placed = False
        self.diff_view = Gtk.TextView(
            editable=False,
            cursor_visible=False,
            monospace=True,
            wrap_mode=Gtk.WrapMode.NONE,
            left_margin=10,
            right_margin=10,
            top_margin=6,
            bottom_margin=6,
            focusable=False,
        )
        self.diff_view.add_css_class("alex-text")
        self.diff_scroll = Gtk.ScrolledWindow(
            child=self.diff_view, vexpand=True, hexpand=True, visible=False
        )
        self.diff_scroll.add_css_class("alex-diff")
        self.text_paned = Gtk.Paned(
            orientation=Gtk.Orientation.VERTICAL,
            start_child=self.text_scroll,
            end_child=self.diff_scroll,
            shrink_start_child=False,
            shrink_end_child=False,
            wide_handle=False,
        )
        self.add_named(self.text_paned, "text")

        self.picture = Gtk.Picture(
            content_fit=Gtk.ContentFit.CONTAIN, can_shrink=True, vexpand=True, hexpand=True
        )
        self.image_caption = Gtk.Label(ellipsize=Pango.EllipsizeMode.END)
        self.image_caption.add_css_class("dim-label")
        self.image_caption.add_css_class("caption")
        image_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        image_box.add_css_class("alex-image")
        image_box.append(self.picture)
        image_box.append(self.image_caption)
        self.add_named(image_box, "image")

        self.info_icon = Gtk.Image(pixel_size=96)
        self.info_icon.add_css_class("dim-label")
        self.info_name = Gtk.Label(wrap=True, justify=Gtk.Justification.CENTER)
        self.info_name.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        self.info_name.add_css_class("title-4")
        self.info_details = Gtk.Label(justify=Gtk.Justification.CENTER, wrap=True)
        self.info_details.add_css_class("dim-label")
        self.info_details.add_css_class("monospace")
        info_box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL, spacing=10,
            valign=Gtk.Align.CENTER, halign=Gtk.Align.CENTER,
        )
        info_box.set_margin_start(16)
        info_box.set_margin_end(16)
        info_box.append(self.info_icon)
        info_box.append(self.info_name)
        info_box.append(self.info_details)
        self.add_named(info_box, "info")

        self.empty = Gtk.Label()
        self.empty.add_css_class("dim-label")
        self.add_named(self.empty, "empty")

        # PDF preview
        self.current_pdf_doc = None
        self.current_pdf_page = 0
        self.current_pdf_entry = None
        self.on_open_pdf = None
        self.on_dir_shown = None  # called after a directory preview is applied

        self.pdf_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self.pdf_box.add_css_class("alex-pdf-box")

        self.pdf_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.pdf_bar.add_css_class("alex-pdf-bar")

        self.pdf_prev_btn = Gtk.Button(
            icon_name="go-previous-symbolic", tooltip_text="Previous page (K)", focusable=False
        )
        self.pdf_prev_btn.connect("clicked", lambda *_: self.pdf_prev_page())

        self.pdf_page_label = Gtk.Label(label="1 / 1")
        self.pdf_page_label.add_css_class("numeric")

        self.pdf_next_btn = Gtk.Button(
            icon_name="go-next-symbolic", tooltip_text="Next page (J)", focusable=False
        )
        self.pdf_next_btn.connect("clicked", lambda *_: self.pdf_next_page())

        self.pdf_caption = Gtk.Label(hexpand=True, xalign=1, ellipsize=Pango.EllipsizeMode.END)
        self.pdf_caption.add_css_class("dim-label")
        self.pdf_caption.add_css_class("caption")

        self.pdf_open_btn = Gtk.Button(
            icon_name="view-fullscreen-symbolic", tooltip_text="Open in PDF Viewer (V)", focusable=False
        )
        self.pdf_open_btn.connect("clicked", lambda *_: self._on_pdf_expand())

        self.pdf_bar.append(self.pdf_prev_btn)
        self.pdf_bar.append(self.pdf_page_label)
        self.pdf_bar.append(self.pdf_next_btn)
        self.pdf_bar.append(self.pdf_caption)
        self.pdf_bar.append(self.pdf_open_btn)

        self.pdf_picture = Gtk.Picture(
            content_fit=Gtk.ContentFit.CONTAIN, can_shrink=True, vexpand=True, hexpand=True
        )
        self.pdf_picture.add_css_class("alex-pdf-page")

        pdf_card = Gtk.Box(
            valign=Gtk.Align.CENTER, halign=Gtk.Align.CENTER, vexpand=True, hexpand=True
        )
        pdf_card.add_css_class("alex-pdf-card")
        pdf_card.append(self.pdf_picture)

        self.pdf_scroll = Gtk.ScrolledWindow(
            child=pdf_card, vexpand=True, hexpand=True, hscrollbar_policy=Gtk.PolicyType.NEVER
        )
        self.pdf_scroll.add_css_class("alex-pdf-scroll")

        self.pdf_box.append(self.pdf_bar)
        self.pdf_box.append(self.pdf_scroll)
        self.add_named(self.pdf_box, "pdf")

        # Shell command output preview
        self.shell_active = False
        self.on_dismiss_shell = None
        self._shell_buf = _ShellLineBuffer()

        self.shell_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.shell_box.add_css_class("alex-shell-box")

        self.shell_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.shell_bar.add_css_class("alex-shell-bar")

        self.shell_cmd_label = Gtk.Label(hexpand=True, xalign=0, ellipsize=Pango.EllipsizeMode.END)
        self.shell_cmd_label.add_css_class("monospace")
        self.shell_cmd_label.add_css_class("heading")

        self.shell_status_label = Gtk.Label(xalign=1)
        self.shell_status_label.add_css_class("dim-label")
        self.shell_status_label.add_css_class("caption")

        self.shell_dismiss_btn = Gtk.Button(
            icon_name="window-close-symbolic", tooltip_text="Dismiss / kill (Q)", focusable=False
        )
        self.shell_dismiss_btn.connect("clicked", lambda *_: self._on_shell_dismiss())

        self.shell_bar.append(self.shell_cmd_label)
        self.shell_bar.append(self.shell_status_label)
        self.shell_bar.append(self.shell_dismiss_btn)

        self.shell_view = Gtk.TextView(
            editable=False,
            cursor_visible=False,
            monospace=True,
            wrap_mode=Gtk.WrapMode.WORD_CHAR,
            left_margin=10,
            right_margin=10,
            top_margin=6,
            bottom_margin=6,
            focusable=False,
        )
        self.shell_view.add_css_class("alex-text")
        self.shell_scroll = Gtk.ScrolledWindow(child=self.shell_view, vexpand=True, hexpand=True)

        self.shell_box.append(self.shell_bar)
        self.shell_box.append(self.shell_scroll)
        self.add_named(self.shell_box, "shell")

    def _on_shell_dismiss(self):
        if self.on_dismiss_shell:
            self.on_dismiss_shell()

    def show_shell(self, cmd, status="running… (Q to kill)"):
        self.gen += 1
        self.shell_active = True
        self._shell_buf.reset()
        self.shell_cmd_label.set_text(f"$ {cmd}")
        self.shell_status_label.set_text(status)
        self.shell_status_label.remove_css_class("error")
        buf = Gtk.TextBuffer()
        self.shell_view.set_buffer(buf)
        self.set_visible_child_name("shell")

    def shell_columns(self, default=80):
        width = self.shell_view.get_width()
        if width <= 0:
            return default
        avail = width - self.shell_view.get_left_margin() - self.shell_view.get_right_margin()
        if avail <= 0:
            return default
        layout = self.shell_view.create_pango_layout("0")
        char_w, _ = layout.get_pixel_size()
        if char_w <= 0:
            return default
        return max(40, avail // char_w)

    def shell_has_partial_line(self):
        return bool(self._shell_buf.line)

    def append_shell_output(self, text):
        if not self.shell_active or not text:
            return
        committed, current = self._shell_buf.feed(text)
        buf = self.shell_view.get_buffer()
        end_iter = buf.get_end_iter()
        line_start = end_iter.copy()
        line_start.set_line_offset(0)
        buf.delete(line_start, end_iter)
        buf.insert(line_start, committed + current, -1)
        adj = self.shell_scroll.get_vadjustment()
        adj.set_value(max(adj.get_lower(), adj.get_upper() - adj.get_page_size()))

    def set_shell_output(self, text):
        if not self.shell_active:
            return
        self._shell_buf.reset()
        buf = Gtk.TextBuffer()
        self.shell_view.set_buffer(buf)
        if text:
            self.append_shell_output(text)

    def finish_shell(self, returncode, killed=False, error=None):
        if not self.shell_active:
            return
        if killed:
            self.shell_status_label.set_text("killed (Q to dismiss)")
            self.shell_status_label.add_css_class("error")
        elif error:
            self.shell_status_label.set_text(f"error (Q to dismiss)")
            self.shell_status_label.add_css_class("error")
        elif returncode == 0:
            self.shell_status_label.set_text("exit 0 (Q to dismiss)")
            self.shell_status_label.remove_css_class("error")
        else:
            self.shell_status_label.set_text(f"exit {returncode} (Q to dismiss)")
            self.shell_status_label.add_css_class("error")

    def hide_shell(self):
        self.shell_active = False

    # -- loading ----------------------------------------------------------

    def show_entry(self, entry, dir_loader):
        """dir_loader(path) -> (entries, error, cursor) and runs off-thread."""
        if self.shell_active:
            return
        self.gen += 1
        gen = self.gen
        if entry is None:
            self.empty.set_text("")
            self.set_visible_child_name("empty")
            return

        if entry.locked:
            self.loaded_gen = gen
            self.diff_entry = None
            self._set_info(entry, "Locked · press cl to unlock")
            self.set_visible_child_name("info")
            return

        if entry.is_dir:
            def work():
                result = dir_loader(entry.path)
                GLib.idle_add(self._apply_dir, gen, result)
        else:
            code = entry.git
            want_diff = self.show_diff and code in DIFFABLE

            def work():
                result = load_file(entry)
                diff = read_diff(entry.path) if want_diff and result[0] == "text" else None
                GLib.idle_add(self._apply_file, gen, entry, result, diff, code)

            GLib.timeout_add(150, self._show_loading, gen, entry)

        threading.Thread(target=work, daemon=True).start()

    def _show_loading(self, gen, entry):
        # Only for slow loads (network shares), so fast ones don't flicker.
        if gen == self.gen and not self.shell_active and self.loaded_gen != gen:
            self._set_info(entry, "loading…")
            self.set_visible_child_name("info")
        return False

    def _apply_dir(self, gen, result):
        if gen != self.gen or self.shell_active:
            return False
        entries, err, cursor = result
        self.dir_column.set_entries(entries, cursor, err)
        self.set_visible_child_name("dir")
        if self.on_dir_shown:
            self.on_dir_shown()
        return False

    def _apply_file(self, gen, entry, result, diff, code):
        if gen != self.gen or self.shell_active:
            return False
        self.loaded_gen = gen
        kind = result[0]
        self.diff_entry = (entry.path, code) if kind == "text" else None
        if self.wants_diff_refresh(entry):
            # git status landed while this was loading; redo it with the new code
            self.show_entry(entry, None)
            return False
        if kind == "image":
            _, texture, caption = result
            self.picture.set_paintable(texture)
            self.image_caption.set_text(caption)
            self.set_visible_child_name("image")
        elif kind == "text":
            _, text, spans = result
            self._set_text(text, spans, scroll_to_line=getattr(entry, "match_line", None))
            self._set_diff(diff)
            self.set_visible_child_name("text")
        elif kind == "pdf":
            _, doc, page_idx, texture, caption, w, h = result
            self._set_pdf(entry, doc, page_idx, texture, caption)
            self.set_visible_child_name("pdf")
        else:
            self._set_info(entry, result[1])
            self.set_visible_child_name("info")
        return False

    def _set_pdf(self, entry, doc, page_idx, texture, caption):
        self.current_pdf_doc = doc
        self.current_pdf_page = page_idx
        self.current_pdf_entry = entry
        self.pdf_picture.set_paintable(texture)
        self.pdf_page_label.set_text(f"{page_idx + 1} / {doc.n_pages}")
        self.pdf_prev_btn.set_sensitive(page_idx > 0)
        self.pdf_next_btn.set_sensitive(page_idx < doc.n_pages - 1)
        self.pdf_caption.set_text(caption)
        self.pdf_scroll.get_vadjustment().set_value(0)

    def pdf_prev_page(self):
        if self.current_pdf_doc and self.current_pdf_page > 0:
            self.pdf_go_page(self.current_pdf_page - 1)

    def pdf_next_page(self):
        if self.current_pdf_doc and self.current_pdf_page < self.current_pdf_doc.n_pages - 1:
            self.pdf_go_page(self.current_pdf_page + 1)

    def pdf_go_page(self, idx):
        if not self.current_pdf_doc or not (0 <= idx < self.current_pdf_doc.n_pages):
            return
        self.current_pdf_page = idx
        self.pdf_page_label.set_text(f"{idx + 1} / {self.current_pdf_doc.n_pages}")
        self.pdf_prev_btn.set_sensitive(idx > 0)
        self.pdf_next_btn.set_sensitive(idx < self.current_pdf_doc.n_pages - 1)

        doc = self.current_pdf_doc
        gen = self.gen
        entry = self.current_pdf_entry

        def work():
            try:
                texture, w, h = doc.render_page(idx, max_size=IMAGE_MAX)
                caption = f"{w}×{h} pt  ·  {doc.n_pages} page{'s' if doc.n_pages != 1 else ''}  ·  {human_size(entry.size) if entry else ''}"
                GLib.idle_add(self._apply_pdf_page, gen, idx, texture, caption)
            except Exception:
                pass

        threading.Thread(target=work, daemon=True).start()

    def _apply_pdf_page(self, gen, idx, texture, caption):
        if gen != self.gen or idx != self.current_pdf_page or self.shell_active:
            return False
        self.pdf_picture.set_paintable(texture)
        self.pdf_caption.set_text(caption)
        self.pdf_scroll.get_vadjustment().set_value(0)
        return False

    def _on_pdf_expand(self):
        if self.on_open_pdf and self.current_pdf_entry:
            self.on_open_pdf(self.current_pdf_entry.path, self.current_pdf_page)

    def _set_text(self, text, spans, scroll_to_line=None):
        buf = self._buffer(text, spans)
        self.text_view.set_buffer(buf)
        self.text_scroll.get_hadjustment().set_value(0)
        if scroll_to_line and scroll_to_line > 0:
            ok, it = buf.get_iter_at_line(max(0, scroll_to_line - 1))
            buf.place_cursor(it)
            mark = buf.create_mark(None, it, False)
            self.text_view.scroll_to_mark(mark, 0.0, True, 0.0, 0.25)

            def do_scroll():
                self.text_view.scroll_to_mark(mark, 0.0, True, 0.0, 0.25)
                return False

            GLib.idle_add(do_scroll)
        else:
            self.text_scroll.get_vadjustment().set_value(0)

    def _set_diff(self, diff):
        if not diff:
            self.diff_scroll.set_visible(False)
            return
        diff = _truncate_lines(diff.rstrip("\n"))
        self.diff_view.set_buffer(self._buffer(diff, diff_spans(diff)))
        self.diff_scroll.get_vadjustment().set_value(0)
        self.diff_scroll.get_hadjustment().set_value(0)
        self.diff_scroll.set_visible(True)
        if not self._split_placed:
            self._place_split()

    def _place_split(self):
        # Split evenly the first time; after that keep wherever the user dragged it.
        h = self.get_height()
        if h <= 0:
            GLib.idle_add(self._place_split)
            return False
        self.text_paned.set_position(h // 2)
        self._split_placed = True
        return False

    def wants_diff_refresh(self, entry):
        """True if entry is the previewed text file and its git code changed
        since its diff was (or wasn't) loaded."""
        return (
            self.show_diff
            and self.diff_entry is not None
            and self.diff_entry[0] == entry.path
            and self.diff_entry[1] != entry.git
        )

    def _buffer(self, text, spans):
        buf = Gtk.TextBuffer()
        buf.set_text(text, -1)
        if spans:
            dark = Adw.StyleManager.get_default().get_dark()
            table = buf.get_tag_table()
            for tag, _dotted, light_c, dark_c in PALETTE:
                t = Gtk.TextTag(name=tag, foreground=dark_c if dark else light_c)
                if tag in ("comment",):
                    t.set_property("style", Pango.Style.ITALIC)
                if tag in ("keyword", "heading"):
                    t.set_property("weight", Pango.Weight.BOLD)
                table.add(t)
            for start, end, tag in spans:
                buf.apply_tag_by_name(tag, buf.get_iter_at_offset(start), buf.get_iter_at_offset(end))
        return buf

    def _set_info(self, entry, description):
        self.info_icon.set_from_gicon(icon_for(entry))
        self.info_name.set_text(entry.name)
        lines = [description, "", human_size(entry.size), format_mtime(entry.mtime), format_mode(entry.mode)]
        if entry.is_link:
            lines.append(f"→ {entry.link_target}")
        self.info_details.set_text("\n".join(l for l in lines if l is not None))

    def show_message(self, text):
        if self.shell_active:
            return
        self.gen += 1
        self.empty.set_text(text)
        self.set_visible_child_name("empty")

    # -- scrolling --------------------------------------------------------

    def scroll(self, lines):
        child = self.get_visible_child_name()
        if child == "text":
            adj = self.text_scroll.get_vadjustment()
            step = 20 * lines
            adj.set_value(max(adj.get_lower(), min(adj.get_upper() - adj.get_page_size(), adj.get_value() + step)))
        elif child == "shell":
            adj = self.shell_scroll.get_vadjustment()
            step = 20 * lines
            adj.set_value(max(adj.get_lower(), min(adj.get_upper() - adj.get_page_size(), adj.get_value() + step)))
        elif child == "pdf":
            adj = self.pdf_scroll.get_vadjustment()
            step = 40 * lines
            val = adj.get_value()
            max_val = adj.get_upper() - adj.get_page_size()
            if lines > 0 and (max_val <= 0 or val >= max_val - 2):
                self.pdf_next_page()
            elif lines < 0 and (max_val <= 0 or val <= adj.get_lower() + 2):
                self.pdf_prev_page()
            else:
                adj.set_value(max(adj.get_lower(), min(max_val, val + step)))

    def visible_dir_column(self):
        return self.get_visible_child_name() == "dir"
