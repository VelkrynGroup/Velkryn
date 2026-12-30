import tgcrypto

from hashlib import sha1, sha256

from cryptography.hazmat.primitives.asymmetric.types import (
    PrivateKeyTypes,
    PublicKeyTypes,
)


"""
RSA_PAD(data, server_public_key) mentioned above is implemented as follows:
    - data_with_padding := data + random_padding_bytes; — where random_padding_bytes are chosen so that the resulting length of data_with_padding is precisely 192 bytes, and data is the TL-serialized data to be encrypted as before. One has to check that data is not longer than 144 bytes.

    - data_pad_reversed := BYTE_REVERSE(data_with_padding); — is obtained from data_with_padding by reversing the byte order.
    a random 32-byte temp_key is generated.

    - data_with_hash := data_pad_reversed + SHA256(temp_key + data_with_padding); — after this assignment, data_with_hash is exactly 224 bytes long.

    - aes_encrypted := AES256_IGE(data_with_hash, temp_key, 0); — AES256-IGE encryption with zero IV.

    - temp_key_xor := temp_key XOR SHA256(aes_encrypted); — adjusted key, 32 bytes

    - key_aes_encrypted := temp_key_xor + aes_encrypted; — exactly 256 bytes (2048 bits) long

    The value of key_aes_encrypted is compared with the RSA-modulus of server_pubkey as a big-endian 2048-bit (256-byte) unsigned integer. If key_aes_encrypted turns out to be greater than or equal to the RSA modulus, the previous steps starting from the generation of new random temp_key are repeated. Otherwise the final step is performed:
    encrypted_data := RSA(key_aes_encrypted, server_pubkey); — 256-byte big-endian integer is elevated to the requisite power from the RSA public key modulo the RSA modulus, and the result is stored as a big-endian integer consisting of exactly 256 bytes (with leading zero bytes if required).
"""


def rsa_decrypt(
    data: bytes, public_key: PublicKeyTypes, private_key: PrivateKeyTypes
) -> bytes:
    private = private_key.private_numbers()  # type: ignore
    public = public_key.public_numbers()  # type: ignore

    import secrets
    n, e, d = public.n, public.e, private.d  # type: ignore
    c = int.from_bytes(data, "big", signed=False)
    if c >= n:
        raise ValueError("RSA ciphertext out of range")
    while True:
        r = secrets.randbelow(n - 2) + 2
        try:
            r_inv = pow(r, -1, n)
            break
        except ValueError:
            continue
    m = pow((c * pow(r, e, n)) % n, d, n) * r_inv % n
    return m.to_bytes(256, "big", signed=False)


def xor(x: bytes, y: bytes) -> bytes:
    return bytes(a ^ b for a, b in zip(x, y))


def rsa_pad_unwrap(block: bytes) -> bytes:
    """RSA_PAD (official clients) on an already RSA-decrypted 256-byte block -> data_with_padding (192 bytes).
    ValueError if the block is not a valid RSA_PAD structure (the sha256 check makes a false positive ~2^-256)."""
    import hmac
    if len(block) != 256:
        raise ValueError("RSA block must be 256 bytes")
    temp_key_xor = block[:32]
    aes_encrypted = block[32:]

    temp_key = xor(temp_key_xor, sha256(aes_encrypted).digest())
    data_with_hash = tgcrypto.ige256_decrypt(aes_encrypted, temp_key, bytes(32))

    if len(data_with_hash) != 224:       # not `assert`: must also hold under python -O
        raise ValueError(f"Invalid length for data_with_hash (expected 224, got {len(data_with_hash)})")

    data_pad_reversed = data_with_hash[:-32]
    temp_data_hash = data_with_hash[-32:]

    data_with_padding = data_pad_reversed[::-1]
    if not hmac.compare_digest(temp_data_hash, sha256(temp_key + data_with_padding).digest()):
        raise ValueError("Invalid data hash")

    return data_with_padding


def rsa_pad_inverse(
    encrypted_data: bytes,
    public_key: PublicKeyTypes,
    private_key: PrivateKeyTypes,
) -> bytes:
    return rsa_pad_unwrap(rsa_decrypt(encrypted_data, public_key=public_key, private_key=private_key))


def legacy_rsa_unwrap(block: bytes, decode) -> bytes:
    """Pre-RSA_PAD scheme used by Telethon / Pyrogram (and old tdlib/MTProto 1 clients):
        block = 0x00 + sha1(data) + data + random padding   (255 bytes of payload, RSA on top, no OAEP).
    The length of `data` is not transmitted, so `decode(BytesIO) -> obj` is used to find where the TL object
    ends; sha1 is then checked over exactly those bytes.  Returns the bytes of `data`.
    ValueError if the block is not a valid legacy structure."""
    import hmac
    from io import BytesIO
    if len(block) != 256 or block[0] != 0:
        raise ValueError("not a legacy RSA block")
    digest, body = block[1:21], block[21:]
    stream = BytesIO(body)
    try:
        decode(stream)
    except Exception as exc:                      # garbage can fail the TL parser in many ways
        raise ValueError(f"legacy RSA block does not hold a TL object: {exc}") from None
    data = body[:stream.tell()]
    if not data or not hmac.compare_digest(sha1(data).digest(), digest):
        raise ValueError("legacy RSA block: sha1 mismatch")
    return data
