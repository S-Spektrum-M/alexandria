"""PDF rendering and viewer components for Alexandria."""

import glob
import os
import shutil
import subprocess
import tempfile
import threading

import cairo
import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
try:
    gi.require_version("Poppler", "0.18")
    from gi.repository import Poppler
except (ImportError, ValueError):
    Poppler = None

from gi.repository import Adw, Gdk, GdkPixbuf, Gio, GLib, GObject, Gtk, Pango

from .model import local_file


def is_pdf(path, mime=None):
    if mime == "application/pdf":
        return True
    if path and path.lower().endswith(".pdf"):
        return True
    return False


def _render_page_pdftoppm(path, page_idx, max_size=2000):
    """Fallback renderer using pdftoppm CLI if Poppler GI is unavailable."""
    if not shutil.which("pdftoppm"):
        return None
    with tempfile.TemporaryDirectory() as tmp:
        prefix = os.path.join(tmp, "page")
        cmd = [
            "pdftoppm",
            "-png",
            "-f", str(page_idx + 1),
            "-l", str(page_idx + 1),
            "-scale-to", str(max_size),
            path,
            prefix,
        ]
        res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if res.returncode != 0:
            return None
        matches = glob.glob(os.path.join(tmp, "page-*.png")) + glob.glob(os.path.join(tmp, "page.png"))
        if not matches:
            return None
        try:
            pb = GdkPixbuf.Pixbuf.new_from_file(matches[0])
            fmt = Gdk.MemoryFormat.R8G8B8A8 if pb.get_has_alpha() else Gdk.MemoryFormat.R8G8B8
            texture = Gdk.MemoryTexture.new(
                pb.get_width(), pb.get_height(), fmt, pb.read_pixel_bytes(), pb.get_rowstride()
            )
            return texture, pb.get_width(), pb.get_height()
        except Exception:
            return None


def _get_page_count_fallback(path):
    """Fallback to get page count via pdfinfo or pypdf."""
    if shutil.which("pdfinfo"):
        try:
            res = subprocess.run(["pdfinfo", path], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
            for line in res.stdout.splitlines():
                if line.startswith("Pages:"):
                    return int(line.split(":", 1)[1].strip())
        except Exception:
            pass
    try:
        import pypdf
        reader = pypdf.PdfReader(path)
        return len(reader.pages)
    except Exception:
        pass
    return 1


class PdfDocument:
    """Wrapper around a PDF file with page rendering and texture caching."""

    def __init__(self, path):
        self.path = path
        self._cache = {}
        self.doc = None
        self.n_pages = 1
        self.title = os.path.basename(path)
        self.author = ""

        if Poppler is not None:
            try:
                gfile = Gio.File.new_for_path(path)
                self.doc = Poppler.Document.new_from_gfile(gfile, None)
                self.n_pages = max(1, self.doc.get_n_pages())
                self.title = self.doc.get_title() or os.path.basename(path)
                self.author = self.doc.get_author() or ""
            except Exception:
                self.doc = None

        if self.doc is None:
            self.n_pages = max(1, _get_page_count_fallback(path))

    def get_page_size(self, page_idx):
        if self.doc is not None and 0 <= page_idx < self.n_pages:
            try:
                page = self.doc.get_page(page_idx)
                w, h = page.get_size()
                return int(w), int(h)
            except Exception:
                pass
        return 595, 842

    def render_page(self, page_idx, max_size=2000):
        if not (0 <= page_idx < self.n_pages):
            raise IndexError(f"Page {page_idx} out of range (total {self.n_pages})")

        cache_key = (page_idx, max_size)
        if cache_key in self._cache:
            return self._cache[cache_key]

        if self.doc is not None:
            try:
                page = self.doc.get_page(page_idx)
                w, h = page.get_size()
                scale = max_size / max(w, h)
                pw = max(1, int(w * scale))
                ph = max(1, int(h * scale))

                surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, pw, ph)
                ctx = cairo.Context(surface)
                ctx.set_source_rgb(1.0, 1.0, 1.0)
                ctx.paint()
                ctx.scale(scale, scale)
                page.render(ctx)
                surface.flush()

                data = surface.get_data().tobytes()
                bytes_data = GLib.Bytes.new(data)
                texture = Gdk.MemoryTexture.new(
                    pw, ph, Gdk.MemoryFormat.B8G8R8A8, bytes_data, surface.get_stride()
                )
                res = (texture, int(w), int(h))
                self._cache[cache_key] = res
                return res
            except Exception as e:
                # If poppler failed on this page, try fallback
                pass

        fb = _render_page_pdftoppm(self.path, page_idx, max_size)
        if fb is not None:
            self._cache[cache_key] = fb
            return fb

        raise RuntimeError(f"Unable to render PDF page {page_idx}")


class PdfViewerWindow(Adw.Window):
    """Full-featured standalone PDF viewer window with page switching, zoom, and vim keys."""

    def __init__(self, parent_window, path, initial_page=0):
        super().__init__(transient_for=parent_window, default_width=1080, default_height=820)
        self.path = path
        self.doc = PdfDocument(path)
        self.page_idx = min(max(0, initial_page), self.doc.n_pages - 1)
        self.zoom_level = 1.0
        self.zoom_mode = "fit"  # "fit" or "custom"
        self.base_w = 595
        self.base_h = 842

        self._build_ui()

        keys = Gtk.EventControllerKey(propagation_phase=Gtk.PropagationPhase.CAPTURE)
        keys.connect("key-pressed", self._on_key)
        self.add_controller(keys)

        self.go_page(self.page_idx)

    def _build_ui(self):
        header = Adw.HeaderBar()
        self.title_widget = Adw.WindowTitle(
            title=self.doc.title or os.path.basename(self.path),
            subtitle=f"Page {self.page_idx + 1} of {self.doc.n_pages}",
        )
        header.set_title_widget(self.title_widget)

        # Navigation controls (start of header)
        nav_box = Gtk.Box(spacing=4)
        self.prev_btn = Gtk.Button(
            icon_name="go-previous-symbolic", tooltip_text="Previous page (h / k)", focusable=False
        )
        self.prev_btn.connect("clicked", lambda *_: self.prev_page())
        self.next_btn = Gtk.Button(
            icon_name="go-next-symbolic", tooltip_text="Next page (l / j)", focusable=False
        )
        self.next_btn.connect("clicked", lambda *_: self.next_page())
        nav_box.append(self.prev_btn)
        nav_box.append(self.next_btn)
        header.pack_start(nav_box)

        # Zoom controls & open external (end of header)
        zoom_box = Gtk.Box(spacing=4)
        zoom_out = Gtk.Button(icon_name="zoom-out-symbolic", tooltip_text="Zoom out (-)", focusable=False)
        zoom_out.connect("clicked", lambda *_: self.zoom_step(-0.25))

        self.zoom_fit_btn = Gtk.Button(
            icon_name="zoom-fit-best-symbolic", tooltip_text="Fit page (0)", focusable=False
        )
        self.zoom_fit_btn.connect("clicked", lambda *_: self.reset_zoom())

        zoom_in = Gtk.Button(icon_name="zoom-in-symbolic", tooltip_text="Zoom in (+)", focusable=False)
        zoom_in.connect("clicked", lambda *_: self.zoom_step(0.25))

        ext_btn = Gtk.Button(
            icon_name="document-open-symbolic", tooltip_text="Open in system viewer (o)", focusable=False
        )
        ext_btn.connect("clicked", lambda *_: self.open_external())

        zoom_box.append(zoom_out)
        zoom_box.append(self.zoom_fit_btn)
        zoom_box.append(zoom_in)
        zoom_box.append(ext_btn)
        header.pack_end(zoom_box)

        # Page view area
        self.picture = Gtk.Picture(
            content_fit=Gtk.ContentFit.CONTAIN, can_shrink=True, vexpand=True, hexpand=True
        )
        self.picture.add_css_class("alex-pdf-page-image")

        self.page_card = Gtk.Box(
            valign=Gtk.Align.CENTER, halign=Gtk.Align.CENTER, vexpand=True, hexpand=True
        )
        self.page_card.add_css_class("alex-pdf-page-card")
        self.page_card.append(self.picture)

        self.scroll = Gtk.ScrolledWindow(
            child=self.page_card,
            vexpand=True,
            hexpand=True,
        )
        self.scroll.add_css_class("alex-pdf-viewer-scroll")

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        root.append(header)
        root.append(self.scroll)
        self.set_content(root)

    def _on_key(self, _controller, keyval, _keycode, state):
        name = Gdk.keyval_name(keyval)
        if name in ("Escape", "q", "Q"):
            self.close()
            return True
        if name in ("j", "Down", "Page_Down"):
            adj = self.scroll.get_vadjustment()
            val = adj.get_value()
            max_val = adj.get_upper() - adj.get_page_size()
            if max_val <= 0 or val >= max_val - 2:
                self.next_page()
            else:
                adj.set_value(min(max_val, val + 60))
            return True
        if name in ("k", "Up", "Page_Up"):
            adj = self.scroll.get_vadjustment()
            val = adj.get_value()
            max_val = adj.get_upper() - adj.get_page_size()
            if max_val <= 0 or val <= adj.get_lower() + 2:
                self.prev_page()
            else:
                adj.set_value(max(adj.get_lower(), val - 60))
            return True
        if name in ("h", "Left"):
            self.prev_page()
            return True
        if name in ("l", "Right", "space"):
            self.next_page()
            return True
        if name in ("plus", "equal", "KP_Add"):
            self.zoom_step(0.25)
            return True
        if name in ("minus", "KP_Subtract"):
            self.zoom_step(-0.25)
            return True
        if name in ("0", "KP_0"):
            self.reset_zoom()
            return True
        if name in ("Home",):
            self.go_page(0)
            return True
        if name in ("End",):
            self.go_page(self.doc.n_pages - 1)
            return True
        if name in ("o",):
            self.open_external()
            return True
        return False

    def prev_page(self):
        if self.page_idx > 0:
            self.go_page(self.page_idx - 1)

    def next_page(self):
        if self.page_idx < self.doc.n_pages - 1:
            self.go_page(self.page_idx + 1)

    def go_page(self, idx):
        if not (0 <= idx < self.doc.n_pages):
            return
        self.page_idx = idx
        self.title_widget.set_subtitle(f"Page {idx + 1} of {self.doc.n_pages}")
        self.prev_btn.set_sensitive(idx > 0)
        self.next_btn.set_sensitive(idx < self.doc.n_pages - 1)

        def work():
            try:
                tex, w, h = self.doc.render_page(idx, max_size=2400)
                GLib.idle_add(self._apply_page, idx, tex, w, h)
            except Exception:
                pass

        threading.Thread(target=work, daemon=True).start()

    def _apply_page(self, idx, tex, w, h):
        if idx != self.page_idx:
            return False
        self.base_w = w
        self.base_h = h
        self.picture.set_paintable(tex)
        self._update_zoom()
        self.scroll.get_vadjustment().set_value(0)
        return False

    def zoom_step(self, delta):
        if self.zoom_mode == "fit":
            self.zoom_mode = "custom"
            self.zoom_level = 1.0
        self.zoom_level = max(0.4, min(4.0, self.zoom_level + delta))
        self._update_zoom()

    def reset_zoom(self):
        self.zoom_mode = "fit"
        self.zoom_level = 1.0
        self._update_zoom()

    def _update_zoom(self):
        if self.zoom_mode == "fit":
            self.picture.set_content_fit(Gtk.ContentFit.CONTAIN)
            self.picture.set_size_request(-1, -1)
            self.page_card.set_size_request(-1, -1)
        else:
            self.picture.set_content_fit(Gtk.ContentFit.FILL)
            req_w = int(self.base_w * self.zoom_level * 1.4)
            req_h = int(self.base_h * self.zoom_level * 1.4)
            self.picture.set_size_request(req_w, req_h)
            self.page_card.set_size_request(req_w, req_h)

    def open_external(self):
        launcher = Gtk.FileLauncher.new(local_file(self.path))
        launcher.launch(self, None, None)
