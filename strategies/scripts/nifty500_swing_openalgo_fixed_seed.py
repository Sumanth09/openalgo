#!/usr/bin/env python3
"""NIFTY 500 Swing Signal Engine — OpenAlgo hosted, recommendation-only.
NSE cash equities; MOM60/volatility ranking, EMA50, positive MOM20;
top five, max two per industry, rebalance every 40 completed sessions.
Order submission is deliberately absent and cannot be enabled by an env var.
"""
import json, math, os, traceback, csv, time
from io import StringIO
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo
import numpy as np
import pandas as pd
import requests

TZ = ZoneInfo("Asia/Kolkata")
HOST = os.getenv("OPENALGO_HOST", "").strip().rstrip("/")
if not HOST or HOST in {"http://127.0.0.1:5000", "http://localhost:5000", "http://127.0.0.1", "http://localhost"}:
    HOST = "https://openalgo-production-885625c4.up.railway.app"
API_KEY = os.getenv("OPENALGO_API_KEY", "").strip()
STRATEGY_NAME = os.getenv("STRATEGY_NAME", "NIFTY500 Swing Signal Engine")
EXECUTE_ORDERS = False  # Hard-disabled. This script contains no order-placement code.
CAPITAL, MAX_POSITIONS, MAX_PER_INDUSTRY = 100_000.0, 5, 2
SLOT_VALUE, REBALANCE_EVERY, MIN_COVERAGE = CAPITAL / MAX_POSITIONS, 40, 0.90
NIFTY500_URLS = [
    "https://archives.nseindia.com/content/indices/ind_nifty500list.csv",
    "https://nsearchives.nseindia.com/content/indices/ind_nifty500list.csv",
    "https://www.niftyindices.com/Index_Constituent/ind_nifty500list.csv",
]
STATE_DIR = Path(os.getenv("NIFTY500_STATE_DIR", "/app/db"))
STATE_FILE = STATE_DIR / "nifty500_swing_state.json"
HISTORY_CACHE_DIR = STATE_DIR / "nifty500_swing_history_cache"
SESSION = requests.Session()
SESSION.headers.update({"Accept": "application/json", "User-Agent": "NIFTY500-Swing-OpenAlgo/1.1"})


def _write_diagnostic(line):
    for path in (Path(__file__).with_suffix(".log"), Path("/tmp/nifty500_swing_openalgo.log"), Path("/app/db/nifty500_swing_openalgo.log")):
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as f:
                f.write(line + "\n"); f.flush()
            return str(path)
        except Exception:
            pass
    return "<no-writable-log-path>"


def log(*parts):
    line = datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S IST") + " " + " ".join(map(str, parts))
    print(line, flush=True)
    _write_diagnostic(line)


def api_post(path, payload=None, timeout=45):
    if not API_KEY:
        raise RuntimeError("OPENALGO_API_KEY was not injected into this strategy process.")
    body = dict(payload or {}); body["apikey"] = API_KEY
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
        raise RuntimeError("SAFETY STOP: OpenAlgo Analyzer Mode is not TRUE. No signals will be published.")
    log("SAFETY CHECK PASSED — Analyzer Mode is TRUE.")


def load_state():
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    if STATE_FILE.exists():
        with STATE_FILE.open(encoding="utf-8") as f: state = json.load(f)
    else:
        state = {"last_rebalance_session": None, "target_symbols": [], "last_asof": None, "version": 2}
    state.setdefault("last_rebalance_session", None); state.setdefault("target_symbols", []); state.setdefault("last_asof", None)
    return state


def save_state(state):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(state, f, indent=2); f.flush(); os.fsync(f.fileno())
    os.replace(tmp, STATE_FILE)


def get_universe():
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36", "Accept": "text/csv,*/*;q=0.8", "Referer": "https://www.nseindia.com/"}
    try: SESSION.get("https://www.nseindia.com/", headers=headers, timeout=15)
    except Exception as exc: log("NSE cookie warm-up warning:", str(exc)[:160])
    failures, body, source = [], None, None
    for url in NIFTY500_URLS:
        try:
            r = SESSION.get(url, headers=headers, timeout=30); r.raise_for_status()
            candidate = r.text.lstrip("\ufeff\r\n \t")
            if candidate[:200].lower().startswith(("<!doctype html", "<html")) or "text/html" in r.headers.get("Content-Type", "").lower():
                raise RuntimeError("HTML received instead of CSV")
            if not candidate or "," not in candidate[:500]: raise RuntimeError("Response does not look like CSV")
            body, source = candidate, url; break
        except Exception as exc: failures.append(f"{url}: {exc}")
    if body is None: raise RuntimeError("Could not download NIFTY 500 CSV: " + " | ".join(failures))
    reader = csv.reader(StringIO(body))
    try: headers_row = next(reader)
    except StopIteration: raise RuntimeError("NIFTY 500 CSV is empty")
    names = [str(x).strip().lower() for x in headers_row]
    try: si, ii = names.index("symbol"), names.index("industry")
    except ValueError: raise RuntimeError(f"Unexpected NIFTY 500 CSV columns: {headers_row}")
    rows = []
    for row in reader:
        if not row or not any(str(v).strip() for v in row): continue
        if len(row) < len(headers_row): row += [""] * (len(headers_row)-len(row))
        if len(row) > len(headers_row): row = row[:len(headers_row)-1] + [",".join(row[len(headers_row)-1:])]
        sym, ind = str(row[si]).upper().strip(), str(row[ii]).strip()
        if sym and sym not in {"NAN", "SYMBOL"}: rows.append((sym, ind or "Unknown"))
    frame = pd.DataFrame(rows, columns=["symbol", "industry"])
    frame["symbol"] = frame["symbol"].astype(str).str.upper().str.strip()
    frame["industry"] = frame["industry"].astype(str).str.strip().replace({"": "Unknown", "nan": "Unknown"})
    frame = frame[frame.symbol.str.match(r"^[A-Z0-9&._-]+$")].drop_duplicates("symbol").reset_index(drop=True)
    if len(frame) < 450: raise RuntimeError(f"Only {len(frame)} constituents loaded; refusing incomplete universe")
    log(f"NIFTY 500 constituent source: {source}")
    return frame


def normalise_history(records):
    df = pd.DataFrame(records)
    required = {"timestamp", "open", "high", "low", "close", "volume"}
    if df.empty or not required.issubset(df.columns): return None
    raw = df.timestamp; numeric = pd.to_numeric(raw, errors="coerce")
    if numeric.notna().mean() > 0.80:
        unit = "ms" if float(numeric.dropna().median()) > 10**11 else "s"
        ts = pd.to_datetime(numeric, unit=unit, utc=True, errors="coerce")
    else: ts = pd.to_datetime(raw, utc=True, errors="coerce")
    df["timestamp"] = ts.dt.tz_convert(TZ)
    for col in ("open", "high", "low", "close", "volume"): df[col] = pd.to_numeric(df[col], errors="coerce")
    df = df.dropna(subset=["timestamp", "close"]).sort_values("timestamp").drop_duplicates("timestamp", keep="last")
    df["session_date"] = df.timestamp.dt.date
    return df if len(df) >= 65 else None


def _history_cache_path(symbol):
    return HISTORY_CACHE_DIR / f"{symbol.upper()}.csv"


def _read_cached_history(symbol):
    path = _history_cache_path(symbol)
    if not path.exists():
        return None
    try:
        cached = normalise_history(pd.read_csv(path))
        return cached
    except Exception as exc:
        log(f"CACHE WARNING {symbol}: could not read cache: {str(exc)[:160]}")
        return None


def _write_cached_history(symbol, frame):
    if frame is None or frame.empty:
        return
    HISTORY_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    path = _history_cache_path(symbol)
    tmp = path.with_suffix(".tmp")
    frame.to_csv(tmp, index=False)
    os.replace(tmp, path)


def fetch_one_history(symbol, start_date, end_date):
    cached = _read_cached_history(symbol)
    request_start = datetime.strptime(str(start_date), "%Y-%m-%d").date()
    if cached is not None and not cached.empty:
        # Refresh a short overlap so the cache is corrected if the latest
        # daily candle was revised or the previous run ended mid-session.
        last_day = max(cached["session_date"])
        request_start = max(start_date, last_day - timedelta(days=5))
    last_error = None
    for attempt in range(1, 4):
        try:
            result = api_post("history", {
                "symbol": symbol, "exchange": "NSE", "interval": "D",
                "start_date": str(request_start), "end_date": str(end_date)
            }, timeout=35)
            fresh = normalise_history(result.get("data") or [])
            if fresh is None:
                if cached is not None and len(cached) >= 65:
                    return symbol, cached, "Using cached history; latest refresh returned no usable candles"
                return symbol, None, "No usable daily candles (also no valid cache)"
            if cached is not None and not cached.empty:
                merged = pd.concat([cached, fresh], ignore_index=True)
                merged = merged.drop_duplicates("timestamp", keep="last").sort_values("timestamp")
                fresh = normalise_history(merged.to_dict("records"))
            _write_cached_history(symbol, fresh)
            return symbol, fresh, None
        except Exception as exc:
            last_error = str(exc)[:240]
            low = last_error.lower()
            if any(term in low for term in ("invalid token", "unauthorized", "401", "api key")):
                break
            if attempt < 3:
                # Bounded exponential retry; do not hammer a throttled API.
                delay = min(4 * (2 ** (attempt - 1)), 16)
                if any(term in low for term in ("rate limit", "too many requests", "429", "allowance")):
                    delay = min(15 * attempt, 30)
                time.sleep(delay)
    if cached is not None and len(cached) >= 65:
        return symbol, cached, f"Refresh failed; using cached history: {last_error}"
    return symbol, None, last_error or "Unknown history error"


def fetch_histories(universe):
    now = datetime.now(TZ); end_date = now.date(); start_date = end_date - timedelta(days=220)
    symbols = universe.symbol.tolist(); frames, errors = {}, {}
    HISTORY_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    log(f"Fetching daily history for {len(symbols)} NSE stocks via OpenAlgo (cached + paced sequential requests).")
    for i, sym in enumerate(symbols, 1):
        symbol, frame, error = fetch_one_history(sym, str(start_date), str(end_date))
        if frame is not None:
            frames[symbol] = frame
        if error:
            errors[symbol] = error
        if i % 25 == 0 or i == len(symbols):
            log(f"History {i}/{len(symbols)}; usable={len(frames)}; errors={len(errors)}")
            if errors:
                examples = list(errors.items())[-3:]
                log("RECENT HISTORY ISSUES:", " | ".join(f"{s}: {e[:120]}" for s, e in examples))
        # Keep below burst limits; the cache makes later retries inexpensive.
        if i < len(symbols):
            time.sleep(0.20)
        if error and any(term in error.lower() for term in ("invalid token", "unauthorized", "401", "api key")):
            log(f"STOPPING HISTORY DOWNLOAD: authentication failure on {symbol}; fix OpenAlgo/Upstox authorization before retrying.")
            break
    required = max(100, math.ceil(MIN_COVERAGE * len(universe)))
    if len(frames) < required:
        details = "; ".join(f"{s}: {e}" for s, e in list(errors.items())[:12])
        raise RuntimeError(
            f"History coverage too low ({len(frames)}/{len(universe)}; need {required}). "
            f"Failed symbols={len(errors)}. Examples: {details or 'none'}"
        )
    log(f"HISTORY CACHE: {len(frames)} usable symbols; cache_dir={HISTORY_CACHE_DIR}")
    return frames, errors


def rank_universe(universe, frames):
    now = datetime.now(TZ); today = now.date()
    if not frames: raise RuntimeError("No daily candles received")
    # Count one observation per stock: its latest eligible session, not every historical row.
    per_stock_latest = []
    for frame in frames.values():
        if frame is None or frame.empty: continue
        dates = frame.session_date
        eligible = dates[dates < today] if now.hour < 16 else dates[dates <= today]
        if not eligible.empty: per_stock_latest.append(eligible.max())
    if not per_stock_latest: raise RuntimeError("No completed-session candle available; no signals")
    asof, count = Counter(per_stock_latest).most_common(1)[0]
    log(f"SESSION DIAGNOSTIC: modal_latest_session={asof}; stocks_on_session={count}/{len(per_stock_latest)}; before_16={now.hour < 16}")
    max_age = 3 if now.weekday() == 0 else 1
    if (today - asof).days > max_age: raise RuntimeError(f"Stale market data: latest completed session is {asof}; no signals")
    industry = dict(zip(universe.symbol, universe.industry)); rows = []
    for sym, raw in frames.items():
        x = raw[raw.session_date <= asof].copy()
        if x.empty or x.session_date.iloc[-1] != asof: continue
        close = x.close.astype(float)
        if len(close) < 61: continue
        mom60 = float(close.iloc[-1] / close.iloc[-61] - 1.0)
        mom20 = float(close.iloc[-1] / close.iloc[-21] - 1.0)
        vol60 = float(close.pct_change().dropna().tail(60).std() * math.sqrt(252))
        ema50 = float(close.ewm(span=50, adjust=False).mean().iloc[-1]); last_close = float(close.iloc[-1])
        score = mom60 / vol60 if np.isfinite(vol60) and vol60 > 0 else np.nan
        if np.isfinite(score) and last_close > ema50 and mom20 > 0:
            rows.append({"symbol": sym, "industry": industry.get(sym, "Unknown"), "asof": str(asof), "close": last_close, "mom20_pct": mom20*100, "mom60_pct": mom60*100, "vol60_ann_pct": vol60*100, "score": score})
    rankings = pd.DataFrame(rows)
    if rankings.empty: raise RuntimeError("No stocks passed MOM20-positive and EMA50 filters")
    rankings = rankings.sort_values("score", ascending=False).reset_index(drop=True)
    fresh = sum(1 for df in frames.values() if not df.empty and (df.session_date == asof).any())
    required = max(100, math.ceil(MIN_COVERAGE * len(universe)))
    if fresh < required: raise RuntimeError(f"Latest-session coverage too low ({fresh}/{len(universe)}; need {required}); no signals")
    log(f"LATEST-SESSION COVERAGE={fresh}/{len(universe)}")
    return rankings, asof


def calculate_target(rankings, frames, state, asof):
    last = state.get("last_rebalance_session")
    if last is None: sessions_since = REBALANCE_EVERY
    else:
        anchor = next((df for df in frames.values() if not df.empty and (df.session_date == asof).any()), None)
        if anchor is None: raise RuntimeError("No current anchor history for rebalance cadence")
        sessions = sorted(set(d for d in anchor.session_date.tolist() if d <= asof))[-100:]
        try:
            last_date = datetime.strptime(last, "%Y-%m-%d").date()
            sessions_since = sum(last_date < d <= asof for d in sessions)
        except Exception: sessions_since = REBALANCE_EVERY
    due = sessions_since >= REBALANCE_EVERY
    if due:
        chosen, counts = [], {}
        for row in rankings.itertuples(index=False):
            sector = str(row.industry)
            if counts.get(sector, 0) >= MAX_PER_INDUSTRY: continue
            chosen.append(row.symbol); counts[sector] = counts.get(sector, 0) + 1
            if len(chosen) == MAX_POSITIONS: break
        if not chosen: raise RuntimeError("No target portfolio could be formed")
        state["last_rebalance_session"] = str(asof); state["target_symbols"] = chosen
    target = list(state.get("target_symbols") or [])
    if not target: raise RuntimeError("No saved target portfolio exists")
    return target, due


def main():
    if not API_KEY: raise RuntimeError("OPENALGO_API_KEY is missing from hosted strategy environment")
    assert_analyzer_mode()
    state = load_state(); universe = get_universe()
    log(f"Loaded NIFTY 500 universe: {len(universe)} symbols")
    frames, errors = fetch_histories(universe)
    rankings, asof = rank_universe(universe, frames)
    target, due = calculate_target(rankings, frames, state, asof)
    state["last_asof"] = str(asof); state["target_symbols"] = target; save_state(state)
    log(f"ASOF={asof} | eligible={len(rankings)} | usable_histories={len(frames)} | history_errors={len(errors)}")
    log(f"REBALANCE_DUE={due} | TARGET={target}")
    log("TOP 10 RANKED:")
    for row in rankings.head(10).itertuples(index=False):
        log(f"{row.symbol} | {row.industry} | score={row.score:.6f} | MOM20={row.mom20_pct:.2f}% | MOM60={row.mom60_pct:.2f}%")
    log("DRY RUN ONLY: order submission is hard-disabled in this script.")
    log(f"WOULD CONSIDER BUY: {target}")
    log("RUN COMPLETE — no orders were submitted")


if __name__ == "__main__":
    log("BOOT: NIFTY500 Swing Signal Engine starting")
    log(f"CONFIG: host={HOST} | api_key_present={bool(API_KEY)} | order_flag={EXECUTE_ORDERS} | state_dir={STATE_DIR}")
    try: main()
    except BaseException as exc:
        log("FATAL STRATEGY ERROR:", repr(exc))
        for line in traceback.format_exc().rstrip().splitlines(): log("TRACEBACK:", line)
        raise
    finally: log("SHUTDOWN: strategy process reached exit")