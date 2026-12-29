"""Packets of the UDP stream ("Takion", an SCTP look-alike)."""

import json
from base64 import b64encode
from dataclasses import dataclass
from struct import Struct
from struct import error as struct_error

from .crypto import StreamCipher

CONTROL, FEEDBACK_EVENT, VIDEO, AUDIO, FEEDBACK_STATE = 0, 1, 2, 3, 6
DATA, INIT, INIT_ACK, DATA_ACK, COOKIE, COOKIE_ACK = 0x00, 0x01, 0x02, 0x03, 0x0A, 0x0B

A_RWND = 0x19000
STREAMS = 0x64
# The console counts an ack as this many bytes of keystream.
DATA_ACK_LENGTH = 29

_HEADER = Struct("!BIIIBBH")  # type, tag, gmac, key position, chunk type, flag, length
_GMAC_OFFSET = 5
_INIT = Struct("!IIHHI")
_DATA = Struct("!IHxxx")
_ACK = Struct("!IIHH")
_FEEDBACK = Struct("!BHxII")  # type, sequence, key position, gmac
_STICKS = Struct("!hhhh")
_AV = Struct("!BHHIBII")  # flags|type, packet, frame, units, codec, unknown, key position

MOTION_IDLE = bytes.fromhex("a0ff7fff7fff7fff7f9999ff7ffef7ef1f")

BUTTONS = {
    name: 0x80 + index
    for index, name in enumerate(
        "UP DOWN LEFT RIGHT L1 R1 L2 R2 CROSS CIRCLE SQUARE TRIANGLE "
        "OPTIONS SHARE PS L3 R3 TOUCHPAD".split()
    )
}
# From OPTIONS on, pressed and released have different ids.
_SPLIT_IDS_FROM = 0x8C


class PacketError(ValueError):
    pass


@dataclass(frozen=True)
class Control:
    chunk: int
    payload: bytes

    @property
    def tag(self) -> int:
        return int.from_bytes(self.payload[:4])

    tsn = tag  # both live in the first word: the tag of an INIT_ACK, the TSN of the rest

    @property
    def data(self) -> bytes:
        return self.payload[16:] if self.chunk == INIT_ACK else self.payload[_DATA.size :]


def parse_control(packet: bytes) -> Control:
    if len(packet) < _HEADER.size:
        raise PacketError("short packet")
    _, _, _, _, chunk, _, _ = _HEADER.unpack_from(packet)
    payload = packet[_HEADER.size :]
    minimum = {INIT_ACK: 16, DATA_ACK: 4, DATA: _DATA.size}.get(chunk, 0)
    if len(payload) < minimum:
        raise PacketError(f"short chunk {chunk:#x}")
    return Control(chunk, payload)


def control(
    chunk: int,
    payload: bytes,
    tag: int = 0,
    flag: int = 0,
    cipher: StreamCipher | None = None,
    advance: int = 0,
) -> bytes:
    """Control packets are authenticated, never encrypted."""
    length = len(payload) + 4
    packet = _HEADER.pack(CONTROL, tag, 0, 0, chunk, flag, length) + payload
    if cipher is None:
        return packet
    gmac = int.from_bytes(cipher.local.gmac(packet, cipher.position))
    packet = _HEADER.pack(CONTROL, tag, gmac, cipher.position, chunk, flag, length) + payload
    cipher.advance(advance or len(payload))
    return packet


def init(tag: int, tsn: int) -> bytes:
    return control(INIT, _INIT.pack(tag, A_RWND, STREAMS, STREAMS, tsn))


def data_payload(tsn: int, channel: int, data: bytes) -> bytes:
    return _DATA.pack(tsn, channel) + data


def ack_payload(tsn: int) -> bytes:
    return _ACK.pack(tsn, A_RWND, 0, 0)


def _feedback(kind: int, sequence: int, payload: bytes, cipher: StreamCipher) -> bytes:
    position = cipher.position
    body = cipher.local.crypt(payload, position)
    unsigned = _FEEDBACK.pack(kind, sequence & 0xFFFF, position, 0) + body
    gmac = int.from_bytes(cipher.local.gmac(unsigned, position))
    cipher.advance(len(payload))
    return _FEEDBACK.pack(kind, sequence & 0xFFFF, position, gmac) + body


def button_event(button: str, pressed: bool) -> bytes:
    code = BUTTONS[button]
    if pressed and code >= _SPLIT_IDS_FROM:
        code += 0x20
    return bytes([0x80, code, 0xFF if pressed else 0x00])


def feedback_events(sequence: int, events: list[bytes], cipher: StreamCipher) -> bytes:
    """Newest event first; older ones are repeated in case a packet got lost."""
    return _feedback(FEEDBACK_EVENT, sequence, b"".join(events), cipher)


def _axis(value: float) -> int:
    return int(0x7FFF * max(-1.0, min(1.0, value)))


def feedback_sticks(
    sequence: int,
    left: tuple[float, float],
    right: tuple[float, float],
    cipher: StreamCipher,
) -> bytes:
    payload = MOTION_IDLE + _STICKS.pack(*(_axis(v) for v in (*left, *right)))
    return _feedback(FEEDBACK_STATE, sequence, payload, cipher)


def media_type(packet: bytes) -> int:
    """VIDEO, AUDIO, or 0 for a control packet."""
    kind = packet[0] & 0x0F if packet else 0
    return kind if kind in (VIDEO, AUDIO) else 0


@dataclass(frozen=True)
class VideoUnit:
    frame: int
    index: int
    sources: int  # data units of the frame; the ones after them are parity
    total: int
    data: bytes


def parse_video(packet: bytes, cipher: StreamCipher) -> VideoUnit:
    try:
        flags, _, frame, units, _, _, position = _AV.unpack_from(packet)
    except struct_error:
        raise PacketError("short video packet") from None
    offset = 24 if flags & 0x10 else 21
    if len(packet) <= offset:
        raise PacketError("empty video packet")
    total = ((units >> 10) & 0x7FF) + 1
    return VideoUnit(
        frame=frame,
        index=units >> 21,
        sources=total - (units & 0x3FF),
        total=total,
        data=cipher.remote.crypt_received(packet[offset:], position),
    )


def launch_spec(
    handshake_key: bytes, width: int, height: int, fps: int, bitrate: int, mtu: int, rtt: int
) -> bytes:
    spec = {
        "sessionId": "sessionId4321",
        "streamResolutions": [
            {"resolution": {"width": width, "height": height}, "maxFps": fps, "score": 10}
        ],
        "network": {
            "bwKbpsSent": bitrate,
            "bwLoss": 0.001,
            "mtu": mtu,
            "rtt": rtt,
            "ports": [53, 2053],
        },
        "slotId": 1,
        "appSpecification": {
            "minFps": 30,
            "minBandwidth": 0,
            "extTitleId": "ps3",
            "version": 1,
            "timeLimit": 1,
            "startTimeout": 100,
            "afkTimeout": 100,
            "afkTimeoutDisconnect": 100,
        },
        "konan": {"ps3AccessToken": "accessToken", "ps3RefreshToken": "refreshToken"},
        "requestGameSpecification": {
            "model": "bravia_tv",
            "platform": "android",
            "audioChannels": "5.1",
            "language": "sp",
            "acceptButton": "X",
            "connectedControllers": ["xinput", "ds3", "ds4"],
            "yuvCoefficient": "bt601",
            "videoEncoderProfile": "hw4.1",
            "audioEncoderProfile": "audio1",
        },
        "userProfile": {
            "onlineId": "psnId",
            "npId": "npId",
            "region": "US",
            "languagesUsed": ["en", "jp"],
        },
        "videoCodec": "avc",
        "dynamicRange": "SDR",
        "handshakeKey": b64encode(handshake_key).decode(),
    }
    text = json.dumps(spec, separators=(",", ":"))
    # The console's parser wants this exact precision.
    return text.replace('"bwLoss":0.001,', '"bwLoss":0.001000,').encode() + b"\0"
