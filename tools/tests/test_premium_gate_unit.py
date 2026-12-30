"""Unit test with stubs (no server, no tgcrypto): python tools/tests/test_premium_gate_unit.py"""
import sys, types, asyncio
from types import SimpleNamespace as NS
lg = types.ModuleType("loguru"); 
class L:
    def __getattr__(s,n): return lambda *a,**k: None
lg.logger = L(); sys.modules["loguru"] = lg
import os
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
import importlib.util
# load premium_gate without importing velkryn.__init__ heavy deps
import velkryn.methods.premium.premium as prem
prem.is_premium = lambda uid: uid == 2
import velkryn.methods.premium.premium_gate as pg
from collections import defaultdict
class P: handlers = defaultdict(list)
users = {"free": {"id": 1}, "prem": {"id": 2}, "anon": None}
cur = lambda c: users[c]
pg.install(P, cur)
def run(m, who, **o):
    g = P.handlers[m][0]
    return asyncio.run(g(who, NS(obj=NS(**o)), 0))
D = "PREMIUM_ACCOUNT_REQUIRED"
def chk(name, res, denied):
    ok = (res is not None and res["error_message"] == D) == denied
    print(("OK  " if ok else "FAIL"), name)
    return ok
r = []
r.append(chk("applyBoost free", run("premium.applyBoost","free"), True))
r.append(chk("applyBoost prem", run("premium.applyBoost","prem"), False))
r.append(chk("applyBoost anon -> real handler", run("premium.applyBoost","anon"), False))
r.append(chk("workhours set free", run("account.updateBusinessWorkHours","free", business_work_hours=1), True))
r.append(chk("workhours clear free", run("account.updateBusinessWorkHours","free", business_work_hours=None), False))
r.append(chk("connectedBot add free", run("account.updateConnectedBot","free", deleted=False), True))
r.append(chk("connectedBot delete free", run("account.updateConnectedBot","free", deleted=True), False))
r.append(chk("tags on free", run("messages.toggleDialogFilterTags","free", enabled=True), True))
r.append(chk("tags off free", run("messages.toggleDialogFilterTags","free", enabled=False), False))
r.append(chk("filter color free", run("messages.updateDialogFilter","free", filter=NS(color=3)), True))
r.append(chk("filter no color free", run("messages.updateDialogFilter","free", filter=NS(color=None)), False))
r.append(chk("filter delete free", run("messages.updateDialogFilter","free", filter=None), False))
r.append(chk("saved tag title free", run("messages.updateSavedReactionTag","free", title="x"), True))
r.append(chk("saved tag clear free", run("messages.updateSavedReactionTag","free", title=None), False))
r.append(chk("effect free", run("messages.sendMessage","free", effect=5), True))
r.append(chk("no effect free", run("messages.sendMessage","free", effect=None), False))
r.append(chk("story 48h free", run("stories.sendStory","free", period=172800), True))
r.append(chk("story 24h free", run("stories.sendStory","free", period=86400), False))
r.append(chk("story none free", run("stories.sendStory","free", period=None), False))
r.append(chk("voice privacy contacts free", run("account.setPrivacy","free", key=NS(_="inputPrivacyKeyVoiceMessages"), rules=[NS(_="inputPrivacyValueAllowContacts")]), True))
r.append(chk("voice privacy all free", run("account.setPrivacy","free", key=NS(_="inputPrivacyKeyVoiceMessages"), rules=[NS(_="inputPrivacyValueAllowAll")]), False))
r.append(chk("other privacy free", run("account.setPrivacy","free", key=NS(_="inputPrivacyKeyPhoneNumber"), rules=[NS(_="inputPrivacyValueAllowContacts")]), False))
r.append(chk("global privacy on free", run("account.setGlobalPrivacySettings","free", settings=NS(new_noncontact_peers_require_premium=True)), True))
r.append(chk("global privacy off free", run("account.setGlobalPrivacySettings","free", settings=NS(new_noncontact_peers_require_premium=False)), False))
r.append(chk("stealth prem", run("stories.activateStealthMode","prem"), False))
r.append(chk("stealth free", run("stories.activateStealthMode","free"), True))
print("ALL OK" if all(r) else "SOME FAILED")
