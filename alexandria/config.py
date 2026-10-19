"""User configuration from $XDG_CONFIG_HOME/alexandria/config.json.

{"env": {"PATH": ["~/.local/bin", "/usr/local/bin", "/usr/bin"]}}

`env.PATH` entries are joined with ":" to form the PATH that `;` shell
commands run with; without it they inherit Alexandria's own PATH.
"""

import json
import os
import shlex
import shutil


class ConfigError(Exception):
    pass


def config_file():
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.join(base, "alexandria", "config.json")


def load(path=None):
    """The parsed config, or {} when the file doesn't exist."""
    path = path or config_file()
    try:
        with open(path) as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        raise ConfigError(f"{path}: {e}") from e
    if not isinstance(data, dict):
        raise ConfigError(f"{path}: expected a JSON object")
    return data


def shell_env(config, base=None):
    """The environment for `;` commands: `base` (os.environ) with config overrides."""
    env = dict(os.environ if base is None else base)
    path = config.get("env", {}).get("PATH") if isinstance(config.get("env"), dict) else None
    if path is not None:
        if not isinstance(path, list) or not all(isinstance(p, str) for p in path):
            raise ConfigError("env.PATH must be an array of strings")
        env["PATH"] = ":".join(os.path.expanduser(p) for p in path)
    return env


def editor_command(env):
    """$VISUAL or $EDITOR as an argument list, else the first common editor on PATH."""
    for var in ("VISUAL", "EDITOR"):
        if env.get(var):
            return shlex.split(env[var])
    for name in ("nvim", "vim", "vi", "nano"):
        found = shutil.which(name, path=env.get("PATH"))
        if found:
            return [found]
    return None
