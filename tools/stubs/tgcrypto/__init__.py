"""tgcrypto API (ige256 / ctr256) implemented with `cryptography`."""
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

_ctr_state = {}


def _xor(a: bytes, b: bytes) -> bytes:
    return (int.from_bytes(a, "big") ^ int.from_bytes(b, "big")).to_bytes(len(a), "big")


def ige256_encrypt(data, key, iv):
    data, key, iv = bytes(data), bytes(key), bytes(iv)
    if len(data) % 16:
        raise ValueError("Data size must match a multiple of 16 bytes")
    enc = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    y_prev, x_prev = iv[:16], iv[16:32]
    out = bytearray()
    for i in range(0, len(data), 16):
        x = data[i:i + 16]
        y = _xor(enc.update(_xor(x, y_prev)), x_prev)
        out += y
        y_prev, x_prev = y, x
    return bytes(out)


def ige256_decrypt(data, key, iv):
    data, key, iv = bytes(data), bytes(key), bytes(iv)
    if len(data) % 16:
        raise ValueError("Data size must match a multiple of 16 bytes")
    dec = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
    y_prev, x_prev = iv[:16], iv[16:32]
    out = bytearray()
    for i in range(0, len(data), 16):
        y = data[i:i + 16]
        x = _xor(dec.update(_xor(y, x_prev)), y_prev)
        out += x
        y_prev, x_prev = y, x
    return bytes(out)


def _ctr(data, key, iv, state):
    """tgcrypto semantics: `iv` (16-byte bytearray counter) and `state` (1-byte bytearray = bytes already used
    of the current keystream block) are updated in place so successive calls continue the stream."""
    data = bytes(data)
    pos = state[0]
    ctr = int.from_bytes(iv, "big")
    ks_block = b""
    if pos:
        blk = Cipher(algorithms.AES(bytes(key)), modes.ECB()).encryptor().update(((ctr - 1) % (1 << 128)).to_bytes(16, "big"))
        ks_block = blk[pos:]
    need = len(data) - len(ks_block)
    nblocks = (need + 15) // 16 if need > 0 else 0
    ecb = Cipher(algorithms.AES(bytes(key)), modes.ECB()).encryptor()
    ks = bytearray(ks_block)
    for i in range(nblocks):
        ks += ecb.update(((ctr + i) % (1 << 128)).to_bytes(16, "big"))
    out = _xor(data, bytes(ks[:len(data)])) if data else b""
    ctr = (ctr + nblocks) % (1 << 128)
    iv[:] = ctr.to_bytes(16, "big")
    state[0] = (pos + len(data)) % 16 if (pos or need <= 0) and need <= 0 else (len(data) - len(ks_block)) % 16
    return out


def ctr256_encrypt(data, key, iv, state):
    return _ctr(data, key, iv, state)


def ctr256_decrypt(data, key, iv, state):
    return _ctr(data, key, iv, state)
