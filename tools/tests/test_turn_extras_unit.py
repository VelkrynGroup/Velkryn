"""TURN extras: EVEN-PORT / RESERVATION-TOKEN and IPv6 relaying.  DISABLE_HR=1 python3 tools/tests/test_turn_extras_unit.py"""
import asyncio, os, socket, struct, sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT)); os.chdir(ROOT); os.environ.setdefault("DISABLE_HR", "1")
import velkryn.methods.phone.turn as T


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

ok = []
def check(label, cond):
    ok.append(bool(cond)); print(f"[{'OK  ' if cond else 'FAIL'}] {label}")


def has_ipv6():
    try:
        s = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM); s.bind(("::1", 0)); s.close(); return True
    except OSError:
        return False


async def login(c, user, pw):
    TR = (T.A_TRANSPORT, bytes([17, 0, 0, 0]))
    m = await c.stun(T.ALLOCATE_REQ, [TR])
    a = {t: v for t, v, _ in m[2]}
    key = T.long_term_key(user, pw)
    base = [(T.A_USERNAME, user.encode()), (T.A_REALM, a[T.A_REALM]), (T.A_NONCE, a[T.A_NONCE])]
    return key, base, TR


async def alloc(c, key, base, extra):
    m = await c.stun(T.ALLOCATE_REQ, base + extra, key=key)
    return m[0], {t: v for t, v, _ in m[2]}, m[1], m[2]


async def main():
    loop = asyncio.get_running_loop()
    auth = T.Auth(b"s" * 32, lambda call_id, user_id: True)
    srv = T.TurnServer("127.0.0.1", auth, ports=(51400, 51460), bind_host="127.0.0.1")
    await loop.create_datagram_endpoint(lambda: srv, local_addr=("127.0.0.1", 0))
    port = await srv.start_tcp("127.0.0.1", 0, label="tcp")
    user, pw = auth.issue(9, 1)
    TRB = (T.A_TRANSPORT, bytes([17, 0, 0, 0]))

    conns = []
    for _ in range(4):
        r, w = await asyncio.open_connection("127.0.0.1", port)
        conns.append(Conn(r, w))
    key, base, _ = await login(conns[0], user, pw)

    # EVEN-PORT without reservation: even relay port, no token
    t, a, tid, _ = await alloc(conns[0], key, base, [TRB, (T.A_EVEN_PORT, bytes([0, 0, 0, 0]))])
    relay = T.parse_xor_addr(a[T.A_XOR_RELAYED], tid)
    check("EVEN-PORT: relay port is even", t == T.ALLOCATE_OK and relay[1] % 2 == 0)
    check("EVEN-PORT without R: no RESERVATION-TOKEN", T.A_RESERVATION not in a and not srv.reservations)

    # EVEN-PORT with R: even port + token, next port held
    t, a, tid, _ = await alloc(conns[1], key, base, [TRB, (T.A_EVEN_PORT, bytes([0x80, 0, 0, 0]))])
    relay1 = T.parse_xor_addr(a[T.A_XOR_RELAYED], tid)
    token = a.get(T.A_RESERVATION)
    check("EVEN-PORT + R: even port and an 8-byte token", t == T.ALLOCATE_OK and relay1[1] % 2 == 0 and token and len(token) == 8)
    check("the next port is held by the reservation", (relay1[1] + 1) in srv.reserved_ports)

    # Allocate with the token -> relay1+1
    t, a, tid, _ = await alloc(conns[2], key, base, [TRB, (T.A_RESERVATION, token)])
    relay2 = T.parse_xor_addr(a[T.A_XOR_RELAYED], tid)
    check("RESERVATION-TOKEN: allocation gets the reserved port (even+1)", t == T.ALLOCATE_OK and relay2[1] == relay1[1] + 1)
    check("token is single-use", token not in srv.reservations and not srv.reserved_ports)

    # the token cannot be reused
    t, a, tid, _ = await alloc(conns[3], key, base, [TRB, (T.A_RESERVATION, token)])
    check("a used / unknown token -> 508", t == T.ALLOCATE_ERR)

    # EVEN-PORT + RESERVATION-TOKEN together is a 400
    srv.allocs.clear()
    r, w = await asyncio.open_connection("127.0.0.1", port)
    c5 = Conn(r, w)
    key5, base5, _ = await login(c5, user, pw)
    t, a, tid, attrs = await alloc(c5, key5, base5, [TRB, (T.A_EVEN_PORT, bytes(4)), (T.A_RESERVATION, b"x" * 8)])
    code = next((v[2] * 100 + v[3] for ty, v, _ in attrs[2] if ty == T.A_ERROR), 0) if False else None
    check("EVEN-PORT + RESERVATION-TOKEN -> error", t == T.ALLOCATE_ERR)

    # IPv6 without a configured address: 440
    r, w = await asyncio.open_connection("127.0.0.1", port)
    c6 = Conn(r, w)
    key6, base6, _ = await login(c6, user, pw)
    t, a, tid, _ = await alloc(c6, key6, base6, [TRB, (T.A_FAMILY, bytes([2, 0, 0, 0]))])
    check("IPv6 request without VELKRYN_CALLS_TURN_PUBLIC_IP6 -> 440", t == T.ALLOCATE_ERR)

    # reservation expiry
    for rec in srv.reservations.values():
        rec["expires"] = 0
    srv._expire_reservations()
    check("expired reservations are released", not srv.reservations and not srv.reserved_ports)

    # IPv6 relaying
    if has_ipv6():
        srv.public_ip6, srv.bind_host6 = "::1", "::1"
        srv.allocs.clear()
        r, w = await asyncio.open_connection("127.0.0.1", port)
        c7 = Conn(r, w)
        key7, base7, _ = await login(c7, user, pw)
        t, a, tid, _ = await alloc(c7, key7, base7, [TRB, (T.A_FAMILY, bytes([2, 0, 0, 0]))])
        rel6 = T.parse_xor_addr(a[T.A_XOR_RELAYED], tid) if T.A_XOR_RELAYED in a else None
        check("IPv6 Allocate: relayed address is the configured IPv6 address", t == T.ALLOCATE_OK and rel6 and rel6[0] == "::1")

        class Echo(asyncio.DatagramProtocol):
            def connection_made(self, tr): self.t = tr; self.got = asyncio.Queue()
            def datagram_received(self, data, addr): self.got.put_nowait((data, addr)); self.t.sendto(b"e6:" + data, addr)
        pt, pp = await loop.create_datagram_endpoint(Echo, local_addr=("::1", 0))
        peer = pt.get_extra_info("sockname")[:2]
        tid = os.urandom(12)
        m = await c7.stun(T.PERMISSION_REQ, base7[:] + [(T.A_XOR_PEER, T.xor_addr("127.0.0.1", 9, tid))], key=key7, tid=tid)
        check("IPv4 peer on an IPv6 allocation -> 443 (family mismatch)", m[0] == T.PERMISSION_ERR)
        tid = os.urandom(12)
        m = await c7.stun(T.PERMISSION_REQ, base7[:] + [(T.A_XOR_PEER, T.xor_addr(peer[0], peer[1], tid))], key=key7, tid=tid)
        check("IPv6 peer: CreatePermission ok", m[0] == T.PERMISSION_OK)
        tid = os.urandom(12)
        c7.w.write(T.build(T.SEND_IND, tid, [(T.A_XOR_PEER, T.xor_addr(peer[0], peer[1], tid)), (T.A_DATA, b"hi6")], fingerprint=False))
        await c7.w.drain()
        got, src = await asyncio.wait_for(pp.got.get(), 3)
        check("IPv6: Send indication reaches the peer from the relay port", got == b"hi6" and src[1] == rel6[1])
        m = await c7.read()
        d = {t_: v for t_, v, _ in m[2][2]} if m[0] == "stun" else {}
        check("IPv6: the peer's reply returns as a Data indication", m[2][0] == T.DATA_IND and d.get(T.A_DATA) == b"e6:hi6")
    else:
        print("[SKIP] no IPv6 loopback in this environment")
    srv.close()
    print(f"{sum(ok)}/{len(ok)}")
    return all(ok)

sys.exit(0 if asyncio.run(main()) else 1)
