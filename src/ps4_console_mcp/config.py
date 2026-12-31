"""Where the console is and where the private files live."""

import json
import os
import re
from pathlib import Path

NAME = "ps4-console-mcp"
HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.-]{0,252}$")


class ConfigError(Exception):
    pass


def config_dir() -> Path:
    if override := os.environ.get("PS4_CONSOLE_CONFIG_DIR"):
        return Path(override)
    base = os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"
    return Path(base) / NAME


def runtime_dir() -> Path:
    """Private dir for the daemon socket: $XDG_RUNTIME_DIR is per user and not on disk."""
    if override := os.environ.get("PS4_CONSOLE_RUNTIME_DIR"):
        return Path(override)
    if base := os.environ.get("XDG_RUNTIME_DIR"):
        return Path(base) / NAME
    return config_dir() / "run"


def cache_dir() -> Path:
    if override := os.environ.get("PS4_CONSOLE_CACHE_DIR"):
        return Path(override)
    base = os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache"
    return Path(base) / NAME


def debug_session_path() -> Path:
    """Not in the runtime dir: it has to survive the computer going down."""
    return config_dir() / "debug-session.json"


def socket_path() -> Path:
    return runtime_dir() / "daemon.sock"


def log_path() -> Path:
    return runtime_dir() / "daemon.log"


def registration_path() -> Path:
    return config_dir() / "registration.json"


def check_host(host: object) -> str:
    if not isinstance(host, str) or not HOST_RE.match(host):
        raise ConfigError(f"not an address: {host!r}")
    return host


def load_host() -> str:
    if host := os.environ.get("PS4_HOST"):
        return check_host(host)
    path = config_dir() / "config.json"
    try:
        return check_host(json.loads(path.read_text())["host"])
    except FileNotFoundError:
        raise ConfigError(f"no console configured: run `{NAME} setup` in a terminal") from None
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise ConfigError(f"cannot read {path}: {error}") from None


def save_host(host: str) -> Path:
    directory = config_dir()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = directory / "config.json"
    path.write_text(json.dumps({"host": check_host(host)}, indent=2) + "\n")
    return path
