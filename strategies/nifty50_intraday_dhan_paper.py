#!/usr/bin/env python3
"""
Kite Algo Bot -> Dhan Cloud Code Runner adaptation.
PAPER-ONLY: no real orders are placed.
All config is defined as constants below — edit them directly.
"""
from __future__ import annotations

import csv
import io
import json
import logging
import math
import os
import signal
import time
from datetime import datetime, timedelta, timezone

import pandas as pd
import requests

# --- Credentials ---
CLIENT_ID = os.getenv("DHAN_CLIENT_ID", "").strip()
ACCESS_TOKEN = os.getenv("DHAN_ACCESS_TOKEN", "").strip()
if not ACCESS_TOKEN:
    raise RuntimeError("DHAN_ACCESS_TOKEN is missing; configure it in Bot-Hosting environment variables.")

# --- IST Timezone ---
IST = timezone(timedelta(hours=5, minutes=30))

# --- Strategy Configuration (edit these directly) ---
STRATEGY_NAME      = "NIFTY 50 Intraday Multi-Signal - Dhan Paper"
STARTING_CAPITAL   = 200000.0
RISK_PER_TRADE_PCT = 0.5
MAX_DAILY_LOSS_PCT = 3.0
MAX_DRAWDOWN_PCT   = 6.0
MAX_OPEN_POSITIONS = 4
MAX_CAPITAL_PCT    = 80.0
MIN_SCORE          = 65.0
MAX_HOLDING_BARS   = 72
POLL_SECONDS       = 60
SLIPPAGE_PCT       = 0.0003   # 0.03%

# Symbols to scan
SYMBOLS = [
    "RELIANCE", "HDFCBANK", "ICICIBANK", "INFY", "TCS",
    "SBIN", "AXISBANK", "KOTAKBANK", "LT", "BHARTIARTL"
]

# --- Dashboard Schema ---
print("@@DHAN_SCHEMA " + json.dumps({"outputs": [
    {"id": "status",        "kind": "status",    "label": "Bot Status"},
    {"id": "cash",          "kind": "metric",    "label": "Available Cash",    "unit": "INR"},
    {"id": "realized_pnl",  "kind": "metric",    "label": "Realized P&L",      "unit": "INR"},
    {"id": "open_positions","kind": "metric",    "label": "Open Positions"},
    {"id": "day_pnl",       "kind": "metric",    "label": "Day P&L",           "unit": "INR"},
    {"id": "trades_log",    "kind": "table",     "label": "Trade Log",
     "columns": [
         {"key": "time",     "label": "Time"},
         {"key": "symbol",   "label": "Symbol"},
         {"key": "side",     "label": "Side"},
         {"key": "qty",      "label": "Qty"},
         {"key": "entry",    "label": "Entry"},
         {"key": "exit",     "label": "Exit"},
         {"key": "pnl",      "label": "P&L"},
         {"key": "reason",   "label": "Reason"},
     ]},
    {"id": "pnl_curve",     "kind": "series",    "label": "Equity Curve",
     "xLabel": "Time", "yLabel": "INR"},
]}))

# --- Logging ---
logging.basicConfig(level=logging.INFO, format="%(asctime)s IST | %(levelname)s | %(message)s")
log = logging.getLogger("kitebot_dhan")

STOP = False
def _stop(s, f):
    global STOP
    STOP = True
signal.signal(signal.SIGTERM, _stop)
signal.signal(signal.SIGINT,  _stop)

# --- Rate limiter ---
_LAST_CALL = {"t": 0.0}
def rate_limited(gap=1.2):
    dt = time.time() - _LAST_CALL["t"]
    if dt < gap:
        time.sleep(gap - dt)
    _LAST_CALL["t"] = time.time()

# --- Dhan API helpers ---
BASE_URL = "https://api.dhan.co/v2"
HEADERS  = {"access-token": ACCESS_TOKEN, "Content-Type": "application/json"}

def now_ist():
    return datetime.now(IST)

def _get(path):
    rate_limited()
    try:
        r = requests.get(f"{BASE_URL}{path}", headers=HEADERS, timeout=10)
        r.raise_for_status()
        return r.json()
    except Exception as e:
        log.error(f"GET {path} failed: {e}")
        return None

def _post(path, body, gap=1.2):
    rate_limited(gap)
    try:
        r = requests.post(f"{BASE_URL}{path}", headers=HEADERS, json=body, timeout=10)
        r.raise_for_status()
        return r.json()
    except Exception as e:
        log.error(f"POST {path} failed: {e}")
        return None

# --- Scrip master (resolve security ids) ---
_SCRIP_CACHE: list[dict] = []

def load_scrip_master():
    global _SCRIP_CACHE
    try:
        r = requests.get("https://images.dhan.co/api-data/api-scrip-master.csv", timeout=20)
        r.raise_for_status()
        _SCRIP_CACHE = list(csv.DictReader(io.StringIO(r.text)))
        log.info(f"Scrip master loaded: {len(_SCRIP_CACHE)} rows")
    except Exception as e:
        log.error(f"Could not load scrip master: {e}")

def resolve_id(symbol: str, segment: str = "NSE_EQ") -> str | None:
    for row in _SCRIP_CACHE:
        if (row.get("SEM_TRADING_SYMBOL", "").upper() == symbol.upper()
                and segment in row.get("SEM_EXM_EXCH_ID", "")):
            return row.get("SEM_SMST_SECURITY_ID")
    return None

# --- Market data ---
def fetch_ltp(security_ids: list[str]) -> dict[str, float]:
    """Return {security_id: ltp} for a batch of NSE_EQ ids."""
    body = {"NSE_EQ": [int(sid) for sid in security_ids]}
    resp = _post("/marketfeed/ltp", body)
    if not resp:
        return {}
    data = resp.get("data", {}).get("NSE_EQ", {})
    return {str(k): float(v.get("last_price", 0)) for k, v in data.items()}

def fetch_bars(security_id: str, symbol: str) -> pd.DataFrame | None:
    """Fetch 5-min intraday candles for the last 5 trading days."""
    end   = now_ist().date()
    start = end - timedelta(days=7)
    body  = {
        "securityId":      security_id,
        "exchangeSegment": "NSE_EQ",
        "instrument":      "EQUITY",
        "interval":        "5",
        "fromDate":        start.strftime("%Y-%m-%d"),
        "toDate":          end.strftime("%Y-%m-%d"),
    }
    resp = _post("/charts/intraday", body)
    if not resp:
        return None
    # Check for data subscription error
    if isinstance(resp, dict):
        msg = str(resp.get("message", "") or resp.get("remarks", "")).lower()
        if any(k in msg for k in ("not subscribed", "data api", "dh-905", "not available")):
            log.error(
                "Market data unavailable: your Dhan account is not subscribed to the Data APIs. "
                "Enable it at web.dhan.co -> Profile / My Account -> DhanHQ Trading APIs "
                "(https://dhanhq.co) -> subscribe to the Data API plan, then regenerate your "
                "access token and re-run."
            )
            return None
    arrays = resp.get("data") or resp
    try:
        df = pd.DataFrame({
            "open":      arrays["open"],
            "high":      arrays["high"],
            "low":       arrays["low"],
            "close":     arrays["close"],
            "volume":    arrays["volume"],
            "timestamp": arrays["timestamp"],
        })
    except (KeyError, TypeError):
        log.warning(f"Unexpected candle response for {symbol}")
        return None
    df["timestamp"] = pd.to_datetime(df["timestamp"], unit="s", utc=True).dt.tz_convert(IST)
    df = df.set_index("timestamp").sort_index()
    df = df[~df.index.duplicated(keep="last")]
    if len(df) < 35:
        return None
    return df

# --- Technical indicators ---
def ema(s, n):
    return s.ewm(span=n, adjust=False).mean()

def rsi(s, n=14):
    d   = s.diff()
    up  = d.clip(lower=0).ewm(alpha=1/n, adjust=False).mean()
    dn  = (-d.clip(upper=0)).ewm(alpha=1/n, adjust=False).mean()
    return 100 - (100 / (1 + up / dn.replace(0, float("nan"))))

def atr(df, n=14):
    pc = df["close"].shift(1)
    tr = pd.concat([
        df["high"] - df["low"],
        (df["high"] - pc).abs(),
        (df["low"]  - pc).abs(),
    ], axis=1).max(axis=1)
    return tr.ewm(alpha=1/n, adjust=False).mean()

def vwap(df):
    typical = (df["high"] + df["low"] + df["close"]) / 3
    day     = df.index.date
    pv      = typical * df["volume"]
    vol     = df["volume"].replace(0, float("nan"))
    return (pv.groupby(day).cumsum() / vol.groupby(day).cumsum()).ffill()

# --- Signal evaluation ---
def evaluate(df: pd.DataFrame) -> dict | None:
    if df is None or len(df) < 35:
        return None
    d = df.copy()
    d["ema9"]  = ema(d["close"], 9)
    d["ema20"] = ema(d["close"], 20)
    d["ema50"] = ema(d["close"], 50)
    d["atr"]   = atr(d)
    d["rsi2"]  = rsi(d["close"], 2)
    d["rvol"]  = d["volume"] / d["volume"].rolling(20).mean().replace(0, float("nan"))
    d["vwap"]  = vwap(d)

    cur, prev = d.iloc[-1], d.iloc[-2]
    price = float(cur["close"])
    a     = float(cur["atr"]) if pd.notna(cur["atr"]) else 0
    if not a or price <= 0:
        return None

    candidates = []
    today = d[d.index.date == d.index[-1].date()]

    # 1) ORB
    if len(today) >= 4:
        or_high = float(today.iloc[:3]["high"].max())
        rvol    = float(cur["rvol"] or 0)
        if price > or_high and rvol >= 1.5:
            candidates.append(("ORB", 68 + min(12, (rvol - 1.5) * 8), or_high, 2.0))

    # 2) VWAP pullback
    if (price > float(cur["ema50"]) and price > float(cur["vwap"])
            and float(prev["close"]) <= float(prev["vwap"])
            and price >= float(cur["ema20"])):
        candidates.append(("VWAP_PULLBACK", 70, price - 1.2 * a, 1.8))

    # 3) Gap-and-go
    if len(today) >= 4:
        prior = d[d.index.date < d.index[-1].date()]
        if len(prior):
            gap_pct = (float(today.iloc[0]["open"]) - float(prior.iloc[-1]["close"])) / float(prior.iloc[-1]["close"]) * 100
            if gap_pct >= 0.5 and float(cur["rvol"] or 0) >= 2.0 and price > float(today.iloc[:3]["high"].max()):
                candidates.append(("GAP_GO", 72 + min(8, gap_pct * 2), price - 1.5 * a, 2.0))

    # 4) EMA trend
    if (float(cur["ema9"]) > float(cur["ema20"]) > float(cur["ema50"])
            and float(prev["ema9"]) <= float(prev["ema20"])
            and price > float(cur["ema9"])):
        candidates.append(("EMA_TREND", 65, price - 1.0 * a, 1.5))

    # 5) RSI mean-reversion
    if float(cur["rsi2"]) < 10 and price > float(cur["ema50"]):
        candidates.append(("RSI_MR", 63, price - 0.8 * a, 1.2))

    if not candidates:
        return None

    best = max(candidates, key=lambda x: x[1])
    name, score, stop_price, rr = best
    if score < MIN_SCORE:
        return None

    target = price + rr * (price - stop_price)
    return {
        "strategy": name,
        "score":    round(score, 1),
        "price":    price,
        "stop":     round(stop_price, 2),
        "target":   round(target, 2),
        "atr":      round(a, 2),
    }

# --- Paper ledger (in-memory, stateless per run) ---
class PaperLedger:
    def __init__(self):
        self.cash          = STARTING_CAPITAL
        self.equity_peak   = STARTING_CAPITAL
        self.realized_pnl  = 0.0
        self.day_start_eq  = STARTING_CAPITAL
        self.positions: dict[str, dict] = {}   # symbol -> position dict
        self.trade_log: list[dict] = []
        self.bars_held: dict[str, int] = {}

    def equity(self, ltps: dict[str, float]) -> float:
        unrealized = sum(
            (ltps.get(p["security_id"], p["entry"]) - p["entry"]) * p["qty"]
            for p in self.positions.values()
        )
        return self.cash + unrealized

    def can_trade(self, ltps: dict[str, float]) -> bool:
        eq = self.equity(ltps)
        if eq < STARTING_CAPITAL * (1 - MAX_DRAWDOWN_PCT / 100):
            log.warning("Max drawdown hit — no new trades")
            return False
        day_pnl = eq - self.day_start_eq
        if day_pnl < -STARTING_CAPITAL * MAX_DAILY_LOSS_PCT / 100:
            log.warning("Daily loss limit hit — no new trades")
            return False
        if len(self.positions) >= MAX_OPEN_POSITIONS:
            return False
        deployed = sum(p["entry"] * p["qty"] for p in self.positions.values())
        if deployed >= STARTING_CAPITAL * MAX_CAPITAL_PCT / 100:
            return False
        return True

    def open_position(self, symbol: str, security_id: str, sig: dict):
        price  = sig["price"] * (1 + SLIPPAGE_PCT)
        risk   = STARTING_CAPITAL * RISK_PER_TRADE_PCT / 100
        sl_pts = price - sig["stop"]
        if sl_pts <= 0:
            return
        qty = max(1, math.floor(risk / sl_pts))
        cost = price * qty
        if cost > self.cash:
            qty = max(1, math.floor(self.cash / price))
            cost = price * qty
        if qty < 1 or cost > self.cash:
            return
        self.cash -= cost
        self.positions[symbol] = {
            "security_id": security_id,
            "entry":    round(price, 2),
            "qty":      qty,
            "stop":     sig["stop"],
            "target":   sig["target"],
            "strategy": sig["strategy"],
            "score":    sig["score"],
            "bars":     0,
        }
        self.bars_held[symbol] = 0
        log.info(f"[PAPER BUY]  {symbol} qty={qty} @ {price:.2f}  stop={sig['stop']}  target={sig['target']}  ({sig['strategy']} score={sig['score']})")

    def close_position(self, symbol: str, ltp: float, reason: str):
        pos = self.positions.pop(symbol, None)
        if not pos:
            return
        exit_price = ltp * (1 - SLIPPAGE_PCT)
        pnl = (exit_price - pos["entry"]) * pos["qty"]
        self.cash         += pos["entry"] * pos["qty"] + pnl
        self.realized_pnl += pnl
        self.equity_peak   = max(self.equity_peak, self.cash)
        row = {
            "time":     now_ist().strftime("%H:%M:%S"),
            "symbol":   symbol,
            "side":     "BUY",
            "qty":      pos["qty"],
            "entry":    pos["entry"],
            "exit":     round(exit_price, 2),
            "pnl":      round(pnl, 2),
            "reason":   reason,
            "strategy": pos["strategy"],
            "score":    pos["score"],
        }
        self.trade_log.append(row)
        log.info(f"[PAPER SELL] {symbol} qty={pos['qty']} @ {exit_price:.2f}  pnl={pnl:+.2f}  reason={reason}")

    def update_exits(self, ltps_by_symbol: dict[str, float]):
        for sym in list(self.positions.keys()):
            pos = self.positions[sym]
            ltp = ltps_by_symbol.get(sym)
            if ltp is None:
                continue
            pos["bars"] = pos.get("bars", 0) + 1
            if ltp <= pos["stop"]:
                self.close_position(sym, ltp, "STOP_LOSS")
            elif ltp >= pos["target"]:
                self.close_position(sym, ltp, "TARGET")
            elif pos["bars"] >= MAX_HOLDING_BARS:
                self.close_position(sym, ltp, "TIME_EXIT")

# --- Main loop ---
def main():
    log.info("=" * 60)
    log.info(f"  {STRATEGY_NAME}")
    log.info(f"  Capital        : ₹{STARTING_CAPITAL:,.2f}")
    log.info(f"  Symbols        : {', '.join(SYMBOLS)}")
    log.info(f"  Risk/trade     : {RISK_PER_TRADE_PCT}%")
    log.info(f"  Max daily loss : {MAX_DAILY_LOSS_PCT}%")
    log.info(f"  Max drawdown   : {MAX_DRAWDOWN_PCT}%")
    log.info(f"  Max positions  : {MAX_OPEN_POSITIONS}")
    log.info(f"  Min score      : {MIN_SCORE}")
    log.info(f"  Poll interval  : {POLL_SECONDS}s")
    log.info("=" * 60)

    print("@@DHAN_OUTPUT " + json.dumps({"status": "running"}))

    load_scrip_master()

    # Resolve all security ids upfront
    sym_to_id: dict[str, str] = {}
    for sym in SYMBOLS:
        sid = resolve_id(sym)
        if sid:
            sym_to_id[sym] = sid
        else:
            log.warning(f"Could not resolve security id for {sym} — skipping")
    if not sym_to_id:
        log.error("No symbols resolved. Check scrip master or symbol names.")
        print("@@DHAN_OUTPUT " + json.dumps({"status": "failed"}))
        return

    ledger = PaperLedger()
    id_to_sym = {v: k for k, v in sym_to_id.items()}

    while not STOP:
        now = now_ist()

        # Auto-shutdown after 15:30 IST
        if now.hour > 15 or (now.hour == 15 and now.minute >= 30):
            log.info("15:30 IST — market closed. Shutting down.")
            # Force-close all open positions at last known price
            all_ids = list(sym_to_id.values())
            ltps = fetch_ltp(all_ids)
            for sym, pos in list(ledger.positions.items()):
                ltp = ltps.get(sym_to_id[sym])
                if ltp:
                    ledger.close_position(sym, ltp, "EOD_EXIT")
            print("@@DHAN_OUTPUT " + json.dumps({"status": "done"}))
            break

        # Skip outside market hours (9:15 – 15:30)
        if now.hour < 9 or (now.hour == 9 and now.minute < 15):
            log.info("Waiting for market open (9:15 IST)…")
            time.sleep(30)
            continue

        # --- Fetch LTPs for all symbols ---
        all_ids = list(sym_to_id.values())
        ltps_by_id  = fetch_ltp(all_ids)
        ltps_by_sym = {id_to_sym[k]: v for k, v in ltps_by_id.items() if k in id_to_sym}

        # --- Update exits for open positions ---
        ledger.update_exits(ltps_by_sym)

        # --- Scan for new entries ---
        if ledger.can_trade(ltps_by_id):
            for sym, sid in sym_to_id.items():
                if sym in ledger.positions:
                    continue
                df  = fetch_bars(sid, sym)
                sig = evaluate(df)
                if sig:
                    log.info(f"Signal: {sym} {sig}")
                    if ledger.can_trade(ltps_by_id):
                        ledger.open_position(sym, sid, sig)
                time.sleep(1.5)   # gentle throttle between symbol scans

        # --- Dashboard outputs ---
        eq      = ledger.equity(ltps_by_id)
        day_pnl = eq - ledger.day_start_eq
        print("@@DHAN_OUTPUT " + json.dumps({
            "cash":           round(ledger.cash, 2),
            "realized_pnl":   round(ledger.realized_pnl, 2),
            "open_positions": len(ledger.positions),
            "day_pnl":        round(day_pnl, 2),
        }))
        print("@@DHAN_OUTPUT " + json.dumps({
            "pnl_curve": {"x": int(now.timestamp() * 1000), "y": round(eq, 2)}
        }))
        if ledger.trade_log:
            print("@@DHAN_OUTPUT " + json.dumps({"trades_log": ledger.trade_log}))

        time.sleep(POLL_SECONDS)

    log.info("Strategy stopped.")
    print("@@DHAN_OUTPUT " + json.dumps({"status": "stopped"}))

if __name__ == "__main__":
    main()