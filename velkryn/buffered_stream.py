import asyncio
from asyncio import StreamReader, StreamWriter
from typing import Any

from loguru import logger

from velkryn.exceptions import Disconnection


def check(data: bytes) -> bytes:
    if not data:
        # data = b""
        logger.error("Empty data received")
        raise Disconnection()
    return data


class BufferedStream:
    def __init__(self, reader: StreamReader, writer: StreamWriter):
        self.reader = reader
        self.writer = writer
        self.buf = b""

    async def read(self, n: int = ...) -> bytes:
        try:
            if n is ...:
                return check(await self.reader.read())

            cached = min(len(self.buf), n)
            data = self.buf[:cached]
            self.buf = self.buf[cached:]

            if len(data) < n:
                # StreamReader.read(n) may return FEWER than n bytes (whatever has arrived so far), which would
                # truncate any packet bigger than one TCP segment and desync the obfuscated stream. readexactly()
                # waits for the full amount.
                return data + await self.reader.readexactly(n - cached)
            return data
        except (OSError, asyncio.IncompleteReadError):
            # OSError covers ConnectionResetError, BrokenPipeError, etc.
            raise Disconnection()

    async def peek(self, n: int) -> bytes:
        cached = min(len(self.buf), n)
        data = self.buf[:cached]

        if len(data) < n:
            try:
                # readexactly: reader.read(k) may return fewer than k bytes,
                # which made the transport sniffing in Server.handle look at
                # a truncated header.
                got = await self.reader.readexactly(n - cached)
            except (OSError, asyncio.IncompleteReadError):
                raise Disconnection()
            self.buf += got
            return self.buf[:n]
        return data

    def write(self, data: bytes):
        self.writer.write(data)

    async def drain(self):
        try:
            await self.writer.drain()
        except OSError:
            raise Disconnection()

    async def close(self):
        try:
            self.writer.close()
            await self.writer.wait_closed()
        except OSError:
            pass

    def get_extra_info(self, name: str, default: Any = ...) -> Any:
        return self.writer.get_extra_info(name=name, default=default)
