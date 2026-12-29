"""Ciphers of the PS4 Remote Play protocol.

Two layers: `ControlCipher` for the TCP control channel (AES-128-CFB with a per-message
IV) and `StreamCipher` for the UDP stream (AES keystream addressed by position, plus a
4-byte GMAC per packet).
"""

import hmac
import secrets
from hashlib import sha256

from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from .keys import HMAC_KEY

BLOCK = 16
GMAC_REFRESH_IV = 44910
GMAC_REFRESH_KEY_POS = 45000


def xor(a: bytes, b: bytes) -> bytes:
    return (int.from_bytes(a) ^ int.from_bytes(b)).to_bytes(len(a))


def _aes_ecb(key: bytes, data: bytes) -> bytes:
    # Building block only: every use encrypts unique counter or feedback blocks.
    encryptor = Cipher(algorithms.AES(key), modes.ECB()).encryptor()  # noqa: S305
    return encryptor.update(data) + encryptor.finalize()


def _pad(data: bytes) -> bytes:
    return data.ljust(-(-len(data) // BLOCK) * BLOCK, b"\0")


class ControlCipher:
    """Each direction counts its own messages; the counter picks the IV of the next one."""

    def __init__(self, key: bytes, nonce: bytes):
        self._key = key
        self._nonce = nonce
        self._sent = 0
        self._received = 0

    def _iv(self, counter: int) -> bytes:
        return hmac.digest(HMAC_KEY, self._nonce + counter.to_bytes(8), "sha256")[:BLOCK]

    def _cfb(self, data: bytes, counter: int, decrypt: bool) -> bytes:
        feedback = self._iv(counter)
        out = bytearray()
        for start in range(0, len(data), BLOCK):
            chunk = data[start : start + BLOCK]
            result = xor(chunk, _aes_ecb(self._key, feedback)[: len(chunk)])
            feedback = _pad(chunk if decrypt else result)
            out += result
        return bytes(out)

    def encrypt_at(self, data: bytes, counter: int) -> bytes:
        return self._cfb(data, counter, decrypt=False)

    def encrypt(self, data: bytes) -> bytes:
        out = self.encrypt_at(data, self._sent)
        self._sent += 1
        return out

    def decrypt(self, data: bytes) -> bytes:
        out = self._cfb(data, self._received, decrypt=True)
        self._received += 1
        return out


def _add_to_iv(iv: bytes, counter: int) -> bytes:
    value = (int.from_bytes(iv, "little") + counter) % (1 << 128)
    return value.to_bytes(BLOCK, "little")


def _gmac_key(index: int, key: bytes, iv: bytes) -> bytes:
    digest = sha256(key + _add_to_iv(iv, index * GMAC_REFRESH_IV)).digest()
    return xor(digest[:BLOCK], digest[BLOCK:])


class DirectionCipher:
    """One direction of the stream. Position based, so packets decrypt in any order."""

    LOCAL = 2
    REMOTE = 3

    def __init__(self, direction: int, handshake_key: bytes, secret: bytes):
        seed = bytes([1, direction, 0]) + handshake_key + bytes([1, 0])
        digest = hmac.digest(secret, seed, "sha256")
        self._key, self._iv = digest[:BLOCK], digest[BLOCK:]
        self._gmac_base = _gmac_key(0, self._key, self._iv)
        self._gmac_cached = (0, self._gmac_base)
        self._last_position = 0

    def crypt(self, data: bytes, position: int) -> bytes:
        """Encrypt or decrypt (same operation) `data` found at `position` of the stream."""
        first, skip = divmod(position, BLOCK)
        blocks = -(-(skip + len(data)) // BLOCK)
        counter = int.from_bytes(self._iv, "little") + first + 1
        mask = (1 << 128) - 1
        ivs = b"".join(((counter + i) & mask).to_bytes(BLOCK, "little") for i in range(blocks))
        return xor(data, _aes_ecb(self._key, ivs)[skip : skip + len(data)])

    def crypt_received(self, data: bytes, low: int) -> bytes:
        """Packets carry the low 32 bits of the position, which wrap after 4 GiB of video."""
        delta = (low - self._last_position + (1 << 31)) % (1 << 32) - (1 << 31)
        position = max(self._last_position + delta, low)
        self._last_position = max(self._last_position, position)
        return self.crypt(data, position)

    def gmac(self, packet: bytes, position: int) -> bytes:
        index = max(position - 1, 0) // GMAC_REFRESH_KEY_POS
        if index != self._gmac_cached[0]:
            key = _gmac_key(index, self._gmac_base, self._iv) if index else self._gmac_base
            self._gmac_cached = (index, key)
        nonce = _add_to_iv(self._iv, position // BLOCK)
        return AESGCM(self._gmac_cached[1]).encrypt(nonce, b"", packet)[:4]


class StreamCipher:
    def __init__(self, handshake_key: bytes, secret: bytes):
        self.local = DirectionCipher(DirectionCipher.LOCAL, handshake_key, secret)
        self.remote = DirectionCipher(DirectionCipher.REMOTE, handshake_key, secret)
        self.position = 0

    def advance(self, length: int) -> None:
        self.position += length


class KeyExchange:
    """Ephemeral ECDH on secp256k1; both public keys are signed with the handshake key,
    which reaches the console inside the launch spec."""

    def __init__(self, handshake_key: bytes | None = None, private_value: int | None = None):
        self.handshake_key = handshake_key or secrets.token_bytes(16)
        curve = ec.SECP256K1()
        self._private = (
            ec.derive_private_key(private_value, curve)
            if private_value
            else ec.generate_private_key(curve)
        )
        self.public_key = self._private.public_key().public_bytes(
            Encoding.X962, PublicFormat.UncompressedPoint
        )
        self.signature = hmac.digest(self.handshake_key, self.public_key, "sha256")

    def stream_cipher(self, remote_key: bytes, remote_signature: bytes) -> StreamCipher | None:
        """None if the console's key is not signed with our handshake key."""
        expected = hmac.digest(self.handshake_key, remote_key, "sha256")
        if not hmac.compare_digest(expected, remote_signature):
            return None
        remote = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256K1(), remote_key)
        return StreamCipher(self.handshake_key, self._private.exchange(ec.ECDH(), remote))
