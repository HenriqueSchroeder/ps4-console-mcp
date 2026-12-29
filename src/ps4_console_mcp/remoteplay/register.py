"""Pairing: trades the PIN on the console's screen for the keys later sessions use."""

import asyncio
import base64
import binascii
import json
import os
import re
import secrets
from dataclasses import asdict, dataclass
from pathlib import Path

from .crypto import ControlCipher
from .errors import RemotePlayError, reason
from .http import RP_PORT, RP_VERSION, USER_AGENT, read_head
from .keys import REG_KEY_0, REG_KEY_1

PATH = "/sie/ps4/rp/sess/rgst"
CLIENT_TYPE = "dabfa2ec873de5839bee8d3f4c0239c4282c07c25c6077a2931afcf0adc0d34f"
# GoldHEN's offline ("fake activated") accounts answer to this id.
LOCAL_ACCOUNT_ID = "fffffffffff="
HEX_RE = re.compile(r"^(?:[0-9a-fA-F]{2})+$")


@dataclass(frozen=True)
class Registration:
    regist_key: str  # hex
    rp_key: str  # hex, 16 bytes

    def __post_init__(self):
        if not HEX_RE.match(self.regist_key) or len(self.regist_key) > 32:
            raise ValueError("bad regist_key")
        if not HEX_RE.match(self.rp_key) or len(self.rp_key) != 32:
            raise ValueError("bad rp_key")

    def __repr__(self) -> str:
        return "Registration(<secret>)"

    def save(self, path: Path) -> None:
        """Private from the first byte: created 0600 and moved into place."""
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        partial = path.with_name(path.name + ".part")
        partial.unlink(missing_ok=True)
        fd = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(asdict(self), f, indent=2)
        partial.replace(path)

    @classmethod
    def load(cls, path: Path) -> "Registration":
        data = json.loads(path.read_text())
        return cls(regist_key=data["regist_key"], rp_key=data["rp_key"])


def check_pin(pin: str) -> int:
    digits = pin.replace(" ", "").replace("-", "")
    if not re.fullmatch(r"[0-9]{8}", digits):
        raise ValueError("the PIN is the 8 digits shown on the console")
    return int(digits)


def check_account_id(account_id: str) -> str:
    try:
        raw = base64.b64decode(account_id, validate=True)
    except (binascii.Error, ValueError):
        raw = b""
    if len(raw) != 8:
        raise ValueError("the account id is 8 bytes in base64, e.g. " + LOCAL_ACCOUNT_ID)
    return account_id


def _request(pin: int, account_id: str, nonce: bytes) -> tuple[ControlCipher, bytes]:
    pin_bytes = bytes(12) + pin.to_bytes(4)
    key = bytes(REG_KEY_0[i * 32 + 1] ^ pin_bytes[i] for i in range(16))
    proof = bytes(((nonce[i] ^ REG_KEY_1[i * 32 + 8]) + 41 + i) % 256 for i in range(16))
    cipher = ControlCipher(key, nonce)
    filler = b"A"
    body = filler * 199 + proof[8:] + filler * 194 + proof[:8] + filler * 71
    body += cipher.encrypt(f"Client-Type: {CLIENT_TYPE}\r\nNp-AccountId: {account_id}\r\n".encode())
    head = (
        # The doubled protocol line is what the console expects.
        f"POST {PATH} HTTP/1.1\r\n HTTP/1.1\r\n"
        "HOST: 10.0.2.15\r\n"
        f"User-Agent: {USER_AGENT}\r\n"
        "Connection: close\r\n"
        f"Content-Length: {len(body)}\r\n"
        f"RP-Version: {RP_VERSION}\r\n\r\n"
    )
    return cipher, head.encode() + body


class _Knock(asyncio.DatagramProtocol):
    def __init__(self):
        self.answer = asyncio.get_running_loop().create_future()

    def datagram_received(self, data, addr):
        if not self.answer.done() and data[:4] == b"RES2":
            self.answer.set_result(True)


async def _check_pairing_screen(host: str, port: int) -> None:
    loop = asyncio.get_running_loop()
    transport, knock = await loop.create_datagram_endpoint(_Knock, remote_addr=(host, port))
    try:
        for _ in range(4):
            transport.sendto(b"SRC2")
            try:
                await asyncio.wait_for(asyncio.shield(knock.answer), 1)
                return
            except TimeoutError:
                continue
    finally:
        transport.close()
    raise RemotePlayError(
        "the console is not in pairing mode: open Settings > Remote Play Connection Settings > "
        "Add Device and keep the PIN on the screen"
    )


async def register(
    host: str, pin: str, account_id: str = LOCAL_ACCOUNT_ID, port: int = RP_PORT
) -> Registration:
    cipher, request = _request(
        check_pin(pin), check_account_id(account_id), secrets.token_bytes(16)
    )
    await _check_pairing_screen(host, port)
    reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), 5)
    try:
        writer.write(request)
        await writer.drain()
        status, headers = await read_head(reader, 10)
        if status != 200:
            raise RemotePlayError(reason(headers.get("rp-application-reason"))[1])
        length = headers.get("content-length", "")
        body = await asyncio.wait_for(
            reader.readexactly(int(length)) if length.isdigit() else reader.read(64 * 1024), 5
        )
    finally:
        writer.close()
    fields = {}
    for line in cipher.decrypt(body).decode("utf-8", "replace").split("\r\n"):
        name, colon, value = line.partition(": ")
        if colon:
            fields[name] = value
    try:
        return Registration(regist_key=fields["PS4-RegistKey"], rp_key=fields["RP-Key"])
    except (KeyError, ValueError):
        raise RemotePlayError("the console paired but sent no usable keys") from None
