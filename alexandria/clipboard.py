"""Desktop file clipboard formats and asynchronous GTK transport."""

import os

from gi.repository import Gdk, Gio, GLib

GNOME_FILES = "x-special/gnome-copied-files"
URI_LIST = "text/uri-list"


def payloads(paths, cut):
    uris = [Gio.File.new_for_path(p).get_uri() for p in paths]
    return {
        GNOME_FILES: (("cut" if cut else "copy") + "\n" + "\n".join(uris)).encode(),
        URI_LIST: ("\r\n".join(uris) + "\r\n").encode(),
    }


def publish(clipboard, paths, cut):
    provider = Gdk.ContentProvider.new_union([
        Gdk.ContentProvider.new_for_bytes(mime, GLib.Bytes.new(data))
        for mime, data in payloads(paths, cut).items()
    ])
    if not clipboard.set_content(provider):
        raise ValueError("Could not publish files to clipboard")
    return provider


def parse(data, mime):
    lines = data.decode("utf-8").splitlines()
    cut = False
    if mime == GNOME_FILES:
        if not lines or lines[0] not in ("copy", "cut"):
            raise ValueError("Invalid file clipboard")
        cut = lines.pop(0) == "cut"
    paths = []
    for uri in lines:
        if not uri or uri.startswith("#"):
            continue
        path = Gio.File.new_for_uri(uri).get_path()
        if path is None:
            raise ValueError("Only local files are supported for pasting")
        if path not in paths:
            paths.append(path)
    return paths, cut


def read(clipboard, callback):
    """Invoke callback(paths, cut, error) without blocking the GTK main loop."""
    def opened(clip, result):
        try:
            stream, mime = clip.read_finish(result)
        except GLib.Error as e:
            callback([], False, e.message)
            return
        chunks = bytearray()

        def received(source, result):
            try:
                chunk = source.read_bytes_finish(result).get_data()
                if chunk:
                    chunks.extend(chunk)
                    if len(chunks) > 16 * 1024 * 1024:
                        raise ValueError("File clipboard is too large")
                    source.read_bytes_async(65536, GLib.PRIORITY_DEFAULT, None, received)
                    return
                paths, cut = parse(bytes(chunks), mime)
            except (GLib.Error, ValueError) as e:
                source.close(None)
                callback([], False, str(e))
                return
            source.close(None)
            callback(paths, cut, None)

        stream.read_bytes_async(65536, GLib.PRIORITY_DEFAULT, None, received)

    clipboard.read_async([GNOME_FILES, URI_LIST], GLib.PRIORITY_DEFAULT, None, opened)


def parse_paths_text(text):
    """Parse local filesystem paths or file:// URIs from plain clipboard text."""
    if not text:
        return []
    paths = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if len(line) >= 2 and line[0] == line[-1] and line[0] in ("'", '"'):
            line = line[1:-1]
        if line.startswith("file://"):
            path = Gio.File.new_for_uri(line).get_path()
            if not path:
                continue
        else:
            expanded = os.path.expanduser(line)
            if not os.path.isabs(expanded):
                continue
            path = os.path.normpath(expanded)
        if path not in paths:
            paths.append(path)
    return paths


def read_paths(clipboard, callback):
    """Read local file paths from file clipboard formats, falling back to plain text."""
    def on_files(paths, _cut, error):
        if paths and not error:
            callback(paths, None)
            return

        def on_text(clip, result):
            try:
                text = clip.read_text_finish(result)
            except GLib.Error as e:
                callback([], e.message)
                return
            callback(parse_paths_text(text or ""), None)

        clipboard.read_text_async(None, on_text)

    read(clipboard, on_files)
