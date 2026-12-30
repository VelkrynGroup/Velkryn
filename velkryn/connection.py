import os

import tgcrypto
from loguru import logger

from abc import ABC, abstractmethod
from zlib import crc32

from velkryn.enums import Transport
from velkryn.exceptions import Disconnection
from velkryn.utils.buffered_stream import BufferedStream


from icecream import ic


# Upper bound for one transport frame. Big uploads arrive in parts of at most
# 512 KiB and containers are far smaller than that, so 16 MiB is generous; the
# point is that a peer (or a desynchronised stream, which reads random bytes as
# a length) can't make the server wait for / allocate gigabytes. Override with
# VELKRYN_MAX_FRAME_BYTES.
MAX_FRAME_BYTES = int(os.environ.get("VELKRYN_MAX_FRAME_BYTES", 16 * 1024 * 1024))


def _check_frame_length(length: int) -> None:
    if length > MAX_FRAME_BYTES:
        logger.warning("Transport frame of {n} bytes exceeds the {m} byte limit, dropping connection",
                       n=length, m=MAX_FRAME_BYTES)
        raise Disconnection()


class Connection(ABC):
    @staticmethod
    def new(
        transport: Transport,
        stream: BufferedStream,
    ) -> "Connection":
        MODES = {
            Transport.Abridged: TCPAbridged,
            Transport.Intermediate: TCPIntermediate,
            Transport.PaddedIntermediate: TCPIntermediatePadded,
            Transport.Full: TCPFull,
            Transport.Obfuscated: TCPObfuscated,
        }

        trans = MODES.get(transport, MODES[Transport.Intermediate])

        return trans(stream=stream)

    async def init(self) -> "Connection":
        return self

    @abstractmethod
    def __init__(
        self,
        stream: BufferedStream,
    ):
        ...

    @abstractmethod
    async def send(self, data: bytes):
        ...

    @abstractmethod
    async def recv(self) -> bytes:
        ...

    @abstractmethod
    async def close(self):
        ...


class TCPAbridged(Connection):
    def __init__(
        self,
        stream: BufferedStream,
    ):
        self.stream = stream

    async def send(self, data: bytes):
        # Round up length
        length = (len(data) + 3) // 4

        if length >= 0x7F:  # 127
            self.stream.write(b"\x7f")
            self.stream.write(length.to_bytes(3, byteorder="little", signed=False))
        else:
            self.stream.write(length.to_bytes(1, byteorder="little", signed=False))

        self.stream.write(data)
        await self.stream.drain()

    async def recv(self) -> bytes:
        header = await self.stream.read(1)

        # the top bit of the first byte is the client's QUICK-ACK request flag (Android sets it on sendMessage etc.),
        # not part of the length. Reading it as length made the server wait for 512 (=0x80*4) bytes that never come:
        # the message hung on the clock until more traffic arrived and the stream then desynchronised.
        length = int.from_bytes(header, byteorder="little", signed=False) & 0x7F

        # assert length != 0, "Received packet length=0"
        if length == 0x7F:  # 127
            length = int.from_bytes(
                await self.stream.read(3), byteorder="little", signed=False
            )

        length *= 4
        _check_frame_length(length)

        return await self.stream.read(length)

    async def close(self):
        await self.stream.close()


class TCPIntermediate(Connection):
    def __init__(
        self,
        stream: BufferedStream,
    ):
        self.stream = stream

    async def send(self, data: bytes):
        length = len(data)
        self.stream.write(length.to_bytes(4, "little", signed=False))
        self.stream.write(data)
        await self.stream.drain()

    async def recv(self) -> bytes:
        length = int.from_bytes(
            await self.stream.read(4), byteorder="little", signed=False
        ) & 0x7FFFFFFF  # bit 31 = quick-ack request flag

        if length == 0:
            raise ValueError("Received null length")
        _check_frame_length(length)

        payload = await self.stream.read(length)
        return payload

    async def close(self):
        await self.stream.close()


class TCPIntermediatePadded(TCPIntermediate):
    def __init__(
        self,
        stream: BufferedStream,
    ):
        self.stream = stream

    async def send(self, data: bytes):
        # The length field must cover the random padding too, or the peer
        # reads only `len(data)` bytes and the next frame starts in the
        # middle of this one's padding (stream desync).
        padded = data + os.urandom(-len(data) % 16)
        self.stream.write(len(padded).to_bytes(4, "little", signed=False))
        self.stream.write(padded)
        await self.stream.drain()


class TCPFull(Connection):
    def __init__(
        self,
        stream: BufferedStream,
    ):
        self.stream = stream
        self.seq_no = 0
        self.client_seq_no = 0

    async def send(self, data: bytes):
        # length(4) + seq_no(4) + data(length) + crc32(4)
        length = (4 + 4 + len(data) + 4).to_bytes(4, "little", signed=False)
        self.seq_no += 1

        payload = length + self.seq_no.to_bytes(4, "little", signed=False) + data

        crc = crc32(payload)
        payload += crc.to_bytes(4, "little", signed=False)

        self.stream.write(payload)
        await self.stream.drain()

    async def recv(self) -> bytes:
        length = int.from_bytes(
            length_bytes := await self.stream.read(4), "little", signed=False
        )
        seq_no = int.from_bytes(
            seq_no_bytes := await self.stream.read(4), "little", signed=False
        )
        # length covers len + seq_no + payload + crc32: anything shorter than 12 bytes is malformed
        # (a negative read size), anything huge must not make the server wait for / allocate it.
        if length < 12:
            logger.warning("TCPFull: frame length {n} is too small, dropping connection", n=length)
            raise Disconnection()
        _check_frame_length(length)
        payload = await self.stream.read(length - 4 - 4 - 4)
        crc = int.from_bytes(await self.stream.read(4), "little", signed=False)

        if crc != crc32(length_bytes + seq_no_bytes + payload):   # not `assert`: must also hold under python -O
            logger.warning("TCPFull: mismatching CRC32, dropping connection")
            raise Disconnection()

        # A skipped/duplicated seq_no is not worth killing the frame (the CRC
        # already vouches for it), and must not leave client_seq_no behind:
        # asserting BEFORE advancing made every later frame fail too.
        # Resync on whatever the client sent.
        if seq_no != self.client_seq_no:
            logger.warning(
                "TCPFull: unexpected seq_no {got} (expected {exp}), resyncing",
                got=seq_no,
                exp=self.client_seq_no,
            )
        self.client_seq_no = seq_no + 1

        return payload

    async def close(self):
        await self.stream.close()


class TCPObfuscated(Connection):
    def __init__(
        self,
        stream: BufferedStream,
    ):
        self.stream = stream
        self.conn: Connection | None = None

    async def init(self) -> Connection:
        self.nonce = await self.stream.read(64)
        temp = self.nonce[8:56][::-1]
        # tgcrypto's ctr256_encrypt/decrypt mutate the 16-byte counter `iv` IN PLACE across calls (that's how
        # the AES-CTR block counter keeps advancing from one call to the next on the same stream), so it must
        # be a real bytearray. Slicing bytes (self.nonce[40:56] / temp[32:48]) produces an immutable `bytes`
        # object: tgcrypto still runs without raising, but the incremented counter can't be written back and
        # stays frozen, which garbles every frame after the nonce.
        self.encrypt = (self.nonce[8:40], bytearray(self.nonce[40:56]), bytearray(1))
        self.decrypt = (temp[0:32], bytearray(temp[32:48]), bytearray(1))
        decrypted = tgcrypto.ctr256_decrypt(self.nonce, *self.encrypt)

        header = decrypted[56 : 56 + 4]

        if header == b"\xef\xef\xef\xef":
            self.conn = TCPAbridgedObfuscated(
                stream=self.stream,
                encrypt=self.encrypt,
                decrypt=self.decrypt,
            )
            return self.conn
        elif header == b"\xee\xee\xee\xee":
            self.conn = TCPIntermediateObfuscated(
                stream=self.stream,
                encrypt=self.encrypt,
                decrypt=self.decrypt,
            )
            return self.conn
        elif header == b"\xdd\xdd\xdd\xdd":
            self.conn = TCPPaddedIntermediateObfuscated(
                stream=self.stream,
                encrypt=self.encrypt,
                decrypt=self.decrypt,
            )
            return self.conn
        else:
            # Not one of the three transport tags (TCPFull can't be obfuscated): wrong keys or a corrupted stream.
            logger.warning("Unknown obfuscated transport tag {tag}, dropping connection", tag=header.hex())
            raise Disconnection()

    # init() hands back the real transport, but a TCPObfuscated that was kept around must still work.
    def _inner(self) -> Connection:
        if self.conn is None:
            raise RuntimeError("TCPObfuscated: init() has not been awaited")
        return self.conn

    async def send(self, data: bytes):
        await self._inner().send(data)

    async def recv(self) -> bytes:
        return await self._inner().recv()

    async def close(self):
        if self.conn is not None:
            await self.conn.close()
        else:
            await self.stream.close()


class TCPAbridgedObfuscated(Connection):
    def __init__(
        self,
        stream: BufferedStream,
        encrypt: tuple[bytes, bytes, bytearray],
        decrypt: tuple[bytes, bytes, bytearray],
    ):
        self.stream = stream
        self.encrypt = encrypt
        self.decrypt = decrypt

    async def send(self, data: bytes):
        length = len(data) // 4
        data = (
            bytes([length]) if length <= 126 else b"\x7f" + length.to_bytes(3, "little")
        ) + data

        payload = tgcrypto.ctr256_encrypt(data, *self.decrypt)

        self.stream.write(payload)
        await self.stream.drain()

    async def recv(self) -> bytes:
        length = await self.stream.read(1)
        length = tgcrypto.ctr256_decrypt(length, *self.encrypt)
        length = bytes([length[0] & 0x7F])  # top bit = quick-ack request flag, not a length bit

        if length == b"\x7f":
            length = await self.stream.read(3)
            length = tgcrypto.ctr256_decrypt(length, *self.encrypt)

        data = await self.stream.read(int.from_bytes(length, "little") * 4)
        return tgcrypto.ctr256_decrypt(data, *self.encrypt)

    async def close(self):
        await self.stream.close()


class TCPIntermediateObfuscated(Connection):
    """Obfuscated Intermediate (0xeeeeeeee): a 4-byte little-endian length followed by the payload.

    In an obfuscated transport the WHOLE byte stream is AES-CTR encrypted, the
    length prefix included (it used to go out in clear text and be read back
    unencrypted, so no real client could talk to this transport). `decrypt`
    is the keystream for what we send, `encrypt` the one for what we receive
    (names follow the handshake in TCPObfuscated.init).
    """

    def __init__(
        self,
        stream: BufferedStream,
        encrypt: tuple[bytes, bytes, bytearray],
        decrypt: tuple[bytes, bytes, bytearray],
    ):
        self.stream = stream
        self.encrypt = encrypt
        self.decrypt = decrypt

    async def send(self, data: bytes):
        frame = len(data).to_bytes(4, "little", signed=False) + data
        self.stream.write(tgcrypto.ctr256_encrypt(frame, *self.decrypt))
        await self.stream.drain()

    async def recv(self) -> bytes:
        length = int.from_bytes(
            tgcrypto.ctr256_decrypt(await self.stream.read(4), *self.encrypt),
            byteorder="little",
            signed=False,
        ) & 0x7FFFFFFF  # bit 31 = quick-ack request flag

        if length == 0:
            raise ValueError("Received null length")
        _check_frame_length(length)

        data = await self.stream.read(length)
        return tgcrypto.ctr256_decrypt(data, *self.encrypt)

    async def close(self):
        await self.stream.close()


class TCPPaddedIntermediateObfuscated(Connection):
    """Obfuscated Padded Intermediate (0xdddddddd): like Intermediate, but the
    length covers 0-15 random padding bytes which are appended to every frame."""

    def __init__(
        self,
        stream: BufferedStream,
        encrypt: tuple[bytes, bytes, bytearray],
        decrypt: tuple[bytes, bytes, bytearray],
    ):
        self.stream = stream
        self.encrypt = encrypt
        self.decrypt = decrypt

    async def send(self, data: bytes):
        # Same padding rule as TCPIntermediatePadded: the length field includes it.
        padded = data + os.urandom(-len(data) % 16)
        frame = len(padded).to_bytes(4, "little", signed=False) + padded
        self.stream.write(tgcrypto.ctr256_encrypt(frame, *self.decrypt))
        await self.stream.drain()

    async def recv(self) -> bytes:
        length = int.from_bytes(
            tgcrypto.ctr256_decrypt(await self.stream.read(4), *self.encrypt),
            byteorder="little",
            signed=False,
        ) & 0x7FFFFFFF  # bit 31 = quick-ack request flag

        if length == 0:
            raise ValueError("Received null length")
        _check_frame_length(length)

        data = await self.stream.read(length)
        return tgcrypto.ctr256_decrypt(data, *self.encrypt)

    async def close(self):
        await self.stream.close()
