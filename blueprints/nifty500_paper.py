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
from services.history_service import get_history
from services.nifty500_paper_engine import MAX_POSITIONS, run_backtest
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
    api_key: str
    start: str
    end: str
    capital: float
    cost_bps: float
    strategy: str = "nifty500_swing"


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


def _history_cache_path(symbol: str, start: str, end: str) -> Path:
    key = hashlib.sha256(f"{symbol}|{start}|{end}".encode()).hexdigest()
    return Path(os.getenv("NIFTY500_PAPER_DIR", "/app/db/nifty500_paper")) / "history_cache" / f"{key}.csv"


def _load_cached_history(symbol: str, start: str, end: str) -> pd.DataFrame | None:
    path = _history_cache_path(symbol, start, end)
    try:
        if not path.is_file():
            return None
        frame = pd.read_csv(path)
        if {"timestamp", "open", "close"}.issubset(frame.columns) and len(frame) >= 61:
            return frame
    except (OSError, ValueError, pd.errors.ParserError):
        pass
    return None


def _save_cached_history(symbol: str, start: str, end: str, frame: pd.DataFrame) -> None:
    path = _history_cache_path(symbol, start, end)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    frame.to_csv(tmp, index=False)
    os.replace(tmp, path)


def _fetch_history(api_key: str, symbol: str, start: str, end: str) -> tuple[str, pd.DataFrame | None]:
    """Fetch history through OpenAlgo's in-process service, avoiding a public-URL round trip."""
    success, payload, status_code = get_history(
        symbol=symbol,
        exchange="NSE",
        interval="D",
        start_date=start,
        end_date=end,
        api_key=api_key,
        source="api",
        background=True,
    )
    if not success or not isinstance(payload, dict) or payload.get("status") != "success":
        detail = payload.get("message") or payload.get("error") if isinstance(payload, dict) else str(payload)
        raise RuntimeError(
            f"{symbol}: OpenAlgo history service returned HTTP {status_code}: "
            f"{str(detail or 'unknown response')[:240]}"
        )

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



KITEBOT_SYMBOLS = (
    "ADANIENT", "ADANIPORTS", "APOLLOHOSP", "ASIANPAINT", "AXISBANK",
    "BAJAJ-AUTO", "BAJAJFINSV", "BAJFINANCE", "BEL", "BHARTIARTL",
    "BSE", "CIPLA", "COALINDIA", "DRREDDY", "EICHERMOT",
    "ETERNAL", "GRASIM", "HCLTECH", "HDFCBANK", "HDFCLIFE",
    "HINDALCO", "HINDUNILVR", "ICICIBANK", "INDIGO", "INFY",
    "ITC", "JIOFIN", "JSWSTEEL", "KOTAKBANK", "LT",
    "M&M", "MARUTI", "MAXHEALTH", "NESTLEIND", "NTPC",
    "ONGC", "POWERGRID", "RELIANCE", "SBILIFE", "SBIN",
    "SHRIRAMFIN", "SUNPHARMA", "TATACONSUM", "TATASTEEL", "TCS",
    "TECHM", "TITAN", "TMCV", "TRENT", "ULTRACEMCO",
)


def _kitebot_cache_path(symbol: str, start: str, end: str) -> Path:
    key = hashlib.sha256(f"5m-v2|{symbol}|{start}|{end}".encode()).hexdigest()
    return Path(os.getenv("NIFTY500_PAPER_DIR", "/app/db/nifty500_paper")) / "kitebot_5m_cache" / f"{key}.csv"


def _fetch_kitebot_history(api_key: str, symbol: str, start: str, end: str) -> pd.DataFrame | None:
    """Fetch 5-minute OHLCV candles from the connected broker through OpenAlgo."""
    success, payload, status_code = get_history(
        symbol=symbol, exchange="NSE", interval="5m",
        start_date=start, end_date=end, api_key=api_key,
        source="api", background=True,
    )
    if not success or not isinstance(payload, dict) or payload.get("status") != "success":
        detail = payload.get("message") or payload.get("error") if isinstance(payload, dict) else str(payload)
        raise RuntimeError(f"{symbol}: 5-minute history HTTP {status_code}: {str(detail or 'unknown response')[:220]}")
    rows = payload.get("data") or []
    if isinstance(rows, dict):
        rows = rows.get("candles", rows.get("data", rows))
    if isinstance(rows, list) and rows and isinstance(rows[0], (list, tuple)):
        frame = pd.DataFrame(rows)
        if frame.shape[1] >= 6:
            frame = frame.rename(columns={0: "timestamp", 1: "open", 2: "high", 3: "low", 4: "close", 5: "volume"})
    elif isinstance(rows, dict):
        frame = pd.DataFrame(rows)
    else:
        frame = pd.DataFrame(rows)
    if frame.empty:
        return None
    frame.columns = [str(col).strip().lower() for col in frame.columns]
    aliases = {
        "timestamp": ("timestamp", "datetime", "date", "time", "ts", "time_stamp"),
        "open": ("open", "o"), "high": ("high", "h"),
        "low": ("low", "l"), "close": ("close", "c", "ltp"),
        "volume": ("volume", "v", "vol"),
    }
    rename = {}
    for target, candidates in aliases.items():
        if target not in frame.columns:
            match = next((name for name in candidates if name in frame.columns), None)
            if match:
                rename[match] = target
    if rename:
        frame = frame.rename(columns=rename)
    required = {"timestamp", "open", "high", "low", "close", "volume"}
    if not required.issubset(frame.columns):
        raise ValueError(f"{symbol}: 5-minute history missing OHLCV columns; received {list(frame.columns)[:12]}")
    frame = frame[list(required)].copy()
    # OpenAlgo's history service normalizes broker timestamps to Unix seconds
    # before returning record dictionaries. pandas otherwise interprets numeric    # values as nanoseconds since 1970, leaving every candle outside the test range.
    raw_ts = frame["timestamp"]
    numeric_ts = pd.to_numeric(raw_ts, errors="coerce")
    numeric_mask = numeric_ts.notna()
    parsed_time = pd.to_datetime(raw_ts.where(~numeric_mask), errors="coerce", utc=True)
    if numeric_mask.any():
        magnitude = float(numeric_ts[numeric_mask].abs().median())
        unit = "ms" if magnitude >= 1e12 else "s"
        parsed_numeric = pd.to_datetime(numeric_ts[numeric_mask], unit=unit, errors="coerce", utc=True)
        parsed_time.loc[numeric_mask] = parsed_numeric
    parsed_time = parsed_time.dt.tz_convert("Asia/Kolkata")
    frame["timestamp"] = parsed_time
    for col in ("open", "high", "low", "close", "volume"):
        frame[col] = pd.to_numeric(frame[col], errors="coerce")
    frame = frame.dropna(subset=["timestamp", "open", "high", "low", "close", "volume"])
    if frame.empty:
        return None
    frame = frame.set_index("timestamp").sort_index()
    frame = frame[~frame.index.duplicated(keep="last")]
    # Reject stale or misparsed timestamps outside the requested IST window.
    start_ts = pd.Timestamp(start).tz_localize("Asia/Kolkata")
    end_ts = (pd.Timestamp(end) + pd.Timedelta(days=1)).tz_localize("Asia/Kolkata")
    frame = frame[(frame.index >= start_ts) & (frame.index < end_ts)]
    return frame


def _run_kitebot_backtest(config: BacktestRequest) -> dict[str, Any]:
    from services.kitebot_paper_backtest_engine import SYMBOLS, run_backtest as run_kitebot_backtest

    warmup = (date.fromisoformat(config.start) - timedelta(days=7)).isoformat()
    frames: dict[str, pd.DataFrame] = {}
    errors: list[str] = []
    cache_root = Path(os.getenv("NIFTY500_PAPER_DIR", "/app/db/nifty500_paper")) / "kitebot_5m_cache"
    cache_root.mkdir(parents=True, exist_ok=True)
    for index, symbol in enumerate(SYMBOLS, 1):
        path = _kitebot_cache_path(symbol, warmup, config.end)
        try:
            frame = None
            if path.is_file():
                cached = pd.read_csv(path)
                if {"timestamp", "open", "high", "low", "close", "volume"}.issubset(cached.columns):
                    cached["timestamp"] = pd.to_datetime(cached["timestamp"], errors="coerce", utc=True)
                    cached = cached.dropna(subset=["timestamp"])
                    cached["timestamp"] = cached["timestamp"].dt.tz_convert("Asia/Kolkata")
                    cached = cached.set_index("timestamp").sort_index()
                    cached = cached[~cached.index.duplicated(keep="last")]
                    cache_start = pd.Timestamp(warmup).tz_localize("Asia/Kolkata")
                    cache_end = (pd.Timestamp(config.end) + pd.Timedelta(days=1)).tz_localize("Asia/Kolkata")
                    cached = cached[(cached.index >= cache_start) & (cached.index < cache_end)]
                    frame = cached[["open", "high", "low", "close", "volume"]]
            if frame is None or frame.empty:
                frame = _fetch_kitebot_history(config.api_key, symbol, warmup, config.end)
                if frame is not None and not frame.empty:
                    saved = frame.reset_index()
                    saved.to_csv(path, index=False)
            if frame is not None and len(frame) >= 60:
                frames[symbol] = frame
            else:
                errors.append(f"{symbol}: no usable 5-minute candles")
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{symbol}: {str(exc)[:180]}")
        _write_job(config.user_id, config.job_id, {
            "id": config.job_id, "status": "running",
            "progress": int(index / len(SYMBOLS) * 80),
            "message": f"Loaded 5-minute history for {index}/{len(SYMBOLS)} symbols; usable {len(frames)}.",
            "universe_size": len(SYMBOLS), "histories_loaded": len(frames),
        })
    required = 45  # Require at least 90% of the NIFTY 50 histories.
    if len(frames) < required:
        raise RuntimeError(
            f"Insufficient 5-minute history coverage: {len(frames)}/{len(SYMBOLS)}; "
            f"at least {required} of the NIFTY 50 required. Sample issues: {' | '.join(errors[:5])}"
        )
    def report_simulation_progress(processed: int, total: int) -> None:
        # Reserve 80% for history loading and use 80–99% for actual simulation.
        simulation_pct = int((processed / max(1, total)) * 19)
        _write_job(config.user_id, config.job_id, {
            "id": config.job_id,
            "status": "running",
            "progress": min(99, 80 + simulation_pct),
            "message": f"Simulating 5-minute candles: {processed:,}/{total:,} timestamps processed.",
            "universe_size": len(SYMBOLS),
            "histories_loaded": len(frames),
            "bars_processed": processed,
            "total_bars": total,
        })

    result = run_kitebot_backtest(
        frames, config.start, config.end, config.capital, config.cost_bps,
        progress_callback=report_simulation_progress,
    )
    result["data_quality"] = {
        "universe_size": len(SYMBOLS), "histories_loaded": len(frames),
        "symbols_missing_history": errors,
        "coverage_pct": round(len(frames) / len(SYMBOLS) * 100, 2),
    }
    return result


def _run_job(config: BacktestRequest) -> None:  # noqa: C901, PLR0912
    user_id, job_id, api_key = config.user_id, config.job_id, config.api_key
    start, end, capital, cost_bps = config.start, config.end, config.capital, config.cost_bps
    try:
        if config.strategy == "kite_algo_bot":
            result = _run_kitebot_backtest(config)
            _write_job(user_id, job_id, {"id": job_id, "status": "completed",
                                         "progress": 100, "message": "Kite Algo Bot 5-minute paper backtest completed.",
                                         "result": result})
            return
        _write_job(user_id, job_id, {"id": job_id, "status": "running",
                                     "progress": 0, "message": "Loading current NIFTY 500 constituents."})
        industries = _get_universe()
        warmup = (date.fromisoformat(start) - timedelta(days=160)).isoformat()
        symbols = list(industries)
        frames, errors = {}, []
        missing = []
        for symbol in symbols:
            cached = _load_cached_history(symbol, warmup, end)
            if cached is not None:
                frames[symbol] = cached
            else:
                missing.append(symbol)
        _write_job(user_id, job_id, {"id": job_id, "status": "running",
                                     "progress": 2, "message": f"Using {len(frames)} cached histories; fetching {len(missing)} remaining symbols one at a time.",
                                     "universe_size": len(symbols), "histories_loaded": len(frames)})
        for i, symbol in enumerate(missing, 1):
            try:
                key, frame = _fetch_history(api_key, symbol, warmup, end)
                if frame is not None and len(frame) >= 61:
                    frames[key] = frame
                    _save_cached_history(key, warmup, end, frame)
                else:
                    errors.append(f"{symbol}: no usable rows")
            except (requests.RequestException, ValueError, RuntimeError, KeyError, TypeError) as exc:
                detail = str(exc)[:180]
                errors.append(f"{symbol}: {detail}")
                # Upstox rate-limit refusals apply to the account, not this
                # individual symbol. Stop immediately and retain all prior
                # successful histories in the persistent cache for resumption.
                if any(token in detail.lower() for token in ("rate limit", "allowance", "brokerbusy", "try again in")):
                    errors.append("History download paused because Upstox rate limit was reached; retry after its cooldown.")
                    break
            if i % 10 == 0 or i == len(missing):
                _write_job(user_id, job_id, {"id": job_id, "status": "running",
                                             "progress": min(85, 2 + int(83 * (len(frames) / max(1, len(symbols))))),
                                             "message": f"Fetched {i}/{len(missing)} uncached histories; usable {len(frames)}/{len(symbols)}.",
                                             "universe_size": len(symbols), "histories_loaded": len(frames)})
        # Some current NIFTY 500 constituents may not have broker history
        # (recent listings, symbol-master gaps, suspensions, or delistings).
        # Continue with a broad but realistic coverage floor and report every miss.
        required = max(100, math.ceil(0.85 * len(symbols)))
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
        strategy = str(body.get("strategy", "nifty500_swing")).strip().lower()
        if strategy not in {"nifty500_swing", "kite_algo_bot"}:
            raise ValueError("Choose a supported strategy.")
        if end <= start or (end - start).days > 3650:
            raise ValueError("Choose a valid date range of at most 10 years.")
        if not math.isfinite(capital) or capital < 1000 or capital > 100000000:
            raise ValueError("Starting capital must be between ₹1,000 and ₹10 crore.")
        if not math.isfinite(cost_bps) or cost_bps < 0 or cost_bps > 500:
            raise ValueError("Estimated cost must be between 0 and 500 bps per side.")
    except (TypeError, ValueError) as exc:
        return jsonify({"error": str(exc)}), 400
    job_id = uuid.uuid4().hex
    _write_job(user_id, job_id, {"id": job_id, "status": "queued", "progress": 0,
                                 "message": "Backtest queued."})
    config = BacktestRequest(user_id, job_id, api_key, start.isoformat(),
                             end.isoformat(), capital, cost_bps, strategy)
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


# ---------------------------------------------------------------------------
# Persistent live paper portfolio for the hosted NIFTY 500 swing strategy.
# This module reads the strategy's own recommendation log and broker quotes,
# but deliberately contains no order-placement imports or calls.
# ---------------------------------------------------------------------------
import re
from datetime import datetime, timezone

LIVE_STRATEGY_ID = os.getenv("NIFTY500_LIVE_STRATEGY_ID") or None

def _resolve_live_strategy_id(user_id: str) -> str | None:
    """Find the user's latest NIFTY500 swing strategy; uploads get a new ID."""
    from blueprints.python_strategy import snapshot_strategy_configs

    if LIVE_STRATEGY_ID:
        from blueprints.python_strategy import verify_strategy_ownership
        owned, _ = verify_strategy_ownership(LIVE_STRATEGY_ID, user_id, return_config=True)
        return LIVE_STRATEGY_ID if owned else None

    candidates = []
    for strategy_id, config in snapshot_strategy_configs():
        owner = config.get("user_id")
        if owner and owner != user_id:
            continue
        name = str(config.get("name", "")).lower().replace(" ", "")
        filename = str(config.get("file_name", "")).lower().replace("-", "").replace("_", "")
        if "nifty500" in name and ("swing" in name or "openalgo" in name):
            candidates.append(strategy_id)
        elif "nifty500" in filename and "swing" in filename:
            candidates.append(strategy_id)
    return sorted(set(candidates), reverse=True)[0] if candidates else None
LIVE_PORTFOLIO_DIR = Path(os.getenv("NIFTY500_LIVE_DIR", "/app/db/nifty500_paper/live"))
LIVE_PORTFOLIO_LOCK = threading.RLock()
LIVE_COST_BPS_PER_SIDE = 10.0


def _live_portfolio_path(user_id: str) -> Path:
    owner = hashlib.sha256(str(user_id).encode()).hexdigest()
    return LIVE_PORTFOLIO_DIR / f"{owner}.json"


def _read_live_portfolio(user_id: str) -> dict[str, Any] | None:
    path = _live_portfolio_path(user_id)
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        return payload if isinstance(payload, dict) else None
    except (OSError, ValueError):
        return None


def _write_live_portfolio(user_id: str, payload: dict[str, Any]) -> None:
    path = _live_portfolio_path(user_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, allow_nan=False), encoding="utf-8")
    os.replace(tmp, path)


def _extract_target_symbols(log_text: str) -> list[str]:
    """Return the last explicit target declaration from timestamped run logs."""
    found: list[str] = []
    for raw in log_text.splitlines():
        line = raw.strip()
        # OpenAlgo writes an IST timestamp before each script log message.
        line = re.sub(r"^\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}\s+IST\s+", "", line)
        match = re.search(r"\b(?:WOULD CONSIDER BUY:|TARGET=)\s*(.*)$", line)
        if not match:
            continue
        value = match.group(1).strip()
        list_match = re.search(r"\[([^\]]*)\]", value)
        if not list_match:
            continue
        body = list_match.group(1).strip()
        if not body:
            found = []
            continue
        symbols = re.findall(r"(?<![A-Z0-9])[A-Z0-9][A-Z0-9&_-]{0,19}(?![A-Z0-9])", body.upper())
        found = list(dict.fromkeys(symbols))[:MAX_POSITIONS]
    return found

def _latest_strategy_target(user_id: str) -> tuple[list[str], str | None, str | None]:
    from blueprints.python_strategy import LOGS_DIR, verify_strategy_ownership

    strategy_id = _resolve_live_strategy_id(user_id)
    if not strategy_id:
        return [], None, "No accessible NIFTY 500 swing strategy was found. Check the Python Strategies list."
    owned, detail = verify_strategy_ownership(strategy_id, user_id, return_config=True)
    if not owned:
        return [], None, "The configured NIFTY 500 Python strategy was not found or is not accessible."
    config = detail if isinstance(detail, dict) else {}
    strategy_name = str(config.get("name", "")).lower()
    strategy_file = str(config.get("file_name", "")).lower()
    if "nifty500" not in strategy_name.replace(" ", "") and "nifty500" not in strategy_file.replace("-", ""):
        return [], None, "The configured strategy ID does not identify the NIFTY 500 strategy."
    files = sorted(
        LOGS_DIR.glob(f"{strategy_id}_*.log"),
        key=lambda item: item.stat().st_mtime,
        reverse=True,
    )
    for log_file in files:
        try:
            content = log_file.read_text(encoding="utf-8", errors="replace")
            symbols = _extract_target_symbols(content)
            if symbols:
                signature = hashlib.sha256(content.encode("utf-8")).hexdigest()
                return symbols, signature, None
        except OSError:
            continue
    return [], None, "No explicit target list was found in the strategy's latest run logs. Run the Python strategy once and refresh."


def _live_quote_prices(api_key: str, symbols: list[str]) -> tuple[dict[str, float], str | None]:
    if not symbols:
        return {}, None
    from services.quotes_service import get_multiquotes

    ok, payload, status_code = get_multiquotes(
        [{"symbol": symbol, "exchange": "NSE"} for symbol in symbols],
        api_key=api_key,
    )
    if not ok or not isinstance(payload, dict):
        message = payload.get("message") if isinstance(payload, dict) else None
        return {}, str(message or f"Quote service failed (HTTP {status_code}).")
    prices: dict[str, float] = {}
    for row in payload.get("results", []):
        if not isinstance(row, dict):
            continue
        symbol = str(row.get("symbol", "")).upper()
        data = row.get("data") if isinstance(row.get("data"), dict) else row
        raw = data.get("ltp", data.get("last_price", data.get("lastPrice")))
        try:
            price = float(raw)
        except (TypeError, ValueError):
            continue
        if symbol and math.isfinite(price) and price > 0:
            prices[symbol] = price
    missing = [symbol for symbol in symbols if symbol not in prices]
    if missing:
        return prices, "Live price unavailable for: " + ", ".join(missing)
    return prices, None


def _live_summary(state: dict[str, Any]) -> dict[str, Any]:
    positions = state.get("positions", [])
    invested = sum(float(p["entry_price"]) * int(p["quantity"]) for p in positions)
    market_value = sum(float(p.get("last_price", p["entry_price"])) * int(p["quantity"]) for p in positions)
    rate = float(state.get("cost_bps_per_side", LIVE_COST_BPS_PER_SIDE)) / 10000.0
    unrealised = sum(
        (float(p.get("last_price", p["entry_price"])) - float(p["entry_price"])) * int(p["quantity"])
        - (float(p["entry_price"]) + float(p.get("last_price", p["entry_price"]))) * int(p["quantity"]) * rate
        for p in positions
    )
    realised = float(state.get("realised_pnl", 0.0))
    capital = float(state.get("capital", 0.0))
    total_pnl = realised + unrealised
    return {
        "capital": capital,
        "cash_balance": float(state.get("cash_balance", 0.0)),
        "invested_cost": invested,
        "market_value": market_value,
        "portfolio_value": float(state.get("cash_balance", 0.0)) + market_value,
        "realised_pnl": realised,
        "unrealised_pnl": unrealised,
        "total_pnl": total_pnl,
        "return_pct": (total_pnl / capital * 100.0) if capital > 0 else 0.0,
    }


def _apply_live_target(user_id: str, state: dict[str, Any], api_key: str) -> tuple[dict[str, Any], str | None]:
    target, signature, target_error = _latest_strategy_target(user_id)
    if target_error:
        return state, target_error
    old_target = state.get("target_symbols", [])
    if target == old_target:
        if signature:
            state["last_signal_signature"] = signature
        return state, None

    current_symbols = [str(p["symbol"]).upper() for p in state.get("positions", [])]
    quote_symbols = list(dict.fromkeys(current_symbols + target))
    prices, quote_error = _live_quote_prices(api_key, quote_symbols)
    if quote_error:
        return state, quote_error

    rate = LIVE_COST_BPS_PER_SIDE / 10000.0
    positions = {str(p["symbol"]).upper(): p for p in state.get("positions", [])}
    now = datetime.now(timezone.utc).astimezone().isoformat()

    # Exit only holdings removed from the new strategy target.
    for symbol in list(positions):
        if symbol in target:
            continue
        pos = positions[symbol]
        exit_price = prices[symbol]
        qty = int(pos["quantity"])
        entry_price = float(pos["entry_price"])
        gross = (exit_price - entry_price) * qty
        charges = (entry_price + exit_price) * qty * rate
        net = gross - charges
        state["cash_balance"] = float(state["cash_balance"]) + exit_price * qty * (1 - rate)
        state["realised_pnl"] = float(state.get("realised_pnl", 0.0)) + net
        state.setdefault("trades", []).append({
            "symbol": symbol, "side": "SELL", "quantity": qty,
            "entry_time": pos.get("entry_time"), "exit_time": now,
            "entry_price": entry_price, "exit_price": exit_price,
            "gross_pnl": gross, "estimated_charges": charges, "net_pnl": net,
        })
        del positions[symbol]

    # New holdings use one-fifth of the configured capital; existing holdings
    # retain their actual quantities and entry prices when capital is edited.
    slot_budget = float(state["capital"]) / MAX_POSITIONS
    for symbol in target:
        if symbol in positions or len(positions) >= MAX_POSITIONS:
            continue
        entry_price = prices[symbol]
        available = min(slot_budget, float(state["cash_balance"]))
        quantity = math.floor(available / (entry_price * (1 + rate)))
        if quantity < 1:
            continue
        cost = quantity * entry_price
        charges = cost * rate
        state["cash_balance"] = float(state["cash_balance"]) - cost - charges
        positions[symbol] = {
            "symbol": symbol, "industry": "NIFTY 500 strategy",
            "quantity": quantity, "entry_time": now,
            "entry_price": entry_price, "last_price": entry_price,
            "signal": "BUY",
        }
        state.setdefault("trades", []).append({
            "symbol": symbol, "side": "BUY", "quantity": quantity,
            "entry_time": now, "entry_price": entry_price,
            "estimated_entry_charges": charges,
        })

    state["positions"] = list(positions.values())
    state["target_symbols"] = target
    state["last_signal_signature"] = signature
    state["last_rebalance_at"] = now
    return state, None


def sync_scheduled_live_paper_portfolios() -> dict[str, int]:
    """Background sync for already-activated paper portfolios; never submits broker orders."""
    from blueprints.python_strategy import snapshot_strategy_configs

    synced = 0
    skipped = 0
    for strategy_id, config in snapshot_strategy_configs():
        user_id = str(config.get("user_id") or "")
        if not user_id: 
            continue
        name = str(config.get("name", "")).lower().replace(" ", "")
        filename = str(config.get("file_name", "")).lower().replace("-", "").replace("_", "")
        if not (("nifty500" in name and ("swing" in name or "openalgo" in name))
                or ("nifty500" in filename and "swing" in filename)):
            continue
        if _resolve_live_strategy_id(user_id) != strategy_id:
            continue
        api_key = get_api_key_for_tradingview(user_id)
        if not api_key:
            skipped += 1
            continue
        with LIVE_PORTFOLIO_LOCK:
            state = _read_live_portfolio(user_id)
            if not state:
                skipped += 1
                continue
            state, target_error = _apply_live_target(user_id, state, api_key)
            symbols = [str(p["symbol"]).upper() for p in state.get("positions", [])]
            prices, quote_error = _live_quote_prices(api_key, symbols)
            if not quote_error:
                for position in state.get("positions", []):
                    symbol = str(position["symbol"]).upper()
                    if symbol in prices:
                        position["last_price"] = prices[symbol]
            state["last_refresh"] = datetime.now(timezone.utc).astimezone().isoformat()
            if target_error:
                state["last_sync_warning"] = target_error
            elif quote_error:
                state["last_sync_warning"] = quote_error
            else:
                state.pop("last_sync_warning", None)
            _write_live_portfolio(user_id, state)
            synced += 1
    return {"synced": synced, "skipped": skipped}


@nifty500_paper_bp.route("/api/live", methods=["GET"])
@check_session_validity
def get_live_paper_portfolio():
    user_id = session.get("user")
    if not user_id:
        return jsonify({"error": "Session expired."}), 401
    with LIVE_PORTFOLIO_LOCK:
        state = _read_live_portfolio(user_id)
    if not state:
        target, _, target_error = _latest_strategy_target(user_id)
        return jsonify({
            "status": "not_started", "strategy_id": _resolve_live_strategy_id(user_id),
            "target_symbols": target, "message": target_error,
            "paper_only": True,
        })
    return jsonify({"status": "success", "portfolio": state,
                    "summary": _live_summary(state), "paper_only": True})


@nifty500_paper_bp.route("/api/live/activate", methods=["POST"])
@check_session_validity
def activate_live_paper_portfolio():
    user_id = session.get("user")
    api_key = get_api_key_for_tradingview(user_id) if user_id else None
    if not user_id or not api_key:
        return jsonify({"error": "An OpenAlgo API key is required for live market quotes."}), 400
    body = request.get_json(silent=True) or {}
    try:
        capital = float(body.get("capital", 100000))
        if not math.isfinite(capital) or not 1000 <= capital <= 100000000:
            raise ValueError
    except (TypeError, ValueError):
        return jsonify({"error": "Capital must be between ₹1,000 and ₹10,00,00,000."}), 400

    with LIVE_PORTFOLIO_LOCK:
        if _read_live_portfolio(user_id):
            return jsonify({"error": "Paper portfolio is already active."}), 409
        target, signature, target_error = _latest_strategy_target(user_id)
        if target_error:
            return jsonify({"error": target_error}), 409
        prices, quote_error = _live_quote_prices(api_key, target)
        if quote_error:
            return jsonify({"error": quote_error}), 502
        now = datetime.now(timezone.utc).astimezone().isoformat()
        rate = LIVE_COST_BPS_PER_SIDE / 10000.0
        cash = capital
        positions = []
        trades = []
        slot_budget = capital / MAX_POSITIONS
        for symbol in target[:MAX_POSITIONS]:
            price = prices[symbol]
            quantity = math.floor(min(slot_budget, cash) / (price * (1 + rate)))
            if quantity < 1:
                continue
            cost = quantity * price
            charges = cost * rate
            cash -= cost + charges
            positions.append({
                "symbol": symbol, "industry": "NIFTY 500 strategy",
                "quantity": quantity, "entry_time": now,
                "entry_price": price, "last_price": price, "signal": "BUY",
            })
            trades.append({
                "symbol": symbol, "side": "BUY", "quantity": quantity,
                "entry_time": now, "entry_price": price,
                "estimated_entry_charges": charges,
            })
        if not positions:
            return jsonify({"error": "No shares could be allocated at the current prices. Increase capital and retry."}), 409
        state = {
            "strategy_id": _resolve_live_strategy_id(user_id), "strategy_name": "NIFTY 500 Swing Signal Engine",
            "capital": capital, "cash_balance": cash, "positions": positions,
            "trades": trades, "realised_pnl": 0.0, "target_symbols": target,
            "last_signal_signature": signature, "created_at": now,
            "last_refresh": now, "cost_bps_per_side": LIVE_COST_BPS_PER_SIDE,
        }
        _write_live_portfolio(user_id, state)
    return jsonify({"status": "success", "portfolio": state,
                    "summary": _live_summary(state), "paper_only": True})


@nifty500_paper_bp.route("/api/live/refresh", methods=["POST"])
@check_session_validity
def refresh_live_paper_portfolio():
    user_id = session.get("user")
    api_key = get_api_key_for_tradingview(user_id) if user_id else None
    if not user_id or not api_key:
        return jsonify({"error": "An OpenAlgo API key is required for live market quotes."}), 400
    with LIVE_PORTFOLIO_LOCK:
        state = _read_live_portfolio(user_id)
        if not state:
            return jsonify({"error": "Start the paper portfolio first."}), 404
        state, target_error = _apply_live_target(user_id, state, api_key)
        symbols = [str(p["symbol"]).upper() for p in state.get("positions", [])]
        prices, quote_error = _live_quote_prices(api_key, symbols)
        if not quote_error:
            for pos in state.get("positions", []):
                if pos["symbol"] in prices:
                    pos["last_price"] = prices[pos["symbol"]]
        state["last_refresh"] = datetime.now(timezone.utc).astimezone().isoformat()
        _write_live_portfolio(user_id, state)
    error = target_error or quote_error
    return jsonify({"status": "success", "portfolio": state,
                    "summary": _live_summary(state), "warning": error,
                    "paper_only": True})


@nifty500_paper_bp.route("/api/live/capital", methods=["PUT"])
@check_session_validity
def update_live_paper_capital():
    user_id = session.get("user")
    body = request.get_json(silent=True) or {}
    try:
        capital = float(body.get("capital"))
        if not math.isfinite(capital) or not 1000 <= capital <= 100000000:
            raise ValueError
    except (TypeError, ValueError):
        return jsonify({"error": "Capital must be between ₹1,000 and ₹10,00,00,000."}), 400
    with LIVE_PORTFOLIO_LOCK:
        state = _read_live_portfolio(user_id) if user_id else None
        if not state:
            return jsonify({"error": "Paper portfolio has not been activated."}), 404
        delta = capital - float(state["capital"])
        if float(state["cash_balance"]) + delta < -0.000001:
            return jsonify({"error": "Capital cannot be reduced below the amount currently invested."}), 400
        state["cash_balance"] = float(state["cash_balance"]) + delta
        state["capital"] = capital
        state["last_capital_update"] = datetime.now(timezone.utc).astimezone().isoformat()
        _write_live_portfolio(user_id, state)
    return jsonify({"status": "success", "portfolio": state,
                    "summary": _live_summary(state), "paper_only": True})