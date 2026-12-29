"""One Remote Play session: control channel (TCP), stream (UDP) and the decoded screen."""

import asyncio
import logging
import secrets
import socket
from base64 import b64decode, b64encode
from struct import Struct

from .crypto import ControlCipher, xor
from .errors import LASTING, Refused, RemotePlayError, reason
from .http import RP_PORT, RP_VERSION, USER_AGENT, build_get, read_head
from .keys import SESSION_KEY_0, SESSION_KEY_1
from .register import Registration
from .stream import MTU, PROBE_PORT, STREAM_PORT, Probe, Stream
from .video import Decoder, Frame, has_keyframe

log = logging.getLogger(__name__)

_MESSAGE = Struct("!IHxx")
MAX_MESSAGE = 1 << 20
LOGIN_PIN_REQUEST, LOGIN, SESSION_ID = 0x04, 0x05, 0x33
HEARTBEAT_REQUEST, HEARTBEAT_RESPONSE, STANDBY = 0xFE, 0x1FE, 0x50

DEVICE_ID_PREFIX = bytes.fromhex("00180000000700400080")
PROBE_TIMEOUT = 3.0
SESSION_ID_TIMEOUT = 10.0
LOGIN_FAILED_GRACE = 3.0
# Video never pauses, not even on a still screen: silence means the console crashed, lost power
# or left the network, and none of those closes the TCP connection.
SILENCE_TIMEOUT = 6.0
CLEAN_FRAME_EVERY = 0.5
CLEAN_FRAME_TRIES = 10


def _control_cipher(nonce: bytes, rp_key: bytes) -> ControlCipher:
    table_0 = SESSION_KEY_0[(nonce[0] >> 3) * 112 :]
    table_1 = SESSION_KEY_1[(nonce[7] >> 3) * 112 :]
    rp_nonce = bytes(((nonce[i] + 54 + i) ^ table_0[i]) % 256 for i in range(16))
    key = bytes((((table_1[i] ^ rp_key[i]) + 33 + i) ^ nonce[i]) % 256 for i in range(16))
    return ControlCipher(key, rp_nonce)


class Session:
    def __init__(
        self,
        host: str,
        registration: Registration,
        port: int = RP_PORT,
        stream_port: int = STREAM_PORT,
        probe_port: int = PROBE_PORT,
    ):
        self.host = host
        self._registration = registration
        self._ports = (port, stream_port, probe_port)
        self._loop = asyncio.get_running_loop()
        self._cipher: ControlCipher | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._reading: asyncio.Task | None = None
        self._session_id: asyncio.Future[bytes] = self._loop.create_future()
        self._new_frame = asyncio.Event()
        self._decoder: Decoder | None = None
        self._stream: Stream | None = None
        self._dirty = True  # until a keyframe comes, at the start and after every loss
        self._watching: asyncio.Task | None = None
        self._login = 0
        self.closed = asyncio.Event()
        self.end_reason = ""

    @property
    def ready(self) -> bool:
        return (
            self._stream is not None
            and self._stream.cipher is not None
            and not self.closed.is_set()
        )

    @property
    def stream(self) -> Stream:
        if not self.ready:
            raise RemotePlayError(self.end_reason or "the Remote Play session is closed")
        return self._stream

    @property
    def frame(self) -> Frame | None:
        return self._decoder.latest if self._decoder else None

    @property
    def degraded(self) -> bool:
        return self._dirty

    async def open(self) -> None:
        try:
            await self._open()
        except BaseException:
            self.close("the session could not be opened")
            raise

    async def _open(self) -> None:
        port, stream_port, probe_port = self._ports
        nonce = await self._authorize(port)
        reader = await self._authenticate(port, nonce)
        self._reading = asyncio.create_task(self._read_control(reader))
        try:
            session_id = await self._wait_session_id()
        except TimeoutError:
            if self._login:
                raise Refused(
                    f"the console did not sign the user in (state {self._login}). With an offline "
                    "account, load GoldHEN; with a PSN account, sign in on the console"
                ) from None
            raise RemotePlayError("the console did not start the session") from None
        mtu, rtt = await self._probe(probe_port, session_id)
        self._still_open()
        stream = await Stream.open(self.host, stream_port, self._frame_data, self.close)
        if self.closed.is_set():
            stream.close()
        self._still_open()
        self._stream = stream
        self._decoder = Decoder(self._decoded)
        await stream.start(session_id, self._encrypt_spec, mtu, rtt)
        self._still_open()
        self._watching = asyncio.create_task(self._watch(stream))

    async def _wait_session_id(self) -> bytes:
        deadline = self._loop.time() + SESSION_ID_TIMEOUT
        while True:
            # A failed login is final in practice, but the console says so in passing and keeps
            # the connection: leave it a moment to prove otherwise.
            limit = LOGIN_FAILED_GRACE if self._login else 0.25
            wait = min(limit, deadline - self._loop.time())
            try:
                return await asyncio.wait_for(asyncio.shield(self._session_id), max(wait, 0))
            except TimeoutError:
                if limit == LOGIN_FAILED_GRACE or self._loop.time() >= deadline:
                    raise

    def _still_open(self) -> None:
        """The control channel may end the session while `open` waits for something else."""
        if self.closed.is_set():
            raise RemotePlayError(self.end_reason)

    async def _watch(self, stream: Stream) -> None:
        tries = 0
        while not self.closed.is_set():
            await asyncio.sleep(CLEAN_FRAME_EVERY)
            if self._loop.time() - stream.last_packet_at > SILENCE_TIMEOUT:
                self.close("the console went silent: it crashed, turned off or left the network")
            elif not self._dirty:
                tries = 0
            elif tries < CLEAN_FRAME_TRIES:
                tries += 1
                stream.request_clean_frame()
            else:
                self._dirty = False  # it recovered without a keyframe, or never will

    async def _connect(self, port: int, path: str, headers: dict[str, str]):
        reader, writer = await asyncio.wait_for(asyncio.open_connection(self.host, port), 5)
        writer.get_extra_info("socket").setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        head = {"Host": f"{self.host}:{port}", "User-Agent": USER_AGENT, **headers}
        writer.write(build_get(path, head))
        try:
            await writer.drain()
            status, answer = await read_head(reader, 5)
        except BaseException:
            writer.close()
            raise
        return reader, writer, status, answer

    async def _authorize(self, port: int) -> bytes:
        _, writer, status, headers = await self._connect(
            port,
            "/sie/ps4/rp/sess/init",
            {
                "Connection": "close",
                "Content-Length": "0",
                "RP-Registkey": self._registration.regist_key,
                "Rp-Version": RP_VERSION,
            },
        )
        writer.close()
        self._check(status, headers)
        try:
            nonce = b64decode(headers.get("rp-nonce", ""), validate=True)
        except ValueError:
            nonce = b""
        if len(nonce) != 16:
            raise RemotePlayError("the console sent no session nonce")
        return nonce

    @staticmethod
    def _check(status: int, headers: dict[str, str]) -> None:
        if status == 200:
            return
        code, text = reason(headers.get("rp-application-reason"))
        kind = Refused if code in LASTING else RemotePlayError
        raise kind(f"the console refused the session: {text}")

    async def _authenticate(self, port: int, nonce: bytes) -> asyncio.StreamReader:
        self._cipher = _control_cipher(nonce, bytes.fromhex(self._registration.rp_key))
        device_id = DEVICE_ID_PREFIX + secrets.token_bytes(16) + bytes(6)
        # Encrypted in this order: each one uses the next message counter.
        auth, did, os_type, bitrate = (
            b64encode(self._cipher.encrypt(value)).decode()
            for value in (
                bytes.fromhex(self._registration.regist_key) + bytes(8),
                device_id,
                b"Win10.0.0".ljust(10, b"\0"),
                bytes(4),
            )
        )
        reader, self._writer, status, headers = await self._connect(
            port,
            "/sie/ps4/rp/sess/ctrl",
            {
                "Connection": "keep-alive",
                "Content-Length": "0",
                "RP-Auth": auth,
                "RP-Version": RP_VERSION,
                "RP-Did": did,
                "RP-ControllerType": "3",
                "RP-ClientType": "11",
                "RP-OSType": os_type,
                "RP-ConPath": "1",
                "RP-StartBitrate": bitrate,
            },
        )
        self._check(status, headers)
        if "rp-server-type" not in headers:
            raise Refused("the console refused these keys: pair again")
        # Not used, but it takes the first counter of the console's direction.
        self._cipher.decrypt(b64decode(headers["rp-server-type"]))
        return reader

    async def _read_control(self, reader: asyncio.StreamReader) -> None:
        end = RemotePlayError("the console closed the session")
        try:
            while True:
                size, kind = _MESSAGE.unpack(await reader.readexactly(_MESSAGE.size))
                if size > MAX_MESSAGE:
                    raise RemotePlayError("oversized control message")
                payload = self._cipher.decrypt(await reader.readexactly(size)) if size else b""
                self._on_control(kind, payload)
        except RemotePlayError as error:
            end = error
        except (OSError, asyncio.IncompleteReadError):
            pass
        self.close(str(end), end)

    def _on_control(self, kind: int, payload: bytes) -> None:
        if kind == HEARTBEAT_REQUEST:
            self._send_control(HEARTBEAT_RESPONSE)
        elif kind == SESSION_ID and not self._session_id.done():
            raw = payload[2:]
            try:
                raw.decode()
            except UnicodeDecodeError:
                raw = raw.decode("latin-1").encode()
            self._session_id.set_result(raw)
        elif kind == LOGIN and payload:
            self._login = payload[0]  # 0 is success
        elif kind == LOGIN_PIN_REQUEST:
            raise Refused(
                "this PS4 user has a login passcode: remove it, or pair with another user"
            )

    def _send_control(self, kind: int) -> None:
        if self._writer and not self._writer.is_closing():
            self._writer.write(_MESSAGE.pack(0, kind))

    async def _probe(self, port: int, session_id: bytes) -> tuple[int, int]:
        probe = await Probe.open(self.host, port)
        try:
            return await asyncio.wait_for(probe.run(session_id), PROBE_TIMEOUT)
        except (TimeoutError, RemotePlayError):
            log.info("network probe got no answer, using the defaults")
            return MTU, 1
        finally:
            probe.close()

    def _encrypt_spec(self, spec: bytes) -> bytes:
        return b64encode(xor(self._cipher.encrypt_at(bytes(len(spec)), 0), spec))

    def _frame_data(self, data: bytes, lost: bool) -> None:
        if lost:
            self._dirty = True
            return
        if self._dirty and has_keyframe(data):
            self._dirty = False
        if not self._decoder.feed(data):
            self._dirty = True

    def _decoded(self, _frame: Frame) -> None:  # decoder thread
        try:
            self._loop.call_soon_threadsafe(self._new_frame.set)
        except RuntimeError:
            pass  # the loop is gone, and so is the session

    async def next_frame(self, timeout: float) -> Frame:
        """A picture that arrives after this call."""
        seen = self.frame.number if self.frame else 0
        deadline = self._loop.time() + timeout
        while not (self.frame and self.frame.number > seen):
            if self.closed.is_set():
                raise RemotePlayError(self.end_reason)
            self._new_frame.clear()
            try:
                await asyncio.wait_for(
                    self._new_frame.wait(), max(0.0, deadline - self._loop.time())
                )
            except TimeoutError:
                raise RemotePlayError(f"no video from the console in {timeout:g} s") from None
        return self.frame

    async def standby(self, timeout: float = 10.0) -> bool:
        """Rest mode. True once the console hangs up, which is how it confirms."""
        if not self.ready:
            raise RemotePlayError("the Remote Play session is closed")
        self._send_control(STANDBY)
        try:
            await asyncio.wait_for(self.closed.wait(), timeout)
        except TimeoutError:
            return False
        return True

    def close(self, why: str = "closed", error: RemotePlayError | None = None) -> None:
        if self.closed.is_set():
            return
        self.end_reason = why
        self.closed.set()
        self._new_frame.set()
        if self._stream:
            self._stream.close()
        if self._decoder:
            self._decoder.close()
        if self._writer:
            self._writer.close()
        for task in (self._reading, self._watching):
            if task and task is not asyncio.current_task():
                task.cancel()
        if not self._session_id.done():
            self._session_id.set_exception(error or RemotePlayError(why))
            self._session_id.exception()  # open() may already be gone
