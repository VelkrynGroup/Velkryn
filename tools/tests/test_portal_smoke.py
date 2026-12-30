"""Web portal over a real socket: DISABLE_HR=1 python3 tools/tests/test_portal_smoke.py"""
import asyncio, os, re, sys, tempfile
from pathlib import Path
from urllib.parse import urlencode
ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT)); os.chdir(ROOT); os.environ.setdefault("DISABLE_HR", "1")
import velkryn.db as db
db.DB_PATH = Path(tempfile.gettempdir()) / "portal_smoke_test.sqlite3"
for suf in ("", "-wal", "-shm"):
    if Path(str(db.DB_PATH) + suf).exists(): Path(str(db.DB_PATH) + suf).unlink()
db.init_db()
import velkryn.web.portal as portal
import velkryn.methods.db.api_apps_db as apps


class Jar:
    def __init__(self): self.c = {}
    def header(self): return "; ".join(f"{k}={v}" for k, v in self.c.items() if v)
    def absorb(self, set_cookies):
        for sc in set_cookies:
            k, v = sc.split(";")[0].split("=", 1)
            if "Max-Age=0" in sc: self.c.pop(k, None)
            else: self.c[k] = v


async def http(port, method, path, jar=None, form=None, headers=None, raw=None, ajax=True):
    r, w = await asyncio.open_connection("127.0.0.1", port)
    if raw is not None:
        w.write(raw)
    else:
        body = urlencode(form).encode() if form is not None else b""
        h = {"Host": f"127.0.0.1:{port}", "Connection": "close", "Content-Length": str(len(body)),
             "Content-Type": "application/x-www-form-urlencoded", **(headers or {})}
        if ajax: h["Accept"] = "application/json"
        if jar and jar.header(): h["Cookie"] = jar.header()
        w.write((f"{method} {path} HTTP/1.1\r\n" + "".join(f"{k}: {v}\r\n" for k, v in h.items()) + "\r\n").encode() + body)
    await w.drain()
    data = await r.read()
    w.close()
    head, _, body = data.partition(b"\r\n\r\n")
    lines = head.decode("latin-1").split("\r\n")
    status = int(lines[0].split()[1]) if lines and lines[0] else 0
    hd, sc = {}, []
    for ln in lines[1:]:
        k, _, v = ln.partition(":")
        if k.lower() == "set-cookie": sc.append(v.strip())
        else: hd[k.lower()] = v.strip()
    if jar: jar.absorb(sc)
    return status, hd, body.decode("utf8", "replace")


async def run():
    ok = []
    def check(label, cond):
        ok.append(bool(cond)); print(f"[{'OK  ' if cond else 'FAIL'}] {label}")
    sent = []
    async def send_text(uid, text): sent.append((uid, text))
    pushed = []
    async def push_changed(client, subject, **kw): pushed.append(subject["id"])
    portal._ctx.update(send_text=send_text, push_changed=push_changed, host="203.0.113.7", port=4430, dc=2, server=None)
    srv = await portal.serve("127.0.0.1", 0)
    port = srv.sockets[0].getsockname()[1]
    import json
    def J(b): return json.loads(b)
    def last_code(): return re.search(r"code: (\d{6})", sent[-1][1]).group(1)
    def last_token(): return re.search(r"code: (\S+)", sent[-1][1]).group(1)

    # independent client-side SRP KDF (core.telegram.org/api/srp) to make a verifier for a cloud password
    import hashlib
    from velkryn.utils.gen_primes import CURRENT_DH_PRIME
    def make_verifier(password, salt1, salt2, g=3, p=CURRENT_DH_PRIME):
        sh = lambda data, salt: hashlib.sha256(salt + data + salt).digest()
        ph1 = sh(sh(password.encode(), salt1), salt2)
        x = int.from_bytes(sh(hashlib.pbkdf2_hmac("sha512", ph1, salt1, 100000), salt2), "big")
        return pow(g, x, p).to_bytes(256, "big")

    ann = db.create_user(phone="+10000000061", first_name="Ann", last_name="")
    bob = db.create_user(phone="+10000000062", first_name="Bob", last_name="")
    jar = Jar()

    # ---- pages / headers
    st, hd, body = await http(port, "GET", "/auth", jar, ajax=False)
    check("login page", st == 200 and "Sign in to Velkryn" in body and "pt_csrf" in jar.c)
    check("security headers", "frame-ancestors 'none'" in hd["content-security-policy"] and hd["x-frame-options"] == "DENY" and hd["cache-control"] == "no-store")
    csrf = re.search(r'name="csrf" content="([^"]+)"', body).group(1)
    check("csrf token = cookie", csrf == jar.c["pt_csrf"])
    check("colors: green accent + black bg", "#1DF13B" in (await http(port, "GET", "/static/style.css", ajax=False))[2] and "--bg: #000" in (await http(port, "GET", "/static/style.css", ajax=False))[2])
    check("static js served", (await http(port, "GET", "/static/app.js", ajax=False))[0] == 200)
    check("unknown static 404", (await http(port, "GET", "/static/portal.py", ajax=False))[0] == 404)
    check("path traversal 404", (await http(port, "GET", "/static/../portal.py", ajax=False))[0] == 404)
    check("unknown page 404", (await http(port, "GET", "/nope", ajax=False))[0] == 404)
    check("wrong method 405", (await http(port, "GET", "/auth/login", ajax=False))[0] == 405)
    st, hd, _ = await http(port, "GET", "/apps", Jar(), ajax=False)
    check("/apps needs login (redirect)", st == 303 and hd["location"] == "/auth")
    check("HEAD works", (await http(port, "HEAD", "/auth", jar, ajax=False))[0] == 200)

    # ---- CSRF
    st, _, b = await http(port, "POST", "/auth/send_password", jar, {"phone": "+10000000061"})
    check("POST without csrf refused", st == 403)
    check("POST with wrong csrf refused", (await http(port, "POST", "/auth/send_password", jar, {"phone": "+10000000061"}, {"X-CSRF-Token": "x" * 24}))[0] == 403)
    check("foreign Origin refused", (await http(port, "POST", "/auth/send_password", jar, {"phone": "+10000000061"}, {"X-CSRF-Token": csrf, "Origin": "http://evil.example"}))[0] == 403)
    H = {"X-CSRF-Token": csrf}

    # ---- login
    st, _, b = await http(port, "POST", "/auth/send_password", jar, {"phone": "bad"}, H)
    check("bad phone rejected", st == 400)
    st, _, b = await http(port, "POST", "/auth/send_password", jar, {"phone": "+1 (000) 000-0061"}, H)
    rh = J(b)["random_hash"]
    check("code goes to the account's chat", st == 200 and sent and sent[-1][0] == ann["id"] and "Web login code" in sent[-1][1])
    n_sent = len(sent)
    st, _, b = await http(port, "POST", "/auth/send_password", jar, {"phone": "+19999999999"}, H)
    check("unknown phone looks the same, nothing sent", st == 200 and "random_hash" in J(b) and len(sent) == n_sent)
    rh_unknown = J(b)["random_hash"]
    st, _, b = await http(port, "POST", "/auth/login", jar, {"phone": "+19999999999", "random_hash": rh_unknown, "password": "000000"}, H)
    check("unknown phone cannot log in", st == 400 and "Invalid" in J(b)["error"])
    st, _, b = await http(port, "POST", "/auth/login", jar, {"phone": "+10000000061", "random_hash": rh, "password": "wrong1"}, H)
    check("wrong code", st == 400 and J(b)["error"] == "Invalid confirmation code." and not J(b)["restart"])
    st, _, b = await http(port, "POST", "/auth/login", jar, {"phone": "+10000000062", "random_hash": rh, "password": last_code()}, H)
    check("code bound to its phone", st == 400)
    st, _, b = await http(port, "POST", "/auth/login", jar, {"phone": "+10000000061", "random_hash": rh, "password": last_code(), "remember": "1"}, H)
    check("login ok", st == 200 and J(b)["ok"] and "pt_session" in jar.c)
    st, _, b = await http(port, "POST", "/auth/login", jar, {"phone": "+10000000061", "random_hash": rh, "password": last_code()}, H)
    check("code is single use", st == 400)

    # ---- brute force
    rh2 = J((await http(port, "POST", "/auth/send_password", Jar(), {"phone": "+10000000062"}, H))[2])["random_hash"] if False else None
    j2 = Jar(); await http(port, "GET", "/auth", j2, ajax=False); H2 = {"X-CSRF-Token": j2.c["pt_csrf"]}
    rh2 = J((await http(port, "POST", "/auth/send_password", j2, {"phone": "+10000000062"}, H2))[2])["random_hash"]
    good = last_code()
    for _ in range(5):
        await http(port, "POST", "/auth/login", j2, {"phone": "+10000000062", "random_hash": rh2, "password": "111111" if good != "111111" else "222222"}, H2)
    st, _, b = await http(port, "POST", "/auth/login", j2, {"phone": "+10000000062", "random_hash": rh2, "password": good}, H2)
    check("5 wrong guesses burn the code", st == 400 and J(b)["restart"])

    # ---- applications
    st, _, body = await http(port, "GET", "/apps", jar, ajax=False)
    check("apps page: create form, nav ends with Log out", st == 200 and "Create application" in body and (lambda nav: nav.index("Development Tools") < nav.index("Delete account") < nav.index("Log out"))(re.search(r"<nav.*?</nav>", body, re.S).group(0)))
    f = {"title": "My <b>client</b>", "short_name": "mycli", "url": "https://example.org", "platform": "android", "desc": "<script>alert(1)</script>"}
    check("bad short name", J((await http(port, "POST", "/apps/create", jar, {**f, "short_name": "ab"}, H))[2])["error"].startswith("Short name"))
    check("bad url", "URL" in J((await http(port, "POST", "/apps/create", jar, {**f, "url": "javascript:alert(1)"}, H))[2])["error"])
    check("bad platform", "platform" in J((await http(port, "POST", "/apps/create", jar, {**f, "platform": "x"}, H))[2])["error"])
    st, _, b = await http(port, "POST", "/apps/create", jar, f, H)
    check("create app", st == 200 and J(b)["ok"] and len(apps.list_apps(ann["id"])) == 1)
    app = apps.list_apps(ann["id"])[0]
    check("registry row", app["title"] == f["title"] and len(app["api_hash"]) == 32 and app["platform"] == "android")
    check("second app refused (limit 1)", "can't create" in J((await http(port, "POST", "/apps/create", jar, {**f, "short_name": "other1"}, H))[2])["error"])
    st, _, body = await http(port, "GET", "/apps", jar, ajax=False)
    check("config page shows api_id / api_hash / server", str(app["api_id"]) in body and app["api_hash"] in body and "203.0.113.7:4430" in body)
    check("user input is escaped (no XSS)", "<script>alert(1)" not in body and "&lt;script&gt;alert(1)" in body and "My &lt;b&gt;client&lt;/b&gt;" in body)
    st, _, b = await http(port, "POST", "/apps/save", jar, {**f, "api_id": str(app["api_id"]), "title": "Renamed", "platform": "desktop"}, H)
    check("save changes", st == 200 and apps.get_app(app["api_id"])["title"] == "Renamed" and apps.get_app(app["api_id"])["platform"] == "desktop")
    jb = Jar(); await http(port, "GET", "/auth", jb, ajax=False); HB = {"X-CSRF-Token": jb.c["pt_csrf"]}
    rhb = J((await http(port, "POST", "/auth/send_password", jb, {"phone": "+10000000062"}, HB))[2])["random_hash"]
    await http(port, "POST", "/auth/login", jb, {"phone": "+10000000062", "random_hash": rhb, "password": last_code()}, HB)
    st, _, b = await http(port, "POST", "/apps/save", jb, {**f, "api_id": str(app["api_id"]), "title": "Hijack"}, HB)
    check("cannot edit someone else's app", st == 404 and apps.get_app(app["api_id"])["title"] == "Renamed")
    apps.update_app(app["api_id"], banned=1)
    check("blocked app cannot be edited", (await http(port, "POST", "/apps/save", jar, {**f, "api_id": str(app["api_id"])}, H))[0] == 403)
    apps.update_app(app["api_id"], banned=0)
    check("created app works for auth.sendCode check", apps.check(app["api_id"], app["api_hash"]) is None)

    # ---- two-step verification (cloud password)
    cat = db.create_user(phone="+10000000063", first_name="Cat", last_name="")
    s1, s2 = os.urandom(16), os.urandom(32)
    db.set_password(cat["id"], s1, s2, 3, portal.srp.p_bytes(), make_verifier("S3cret pass ü", s1, s2), "my hint", None)
    async def twofa_start(jar_, H_):
        """phone -> code from the app -> (random_hash of the password step, login response)"""
        r0 = J((await http(port, "POST", "/auth/send_password", jar_, {"phone": "+10000000063"}, H_))[2])
        st_, _, b_ = await http(port, "POST", "/auth/login", jar_, {"phone": "+10000000063", "random_hash": r0["random_hash"], "password": last_code()}, H_)
        return r0, J(b_)

    jc = Jar(); await http(port, "GET", "/auth", jc, ajax=False); HC = {"X-CSRF-Token": jc.c["pt_csrf"]}
    n_sent = len(sent)
    r0 = J((await http(port, "POST", "/auth/send_password", jc, {"phone": "+10000000063"}, HC))[2])
    check("2FA account: the code is sent like for any account", r0["mode"] == "code" and len(sent) == n_sent + 1 and "Web login code" in sent[-1][1])
    check("2FA: answer does not reveal 2FA", set(r0) == {"random_hash", "mode"})
    st, _, b = await http(port, "POST", "/auth/check_password", jc, {"phone": "+10000000063", "random_hash": r0["random_hash"], "password": "S3cret pass ü"}, HC)
    check("2FA: password alone (without the code) does not log in", st == 400 and "pt_session" not in jc.c)
    st, _, b = await http(port, "POST", "/auth/login", jc, {"phone": "+10000000063", "random_hash": r0["random_hash"], "password": last_code()}, HC)
    rc = J(b)
    check("2FA: correct code -> password step with hint, no session yet", st == 200 and rc["need_password"] and rc["hint"] == "my hint" and "pt_session" not in jc.c)
    check("plain account still gets mode=code", J((await http(port, "POST", "/auth/send_password", jc, {"phone": "+10000000062"}, HC))[2])["mode"] == "code")
    st, _, b = await http(port, "POST", "/auth/check_password", jc, {"phone": "+10000000063", "random_hash": rc["random_hash"], "password": "wrong"}, HC)
    check("2FA: wrong password", st == 400 and J(b)["error"] == "Invalid password." and not J(b)["restart"] and "pt_session" not in jc.c)
    st, _, b = await http(port, "POST", "/auth/check_password", jc, {"phone": "+10000000062", "random_hash": rc["random_hash"], "password": "S3cret pass ü"}, HC)
    check("2FA: record bound to its phone", st == 400 and "pt_session" not in jc.c)
    st, _, b = await http(port, "POST", "/auth/login", jc, {"phone": "+10000000063", "random_hash": rc["random_hash"], "password": "000000"}, HC)
    check("2FA: password record is not a code record", st == 400 and "pt_session" not in jc.c)
    st, _, b = await http(port, "POST", "/auth/check_password", jc, {"phone": "+10000000063", "random_hash": rc["random_hash"], "password": "S3cret pass ü", "remember": "1"}, HC)
    check("2FA: code + correct password logs in", st == 200 and J(b)["ok"] and "pt_session" in jc.c)
    st, _, b = await http(port, "POST", "/auth/check_password", jc, {"phone": "+10000000063", "random_hash": rc["random_hash"], "password": "S3cret pass ü"}, HC)
    check("2FA: record is single use", st == 400 and J(b)["restart"])
    check("2FA: session opens the panel", (await http(port, "GET", "/apps", jc, ajax=False))[0] == 200)
    # brute force: 5 wrong guesses burn the record, even the right password is then refused
    jd = Jar(); await http(port, "GET", "/auth", jd, ajax=False); HD = {"X-CSRF-Token": jd.c["pt_csrf"]}
    db.get_conn().execute("DELETE FROM portal_rate WHERE key LIKE 'sp:%'"); db.get_conn().commit()
    _, nd = await twofa_start(jd, HD); rd = nd["random_hash"]
    for i in range(5):
        await http(port, "POST", "/auth/check_password", jd, {"phone": "+10000000063", "random_hash": rd, "password": f"bad{i}"}, HD)
    st, _, b = await http(port, "POST", "/auth/check_password", jd, {"phone": "+10000000063", "random_hash": rd, "password": "S3cret pass ü"}, HD)
    check("2FA: 5 wrong passwords burn the record", st == 400 and J(b)["restart"] and "pt_session" not in jd.c)
    # per-account limit across records: 10 guesses / 15 min
    for _ in range(3):
        _, rr = await twofa_start(jd, HD)
        if "random_hash" not in rr: break
        for i in range(5):
            st, _, b = await http(port, "POST", "/auth/check_password", jd, {"phone": "+10000000063", "random_hash": rr["random_hash"], "password": f"x{i}"}, HD)
    check("2FA: per-account guess limit", st == 429 or (st == 400 and "Too many" in J(b)["error"]))
    db.get_conn().execute("DELETE FROM portal_rate WHERE key LIKE 'pw:%' OR key LIKE 'sp:%'"); db.get_conn().commit()

    # code brute force: a new code request kills the old record, and guesses per number are capped across records / IPs
    jg = Jar(); await http(port, "GET", "/auth", jg, ajax=False); HG = {"X-CSRF-Token": jg.c["pt_csrf"]}
    db.get_conn().execute("DELETE FROM portal_rate WHERE key LIKE 'lg:%' OR key LIKE 'sp:%'"); db.get_conn().commit()
    old_rh = J((await http(port, "POST", "/auth/send_password", jg, {"phone": "+10000000062"}, HG))[2])["random_hash"]
    new_rh = J((await http(port, "POST", "/auth/send_password", jg, {"phone": "+10000000062"}, HG))[2])["random_hash"]
    st, _, b = await http(port, "POST", "/auth/login", jg, {"phone": "+10000000062", "random_hash": old_rh, "password": last_code()}, HG)
    check("new code request invalidates the previous one", st == 400 and J(b)["restart"] and "pt_session" not in jg.c)
    codes = []
    for i in range(14):
        st, _, b = await http(port, "POST", "/auth/login", jg, {"phone": "+10000000062", "random_hash": new_rh, "password": "999999"}, HG)
    check("guesses per phone are capped (even with the right code afterwards)", st == 429 and
          (await http(port, "POST", "/auth/login", jg, {"phone": "+10000000062", "random_hash": new_rh, "password": last_code()}, HG))[0] == 429)
    db.get_conn().execute("DELETE FROM portal_rate WHERE key LIKE 'lg:%' OR key LIKE 'sp:%'"); db.get_conn().commit()

    # ---- delete account with 2FA: allowed, needs the 11-character code
    st, _, body = await http(port, "GET", "/delete", jc, ajax=False)
    check("2FA account: delete page is available", 'id="del-form"' in body and "two-step" not in body and "11-character" in body)
    st, _, b = await http(port, "POST", "/delete/send_code", jc, {}, HC)
    rhc = J(b)["random_hash"]
    tok = last_token()
    check("deletion code is 11 url-safe characters", re.fullmatch(r"[A-Za-z0-9_-]{11}", tok) and "Account deletion code" in sent[-1][1])
    st, _, b = await http(port, "POST", "/delete/confirm", jc, {"random_hash": rhc, "password": "123456"}, HC)
    check("6-digit value refused for deletion", st == 400 and db.get_user(cat["id"])["deleted"] == 0)
    st, _, b = await http(port, "POST", "/delete/confirm", jc, {"random_hash": rhc, "password": tok.swapcase() if tok.swapcase() != tok else "AAAAAAAAAAA"}, HC)
    check("deletion code is case-sensitive", st == 400 and db.get_user(cat["id"])["deleted"] == 0)
    st, _, b = await http(port, "POST", "/delete/confirm", jc, {"random_hash": rhc, "password": tok}, HC)
    check("2FA account deleted with the app code", st == 200 and db.get_user(cat["id"])["deleted"] == 1)

    # ---- delete account
    st, _, body = await http(port, "GET", "/delete", jar, ajax=False)
    check("delete page", st == 200 and "irreversible" in body)
    check("delete needs login", (await http(port, "POST", "/delete/send_code", Jar(), {}, H))[0] in (401, 403))
    st, _, b = await http(port, "POST", "/delete/send_code", jar, {}, H)
    rhd = J(b)["random_hash"]
    check("deletion code delivered", "Account deletion code" in sent[-1][1])
    dcode = last_token()
    st, _, b = await http(port, "POST", "/delete/confirm", jar, {"random_hash": rhd, "password": "A" * 11 if dcode != "A" * 11 else "B" * 11}, H)
    check("wrong deletion code", st == 400 and db.get_user(ann["id"])["deleted"] == 0)
    st, _, b = await http(port, "POST", "/delete/confirm", jb, {"random_hash": rhd, "password": dcode}, HB)
    check("deletion code is bound to the account", st == 400 and db.get_user(ann["id"])["deleted"] == 0)
    st, _, b = await http(port, "POST", "/delete/confirm", jar, {"random_hash": rhd, "password": dcode, "reason": "test"}, H)
    check("account deleted", st == 200 and J(b)["redirect"].startswith("/auth") and db.get_user(ann["id"])["deleted"] == 1)
    check("api apps removed", apps.list_apps(ann["id"]) == [] and apps.get_app(app["api_id"]) is None)
    check("others are told", ann["id"] in pushed)
    check("portal session gone", (await http(port, "GET", "/apps", jar, ajax=False))[0] == 303)
    n_sent = len(sent)
    await http(port, "POST", "/auth/send_password", jar, {"phone": "+10000000061"}, H)
    check("deleted account gets no codes", len(sent) == n_sent)

    # ---- logout (last menu item)
    st, hd, _ = await http(port, "POST", "/auth/logout", jb, {"csrf": jb.c["pt_csrf"]}, ajax=False)
    check("logout redirects and clears session", st == 303 and hd["location"].startswith("/auth") and "pt_session" not in jb.c)
    check("after logout /apps redirects", (await http(port, "GET", "/apps", jb, ajax=False))[0] == 303)
    check("logout without csrf refused", (await http(port, "POST", "/auth/logout", jb, {}, ajax=False))[0] == 403)

    # ---- rate limit / robustness
    jr = Jar(); await http(port, "GET", "/auth", jr, ajax=False); HR = {"X-CSRF-Token": jr.c["pt_csrf"]}
    codes = [(await http(port, "POST", "/auth/send_password", jr, {"phone": "+10000000099"}, HR))[0] for _ in range(7)]
    check("per-phone rate limit (5 / 10 min)", codes[:5] == [200] * 5 and codes[5:] == [429, 429])
    check("oversized body -> 413", (await http(port, "POST", "/auth/login", jr, headers={"Content-Length": "999999", "X-CSRF-Token": jr.c["pt_csrf"]}, form={}))[0] in (413, 400))
    check("garbage request -> 400", (await http(port, "GET", "", raw=b"NOT HTTP\r\n\r\n"))[0] == 400)
    check("chunked bodies refused", (await http(port, "POST", "", raw=b"POST /auth/login HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n\r\n"))[0] == 400)

    srv.close()
    print(f"\n{sum(ok)}/{len(ok)} checks passed")
    sys.exit(0 if all(ok) else 1)

asyncio.run(run())
