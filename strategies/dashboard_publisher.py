"""Read-only publisher for strategy snapshots to the Bot-Hosting dashboard."""
from __future__ import annotations

import json
import os
import urllib.request
from typing import Any

DEFAULT_DASHBOARD_URL = "https://fi8.bot-hosting.cloud:26186"


def publish_snapshot(snapshot: dict[str, Any]) -> bool:
    """Best-effort telemetry only; never raises into or changes strategy execution."""
    token = os.getenv("DASHBOARD_API_TOKEN", "").strip()
    if not token:
        return False
    base_url = os.getenv("STRATEGY_DASHBOARD_URL", DEFAULT_DASHBOARD_URL).rstrip("/")
    strategy_id = str(snapshot.get("strategy_id", "")).strip()
    if not strategy_id:
        return False
    body = json.dumps(snapshot, ensure_ascii=False, default=str).encode("utf-8")
    request = urllib.request.Request(
        f"{base_url}/api/strategies/{strategy_id}",
        data=body,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            response.read(1024)
        return True
    except Exception as exc:
        print(f"[DASHBOARD] snapshot publish failed for {strategy_id}: {exc}", flush=True)
        return False
