# CI trigger: Actions were enabled after this draft PR was opened.
import numpy as np
import pandas as pd
import pytest

from services.nifty500_paper_engine import run_backtest


def sample_frames():
    dates = pd.bdate_range("2024-01-01", periods=130)
    frames, industries = {}, {}
    for i in range(12):
        symbol = f"TEST{i}"
        close = 100 + np.arange(len(dates)) * (0.25 + i * 0.01)
        frames[symbol] = pd.DataFrame({
            "date": dates, "open": close * 0.999, "close": close
        })
        industries[symbol] = f"Industry{i}"
    return frames, industries


def test_backtest_returns_metrics_and_trade_ledger():
    frames, industries = sample_frames()
    result = run_backtest(frames, industries, "2024-04-15", "2024-06-28", 100000)
    assert result["metrics"]["starting_capital"] == 100000
    assert result["metrics"]["sessions"] > 3
    assert len(result["equity_curve"]) == result["metrics"]["sessions"]
    assert result["assumptions"]["paper_only"] is True
    assert "trades" in result and "open_positions" in result


def test_invalid_capital_and_dates_are_rejected():
    frames, industries = sample_frames()
    with pytest.raises(ValueError):
        run_backtest(frames, industries, "2024-04-15", "2024-06-28", 0)
    with pytest.raises(ValueError):
        run_backtest(frames, industries, "2024-06-28", "2024-04-15", 100000)


def test_no_order_placement_dependencies():
    from services import nifty500_paper_engine as engine
    assert not hasattr(engine, "placeorder")
    assert not hasattr(engine, "basketorder")
