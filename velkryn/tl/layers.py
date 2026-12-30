"""Serving several TL layers (223, 224, 225, 227, 228, 229, 231, 232 and 233) from one server.

How it works
------------
* ``tools/resources/api.tl`` / ``generated/api_tl.py`` is the schema velkryn has always served. It is what
  "layer 223" means here (the project's own wording - strictly it is the 222 schema plus the 223 pieces
  that were added by hand, see CHANGES_RU.md). It is used for connections on layer <= 223 and for
  connections whose layer is not known yet. **Nothing about that path changed.**
* ``tools/resources/layer224.tl`` -> ``generated/layer224_tl.py`` is a delta: the constructors and methods
  that are new or have a new constructor id in layer 224. They live in the same ``MAP`` (constructor ids
  never collide between layers), so *decoding* needs no layer at all: whatever id the client sends is found.
    - a method/constructor that exists in both layers is registered as "<name>_L224"; ``TL.decode`` renames
      it back to "<name>", so every handler (``on_message("messages.getPollResults")``) serves both layers;
    - a brand-new one (``messages.addPollAnswer``) is registered under its own name.
* *Encoding* is where the layer matters: the application builds objects by canonical name
  (``{"_": "poll", ...}``) and ``Client.encrypt`` encodes them inside ``encode_layer(client.layer)``. For a
  connection on layer >= 224 ``TL.encode`` swaps the name for its layer-224 variant (and fills the few
  required fields that did not exist in 223). The same object therefore goes out in the right shape to each
  connection - which is exactly what ``Server.push_to_users`` needs when one user has a 223 and a 224 device.

Layer 225 works the same way on top of 224 (``layer225.tl`` = delta over api.tl + layer224.tl, generated into
``layer225_tl.py``): a 225 connection gets the ``_L225`` variant of a constructor when there is one, else the
``_L224`` variant, else the classic one. Objects that exist only in a newer layer than the connection speaks are
replaced by a harmless equivalent (service actions -> messageActionEmpty, entities -> messageEntityUnknown) or
dropped (updates). Layer 227 (``layer227.tl``, delta over 225) works the same way; 226 is served with the 225 schema, layers above 227 with the 227 one (best effort); layers below 223 and unknown
layers with the classic schema, exactly as before.
"""
from __future__ import annotations

import contextlib
from contextvars import ContextVar
from typing import Any, Iterator

from velkryn.tl.generated import LAYER_NEW_NAMES, LAYER_VARIANTS, DOWN_VARIANTS, OLD_NEW_NAMES

BASE_LAYER = 223
LATEST_LAYER = 233
STORAGE_LAYER = 228  # markups are stored in the lossless 228 shape (229 re-shapes buttons; conversion happens per client on encode)
SUPPORTED_LAYERS = (214, 215, 216, 217, 218, 219, 220, 221, 222, BASE_LAYER, 224, 225, LATEST_LAYER)
# oldest layer with its own (downward) overlay: every layer from 214 to 222 has one (tl/generated/layer<N>_tl.py), so each of them is served with
# its own schema; below 214 - classic, as before
OLDEST_LAYER = 214

# Layer used by TL.encode on this task: None = classic (223) schema, 224 / 225 = overlay variants.
_current: ContextVar[int | None] = ContextVar("velkryn_tl_layer", default=None)

# Required fields that exist in the 224 variant but not in the 223 constructor, with the value to use when the
# application did not set them (everything new that is optional - flags.N?type - is simply left out).
ENCODE_DEFAULTS: dict[int, dict[str, dict[str, Any]]] = {
    224: {
        "poll": {"hash": 0},
        "dialog": {"unread_poll_votes_count": 0},
        "forumTopic": {"unread_poll_votes_count": 0},
        "updateMessagePollVote": {"positions": []},
    },
    229: {
        "keyboardButton": {"type": {"_": "buttonTypeDefault"}},
        "replyInlineMarkup": {"flags": 0},
        "pageBlockBlockquote": {"flags": 0},
        "sendMessageTextDraftAction": {"flags": 0},
        "inputSendMessageRichMessageDraftAction": {"flags": 0},
        "sendMessageRichMessageDraftAction": {"flags": 0},
    },
    228: {
        "botCommand": {"flags": 0},
        "pageBlockOrderedList": {"flags": 0},
        "pageListOrderedItemText": {"flags": 0, "checkbox": False, "checked": False},
        "pageListOrderedItemBlocks": {"flags": 0, "checkbox": False, "checked": False},
    },
    227: {
        "pageListItemText": {"flags": 0, "checkbox": False, "checked": False},
        "pageListItemBlocks": {"flags": 0, "checkbox": False, "checked": False},
        "pageListOrderedItemText": {"flags": 0, "checkbox": False, "checked": False},
        "pageListOrderedItemBlocks": {"flags": 0, "checkbox": False, "checked": False},
    },
    225: {
        "auth.sentCodePaymentRequired": {"premium_days": 0},
        "inputStorePaymentAuthCode": {"premium_days": 0},
    },
}

# Optional fields of newer layers that TL.from_dict keeps although the classic constructor has no such parameter.
EXTRA_FIELDS: dict[str, tuple[str, ...]] = {
    "channelParticipantBanned": ("rank",),                         # layer 225
    "userFull": ("noforwards_my_enabled", "noforwards_peer_enabled", "wallet_card", "share_theme"),  # layer 224
    "messageReplyHeader": ("poll_option", "quote_rich"),                        # layer 224: reply to one option of a poll
    "reactionsNotifySettings": ("poll_votes_notify_from",),        # layer 224
    # layer 227
    "message": ("from_rank", "guestchat_via_from", "rich_message"),
    "channelFull": ("guard_bot_id", "share_theme"),                              # layer 227: bot that vets join requests
    "updateBotChatInviteRequester": ("query_id",),                 # layer 227
    "draftMessage": ("rich_message",),                             # layer 227
    "connectedBot": ("device", "date", "location"),                # layer 227
    # layer 228
    "channel": ("linked_community_id", "pinned_msg_id"),
    "botCommand": ("ephemeral",),
    "pageBlockOrderedList": ("reversed", "start", "type"),
    "pageListOrderedItemText": ("value", "type"),
    "pageListOrderedItemBlocks": ("value", "type"),
    # layer 229
    "user": ("linked_community_id",),
    "ephemeralMessage": ("welcome_template", "invert_media", "noforwards", "rich_message", "chat_instance", "anchor_msg_id"),
    "sendMessageTextDraftAction": ("can_stop", "keep_on_stop"),
    "inputSendMessageRichMessageDraftAction": ("can_stop", "keep_on_stop"),
    "sendMessageRichMessageDraftAction": ("can_stop", "keep_on_stop"),
    "pageBlockBlockquote": ("collapsed",),
    "messageActionStarGiftUnique": ("name_hidden", "message"),
    "inputInvoiceStarGiftResale": ("show_name", "message"),
    # layer 227: to-do style list items (the 227 variant carries the checkbox flags, the classic constructor has none)
    "pageListItemText": ("checkbox", "checked"),
    "pageListItemBlocks": ("checkbox", "checked"),
    "pageListOrderedItemText": ("checkbox", "checked"),
    "pageListOrderedItemBlocks": ("checkbox", "checked"),
}

# What a connection that cannot know a layer-224-only constructor gets instead of it. Only objects that can sit
# inside an older constructor's field are listed (service-message actions and entities); updates are filtered by
# Server.push_to_users, requests are never encoded by the server.
_NEW_ANYWHERE: frozenset[str] = frozenset().union(*LAYER_NEW_NAMES.values()) if LAYER_NEW_NAMES else frozenset()


def effective_layer(announced: int | None) -> int | None:
    """Map the layer a client announced (invokeWithLayer) to the schema used for encoding to it:
    None (classic, 223 and older/unknown), 224, or 225 (225 and anything newer)."""
    if announced is None:
        return None
    try:
        n = int(announced)
    except (TypeError, ValueError):
        return None
    if n >= 233:
        return 233
    if n >= 232:
        return 232
    if n >= 231:
        return 231
    if n >= 229:
        return 229
    if n >= 228:
        return 228
    if n >= 227:
        return 227
    if n >= 225:
        return 225
    if n >= 224:
        return 224
    if 214 <= n <= 222:  # downward overlays (tl/generated/layer214_tl.py ... layer222_tl.py); 223 and unknown stay classic
        return n
    return None


def current_layer() -> int | None:
    return _current.get()


@contextlib.contextmanager
def encode_layer(announced: int | None) -> Iterator[None]:
    """Everything TL.encode()d inside this block is encoded for a connection that announced `announced`."""
    token = _current.set(effective_layer(announced))
    try:
        yield
    finally:
        _current.reset(token)


def min_layer_of(name: str) -> int:
    """First layer a constructor/method exists in (BASE_LAYER for everything in the classic schema)."""
    for layer, names in LAYER_NEW_NAMES.items():
        if name in names:
            return layer
    for layer, names in OLD_NEW_NAMES.items():
        if name in names:
            return layer
    return OLDEST_LAYER


# downward overlays that list EVERY constructor differing from the classic schema (222 / 221 are deltas over each other)
_FULL_DOWN = frozenset({214, 215, 216, 217, 218, 219, 220})


def _variant_for(layer: int, name: str) -> str | None:
    """Newest registered variant of `name` that a connection speaking `layer` can parse."""
    if layer < BASE_LAYER:  # downward: 222 knows the 222 shapes, 221 the 221 ones (and, for what did not change since, the 222 ones)
        if layer in _FULL_DOWN:  # each of these overlays lists every constructor whose id differs from the classic one
            return DOWN_VARIANTS[layer].get(name)
        if layer == 221 and name in DOWN_VARIANTS[221]:
            return DOWN_VARIANTS[221][name]
        return DOWN_VARIANTS[222].get(name)
    for lay in sorted(LAYER_VARIANTS, reverse=True):
        if lay <= layer and name in LAYER_VARIANTS[lay]:
            return LAYER_VARIANTS[lay][name]
    return None


def _defaults_for(layer: int, name: str) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for lay in sorted(ENCODE_DEFAULTS):
        if lay <= layer:
            out.update(ENCODE_DEFAULTS[lay].get(name, {}))
    return out


def adapt_for_encode(obj: dict) -> dict:
    """Called by TL.encode with the object as a dict. Returns `obj` itself when nothing changes (the common case,
    and always for classic connections), otherwise a modified copy."""
    name = obj["_"]
    layer = _current.get()
    if layer is None:
        if name not in _NEW_ANYWHERE:
            return obj
        return _fallback_for_old_layer(obj, name)
    if min_layer_of(name) > layer:  # exists only in a newer layer than this connection speaks
        return _fallback_for_old_layer(obj, name)
    if layer <= 215 and name in _PINNED_TOPIC_UPDATES:  # 214: forum topics lived in channels.*, their pin updates carried channel_id
        return _old_pinned_topic_update(obj, name)
    variant = _variant_for(layer, name)
    if layer < BASE_LAYER:
        if variant is None:
            return obj
        out = dict(obj)
        out["_"] = variant
        return _adapt_old(name, out, layer)
    if variant is None:
        if layer >= 229 and name == "replyKeyboardMarkup":  # same constructor id in 229, but its buttons changed shape
            return _buttons_229(name, dict(obj))
        return obj
    out = dict(obj)
    out["_"] = variant
    if layer >= 229 and name in ("replyInlineMarkup", "replyKeyboardMarkup"):
        out = _buttons_229(name, out)
    if layer >= 228:
        out = _adapt_228(name, out, layer)
    if layer >= 229:
        out = _adapt_229(name, out)
    if layer >= 231:
        out = _adapt_231(name, out)
    for field, value in _defaults_for(layer, name).items():
        if field not in out:
            out[field] = list(value) if isinstance(value, list) else value
    return out


# Rarity of a gift attribute (layer 222+: StarGiftAttributeRarity object) -> rarity_permille (layer 221).
_RARITY_PERMILLE = {
    "starGiftAttributeRarityUncommon": 200, "starGiftAttributeRarityRare": 100,
    "starGiftAttributeRarityEpic": 40, "starGiftAttributeRarityLegendary": 10,
}


_PINNED_TOPIC_UPDATES = ("updatePinnedForumTopic", "updatePinnedForumTopics")


def _old_pinned_topic_update(obj: dict, name: str) -> dict:
    peer = obj.get("peer")
    cid = _g(peer, "channel_id") or _g(peer, "chat_id") or 0
    out: dict = {"_": "updateChannelPinnedTopic" if name == "updatePinnedForumTopic" else "updateChannelPinnedTopics", "flags": 0, "channel_id": cid}
    if name == "updatePinnedForumTopic":
        out["topic_id"] = obj.get("topic_id", 0)
        if obj.get("pinned"):
            out["pinned"] = True
    elif obj.get("order") is not None:
        out["order"] = list(obj["order"])
    return out


# Requests of layer 214 whose methods were later renamed (channels.*ForumTopic* -> messages.*ForumTopic*, InputChannel -> InputPeer),
# and requests whose parameter type changed afterwards. Handlers only know the new form; normalize_decoded converts.
_OLD_TOPIC_METHODS = {
    "channels.createForumTopic": "messages.createForumTopic", "channels.getForumTopics": "messages.getForumTopics",
    "channels.getForumTopicsByID": "messages.getForumTopicsByID", "channels.editForumTopic": "messages.editForumTopic",
    "channels.updatePinnedForumTopic": "messages.updatePinnedForumTopic", "channels.deleteTopicHistory": "messages.deleteTopicHistory", "channels.reorderPinnedForumTopics": "messages.reorderPinnedForumTopics",
}


def _channel_to_peer(ch: Any) -> Any:
    from velkryn.tl.tl import TL
    n = _nm(ch)
    if n == "inputChannel":
        return TL.from_dict({"_": "inputPeerChannel", "channel_id": _g(ch, "channel_id"), "access_hash": _g(ch, "access_hash")})
    if n == "inputChannelFromMessage":
        return TL.from_dict({"_": "inputPeerChannelFromMessage", "peer": _g(ch, "peer"), "msg_id": _g(ch, "msg_id"), "channel_id": _g(ch, "channel_id")})
    return ch


def _normalize_214(obj: Any) -> Any:
    from velkryn.tl.tl import TL
    name = getattr(obj, "_", "")
    new = _OLD_TOPIC_METHODS.get(name)
    if new is not None:
        res = type(new, (TL,), {})()
        res.__dict__.update({k: v for k, v in obj.__dict__.items() if k != "channel"})
        res.peer = _channel_to_peer(getattr(obj, "channel", None))
        res._ = new
        for fname, ftyp in __import__("velkryn.tl.generated", fromlist=["NAME_MAP"]).NAME_MAP.get(new, {}).get("params", {}).items():
            if fname not in res.__dict__ and fname != "flags":
                setattr(res, fname, None)
        if new == "messages.createForumTopic":
            res.title_missing = None
        return res
    if name == "account.updateColor" and not isinstance(getattr(obj, "color", None), (dict, TL)):
        d = {"_": "peerColor"}
        if getattr(obj, "color", None) is not None:
            d["color"] = obj.color
        if getattr(obj, "background_emoji_id", None) is not None:
            d["background_emoji_id"] = obj.background_emoji_id
        obj.color = TL.from_dict(d) if len(d) > 1 else None
    elif name == "account.getUniqueGiftChatThemes" and isinstance(getattr(obj, "offset", None), int):
        obj.offset = str(obj.offset) if obj.offset else ""
    return obj


def _days_to_months(days: Any) -> int:
    return max(1, int(round(int(days or 0) / 30.4167)))


def _peer_chat_id(p: Any) -> int | None:
    n = _nm(p)
    if n == "peerChat":
        return _g(p, "chat_id")
    if n == "peerChannel":
        return _g(p, "channel_id")
    return None


def _adapt_old(name: str, out: dict, layer: int = 221) -> dict:
    """Re-shapes for layers older than the classic schema (221 and older: gift attributes carry rarity_permille, urlAuthResultAccepted.url
    is required; 216: premium gifts count months, stories_max_id is an int, group call messages are flat, ...)."""
    if layer <= 216:
        out = _adapt_216(name, out)
    if layer <= 214:
        out = _adapt_214(name, out)
    if name in ("starGiftAttributeModel", "starGiftAttributePattern", "starGiftAttributeBackdrop") and "rarity_permille" not in out:
        r = out.get("rarity")
        permille = _g(r, "permille") if r is not None else None
        if permille is None:
            permille = _RARITY_PERMILLE.get(_nm(r), 0) if r is not None else 0
        out["rarity_permille"] = int(permille)
    elif name == "urlAuthResultAccepted" and out.get("url") is None:
        out["url"] = ""
    elif name == "webPageAttributeStarGiftAuction" and layer in (218, 219):  # 218 / 219: the auction page carries its three colours
        for color, default in _AUCTION_PAGE_COLORS.items():
            if out.get(color) is None:
                out[color] = default
    return out


# layers 218 / 219: webPageAttributeStarGiftAuction.{center,edge,text}_color are required (223 dropped them: clients pick their own)
_AUCTION_PAGE_COLORS = {"center_color": 0x2F4B73, "edge_color": 0x16243A, "text_color": 0xFFFFFF}


def _adapt_214(name: str, out: dict) -> dict:
    """Layer 214 shapes: forum topic pins are channel updates, ChatThemes.next_offset is an int."""
    if name == "account.chatThemes":
        v = out.get("next_offset")
        if isinstance(v, str):
            if v.isdigit():
                out["next_offset"] = int(v)
            else:
                out.pop("next_offset", None)
    return out


def _adapt_216(name: str, out: dict) -> dict:
    """Layer 216 shapes of objects the handlers build in the classic form."""
    if name in ("messageActionGiftPremium", "messageActionGiftCode", "payments.checkedGiftCode"):
        if "months" not in out:
            out["months"] = _days_to_months(out.get("days"))
    elif name in ("user", "channel"):
        v = out.get("stories_max_id")
        if v is not None and not isinstance(v, int):  # RecentStory -> its max_id (a live-only or empty one means "none")
            mid = _g(v, "max_id")
            if mid:
                out["stories_max_id"] = int(mid)
            else:
                out.pop("stories_max_id", None)
    elif name == "todoCompletion":
        c = out.get("completed_by")
        if c is not None and not isinstance(c, int):
            out["completed_by"] = int(_g(c, "user_id") or 0)
    elif name == "updateGroupCall":
        if out.get("chat_id") is None:
            cid = _peer_chat_id(out.get("peer"))
            if cid is not None:
                out["chat_id"] = cid
    elif name == "updateGroupCallMessage":
        m = out.get("message")
        if m is not None and _nm(m) == "groupCallMessage":
            out["from_id"] = _g(m, "from_id") or {"_": "peerUser", "user_id": 0}
            out["random_id"] = int(_g(m, "id") or 0)
            out["message"] = _g(m, "message") or _twe("")
    return out


def _adapt_228(name: str, out: dict, layer: int = 228) -> dict:
    """Layer 228 re-shapes of objects the handlers still build in the 227 form."""
    try:
        if name == "messages.chatInviteJoinResultWebView" and layer == 228 and "webview" not in out:
            wv = {"_": "webViewResultUrl", "flags": 0, "url": out.pop("url", ""), "fullsize": True}
            if out.get("query_id") is not None:
                wv["query_id"] = out["query_id"]
            out.pop("query_id", None)
            out["webview"] = wv
        elif name == "draftMessage" and out.get("rich_message") is not None:
            rm = out["rich_message"]
            if str(rm.get("_") if isinstance(rm, dict) else getattr(rm, "_", "")).startswith("inputRichMessage"):
                import velkryn.methods.messages.rich_message as rich_mod
                out["rich_message"] = rich_mod.input_to_rich_tl(rm)
    except Exception:
        out.pop("rich_message", None)
    return out


def _adapt_229(name: str, out: dict) -> dict:
    """Layer 229: messages.chatInviteJoinResultWebView carries only query_id (the URL comes from messages.requestChatJoinWebView)."""
    if name == "messages.chatInviteJoinResultWebView":
        out.pop("url", None)
        out.pop("webview", None)
    return out


def _twe(v):
    return {"_": "textWithEntities", "text": v, "entities": []}


def _adapt_231(name: str, out: dict) -> dict:
    """Layer 231: botVerification.description / botVerifierSettings.custom_description are TextWithEntities (handlers build str)."""
    if name == "botVerification" and isinstance(out.get("description"), str):
        out["description"] = _twe(out["description"])
    elif name == "botVerifierSettings" and isinstance(out.get("custom_description"), str):
        out["custom_description"] = _twe(out["custom_description"])
    return out


# ---- layer 229 buttons -------------------------------------------------------------------------------------------
# 229 replaced the keyboardButton* family by keyboardButton{type:ButtonType} (reply keyboards) and by
# keyboardInlineButton{type:InlineButtonType} inside replyInlineMarkup. Handlers/storage keep the classic shapes
# (so all layers share one stored form): they are converted on encode for >= 229 and normalized back on decode.
# (classic constructor, 229 type constructor, copied fields)
_INLINE_TYPES = (
    ("keyboardButtonUrl", "inlineButtonTypeUrl", ("url",)),
    ("keyboardButtonCallback", "inlineButtonTypeCallback", ("requires_password", "data")),
    ("keyboardButtonGame", "inlineButtonTypeGame", ()),
    ("keyboardButtonBuy", "inlineButtonTypeBuy", ()),
    ("keyboardButtonSwitchInline", "inlineButtonTypeSwitchInline", ("same_peer", "query", "peer_types")),
    ("keyboardButtonUrlAuth", "inlineButtonTypeUrlAuth", ("fwd_text", "url", "button_id")),
    ("inputKeyboardButtonUrlAuth", "inputInlineButtonTypeUrlAuth", ("request_write_access", "fwd_text", "url", "bot")),
    ("keyboardButtonWebView", "inlineButtonTypeWebView", ("url",)),
    ("keyboardButtonUserProfile", "inlineButtonTypeUserProfile", ("user_id",)),
    ("inputKeyboardButtonUserProfile", "inputInlineButtonTypeUserProfile", ("user_id",)),
    ("keyboardButtonCopy", "inlineButtonTypeCopy", ("copy_text",)),
)
_REPLY_TYPES = (
    ("keyboardButton", "buttonTypeDefault", ()),
    ("keyboardButtonRequestPhone", "buttonTypeRequestPhone", ()),
    ("keyboardButtonRequestGeoLocation", "buttonTypeRequestGeoLocation", ()),
    ("keyboardButtonRequestPoll", "buttonTypeRequestPoll", ("quiz",)),
    ("keyboardButtonRequestPeer", "buttonTypeRequestPeer", ("button_id", "peer_type", "max_quantity")),
    ("inputKeyboardButtonRequestPeer", "inputButtonTypeRequestPeer",
     ("name_requested", "username_requested", "photo_requested", "button_id", "peer_type", "max_quantity")),
    ("keyboardButtonSimpleWebView", "buttonTypeSimpleWebView", ("url",)),
)
_I_OLD2NEW = {a: (b, f) for a, b, f in _INLINE_TYPES}
_I_NEW2OLD = {b: (a, f) for a, b, f in _INLINE_TYPES}
_R_OLD2NEW = {a: (b, f) for a, b, f in _REPLY_TYPES}
_R_NEW2OLD = {b: (a, f) for a, b, f in _REPLY_TYPES}


def _g(o: Any, key: str) -> Any:
    return o.get(key) if isinstance(o, dict) else getattr(o, key, None)


def _nm(o: Any) -> str:
    return str(_g(o, "_") or "")


def _copy_fields(src: Any, fields: tuple[str, ...]) -> dict:
    out = {}
    for f in fields:
        v = _g(src, f)
        if v is not None and v is not False:
            out[f] = v
    return out


def _new_button(old: Any, inline: bool) -> dict:
    table = _I_OLD2NEW if inline else _R_OLD2NEW
    tname, fields = table.get(_nm(old), ("inlineButtonTypeDisabled", ()) if inline else ("buttonTypeDefault", ()))
    typ = {"_": tname, "flags": 0, **_copy_fields(old, fields)}
    out: dict = {"_": "keyboardInlineButton" if inline else "keyboardButton", "flags": 0, "text": _g(old, "text") or "", "type": typ}
    if _g(old, "style") is not None:
        out["style"] = _g(old, "style")
    return out


def _buttons_229(name: str, out: dict) -> dict:
    """Classic reply/inline markup -> 229 shape (rows of buttons carrying a `type`)."""
    inline = name == "replyInlineMarkup"
    rows = []
    for row in out.get("rows") or []:
        if _nm(row) == "keyboardInlineButtonRow":  # already in the new shape
            rows.append(row)
            continue
        btns = [b if _g(b, "type") is not None else _new_button(b, inline) for b in (_g(row, "buttons") or [])]
        rows.append({"_": "keyboardInlineButtonRow" if inline else "keyboardButtonRow", "buttons": btns})
    out["rows"] = rows
    return out


def _old_button(b: Any, inline: bool) -> Any:
    from velkryn.tl.tl import TL
    typ = _g(b, "type")
    if typ is None:
        return b
    table = _I_NEW2OLD if inline else _R_NEW2OLD
    oname, fields = table.get(_nm(typ), ("keyboardButton", ()))
    d = {"_": oname, "text": _g(b, "text") or "", **_copy_fields(typ, fields)}
    if _g(b, "style") is not None:
        d["style"] = _g(b, "style")
    return TL.from_dict(d)


def normalize_decoded(obj: Any) -> Any:
    """Called by TL.decode for every decoded object: a 229-shaped replyInlineMarkup / replyKeyboardMarkup is rewritten to the
    classic shape the handlers and the storage use."""
    name = getattr(obj, "_", "")
    if getattr(obj, "_layer", None) in (214, 215):
        obj = _normalize_214(obj)
        name = getattr(obj, "_", "")
    if name == "inputInvoiceStarGiftAuctionUpdateBid":  # layer 218 only: raising an existing bid; 219+ folded it into ...AuctionBid{update_bid}
        from velkryn.tl.tl import TL
        res = TL.from_dict({"_": "inputInvoiceStarGiftAuctionBid", "flags": 0, "update_bid": True, "gift_id": getattr(obj, "gift_id", 0),
                            "bid_amount": getattr(obj, "bid_amount", 0)})
        for attr in ("hide_name", "peer", "message"):
            if not hasattr(res, attr):
                setattr(res, attr, False if attr == "hide_name" else None)
        res.update_bid = True
        res._layer = getattr(obj, "_layer", 218)
        return res
    if name not in ("replyInlineMarkup", "replyKeyboardMarkup"):
        return obj
    from velkryn.tl.tl import TL
    inline = name == "replyInlineMarkup"
    rows = []
    for row in getattr(obj, "rows", None) or []:
        btns = [_old_button(b, inline) for b in (getattr(row, "buttons", None) or [])]
        rows.append(TL.from_dict({"_": "keyboardButtonRow", "buttons": btns}))
    obj.rows = rows
    return obj


def _fallback_for_old_layer(obj: dict, name: str) -> dict:
    """A layer-224-only constructor about to be sent to a connection that cannot parse it."""
    if name.startswith("messageAction"):
        return {"_": "messageActionEmpty"}
    if name == "webPageAttributeAiComposeTone":  # layer 225: an empty theme attribute is the harmless stand-in
        return {"_": "webPageAttributeTheme"}
    if name == "requestPeerTypeCreateBot":  # layer 224: older clients can only be asked for an existing bot
        return {"_": "requestPeerTypeUser", "bot": True}
    if name == "sendMessageTextDraftAction":  # layer 215..
        return {"_": "sendMessageTypingAction"}
    if name == "peerColorCollectible" or name == "inputPeerColorCollectible":
        return {"_": "peerColor"}
    if name == "messageMediaVideoStream":  # layer 217..: live-stream media (older clients cannot show it)
        return {"_": "messageMediaUnsupported"}
    if name == "messageMediaWidget":  # layer 233: bot widget (older clients cannot show it)
        return {"_": "messageMediaUnsupported"}
    if name == "botInlineMessageWidget":  # layer 233: an inline result that posts a widget -> plain text result
        out = {"_": "botInlineMessageText", "flags": 0, "message": obj.get("message") or "", "no_webpage": True}
        for k in ("entities", "reply_markup"):
            if obj.get(k) is not None:
                out[k] = obj[k]
        return out
    if name == "webPageAttributeStarGiftAuction":  # layer 217..: gift auction link preview
        return {"_": "webPageAttributeTheme"}
    if name == "sendMessageStopDraftAction":  # layer 229
        return {"_": "sendMessageCancelAction"}
    if name == "sendMessageRichMessageDraftAction" or name == "inputSendMessageRichMessageDraftAction":  # layer 227
        return {"_": "sendMessageTypingAction"}
    if name.startswith("messageEntityDiff") or name == "messageEntityFormattedDate":
        return {"_": "messageEntityUnknown", "offset": obj.get("offset", 0), "length": obj.get("length", 0)}
    return obj


def updates_for_layer(updates: list, announced: int | None) -> list:
    """Drop updates a connection of this layer cannot parse (newer-layer-only ones)."""
    layer = effective_layer(announced) or BASE_LAYER
    return [u for u in updates
            if not _is_update(u) or min_layer_of(getattr(u, "_", "")) <= layer]


def _is_update(obj: Any) -> bool:
    return str(getattr(obj, "_", "")).startswith("update")


# Methods whose RETURN TYPE changed in layer 227: Updates -> messages.ChatInviteJoinResult. A connection that speaks
# 227 gets the updates wrapped into messages.chatInviteJoinResultOk; older ones keep the plain Updates.
JOIN_RESULT_METHODS = frozenset({"messages.importChatInvite", "channels.joinChannel"})


def adapt_result(method: str, result: Any, announced: int | None) -> Any:
    """Re-shape a handler's result for the layer the client announced: the 227 join-result wrapper, and the two 216 return types."""
    if effective_layer(announced) in (215, 216) and result is not None:
        if method == "stories.getPeerMaxIDs":  # layer 216: Vector<int> (the story id, 0 = none), newer: Vector<RecentStory>
            data = result.get("data") if isinstance(result, dict) else getattr(result, "data", None)
            if isinstance(data, list):
                return {"_": "vector", "data": [int(_g(x, "max_id") or 0) if not isinstance(x, int) else x for x in data]}
        elif method == "phone.sendGroupCallMessage":  # layer 216: Bool, newer: Updates
            if str(_nm(result)).startswith("update"):
                return True
    if method == "account.toggleWebBrowserSettingsException" and (effective_layer(announced) or 0) >= 228:
        n = result.get("_") if isinstance(result, dict) else getattr(result, "_", "")
        if n in ("boolTrue", "boolFalse"):  # layer 228: returns Updates instead of Bool
            import time as _t
            return {"_": "updates", "updates": [], "users": [], "chats": [], "date": int(_t.time()), "seq": 0}
        return result
    if method not in JOIN_RESULT_METHODS or (effective_layer(announced) or 0) < 227 or result is None:
        return result
    name = result.get("_") if isinstance(result, dict) else getattr(result, "_", "")
    if not str(name).startswith("updates") and name not in ("updateShort", "updateShortMessage", "updateShortChatMessage",
                                                              "updateShortSentMessage", "updatesCombined", "updatesTooLong"):
        return result  # rpc_error, bool, already a messages.chatInviteJoinResult*, ...
    return {"_": "messages.chatInviteJoinResultOk", "updates": result}
