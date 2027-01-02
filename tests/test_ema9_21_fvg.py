"""Unit tests for 9/21 EMA + Bearish MSS + FVG Retest (Strict Short-Only, Fixed 2.5R TP)."""

from types import SimpleNamespace
from unittest.mock import MagicMock
import pandas as pd
import pytest

from strategy.ema9_21_fvg import evaluate_ema9_21_fvg


def _make_cfg(**overrides):
    base = {
        "ema_period": 20,
        "atr_period": 14,
        "timezone": "Asia/Kolkata",
        "skip_weekends": False,
        "strategy_type": "EMA9_21_FVG",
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
        "enable_multi_stage_exits": True,
        "breakeven_trigger_r": 0.8,
        "min_signal_quality_score": 0.75,
        "kill_switch_active": False,
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def _build_mss_fvg_df(
    start="2026-12-28 10:00",
    gap_size=3.0,
    extra_flat_bars=0,
    breach_sl=False,
    flip_ema_bullish=False,
):
    """Build a causal 5m weekday DataFrame containing:
    - Confirmed swing high at bar 12 (3640.0)
    - Confirmed swing low at bar 18 (3620.0)
    - Bearish MSS close below 3620.0 at bar 25
    - 3-candle Bearish FVG between bar 25 low and bar 27 high (width = gap_size)
    """
    rows = []
    # Warmup flat bars around 3630
    for i in range(30):
        rows.append((3630.0, 3631.5, 3628.5, 3630.0))

    # Swing high at index 33 (pivot confirmed at 36)
    rows[30 - 1] = (3630.0, 3631.5, 3628.5, 3630.0)
    rows.extend([
        (3631.0, 3634.0, 3630.0, 3633.0),  # 30
        (3633.0, 3636.0, 3632.0, 3635.0),  # 31
        (3635.0, 3638.0, 3634.0, 3637.0),  # 32
        (3637.0, 3640.0, 3636.0, 3638.0),  # 33 <- swing high 3640
        (3638.0, 3638.5, 3633.0, 3634.0),  # 34
        (3634.0, 3635.0, 3630.0, 3631.0),  # 35
        (3631.0, 3633.5, 3626.0, 3627.0),  # 36 (high >= low[34]=3633 -> no FVG)
        (3627.0, 3630.5, 3624.0, 3625.0),  # 37 (high >= low[35]=3630 -> no FVG)
        (3625.0, 3626.5, 3620.0, 3622.0),  # 38 <- swing low 3620 (high >= low[36]=3626 -> no FVG)
        (3622.0, 3626.0, 3621.0, 3625.0),  # 39
        (3625.0, 3627.0, 3623.0, 3626.0),  # 40
        (3626.0, 3627.0, 3622.0, 3623.0),  # 41 (swing low confirmed here)
        # Bearish MSS & 3-candle FVG:
        # Bar 42 (i-2): low = 3621.0
        (3623.0, 3623.5, 3621.0, 3621.5),  # 42
        # Bar 43 (i-1): impulsive breakdown below swing low 3620.0
        (3621.5, 3622.0, 3616.0, 3617.0),  # 43 (MSS triggered; high >= low[41]=3622 -> no FVG)
        # Bar 44 (i): high = 3621.0 - gap_size
        (3617.0, 3621.0 - gap_size, 3614.0, 3615.0),  # 44 <- FVG formed
    ])

    for _ in range(extra_flat_bars):
        rows.append((3615.0, 3616.0, 3614.0, 3615.0))

    if breach_sl:
        rows.append((3615.0, 3648.0, 3615.0, 3646.0))

    if flip_ema_bullish:
        for j in range(15):
            px = 3620.0 + j * 2.5
            rows.append((px, px + 1.0, px - 1.0, px))

    idx = pd.date_range(start, periods=len(rows), freq="5min", tz="UTC")
    return pd.DataFrame(
        {
            "Open": [r[0] for r in rows],
            "High": [r[1] for r in rows],
            "Low": [r[2] for r in rows],
            "Close": [r[3] for r in rows],
            "Volume": [20000] * len(rows),
        },
        index=idx,
    )


def test_valid_mss_fvg_emits_short_limit_fixed_2_5r():
    cfg = _make_cfg()
    df = _build_mss_fvg_df(gap_size=3.0)
    sig = evaluate_ema9_21_fvg(df, cfg, equity=10000.0)
    assert sig.direction == "SHORT"
    assert sig.order_type == "LIMIT"
    assert sig.strategy_name == "EMA9_21_FVG"
    assert sig.disable_trailing_sl is True
    assert sig.fvg_low == pytest.approx(3618.0, abs=0.01)
    assert sig.fvg_high == pytest.approx(3621.0, abs=0.01)
    assert sig.entry == sig.fvg_low
    # SL strictly above confirmed swing high and satisfies 0.15% floor
    assert sig.swing_high is not None
    assert sig.sl > sig.swing_high
    sl_dist = sig.sl - sig.entry
    assert sl_dist >= sig.entry * 0.0015 - 1e-3
    # Fixed 2.5R cost-adjusted TP
    assert sig.r_multiple == 2.5
    assert sig.tp < sig.entry - 2.5 * sl_dist


def test_fvg_min_gap_filter_rejects_tiny_gap():
    cfg = _make_cfg()
    # gap=0.2 < 0.3 * ATR
    df = _build_mss_fvg_df(gap_size=0.2)
    sig = evaluate_ema9_21_fvg(df, cfg, equity=10000.0)
    assert sig.direction == "NO TRADE"
    assert sig.checklist_reasons.get("fvg_confirmed") == "NO_QUALIFYING_FVG"


def test_pending_limit_expires_after_24_bars():
    cfg = _make_cfg()
    df = _build_mss_fvg_df(gap_size=3.0, extra_flat_bars=25)
    sig = evaluate_ema9_21_fvg(df, cfg, equity=10000.0)
    assert sig.direction == "NO TRADE"
    assert sig.checklist_reasons.get("fvg_confirmed") == "FVG_EXPIRED"


def test_pending_limit_invalidated_when_close_above_sl():
    cfg = _make_cfg()
    df = _build_mss_fvg_df(gap_size=3.0, breach_sl=True)
    sig = evaluate_ema9_21_fvg(df, cfg, equity=10000.0)
    assert sig.direction == "NO TRADE"


def test_pending_limit_invalidated_when_ema9_crosses_above_ema21():
    cfg = _make_cfg()
    df = _build_mss_fvg_df(gap_size=3.0, flip_ema_bullish=True)
    sig = evaluate_ema9_21_fvg(df, cfg, equity=10000.0)
    assert sig.direction == "NO TRADE"
    assert sig.checklist_reasons.get("ema9_below_ema21") in {
        "FVG_INVALIDATED_EMA9_ABOVE_EMA21",
        "FVG_INVALIDATED_ABOVE_SL",
        "EMA9_NOT_BELOW_EMA21",
    }


def test_weekend_filter_blocks_entry():
    cfg = _make_cfg(skip_weekends=True)
    # Saturday 2026-12-26
    df = _build_mss_fvg_df(start="2026-12-26 10:00", gap_size=3.0)
    sig = evaluate_ema9_21_fvg(df, cfg, equity=10000.0)
    assert sig.direction == "NO TRADE"
    assert sig.checklist_reasons.get("ema9_below_ema21") == "WEEKEND_SKIPPED"


def test_executor_short_only_and_trailing_sl_disabled(tmp_path):
    from services.delta_live_executor import DeltaLiveExecutor

    cfg = _make_cfg(
        strategy_type="EMA9_21_FVG",
        enable_multi_stage_exits=True,
        state_path=tmp_path / "risk_state.json",
    )
    mock_acc = MagicMock()
    ex = DeltaLiveExecutor(
        cfg=cfg,
        client=MagicMock(),
        account_service=mock_acc,
        instrument_service=MagicMock(),
        reconciliation_service=MagicMock(),
        trade_journal=MagicMock(),
    )

    # Hard-reject LONG
    rej = ex.execute_trade(
        symbol="XAUTUSD",
        direction="LONG",
        entry=3620.0,
        stop_loss=3610.0,
        take_profit=3645.0,
        candle_timestamp="2026-12-28T10:00:00Z",
        trade_context={"strategy_name": "EMA9_21_FVG", "short_only": True, "disable_trailing_sl": True},
    )
    assert rej["success"] is False and rej["status"] == "REJECTED"
    assert rej["details"]["diagnostic_code"] == "SHORT_ONLY_ENFORCED"

    # Trailing SL ladder disabled for EMA9_21_FVG
    mock_acc._fetch_open_positions = MagicMock(return_value={"success": True, "result": [{"size": -2, "entry_price": 3620.0}]})
    assert ex.manage_open_positions(3600.0) is None
    assert not mock_acc._fetch_open_positions.called


def test_paper_simulator_disables_trailing_and_be_for_ema9_21_fvg(tmp_path):
    from datetime import datetime, timedelta, timezone
    from journal.trade_analysis import TradeAnalysisJournal
    from services.trade_review_service import reconcile_simulated_alert_trades

    cfg = _make_cfg(
        mode="PAPER",
        strategy_type="EMA9_21_FVG",
        enable_multi_stage_exits=True,
        exit_trail_mode="PROFIT_LOCK",
        enable_stagnant_breakeven=False,
        breakeven_trigger_r=0.8,
        journal_path=tmp_path / "fvg_paper.sqlite3",
        state_path=tmp_path / "fvg_risk.json",
    )
    tj = TradeAnalysisJournal(path=cfg.journal_path)
    t0 = datetime(2026, 12, 28, 10, 0, tzinfo=timezone.utc)
    tj.record_trade_entry(
        client_order_id="PAPER_FVG_1",
        candle_timestamp=t0.isoformat(),
        entry_timestamp=t0.isoformat(),
        mode="PAPER",
        symbol="XAUTUSD",
        strategy_name="EMA9_21_FVG",
        direction="SHORT",
        entry_price=3620.0,
        actual_entry_price=3620.0,
        stop_loss=3630.0,
        take_profit=3593.6,
        expected_r=2.5,
        lots=1,
        risk_usd=0.011,
        account_equity_entry=10000.0,
    )
    # Bar 1 hits +1.6R (would trigger PROFIT_LOCK/BE if enabled), Bar 2 retraces to entry (must NOT exit), Bar 3 hits fixed 2.5R TP
    bars = pd.DataFrame(
        {
            "Open": [3620.0, 3618.0, 3606.0, 3618.0],
            "High": [3621.0, 3619.0, 3622.0, 3619.0],
            "Low": [3619.0, 3604.0, 3605.0, 3592.0],
            "Close": [3620.0, 3605.0, 3620.0, 3593.0],
            "Volume": [1000.0] * 4,
        },
        index=pd.DatetimeIndex([t0 + timedelta(minutes=5 * i) for i in range(4)], tz="UTC"),
    )
    closed = reconcile_simulated_alert_trades(bars, journal=tj, cfg=cfg, mode="PAPER", send_notifications=False)
    assert len(closed) == 1
    assert closed[0]["exit_reason"] == "TAKE_PROFIT"
    assert closed[0]["exit_price"] == pytest.approx(3593.6)


def test_paper_simulator_honors_profit_lock_and_fee_aware_be(tmp_path):
    from datetime import datetime, timedelta, timezone
    from journal.trade_analysis import TradeAnalysisJournal
    from services.trade_review_service import reconcile_simulated_alert_trades

    cfg = _make_cfg(
        mode="PAPER",
        strategy_type="EMA20_CROSSOVER",
        enable_multi_stage_exits=True,
        exit_trail_mode="PROFIT_LOCK",
        profit_lock_trigger_r=1.5,
        profit_lock_r=0.75,
        enable_stagnant_breakeven=False,
        breakeven_trigger_r=0.8,
        journal_path=tmp_path / "ema20_paper.sqlite3",
        state_path=tmp_path / "ema20_risk.json",
    )
    tj = TradeAnalysisJournal(path=cfg.journal_path)
    t0 = datetime(2026, 12, 28, 10, 0, tzinfo=timezone.utc)
    tj.record_trade_entry(
        client_order_id="PAPER_EMA20_PL",
        candle_timestamp=t0.isoformat(),
        entry_timestamp=t0.isoformat(),
        mode="PAPER",
        symbol="XAUTUSD",
        strategy_name="EMA20_CROSSOVER",
        direction="SHORT",
        entry_price=3620.0,
        actual_entry_price=3620.0,
        stop_loss=3630.0,
        take_profit=3593.6,
        expected_r=2.5,
        lots=1,
        risk_usd=0.011,
        account_equity_entry=10000.0,
    )
    # Bar 1 reaches +1.6R (locks +0.75R = 3612.50 in PROFIT_LOCK mode), Bar 2 pulls back above 3612.50
    bars = pd.DataFrame(
        {
            "Open": [3620.0, 3618.0, 3606.0],
            "High": [3621.0, 3619.0, 3614.0],
            "Low": [3619.0, 3604.0, 3605.0],
            "Close": [3620.0, 3605.0, 3613.5],
            "Volume": [1000.0] * 3,
        },
        index=pd.DatetimeIndex([t0 + timedelta(minutes=5 * i) for i in range(3)], tz="UTC"),
    )
    closed = reconcile_simulated_alert_trades(bars, journal=tj, cfg=cfg, mode="PAPER", send_notifications=False)
    assert len(closed) == 1
    assert closed[0]["exit_reason"] == "TRAILING_SL"
    assert closed[0]["exit_price"] == pytest.approx(3612.50)

    # Also verify LADDER mode uses fee-aware BE offset (~$1.39 below 3620 = 3618.61), not $0.10
    cfg_ladder = _make_cfg(
        mode="PAPER",
        strategy_type="EMA20_CROSSOVER",
        enable_multi_stage_exits=True,
        exit_trail_mode="LADDER",
        enable_stagnant_breakeven=False,
        breakeven_trigger_r=0.8,
        journal_path=tmp_path / "ema20_ladder.sqlite3",
        state_path=tmp_path / "ema20_ladder_risk.json",
    )
    tj2 = TradeAnalysisJournal(path=cfg_ladder.journal_path)
    tj2.record_trade_entry(
        client_order_id="PAPER_EMA20_BE",
        candle_timestamp=t0.isoformat(),
        entry_timestamp=t0.isoformat(),
        mode="PAPER",
        symbol="XAUTUSD",
        strategy_name="EMA20_CROSSOVER",
        direction="SHORT",
        entry_price=3620.0,
        actual_entry_price=3620.0,
        stop_loss=3630.0,
        take_profit=3593.6,
        expected_r=2.5,
        lots=1,
        risk_usd=0.011,
        account_equity_entry=10000.0,
    )
    bars_be = pd.DataFrame(
        {
            "Open": [3620.0, 3618.0, 3614.0],
            "High": [3621.0, 3619.0, 3619.5],
            "Low": [3619.0, 3611.5, 3613.0],
            "Close": [3620.0, 3612.0, 3619.0],
            "Volume": [1000.0] * 3,
        },
        index=pd.DatetimeIndex([t0 + timedelta(minutes=5 * i) for i in range(3)], tz="UTC"),
    )
    closed_be = reconcile_simulated_alert_trades(bars_be, journal=tj2, cfg=cfg_ladder, mode="PAPER", send_notifications=False)
    assert len(closed_be) == 1
    assert closed_be[0]["exit_reason"] == "BREAKEVEN_SL"
    assert closed_be[0]["exit_price"] == pytest.approx(3618.61, abs=0.02)


def test_fvg_fix2b_sl_cap_rejects_oversized_swing_high_sl():
    # _build_mss_fvg_df confirms swingH=3627.00 at bar 40 (pivot_lb=2), so shift bars 43-44
    # lower to create a valid FVG at fvg_low=3605.00 -> raw SL distance > $22 (> $20 cap).
    cfg_cap = _make_cfg(fvg_min_sl_usd=10.0, fvg_max_sl_usd=20.0)
    df = _build_mss_fvg_df(gap_size=3.0).copy()
    df.iloc[43, df.columns.get_loc("Open")] = 3621.5
    df.iloc[43, df.columns.get_loc("High")] = 3622.0
    df.iloc[43, df.columns.get_loc("Low")] = 3604.0
    df.iloc[43, df.columns.get_loc("Close")] = 3605.0
    df.iloc[44, df.columns.get_loc("Open")] = 3605.0
    df.iloc[44, df.columns.get_loc("High")] = 3605.0
    df.iloc[44, df.columns.get_loc("Low")] = 3601.0
    df.iloc[44, df.columns.get_loc("Close")] = 3602.0
    sig = evaluate_ema9_21_fvg(df, cfg_cap, equity=10000.0)
    assert sig.direction == "NO TRADE"
    assert sig.checklist_reasons.get("fvg_confirmed") == "FVG_SL_ABOVE_MAX_CAP"


def test_fvg_fix2b_sl_floor_lifts_tight_stop_to_10_usd():
    # Build narrower setup where raw SL distance is ~$6.50, then confirm fvg_min_sl_usd=10.0 lifts SL dist to $10.00
    rows = [(3624.0, 3625.0, 3623.0, 3624.0)] * 30
    rows.extend([
        (3624.0, 3624.5, 3623.0, 3624.0),  # 30
        (3624.0, 3624.8, 3623.2, 3624.2),  # 31
        (3624.2, 3625.0, 3623.5, 3624.5),  # 32
        (3624.5, 3626.0, 3624.0, 3624.8),  # 33 <- swing high 3626.0
        (3624.8, 3625.0, 3623.0, 3623.2),  # 34
        (3623.2, 3623.8, 3621.8, 3622.0),  # 35
        (3622.0, 3623.2, 3621.0, 3621.5),  # 36
        (3621.5, 3622.5, 3620.5, 3621.0),  # 37
        (3621.0, 3621.8, 3619.5, 3620.0),  # 38 <- swing low 3619.5
        (3620.0, 3621.5, 3619.8, 3621.0),  # 39
        (3621.0, 3622.0, 3620.5, 3621.5),  # 40
        (3621.5, 3622.0, 3620.5, 3621.0),  # 41 (swing low confirmed)
        (3621.0, 3621.5, 3620.0, 3620.2),  # 42 (low=3620.0)
        (3620.2, 3620.5, 3617.5, 3618.0),  # 43 (MSS close < 3619.5)
        (3618.0, 3618.2, 3616.5, 3617.0),  # 44 (FVG [3618.2-3620.0], gap=1.8, swingH=3626.0 -> raw SL~3626.5, dist~8.3)
    ])
    idx = pd.date_range("2026-12-28 10:00", periods=len(rows), freq="5min", tz="UTC")
    df = pd.DataFrame(
        {"Open": [r[0] for r in rows], "High": [r[1] for r in rows], "Low": [r[2] for r in rows], "Close": [r[3] for r in rows], "Volume": [20000] * len(rows)},
        index=idx,
    )
    cfg_default = _make_cfg(fvg_min_sl_usd=0.0, fvg_max_sl_usd=0.0)
    sig_def = evaluate_ema9_21_fvg(df, cfg_default, equity=10000.0)
    assert sig_def.direction == "SHORT"
    assert (sig_def.sl - sig_def.entry) < 9.5

    cfg_fix2b = _make_cfg(fvg_min_sl_usd=10.0, fvg_max_sl_usd=20.0)
    sig_fix = evaluate_ema9_21_fvg(df, cfg_fix2b, equity=10000.0)
    assert sig_fix.direction == "SHORT"
    assert (sig_fix.sl - sig_fix.entry) == pytest.approx(10.0, abs=1e-3)
    assert sig_fix.r_multiple == 2.5
    assert sig_fix.tp < sig_fix.entry - 25.0


