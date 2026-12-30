"""
Server-side half of Telegram's "cloud password" (2FA) SRP protocol, as
documented at https://core.telegram.org/api/srp.

velkryn never sees the user's plaintext password - the client derives an
`x` from it (via the nested SHA256/PBKDF2-HMAC-SHA512 KDF described in the
docs) and only ever sends us two things:

  * when *setting* a password: the verifier ``v = g**x mod p`` (as
    ``new_password_hash``), together with the (g, p, salt1, salt2) it used
    - see ``account.updatePasswordSettings``.
  * when *proving* it knows the password (login 2FA, or re-authenticating
    to change/remove the password): an SRP-6a public value ``A`` and proof
    ``M1`` - see ``auth.checkPassword`` / ``account.updatePasswordSettings``.

So this module only implements the server side of SRP-6a: handing back a
fresh challenge (``new_server_challenge``) and checking a client's proof
against it (``verify_client_proof``). It never computes ``x`` and never
touches a password in cleartext.

The (g, p) pair used here is the same 2048-bit safe prime velkryn already
uses elsewhere for MTProto's own Diffie-Hellman key exchange
(``CURRENT_DH_PRIME`` in ``gen_primes.py``) - reusing a single well-tested
constant instead of generating a second one specifically for passwords.
g=3 is a valid generator for this prime per the p mod 4g checks real
clients apply.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets

from .gen_primes import CURRENT_DH_PRIME

# Default (g, p) handed out to clients that don't have a password yet, and
# used as the algorithm for every password this server issues.
DEFAULT_G = 3
DEFAULT_P = CURRENT_DH_PRIME
P_BYTE_LEN = 256  # 2048 bits


def p_bytes(p: int = DEFAULT_P) -> bytes:
    return p.to_bytes(P_BYTE_LEN, "big")


def _pad(n: int) -> bytes:
    """Big-endian, zero-padded to the same width as p - required before
    hashing any of A/B/g/p/S together, or two values that happen to differ
    only in leading zero bytes would hash differently."""
    return n.to_bytes(P_BYTE_LEN, "big")


def _h(*chunks: bytes) -> bytes:
    return hashlib.sha256(b"".join(chunks)).digest()


def _k(g: int, p: int) -> int:
    return int.from_bytes(_h(_pad(p), _pad(g)), "big")


def new_server_challenge(g: int, p: int, verifier: int) -> tuple[int, int]:
    """Generate this login attempt's server-side SRP secret `b` and public
    value `B = k*v + g**b mod p`, to hand to the client (as srp_B) via
    account.getPassword. Caller is responsible for remembering `b` (keyed
    however it likes - velkryn keys it by the connection's auth_key_id,
    see db.store_srp_challenge) so it can be fed back into
    verify_client_proof once the client replies with its proof.
    """
    k = _k(g, p)
    while True:
        b = secrets.randbelow(p - 1) + 1
        B = (k * verifier + pow(g, b, p)) % p
        if B % p != 0:
            return b, B


def verify_client_proof(
    g: int,
    p: int,
    salt1: bytes,
    salt2: bytes,
    verifier: int,
    b: int,
    a_bytes: bytes,
    m1_bytes: bytes,
) -> bool:
    """Check a client's (A, M1) SRP-6a proof against the challenge `b` this
    server previously issued for the stored verifier `v`. Returns True iff
    the client demonstrated knowledge of the password without ever sending
    it."""
    if not a_bytes or len(a_bytes) > P_BYTE_LEN:
        return False

    A = int.from_bytes(a_bytes, "big")
    if A % p == 0:
        # Degenerate/malicious A (a multiple of p) would let a client skip
        # knowing the password entirely - reject per the SRP-6a spec.
        return False

    k = _k(g, p)
    B = (k * verifier + pow(g, b, p)) % p

    u = int.from_bytes(_h(_pad(A), _pad(B)), "big")
    if u == 0:
        return False

    S = pow((A * pow(verifier, u, p)) % p, b, p)
    K = _h(_pad(S))

    h_p = hashlib.sha256(_pad(p)).digest()
    h_g = hashlib.sha256(_pad(g)).digest()
    xor_pg = bytes(x ^ y for x, y in zip(h_p, h_g))

    expected_m1 = _h(
        xor_pg,
        hashlib.sha256(salt1).digest(),
        hashlib.sha256(salt2).digest(),
        _pad(A),
        _pad(B),
        K,
    )
    return hmac.compare_digest(expected_m1, m1_bytes)


# ---------------------------------------------------------------------------
# Password check for the web portal
#
# The portal is not an MTProto client, so it cannot run the SRP exchange: the
# user types the cloud password into the web form (over TLS) and the server
# derives ``x`` exactly like a Telegram client does
# (https://core.telegram.org/api/srp#checking-the-password-with-srp) and compares
# ``g**x mod p`` with the stored verifier.  The password is never stored or logged.
# ---------------------------------------------------------------------------

KDF_ITERATIONS = 100000


def _sh(data: bytes, salt: bytes) -> bytes:
    return hashlib.sha256(salt + data + salt).digest()


def compute_x(password: str, salt1: bytes, salt2: bytes) -> int:
    """x = PH2(password, salt1, salt2) as an integer (CPU heavy: ~100k PBKDF2 rounds, run it in a thread)."""
    ph1 = _sh(_sh(password.encode("utf8"), bytes(salt1)), bytes(salt2))
    ph2 = _sh(hashlib.pbkdf2_hmac("sha512", ph1, bytes(salt1), KDF_ITERATIONS), bytes(salt2))
    return int.from_bytes(ph2, "big")


def check_password(password: str, g: int, p, salt1: bytes, salt2: bytes, verifier) -> bool:
    """True iff ``password`` is the one the stored (g, p, salt1, salt2, verifier) was derived from."""
    p_int = p if isinstance(p, int) else int.from_bytes(bytes(p), "big")
    v_int = verifier if isinstance(verifier, int) else int.from_bytes(bytes(verifier), "big")
    if not password or p_int <= 2 or g < 2:
        return False
    x = compute_x(password, salt1, salt2)
    return hmac.compare_digest(pow(g, x, p_int).to_bytes(P_BYTE_LEN, "big"), (v_int % p_int).to_bytes(P_BYTE_LEN, "big"))
