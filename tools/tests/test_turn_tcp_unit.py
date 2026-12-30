"""TURN over TCP / TLS (client <-> server leg):  DISABLE_HR=1 python3 tools/tests/test_turn_tcp_unit.py

Real sockets: Binding, long-term-credential Allocate, CreatePermission, Send/Data indications, ChannelBind and
ChannelData (padding to 4 bytes) through a TCP connection to a UDP echo peer, relay release when the control
connection closes, rejection of non-TURN bytes, and the same Binding over TLS (self-signed certificate)."""
import asyncio, datetime, os, ssl, struct, sys, tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT)); os.chdir(ROOT); os.environ.setdefault("DISABLE_HR", "1")
import velkryn.methods.phone.turn as T

ok = []
def check(label, cond):
    ok.append(bool(cond)); print(f"[{'OK  ' if cond else 'FAIL'}] {label}")


def make_cert(d):
    from cryptography import x509
    from cryptography.x509.oid import NameOID
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(1).not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=1)).sign(key, hashes.SHA256()))
    c, k = Path(d) / "c.pem", Path(d) / "k.pem"
    c.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    k.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
                                    serialization.NoEncryption()))
    return str(c), str(k)


class Conn:
    def __init__(self, r, w): self.r, self.w = r, w

    async def stun(self, mtype, attrs, key=None, tid=None):
        tid = tid or os.urandom(12)
        self.w.write(T.build(mtype, tid, attrs, key=key))
        await self.w.drain()
        while True:
            m = await self.read()
            if m[0] == "stun" and m[2][1] == tid:
                return m[2]

    async def read(self, timeout=3):
        head = await asyncio.wait_for(self.r.readexactly(4), timeout)
        length = struct.unpack(">H", head[2:4])[0]
        if head[0] & 0xC0 == 0x40:
            pad = (4 - length % 4) % 4
            body = await asyncio.wait_for(self.r.readexactly(length + pad), timeout)
            return ("chan", struct.unpack(">H", head[:2])[0], body[:length], len(body))
        body = await asyncio.wait_for(self.r.readexactly(16 + length), timeout)
        return ("stun", None, T.parse(head + body))


async def main():
    loop = asyncio.get_running_loop()
    auth = T.Auth(b"s" * 32, lambda call_id, user_id: True)
    srv = T.TurnServer("127.0.0.1", auth, ports=(51200, 51260), bind_host="127.0.0.1")
    await loop.create_datagram_endpoint(lambda: srv, local_addr=("127.0.0.1", 0))
    port = await srv.start_tcp("127.0.0.1", 0, label="tcp")
    user, pw = auth.issue(7, 1)

    # UDP echo peer
    class Echo(asyncio.DatagramProtocol):
        def connection_made(self, t): self.t = t; self.got = asyncio.Queue()
        def datagram_received(self, data, addr): self.got.put_nowait((data, addr)); self.t.sendto(b"echo:" + data, addr)
    pt, pp = await loop.create_datagram_endpoint(Echo, local_addr=("127.0.0.1", 0))
    peer = pt.get_extra_info("sockname")

    r, w = await asyncio.open_connection("127.0.0.1", port)
    c = Conn(r, w)
    me = w.get_extra_info("sockname")

    m = await c.stun(T.BINDING_REQ, [])
    tid = m[1]
    xm = T.parse_xor_addr(dict((t, v) for t, v, _ in m[2])[T.A_XOR_MAPPED], tid)
    check("TCP: Binding -> XOR-MAPPED-ADDRESS is the client's TCP address", m[0] == T.BINDING_OK and xm == ("127.0.0.1", me[1]))

    TR = (T.A_TRANSPORT, bytes([17, 0, 0, 0]))
    m = await c.stun(T.ALLOCATE_REQ, [TR])
    a = {t: v for t, v, _ in m[2]}
    check("TCP: Allocate without credentials -> 401 + realm + nonce", m[0] == T.ALLOCATE_ERR and a[T.A_REALM] and a[T.A_NONCE])
    key = T.long_term_key(user, pw)
    base = [TR, (T.A_USERNAME, user.encode()), (T.A_REALM, a[T.A_REALM]), (T.A_NONCE, a[T.A_NONCE])]
    m = await c.stun(T.ALLOCATE_REQ, base, key=key)
    am = {t: v for t, v, _ in m[2]}
    relay = T.parse_xor_addr(am[T.A_XOR_RELAYED], m[1])
    check("TCP: authenticated Allocate succeeds, relay port in the configured range",
          m[0] == T.ALLOCATE_OK and 51200 <= relay[1] <= 51260)
    check("allocation is keyed by the TCP connection", any(len(k) == 3 and k[2] == "tcp" for k in srv.allocs))

    xp = lambda: (T.A_XOR_PEER, T.xor_addr(peer[0], peer[1], b"\0" * 12))  # replaced below with the real tid
    tid = os.urandom(12)
    m = await c.stun(T.PERMISSION_REQ, base[1:] + [(T.A_XOR_PEER, T.xor_addr(peer[0], peer[1], tid))], key=key, tid=tid)
    check("TCP: CreatePermission ok", m[0] == T.PERMISSION_OK)

    # Send indication -> peer; peer echo -> Data indication over TCP
    tid = os.urandom(12)
    w.write(T.build(T.SEND_IND, tid, [(T.A_XOR_PEER, T.xor_addr(peer[0], peer[1], tid)), (T.A_DATA, b"hello")], fingerprint=False))
    await w.drain()
    got, src = await asyncio.wait_for(pp.got.get(), 3)
    check("TCP -> UDP peer: Send indication payload arrives from the relay port", got == b"hello" and src[1] == relay[1])
    m = await c.read()
    d = {t: v for t, v, _ in m[2][2]} if m[0] == "stun" else {}
    check("UDP peer -> TCP: reply comes back as a Data indication", m[0] == "stun" and m[2][0] == T.DATA_IND and d.get(T.A_DATA) == b"echo:hello")

    # ChannelBind + ChannelData with odd length (needs 4-byte padding on the stream)
    tid = os.urandom(12)
    m = await c.stun(T.CHANNEL_REQ, base[1:] + [(T.A_CHANNEL, struct.pack(">HH", 0x4001, 0)),
                                                  (T.A_XOR_PEER, T.xor_addr(peer[0], peer[1], tid))], key=key, tid=tid)
    check("TCP: ChannelBind ok", m[0] == T.CHANNEL_OK)
    payload = b"abcde"                                   # 5 bytes -> 3 bytes padding
    w.write(struct.pack(">HH", 0x4001, len(payload)) + payload + b"\0" * 3)
    await w.drain()
    got, _ = await asyncio.wait_for(pp.got.get(), 3)
    check("TCP -> peer: padded ChannelData is unwrapped to the exact payload", got == b"abcde")
    m = await c.read()
    check("peer -> TCP: ChannelData reply, exact length, padded to a multiple of 4 on the wire",
          m[0] == "chan" and m[1] == 0x4001 and m[2] == b"echo:abcde" and m[3] % 4 == 0)

    # control connection closes -> relay released
    w.close()
    for _ in range(50):
        if not srv.allocs:
            break
        await asyncio.sleep(0.05)
    check("closing the TCP connection releases the allocation", not srv.allocs and 51200 <= relay[1] <= 51260
          and relay[1] not in srv.by_port)

    # garbage is not TURN -> connection closed
    r2, w2 = await asyncio.open_connection("127.0.0.1", port)
    w2.write(b"GET / HTTP/1.1\r\n\r\n")
    await w2.drain()
    try:
        data = await asyncio.wait_for(r2.read(100), 3)
    except Exception:
        data = b"?"
    check("non-TURN bytes -> connection closed without an answer", data == b"")
    w2.close()

    # TLS
    with tempfile.TemporaryDirectory() as d_:
        cert, k_ = make_cert(d_)
        sctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER); sctx.load_cert_chain(cert, k_)
        tport = await srv.start_tcp("127.0.0.1", 0, ssl_ctx=sctx, label="tls")
        cctx = ssl.create_default_context(cafile=cert)
        r3, w3 = await asyncio.open_connection("127.0.0.1", tport, ssl=cctx, server_hostname="localhost")
        c3 = Conn(r3, w3)
        m = await c3.stun(T.BINDING_REQ, [])
        check("TLS: Binding works through turns:", m[0] == T.BINDING_OK)
        w3.close()

    srv.close(); pt.close()
    print(f"\n{sum(ok)}/{len(ok)} checks passed")
    sys.exit(0 if all(ok) else 1)

asyncio.run(main())
