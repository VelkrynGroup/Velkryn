import os
import re
import functools
import time
import asyncio
import contextvars
import hmac
import secrets
import hashlib
import ipaddress

import tgcrypto

from types import SimpleNamespace
from io import BytesIO
from typing import Callable, Awaitable, Optional, cast
from collections import defaultdict, OrderedDict

from loguru import logger
from icecream import ic

try:
    if os.getenv("VELKRYN_IC") != "1":
        ic.disable()
except Exception:
    pass

from velkryn.enums import Transport
from velkryn.exceptions import Disconnection, InvalidConstructor
from velkryn.connection import Connection
from velkryn.types import Keys
import velkryn.db as db
from velkryn.tl.types import (
    Int32,
    Int64,
    CoreMessage,
    EncryptedMessage,
    DecryptedMessage,
    UnencryptedMessage,
)
from velkryn.utils import (
    read_int,
    generate_large_prime,
    gen_safe_prime,
    gen_keys,
    get_public_key_fingerprint,
    restore_private_key,
    restore_public_key,
    kdf,
    background,
)
from velkryn.utils.rsa_utils import rsa_decrypt, rsa_pad_inverse, rsa_pad_unwrap, legacy_rsa_unwrap
from velkryn.utils.buffered_stream import BufferedStream
from velkryn.utils import push_notify
from velkryn.utils import lane as _lane
from velkryn.tl import TL
from velkryn.tl import layers as tl_layers

# The MTProto session_id of the request a handler is currently serving (set by Client._run_handler). Handlers get
# it as an argument too; this is for code deeper in the call stack that has no access to that argument.
CURRENT_SESSION_ID: contextvars.ContextVar[int] = contextvars.ContextVar("velkryn_session_id", default=0)

# Per-packet tracing (VELKRYN_TRACE=1). Off by default: even a one-line trace of every packet costs a str() of the
# whole request (an upload.saveFilePart carries up to 512 KB) and a write to the terminal for every message.
_TRACE = os.getenv("VELKRYN_TRACE") == "1"
_SLOW_MS = float(os.getenv("VELKRYN_SLOW_RPC_MS", "300"))


def _hs_require(cond, what: str) -> None:
    """Integrity check of the key exchange.  Explicit on purpose: an ``assert`` disappears under ``python -O`` and would
    silently switch off the nonce / hash checks of the handshake.  A failed check drops the connection."""
    if not cond:
        logger.warning("handshake check failed: {w}", w=what)
        raise Disconnection()


def _brief(obj, depth: int = 0) -> str:
    """Constructor names only (no field values, no byte payloads): what a request is, cheaply."""
    name = getattr(obj, "_", type(obj).__name__)
    if depth < 4 and name == "msg_container":
        return "msg_container[" + ", ".join(_brief(getattr(m, "obj", None), depth + 1) for m in obj.messages) + "]"
    inner = getattr(obj, "query", None)
    if depth < 4 and inner is not None and str(name).startswith("invoke"):
        return f"{name}({_brief(inner, depth + 1)})"
    return str(name)



def one_text(conn, sql, args):
    row = conn.execute(sql, args).fetchone()
    return row[0] if row is not None else None


_ATTR_RE = re.compile(r"^'([A-Za-z0-9_.]+)' object has no attribute '([A-Za-z0-9_]+)'")


def _wrong_constructor(e: AttributeError) -> bool:
    """True if ``e`` means "a TL object of the wrong constructor was passed where the handler expected another one"
    (e.g. inputPeerUser sent as account.setAccountTTL.ttl). The TL decoder does not type-check generic Input* parameters,
    so the handler would otherwise fail with an AttributeError (INTERNAL_SERVER_ERROR)."""
    m = _ATTR_RE.match(str(e))
    if not m:
        return False
    from velkryn.tl import NAME_MAP
    return m.group(1) in NAME_MAP or m.group(1).split(".")[-1] in NAME_MAP


def _guard_constructor(func):
    @functools.wraps(func)
    async def guarded(client, request, session_id):
        try:
            return await func(client, request, session_id)
        except AttributeError as e:
            if not _wrong_constructor(e):
                raise
            logger.debug("{n}: wrong constructor in arguments ({e})", n=getattr(getattr(request, "obj", None), "_", "?"), e=e)
            return {"_": "rpc_error", "error_code": 400, "error_message": "CONSTRUCTOR_INVALID"}
        except InvalidConstructor as e:
            logger.debug("{n}: unknown constructor in arguments ({e})", n=getattr(getattr(request, "obj", None), "_", "?"), e=e)
            return {"_": "rpc_error", "error_code": 400, "error_message": "CONSTRUCTOR_INVALID"}
    return guarded



class Server:
    HOST = "0.0.0.0"
    PORT = 4430

    def __init__(
        self,
        host: str | None = None,
        port: int | None = None,
        server_keys: Keys | None = None,
    ):
        self.host = host if host is not None else self.HOST
        self.port = port if port is not None else self.PORT

        self.server_keys = server_keys
        if self.server_keys is None:
            self.server_keys = gen_keys()

        self.public_key = restore_public_key(self.server_keys.public_key)
        self.private_key = restore_private_key(self.server_keys.private_key)

        self.fingerprint: int = get_public_key_fingerprint(self.server_keys.public_key)

        # Live connections, keyed by auth_key_id (as a string, matching db.py's convention).
        # register_client/unregister_client below (called from Client.worker) keep this dict current as
        # connections come and go, and push_to_users lets any handler proactively deliver an update to every
        # other logged-in session of a set of users.
        #
        # Each value is a *set* of Client connections, not a single one. A real client keeps more than one
        # simultaneous TCP connection open for the same auth_key at once (a main connection plus separate
        # media upload/download connections, and briefly a stale one during a reconnect), each with its own
        # session_id, and every one of them calls register_client whenever it sends anything. Keeping every
        # live connection and pushing to all of them (using each one's own session_id) makes sure the one
        # actually watched for updates by the app's UI is reached.
        self.clients: dict[str, set[Client]] = {}
        self.clients_lock = asyncio.Lock()
        self._conns_per_ip: dict[str, int] = {}
        self._handshake_hits: dict[str, list[float]] = {}
        self.auth_keys: dict[int, tuple[bytes, SimpleNamespace]] = {}
        # method name -> [fn(client, request, result) -> result]: reshape the answer of a handler only where it leaves
        # the server as an RPC result (Client._run_handler). Internal callers of a handler chain (bots, forwarding,
        # paid messages, ...) keep getting the handler's own result.
        self.result_filters: defaultdict[str, list[Callable]] = defaultdict(list)
        self.handlers: defaultdict[
            str,
            list[Callable[[Client, CoreMessage, int], Awaitable[TL | dict | None]]],
        ] = defaultdict(list)
        # Server salts (MTProto): a 64-bit value that rotates over time. Like on the real DCs it belongs to the
        # SERVER, not to an auth key: official clients keep ONE salt list per datacenter and use it on every
        # connection of that DC, i.e. with several auth keys at once (Android: permanent key + temporary PFS key
        # + media key; tdlib: shared salt of the DC). A per-key salt made those clients ping-pong forever
        # (connection A learns salt A, connection B sends it with key B -> bad_server_salt(B), A is rejected
        # again, ...) and the login screen just hung.
        # It is derived statelessly - HMAC-SHA256(secret, window)[:8] - so nothing has to be stored, it survives
        # restarts and cannot be guessed without the secret. The secret is derived from the server's RSA private
        # key (which is generated randomly per installation).
        self._salt_secret: bytes = hashlib.sha256(
            b"velkryn-server-salt-v2" + self.server_keys.private_key.encode()
        ).digest()
        # Incoming salts are checked unless VELKRYN_ENFORCE_SALT=0 (used by the offline smoke tests, which
        # build frames by hand with salt 0).
        # session_ids seen per auth_key_id (str) - what destroy_session looks at.
        self.sessions: dict[str, set[int]] = {}
        self.seen_msg_ids: OrderedDict[int, OrderedDict[int, None]] = OrderedDict()
        # auth_key_id -> the TL layer its client announced (invokeWithLayer), see remember_layer()
        self.key_layers: dict[int, int] = {}
        # VELKRYN_DEFAULT_LAYER=228: the layer assumed for a connection whose layer cannot be learned in any way
        # (default: unset = classic 223 schema, exactly as before)
        try:
            self.default_layer: int | None = int(os.getenv("VELKRYN_DEFAULT_LAYER", "0")) or None
        except ValueError:
            self.default_layer = None
        self.answer_cache: OrderedDict[int, OrderedDict[int, tuple[int, int, bytes]]] = OrderedDict()
        self._push_tasks: set[asyncio.Task] = set()

    # Validity window of one entry in future_salts.
    SALT_WINDOW = 3600
    MAX_FUTURE_SALTS = 64
    # A salt of a window up to this many windows away from "now" is accepted (a phone whose clock is off by
    # an hour or two, a request that was in flight while the window rolled over, a salt taken from
    # get_future_salts a bit early).
    SALT_TOLERANCE = int(os.getenv("VELKRYN_SALT_TOLERANCE", "2"))
    # The salt a client gets from the handshake (new_nonce[:8] xor server_nonce[:8]) is accepted this long.
    HANDSHAKE_SALT_TTL = 1800
    # After this many bad salts in a row on ONE connection the salt is let through (and logged): it is only an
    # anti-replay hint, it must never be able to lock a client out for good.
    MAX_SALT_REJECTS = 3

    # per-key bounds of the replay / answer caches
    MAX_SEEN_MSG_IDS = 20000
    MAX_CACHED_ANSWERS = 128
    MAX_CACHED_ANSWER_SIZE = 32 * 1024
    MAX_CACHE_KEYS = 256

    @staticmethod
    def dedup_enabled() -> bool:
        return os.getenv("VELKRYN_DEDUP_MSGID", "1") != "0"

    def _bucket(self, store: OrderedDict, auth_key_id: int) -> OrderedDict:
        b = store.get(auth_key_id)
        if b is None:
            b = store[auth_key_id] = OrderedDict()
            while len(store) > self.MAX_CACHE_KEYS:
                store.popitem(last=False)
        else:
            store.move_to_end(auth_key_id)
        return b

    def claim_msg_id(self, auth_key_id: int, msg_id: int) -> bool:
        """True if `msg_id` is new for this auth key (and remember it), False if it was already seen."""
        seen = self._bucket(self.seen_msg_ids, auth_key_id)
        if msg_id in seen:
            return False
        seen[msg_id] = None
        if self.enforce_msgid_window():
            horizon = int(time.time()) - 400          # older ids are refused by the time window anyway
            while seen and next(iter(seen)) >> 32 < horizon:
                seen.popitem(last=False)
        while len(seen) > self.MAX_SEEN_MSG_IDS:
            seen.popitem(last=False)
        return True

    def release_msg_id(self, auth_key_id: int, msg_id: int) -> None:
        """Forget that `msg_id` was seen: its request died before any answer existed, so the client's
        retransmission must be executed instead of being dropped as a duplicate."""
        seen = self.seen_msg_ids.get(auth_key_id)
        if seen is not None:
            seen.pop(msg_id, None)

    @staticmethod
    def enforce_msgid_window() -> bool:
        return os.getenv("VELKRYN_ENFORCE_MSGID", "1") != "0"

    def _salt_bytes(self, window: int) -> bytes:
        msg = int(window).to_bytes(8, "little", signed=False)
        return hmac.new(self._salt_secret, msg, hashlib.sha256).digest()[:8]

    def salt_for(self, auth_key_id: int | None = None, ts: int | None = None) -> int:
        """The server salt (signed int64, as it goes on the wire) valid at time `ts`.
        `auth_key_id` is accepted for backwards compatibility and ignored: the salt is the same for every key."""
        ts = int(time.time()) if ts is None else ts
        return int.from_bytes(self._salt_bytes(ts // self.SALT_WINDOW), "little", signed=True)

    def valid_salts(self, auth_key_id: int | None = None, now: int | None = None) -> set[bytes]:
        """Salts (8 raw bytes) the server accepts from a client right now: the current window and
        SALT_TOLERANCE windows on each side of it."""
        now = int(time.time()) if now is None else now
        w = now // self.SALT_WINDOW
        t = max(1, self.SALT_TOLERANCE)
        return {self._salt_bytes(w + d) for d in range(-t, t + 1)}

    @staticmethod
    def enforce_salt() -> bool:
        return os.getenv("VELKRYN_ENFORCE_SALT", "1") != "0"

    def future_salts(self, num: int, now: int | None = None, auth_key_id: int | None = None) -> list[dict]:
        """`num` consecutive salt validity windows for get_future_salts
        (clamped to 1..64, the limit of the real method)."""
        now = int(time.time()) if now is None else now
        num = max(1, min(int(num or 1), self.MAX_FUTURE_SALTS))
        start = now - (now % self.SALT_WINDOW)
        return [
            {
                "_": "future_salt",
                "valid_since": start + i * self.SALT_WINDOW,
                "valid_until": start + (i + 1) * self.SALT_WINDOW,
                "salt": self.salt_for(None, start + i * self.SALT_WINDOW),
            }
            for i in range(num)
        ]

    def remember_layer(self, auth_key_id: int, layer: int) -> None:
        """A client announces its TL layer with invokeWithLayer only on the first request of an initialised
        connection; the TCP connections it opens afterwards (reconnects, media connections) reuse the same auth key
        WITHOUT announcing it again. The layer therefore belongs to the auth key, not to one TCP connection:
        without this a reconnected 224-227 client was answered in the classic (223) schema, could not parse the
        answer, dropped the connection and the message stayed on the clock. Kept in memory and in the database
        (it must survive a server restart, clients do not re-announce either)."""
        if self.key_layers.get(auth_key_id) == layer:
            return
        self.key_layers[auth_key_id] = layer
        try:
            conn = db.get_conn()
            conn.execute("CREATE TABLE IF NOT EXISTS auth_key_layers (auth_key_id TEXT PRIMARY KEY, layer INTEGER NOT NULL)")
            conn.execute("INSERT OR REPLACE INTO auth_key_layers (auth_key_id, layer) VALUES (?, ?)", (str(auth_key_id), layer))
            conn.commit()
        except Exception:
            logger.exception("could not persist the layer of auth_key_id={k}", k=auth_key_id)

    def layer_for_key(self, auth_key_id: int) -> int | None:
        """The layer to speak on a connection that did not announce one. In order: this key's own announcement; the
        permanent key a temp key is bound to; the temp keys bound to a permanent key; the most recent announcement
        among the other keys of the same account. A real client opens several connections (main, media, one per
        temp/PFS key) but announces its layer on only some of them - and they all belong to one app version."""
        layer = self.key_layers.get(auth_key_id)
        if layer is not None:
            return layer
        try:
            conn = db.get_conn()
            conn.execute("CREATE TABLE IF NOT EXISTS auth_key_layers (auth_key_id TEXT PRIMARY KEY, layer INTEGER NOT NULL)")
            kid = str(auth_key_id)

            def one(sql, args):
                row = conn.execute(sql, args).fetchone()
                return int(row[0]) if row is not None and row[0] is not None else None

            layer = one("SELECT layer FROM auth_key_layers WHERE auth_key_id = ?", (kid,))
            if layer is None:
                perm = one_text(conn, "SELECT perm_auth_key_id FROM temp_auth_keys WHERE temp_auth_key_id = ? AND expires_at >= ?",
                                (kid, int(time.time())))
                if perm is not None:
                    layer = one("SELECT layer FROM auth_key_layers WHERE auth_key_id = ?", (perm,))
                    kid_for_user = perm
                else:
                    layer = one("SELECT l.layer FROM auth_key_layers l JOIN temp_auth_keys t ON t.temp_auth_key_id = l.auth_key_id "
                                "WHERE t.perm_auth_key_id = ? ORDER BY l.rowid DESC LIMIT 1", (kid,))
                    kid_for_user = kid
                if layer is None:
                    layer = one("SELECT l.layer FROM auth_key_layers l WHERE l.auth_key_id IN ("
                                "  SELECT auth_key_id FROM sessions WHERE user_id = ("
                                "    SELECT user_id FROM sessions WHERE auth_key_id = ?)) "
                                "ORDER BY l.rowid DESC LIMIT 1", (kid_for_user,))
        except Exception:
            logger.exception("layer lookup for auth_key_id={k} failed", k=auth_key_id)
            return None
        if layer is not None:
            self.key_layers[auth_key_id] = layer
        return layer

    def note_session(self, auth_key_id, session_id: int) -> None:
        self.sessions.setdefault(str(auth_key_id), set()).add(session_id)

    def forget_session(self, auth_key_id, session_id: int) -> bool:
        """Forget a session; False if it was never seen on this auth key."""
        known = self.sessions.get(str(auth_key_id))
        if not known or session_id not in known:
            return False
        known.discard(session_id)
        return True

    async def destroy_auth_key(self, auth_key_id: int, requester: "Client | None" = None) -> str:
        """Permanently destroy an auth key (MTProto destroy_auth_key).
        Returns "ok", "none" (no such key) or "fail"."""
        key = str(auth_key_id)
        try:
            known = auth_key_id in self.auth_keys or db.load_auth_key(key) is not None
            if not known:
                return "none"
            self.auth_keys.pop(auth_key_id, None)
            db.delete_auth_key(key)
            # the key no longer authenticates anyone: log its device out too
            db.delete_session(key)
            self.sessions.pop(key, None)
            self.seen_msg_ids.pop(auth_key_id, None)
            self.answer_cache.pop(auth_key_id, None)
            async with self.clients_lock:
                conns = self.clients.pop(key, set())
            for conn in conns:
                conn._closing = True
                if conn is not requester:
                    background(conn.conn.close())
            if requester is not None:
                requester._closing = True
            logger.info("auth_key {key} destroyed", key=key)
            return "ok"
        except Exception:
            logger.exception("destroy_auth_key failed for {key}", key=key)
            return "fail"

    # --- resource limits (VELKRYN_MAX_CONN_PER_IP / _PREAUTH_TIMEOUT / _IDLE_TIMEOUT / _HANDSHAKES_PER_IP_HOUR; 0 = off).
    # Loopback is exempt: a local reverse proxy / SOCKS relay / the test-suite makes every client look like 127.0.0.1.
    @staticmethod
    def _env_int(name: str, default: int) -> int:
        try:
            return int(os.getenv(name, str(default)))
        except ValueError:
            return default

    @property
    def max_conn_per_ip(self) -> int:
        return self._env_int("VELKRYN_MAX_CONN_PER_IP", 256)

    @property
    def preauth_timeout(self) -> int:
        """Seconds a socket may stay silent before it has a working auth key (slow-loris protection)."""
        return self._env_int("VELKRYN_PREAUTH_TIMEOUT", 120)

    @property
    def idle_timeout(self) -> int:
        """Seconds a socket with an auth key may stay completely silent (real clients ping far more often)."""
        return self._env_int("VELKRYN_IDLE_TIMEOUT", 1800)

    @staticmethod
    def _is_local(ip: str | None) -> bool:
        try:
            return ip is None or ipaddress.ip_address(ip.split("%")[0]).is_loopback
        except ValueError:
            return False

    def _conn_acquire(self, ip: str | None) -> bool:
        if ip is None:
            return True
        limit = self.max_conn_per_ip
        n = self._conns_per_ip.get(ip, 0)
        if limit > 0 and n >= limit and not self._is_local(ip):
            return False
        self._conns_per_ip[ip] = n + 1
        return True

    def _conn_release(self, ip: str | None) -> None:
        if ip is None:
            return
        n = self._conns_per_ip.get(ip, 0) - 1
        if n > 0:
            self._conns_per_ip[ip] = n
        else:
            self._conns_per_ip.pop(ip, None)

    def handshake_allowed(self, ip: str | None) -> bool:
        """Every req_pq costs CPU and every finished handshake a row in the database: bound them per address."""
        limit = self._env_int("VELKRYN_HANDSHAKES_PER_IP_HOUR", 300)
        if ip is None or limit <= 0 or self._is_local(ip):
            return True
        now = time.time()
        hits = [t for t in self._handshake_hits.get(ip, ()) if t > now - 3600]
        if len(hits) >= limit:
            self._handshake_hits[ip] = hits
            return False
        hits.append(now)
        self._handshake_hits[ip] = hits
        if len(self._handshake_hits) > 50000:
            for k in [k for k, v in self._handshake_hits.items() if not v or v[-1] < now - 3600]:
                self._handshake_hits.pop(k, None)
        return True

    @staticmethod
    def _peer_ip(writer) -> str | None:
        try:
            peer = writer.get_extra_info("peername")
            return str(peer[0]) if peer else None
        except Exception:
            return None

    @logger.catch
    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        ip = self._peer_ip(writer)
        if not self._conn_acquire(ip):
            logger.warning("Too many connections from {ip}, refusing", ip=ip)
            try:
                writer.close()
            except Exception:
                pass
            return
        handed_over = False
        try:
            # a peer that connects and then says nothing (or one byte per minute) must not hold the socket forever
            handed_over = await asyncio.wait_for(self._handle_transport(reader, writer, ip), self.preauth_timeout or None)
        except asyncio.TimeoutError:
            logger.info("Client {ip} did not start a transport in time, dropping it", ip=ip)
        finally:
            if not handed_over:
                self._conn_release(ip)
                try:
                    writer.close()
                except Exception:
                    pass

    async def _handle_transport(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, ip: str | None) -> bool:
        """-> True once the connection belongs to a Client worker (which releases the per-address slot itself)."""
        try:
            # Check the transport: https://core.telegram.org/mtproto/mtproto-transports

            stream = BufferedStream(reader=reader, writer=writer)

            # https://docs.python.org/3/library/asyncio-protocol.html#asyncio.BaseTransport.get_extra_info
            extra = writer.get_extra_info("peername")
            header = await stream.peek(1)

            transport = None
            if header == b"\xef":
                await stream.read(1)  # discard
                # TCP Abridged
                transport = Transport.Abridged
            elif header in (b"\xee", b"\xdd") and (await stream.peek(4)) in (b"\xee\xee\xee\xee", b"\xdd\xdd\xdd\xdd"):
                # 0xeeeeeeee = Intermediate, 0xdddddddd = Padded Intermediate. The random 64-byte nonce of an obfuscated connection
                # may legitimately START with 0xee / 0xdd (only a first INT equal to the tag is forbidden), so a single byte is not
                # enough.
                tag = await stream.read(4)
                transport = Transport.Intermediate if tag[:1] == b"\xee" else Transport.PaddedIntermediate
            # else:
            #     # TCP Full, obfuscation
            #     assert False, "TCP Full, transport obfuscation not supported"
            else:
                # The seq_no in TCPFull always starts with 0, so we can recognize
                # the transport and distinguish it from obfuscated ones (starting with 64 random bytes)
                # by checking whether the seq_no bytes are zeroed
                soon = await stream.peek(8)
                if soon[-4:] == b"\0\0\0\0":
                    transport = Transport.Full
                else:
                    # Obfuscated Transports
                    transport = Transport.Obfuscated

            if transport is None:
                # Every branch above sets transport, so this shouldn't be
                # reachable - but if it ever is, disconnect quietly rather
                # than raising an uncaught AssertionError.
                raise Disconnection()
            logger.info(f"Connected client with {transport} {extra}")

            await self.welcome(stream=stream, transport=transport, peer_ip=ip)
            return True
        except Disconnection:
            logger.error(
                "Client disconnected before even trying to generate an auth key :("
            )
            return False

    async def welcome(
        self,
        stream: BufferedStream,
        transport: Transport,
        peer_ip: str | None = None,
    ):
        client = Client(
            transport=transport,
            server=self,
            stream=stream,
            peerinfo=stream.get_extra_info("peerinfo"),
        )
        client.peer_ip = peer_ip          # the worker gives the per-address connection slot back when the socket ends
        task = background(client.worker())
        # task.add_done_callback(lambda: self.clean(task))

    async def serve(self):
        server = await asyncio.start_server(self.handle, self.HOST, self.PORT)
        async with server:
            await server.serve_forever()

    async def register_auth_key(
        self,
        auth_key_id: int,
        auth_key: bytes,
        initial_salt: bytes | None = None,
        initial_salt_until: int = 0,
    ):
        # The registry owns a small namespace of its own (key, id and the handshake salt) instead of sharing the
        # handshake connection's whole scratch object.
        shared = SimpleNamespace(
            auth_key=auth_key,
            auth_key_id=auth_key_id,
            initial_salt=initial_salt,
            initial_salt_until=initial_salt_until,
        )
        self.auth_keys[auth_key_id] = (auth_key, shared)
        # Persist it so a server restart doesn't invalidate every client's
        # session (they'd otherwise keep using an auth_key_id we no longer
        # recognize in memory - see get_auth_key below).
        db.save_auth_key(str(auth_key_id), auth_key)

    async def get_auth_key(
        self, auth_key_id: int
    ) -> tuple[bytes, SimpleNamespace] | None:
        cached = self.auth_keys.get(auth_key_id, None)
        if cached is not None:
            return cached

        auth_key = db.load_auth_key(str(auth_key_id))
        if auth_key is None:
            return None

        # Rebuild the minimal SimpleNamespace a post-handshake connection
        # actually needs (encrypt()/decrypt() only ever touch .auth_key and
        # .auth_key_id - the rest of AuthData's fields are handshake-only
        # scratch state that's already long gone by the time a client
        # reconnects with a previously-issued key).
        shared = SimpleNamespace(auth_key=auth_key, auth_key_id=auth_key_id)
        restored = (auth_key, shared)
        self.auth_keys[auth_key_id] = restored
        return restored

    async def register_client(self, client: "Client") -> None:
        """Record `client` as one of the live connections for its
        (now-known) auth_key_id, so push_to_users can find it later. Safe
        to call repeatedly for the same connection (e.g. once per
        incoming message) - it's just a set upsert. Deliberately additive
        rather than a single-slot overwrite: a real client keeps several
        simultaneous connections open per auth_key (main + media upload/
        download connections, briefly a stale one during a reconnect),
        and every one of them can be the one that last "registered". If
        this only remembered the most recent one, a push could easily end
        up going to a media connection instead of the one actually being
        watched for updates - see the comment on self.clients above."""
        if client.auth_data is None or getattr(client.auth_data, "auth_key_id", None) is None:
            return
        key = str(client.auth_data.auth_key_id)
        async with self.clients_lock:
            conns = self.clients.setdefault(key, set())
            if client not in conns:
                # drop sockets that are already closing (half-open leftovers of a reconnect): a push or a reply
                # routed to such a socket is lost, and the client shows the message as "sending" forever
                for c in list(conns):
                    try:
                        w = c.conn.stream.writer
                        if w.is_closing() or c.conn.stream.reader.at_eof():
                            conns.discard(c)
                    except Exception:
                        pass
                conns.add(client)
                logger.info(
                    "connection registered: auth_key_id={key} user_id={user} (live conns for this key: {n})",
                    key=key,
                    user=(db.get_session_user(key) or {}).get("id"),
                    n=len(conns),
                )

    async def unregister_client(self, client: "Client") -> None:
        """Drop `client` from the live-connection registry on disconnect.
        Only removes this specific connection from the set for its
        auth_key_id - any of the user's other live connections (other
        devices, or this same device's other sockets) are untouched."""
        if client.auth_data is None or getattr(client.auth_data, "auth_key_id", None) is None:
            return
        key = str(client.auth_data.auth_key_id)
        async with self.clients_lock:
            conns = self.clients.get(key)
            if conns is not None:
                conns.discard(client)
                if not conns:
                    del self.clients[key]

    # Updates that only exist from TL layer 223 on. A connection that announced
    # an older layer (invokeWithLayer) can't parse them, so they're stripped
    # from what it receives. Connections with an unknown layer get everything.
    _LAYER_223_UPDATES = {"updateChatParticipantRank"}

    @classmethod
    def _payload_for_layer(cls, payload, layer):
        if layer is None:
            return payload
        # Layer-224/225-only updates (updateManagedBot, updateAiComposeTones, ...) are not sent to connections that
        # announced an older layer. (Constructors that merely changed shape are re-encoded per connection by TL.encode.)
        drop = set()
        for new_in, names in tl_layers.LAYER_NEW_NAMES.items():
            if layer < new_in:
                drop |= {n for n in names if n.startswith("update")}
        if layer < 223:
            drop |= cls._LAYER_223_UPDATES
        for new_in, names in tl_layers.OLD_NEW_NAMES.items():  # 222: updateStarGiftCraftFail, ...
            if layer < new_in:
                drop |= {n for n in names if n.startswith("update")}
        if not drop:
            return payload
        updates = getattr(payload, "updates", None)
        if not isinstance(updates, list):
            return payload
        kept = [u for u in updates if getattr(u, "_", None) not in drop]
        if len(kept) == len(updates):
            return payload
        if not kept:
            return None
        import copy as _copy

        filtered = _copy.copy(payload)
        filtered.updates = kept
        return filtered

    async def push_to_users(
        self,
        user_ids,
        payload,
        exclude_client: "Client | None" = None,
        exclude_same_session: "bool | None" = None,
    ) -> None:
        """Deliver `payload` (a TL 'updates'/'updateShort'/... object) to
        every currently-connected session belonging to any user in
        `user_ids`, except `exclude_client` (normally the connection that
        made the request that triggered this - it already gets the same
        data back as that request's RPC result, so pushing it again would
        just be a duplicate). This is what makes changes show up live on
        a user's *other* devices, and for *other* members of a chat/
        channel/group, instead of only becoming visible the next time
        that client happens to re-fetch things.

        Best-effort: a session that's connected but stuck/broken (e.g. its
        write buffer is jammed) must not prevent delivery to everyone
        else, so failures here are logged and swallowed rather than
        raised.

        Delivers to *every* live connection registered for each
        auth_key_id, not just one - see the comment on self.clients for
        why a single-slot registry made this unreliable in practice.

        `exclude_same_session` (default: True whenever `exclude_client` is given): the requester's OTHER sockets on
        the same auth_key are skipped too. The requester gets the change as its RPC result; a sibling socket that
        got it as an unsolicited push would receive it BEFORE that result, without the random_id -> id mapping the
        result carries, and the client then never confirmed its own message (the bubble sat on the clock until the
        chat was reopened and the client resent the message - answered from the duplicate-random_id path, which
        pushes nothing). Group/channel sends, stories and gifts already passed True explicitly; the private-chat
        paths did not. Pass False to really deliver to the requester's sibling sockets.
        """
        if exclude_same_session is None:
            exclude_same_session = exclude_client is not None
        try:
            db.journal_channel_updates(payload)
        except Exception:
            logger.exception("channel pts journal failed")
        seen_keys: set[str] = set()
        for user_id in user_ids:
            session_keys = db.get_sessions_for_user(user_id)
            delivered = 0
            jobs: list[asyncio.Task] = []
            for auth_key_id in session_keys:
                if auth_key_id in seen_keys:
                    continue
                seen_keys.add(auth_key_id)
                targets = self.clients.get(auth_key_id)
                if not targets:
                    continue
                for target in list(targets):
                    if target is exclude_client:
                        continue
                    if getattr(target, "no_updates", False):
                        # socket opened with invokeWithoutUpdates
                        continue
                    if (
                        exclude_same_session
                        and exclude_client is not None
                        and str(getattr(getattr(target, "auth_data", None), "auth_key_id", None))
                        == str(getattr(getattr(exclude_client, "auth_data", None), "auth_key_id", ""))
                    ):
                        # Another socket of the SAME session as the requester
                        # (apps keep several). It must not get the change as
                        # an unsolicited push: the requester receives it as
                        # the RPC result, and a push arriving first (without
                        # the result's updateStoryID / random_id mapping) left
                        # the client waiting forever for its own upload.
                        continue
                    payload_for_target = self._payload_for_layer(payload, getattr(target, "layer", None))
                    if payload_for_target is None:
                        continue
                    jobs.append(self._queue_push(target, payload_for_target, auth_key_id))
            if jobs:
                # Targets are served in parallel and, per target, in the order the pushes were made. A wedged socket
                # must not stall the request that triggered the push (and therefore the sender's own RPC answer):
                # wait only PUSH_GRACE seconds for the deliveries, the stragglers finish in the background.
                done, _pending = await asyncio.wait(jobs, timeout=self.PUSH_GRACE)
                delivered += sum(1 for t in done if not t.cancelled() and t.exception() is None and t.result())
            # Diagnostics. "no live connection" for a recipient that is
            # supposed to be online means that account's socket is not (or
            # no longer) registered here: the message IS stored and shows up
            # on its next getDifference/getDialogs, but not live.
            live = [
                c
                for k in session_keys
                for c in self.clients.get(k, ())
                if c is not exclude_client
            ]
            only_requester = any(
                c is exclude_client
                for k in session_keys
                for c in self.clients.get(k, ())
            )
            if not live and only_requester:
                pass  # the requesting connection itself - nothing to push
            elif not live:
                push_notify.schedule(user_id, payload)  # APNs / FCM / webhook for a user with registered devices
                # Presence pushes (online status) to users that are simply offline are normal, not a problem
                _kind = getattr(payload, "_", type(payload).__name__)
                (logger.debug if (_kind == "updateShort" or not session_keys) else logger.warning)(
                    "push {kind} -> user {user_id}: NO live connection (sessions in db: {sessions}) - not delivered live",
                    kind=getattr(payload, "_", type(payload).__name__),
                    user_id=user_id,
                    sessions=len(session_keys),
                )
            else:
                logger.info(
                    "push {kind} -> user {user_id}: live_conns={live} delivered={delivered}",
                    kind=getattr(payload, "_", type(payload).__name__),
                    user_id=user_id,
                    live=len(live),
                    delivered=delivered,
                )

    PUSH_GRACE = float(os.getenv("VELKRYN_PUSH_GRACE", "0.5"))

    def _queue_push(self, target: "Client", payload, auth_key_id) -> asyncio.Task:
        """Send `payload` to one connection in its own task, strictly after the earlier pushes to that connection
        (updates must keep their order). Returns a task whose result is True when the packet was written."""
        prev = getattr(target, "_push_tail", None)

        async def run() -> bool:
            if prev is not None and not prev.done():
                await asyncio.wait({prev})
            try:
                await asyncio.wait_for(target.send(payload, getattr(target, "session_id", 0)), timeout=5)
                return True
            except Exception:
                logger.exception("Failed to push update to auth_key_id={auth_key_id}", auth_key_id=auth_key_id)
                return False

        task = asyncio.ensure_future(run())
        try:
            target._push_tail = task
        except AttributeError:
            pass
        self._push_tasks.add(task)          # the loop only keeps weak references to tasks
        task.add_done_callback(self._push_tasks.discard)
        return task

    def on_message(self, typ: str):
        def decorator(
            func: Callable[[Client, CoreMessage, int], Awaitable[TL | dict | None]]
        ):
            logger.debug("Added handler for function {typ!r}", typ=typ)

            self.handlers[typ].append(_guard_constructor(func) if asyncio.iscoroutinefunction(func) else func)
            return func

        return decorator


class Client:
    def __init__(
        self,
        server: Server,
        transport: Transport,
        stream: BufferedStream,
        peerinfo: tuple,
    ):
        self.server: Server = server
        self.peerinfo: tuple = peerinfo
        # TL layer announced by the client via invokeWithLayer (None = unknown).
        self.layer: int | None = None
        self._frames_seen = 0
        self._last_frame = None
        self._first_frame_logged = False  # diagnostics: log the first frame of every connection once
        # remote address (set by Server.welcome; None for in-process / test clients)
        self.peer_ip: str | None = None
        # True once this socket sent invokeWithoutUpdates: no pushes for it.
        self.no_updates: bool = False

        self.conn: Connection = Connection.new(
            transport=transport,
            stream=stream,
        )

        self.auth_data = None
        # Last session_id this connection sent us - MTProto session_id is
        # fixed for the lifetime of a connection in practice (the client
        # picks one at connection start), so this doubles as "the
        # session_id to use when the server pushes something to this
        # connection out of band" (see Server.push_to_users).
        self.session_id: int = 0

        self._msg_id_last_time = 0
        self._msg_id_offset = 0

        # --- service-message bookkeeping (core_api.py) ---
        # msg_id -> state flags (see MSG_STATE_*), newest last. Bounded.
        self._received_msg_ids: OrderedDict[int, int] = OrderedDict()
        # msg_id -> (seq_no, serialized body) of recently sent content-related
        # messages, for msg_resend_req. Bounded by count and item size.
        self._sent_log: OrderedDict[int, tuple[int, bytes]] = OrderedDict()
        # req_msg_id -> (answer msg_id, answer seq_no, answer length), for
        # rpc_drop_answer.
        self._answers: OrderedDict[int, tuple[int, int, int]] = OrderedDict()
        # ping_delay_disconnect timer
        self._disconnect_timer: asyncio.Task | None = None
        # set when the connection must be dropped after the current packet
        # (destroy_auth_key)
        self._closing: bool = False
        # content-related message counters (they drive seq_no), kept PER session_id: one connection can carry
        # several MTProto sessions and each has its own seq_no sequence
        self._incoming_content_related_msgs: dict[int, int] = {}
        self._outgoing_content_related_msgs: dict[int, int] = {}
        # bad salts in a row on this connection (see Server.MAX_SALT_REJECTS)
        self._salt_rejects: int = 0
        # requests whose handler released the connection's lane (velkryn/utils/lane.py) and is still running
        self._detached: set[asyncio.Task] = set()
        # the last push queued to this connection (Server._queue_push keeps pushes to one socket in order)
        self._push_tail: asyncio.Task | None = None

    # msgs_state_info flags (https://core.telegram.org/mtproto/service_messages_about_messages)
    MSG_STATE_UNKNOWN = 1          # nothing is known (msg_id too low / forgotten)
    MSG_STATE_NOT_RECEIVED = 2     # not received (msg_id inside the known range)
    MSG_STATE_TOO_HIGH = 3         # not received (msg_id too high)
    MSG_STATE_RECEIVED = 4         # received
    MSG_STATE_NO_ACK_NEEDED = 16   # message not requiring acknowledgment
    MSG_STATE_PROCESSED = 32       # RPC query processing complete
    MSG_STATE_ANSWERED = 64        # content-related response already generated

    _MAX_TRACKED_MSG_IDS = 4096
    _MAX_SENT_LOG = 128
    _MAX_SENT_LOG_ITEM = 128 * 1024
    _MAX_ANSWERS = 1024

    # Responses the client expects as a bare service message, NOT wrapped in
    # rpc_result (https://core.telegram.org/mtproto/service_messages).
    BARE_RESPONSES = frozenset(
        {
            "ping",
            "pong",
            "rpc_result",
            "future_salts",
            "msgs_state_info",
            "msgs_all_info",
            "msg_detailed_info",
            "msg_new_detailed_info",
        }
    )

    @staticmethod
    def _trim(od: OrderedDict, limit: int) -> None:
        while len(od) > limit:
            od.popitem(last=False)

    def track_incoming(self, core_message: CoreMessage) -> list[int]:
        """Remember the msg_id(s) of an incoming message (containers are
        unpacked) so msgs_state_req can report on them. Returns the ids."""
        obj = core_message.obj
        ids: list[int] = []
        if getattr(obj, "_", None) == "msg_container":
            for inner in obj.messages:
                ids.append(inner.message_id)
                self._received_msg_ids[inner.message_id] = (
                    self.MSG_STATE_RECEIVED
                    | (0 if self.is_content_related(inner.obj) else self.MSG_STATE_NO_ACK_NEEDED)
                )
        else:
            ids.append(core_message.message_id)
            self._received_msg_ids[core_message.message_id] = (
                self.MSG_STATE_RECEIVED
                | (0 if self.is_content_related(obj) else self.MSG_STATE_NO_ACK_NEEDED)
            )
        self._trim(self._received_msg_ids, self._MAX_TRACKED_MSG_IDS)
        return ids

    def mark_processed(self, msg_ids: list[int]) -> None:
        for mid in msg_ids:
            flags = self._received_msg_ids.get(mid)
            if flags is not None and not flags & self.MSG_STATE_NO_ACK_NEEDED:
                self._received_msg_ids[mid] = flags | self.MSG_STATE_PROCESSED | self.MSG_STATE_ANSWERED

    def msg_state(self, msg_id: int, now: int | None = None) -> int:
        """State byte for one msg_id, as reported by msgs_state_info."""
        flags = self._received_msg_ids.get(msg_id)
        if flags is not None:
            return flags
        now = int(time.time()) if now is None else now
        created = msg_id >> 32
        if created > now + 30:
            return self.MSG_STATE_TOO_HIGH
        oldest = next(iter(self._received_msg_ids), None)
        if created < now - 300 or (
            oldest is not None
            and len(self._received_msg_ids) >= self._MAX_TRACKED_MSG_IDS
            and msg_id < oldest
        ):
            return self.MSG_STATE_UNKNOWN
        return self.MSG_STATE_NOT_RECEIVED

    def _remember_sent(
        self, msg_id: int, seq_no: int, serialized: bytes, req_msg_id: int | None, content_related: bool
    ) -> None:
        if content_related and len(serialized) <= self._MAX_SENT_LOG_ITEM:
            self._sent_log[msg_id] = (seq_no, serialized)
            self._trim(self._sent_log, self._MAX_SENT_LOG)
        if req_msg_id is not None and content_related:
            self._answers[req_msg_id] = (msg_id, seq_no, len(serialized))
            self._trim(self._answers, self._MAX_ANSWERS)
            if len(serialized) <= self.server.MAX_CACHED_ANSWER_SIZE and getattr(self.auth_data, "auth_key_id", None):
                cache = self.server._bucket(self.server.answer_cache, self.auth_data.auth_key_id)
                cache[req_msg_id] = (msg_id, seq_no, serialized)
                self._trim(cache, self.server.MAX_CACHED_ANSWERS)

    async def _dedup(self, core_message: CoreMessage, session_id: int) -> bool:
        """SECURITY: drop messages whose msg_id this auth key already used (replay / retransmission). A duplicated
        query is NOT executed again; if its answer is still cached it is re-sent under the original answer msg_id.
        Returns False when nothing is left to process."""
        key = self.auth_data.auth_key_id
        obj = core_message.obj
        dupes: list[int] = []
        if getattr(obj, "_", None) == "msg_container":
            kept = []
            for inner in obj.messages:
                if self.server.claim_msg_id(key, inner.message_id):
                    kept.append(inner)
                else:
                    dupes.append(inner.message_id)
            obj.messages = kept
            alive = bool(kept)
        else:
            alive = self.server.claim_msg_id(key, core_message.message_id)
            if not alive:
                dupes.append(core_message.message_id)
        if dupes:
            cache = self.server.answer_cache.get(key) or {}
            entries = [cache[m] for m in dupes if m in cache]
            logger.warning("duplicate msg_id(s) {d} from auth_key_id={k}: not executed again ({n} cached answer(s) re-sent)",
                           d=dupes, k=key, n=len(entries))
            if entries:
                body = [Int64.serialize(mid) + Int32.serialize(sq) + Int32.serialize(len(ser)) + ser for mid, sq, ser in entries]
                container = TL.from_dict({"_": "msg_container", "messages": body})
                await self.conn.send(self._seal(
                    TL.encode(container), self.msg_id(in_reply=False),
                    self.get_outgoing_seq_no(container, session_id), session_id))
        return alive

    async def resend(self, msg_ids: list[int], session_id: int) -> int:
        """Answer msg_resend_req: send back copies of recently sent
        messages under their original msg_id/seq_no, inside a container.
        Returns how many were resent."""
        entries = []
        for mid in msg_ids:
            item = self._sent_log.get(mid)
            if item is None:
                continue
            seq_no, body = item
            entries.append(
                Int64.serialize(mid) + Int32.serialize(seq_no) + Int32.serialize(len(body)) + body
            )
        if not entries:
            return 0
        container = TL.from_dict({"_": "msg_container", "messages": entries})
        serialized = TL.encode(container)
        frame = self._seal(
            serialized,
            self.msg_id(in_reply=False),
            self.get_outgoing_seq_no(container, session_id),
            session_id,
        )
        await self.conn.send(frame)
        return len(entries)

    async def read_message(self) -> EncryptedMessage | UnencryptedMessage:
        data = BytesIO(await self.conn.recv())
        auth_key_id = read_int(data.read(8))
        if auth_key_id == 0:
            message_id = read_int(data.read(8))
            message_data_length = read_int(data.read(4))
            message_data = data.read(message_data_length)
            return UnencryptedMessage(message_id, message_data)
        msg_key = data.read(16)
        encrypted_data = data.read()
        # A frame that carries only an auth_key_id (or an incomplete msg_key)
        # and no ciphertext is a probe / half-closed socket, not an MTProto
        # message. Hand recv() a clearly-empty EncryptedMessage; recv() drops it.
        if len(msg_key) != 16:
            msg_key = b""
            encrypted_data = b""
        # The Padded Intermediate transport (obfuscated "\xdd\xdd\xdd\xdd" -
        # the one real Telegram apps actually negotiate) appends 0-15 random
        # padding bytes after every frame, with no length field of its own
        # to say how many - the receiver is expected to recover the true
        # payload length from the payload's own internal structure instead
        # (see https://core.telegram.org/mtproto/mtproto-transports#padded-intermediate).
        # Here that "internal structure" fact is: encrypted_data is AES-IGE
        # ciphertext, so it must always be an exact multiple of 16 bytes.
        # Before this, `.read()` swallowed the transport's padding straight
        # into encrypted_data - which is a multiple of 16 only when the
        # random padding happened to be exactly 0 bytes (1 in 16 messages);
        # every other time this handed ige256_decrypt a slice a few bytes
        # too long, which is exactly the "Data size must match a multiple
        # of 16 bytes" crash. Rounding down here recovers the real
        # encrypted_data regardless of which transport/how much padding was
        # used (a no-op for transports that never added any).
        extra = len(encrypted_data) % 16
        if extra:
            encrypted_data = encrypted_data[: len(encrypted_data) - extra]
        return EncryptedMessage(auth_key_id, msg_key, encrypted_data)

    async def send(
        self,
        objects: TL | list[tuple[TL, CoreMessage]],
        session_id: int,
        originating_request: Optional[CoreMessage] = None,
    ):
        await self.conn.send(
            await self.encrypt(
                objects,
                session_id,
                originating_request=originating_request.message_id
                if originating_request is not None
                else None,
            )
        )

    async def handle_unencrypted_message(self, obj: TL):
        match obj._:
            case "req_pq_multi" | "req_pq":
                req_pq_multi = obj
                if not self.server.handshake_allowed(self.peer_ip):
                    logger.warning("Too many handshakes from {ip}, dropping the connection", ip=self.peer_ip)
                    raise Disconnection()
                self._pq_restarts = getattr(self, "_pq_restarts", 0) + 1
                if self._pq_restarts == 4:
                    logger.warning("client {ip} sent req_pq {n} times on one connection and never req_DH_params: it REJECTS our resPQ "
                                   "(its built-in RSA keys do not contain fingerprint {fp:016x}, or it dislikes pq). Dropping the connection.",
                                   ip=self.peer_ip, n=self._pq_restarts, fp=self.server.fingerprint & 0xFFFFFFFFFFFFFFFF)
                    raise Disconnection()
                p = generate_large_prime(31)
                q = generate_large_prime(31)

                if p > q:
                    p, q = q, p

                self.auth_data = SimpleNamespace()
                self.auth_data.p, self.auth_data.q = p, q

                _hs_require(p != -1 and q != -1 and p != q, "could not generate pq")

                pq = self.auth_data.p * self.auth_data.q
                ic(p, q, pq)

                # print(f"server {p=}")
                # print(f"server {q=}")
                # print(f"server {pq=}")

                self.auth_data.server_nonce = int.from_bytes(
                    secrets.token_bytes(128 // 8), byteorder="big", signed=False
                )
                self.auth_data.nonce = req_pq_multi.nonce

                res_pq = TL.encode(
                    {
                        "_": "resPQ",
                        "nonce": req_pq_multi.nonce,
                        "server_nonce": self.auth_data.server_nonce,
                        "pq": pq.to_bytes(64 // 8, "big", signed=False),
                        "server_public_key_fingerprints": [self.server.fingerprint],
                    }
                )

                await self.conn.send(
                    bytes(8)
                    + Int64.serialize(self.msg_id(in_reply=True))
                    + Int32.serialize(len(res_pq))
                    + res_pq
                )
                logger.debug("handshake: req_pq from {ip} -> resPQ sent, offered RSA fingerprint {fp:016x}",
                            ip=self.peer_ip, fp=self.server.fingerprint & 0xFFFFFFFFFFFFFFFF)
            case "req_DH_params":
                _hs_require(self.auth_data is not None and hasattr(self.auth_data, "p"), "req_DH_params before req_pq")
                logger.info("handshake: req_DH_params from {ip}, client chose RSA fingerprint {fp:016x}", ip=self.peer_ip,
                            fp=int(getattr(obj, "public_key_fingerprint", 0)) & 0xFFFFFFFFFFFFFFFF)

                req_dh_params = obj

                _hs_require(len(req_dh_params.p) == 4, "client_p size must be 4 bytes")
                _hs_require(len(req_dh_params.q) == 4, "client_q size must be 4 bytes")
                client_p = int.from_bytes(req_dh_params.p, "big", signed=False)
                client_q = int.from_bytes(req_dh_params.q, "big", signed=False)
                _hs_require(client_p == self.auth_data.p, "client_p is different than server_p")
                _hs_require(client_q == self.auth_data.q, "client_q is different than server_q")

                _hs_require(self.auth_data.server_nonce == req_dh_params.server_nonce, "server_nonce mismatch in req_DH_params")
                _hs_require(getattr(self.auth_data, "nonce", None) == req_dh_params.nonce, "nonce mismatch in req_DH_params")

                # print(f"{client_p=} {client_q=}")

                encrypted_data = req_dh_params.encrypted_data
                _hs_require(len(encrypted_data) == 256, "Invalid encrypted data")

                # Both client generations are served on the same port at the same time:
                #   * official clients (Android, tdesktop, iOS, tdlib) wrap p_q_inner_data with RSA_PAD;
                #   * Telethon / Pyrogram never implemented RSA_PAD: they send sha1(data)+data+padding under
                #     plain RSA (telethon/crypto/rsa.py:encrypt, pyrogram/crypto/rsa.py:encrypt).
                # The RSA step is identical (and done exactly once, blinded), so the block is first tried as
                # RSA_PAD - its sha256 check makes a false positive impossible in practice - and only then as
                # the legacy structure.  VELKRYN_LEGACY_RSA=0 switches the legacy scheme off.
                rsa_block = rsa_decrypt(
                    encrypted_data,
                    public_key=self.server.public_key,
                    private_key=self.server.private_key,
                )
                try:
                    p_q_data = rsa_pad_unwrap(rsa_block)
                    p_q_inner_data = TL.decode(BytesIO(p_q_data))
                    self.auth_data.rsa_scheme = "rsa_pad"
                except Exception:
                    if os.environ.get("VELKRYN_LEGACY_RSA", "1") == "0":
                        raise ValueError("RSA_PAD check failed (legacy RSA scheme is disabled)") from None
                    p_q_data = legacy_rsa_unwrap(rsa_block, TL.decode)
                    p_q_inner_data = TL.decode(BytesIO(p_q_data))
                    self.auth_data.rsa_scheme = "legacy"
                logger.debug("handshake: p_q_inner_data via {s} RSA scheme", s=self.auth_data.rsa_scheme)

                _hs_require(p_q_inner_data._ in (
                    "p_q_inner_data",
                    "p_q_inner_data_dc",
                    "p_q_inner_data_temp_dc",
                ), f"Expected p_q_inner_data_*, got instead {p_q_inner_data._}")

                _hs_require(
                    p_q_inner_data.nonce == req_dh_params.nonce
                    and p_q_inner_data.server_nonce == self.auth_data.server_nonce,
                    "nonce/server_nonce in p_q_inner_data don't match the handshake",
                )

                new_nonce: bytes = p_q_inner_data.new_nonce.to_bytes(
                    256 // 8, "little", signed=False
                )
                self.auth_data.new_nonce = new_nonce

                # new_nonce_hash = hashlib.sha1(new_nonce).digest()[:128 // 8]
                logger.info("Generating safe prime...")
                self.auth_data.dh_prime, g = gen_safe_prime(2048)

                # ic(dh_prime, g)
                logger.info("Prime successfully generated")

                # Fresh random exponent for EVERY handshake, uniformly in [2, p-2], and g_a re-rolled until it
                # sits in the safe range the Telegram docs require (2^(2048-64) < g_a < p - 2^(2048-64)).
                dh_p = self.auth_data.dh_prime
                lo, hi = 2 ** (2048 - 64), dh_p - 2 ** (2048 - 64)
                while True:
                    self.auth_data.a = secrets.randbelow(dh_p - 3) + 2
                    g_a_int = pow(g, self.auth_data.a, dh_p)
                    if lo < g_a_int < hi:
                        break
                g_a = g_a_int.to_bytes(256, "big")

                # https://core.telegram.org/mtproto/auth_key#dh-key-exchange-complete
                # IMPORTANT: Apart from the conditions on the Diffie-Hellman
                # prime dh_prime and generator g, both sides are to check
                # that g, g_a and g_b are greater than 1 and less than dh_prime - 1.
                # We recommend checking that g_a and g_b are between 2^{2048-64} and dh_prime - 2^{2048-64} as well.
                # (done above for g_a; g_b is checked in set_client_DH_params)

                answer = TL.encode(
                    {
                        "_": "server_DH_inner_data",
                        "nonce": p_q_inner_data.nonce,
                        "server_nonce": self.auth_data.server_nonce,
                        "g": g,
                        "dh_prime": self.auth_data.dh_prime.to_bytes(
                            2048 // 8, "big", signed=False
                        ),
                        "g_a": g_a,
                        "server_time": int(time.time()),
                    }
                )
                self.auth_data.server_nonce_bytes = (
                    server_nonce_bytes
                ) = self.auth_data.server_nonce.to_bytes(
                    128 // 8, "little", signed=False
                )

                answer_with_hash = hashlib.sha1(answer).digest() + answer
                answer_with_hash += secrets.token_bytes(-len(answer_with_hash) % 16)
                self.auth_data.tmp_aes_key = (
                    hashlib.sha1(new_nonce + server_nonce_bytes).digest()
                    + hashlib.sha1(server_nonce_bytes + new_nonce).digest()[:12]
                )
                self.auth_data.tmp_aes_iv = (
                    hashlib.sha1(server_nonce_bytes + new_nonce).digest()[12:]
                    + hashlib.sha1(new_nonce + new_nonce).digest()
                    + new_nonce[:4]
                )
                encrypted_answer = tgcrypto.ige256_encrypt(
                    answer_with_hash,
                    self.auth_data.tmp_aes_key,
                    self.auth_data.tmp_aes_iv,
                )

                server_dh_params_ok = TL.encode(
                    {
                        "_": "server_DH_params_ok",
                        "nonce": p_q_inner_data.nonce,
                        "server_nonce": p_q_inner_data.server_nonce,
                        "encrypted_answer": encrypted_answer,
                    }
                )

                await self.conn.send(
                    bytes(8)
                    + Int64.serialize(self.msg_id(in_reply=True))
                    + Int32.serialize(len(server_dh_params_ok))
                    + server_dh_params_ok
                )
            case "set_client_DH_params":
                _hs_require(self.auth_data is not None and hasattr(self.auth_data, "tmp_aes_key"),
                            "set_client_DH_params without a finished req_DH_params")
                set_client_DH_params = obj
                _hs_require(len(set_client_DH_params.encrypted_data) >= 24 and len(set_client_DH_params.encrypted_data) % 16 == 0,
                            "bad size of the encrypted client_DH_inner_data")
                decrypted_params = tgcrypto.ige256_decrypt(
                    set_client_DH_params.encrypted_data,
                    self.auth_data.tmp_aes_key,
                    self.auth_data.tmp_aes_iv,
                )
                client_DH_inner_data = TL.decode(BytesIO(decrypted_params[20:]))
                _hs_require(hmac.compare_digest(
                    hashlib.sha1(TL.encode(client_DH_inner_data)).digest(),
                    decrypted_params[:20],
                ), "sha1 hash mismatch for client_DH_inner_data")
                _hs_require(client_DH_inner_data._ == "client_DH_inner_data", "unexpected inner data type")
                _hs_require(
                    set_client_DH_params.nonce == self.auth_data.nonce
                    and client_DH_inner_data.nonce == self.auth_data.nonce,
                    "nonce mismatch in set_client_DH_params",
                )
                _hs_require(
                    set_client_DH_params.server_nonce == self.auth_data.server_nonce
                    and client_DH_inner_data.server_nonce == self.auth_data.server_nonce,
                    "server_nonce mismatch in set_client_DH_params",
                )

                # g_b must be in the safe range, otherwise the shared key could be forced to a tiny set of values.
                dh_p = self.auth_data.dh_prime
                g_b_int = int.from_bytes(client_DH_inner_data.g_b, "big", signed=False)
                if not (2 ** (2048 - 64) < g_b_int < dh_p - 2 ** (2048 - 64)):
                    logger.warning("Client sent an unsafe g_b, aborting the handshake")
                    raise Disconnection()

                self.auth_data.auth_key = auth_key = (
                    pow(g_b_int, self.auth_data.a, dh_p)
                ).to_bytes(256, "big", signed=False)

                auth_key_digest = hashlib.sha1(auth_key).digest()
                auth_key_hash = auth_key_digest[-8:]
                auth_key_aux_hash = auth_key_digest[:8]

                # ic(shared.server_nonce_bytes, auth_key, auth_key_hash)
                # print("AUTH KEY:", auth_key.hex())
                # print("SHA1(auth_key) =", hashlib.sha1(auth_key).hexdigest())
                # ic(shared.new_nonce.hex())
                # ic(auth_key_aux_hash.hex())

                dh_gen_ok = TL.encode(
                    {
                        "_": "dh_gen_ok",
                        "nonce": client_DH_inner_data.nonce,
                        "server_nonce": self.auth_data.server_nonce,
                        "new_nonce_hash1": int.from_bytes(
                            hashlib.sha1(
                                self.auth_data.new_nonce
                                + bytes([1])
                                + auth_key_aux_hash
                            ).digest()[-16:],
                            "little",
                            signed=False,
                        ),
                    }
                )

                await self.conn.send(
                    bytes(8)
                    + Int64.serialize(self.msg_id(in_reply=True))
                    + Int32.serialize(len(dh_gen_ok))
                    + dh_gen_ok
                )

                self.auth_data.auth_key_id = read_int(auth_key_hash)
                # The salt both sides derive from the handshake nonces: a client sends its FIRST encrypted
                # message with it (Android, tdlib, tdesktop all do), so it is accepted for a while instead of
                # costing every login an extra bad_server_salt round trip.
                self.auth_data.initial_salt = bytes(
                    a ^ b for a, b in zip(self.auth_data.new_nonce[:8], self.auth_data.server_nonce_bytes[:8])
                )
                self.auth_data.initial_salt_until = int(time.time()) + self.server.HANDSHAKE_SALT_TTL
                await self.server.register_auth_key(
                    auth_key_id=self.auth_data.auth_key_id,
                    auth_key=self.auth_data.auth_key,
                    initial_salt=self.auth_data.initial_salt,
                    initial_salt_until=self.auth_data.initial_salt_until,
                )
                for _name in ("a", "new_nonce", "tmp_aes_key", "tmp_aes_iv", "dh_prime", "p", "q"):
                    self.auth_data.__dict__.pop(_name, None)
                logger.info("Auth key generation successfully completed!")
                # self.auth_key = self.auth_data.auth_key
                # self.auth_key_id = auth_key_id

                # Maybe we should keep it
                # self.auth_data = None
            case "msgs_ack":
                logger.debug("Received ack for messages {msg_ids}", msg_ids=obj.msg_ids)
            case "destroy_auth_key":
                # Sent right after the handshake on the same connection: the
                # key it refers to is the one this connection just created.
                key_id = getattr(self.auth_data, "auth_key_id", None) if self.auth_data else None
                status = "none" if key_id is None else await self.server.destroy_auth_key(key_id, self)
                res = TL.encode({"_": f"destroy_auth_key_{status}"})
                await self.conn.send(
                    bytes(8)
                    + Int64.serialize(self.msg_id(in_reply=True))
                    + Int32.serialize(len(res))
                    + res
                )
            case _:
                logger.error("Received unexpected unencrypted message {obj}", obj=obj)
                # Nothing sensible can be answered to an unencrypted constructor outside the handshake: drop the
                # connection (the client reconnects and redoes the handshake) instead of a RuntimeError that the
                # worker would log as a bug and survive.
                raise Disconnection()

    async def handle_encrypted_message(
        self, core_message: CoreMessage, session_id: int
    ):
        self.session_id = session_id
        key = self.auth_data.auth_key_id
        if self.layer is None:
            # a connection that did not announce a layer itself speaks the one its auth key announced earlier
            self.layer = self.server.layer_for_key(key)
        # A request made of constructors that only exist from layer N on (messages.sendMessage in 227, ...) proves
        # the client speaks at least N, whether or not it ever sent invokeWithLayer on this key / connection.
        hint = self._layer_hint(core_message.obj)
        if hint and hint > (self.layer or 0):
            logger.info("auth_key_id={k}: layer {h} inferred from the request's constructors (announced: {a})",
                        k=key, h=hint, a=self.layer)
            self.layer = hint
            self.server.remember_layer(key, hint)
        if self.layer is None and self.server.default_layer:
            self.layer = self.server.default_layer
        if self.server.dedup_enabled() and not await self._dedup(core_message, session_id):
            return
        # Cheap idempotent upsert - see Server.register_client. Doing this
        # per-message (rather than only once right after the handshake)
        # means a client that reconnects and resumes an existing
        # auth_key_id (no fresh handshake, e.g. app restart) still ends up
        # registered for pushes the moment it sends anything.
        await self.server.register_client(self)
        fresh_session = session_id not in self.server.sessions.get(str(self.auth_data.auth_key_id), ())
        self.server.note_session(self.auth_data.auth_key_id, session_id)
        if fresh_session and os.getenv("VELKRYN_NEW_SESSION", "1") != "0":
            # MTProto: the first message of a session this server has not seen is answered with
            # new_session_created. Official clients use it to resend whatever they sent before it
            # (msg_id < first_msg_id) and to re-sync updates; without it a client whose request was lost in a
            # reconnect keeps it "in flight" (clock icon) until the chat is reopened and forces a sync.
            try:
                await self.send(
                    TL.from_dict({
                        "_": "new_session_created",
                        "first_msg_id": core_message.message_id,
                        "unique_id": session_id,
                        "server_salt": self.server.salt_for(),
                    }),
                    session_id,
                )
            except Exception:
                logger.exception("new_session_created failed")
        tracked_ids = self.track_incoming(core_message)
        seq_error = self.update_incoming_content_related_msgs(
            cast(TL, core_message.obj), session_id, core_message.seq_no
        )
        if seq_error and os.getenv("VELKRYN_ENFORCE_SEQNO") == "1":
            await self.send(
                TL.from_dict({
                    "_": "bad_msg_notification",
                    "bad_msg_id": core_message.message_id,
                    "bad_msg_seqno": core_message.seq_no,
                    "error_code": seq_error,
                }),
                session_id,
            )
            return
        # propagate() only computes the answer(s); sending is done here
        try:
            answer = await self.propagate(core_message, session_id, just_return=True)
            if isinstance(answer, list):
                await self.send(answer, session_id)
            elif answer is not None:
                await self.send(answer, session_id, originating_request=core_message)
        except BaseException:
            # The request died (cancelled task, dropped connection, bug) before any answer was produced. Its
            # msg_id was already claimed by _dedup, so the client's retransmission - the same msg_id on its next
            # connection - would be dropped as a duplicate and the request would hang forever (a sent message
            # stuck on the clock until the chat is reopened). Release the claim of every request that has no
            # cached answer, so the retransmission is executed. An answer that WAS produced is cached before it
            # is written to the socket, so a lost answer is simply re-sent by _dedup.
            self._release_unanswered(core_message)
            raise
        self.mark_processed(tracked_ids)

    async def _dispatch(self, core_message: CoreMessage, session_id: int) -> None:
        """Run one request. Requests of a connection are served strictly in arrival order, EXCEPT that a handler
        which has to wait for somebody else (a bot answering an inline button / inline query / shipping query, see
        velkryn/utils/lane.py) hands the lane back: this method then returns while the handler keeps waiting in the
        background, and the connection reads - and answers - its next requests instead of freezing for up to
        VELKRYN_BOT_TIMEOUT seconds. The detached handler sends its own answer when it is done."""
        released = asyncio.Event()

        async def run():
            _lane.LANE_RELEASE.set(released)
            t0 = time.perf_counter()
            try:
                await self.handle_encrypted_message(core_message, session_id)
            finally:
                # diagnostics: a request that took long (or every request with VELKRYN_TRACE=1)
                dt = (time.perf_counter() - t0) * 1000
                if _TRACE or dt >= _SLOW_MS:
                    logger.log("WARNING" if dt >= _SLOW_MS else "DEBUG",
                               "RPC {s} key={k} took {ms:.0f} ms", s=_brief(core_message.obj),
                               k=getattr(self.auth_data, "auth_key_id", None), ms=dt)

        task = asyncio.ensure_future(run())
        waiter = asyncio.ensure_future(released.wait())
        try:
            await asyncio.wait({task, waiter}, return_when=asyncio.FIRST_COMPLETED)
        except BaseException:
            # the connection itself is going away (cancelled / closed): the request goes with it
            task.cancel()
            raise
        finally:
            waiter.cancel()
        if task.done():
            task.result()          # same exceptions (Disconnection, ...) as when the handler ran inline
            return
        # detached: the lane was released and the handler is still waiting
        self._detached.add(task)

        def _done(t: asyncio.Task) -> None:
            self._detached.discard(t)
            if t.cancelled():
                return
            exc = t.exception()
            if exc is None or isinstance(exc, Disconnection):
                return
            logger.error("Detached request failed: {e!r}", e=exc)

        task.add_done_callback(_done)

    @classmethod
    def _layer_hint(cls, obj, depth: int = 0) -> int:
        """Highest TL layer proven by the constructor ids of a request (invoke wrappers and containers unwrapped)."""
        if obj is None or depth > 4:
            return 0
        best = int(getattr(obj, "_layer", 0) or 0)
        name = getattr(obj, "_", "")
        if name == "msg_container":
            for inner in obj.messages:
                best = max(best, cls._layer_hint(getattr(inner, "obj", None), depth + 1))
        elif name.startswith("invoke") and getattr(obj, "query", None) is not None:
            best = max(best, cls._layer_hint(obj.query, depth + 1))
        return best

    def _release_unanswered(self, core_message: CoreMessage) -> None:
        key = getattr(self.auth_data, "auth_key_id", None)
        if key is None:
            return
        obj = core_message.obj
        ids = ([m.message_id for m in obj.messages] if getattr(obj, "_", None) == "msg_container"
               else [core_message.message_id])
        cache = self.server.answer_cache.get(key) or {}
        for mid in ids:
            if mid not in cache:
                self.server.release_msg_id(key, mid)

    @staticmethod
    def _salt_exempt(obj) -> bool:
        """auth.bindTempAuthKey is sent by every official client (tgnet: `pfsInit`, tdlib, tdesktop) in a frame whose
        server_salt AND session_id are RANDOM 64-bit values - the real DCs ignore the salt of that frame. Checking
        it here answered every bind with bad_server_salt; tgnet reacts to that by restarting the whole temp-key
        handshake (Request is bindTempAuthKey -> beginHandshake), which produces a new bind with another random
        salt -> bad_server_salt again: an endless bad_server_salt loop."""
        name = getattr(obj, "_", None)
        if name == "msg_container":
            msgs = [getattr(m, "obj", None) for m in getattr(obj, "messages", [])]
            return bool(msgs) and all(Client._salt_exempt(m) for m in msgs)
        return name in ("auth.bindTempAuthKey", "auth_bindTempAuthKey")

    def _salt_accepted(self, salt: bytes) -> bool:
        """Is `salt` (8 raw bytes from an incoming frame) one this server accepts for this connection's key?"""
        if salt in self.server.valid_salts():
            return True
        initial = getattr(self.auth_data, "initial_salt", None)
        if initial is not None and salt == initial and time.time() < getattr(self.auth_data, "initial_salt_until", 0):
            return True
        return False

    async def _read_message_timed(self):
        """read_message() with a deadline: a silent socket is dropped (pre-auth: short; with an auth key: long)."""
        keyed = getattr(self.auth_data, "auth_key_id", None) is not None
        limit = self.server.idle_timeout if keyed else self.server.preauth_timeout
        if limit <= 0:
            return await self.read_message()
        try:
            return await asyncio.wait_for(self.read_message(), limit)
        except asyncio.TimeoutError:
            logger.info("Dropping a silent connection from {ip} ({s}s)", ip=self.peer_ip, s=limit)
            raise Disconnection()

    async def recv(self):
        message = await self._read_message_timed()
        self._frames_seen += 1
        self._last_frame = "encrypted" if isinstance(message, EncryptedMessage) else "unencrypted"
        if not self._first_frame_logged:
            self._first_frame_logged = True
            logger.debug("first frame from {ip} via {t}: {k}", ip=self.peer_ip, t=type(self.conn).__name__,
                        k=("encrypted auth_key_id=%s" % message.auth_key_id) if isinstance(message, EncryptedMessage) else "unencrypted (handshake)")
        if isinstance(message, EncryptedMessage):
            # A packet with an unknown/destroyed auth_key_id is rejected in decrypt() (send_auth_key_not_found + Disconnection),
            # and a key restored from the database after a restart gets a full namespace (auth_key + auth_key_id).
            # An empty/misaligned encrypted payload (a client probing or
            # closing the socket mid-packet) can't be a real MTProto message;
            # tgcrypto raises "Data must not be empty" on it. Drop it quietly
            # instead of logging a scary traceback for every such packet.
            if (
                len(message.msg_key) != 16
                or not message.encrypted_data
                or len(message.encrypted_data) % 16
            ):
                logger.warning(
                    "Dropping malformed encrypted packet ({n} bytes)",
                    n=len(message.encrypted_data or b""),
                )
                return
            decrypted = await self.decrypt(message)
            if decrypted is None:
                return
            try:
                core_message = decrypted.to_core_message(TL)
            except InvalidConstructor as e:
                await self.reply_invalid_constructor(e, decrypted)
                return
            except (RecursionError, MemoryError):
                logger.warning("Dropping connection {ip}: request nesting too deep", ip=self.peer_ip)
                raise Disconnection()
            if _TRACE:
                logger.debug("RECV {s}", s=_brief(core_message.obj))
            if self.server.enforce_salt() and not self._salt_exempt(core_message.obj) and not self._salt_accepted(decrypted.salt):
                self._salt_rejects += 1
                # VELKRYN_STRICT_SALT=1: a wrong salt is ALWAYS answered with bad_server_salt, never let through
                if self._salt_rejects <= self.server.MAX_SALT_REJECTS or os.getenv("VELKRYN_STRICT_SALT") == "1":
                    logger.warning(
                        "bad server salt from auth_key_id={key} session={sid} (got {got}, expected {exp}, "
                        "reject #{n}) - sending bad_server_salt",
                        key=self.auth_data.auth_key_id,
                        sid=decrypted.session_id,
                        got=decrypted.salt.hex(),
                        exp=self.server.salt_for().to_bytes(8, "little", signed=True).hex(),
                        n=self._salt_rejects,
                    )
                    await self.send(
                        TL.from_dict(
                            {
                                "_": "bad_server_salt",
                                "bad_msg_id": core_message.message_id,
                                "bad_msg_seqno": core_message.seq_no,
                                "error_code": 48,
                                "new_server_salt": self.server.salt_for(),
                            }
                        ),
                        decrypted.session_id,
                    )
                    return
                logger.warning(
                    "auth_key_id={key} keeps sending a wrong salt ({n} times in a row) - letting it through",
                    key=self.auth_data.auth_key_id,
                    n=self._salt_rejects,
                )
            else:
                self._salt_rejects = 0
            if os.getenv("VELKRYN_ENFORCE_MSGID", "1") != "0":
                _created = core_message.message_id >> 32
                _now = int(time.time())
                _code = 16 if _created < _now - 300 else 17 if _created > _now + 30 else 0
                if _code:
                    logger.warning("msg_id outside the time window (code {c}) from auth_key_id={k}", c=_code, k=self.auth_data.auth_key_id)
                    await self.send(
                        TL.from_dict({
                            "_": "bad_msg_notification",
                            "bad_msg_id": core_message.message_id,
                            "bad_msg_seqno": core_message.seq_no,
                            "error_code": _code,
                        }),
                        decrypted.session_id,
                    )
                    return
            await self._dispatch(core_message, decrypted.session_id)
        elif isinstance(message, UnencryptedMessage):
            # Client msg_ids are divisible by 4. The clock is NOT checked: before the handshake a client may be
            # minutes off and learns the time from the server's answer.
            if message.message_id % 4 != 0:
                logger.warning("unencrypted message with invalid client msg_id {m} - dropping the connection",
                               m=message.message_id)
                raise Disconnection()
            try:
                decoded = TL.decode(BytesIO(message.message_data))
            except (RecursionError, MemoryError):
                raise Disconnection()
            except InvalidConstructor as e:
                logger.error("unencrypted message with unknown constructor {c:08x} - dropping the connection", c=e.cid)
                raise Disconnection()
            if _TRACE:
                logger.debug("RECV (unencrypted) {s}", s=_brief(decoded))
            await self.handle_unencrypted_message(decoded)

    def _require_auth_key(self) -> None:
        if self.auth_data.auth_key is None:
            raise RuntimeError("FATAL: self.auth_key is None")
        if self.auth_data.auth_key_id is None:
            raise RuntimeError("FATAL: self.auth_key_id is None")

    def _frame_single(
        self, obj: TL, session_id: int, originating_request: Optional[int]
    ) -> tuple[bytes, int, int]:
        """Serialize one object and pick its msg_id / seq_no. A server msg_id is 1 mod 4 for an answer to a client
        message and 3 mod 4 for an unsolicited one; it always comes from the connection's monotonic generator
        (deriving it from the request's msg_id could go backwards when the client's clock is off, and two
        non-content-related answers to one request would have collided)."""
        serialized = TL.encode(obj)
        content = self.is_content_related(obj)
        msg_id = self.msg_id(in_reply=originating_request is not None)
        seq_no = self.get_outgoing_seq_no(obj, session_id)
        self._remember_sent(msg_id, seq_no, serialized, originating_request, content)
        return serialized, msg_id, seq_no

    def _frame_container(
        self, items: list[tuple[TL, Optional[CoreMessage]]], session_id: int
    ) -> tuple[bytes, int, int]:
        """Serialize several (object, originating request or None) pairs into one msg_container."""
        inner: list[bytes] = []
        for obj, originating_request in items:
            serialized = TL.encode(obj)
            content = self.is_content_related(obj)
            msg_id = self.msg_id(in_reply=originating_request is not None)
            seq_no = self.get_outgoing_seq_no(obj, session_id)
            self._remember_sent(
                msg_id,
                seq_no,
                serialized,
                originating_request.message_id if originating_request is not None else None,
                content,
            )
            inner.append(
                Int64.serialize(msg_id) + Int32.serialize(seq_no) + Int32.serialize(len(serialized)) + serialized
            )
        container = TL.from_dict({"_": "msg_container", "messages": inner})
        serialized = TL.encode(container)
        # The container is its own message: a fresh msg_id (not the last inner one - the client would drop it as
        # a duplicate) and an even seq_no (containers are not content-related).
        msg_id = self.msg_id(in_reply=False)
        seq_no = self.get_outgoing_seq_no(container, session_id)
        return serialized, msg_id, seq_no

    async def encrypt_single(
        self, obj: TL, session_id: int, originating_request: Optional[int] = None
    ) -> bytes:
        """Frame and encrypt one object (an answer to `originating_request`, or an unsolicited push if None)."""
        return await self.encrypt(obj, session_id, originating_request)

    async def encrypt_container(
        self, items: list[tuple[TL, Optional[CoreMessage]]], session_id: int
    ) -> bytes:
        """Frame and encrypt several (object, originating request or None) pairs as one msg_container."""
        return await self.encrypt(items, session_id)

    async def encrypt(
        self,
        objects: TL | list[tuple[TL, CoreMessage]],
        session_id: int,
        originating_request: Optional[int] = None,
    ) -> bytes:
        # Everything below is serialized for THIS connection: a layer-224 client gets the layer-224
        # constructors, a 223 (or not yet known) one the classic schema - see velkryn/tl/layers.py.
        with tl_layers.encode_layer(self.layer):
            return await self._encrypt_for_layer(objects, session_id, originating_request)

    async def _encrypt_for_layer(
        self,
        objects: TL | list[tuple[TL, CoreMessage]],
        session_id: int,
        originating_request: Optional[int] = None,
    ) -> bytes:
        self._require_auth_key()
        if isinstance(objects, TL):
            serialized, msg_id, seq_no = self._frame_single(objects, session_id, originating_request)
        else:
            serialized, msg_id, seq_no = self._frame_container(objects, session_id)
        result = self._seal(serialized, msg_id, seq_no, session_id)
        if _TRACE:
            logger.debug("SEND key={k} layer={l} announced={a} {t} msg_id={m} {n} bytes",
                         k=getattr(self.auth_data, "auth_key_id", None), l=tl_layers.effective_layer(self.layer), a=self.layer,
                         t=[getattr(o, "_", "?") for o in ([objects] if isinstance(objects, TL) else [x[0] for x in objects])],
                         m=msg_id, n=len(result))
        return result

    def _seal(self, serialized: bytes, msg_id: int, seq_no: int, session_id: int) -> bytes:
        """Wrap an already serialized TL object into an encrypted MTProto 2.0
        frame (server -> client)."""
        data = (
            Int64.serialize(self.server.salt_for(self.auth_data.auth_key_id))
            + Int64.serialize(session_id)
            + Int64.serialize(msg_id)
            + seq_no.to_bytes(4, "little", signed=False)
            + len(serialized).to_bytes(4, "little", signed=False)
            + serialized
        )

        padding = os.urandom(-(len(data) + 12) % 16 + 12)

        # 96 = 88 + 8 (8 = incoming message (server message); 0 = outgoing (client message))
        msg_key_large = hashlib.sha256(
            self.auth_data.auth_key[96 : 96 + 32] + data + padding
        ).digest()
        msg_key = msg_key_large[8:24]
        # ic(self.auth_key[96:96 + 32])
        aes_key, aes_iv = kdf(self.auth_data.auth_key, msg_key, False)

        result = (
            Int64.serialize(self.auth_data.auth_key_id)
            + msg_key
            + tgcrypto.ige256_encrypt(data + padding, aes_key, aes_iv)
        )
        return result

    async def send_auth_key_not_found(self):
        """Send the real MTProto transport-level "auth key not found"
        signal: for the (default, most common) TCP Full transport this is
        a raw 12-byte frame - the length, seq and body fields of a normal
        packet all carrying the same negative error code (-404) - which
        Telethon (and other well-behaved clients) specifically detect and
        surface as AuthKeyNotFound, rather than a generic broken response.
        See https://core.telegram.org/mtproto#tcp-transport and
        Telethon's telethon/network/connection/tcpfull.py:read_packet.

        Other transports (abridged/intermediate/obfuscated) don't have a
        stream we can safely bypass their framing on here, so for those we
        just fall through to a clean disconnect - not as informative to
        the client, but at least not a server-side crash.
        """
        stream = getattr(self.conn, "stream", None)
        if stream is None:
            return
        try:
            error_code = (-404).to_bytes(4, "little", signed=True)
            if type(self.conn).__name__ == "TCPFull":
                stream.write(error_code * 3)  # length, seq, body - all -404
                await stream.drain()
            else:
                # Abridged / Intermediate / Padded / Obfuscated: the error is a normal 4-byte transport frame and MUST go
                # through the transport (obfuscation = AES-CTR over the whole stream). Raw bytes written to the socket
                # here were garbage for the Android client (it uses Obfuscated), so it could not recover and the
                # connection died with a bare "Client disconnected".
                await self.conn.send(error_code)
        except Exception:
            logger.exception("Failed to send auth-key-not-found error frame")

    async def decrypt(self, message: EncryptedMessage) -> DecryptedMessage | None:
        # A connection normally carries exactly one auth key, but a packet may arrive with a *different*
        # auth_key_id: decrypting it with the cached `self.auth_data` would yield random bytes that surface as
        # bogus "Invalid constructor" errors of hundreds of bytes. Re-resolve the key whenever the id changes.
        current_id = getattr(self.auth_data, "auth_key_id", None) if self.auth_data is not None else None
        # `not in server.auth_keys`: the key was destroyed (destroy_auth_key)
        # while this connection still held it - re-resolve, which fails.
        if (
            self.auth_data is None
            or current_id != message.auth_key_id
            or message.auth_key_id not in self.server.auth_keys
        ):
            got = await self.server.get_auth_key(message.auth_key_id)
            if got is None:
                logger.info("Unknown auth_key_id {k} ({t}): sent -404, the client will redo the handshake",
                            k=message.auth_key_id, t=type(self.conn).__name__)
                # Unknown auth_key_id (data/ wiped, stray connection): tell the
                # client with the real MTProto "auth key not found" signal so
                # it redoes the handshake, instead of hanging.
                await self.send_auth_key_not_found()
                raise Disconnection()
            auth_key, auth_data = got
            if current_id is not None:
                logger.warning(
                    "auth_key_id changed on a live connection ({old} -> {new}); switching key",
                    old=current_id,
                    new=message.auth_key_id,
                )
            self.auth_data = auth_data

        if (
            len(message.msg_key) != 16
            or not message.encrypted_data
            or len(message.encrypted_data) % 16
        ):
            logger.warning(
                "decrypt: dropping malformed packet (msg_key={k} bytes, data={n} bytes)",
                k=len(message.msg_key),
                n=len(message.encrypted_data),
            )
            return None

        aes_key, aes_iv = kdf(self.auth_data.auth_key, message.msg_key, True)

        try:
            plain = tgcrypto.ige256_decrypt(message.encrypted_data, aes_key, aes_iv)
        except ValueError as e:
            logger.warning("decrypt: tgcrypto rejected packet: {e}", e=e)
            return None

        # MTProto 2.0: msg_key = sha256(auth_key[88:120] + plaintext + padding)[8:24]
        # (x = 0 for client -> server). A mismatch means wrong key / corrupted
        # or desynchronised packet: drop it rather than parse garbage.
        key_part = self.auth_data.auth_key[88 : 88 + 32]

        def _msg_key_of(buf: bytes) -> bytes:
            return hashlib.sha256(key_part + buf).digest()[8:24]

        if not hmac.compare_digest(_msg_key_of(plain), message.msg_key):
            # AES-IGE decryption is causal (plaintext block i only needs
            # ciphertext blocks i and i-1), so if the transport handed us
            # extra trailing bytes (padding that wasn't stripped, a coalesced
            # frame), the *prefix* of `plain` is still correct. Look for the
            # cut point at which the msg_key verifies; a match is
            # cryptographic proof it is the client's real packet.
            recovered = None
            for end in range(len(plain) - 16, max(31, len(plain) - 16 * 64), -16):
                if hmac.compare_digest(_msg_key_of(plain[:end]), message.msg_key):
                    recovered = end
                    break
            if recovered is None:
                logger.warning(
                    "msg_key mismatch for auth_key_id={id}: {n} ciphertext bytes, transport={tr}, "
                    "head={head} - dropping packet",
                    id=message.auth_key_id,
                    n=len(message.encrypted_data),
                    tr=type(self.conn).__name__,
                    head=message.encrypted_data[:8].hex(),
                )
                return None
            logger.warning(
                "recovered packet by trimming {k} trailing byte(s) the transport delivered "
                "(transport={tr})",
                k=len(plain) - recovered,
                tr=type(self.conn).__name__,
            )
            plain = plain[:recovered]

        decypted = BytesIO(plain)
        salt = decypted.read(8)  # Salt
        session_id = read_int(decypted.read(8))
        message_id = read_int(decypted.read(8))
        seq_no = read_int(decypted.read(4))
        message_data_length = read_int(decypted.read(4))
        return DecryptedMessage(
            salt,
            session_id,
            message_id,
            seq_no,
            decypted.read(message_data_length),
            decypted.read(),
        )

    async def reply_invalid_constructor(
        self, e: InvalidConstructor, decrypted: DecryptedMessage
    ):
        formatted = f"{e.cid:x}".zfill(8).upper()
        logger.error(
            "Invalid constructor: {formatted} (message_id={message_id})",
            formatted=formatted,
            message_id=decrypted.message_id,
        )
        # The id alone doesn't say which method it is (it isn't in this
        # server's schema). Dump the head of the request so it can be
        # identified: wrappers (invokeWithLayer/initConnection) come first,
        # the unknown method's own bytes follow.
        logger.error(
            "Unknown request payload ({n} bytes), first 160 as hex: {hex}",
            n=len(decrypted.message_data),
            hex=decrypted.message_data[:160].hex(),
        )

        await self.conn.send(
            await self.encrypt(
                TL.from_dict(
                    {
                        "_": "rpc_result",
                        "req_msg_id": decrypted.message_id,
                        "result": TL.from_dict(
                            {
                                "_": "rpc_error",
                                "error_code": 400,
                                "error_message": f"INPUT_CONSTRUCTOR_INVALID_{formatted}",
                            }
                        ),
                    }
                ),
                session_id=decrypted.session_id,
                originating_request=decrypted.message_id,
            )
        )

    async def ping_worker(self):
        while True:
            await asyncio.sleep(10)
            logger.debug("Sending ping...")

            await self.send(
                TL.from_dict(
                    {
                        "_": "ping",
                        "ping_id": int.from_bytes(os.urandom(4), "big"),
                    }
                )
            )

    @logger.catch
    async def worker(self):
        ping = None
        try:
            pre = self.server.preauth_timeout
            self.conn = await (asyncio.wait_for(self.conn.init(), pre) if pre > 0 else self.conn.init())
            # ping = asyncio.create_task(self.ping_worker())

            while True:
                try:
                    await self.recv()
                    if self._closing:
                        raise Disconnection()
                except AssertionError:
                    logger.exception("Unexpected failed assertion", backtrace=True)
                except Disconnection:
                    raise
                except InvalidConstructor as e:
                    # encrypted requests are answered with INPUT_CONSTRUCTOR_INVALID_<id> in recv() /
                    # reply_invalid_constructor(); anything that still gets here has no request to answer
                    logger.error("Invalid constructor {c:08x} outside a request", c=e.cid)
                except (OSError, asyncio.IncompleteReadError):
                    # Broken pipe / connection reset / EOF: socket is dead,
                    # retrying recv() would loop forever on the same error.
                    raise Disconnection()
                except Exception as e:
                    logger.exception("Unexpected error", backtrace=True)
        except asyncio.TimeoutError:
            logger.info("Client {ip} sent no transport init in time", ip=self.peer_ip)
        except Disconnection:
            logger.info("Client disconnected: layer={l} key={k} frames={n} last={last}", l=self.layer,
                        k=getattr(self.auth_data, "auth_key_id", None), n=self._frames_seen, last=self._last_frame)

            # import traceback
            # traceback.print_exc()
        finally:
            # Cleanup tasks: client disconnected, or an error occurred
            if ping is not None:
                ping.cancel()
            if self._disconnect_timer is not None:
                self._disconnect_timer.cancel()
            for t in list(self._detached):
                t.cancel()
            await self.server.unregister_client(self)
            self.server._conn_release(self.peer_ip)
            self.peer_ip = None
            try:
                await asyncio.wait_for(self.conn.close(), 5)
            except Exception:
                pass

    @staticmethod
    def is_content_related(obj: TL) -> bool:
        # Service messages that do NOT count towards the content-related seq_no sequence (MTProto spec +
        # reference velkryn's is_id_strictly_not_content_related). Everything else - actual RPC results,
        # updates, pushes to other sessions, etc. - IS content-related.
        return obj._ not in [
            "ping", "ping_delay_disconnect", "pong", "http_wait", "msgs_ack", "msg_container", "bad_server_salt",
            "bad_msg_notification",
        ]

    def msg_id(self, in_reply: bool) -> int:
        # credits to pyrogram
        # about msg_id:
        # https://core.telegram.org/mtproto/description#message-identifier-msg-id
        # Client message identifiers are divisible by 4, server message
        # identifiers modulo 4 yield 1 if the message is a response to
        # a client message, and 3 otherwise.

        now = int(time.time())
        self._msg_id_offset = (
            (self._msg_id_offset + 4) if now == self._msg_id_last_time else 0
        )
        msg_id = (now * 2**32) + self._msg_id_offset + (1 if in_reply else 3)
        self._msg_id_last_time = now

        assert msg_id % 4 in [1, 3], f"Invalid server msg_id: {msg_id}"
        return msg_id

    _MAX_SEQ_SESSIONS = 64

    @classmethod
    def _bump_counter(cls, counters: dict[int, int], session_id: int, by: int = 1) -> None:
        counters[session_id] = counters.get(session_id, 0) + by
        while len(counters) > cls._MAX_SEQ_SESSIONS:
            counters.pop(next(iter(counters)))

    # service messages whose seq_no parity differs between official clients / spec readings
    _PARITY_AMBIGUOUS = frozenset({
        "ping", "ping_delay_disconnect", "pong", "http_wait", "msgs_ack", "msg_container",
        "destroy_session", "get_future_salts", "msg_resend_req", "msg_resend_ans_req", "msgs_state_req",
        "msgs_state_info", "msgs_all_info", "msg_detailed_info", "msg_new_detailed_info", "rpc_drop_answer",
        "new_session_created", "future_salts",
    })

    def update_incoming_content_related_msgs(self, obj: TL, session_id: int, seq_no: int) -> int:
        """Count the content-related messages received in `session_id` and validate the client's seq_no
        (https://core.telegram.org/mtproto/service_messages_about_messages#notice-of-ignored-error-message).
        Returns 0 or a bad_msg_notification code: 35 (odd seq_no expected, even received) / 34 (even expected,
        odd received) - the parity errors, which are reliable. 'Too low' / 'too high' (32 / 33) are only logged:
        official clients share one seq_no sequence between connections, so a fresh connection legitimately starts
        far from this connection's own count. Rejecting is opt-in (VELKRYN_ENFORCE_SEQNO=1)."""
        if getattr(obj, "_", None) == "msg_container":
            items = [(m.obj, getattr(m, "seq_no", None)) for m in obj.messages]
        else:
            items = [(obj, seq_no)]
        count = self._incoming_content_related_msgs.get(session_id, 0)
        code = 0
        bad_type = None
        for o, sn in items:
            content = self.is_content_related(o)
            if sn is not None:
                if getattr(o, "_", None) in self._PARITY_AMBIGUOUS:
                    pass  # clients disagree on the parity of these service messages: accept either
                elif content and sn % 2 == 0:
                    code = code or 35
                    bad_type = bad_type or getattr(o, "_", type(o).__name__)
                elif not content and sn % 2 == 1:
                    code = code or 34
                    bad_type = bad_type or getattr(o, "_", type(o).__name__)
                else:
                    expected = count * 2 + (1 if content else 0)
                    if sn != expected:
                        logger.debug("seq_no {got} {rel} expected {exp} (session {s})",
                                     got=sn, rel="too low, below" if sn < expected else "too high, above",
                                     exp=expected, s=session_id)
            if content:
                count += 1
        self._incoming_content_related_msgs[session_id] = count
        while len(self._incoming_content_related_msgs) > self._MAX_SEQ_SESSIONS:
            self._incoming_content_related_msgs.pop(next(iter(self._incoming_content_related_msgs)))
        if code:
            logger.warning("invalid seq_no parity (code {c}) in session {s}, message type {t}", c=code, s=session_id, t=bad_type)
        return code

    def get_outgoing_seq_no(self, obj: TL, session_id: int) -> int:
        ret = self._outgoing_content_related_msgs.get(session_id, 0) * 2
        if self.is_content_related(obj):
            self._bump_counter(self._outgoing_content_related_msgs, session_id)
            ret += 1
        return ret

    @staticmethod
    def _journal(result) -> None:
        """Every updates envelope that leaves the server (as an RPC result or a
        push) is scanned once for channel pts events, see db.journal_channel_updates."""
        try:
            db.journal_channel_updates(result)
        except Exception:
            logger.exception("channel pts journal failed")

    async def _run_handler(self, rpc, request: CoreMessage, session_id: int):
        """Run one RPC handler. If it blows up, answer with an rpc_error
        instead of silently dropping the request: with no reply at all the
        official client waits forever (an endless spinner in the profile's
        "Posts" list etc.), with an error it stops loading and can retry."""
        token = CURRENT_SESSION_ID.set(session_id)
        _name = _brief(request.obj)
        _t0 = time.time()
        logger.info("rpc -> {n} msg_id={m} session={s}", n=_name, m=request.message_id, s=session_id)
        # watchdog: a handler that never returns blocks this connection's lane, so every later request (a sent
        # message on the clock) hangs without a single log line. Name the culprit while it is still stuck.
        _wd = asyncio.get_running_loop().call_later(
            5, lambda: logger.warning("rpc {n} msg_id={m} STILL RUNNING after 5s - it blocks this connection",
                                      n=_name, m=request.message_id))
        try:
            result = await rpc(self, request, session_id)
            logger.info("rpc <- {n} msg_id={m} handler done in {t:.2f}s", n=_name, m=request.message_id, t=time.time() - _t0)
            if result is not None and result is not False and not isinstance(result, bool):
                for _flt in self.server.result_filters.get(getattr(request.obj, "_", ""), ()):
                    try:
                        result = _flt(self, request, result)
                    except Exception:
                        logger.exception("result filter for {n} failed", n=getattr(request.obj, "_", "?"))
                result = tl_layers.adapt_result(getattr(request.obj, "_", ""), result, self.layer)
                import velkryn.methods.messages.monoforum as _monoforum

                result = _monoforum.attach_companions(result, self)
            return result
        except (Disconnection, asyncio.CancelledError):
            raise
        except Exception:
            logger.exception("Handler for {name} failed", name=getattr(request.obj, "_", "?"))
            return TL.from_dict(
                {
                    # 4xx on purpose: clients retry a 5xx forever.
                    "_": "rpc_error",
                    "error_code": 400,
                    "error_message": "INTERNAL_SERVER_ERROR",
                }
            )
        finally:
            _wd.cancel()
            CURRENT_SESSION_ID.reset(token)

    async def propagate(
        self, request: CoreMessage, session_id: int, just_return: bool = False
    ):
        if request.obj._ == "msg_container":
            results = []
            if len(request.obj.messages) > 1020:
                raise Disconnection()
            for msg in request.obj.messages:
                msg: CoreMessage
                if msg.obj._ == "msg_container":      # nested containers are not allowed (amplification)
                    continue
                handlers = self.server.handlers.get(msg.obj._, [])

                result = None
                if msg.obj._ == "invalid_constructor":
                    formatted = f"{msg.obj._cid:x}".zfill(8).upper()
                    logger.error("Invalid constructor in container: {f}", f=formatted)
                    result = TL.from_dict(
                        {
                            "_": "rpc_error",
                            "error_code": 400,
                            "error_message": f"INPUT_CONSTRUCTOR_INVALID_{formatted}",
                        }
                    )
                    handlers = []
                for rpc in handlers:
                    result = await self._run_handler(rpc, msg, session_id)
                    if result is None:
                        continue
                    elif isinstance(result, dict):
                        result = TL.from_dict(result)
                    elif isinstance(result, (list, tuple)):
                        # handler returned a bare Vector<X>
                        result = TL.from_dict({"_": "vector", "data": list(result)})
                    break

                if result is None:
                    logger.error("No handler found for {name}", name=msg.obj._)
                    result = TL.from_dict(
                        {
                            "_": "rpc_error",
                            "error_code": 501,
                            "error_message": f"Not implemented: {msg.obj._}",
                        }
                    )
                if result is False:
                    continue

                self._journal(result)
                if result._ not in self.BARE_RESPONSES:
                    result = TL.from_dict(
                        {
                            "_": "rpc_result",
                            "req_msg_id": msg.message_id,
                            "result": result,
                        }
                    )
                results.append((result, msg))

            if not results:
                # invokeWith_*
                logger.warning("Empty msg_container, returning...")
                return

            if just_return:
                return results
            await self.send(results, session_id)
        else:
            handlers = self.server.handlers.get(request.obj._, [])

            result = None
            for rpc in handlers:
                result = await self._run_handler(rpc, request, session_id)

                if result is None:
                    continue
                elif isinstance(result, dict):
                    result = TL.from_dict(result)
                elif isinstance(result, (list, tuple)):
                    # handler returned a bare Vector<X>
                    result = TL.from_dict({"_": "vector", "data": list(result)})
                break

            if result is None:
                logger.error("No handler found for {name}", name=request.obj._)
                result = TL.from_dict(
                    {
                        "_": "rpc_error",
                        "error_code": 501,
                        "error_message": f"Not implemented: {request.obj._}",
                    }
                )
            if result is False:
                if request.obj._ not in ("msgs_ack", "ping", "ping_delay_disconnect", "http_wait", "destroy_session"):
                    logger.warning("rpc {name} msg_id={m}: handler returned False - NO reply is sent", name=request.obj._, m=request.message_id)
                return

            self._journal(result)
            if result._ not in self.BARE_RESPONSES:
                result = TL.from_dict(
                    {
                        "_": "rpc_result",
                        "req_msg_id": request.message_id,
                        "result": result,
                    }
                )

            if just_return:
                return result

            await self.send(
                result,
                session_id,
                originating_request=request,
            )
