"""Layer 227 rich messages: InputRichMessage (blocks / HTML / Markdown) -> RichMessage + plain-text fallback.

parse_input() turns any InputRichMessage* into (RichMessage dict, text, entities). The RichMessage is stored in
`message_rich` (one row per message id) and attached to message.rich_message for 227 clients; the text/entities are
what older clients (and search, notifications, forwards) see. Drafts keep the input form (draft_rich).
"""
from __future__ import annotations

import contextvars
import json
import re
from html.parser import HTMLParser

import velkryn.db as db
from velkryn.tl import TL

MAX_TEXT = 16384
MAX_BLOCKS = 500
MAX_DEPTH = 40
MAX_FILES = 100
PENDING: contextvars.ContextVar = contextvars.ContextVar("velkryn_pending_rich", default=None)


class RichError(Exception):
    def __init__(self, msg: str):
        self.msg = msg


def _q(sql, args=()):
    return db.get_conn().execute(sql, args)


def init_tables() -> None:
    c = db.get_conn()
    c.executescript("""
        CREATE TABLE IF NOT EXISTS message_rich (message_id INTEGER PRIMARY KEY, data TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS draft_rich (
            user_id INTEGER NOT NULL, peer_kind TEXT NOT NULL, peer_id INTEGER NOT NULL, data TEXT NOT NULL,
            PRIMARY KEY (user_id, peer_kind, peer_id));
    """)
    c.commit()


# ---------------------------------------------------------------- RichText builders
def T(s): return {"_": "textPlain", "text": s}
def EMPTY(): return {"_": "textEmpty"}
def W(kind, t): return {"_": kind, "text": t}


def concat(parts):
    parts = [p for p in parts if p and p.get("_") != "textEmpty"]
    if not parts:
        return EMPTY()
    return parts[0] if len(parts) == 1 else {"_": "textConcat", "texts": parts}


def _link(t, url):
    u = url.strip()
    if u.startswith("mailto:"):
        return {"_": "textEmail", "text": t, "email": u[7:]}
    if u.startswith("tel:"):
        return {"_": "textPhone", "text": t, "phone": u[4:]}
    m = re.match(r"tg://user\?id=(\d+)$", u)
    if m:
        return {"_": "textMentionName", "text": t, "user_id": int(m.group(1))}
    return {"_": "textUrl", "text": t, "url": u, "webpage_id": 0}


# ---------------------------------------------------------------- markdown
_ESC = r"\\`*_{}\[\]()#+\-.!|~$<>"
_INL = re.compile(
    r"(?P<esc>\\[" + _ESC + r"])"
    r"|(?P<code>`(?P<codet>[^`\n]+)`)"
    r"|(?P<emoji>!\[(?P<ealt>[^\]]*)\]\(tg://emoji\?id=(?P<eid>\d+)\))"
    r"|(?P<link>\[(?P<lt>[^\]]+)\]\((?P<lu>[^)\s]+)\))"
    r"|(?P<bold>\*\*(?P<bt>.+?)\*\*|__(?P<bt2>.+?)__)"
    r"|(?P<strike>~~(?P<st>.+?)~~)"
    r"|(?P<spoiler>\|\|(?P<spt>.+?)\|\|)"
    r"|(?P<under>\+\+(?P<ut>.+?)\+\+)"
    r"|(?P<math>\$(?P<mt>[^\s$](?:[^$\n]*?[^\s$])?)\$)"
    r"|(?P<ital>(?<![\w*])\*(?P<it>[^\s*](?:.*?[^\s*])?)\*(?![\w*])|(?<![\w_])_(?P<it2>[^\s_](?:.*?[^\s_])?)_(?![\w_]))",
    re.S)


def inline_md(s: str):
    out, pos = [], 0
    for m in _INL.finditer(s):
        if m.start() > pos:
            out.append(T(s[pos:m.start()]))
        pos = m.end()
        k = m.lastgroup
        g = m.groupdict()
        if g["esc"]: out.append(T(g["esc"][1]))
        elif g["code"]: out.append(W("textFixed", T(g["codet"])))
        elif g["emoji"]: out.append({"_": "textCustomEmoji", "document_id": int(g["eid"]), "alt": g["ealt"] or "?"})
        elif g["link"]: out.append(_link(inline_md(g["lt"]), g["lu"]))
        elif g["bold"]: out.append(W("textBold", inline_md(g["bt"] or g["bt2"])))
        elif g["strike"]: out.append(W("textStrike", inline_md(g["st"])))
        elif g["spoiler"]: out.append(W("textSpoiler", inline_md(g["spt"])))
        elif g["under"]: out.append(W("textUnderline", inline_md(g["ut"])))
        elif g["math"]: out.append({"_": "textMath", "source": g["mt"]})
        else: out.append(W("textItalic", inline_md(g["it"] or g["it2"])))
    if pos < len(s):
        out.append(T(s[pos:]))
    return concat(out)


_LI = re.compile(r"^(\s*)([-*+]|\d+[.)])\s+(.*)$")
_HEAD = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_HR = re.compile(r"^\s*([-*_])(\s*\1){2,}\s*$")
_FENCE = re.compile(r"^\s*(```|~~~)\s*([\w+#.-]*)\s*$")
_TSEP = re.compile(r"^\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)*\|?\s*$")


def _split_row(line):
    line = line.strip()
    if line.startswith("|"): line = line[1:]
    if line.endswith("|") and not line.endswith("\\|"): line = line[:-1]
    return [c.strip().replace("\\|", "|") for c in re.split(r"(?<!\\)\|", line)]


def _starts_block(line, nxt):
    return bool(_HEAD.match(line) or _HR.match(line) or _FENCE.match(line) or line.lstrip().startswith(">")
                or _LI.match(line) or line.strip() == "$$" or ("|" in line and nxt is not None and _TSEP.match(nxt)))


def _list_items(lines, i, indent):
    """parse a (possibly nested) list whose items start at `indent`; returns (items(kind,num,text|blocks,chk), i)."""
    items = []
    ordered = None
    while i < len(lines):
        m = _LI.match(lines[i])
        if not m or len(m.group(1).expandtabs(4)) < indent:
            break
        ind = len(m.group(1).expandtabs(4))
        if ind > indent:
            break
        is_ord = m.group(2)[0].isdigit()
        if ordered is None: ordered = is_ord
        elif ordered != is_ord: break
        body = m.group(3)
        chk = None
        cm = re.match(r"^\[([ xX])\]\s+(.*)$", body)
        if cm: chk, body = cm.group(1) != " ", cm.group(2)
        num = int(re.match(r"\d+", m.group(2)).group(0)) if is_ord else None
        i += 1
        text_lines, sub = [body], []
        while i < len(lines):
            nm = _LI.match(lines[i])
            if nm and len(nm.group(1).expandtabs(4)) > ind:
                sub_blocks, i = _list_block(lines, i, len(nm.group(1).expandtabs(4)))
                sub.append(sub_blocks)
            elif lines[i].strip() and not nm and not _starts_block(lines[i], None) and lines[i].startswith(" "):
                text_lines.append(lines[i].strip()); i += 1
            else:
                break
        items.append((num, "\n".join(text_lines), sub, chk))
    return ordered, items, i


def _list_block(lines, i, indent):
    ordered, items, i = _list_items(lines, i, indent)
    if ordered:
        out = []
        for n, (num, text, sub, chk) in enumerate(items):
            f = {"num": f"{num}."}
            f.update(_chk(chk))
            if sub:
                out.append({"_": "pageListOrderedItemBlocks", "blocks": [{"_": "pageBlockParagraph", "text": inline_md(text)}] + sub, **f})
            else:
                out.append({"_": "pageListOrderedItemText", "text": inline_md(text), **f})
        return {"_": "pageBlockOrderedList", "items": out}, i
    out = []
    for num, text, sub, chk in items:
        f = _chk(chk)
        if sub:
            out.append({"_": "pageListItemBlocks", "blocks": [{"_": "pageBlockParagraph", "text": inline_md(text)}] + sub, **f})
        else:
            out.append({"_": "pageListItemText", "text": inline_md(text), **f})
    return {"_": "pageBlockList", "items": out}, i


def _chk(chk):
    return {} if chk is None else {"checkbox": True, "checked": bool(chk)}


def parse_markdown(src: str) -> list:
    lines = src.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    blocks, i = [], 0
    while i < len(lines):
        ln = lines[i]
        nxt = lines[i + 1] if i + 1 < len(lines) else None
        if not ln.strip():
            i += 1; continue
        fm = _FENCE.match(ln)
        if fm:
            i += 1; code = []
            while i < len(lines) and not lines[i].strip().startswith(fm.group(1)):
                code.append(lines[i]); i += 1
            i += 1
            blocks.append({"_": "pageBlockPreformatted", "text": T("\n".join(code)), "language": fm.group(2) or ""})
            continue
        if ln.strip() == "$$":
            i += 1; m = []
            while i < len(lines) and lines[i].strip() != "$$":
                m.append(lines[i]); i += 1
            i += 1
            blocks.append({"_": "pageBlockMath", "source": "\n".join(m)}); continue
        hm = _HEAD.match(ln)
        if hm:
            blocks.append({"_": f"pageBlockHeading{len(hm.group(1))}", "text": inline_md(hm.group(2))}); i += 1; continue
        if _HR.match(ln):
            blocks.append({"_": "pageBlockDivider"}); i += 1; continue
        if ln.lstrip().startswith(">"):
            q = []
            while i < len(lines) and lines[i].lstrip().startswith(">"):
                q.append(re.sub(r"^\s*>\s?", "", lines[i])); i += 1
            blocks.append({"_": "pageBlockBlockquote", "text": inline_md("\n".join(q)), "caption": EMPTY()}); continue
        if _LI.match(ln):
            b, i = _list_block(lines, i, len(_LI.match(ln).group(1).expandtabs(4)))
            blocks.append(b); continue
        if "|" in ln and nxt is not None and _TSEP.match(nxt):
            head = _split_row(ln)
            aligns = [("r" if c.strip().endswith(":") and not c.strip().startswith(":") else "c" if c.strip().startswith(":") and c.strip().endswith(":") else "")
                      for c in _split_row(nxt)]
            i += 2
            rows = [(_row(head, aligns, True))]
            while i < len(lines) and lines[i].strip() and "|" in lines[i]:
                rows.append(_row(_split_row(lines[i]), aligns, False)); i += 1
            blocks.append({"_": "pageBlockTable", "bordered": True, "striped": False, "title": EMPTY(), "rows": rows}); continue
        para = [ln.strip()]
        i += 1
        while i < len(lines) and lines[i].strip() and not _starts_block(lines[i], lines[i + 1] if i + 1 < len(lines) else None):
            para.append(lines[i].strip()); i += 1
        blocks.append({"_": "pageBlockParagraph", "text": inline_md("\n".join(para))})
    return blocks


def _row(cells, aligns, header):
    out = []
    for n, c in enumerate(cells):
        d = {"_": "pageTableCell", "header": header, "text": inline_md(c)}
        a = aligns[n] if n < len(aligns) else ""
        if a == "c": d["align_center"] = True
        elif a == "r": d["align_right"] = True
        out.append(d)
    return {"_": "pageTableRow", "cells": out}


# ---------------------------------------------------------------- html
_VOID = {"br", "hr", "img", "input", "meta", "link", "wbr"}
_BLOCK = {"p", "div", "section", "article", "h1", "h2", "h3", "h4", "h5", "h6", "ul", "ol", "li", "pre", "blockquote",
          "hr", "table", "details", "figure", "tr", "td", "th", "thead", "tbody", "summary", "aside", "header", "footer"}


class _N:
    def __init__(self, tag, attrs=None, parent=None):
        self.tag, self.attrs, self.kids, self.parent = tag, dict(attrs or []), [], parent


class _DOM(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = _N("#root"); self.cur = self.root

    def handle_starttag(self, tag, attrs):
        n = _N(tag, attrs, self.cur); self.cur.kids.append(n)
        if tag not in _VOID: self.cur = n

    def handle_startendtag(self, tag, attrs):
        self.cur.kids.append(_N(tag, attrs, self.cur))

    def handle_endtag(self, tag):
        n = self.cur
        while n is not None and n.tag != tag: n = n.parent
        if n is not None and n.parent is not None: self.cur = n.parent

    def handle_data(self, data):
        self.cur.kids.append(data)


_INLINE_WRAP = {"b": "textBold", "strong": "textBold", "i": "textItalic", "em": "textItalic", "u": "textUnderline",
                "ins": "textUnderline", "s": "textStrike", "strike": "textStrike", "del": "textStrike",
                "code": "textFixed", "tt": "textFixed", "kbd": "textFixed", "samp": "textFixed", "sub": "textSubscript",
                "sup": "textSuperscript", "mark": "textMarked", "tg-spoiler": "textSpoiler"}


def _inline_nodes(kids, pre=False):
    out = []
    for k in kids:
        if isinstance(k, str):
            s = k if pre else re.sub(r"\s+", " ", k)
            if s: out.append(T(s))
            continue
        t = k.tag
        if t == "br": out.append(T("\n"))
        elif t in _INLINE_WRAP: out.append(W(_INLINE_WRAP[t], _inline_nodes(k.kids, pre)))
        elif t == "span" and "spoiler" in (k.attrs.get("class") or ""): out.append(W("textSpoiler", _inline_nodes(k.kids, pre)))
        elif t == "a" and k.attrs.get("href"): out.append(_link(_inline_nodes(k.kids, pre), k.attrs["href"]))
        elif t == "a" and (k.attrs.get("name") or k.attrs.get("id")):
            out.append({"_": "textAnchor", "text": _inline_nodes(k.kids, pre), "name": k.attrs.get("name") or k.attrs.get("id")})
        elif t == "tg-emoji" and (k.attrs.get("emoji-id") or "").isdigit():
            out.append({"_": "textCustomEmoji", "document_id": int(k.attrs["emoji-id"]), "alt": _plain(k.kids) or "?"})
        elif t in ("tg-math", "math"): out.append({"_": "textMath", "source": _plain(k.kids)})
        else: out.append(_inline_nodes(k.kids, pre))
    out = [x if isinstance(x, dict) else concat(x) for x in out]
    return concat(out)


def _plain(kids):
    return "".join(k if isinstance(k, str) else _plain(k.kids) for k in kids)


def _has_block(kids):
    return any(not isinstance(k, str) and (k.tag in _BLOCK or _has_block(k.kids)) for k in kids)


def _trim(rt):
    return rt


def _blocks(kids):
    out, run = [], []

    def flush():
        nonlocal run
        if run:
            t = _inline_nodes(run)
            if t.get("_") != "textEmpty" and not (t.get("_") == "textPlain" and not t["text"].strip()):
                out.append({"_": "pageBlockParagraph", "text": _strip(t)})
            run = []
    for k in kids:
        if isinstance(k, str) or k.tag not in _BLOCK:
            run.append(k); continue
        flush()
        out.extend(_block(k))
    flush()
    return out


def _strip(t):
    if t["_"] == "textPlain": return T(t["text"].strip(" "))
    if t["_"] == "textConcat" and t["texts"]:
        ts = list(t["texts"])
        if ts[0]["_"] == "textPlain": ts[0] = T(ts[0]["text"].lstrip(" "))
        if ts[-1]["_"] == "textPlain": ts[-1] = T(ts[-1]["text"].rstrip(" "))
        return {"_": "textConcat", "texts": ts}
    return t


def _num(kind, n, reverse_total=None):
    if kind in ("a", "A"):
        s, x = "", n
        while x > 0:
            x, r = divmod(x - 1, 26); s = chr(97 + r) + s
        return (s.upper() if kind == "A" else s) + "."
    if kind in ("i", "I"):
        vals = [(1000, "m"), (900, "cm"), (500, "d"), (400, "cd"), (100, "c"), (90, "xc"), (50, "l"), (40, "xl"), (10, "x"), (9, "ix"), (5, "v"), (4, "iv"), (1, "i")]
        s, x = "", n
        for v, r in vals:
            while x >= v: s += r; x -= v
        return (s.upper() if kind == "I" else s) + "."
    return f"{n}."


def _li_item(li, ordered, num=None):
    chk = {}
    kids = li.kids
    for k in kids:
        if not isinstance(k, str) and k.tag == "input" and (k.attrs.get("type") == "checkbox"):
            chk = {"checkbox": True, "checked": "checked" in k.attrs}
            kids = [x for x in kids if x is not k]; break
    if _has_block(kids):
        item = {"_": "pageListOrderedItemBlocks" if ordered else "pageListItemBlocks", "blocks": _blocks(kids), **chk}
    else:
        item = {"_": "pageListOrderedItemText" if ordered else "pageListItemText", "text": _strip(_inline_nodes(kids)), **chk}
    if ordered: item["num"] = num
    return item


def _block(n):
    t = n.tag
    if re.fullmatch(r"h[1-6]", t): return [{"_": f"pageBlockHeading{t[1]}", "text": _strip(_inline_nodes(n.kids))}]
    if t == "hr": return [{"_": "pageBlockDivider"}]
    if t == "pre":
        lang, kids = "", n.kids
        if len(kids) == 1 and not isinstance(kids[0], str) and kids[0].tag == "code":
            m = re.search(r"language-([\w+#.-]+)", kids[0].attrs.get("class") or "")
            lang = m.group(1) if m else ""
        return [{"_": "pageBlockPreformatted", "text": T(_plain(kids).strip("\n")), "language": lang}]
    if t == "blockquote":
        cap = EMPTY(); kids = []
        for k in n.kids:
            if not isinstance(k, str) and k.tag == "cite": cap = _inline_nodes(k.kids)
            else: kids.append(k)
        return [{"_": "pageBlockBlockquote", "text": _strip(_inline_nodes(kids)), "caption": cap}]
    if t in ("ul", "ol"):
        lis = [k for k in n.kids if not isinstance(k, str) and k.tag == "li"]
        if t == "ul": return [{"_": "pageBlockList", "items": [_li_item(li, False) for li in lis]}]
        try: start = int(n.attrs.get("start", 1))
        except ValueError: start = 1
        kind, rev = n.attrs.get("type", "1"), "reversed" in n.attrs
        total = len(lis)
        items = [_li_item(li, True, _num(kind, (start + total - 1 - j) if rev else start + j)) for j, li in enumerate(lis)]
        return [{"_": "pageBlockOrderedList", "items": items}]
    if t == "details":
        title, kids = EMPTY(), []
        for k in n.kids:
            if not isinstance(k, str) and k.tag == "summary": title = _strip(_inline_nodes(k.kids))
            else: kids.append(k)
        d = {"_": "pageBlockDetails", "blocks": _blocks(kids), "title": title}
        if "open" in n.attrs: d["open"] = True
        return [d]
    if t == "table":
        rows, title = [], EMPTY()
        def walk(nodes):
            nonlocal title
            for k in nodes:
                if isinstance(k, str): continue
                if k.tag == "caption": title = _inline_nodes(k.kids)
                elif k.tag == "tr": rows.append(_tr(k))
                elif k.tag in ("thead", "tbody", "tfoot"): walk(k.kids)
        walk(n.kids)
        d = {"_": "pageBlockTable", "title": title, "rows": rows}
        if "border" in n.attrs: d["bordered"] = True
        return [d]
    if t in ("li", "tr", "td", "th", "thead", "tbody", "summary"): return _blocks(n.kids)
    if _has_block(n.kids): return _blocks(n.kids)
    return _blocks([n]) if False else [{"_": "pageBlockParagraph", "text": _strip(_inline_nodes(n.kids))}] if _plain(n.kids).strip() else []


def _tr(tr):
    cells = []
    for c in tr.kids:
        if isinstance(c, str) or c.tag not in ("td", "th"): continue
        d = {"_": "pageTableCell", "text": _strip(_inline_nodes(c.kids))}
        if c.tag == "th": d["header"] = True
        al = (c.attrs.get("align") or "").lower()
        if al == "center": d["align_center"] = True
        elif al == "right": d["align_right"] = True
        for a, f in (("colspan", "colspan"), ("rowspan", "rowspan")):
            if (c.attrs.get(a) or "").isdigit() and int(c.attrs[a]) > 1: d[f] = int(c.attrs[a])
        cells.append(d)
    return {"_": "pageTableRow", "cells": cells}


def parse_html(src: str) -> list:
    p = _DOM(); p.feed(src); p.close()
    return _blocks(p.root.kids)


# ---------------------------------------------------------------- input blocks -> output blocks
def _fix(v):
    if isinstance(v, list): return [_fix(x) for x in v]
    if not isinstance(v, dict): return v
    k = v.get("_")
    v = {a: _fix(b) for a, b in v.items() if a != "flags" and a != "flags2" and b is not None and not a.startswith("_cid")}
    if k == "inputPageBlockMap":
        g = v["geo"]
        if g.get("_") != "inputGeoPoint": raise RichError("RICH_MESSAGE_INVALID")
        return {"_": "pageBlockMap", "geo": {"_": "geoPoint", "long": g["long"], "lat": g["lat"], "access_hash": 0},
                "zoom": v["zoom"], "w": v["w"], "h": v["h"], "caption": v["caption"]}
    if k == "inputPageBlockOrderedList":
        start, typ, n = v.get("start", 1), v.get("type", "1"), len(v["items"])
        items = []
        for j, it in enumerate(v["items"]):
            val = it.get("value")
            num = val if val is not None else ((start + n - 1 - j) if v.get("reversed") else start + j)
            ityp = it.get("type") or typ
            o = {a: b for a, b in it.items() if a not in ("value", "type", "_")}
            o["_"] = "pageListOrderedItemText" if it["_"].endswith("Text") else "pageListOrderedItemBlocks"
            o["num"] = _num(ityp, int(num))
            items.append(o)
        return {"_": "pageBlockOrderedList", "items": items}
    return v


# ---------------------------------------------------------------- render to plain text + entities
def _u16(s): return len(s.encode("utf-16-le")) // 2


class _R:
    def __init__(self): self.buf, self.n, self.ents = [], 0, []

    def w(self, s):
        self.buf.append(s); self.n += _u16(s)

    def span(self, kind, fn, **kw):
        a = self.n; fn()
        if self.n > a: self.ents.append({"_": kind, "offset": a, "length": self.n - a, **kw})

    def rt(self, t):
        k = t["_"]
        if k == "textPlain": self.w(t["text"])
        elif k == "textConcat":
            for x in t["texts"]: self.rt(x)
        elif k == "textEmpty": pass
        elif k == "textBold": self.span("messageEntityBold", lambda: self.rt(t["text"]))
        elif k == "textItalic": self.span("messageEntityItalic", lambda: self.rt(t["text"]))
        elif k == "textUnderline": self.span("messageEntityUnderline", lambda: self.rt(t["text"]))
        elif k == "textStrike": self.span("messageEntityStrike", lambda: self.rt(t["text"]))
        elif k == "textFixed": self.span("messageEntityCode", lambda: self.rt(t["text"]))
        elif k == "textSpoiler": self.span("messageEntitySpoiler", lambda: self.rt(t["text"]))
        elif k == "textUrl": self.span("messageEntityTextUrl", lambda: self.rt(t["text"]), url=t["url"])
        elif k == "textEmail": self.span("messageEntityEmail", lambda: self.rt(t["text"]))
        elif k == "textPhone": self.span("messageEntityPhone", lambda: self.rt(t["text"]))
        elif k == "textMentionName": self.span("messageEntityMentionName", lambda: self.rt(t["text"]), user_id=t["user_id"])
        elif k == "textCustomEmoji": self.span("messageEntityCustomEmoji", lambda: self.w(t["alt"]), document_id=t["document_id"])
        elif k == "textMath": self.w(t["source"])
        elif "text" in t and isinstance(t["text"], dict): self.rt(t["text"])
        elif "text" in t: self.w(str(t["text"]))

    def blocks(self, bs, first=True):
        for j, b in enumerate(bs):
            if self.buf and not self.buf[-1].endswith("\n"): self.w("\n")
            self.block(b)

    def block(self, b):
        k = b["_"]
        if k in ("pageBlockParagraph", "pageBlockFooter", "pageBlockKicker", "pageBlockTitle", "pageBlockSubtitle",
                 "pageBlockHeader", "pageBlockSubheader", "pageBlockThinking") or k.startswith("pageBlockHeading"):
            if k.startswith("pageBlockHeading") or k in ("pageBlockTitle", "pageBlockHeader", "pageBlockSubheader"):
                self.span("messageEntityBold", lambda: self.rt(b["text"]))
            else: self.rt(b["text"])
        elif k == "pageBlockPreformatted":
            self.span("messageEntityPre", lambda: self.w(self._p(b["text"])), language=b.get("language") or "")
        elif k == "pageBlockBlockquote" or k == "pullquote" or k == "pageBlockPullquote":
            self.span("messageEntityBlockquote", lambda: self.rt(b["text"]))
        elif k == "pageBlockDivider": self.w("———")
        elif k == "pageBlockMath": self.w(b["source"])
        elif k == "pageBlockList":
            for it in b["items"]: self._item("• " if not it.get("checkbox") else ("☑ " if it.get("checked") else "☐ "), it)
        elif k == "pageBlockOrderedList":
            for it in b["items"]: self._item((("☑ " if it.get("checked") else "☐ ") if it.get("checkbox") else "") + it["num"] + " ", it)
        elif k == "pageBlockDetails":
            self.span("messageEntityBold", lambda: self.rt(b["title"])); self.w("\n"); self.blocks(b["blocks"])
        elif k == "pageBlockTable":
            for r in b["rows"]:
                for n, c in enumerate(r["cells"]):
                    if n: self.w(" | ")
                    if c.get("text"): self.rt(c["text"])
                self.w("\n")
        elif k == "pageBlockMap": self.w(f"📍 {b['geo'].get('lat')}, {b['geo'].get('long')}")
        elif k in ("pageBlockPhoto", "pageBlockVideo", "pageBlockAudio"): self.w({"pageBlockPhoto": "🖼", "pageBlockVideo": "🎞", "pageBlockAudio": "🎵"}[k])
        elif k == "pageBlockCover": self.block(b["cover"])
        elif k in ("pageBlockCollage", "pageBlockSlideshow"): self.blocks(b["items"])
        elif k == "pageBlockAnchor": pass
        elif "text" in b and isinstance(b["text"], dict): self.rt(b["text"])

    def _p(self, t):
        r = _R(); r.rt(t); return "".join(r.buf)

    def _item(self, bullet, it):
        self.w(bullet)
        if "blocks" in it:
            for j, b in enumerate(it["blocks"]):
                if j and not self.buf[-1].endswith("\n"): self.w("\n")
                self.block(b)
        else:
            self.rt(it["text"])
        if not self.buf[-1].endswith("\n"): self.w("\n")

    def result(self):
        text = "".join(self.buf).rstrip("\n")
        n = _u16(text)
        ents = [e for e in self.ents if e["offset"] < n]
        for e in ents: e["length"] = min(e["length"], n - e["offset"])
        return text, [e for e in ents if e["length"] > 0]


def render(blocks):
    r = _R(); r.blocks(blocks); return r.result()


# ---------------------------------------------------------------- entry points
def _sanity(blocks):
    if not blocks: raise RichError("MESSAGE_EMPTY")
    cnt = 0
    stack = [(b, 1) for b in blocks]
    while stack:
        x, depth = stack.pop()
        if depth > MAX_DEPTH: raise RichError("RICH_MESSAGE_TOO_DEEP")
        if isinstance(x, dict):
            if str(x.get("_", "")).startswith("pageBlock"): cnt += 1
            stack.extend((v, depth + 1) for v in x.values())
        elif isinstance(x, list): stack.extend((v, depth + 1) for v in x)
    if cnt > MAX_BLOCKS: raise RichError("RICH_MESSAGE_TOO_LONG")


def parse_input(rm):
    """InputRichMessage TL -> (rich dict for storage, text, entities). Raises RichError."""
    k = getattr(rm, "_", "")
    flags = {"rtl": bool(getattr(rm, "rtl", False)), "noautolink": bool(getattr(rm, "noautolink", False))}
    if k == "inputRichMessageHTML": blocks = parse_html(rm.html or "")
    elif k == "inputRichMessageMarkdown": blocks = parse_markdown(rm.markdown or "")
    elif k == "inputRichMessage": blocks = [_fix(b._get_recursive_dict() if isinstance(b, TL) else b) for b in (rm.blocks or [])]
    else: raise RichError("RICH_MESSAGE_INVALID")
    _sanity(blocks)
    text, ents = render(blocks)
    if not text.strip(): raise RichError("MESSAGE_EMPTY")
    if len(text) > MAX_TEXT: raise RichError("MESSAGE_TOO_LONG")
    import velkryn.access_hash as _ah
    viewer = _ah.get_viewer()

    def _ok(kind, inp):
        return viewer is None or _ah.check(kind, int(inp.id), getattr(inp, "access_hash", 0), viewer)
    photo_ids, doc_ids = [], []
    for p in (getattr(rm, "photos", None) or []):
        if not _ok(_ah.PHOTO, p): raise RichError("PHOTO_INVALID")
        photo_ids.append(int(p.id))
    for d in (getattr(rm, "documents", None) or []):
        if not _ok(_ah.DOCUMENT, d): raise RichError("DOCUMENT_INVALID")
        doc_ids.append(int(d.id))
    for f in (getattr(rm, "files", None) or []):  # layer 228: InputRichFile (photo / document with a string id)
        if getattr(f, "_", "") == "inputRichFilePhoto" and getattr(f, "photo", None) is not None:
            if not _ok(_ah.PHOTO, f.photo): raise RichError("PHOTO_INVALID")
            photo_ids.append(int(f.photo.id))
        elif getattr(f, "_", "") == "inputRichFileDocument" and getattr(f, "document", None) is not None:
            if not _ok(_ah.DOCUMENT, f.document): raise RichError("DOCUMENT_INVALID")
            doc_ids.append(int(f.document.id))
    if len(photo_ids) + len(doc_ids) > MAX_FILES: raise RichError("RICH_MESSAGE_TOO_LONG")
    rich = {"_": "richMessage", "blocks": blocks, "photos": [], "documents": [],
            "_photo_ids": photo_ids, "_doc_ids": doc_ids}
    if flags["rtl"]: rich["rtl"] = True
    return rich, text, ents


def deep(v):
    if isinstance(v, dict) and "_" in v: return TL.from_dict({a: deep(b) for a, b in v.items()})
    if isinstance(v, list): return [deep(x) for x in v]
    return v


def set_rich(mid: int, rich: dict | None) -> None:
    c = db.get_conn()
    if rich is None: c.execute("DELETE FROM message_rich WHERE message_id=?", (mid,))
    else: c.execute("INSERT OR REPLACE INTO message_rich (message_id, data) VALUES (?,?)", (mid, json.dumps(rich)))
    c.commit()


def get_rich(mid: int):
    try:
        r = _q("SELECT data FROM message_rich WHERE message_id=?", (mid,)).fetchone()
    except Exception:
        return None
    return json.loads(r[0]) if r else None


def input_to_rich_tl(rm):
    """InputRichMessage (TL or dict) -> RichMessage TL (layer 228 draftMessage.rich_message is the parsed form)."""
    if not isinstance(rm, TL): rm = TL.from_dict(rm)
    rich, _t, _e = parse_input(rm)
    ids = rich.pop("_photo_ids", None) or []
    doc_ids = rich.pop("_doc_ids", None) or []
    rich["photos"] = [x for x in (_photo(i) for i in ids) if x is not None]
    rich["documents"] = [x for x in (_document(i) for i in doc_ids) if x is not None]
    return deep(rich)


def rich_tl(mid: int):
    d = get_rich(mid)
    if d is None: return None
    try:
        ids = d.pop("_photo_ids", None) or []
        doc_ids = d.pop("_doc_ids", None) or []
        d["photos"] = [x for x in (_photo(i) for i in ids) if x is not None]
        d["documents"] = [x for x in (_document(i) for i in doc_ids) if x is not None]
        return deep(d)
    except Exception:
        return None


PHOTO_FN = None      # helpers.photo_tl_dict(photo_id, size) -> dict (fallback when the media row is gone)
PHOTO_TL = None      # helpers.media_photo_tl(info) -> Photo TL
DOCUMENT_TL = None   # helpers.media_document_tl(info) -> Document TL


def _photo(pid: int):
    info = db.get_media_file(pid)
    if info is not None and PHOTO_TL is not None:
        return PHOTO_TL(info)
    if PHOTO_FN is not None:
        return TL.from_dict(PHOTO_FN(pid, int((info or {}).get("size") or 0)))
    return None


def _document(did: int):
    info = db.get_media_file(did)
    if info is None or DOCUMENT_TL is None:
        return None
    return DOCUMENT_TL(info)
