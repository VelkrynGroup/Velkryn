"""Polls and quizzes: messages.sendVote / getPollResults / getPollVotes,
poll creation through messages.sendMedia(inputMediaPoll), and stopping a poll
(messages.editMessage with a closed inputMediaPoll - the only edit supported).

A poll message stores media = {"t": "poll", "poll_id": N}, media_kind "poll".
The poll itself lives in `polls`, votes in `poll_votes` (option ids are the
client-chosen bytes, kept as hex). Votes are pushed as updateMessagePoll to
everybody who sees the message, personalised (chosen / correct flags).

Layer 224 (open-answer polls): `open_answers` (any participant can add an option: messages.addPollAnswer, the
creator or the author of an option can delete it: messages.deletePollAnswer), `revoting_disabled`,
`shuffle_answers` (client side), `hide_results_until_close`. A 224 client may send the options as
`inputPollAnswer` (no option id - the server picks one) and `correct_answers` as positions; both are accepted.
Not stored: media attached to options / to the poll, solution_media.

Rules reproduced: 2-10 answers, quiz = exactly one correct answer, quiz votes
can't be changed, closed polls (manually or by close_period / close_date)
reject votes, polls in broadcast channels are anonymous, getPollVotes only for
public polls.
"""
from __future__ import annotations

import json
import secrets
import time

import velkryn.db as db
import velkryn.methods.messages.reactions as rx
from velkryn.tl import TL

_H = None
OK = {"_": "boolTrue"}

MAX_ANSWERS = 10
MAX_QUESTION = 255
MAX_ANSWER = 100
MAX_OPTION_BYTES = 100
VOTES_PAGE = 100


EDIT_FALLBACK = None  # set by __main__: async (client, me, request_obj) -> result


def err(code, message):
    return {"_": "rpc_error", "error_code": code, "error_message": message}


def g(obj, name, default=None):
    try:
        v = getattr(obj, name)
    except AttributeError:
        return default
    return default if v is None else v


def _now() -> int:
    return int(time.time())


# Set by __main__: resolve an InputMedia into a stored descriptor / render a stored descriptor as MessageMedia.
RESOLVE_MEDIA = None   # fn(InputMedia, me) -> (media dict, media_kind, rpc_error)
RENDER_MEDIA = None    # fn(media dict, media_kind, viewer_id) -> MessageMedia TL | None


def _resolve_attached(inp, me):
    """InputMedia attached to a poll / answer / solution -> ({"m":..., "k":...} | None, rpc_error | None)."""
    if inp is None or getattr(inp, "_", "") == "inputMediaEmpty":
        return None, None
    if RESOLVE_MEDIA is None or getattr(inp, "_", "") == "inputMediaPoll":
        return None, err(400, "MEDIA_INVALID")
    m, kind, e = RESOLVE_MEDIA(inp, me)
    if e:
        return None, e
    return {"m": m, "k": kind}, None


def _render_attached(stored, viewer):
    if not stored or RENDER_MEDIA is None:
        return None
    try:
        d = json.loads(stored) if isinstance(stored, str) else stored
        return RENDER_MEDIA(d["m"], d.get("k"), viewer)
    except Exception:
        return None


def poll_hash(p: dict) -> int:
    """Stable int64 over everything a client caches about the poll (question, options, flags, closed state)."""
    import hashlib
    blob = json.dumps([p["question"], [(a["option"], a["text"]) for a in p["answers"]], bool(is_closed(p)),
                       p.get("open_answers"), p.get("revoting_disabled"), p.get("shuffle_answers"),
                       p.get("hide_results_until_close"), p.get("subscribers_only"), p.get("countries_iso2")],
                      sort_keys=True).encode()
    return int.from_bytes(hashlib.sha256(blob).digest()[:8], "big", signed=True)


def unread_count(user_id: int, peer_kind: str, peer_id: int) -> int:
    if peer_kind == "chat":
        where, params = "m.to_chat_id = ?", [peer_id]
    else:
        where, params = "m.to_chat_id IS NULL AND (m.to_user_id = ? OR m.from_user_id = ?)", [peer_id, peer_id]
    return db.get_conn().execute(
        "SELECT COUNT(DISTINCT m.id) c FROM poll_unread_votes u JOIN messages m ON m.id = u.msg_id "
        f"WHERE u.creator_id = ? AND {where}", [user_id] + params).fetchone()["c"]


def topic_unread_count(user_id: int, chat_id: int, topic_id: int) -> int:
    return db.get_conn().execute(
        "SELECT COUNT(DISTINCT m.id) c FROM poll_unread_votes u JOIN messages m ON m.id = u.msg_id "
        "WHERE u.creator_id = ? AND m.to_chat_id = ? AND (m.id = ? OR m.reply_to_top_id = ?)",
        (user_id, chat_id, topic_id, topic_id)).fetchone()["c"]


def init_tables(conn) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS polls (
            poll_id           INTEGER PRIMARY KEY,
            creator_id        INTEGER NOT NULL,
            question          TEXT NOT NULL,
            question_entities TEXT,
            answers           TEXT NOT NULL,
            public_voters     INTEGER NOT NULL DEFAULT 0,
            multiple_choice   INTEGER NOT NULL DEFAULT 0,
            quiz              INTEGER NOT NULL DEFAULT 0,
            closed            INTEGER NOT NULL DEFAULT 0,
            close_period      INTEGER,
            close_date        INTEGER,
            correct           TEXT,
            solution          TEXT,
            solution_entities TEXT,
            date              INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS poll_votes (
            poll_id  INTEGER NOT NULL,
            user_id  INTEGER NOT NULL,
            option   TEXT NOT NULL,
            date     INTEGER NOT NULL,
            PRIMARY KEY (poll_id, user_id, option)
        );
        CREATE INDEX IF NOT EXISTS idx_poll_votes_opt ON poll_votes(poll_id, option);
        CREATE TABLE IF NOT EXISTS poll_unread_votes (
            msg_id     INTEGER NOT NULL,
            creator_id INTEGER NOT NULL,
            voter_id   INTEGER NOT NULL,
            PRIMARY KEY (msg_id, creator_id, voter_id)
        );
        """
    )
    # layer 224 flags (older databases: add the columns once)
    have = {r[1] for r in conn.execute("PRAGMA table_info(polls)")}
    for col in ("open_answers", "revoting_disabled", "shuffle_answers", "hide_results_until_close"):
        if col not in have:
            conn.execute(f"ALTER TABLE polls ADD COLUMN {col} INTEGER NOT NULL DEFAULT 0")
    for col in ("subscribers_only",):  # layer 225
        if col not in have:
            conn.execute(f"ALTER TABLE polls ADD COLUMN {col} INTEGER NOT NULL DEFAULT 0")
    if "countries_iso2" not in have:  # layer 225: JSON list of ISO codes allowed to vote
        conn.execute("ALTER TABLE polls ADD COLUMN countries_iso2 TEXT")
    for col in ("attached_media", "solution_media"):  # layer 224: JSON {"m": media dict, "k": media_kind}
        if col not in have:
            conn.execute(f"ALTER TABLE polls ADD COLUMN {col} TEXT")
    have_u = {r[1] for r in conn.execute("PRAGMA table_info(poll_unread_votes)")}
    if "poll_id" not in have_u:
        conn.execute("ALTER TABLE poll_unread_votes ADD COLUMN poll_id INTEGER")
    conn.commit()


# --------------------------------------------------------------------------
# storage
# --------------------------------------------------------------------------

def get_poll(poll_id: int) -> dict | None:
    r = db.get_conn().execute("SELECT * FROM polls WHERE poll_id = ?", (poll_id,)).fetchone()
    if r is None:
        return None
    p = dict(r)
    p["answers"] = json.loads(p["answers"])
    p["correct"] = json.loads(p["correct"]) if p["correct"] else []
    return p


def poll_of_row(row: dict) -> dict | None:
    """The poll attached to a messages row, or None."""
    try:
        media = json.loads(row.get("media") or "null")
    except (TypeError, ValueError):
        return None
    if not media or media.get("t") != "poll":
        return None
    return get_poll(media["poll_id"])


def is_closed(p: dict) -> bool:
    return bool(p["closed"]) or bool(p["close_date"] and p["close_date"] <= _now())


def make_anonymous(poll_id: int) -> None:
    db.get_conn().execute("UPDATE polls SET public_voters = 0 WHERE poll_id = ?", (poll_id,))
    db.get_conn().commit()


def votes_of(poll_id: int, user_id: int) -> list[str]:
    return [r["option"] for r in db.get_conn().execute(
        "SELECT option FROM poll_votes WHERE poll_id = ? AND user_id = ?", (poll_id, user_id))]


def set_votes(poll_id: int, user_id: int, options: list[str]) -> None:
    conn = db.get_conn()
    conn.execute("DELETE FROM poll_votes WHERE poll_id = ? AND user_id = ?", (poll_id, user_id))
    now = _now()
    for o in options:
        conn.execute("INSERT INTO poll_votes (poll_id, user_id, option, date) VALUES (?,?,?,?)",
                     (poll_id, user_id, o, now))
    conn.commit()


# --------------------------------------------------------------------------
# creation (called from __main__.resolve_input_media)
# --------------------------------------------------------------------------

def _next_option(taken: set[str]) -> str:
    """A free option id (hex), same shape the official clients use: the ASCII digit string of a counter."""
    n = 0
    while str(n).encode().hex() in taken:
        n += 1
    return str(n).encode().hex()


def _twe(t) -> tuple[str, list | None]:
    text = g(t, "text", "") or ""
    ents = [e._get_recursive_dict() if isinstance(e, TL) else e for e in (g(t, "entities") or [])]
    return text, ents or None


def create_from_input(media, me: dict):
    """inputMediaPoll -> (media_dict, "poll", None) | (None, None, rpc_error)."""
    p = media.poll
    q, q_ents = _twe(p.question)
    if not q.strip() or len(q) > MAX_QUESTION:
        return None, None, err(400, "POLL_QUESTION_INVALID")
    raw = list(p.answers or [])
    if len(raw) < 2 or len(raw) > MAX_ANSWERS:
        return None, None, err(400, "POLL_ANSWERS_INVALID")
    answers, seen = [], set()
    for a in raw:
        text, ents = _twe(a.text)
        opt = bytes(g(a, "option", b"") or b"")
        if not text.strip() or len(text) > MAX_ANSWER:
            return None, None, err(400, "POLL_ANSWERS_INVALID")
        if len(opt) > MAX_OPTION_BYTES:
            return None, None, err(400, "POLL_OPTION_INVALID")
        if opt:
            if opt.hex() in seen:
                return None, None, err(400, "POLL_OPTION_DUPLICATE")
            seen.add(opt.hex())
        # opt == b"": layer-224 inputPollAnswer - the server picks the option id (below, after the explicit ones)
        a_media, me_err = _resolve_attached(g(a, "media"), me)
        if me_err:
            return None, None, me_err
        item = {"text": text, "entities": ents, "option": opt.hex()}
        if a_media:
            item["media"] = a_media
        answers.append(item)
    for a in answers:
        if not a["option"]:
            a["option"] = _next_option(seen)
            seen.add(a["option"])
    quiz = bool(g(p, "quiz", False))
    multiple = bool(g(p, "multiple_choice", False))
    correct = []
    for c in g(media, "correct_answers") or []:
        if isinstance(c, int):  # layer 224: position of the correct answer in `answers`
            if not 0 <= c < len(answers):
                return None, None, err(400, "QUIZ_CORRECT_ANSWER_INVALID")
            correct.append(answers[c]["option"])
        else:  # layer 223: the option id itself
            correct.append(bytes(c).hex())
    solution = sol_ents = None
    if quiz:
        if multiple:
            return None, None, err(400, "QUIZ_MULTIPLE_INVALID")
        if not correct:
            return None, None, err(400, "QUIZ_CORRECT_ANSWERS_EMPTY")
        if len(correct) > 1 or correct[0] not in seen:
            return None, None, err(400, "QUIZ_CORRECT_ANSWERS_TOO_MUCH" if len(correct) > 1 else "QUIZ_CORRECT_ANSWER_INVALID")
        if g(media, "solution"):
            solution = media.solution[:200]
            sol_ents = [e._get_recursive_dict() for e in (g(media, "solution_entities") or [])] or None
    attached, e1 = _resolve_attached(g(media, "attached_media"), me)
    sol_media, e2 = _resolve_attached(g(media, "solution_media"), me)
    if e1 or e2:
        return None, None, e1 or e2
    if sol_media and not (quiz and solution):
        sol_media = None
    now = _now()
    close_period = g(p, "close_period")
    close_date = g(p, "close_date")
    if close_date:
        if close_date <= now:
            return None, None, err(400, "POLL_CLOSE_DATE_INVALID")
    elif close_period:
        if not (5 <= close_period <= 2678400):
            return None, None, err(400, "POLL_CLOSE_DATE_INVALID")
        close_date = now + close_period
    # layer 225: only channel subscribers may vote / only users from the listed countries may vote
    iso = []
    for c_ in g(p, "countries_iso2") or []:
        c_ = str(c_).upper()
        if c_ not in iso:
            iso.append(c_)
    if iso:
        from velkryn.methods.payments import countries as _cn
        known = {r[0] for r in _cn.COUNTRIES}
        if len(iso) > 50 or any(c_ not in known for c_ in iso):
            return None, None, err(400, "POLL_COUNTRIES_INVALID")
    poll_id = secrets.randbelow(2 ** 62 - 2 ** 40) + 2 ** 40
    conn = db.get_conn()
    conn.execute(
        "INSERT INTO polls (poll_id, creator_id, question, question_entities, answers, public_voters, "
        "multiple_choice, quiz, close_period, close_date, correct, solution, solution_entities, date, "
        "open_answers, revoting_disabled, shuffle_answers, hide_results_until_close, attached_media, solution_media, "
        "subscribers_only, countries_iso2) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (poll_id, me["id"], q, json.dumps(q_ents) if q_ents else None, json.dumps(answers),
         int(bool(g(p, "public_voters", False))), int(multiple), int(quiz), close_period or None,
         close_date or None, json.dumps(correct) if correct else None, solution,
         json.dumps(sol_ents) if sol_ents else None, now,
         int(bool(g(p, "open_answers", False)) and not quiz), int(bool(g(p, "revoting_disabled", False))),
         int(bool(g(p, "shuffle_answers", False))), int(bool(g(p, "hide_results_until_close", False))),
         json.dumps(attached) if attached else None, json.dumps(sol_media) if sol_media else None,
         int(bool(g(p, "subscribers_only", False))), json.dumps(iso) if iso else None))
    conn.commit()
    return {"t": "poll", "poll_id": poll_id}, "poll", None


# --------------------------------------------------------------------------
# TL
# --------------------------------------------------------------------------

def _tw(text: str, ents_json) -> TL:
    ents = json.loads(ents_json) if isinstance(ents_json, str) else ents_json
    return TL.from_dict({"_": "textWithEntities", "text": text, "entities": [TL.from_dict(e) for e in ents or []]})


def _answer_tl(a: dict, viewer: int | None = None) -> TL:
    tl = TL.from_dict({"_": "pollAnswer", "text": _tw(a["text"], a["entities"]), "option": bytes.fromhex(a["option"])})
    if a.get("media"):  # layer 224: media attached to an option
        tl.media = _render_attached(a["media"], viewer)
    if a.get("added_by"):  # layer 224: an option a participant added to an open-answer poll
        tl.added_by = TL.from_dict({"_": "peerUser", "user_id": a["added_by"]})
        tl.date = a.get("date") or 0
    return tl


def poll_tl(p: dict, viewer: int | None = None) -> TL:
    tl = TL.from_dict({
        "_": "poll", "id": p["poll_id"], "closed": is_closed(p), "public_voters": bool(p["public_voters"]),
        "multiple_choice": bool(p["multiple_choice"]), "quiz": bool(p["quiz"]),
        "question": _tw(p["question"], p["question_entities"]),
        "answers": [_answer_tl(a, viewer) for a in p["answers"]],
        "close_period": p["close_period"], "close_date": p["close_date"],
    })
    # Layer-224 fields are not part of the classic `poll` constructor, so they are set as plain attributes:
    # TL.encode writes them for 224 connections and ignores them for the others.
    tl.open_answers = bool(p.get("open_answers"))
    tl.revoting_disabled = bool(p.get("revoting_disabled"))
    tl.shuffle_answers = bool(p.get("shuffle_answers"))
    tl.hide_results_until_close = bool(p.get("hide_results_until_close"))
    tl.creator = viewer is not None and p["creator_id"] == viewer
    tl.subscribers_only = bool(p.get("subscribers_only"))  # layer 225
    iso = json.loads(p["countries_iso2"]) if p.get("countries_iso2") else None
    tl.countries_iso2 = iso or None
    tl.hash = poll_hash(p)
    return tl


def results_tl(p: dict, viewer: int | None) -> TL:
    conn = db.get_conn()
    counts = {r["option"]: r["c"] for r in conn.execute(
        "SELECT option, COUNT(*) c FROM poll_votes WHERE poll_id = ? GROUP BY option", (p["poll_id"],))}
    total = conn.execute("SELECT COUNT(DISTINCT user_id) c FROM poll_votes WHERE poll_id = ?",
                         (p["poll_id"],)).fetchone()["c"]
    mine = set(votes_of(p["poll_id"], viewer)) if viewer else set()
    reveal = bool(mine) or is_closed(p)
    # layer 224 "hide results until the poll closes": counts stay 0 (a 223 client has no such notion)
    hidden = bool(p.get("hide_results_until_close")) and not is_closed(p)
    if hidden:
        counts, total = {}, 0
    results = [TL.from_dict({
        "_": "pollAnswerVoters", "chosen": a["option"] in mine,
        "correct": bool(p["quiz"] and reveal and a["option"] in p["correct"]),
        "option": bytes.fromhex(a["option"]), "voters": counts.get(a["option"], 0),
    }) for a in p["answers"]]
    recent = None
    if p["public_voters"] and not hidden:
        recent = [TL.from_dict({"_": "peerUser", "user_id": r["user_id"]}) for r in conn.execute(
            "SELECT user_id, MAX(date) d FROM poll_votes WHERE poll_id = ? GROUP BY user_id "
            "ORDER BY d DESC, user_id DESC LIMIT 3", (p["poll_id"],))] or None
    show_sol = p["quiz"] and reveal and p["solution"]
    unread = bool(viewer and p["creator_id"] == viewer and conn.execute(
        "SELECT 1 FROM poll_unread_votes WHERE poll_id = ? AND creator_id = ? LIMIT 1", (p["poll_id"], viewer)).fetchone())
    tl = TL.from_dict({
        "_": "pollResults", "min": False, "results": results, "total_voters": total, "recent_voters": recent,
        "solution": p["solution"] if show_sol else None,
        "solution_entities": ([TL.from_dict(e) for e in json.loads(p["solution_entities"])]
                              if show_sol and p["solution_entities"] else (None if not show_sol else [])),
    })
    tl.has_unread_votes = unread
    # layer 225 pollResults.can_view_stats: the poll's author can open stats.getPollStats (chat admins can call it too)
    tl.can_view_stats = bool(viewer and p["creator_id"] == viewer)
    if show_sol and p.get("solution_media"):
        tl.solution_media = _render_attached(p["solution_media"], viewer)
    return tl


def media_tl(poll_id: int, viewer: int | None) -> TL:
    p = get_poll(poll_id)
    if p is None:
        return TL.from_dict({"_": "messageMediaUnsupported"})
    tl = TL.from_dict({"_": "messageMediaPoll", "poll": poll_tl(p, viewer), "results": results_tl(p, viewer)})
    if p.get("attached_media"):
        tl.attached_media = _render_attached(p["attached_media"], viewer)
    return tl


def action_tl(action_type: str, data: dict):
    """Service-message action rows written by this module."""
    if action_type == "poll_append_answer":
        return TL.from_dict({"_": "messageActionPollAppendAnswer", "answer": _answer_tl(data["answer"])})
    if action_type == "poll_delete_answer":
        return TL.from_dict({"_": "messageActionPollDeleteAnswer", "answer": _answer_tl(data["answer"])})
    return None


def _update_for(p: dict, viewer: int) -> TL:
    return TL.from_dict({"_": "updateMessagePoll", "poll_id": p["poll_id"], "poll": poll_tl(p, viewer),
                         "results": results_tl(p, viewer)})


def _envelope(p, viewer_row, extra_chats=None):
    voters = [r["user_id"] for r in db.get_conn().execute(
        "SELECT DISTINCT user_id FROM poll_votes WHERE poll_id = ? LIMIT 50", (p["poll_id"],))] if p["public_voters"] else []
    return TL.from_dict(_H.build_updates(
        [_update_for(p, viewer_row["id"])], _H.users_tl_for_ids({viewer_row["id"], *voters}, viewer_row),
        extra_chats or [], _now()))


async def broadcast(client, me, kind, target, row, p) -> TL:
    mine = None
    for uid in rx.audience(kind, target, row, me["id"]):
        viewer = db.get_user(uid)
        if viewer is None:
            continue
        chats = [TL.from_dict(_H.chat_or_channel_tl(target, uid))] if kind == "chat" else []
        env = _envelope(p, viewer, chats)
        if uid == me["id"]:
            mine = env
        await client.server.push_to_users({uid}, env, exclude_client=client)
    return mine


# --------------------------------------------------------------------------
# RPC
# --------------------------------------------------------------------------

def register(pilt, helpers) -> None:
    global _H
    _H = helpers
    on = pilt.on_message
    current_user = helpers.current_user

    def load(me, peer, msg_id):
        kind, target, row, e = rx.locate(me, peer, msg_id)
        if e:
            return None, None, None, None, e
        p = poll_of_row(row)
        if p is None:
            return None, None, None, None, err(400, "MESSAGE_ID_INVALID")
        return kind, target, row, p, None

    @on("messages.sendVote")
    async def send_vote(client, request, session_id):
        me = current_user(client)
        if me is None:
            return helpers.AUTH_KEY_UNREGISTERED
        kind, target, row, p, e = load(me, request.obj.peer, request.obj.msg_id)
        if e:
            return e
        if is_closed(p):
            return err(400, "MESSAGE_POLL_CLOSED")
        if kind == "chat" and target["kind"] != "broadcast" and not db.is_chat_member(target["id"], me["id"]):
            return err(403, "CHAT_WRITE_FORBIDDEN")
        if p.get("subscribers_only") and not (kind == "chat" and db.is_chat_member(target["id"], me["id"])):
            return err(403, "USER_NOT_PARTICIPANT")  # layer 225: subscribers only
        if p.get("countries_iso2") and not p["creator_id"] == me["id"]:
            from velkryn.methods.payments import giveaways as _gw
            if not (_gw.user_countries(me["id"]) & set(json.loads(p["countries_iso2"]))):
                return err(403, "POLL_VOTE_COUNTRY_FORBIDDEN")  # layer 225: voters limited by phone country
        valid = {a["option"] for a in p["answers"]}
        opts = []
        for b in request.obj.options or []:
            h = bytes(b).hex()
            if h not in valid:
                return err(400, "OPTION_INVALID")
            if h not in opts:
                opts.append(h)
        if len(opts) > 1 and not p["multiple_choice"]:
            return err(400, "OPTIONS_TOO_MUCH")
        had = votes_of(p["poll_id"], me["id"])
        if had and (p["quiz"] or p.get("revoting_disabled")):
            return err(400, "REVOTE_NOT_ALLOWED")
        if not opts and p["quiz"]:
            return err(400, "REVOTE_NOT_ALLOWED")
        if opts != had:
            set_votes(p["poll_id"], me["id"], opts)
            if opts and p["creator_id"] != me["id"]:  # layer 224: unread poll votes for the poll's author
                db.get_conn().execute(
                    "INSERT OR IGNORE INTO poll_unread_votes (msg_id, creator_id, voter_id, poll_id) VALUES (?,?,?,?)",
                    (row["id"], p["creator_id"], me["id"], p["poll_id"]))
                db.get_conn().commit()
        return await broadcast(client, me, kind, target, row, get_poll(p["poll_id"]))

    # ---------------- layer 224: unread poll votes ----------------

    def _unread_poll_ids(me_id: int, kind: str, target: dict, top_msg_id=None) -> list[int]:
        if kind == "chat":
            where, params = "m.to_chat_id = ?", [target["id"]]
        else:
            where, params = "m.to_chat_id IS NULL AND (m.to_user_id = ? OR m.from_user_id = ?)", [target["id"], target["id"]]
        if top_msg_id:
            where += " AND (m.reply_to_top_id = ? OR m.id = ?)"
            params += [top_msg_id, top_msg_id]
        return [r["id"] for r in db.get_conn().execute(
            "SELECT DISTINCT m.id FROM poll_unread_votes u JOIN messages m ON m.id = u.msg_id "
            f"WHERE u.creator_id = ? AND {where} ORDER BY m.id DESC", [me_id] + params)]

    @on("messages.getUnreadPollVotes")
    async def get_unread_poll_votes(client, request, session_id):
        me = current_user(client)
        if me is None:
            return helpers.AUTH_KEY_UNREGISTERED
        o = request.obj
        resolved = helpers.resolve_input_peer(o.peer, me)
        if resolved is None:
            return err(400, "PEER_ID_INVALID")
        kind, target = resolved
        ids = _unread_poll_ids(me["id"], kind, target, g(o, "top_msg_id"))
        if o.offset_id:
            ids = [i for i in ids if i < o.offset_id]
        if o.max_id:
            ids = [i for i in ids if i <= o.max_id]
        if o.min_id:
            ids = [i for i in ids if i > o.min_id]
        total = len(ids)
        ids = ids[max(0, o.add_offset or 0):][:max(1, min(o.limit or 50, 100))]
        rows = [db.get_message(i) for i in ids]
        msgs = [helpers.row_to_tl_message(r, me["id"]) for r in rows if r]
        uids = {me["id"]} | {r["from_user_id"] for r in rows}
        chats = [TL.from_dict(helpers.chat_or_channel_tl(target, me["id"]))] if kind == "chat" else []
        users = helpers.users_tl_for_ids(uids, me)
        if kind == "chat" and target["kind"] != "chat":
            return {"_": "messages.channelMessages", "pts": target.get("pts") or 0, "count": total,
                    "messages": msgs, "topics": [], "chats": chats, "users": users}
        return {"_": "messages.messages", "messages": msgs, "topics": [], "chats": chats, "users": users}

    @on("messages.readPollVotes")
    async def read_poll_votes(client, request, session_id):
        me = current_user(client)
        if me is None:
            return helpers.AUTH_KEY_UNREGISTERED
        o = request.obj
        resolved = helpers.resolve_input_peer(o.peer, me)
        if resolved is None:
            return err(400, "PEER_ID_INVALID")
        kind, target = resolved
        ids = _unread_poll_ids(me["id"], kind, target, g(o, "top_msg_id"))
        if ids:
            db.get_conn().execute(
                f"DELETE FROM poll_unread_votes WHERE creator_id = ? AND msg_id IN ({','.join('?' * len(ids))})",
                [me["id"]] + ids)
            db.get_conn().commit()
        pts = (target.get("pts") or 0) if kind == "chat" and target["kind"] != "chat" else db.get_user_pts(me["id"])
        return {"_": "messages.affectedHistory", "pts": pts, "pts_count": 0, "offset": 0}

    @on("messages.getPollResults")
    async def get_poll_results(client, request, session_id):
        me = current_user(client)
        if me is None:
            return helpers.AUTH_KEY_UNREGISTERED
        kind, target, row, p, e = load(me, request.obj.peer, request.obj.msg_id)
        if e:
            return e
        chats = [TL.from_dict(helpers.chat_or_channel_tl(target, me["id"]))] if kind == "chat" else []
        return _envelope(p, me, chats)

    @on("messages.addPollAnswer")
    async def add_poll_answer(client, request, session_id):
        """Layer 224: any participant adds an option to an open-answer poll."""
        me = current_user(client)
        if me is None:
            return helpers.AUTH_KEY_UNREGISTERED
        o = request.obj
        kind, target, row, p, e = load(me, o.peer, o.msg_id)
        if e:
            return e
        if is_closed(p):
            return err(400, "MESSAGE_POLL_CLOSED")
        if not p.get("open_answers"):
            return err(400, "POLL_ANSWERS_INVALID")
        if kind == "chat" and target["kind"] != "broadcast" and not db.is_chat_member(target["id"], me["id"]):
            return err(403, "CHAT_WRITE_FORBIDDEN")
        text, ents = _twe(o.answer.text)
        if not text.strip() or len(text) > MAX_ANSWER:
            return err(400, "POLL_ANSWERS_INVALID")
        if len(p["answers"]) >= MAX_ANSWERS:
            return err(400, "POLL_ANSWERS_TOO_MUCH")
        if any(a["text"] == text for a in p["answers"]):
            return err(400, "POLL_OPTION_DUPLICATE")
        opt = _next_option({a["option"] for a in p["answers"]})
        new = {"text": text, "entities": ents, "option": opt, "added_by": me["id"], "date": _now()}
        a_media, me_err = _resolve_attached(g(o.answer, "media"), me)
        if me_err:
            return me_err
        if a_media:
            new["media"] = a_media
        answers = p["answers"] + [new]
        db.get_conn().execute("UPDATE polls SET answers = ? WHERE poll_id = ?", (json.dumps(answers), p["poll_id"]))
        db.get_conn().commit()
        res = await broadcast(client, me, kind, target, row, get_poll(p["poll_id"]))
        if not (kind == "chat" and target["kind"] == "broadcast"):
            # "X added an option" service message replying to the poll
            try:
                import velkryn.methods.messages.messages_ext as mx
                svc = mx._add_service(me["id"], target["id"] if kind == "user" else None,
                                      target["id"] if kind == "chat" else None, "poll_append_answer",
                                      {"answer": new}, reply_to=row["id"])
                svc_row = db.get_message(svc["id"])
                await mx._sync(client, me, kind, target, [mx._new_msg_update(me, kind, target, svc_row)])
            except Exception:
                import logging
                logging.getLogger(__name__).exception("poll append service message")
        return res

    @on("messages.deletePollAnswer")
    async def delete_poll_answer(client, request, session_id):
        """Layer 224: the poll's creator (or whoever added the option) removes an option and its votes."""
        me = current_user(client)
        if me is None:
            return helpers.AUTH_KEY_UNREGISTERED
        o = request.obj
        kind, target, row, p, e = load(me, o.peer, o.msg_id)
        if e:
            return e
        if is_closed(p):
            return err(400, "MESSAGE_POLL_CLOSED")
        opt = bytes(o.option).hex()
        victim = next((a for a in p["answers"] if a["option"] == opt), None)
        if victim is None:
            return err(400, "OPTION_INVALID")
        if p["creator_id"] != me["id"] and victim.get("added_by") != me["id"]:
            return err(403, "MESSAGE_AUTHOR_REQUIRED")
        if len(p["answers"]) <= 2 or opt in p["correct"]:
            return err(400, "POLL_ANSWERS_INVALID")
        answers = [a for a in p["answers"] if a["option"] != opt]
        conn = db.get_conn()
        conn.execute("UPDATE polls SET answers = ? WHERE poll_id = ?", (json.dumps(answers), p["poll_id"]))
        conn.execute("DELETE FROM poll_votes WHERE poll_id = ? AND option = ?", (p["poll_id"], opt))
        conn.commit()
        res = await broadcast(client, me, kind, target, row, get_poll(p["poll_id"]))
        if not (kind == "chat" and target["kind"] == "broadcast"):
            # "X removed an option" service message replying to the poll (layer 224 messageActionPollDeleteAnswer)
            try:
                import velkryn.methods.messages.messages_ext as mx
                svc = mx._add_service(me["id"], target["id"] if kind == "user" else None,
                                      target["id"] if kind == "chat" else None, "poll_delete_answer",
                                      {"answer": victim}, reply_to=row["id"])
                svc_row = db.get_message(svc["id"])
                await mx._sync(client, me, kind, target, [mx._new_msg_update(me, kind, target, svc_row)])
            except Exception:
                import logging
                logging.getLogger(__name__).exception("poll delete service message")
        return res

    @on("messages.getPollVotes")
    async def get_poll_votes(client, request, session_id):
        me = current_user(client)
        if me is None:
            return helpers.AUTH_KEY_UNREGISTERED
        o = request.obj
        kind, target, row, p, e = load(me, o.peer, o.id)
        if e:
            return e
        if not p["public_voters"] or (kind == "chat" and target["kind"] == "broadcast"):
            return err(403, "BROADCAST_FORBIDDEN")
        conn = db.get_conn()
        opt = None
        if g(o, "option") is not None:
            opt = bytes(o.option).hex()
            if opt not in {a["option"] for a in p["answers"]}:
                return err(400, "OPTION_INVALID")
        try:
            off = int(o.offset) if g(o, "offset") else 0
        except ValueError:
            off = 0
        limit = max(1, min(int(o.limit or 50), VOTES_PAGE))
        if opt is not None:
            total = conn.execute("SELECT COUNT(*) c FROM poll_votes WHERE poll_id = ? AND option = ?",
                                 (p["poll_id"], opt)).fetchone()["c"]
            rows = conn.execute(
                "SELECT user_id, date FROM poll_votes WHERE poll_id = ? AND option = ? "
                "ORDER BY date DESC, user_id DESC LIMIT ? OFFSET ?", (p["poll_id"], opt, limit, off)).fetchall()
            votes = [TL.from_dict({"_": "messagePeerVoteInputOption",
                                   "peer": TL.from_dict({"_": "peerUser", "user_id": r["user_id"]}),
                                   "date": r["date"]}) for r in rows]
        else:
            total = conn.execute("SELECT COUNT(DISTINCT user_id) c FROM poll_votes WHERE poll_id = ?",
                                 (p["poll_id"],)).fetchone()["c"]
            rows = conn.execute(
                "SELECT user_id, MAX(date) date, GROUP_CONCAT(option) opts FROM poll_votes WHERE poll_id = ? "
                "GROUP BY user_id ORDER BY date DESC, user_id DESC LIMIT ? OFFSET ?",
                (p["poll_id"], limit, off)).fetchall()
            order = {a["option"]: i for i, a in enumerate(p["answers"])}
            votes = []
            for r in rows:
                peer = TL.from_dict({"_": "peerUser", "user_id": r["user_id"]})
                opts = sorted(r["opts"].split(","), key=lambda h: order.get(h, 0))
                if p["multiple_choice"]:
                    votes.append(TL.from_dict({"_": "messagePeerVoteMultiple", "peer": peer, "date": r["date"],
                                               "options": [bytes.fromhex(h) for h in opts]}))
                else:
                    votes.append(TL.from_dict({"_": "messagePeerVote", "peer": peer, "date": r["date"],
                                               "option": bytes.fromhex(opts[0])}))
        more = off + len(rows) < total
        chats = [TL.from_dict(helpers.chat_or_channel_tl(target, me["id"]))] if kind == "chat" else []
        return {"_": "messages.votesList", "count": total, "votes": votes, "chats": chats,
                "users": helpers.users_tl_for_ids({me["id"], *(r["user_id"] for r in rows)}, me),
                "next_offset": str(off + len(rows)) if more else None}

    @on("messages.editMessage")
    async def edit_message(client, request, session_id):
        """"Stop poll" edit; every other edit (text / caption / media) goes to EDIT_FALLBACK."""
        me = current_user(client)
        if me is None:
            return helpers.AUTH_KEY_UNREGISTERED
        o = request.obj
        m = g(o, "media")
        if m is None or m._ != "inputMediaPoll":
            if EDIT_FALLBACK is None:
                return err(400, "MESSAGE_EDIT_UNSUPPORTED")
            return await EDIT_FALLBACK(client, me, o)
        kind, target, row, p, e = load(me, o.peer, o.id)
        if e:
            return e
        is_admin = kind == "chat" and (target["creator_id"] == me["id"] or db.is_chat_admin(target["id"], me["id"]))
        if p["creator_id"] != me["id"] and row["from_user_id"] != me["id"] and not is_admin:
            return err(403, "MESSAGE_AUTHOR_REQUIRED")
        if not g(m.poll, "closed", False):
            return err(400, "MESSAGE_NOT_MODIFIED")
        if is_closed(p):
            return err(400, "MESSAGE_POLL_CLOSED")
        db.get_conn().execute("UPDATE polls SET closed = 1 WHERE poll_id = ?", (p["poll_id"],))
        db.get_conn().commit()
        return await broadcast(client, me, kind, target, row, get_poll(p["poll_id"]))
