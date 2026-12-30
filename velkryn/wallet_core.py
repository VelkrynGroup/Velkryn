"""TON primitives for the wallet methods (layer 231): friendly addresses, BOC / cell parsing and serialization, wallet v3/v4R2/v5R1
external-message decoding with signature check, ton-proof (TON Connect) verification, onramp crediting.

Address model: account hash of a Velkryn wallet = sha256(public_key) (the real address of a TON wallet is the hash of its StateInit,
which depends on the wallet contract version; the server does not deploy contracts, so it derives the hash from the key itself).
"""
from __future__ import annotations

import base64
import hashlib
import time

import velkryn.db as db

# ---------------------------------------------------------------- addresses


def crc16(data: bytes) -> int:
    crc = 0
    for b in data:
        crc ^= b << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
    return crc


def friendly_encode(wc: int, h: bytes, bounceable: bool = False) -> str:
    raw = bytes([0x11 if bounceable else 0x51, wc & 0xFF]) + h
    return base64.urlsafe_b64encode(raw + crc16(raw).to_bytes(2, "big")).decode()


def friendly_decode(addr: str):
    """-> (workchain, hash32) or None. Accepts user-friendly (base64 / base64url) and raw 'wc:hex' forms."""
    addr = (addr or "").strip()
    if ":" in addr:
        try:
            wc, hx = addr.split(":", 1)
            h = bytes.fromhex(hx)
            return (int(wc), h) if len(h) == 32 else None
        except ValueError:
            return None
    if len(addr) != 48:
        return None
    try:
        raw = base64.urlsafe_b64decode(addr.replace("+", "-").replace("/", "_"))
    except Exception:
        return None
    if len(raw) != 36 or crc16(raw[:34]) != int.from_bytes(raw[34:], "big") or raw[0] & 0x3F not in (0x11, 0x12, 0x13):
        return None
    wc = raw[1] - 256 if raw[1] > 127 else raw[1]
    return wc, bytes(raw[2:34])


def addr_hash_from_pubkey(pk: bytes) -> bytes:
    return hashlib.sha256(bytes(pk)).digest()


def addr_from_pubkey(pk: bytes) -> str:
    return friendly_encode(0, addr_hash_from_pubkey(pk))


def addr_hash(addr: str):
    d = friendly_decode(addr)
    return d[1] if d else None


# ---------------------------------------------------------------- cells / BOC


class Cell:
    __slots__ = ("data", "nbits", "refs", "_h", "_d")

    def __init__(self, data: bytes, nbits: int, refs=()):
        # `data` is stored WITHOUT completion tag, padded with zero bits to a byte boundary
        self.data, self.nbits, self.refs = bytes(data), nbits, list(refs)
        self._h = self._d = None

    def _repr_data(self) -> bytes:
        if self.nbits % 8 == 0:
            return self.data
        b = bytearray(self.data)
        b[-1] |= 1 << (7 - self.nbits % 8)          # completion tag: a 1 right after the last bit
        return bytes(b)

    def depth(self) -> int:
        if self._d is None:
            self._d = 0 if not self.refs else 1 + max(r.depth() for r in self.refs)
        return self._d

    def hash(self) -> bytes:
        if self._h is None:
            d1 = len(self.refs)
            d2 = self.nbits // 8 + (self.nbits + 7) // 8
            rep = bytes([d1, d2]) + self._repr_data()
            rep += b"".join(r.depth().to_bytes(2, "big") for r in self.refs) + b"".join(r.hash() for r in self.refs)
            self._h = hashlib.sha256(rep).digest()
        return self._h


class Slice:
    def __init__(self, cell: Cell):
        self.c, self.pos, self.ref = cell, 0, 0
        self.n = int.from_bytes(cell.data, "big") if cell.data else 0
        self.total = len(cell.data) * 8

    def left(self) -> int:
        return self.c.nbits - self.pos

    def read(self, k: int) -> int:
        if k < 0 or self.pos + k > self.c.nbits:
            raise ValueError("cell underflow")
        v = (self.n >> (self.total - self.pos - k)) & ((1 << k) - 1) if k else 0
        self.pos += k
        return v

    def read_bytes(self, k: int) -> bytes:
        return self.read(k * 8).to_bytes(k, "big")

    def next_ref(self) -> Cell:
        if self.ref >= len(self.c.refs):
            raise ValueError("ref underflow")
        self.ref += 1
        return self.c.refs[self.ref - 1]

    def rest_cell(self, skip_refs: int = 0) -> Cell:
        return cell_from_bits(self.n, self.total, self.pos, self.c.nbits, self.c.refs[self.ref + skip_refs:])


def cell_from_bits(n: int, total: int, start: int, end: int, refs) -> Cell:
    """Cell made of bits [start, end) of the big-endian integer `n` (which holds `total` bits)."""
    k = end - start
    v = (n >> (total - end)) & ((1 << k) - 1) if k else 0
    pad = (-k) % 8
    return Cell((v << pad).to_bytes((k + pad) // 8, "big"), k, refs)


def build_cell(data: bytes, nbits: int | None = None, refs=()) -> Cell:
    nbits = len(data) * 8 if nbits is None else nbits
    return Cell(data, nbits, refs)


BOC_MAGIC = b"\xb5\xee\x9c\x72"


def parse_boc(buf: bytes) -> Cell:
    buf = bytes(buf)
    if len(buf) < 12 or buf[:4] != BOC_MAGIC or len(buf) > (1 << 20):
        raise ValueError("bad boc")
    flags = buf[4]
    size = flags & 7
    has_idx, has_crc = bool(flags & 0x80), bool(flags & 0x40)
    if not 1 <= size <= 4:
        raise ValueError("bad boc")
    off = buf[5]
    if not 1 <= off <= 8:
        raise ValueError("bad boc")
    p = 6

    def rd(k):
        nonlocal p
        if p + k > len(buf):
            raise ValueError("bad boc")
        v = int.from_bytes(buf[p:p + k], "big")
        p += k
        return v

    cells, roots, absent = rd(size), rd(size), rd(size)
    tot = rd(off)
    if roots < 1 or absent or cells < 1 or cells > 4096 or roots > cells:
        raise ValueError("bad boc")
    root_idx = [rd(size) for _ in range(roots)]
    if has_idx:
        p += cells * off
    if p + tot > len(buf):
        raise ValueError("bad boc")
    raw = []
    for _ in range(cells):
        d1, d2 = rd(1), rd(1)
        if d1 & 8 or d1 >> 5 or (d1 & 7) > 4:
            raise ValueError("exotic cells unsupported")
        ln = (d2 >> 1) + (d2 & 1)
        data = buf[p:p + ln]
        if len(data) != ln:
            raise ValueError("bad boc")
        p += ln
        nbits = ln * 8
        if d2 & 1:                                              # strip the completion tag
            last = data[-1]
            if last == 0:
                raise ValueError("bad boc")
            tz = (last & -last).bit_length() - 1
            nbits = ln * 8 - tz - 1
            b = bytearray(data)
            b[-1] &= ~(1 << tz) & 0xFF
            data = bytes(b)
        raw.append((data, nbits, [rd(size) for _ in range(d1 & 7)]))
    built = [None] * cells
    for i in range(cells - 1, -1, -1):
        data, nbits, refs = raw[i]
        if any(r <= i or r >= cells for r in refs):
            raise ValueError("bad boc")
        built[i] = Cell(data, nbits, [built[r] for r in refs])
    if root_idx[0] != 0:
        return built[root_idx[0]]
    return built[0]


def serialize_boc(root: Cell) -> bytes:
    order, seen = [], {}

    def visit(c):
        if id(c) in seen:
            return
        seen[id(c)] = None
        order.append(c)
        for r in c.refs:
            visit(r)
    visit(root)
    # topological: every cell must precede its refs -> DFS preorder works for trees; reorder by max depth for DAGs
    order.sort(key=lambda c: -c.depth())
    idx = {id(c): i for i, c in enumerate(order)}
    body = b""
    for c in order:
        rd = c._repr_data()
        body += bytes([len(c.refs), c.nbits // 8 + (c.nbits + 7) // 8]) + rd + b"".join(bytes([idx[id(r)]]) for r in c.refs)
    n = len(order)
    assert n < 256 and len(body) < 65536
    return BOC_MAGIC + bytes([0x01, 2]) + bytes([n, 1, 0]) + len(body).to_bytes(2, "big") + bytes([idx[id(root)]]) + body


# ---------------------------------------------------------------- messages

def _read_addr(s: Slice):
    t = s.read(2)
    if t == 0:
        return None
    if t != 2:
        raise ValueError("unsupported address")
    if s.read(1):
        raise ValueError("anycast unsupported")
    wc = s.read(8)
    if wc > 127:
        wc -= 256
    return wc, s.read_bytes(32)


def _read_grams(s: Slice) -> int:
    ln = s.read(4)
    return int.from_bytes(s.read_bytes(ln), "big") if ln else 0


def _read_comment(s: Slice):
    if s.left() < 32 or s.read(32) != 0:
        return None
    out, cur = bytearray(), s
    while True:
        n = cur.left() // 8
        out += cur.read_bytes(n)
        if len(out) > 1024:
            raise ValueError("comment too long")
        if cur.ref >= len(cur.c.refs):
            break
        cur = Slice(cur.next_ref())
    if len(out) > 1024:
        raise ValueError("comment too long")
    try:
        return out.decode("utf-8")
    except UnicodeDecodeError:
        return None


def parse_internal_message(cell: Cell) -> dict:
    s = Slice(cell)
    if s.read(1) != 0:
        raise ValueError("not an internal message")
    s.read(3)                                           # ihr_disabled, bounce, bounced
    src = _read_addr(s)
    dest = _read_addr(s)
    if dest is None:
        raise ValueError("no destination")
    value = _read_grams(s)
    if s.read(1):
        raise ValueError("extra currencies unsupported")
    _read_grams(s)
    _read_grams(s)
    s.read(64 + 32)
    if s.read(1):                                       # StateInit
        if s.read(1):
            s.next_ref()
        else:
            raise ValueError("inline StateInit unsupported")
    body = Slice(s.next_ref()) if s.read(1) else s
    bcell = body.rest_cell()                            # the message body (kept for NFT transfers, see parse_nft_transfer)
    return {"dest_wc": dest[0], "dest_hash": dest[1], "value": value, "comment": _read_comment(body), "body": bcell}


NFT_TRANSFER_OP = 0x5FCC3D14


def _addr_bits(h: bytes | None, wc: int = 0) -> tuple[int, int]:
    if h is None:
        return 0, 2                                       # addr_none
    return (0b10 << 267 - 2) | (0 << 265) | ((wc & 0xFF) << 256) | int.from_bytes(h, "big"), 267


def nft_transfer_body(query_id: int, new_owner: bytes, response_dest: bytes | None, forward_amount: int, forward_payload: bytes) -> Cell:
    """TEP-62 transfer#5fcc3d14 body: new owner, excesses address, no custom payload, inline forward payload."""
    v, n = NFT_TRANSFER_OP, 32
    parts = [(query_id & ((1 << 64) - 1), 64), _addr_bits(new_owner), _addr_bits(response_dest), (0, 1)]
    gl = (forward_amount.bit_length() + 7) // 8
    parts += [(gl, 4), (forward_amount, gl * 8), (0, 1), (int.from_bytes(forward_payload, "big") if forward_payload else 0, len(forward_payload) * 8)]
    for val, bits in parts:
        v, n = (v << bits) | val, n + bits
    if n > 1023:
        raise ValueError("forward payload too long")
    pad = (-n) % 8
    return Cell((v << pad).to_bytes((n + pad) // 8, "big"), n, ())


def _all_bytes(c: Cell) -> bytes:
    return c.data + b"".join(_all_bytes(r) for r in c.refs)


def parse_nft_transfer(body: Cell):
    """-> {"new_owner": (wc, hash), "forward_amount": int, "forward_payload": bytes} for a TEP-62 transfer body, else None."""
    try:
        s = Slice(body)
        if s.read(32) != NFT_TRANSFER_OP:
            return None
        s.read(64)
        new_owner = _read_addr(s)
        _read_addr(s)
        if s.read(1):
            s.next_ref()
        fwd = _read_grams(s)
        payload = s.next_ref() if s.read(1) else s.rest_cell()
        return {"new_owner": new_owner, "forward_amount": fwd, "forward_payload": _all_bytes(payload)}
    except Exception:
        return None


def parse_external_body(root: Cell) -> Cell:
    """ext_in_msg_info + init + body -> body cell (the signed wallet payload)."""
    s = Slice(root)
    if s.read(2) != 2:
        raise ValueError("not an external-in message")
    _read_addr(s)                                       # src: addr_none
    _read_addr(s)                                       # dest (the wallet)
    _read_grams(s)                                      # import_fee
    if s.read(1):
        if s.read(1):
            s.next_ref()
        else:
            raise ValueError("inline StateInit unsupported")
    return s.next_ref() if s.read(1) else s.rest_cell()


def _walk_out_list(cell: Cell, out: list, depth=0):
    if depth > 255:
        raise ValueError("action list too long")
    if not cell.refs and cell.nbits == 0:
        return
    s = Slice(cell)
    prev = s.next_ref()
    _walk_out_list(prev, out, depth + 1)
    if s.read(32) != 0x0EC3C86D:
        raise ValueError("unsupported action")
    s.read(8)
    out.append(s.next_ref())


def decode_wallet_transfer(boc: bytes) -> dict:
    """Decode a signed external message for wallet v3 / v4R2 / v5R1.
    -> {"messages": [parse_internal_message...], "valid_until", "seqno", "body_hash", "signature", "signed_hash"}"""
    body = parse_external_body(parse_boc(boc))
    n = int.from_bytes(body.data, "big") if body.data else 0
    total = len(body.data) * 8
    if body.nbits < 512 + 96:
        raise ValueError("body too short")
    if body.nbits >= 32 + 96 + 512 and (n >> (total - 32)) == 0x7369676E:                   # v5R1 external signed
        s = Slice(body)
        s.read(32)
        s.read(32)
        valid_until, seqno = s.read(32), s.read(32)
        actions = []
        if s.read(1):
            _walk_out_list(s.next_ref(), actions)
        if s.read(1) != 0 or s.left() != 512:
            raise ValueError("unsupported v5 body")
        sig = (n >> (total - body.nbits)) & ((1 << 512) - 1)
        sig = sig.to_bytes(64, "big")
        signed = cell_from_bits(n, total, 0, body.nbits - 512, body.refs)
        msgs = [parse_internal_message(a) for a in actions]
    else:                                                                                   # v3 / v4R2
        s = Slice(body)
        sig = s.read_bytes(64)
        signed = s.rest_cell()
        s.read(32)
        valid_until, seqno = s.read(32), s.read(32)
        k = len(body.refs)
        if s.left() == 8 * k + 8:
            if s.read(8) != 0:
                raise ValueError("unsupported wallet op")
        elif s.left() != 8 * k:
            raise ValueError("unsupported wallet body")
        msgs = []
        for _ in range(k):
            s.read(8)
            msgs.append(parse_internal_message(s.next_ref()))
    if not msgs:
        raise ValueError("no messages")
    return {"messages": msgs, "valid_until": valid_until, "seqno": seqno, "body_hash": body.hash().hex(),
            "signature": sig, "signed_hash": signed.hash()}


def ed25519_verify(pk: bytes, sig: bytes, msg: bytes) -> bool:
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    try:
        Ed25519PublicKey.from_public_bytes(bytes(pk)).verify(bytes(sig), bytes(msg))
        return True
    except (InvalidSignature, ValueError):
        return False


def proof_message(addr_hash_: bytes, domain: str, ts: int, payload: str, wc: int = 0) -> bytes:
    """TON Connect ton-proof-item-v2 signing input."""
    d = domain.encode()
    msg = (b"ton-proof-item-v2/" + (wc & 0xFFFFFFFF).to_bytes(4, "big") + addr_hash_ + len(d).to_bytes(4, "little") + d
           + int(ts).to_bytes(8, "little") + payload.encode())
    full = b"\xff\xff" + b"ton-connect" + hashlib.sha256(msg).digest()
    return hashlib.sha256(full).digest()


def verify_ownership_proof(conn, user_id: int, pk: bytes, proof, domain: str) -> bool:
    """walletOwnershipProof(timestamp, signature): ed25519 over the ton-proof message for the address derived from `pk`, with the payload
    of one of the user's live challenges (wallet.getProofChallenge). The challenge is consumed on success."""
    sig = bytes(getattr(proof, "signature", b"") or b"")
    ts = int(getattr(proof, "timestamp", 0) or 0)
    now = int(time.time())
    if len(sig) != 64 or len(bytes(pk)) != 32 or abs(now - ts) > 600:
        return False
    h = addr_hash_from_pubkey(pk)
    rows = conn.execute("SELECT payload FROM wallet_proof_challenges WHERE user_id=? AND expires>=?", (user_id, now)).fetchall()
    for r in rows:
        if ed25519_verify(pk, sig, proof_message(h, domain, ts, r["payload"])):
            conn.execute("DELETE FROM wallet_proof_challenges WHERE payload=?", (r["payload"],))
            return True
    return False


# ---------------------------------------------------------------- onramp

def credit_onramp(session_id: str) -> str:
    """Mark an onramp session paid and credit the wallet. Idempotent. -> 'ok' | 'already' | 'expired' | 'unknown' | 'nowallet'."""
    c = db.get_conn()
    s = c.execute("SELECT * FROM onramp_sessions WHERE session_id=?", (session_id,)).fetchone()
    if s is None:
        return "unknown"
    if s["status"] == 1:
        return "already"
    if s["expires"] < int(time.time()):
        return "expired"
    acc = c.execute("SELECT * FROM wallet_accounts WHERE user_id=?", (s["user_id"],)).fetchone()
    if acc is None or acc["address"] != s["address"]:
        return "nowallet"
    cur = c.execute("UPDATE onramp_sessions SET status=1 WHERE session_id=? AND status=0", (session_id,))
    if not cur.rowcount:
        return "already"
    nano = int(s["nano"] or 0)
    c.execute("UPDATE wallet_accounts SET balance=balance+? WHERE user_id=?", (nano, s["user_id"]))
    c.execute("INSERT OR IGNORE INTO wallet_transactions (user_id, id, amount, fee, date, incoming, peer_address, comment, tx_hash, "
              "onramp_provider) VALUES (?,?,?,?,?,?,?,?,?,?)",
              (s["user_id"], "onramp" + session_id[:16], nano, 0, int(time.time()), 1, "", s["memo"], session_id, s["provider"]))
    c.commit()
    return "ok"
