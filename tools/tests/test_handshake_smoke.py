"""Smoke test for the MTProto crypto layer: a complete auth-key handshake played by a hand-written client
(RSA_PAD, AES-IGE, DH), the safety checks of that handshake, and the server-salt logic of encrypted frames.

A throwaway sqlite database is used and no socket is bound.
Run with:  DISABLE_HR=1 python3 tools/tests/test_handshake_smoke.py
"""
import asyncio
import hashlib
import os
os.environ["VELKRYN_ENFORCE_SALT"] = "1"
os.environ["VELKRYN_ENFORCE_MSGID"] = "0"   # hand-built frames carry fake timestamps
import secrets
import sys
import tempfile
import time
from io import BytesIO
from math import gcd
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)
os.environ.setdefault("DISABLE_HR", "1")

import velkryn.db as db

db.DB_PATH = Path(tempfile.gettempdir()) / "velkryn_handshake_smoke_test.sqlite3"
if db.DB_PATH.exists():
    db.DB_PATH.unlink()

import velkryn.server as server_mod

captured = {}


async def fake_serve(self):
    captured["pilt"] = self


server_mod.Server.serve = fake_serve

import tgcrypto
import velkryn.__main__ as m
from velkryn.enums import Transport
from velkryn.tl import TL
from velkryn.utils import kdf
from velkryn.utils.gen_primes import CURRENT_DH_PRIME


class FakeConn:
    def __init__(self):
        self.inbox, self.sent, self.closed = [], [], False

    async def recv(self):
        return self.inbox.pop(0)

    async def send(self, data):
        self.sent.append(data)


def xor(a, b):
    return bytes(x ^ y for x, y in zip(a, b))


def rho(n):
    if n % 2 == 0:
        return 2
    while True:
        c = secrets.randbelow(n - 1) + 1
        x = y = 2
        d = 1
        while d == 1:
            x = (x * x + c) % n
            y = (y * y + c) % n
            y = (y * y + c) % n
            d = gcd(abs(x - y), n)
        if d != n:
            return d


def rsa_pad_encrypt(data: bytes, pub) -> bytes:
    nums = pub.public_numbers()
    assert len(data) <= 144
    while True:
        padded = data + os.urandom(192 - len(data))
        temp_key = os.urandom(32)
        with_hash = padded[::-1] + hashlib.sha256(temp_key + padded).digest()
        aes_enc = tgcrypto.ige256_encrypt(with_hash, temp_key, bytes(32))
        key_aes_enc = xor(temp_key, hashlib.sha256(aes_enc).digest()) + aes_enc
        if int.from_bytes(key_aes_enc, "big") < nums.n:
            return pow(int.from_bytes(key_aes_enc, "big"), nums.e, nums.n).to_bytes(256, "big")


def legacy_rsa_encrypt(data: bytes, pub) -> bytes:
    """Telethon / Pyrogram scheme: sha1(data) + data + random padding up to 255 bytes, plain RSA."""
    nums = pub.public_numbers()
    block = hashlib.sha1(data).digest() + data
    block += os.urandom(255 - len(block))
    return pow(int.from_bytes(block, "big"), nums.e, nums.n).to_bytes(256, "big")


def unframe(raw: bytes) -> TL:
    """unencrypted server frame -> TL object"""
    assert raw[:8] == bytes(8)
    length = int.from_bytes(raw[16:20], "little")
    return TL.decode(BytesIO(raw[20:20 + length]))


def client_frame(auth_key, auth_key_id, session_id, msg_id, seq_no, obj, salt: bytes = bytes(8)):
    body = TL.encode(obj)
    plain = (salt + session_id.to_bytes(8, "little", signed=True) + msg_id.to_bytes(8, "little", signed=True)
             + seq_no.to_bytes(4, "little") + len(body).to_bytes(4, "little") + body)
    plain += os.urandom(-(len(plain) + 12) % 16 + 12)
    msg_key = hashlib.sha256(auth_key[88:120] + plain).digest()[8:24]
    key, iv = kdf(auth_key, msg_key, True)
    return auth_key_id.to_bytes(8, "little") + msg_key + tgcrypto.ige256_encrypt(plain, key, iv)


def server_frame_parse(auth_key, frame):
    msg_key = frame[8:24]
    key, iv = kdf(auth_key, msg_key, False)
    plain = tgcrypto.ige256_decrypt(frame[24:], key, iv)
    assert hashlib.sha256(auth_key[96:128] + plain).digest()[8:24] == msg_key
    salt = plain[:8]
    length = int.from_bytes(plain[28:32], "little")
    return salt, TL.decode(BytesIO(plain[32:32 + length]))


async def handshake(pilt, evil_g_b: int | None = None, scheme: str = "rsa_pad", transport=Transport.Intermediate, tamper=None,
                    sha1_zero: bool = False):
    """Returns (client, auth_key, auth_key_id, g_a_int) or raises."""
    cl = server_mod.Client(server=pilt, transport=transport, stream=None, peerinfo=("127.0.0.1", 9))
    cl.conn = FakeConn()
    nonce = int.from_bytes(os.urandom(16), "little")

    await cl.handle_unencrypted_message(TL.from_dict({"_": "req_pq_multi", "nonce": nonce}))
    res_pq = unframe(cl.conn.sent[-1])
    pq = int.from_bytes(res_pq.pq, "big")
    p = rho(pq)
    q = pq // p
    p, q = min(p, q), max(p, q)
    new_nonce = int.from_bytes(os.urandom(32), "little")
    inner = TL.encode({"_": "p_q_inner_data", "pq": res_pq.pq, "p": p.to_bytes(4, "big"), "q": q.to_bytes(4, "big"),
                       "nonce": nonce, "server_nonce": res_pq.server_nonce, "new_nonce": new_nonce})
    enc_fn = rsa_pad_encrypt if scheme == "rsa_pad" else legacy_rsa_encrypt
    encrypted = enc_fn(inner, pilt.public_key)
    if sha1_zero:      # legacy block whose sha1 starts with 0x00 (must not be eaten by any lstrip)
        while hashlib.sha1(inner).digest()[:1] != b"\0":
            new_nonce = int.from_bytes(os.urandom(32), "little")
            inner = TL.encode({"_": "p_q_inner_data", "pq": res_pq.pq, "p": p.to_bytes(4, "big"),
                               "q": q.to_bytes(4, "big"), "nonce": nonce, "server_nonce": res_pq.server_nonce,
                               "new_nonce": new_nonce})
        encrypted = enc_fn(inner, pilt.public_key)
    if tamper:
        encrypted = tamper(encrypted, pilt.public_key)
    await cl.handle_unencrypted_message(TL.from_dict({
        "_": "req_DH_params", "nonce": nonce, "server_nonce": res_pq.server_nonce,
        "p": p.to_bytes(4, "big"), "q": q.to_bytes(4, "big"), "public_key_fingerprint": pilt.fingerprint,
        "encrypted_data": encrypted}))
    cl.test_scheme_seen = getattr(cl.auth_data, "rsa_scheme", None)
    dh = unframe(cl.conn.sent[-1])
    nn = new_nonce.to_bytes(32, "little")
    sn = res_pq.server_nonce.to_bytes(16, "little")
    tmp_key = hashlib.sha1(nn + sn).digest() + hashlib.sha1(sn + nn).digest()[:12]
    tmp_iv = hashlib.sha1(sn + nn).digest()[12:] + hashlib.sha1(nn + nn).digest() + nn[:4]
    ans = tgcrypto.ige256_decrypt(dh.encrypted_answer, tmp_key, tmp_iv)
    srv = TL.decode(BytesIO(ans[20:]))
    assert hashlib.sha1(TL.encode(srv)).digest() == ans[:20]
    dh_p = int.from_bytes(srv.dh_prime, "big")
    g_a = int.from_bytes(srv.g_a, "big")
    assert dh_p == CURRENT_DH_PRIME and srv.g == 3
    b = secrets.randbelow(dh_p - 3) + 2
    g_b = pow(srv.g, b, dh_p) if evil_g_b is None else evil_g_b
    cdata = TL.encode({"_": "client_DH_inner_data", "nonce": nonce, "server_nonce": res_pq.server_nonce,
                       "retry_id": 0, "g_b": g_b.to_bytes(256, "big")})
    blob = hashlib.sha1(cdata).digest() + cdata
    blob += os.urandom(-len(blob) % 16)
    await cl.handle_unencrypted_message(TL.from_dict({
        "_": "set_client_DH_params", "nonce": nonce, "server_nonce": res_pq.server_nonce,
        "encrypted_data": tgcrypto.ige256_encrypt(blob, tmp_key, tmp_iv)}))
    done = unframe(cl.conn.sent[-1])
    assert done._ == "dh_gen_ok", done._
    auth_key = pow(g_a, b, dh_p).to_bytes(256, "big")
    # what a real client uses as the salt of its first encrypted message
    cl.client_initial_salt = xor(nn[:8], sn[:8])
    return cl, auth_key, int.from_bytes(hashlib.sha1(auth_key).digest()[-8:], "little"), g_a


async def run():
    await m.main()
    pilt = captured["pilt"]
    ok = []

    def check(label, cond):
        ok.append(bool(cond))
        print(f"[{'OK  ' if cond else 'FAIL'}] {label}")

    # ---------------------------------------------------------------- handshake
    cl1, key1, id1, ga1 = await handshake(pilt)
    cl2, key2, id2, ga2 = await handshake(pilt)
    check("handshake completes, auth key is registered", id1 in pilt.auth_keys and pilt.auth_keys[id1][0] == key1)
    check("two handshakes give different g_a (fresh DH exponent each time)", ga1 != ga2)
    check("two handshakes give different auth keys", key1 != key2 and id1 != id2)
    lo, hi = 2 ** 1984, CURRENT_DH_PRIME - 2 ** 1984
    check("g_a is inside the safe range", lo < ga1 < hi and lo < ga2 < hi)
    check("handshake secrets are wiped after completion",
          not any(hasattr(cl1.auth_data, n) for n in ("a", "new_nonce", "tmp_aes_key", "tmp_aes_iv")))

    # an unsafe g_b (1, p-1, tiny) must abort the handshake
    for evil in (1, CURRENT_DH_PRIME - 1, 2 ** 100):
        try:
            await handshake(pilt, evil_g_b=evil)
            check(f"unsafe g_b={str(evil)[:12]} is rejected", False)
        except server_mod.Disconnection:
            check(f"unsafe g_b={str(evil)[:12]} is rejected", True)

    # ------------------------------------------- Telethon / Pyrogram + official clients, side by side
    clL, keyL, idL, _ = await handshake(pilt, scheme="legacy")
    check("legacy (Telethon/Pyrogram) RSA scheme: handshake completes", idL in pilt.auth_keys and pilt.auth_keys[idL][0] == keyL)
    check("legacy scheme is detected as such", clL.test_scheme_seen == "legacy")
    check("RSA_PAD scheme is still detected as such", cl1.test_scheme_seen == "rsa_pad")
    mixed = await asyncio.gather(*[handshake(pilt, scheme=sc) for sc in ("legacy", "rsa_pad", "legacy", "rsa_pad", "legacy")])
    check("5 interleaved handshakes (3 legacy + 2 RSA_PAD) all complete with different keys",
          len({r[2] for r in mixed}) == 5 and all(r[2] in pilt.auth_keys for r in mixed))
    clZ, keyZ, idZ, _ = await handshake(pilt, scheme="legacy", sha1_zero=True)
    check("legacy block with a sha1 starting with 0x00 works", idZ in pilt.auth_keys)

    def flip(blob, pub, at):
        return pow(int.from_bytes(blob, "big") ^ (1 << at), pub.public_numbers().e, pub.public_numbers().n)

    async def rejected(**kw):
        try:
            await handshake(pilt, **kw)
        except Exception:
            return True
        return False

    def corrupt_legacy_hash(enc, pub):          # decrypt is impossible here, so rebuild a block with a bad sha1
        nums = pub.public_numbers()
        blk = bytearray(os.urandom(255))
        return pow(int.from_bytes(blk, "big"), nums.e, nums.n).to_bytes(256, "big")

    check("random garbage under RSA is rejected (both schemes tried)", await rejected(tamper=corrupt_legacy_hash))
    check("RSA ciphertext >= modulus is rejected",
          await rejected(tamper=lambda e, pub: (pub.public_numbers().n + 5).to_bytes(256, "big")))
    check("all-zero RSA ciphertext is rejected", await rejected(tamper=lambda e, pub: bytes(256)))
    os.environ["VELKRYN_LEGACY_RSA"] = "0"
    check("VELKRYN_LEGACY_RSA=0 switches the legacy scheme off", await rejected(scheme="legacy"))
    h = await handshake(pilt, scheme="rsa_pad")
    check("... while RSA_PAD keeps working", h[2] in pilt.auth_keys)
    del os.environ["VELKRYN_LEGACY_RSA"]
    # a key made through the legacy scheme must carry encrypted traffic exactly like any other key
    clL.conn.sent.clear()
    clL.conn.inbox.append(client_frame(keyL, idL, 777, (1_700_000_000 << 32) + 4, 1,
                                       TL.from_dict({"_": "ping", "ping_id": 31}), salt=clL.client_initial_salt))
    await clL.recv()
    _, obj = server_frame_parse(keyL, clL.conn.sent[-1])
    check("a key made through the legacy scheme carries encrypted traffic (pong)", obj._ == "pong" and obj.ping_id == 31)

    # ------------------------------------------------------------------- salts
    s0 = pilt.salt_for(id1)
    check("server salt is not 0", s0 != 0)
    check("the salt belongs to the server, not to an auth key (clients share one salt list per DC)",
          pilt.salt_for(id1) == pilt.salt_for(id2) and pilt.salt_for(id1) == pilt.salt_for())
    check("salt rotates between windows", pilt.salt_for(id1, 1_000_000) != pilt.salt_for(id1, 1_000_000 + pilt.SALT_WINDOW))
    check("salt is stable inside a window", pilt.salt_for(id1, 3600 * 5) == pilt.salt_for(id1, 3600 * 5 + 3599))
    fs = pilt.future_salts(3, 7200 + 5, id1)
    check("future_salts are the salts of consecutive windows",
          [x["salt"] for x in fs] == [pilt.salt_for(id1, 7200 + i * 3600) for i in range(3)])

    # --- the handshake salt is accepted for the first message (no extra bad_server_salt round trip)
    assert cl1.client_initial_salt != bytes(8)
    cl1.conn.sent.clear()
    cl1.conn.inbox.append(client_frame(key1, id1, 555, (1_700_000_000 << 32) + 4, 1,
                                       TL.from_dict({"_": "ping", "ping_id": 6}), salt=cl1.client_initial_salt))
    await cl1.recv()
    _, obj = server_frame_parse(key1, cl1.conn.sent[-1])
    check("the salt derived from the handshake nonces is accepted (pong, no bad_server_salt)",
          obj._ == "pong" and obj.ping_id == 6)

    cl1.conn.sent.clear()
    cl1.conn.inbox.append(client_frame(key1, id1, 555, (1_700_000_000 << 32) + 4, 1,
                                       TL.from_dict({"_": "ping", "ping_id": 7}), salt=bytes(8)))
    await cl1.recv()
    salt_resp, obj = server_frame_parse(key1, cl1.conn.sent[-1])
    check("frame with a wrong salt gets bad_server_salt (error 48)", obj._ == "bad_server_salt" and obj.error_code == 48)
    check("bad_server_salt carries the correct new salt", obj.new_server_salt == pilt.salt_for(id1))
    check("bad_server_salt points at the offending message", obj.bad_msg_id == (1_700_000_000 << 32) + 4)
    check("server frames carry the real salt", int.from_bytes(salt_resp, "little", signed=True) == pilt.salt_for(id1))

    cl1.conn.sent.clear()
    good = pilt.salt_for(id1).to_bytes(8, "little", signed=True)
    cl1.conn.inbox.append(client_frame(key1, id1, 555, (1_700_000_000 << 32) + 8, 3,
                                       TL.from_dict({"_": "ping", "ping_id": 7}), salt=good))
    await cl1.recv()
    _, obj = server_frame_parse(key1, cl1.conn.sent[-1])
    check("frame with the right salt is processed (pong)", obj._ == "pong" and obj.ping_id == 7)

    # msg_id time window (replay protection): old -> bad_msg_notification 16, far future -> 17, current -> processed
    import time as _t
    os.environ["VELKRYN_ENFORCE_MSGID"] = "1"
    for label, created, code in (("old (replayed) msg_id", int(_t.time()) - 3600, 16), ("msg_id from the future", int(_t.time()) + 3600, 17)):
        cl1.conn.sent.clear()
        cl1.conn.inbox.append(client_frame(key1, id1, 555, (created << 32) + 16, 7,
                                           TL.from_dict({"_": "ping", "ping_id": 9}), salt=good))
        await cl1.recv()
        _, obj = server_frame_parse(key1, cl1.conn.sent[-1])
        check(f"{label} -> bad_msg_notification {code}", obj._ == "bad_msg_notification" and obj.error_code == code)
    cl1.conn.sent.clear()
    cl1.conn.inbox.append(client_frame(key1, id1, 555, (int(_t.time()) << 32) + 20, 9,
                                       TL.from_dict({"_": "ping", "ping_id": 10}), salt=good))
    await cl1.recv()
    _, obj = server_frame_parse(key1, cl1.conn.sent[-1])
    check("current msg_id is processed (pong)", obj._ == "pong" and obj.ping_id == 10)
    os.environ["VELKRYN_ENFORCE_MSGID"] = "0"

    # a salt that another connection (another key) learned is valid here too: this is what Android does
    other = pilt.salt_for(id2).to_bytes(8, "little", signed=True)
    cl1.conn.sent.clear()
    cl1.conn.inbox.append(client_frame(key1, id1, 555, (1_700_000_000 << 32) + 12, 5,
                                       TL.from_dict({"_": "ping", "ping_id": 8}), salt=other))
    await cl1.recv()
    _, obj = server_frame_parse(key1, cl1.conn.sent[-1])
    check("a salt learned on another key's connection is accepted (shared salt list)", obj._ == "pong" and obj.ping_id == 8)

    # windows far away are still rejected, but a clock that is an hour off is tolerated
    far = pilt.salt_for(id1, int(time.time()) + 20 * 3600).to_bytes(8, "little", signed=True)
    near = pilt.salt_for(id1, int(time.time()) + 3600).to_bytes(8, "little", signed=True)
    cl1.conn.sent.clear()
    cl1.conn.inbox.append(client_frame(key1, id1, 555, (1_700_000_000 << 32) + 16, 7,
                                       TL.from_dict({"_": "ping", "ping_id": 9}), salt=near))
    await cl1.recv()
    _, obj = server_frame_parse(key1, cl1.conn.sent[-1])
    check("the next window's salt is accepted (client clock slightly ahead)", obj._ == "pong")
    cl1.conn.sent.clear()
    cl1.conn.inbox.append(client_frame(key1, id1, 555, (1_700_000_000 << 32) + 20, 9,
                                       TL.from_dict({"_": "ping", "ping_id": 10}), salt=far))
    await cl1.recv()
    _, obj = server_frame_parse(key1, cl1.conn.sent[-1])
    check("a salt from 20 hours ahead is rejected", obj._ == "bad_server_salt")

    # --- a client that never learns the salt is not locked out forever
    cl3, key3, id3, _ = await handshake(pilt)
    kinds = []
    for i in range(pilt.MAX_SALT_REJECTS + 2):
        cl3.conn.sent.clear()
        cl3.conn.inbox.append(client_frame(key3, id3, 777, (1_700_000_000 << 32) + 4 * (i + 1), 2 * i + 1,
                                           TL.from_dict({"_": "ping", "ping_id": 100 + i}), salt=bytes(8)))
        await cl3.recv()
        kinds.append(server_frame_parse(key3, cl3.conn.sent[-1])[1]._)
    check(f"after {pilt.MAX_SALT_REJECTS} bad salts in a row the frame is let through",
          kinds == ["bad_server_salt"] * pilt.MAX_SALT_REJECTS + ["pong", "pong"])

    # --- strict salt mode: a wrong salt is never let through (the client still learns the right one from bad_server_salt)
    os.environ["VELKRYN_STRICT_SALT"] = "1"
    cl4, key4, id4, _ = await handshake(pilt)
    kinds = []
    for i in range(pilt.MAX_SALT_REJECTS + 3):
        cl4.conn.sent.clear()
        cl4.conn.inbox.append(client_frame(key4, id4, 888, (1_700_000_000 << 32) + 4 * (i + 1), 2 * i + 1,
                                           TL.from_dict({"_": "ping", "ping_id": 200 + i}), salt=bytes(8)))
        await cl4.recv()
        kinds.append(server_frame_parse(key4, cl4.conn.sent[-1])[1]._)
    check("VELKRYN_STRICT_SALT=1: a wrong salt is rejected every time", kinds == ["bad_server_salt"] * (pilt.MAX_SALT_REJECTS + 3))
    os.environ.pop("VELKRYN_STRICT_SALT")

    print(f"\n{sum(ok)}/{len(ok)} checks passed")
    return all(ok)


if __name__ == "__main__":
    sys.exit(0 if asyncio.run(run()) else 1)
