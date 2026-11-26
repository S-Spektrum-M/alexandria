"""Lock and unlock files/folders via polkit (pkexec / PAM).

Locking changes ownership to root:root and strips all permission bits (0000),
blocking non-root access (reading, listing, modifying). Original owner and
permission bits are stored in $XDG_STATE_HOME/alexandria/locks.json so
unlocking restores them cleanly, with sensible defaults if the record is gone.
"""

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile


class AuthCancelled(Exception):
    """The user dismissed the polkit authentication prompt."""


_HELPER_SCRIPT = r"""
import json, os, stat, sys

req = json.loads(sys.stdin.read())
op = req["op"]
results = []
for item in req["items"]:
    path = item["path"]
    try:
        st = os.lstat(path)
        if stat.S_ISLNK(st.st_mode):
            results.append({
                "path": path,
                "ok": False,
                "error": f"Cannot {op} symlink: {os.path.basename(path)}",
            })
            continue
        if op == "lock":
            meta = {
                "uid": st.st_uid,
                "gid": st.st_gid,
                "mode": stat.S_IMODE(st.st_mode),
                "dev": st.st_dev,
                "ino": st.st_ino,
            }
            os.chown(path, 0, 0)
            os.chmod(path, 0o000)
            results.append({"path": path, "ok": True, "meta": meta})
        elif op == "unlock":
            os.chown(path, int(item["uid"]), int(item["gid"]))
            os.chmod(path, int(item["mode"]))
            results.append({"path": path, "ok": True})
        else:
            results.append({"path": path, "ok": False, "error": f"Unknown op: {op}"})
    except OSError as e:
        results.append({
            "path": path,
            "ok": False,
            "error": f"{os.path.basename(path)}: {e.strerror or e}",
        })
sys.stdout.write(json.dumps({"results": results}))
"""


def is_locked_stat(st, lst=None):
    """True for a non-symlink file or directory owned by root with mode 0000."""
    if lst is not None and stat.S_ISLNK(lst.st_mode):
        return False
    if st is None or stat.S_ISLNK(st.st_mode):
        return False
    return st.st_uid == 0 and stat.S_IMODE(st.st_mode) == 0


def is_locked(path):
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return is_locked_stat(st)


def state_file():
    base = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
    return os.path.join(base, "alexandria", "locks.json")


def load_state(path=None):
    path = path or state_file()
    try:
        with open(path) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_state(data, path=None):
    path = path or state_file()
    parent = os.path.dirname(path)
    os.makedirs(parent, mode=0o700, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".locks-", dir=parent)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=2, sort_keys=True)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _lookup_meta(state, norm_path, st):
    """Return (meta_dict, matching_state_key) or (None, None)."""
    if norm_path in state and isinstance(state[norm_path], dict):
        return state[norm_path], norm_path
    if st is not None:
        for key, meta in state.items():
            if (
                isinstance(meta, dict)
                and meta.get("dev") == st.st_dev
                and meta.get("ino") == st.st_ino
            ):
                return meta, key
    return None, None


def _is_protected_root(path):
    norm = os.path.normpath(os.path.abspath(path))
    home = os.path.normpath(os.path.expanduser("~"))
    return norm == "/" or norm == home


def _run_pkexec(payload, runner=None):
    pkexec = shutil.which("pkexec")
    if not pkexec:
        return None, "pkexec is not installed"
    python_bin = sys.executable or shutil.which("python3") or "/usr/bin/python3"
    run = runner or subprocess.run
    try:
        proc = run(
            [pkexec, python_bin, "-c", _HELPER_SCRIPT],
            input=json.dumps(payload),
            text=True,
            capture_output=True,
        )
    except OSError as e:
        return None, f"Failed to run pkexec: {e.strerror or e}"
    if proc.returncode == 126:
        raise AuthCancelled()
    if proc.returncode == 127:
        msg = (proc.stderr or "").strip()
        return None, msg or "Authentication failed"
    if proc.returncode != 0:
        msg = (proc.stderr or "").strip()
        return None, msg or f"pkexec exited with status {proc.returncode}"
    try:
        out = json.loads(proc.stdout)
        results = out["results"]
    except (ValueError, KeyError, TypeError):
        return None, "Unexpected response from lock helper"
    return results, None


def lock_paths(paths, state_path=None, runner=None):
    """Lock each path via pkexec. Returns (done_count, errors).

    Raises AuthCancelled if the user cancels the polkit prompt.
    """
    errors = []
    items = []
    for p in paths:
        norm = os.path.abspath(p)
        if _is_protected_root(norm):
            errors.append(f"Refusing to lock {norm}")
            continue
        items.append({"path": norm})
    if not items:
        return 0, errors

    results, err = _run_pkexec({"op": "lock", "items": items}, runner=runner)
    if err is not None:
        errors.append(err)
        return 0, errors

    state = load_state(state_path)
    done = 0
    changed = False
    for r in results:
        if r.get("ok"):
            done += 1
            meta = r.get("meta")
            if isinstance(meta, dict):
                state[r["path"]] = meta
                changed = True
        else:
            errors.append(r.get("error") or f"Failed to lock {os.path.basename(r.get('path', ''))}")
    if changed:
        try:
            save_state(state, state_path)
        except OSError:
            pass
    return done, errors


def unlock_paths(paths, state_path=None, runner=None):
    """Unlock each path via pkexec, restoring saved owner and mode.

    Returns (done_count, errors). Raises AuthCancelled if cancelled.
    """
    state = load_state(state_path)
    items = []
    matched_keys = {}
    errors = []
    default_uid = os.getuid()
    default_gid = os.getgid()

    for p in paths:
        norm = os.path.abspath(p)
        try:
            st = os.lstat(norm)
        except OSError as e:
            errors.append(f"{os.path.basename(norm)}: {e.strerror or e}")
            continue
        meta, key = _lookup_meta(state, norm, st)
        if meta is not None:
            uid = meta.get("uid", default_uid)
            gid = meta.get("gid", default_gid)
            default_mode = 0o755 if stat.S_ISDIR(st.st_mode) else 0o644
            mode = meta.get("mode", default_mode)
            if key is not None:
                matched_keys[norm] = key
        else:
            uid = default_uid
            gid = default_gid
            mode = 0o755 if stat.S_ISDIR(st.st_mode) else 0o644
        items.append({"path": norm, "uid": uid, "gid": gid, "mode": mode})

    if not items:
        return 0, errors

    results, err = _run_pkexec({"op": "unlock", "items": items}, runner=runner)
    if err is not None:
        errors.append(err)
        return 0, errors

    done = 0
    changed = False
    for r in results:
        if r.get("ok"):
            done += 1
            p = r["path"]
            for k in (p, matched_keys.get(p)):
                if k and k in state:
                    del state[k]
                    changed = True
        else:
            errors.append(r.get("error") or f"Failed to unlock {os.path.basename(r.get('path', ''))}")
    if changed:
        try:
            save_state(state, state_path)
        except OSError:
            pass
    return done, errors


def plan_toggle(paths):
    """Decide whether to lock or unlock a selection.

    If any target is unlocked, locks the unlocked ones; if all are locked,
    unlocks all of them. Returns (op, target_paths).
    """
    unlocked = [p for p in paths if not is_locked(p)]
    if unlocked:
        return "lock", unlocked
    return "unlock", list(paths)
