#!/usr/bin/env python3
"""Bot-Hosting bootstrap for OpenAlgo.\nUpdated for automated deployment trigger.

Creates a first-run .env from the project's sample, then pins the public host
and platform-assigned HTTP port before handing control to app.py. Existing
security keys and other user settings are preserved.
"""
from __future__ import annotations

import os
import re
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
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
    pattern = re.compile(rf"(?m)^\\s*{re.escape(key)}\\s*=.*$")
    if pattern.search(text):
        text = pattern.sub(line, text, count=1)
    else:
        text += f"\\n{line}\\n"
env_path.write_text(text, encoding="utf-8")
try:
    os.chmod(env_path, 0o600)
except OSError:
    pass

print(f"[Bot-Hosting] Starting OpenAlgo on 0.0.0.0:{server_port} ({public_url})", flush=True)
os.execv(sys.executable, [sys.executable, str(ROOT / "app.py")])
