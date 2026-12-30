"""stats.*, premium.* (boosts), smsjobs.*, fragment.*

  stats      getBroadcastStats / getMegagroupStats / getMessageStats /
             getStoryStats / loadAsyncGraph / getMessagePublicForwards /
             getStoryPublicForwards
  premium    getBoostsList / getMyBoosts / applyBoost / getBoostsStatus /
             getUserBoosts
  smsjobs    isEligibleToJoin / join / leave / updateSettings / getStatus /
             getSmsJob / finishJob
  fragment   getCollectibleInfo

Statistics are computed from what the server really has: participant counts
and join dates (chat_participants.date), message dates and authors
(messages), story views (stories / story_views). Telegram's graphs are
returned as synchronous `statsGraph` with chart JSON ({columns, types, names,
colors}); there are no async graphs, so loadAsyncGraph answers statsGraphError.
Views (msg_views), forwards (msg_fwd) and reactions are real; things the server doesn't track (traffic
sources, languages, notification mute rate) are reported as zero / empty graphs.

Boosts: only Premium accounts have BOOST_SLOTS slots (a slot of a user whose
Premium ran out stops counting and is freed). A slot applied to a channel lasts BOOST_DAYS days; moving a slot to
another channel starts a 7-day cooldown (as in Telegram). Level thresholds are
Telegram's boost counts per level.

SMS jobs: no SMS provider is connected, so no job is ever dispatched, but the
whole participation state machine works (join / leave / settings / status);
jobs can be queued with tools-style inserts into `sms_jobs` and are then served
by getSmsJob / finishJob.

Fragment: collectible usernames/phones live in the `collectibles` table
(filled by an admin); anything not there is COLLECTIBLE_NOT_FOUND.

Storage (init_tables): boost_slots, sms_state, sms_jobs, collectibles.
"""
from __future__ import annotations

import json
import time

import velkryn.db as db
from velkryn.tl import TL
import velkryn.methods.premium.premium as premium
from velkryn.methods.chatlists.chatlists import wrap_on

_H = None
OK = {"_": "boolTrue"}
BOOST_SLOTS = 4
BOOST_DAYS = 90
BOOST_COOLDOWN = 7 * 86400
DAY = 86400
# boosts needed for level 1, 2, 3 ... (Telegram channels)
LEVELS = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 15, 20, 25, 30, 35, 40, 45, 50, 60, 70, 80, 90, 100]
SMS_TERMS_URL = "https://telegram.org/tos/sms-jobs"
GRAPH_DAYS = 14


def err(code: int, message: str) -> dict:
    return {"_": "rpc_error", "error_code": code, "error_message": message}


def _now() -> int:
    return int(time.time())


# --------------------------------------------------------------------------
# schema
# --------------------------------------------------------------------------

def init_tables(conn) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS boost_slots (
            user_id         INTEGER NOT NULL,
            slot            INTEGER NOT NULL,
            chat_id         INTEGER,
            date            INTEGER NOT NULL DEFAULT 0,
            expires         INTEGER NOT NULL DEFAULT 0,
            cooldown_until  INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (user_id, slot)
        );
        CREATE INDEX IF NOT EXISTS idx_boost_slots_chat ON boost_slots(chat_id);

        CREATE TABLE IF NOT EXISTS sms_state (
            user_id             INTEGER PRIMARY KEY,
            joined              INTEGER NOT NULL DEFAULT 0,
            allow_international INTEGER NOT NULL DEFAULT 0,
            total_sent          INTEGER NOT NULL DEFAULT 0,
            total_since         INTEGER NOT NULL DEFAULT 0,
            recent_sent         INTEGER NOT NULL DEFAULT 0,
            recent_since        INTEGER NOT NULL DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS sms_jobs (
            job_id      TEXT PRIMARY KEY,
            user_id     INTEGER NOT NULL,
            phone       TEXT NOT NULL,
            text        TEXT NOT NULL,
            date        INTEGER NOT NULL,
            finished    INTEGER NOT NULL DEFAULT 0,
            error       TEXT
        );

        CREATE TABLE IF NOT EXISTS collectibles (
            kind             TEXT NOT NULL,
            value            TEXT NOT NULL COLLATE NOCASE,
            purchase_date    INTEGER NOT NULL DEFAULT 0,
            currency         TEXT NOT NULL DEFAULT 'USD',
            amount           INTEGER NOT NULL DEFAULT 0,
            crypto_currency  TEXT NOT NULL DEFAULT 'TON',
            crypto_amount    INTEGER NOT NULL DEFAULT 0,
            url              TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (kind, value)
        );
        """
    )


# --------------------------------------------------------------------------
# boosts storage
# --------------------------------------------------------------------------

def ensure_slots(user_id: int) -> list[dict]:
    """Boost slots of a Premium user (created lazily). Non-Premium users have none; leftovers are freed."""
    conn = db.get_conn()
    if not premium.is_premium(user_id):
        conn.execute("UPDATE boost_slots SET chat_id = NULL WHERE user_id = ? AND chat_id IS NOT NULL", (user_id,))
        conn.commit()
        return []
    have = {r["slot"] for r in conn.execute("SELECT slot FROM boost_slots WHERE user_id = ?", (user_id,))}
    for s in range(1, BOOST_SLOTS + 1):
        if s not in have:
            conn.execute("INSERT INTO boost_slots (user_id, slot) VALUES (?, ?)", (user_id, s))
    conn.commit()
    now = _now()
    # expired boosts free their slot
    conn.execute(
        "UPDATE boost_slots SET chat_id = NULL WHERE user_id = ? AND chat_id IS NOT NULL AND expires <= ?",
        (user_id, now),
    )
    conn.commit()
    return [dict(r) for r in conn.execute(
        "SELECT * FROM boost_slots WHERE user_id = ? ORDER BY slot", (user_id,))]


def active_boosts(chat_id: int) -> list[dict]:
    rows = db.get_conn().execute(
        "SELECT user_id, slot, date, expires FROM boost_slots "
        "WHERE chat_id = ? AND expires > ? ORDER BY date DESC, user_id, slot",
        (chat_id, _now()),
    ).fetchall()
    # a boost only counts while its owner still has Premium
    return [dict(r) for r in rows if premium.is_premium(r["user_id"])]


def boost_count(chat_id: int) -> int:
    return len(active_boosts(chat_id))


def level_info(boosts: int) -> tuple[int, int, int | None]:
    """(level, boosts needed for the current level, boosts for the next or None)."""
    level = 0
    for i, need in enumerate(LEVELS, start=1):
        if boosts >= need:
            level = i
    cur = LEVELS[level - 1] if level > 0 else 0
    nxt = LEVELS[level] if level < len(LEVELS) else None
    return level, cur, nxt


def boost_id(user_id: int, slot: int, chat_id: int, date: int) -> str:
    return f"{chat_id}_{user_id}_{slot}_{date}"


# --------------------------------------------------------------------------
# graphs
# --------------------------------------------------------------------------

def day_start(ts: int) -> int:
    return ts - ts % DAY


def graph_json(series: dict[str, list], xs: list[int], kind: str = "line", colors=None) -> dict:
    cols = [["x"] + [x * 1000 for x in xs]]
    types = {"x": "x"}
    names = {}
    clr = {}
    palette = ["#3497ED", "#2373DB", "#9ED448", "#5FB641", "#F5BD25", "#F79E39", "#E65850"]
    for i, (name, vals) in enumerate(series.items()):
        key = f"y{i}"
        cols.append([key] + list(vals))
        types[key] = kind
        names[key] = name
        clr[key] = (colors or palette)[i % len(palette)]
    return {"columns": cols, "types": types, "names": names, "colors": clr}


def graph_tl(series: dict[str, list], xs: list[int], kind: str = "line", **kw) -> dict:
    return {
        "_": "statsGraph",
        "json": {"_": "dataJSON", "data": json.dumps(graph_json(series, xs, kind, **kw))},
    }


ASYNC_GRAPH_TTL = 24 * 3600


def _async_table():
    c = db.get_conn()
    c.execute("CREATE TABLE IF NOT EXISTS stats_async_graphs (token TEXT PRIMARY KEY, user_id INTEGER NOT NULL, "
              "payload TEXT NOT NULL, expires INTEGER NOT NULL)")
    return c


def async_graph_put(user_id: int, series: dict, xs: list, kind: str = "line", zoom: dict | None = None, **kw) -> dict:
    """Store a graph under a fresh token and return ``statsGraphAsync`` (client then calls stats.loadAsyncGraph).
    ``zoom`` maps str(x) -> graph json (as produced by graph_json) for the zoomed view of that point."""
    import secrets
    c = _async_table()
    now = int(time.time())
    c.execute("DELETE FROM stats_async_graphs WHERE expires < ?", (now,))
    token = secrets.token_urlsafe(24)
    payload = {"graph": graph_json(series, xs, kind, **kw), "zoom": zoom or {}}
    if zoom:
        ztoken = secrets.token_urlsafe(24)
        payload["zoom_token"] = ztoken
    c.execute("INSERT INTO stats_async_graphs (token, user_id, payload, expires) VALUES (?,?,?,?)",
              (token, user_id, json.dumps(payload), now + ASYNC_GRAPH_TTL))
    if zoom:                                                 # zoom token resolves to the same payload, per-x lookup
        c.execute("INSERT INTO stats_async_graphs (token, user_id, payload, expires) VALUES (?,?,?,?)",
                  (payload["zoom_token"], user_id, json.dumps(payload), now + ASYNC_GRAPH_TTL))
    c.commit()
    return {"_": "statsGraphAsync", "token": token}


def async_graph_get(user_id: int, token: str):
    if not token or len(token) > 128:
        return None
    r = _async_table().execute("SELECT payload, expires FROM stats_async_graphs WHERE token=? AND user_id=?",
                               (token, user_id)).fetchone()
    if r is None or r["expires"] < int(time.time()):
        return None
    return json.loads(r["payload"])



def empty_graph(name: str, xs: list[int], kind: str = "line") -> dict:
    return graph_tl({name: [0] * len(xs)}, xs, kind)


def days_axis(now: int | None = None) -> list[int]:
    end = day_start(now or _now())
    return [end - DAY * i for i in range(GRAPH_DAYS - 1, -1, -1)]


def count_by_day(rows, xs: list[int]) -> list[int]:
    out = [0] * len(xs)
    idx = {x: i for i, x in enumerate(xs)}
    for (ts,) in rows:
        i = idx.get(day_start(ts))
        if i is not None:
            out[i] += 1
    return out


def cumulative(counts: list[int], base: int) -> list[int]:
    out, run = [], base
    for c in counts:
        run += c
        out.append(run)
    return out


def abs_prev(cur, prev) -> dict:
    return {"_": "statsAbsValueAndPrev", "current": float(cur), "previous": float(prev)}


def pct(part, total) -> dict:
    return {"_": "statsPercentValue", "part": float(part), "total": float(total)}


def range_days(xs: list[int]) -> dict:
    return {"_": "statsDateRangeDays", "min_date": xs[0], "max_date": xs[-1] + DAY - 1}


# --------------------------------------------------------------------------
# collectors
# --------------------------------------------------------------------------

def join_dates(chat_id: int) -> list[int]:
    return [r["date"] for r in db.get_conn().execute(
        "SELECT date FROM chat_participants WHERE chat_id = ?", (chat_id,))]


def message_rows(chat_id: int, since: int) -> list[dict]:
    return [dict(r) for r in db.get_conn().execute(
        "SELECT id, from_user_id, date FROM messages WHERE to_chat_id = ? AND date >= ? "
        "AND action_type IS NULL ORDER BY date",
        (chat_id, since),
    )]


def split_periods(xs: list[int]) -> tuple[int, int]:
    return xs[0], xs[0] - GRAPH_DAYS * DAY


def post_counters(ids: list[int]) -> dict[int, tuple[int, int, int]]:
    """msg_id -> (views, forwards, reactions) from msg_views / msg_fwd / message_reactions."""
    if not ids:
        return {}
    conn = db.get_conn()
    ph = ",".join("?" for _ in ids)
    out = {i: [0, 0, 0] for i in ids}
    for q, k in (("SELECT msg_id, COUNT(*) FROM msg_views WHERE msg_id IN (%s) GROUP BY msg_id", 0),
                 ("SELECT src_msg_id, COUNT(*) FROM msg_fwd WHERE src_msg_id IN (%s) GROUP BY src_msg_id", 1),
                 ("SELECT msg_id, COUNT(*) FROM message_reactions WHERE msg_id IN (%s) GROUP BY msg_id", 2)):
        for mid, c in conn.execute(q % ph, ids).fetchall():
            out[mid][k] = c
    return {k: tuple(v) for k, v in out.items()}


def view_times(ids: list[int]) -> list[int]:
    """Timestamps of the views of these posts (rows from before views were dated count at the post's own date)."""
    if not ids:
        return []
    ph = ",".join("?" for _ in ids)
    return [r[0] for r in db.get_conn().execute(
        f"SELECT COALESCE(v.date, m.date) FROM msg_views v JOIN messages m ON m.id = v.msg_id WHERE v.msg_id IN ({ph})", ids)]


def forward_times(ids: list[int]) -> list[int]:
    if not ids:
        return []
    ph = ",".join("?" for _ in ids)
    return [r[0] for r in db.get_conn().execute(
        f"SELECT m.date FROM msg_fwd f JOIN messages m ON m.id = f.msg_id WHERE f.src_msg_id IN ({ph})", ids)]


def reaction_rows(ids: list[int]) -> list[tuple[str, int]]:
    if not ids:
        return []
    ph = ",".join("?" for _ in ids)
    return [(r[0], r[1]) for r in db.get_conn().execute(
        f"SELECT reaction, date FROM message_reactions WHERE msg_id IN ({ph})", ids)]


def reactions_graph(rows: list[tuple[str, int]], xs: list[int]) -> dict:
    """Reactions per day, one series per reaction (top 6 by count, the rest as Other)."""
    if not rows:
        return empty_graph("Reactions", xs, "bar")
    tally: dict[str, int] = {}
    for r, _ in rows:
        tally[r] = tally.get(r, 0) + 1
    top = [r for r, _ in sorted(tally.items(), key=lambda kv: -kv[1])[:6]]
    series = {r: count_by_day([(d,) for rr, d in rows if rr == r], xs) for r in top}
    other = [(d,) for rr, d in rows if rr not in top]
    if other:
        series["Other"] = count_by_day(other, xs)
    return graph_tl({("" + k): v for k, v in series.items()}, xs, "bar")


def avg(vals: list[int]) -> float:
    return sum(vals) / len(vals) if vals else 0.0


# --------------------------------------------------------------------------
# handlers
# --------------------------------------------------------------------------

def register(pilt, helpers) -> None:
    global _H
    _H = helpers
    on = wrap_on(pilt)
    current_user = helpers.current_user

    def stats_channel(me: dict, inp, want: str | None):
        chat = helpers.resolve_input_channel(inp, me)
        if chat is None:
            return None, err(400, "CHANNEL_INVALID")
        if want == "broadcast" and chat["kind"] != "broadcast":
            return None, err(400, "BROADCAST_REQUIRED")
        if want == "megagroup" and chat["kind"] != "megagroup":
            return None, err(400, "MEGAGROUP_REQUIRED")
        if not db.is_chat_admin(chat["id"], me["id"]):
            return None, err(400, "CHAT_ADMIN_REQUIRED")
        return chat, None

    # ---- stats -------------------------------------------------------------

    @on("stats.getBroadcastStats")
    async def get_broadcast_stats(client, request, session_id):
        me = current_user(client)
        if me is None:
            return helpers.AUTH_KEY_UNREGISTERED
        chat, error = stats_channel(me, request.obj.channel, "broadcast")
        if error is not None:
            return error
        xs = days_axis()
        _, prev_start = split_periods(xs)
        joins = join_dates(chat["id"])
        total = len(joins)
        joined_now = [(d,) for d in joins if d >= xs[0]]
        new_by_day = count_by_day(joined_now, xs)
        base = total - sum(new_by_day)
        followers = cumulative(new_by_day, base)
        msgs = message_rows(chat["id"], prev_start)
        cur_posts = [m for m in msgs if m["date"] >= xs[0]]
        prev_posts = len(msgs) - len(cur_posts)
        posts_by_day = count_by_day([(m["date"],) for m in cur_posts], xs)
        stories = db.get_conn().execute(
            "SELECT COUNT(*) AS c FROM stories WHERE peer_id = ? AND deleted = 0 AND date >= ?",
            (chat["id"], xs[0]),
        ).fetchone()["c"]
        counters = post_counters([m["id"] for m in msgs])
        cur_c = [counters[m["id"]] for m in cur_posts]
        prev_c = [counters[m["id"]] for m in msgs if m["date"] < xs[0]]
        recent = [
            {"_": "postInteractionCountersMessage", "msg_id": m["id"], "views": counters[m["id"]][0],
             "forwards": counters[m["id"]][1], "reactions": counters[m["id"]][2]}
            for m in reversed(cur_posts[-20:])
        ]
        ids = [m["id"] for m in msgs]
        vt = [t for t in view_times(ids) if t >= xs[0]]
        ft = [t for t in forward_times(ids) if t >= xs[0]]
        rr = [(r, d) for r, d in reaction_rows([m["id"] for m in cur_posts]) if d >= xs[0]]
        hours = [0] * 24
        for t in vt:
            hours[(t % DAY) // 3600] += 1
        return {
            "_": "stats.broadcastStats",
            "period": range_days(xs),
            "followers": abs_prev(total, total - len(joined_now)),
            "views_per_post": abs_prev(avg([c[0] for c in cur_c]), avg([c[0] for c in prev_c])),
            "shares_per_post": abs_prev(avg([c[1] for c in cur_c]), avg([c[1] for c in prev_c])),
            "reactions_per_post": abs_prev(avg([c[2] for c in cur_c]), avg([c[2] for c in prev_c])),
            "views_per_story": abs_prev(0, 0),
            "shares_per_story": abs_prev(0, 0),
            "reactions_per_story": abs_prev(0, 0),
            "enabled_notifications": pct(0, max(total, 1)),
            "growth_graph": graph_tl({"Total followers": followers}, xs),
            "followers_graph": graph_tl({"Joined": new_by_day, "Left": [0] * len(xs)}, xs),
            "mute_graph": graph_tl({"Muted": [0] * len(xs), "Unmuted": followers}, xs),
            "top_hours_graph": graph_tl({"Views": hours}, list(range(24)), "bar"),
            "interactions_graph": graph_tl({"Views": count_by_day([(t,) for t in vt], xs),
                                            "Shares": count_by_day([(t,) for t in ft], xs)}, xs),
            "iv_interactions_graph": empty_graph("Instant View", xs),
            "views_by_source_graph": graph_tl({"Channel": count_by_day([(t,) for t in vt], xs)}, xs, "bar"),
            "new_followers_by_source_graph": graph_tl({"Other": new_by_day}, xs, "bar"),
            "languages_graph": graph_tl({"Unknown": [total]}, [0], "pie"),
            "reactions_by_emotion_graph": reactions_graph(rr, xs),
            "story_interactions_graph": empty_graph("Story views", xs),
            "story_reactions_by_emotion_graph": empty_graph("Story reactions", xs, "bar"),
            "recent_posts_interactions": recent,
        }

    @on("stats.getMegagroupStats")
    async def get_megagroup_stats(client, request, session_id):
        me = current_user(client)
        if me is None:
            return helpers.AUTH_KEY_UNREGISTERED
        chat, error = stats_channel(me, request.obj.channel, "megagroup")
        if error is not None:
            return error
        xs = days_axis()
        _, prev_start = split_periods(xs)
        joins = join_dates(chat["id"])
        total = len(joins)
        new_now = [(d,) for d in joins if d >= xs[0]]
        new_by_day = count_by_day(new_now, xs)
        members = cumulative(new_by_day, total - len(new_now))
        msgs = message_rows(chat["id"], prev_start)
        cur = [m for m in msgs if m["date"] >= xs[0]]
        prev = [m for m in msgs if m["date"] < xs[0]]
        msg_by_day = count_by_day([(m["date"],) for m in cur], xs)
        hours = [0] * 24
        weekdays = [0] * 7
        for m in cur:
            hours[(m["date"] % DAY) // 3600] += 1
            weekdays[((m["date"] // DAY) + 3) % 7] += 1  # 1970-01-01 was Thursday
        posters: dict[int, int] = {}
        for m in cur:
            posters[m["from_user_id"]] = posters.get(m["from_user_id"], 0) + 1
        top_posters = sorted(posters.items(), key=lambda kv: -kv[1])[:10]
        admins = [p for p in db.get_chat_participants(chat["id"]) if p.get("is_creator") or p.get("is_admin")]
        inviters: dict[int, int] = {}
        for r in db.get_conn().execute(
            "SELECT inviter_id, COUNT(*) AS c FROM chat_participants WHERE chat_id = ? AND inviter_id != user_id "
            "GROUP BY inviter_id ORDER BY c DESC LIMIT 10", (chat["id"],)):
            inviters[r["inviter_id"]] = r["c"]
        uids = {u for u, _ in top_posters} | {a["user_id"] for a in admins[:10]} | set(inviters) | {me["id"]}
        return {
            "_": "stats.megagroupStats",
            "period": range_days(xs),
            "members": abs_prev(total, total - len(new_now)),
            "messages": abs_prev(len(cur), len(prev)),
            "viewers": abs_prev(len({m["from_user_id"] for m in cur}), len({m["from_user_id"] for m in prev})),
            "posters": abs_prev(len(posters), len({m["from_user_id"] for m in prev})),
            "growth_graph": graph_tl({"Members": members}, xs),
            "members_graph": graph_tl({"Members": members}, xs),
            "new_members_by_source_graph": graph_tl({"Other": new_by_day}, xs, "bar"),
            "languages_graph": graph_tl({"Unknown": [total]}, [0], "pie"),
            "messages_graph": graph_tl({"Messages": msg_by_day}, xs, "bar"),
            "actions_graph": graph_tl({"Joined": new_by_day, "Left": [0] * len(xs)}, xs),
            "top_hours_graph": graph_tl({"Messages": hours}, list(range(24)), "bar"),
            "weekdays_graph": graph_tl({"Messages": weekdays}, list(range(7)), "bar"),
            "top_posters": [{"_": "statsGroupTopPoster", "user_id": u, "messages": c,
                             "avg_chars": 0} for u, c in top_posters],
            "top_admins": [{"_": "statsGroupTopAdmin", "user_id": a["user_id"], "deleted": 0,
                            "kicked": 0, "banned": 0} for a in admins[:10]],
            "top_inviters": [{"_": "statsGroupTopInviter", "user_id": u, "invitations": c}
                             for u, c in inviters.items()],
            "users": helpers.users_tl_for_ids(sorted(uids), me),
        }

    @on("stats.getMessageStats")
    async def get_message_stats(client, request, session_id):
        me = current_user(client)
        if me is None:
            return helpers.AUTH_KEY_UNREGISTERED
        chat, error = stats_channel(me, request.obj.channel, "broadcast")
        if error is not None:
            return error
        msg = db.get_message(request.obj.msg_id)
        if msg is None or msg.get("to_chat_id") != chat["id"]:
            return err(400, "MESSAGE_ID_INVALID")
        xs = [day_start(msg["date"]) + DAY * i for i in range(7)]
        vt = [t for t in view_times([msg["id"]]) if xs[0] <= t < xs[-1] + DAY]
        rr = [(r, d) for r, d in reaction_rows([msg["id"]]) if xs[0] <= d < xs[-1] + DAY]
        return {
            "_": "stats.messageStats",
            "views_graph": graph_tl({"Views": count_by_day([(t,) for t in vt], xs)}, xs),
            "reactions_by_emotion_graph": reactions_graph(rr, xs),
        }

    @on("stats.getStoryStats")
    async def get_story_stats(client, request, session_id):
        me = current_user(client)
        if me is None:
            return helpers.AUTH_KEY_UNREGISTERED
        res = helpers.resolve_input_peer(request.obj.peer, me)
        if res is None:
            return err(400, "PEER_ID_INVALID")
        kind, target = res
        if kind == "user":
            if target["id"] != me["id"]:
                return err(400, "CHAT_ADMIN_REQUIRED")
        elif not db.is_chat_admin(target["id"], me["id"]):
            return err(400, "CHAT_ADMIN_REQUIRED")
        story = db.get_story(target["id"], request.obj.id)
        if story is None:
            return err(400, "STORY_ID_INVALID")
        xs = [day_start(story["date"]) + DAY * i for i in range(2)]
        views = [(r["date"],) for r in db.get_conn().execute(
            "SELECT date FROM story_views WHERE peer_id = ? AND story_id = ?", (target["id"], story["story_id"]))]
        return {
            "_": "stats.storyStats",
            "views_graph": graph_tl({"Views": count_by_day(views, xs)}, xs),
            "reactions_by_emotion_graph": empty_graph("Reactions", xs, "bar"),
        }

    @on("stats.loadAsyncGraph")
    async def load_async_graph(client, request, session_id):
        me = current_user(client)
        if me is None:
            return helpers.AUTH_KEY_UNREGISTERED
        token = request.obj.token or ""
        row = async_graph_get(me["id"], token)
        if row is None:
            return {"_": "statsGraphError", "error": "Graph token is not valid"}
        x = getattr(request.obj, "x", None)
        zoom = row.get("zoom") or {}
        if x is not None:                                   # zoomed view requested (x = tapped point)
            z = zoom.get(str(x))
            if z is None:
                return {"_": "statsGraphError", "error": "No data for the selected period"}
            return {"_": "statsGraph", "json": {"_": "dataJSON", "data": json.dumps(z)}}
        return {"_": "statsGraph", "json": {"_": "dataJSON", "data": json.dumps(row["graph"])},
                **({"zoom_token": row["zoom_token"]} if row.get("zoom_token") else {})}

    def no_forwards(me: dict, chats=None) -> dict:
        return {
            "_": "stats.publicForwards", "count": 0, "forwards": [],
            "chats": chats or [], "users": helpers.users_tl_for_ids([me["id"]], me),
        }

    @on("stats.getMessagePublicForwards")
    async def get_message_public_forwards(client, request, session_id):
        """Public forwards of a channel post: the copies of it (msg_fwd.src_msg_id) that sit in public
        channels / supergroups (chats with a username), newest first, paged by an opaque offset
        (the id of the last message of the previous page)."""
        me = current_user(client)
        if me is None:
            return helpers.AUTH_KEY_UNREGISTERED
        chat, error = stats_channel(me, request.obj.channel, "broadcast")
        if error is not None:
            return error
        if db.get_message(request.obj.msg_id) is None:
            return err(400, "MESSAGE_ID_INVALID")
        try:
            after = int(request.obj.offset) if request.obj.offset else 0
        except ValueError:
            return err(400, "OFFSET_INVALID")
        limit = max(1, min(int(request.obj.limit or 50), 100))
        conn = db.get_conn()
        base = ("FROM msg_fwd f JOIN messages m ON m.id = f.msg_id JOIN chats c ON c.id = m.to_chat_id "
                "WHERE f.src_msg_id = ? AND c.username IS NOT NULL AND c.username != ''")
        total = conn.execute("SELECT COUNT(*) " + base, (request.obj.msg_id,)).fetchone()[0]
        sql = "SELECT m.id AS mid " + base + (" AND m.id < ?" if after else "") + " ORDER BY m.id DESC LIMIT ?"
        params = [request.obj.msg_id] + ([after] if after else []) + [limit]
        ids = [r[0] for r in conn.execute(sql, params).fetchall()]
        forwards, chats, user_ids, seen = [], [], {me["id"]}, set()
        for mid in ids:
            row = db.get_message(mid)
            if row is None:
                continue
            forwards.append(TL.from_dict({"_": "publicForwardMessage", "message": helpers.row_to_tl_message(row, me["id"])}))
            user_ids.add(row["from_user_id"])
            cid = row.get("to_chat_id")
            if cid and cid not in seen:
                seen.add(cid)
                c = db.get_chat(cid)
                if c is not None:
                    chats.append(helpers.chat_or_channel_tl(c, me["id"]))
        out = {"_": "stats.publicForwards", "count": total, "forwards": forwards,
               "chats": chats, "users": helpers.users_tl_for_ids(sorted(user_ids), me)}
        if len(ids) == limit:
            out["next_offset"] = str(ids[-1])
        return out

    @on("stats.getStoryPublicForwards")
    async def get_story_public_forwards(client, request, session_id):
        me = current_user(client)
        if me is None:
            return helpers.AUTH_KEY_UNREGISTERED
        res = helpers.resolve_input_peer(request.obj.peer, me)
        if res is None:
            return err(400, "PEER_ID_INVALID")
        kind, target = res
        if (kind == "user" and target["id"] != me["id"]) or (
            kind == "chat" and not db.is_chat_admin(target["id"], me["id"])
        ):
            return err(400, "CHAT_ADMIN_REQUIRED")
        if db.get_story(target["id"], request.obj.id) is None:
            return err(400, "STORY_ID_INVALID")
        return no_forwards(me)

    # ---- premium / boosts ---------------------------------------------------

    def boost_peer(me: dict, peer, need_admin: bool):
        res = helpers.resolve_input_peer(peer, me)
        if res is None or res[0] != "chat" or res[1]["kind"] not in ("megagroup", "broadcast"):
            return None, err(400, "PEER_ID_INVALID")
        chat = res[1]
        if need_admin and not db.is_chat_admin(chat["id"], me["id"]):
            return None, err(400, "CHAT_ADMIN_REQUIRED")
        return chat, None

    def boost_tl(b: dict, chat_id: int) -> dict:
        return {
            "_": "boost", "id": boost_id(b["user_id"], b["slot"], chat_id, b["date"]),
            "user_id": b["user_id"], "date": b["date"], "expires": b["expires"],
        }

    @on("premium.getBoostsStatus")
    async def get_boosts_status(client, request, session_id):
        me = current_user(client)
        if me is None:
            return helpers.AUTH_KEY_UNREGISTERED
        chat, error = boost_peer(me, request.obj.peer, need_admin=False)
        if error is not None:
            return error
        ensure_slots(me["id"])
        total = boost_count(chat["id"])
        level, cur, nxt = level_info(total)
        mine = [b["slot"] for b in active_boosts(chat["id"]) if b["user_id"] == me["id"]]
        username = chat.get("username")
        url = f"https://t.me/{username}?boost" if username else f"https://t.me/c/{chat['id']}?boost"
        out = {
            "_": "premium.boostsStatus", "level": level, "current_level_boosts": cur,
            "boosts": total, "boost_url": url,
        }
        if nxt is not None:
            out["next_level_boosts"] = nxt
        if mine:
            out["my_boost"] = True
            out["my_boost_slots"] = mine
        return out

    @on("premium.getBoostsList")
    async def get_boosts_list(client, request, session_id):
        me = current_user(client)
        if me is None:
            return helpers.AUTH_KEY_UNREGISTERED
        chat, error = boost_peer(me, request.obj.peer, need_admin=True)
        if error is not None:
            return error
        limit = max(1, min(request.obj.limit or 50, 100))
        try:
            offset = int(request.obj.offset or 0)
        except ValueError:
            return err(400, "OFFSET_INVALID")
        rows = [] if getattr(request.obj, "gifts", False) else active_boosts(chat["id"])
        page = rows[offset:offset + limit]
        out = {
            "_": "premium.boostsList", "count": len(rows),
            "boosts": [boost_tl(b, chat["id"]) for b in page],
            "users": helpers.users_tl_for_ids(sorted({b["user_id"] for b in page} | {me["id"]}), me),
        }
        if offset + limit < len(rows):
            out["next_offset"] = str(offset + limit)
        return out

    @on("premium.getUserBoosts")
    async def get_user_boosts(client, request, session_id):
        me = current_user(client)
        if me is None:
            return helpers.AUTH_KEY_UNREGISTERED
        chat, error = boost_peer(me, request.obj.peer, need_admin=True)
        if error is not None:
            return error
        user = helpers.resolve_input_user(request.obj.user_id, me)
        if user is None:
            return err(400, "USER_ID_INVALID")
        rows = [b for b in active_boosts(chat["id"]) if b["user_id"] == user["id"]]
        return {
            "_": "premium.boostsList", "count": len(rows),
            "boosts": [boost_tl(b, chat["id"]) for b in rows],
            "users": helpers.users_tl_for_ids(sorted({user["id"], me["id"]}), me),
        }

    def my_boosts_tl(me: dict) -> dict:
        slots = ensure_slots(me["id"])
        out, chats = [], {}
        for s in slots:
            item = {"_": "myBoost", "slot": s["slot"], "date": s["date"], "expires": s["expires"]}
            if s["chat_id"]:
                chat = db.get_chat(s["chat_id"])
                if chat is not None:
                    item["peer"] = helpers.peer_dict_for_chat(chat)
                    chats[chat["id"]] = helpers.chat_or_channel_tl(chat, me["id"])
            if s["cooldown_until"] > _now():
                item["cooldown_until_date"] = s["cooldown_until"]
            out.append(item)
        return {
            "_": "premium.myBoosts", "my_boosts": out, "chats": list(chats.values()),
            "users": helpers.users_tl_for_ids([me["id"]], me),
        }

    @on("premium.getMyBoosts")
    async def get_my_boosts(client, request, session_id):
        me = current_user(client)
        if me is None:
            return helpers.AUTH_KEY_UNREGISTERED
        return my_boosts_tl(me)

    @on("premium.applyBoost")
    async def apply_boost(client, request, session_id):
        me = current_user(client)
        if me is None:
            return helpers.AUTH_KEY_UNREGISTERED
        chat, error = boost_peer(me, request.obj.peer, need_admin=False)
        if error is not None:
            return error
        slots = {s["slot"]: s for s in ensure_slots(me["id"])}
        wanted = list(getattr(request.obj, "slots", None) or [])
        now = _now()
        if not wanted:
            free = [s for s in slots.values() if not s["chat_id"] and s["cooldown_until"] <= now]
            if not free:
                return err(400, "BOOSTS_EMPTY")
            wanted = [free[0]["slot"]]
        for n in wanted:
            if n not in slots:
                return err(400, "BOOSTS_EMPTY")
            if slots[n]["cooldown_until"] > now:
                return err(420, f"FLOOD_WAIT_{slots[n]['cooldown_until'] - now}")
        conn = db.get_conn()
        for n in wanted:
            s = slots[n]
            if s["chat_id"] == chat["id"]:
                # re-applying to the same channel only prolongs it
                conn.execute(
                    "UPDATE boost_slots SET expires = ? WHERE user_id = ? AND slot = ?",
                    (now + BOOST_DAYS * DAY, me["id"], n),
                )
                continue
            cooldown = now + BOOST_COOLDOWN if s["chat_id"] else 0
            conn.execute(
                "UPDATE boost_slots SET chat_id = ?, date = ?, expires = ?, cooldown_until = ? "
                "WHERE user_id = ? AND slot = ?",
                (chat["id"], now, now + BOOST_DAYS * DAY, cooldown, me["id"], n),
            )
        conn.commit()
        return my_boosts_tl(me)

    # ---- smsjobs ------------------------------------------------------------

    def sms_state(user_id: int) -> dict:
        conn = db.get_conn()
        conn.execute("INSERT OR IGNORE INTO sms_state (user_id) VALUES (?)", (user_id,))
        conn.commit()
        return dict(conn.execute("SELECT * FROM sms_state WHERE user_id = ?", (user_id,)).fetchone())

    @on("smsjobs.isEligibleToJoin")
    async def is_eligible_to_join(client, request, session_id):
        me = current_user(client)
        if me is None:
            return helpers.AUTH_KEY_UNREGISTERED
        return {"_": "smsjobs.eligibleToJoin", "terms_url": SMS_TERMS_URL,
                "monthly_sent_sms": sms_state(me["id"])["total_sent"]}

    @on("smsjobs.join")
    async def sms_join(client, request, session_id):
        me = current_user(client)
        if me is None:
            return helpers.AUTH_KEY_UNREGISTERED
        st = sms_state(me["id"])
        if st["joined"]:
            return OK
        now = _now()
        db.get_conn().execute(
            "UPDATE sms_state SET joined = 1, total_since = CASE WHEN total_since = 0 THEN ? ELSE total_since END, "
            "recent_since = ? WHERE user_id = ?", (now, now, me["id"]))
        db.get_conn().commit()
        return OK

    @on("smsjobs.leave")
    async def sms_leave(client, request, session_id):
        me = current_user(client)
        if me is None:
            return helpers.AUTH_KEY_UNREGISTERED
        sms_state(me["id"])
        db.get_conn().execute("UPDATE sms_state SET joined = 0 WHERE user_id = ?", (me["id"],))
        db.get_conn().commit()
        return OK

    @on("smsjobs.updateSettings")
    async def sms_update_settings(client, request, session_id):
        me = current_user(client)
        if me is None:
            return helpers.AUTH_KEY_UNREGISTERED
        if not sms_state(me["id"])["joined"]:
            return err(400, "NOT_JOINED")
        db.get_conn().execute(
            "UPDATE sms_state SET allow_international = ? WHERE user_id = ?",
            (1 if getattr(request.obj, "allow_international", False) else 0, me["id"]))
        db.get_conn().commit()
        return OK

    @on("smsjobs.getStatus")
    async def sms_get_status(client, request, session_id):
        me = current_user(client)
        if me is None:
            return helpers.AUTH_KEY_UNREGISTERED
        st = sms_state(me["id"])
        if not st["joined"]:
            return err(400, "NOT_JOINED")
        out = {
            "_": "smsjobs.status", "recent_sent": st["recent_sent"],
            "recent_since": st["recent_since"] or _now(), "recent_remains": max(0, 100 - st["recent_sent"]),
            "total_sent": st["total_sent"], "total_since": st["total_since"] or _now(),
            "terms_url": SMS_TERMS_URL,
        }
        if st["allow_international"]:
            out["allow_international"] = True
        return out

    def own_job(me: dict, job_id: str):
        if not sms_state(me["id"])["joined"]:
            return None, err(400, "NOT_JOINED")
        row = db.get_conn().execute(
            "SELECT * FROM sms_jobs WHERE job_id = ? AND user_id = ?", (job_id or "", me["id"])).fetchone()
        if row is None:
            return None, err(400, "SMSJOB_ID_INVALID")
        return dict(row), None

    @on("smsjobs.getSmsJob")
    async def sms_get_job(client, request, session_id):
        me = current_user(client)
        if me is None:
            return helpers.AUTH_KEY_UNREGISTERED
        job, error = own_job(me, request.obj.job_id)
        if error is not None:
            return error
        if job["finished"]:
            return err(400, "SMSJOB_ID_INVALID")
        return {"_": "smsJob", "job_id": job["job_id"], "phone_number": job["phone"], "text": job["text"]}

    @on("smsjobs.finishJob")
    async def sms_finish_job(client, request, session_id):
        me = current_user(client)
        if me is None:
            return helpers.AUTH_KEY_UNREGISTERED
        job, error = own_job(me, request.obj.job_id)
        if error is not None:
            return error
        if job["finished"]:
            return err(400, "SMSJOB_ID_INVALID")
        failure = getattr(request.obj, "error", None)
        conn = db.get_conn()
        conn.execute("UPDATE sms_jobs SET finished = 1, error = ? WHERE job_id = ?", (failure, job["job_id"]))
        if failure is None:
            conn.execute(
                "UPDATE sms_state SET total_sent = total_sent + 1, recent_sent = recent_sent + 1 WHERE user_id = ?",
                (me["id"],))
        conn.commit()
        return OK

    # ---- fragment -------------------------------------------------------------

    @on("fragment.getCollectibleInfo")
    async def get_collectible_info(client, request, session_id):
        me = current_user(client)
        if me is None:
            return helpers.AUTH_KEY_UNREGISTERED
        col = request.obj.collectible
        name = getattr(col, "_", None)
        if name == "inputCollectibleUsername":
            kind, value = "username", (col.username or "").lstrip("@")
        elif name == "inputCollectiblePhone":
            kind, value = "phone", (col.phone or "").lstrip("+")
        else:
            return err(400, "COLLECTIBLE_INVALID")
        row = db.get_conn().execute(
            "SELECT * FROM collectibles WHERE kind = ? AND value = ?", (kind, value)).fetchone()
        if row is None:
            return err(400, "COLLECTIBLE_NOT_FOUND")
        return {
            "_": "fragment.collectibleInfo", "purchase_date": row["purchase_date"],
            "currency": row["currency"], "amount": row["amount"],
            "crypto_currency": row["crypto_currency"], "crypto_amount": row["crypto_amount"],
            "url": row["url"] or f"https://fragment.com/{'username' if kind == 'username' else 'number'}/{value}",
        }
