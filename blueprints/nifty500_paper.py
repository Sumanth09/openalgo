"""Authenticated, asynchronous NIFTY 500 historical paper backtests."""
from __future__ import annotations

import csv
import hashlib
import json
import math
import os
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, timedelta
from io import StringIO
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pandas as pd
import requests
from flask import Blueprint, Response, jsonify, request, session

from database.auth_db import get_api_key_for_tradingview
from services.nifty500_paper_engine import run_backtest
from utils.session import check_session_validity

nifty500_paper_bp = Blueprint("nifty500_paper_bp", __name__, url_prefix="/nifty500-paper")
JOBS_DIR = Path(os.getenv("NIFTY500_PAPER_DIR", "/app/db/nifty500_paper")) / "backtests"
JOBS_LOCK = threading.RLock()
NSE_URLS = (
    "https://archives.nseindia.com/content/indices/ind_nifty500list.csv",
    "https://nsearchives.nseindia.com/content/indices/ind_nifty500list.csv",
    "https://www.niftyindices.com/Index_Constituent/ind_nifty500list.csv",
)
HEADERS = {
    "User-Agent": "Mozilla/5.0",
    "Accept": "text/csv,*/*;q=0.8",
    "Referer": "https://www.nseindia.com/",
}


@dataclass(frozen=True)
class BacktestRequest:
    user_id: str
    job_id: str
    host: str
    api_key: str
    start: str
    end: str
    capital: float
    cost_bps: float


def _job_path(user_id: str, job_id: str) -> Path:
    owner = hashlib.sha256(str(user_id).encode()).hexdigest()
    return JOBS_DIR / owner / f"{job_id}.json"


def _write_job(user_id: str, job_id: str, payload: dict[str, Any]) -> None:
    path = _job_path(user_id, job_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with JOBS_LOCK:
        tmp.write_text(json.dumps(payload, allow_nan=False), encoding="utf-8")
        os.replace(tmp, path)


def _read_job(user_id: str, job_id: str) -> dict[str, Any] | None:
    if not job_id.isalnum():
        return None
    path = _job_path(user_id, job_id)
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _get_universe() -> dict[str, str]:
    errors = []
    for url in NSE_URLS:
        try:
            response = requests.get(url, headers=HEADERS, timeout=20)
            response.raise_for_status()
            body = response.text.lstrip("\ufeff")
            if body.lstrip().lower().startswith("<") or "," not in body[:500]:
                raise ValueError("NSE returned non-CSV content")
            rows = list(csv.DictReader(StringIO(body)))
            result = {}
            for row in rows:
                symbol = str(row.get("Symbol", row.get("symbol", ""))).strip().upper()
                industry = str(row.get("Industry", row.get("industry", "Unknown"))).strip() or "Unknown"
                if symbol and symbol not in {"SYMBOL", "NAN"}:
                    result[symbol] = industry
            if len(result) < 450:
                raise ValueError(f"Incomplete NIFTY 500 universe ({len(result)} symbols)")
            return result
        except (requests.RequestException, ValueError, KeyError) as exc:
            errors.append(str(exc))
    raise RuntimeError("Unable to load the current NIFTY 500 constituent list: " + " | ".join(errors))


def _fetch_history(host: str, api_key: str, symbol: str, start: str, end: str) -> tuple[str, pd.DataFrame | None]:
    """Fetch and normalize broker history; tolerate documented provider field aliases."""
    response = requests.post(
        host.rstrip("/") + "/api/v1/history",
        json={"apikey": api_key, "symbol": symbol, "exchange": "NSE",
              "interval": "D", "start_date": start, "end_date": end},
        timeout=45,
    )
    if not response.ok:
        # Preserve the broker/OpenAlgo error body; HTTPError alone hides the cause.
        try:
            error_payload = response.json()
            detail = (
                error_payload.get("message") or error_payload.get("error")
                if isinstance(error_payload, dict) else str(error_payload)
            )
        except ValueError:
            detail = response.text[:240]
        raise RuntimeError(
            f"{symbol}: history API HTTP {response.status_code}: "
            f"{str(detail or response.reason)[:240]}"
        )
    try:
        payload = response.json()
    except ValueError as exc:
        raise RuntimeError(
            f"{symbol}: history API returned non-JSON content "
            f"(HTTP {response.status_code}): {response.text[:160]}"
        ) from exc
    if not isinstance(payload, dict) or payload.get("status") != "success":
        detail = (payload.get("message") or payload.get("error")) if isinstance(payload, dict) else str(payload)
        raise RuntimeError(f"{symbol}: history API did not return success: {detail or 'unknown response'}")

    rows = payload.get("data") or []
    if isinstance(rows, dict):
        rows = rows.get("candles", rows.get("data", rows))
    if isinstance(rows, dict):
        frame = pd.DataFrame(rows)
    elif isinstance(rows, list) and rows and isinstance(rows[0], (list, tuple)):
        # Upstox-style candle arrays: timestamp, open, high, low, close, volume, oi.
        frame = pd.DataFrame(rows)
        if frame.shape[1] >= 5:
            frame = frame.rename(columns={0: "timestamp", 1: "open", 4: "close"})
    else:
        frame = pd.DataFrame(rows)

    if frame.empty:
        return symbol, None

    frame.columns = [str(column).strip().lower() for column in frame.columns]
    aliases = {
        "timestamp": ("timestamp", "datetime", "date", "time", "ts", "time_stamp"),
        "open": ("open", "o"),
        "close": ("close", "c", "ltp"),
    }
    rename = {}
    for target, candidates in aliases.items():
        if target not in frame.columns:
            match = next((candidate for candidate in candidates if candidate in frame.columns), None)
            if match:
                rename[match] = target
    if rename:
        frame = frame.rename(columns=rename)

    required = {"timestamp", "open", "close"}
    if not required.issubset(frame.columns):
        raise ValueError(
            f"{symbol}: unsupported history columns {list(frame.columns)[:12]}; "
            "expected timestamp/date, open and close"
        )
    frame = frame[["timestamp", "open", "close"]].copy()
    frame["open"] = pd.to_numeric(frame["open"], errors="coerce")
    frame["close"] = pd.to_numeric(frame["close"], errors="coerce")
    frame = frame.dropna(subset=["timestamp", "open", "close"])
    if len(frame) < 61:
        raise ValueError(f"{symbol}: only {len(frame)} valid daily candles; at least 61 required")
    return symbol, frame


def _run_job(config: BacktestRequest) -> None:  # noqa: C901, PLR0912
    user_id, job_id, host, api_key = config.user_id, config.job_id, config.host, config.api_key
    start, end, capital, cost_bps = config.start, config.end, config.capital, config.cost_bps
    try:
        _write_job(user_id, job_id, {"id": job_id, "status": "running",
                                     "progress": 0, "message": "Loading current NIFTY 500 constituents."})
        industries = _get_universe()
        warmup = (date.fromisoformat(start) - timedelta(days=160)).isoformat()
        symbols = list(industries)
        frames, errors = {}, []
        _write_job(user_id, job_id, {"id": job_id, "status": "running",
                                     "progress": 2, "message": f"Fetching daily history for {len(symbols)} symbols.",
                                     "universe_size": len(symbols)})
        with ThreadPoolExecutor(max_workers=3) as pool:
            futures = {pool.submit(_fetch_history, host, api_key, symbol, warmup, end): symbol
                       for symbol in symbols}
            for i, future in enumerate(as_completed(futures), 1):
                symbol = futures[future]
                try:
                    key, frame = future.result()
                    if frame is not None and len(frame) >= 61:
                        frames[key] = frame
                    else:
                        errors.append(f"{symbol}: no usable rows")
                except (requests.RequestException, ValueError, RuntimeError, KeyError, TypeError) as exc:
                    errors.append(f"{symbol}: {str(exc)[:180]}")
                if i % 25 == 0 or i == len(futures):
                    _write_job(user_id, job_id, {"id": job_id, "status": "running",
                                                 "progress": min(85, 2 + int(83 * i / len(futures))),
                                                 "message": f"Downloaded {i}/{len(futures)} histories; usable {len(frames)}. " + (f"Example rejection: {errors[0]}" if errors and not frames else ""),
                                                 "universe_size": len(symbols), "histories_loaded": len(frames)})
        required = max(100, math.ceil(0.90 * len(symbols)))
        if len(frames) < required:
            raise RuntimeError(f"Insufficient history coverage: {len(frames)}/{len(symbols)}; at least {required} required. Sample issues: {' | '.join(errors[:5])}")
        result = run_backtest(frames, industries, start, end, capital, cost_bps)
        result["data_quality"] = {"universe_size": len(symbols), "histories_loaded": len(frames),
                                  "symbols_missing_history": errors,
                                  "coverage_pct": round(len(frames) / len(symbols) * 100, 2)}
        _write_job(user_id, job_id, {"id": job_id, "status": "completed", "progress": 100,
                                     "message": "Backtest completed.", "result": result})
    except Exception as exc:  # noqa: BLE001
        _write_job(user_id, job_id, {"id": job_id, "status": "failed", "progress": 100,
                                     "message": str(exc)[:500]})


@nifty500_paper_bp.route("/api/backtests", methods=["POST"])
@check_session_validity
def create_backtest() -> Response | tuple[Response, int]:
    user_id = session.get("user")
    api_key = get_api_key_for_tradingview(user_id) if user_id else None
    if not user_id or not api_key:
        return jsonify({"error": "An OpenAlgo API key is required. Create or check it under API Key settings."}), 400
    body = request.get_json(silent=True) or {}
    try:
        start = date.fromisoformat(str(body.get("start_date", "")))
        end = date.fromisoformat(str(body.get("end_date", "")))
        capital = float(body.get("starting_capital", 100000))
        cost_bps = float(body.get("cost_bps_per_side", 10))
        if end <= start or (end - start).days > 3650:
            raise ValueError("Choose a valid date range of at most 10 years.")
        if not math.isfinite(capital) or capital < 1000 or capital > 100000000:
            raise ValueError("Starting capital must be between ₹1,000 and ₹10 crore.")
        if not math.isfinite(cost_bps) or cost_bps < 0 or cost_bps > 500:
            raise ValueError("Estimated cost must be between 0 and 500 bps per side.")
    except (TypeError, ValueError) as exc:
        return jsonify({"error": str(exc)}), 400
    job_id = uuid.uuid4().hex
    host = request.host_url.rstrip("/")
    _write_job(user_id, job_id, {"id": job_id, "status": "queued", "progress": 0,
                                 "message": "Backtest queued."})
    config = BacktestRequest(user_id, job_id, host, api_key, start.isoformat(),
                             end.isoformat(), capital, cost_bps)
    worker = threading.Thread(target=_run_job, args=(config,), daemon=True)
    worker.start()
    return jsonify({"job_id": job_id, "status": "queued"}), 202


@nifty500_paper_bp.route("/api/backtests/<job_id>", methods=["GET"])
@check_session_validity
def get_backtest(job_id: str) -> Response | tuple[Response, int]:
    user_id = session.get("user")
    job = _read_job(user_id, job_id) if user_id else None
    if job is None:
        return jsonify({"error": "Backtest job not found."}), 404
    return jsonify(job)
