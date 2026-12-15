from __future__ import annotations

import json
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

ROOT = Path(__file__).resolve().parent
DATA_DIR = Path(os.getenv("DASHBOARD_DATA_DIR", "/data"))
if not DATA_DIR.exists():
    DATA_DIR = Path(tempfile.gettempdir()) / "strategy-dashboard"
DATA_DIR.mkdir(parents=True, exist_ok=True)
STORE = DATA_DIR / "strategies.json"
API_TOKEN = os.getenv("DASHBOARD_API_TOKEN", "")

app = FastAPI(title="Trading Strategy Dashboard", version="1.0.0")


class Snapshot(BaseModel):
    strategy_id: str
    strategy_name: str
    broker: str = "Unknown"
    market: str = "NSE"
    mode: str = "paper"
    status: str = "unknown"
    updated_at: str | None = None
    last_scan_at: str | None = None
    signals: list[dict[str, Any]] = []
    positions: list[dict[str, Any]] = []
    trades: list[dict[str, Any]] = []
    metrics: dict[str, Any] = {}
    errors: list[Any] = []


def read_store() -> dict[str, Any]:
    try:
        return json.loads(STORE.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def write_store(data: dict[str, Any]) -> None:
    tmp = STORE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, default=str), encoding="utf-8")
    tmp.replace(STORE)


@app.get("/health")
def health():
    return {"ok": True, "service": "strategy-dashboard"}


@app.get("/api/strategies")
def strategies():
    data = read_store()
    return {"strategies": sorted(data.values(), key=lambda x: x.get("strategy_name", ""))}


@app.get("/api/strategies/{strategy_id}")
def strategy(strategy_id: str):
    item = read_store().get(strategy_id)
    if item is None:
        raise HTTPException(404, "Strategy has not published a snapshot yet")
    return item


@app.post("/api/strategies/{strategy_id}")
def publish(strategy_id: str, snapshot: Snapshot, authorization: str | None = Header(default=None)):
    if not API_TOKEN:
        raise HTTPException(503, "Dashboard ingest token is not configured")
    if authorization != f"Bearer {API_TOKEN}":
        raise HTTPException(401, "Invalid dashboard token")
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", strategy_id):
        raise HTTPException(400, "Invalid strategy id")
    if snapshot.strategy_id != strategy_id:
        raise HTTPException(400, "strategy_id in URL and body must match")
    payload = snapshot.model_dump()
    payload["updated_at"] = payload.get("updated_at") or datetime.now(timezone.utc).isoformat()
    data = read_store()
    data[strategy_id] = payload
    write_store(data)
    return {"ok": True, "strategy_id": strategy_id, "updated_at": payload["updated_at"]}


@app.get("/")
def index():
    return FileResponse(ROOT / "static" / "index.html")


app.mount("/static", StaticFiles(directory=str(ROOT / "static")), name="static")
