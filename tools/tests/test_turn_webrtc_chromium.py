"""Interop test of velkryn/methods/phone/turn.py against a real libwebrtc (headless Chromium via Playwright).

Two peer connections are forced to relay-only ICE (``iceTransportPolicy: "relay"``), so the only way for media to get
from one to the other is through our TURN server; a canvas video track is sent and the receiver must decode frames.
The same libwebrtc ICE agent is what Telegram's tgcalls builds on.

Skipped (exit code 0) when Playwright / Chromium are not installed.
Run with:  python3 tools/tests/test_turn_webrtc_chromium.py
"""
import asyncio
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

sys.path.insert(0, str(Path(__file__).resolve().parent))
import webrtc_relay_probe as probe_mod

if probe_mod.async_playwright is None:
    print("playwright is not installed - skipped")
    sys.exit(0)

import velkryn.methods.phone.turn as turn

PASSED = FAILED = 0


def check(name, ok, extra=""):
    global PASSED, FAILED
    PASSED, FAILED = PASSED + bool(ok), FAILED + (not ok)
    print(("[OK  ] " if ok else "[FAIL] ") + name + (f"  {extra}" if extra and not ok else ""))




async def main():
    auth = turn.Auth(b"test-secret", lambda call_id, user_id: True)
    loop = asyncio.get_running_loop()
    srv = turn.TurnServer("127.0.0.1", auth, ports=(52000, 52100))
    await loop.create_datagram_endpoint(lambda: srv, local_addr=("127.0.0.1", 0))
    port = srv.transport.get_extra_info("sockname")[1]
    users = [list(auth.issue(7, 100)), list(auth.issue(7, 101))]
    peak = {"n": 0}

    async def watch():
        while True:
            peak["n"] = max(peak["n"], len(srv.allocs))
            await asyncio.sleep(0.05)

    watcher = asyncio.get_running_loop().create_task(watch())

    res = await probe_mod.probe(port, users)
    watcher.cancel()

    check("both peers reach 'connected' through the relay", res["state"] == ["connected", "connected"], res["state"])
    check("every gathered candidate is a relay candidate", res["cand"]["a"] and all(" typ relay" in c for c in res["cand"]["a"]), res["cand"]["a"])
    check("selected pair is relay/relay", res["pairType"] == "relay/relay", res["pairType"])
    check("data channel message delivered", res["got"] == ["hello over turn"], res["got"])
    check("video frames decoded by the receiver", res["frames"] > 15, f"frames={res['frames']} bytes={res['bytes']}")
    check("each peer held an allocation, within the per-user quota", 2 <= peak["n"] <= 2 * turn.MAX_ALLOCS_PER_USER, peak["n"])
    check("closing the peer connections released the allocations (Refresh lifetime=0)", len(srv.allocs) == 0, len(srv.allocs))
    check("relay ports freed", not srv.by_port, list(srv.by_port))
    srv.close()
    print(f"\n{PASSED}/{PASSED + FAILED} checks passed")
    sys.exit(0 if not FAILED else 1)


asyncio.run(main())
