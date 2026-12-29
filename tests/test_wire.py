"""Byte for byte against pyremoteplay 0.7.6, which is known to work with real consoles.
The vectors come from synthetic keys."""

import json
from pathlib import Path

import pytest

from ps4_console_mcp.remoteplay import messages, register, takion
from ps4_console_mcp.remoteplay.crypto import (
    ControlCipher,
    DirectionCipher,
    KeyExchange,
    StreamCipher,
)
from ps4_console_mcp.remoteplay.session import _control_cipher
from ps4_console_mcp.remoteplay.video import FrameAssembler, has_keyframe

VECTORS = json.loads(Path(__file__).with_name("pyremoteplay_vectors.json").read_text())
HANDSHAKE = bytes(range(16))
SECRET = bytes(range(32, 64))
KEY = bytes(range(100, 116))
NONCE = bytes(range(200, 216))


def test_control_cipher():
    client, console = ControlCipher(KEY, NONCE), ControlCipher(KEY, NONCE)
    for plain, encrypted in VECTORS["control"]:
        assert client.encrypt(bytes.fromhex(plain)).hex() == encrypted
        assert console.decrypt(bytes.fromhex(encrypted)).hex() == plain
    assert client.encrypt_at(bytes(40), 0).hex() == VECTORS["control_at_0"]


def test_session_keys():
    for nonce, rp_nonce, key in VECTORS["nonces"]:
        cipher = _control_cipher(bytes.fromhex(nonce), KEY)
        assert (cipher._nonce.hex(), cipher._key.hex()) == (rp_nonce, key)


def test_stream_keystream():
    cipher = DirectionCipher(DirectionCipher.REMOTE, HANDSHAKE, SECRET)
    for position, stream in VECTORS["keystream"]:
        assert cipher.crypt(bytes(37), position).hex() == stream


def test_gmac_across_key_refreshes():
    cipher = DirectionCipher(DirectionCipher.LOCAL, HANDSHAKE, SECRET)
    for position, tag in VECTORS["gmac"] + VECTORS["gmac"][::-1]:
        assert cipher.gmac(b"packet data", position).hex() == tag


def test_key_exchange_agrees_and_refuses_an_unsigned_key():
    client, console = KeyExchange(HANDSHAKE), KeyExchange(HANDSHAKE)
    ours = client.stream_cipher(console.public_key, console.signature)
    theirs = console.stream_cipher(client.public_key, client.signature)
    assert ours.local.crypt(b"hello", 7) == theirs.local.crypt(b"hello", 7) != b"hello"
    stranger = KeyExchange(b"x" * 16)
    assert client.stream_cipher(stranger.public_key, stranger.signature) is None


def test_packets():
    cipher = StreamCipher(HANDSHAKE, SECRET)
    events = [
        takion.button_event("PS", False),
        takion.button_event("PS", True),
        takion.button_event("UP", True),
    ]
    corrupt = messages.corrupt_frame(5, 9)
    data = takion.data_payload(4, 2, corrupt)
    packets = [
        takion.feedback_events(7, events, cipher),
        takion.feedback_sticks(8, (0.5, -1.0), (0.0, 0.25), cipher),
        takion.control(takion.DATA, data, 77, 1, cipher, len(corrupt)),
        takion.control(takion.DATA_ACK, takion.ack_payload(1001), 77, 0, cipher, 29),
    ]
    assert [packet.hex() for packet in packets] == VECTORS["packets"]
    assert cipher.position == VECTORS["position"]
    assert takion.init(1, 1).hex() == VECTORS["init"]


def test_messages():
    big = messages.big(9, b"sid", b"spec", bytes(4), b"pub", b"sig")
    assert big.hex() == VECTORS["big"]
    assert messages.disconnect().hex() == VECTORS["disconnect"]
    spec = takion.launch_spec(HANDSHAKE, 1280, 720, 30, 10000, 1454, 3)
    assert spec.decode() == VECTORS["launch_spec"]


def test_pairing_request():
    _, request = register._request(12345678, register.LOCAL_ACCOUNT_ID, NONCE)
    assert request.hex() == VECTORS["register"]


@pytest.mark.parametrize("data", [b"\x0a", b"\x0a\x05ab", b"\xff" * 12, b"\x0b", b"\x09abc"])
def test_malformed_messages(data):
    with pytest.raises(messages.DecodeError):
        messages.decode(data)


@pytest.mark.parametrize("packet", [b"", b"\0" * 16, b"\0" * 13 + b"\x02\0\0\0" + b"x" * 15])
def test_malformed_control_packets(packet):
    with pytest.raises(takion.PacketError):
        takion.parse_control(packet)


@pytest.mark.parametrize("size", [1, 17, 18, 21])
def test_malformed_video_packets(size):
    with pytest.raises(takion.PacketError):
        takion.parse_video(b"\x02" + bytes(size - 1), StreamCipher(HANDSHAKE, SECRET))


def unit(frame, index, sources=2, total=3):
    return takion.VideoUnit(frame, index, sources, total, b"\0\0" + bytes([frame % 256, index]))


def test_frames_with_units_out_of_order():
    lost = []
    frames = FrameAssembler(lambda start, end: lost.append((start, end)))
    assert frames.add(unit(1, 1)) is None
    assert frames.add(unit(1, 0)) == b"\1\0\1\1"
    assert frames.add(unit(1, 2)) is None  # parity
    assert frames.add(unit(1, 1)) is None  # duplicate
    assert not lost


def test_lost_frames_are_reported_across_the_counter_wrap():
    lost = []
    frames = FrameAssembler(lambda start, end: lost.append((start, end)))
    for index in (0, 1):
        frames.add(unit(65534, index))
    frames.add(unit(65535, 0))  # never completed
    frames.add(unit(0, 0))
    assert lost == [(65535, 65535)]
    assert frames.add(unit(65535, 1)) is None  # too late
    assert frames.add(unit(0, 1)) == b"\0\0\0\1"


def test_keyframe_detection():
    assert has_keyframe(b"\0\0\0\1\x67abc\0\0\1\x65data")
    assert not has_keyframe(b"\0\0\0\1\x67abc\0\0\1\x41data")
    assert not has_keyframe(b"\0\0\1")
