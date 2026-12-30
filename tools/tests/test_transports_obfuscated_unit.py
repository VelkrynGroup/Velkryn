"""Unit test for the obfuscated transports (needs tgcrypto, no server):  python3 tools/tests/test_transports_obfuscated_unit.py

A client written straight from the MTProto transport spec talks to TCPObfuscated -> TCPIntermediateObfuscated /
TCPPaddedIntermediateObfuscated: the WHOLE stream, length prefix included, must be AES-CTR encrypted.
Also checks the frame size limit of TCPIntermediate."""
import asyncio, os, sys
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
import tgcrypto
from velkryn.connection import TCPObfuscated, TCPIntermediate, MAX_FRAME_BYTES
from velkryn.exceptions import Disconnection


class Pipe:
    """One direction of a byte stream."""
    def __init__(self):
        self.buf = bytearray(); self.ev = asyncio.Event()
    def put(self, b):
        self.buf += b; self.ev.set()
    async def get(self, n):
        while len(self.buf) < n:
            self.ev.clear(); await self.ev.wait()
        out = bytes(self.buf[:n]); del self.buf[:n]; return out


class ServerStream:
    def __init__(self, rx, tx): self.rx, self.tx = rx, tx
    async def read(self, n): return await self.rx.get(n)
    def write(self, b): self.tx.put(bytes(b))
    async def drain(self): pass
    async def close(self): pass


def client_handshake(tag):
    while True:
        nonce = bytearray(os.urandom(64))
        if nonce[0] != 0xEF and bytes(nonce[:4]) not in (b"HEAD", b"POST", b"GET ", b"\xee\xee\xee\xee", b"\xdd\xdd\xdd\xdd") \
                and bytes(nonce[4:8]) != b"\0\0\0\0":
            break
    nonce[56:60] = tag
    rev = bytes(nonce[8:56])[::-1]
    enc = (bytes(nonce[8:40]), bytearray(nonce[40:56]), bytearray(1))      # client -> server
    dec = (rev[0:32], bytearray(rev[32:48]), bytearray(1))                 # server -> client
    full = tgcrypto.ctr256_encrypt(bytes(nonce), *enc)
    return bytes(nonce[:56]) + full[56:64], enc, dec


async def roundtrip(tag, padded):
    c2s, s2c = Pipe(), Pipe()
    hello, enc, dec = client_handshake(tag)
    c2s.put(hello)
    conn = await TCPObfuscated(ServerStream(c2s, s2c)).init()
    name = type(conn).__name__
    # client -> server
    for payload in (b"A" * 40, os.urandom(1000), b"B" * 4):
        frame = len(payload).to_bytes(4, "little") + payload
        c2s.put(tgcrypto.ctr256_encrypt(frame, *enc))
        got = await conn.recv()
        assert got == payload, f"{name}: recv mismatch"
    # server -> client
    for payload in (b"C" * 36, os.urandom(500)):
        await conn.send(payload)
        n = int.from_bytes(tgcrypto.ctr256_decrypt(await s2c.get(4), *dec), "little")
        body = tgcrypto.ctr256_decrypt(await s2c.get(n), *dec)
        if padded:
            assert n % 16 == 0 and n >= len(payload) and body[:len(payload)] == payload, f"{name}: bad padded frame"
        else:
            assert n == len(payload) and body == payload, f"{name}: bad frame"
    return name


async def kept_wrapper_and_bad_tag():
    c2s, s2c = Pipe(), Pipe()
    hello, enc, dec = client_handshake(b"\xee\xee\xee\xee")
    c2s.put(hello)
    obf = TCPObfuscated(ServerStream(c2s, s2c))
    await obf.init()
    c2s.put(tgcrypto.ctr256_encrypt((3).to_bytes(4, "little") + b"abc", *enc))
    assert await obf.recv() == b"abc"                    # the object init() was called on still works
    await obf.send(b"xyz!")
    assert tgcrypto.ctr256_decrypt(await s2c.get(8), *dec)[4:] == b"xyz!"
    c2s, s2c = Pipe(), Pipe()
    hello, _, _ = client_handshake(b"\x12\x34\x56\x78")
    c2s.put(hello)
    try:
        await TCPObfuscated(ServerStream(c2s, s2c)).init()
        raise SystemExit("[FAIL] unknown tag accepted")
    except Disconnection:
        pass
    print("[OK  ] kept TCPObfuscated wrapper delegates; unknown tag -> Disconnection")


async def main():
    await kept_wrapper_and_bad_tag()
    n1 = await roundtrip(b"\xee\xee\xee\xee", False)
    n2 = await roundtrip(b"\xdd\xdd\xdd\xdd", True)
    print(f"[OK  ] {n1} and {n2} round-trip with a spec-conforming client")
    p = Pipe(); p.put((MAX_FRAME_BYTES + 1).to_bytes(4, "little"))
    try:
        await TCPIntermediate(ServerStream(p, Pipe())).recv()
        raise SystemExit("[FAIL] oversized frame accepted")
    except Disconnection:
        print("[OK  ] oversized TCPIntermediate frame -> Disconnection")
    p = Pipe(); p.put((1000).to_bytes(4, "little") + b"x" * 1000)
    assert await TCPIntermediate(ServerStream(p, Pipe())).recv() == b"x" * 1000
    print("[OK  ] normal TCPIntermediate frame still passes")

asyncio.run(main())
