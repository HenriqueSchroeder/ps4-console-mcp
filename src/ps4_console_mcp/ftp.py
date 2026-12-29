"""GoldHEN's FTP server: read files under /data, send pkgs to /data/pkg."""

import ftplib
import posixpath
import re
from pathlib import Path

PORT = 2121
PKG_DIR = "/data/pkg"
# The rest of the disk holds accounts, saves and licenses: not for a model to read.
READ_ROOT = "/data"
MAX_TAIL_BYTES = 4 * 1024 * 1024
MAX_LINES = 5000
MAX_ENTRIES = 500
SAFE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}\.pkg")
APP_DIRS = ("/user/app", "/mnt/ext0/user/app")
TITLE_ID = re.compile(r"[A-Z]{4}[0-9]{5}")
PKG_MAGIC = b"\x7fCNT"


class FtpError(Exception):
    pass


def check_remote(path: str) -> str:
    """Absolute, normalized and inside /data."""
    if not path.startswith("/") or any(ord(char) < 32 or ord(char) == 127 for char in path):
        raise ValueError("path must be absolute, like /data/myapp/app.log")
    clean = posixpath.normpath("/" + path.lstrip("/"))
    if clean != READ_ROOT and not clean.startswith(READ_ROOT + "/"):
        raise ValueError(f"only {READ_ROOT} can be read, not {clean}")
    return clean


class _Connection:
    def __init__(self, host: str, port: int):
        self._address = host, port
        self._ftp = ftplib.FTP(timeout=15)

    def __enter__(self) -> ftplib.FTP:
        try:
            self._ftp.connect(*self._address)
            self._ftp.login()
        except (OSError, EOFError, ftplib.Error) as error:
            self._ftp.close()
            host, port = self._address
            raise FtpError(
                f"no FTP on {host}:{port} ({error}); GoldHEN must be loaded, with its FTP "
                "server enabled"
            ) from None
        return self._ftp

    def __exit__(self, kind, error, traceback) -> None:
        self._ftp.close()
        if isinstance(error, OSError | EOFError | ftplib.Error):
            raise FtpError(f"FTP: {error}") from None


def read_file(host: str, path: str, tail: int, port: int = PORT) -> str:
    """Last `tail` lines of a text file."""
    remote = check_remote(path)
    if not 1 <= tail <= MAX_LINES:
        raise ValueError(f"tail must be 1..{MAX_LINES} lines")
    kept = bytearray()

    def keep(block: bytes) -> None:
        kept.extend(block)
        if len(kept) > MAX_TAIL_BYTES * 2:
            del kept[:-MAX_TAIL_BYTES]

    with _Connection(host, port) as ftp:
        ftp.retrbinary(f"RETR {remote}", keep)
    if b"\0" in kept:
        raise ValueError(f"{remote} is not a text file")
    return "\n".join(kept.decode("utf-8", "replace").splitlines()[-tail:])


def list_files(host: str, path: str, port: int = PORT) -> list[str]:
    """The server's own listing, one line per entry."""
    remote = check_remote(path)
    lines: list[str] = []
    with _Connection(host, port) as ftp:
        # GoldHEN lists the current directory; an argument to LIST is not dependable.
        ftp.cwd(remote)
        ftp.retrlines("LIST", lines.append)
    if len(lines) > MAX_ENTRIES:
        lines = [*lines[:MAX_ENTRIES], f"... {len(lines) - MAX_ENTRIES} more"]
    return lines


def list_apps(host: str, port: int = PORT) -> list[str]:
    """Title ids only. The folders are outside /data, so the paths are fixed here."""
    found: set[str] = set()
    with _Connection(host, port) as ftp:
        for folder in APP_DIRS:
            lines: list[str] = []
            try:
                ftp.cwd(folder)
                ftp.retrlines("LIST", lines.append)
            except ftplib.error_perm:
                continue  # no external disk
            names = (line.split()[-1] for line in lines if line.split())
            found.update(name for name in names if TITLE_ID.fullmatch(name))
    return sorted(found)


def check_pkg(path: str) -> Path:
    """Only a real PS4 pkg goes out, whatever its name says; symlinks are resolved first."""
    resolved = Path(path).expanduser().resolve()
    if not resolved.is_file():
        raise ValueError(f"not a file: {resolved}")
    if not SAFE_NAME.fullmatch(resolved.name):
        raise ValueError(f"rename the pkg to letters, digits, '.', '_' and '-': {resolved.name}")
    with resolved.open("rb") as file:
        if file.read(4) != PKG_MAGIC:
            raise ValueError(f"not a PS4 pkg: {resolved}")
    return resolved


def push_pkg(host: str, path: str, port: int = PORT) -> dict:
    local = check_pkg(path)
    remote = f"{PKG_DIR}/{local.name}"
    partial = f"{remote}.part"
    with _Connection(host, port) as ftp:
        try:
            ftp.mkd(PKG_DIR)
        except ftplib.error_perm:
            pass  # already there
        with local.open("rb") as file:
            ftp.storbinary(f"STOR {partial}", file, blocksize=1 << 20)
        try:
            ftp.delete(remote)
        except ftplib.error_perm:
            pass  # nothing to replace
        ftp.rename(partial, remote)
        remote_size = ftp.size(remote)
    size = local.stat().st_size
    if remote_size not in (None, size):
        raise FtpError(f"incomplete upload: {remote_size} of {size} bytes on the console")
    return {"remote": remote, "size": size}
