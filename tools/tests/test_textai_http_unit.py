"""textai: OpenAI-compatible HTTP backend (VELKRYN_AI_URL) against a local mock.  DISABLE_HR=1 python3 tools/tests/test_textai_http_unit.py"""
import asyncio, json, os, sys, threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT)); os.chdir(ROOT); os.environ.setdefault("DISABLE_HR", "1")
import velkryn.methods.messages.textai as ai

ok = []
def check(label, cond):
    ok.append(bool(cond)); print(f"[{'OK  ' if cond else 'FAIL'}] {label}")

seen = []
class H(BaseHTTPRequestHandler):
    def do_POST(self):
        b = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        seen.append((self.headers.get("Authorization"), b))
        out = json.dumps({"choices": [{"message": {"content": "MODEL:" + b["messages"][1]["content"]}}]}).encode()
        self.send_response(200); self.send_header("Content-Length", str(len(out))); self.end_headers(); self.wfile.write(out)
    def log_message(self, *a): pass

srv = HTTPServer(("127.0.0.1", 0), H)
threading.Thread(target=srv.serve_forever, daemon=True).start()

async def main():
    check("without VELKRYN_AI_URL an exotic tone is rejected", not ai.tone_supported("viking"))
    os.environ["VELKRYN_AI_URL"] = f"http://127.0.0.1:{srv.server_port}/v1/chat/completions"
    os.environ["VELKRYN_AI_KEY"] = "k"; os.environ["VELKRYN_AI_MODEL"] = "m"
    check("with VELKRYN_AI_URL any tone is accepted", ai.tone_supported("viking"))
    r = await ai.apply_tone("hello", "viking")
    check("tone goes through the model", r == "MODEL:hello" and seen[-1][0] == "Bearer k" and "viking" in seen[-1][1]["messages"][0]["content"])
    r = await ai.compose("hi", proof=True, emoji=False, lang=None, change_tone=None)
    check("proofread goes through the model", r == "MODEL:hi")
    os.environ["VELKRYN_AI_URL"] = "http://127.0.0.1:1/x"
    r = await ai.compose("dont  stop", proof=True, emoji=False, lang=None, change_tone=None)
    check("model unreachable -> built-in engine answers", r and r != "MODEL:dont  stop")
    print(f"{sum(ok)}/{len(ok)}"); return all(ok)
sys.exit(0 if asyncio.run(main()) else 1)
