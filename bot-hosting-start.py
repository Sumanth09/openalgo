#!/usr/bin/env python3
"""Bot-Hosting bootstrap for OpenAlgo.

Creates a first-run .env from the project's sample, then pins the public host
and platform-assigned HTTP port before handing control to app.py. Existing
security keys and other user settings are preserved.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent  # OpenAlgo project root on Bot-Hosting
env_path = ROOT / ".env"
sample_path = ROOT / ".sample.env"

if not env_path.exists():
    if not sample_path.is_file():
        raise SystemExit("Missing .sample.env; cannot initialize OpenAlgo.")
    shutil.copyfile(sample_path, env_path)
    try:
        os.chmod(env_path, 0o600)
    except OSError:
        pass

public_url = os.environ.get("OPENALGO_PUBLIC_URL", "").rstrip("/")
server_port = os.environ.get("SERVER_PORT", "").strip()
if not public_url or not server_port.isdigit():
    raise SystemExit("OPENALGO_PUBLIC_URL or SERVER_PORT is missing; refusing to start.")

updates = {
    "HOST_SERVER": public_url,
    "FLASK_HOST_IP": "0.0.0.0",
    "FLASK_PORT": server_port,
    "FLASK_DEBUG": "False",
    "FLASK_ENV": "production",
    "WEBSOCKET_HOST": "127.0.0.1",
    "WEBSOCKET_PORT": "8765",
    "WEBSOCKET_URL": "ws://127.0.0.1:8765",
    "LOG_TO_FILE": "False",
}
text = env_path.read_text(encoding="utf-8")
for key, value in updates.items():
    line = f"{key} = '{value}'"
    pattern = re.compile(rf"(?m)^\s*{re.escape(key)}\s*=.*$")
    if pattern.search(text):
        text = pattern.sub(line, text, count=1)
    else:
        text += f"\n{line}\n"
env_path.write_text(text, encoding="utf-8")
try:
    os.chmod(env_path, 0o600)
except OSError:
    pass

# Launch the NIFTY500 strategy scheduler as a separate process. It remains
# dry-run by default and will refuse to operate unless OpenAlgo Analyzer Mode
# is explicitly confirmed by the strategy's read-only safety check.
strategy_dir = ROOT / "strategies"
strategy_script = strategy_dir / "run_nifty500_swing.py"
if strategy_script.is_file() and os.environ.get("OPENALGO_API_KEY", "").strip():
    os.environ.setdefault("OPENALGO_HOST", public_url)
    os.environ.setdefault("NIFTY500_STATE_DIR", str(ROOT / "data"))
    os.environ.setdefault("NIFTY500_ENABLE_ANALYZE_ORDERS", "NO")
    (ROOT / "data").mkdir(parents=True, exist_ok=True)
    log_handle = (ROOT / "data" / "nifty500_scheduler_stdout.log").open("a", encoding="utf-8")
    subprocess.Popen(
        [sys.executable, str(strategy_script)],
        cwd=str(strategy_dir),
        env=os.environ.copy(),
        stdin=subprocess.DEVNULL,
        stdout=log_handle,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    print("[Bot-Hosting] NIFTY500 weekday scheduler launched (16:30 IST; orders disabled).", flush=True)
else:
    print("[Bot-Hosting] NIFTY500 scheduler not launched: strategy files or OPENALGO_API_KEY are missing.", flush=True)

# Start the Upstox-backed NIFTY50 intraday monitor only when its access token
# is configured. It is paper-only and never submits broker orders.
intraday_script = strategy_dir / "run_nifty50_intraday.py"
if intraday_script.is_file() and os.environ.get("UPSTOX_ACCESS_TOKEN", "").strip():
    os.environ.setdefault("NIFTY50_STATE_DIR", str(ROOT / "data"))
    (ROOT / "data").mkdir(parents=True, exist_ok=True)
    intraday_log = (ROOT / "data" / "nifty50_intraday_stdout.log").open("a", encoding="utf-8")
    subprocess.Popen(
        [sys.executable, str(intraday_script)],
        cwd=str(strategy_dir),
        env=os.environ.copy(),
        stdin=subprocess.DEVNULL,
        stdout=intraday_log,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    print("[Bot-Hosting] NIFTY50 intraday paper scheduler launched (weekdays 09:00 IST).", flush=True)
else:
    print("[Bot-Hosting] NIFTY50 intraday scheduler not launched: UPSTOX_ACCESS_TOKEN is not configured.", flush=True)

# Strategy Dashboard reads atomic snapshots from data/strategy_telemetry; strategy publishers and OpenAlgo share this directory.
print(f"[Bot-Hosting] Starting OpenAlgo on 0.0.0.0:{server_port} ({public_url})", flush=True)
os.execv(sys.executable, [sys.executable, str(ROOT / "app.py")])
