"""Unit tests for Strict Short-Only EMA20 Crossover Option B filters."""

from types import SimpleNamespace
import pandas as pd
import pytest

from strategy.ema20_crossover import evaluate_ema20_crossover


def _make_cfg(**overrides):
    base = {
        "ema_period": 20,
        "atr_period": 14,
        "timezone": "Asia/Kolkata",
        "skip_weekends": False,
        "target_r": 2.5,
        "stepped_sl_profit_lock_pct": 0.50,
        "paper_initial_equity": 10000.0,
        "risk_pct": 2.0,
        "max_margin_pct_equity": 10.0,
        "max_live_lots": 15,
        "contract_size_xaut": 0.001,
        "lot_increment": 1,
        "leverage": 100.0,
        "fee_pct_per_side": 0.012,
        "spread_pct_round_trip": 0.005,
        "slippage_pct_round_trip": 0.005,
        "mode": "LIVE",
        "ema20_min_atr_usd": 1.50,
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def _make_df(closes, spread=1.5, start="2026-12-28 10:00"):
    """Default start is Monday 2026-12-28 (weekday)."""
    idx = pd.date_range(start, periods=len(closes), freq="5min", tz="UTC")
    return pd.DataFrame(
        {
            "Open": closes,
            "High": [c + spread for c in closes],
            "Low": [c - spread for c in closes],
            "Close": closes,
            "Volume": [20000] * len(closes),
        },
        index=idx,
    )


def test_short_entry_passes_with_sufficient_atr_and_negative_slope():
    cfg = _make_cfg()
    # Monday weekday, ATR = 3.0 >= 1.50, EMA20 sloping down
    df = _make_df([3628.0] * 30 + [3624.0, 3620.0], spread=1.5)
    sig = evaluate_ema20_crossover(df, cfg, equity=10000.0)
    assert sig.direction == "SHORT"
    min_floor = round(3620.0 * 0.0015, 4)
    assert (sig.sl - sig.entry) >= min_floor - 1e-3
    assert sig.sl > sig.entry > sig.tp


def test_exit_buffer_holds_short_on_small_poke_above_ema20():
    cfg = _make_cfg()
    # ATR = 1.0 -> exit_buffer = max(0.25, 0.50) = 0.50
    closes = [3627.0] * 30 + [3627.25]
    df = _make_df(closes, spread=0.5)
    sig = evaluate_ema20_crossover(df, cfg, equity=10000.0)
    assert sig.direction == "NO TRADE"
    assert sig.checklist_reasons.get("ema20_crossover") == "INSIDE_EXIT_BUFFER_HOLD_SHORT"


def test_exit_buffer_closes_short_when_close_exceeds_ema20_plus_buffer():
    cfg = _make_cfg()
    # ATR = 3.0 -> exit_buffer = max(0.75, 0.50) = 0.75; close +3.0 above EMA20 exits
    closes = [3627.0] * 30 + [3630.5]
    df = _make_df(closes, spread=1.5)
    sig = evaluate_ema20_crossover(df, cfg, equity=10000.0)
    assert sig.direction == "NO TRADE"
    assert sig.checklist_reasons.get("ema20_crossover") == "CLOSE_ABOVE_EMA20_EXIT_SHORT"


def test_chop_filter_blocks_low_atr_short():
    cfg = _make_cfg()
    # spread=0.2 -> ATR ~= 0.40 < $1.50
    df = _make_df([3628.0] * 30 + [3626.0], spread=0.2)
    sig = evaluate_ema20_crossover(df, cfg, equity=10000.0)
    assert sig.direction == "NO TRADE"
    assert sig.checklist_reasons.get("ema20_crossover") == "LOW_VOLATILITY_CHOP"


def test_chop_filter_blocks_non_negative_ema20_slope():
    cfg = _make_cfg()
    # Rally pushes 3-bar EMA20 slope positive, then a single dip candle closes below EMA20
    closes = [3600.0] * 25 + [3605.0, 3610.0, 3615.0, 3620.0, 3625.0, 3630.0, 3606.0]
    df = _make_df(closes, spread=2.0)
    ema = df["Close"].ewm(span=20, adjust=False, min_periods=1).mean()
    assert float(df["Close"].iloc[-1]) < float(ema.iloc[-1])
    assert float(ema.iloc[-1] - ema.iloc[-4]) > 0
    sig = evaluate_ema20_crossover(df, cfg, equity=10000.0)
    assert sig.direction == "NO TRADE"
    assert sig.checklist_reasons.get("ema20_crossover") == "EMA20_SLOPE_NOT_NEGATIVE"


def test_weekend_filter_blocks_entry_but_allows_exit():
    cfg = _make_cfg(skip_weekends=True)
    # Saturday 2026-12-26 10:00 UTC -> weekday in Asia/Kolkata is Saturday (5)
    df_entry = _make_df([3628.0] * 30 + [3624.0, 3620.0], spread=1.5, start="2026-12-26 10:00")
    sig_entry = evaluate_ema20_crossover(df_entry, cfg, equity=10000.0)
    assert sig_entry.direction == "NO TRADE"
    assert sig_entry.checklist_reasons.get("ema20_crossover") == "WEEKEND_SKIPPED"

    # Exit above buffer must STILL fire on weekends to protect open shorts
    df_exit = _make_df([3627.0] * 30 + [3631.0], spread=1.5, start="2026-12-26 10:00")
    sig_exit = evaluate_ema20_crossover(df_exit, cfg, equity=10000.0)
    assert sig_exit.direction == "NO TRADE"
    assert sig_exit.checklist_reasons.get("ema20_crossover") == "CLOSE_ABOVE_EMA20_EXIT_SHORT"
