"""NIFTY 500 swing strategy simulator. No broker order APIs are used."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date
from math import floor, isfinite, sqrt
from typing import Mapping

import numpy as np
import pandas as pd

MAX_POSITIONS = 5
MAX_PER_INDUSTRY = 2
REBALANCE_EVERY = 40
LOOKBACK = 61


@dataclass
class Position:
    symbol: str
    industry: str
    quantity: int
    entry_date: str
    entry_price: float
    last_price: float


@dataclass
class Trade:
    symbol: str
    industry: str
    entry_date: str
    exit_date: str
    quantity: int
    entry_price: float
    exit_price: float
    gross_pnl: float
    charges: float
    net_pnl: float


def _clean_frames(price_frames: Mapping[str, pd.DataFrame]) -> dict[str, pd.DataFrame]:
    clean = {}
    for symbol, raw in price_frames.items():
        if raw is None or raw.empty:
            continue
        frame = raw.copy()
        frame.columns = [str(c).lower() for c in frame.columns]
        if "timestamp" in frame:
            ts = pd.to_datetime(frame["timestamp"], errors="coerce")
            if pd.api.types.is_numeric_dtype(frame["timestamp"]):
                unit = "ms" if pd.to_numeric(frame["timestamp"], errors="coerce").dropna().median() > 10**11 else "s"
                ts = pd.to_datetime(frame["timestamp"], unit=unit, errors="coerce", utc=True).dt.tz_convert("Asia/Kolkata").dt.tz_localize(None)
            frame["date"] = ts.dt.date
        elif "date" in frame:
            frame["date"] = pd.to_datetime(frame["date"], errors="coerce").dt.date
        elif isinstance(frame.index, pd.DatetimeIndex):
            frame["date"] = frame.index.date
        else:
            raise ValueError(f"{symbol}: history requires date or timestamp")
        for col in ("open", "close"):
            if col not in frame:
                raise ValueError(f"{symbol}: missing {col}")
            frame[col] = pd.to_numeric(frame[col], errors="coerce")
        frame = frame.dropna(subset=["date", "open", "close"])
        frame = frame[(frame.open > 0) & (frame.close > 0)]
        frame = frame.sort_values("date").drop_duplicates("date", keep="last")
        if len(frame) >= LOOKBACK:
            clean[str(symbol).upper()] = frame.set_index("date")[["open", "close"]]
    if len(clean) < 10:
        raise ValueError(f"Insufficient usable price histories: {len(clean)} symbols")
    return clean


def rank_symbols(frames: Mapping[str, pd.DataFrame], industries: Mapping[str, str], asof: date) -> list[str]:
    ranked = []
    for symbol, frame in frames.items():
        hist = frame.loc[frame.index <= asof]
        if len(hist) < LOOKBACK or hist.index[-1] != asof:
            continue
        close = hist.close.astype(float)
        mom60 = close.iloc[-1] / close.iloc[-61] - 1
        mom20 = close.iloc[-1] / close.iloc[-21] - 1
        vol60 = close.pct_change().dropna().tail(60).std() * sqrt(252)
        ema50 = close.ewm(span=50, adjust=False).mean().iloc[-1]
        score = mom60 / vol60 if isfinite(vol60) and vol60 > 0 else np.nan
        if isfinite(score) and close.iloc[-1] > ema50 and mom20 > 0:
            ranked.append((symbol, industries.get(symbol, "Unknown"), float(score)))
    ranked.sort(key=lambda x: x[2], reverse=True)
    selected, counts = [], {}
    for symbol, industry, _ in ranked:
        if counts.get(industry, 0) >= MAX_PER_INDUSTRY:
            continue
        selected.append(symbol)
        counts[industry] = counts.get(industry, 0) + 1
        if len(selected) == MAX_POSITIONS:
            break
    return selected


def run_backtest(
    price_frames: Mapping[str, pd.DataFrame],
    industries: Mapping[str, str],
    start_date: str | date,
    end_date: str | date,
    starting_capital: float = 100000.0,
    cost_bps_per_side: float = 10.0,
) -> dict[str, object]:
    """Signals use completed closes; fills occur at the next available session open.

    The current constituent list supplied by the caller can introduce survivorship
    bias. Cost is a configurable estimated all-in bps per side, not a tariff quote.
    """
    start, end = pd.Timestamp(start_date).date(), pd.Timestamp(end_date).date()
    capital = float(starting_capital)
    bps = float(cost_bps_per_side)
    if not isfinite(capital) or capital <= 0:
        raise ValueError("starting_capital must be positive")
    if end <= start:
        raise ValueError("end_date must be after start_date")
    if not isfinite(bps) or not 0 <= bps <= 500:
        raise ValueError("cost_bps_per_side must be between 0 and 500")
    rate = bps / 10000
    frames = _clean_frames(price_frames)
    sessions = sorted({d for f in frames.values() for d in f.index if start <= d <= end})
    if len(sessions) < 3:
        raise ValueError("Date range contains too few trading sessions")

    cash, positions, trades = capital, {}, []
    pending = None
    last_rebalance = None
    curve = []
    slot_budget = capital / MAX_POSITIONS

    for i, day in enumerate(sessions):
        if pending is not None:
            target = set(pending)
            for symbol in list(positions):
                if symbol in target:
                    continue
                pos = positions[symbol]
                if day not in frames[symbol].index:
                    continue
                exit_px = float(frames[symbol].loc[day, "open"])
                gross = (exit_px - pos.entry_price) * pos.quantity
                charges = (pos.entry_price + exit_px) * pos.quantity * rate
                cash += exit_px * pos.quantity * (1 - rate)
                trades.append(Trade(symbol, pos.industry, pos.entry_date, str(day),
                                    pos.quantity, pos.entry_price, exit_px, gross,
                                    charges, gross - charges))
                del positions[symbol]
            for symbol in pending:
                if len(positions) >= MAX_POSITIONS:
                    break
                if symbol in positions or symbol not in frames or day not in frames[symbol].index:
                    continue
                open_px = float(frames[symbol].loc[day, "open"])
                qty = floor(min(slot_budget, cash) / (open_px * (1 + rate)))
                if qty < 1:
                    continue
                cash -= qty * open_px * (1 + rate)
                positions[symbol] = Position(symbol, industries.get(symbol, "Unknown"),
                                             qty, str(day), open_px, open_px)
            pending = None

        market_value = 0.0
        for symbol, pos in positions.items():
            if day in frames[symbol].index:
                pos.last_price = float(frames[symbol].loc[day, "close"])
            market_value += pos.quantity * pos.last_price
        curve.append({"date": str(day), "cash": cash, "market_value": market_value,
                      "equity": cash + market_value})

        if last_rebalance is None or i - last_rebalance >= REBALANCE_EVERY:
            target = rank_symbols(frames, industries, day)
            if target:
                pending = target
                last_rebalance = i

    open_positions = []
    for pos in positions.values():
        value = pos.quantity * pos.last_price
        gross = (pos.last_price - pos.entry_price) * pos.quantity
        charges = (pos.entry_price + pos.last_price) * pos.quantity * rate
        open_positions.append({**asdict(pos), "market_value": value,
                               "unrealised_gross_pnl": gross,
                               "estimated_total_charges": charges,
                               "unrealised_net_pnl": gross - charges})
    realised = sum(t.net_pnl for t in trades)
    unrealised = sum(p["unrealised_net_pnl"] for p in open_positions)
    curve_df = pd.DataFrame(curve)
    peak = curve_df.equity.cummax()
    dd = (curve_df.equity / peak - 1).min() * 100
    wins = sum(t.net_pnl > 0 for t in trades)
    gross_profit = sum(max(t.net_pnl, 0) for t in trades)
    gross_loss = abs(sum(min(t.net_pnl, 0) for t in trades))
    net_pnl = realised + unrealised
    ending = capital + net_pnl
    days = max(1, (sessions[-1] - sessions[0]).days)
    metrics = {
        "starting_capital": capital, "ending_equity": ending,
        "net_pnl": net_pnl, "realised_net_pnl": realised,
        "unrealised_net_pnl": unrealised, "return_pct": net_pnl / capital * 100,
        "cagr_pct": ((ending / capital) ** (365.25 / days) - 1) * 100 if ending > 0 else -100,
        "max_drawdown_pct": float(dd), "closed_trades": len(trades),
        "win_rate_pct": wins / len(trades) * 100 if trades else 0.0,
        "profit_factor": gross_profit / gross_loss if gross_loss else ("Infinity" if gross_profit else 0.0),
        "cost_bps_per_side": bps, "symbols_with_history": len(frames),
        "sessions": len(sessions),
    }
    return {"metrics": metrics, "trades": [asdict(t) for t in trades],
            "open_positions": open_positions, "equity_curve": curve,
            "assumptions": {
                "signal": "MOM60 / annualised 60-session volatility; EMA50 trend; positive MOM20",
                "execution": "Next available session open after completed daily signal",
                "rebalance_every_sessions": REBALANCE_EVERY,
                "max_positions": MAX_POSITIONS, "max_per_industry": MAX_PER_INDUSTRY,
                "cost_model": "Estimated all-in turnover cost per side; not broker tariff",
                "universe_warning": "Current NIFTY 500 constituents can introduce survivorship bias",
                "no_futures": True, "no_leverage": True, "paper_only": True,
            }}
