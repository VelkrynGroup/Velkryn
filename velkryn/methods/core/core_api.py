"""MTProto "core" RPC layer: service methods and invoke* wrappers.

  salts       get_future_salts
  state       msgs_state_req (-> msgs_state_info), msg_resend_req,
              rpc_drop_answer, destroy_session, destroy_auth_key
  keep-alive  ping / ping_delay_disconnect (the latter really disconnects),
              http_wait
  wrappers    invokeAfterMsg(s), invokeWithLayer, invokeWithoutUpdates,
              invokeWithMessagesRange, invokeWithTakeout,
              invokeWithBusinessConnection, invokeWithGooglePlayIntegrity,
              invokeWithApnsSecret, invokeWithReCaptcha, initConnection
              (invokeWithLayer / initConnection keep their original
              implementation in __main__)

The handshake functions (req_pq*, req_DH_params, set_client_DH_params) are
unencrypted and live in Client.handle_unencrypted_message (server.py).

State used here lives on the connection (`Client`, server.py): received
msg_ids, a bounded log of sent messages and of answers per request.
"""
from __future__ import annotations

import asyncio
import time

from loguru import logger

import velkryn.db as db
from velkryn.tl import TL
from velkryn.tl.types import CoreMessage

# Upper bound for ping_delay_disconnect.disconnect_delay (seconds). The real
# server accepts roughly a minute and a half; anything above is clamped.
MAX_DISCONNECT_DELAY = 600
# Max ids accepted by the list-taking service methods.
MAX_MSG_IDS = 8192


def err(code: int, message: str) -> dict:
    return {"_": "rpc_error", "error_code": code, "error_message": message}


def register(pilt, helpers=None) -> None:
    on = pilt.on_message

    # ------------------------------------------------------------------ salts

    @on("get_future_salts")
    async def get_future_salts(client, request: CoreMessage, session_id: int):
        # Answered as a bare `future_salts` (not rpc_result): that is what
        # Telethon/tdlib/tdesktop wait for (see Client.BARE_RESPONSES).
        now = int(time.time())
        return {
            "_": "future_salts",
            "req_msg_id": request.message_id,
            "now": now,
            "salts": [TL.from_dict(s) for s in pilt.future_salts(request.obj.num, now, client.auth_data.auth_key_id)],
        }

    # ----------------------------------------------------------- keep-alive

    @on("ping")
    async def ping(client, request: CoreMessage, session_id: int):
        return {
            "_": "pong",
            "msg_id": request.message_id,
            "ping_id": request.obj.ping_id,
        }

    @on("ping_delay_disconnect")
    async def ping_delay_disconnect(client, request: CoreMessage, session_id: int):
        """Answer with pong and (re)arm a timer: unless the client pings again
        within `disconnect_delay` seconds the server drops the connection.
        A delay <= 0 just cancels a pending timer."""
        delay = int(request.obj.disconnect_delay or 0)
        timer = getattr(client, "_disconnect_timer", None)
        if timer is not None:
            timer.cancel()
            client._disconnect_timer = None
        if delay > 0:
            delay = min(delay, MAX_DISCONNECT_DELAY)

            async def drop():
                try:
                    await asyncio.sleep(delay)
                except asyncio.CancelledError:
                    return
                logger.info("ping_delay_disconnect: no ping for {d}s, closing connection", d=delay)
                client._closing = True
                try:
                    await client.conn.close()
                except Exception:
                    pass

            client._disconnect_timer = asyncio.get_running_loop().create_task(drop())
        return {
            "_": "pong",
            "msg_id": request.message_id,
            "ping_id": request.obj.ping_id,
        }

    @on("http_wait")
    async def http_wait(client, request: CoreMessage, session_id: int):
        # Long-poll hint of the HTTP transport. Nothing to answer over TCP.
        return False

    # -------------------------------------------------- message state / acks

    @on("msgs_state_req")
    async def msgs_state_req(client, request: CoreMessage, session_id: int):
        ids = list(request.obj.msg_ids or [])[:MAX_MSG_IDS]
        now = int(time.time())
        info = bytes(client.msg_state(mid, now) for mid in ids)
        return {
            "_": "msgs_state_info",
            "req_msg_id": request.message_id,
            "info": info,
        }

    @on("msg_resend_req")
    async def msg_resend_req(client, request: CoreMessage, session_id: int):
        ids = list(request.obj.msg_ids or [])[:MAX_MSG_IDS]
        sent = await client.resend(ids, session_id)
        logger.debug("msg_resend_req: {n} of {t} message(s) resent", n=sent, t=len(ids))
        return False

    @on("rpc_drop_answer")
    async def rpc_drop_answer(client, request: CoreMessage, session_id: int):
        answered = client._answers.pop(request.obj.req_msg_id, None)
        if answered is None:
            return {"_": "rpc_answer_unknown"}
        msg_id, seq_no, length = answered
        # it can no longer be resent either
        client._sent_log.pop(msg_id, None)
        return {
            "_": "rpc_answer_dropped",
            "msg_id": msg_id,
            "seq_no": seq_no,
            "bytes": length,
        }

    # ------------------------------------------------------ sessions / keys

    @on("destroy_session")
    async def destroy_session(client, request: CoreMessage, session_id: int):
        sid = request.obj.session_id
        auth_key_id = getattr(client.auth_data, "auth_key_id", None)
        if sid == session_id:
            # the session making the call is alive by definition
            return {"_": "destroy_session_ok", "session_id": sid}
        if pilt.forget_session(auth_key_id, sid):
            return {"_": "destroy_session_ok", "session_id": sid}
        return {"_": "destroy_session_none", "session_id": sid}

    @on("destroy_auth_key")
    async def destroy_auth_key(client, request: CoreMessage, session_id: int):
        key_id = getattr(client.auth_data, "auth_key_id", None)
        if key_id is None:
            return {"_": "destroy_auth_key_none"}
        status = await pilt.destroy_auth_key(key_id, requester=client)
        return {"_": f"destroy_auth_key_{status}"}

    # ------------------------------------------------------- invoke wrappers

    async def forward(client, request: CoreMessage, session_id: int):
        """Run the wrapped query and hand back its (already rpc_result
        wrapped) answer."""
        return await client.propagate(
            CoreMessage(
                obj=request.obj.query,
                message_id=request.message_id,
                seq_no=request.seq_no,
            ),
            session_id,
            just_return=True,
        )

    @on("invokeAfterMsgs")
    async def invoke_after_msgs(client, request: CoreMessage, session_id: int):
        # Requests of one connection are processed strictly in arrival order
        # (Client.recv awaits propagate), so "after msgs" already holds for
        # everything sent over this connection.
        return await forward(client, request, session_id)

    @on("invokeWithMessagesRange")
    async def invoke_with_messages_range(client, request: CoreMessage, session_id: int):
        rng = request.obj.range
        if rng is not None and (rng.min_id < 0 or rng.max_id < rng.min_id):
            return err(400, "MSG_RANGE_INVALID")
        return await forward(client, request, session_id)

    @on("invokeWithTakeout")
    async def invoke_with_takeout(client, request: CoreMessage, session_id: int):
        # Takeout sessions are created by account.initTakeoutSession.
        user = db.get_session_user(str(client.auth_data.auth_key_id))
        if user is None:
            return err(401, "AUTH_KEY_UNREGISTERED")
        from velkryn.methods.account.account_ext import takeout_exists

        if not takeout_exists(user["id"], request.obj.takeout_id):
            return err(400, "TAKEOUT_INVALID")
        return await forward(client, request, session_id)

    @on("invokeWithBusinessConnection")
    async def invoke_with_business_connection(client, request: CoreMessage, session_id: int):
        # Only the bot a user connected (account.updateConnectedBot) may act through that connection.
        user = db.get_session_user(str(client.auth_data.auth_key_id))
        if user is None:
            return err(401, "AUTH_KEY_UNREGISTERED")
        row = db.get_conn().execute("SELECT 1 FROM connected_bots WHERE connection_id = ? AND bot_id = ?",
                                    (request.obj.connection_id, user["id"])).fetchone()
        if row is None:
            return err(400, "CONNECTION_ID_INVALID")
        return await forward(client, request, session_id)

    @on("invokeWithGooglePlayIntegrity")
    @on("invokeWithApnsSecret")
    @on("invokeWithReCaptcha")
    async def invoke_with_attestation(client, request: CoreMessage, session_id: int):
        # Enforced whenever the matching VELKRYN_* credentials are configured (utils/attestation.py);
        # without them the token is accepted and the wrapped query runs as is.
        from velkryn.utils import attestation as att
        o, kind = request.obj, getattr(request.obj, "_", "")
        if kind == "invokeWithGooglePlayIntegrity":
            e = await asyncio.to_thread(att.verify_play_integrity_sync, o.nonce, o.token)
        elif kind == "invokeWithApnsSecret":
            e = att.verify_apns(o.nonce, o.secret)
        else:
            e = await asyncio.to_thread(att.verify_recaptcha_sync, o.token)
        if e:
            return err(400, e)
        return await forward(client, request, session_id)
