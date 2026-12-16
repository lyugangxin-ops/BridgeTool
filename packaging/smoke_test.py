"""Check the frozen GUI and both worker entry points without an Ansys license."""
from pathlib import Path
import os
import subprocess
import sys
import time

folder = Path(sys.argv[1]).resolve()
version = sys.argv[2]
gui = folder / "BridgeTool.exe"
worker = folder / "BridgeTool_worker.exe"
for f in (gui, worker):
    if not f.is_file() or f.stat().st_size == 0:
        raise SystemExit(f"Missing executable: {f}")
assert (folder / "_internal").is_dir()
env = {**os.environ, "QT_QPA_PLATFORM": "offscreen", "PYTHONUTF8": "1"}
log = folder / "temp" / "BridgeTool.log"
if log.exists():
    log.unlink()
p = subprocess.Popen([str(gui)], cwd=folder, env=env)
try:
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        if p.poll() is not None:
            raise RuntimeError(f"GUI exited too early: {p.returncode}")
        if log.exists() and f"BridgeTool {version} wurde gestartet" in log.read_text(encoding="utf-8", errors="replace"):
            time.sleep(2)
            if p.poll() is not None:
                raise RuntimeError("GUI exited after initialization")
            print("GUI startup OK")
            break
        time.sleep(1)
    else:
        raise RuntimeError("GUI startup log not found")
finally:
    if log.exists():
        print(log.read_text(encoding="utf-8", errors="replace"))
    if p.poll() is None:
        p.terminate()
        try:
            p.wait(timeout=10)
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait()

# Worker exits with a controlled error for an intentionally invalid request.
r = subprocess.run([str(worker), "--worker", "models.live_rst_worker", "{}"],
                   cwd=folder, env=env, capture_output=True, timeout=60, encoding="utf-8", errors="replace")
print(r.stdout, r.stderr)
if r.returncode != 1 or "BRIDGETOOL_LIVE_RESULT=" not in r.stdout or '"error"' not in r.stdout:
    raise RuntimeError("Live RST worker protocol failed")

# Modal worker imports DPF and Matplotlib before validating the RST path.
missing = folder / "smoke-test-missing.rst"
r = subprocess.run([str(worker), "--worker", "models.modal_preview", str(missing),
                    "1", "1.0", str(folder / "smoke.png")],
                   cwd=folder, env=env, capture_output=True, timeout=90,
                   encoding="utf-8", errors="replace")
print(r.stdout, r.stderr)
if r.returncode != 1 or missing.name not in r.stderr:
    raise RuntimeError("Modal worker could not reach the expected missing-file check")
print("Both worker entry points OK; no solver run was attempted.")
