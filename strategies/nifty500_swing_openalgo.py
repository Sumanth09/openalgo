#!/usr/bin/env python3
"""
NIFTY 500 Swing Signal Engine — OpenAlgo hosted strategy
--------------------------------------------------------
Port of the Deepnote strategy:
- NSE cash equities only; no F&O
- MOM60 / annualised 60-session volatility ranking
- EMA50 trend filter and positive MOM20
- Top five holdings, max two per industry
- Rebalance every 40 completed NSE sessions
- ₹1,00,000 strategy capital; ₹20,000 per slot
- CNC delivery product to allow overnight swing holdings

Safety:
- Always checks OpenAlgo Analyzer Mode before reading or trading.
- Order submission is OFF by default. Set NIFTY500_ENABLE_ANALYZE_ORDERS=YES
  on the OpenAlgo service only after reviewing dry-run logs.
- Even when enabled, orders are refused unless Analyzer Mode is TRUE.
- Only positions previously opened and tracked by this strategy can be sold.
- Existing/manual holdings are never adopted or sold.
- State is stored under /app/db (the Railway persistent volume).
"""

import json
import math
import os
import sys
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import requests

from dashboard_publisher import publish_snapshot

TZ = ZoneInfo("Asia/Kolkata")
HOST = os.getenv("OPENALGO_HOST", "").strip().rstrip("/")
if not HOST:
    raise RuntimeError("OPENALGO_HOST must point to this Bot-Hosting OpenAlgo instance.")
API_KEY = os.getenv("OPENALGO_API_KEY", "").strip()
STRATEGY_NAME = os.getenv("STRATEGY_NAME", "NIFTY500 Swing Signal Engine")
EXECUTE_ORDERS = os.getenv("NIFTY500_ENABLE_ANALYZE_ORDERS", "NO").strip().upper() == "YES"

CAPITAL = 100_000.0
MAX_POSITIONS = 5
MAX_PER_INDUSTRY = 2
SLOT_VALUE = CAPITAL / MAX_POSITIONS
REBALANCE_EVERY = 40
MIN_COVERAGE = 0.90
NIFTY500_URLS = [
    # NSE's archive CSV is the preferred source; the niftyindices.com endpoint
    # can return its HTML website shell to automated clients.
    "https://archives.nseindia.com/content/indices/ind_nifty500list.csv",
    "https://nsearchives.nseindia.com/content/indices/ind_nifty500list.csv",
    "https://www.niftyindices.com/Index_Constituent/ind_nifty500list.csv",
]

# Bot-Hosting strategy state; override NIFTY500_STATE_DIR if a persistent mount is configured.
STATE_DIR = Path(os.getenv("NIFTY500_STATE_DIR", "/home/container/data"))
STATE_FILE = STATE_DIR / "nifty500_swing_state.json"

SESSION = requests.Session()
SESSION.headers.update({"Accept": "application/json", "User-Agent": "NIFTY500-Swing-OpenAlgo/1.0"})


def _write_diagnostic(line):
    """Persist diagnostics even when the hosted runner does not collect child stdout."""
    candidates = [
        Path(__file__).with_suffix(".log"),
        Path("/tmp/nifty500_swing_openalgo.log"),
        Path(os.getenv("NIFTY500_STATE_DIR", "/home/container/data")) / "nifty500_swing_openalgo.log",
    ]
    for path in candidates:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")
                handle.flush()
            return str(path)
        except Exception:
            continue
    return "<no-writable-log-path>"


def log(*parts):
    line = datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S IST") + " " + " ".join(map(str, parts))
    print(line, flush=True)
    _write_diagnostic(line)


def api_post(path, payload=None, timeout=45):
    if not API_KEY:
        raise RuntimeError("OpenAlgo did not inject OPENALGO_API_KEY into this strategy process.")
    body = dict(payload or {})
    body["apikey"] = API_KEY
    response = SESSION.post(f"{HOST}/api/v1/{path.lstrip('/')}", json=body, timeout=timeout)
    response.raise_for_status()
    data = response.json()
    if data.get("status") != "success":
        raise RuntimeError(f"OpenAlgo {path} API returned an error: {data}")
    return data


def assert_analyzer_mode():
    status = api_post("analyzer", timeout=15)
    enabled = (status.get("data") or {}).get("analyze_mode")
    if enabled is not True:
        raise RuntimeError("SAFETY STOP: OpenAlgo Analyzer Mode is not TRUE. No orders will be sent.")
    log("SAFETY CHECK PASSED — Analyzer Mode is TRUE.")


def load_state():
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    if STATE_FILE.exists():
        with STATE_FILE.open("r", encoding="utf-8") as f:
            state = json.load(f)
    else:
        state = {
            "last_rebalance_session": None,
            "target_symbols": [],
            "managed_symbols": [],
            "pending_orders": {},
            "last_asof": None,
            "version": 1,
        }
    state.setdefault("last_rebalance_session", None)
    state.setdefault("target_symbols", [])
    state.setdefault("managed_symbols", [])
    state.setdefault("pending_orders", {})
    state.setdefault("last_asof", None)
    return state


def save_state(state):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, STATE_FILE)


def get_universe():
    """Fetch and validate the live NIFTY 500 constituents CSV from NSE sources."""
    import csv
    from io import StringIO

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Safari/537.36"
        ),
        "Accept": "text/csv,application/csv,text/plain,*/*;q=0.8",
        "Accept-Language": "en-IN,en;q=0.9",
        "Referer": "https://www.nseindia.com/",
        "Connection": "keep-alive",
    }
    failures = []
    response_text = None
    selected_url = None

    # NSE may set access cookies on its home page. A failed warm-up is not fatal;
    # the archive endpoint is also tried directly.
    try:
        SESSION.get("https://www.nseindia.com/", headers=headers, timeout=15)
    except Exception as exc:
        failures.append(f"NSE cookie warm-up: {exc}")

    for url in NIFTY500_URLS:
        try:
            response = SESSION.get(url, headers=headers, timeout=30)
            response.raise_for_status()
            body = response.text.lstrip("\ufeff\r\n \t")
            content_type = response.headers.get("Content-Type", "").lower()
            if body[:200].lower().startswith(("<!doctype html", "<html")) or "text/html" in content_type:
                raise RuntimeError(
                    f"server returned HTML instead of CSV (HTTP {response.status_code}, "
                    f"content-type={content_type or 'unknown'})"
                )
            if not body or "," not in body[:500]:
                raise RuntimeError("response does not look like a CSV file")
            response_text = body
            selected_url = url
            break
        except Exception as exc:
            failures.append(f"{url}: {exc}")

    if response_text is None:
        raise RuntimeError(
            "Could not download the live NIFTY 500 constituent CSV from official sources. "
            + " | ".join(failures)
        )

    reader = csv.reader(StringIO(response_text))
    try:
        raw_headers = next(reader)
    except StopIteration:
        raise RuntimeError("NIFTY 500 constituent CSV was empty.")
    header_names = [str(c).strip().lower() for c in raw_headers]
    try:
        symbol_idx = header_names.index("symbol")
        industry_idx = header_names.index("industry")
    except ValueError:
        raise RuntimeError(
            f"NIFTY 500 CSV schema unexpected from {selected_url}: {raw_headers}"
        )

    expected = len(raw_headers)
    rows = []
    for row in reader:
        if not row or not any(str(v).strip() for v in row):
            continue
        if len(row) > expected:
            overflow = len(row) - expected
            # Fold unquoted commas in Company Name back into the first field.
            row = [",".join(row[:overflow + 1])] + row[overflow + 1:]
        elif len(row) < expected:
            row += [""] * (expected - len(row))
        symbol = str(row[symbol_idx]).upper().strip()
        industry = str(row[industry_idx]).strip()
        if symbol and symbol.lower() not in {"nan", "symbol"}:
            rows.append((symbol, industry or "Unknown"))

    frame = pd.DataFrame(rows, columns=["symbol", "industry"])
    frame["symbol"] = frame["symbol"].astype(str).str.upper().str.strip()
    frame["industry"] = frame["industry"].astype(str).str.strip().replace({"": "Unknown", "nan": "Unknown"})
    frame = frame[frame["symbol"].str.match(r"^[A-Z0-9&._-]+$")]
    frame = frame.drop_duplicates("symbol").reset_index(drop=True)
    if len(frame) < 450:
        raise RuntimeError(
            f"Only {len(frame)} NIFTY 500 constituents loaded from {selected_url}; "
            "refusing to scan an incomplete universe."
        )
    log(f"NIFTY 500 constituent source: {selected_url}")
    return frame


def normalise_history(records):
    df = pd.DataFrame(records)
    required = {"timestamp", "open", "high", "low", "close", "volume"}
    if df.empty or not required.issubset(df.columns):
        return None
    # OpenAlgo broker adapters may return ISO timestamps or epoch values.
    raw = df["timestamp"]
    numeric_ts = pd.to_numeric(raw, errors="coerce")
    if numeric_ts.notna().mean() > 0.80:
        median_ts = float(numeric_ts.dropna().median())
        unit = "ms" if median_ts > 10**11 else "s"
        ts = pd.to_datetime(numeric_ts, unit=unit, utc=True, errors="coerce")
    else:
        ts = pd.to_datetime(raw, utc=True, errors="coerce")
    df["timestamp"] = ts.dt.tz_convert(TZ)
    for col in ["open", "high", "low", "close", "volume"]:
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df = df.dropna(subset=["timestamp", "close"]).sort_values("timestamp")
    df = df.drop_duplicates("timestamp", keep="last")
    df["session_date"] = df["timestamp"].dt.date
    return df if len(df) >= 65 else None


def fetch_one_history(symbol, start_date, end_date):
    try:
        result = api_post(
            "history",
            {
                "symbol": symbol,
                "exchange": "NSE",
                "interval": "D",
                "start_date": start_date,
                "end_date": end_date,
            },
            timeout=35,
        )
        frame = normalise_history(result.get("data") or [])
        return symbol, frame, None
    except Exception as exc:
        return symbol, None, str(exc)[:240]


def fetch_histories(universe):
    now = datetime.now(TZ)
    end_date = now.date()
    start_date = end_date - timedelta(days=220)
    symbols = universe["symbol"].tolist()
    frames, errors = {}, {}
    log(f"Fetching daily history for {len(symbols)} NSE stocks via OpenAlgo.")
    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = {pool.submit(fetch_one_history, s, str(start_date), str(end_date)): s for s in symbols}
        for i, future in enumerate(as_completed(futures), 1):
            sym, frame, error = future.result()
            if frame is not None:
                frames[sym] = frame
            elif error:
                errors[sym] = error
            if i % 50 == 0 or i == len(futures):
                log(f"History {i}/{len(futures)}; usable={len(frames)}; errors={len(errors)}")
    required = max(100, math.ceil(MIN_COVERAGE * len(universe)))
    if len(frames) < required:
        raise RuntimeError(f"History coverage too low ({len(frames)}/{len(universe)}; need {required}). No signals/orders.")
    return frames, errors


def rank_universe(universe, frames):
    now = datetime.now(TZ)
    latest_dates = [df["session_date"].max() for df in frames.values() if not df.empty]
    if not latest_dates:
        raise RuntimeError("No daily candles received.")
    from collections import Counter
    if now.hour < 16:
        # Choose the most common completed session, ignoring a partial candle for today.
        completed_dates = [
            d for frame in frames.values()
            for d in frame["session_date"].tolist()
            if d < now.date()
        ]
        if not completed_dates:
            raise RuntimeError("No completed-session candle available; no signals/orders.")
        asof = Counter(completed_dates).most_common(1)[0][0]
    else:
        asof = Counter(latest_dates).most_common(1)[0][0]

    max_age = 3 if now.weekday() == 0 else 1
    if (now.date() - asof).days > max_age:
        raise RuntimeError(f"Stale market data: latest completed session is {asof}; no signals/orders.")

    industry = dict(zip(universe["symbol"], universe["industry"]))
    rows = []
    for sym, raw in frames.items():
        x = raw[raw["session_date"] <= asof].copy()
        if x.empty or x["session_date"].iloc[-1] != asof:
            continue
        close = x["close"].astype(float)
        if len(close) < 61:
            continue
        mom60 = float(close.iloc[-1] / close.iloc[-61] - 1.0)
        mom20 = float(close.iloc[-1] / close.iloc[-21] - 1.0)
        vol60 = float(close.pct_change().dropna().tail(60).std() * math.sqrt(252))
        ema50 = float(close.ewm(span=50, adjust=False).mean().iloc[-1])
        last_close = float(close.iloc[-1])
        score = mom60 / vol60 if np.isfinite(vol60) and vol60 > 0 else np.nan
        if np.isfinite(score) and last_close > ema50 and mom20 > 0:
            rows.append({
                "symbol": sym,
                "industry": industry.get(sym, "Unknown"),
                "asof": str(asof),
                "close": last_close,
                "mom20_pct": mom20 * 100,
                "mom60_pct": mom60 * 100,
                "vol60_ann_pct": vol60 * 100,
                "score": score,
            })

    rankings = pd.DataFrame(rows)
    if rankings.empty:
        raise RuntimeError("No stocks passed MOM20-positive and EMA50 filters.")
    rankings = rankings.sort_values("score", ascending=False).reset_index(drop=True)

    # Require the same 90% latest-session coverage as the Deepnote version.
    fresh = sum(1 for df in frames.values() if not df.empty and (df["session_date"] == asof).any())
    if fresh < max(100, math.ceil(MIN_COVERAGE * len(universe))):
        raise RuntimeError(f"Latest-session coverage too low ({fresh}/{len(universe)}); no signals/orders.")
    return rankings, asof


def calculate_target(rankings, frames, state, asof):
    last = state.get("last_rebalance_session")
    if last is None:
        sessions_since = REBALANCE_EVERY
    else:
        anchor = next((df for df in frames.values() if not df.empty and df["session_date"].iloc[-1] == asof), None)
        if anchor is None:
            raise RuntimeError("No current anchor history for rebalance cadence.")
        sessions = sorted(set(d for d in anchor["session_date"].tolist() if d <= asof))[-100:]
        try:
            last_date = datetime.strptime(last, "%Y-%m-%d").date()
            sessions_since = sum(last_date < d <= asof for d in sessions)
        except Exception:
            sessions_since = REBALANCE_EVERY

    due = sessions_since >= REBALANCE_EVERY
    if due:
        chosen, counts = [], {}
        for row in rankings.itertuples(index=False):
            sector = str(row.industry)
            if counts.get(sector, 0) >= MAX_PER_INDUSTRY:
                continue
            chosen.append(row.symbol)
            counts[sector] = counts.get(sector, 0) + 1
            if len(chosen) == MAX_POSITIONS:
                break
        if not chosen:
            raise RuntimeError("No target portfolio could be formed.")
        state["last_rebalance_session"] = str(asof)
        state["target_symbols"] = chosen
    target = list(state.get("target_symbols") or [])
    if not target:
        raise RuntimeError("No saved target portfolio exists.")
    return target, due


def api_holdings():
    result = api_post("holdings", timeout=20)
    payload = result.get("data") or {}
    rows = payload.get("holdings", []) if isinstance(payload, dict) else []
    holdings = {}
    for row in rows:
        if str(row.get("exchange", "")).upper() != "NSE":
            continue
        if str(row.get("product", "")).upper() != "CNC":
            continue
        symbol = str(row.get("symbol", "")).upper().strip()
        qty = int(float(row.get("quantity", 0) or 0))
        if symbol and qty > 0:
            holdings[symbol] = qty
    return holdings


def api_orderbook():
    result = api_post("orderbook", timeout=20)
    payload = result.get("data") or {}
    rows = payload.get("orders", []) if isinstance(payload, dict) else []
    return rows


def api_quote(symbol):
    result = api_post("quotes", {"symbol": symbol, "exchange": "NSE"}, timeout=20)
    data = result.get("data") or {}
    if isinstance(data, dict):
        for key in ("ltp", "last_price", "close"):
            try:
                value = float(data.get(key))
                if value > 0:
                    return value
            except Exception:
                pass
        nested = data.get(symbol) or data.get(f"NSE:{symbol}")
        if isinstance(nested, dict):
            for key in ("ltp", "last_price", "close"):
                try:
                    value = float(nested.get(key))
                    if value > 0:
                        return value
                except Exception:
                    pass
    raise RuntimeError(f"No valid LTP returned for NSE:{symbol}.")


def reconcile_pending(state, order_rows):
    pending = state.get("pending_orders", {})
    by_id = {str(row.get("orderid")): row for row in order_rows if row.get("orderid")}
    managed = set(state.get("managed_symbols", []))
    changed = False
    for order_id, item in list(pending.items()):
        row = by_id.get(str(order_id))
        if not row:
            continue
        status = str(row.get("order_status", row.get("status", ""))).strip().lower()
        if status in {"complete", "completed", "filled"}:
            if item["action"] == "BUY":
                managed.add(item["symbol"])
            elif item["action"] == "SELL":
                managed.discard(item["symbol"])
            del pending[order_id]
            changed = True
            log(f"ORDER FILLED {item['action']} {item['symbol']} qty={item['quantity']} id={order_id}")
        elif status in {"rejected", "cancelled", "canceled"}:
            del pending[order_id]
            changed = True
            log(f"ORDER {status.upper()} {item['action']} {item['symbol']} id={order_id}")
    state["managed_symbols"] = sorted(managed)
    state["pending_orders"] = pending
    return changed


def submit_market_order(state, symbol, action, quantity):
    result = api_post(
        "placeorder",
        {
            "strategy": STRATEGY_NAME,
            "symbol": symbol,
            "action": action,
            "exchange": "NSE",
            "pricetype": "MARKET",
            "product": "CNC",
            "quantity": str(int(quantity)),
        },
        timeout=25,
    )
    order_id = str(result.get("orderid") or "")
    if not order_id:
        raise RuntimeError(f"OpenAlgo accepted no order ID for {action} {symbol}: {result}")
    state.setdefault("pending_orders", {})[order_id] = {
        "symbol": symbol, "action": action, "quantity": int(quantity),
        "submitted_at": datetime.now(TZ).isoformat(),
    }
    save_state(state)
    log(f"ORDER SUBMITTED {action} {symbol} qty={quantity} id={order_id} (Analyzer Mode)")
    return order_id


def execute_target(state, target):
    # Never adopt or sell manual holdings. Only symbols in managed_symbols are ours.
    holdings = api_holdings()
    pending_symbols = {
        item["symbol"] for item in state.get("pending_orders", {}).values()
    }
    managed = set(state.get("managed_symbols", []))
    target_set = set(target)

    # Process exits first.
    for symbol in sorted(managed - target_set):
        if symbol in pending_symbols:
            continue
        qty = holdings.get(symbol, 0)
        if qty <= 0:
            log(f"Managed symbol {symbol} has no CNC holding; removing stale tracking.")
            managed.discard(symbol)
            state["managed_symbols"] = sorted(managed)
            save_state(state)
            continue
        submit_market_order(state, symbol, "SELL", qty)
        pending_symbols.add(symbol)

    # Then entries. Manual holdings with the same symbol are left untouched.
    for symbol in target:
        if symbol in pending_symbols or symbol in managed:
            continue
        if symbol in holdings:
            log(f"SKIP BUY {symbol}: an existing CNC holding is not owned by this strategy.")
            continue
        if len(managed) + len([p for p in state.get("pending_orders", {}).values() if p["action"] == "BUY"]) >= MAX_POSITIONS:
            log("Position cap reached; remaining entries skipped.")
            break
        ltp = api_quote(symbol)
        quantity = int(math.floor(SLOT_VALUE / ltp))
        if quantity < 1:
            log(f"SKIP BUY {symbol}: price exceeds the ₹{SLOT_VALUE:,.0f} slot.")
            continue
        submit_market_order(state, symbol, "BUY", quantity)
        pending_symbols.add(symbol)


def main():
    if not API_KEY:
        raise RuntimeError("OPENALGO_API_KEY is missing from the hosted strategy environment.")
    assert_analyzer_mode()
    state = load_state()
    previous_target = list(state.get("target_symbols") or [])

    universe = get_universe()
    log(f"Loaded NIFTY 500 universe: {len(universe)} symbols.")
    frames, errors = fetch_histories(universe)
    rankings, asof = rank_universe(universe, frames)
    target, rebalance_due = calculate_target(rankings, frames, state, asof)
    state["last_asof"] = str(asof)
    state["target_symbols"] = target
    save_state(state)

    log(f"ASOF={asof} | eligible={len(rankings)} | usable_histories={len(frames)} | history_errors={len(errors)}")
    log(f"REBALANCE_DUE={rebalance_due} | TARGET={target}")
    log("TOP 10 RANKED:")
    for row in rankings.head(10).itertuples(index=False):
        log(f"{row.symbol} | {row.industry} | score={row.score:.6f} | MOM20={row.mom20_pct:.2f}% | MOM60={row.mom60_pct:.2f}%")

    if EXECUTE_ORDERS:
        # Re-check Analyzer Mode immediately before any order operation.
        assert_analyzer_mode()
        order_rows = api_orderbook()
        reconcile_pending(state, order_rows)
        save_state(state)
        execute_target(state, target)
    else:
        log("DRY RUN ONLY: order submission is disabled.")
        log("Order submission remains disabled by default; enable only after explicitly validating paper-mode safeguards.")
        managed = set(state.get("managed_symbols", []))
        pending = state.get("pending_orders", {})
        log(f"WOULD EXIT: {sorted(managed - set(target))}")
        log(f"WOULD CONSIDER BUY: {[s for s in target if s not in managed]}")
        log(f"PENDING ORDERS: {len(pending)}")

    log("RUN COMPLETE — no live orders are possible while Analyzer Mode is enabled; order flag is currently " + ("ON" if EXECUTE_ORDERS else "OFF"))

    # Read-only recommendation snapshot. This strategy is dry-run by default;
    # it does not maintain a paper P&L ledger or claim simulated fills.
    ranking_by_symbol = {str(row["symbol"]): row for row in rankings.to_dict("records")}
    snapshot_signals = []
    for symbol in target:
        row = ranking_by_symbol.get(symbol, {})
        snapshot_signals.append({
            "symbol": symbol, "signal": "BUY",
            "ltp": row.get("close"), "price": row.get("close"),
            "reason": "MOM60/volatility rank; above EMA50; positive MOM20; target basket",
            "score": row.get("score"), "timestamp": str(asof),
            "industry": row.get("industry"),
            "mom20_pct": row.get("mom20_pct"),
            "mom60_pct": row.get("mom60_pct"),
        })
    for symbol in sorted(set(previous_target) - set(target)):
        row = ranking_by_symbol.get(symbol, {})
        snapshot_signals.append({
            "symbol": symbol, "signal": "SELL",
            "ltp": row.get("close"), "price": row.get("close"),
            "reason": "Removed from target basket at rebalance",
            "timestamp": str(asof), "industry": row.get("industry"),
        })
    snapshot_time = datetime.now(TZ).isoformat()
    publish_snapshot({
        "strategy_id": "nifty500-swing-recommendations",
        "strategy_file": "nifty500_swing_openalgo.py",
        "strategy_name": "NIFTY 500 Swing Signal Engine",
        "broker": "Upstox via OpenAlgo", "market": "NSE",
        "mode": "recommendation-only",
        "status": "recommendation-only",
        "updated_at": snapshot_time, "last_scan_at": snapshot_time,
        "signals": snapshot_signals, "positions": [], "trades": [],
        "metrics": {
            "eligible_stocks": int(len(rankings)),
            "recommended_stocks": int(len(target)),
            "rebalance_due": bool(rebalance_due),
            "asof": str(asof),
            "history_coverage": int(len(frames)),
            "order_submission_enabled": bool(EXECUTE_ORDERS),
        },
        "errors": [{"symbol": k, "error": v} for k, v in list(errors.items())[:20]],
    })


if __name__ == "__main__":
    log("BOOT: NIFTY500 Swing Signal Engine starting.")
    log("DIAGNOSTICS: log file path candidates are script directory, /tmp, then /app/db.")
    log(f"CONFIG: host={HOST} | api_key_present={bool(API_KEY)} | order_flag={EXECUTE_ORDERS} | state_dir={STATE_DIR}")
    try:
        main()
    except BaseException as exc:
        log("FATAL STRATEGY ERROR:", repr(exc))
        tb = traceback.format_exc()
        for line in tb.rstrip().splitlines():
            log("TRACEBACK:", line)
        raise
    finally:
        log("SHUTDOWN: strategy process reached exit.")