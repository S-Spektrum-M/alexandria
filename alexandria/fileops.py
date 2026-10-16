"""Blocking file operations. Callers run these in a worker thread."""

import os
import shutil

from gi.repository import Gio, GLib


def unique_target(path):
    if not os.path.lexists(path):
        return path
    parent, name = os.path.split(path)
    stem, ext = os.path.splitext(name)
    if not stem:  # dotfile like ".bashrc"
        stem, ext = name, ""
    i = 1
    while True:
        candidate = os.path.join(parent, f"{stem}_{i}{ext}")
        if not os.path.lexists(candidate):
            return candidate
        i += 1


def _remove(path):
    if os.path.isdir(path) and not os.path.islink(path):
        shutil.rmtree(path)
    else:
        os.unlink(path)


def paste(sources, dest_dir, cut, overwrite):
    """Copy or move sources into dest_dir. Returns (done, errors)."""
    done, errors = 0, []
    for src in sources:
        name = os.path.basename(src.rstrip(os.sep))
        target = os.path.join(dest_dir, name)
        try:
            real_src = os.path.realpath(src)
            if os.path.isdir(src) and not os.path.islink(src):
                if os.path.realpath(dest_dir) == real_src or os.path.realpath(dest_dir).startswith(real_src + os.sep):
                    errors.append(f"{name}: cannot paste a directory into itself")
                    continue
            same = os.path.lexists(target) and os.path.realpath(target) == real_src
            if cut and same:
                continue  # moving onto itself is a no-op
            if os.path.lexists(target):
                if overwrite and not same:
                    _remove(target)
                else:
                    target = unique_target(target)
            if cut:
                shutil.move(src, target)
            elif os.path.isdir(src) and not os.path.islink(src):
                shutil.copytree(src, target, symlinks=True)
            else:
                shutil.copy2(src, target, follow_symlinks=False)
            done += 1
        except OSError as e:
            errors.append(f"{name}: {e.strerror or e}")
    return done, errors


def trash(paths):
    done, errors = 0, []
    for p in paths:
        try:
            Gio.File.new_for_path(p).trash(None)
            done += 1
        except GLib.Error as e:
            errors.append(f"{os.path.basename(p)}: {e.message}")
    return done, errors


def delete(paths):
    done, errors = 0, []
    for p in paths:
        try:
            _remove(p)
            done += 1
        except OSError as e:
            errors.append(f"{os.path.basename(p)}: {e.strerror or e}")
    return done, errors


def create(cwd, name):
    """Create a file, or a directory if name ends with '/'. Returns the
    first path component (to focus) and raises OSError on failure."""
    is_dir = name.endswith("/")
    path = os.path.join(cwd, os.path.expanduser(name))
    if os.path.lexists(path.rstrip("/")):
        raise FileExistsError(f"{name} already exists")
    if is_dir:
        os.makedirs(path)
    else:
        parent = os.path.dirname(path)
        os.makedirs(parent, exist_ok=True)
        with open(path, "x"):
            pass
    rel = os.path.relpath(path.rstrip("/"), cwd)
    return rel.split(os.sep)[0]


def rename(path, new_name):
    target = os.path.join(os.path.dirname(path), new_name)
    if os.path.lexists(target) and os.path.realpath(target) != os.path.realpath(path):
        raise FileExistsError(f"{new_name} already exists")
    os.rename(path, target)
    return os.path.basename(target)
