"""Text tools behind layer 224 ``messages.composeMessageWithAI`` and the ``tone`` of translateText / summarizeText.

No language model is bundled, so the built-in engine is rule based (it really changes the text):

  proofread   spacing, punctuation spacing, sentence capitalisation, standalone "i", doubled words, common
              apostrophe typos (dont -> don't)
  emojify     adds emoji after keywords (en / ru)
  tone        formal | casual | friendly | short (extend with VELKRYN_AI_TONES, see below)
  translate   through messages_extra._translate (VELKRYN_TRANSLATE_CMD / TRANSLATOR)

A real model can replace it: set VELKRYN_COMPOSE_CMD to a command that reads the text on stdin and writes the result
to stdout (env: VELKRYN_AI_MODE=proofread|emojify|tone|translate, VELKRYN_AI_TONE, VELKRYN_TO_LANG); or assign a
callable to ``COMPOSER`` (text, mode, arg) -> str, sync or async.  Tones that only a command can render are listed in
VELKRYN_AI_TONES (comma separated); without a command such a tone is rejected with TONE_INVALID.

Or point it at any OpenAI-compatible chat-completions endpoint (a hosted API, Ollama, llama.cpp, vLLM, ...):
VELKRYN_AI_URL=https://host/v1/chat/completions, VELKRYN_AI_MODEL=<model name>, VELKRYN_AI_KEY=<bearer token, optional>,
VELKRYN_AI_TIMEOUT=30.  With it set every tone name is accepted (the model renders it); on any error the built-in
engine answers instead.
"""
from __future__ import annotations

import asyncio
import difflib
import os
import re

COMPOSER = None  # callable(text, mode, arg) -> str | awaitable

BUILTIN_TONES = ("formal", "casual", "friendly", "short")


def known_tones() -> set[str]:
    extra = {t.strip().lower() for t in os.environ.get("VELKRYN_AI_TONES", "").split(",") if t.strip()}
    return set(BUILTIN_TONES) | extra


def u16(s: str) -> int:
    return len(s.encode("utf-16-le")) // 2


# ----------------------------------------------------------------------------- rules

_URLISH = re.compile(r"(https?://|www\.|@|\w+\.\w{2,}/|/)", re.I)
_FIX = {"dont": "don't", "doesnt": "doesn't", "didnt": "didn't", "cant": "can't", "wont": "won't", "isnt": "isn't",
        "arent": "aren't", "wasnt": "wasn't", "couldnt": "couldn't", "shouldnt": "shouldn't", "im": "I'm",
        "ive": "I've", "thats": "that's", "youre": "you're", "theyre": "they're", "teh": "the", "recieve": "receive",
        "definately": "definitely", "seperate": "separate", "occured": "occurred", "untill": "until"}


def _split_keep(text: str):
    return re.split(r"(\s+)", text)


def proofread(text: str) -> str:
    out = []
    for tok in _split_keep(text):
        if not tok or tok.isspace() or _URLISH.search(tok):
            out.append(tok)
            continue
        m = re.match(r"^(\W*)(\w+)(\W*)$", tok)
        if m:
            pre, word, post = m.groups()
            low = word.lower()
            if low in _FIX and (word == low or word.istitle()):
                fixed = _FIX[low]
                word = fixed[0].upper() + fixed[1:] if word.istitle() and not fixed[0].isupper() else fixed
            elif word == "i":
                word = "I"
            tok = pre + word + post
        out.append(tok)
    t = "".join(out)
    t = re.sub(r"[ \t]{2,}", " ", t)
    t = re.sub(r"[ \t]+\n", "\n", t)
    t = re.sub(r"[ \t]+([,;!?])", r"\1", t)
    t = re.sub(r"[ \t]+([.:])(?=\s|$)", r"\1", t)
    t = re.sub(r"(?<=[^\W\d_])([,;!?])(?=[^\W\d_])", r"\1 ", t)
    t = re.sub(r"(?<=[a-zа-яё])\.(?=[A-ZА-ЯЁ])", ". ", t)
    # doubled words ("the the")
    t = re.sub(r"\b(\w+)(\s+\1\b)+", r"\1", t, flags=re.I)

    def cap(m):
        return m.group(1) + m.group(2).upper()
    t = re.sub(r"((?:^|[.!?]\s+|\n\s*))([^\W\d_])", lambda m: cap(m) if not _URLISH.match(t[m.start(2):m.start(2) + 12]) else m.group(0), t)
    return t.strip()


_EMOJI = [
    (r"happy|glad|joy|рад[аыо]?|счастлив\w*", "😊"), (r"love|люблю|любовь", "❤️"), (r"thank\w*|спасибо|благодар\w+", "🙏"),
    (r"congrat\w*|поздравля\w+", "🎉"), (r"birthday|день рождения|др\b", "🎂"), (r"funny|haha|смешно|ахах\w*", "😂"),
    (r"sad|грустно|печально", "😢"), (r"sorry|извини\w*|прости\w*", "🙏"), (r"good luck|удачи", "🍀"),
    (r"coffee|кофе", "☕"), (r"pizza|пицца", "🍕"), (r"food|lunch|dinner|обед|ужин|еда", "🍽️"),
    (r"music|song|музык\w+|песн\w+", "🎵"), (r"sun|sunny|солнц\w+", "☀️"), (r"rain|дожд\w+", "🌧️"),
    (r"home|дом\b|домой", "🏠"), (r"car|машин\w+", "🚗"), (r"work|работ\w+", "💼"), (r"idea|идея|идею", "💡"),
    (r"great|awesome|cool|отлично|круто|здорово", "👍"), (r"hello|hi\b|привет\w*|здравствуй\w*", "👋"),
    (r"bye|пока\b|до свидания", "👋"), (r"money|деньги|деньг\w+", "💰"), (r"time|время|времени", "⏰"),
    (r"party|вечеринк\w+", "🥳"), (r"sleep|спать|сон\b", "😴"), (r"fire|огонь", "🔥"), (r"star|звезд\w+", "⭐"),
]


def emojify(text: str, limit: int = 6) -> str:
    out, used = text, 0
    for pat, emo in _EMOJI:
        if used >= limit:
            break
        m = re.search(r"\b(?:%s)\b" % pat, out, re.I)
        if m and emo not in out:
            end = re.search(r"[.!?,;\n]|$", out[m.end():]).start() + m.end()  # end of the clause
            out = out[:end] + " " + emo + out[end:]
            used += 1
    return out


_CONTR = [(r"\bdo not\b", "don't"), (r"\bdoes not\b", "doesn't"), (r"\bdid not\b", "didn't"), (r"\bcannot\b", "can't"),
          (r"\bcan not\b", "can't"), (r"\bwill not\b", "won't"), (r"\bis not\b", "isn't"), (r"\bare not\b", "aren't"),
          (r"\bI am\b", "I'm"), (r"\bI have\b", "I've"), (r"\bit is\b", "it's"), (r"\bthat is\b", "that's"),
          (r"\bwe are\b", "we're"), (r"\byou are\b", "you're"), (r"\bthey are\b", "they're")]
_EXPAND_RE = [(re.compile(r"\b" + re.escape(c) + r"\b", re.I), full) for full, c in
              [("do not", "don't"), ("does not", "doesn't"), ("did not", "didn't"), ("cannot", "can't"),
               ("will not", "won't"), ("is not", "isn't"), ("are not", "aren't"), ("I am", "I'm"), ("I have", "I've"),
               ("it is", "it's"), ("that is", "that's"), ("we are", "we're"), ("you are", "you're"),
               ("they are", "they're"), ("would not", "wouldn't"), ("could not", "couldn't"),
               ("should not", "shouldn't"), ("was not", "wasn't"), ("have not", "haven't")]]
_FORMAL = [(r"\bhey\b|\bhi\b|\bhello\b", "Hello"), (r"\bthanks\b|\bthx\b|\bty\b", "Thank you"), (r"\bok(ay)?\b", "understood"),
           (r"\byeah\b|\byep\b|\byup\b", "yes"), (r"\bnope\b", "no"), (r"\bgonna\b", "going to"), (r"\bwanna\b", "want to"),
           (r"\bgotta\b", "have to"), (r"\bkinda\b", "somewhat"), (r"\bbtw\b", "by the way"), (r"\basap\b", "as soon as possible"),
           (r"\bplz\b|\bpls\b", "please"), (r"\bbye\b", "Goodbye"), (r"\bguys\b", "everyone"),
           (r"\bпривет\b", "Здравствуйте"), (r"\bспс\b|\bспасиб[оа]\b", "Благодарю"), (r"\bок\b|\bокей\b", "хорошо"),
           (r"\bпока\b", "До свидания"), (r"\bага\b|\bугу\b", "да"), (r"\bнет\b", "нет"), (r"\bпож\b|\bплиз\b", "пожалуйста")]
_CASUAL = [(r"\bHello\b", "Hey"), (r"\bThank you\b", "Thanks"), (r"\bGoodbye\b", "Bye"), (r"\bcertainly\b", "sure"),
           (r"\bI would like\b", "I'd like"), (r"\bhowever\b", "but"), (r"\btherefore\b", "so"),
           (r"\bЗдравствуйте\b", "Привет"), (r"\bБлагодарю\b", "Спасибо"), (r"\bДо свидания\b", "Пока"),
           (r"\bпожалуйста\b", "плиз")]
_FILLER = re.compile(r"\b(very|really|just|actually|basically|literally|simply|quite|rather|"
                     r"очень|просто|вообще|буквально|кстати|в общем|как бы|типа)\s+", re.I)


def _match_case(src: str, repl: str) -> str:
    if src[:1].isupper() and repl[:1].islower():
        return repl[0].upper() + repl[1:]
    if src[:1].islower() and repl[:1].isupper() and not repl.startswith(("I ", "I'")):
        return repl[0].lower() + repl[1:]
    return repl


def _sub_all(text: str, table) -> str:
    for pat, repl in table:
        text = re.sub(pat, lambda m, r=repl: _match_case(m.group(0), r), text, flags=re.I if pat.startswith("\\b") and pat[2:3].islower() else 0)
    return text


def tone(text: str, name: str) -> str:
    name = name.lower()
    t = proofread(text)
    if name == "formal":
        for rx, full in _EXPAND_RE:
            t = rx.sub(lambda m, f=full: _match_case(m.group(0), f), t)
        t = _sub_all(t, _FORMAL)
        t = re.sub(r"!{2,}", "!", t).replace("!", ".") if t.count("!") > 1 else t
        t = re.sub(r"[\U0001F300-\U0001FAFF☀-➿️]", "", t)
        t = re.sub(r"\s{2,}", " ", t)
        return proofread(t)
    if name in ("casual", "friendly"):
        for pat, repl in _CONTR:
            t = re.sub(pat, repl, t, flags=re.I)
        t = _sub_all(t, _CASUAL)
        if name == "friendly" and t and t[-1] in ".":
            t = t[:-1] + "!"
        return t
    if name == "short":
        t = _FILLER.sub("", t)
        t = re.sub(r"\s*\([^)]*\)", "", t)
        sents = re.findall(r"[^.!?\n]+[.!?]?", t)
        sents = [s.strip() for s in sents if s.strip()]
        if len(sents) > 2:
            sents = sents[:2]
        return proofread(" ".join(sents))
    return t


# ----------------------------------------------------------------------------- diff

def diff_entities(old: str, new: str):
    """(text, entities) - `new` with the changes against `old` marked by DiffInsert / DiffReplace / DiffDelete
    entities (UTF-16 offsets).  Deleted fragments stay in the text so the client can strike them out."""
    a = re.findall(r"\s+|\w+|[^\w\s]", old)
    b = re.findall(r"\s+|\w+|[^\w\s]", new)
    sm = difflib.SequenceMatcher(None, a, b, autojunk=False)
    out, ents = [], []
    pos = 0
    for op, i1, i2, j1, j2 in sm.get_opcodes():
        o, n = "".join(a[i1:i2]), "".join(b[j1:j2])
        if op == "equal":
            out.append(n)
            pos += u16(n)
        elif op == "insert":
            ents.append({"_": "messageEntityDiffInsert", "offset": pos, "length": u16(n)})
            out.append(n)
            pos += u16(n)
        elif op == "delete":
            ents.append({"_": "messageEntityDiffDelete", "offset": pos, "length": u16(o)})
            out.append(o)
            pos += u16(o)
        else:
            ents.append({"_": "messageEntityDiffReplace", "offset": pos, "length": u16(n), "old_text": o})
            out.append(n)
            pos += u16(n)
    return "".join(out), ents


# ----------------------------------------------------------------------------- engine

async def _external(text: str, mode: str, arg: str) -> str | None:
    cmd = os.environ.get("VELKRYN_COMPOSE_CMD")
    if COMPOSER is None and not cmd and os.environ.get("VELKRYN_AI_URL"):
        return await asyncio.get_running_loop().run_in_executor(None, _http_model, text, mode, arg)
    if COMPOSER is not None:
        r = COMPOSER(text, mode, arg)
        return await r if asyncio.iscoroutine(r) else r
    if cmd:
        import velkryn.methods.messages.messages_extra as mse
        env = {"VELKRYN_AI_MODE": mode, "VELKRYN_AI_TONE": arg if mode == "tone" else "",
               "VELKRYN_TO_LANG": arg if mode == "translate" else ""}
        r = await asyncio.get_running_loop().run_in_executor(None, mse._run_cmd, cmd, text.encode(), env)
        return r.decode() if isinstance(r, bytes) else r
    return None


def _prompt(mode: str, arg: str) -> str:
    base = "Reply with ONLY the resulting text, in the same language as the input unless told otherwise. "
    if mode == "proofread":
        return base + "Fix spelling, grammar and punctuation without changing the meaning or the style."
    if mode == "emojify":
        return base + "Add fitting emoji to the text without changing the words."
    if mode == "translate":
        return base + f"Translate the text to the language with code '{arg}'."
    return base + f"Rewrite the text in a '{arg}' tone, keeping the meaning."


def _http_model(text: str, mode: str, arg: str) -> str | None:
    """OpenAI-compatible chat completion; None on any problem (the built-in engine then takes over)."""
    import json
    import urllib.request
    url = os.environ.get("VELKRYN_AI_URL", "")
    body = {"model": os.environ.get("VELKRYN_AI_MODEL", "default"), "temperature": 0.3,
            "messages": [{"role": "system", "content": _prompt(mode, arg)}, {"role": "user", "content": text}]}
    headers = {"Content-Type": "application/json"}
    if os.environ.get("VELKRYN_AI_KEY"):
        headers["Authorization"] = "Bearer " + os.environ["VELKRYN_AI_KEY"]
    try:
        req = urllib.request.Request(url, json.dumps(body).encode(), headers)
        with urllib.request.urlopen(req, timeout=float(os.environ.get("VELKRYN_AI_TIMEOUT", "30"))) as r:
            out = json.loads(r.read().decode())["choices"][0]["message"]["content"]
        out = (out or "").strip()
        return out or None
    except Exception:
        return None


def tone_supported(name: str) -> bool:
    if os.environ.get("VELKRYN_AI_URL") and not os.environ.get("VELKRYN_COMPOSE_CMD"):
        return True
    return name.lower() in known_tones()


async def apply_tone(text: str, name: str) -> str:
    ext = await _external(text, "tone", name)
    if ext:
        return ext
    if name.lower() in BUILTIN_TONES:
        return tone(text, name)
    return text


async def compose(text: str, *, proof: bool, emoji: bool, lang: str | None, change_tone: str | None) -> str:
    """Apply the requested edits in the order proofread -> translate -> tone -> emojify."""
    t = text
    if proof:
        t = (await _external(t, "proofread", "")) or proofread(t)
    if lang:
        import velkryn.methods.messages.messages_extra as mse
        tr = await mse._translate(t, lang)
        if tr is None:
            raise RuntimeError("TRANSLATION_UNAVAILABLE")
        t = tr
    if change_tone:
        t = await apply_tone(t, change_tone)
    if emoji:
        t = (await _external(t, "emojify", "")) or emojify(t)
    return t
