"""Five-minute, long-only paper backtest for the Kite Algo Bot OpenAlgo adaptation.

This simulator is deliberately independent of broker order APIs. Signals are
formed from completed 5-minute bars and entries occur at the next bar's open.
If a bar touches both stop and target, the stop is assumed first (conservative).
"""
from __future__ import annotations

from math import floor, isfinite
from typing import Callable, Mapping

import pandas as pd

SYMBOLS = [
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
]
MAX_POSITIONS = 4
MAX_DAILY_BUYS = 4
RISK_PER_TRADE_PCT = 0.5
MAX_DAILY_LOSS_PCT = 3.0
MAX_DRAWDOWN_PCT = 6.0
MAX_CAPITAL_DEPLOYED_PCT = 80.0
MIN_SCORE = 65.0
MAX_HOLDING_BARS = 72
SLIPPAGE_BPS_PER_SIDE = 3.0


def _indicators(frame: pd.DataFrame) -> pd.DataFrame:
    d = frame.copy().sort_index()
    d = d[["open", "high", "low", "close", "volume"]].apply(pd.to_numeric, errors="coerce").dropna()
    d = d[(d[["open", "high", "low", "close"]] > 0).all(axis=1)]
    d["ema9"] = d.close.ewm(span=9, adjust=False).mean()
    d["ema20"] = d.close.ewm(span=20, adjust=False).mean()
    d["ema50"] = d.close.ewm(span=50, adjust=False).mean()
    pc = d.close.shift(1)
    tr = pd.concat([d.high-d.low, (d.high-pc).abs(), (d.low-pc).abs()], axis=1).max(axis=1)
    d["atr"] = tr.ewm(alpha=1/14, adjust=False).mean()
    delta = d.close.diff()
    up = delta.clip(lower=0).ewm(alpha=0.5, adjust=False).mean()
    down = (-delta.clip(upper=0)).ewm(alpha=0.5, adjust=False).mean()
    d["rsi2"] = 100 - 100/(1 + up/down.replace(0, float("nan")))
    d["rvol"] = d.volume / d.volume.rolling(20).mean().replace(0, float("nan"))
    typical = (d.high + d.low + d.close) / 3
    day_key = pd.Index(d.index.date)
    pv = typical * d.volume
    vol = d.volume.replace(0, float("nan"))
    d["vwap"] = pv.groupby(day_key).cumsum() / vol.groupby(day_key).cumsum()
    return d


def _signal(d: pd.DataFrame, i: int):
    if i < 50:
        return None
    row, prev = d.iloc[i], d.iloc[i-1]
    price, atr = float(row.close), float(row.atr) if pd.notna(row.atr) else 0.0
    if not atr or not isfinite(atr) or price <= 0:
        return None
    ts = d.index[i]
    day = ts.date()
    # Find today's first bar in logarithmic time. Re-scanning every prior
    # candle here made a year-long 5-minute simulation effectively quadratic.
    day_start = int(d.index.searchsorted(ts.normalize(), side="left"))
    today_count = i - day_start + 1
    candidates = []

    if today_count >= 4:
        opening = d.iloc[day_start:day_start+3]
        or_high = float(opening.high.max())
        rvol = float(row.rvol) if pd.notna(row.rvol) else 0
        if price > or_high and rvol >= 1.5:
            candidates.append(("ORB", 68 + min(12, (rvol-1.5)*8), or_high, 2.0))

    prev_vwap = float(prev.vwap) if pd.notna(prev.vwap) else price
    cur_vwap = float(row.vwap) if pd.notna(row.vwap) else price
    if price > float(row.ema50) and price > cur_vwap and float(prev.close) <= prev_vwap and price >= float(row.ema20):
        candidates.append(("VWAP_PULLBACK", 70, price-1.2*atr, 1.8))

    if today_count >= 4:
        if day_start > 0:
            prior_close = float(d.close.iloc[day_start-1])
            day_open = float(d.open.iloc[day_start])
            gap = (day_open/prior_close-1)*100 if prior_close else 0
            rvol = float(row.rvol) if pd.notna(row.rvol) else 0
            if 1 <= gap <= 6 and price > float(d.high.iloc[day_start:day_start+3].max()) and rvol >= 2:
                candidates.append(("GAP_AND_GO", 72, day_open-atr, 2.0))

    prev_rsi = float(prev.rsi2) if pd.notna(prev.rsi2) else 50
    cur_rsi = float(row.rsi2) if pd.notna(row.rsi2) else 50
    if price > float(row.ema50) and prev_rsi < 10 and cur_rsi > prev_rsi:
        candidates.append(("MEAN_REVERSION", 66, price-1.5*atr, 1.5))

    if float(row.ema20) > float(row.ema50) and price > float(row.ema20) and float(prev.close) <= float(prev.ema20):
        candidates.append(("ATR_TREND", 68, price-2*atr, 2.5))

    if i >= 20:
        prior = d.iloc[i-20:i]
        rvol = float(row.rvol) if pd.notna(row.rvol) else 0
        if price > float(prior.high.max()) and rvol >= 1.8:
            candidates.append(("VOLUME_BREAKOUT", 70+min(10, (rvol-1.8)*5), price-1.2*atr, 2.0))

    if float(row.ema9) > float(row.ema20) > float(row.ema50) and float(prev.ema9) <= float(prev.ema20):
        candidates.append(("EMA_TREND_CROSS", 67, price-1.5*atr, 2.0))

    if not candidates:
        return None
    name, score, stop, rr = max(candidates, key=lambda item: item[1])
    risk = price-stop
    if score < MIN_SCORE or risk <= 0:
        return None
    return {"setup": name, "score": float(score), "signal_close": price,
            "stop": float(stop), "target": float(price+risk*rr)}


def run_backtest(
    price_frames: Mapping[str, pd.DataFrame],
    start_date: str,
    end_date: str,
    starting_capital: float = 100000.0,
    cost_bps_per_side: float = 10.0,
    progress_callback: Callable[[int, int], None] | None = None,
) -> dict[str, object]:
    capital = float(starting_capital)
    cost_bps = float(cost_bps_per_side)
    if not isfinite(capital) or capital < 1000:
        raise ValueError("Starting capital must be at least ₹1,000.")
    if not isfinite(cost_bps) or not 0 <= cost_bps <= 500:
        raise ValueError("Estimated cost must be between 0 and 500 bps per side.")
    start = pd.Timestamp(start_date).tz_localize("Asia/Kolkata")
    end = (pd.Timestamp(end_date) + pd.Timedelta(days=1) - pd.Timedelta(microseconds=1)).tz_localize("Asia/Kolkata")
    frames = {}
    for symbol, frame in price_frames.items():
        if frame is None or frame.empty:
            continue
        cleaned = _indicators(frame)
        if not cleaned.empty:
            frames[symbol] = cleaned
    if not frames:
        raise ValueError("No usable 5-minute candle history was returned.")
    timeline = sorted({ts for frame in frames.values() for ts in frame.index if start <= ts <= end})
    # One full NSE cash session normally has about 75 five-minute bars.
    # Requiring 100 timestamps incorrectly rejects valid single-session tests.
    if len(timeline) < 50:
        raise ValueError(
            f"The selected period contains only {len(timeline)} usable 5-minute timestamps; "
            "at least 50 are required for a meaningful test. Select at least one full NSE "
            "trading session and verify that Upstox has 5-minute history for these symbols."
        )

    commission = cost_bps / 10000.0
    slippage = SLIPPAGE_BPS_PER_SIDE / 10000.0
    cash = capital
    positions = {}
    pending = {}
    trades = []
    curve = []
    equity_peak = capital
    day_start_equity = capital
    current_day = None
    daily_buys = 0
    last_prices = {}
    bar_index = {s: {ts: i for i, ts in enumerate(f.index)} for s, f in frames.items()}

    progress_step = max(1, len(timeline) // 100)
    for timeline_index, ts in enumerate(timeline, 1):
        if current_day != ts.date():
            current_day = ts.date()
            daily_buys = 0
            day_start_equity = cash + sum(p["qty"]*last_prices.get(s, p["entry"]) for s,p in positions.items())

        # Pending signals enter at the next available bar open.
        for symbol in list(pending):
            if symbol not in frames or ts not in bar_index[symbol]:
                continue
            i = bar_index[symbol][ts]
            bar = frames[symbol].iloc[i]
            sig = pending.pop(symbol)
            equity_now = cash + sum(p["qty"]*last_prices.get(s, p["entry"]) for s,p in positions.items())
            invested = sum(p["qty"]*p["entry"] for p in positions.values())
            dd_pct = (equity_peak-equity_now)/equity_peak*100 if equity_peak else 0
            day_loss_pct = (day_start_equity-equity_now)/day_start_equity*100 if day_start_equity else 0
            if dd_pct >= MAX_DRAWDOWN_PCT or day_loss_pct >= MAX_DAILY_LOSS_PCT:
                continue
            # Hard daily entry cap: no more than four successful buys per NSE session,
            # even if earlier positions are sold during the same day.
            if daily_buys >= MAX_DAILY_BUYS:
                continue
            if len(positions) >= MAX_POSITIONS or invested >= equity_now*MAX_CAPITAL_DEPLOYED_PCT/100:
                continue
            entry = float(bar.open)*(1+slippage)
            risk_per_share = entry-sig["stop"]
            if risk_per_share <= 0:
                continue
            risk_budget = equity_now*RISK_PER_TRADE_PCT/100
            qty_risk = floor(risk_budget/risk_per_share)
            qty_capital = floor(min(equity_now*0.20, cash)/(entry*(1+commission)))
            qty = max(0, min(qty_risk, qty_capital))
            if qty < 1:
                continue
            cost = entry*qty
            cash -= cost + cost*commission
            positions[symbol] = {
                "symbol": symbol, "qty": qty, "entry": entry,
                "entry_time": ts.isoformat(), "stop": sig["stop"],
                "target": sig["target"], "bars": 0, "setup": sig["setup"],
                "score": sig["score"],
            }
            daily_buys += 1

        # Mark prices and evaluate exits. Stop is checked before target.
        for symbol in list(positions):
            if symbol not in frames or ts not in bar_index[symbol]:
                continue
            i = bar_index[symbol][ts]
            bar = frames[symbol].iloc[i]
            pos = positions[symbol]
            last_prices[symbol] = float(bar.close)
            pos["bars"] += 1
            exit_price, reason = None, None
            if float(bar.low) <= pos["stop"]:
                exit_price, reason = pos["stop"], "STOP_LOSS"
            elif float(bar.high) >= pos["target"]:
                exit_price, reason = pos["target"], "TARGET"
            elif ts.time() >= pd.Timestamp("15:15").time():
                exit_price, reason = float(bar.close), "SQUARE_OFF"
            elif pos["bars"] >= MAX_HOLDING_BARS:
                exit_price, reason = float(bar.close), "TIME_EXIT"
            if exit_price is not None:
                exit_fill = exit_price*(1-slippage)
                gross = (exit_fill-pos["entry"])*pos["qty"]
                charges = (pos["entry"]+exit_fill)*pos["qty"]*commission
                net = gross-charges
                cash += exit_fill*pos["qty"]*(1-commission)
                trades.append({
                    "symbol": symbol, "setup": pos["setup"], "score": pos["score"],
                    "entry_date": pos["entry_time"], "exit_date": ts.isoformat(),
                    "quantity": pos["qty"], "entry_price": pos["entry"],
                    "exit_price": exit_fill, "gross_pnl": gross,
                    "estimated_charges": charges, "net_pnl": net, "exit_reason": reason,
                })
                del positions[symbol]

        # Build new signals only after the current bar has completed.
        for symbol, frame in frames.items():
            if symbol in positions or symbol in pending or ts not in bar_index[symbol]:
                continue
            i = bar_index[symbol][ts]
            if i < 50:
                continue
            clock = ts.time()
            if clock < pd.Timestamp("09:20").time() or clock > pd.Timestamp("14:45").time():
                continue
            sig = _signal(frame, i)
            if sig:
                pending[symbol] = sig

        market_value = sum(p["qty"]*last_prices.get(s, p["entry"])*(1-slippage)*(1-commission) for s,p in positions.items())
        equity = cash + market_value
        equity_peak = max(equity_peak, equity)
        curve.append({"date": ts.isoformat(), "cash": cash, "market_value": market_value, "equity": equity})
        if progress_callback and (timeline_index % progress_step == 0 or timeline_index == len(timeline)):
            try:
                progress_callback(timeline_index, len(timeline))
            except Exception:
                # Progress reporting must never interrupt the paper simulation.
                pass

    open_positions = []
    for symbol, pos in positions.items():
        last = last_prices.get(symbol, pos["entry"])
        gross = (last-pos["entry"])*pos["qty"]
        liquidation = last*(1-slippage)
        charges = (pos["entry"]+liquidation)*pos["qty"]*commission
        open_positions.append({
            "symbol": symbol, "setup": pos["setup"], "quantity": pos["qty"],
            "entry_date": pos["entry_time"], "entry_price": pos["entry"],
            "last_price": last, "stop": pos["stop"], "target": pos["target"],
            "unrealised_net_pnl": liquidation*pos["qty"]*(1-commission) - pos["entry"]*pos["qty"]*(1+commission),
        })
    realised = sum(float(t["net_pnl"]) for t in trades)
    unrealised = sum(float(p["unrealised_net_pnl"]) for p in open_positions)
    ending = cash + sum(p["qty"]*last_prices.get(s,p["entry"])*(1-slippage)*(1-commission) for s,p in positions.items())
    wins = sum(float(t["net_pnl"]) > 0 for t in trades)
    profits = sum(max(0, float(t["net_pnl"])) for t in trades)
    losses = abs(sum(min(0, float(t["net_pnl"])) for t in trades))
    max_dd = 0.0
    if curve:
        eq = pd.Series([p["equity"] for p in curve], dtype=float)
        max_dd = float(((eq/eq.cummax())-1).min()*100)
    return {
        "metrics": {
            "starting_capital": capital, "ending_equity": ending,
            "net_pnl": ending-capital, "realised_net_pnl": realised,
            "unrealised_net_pnl": unrealised, "return_pct": (ending/capital-1)*100,
            "max_drawdown_pct": max_dd, "closed_trades": len(trades),
            "win_rate_pct": wins/len(trades)*100 if trades else 0.0,
            "profit_factor": profits/losses if losses else ("Infinity" if profits else 0.0),
            "cost_bps_per_side": cost_bps, "symbols_with_history": len(frames),
            "bars": len(timeline),
        },
        "trades": trades, "open_positions": open_positions, "equity_curve": curve,
        "assumptions": {
            "signal": "ORB, VWAP reclaim, gap-and-go, mean reversion, ATR trend, volume breakout and EMA trend",
            "interval": "5-minute", "execution": "Signal on completed bar; simulated entry at next available bar open",
            "risk_per_trade_pct": RISK_PER_TRADE_PCT, "max_positions": MAX_POSITIONS,
            "max_daily_buys": MAX_DAILY_BUYS,
            "max_daily_loss_pct": MAX_DAILY_LOSS_PCT, "max_drawdown_pct": MAX_DRAWDOWN_PCT,
            "slippage_bps_per_side": SLIPPAGE_BPS_PER_SIDE, "paper_only": True,
            "symbols": list(frames),
        },
    }
