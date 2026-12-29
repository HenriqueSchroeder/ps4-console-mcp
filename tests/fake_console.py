"""A PS4 on localhost: pairing, session, probe and an encrypted H.264 stream.

The first implementation it was checked against was pyremoteplay 0.7.6, which is known to work
with real consoles; that is what makes it a fair judge of the client in this package.
"""

import asyncio
import secrets
from base64 import b64decode, b64encode
from fractions import Fraction
from struct import pack, unpack_from

import av
from PIL import Image, ImageDraw

from ps4_console_mcp.remoteplay import messages, register, session, takion
from ps4_console_mcp.remoteplay.crypto import (
    ControlCipher,
    KeyExchange,
    xor,
)
from ps4_console_mcp.remoteplay.keys import REG_KEY_0, REG_KEY_1

PIN = "12345678"
REGIST_KEY = "3031323334353637"
RP_KEY = "000102030405060708090a0b0c0d0e0f"
BUTTON_NAMES = {code: name for name, code in takion.BUTTONS.items()}
UNIT = 1200


class Encoder:
    def __init__(self):
        self.codec = av.CodecContext.create("libx264", "w")
        self.codec.width, self.codec.height = 1280, 720
        self.codec.pix_fmt = "yuv420p"
        self.codec.time_base = Fraction(1, 30)
        self.codec.options = {"preset": "ultrafast", "tune": "zerolatency", "g": "600"}
        self.pts = 0

    def encode(self, image: Image.Image, keyframe: bool) -> bytes:
        frame = av.VideoFrame.from_image(image)
        frame.pts, self.pts = self.pts, self.pts + 1
        frame.pict_type = av.video.frame.PictureType.I if keyframe else 0
        return b"".join(bytes(packet) for packet in self.codec.encode(frame))


class _Udp(asyncio.DatagramProtocol):
    def __init__(self, handler):
        self.handler = handler

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, addr):
        self.handler(self, data, addr)


class FakeConsole:
    def __init__(self, fps: int = 30):
        self.fps = fps
        self.pairing = True
        self.in_use = 0  # how many session requests to refuse as busy
        self.probe_answers = True
        self.mtu = 1400  # largest packet that gets through, IP and UDP headers included
        self.passcode = False
        self.login_state = 0  # not 0: the user was not signed in, and no session comes
        self.frozen = False  # a crash: nothing else is sent, and nothing is closed
        self.hang_up_on_probe = False
        self.start_position = 0
        self.mute_streams = 0  # how many sessions get no answer on the stream port
        self.drop_first = set()  # chunk types whose first packet is ignored
        self.drop_frames = set()  # frame numbers that lose one unit
        self.split_control = False
        self.standby = False
        self.heartbeats = 0
        self.pressed: list[str] = []
        self.sticks: list[tuple[int, ...]] = []
        self.corrupt: list[tuple[int, int]] = []
        self.disconnects = 0
        self.sessions = 0
        self.color = (0, 40, 160)
        self.port = self.stream_port = self.probe_port = 0
        self._tasks: list[asyncio.Task] = []
        self._closers = []
        self._control: asyncio.StreamWriter | None = None

    async def start(self, ports=(0, 0, 0), host="127.0.0.1"):
        """Pairing needs the same port number on TCP and UDP: a free one may take some tries."""
        for _ in range(20):
            try:
                return await self._start(ports, host)
            except OSError:
                self.stop()
                self._closers.clear()
        raise RuntimeError("no free port for the fake console")

    async def _start(self, ports, host):
        loop = asyncio.get_running_loop()
        server = await asyncio.start_server(self._tcp, host, ports[0])
        self.port = server.sockets[0].getsockname()[1]
        self._closers.append(server.close)
        for name, port, handler in (
            ("knock", self.port, self._on_knock),
            ("stream_port", ports[1], self._on_stream),
            ("probe_port", ports[2], self._on_probe),
        ):
            transport, _ = await loop.create_datagram_endpoint(
                lambda h=handler: _Udp(h), local_addr=(host, port)
            )
            setattr(self, name, transport.get_extra_info("sockname")[1])
            self._closers.append(transport.close)
        return self

    def stop(self):
        for task in self._tasks:
            task.cancel()
        for close in self._closers:
            close()
        if self._control:
            self._control.close()

    # Pairing

    def _on_knock(self, udp, data, addr):
        if self.pairing and data == b"SRC2":
            udp.transport.sendto(b"RES2" + bytes(8), addr)

    def _pair(self, body: bytes) -> bytes | None:
        proof = body[401:409] + body[199:207]
        nonce = bytes(((proof[i] - 41 - i) % 256) ^ REG_KEY_1[i * 32 + 8] for i in range(16))
        pin = bytes(12) + int(PIN).to_bytes(4)
        key = bytes(REG_KEY_0[i * 32 + 1] ^ pin[i] for i in range(16))
        cipher = ControlCipher(key, nonce)
        text = cipher.decrypt(body[480:])
        if register.CLIENT_TYPE.encode() not in text:
            return None
        answer = f"PS4-RegistKey: {REGIST_KEY}\r\nRP-KeyType: 2\r\nRP-Key: {RP_KEY}\r\n"
        return cipher.encrypt(answer.encode())

    # Session over TCP

    async def _tcp(self, reader, writer):
        try:
            head = await reader.readuntil(b"\r\n\r\n")
        except asyncio.IncompleteReadError:
            writer.close()
            return
        text = head.decode()
        headers = {
            k.lower(): v.strip()
            for k, _, v in (line.partition(":") for line in text.split("\r\n")[1:])
        }

        def answer(status: str, extra: str = "", body: bytes = b""):
            writer.write(
                f"HTTP/1.1 {status}\r\n{extra}Content-Length: {len(body)}\r\n\r\n".encode() + body
            )

        if register.PATH in text:
            body = self._pair(await reader.readexactly(int(headers["content-length"])))
            if body:
                answer("200 OK", body=body)
            else:
                answer("403 Forbidden", "RP-Application-Reason: 80108b09\r\n")
            await writer.drain()
            writer.close()
        elif "/sess/init" in text:
            if self.in_use:
                self.in_use -= 1
                answer("403 Forbidden", "RP-Application-Reason: 80108b10\r\n")
            elif headers["rp-registkey"] != REGIST_KEY:
                answer("403 Forbidden", "RP-Application-Reason: 80108b02\r\n")
            else:
                self.nonce = secrets.token_bytes(16)
                answer("200 OK", f"RP-Nonce: {b64encode(self.nonce).decode()}\r\n")
            await writer.drain()
            writer.close()
        elif "/sess/ctrl" in text:
            await self._serve_control(reader, writer, headers, answer)

    async def _serve_control(self, reader, writer, headers, answer):
        # The console decrypts what the client encrypts and vice versa: one cipher serves,
        # each direction with its own counter.
        cipher = self.cipher = session._control_cipher(self.nonce, bytes.fromhex(RP_KEY))
        if cipher.decrypt(b64decode(headers["rp-auth"])) != bytes.fromhex(REGIST_KEY) + bytes(8):
            answer("403 Forbidden", "RP-Application-Reason: 80108bff\r\n")
            writer.close()
            return
        assert cipher.decrypt(b64decode(headers["rp-did"])).startswith(session.DEVICE_ID_PREFIX)
        assert cipher.decrypt(b64decode(headers["rp-ostype"])).startswith(b"Win10")
        server_type = b64encode(cipher.encrypt(bytes([1]) + bytes(15))).decode()
        self._control = writer
        self.sessions += 1
        self.session_id = secrets.token_hex(24).encode()
        writer.write(f"HTTP/1.1 200 OK\r\nRP-Server-Type: {server_type}\r\n\r\n".encode())
        await writer.drain()
        if self.passcode:
            self._message(session.LOGIN_PIN_REQUEST)
        else:
            await asyncio.sleep(0.02)
            self._message(session.LOGIN, bytes([self.login_state]))
            if self.login_state:
                return
            packed = self._pack(session.SESSION_ID, b"\x4a\x30" + self.session_id)
            if self.split_control:
                # TCP keeps no message boundaries: two messages glued, cut in odd places.
                packed = self._pack(session.HEARTBEAT_REQUEST) + packed
                for start in range(0, len(packed), 5):
                    writer.write(packed[start : start + 5])
                    await writer.drain()
                    await asyncio.sleep(0.002)
            else:
                writer.write(packed)
        try:
            while True:
                size, kind = session._MESSAGE.unpack(await reader.readexactly(8))
                await reader.readexactly(size)
                if kind == session.HEARTBEAT_RESPONSE:
                    self.heartbeats += 1
                elif kind == session.STANDBY:
                    self.standby = True
                    writer.close()
                    return
        except (asyncio.IncompleteReadError, OSError):
            writer.close()

    def _pack(self, kind: int, payload: bytes = b"") -> bytes:
        body = self.cipher.encrypt(payload) if payload else b""
        return session._MESSAGE.pack(len(body), kind) + body

    def _message(self, kind: int, payload: bytes = b""):
        self._control.write(self._pack(kind, payload))

    def ping(self):
        self._message(session.HEARTBEAT_REQUEST)

    def hang_up(self):
        self._control.close()

    # Streams over UDP

    def _accept(self, udp, data, addr) -> takion.Control | None:
        """Handshake answers common to both ports; returns DATA packets."""
        packet = takion.parse_control(data)
        if packet.chunk in self.drop_first:
            self.drop_first.discard(packet.chunk)
            return None
        send = udp.transport.sendto
        if packet.chunk == takion.INIT:
            udp.tag, udp.tsn, udp.cipher = packet.tag, 1000, None
            payload = pack("!IIHHI", 77, takion.A_RWND, 100, 100, 1000) + b"cookie" * 5
            send(takion.control(takion.INIT_ACK, payload, udp.tag), addr)
        elif packet.chunk == takion.COOKIE:
            assert packet.payload == b"cookie" * 5
            send(takion.control(takion.COOKIE_ACK, b"", udp.tag), addr)
        elif packet.chunk == takion.DATA:
            send(takion.control(takion.DATA_ACK, takion.ack_payload(packet.tsn), udp.tag), addr)
            return packet
        return None

    def _send_data(self, udp, addr, channel: int, message: bytes):
        udp.tsn += 1
        payload = takion.data_payload(udp.tsn, channel, message)
        udp.transport.sendto(takion.control(takion.DATA, payload, udp.tag, 1), addr)

    def _bang(self, public=b"", signature=b"") -> bytes:
        bang = {1: 9, 2: 0, 3: 1, 4: 1, 5: self.session_id}
        if public:
            bang |= {8: public, 9: signature}
        return messages.encode({1: messages.BANG, messages.BANG_PAYLOAD: messages.encode(bang)})

    def _on_probe(self, udp, data, addr):
        if self.hang_up_on_probe:
            self.hang_up()
        if not self.probe_answers:
            return
        if takion.media_type(data):
            udp.transport.sendto(data, addr)
            return
        packet = self._accept(udp, data, addr)
        if packet is None:
            return
        message = messages.decode(packet.data)
        kind = messages.first(message, 1, 0)
        if kind == messages.BIG:
            self._send_data(udp, addr, 1, self._bang())
        elif kind == messages.SENKUSHA:
            command = messages.sub(message, messages.SENKUSHA_PAYLOAD)
            if messages.first(command, 1, 0) == messages.MTU_COMMAND:
                size = messages.first(messages.sub(command, 3), 2, 0)
                udp.transport.sendto(bytes([takion.VIDEO]) + bytes(self.mtu - 29), addr)
                echo = messages.encode({1: 1, 3: messages.encode({1: 1, 2: size, 3: size})})
                self._send_data(
                    udp,
                    addr,
                    8,
                    messages.encode({1: messages.SENKUSHA, messages.SENKUSHA_PAYLOAD: echo}),
                )

    def _on_stream(self, udp, data, addr):
        if self.sessions <= self.mute_streams:
            return
        kind = data[0] & 0x0F
        if kind in (takion.FEEDBACK_EVENT, takion.FEEDBACK_STATE):
            self._on_feedback(udp, kind, data)
            return
        packet = self._accept(udp, data, addr)
        if packet is None:
            return
        message = messages.decode(packet.data)
        kind = messages.first(message, 1, 0)
        if kind == messages.BIG:
            self._start_stream(udp, addr, messages.sub(message, messages.BIG_PAYLOAD))
        elif kind == messages.CORRUPT_FRAME:
            payload = messages.sub(message, messages.CORRUPT_PAYLOAD)
            self.corrupt.append((payload[1][0], payload[2][0]))
            udp.keyframe = True
        elif kind == messages.DISCONNECT:
            self.disconnects += 1

    def _start_stream(self, udp, addr, big):
        import json

        assert big[2][0] == self.session_id
        spec = b64decode(big[3][0])
        spec = xor(self.cipher.encrypt_at(bytes(len(spec)), 0), spec)
        assert spec.endswith(b"\0")
        self.spec = json.loads(spec[:-1])
        handshake = b64decode(self.spec["handshakeKey"])
        exchange = KeyExchange(handshake_key=handshake)
        cipher = exchange.stream_cipher(big[5][0], big[6][0])
        assert cipher, "client key not signed"
        udp.inbound, udp.outbound = cipher.local, cipher.remote
        udp.keyframe = True
        self._send_data(udp, addr, 1, self._bang(exchange.public_key, exchange.signature))
        encoder = Encoder()
        head = encoder.encode(self.picture(), True)
        header = head[: head.index(b"\0\0\1\x65")].rstrip(b"\0")
        resolution = messages.encode({1: 1280, 2: 720, 3: header})
        audio = b"\x02\x10" + pack("!III", 48000, 480, 1)
        info = messages.encode({1: resolution, 2: audio})
        self._send_data(
            udp,
            addr,
            9,
            messages.encode({1: messages.STREAM_INFO, messages.STREAM_INFO_PAYLOAD: info}),
        )
        self._tasks.append(asyncio.create_task(self._video(udp, addr, encoder)))

    def picture(self) -> Image.Image:
        image = Image.new("RGB", (1280, 720), self.color)
        ImageDraw.Draw(image).text((60, 60), f"pressed: {self.pressed[-6:]}", "white")
        return image

    async def _video(self, udp, addr, encoder):
        position = self.start_position
        number = packet_index = 0
        while not udp.transport.is_closing():
            if self.frozen:
                await asyncio.sleep(0.05)
                continue
            number = (number + 1) % 0x10000
            data = encoder.encode(self.picture(), udp.keyframe)
            udp.keyframe = False
            units = [data[i : i + UNIT] for i in range(0, len(data), UNIT)]
            for index, unit in enumerate(units):
                body = udp.outbound.crypt(b"\0\0" + unit, position)
                low = position % 2**32
                word = index << 21 | (len(units) - 1) << 10
                head = pack(
                    "!BHHIBII",
                    takion.VIDEO,
                    packet_index % 0x10000,
                    number,
                    word,
                    6,
                    0,
                    low,
                )
                packet_index += 1
                position += -(-len(body) // 16) * 16
                self.position = position
                if number in self.drop_frames and index == 0:
                    continue
                udp.transport.sendto(head + bytes(3) + body, addr)
            await asyncio.sleep(1 / self.fps)

    def _on_feedback(self, udp, kind, data):
        _, _, position, gmac = unpack_from("!BHxII", data)
        unsigned = data[:8] + bytes(4) + data[12:]
        assert udp.inbound.gmac(unsigned, position) == gmac.to_bytes(4), "bad gmac"
        payload = udp.inbound.crypt(data[12:], position)
        if kind == takion.FEEDBACK_STATE:
            self.sticks.append(unpack_from("!hhhh", payload, 17))
            return
        _, code, state = payload[:3]
        name = BUTTON_NAMES[code - 0x20 if code >= 0xAC else code]
        self.pressed.append(name if state else f"-{name}")
        if state:
            r, g, b = self.color
            self.color = ((r + 60) % 256, g, b)
