"""Shared by test_turn_webrtc_chromium.py and test_calls_smoke.py: two libwebrtc peers (headless Chromium via
Playwright) that may only talk through the given TURN server, exchanging a live canvas video track and a data channel.
"""
try:
    from playwright.async_api import async_playwright
except ImportError:           # playwright / Chromium not installed: callers skip
    async_playwright = None

JS = r"""
async ({port, users}) => {
  const mk = (u) => new RTCPeerConnection({
    iceTransportPolicy: 'relay',
    iceServers: [{urls: `turn:127.0.0.1:${port}?transport=udp`, username: u[0], credential: u[1]}],
  });
  const a = mk(users[0]), b = mk(users[1]);
  const cand = {a: [], b: []};
  a.onicecandidate = e => { if (e.candidate) { cand.a.push(e.candidate.candidate); b.addIceCandidate(e.candidate).catch(()=>{}); } };
  b.onicecandidate = e => { if (e.candidate) { cand.b.push(e.candidate.candidate); a.addIceCandidate(e.candidate).catch(()=>{}); } };
  const cv = document.createElement('canvas'); cv.width = 320; cv.height = 240;
  const ctx = cv.getContext('2d'); let n = 0;
  setInterval(() => { ctx.fillStyle = `hsl(${(n*7)%360},80%,50%)`; ctx.fillRect(0,0,320,240); ctx.fillStyle='#fff'; ctx.fillText('frame '+(n++), 20, 40); }, 33);
  const vt = cv.captureStream(30).getVideoTracks()[0];
  a.addTrack(vt, cv.captureStream(30));
  const ch = a.createDataChannel('d'); const got = [];
  b.ondatachannel = e => { e.channel.onmessage = m => got.push(m.data); };
  const offer = await a.createOffer(); await a.setLocalDescription(offer);
  await b.setRemoteDescription(offer);
  const ans = await b.createAnswer(); await b.setLocalDescription(ans);
  await a.setRemoteDescription(ans);
  const t0 = Date.now();
  while (Date.now() - t0 < 20000 && !(a.connectionState === 'connected' && b.connectionState === 'connected')) await new Promise(r => setTimeout(r, 100));
  const state = [a.connectionState, b.connectionState];
  if (ch.readyState === 'open') ch.send('hello over turn');
  let frames = 0, bytes = 0, pairType = null;
  const t1 = Date.now();
  while (Date.now() - t1 < 8000) {
    await new Promise(r => setTimeout(r, 500));
    const st = await b.getStats();
    st.forEach(r => { if (r.type === 'inbound-rtp' && r.kind === 'video') { frames = r.framesDecoded || 0; bytes = r.bytesReceived || 0; } });
    if (frames > 15 && got.length) break;
  }
  const sa = await a.getStats(); const byId = {}; sa.forEach(r => byId[r.id] = r);
  sa.forEach(r => { if (r.type === 'candidate-pair' && r.nominated && r.state === 'succeeded') pairType = (byId[r.localCandidateId]||{}).candidateType + '/' + (byId[r.remoteCandidateId]||{}).candidateType; });
  const out = {state, frames, bytes, got, pairType, cand};
  a.close(); b.close();
  return out;
}
"""


async def probe(port, users, host="127.0.0.1"):
    """users = [[username, password], [username, password]] -> dict(state, frames, bytes, got, pairType, cand)."""
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(args=[
            "--allow-loopback-in-peer-connection", "--disable-features=WebRtcHideLocalIpsWithMdns", "--no-sandbox"])
        try:
            page = await browser.new_page()
            return await page.evaluate(JS, {"port": port, "users": users})
        finally:
            await browser.close()
