"""Run tools/tests/test_*.py one by one with the stub dependencies from tools/stubs on the path.
Usage: python3 tools/run_tests.py [substring]"""
import os, subprocess, sys, time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
env = dict(os.environ, DISABLE_HR="1")
try:
    import loguru  # noqa
except ImportError:
    env["PYTHONPATH"] = os.pathsep.join([str(ROOT / "tools" / "stubs"), env.get("PYTHONPATH", "")])
pat = sys.argv[1] if len(sys.argv) > 1 else ""
failed = []
for f in sorted((ROOT / "tools" / "tests").glob("test_*.py")):
    if pat not in f.name or "chromium" in f.name:
        continue
    t = time.time()
    try:
        r = subprocess.run([sys.executable, str(f)], cwd=ROOT, env=env, capture_output=True, text=True, timeout=300)
        ok, out = r.returncode == 0, (r.stdout + r.stderr)
    except subprocess.TimeoutExpired as e:
        ok, out = False, "TIMEOUT\n" + str(e.stdout or "")[-1500:]
    print(("PASS " if ok else "FAIL ") + f.name, f"{time.time() - t:.1f}s", flush=True)
    if not ok:
        failed.append(f.name)
        print("   " + "\n   ".join(out.strip().splitlines()[-12:]), flush=True)
print("\nfailed:", failed or "none")
sys.exit(1 if failed else 0)
