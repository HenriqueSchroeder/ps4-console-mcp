"""Loading ps4debug-NG through GoldHEN's BinLoader.

The payload runs with kernel access, so only one exact file is ever sent. It is downloaded from
its own release and not distributed with this package.
"""

import asyncio
import hashlib
import logging
import os
import urllib.request

from . import config
from .ps4debug import PORT, Client, DebugError, NotLoaded

log = logging.getLogger(__name__)

URL = (
    "https://github.com/Pharaoh2k/ps4debug-NG/releases/download/1.3.5/"
    "ps4debug-ng_v1.3.5_release_2026-12-19.bin"
)
SHA256 = "e86090e5457e469b665b6e699a5938f5f304f81552b2551ebc64322139355b53"
SIZE = 3178096
BINLOADER_PORT = 9090
START_TIMEOUT = 20.0


def fetch() -> bytes:
    """From the cache or the release; anything but the known file is refused."""
    path = config.cache_dir() / "ps4debug-ng-1.3.5.bin"
    try:
        content = path.read_bytes()
        if hashlib.sha256(content).hexdigest() == SHA256:
            return content
    except OSError:
        pass
    try:
        with urllib.request.urlopen(URL, timeout=30) as response:  # noqa: S310
            content = response.read(SIZE + 1)
    except OSError as error:
        raise DebugError(f"cannot download the debugger from {URL}: {error}") from None
    if hashlib.sha256(content).hexdigest() != SHA256:
        raise DebugError(f"{URL} is not the file this version knows: nothing was sent")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    partial = path.with_suffix(f".{os.getpid()}")
    partial.write_bytes(content)
    partial.replace(path)
    return content


async def is_loaded(host: str, port: int = PORT) -> bool:
    try:
        client = await Client.connect(host, port)
    except NotLoaded:
        return False
    client.close()
    return True


async def load(host: str, port: int = PORT, loader_port: int = BINLOADER_PORT) -> bool:
    """False if it was there already. Never connects to the loader without a payload to send:
    it takes any connection for one, and may stop listening."""
    if await is_loaded(host, port):
        return False
    content = await asyncio.to_thread(fetch)
    try:
        async with asyncio.timeout(30):
            _, writer = await asyncio.open_connection(host, loader_port)
            try:
                writer.write(content)
                await writer.drain()
            finally:
                writer.close()
            await writer.wait_closed()
    except OSError as error:  # TimeoutError included
        raise DebugError(
            f"GoldHEN's BinLoader did not take the debugger on port {loader_port} "
            f"({error or 'no answer'}): ask the user to enable BinLoader in GoldHEN's menu"
        ) from None
    deadline = asyncio.get_running_loop().time() + START_TIMEOUT
    while asyncio.get_running_loop().time() < deadline:
        await asyncio.sleep(0.5)
        if await is_loaded(host, port):
            log.info("debugger loaded")
            return True
    raise DebugError("the console took the debugger but it did not start")
