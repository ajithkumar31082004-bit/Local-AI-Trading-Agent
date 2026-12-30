"""Unit tests for Strict Short-Only EMA20 Crossover (Steps 1, 2, 3)."""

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
        "apply_gst": True,
        "gst_rate_pct": 18.0,
        "mode": "LIVE",
        "ema20_min_atr_usd": 1.50,
        "ema20_exit_confirm_bars": 2,
        "ema20_min_15m_adx": 20.0,
        "ema20_max_extension_atr": 1.5,
        "ema20_min_volume_ratio": 1.0,
        "enable_stagnant_breakeven": False,
        "breakeven_trigger_r": 0.8,
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def _make_df(closes, spread=1.5, start="2026-12-28 10:00", volumes=None):
    """Default start is Monday 2026-12-28 (weekday)."""
    idx = pd.date_range(start, periods=len(closes), freq="5min", tz="UTC")
    return pd.DataFrame(
        {
            "Open": closes,
            "High": [c + spread for c in closes],
            "Low": [c - spread for c in closes],
            "Close": closes,
            "Volume": volumes if volumes is not None else [20000] * len(closes),
        },
        index=idx,
    )


def test_short_entry_passes_with_sufficient_atr_and_negative_slope():
    cfg = _make_cfg()
    # Close 3624.0 is ~1.1 ATR below EMA20 (~3627.3), within the 1.5 ATR extension cap
    df = _make_df([3628.0] * 30 + [3625.5, 3624.0], spread=1.5)
    sig = evaluate_ema20_crossover(df, cfg, equity=10000.0)
    assert sig.direction == "SHORT"
    min_floor = round(3624.0 * 0.0015, 4)
    assert (sig.sl - sig.entry) >= min_floor - 1e-3
    assert sig.sl > sig.entry > sig.tp


def test_exit_buffer_holds_short_on_small_poke_above_ema20():
    cfg = _make_cfg()
    closes = [3627.0] * 30 + [3627.25]
    df = _make_df(closes, spread=0.5)
    sig = evaluate_ema20_crossover(df, cfg, equity=10000.0)
    assert sig.direction == "NO TRADE"
    assert sig.checklist_reasons.get("ema20_crossover") == "INSIDE_EXIT_BUFFER_HOLD_SHORT"


def test_exit_requires_two_consecutive_closes_above_buffer():
    cfg = _make_cfg(ema20_exit_confirm_bars=2)
    # 1st close above buffer -> HOLD pending bar 2/2
    df_one = _make_df([3627.0] * 30 + [3630.5], spread=1.5)
    sig_one = evaluate_ema20_crossover(df_one, cfg, equity=10000.0)
    assert sig_one.direction == "NO TRADE"
    assert sig_one.checklist_reasons.get("ema20_crossover") == "EXIT_CONFIRM_PENDING_HOLD_SHORT"

    # 2nd consecutive close above buffer -> EXIT confirmed
    df_two = _make_df([3627.0] * 30 + [3630.5, 3631.5], spread=1.5)
    sig_two = evaluate_ema20_crossover(df_two, cfg, equity=10000.0)
    assert sig_two.direction == "NO TRADE"
    assert sig_two.checklist_reasons.get("ema20_crossover") == "CLOSE_ABOVE_EMA20_EXIT_SHORT"


def test_chop_filter_blocks_low_atr_short():
    cfg = _make_cfg()
    df = _make_df([3628.0] * 30 + [3626.0], spread=0.2)
    sig = evaluate_ema20_crossover(df, cfg, equity=10000.0)
    assert sig.direction == "NO TRADE"
    assert sig.checklist_reasons.get("ema20_crossover") == "LOW_VOLATILITY_CHOP"


def test_chop_filter_blocks_non_negative_ema20_slope():
    cfg = _make_cfg()
    closes = [3600.0] * 25 + [3605.0, 3610.0, 3615.0, 3620.0, 3625.0, 3630.0, 3606.0]
    df = _make_df(closes, spread=2.0)
    ema = df["Close"].ewm(span=20, adjust=False, min_periods=1).mean()
    assert float(df["Close"].iloc[-1]) < float(ema.iloc[-1])
    assert float(ema.iloc[-1] - ema.iloc[-4]) > 0
    sig = evaluate_ema20_crossover(df, cfg, equity=10000.0)
    assert sig.direction == "NO TRADE"
    assert sig.checklist_reasons.get("ema20_crossover") == "EMA20_SLOPE_NOT_NEGATIVE"


def test_chop_filter_blocks_low_15m_adx():
    cfg = _make_cfg(ema20_min_15m_adx=20.0)
    # 120 5m bars (~40 15m bars) of symmetric chop (+1.0 / -1.0 every 3 bars) -> very low 15m ADX (< 20)
    closes = [3628.0 + (1.0 if (i // 3) % 2 == 0 else -1.0) for i in range(118)] + [3626.5, 3625.0]
    df = _make_df(closes, spread=1.5)
    sig = evaluate_ema20_crossover(df, cfg, equity=10000.0)
    assert sig.direction == "NO TRADE"
    assert sig.checklist_reasons.get("ema20_crossover") == "LOW_15M_ADX"


def test_weekend_filter_blocks_entry_but_allows_exit():
    cfg = _make_cfg(skip_weekends=True, ema20_exit_confirm_bars=2)
    # Saturday 2026-12-26 10:00 UTC -> weekday in Asia/Kolkata is Saturday (5)
    df_entry = _make_df([3628.0] * 30 + [3624.0, 3620.0], spread=1.5, start="2026-12-26 10:00")
    sig_entry = evaluate_ema20_crossover(df_entry, cfg, equity=10000.0)
    assert sig_entry.direction == "NO TRADE"
    assert sig_entry.checklist_reasons.get("ema20_crossover") == "WEEKEND_SKIPPED"

    # 2 consecutive closes above buffer must STILL exit on weekends to protect open shorts
    df_exit = _make_df([3627.0] * 30 + [3631.0, 3632.0], spread=1.5, start="2026-12-26 10:00")
    sig_exit = evaluate_ema20_crossover(df_exit, cfg, equity=10000.0)
    assert sig_exit.direction == "NO TRADE"
    assert sig_exit.checklist_reasons.get("ema20_crossover") == "CLOSE_ABOVE_EMA20_EXIT_SHORT"


def test_fee_aware_breakeven_offset_covers_gst_fees_and_slippage():
    entry = 3627.0
    fee_pct_rt = 2.0 * 0.012 * 1.18  # 0.02832% incl. 18% GST
    total_cost_pct = (fee_pct_rt + 0.005 + 0.005) / 100.0  # 0.03832%
    be_offset = max(0.10, entry * total_cost_pct)
    assert pytest.approx(be_offset, abs=0.01) == 1.39
    # Short breakeven stop is below entry by ~$1.39 (not just $0.10)
    assert round(entry - be_offset, 2) == 3625.61


def test_extension_cap_blocks_overextended_short():
    cfg = _make_cfg(ema20_max_extension_atr=1.5)
    # Close 3620.0 is ~2.3+ ATR below EMA20 (~3627.1, ATR ~3.0) -> blocked
    df = _make_df([3628.0] * 30 + [3624.0, 3620.0], spread=1.5)
    sig = evaluate_ema20_crossover(df, cfg, equity=10000.0)
    assert sig.direction == "NO TRADE"
    assert sig.checklist_reasons.get("ema20_crossover") == "OVEREXTENDED_BELOW_EMA20"


def test_volume_ratio_gate_blocks_low_volume_short():
    cfg = _make_cfg(ema20_max_extension_atr=1.5, ema20_min_volume_ratio=1.0)
    # Last bar volume 10000 vs prior 20-bar avg 20000 -> 0.50x < 1.00x -> blocked
    vols = [20000] * 31 + [10000]
    df = _make_df([3628.0] * 30 + [3625.5, 3624.0], spread=1.5, volumes=vols)
    sig = evaluate_ema20_crossover(df, cfg, equity=10000.0)
    assert sig.direction == "NO TRADE"
    assert sig.checklist_reasons.get("ema20_crossover") == "LOW_VOLUME_RATIO"


def test_skip_hours_ist_blocks_afternoon_entry_but_allows_exit():
    cfg = _make_cfg(ema20_skip_hours_ist="12,13,14,15,16,17", ema20_exit_confirm_bars=2)
    # 07:00 UTC + 31*5m (155m) = 09:35 UTC = 15:05 IST (inside 12-17 IST afternoon window)
    df_entry = _make_df([3628.0] * 30 + [3625.5, 3624.0], spread=1.5, start="2026-12-28 07:00")
    sig_entry = evaluate_ema20_crossover(df_entry, cfg, equity=10000.0)
    assert sig_entry.direction == "NO TRADE"
    assert sig_entry.checklist_reasons.get("ema20_crossover") == "SESSION_HOUR_SKIPPED"

    # 2 consecutive closes above buffer must STILL exit during skipped afternoon hours
    df_exit = _make_df([3627.0] * 30 + [3631.0, 3632.0], spread=1.5, start="2026-12-28 07:00")
    sig_exit = evaluate_ema20_crossover(df_exit, cfg, equity=10000.0)
    assert sig_exit.direction == "NO TRADE"
    assert sig_exit.checklist_reasons.get("ema20_crossover") == "CLOSE_ABOVE_EMA20_EXIT_SHORT"


def test_fixed_sl_usd_sets_exact_stop_distance():
    cfg = _make_cfg(ema20_fixed_sl_usd=10.0, enable_multi_stage_exits=False)
    df = _make_df([3628.0] * 30 + [3625.5, 3624.0], spread=1.5)
    sig = evaluate_ema20_crossover(df, cfg, equity=10000.0)
    assert sig.direction == "SHORT"
    assert pytest.approx(sig.sl - sig.entry, abs=0.01) == 10.0
    assert "Why taken:" in sig.reason
    assert "fixed $10.00 SL" in sig.reason
    assert "no trailing" in sig.reason


def test_disable_ema_exit_holds_short_on_closes_above_ema20():
    cfg = _make_cfg(ema20_disable_ema_exit=True, ema20_fixed_sl_usd=10.0, enable_multi_stage_exits=False)
    df_two = _make_df([3627.0] * 30 + [3630.5, 3631.5], spread=1.5)
    sig = evaluate_ema20_crossover(df_two, cfg, equity=10000.0)
    assert sig.direction == "NO TRADE"
    assert sig.checklist_reasons.get("ema20_crossover") == "CLOSE_ABOVE_EMA20_NO_ENTRY"

    # Entry below EMA20 still fires cleanly and notes pure bracket / no EMA exit
    df_entry = _make_df([3628.0] * 30 + [3625.5, 3624.0], spread=1.5)
    sig_in = evaluate_ema20_crossover(df_entry, cfg, equity=10000.0)
    assert sig_in.direction == "SHORT"
    assert "pure bracket / no EMA exit" in sig_in.reason
    assert "CHOP14=" in sig_in.reason


def test_liqgate_blocks_high_chop_14():
    cfg = _make_cfg(ema20_max_chop_14=61.8, ema20_min_15m_adx=0.0, ema20_min_atr_usd=1.0, ema20_max_extension_atr=2.0)
    # High-wick oscillating candles yield large TR sum relative to 14-bar range -> CHOP(14) > 61.8
    closes = [3628.0] * 28 + [3628.5, 3627.5, 3627.0, 3626.0]
    df = _make_df(closes, spread=3.5)
    sig = evaluate_ema20_crossover(df, cfg, equity=10000.0)
    assert sig.direction == "NO TRADE"
    assert sig.checklist_reasons.get("ema20_crossover") == "HIGH_CHOP_14"


def test_liqgate_blocks_low_1h_volume_ratio():
    cfg = _make_cfg(ema20_min_1h_volume_ratio=0.50, ema20_min_15m_adx=0.0, ema20_min_atr_usd=1.0, ema20_max_extension_atr=2.0, ema20_min_volume_ratio=0.0)
    # 8 full hours (96 5m bars): hours 0..6 have vol=1000 per 5m bar, hour 7 (completed at 18:00) has vol=100 -> 0.10x < 0.50x
    n_bars = 96
    vols = [1000] * 84 + [100] * 12
    closes = [3628.0] * 94 + [3625.5, 3624.0]
    df = _make_df(closes, spread=1.5, start="2026-12-28 10:00", volumes=vols)
    sig = evaluate_ema20_crossover(df, cfg, equity=10000.0)
    assert sig.direction == "NO TRADE"
    assert sig.checklist_reasons.get("ema20_crossover") == "LOW_1H_VOLUME_RATIO"


def test_liqgate_blocks_atr_below_2_usd():
    cfg = _make_cfg(ema20_min_atr_usd=2.0, ema20_min_15m_adx=0.0)
    # spread=0.9 -> TR=1.8 < $2.00 ATR floor
    df = _make_df([3628.0] * 30 + [3626.5, 3626.0], spread=0.9)
    sig = evaluate_ema20_crossover(df, cfg, equity=10000.0)
    assert sig.direction == "NO TRADE"
    assert sig.checklist_reasons.get("ema20_crossover") == "LOW_VOLATILITY_CHOP"


def test_allow_high_risk_pct_opt_in_validation():
    from config.orb_settings import ORBSettings, ConfigurationError, validate_settings

    # Default (allow_high_risk_pct=False): > 5.0% MUST raise ConfigurationError
    c_default = ORBSettings(mode="PAPER", risk_pct=9.5, allow_high_risk_pct=False)
    with pytest.raises(ConfigurationError):
        validate_settings(c_default)

    # Explicit opt-in (allow_high_risk_pct=True): up to 10.0% allowed, > 10.0% still blocked
    c_opt_in = ORBSettings(mode="PAPER", risk_pct=10.0, allow_high_risk_pct=True)
    validate_settings(c_opt_in)

    c_too_high = ORBSettings(mode="PAPER", risk_pct=10.5, allow_high_risk_pct=True)
    with pytest.raises(ConfigurationError):
        validate_settings(c_too_high)

