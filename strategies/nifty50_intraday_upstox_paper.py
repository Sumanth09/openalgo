#!/usr/bin/env python3
"""
NIFTY 50 Intraday Multi-Signal strategy using Upstox market data.
PAPER-ONLY: no real orders are placed. Upstox is used for market data only.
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
from pathlib import Path

import pandas as pd
import requests

from dashboard_publisher import publish_snapshot

# --- Credentials ---
ACCESS_TOKEN = os.getenv("UPSTOX_ACCESS_TOKEN", "").strip()
if not ACCESS_TOKEN:
    raise RuntimeError("UPSTOX_ACCESS_TOKEN is missing; configure a current Upstox access token in Bot-Hosting.")

# --- IST Timezone ---
IST = timezone(timedelta(hours=5, minutes=30))

# --- Strategy Configuration (edit these directly) ---
STRATEGY_NAME      = "NIFTY 50 Intraday Multi-Signal - Upstox Paper"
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
print("@@STRATEGY_SCHEMA " + json.dumps({"outputs": [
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
log = logging.getLogger("nifty50_upstox_paper")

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

# --- Upstox API helpers ---
BASE_URL = "https://api.upstox.com"
HEADERS = {
    "Authorization": f"Bearer {ACCESS_TOKEN}",
    "Accept": "application/json",
    "Content-Type": "application/json",
}
INSTRUMENT_MASTER_URL = "https://assets.upstox.com/market-quote/instruments/exchange/NSE.json.gz"

def now_ist():
    return datetime.now(IST)

def api_get(url, params=None):
    rate_limited()
    try:
        response = requests.get(url, headers=HEADERS, params=params, timeout=20)
        if response.status_code == 401:
            log.error("Upstox access token is invalid or expired. Refresh today's token and update UPSTOX_ACCESS_TOKEN.")
            return None
        response.raise_for_status()
        return response.json()
    except Exception as exc:
        log.error("Upstox GET %s failed: %s", url, exc)
        return None

# --- Instrument master: resolve trading symbols to stable Upstox instrument keys ---
_INSTRUMENTS: dict[str, str] = {}

def load_instrument_master():
    global _INSTRUMENTS
    try:
        response = requests.get(INSTRUMENT_MASTER_URL, timeout=30)
        response.raise_for_status()
        raw = response.content
        if raw[:2] == bytes([0x1f, 0x8b]):
            import gzip
            raw = gzip.decompress(raw)
        rows = json.loads(raw.decode("utf-8"))
        for row in rows:
            if (row.get("segment") == "NSE_EQ"
                    and row.get("instrument_type") == "EQ"
                    and row.get("exchange") == "NSE"):
                symbol = str(row.get("trading_symbol", "")).upper()
                key = row.get("instrument_key")
                if symbol and key:
                    _INSTRUMENTS[symbol] = key
        log.info("Upstox NSE equity instrument master loaded: %d symbols", len(_INSTRUMENTS))
    except Exception:
        log.exception("Could not load Upstox NSE instrument master")

def resolve_instrument_key(symbol: str) -> str | None:
    return _INSTRUMENTS.get(symbol.upper())

# --- Market data: Upstox V3 ---
def fetch_ltp(instrument_keys: list[str]) -> dict[str, float]:
    if not instrument_keys:
        return {}
    payload = api_get(
        f"{BASE_URL}/v3/market-quote/quotes",
        params={"instrument_key": ",".join(instrument_keys)},
    )
    if not payload or payload.get("status") != "success":
        return {}
    result = {}
    for item in (payload.get("data") or {}).values():
        key = item.get("instrument_token")
        price = item.get("last_price")
        if key and price is not None:
            result[str(key)] = float(price)
    return result

def fetch_bars(instrument_key: str, symbol: str) -> pd.DataFrame | None:
    """Fetch recent 5-minute NSE equity candles using Upstox Historical Candle V3."""
    end = now_ist().date()
    start = end - timedelta(days=7)
    from urllib.parse import quote
    encoded_key = quote(instrument_key, safe="")
    url = (
        f"{BASE_URL}/v3/historical-candle/{encoded_key}/minutes/5/"
        f"{end.strftime('%Y-%m-%d')}/{start.strftime('%Y-%m-%d')}"
    )
    payload = api_get(url)
    if not payload or payload.get("status") != "success":
        return None
    candles = (payload.get("data") or {}).get("candles") or []
    if not candles:
        return None
    try:
        df = pd.DataFrame(
            candles,
            columns=["timestamp", "open", "high", "low", "close", "volume", "oi"],
        )
        df["timestamp"] = pd.to_datetime(df["timestamp"], utc=True).dt.tz_convert(IST)
        for col in ["open", "high", "low", "close", "volume"]:
            df[col] = pd.to_numeric(df[col], errors="coerce")
        df = df.dropna(subset=["open", "high", "low", "close", "volume"])
        df = df.set_index("timestamp").sort_index()
        df = df[~df.index.duplicated(keep="last")]
        if len(df) < 35:
            log.info("%s: only %d candles returned; need at least 35.", symbol, len(df))
            return None
        return df
    except Exception:
        log.exception("Could not parse Upstox candles for %s", symbol)
        return None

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

# --- Persistent paper ledger ---
STATE_DIR = Path(os.getenv("NIFTY50_STATE_DIR", str(Path(__file__).resolve().parents[1] / "data")))
STATE_FILE = STATE_DIR / "nifty50_intraday_paper_state.json"


class PaperLedger:
    def __init__(self):
        self.cash = STARTING_CAPITAL
        self.equity_peak = STARTING_CAPITAL
        self.realized_pnl = 0.0
        self.day_start_eq = STARTING_CAPITAL
        self.positions: dict[str, dict] = {}
        self.trade_log: list[dict] = []
        self.bars_held: dict[str, int] = {}
        # A symbol stopped out today is blocked from re-entry until the next
        # NSE session. This prevents repeated same-signal stop/re-entry loops.
        self.stop_loss_blocked_symbols: set[str] = set()
        self.session_date = now_ist().date().isoformat()
        self.load()

    def load(self):
        """Restore the paper book after a host restart; never read broker holdings."""
        try:
            if not STATE_FILE.is_file():
                return
            saved = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            self.cash = float(saved.get("cash", STARTING_CAPITAL))
            self.equity_peak = float(saved.get("equity_peak", self.cash))
            self.realized_pnl = float(saved.get("realized_pnl", 0.0))
            self.positions = {
                str(symbol): dict(position)
                for symbol, position in (saved.get("positions") or {}).items()
                if isinstance(position, dict)
            }
            self.trade_log = list(saved.get("trade_log") or [])[-1000:]
            self.bars_held = {
                str(symbol): int(value)
                for symbol, value in (saved.get("bars_held") or {}).items()
            }
            saved_date = str(saved.get("session_date") or "")
            if saved_date == self.session_date:
                self.day_start_eq = float(saved.get("day_start_eq", self.cash))
                self.stop_loss_blocked_symbols = {
                    str(symbol).upper()
                    for symbol in (saved.get("stop_loss_blocked_symbols") or [])
                }
            else:
                # Stop-loss blocks are session-scoped; clear them on a new day.
                self.stop_loss_blocked_symbols = set()
                # New trading day: preserve cash/positions/history but reset the
                # daily-loss baseline to the restored book's entry-marked equity.
                self.day_start_eq = self.cash + sum(
                    float(position.get("entry", 0)) * int(position.get("qty", 0))
                    for position in self.positions.values()
                )
            log.info(
                "Restored paper ledger: cash=%.2f positions=%d completed_trades=%d",
                self.cash, len(self.positions), len(self.trade_log),
            )
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            log.exception("Could not restore paper ledger; starting with a clean paper book.")

    def save(self):
        """Atomically persist paper-only state; no broker order or account data."""
        try:
            STATE_DIR.mkdir(parents=True, exist_ok=True)
            temporary = STATE_FILE.with_name(f".{STATE_FILE.name}.{os.getpid()}.tmp")
            payload = {
                "session_date": self.session_date,
                "cash": self.cash,
                "equity_peak": self.equity_peak,
                "realized_pnl": self.realized_pnl,
                "day_start_eq": self.day_start_eq,
                "positions": self.positions,
                "trade_log": self.trade_log[-1000:],
                "bars_held": self.bars_held,
                "stop_loss_blocked_symbols": sorted(self.stop_loss_blocked_symbols),
            }
            with temporary.open("w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, STATE_FILE)
        except (OSError, TypeError, ValueError):
            log.exception("Could not persist paper ledger.")


    def equity(self, ltps: dict[str, float]) -> float:
        unrealized = sum(
            (ltps.get(p["instrument_key"], p["entry"]) - p["entry"]) * p["qty"]
            for p in self.positions.values()
        )
        return self.cash + unrealized

    def can_trade(self, ltps: dict[str, float]) -> bool:
        eq = self.equity(ltps)
        if eq < STARTING_CAPITAL * (1 - MAX_DRAWDOWN_PCT / 100):
            log.warning("Max drawdown hit — no new trades")
            return False
        day_pnl = eq - self.day_start_eq
        if day_pnl <= -STARTING_CAPITAL * MAX_DAILY_LOSS_PCT / 100:
            log.warning("Daily loss limit hit — no new trades")
            return False
        if len(self.positions) >= MAX_OPEN_POSITIONS:
            return False
        deployed = sum(p["entry"] * p["qty"] for p in self.positions.values())
        if deployed >= STARTING_CAPITAL * MAX_CAPITAL_PCT / 100:
            return False
        return True

    def open_position(self, symbol: str, instrument_key: str, sig: dict):
        symbol = symbol.upper()
        if symbol in self.stop_loss_blocked_symbols:
            log.info("%s: re-entry blocked for the rest of today's session after STOP_LOSS.", symbol)
            return
        if symbol in self.positions:
            log.warning("%s: duplicate paper entry rejected; position is already open.", symbol)
            return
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
            "instrument_key": instrument_key,
            "entry":    round(price, 2),
            "qty":      qty,
            "stop":     sig["stop"],
            "target":   sig["target"],
            "strategy": sig["strategy"],
            "score":    sig["score"],
            "bars":     0,
        }
        self.bars_held[symbol] = 0
        self.save()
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
        if reason == "STOP_LOSS":
            self.stop_loss_blocked_symbols.add(symbol.upper())
            log.warning(
                "%s: STOP_LOSS recorded; further entries in this symbol are blocked until next session.",
                symbol,
            )
        self.save()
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

    print("@@STRATEGY_OUTPUT " + json.dumps({"status": "running"}))

    load_instrument_master()

    # Resolve all Upstox instrument keys upfront
    sym_to_id: dict[str, str] = {}
    for sym in SYMBOLS:
        sid = resolve_instrument_key(sym)
        if sid:
            sym_to_id[sym] = sid
        else:
            log.warning(f"Could not resolve Upstox instrument key for {sym} — skipping")
    if not sym_to_id:
        log.error("No symbols resolved. Check Upstox NSE instrument master and symbol names.")
        print("@@STRATEGY_OUTPUT " + json.dumps({"status": "failed"}))
        return

    ledger = PaperLedger()
    key_to_sym = {v: k for k, v in sym_to_id.items()}
    published_trade_count = 0

    while not STOP:
        now = now_ist()
        current_signals = []

        # Auto-shutdown after 15:30 IST
        if now.hour > 15 or (now.hour == 15 and now.minute >= 30):
            log.info("15:30 IST — market closed. Shutting down.")
            # Force-close all open positions at last known price
            all_keys = list(sym_to_id.values())
            ltps = fetch_ltp(all_keys)
            for sym, pos in list(ledger.positions.items()):
                ltp = ltps.get(sym_to_id[sym])
                if ltp:
                    ledger.close_position(sym, ltp, "EOD_EXIT")
            final_trades = [
                {
                    "symbol": t.get("symbol"), "side": "LONG",
                    "quantity": t.get("qty"), "entry_price": t.get("entry"),
                    "exit_price": t.get("exit"), "realized_pnl": t.get("pnl"),
                    "exit_reason": t.get("reason"), "exit_time": t.get("time"),
                }
                for t in ledger.trade_log
            ]
            ledger.save()
            publish_snapshot({
                "strategy_id": "nifty50-intraday-upstox-paper",
                "strategy_file": "nifty50_intraday_upstox_paper.py",
                "strategy_name": STRATEGY_NAME, "broker": "Upstox",
                "market": "NSE", "mode": "paper", "status": "completed",
                "updated_at": now.isoformat(), "last_scan_at": now.isoformat(),
                "signals": [], "positions": [], "trades": final_trades,
                "metrics": {
                    "cash": round(ledger.cash, 2),
                    "realized_pnl": round(ledger.realized_pnl, 2),
                    "unrealized_pnl": 0.0,
                    "day_pnl": round(ledger.cash - ledger.day_start_eq, 2),
                    "equity": round(ledger.cash, 2),
                    "total_trades": len(ledger.trade_log),
                    "starting_capital": STARTING_CAPITAL,
                },
                "errors": [],
            })
            print("@@STRATEGY_OUTPUT " + json.dumps({"status": "done"}))
            break

        # Skip outside market hours (9:15 – 15:30)
        if now.hour < 9 or (now.hour == 9 and now.minute < 15):
            log.info("Waiting for market open (9:15 IST)…")
            time.sleep(30)
            continue

        # --- Fetch LTPs for all symbols ---
        all_keys = list(sym_to_id.values())
        ltps_by_key = fetch_ltp(all_keys)
        ltps_by_sym = {key_to_sym[k]: v for k, v in ltps_by_key.items() if k in key_to_sym}

        # --- Update exits for open positions ---
        ledger.update_exits(ltps_by_sym)

        # --- Scan for new entries ---
        if ledger.can_trade(ltps_by_key):
            for sym, sid in sym_to_id.items():
                if sym in ledger.positions:
                    continue
                if sym in ledger.stop_loss_blocked_symbols:
                    continue
                df  = fetch_bars(sid, sym)
                sig = evaluate(df)
                if sig:
                    log.info(f"Signal: {sym} {sig}")
                    current_signals.append({
                        "symbol": sym, "signal": "BUY",
                        "ltp": ltps_by_sym.get(sym, sig["price"]),
                        "reason": sig["strategy"],
                        "score": sig["score"], "stop_loss": sig["stop"],
                        "target": sig["target"], "timestamp": now.isoformat(),
                    })
                    if ledger.can_trade(ltps_by_key):
                        ledger.open_position(sym, sid, sig)
                time.sleep(1.5)   # gentle throttle between symbol scans

        # --- Publish a real snapshot to the remote dashboard (telemetry only) ---
        eq = ledger.equity(ltps_by_key)
        day_pnl = eq - ledger.day_start_eq
        position_rows = []
        unrealized_pnl = 0.0
        for symbol, pos in ledger.positions.items():
            ltp = ltps_by_sym.get(symbol, pos["entry"])
            upnl = (ltp - pos["entry"]) * pos["qty"]
            unrealized_pnl += upnl
            position_rows.append({
                "symbol": symbol, "side": "LONG", "quantity": pos["qty"],
                "entry_price": pos["entry"], "ltp": round(ltp, 2),
                "stop_loss": pos["stop"], "target_price": pos["target"],
                "unrealized_pnl": round(upnl, 2),
            })
        trade_rows = [
            {
                "symbol": t.get("symbol"), "side": "LONG",
                "quantity": t.get("qty"), "entry_price": t.get("entry"),
                "exit_price": t.get("exit"), "realized_pnl": t.get("pnl"),
                "exit_reason": t.get("reason"), "exit_time": t.get("time"),
            }
            for t in ledger.trade_log
        ]
        new_sell_signals = [
            {
                "symbol": t.get("symbol"), "signal": "SELL",
                "ltp": t.get("exit"), "reason": t.get("reason"),
                "timestamp": t.get("time"),
            }
            for t in ledger.trade_log[published_trade_count:]
        ]
        snapshot_time = now_ist().isoformat()
        publish_snapshot({
            "strategy_id": "nifty50-intraday-upstox-paper",
            "strategy_file": "nifty50_intraday_upstox_paper.py",
            "strategy_name": STRATEGY_NAME, "broker": "Upstox",
            "market": "NSE", "mode": "paper", "status": "running",
            "updated_at": snapshot_time, "last_scan_at": snapshot_time,
            "signals": current_signals + new_sell_signals,
            "positions": position_rows, "trades": trade_rows,
            "metrics": {
                "cash": round(ledger.cash, 2),
                "realized_pnl": round(ledger.realized_pnl, 2),
                "unrealized_pnl": round(unrealized_pnl, 2),
                "day_pnl": round(day_pnl, 2), "equity": round(eq, 2),
                "total_trades": len(ledger.trade_log),
                "starting_capital": STARTING_CAPITAL,
            },
            "errors": [],
        })
        published_trade_count = len(ledger.trade_log)
        invested = sum(float(pos["entry"]) * int(pos["qty"]) for pos in ledger.positions.values())
        log.info(
            "PAPER SUMMARY equity=%.2f cash=%.2f invested=%.2f unrealized=%.2f realized=%.2f day_pnl=%.2f open=%d",
            eq, ledger.cash, invested, unrealized_pnl, ledger.realized_pnl, day_pnl, len(ledger.positions),
        )
        for symbol, pos in ledger.positions.items():
            ltp = ltps_by_sym.get(symbol, pos["entry"])
            upnl = (ltp - pos["entry"]) * pos["qty"]
            log.info(
                "PAPER POSITION %s qty=%d entry=%.2f ltp=%.2f stop=%.2f target=%.2f unrealized=%+.2f strategy=%s",
                symbol, pos["qty"], pos["entry"], ltp, pos["stop"], pos["target"], upnl, pos["strategy"],
            )
        ledger.save()

        # --- Existing console outputs (unchanged) ---
        print("@@STRATEGY_OUTPUT " + json.dumps({
            "cash":           round(ledger.cash, 2),
            "realized_pnl":   round(ledger.realized_pnl, 2),
            "open_positions": len(ledger.positions),
            "day_pnl":        round(day_pnl, 2),
        }))
        print("@@STRATEGY_OUTPUT " + json.dumps({
            "pnl_curve": {"x": int(now.timestamp() * 1000), "y": round(eq, 2)}
        }))
        if ledger.trade_log:
            print("@@STRATEGY_OUTPUT " + json.dumps({"trades_log": ledger.trade_log}))

        time.sleep(POLL_SECONDS)

    ledger.save()
    log.info("Strategy stopped.")
    print("@@STRATEGY_OUTPUT " + json.dumps({"status": "stopped"}))

if __name__ == "__main__":
    main()