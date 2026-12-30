"""Unit test with stubs (no server, no tgcrypto): python tools/tests/test_premium_limits_unit.py"""
import sys, types, sqlite3, time
lg = types.ModuleType("loguru")
class L:
    def __getattr__(s,n): return lambda *a,**k: None
lg.logger = L(); sys.modules["loguru"] = lg
import os
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
import velkryn.methods.premium.premium as p
c = sqlite3.connect(":memory:")
c.executescript("""CREATE TABLE chats(id INTEGER PRIMARY KEY, creator_id INT, kind TEXT, username TEXT);
CREATE TABLE chat_participants(chat_id INT, user_id INT);
CREATE TABLE premium_subs (user_id INTEGER PRIMARY KEY, until INTEGER NOT NULL);""")
p._conn = lambda: c
c.execute("INSERT INTO premium_subs VALUES (2, ?)", (int(time.time())+1000,))
def mk(n, uid, kind, uname=None):
    for i in range(n):
        cid = c.execute("SELECT COALESCE(MAX(id),0)+1 FROM chats").fetchone()[0]
        c.execute("INSERT INTO chats VALUES (?,?,?,?)", (cid, uid, kind, uname and f"{uname}{cid}"))
        c.execute("INSERT INTO chat_participants VALUES (?,?)", (cid, uid))
mk(499, 1, "broadcast"); mk(1, 1, "group")        # basic group does not count
print("free 499 joined ->", p.channels_joined(1), "full:", p.channels_full(1))
mk(1, 1, "megagroup"); print("free 500 joined full:", p.channels_full(1))
mk(500, 2, "broadcast"); mk(499, 2, "megagroup")
print("prem 999 full:", p.channels_full(2)); mk(1, 2, "broadcast"); print("prem 1000 full:", p.channels_full(2))
mk(9, 3, "broadcast", "u"); print("free 9 public full:", p.public_full(3)); mk(1,3,"broadcast","v"); print("free 10 public full:", p.public_full(3))
mk(10, 2, "megagroup", "w"); print("prem 10 public full:", p.public_full(2))
v = p.app_config_values(1)
for k in ("channels_limit_default","channels_limit_premium","channels_public_limit_default","dialog_filters_chats_limit_premium","reactions_user_max_default","reactions_user_max_premium","upload_max_fileparts_premium","caption_length_limit_premium","about_length_limit_default"):
    print(k, v.get(k))
