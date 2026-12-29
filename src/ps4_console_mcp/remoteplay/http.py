"""Just enough HTTP for the console: one request, and the socket stays usable afterwards."""

import asyncio

from .errors import RemotePlayError

RP_PORT = 9295
RP_VERSION = "10.0"
USER_AGENT = "remoteplay Windows"
MAX_HEAD = 16 * 1024


def build_get(path: str, headers: dict[str, str]) -> bytes:
    lines = [f"GET {path} HTTP/1.1", *(f"{k}: {v}" for k, v in headers.items())]
    return ("\r\n".join(lines) + "\r\n\r\n").encode("ascii")


async def read_head(reader: asyncio.StreamReader, timeout: float) -> tuple[int, dict[str, str]]:
    """Status and headers (lowercase names). Bytes after the head stay in the reader."""
    try:
        raw = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout)
        first, *rest = raw.decode("latin-1").split("\r\n")
        status = int(first.split(" ", 2)[1])
    except TimeoutError:
        raise RemotePlayError("the console accepted the connection but did not answer") from None
    except asyncio.IncompleteReadError:
        raise RemotePlayError("the console closed the connection") from None
    except (asyncio.LimitOverrunError, ValueError, IndexError):
        raise RemotePlayError("unexpected answer from the console") from None
    headers = {}
    for line in rest:
        name, colon, value = line.partition(":")
        if colon:
            headers[name.strip().lower()] = value.strip()
    return status, headers
