"""Atomic, local, read-only strategy telemetry publisher for OpenAlgo."""
from __future__ import annotations
import json, os, re
from pathlib import Path
from typing import Any

def telemetry_dir() -> Path:
    configured = os.getenv("OPENALGO_STRATEGY_TELEMETRY_DIR", "").strip()
    if configured:
        return Path(configured).expanduser()
    return Path(__file__).resolve().parents[1] / "data" / "strategy_telemetry"

def publish_snapshot(snapshot: dict[str, Any]) -> bool:
    """Atomically publish telemetry; failures never affect strategy execution."""
    try:
        strategy_id = str(snapshot.get("strategy_id", "")).strip()
        if not strategy_id or not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", strategy_id):
            return False
        directory = telemetry_dir()
        directory.mkdir(parents=True, exist_ok=True)
        destination = directory / f"{strategy_id}.json"
        temporary = directory / f".{strategy_id}.{os.getpid()}.tmp"
        payload = dict(snapshot)
        payload.setdefault("strategy_id", strategy_id)
        payload.setdefault("updated_at", "")
        with temporary.open("w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, default=str)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, destination)
        return True
    except Exception as exc:
        print(f"[DASHBOARD] local snapshot publish failed: {exc}", flush=True)
        return False
