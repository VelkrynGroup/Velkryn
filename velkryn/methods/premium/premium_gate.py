"""Central Premium gate.

Some Premium-only features were reachable for everybody because the individual handlers never checked the
subscription.  Instead of patching ~25 handlers in 10 modules, ``install(pilt)`` puts a tiny guard in front of the
handlers of those methods.  The dispatcher runs handlers in order and uses the first non-``None`` result, so the guard
either answers ``400 PREMIUM_ACCOUNT_REQUIRED`` or returns ``None`` and the real handler runs as before.
Clearing/removing a setting is never blocked (so a user whose Premium expired can still switch things off).
"""
from __future__ import annotations

from loguru import logger

import velkryn.methods.premium.premium as premium

DENIED = {"_": "rpc_error", "error_code": 400, "error_message": "PREMIUM_ACCOUNT_REQUIRED"}


def _set(obj, *names) -> bool:
    return any(getattr(obj, n, None) is not None for n in names)


def _flt_has_color(obj) -> bool:
    return getattr(getattr(obj, "filter", None), "color", None) is not None


def _privacy_voice(obj) -> bool:
    if getattr(getattr(obj, "key", None), "_", "") != "inputPrivacyKeyVoiceMessages":
        return False
    rules = list(getattr(obj, "rules", None) or [])
    return any(getattr(r, "_", "") != "inputPrivacyValueAllowAll" for r in rules)


def _global_privacy(obj) -> bool:
    return bool(getattr(getattr(obj, "settings", None), "new_noncontact_peers_require_premium", None))


# method -> predicate(request.obj) -> True when the call needs Premium (None = always)
GATES = {
    # boosts: only Premium accounts own boost slots
    "premium.applyBoost": None,
    # Telegram Business
    "account.updateBusinessWorkHours": lambda o: _set(o, "business_work_hours"),
    "account.updateBusinessLocation": lambda o: _set(o, "business_location"),
    "account.updateBusinessGreetingMessage": lambda o: _set(o, "message"),
    "account.updateBusinessAwayMessage": lambda o: _set(o, "message"),
    "account.updateBusinessIntro": lambda o: _set(o, "intro"),
    "account.updateConnectedBot": lambda o: not getattr(o, "deleted", False),
    "account.createBusinessChatLink": None,
    "messages.editQuickReplyShortcut": None,
    "messages.sendQuickReplyMessages": None,
    # folders / saved messages tags
    "messages.toggleDialogFilterTags": lambda o: bool(getattr(o, "enabled", False)),
    "messages.updateDialogFilter": _flt_has_color,
    "messages.updateSavedReactionTag": lambda o: bool((getattr(o, "title", "") or "").strip()),
    # misc Premium-only actions
    "messages.transcribeAudio": None,
    "messages.transcribeAudioFile": None,
    "stories.activateStealthMode": None,
    "stories.sendStory": lambda o: (getattr(o, "period", None) or 0) > 86400,   # 48h stories
    "messages.sendMessage": lambda o: _set(o, "effect"),
    "messages.sendMedia": lambda o: _set(o, "effect"),
    "messages.sendMultiMedia": lambda o: _set(o, "effect"),
    "account.setPrivacy": _privacy_voice,
    "account.setGlobalPrivacySettings": _global_privacy,
}


def _make_guard(name: str, pred, current_user):
    async def guard(client, request, session_id):
        try:
            need = True if pred is None else bool(pred(request.obj))
            if not need:
                return None
            u = current_user(client)
            uid = u["id"] if u else None
            if uid is None:
                return None         # unauthorised: the real handler answers AUTH_KEY_UNREGISTERED
            if premium.is_premium(uid):
                return None
            return dict(DENIED)
        except Exception:
            logger.exception("premium gate failed for {n}", n=name)
            return None
    guard.__name__ = "premium_gate_" + name.replace(".", "_")
    return guard


def _wrap(guard, orig):
    async def gated(client, request, session_id):
        denied = await guard(client, request, session_id)
        if denied is not None:
            return denied
        return await orig(client, request, session_id)
    gated.__name__ = getattr(guard, "__name__", "premium_gate")
    gated.__wrapped__ = orig
    return gated


def install(pilt, current_user) -> None:
    for name, pred in GATES.items():
        guard = _make_guard(name, pred, current_user)
        chain = pilt.handlers[name]
        if not chain:
            chain.insert(0, guard)
            continue
        # Do NOT insert the guard as a separate first element: several modules call ``handlers[name][0]`` directly
        # (messages.startBot, scheduled / quick-reply sends, bot web-view sends ...) and expect a handler that actually
        # does the work.  A bare guard returns None for every allowed call, so those callers got nothing back
        # (startBot -> "Not implemented", no reply from the system bots).  Wrap the first handler instead.
        chain[0] = _wrap(guard, chain[0])
    logger.info("Premium gate installed for {n} methods", n=len(GATES))
