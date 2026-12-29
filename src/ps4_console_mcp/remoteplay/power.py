"""Waking the console from rest mode, and telling rest from on (UDP 987)."""

import asyncio

from .errors import RemotePlayError
from .register import Registration

PORT = 987
VERSION = "device-discovery-protocol-version:00020020\n"
SEARCH = f"SRCH * HTTP/1.1\n{VERSION}".encode()
STATES = {b"200": "on", b"620": "resting"}


def wake_message(registration: Registration) -> bytes:
    try:
        credential = int(bytes.fromhex(registration.regist_key).rstrip(b"\0").decode(), 16)
    except ValueError:
        raise RemotePlayError("these pairing keys cannot wake the console: pair again") from None
    return (
        "WAKEUP * HTTP/1.1\nclient-type:vr\nauth-type:R\nmodel:w\napp-type:r\n"
        f"user-credential:{credential}\n{VERSION}"
    ).encode()


class _Answer(asyncio.DatagramProtocol):
    def __init__(self):
        self.data = asyncio.get_running_loop().create_future()

    def datagram_received(self, data, addr):
        if not self.data.done():
            self.data.set_result(data)

    def error_received(self, exc):
        pass  # a closed port says as much as silence


async def _send(host: str, port: int, message: bytes, wait: float) -> bytes | None:
    loop = asyncio.get_running_loop()
    transport, answer = await loop.create_datagram_endpoint(_Answer, remote_addr=(host, port))
    try:
        transport.sendto(message)
        return await asyncio.wait_for(answer.data, wait)
    except TimeoutError:
        return None
    finally:
        transport.close()


async def power_state(host: str, port: int = PORT) -> str | None:
    """ "on", "resting" or None: some consoles never answer this, even when on."""
    answer = await _send(host, port, SEARCH, 1.0)
    parts = (answer or b"").split(None, 2)
    return STATES.get(parts[1]) if len(parts) > 1 else None


async def send_wake(host: str, registration: Registration, port: int = PORT) -> None:
    await _send(host, port, wake_message(registration), 0.2)
