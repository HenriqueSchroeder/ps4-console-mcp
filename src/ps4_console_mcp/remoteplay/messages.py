"""The few protobuf messages of the stream, on a minimal wire-format codec.

Field numbers come from takion.proto (Chiaki). A message is a plain dict of field number to
value, or to a list when the field repeats; only varint and length-delimited fields are used.
"""

BIG, BANG, HEARTBEAT, CORRUPT_FRAME, DISCONNECT = 0, 1, 3, 5, 8
SENKUSHA, STREAM_INFO, STREAM_INFO_ACK = 12, 13, 14

TYPE = 1
BIG_PAYLOAD, BANG_PAYLOAD, CORRUPT_PAYLOAD, DISCONNECT_PAYLOAD = 2, 3, 6, 10
SENKUSHA_PAYLOAD, STREAM_INFO_PAYLOAD = 14, 15

ECHO_COMMAND, MTU_COMMAND = 0, 1


class DecodeError(ValueError):
    pass


def _varint(value: int) -> bytes:
    out = bytearray()
    while value > 0x7F:
        out.append(value & 0x7F | 0x80)
        value >>= 7
    out.append(value)
    return bytes(out)


def _read_varint(data: bytes, pos: int) -> tuple[int, int]:
    value = shift = 0
    while True:
        if pos >= len(data) or shift > 63:
            raise DecodeError("truncated varint")
        byte = data[pos]
        pos += 1
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return value, pos
        shift += 7


def encode(fields: dict[int, int | bytes]) -> bytes:
    out = bytearray()
    for number, value in fields.items():
        if isinstance(value, int):
            out += _varint(number << 3) + _varint(value)
        else:
            out += _varint(number << 3 | 2) + _varint(len(value)) + value
    return bytes(out)


def decode(data: bytes) -> dict[int, list]:
    fields: dict[int, list] = {}
    pos = 0
    while pos < len(data):
        tag, pos = _read_varint(data, pos)
        wire = tag & 7
        if wire == 0:
            value, pos = _read_varint(data, pos)
        elif wire in (1, 2, 5):
            size = {1: 8, 5: 4}.get(wire)
            if size is None:
                size, pos = _read_varint(data, pos)
            if pos + size > len(data):
                raise DecodeError("truncated field")
            value = data[pos : pos + size]
            pos += size
        else:
            raise DecodeError(f"unknown wire type {wire}")
        fields.setdefault(tag >> 3, []).append(value)
    return fields


def sub(fields: dict[int, list], number: int) -> dict[int, list]:
    value = fields.get(number, [b""])[0]
    if not isinstance(value, bytes):
        raise DecodeError(f"field {number} is not a message")
    return decode(value)


def first(fields: dict[int, list], number: int, default):
    value = fields.get(number, [default])[0]
    if type(value) is not type(default):
        raise DecodeError(f"field {number} has the wrong type")
    return value


def big(
    client_version: int,
    session_id: bytes,
    launch_spec: bytes = b"",
    encrypted_key: bytes = b"",
    public_key: bytes = b"",
    signature: bytes = b"",
) -> bytes:
    payload = {1: client_version, 2: session_id, 3: launch_spec, 4: encrypted_key}
    if public_key:
        payload |= {5: public_key, 6: signature}
    return encode({TYPE: BIG, BIG_PAYLOAD: encode(payload)})


def corrupt_frame(start: int, end: int) -> bytes:
    return encode({TYPE: CORRUPT_FRAME, CORRUPT_PAYLOAD: encode({1: start, 2: end})})


def disconnect() -> bytes:
    return encode({TYPE: DISCONNECT, DISCONNECT_PAYLOAD: encode({1: b"Client Disconnecting"})})


def bare(kind: int) -> bytes:
    return encode({TYPE: kind})
