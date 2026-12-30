"""TL layer 231 (schema: tools/resources/layer231.tl, delta over 229; full official schema: api_layer_231.tl).

Changed - implemented (same handlers, adapted):
  auth.initFirebasePnvLogin(except_ids)           layer229.py (new id, extra optional field is ignored)
  messages.acceptUrlAuth(tonconnect_session)      url_auth.py (new id; the TON Connect session is ignored)
  updates.getDifference                           same fields, new id only
  bots.checkUsername(additional)                  layer224.py (same availability check)
  bots.setCustomVerification(custom_description)  TextWithEntities -> text (bots.py)
  botVerification.description / botVerifierSettings.custom_description   TextWithEntities (str -> textWithEntities in tl/layers.py)
  urlAuthResultRequest(request_wallet, tc_session_id, tc_client_id)      optional fields (not set)
  username.deletable / username.expired           fields (api.tl, api_tl.py)

New - REAL (batch 2): auth.cancelWebTokenAuthorization, payments.getCurrencyRates, payments.getOnramp{Providers,BaseCurrencies,Availability,Limits,Quote}
  (VELKRYN_ONRAMP=1 enables, VELKRYN_TON_USD sets the price), wallet.getState / getUserAddresses / getTransactions / ByIDs / ByMsgHash /
  getProofChallenge (tables wallet_accounts, wallet_transactions, wallet_proof_challenges).
New - REAL: bots.addUsername / removeUsername (bots.py), wallet.tonConnect* (9 methods: sessions, key, connect result,
  pending / claim / response, next event id, close; layer231.py, tables ton_connect_sessions / ton_connect_requests).
New - REAL (batch 3, no stubs left): payments.createOnrampSession, toncenter.performApiRequest / getStreamingUrl,
  wallet.replaceWallet / exportSecretPhrase / fetchEncryptedSecretPhrasePart / enableBackup / disableBackup / getBackupHolderDcs /
  sendTransfer / getGaslessInfo / getExistingWaltBalance / getNfts (custodial internal wallet, see end of register()).
"""
from __future__ import annotations

import os
import time

import velkryn.db as db
from velkryn import wallet_core as wc


def _err(code, msg):
    return {"_": "rpc_error", "error_code": code, "error_message": msg}


def _empty_updates():
    return {"_": "updates", "updates": [], "users": [], "chats": [], "date": int(time.time()), "seq": 0}


def register(pilt, helpers) -> None:
    cu_raw = helpers.current_user
    import math
    import re as _re
    import hmac as _hmac
    from collections import defaultdict, deque
    _rl_hits = defaultdict(deque)

    def rate_ok(key, limit, window):
        """Sliding-window limiter (per process). False = over the limit."""
        now = time.monotonic()
        q = _rl_hits[key]
        while q and q[0] < now - window:
            q.popleft()
        if len(q) >= limit:
            return False
        q.append(now)
        if len(_rl_hits) > 20000:                                # bound memory
            for k in [k for k, v in _rl_hits.items() if not v or v[-1] < now - 3600]:
                _rl_hits.pop(k, None)
        return True

    cu = cu_raw

    def _is_bot(me):
        try:
            return bool(me["bot"])
        except (KeyError, IndexError, TypeError):
            return False

    unauth = helpers.AUTH_KEY_UNREGISTERED
    on = pilt.on_message

    true = lambda o: {"_": "boolTrue"}
    unavailable = lambda o: _err(400, "WALLET_UNAVAILABLE")

    # ---- auth / bots
    # bots.addUsername / removeUsername: real, see velkryn/methods/bots/bots.py

    # (batch 3 is implemented at the end of register())

    # ---- wallet: TON Connect sessions - real (tables ton_connect_sessions / ton_connect_requests).
    # No wallet / bridge backend: the manifest is not fetched (name = host of the manifest url), requests are queued by
    # whoever inserts them into ton_connect_requests (dapp bridge), the wallet side claims / answers them here.
    import json as _json
    from urllib.parse import urlparse

    db_ = db.get_conn()
    db_.executescript("""
        CREATE TABLE IF NOT EXISTS ton_connect_sessions (
            id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, dapp_client_id TEXT NOT NULL, manifest_url TEXT NOT NULL,
            client_id TEXT, nonce BLOB NOT NULL, challenge BLOB, pending INTEGER NOT NULL DEFAULT 1,
            closing INTEGER NOT NULL DEFAULT 0, closed INTEGER NOT NULL DEFAULT 0, next_event INTEGER NOT NULL DEFAULT 1,
            connect_body BLOB, date INTEGER NOT NULL);
        CREATE INDEX IF NOT EXISTS idx_tcs_user ON ton_connect_sessions(user_id);
        CREATE TABLE IF NOT EXISTS ton_connect_requests (
            session_id INTEGER NOT NULL, msg_id INTEGER NOT NULL, body BLOB NOT NULL, expires INTEGER NOT NULL,
            topic TEXT, trace_id TEXT, state INTEGER NOT NULL DEFAULT 0, response BLOB, PRIMARY KEY (session_id, msg_id));
    """)
    db_.commit()

    def _sess(me, sid):
        r = db_.execute("SELECT * FROM ton_connect_sessions WHERE id=? AND user_id=?", (int(sid), me["id"])).fetchone()
        return r

    def _sess_tl(r):
        host = urlparse(r["manifest_url"]).netloc or r["manifest_url"]
        d = {"_": "tonConnectSession", "pending": bool(r["pending"]), "closing": bool(r["closing"]), "closed": bool(r["closed"]),
             "id": r["id"], "dapp_client_id": r["dapp_client_id"], "nonce": bytes(r["nonce"]), "date": r["date"],
             "manifest": {"_": "tonConnectManifest", "url": r["manifest_url"], "name": host}}
        if r["client_id"]:
            d["client_id"] = r["client_id"]
        return d

    def tc(name):
        def deco(fn):
            @on(name)
            async def handler(client, request, session_id):
                me = cu(client)
                if me is None:
                    return unauth
                if _is_bot(me) and not name.startswith("auth."):
                    return _err(400, "BOT_METHOD_INVALID")
                return fn(me, request.obj)
            return handler
        return deco

    @tc("wallet.tonConnectCreateSession")
    def tc_create(me, o):
        url = (o.manifest_url or "").strip()
        if not o.dapp_client_id or len(o.dapp_client_id) > 128 or not url.lower().startswith(("https://", "http://")) or len(url) > 1024:
            return _err(400, "TON_CONNECT_PARAMS_INVALID")
        if not rate_ok(("tcs", me["id"]), 20, 60):
            return _err(420, "FLOOD_WAIT_30")
        db_.execute("DELETE FROM ton_connect_requests WHERE session_id IN (SELECT id FROM ton_connect_sessions WHERE closed=1 AND date<?)", (int(time.time()) - 86400,))
        db_.execute("DELETE FROM ton_connect_sessions WHERE closed=1 AND date<?", (int(time.time()) - 86400,))
        if db_.execute("SELECT COUNT(*) FROM ton_connect_sessions WHERE user_id=?", (me["id"],)).fetchone()[0] >= 200:
            return _err(400, "TON_CONNECT_TOO_MANY_SESSIONS")
        if db_.execute("SELECT COUNT(*) FROM ton_connect_sessions WHERE user_id=? AND closed=0", (me["id"],)).fetchone()[0] >= 50:
            return _err(400, "TON_CONNECT_TOO_MANY_SESSIONS")
        sid = int.from_bytes(os.urandom(8), "big") >> 1
        db_.execute("INSERT INTO ton_connect_sessions (id, user_id, dapp_client_id, manifest_url, nonce, date) VALUES (?,?,?,?,?,?)",
                    (sid, me["id"], o.dapp_client_id, url, os.urandom(32), int(time.time())))
        db_.commit()
        return _sess_tl(_sess(me, sid))

    @tc("wallet.tonConnectRegisterKey")
    def tc_register(me, o):
        r = _sess(me, o.session_id)
        if r is None or r["closed"]:
            return _err(400, "TON_CONNECT_SESSION_INVALID")
        if not o.client_id or len(o.client_id) > 128:
            return _err(400, "TON_CONNECT_PARAMS_INVALID")
        ch = os.urandom(32)
        db_.execute("UPDATE ton_connect_sessions SET client_id=?, challenge=?, next_event=next_event+1 WHERE id=?",
                    (o.client_id, ch, r["id"]))
        db_.commit()
        return {"_": "wallet.tonConnectChallenge", "challenge": ch, "event_id": r["next_event"]}

    @tc("wallet.tonConnectSubmitConnectResult")
    def tc_connect_result(me, o):
        r = _sess(me, o.session_id)
        if r is None or r["closed"]:
            return _err(400, "TON_CONNECT_SESSION_INVALID")
        if getattr(o, "error", False):
            db_.execute("UPDATE ton_connect_sessions SET closed=1, pending=0, connect_body=? WHERE id=?", (o.body, r["id"]))
        else:
            if not r["challenge"] or not _hmac.compare_digest(bytes(o.challenge_answer or b""), bytes(r["challenge"])):
                return _err(400, "TON_CONNECT_CHALLENGE_INVALID")
            db_.execute("UPDATE ton_connect_sessions SET pending=0, connect_body=? WHERE id=?", (o.body, r["id"]))
        db_.commit()
        return {"_": "boolTrue"}

    @tc("wallet.tonConnectNextEventId")
    def tc_next_event(me, o):
        r = _sess(me, o.session_id)
        if r is None:
            return _err(400, "TON_CONNECT_SESSION_INVALID")
        db_.execute("UPDATE ton_connect_sessions SET next_event=next_event+1 WHERE id=?", (r["id"],))
        db_.commit()
        return {"_": "tonConnectNextEventId", "event_id": r["next_event"]}

    @tc("wallet.tonConnectGetSessions")
    def tc_sessions(me, o):
        rows = db_.execute("SELECT * FROM ton_connect_sessions WHERE user_id=? AND closed=0 ORDER BY date DESC", (me["id"],)).fetchall()
        return {"_": "wallet.tonConnectSessions", "sessions": [_sess_tl(r) for r in rows]}

    @tc("wallet.tonConnectCloseSession")
    def tc_close(me, o):
        r = _sess(me, o.session_id)
        if r is None:
            return _err(400, "TON_CONNECT_SESSION_INVALID")
        db_.execute("UPDATE ton_connect_sessions SET closed=1, closing=0 WHERE id=?", (r["id"],))
        db_.commit()
        return {"_": "boolTrue"}

    @tc("wallet.tonConnectGetPending")
    def tc_pending(me, o):
        sid, dapp = getattr(o, "session_id", None), getattr(o, "dapp_client_id", None)
        if sid is not None:
            r = _sess(me, sid)
        elif dapp:
            r = db_.execute("SELECT * FROM ton_connect_sessions WHERE user_id=? AND dapp_client_id=? AND closed=0 "
                            "ORDER BY date DESC LIMIT 1", (me["id"], dapp)).fetchone()
        else:
            return _err(400, "TON_CONNECT_PARAMS_INVALID")
        if r is None:
            return _err(400, "TON_CONNECT_SESSION_INVALID")
        reqs = db_.execute("SELECT * FROM ton_connect_requests WHERE session_id=? AND state=0 AND expires>? ORDER BY msg_id",
                           (r["id"], int(time.time()))).fetchall()
        out = []
        for q in reqs:
            d = {"_": "tonConnectRequest", "session_id": q["session_id"], "msg_id": q["msg_id"], "body": bytes(q["body"]),
                 "expires": q["expires"]}
            if q["topic"]:
                d["topic"] = q["topic"]
            if q["trace_id"]:
                d["trace_id"] = q["trace_id"]
            out.append(d)
        return {"_": "wallet.tonConnectPending", "session": _sess_tl(r), "requests": out}

    @tc("wallet.tonConnectClaimRequest")
    def tc_claim(me, o):
        r = _sess(me, o.session_id)
        if r is None:
            return _err(400, "TON_CONNECT_SESSION_INVALID")
        q = db_.execute("SELECT state FROM ton_connect_requests WHERE session_id=? AND msg_id=?", (r["id"], o.msg_id)).fetchone()
        if q is None or q["state"] != 0:
            return _err(400, "TON_CONNECT_REQUEST_INVALID")
        db_.execute("UPDATE ton_connect_requests SET state=? WHERE session_id=? AND msg_id=?",
                    (2 if getattr(o, "declined", False) else 1, r["id"], o.msg_id))
        db_.commit()
        return {"_": "boolTrue"}

    @tc("wallet.tonConnectSubmitResponse")
    def tc_response(me, o):
        r = _sess(me, o.session_id)
        if r is None:
            return _err(400, "TON_CONNECT_SESSION_INVALID")
        q = db_.execute("SELECT state FROM ton_connect_requests WHERE session_id=? AND msg_id=?", (r["id"], o.msg_id)).fetchone()
        if q is None or q["state"] not in (0, 1):
            return _err(400, "TON_CONNECT_REQUEST_INVALID")
        db_.execute("UPDATE ton_connect_requests SET state=3, response=? WHERE session_id=? AND msg_id=?", (o.body, r["id"], o.msg_id))
        db_.commit()
        return {"_": "boolTrue"}

    # ---- batch 2 (real): web token cancel, currency rates, onramp quotes, wallet state / addresses / transactions / proof
    # Rates: price of 1 TON in each currency (static table; VELKRYN_TON_USD overrides the USD price, others follow it).
    # Onramp is OFF unless VELKRYN_ONRAMP=1 (there is no payment provider: createOnrampSession stays unavailable).
    FIAT_PER_USD = {"USD": 1.0, "EUR": 0.92, "GBP": 0.79, "RUB": 90.0, "UAH": 41.0, "KZT": 480.0, "TRY": 33.0}
    ton_usd = lambda: float(os.environ.get("VELKRYN_TON_USD", "3.0"))
    onramp_on = lambda: os.environ.get("VELKRYN_ONRAMP", "") == "1"
    PROVIDER = "velkryn"
    FEE = 0.02

    db_2 = db.get_conn()
    db_2.executescript("""
        CREATE TABLE IF NOT EXISTS wallet_accounts (user_id INTEGER PRIMARY KEY, address TEXT NOT NULL,
            public_key BLOB NOT NULL, balance INTEGER NOT NULL DEFAULT 0, backup_enabled INTEGER NOT NULL DEFAULT 0);
        CREATE INDEX IF NOT EXISTS idx_wallet_addr ON wallet_accounts(address);
        CREATE TABLE IF NOT EXISTS wallet_transactions (user_id INTEGER NOT NULL, id TEXT NOT NULL, amount INTEGER NOT NULL,
            fee INTEGER NOT NULL DEFAULT 0, date INTEGER NOT NULL, incoming INTEGER NOT NULL DEFAULT 0,
            failed INTEGER NOT NULL DEFAULT 0, peer_address TEXT NOT NULL DEFAULT '', comment TEXT, tx_hash TEXT, msg_hash TEXT,
            PRIMARY KEY (user_id, id));
        CREATE TABLE IF NOT EXISTS wallet_proof_challenges (payload TEXT PRIMARY KEY, user_id INTEGER NOT NULL, expires INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS wallet_backup_parts (user_id INTEGER NOT NULL, idx INTEGER NOT NULL, data BLOB NOT NULL, PRIMARY KEY (user_id, idx));
        CREATE TABLE IF NOT EXISTS wallet_export_tokens (token TEXT PRIMARY KEY, user_id INTEGER NOT NULL, expires INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS wallet_holder_keys (dc INTEGER PRIMARY KEY, public_key BLOB NOT NULL);
        CREATE TABLE IF NOT EXISTS wallet_nfts (user_id INTEGER NOT NULL, address TEXT NOT NULL, collection_address TEXT,
            owner_address TEXT NOT NULL, idx TEXT NOT NULL DEFAULT '0', name TEXT, description TEXT, image_url TEXT, attributes TEXT,
            PRIMARY KEY (user_id, address));
        CREATE TABLE IF NOT EXISTS wallet_legacy_balances (user_id INTEGER PRIMARY KEY, amount INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS wallet_gasless_log (user_id INTEGER NOT NULL, date INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS onramp_sessions (session_id TEXT PRIMARY KEY, user_id INTEGER NOT NULL, provider TEXT NOT NULL,
            address TEXT NOT NULL, base_currency TEXT, base_amount TEXT, crypto_amount TEXT, memo TEXT, date INTEGER NOT NULL,
            expires INTEGER NOT NULL, status INTEGER NOT NULL DEFAULT 0);
    """)
    for _alt in ("ALTER TABLE wallet_transactions ADD COLUMN peer_user_id INTEGER",
                 "ALTER TABLE wallet_transactions ADD COLUMN gasless INTEGER NOT NULL DEFAULT 0",
                 "ALTER TABLE wallet_transactions ADD COLUMN onramp_provider TEXT",
                 "ALTER TABLE wallet_accounts ADD COLUMN key_client INTEGER NOT NULL DEFAULT 0",
                 "ALTER TABLE onramp_sessions ADD COLUMN nano INTEGER NOT NULL DEFAULT 0",
                 "CREATE TABLE IF NOT EXISTS wallet_seen_msgs (user_id INTEGER NOT NULL, body_hash TEXT NOT NULL, PRIMARY KEY (user_id, body_hash))"):
        try:
            db_2.execute(_alt)
        except Exception:
            pass
    db_2.commit()

    def plain(name):
        def deco(fn):
            @on(name)
            async def handler(client, request, session_id):
                me = cu(client)
                if me is None:
                    return unauth
                if _is_bot(me) and not name.startswith("auth."):
                    return _err(400, "BOT_METHOD_INVALID")
                return fn(me, request.obj)
            return handler
        return deco

    @plain("auth.cancelWebTokenAuthorization")
    def cancel_web_token(me, o):
        cur = db_2.execute("DELETE FROM web_auth_tokens WHERE token=? AND user_id=?", (o.web_auth_token or "", me["id"]))
        db_2.commit()
        return {"_": "boolTrue"} if cur.rowcount else _err(400, "WEB_TOKEN_INVALID")

    @plain("payments.getCurrencyRates")
    def currency_rates(me, o):
        return {"_": "payments.currencyRates",
                "rates": [{"_": "currencyRate", "currency": c, "rate": round(ton_usd() * k, 6)} for c, k in FIAT_PER_USD.items()]}

    @plain("payments.getOnrampProviders")
    def onramp_providers(me, o):
        want = getattr(o, "crypto_currency", None)
        if not onramp_on() or (want and want.upper() != "TON"):
            return []
        return [{"_": "onrampProviderInfo", "supports_base_currencies": True, "supports_limits": True, "supports_quote": True,
                 "id": PROVIDER, "name": "Velkryn", "crypto_currencies": ["TON"]}]

    def _num(v):
        """Positive finite float from a decimal string, else None (rejects nan / inf / 1e400 / absurd lengths)."""
        if not isinstance(v, str) or len(v) > 32 or not _re.fullmatch(r"[0-9]+(\.[0-9]+)?", v):
            return None
        x = float(v)
        return x if math.isfinite(x) and 0 < x < 1e12 else None

    def _usd_ok(usd):
        return 10 <= usd <= 1000                                     # same limits as getOnrampLimits

    def _onramp_check(o):
        if not onramp_on():
            return _err(400, "ONRAMP_UNAVAILABLE")
        if o.provider != PROVIDER:
            return _err(400, "PROVIDER_INVALID")
        if (o.crypto_currency or "").upper() != "TON":
            return _err(400, "CRYPTO_CURRENCY_INVALID")
        return None

    @plain("payments.getOnrampBaseCurrencies")
    def onramp_bases(me, o):
        return _onramp_check(o) or list(FIAT_PER_USD)

    @plain("payments.getOnrampAvailability")
    def onramp_avail(me, o):
        e = _onramp_check(o)
        if e:
            return e
        return {"_": "onrampAvailability", "allowed": True, "buy_allowed": True, "country_code": "",
                "methods": [{"_": "onrampMethodAvailability", "available": True, "payment_method": "card"}]}

    @plain("payments.getOnrampLimits")
    def onramp_limits(me, o):
        e = _onramp_check(o)
        if e:
            return e
        base = (o.base_currency or "").upper()
        if base not in FIAT_PER_USD:
            return _err(400, "BASE_CURRENCY_INVALID")
        k = FIAT_PER_USD[base]
        price = ton_usd() * k
        lo, hi = 10 * k, 1000 * k
        return {"_": "onrampLimits", "base_currency": base, "base_min_amount": f"{lo:.2f}", "base_max_amount": f"{hi:.2f}",
                "crypto_min_amount": f"{lo / price:.4f}", "crypto_max_amount": f"{hi / price:.4f}",
                "payment_method": getattr(o, "payment_method", None) or "card"}

    @plain("payments.getOnrampQuote")
    def onramp_quote(me, o):
        e = _onramp_check(o)
        if e:
            return e
        base = (o.base_currency or "").upper()
        if base not in FIAT_PER_USD:
            return _err(400, "BASE_CURRENCY_INVALID")
        price = ton_usd() * FIAT_PER_USD[base]
        if getattr(o, "base_amount", None):
            total = _num(o.base_amount)
            crypto = total * (1 - FEE) / price if total else None
        elif getattr(o, "crypto_amount", None):
            crypto = _num(o.crypto_amount)
            total = crypto * price / (1 - FEE) if crypto else None
        else:
            return _err(400, "AMOUNT_INVALID")
        if not total or not crypto:
            return _err(400, "AMOUNT_INVALID")
        if not _usd_ok(total / FIAT_PER_USD[base]):
            return _err(400, "AMOUNT_OUT_OF_LIMITS")
        return {"_": "onrampQuote", "base_currency": base, "base_amount": f"{total:.2f}", "crypto_currency": "TON",
                "crypto_amount": f"{crypto:.4f}", "crypto_price": f"{price:.4f}", "fee_amount": f"{total * FEE:.2f}",
                "extra_fee_amount": "0", "network_fee_amount": "0", "total_amount": f"{total:.2f}",
                "payment_method": getattr(o, "payment_method", None) or "card", "expires_date": int(time.time()) + 60}

    @plain("wallet.getState")
    def wallet_state(me, o):
        r = db_2.execute("SELECT * FROM wallet_accounts WHERE user_id=?", (me["id"],)).fetchone()
        if r is None:
            return {"_": "walletStateEmpty"}
        return {"_": "walletState", "backup_enabled": bool(r["backup_enabled"]), "can_export_phrase": bool(r["backup_enabled"]) and bool(db_2.execute("SELECT 1 FROM wallet_backup_parts WHERE user_id=?", (me["id"],)).fetchone()),
                "can_enable_backup": not r["backup_enabled"], "address": r["address"], "public_key": bytes(r["public_key"]),
                "balance": r["balance"]}

    @plain("wallet.getUserAddresses")
    def wallet_addresses(me, o):
        if not rate_ok(("wua", me["id"]), 30, 60):
            return _err(420, "FLOOD_WAIT_30")
        if len(getattr(o, "id", None) or []) > 100 or len(getattr(o, "addresses", None) or []) > 100:
            return _err(400, "LIMIT_INVALID")
        ids = set()
        for u in (getattr(o, "id", None) or []):
            n = getattr(u, "_", "")
            if n == "inputUserSelf":
                ids.add(me["id"])
            elif getattr(u, "user_id", None):
                ids.add(int(u.user_id))
        addrs = list(getattr(o, "addresses", None) or [])
        rows = []
        if ids:
            rows += db_2.execute(f"SELECT * FROM wallet_accounts WHERE user_id IN ({','.join('?' * len(ids))})", tuple(ids)).fetchall()
        if addrs:
            rows += db_2.execute(f"SELECT * FROM wallet_accounts WHERE address IN ({','.join('?' * len(addrs))})", tuple(addrs)).fetchall()
        seen, out = set(), []
        for r in rows:
            if r["user_id"] in seen:
                continue
            seen.add(r["user_id"])
            out.append({"_": "walletUserAddress", "user_id": r["user_id"], "address": r["address"], "public_key": bytes(r["public_key"])})
        users = list(helpers.users_tl_for_ids(seen, me)) if seen else []
        return {"_": "wallet.userAddresses", "addresses": out, "users": users}

    def _tx_tl(r):
        d = {"_": "walletTransaction", "incoming": bool(r["incoming"]), "failed": bool(r["failed"]), "id": r["id"],
             "amount": r["amount"], "fee": r["fee"], "date": r["date"],
             "peer": {"_": "walletTransactionPeerAddress", "address": r["peer_address"]}}
        keys = r.keys()
        if "peer_user_id" in keys and r["peer_user_id"]:
            d["peer"] = {"_": "walletTransactionPeerUser", "user_id": r["peer_user_id"], "address": r["peer_address"]}
        if "gasless" in keys and r["gasless"]:
            d["gasless"] = True
        if str(r["id"]).startswith("kc"):
            d["key_change"] = True
        if "onramp_provider" in keys and r["onramp_provider"]:
            d["peer"] = {"_": "walletTransactionPeerOnramp", "address": r["peer_address"], "provider_name": r["onramp_provider"]}
        if str(r["id"]).startswith("g") and r["comment"] == "gift deposit":      # layer 232: NFT gift sent back to Telegram
            d["peer"] = {"_": "walletTransactionPeerTelegramGift", "own_profile": True}
        if r["comment"]:
            d["comment"] = r["comment"]
        if r["tx_hash"]:
            d["tx_hash"] = r["tx_hash"]
        return d

    def _txs(me, rows, next_offset=None):
        acc = db_2.execute("SELECT balance FROM wallet_accounts WHERE user_id=?", (me["id"],)).fetchone()
        d = {"_": "wallet.transactions", "balance": acc["balance"] if acc else 0, "transactions": [_tx_tl(r) for r in rows],
             "chats": [], "users": []}
        if next_offset is not None:
            d["next_offset"] = next_offset
        return d

    @plain("wallet.getTransactions")
    def wallet_txs(me, o):
        limit = max(1, min(int(o.limit or 20), 100))
        try:
            off = min(int(o.offset), 2**62) if o.offset else 2**62
        except ValueError:
            return _err(400, "OFFSET_INVALID")
        if off < 0:
            return _err(400, "OFFSET_INVALID")
        cond, args = "user_id=? AND rowid<?", [me["id"], off]
        inb, outb = bool(getattr(o, "inbound", False)), bool(getattr(o, "outbound", False))
        if inb and not outb:
            cond += " AND incoming=1"
        elif outb and not inb:
            cond += " AND incoming=0"
        rows = db_2.execute(f"SELECT rowid AS rid, * FROM wallet_transactions WHERE {cond} ORDER BY rowid DESC LIMIT ?",
                            (*args, limit + 1)).fetchall()
        more = len(rows) > limit
        rows = rows[:limit]
        return _txs(me, rows, str(rows[-1]["rid"]) if more and rows else None)

    @plain("wallet.getTransactionsByIDs")
    def wallet_txs_ids(me, o):
        ids = list(o.id or [])[:100]
        rows = db_2.execute(f"SELECT * FROM wallet_transactions WHERE user_id=? AND id IN ({','.join('?' * len(ids)) or 'NULL'})",
                            (me["id"], *ids)).fetchall() if ids else []
        return _txs(me, rows)

    @plain("wallet.getTransactionsByMsgHash")
    def wallet_txs_msg(me, o):
        hs = list(o.msg_hash or [])[:100]
        rows = db_2.execute(f"SELECT * FROM wallet_transactions WHERE user_id=? AND msg_hash IN ({','.join('?' * len(hs)) or 'NULL'})",
                            (me["id"], *hs)).fetchall() if hs else []
        return _txs(me, rows)

    @plain("wallet.getProofChallenge")
    def wallet_proof(me, o):
        now = int(time.time())
        db_2.execute("DELETE FROM wallet_proof_challenges WHERE expires<?", (now,))
        n = db_2.execute("SELECT COUNT(*) FROM wallet_proof_challenges WHERE user_id=?", (me["id"],)).fetchone()[0]
        if n >= 20:
            return _err(420, "FLOOD_WAIT_60")
        payload, exp = os.urandom(16).hex(), now + 300
        db_2.execute("INSERT INTO wallet_proof_challenges (payload, user_id, expires) VALUES (?,?,?)", (payload, me["id"], exp))
        db_2.commit()
        return {"_": "wallet.proofChallenge", "payload": payload, "expires": exp,
                "domain": os.environ.get("VELKRYN_WALLET_DOMAIN", "velkryn.local")}

    # ================= batch 3 =================
    # Custodial wallet: the server keeps address / public key / balance (wallet_accounts). The secret phrase never reaches the server:
    # the client sends it split into parts already encrypted to the holder key (getBackupHolderDcs); the server stores them opaquely.
    import asyncio
    import base64
    import hashlib
    import urllib.request
    from datetime import datetime, timezone

    THIS_DC = int(os.environ.get("VELKRYN_THIS_DC", "2"))
    TRANSFER_FEE = int(os.environ.get("VELKRYN_WALLET_FEE", "10000000"))        # 0.01 TON, nanoTON
    GASLESS_PER_DAY = int(os.environ.get("VELKRYN_GASLESS_PER_DAY", "5"))
    GASLESS_MIN = int(os.environ.get("VELKRYN_GASLESS_MIN", "100000000"))
    gasless_on = lambda: os.environ.get("VELKRYN_GASLESS", "1") == "1"

    def _need_password(me, client, pw):
        """Cloud password (if the account has one) must be confirmed for sensitive wallet actions. Returns rpc_error or None."""
        if db.get_password_row(me["id"]) is None:
            return None
        if pw is None or getattr(pw, "_", "") != "inputCheckPasswordSRP":
            return _err(400, "PASSWORD_HASH_INVALID")
        verify = getattr(helpers, "verify_password_proof", None)
        if verify is None:
            return _err(400, "PASSWORD_HASH_INVALID")
        ok, perr = verify(str(client.auth_data.auth_key_id), me["id"], pw)
        if not ok:
            return perr
        db.clear_srp_challenge(str(client.auth_data.auth_key_id))
        return None

    def _new_address():
        return wc.addr_from_pubkey(os.urandom(32))

    def _addr_from_key(pk):
        return wc.addr_from_pubkey(bytes(pk))

    def _check_proof(me_id, pk, proof):
        return proof is not None and wc.verify_ownership_proof(
            db_2, me_id, bytes(pk), proof, os.environ.get("VELKRYN_WALLET_DOMAIN", "velkryn.local"))

    def _acc(me):
        return db_2.execute("SELECT * FROM wallet_accounts WHERE user_id=?", (me["id"],)).fetchone()

    def _state_tl(me):
        r = _acc(me)
        if r is None:
            return {"_": "walletStateEmpty"}
        has_parts = bool(db_2.execute("SELECT 1 FROM wallet_backup_parts WHERE user_id=?", (me["id"],)).fetchone())
        return {"_": "walletState", "backup_enabled": bool(r["backup_enabled"]), "can_export_phrase": bool(r["backup_enabled"]) and has_parts,
                "can_enable_backup": not r["backup_enabled"], "address": r["address"], "public_key": bytes(r["public_key"]),
                "balance": r["balance"]}

    def _holder_key():
        r = db_2.execute("SELECT public_key FROM wallet_holder_keys WHERE dc=?", (THIS_DC,)).fetchone()
        if r is None:
            pk = os.urandom(32)
            db_2.execute("INSERT OR IGNORE INTO wallet_holder_keys (dc, public_key) VALUES (?,?)", (THIS_DC, pk))
            db_2.commit()
            r = db_2.execute("SELECT public_key FROM wallet_holder_keys WHERE dc=?", (THIS_DC,)).fetchone()
        return bytes(r["public_key"])

    def _log_tx(uid, tid, amount, fee, incoming, peer_addr, peer_uid=None, comment=None, gasless=0, msg_hash=None):
        db_2.execute("INSERT OR IGNORE INTO wallet_transactions (user_id, id, amount, fee, date, incoming, peer_address, comment, tx_hash, "
                     "msg_hash, peer_user_id, gasless) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                     (uid, tid, amount, fee, int(time.time()), int(incoming), peer_addr, comment, os.urandom(32).hex(),
                      msg_hash, peer_uid, gasless))

    def _updates_state(me, extra=()):
        return {"_": "updates", "updates": [{"_": "updateWalletState", "state": _state_tl(me)}, *extra], "users": [], "chats": [],
                "date": int(time.time()), "seq": 0}

    def _with_client(name):
        def deco(fn):
            @on(name)
            async def handler(client, request, session_id):
                me = cu(client)
                if me is None:
                    return unauth
                if _is_bot(me):
                    return _err(400, "BOT_METHOD_INVALID")
                r = fn(me, request.obj, client)
                return await r if asyncio.iscoroutine(r) else r
            return handler
        return deco

    @_with_client("wallet.replaceWallet")
    def wallet_replace(me, o, client):
        e = _need_password(me, client, getattr(o, "password", None)) if _acc(me) else None
        if e:
            return e
        w = o.wallet
        kind = getattr(w, "_", "")
        if kind == "inputWalletNew":
            pk = os.urandom(32)                                  # server-held key: the client cannot sign, transfers are not signature-checked
            addr = _addr_from_key(pk)
            key_client = 0
        elif kind == "inputWalletImported":
            key_client = 1
            pk = bytes(w.public_key or b"")
            if len(pk) != 32:
                return _err(400, "PUBLIC_KEY_INVALID")
            if not _check_proof(me["id"], pk, getattr(w, "proof", None)):
                return _err(400, "WALLET_PROOF_INVALID")
            addr = _addr_from_key(pk)
            if db_2.execute("SELECT 1 FROM wallet_accounts WHERE address=? AND user_id<>?", (addr, me["id"])).fetchone():
                return _err(400, "WALLET_ADDRESS_TAKEN")
        else:
            return _err(400, "WALLET_INVALID")
        old = _acc(me)
        db_2.execute("DELETE FROM wallet_backup_parts WHERE user_id=?", (me["id"],))
        db_2.execute("DELETE FROM wallet_export_tokens WHERE user_id=?", (me["id"],))
        db_2.execute("INSERT OR REPLACE INTO wallet_accounts (user_id, address, public_key, balance, backup_enabled, key_client) VALUES (?,?,?,?,0,?)",
                     (me["id"], addr, pk, old["balance"] if old is not None else 0, key_client))
        if old is not None:
            _log_tx(me["id"], "kc" + os.urandom(8).hex(), 0, 0, False, addr)
        db_2.commit()
        return _state_tl(me)

    @_with_client("wallet.getBackupHolderDcs")
    def wallet_holders(me, o, client):
        return [{"_": "wallet.holderDc", "dc": THIS_DC, "public_key": _holder_key()}]

    @_with_client("wallet.enableBackup")
    def wallet_enable_backup(me, o, client):
        r = _acc(me)
        if r is None:
            return _err(400, "WALLET_NOT_FOUND")
        if r["backup_enabled"]:
            return _err(400, "BACKUP_ALREADY_ENABLED")
        parts = [bytes(x) for x in (o.parts or [])]
        if len(parts) != 1 or not parts[0] or len(parts[0]) > 4096:      # one holder DC -> one part
            return _err(400, "PARTS_INVALID")
        npk = getattr(o, "new_public_key", None)
        if npk is not None:
            if len(bytes(npk)) != 32:
                return _err(400, "PUBLIC_KEY_INVALID")
            if not _check_proof(me["id"], npk, getattr(o, "proof", None)):
                return _err(400, "WALLET_PROOF_INVALID")
            if db_2.execute("SELECT 1 FROM wallet_accounts WHERE address=? AND user_id<>?", (_addr_from_key(bytes(npk)), me["id"])).fetchone():
                return _err(400, "WALLET_ADDRESS_TAKEN")
            db_2.execute("UPDATE wallet_accounts SET key_client=1, public_key=?, address=? WHERE user_id=?",
                         (bytes(npk), _addr_from_key(bytes(npk)), me["id"]))
        db_2.execute("DELETE FROM wallet_backup_parts WHERE user_id=?", (me["id"],))
        for i, p in enumerate(parts):
            db_2.execute("INSERT INTO wallet_backup_parts (user_id, idx, data) VALUES (?,?,?)", (me["id"], i, p))
        db_2.execute("UPDATE wallet_accounts SET backup_enabled=1 WHERE user_id=?", (me["id"],))
        db_2.commit()
        return _state_tl(me)

    @_with_client("wallet.disableBackup")
    def wallet_disable_backup(me, o, client):
        r = _acc(me)
        if r is None:
            return _err(400, "WALLET_NOT_FOUND")
        if not r["backup_enabled"]:
            return _err(400, "BACKUP_NOT_ENABLED")
        e = _need_password(me, client, getattr(o, "password", None))
        if e:
            return e
        npk = getattr(o, "new_public_key", None)
        if npk is not None:
            if len(bytes(npk)) != 32:
                return _err(400, "PUBLIC_KEY_INVALID")
            if not _check_proof(me["id"], npk, getattr(o, "proof", None)):
                return _err(400, "WALLET_PROOF_INVALID")
            if db_2.execute("SELECT 1 FROM wallet_accounts WHERE address=? AND user_id<>?", (_addr_from_key(bytes(npk)), me["id"])).fetchone():
                return _err(400, "WALLET_ADDRESS_TAKEN")
            db_2.execute("UPDATE wallet_accounts SET key_client=1, public_key=?, address=? WHERE user_id=?",
                         (bytes(npk), _addr_from_key(bytes(npk)), me["id"]))
        db_2.execute("DELETE FROM wallet_backup_parts WHERE user_id=?", (me["id"],))
        db_2.execute("DELETE FROM wallet_export_tokens WHERE user_id=?", (me["id"],))
        db_2.execute("UPDATE wallet_accounts SET backup_enabled=0 WHERE user_id=?", (me["id"],))
        db_2.commit()
        return _state_tl(me)

    @_with_client("wallet.exportSecretPhrase")
    def wallet_export(me, o, client):
        r = _acc(me)
        if r is None:
            return _err(400, "WALLET_NOT_FOUND")
        if not r["backup_enabled"] or not db_2.execute("SELECT 1 FROM wallet_backup_parts WHERE user_id=?", (me["id"],)).fetchone():
            return _err(400, "BACKUP_NOT_ENABLED")
        e = _need_password(me, client, getattr(o, "password", None))
        if e:
            return e
        now = int(time.time())
        db_2.execute("DELETE FROM wallet_export_tokens WHERE expires<?", (now,))
        if db_2.execute("SELECT COUNT(*) FROM wallet_export_tokens WHERE user_id=?", (me["id"],)).fetchone()[0] >= 5:
            return _err(420, "FLOOD_WAIT_60")
        tok = os.urandom(24).hex()
        db_2.execute("INSERT INTO wallet_export_tokens (token, user_id, expires) VALUES (?,?,?)", (tok, me["id"], now + 300))
        db_2.commit()
        return {"_": "wallet.secretPhraseParts", "token": tok, "dcs": [THIS_DC]}

    @_with_client("wallet.fetchEncryptedSecretPhrasePart")
    def wallet_fetch_part(me, o, client):
        now = int(time.time())
        t = db_2.execute("SELECT * FROM wallet_export_tokens WHERE token=? AND user_id=? AND expires>=?",
                         (o.token or "", me["id"], now)).fetchone()
        if t is None:
            return _err(400, "TOKEN_INVALID")
        if len(bytes(o.public_key or b"")) != 32:
            return _err(400, "PUBLIC_KEY_INVALID")
        p = db_2.execute("SELECT data FROM wallet_backup_parts WHERE user_id=? ORDER BY idx LIMIT 1", (me["id"],)).fetchone()
        if p is None:
            return _err(400, "BACKUP_NOT_ENABLED")
        db_2.execute("DELETE FROM wallet_export_tokens WHERE token=?", (t["token"],))     # single use (one holder DC)
        db_2.commit()
        return {"_": "wallet.encryptedSecretPhrasePart", "data": bytes(p["data"])}

    # ---- gasless info / transfers
    def _gasless_left(uid):
        day0 = int(time.time()) // 86400 * 86400
        used = db_2.execute("SELECT COUNT(*) FROM wallet_gasless_log WHERE user_id=? AND date>=?", (uid, day0)).fetchone()[0]
        return max(0, GASLESS_PER_DAY - used), day0 + 86400

    @_with_client("wallet.getGaslessInfo")
    def wallet_gasless(me, o, client):
        left, reset = _gasless_left(me["id"])
        ok = gasless_on() and _acc(me) is not None and left > 0
        d = {"_": "updateWalletGaslessInfo", "left": left, "reset_at": reset, "min_amount": GASLESS_MIN,
             "relayer_address": os.environ.get("VELKRYN_GASLESS_RELAYER") or wc.friendly_encode(0, hashlib.sha256(b"velkryn-relayer").digest())}
        if ok:
            d["available"] = True
        return {"_": "updates", "updates": [d], "users": [], "chats": [], "date": int(time.time()), "seq": 0}

    def _parse_transfer(data):
        """Internal (non-BOC) payload: JSON {"amount": nanoTON, "comment": str} or 8 bytes big-endian amount."""
        data = bytes(data or b"")
        if len(data) == 8:
            return int.from_bytes(data, "big"), None
        try:
            j = _json.loads(data.decode("utf-8"))
            amt = int(j["amount"])
            cm = j.get("comment")
            if cm is not None and (not isinstance(cm, str) or len(cm) > 1024):
                return None, None
            return amt, cm
        except Exception:
            return None, None

    RELAYER = lambda: os.environ.get("VELKRYN_GASLESS_RELAYER") or wc.friendly_encode(0, hashlib.sha256(b"velkryn-relayer").digest())

    def _decode_transfer(sender, recv, data, gasless):
        """-> (amount, comment, body_hash, None) or (None, None, None, rpc_error). BOC = signed wallet v3/v4R2/v5R1 external message."""
        data = bytes(data or b"")
        if not data.startswith(wc.BOC_MAGIC):
            amt, cm = _parse_transfer(data)
            return (amt, cm, None, None) if amt and amt > 0 else (None, None, None, _err(400, "TRANSFER_DATA_INVALID"))
        try:
            t = wc.decode_wallet_transfer(data)
        except Exception:
            return None, None, None, _err(400, "TRANSFER_DATA_INVALID")
        if t["valid_until"] < int(time.time()):
            return None, None, None, _err(400, "TRANSFER_EXPIRED")
        if sender["key_client"] and not wc.ed25519_verify(bytes(sender["public_key"]), t["signature"], t["signed_hash"]):
            return None, None, None, _err(400, "TRANSFER_SIGNATURE_INVALID")
        rh = wc.addr_hash(recv["address"])
        relayer_h = wc.addr_hash(RELAYER()) if gasless else None
        amount, comment = 0, None
        for m in t["messages"]:
            if relayer_h is not None and m["dest_hash"] == relayer_h:
                continue                                       # the relayer's fee message: the server pays gas, it is not charged
            if rh is None or m["dest_hash"] != rh or m["dest_wc"] != 0:
                return None, None, None, _err(400, "TRANSFER_DESTINATION_INVALID")
            amount += m["value"]
            comment = comment or m["comment"]
        if amount <= 0:
            return None, None, None, _err(400, "TRANSFER_DATA_INVALID")
        return amount, comment, t["body_hash"], None

    @_with_client("wallet.sendTransfer")
    def wallet_send(me, o, client):
        if not rate_ok(("send", me["id"]), 30, 60):
            return _err(420, "FLOOD_WAIT_30")
        sender = _acc(me)
        if sender is None:
            return _err(400, "WALLET_NOT_FOUND")
        target = helpers.resolve_input_user(o.user_id, me) if hasattr(helpers, "resolve_input_user") else None
        if target is None:
            uid = getattr(o.user_id, "user_id", None)
            if getattr(o.user_id, "_", "") == "inputUserSelf":
                uid = me["id"]
            target = db.get_user(int(uid)) if uid and hasattr(db, "get_user") else None
        if target is None:
            return _err(400, "USER_ID_INVALID")
        tid_user = target["id"]
        if tid_user == me["id"]:
            return _err(400, "USER_ID_INVALID")
        rid = int(o.random_id)
        txid = f"t{rid & ((1 << 64) - 1):016x}"
        if db_2.execute("SELECT 1 FROM wallet_transactions WHERE user_id=? AND id=?", (me["id"], txid)).fetchone():
            return _updates_state(me)                                    # idempotent repeat
        recv = db_2.execute("SELECT * FROM wallet_accounts WHERE user_id=?", (tid_user,)).fetchone()
        if recv is None:
            return _err(400, "USER_WALLET_MISSING")
        use_gasless = getattr(o, "data_gasless", None) is not None and gasless_on() and _gasless_left(me["id"])[0] > 0
        amount = comment = bh = None
        if use_gasless:
            amount, comment, bh, e = _decode_transfer(sender, recv, o.data_gasless, True)
            if e is None and amount < GASLESS_MIN:
                e = True
            if e is not None:                                    # gasless variant unusable -> fall back to the normal one
                use_gasless = False
                amount = None
        if amount is None:
            amount, comment, bh, e = _decode_transfer(sender, recv, getattr(o, "data_normal", None), False)
            if e is not None:
                return e
        if bh is not None and db_2.execute("SELECT 1 FROM wallet_seen_msgs WHERE user_id=? AND body_hash=?", (me["id"], bh)).fetchone():
            return _err(400, "TRANSFER_DUPLICATE")
        fee = 0 if use_gasless else TRANSFER_FEE
        mh = os.urandom(32).hex()
        cur = db_2.execute("UPDATE wallet_accounts SET balance=balance-? WHERE user_id=? AND balance>=?", (amount + fee, me["id"], amount + fee))
        if not cur.rowcount:
            return _err(400, "WALLET_BALANCE_TOO_LOW")
        db_2.execute("UPDATE wallet_accounts SET balance=balance+? WHERE user_id=?", (amount, tid_user))
        _log_tx(me["id"], txid, amount, fee, False, recv["address"], tid_user, comment, int(use_gasless), mh)
        _log_tx(tid_user, txid, amount, 0, True, sender["address"], me["id"], comment, int(use_gasless), mh)
        if bh is not None:
            db_2.execute("INSERT INTO wallet_seen_msgs (user_id, body_hash) VALUES (?,?)", (me["id"], bh))
        if use_gasless:
            db_2.execute("INSERT INTO wallet_gasless_log (user_id, date) VALUES (?,?)", (me["id"], int(time.time())))
        db_2.commit()
        out = _updates_state(me)
        out["users"] = list(helpers.users_tl_for_ids([tid_user], me))
        return out

    @_with_client("wallet.getExistingWaltBalance")
    def wallet_existing(me, o, client):
        r = db_2.execute("SELECT amount FROM wallet_legacy_balances WHERE user_id=?", (me["id"],)).fetchone()
        d = {"_": "wallet.existingBalance", "url": os.environ.get("VELKRYN_LEGACY_WALLET_URL", "https://t.me/wallet")}
        if r is not None and r["amount"] > 0:
            d["has_balance"] = True
        return d

    @_with_client("wallet.getNfts")
    def wallet_nfts(me, o, client):
        limit = max(1, min(int(o.limit or 20), 100))
        try:
            off = int(o.offset) if o.offset else 0
        except ValueError:
            return _err(400, "OFFSET_INVALID")
        if not 0 <= off < 2**40:
            return _err(400, "OFFSET_INVALID")
        rows = db_2.execute("SELECT * FROM wallet_nfts WHERE user_id=? ORDER BY rowid LIMIT ? OFFSET ?", (me["id"], limit + 1, off)).fetchall()
        more = len(rows) > limit
        items = []
        for r in rows[:limit]:
            it = {"_": "wallet.nftItem", "address": r["address"], "owner_address": r["owner_address"], "index": r["idx"]}
            if r["collection_address"]:
                it["collection_address"] = r["collection_address"]
            if r["name"]:
                it["name"] = r["name"]
            if r["description"]:
                it["description"] = r["description"]
            if r["image_url"]:
                it["image"] = {"_": "webDocumentNoProxy", "url": r["image_url"], "size": 0, "mime_type": "image/png", "attributes": []}
            try:                                                 # layer 232: NFT that came from a Telegram gift carries it
                if r["gift_row"]:
                    import velkryn.methods.payments.gifts as _gifts
                    _g = db_2.execute("SELECT * FROM saved_gifts WHERE id=?", (r["gift_row"],)).fetchone()
                    if _g is not None:
                        it["gift"] = _gifts.gift_tl_for_row(_g)
            except Exception:
                pass
            if r["attributes"]:
                try:
                    it["attributes"] = [{"_": "wallet.nftAttribute", "trait_type": str(a["trait_type"]), "value": str(a["value"])}
                                        for a in _json.loads(r["attributes"])]
                except Exception:
                    pass
            items.append(it)
        d = {"_": "wallet.nftItems", "items": items}
        if more:
            d["next_offset"] = str(off + limit)
        return d

    # ---- toncenter proxy (operator config: VELKRYN_TONCENTER_URL, VELKRYN_TONCENTER_KEY, VELKRYN_TONCENTER_WS)
    def _toncenter_fetch(url, post, payload, key):
        req = urllib.request.Request(url, data=payload.encode() if post and payload is not None else None,
                                     method="POST" if post else "GET")
        req.add_header("Accept", "application/json")
        if post:
            req.add_header("Content-Type", "application/json")
        if key:
            req.add_header("X-API-Key", key)
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.read(1 << 20).decode("utf-8", "replace")

    @_with_client("toncenter.performApiRequest")
    async def toncenter_request(me, o, client):
        base = os.environ.get("VELKRYN_TONCENTER_URL", "https://toncenter.com").rstrip("/")
        if not base:
            return _err(400, "TONCENTER_UNAVAILABLE")
        if not rate_ok(("tc", me["id"]), 30, 60):
            return _err(420, "FLOOD_WAIT_30")
        ep = (o.endpoint or "").strip()
        if not _re.fullmatch(r"/api/v[23]/[A-Za-z0-9_/.\-]{1,200}", ep) or ".." in ep or "//" in ep:
            return _err(400, "ENDPOINT_INVALID")
        q = (getattr(o, "query", None) or "").lstrip("?")
        if len(q) > 2048 or not _re.fullmatch(r"[A-Za-z0-9_\-.~%=&,+:\[\]]*", q):
            return _err(400, "QUERY_INVALID")
        payload = getattr(o, "payload", None)
        if payload is not None and len(payload) > 65536:
            return _err(400, "PAYLOAD_INVALID")
        url = base + ep + (("?" + q) if q else "")
        try:
            body = await asyncio.to_thread(_toncenter_fetch, url, bool(getattr(o, "post", False)), payload,
                                           os.environ.get("VELKRYN_TONCENTER_KEY", ""))
        except Exception:
            return _err(400, "TONCENTER_UNAVAILABLE")
        return {"_": "toncenter.apiResponse", "response": {"_": "dataJSON", "data": body}}

    @_with_client("toncenter.getStreamingUrl")
    def toncenter_stream(me, o, client):
        url = os.environ.get("VELKRYN_TONCENTER_WS", "")
        if not url.startswith(("wss://", "ws://")):
            return _err(400, "TONCENTER_UNAVAILABLE")
        return {"_": "toncenter.streamingUrl", "url": url, "expires": int(time.time()) + 300}

    # ---- onramp session (needs an operator-provided payment page: VELKRYN_ONRAMP_URL, "{session_id}" is substituted)
    @_with_client("payments.createOnrampSession")
    def onramp_session(me, o, client):
        e = _onramp_check(o)
        if e:
            return e
        base_url = os.environ.get("VELKRYN_ONRAMP_URL", "")
        if not base_url:                                         # built-in payment page of the web portal
            pub = os.environ.get("VELKRYN_PORTAL_URL", "")
            if not pub:
                try:
                    from velkryn.web import portal as _portal
                    port = int(os.environ.get("VELKRYN_PORTAL_PORT", "8081") or 0)
                    pub = f"http://{_portal._ctx.get('host') or '127.0.0.1'}:{port}" if port > 0 else ""
                except Exception:
                    pub = ""
            if not pub:
                return _err(400, "ONRAMP_UNAVAILABLE")
            base_url = pub.rstrip("/") + "/onramp?s={session_id}"
        acc = _acc(me)
        if acc is None or o.address != acc["address"]:
            return _err(400, "ADDRESS_INVALID")
        base = (getattr(o, "base_currency", None) or "").upper()
        if base and base not in FIAT_PER_USD:
            return _err(400, "BASE_CURRENCY_INVALID")
        ba, ca = getattr(o, "base_amount", None), getattr(o, "crypto_amount", None)
        if (ba is None) == (ca is None):
            return _err(400, "AMOUNT_INVALID")
        if ba is not None:
            if not base:
                return _err(400, "BASE_CURRENCY_INVALID")
            x = _num(ba)
            nano = int(round(x * (1 - FEE) / (ton_usd() * FIAT_PER_USD[base]) * 1e9)) if x else 0
            usd = x / FIAT_PER_USD[base] if x else 0
        else:
            x = _num(ca)
            nano = int(round(x * 1e9)) if x else 0
            usd = x * ton_usd() if x else 0
        if not nano or not _usd_ok(usd):
            return _err(400, "AMOUNT_INVALID")
        now0 = int(time.time())
        db_2.execute("DELETE FROM onramp_sessions WHERE expires<? AND status=0", (now0 - 3600,))
        if db_2.execute("SELECT COUNT(*) FROM onramp_sessions WHERE user_id=? AND status=0 AND expires>=?", (me["id"], now0)).fetchone()[0] >= 10:
            return _err(420, "FLOOD_WAIT_60")
        for u in (getattr(o, "success_return_url", None), getattr(o, "fail_return_url", None)):
            if u and (not u.startswith(("https://", "http://")) or len(u) > 1024):
                return _err(400, "URL_INVALID")
        memo = getattr(o, "memo", None)
        if memo and len(memo) > 256:
            return _err(400, "MEMO_INVALID")
        sid, now = os.urandom(16).hex(), int(time.time())
        exp = now + 900
        db_2.execute("INSERT INTO onramp_sessions (session_id, user_id, provider, address, base_currency, base_amount, crypto_amount, memo, "
                     "date, expires, nano) VALUES (?,?,?,?,?,?,?,?,?,?,?)", (sid, me["id"], o.provider, o.address, base or None, ba, ca, memo, now, exp, nano))
        db_2.commit()
        url = base_url.replace("{session_id}", sid)
        if "{session_id}" not in base_url:
            url += ("&" if "?" in url else "?") + "session_id=" + sid
        theme = getattr(o, "theme", None)
        if theme and theme in ("light", "dark"):
            url += ("&" if "?" in url else "?") + "theme=" + theme
        return {"_": "onrampSession", "provider": o.provider, "session_id": sid, "url": url, "expires_date": exp}
