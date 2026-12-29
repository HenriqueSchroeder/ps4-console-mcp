"""Talking to the daemon: one JSON line in, one JSON line out, over a unix socket."""

import asyncio
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from . import __version__, config

MAX_REQUEST = 64 * 1024
MAX_RESPONSE = 8 * 1024 * 1024
CALL_TIMEOUT = 150.0
START_TIMEOUT = 15.0
UNIT = config.NAME


class DaemonError(Exception):
    pass


async def _exchange(sock: Path, request: dict, timeout: float) -> dict:
    reader, writer = await asyncio.open_unix_connection(str(sock), limit=MAX_RESPONSE)
    try:
        writer.write(json.dumps({"version": __version__, **request}).encode() + b"\n")
        await writer.drain()
        line = await asyncio.wait_for(reader.readline(), timeout)
    except TimeoutError:
        raise DaemonError(f"no answer in {timeout:.0f} s") from None
    except ConnectionResetError:
        line = b""
    finally:
        writer.close()
    if not line:
        raise DaemonError("the daemon closed the connection without answering")
    return json.loads(line)


def _start_with_systemd(command: list[str]) -> bool:
    """Its own unit, so that the terminal closing (or being killed) does not take it along."""
    if not shutil.which("systemd-run"):
        return False
    environment = [
        f"--setenv={key}={value}"
        for key, value in os.environ.items()
        if key.startswith(("PS4_", "XDG_")) and "\n" not in value
    ]
    options = ["--user", f"--unit={UNIT}", "--collect", "--quiet", "-p", "MemoryMax=1G"]
    try:
        done = subprocess.run(
            ["systemd-run", *options, *environment, "--", *command],
            check=False,
            capture_output=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return done.returncode == 0


def start_daemon() -> None:
    command = [sys.executable, "-m", "ps4_console_mcp.cli", "daemon"]
    if _start_with_systemd(command):
        return
    log = config.log_path()
    log.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with open(log, "w") as output:
        subprocess.Popen(
            command,
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=subprocess.STDOUT,
        )


def where_logs_are() -> str:
    return f"`journalctl --user -u {UNIT}` or {config.log_path()}"


async def call(request: dict, timeout: float = CALL_TIMEOUT, autostart: bool = True) -> dict:
    sock = config.socket_path()
    deadline = None
    while True:
        try:
            response = await _exchange(sock, request, timeout)
            if not response.get("outdated"):
                return response
        except (FileNotFoundError, ConnectionRefusedError):
            if not autostart:
                raise DaemonError("the daemon is not running") from None
            if deadline is None:
                await asyncio.to_thread(start_daemon)
                deadline = time.monotonic() + START_TIMEOUT
            elif time.monotonic() > deadline:
                raise DaemonError(f"the daemon did not start; see {where_logs_are()}") from None
        await asyncio.sleep(0.2)
