"""The UDP stream: handshake, keep-alive, video in, controller out."""

import asyncio
import logging
import secrets
import socket
import time
from collections import deque
from collections.abc import Callable

from . import messages, takion
from .crypto import KeyExchange, StreamCipher
from .errors import RemotePlayError
from .video import FrameAssembler

log = logging.getLogger(__name__)

STREAM_PORT = 9296
PROBE_PORT = 9297
MTU = 1454
MIN_MTU = 576
UDP_OVERHEAD = 28
LOCAL_TAG = 1
RETRY_EVERY = 0.5
HANDSHAKE_TIMEOUT = 5.0
CORRUPT_EVERY = 0.2
RECEIVE_BUFFER = 2 * 1024 * 1024
STREAM_VERSION = 9
PROBE_VERSION = 7


class Association(asyncio.DatagramProtocol):
    """INIT, COOKIE and BIG with retries, then acknowledged data both ways."""

    def __init__(self):
        self.transport: asyncio.DatagramTransport | None = None
        self.remote_tag = 0
        self.last_packet_at = asyncio.get_running_loop().time()
        self.tsn = 1
        self.cipher: StreamCipher | None = None
        self._waiting: dict[object, asyncio.Future] = {}

    @classmethod
    async def open(cls, host: str, port: int, *args):
        loop = asyncio.get_running_loop()
        _, self = await loop.create_datagram_endpoint(
            lambda: cls(*args), remote_addr=(host, port), family=socket.AF_INET
        )
        return self

    def connection_made(self, transport):
        self.transport = transport
        sock = transport.get_extra_info("socket")
        if sock is not None:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, RECEIVE_BUFFER)

    def error_received(self, exc):
        log.debug("stream socket: %s", exc)

    def datagram_received(self, data, addr):
        self.last_packet_at = asyncio.get_running_loop().time()
        try:
            if takion.media_type(data):
                self.on_media(data)
            else:
                self._on_control(takion.parse_control(data))
        except (takion.PacketError, messages.DecodeError) as error:
            log.debug("dropped packet: %s", error)

    def send(self, packet: bytes) -> None:
        if self.transport and not self.transport.is_closing():
            self.transport.sendto(packet)

    def send_data(self, data: bytes, channel: int, whole: bool = False) -> int:
        """`whole` counts the chunk header in the keystream position too."""
        self.tsn += 1
        payload = takion.data_payload(self.tsn, channel, data)
        advance = 0 if whole else len(data)
        self.send(takion.control(takion.DATA, payload, self.remote_tag, 1, self.cipher, advance))
        return self.tsn

    def _arrived(self, key: object, value) -> None:
        future = self._waiting.get(key)
        if future and not future.done():
            future.set_result(value)

    async def _request(self, packet: bytes, key: object, timeout: float | None = None):
        """Send, and send again until the answer `key` arrives: UDP loses packets."""
        future = self._waiting[key] = asyncio.get_running_loop().create_future()
        deadline = time.monotonic() + (timeout or HANDSHAKE_TIMEOUT)
        try:
            while time.monotonic() < deadline:
                self.send(packet)
                try:
                    return await asyncio.wait_for(asyncio.shield(future), RETRY_EVERY)
                except TimeoutError:
                    continue
        finally:
            del self._waiting[key]
        raise RemotePlayError("the console stopped answering during the stream handshake")

    async def handshake(self, big: bytes) -> dict[int, list]:
        """Returns the BANG payload, the console's answer to BIG."""
        ack = await self._request(takion.init(LOCAL_TAG, self.tsn), takion.INIT_ACK)
        self.remote_tag = ack.tag
        cookie = takion.control(takion.COOKIE, ack.data, self.remote_tag)
        await self._request(cookie, takion.COOKIE_ACK)
        payload = takion.data_payload(self.tsn, 1, big)
        return await self._request(
            takion.control(takion.DATA, payload, self.remote_tag, 1), messages.BANG
        )

    def _on_control(self, packet: takion.Control) -> None:
        if packet.chunk == takion.DATA_ACK:
            self._arrived(("ack", packet.tsn), True)
        elif packet.chunk == takion.DATA:
            self.send(
                takion.control(
                    takion.DATA_ACK,
                    takion.ack_payload(packet.tsn),
                    self.remote_tag,
                    0,
                    self.cipher,
                    takion.DATA_ACK_LENGTH,
                )
            )
            self._on_data(messages.decode(packet.data))
        else:
            self._arrived(packet.chunk, packet)

    def _on_data(self, message: dict[int, list]) -> None:
        kind = messages.first(message, messages.TYPE, 0)
        if kind == messages.BANG:
            bang = messages.sub(message, messages.BANG_PAYLOAD)
            # Synchronous: the encrypted packets that follow may already be in the socket.
            self.on_bang(bang)
            self._arrived(messages.BANG, bang)
        elif kind == messages.HEARTBEAT:
            self.send_data(messages.bare(messages.HEARTBEAT), 1)
        else:
            self.on_message(kind, message)

    def on_bang(self, bang: dict[int, list]) -> None:
        pass

    def on_message(self, kind: int, message: dict[int, list]) -> None:
        pass

    def on_media(self, packet: bytes) -> None:
        pass

    def close(self) -> None:
        if self.transport and not self.transport.is_closing():
            if self.remote_tag:
                self.send_data(messages.disconnect(), 1, whole=True)
            self.transport.close()


class Probe(Association):
    """Measures round trip and MTU on the test port, which the official client does before
    every stream. Failing is fine: the defaults suit a home network."""

    PINGS = 10

    def __init__(self):
        super().__init__()
        self._media_size = 0

    def on_media(self, packet: bytes) -> None:
        if takion.media_type(packet) == takion.AUDIO:
            self._arrived("echo", True)
        else:
            self._media_size = len(packet) + UDP_OVERHEAD

    def on_message(self, kind: int, message: dict[int, list]) -> None:
        if kind == messages.SENKUSHA:
            self._arrived("mtu", True)

    async def _command(self, command: int, field: int, payload: dict, key: object = None) -> None:
        body = messages.encode({1: command, field: messages.encode(payload)})
        message = messages.encode({1: messages.SENKUSHA, messages.SENKUSHA_PAYLOAD: body})
        self.tsn += 1
        packet = takion.control(
            takion.DATA, takion.data_payload(self.tsn, 8, message), self.remote_tag, 1
        )
        await self._request(packet, key or ("ack", self.tsn), 1.5)

    async def run(self, session_id: bytes) -> tuple[int, int]:
        """(mtu in bytes, round trip in ms)"""
        await self.handshake(messages.big(PROBE_VERSION, session_id))
        await self._command(messages.ECHO_COMMAND, 2, {1: 1})
        started = time.monotonic()
        for index in range(self.PINGS):
            ping = bytearray(548)
            ping[0] = takion.AUDIO
            ping[5:9] = (0x1F + index * 0x20).to_bytes(2) + b"\xfc\x00"
            ping[9] = 0xFF
            ping[22:26] = secrets.token_bytes(4)
            await self._request(bytes(ping), "echo", 1)
        rtt = (time.monotonic() - started) / self.PINGS
        await self._command(messages.ECHO_COMMAND, 2, {1: 0})
        await self._command(messages.MTU_COMMAND, 3, {1: 1, 2: MTU, 4: 1}, "mtu")
        mtu = self._media_size if MIN_MTU <= self._media_size <= MTU else MTU
        return mtu, max(1, round(rtt * 1000))


class Stream(Association):
    def __init__(self, on_frame_data: Callable[[bytes, bool], None], on_end: Callable[[str], None]):
        super().__init__()
        self._on_frame_data = on_frame_data
        self._on_end = on_end
        self._exchange = KeyExchange()
        self._video_header: bytes | None = None
        self._assembler = FrameAssembler(self._lost)
        self._last_corrupt = 0.0
        self._events: deque[bytes] = deque(maxlen=5)
        self._event_sequence = 0
        self._stick_sequence = 0
        self.lost_frames = 0

    async def start(self, session_id: bytes, encrypt_spec, mtu: int, rtt: int) -> None:
        exchange = self._exchange
        spec = takion.launch_spec(exchange.handshake_key, 1280, 720, 30, 10000, mtu, rtt)
        await self.handshake(
            messages.big(
                STREAM_VERSION,
                session_id,
                encrypt_spec(spec),
                bytes(4),
                exchange.public_key,
                exchange.signature,
            )
        )
        if self.cipher is None:
            raise RemotePlayError("the console refused the stream handshake")

    def on_bang(self, bang: dict[int, list]) -> None:
        accepted = messages.first(bang, 3, 0) and messages.first(bang, 4, 0)
        if self.cipher is None and accepted:
            self.cipher = self._exchange.stream_cipher(
                messages.first(bang, 8, b""), messages.first(bang, 9, b"")
            )

    def on_message(self, kind: int, message: dict[int, list]) -> None:
        if kind == messages.STREAM_INFO:
            if self._video_header is None:
                info = messages.sub(message, messages.STREAM_INFO_PAYLOAD)
                self._video_header = messages.first(messages.sub(info, 1), 3, b"")
            self.send_data(messages.bare(messages.STREAM_INFO_ACK), 9)
        elif kind == messages.DISCONNECT:
            payload = messages.sub(message, messages.DISCONNECT_PAYLOAD)
            text = messages.first(payload, 1, b"").decode("utf-8", "replace")
            self._on_end(text or "the console ended the session")

    def on_media(self, packet: bytes) -> None:
        if (
            self.cipher is None
            or self._video_header is None
            or takion.media_type(packet) != takion.VIDEO
        ):
            return
        frame = self._assembler.add(takion.parse_video(packet, self.cipher))
        if frame is not None:
            self._on_frame_data(self._video_header + frame, False)

    def _lost(self, start: int, end: int) -> None:
        self.lost_frames += (end - start) % 0x10000 + 1
        self._on_frame_data(b"", True)
        # Losses in between are covered by the session, which asks until a keyframe comes.
        if time.monotonic() - self._last_corrupt >= CORRUPT_EVERY:
            self.request_clean_frame(start, end)

    def request_clean_frame(self, start: int | None = None, end: int | None = None) -> None:
        """Without a range, everything since the last whole frame."""
        if start is None or end is None:
            start, end = self._assembler.missing()
        self._last_corrupt = time.monotonic()
        self.send_data(messages.corrupt_frame(start, end), 2)

    def button(self, name: str, pressed: bool) -> None:
        self._events.appendleft(takion.button_event(name, pressed))
        self.send(takion.feedback_events(self._event_sequence, list(self._events), self.cipher))
        self._event_sequence += 1

    def sticks(self, left: tuple[float, float], right: tuple[float, float]) -> None:
        self.send(takion.feedback_sticks(self._stick_sequence, left, right, self.cipher))
        self._stick_sequence += 1
