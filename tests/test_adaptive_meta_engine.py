"""Tests for modular dynamic strategy selection, Bayesian meta-learning, and self-retraining."""
from datetime import datetime, timedelta, timezone
import json
import sys
from types import SimpleNamespace
import pandas as pd
import pytest

from config.orb_settings import ORBSettings
from journal.trade_analysis import TradeAnalysisJournal
from regime.market_regime import MarketRegime, RegimeDetectionResult
from services.adaptive_meta_engine import (
    AdaptiveStrategyMetaLearner,
    DEFAULT_STRATEGY_REGISTRY,
    select_adaptive_signal,
)
from strategy.orb_ema_volume import Signal
from tests.fixtures.synthetic_market_data import create_synthetic_bearish_continuation_df


def _closed_trade(strategy_name: str, realized_r: float, idx: int) -> dict:
    t0 = datetime(2026, 11, 1, tzinfo=timezone.utc) + timedelta(hours=idx)
    return {
        "id": idx,
        "status": "CLOSED",
        "strategy_name": strategy_name,
        "realized_r": realized_r,
        "net_pnl_usd": realized_r * 0.05,
        "risk_usd": 0.05,
        "entry_timestamp": t0.isoformat(),
        "exit_timestamp": (t0 + timedelta(minutes=30)).isoformat(),
    }


def test_meta_learner_disables_negative_edge_defaults_and_suspends_losers(tmp_path):
    cfg = ORBSettings(state_path=tmp_path / "risk.json", journal_path=tmp_path / "j.sqlite3")
    state_file = tmp_path / "adaptive_meta_state.json"
    learner = AdaptiveStrategyMetaLearner(cfg=cfg, state_path=state_file)

    # Negative-edge historical strategies must start suspended out of the box (0 trades needed)
    assert learner.is_suspended("BB_RSI_MEAN_REVERSION")[0] is True
    assert learner.get_strategy_weight("BB_RSI_MEAN_REVERSION") == 0.0
    assert learner.is_suspended("LIQUIDITY_SWEEP")[0] is True
    assert learner.get_strategy_weight("LIQUIDITY_SWEEP") == 0.0
    assert learner.is_suspended("ATR_COMPRESSION_BREAKOUT")[0] is True
    assert learner.get_strategy_weight("ATR_COMPRESSION_BREAKOUT") == 0.0
    assert learner.is_suspended("VWAP_EMA")[0] is True
    assert learner.get_strategy_weight("VWAP_EMA") == 0.0
    assert learner.is_suspended("ORB")[0] is True
    assert learner.is_suspended("HTF_SWING_BREAKOUT")[0] is True
    assert DEFAULT_STRATEGY_REGISTRY["HTF_SWING_BREAKOUT"].self_regime_gated is True
    assert MarketRegime.UNCERTAIN in DEFAULT_STRATEGY_REGISTRY["TREND_FOLLOWING"].allowed_regimes

    trades = []
    for i in range(6):
        trades.append(_closed_trade("ORB", -1.0, i))
    for i in range(6, 11):
        trades.append(_closed_trade("HTF_SWING_BREAKOUT", 2.0 if i % 2 == 0 else -0.5, i))
    for i in range(11, 15):
        trades.append(_closed_trade("TREND_FOLLOWING", 1.5, i))

    state = learner.update_from_trades(trades, save=True)
    assert state_file.exists()

    # Negative-edge defaults remain suspended when trades_seen == 0
    assert state.strategy_stats["BB_RSI_MEAN_REVERSION"]["suspended"] is True
    assert state.strategy_stats["LIQUIDITY_SWEEP"]["suspended"] is True

    # Verify _load_state enforces registry default suspension even over stale on-disk JSON (trades_seen=0)
    stale_payload = json.loads(state_file.read_text(encoding="utf-8"))
    stale_payload["strategy_stats"]["ATR_COMPRESSION_BREAKOUT"].update({"suspended": False, "meta_weight": 0.9, "trades_seen": 0})
    state_file.write_text(json.dumps(stale_payload), encoding="utf-8")
    reloaded = AdaptiveStrategyMetaLearner(cfg=cfg, state_path=state_file)
    assert reloaded.is_suspended("ATR_COMPRESSION_BREAKOUT")[0] is True
    assert reloaded.get_strategy_weight("ATR_COMPRESSION_BREAKOUT") == 0.0

    orb_stats = state.strategy_stats["ORB"]
    assert orb_stats["suspended"] is True
    assert orb_stats["meta_weight"] == 0.0
    assert learner.is_suspended("ORB")[0] is True

    htf_stats = state.strategy_stats["HTF_SWING_BREAKOUT"]
    assert htf_stats["suspended"] is True
    assert htf_stats["meta_weight"] == 0.0
    trend_stats = state.strategy_stats["TREND_FOLLOWING"]
    assert trend_stats["suspended"] is False
    assert trend_stats["meta_weight"] > DEFAULT_STRATEGY_REGISTRY["TREND_FOLLOWING"].default_prior_weight
    assert trend_stats["meta_weight"] <= 1.50


def test_meta_learner_drawdown_raises_quality_floor_and_syncs_journal(tmp_path):
    db = tmp_path / "j.sqlite3"
    tj = TradeAnalysisJournal(path=db)
    for i in range(3):
        cid = f"LOSS_{i}"
        tj.record_trade_entry(
            client_order_id=cid,
            symbol="XAUTUSD",
            direction="LONG",
            strategy_name="TREND_FOLLOWING",
            entry_price=3600.0,
            stop_loss=3590.0,
            take_profit=3625.0,
            risk_usd=0.05,
        )
        tj.record_trade_exit(
            client_order_id=cid,
            exit_price=3590.0,
            exit_reason="STOP_LOSS",
            gross_pnl_usd=-0.05,
            fees_usd=0.0,
            net_pnl_usd=-0.05,
        )

    cfg = ORBSettings(state_path=tmp_path / "risk.json", journal_path=db, min_signal_quality_score=0.65)
    learner = AdaptiveStrategyMetaLearner(cfg=cfg, state_path=tmp_path / "meta.json")
    state = learner.sync_from_journal(journal=tj)

    assert state.strategy_stats["TREND_FOLLOWING"]["trades_seen"] == 3
    # Small early sample (<5 trades) must retain weight floor >= 0.92 so 0.80+ setups are not locked out
    assert state.strategy_stats["TREND_FOLLOWING"]["meta_weight"] >= 0.92
    # 3 consecutive -1R losses (-3R <= -2R) must tighten dynamic quality floor
    assert state.adapted_params["min_signal_quality_score"] == pytest.approx(0.73, abs=1e-6)


def test_select_adaptive_signal_respects_regime_suspension_and_conflicts(tmp_path, monkeypatch):
    cfg = ORBSettings(state_path=tmp_path / "risk.json", min_signal_quality_score=0.60)
    learner = AdaptiveStrategyMetaLearner(cfg=cfg, state_path=tmp_path / "meta.json")

    # Suspend BB_RSI_MEAN_REVERSION via negative history, keep HTF & TREND active
    learner.update_from_trades([_closed_trade("TREND_FOLLOWING", 1.5, i) for i in range(4)])

    df = create_synthetic_bearish_continuation_df(continuation_vol=180000.0)
    res = select_adaptive_signal(df, cfg=cfg, meta_learner=learner)

    assert res.regime_result.regime == MarketRegime.TRENDING_BEARISH
    assert res.decision == "ADAPTIVE_TRADE_SELECTED"
    assert res.winning_signal.direction == "SHORT"
    assert "meta_weight" in (res.winning_signal.checklist_reasons or {})
    assert "meta_regime" in (res.winning_signal.checklist_reasons or {})

    # Now mock conflicting LONG + SHORT under VOLATILE_BREAKOUT -> must reject safely
    monkeypatch.setattr(
        "services.adaptive_meta_engine.detect_market_regime",
        lambda f, c: RegimeDetectionResult(
            regime=MarketRegime.VOLATILE_BREAKOUT,
            confidence=0.90,
            allowed_strategies=["ORB", "ATR_COMPRESSION_BREAKOUT", "HTF_SWING_BREAKOUT"],
            disallowed_strategies=[],
            rationale="Mock volatile breakout",
            metrics={},
        ),
    )
    fake_registry = {
        "ORB": DEFAULT_STRATEGY_REGISTRY["ORB"].__class__(
            name="ORB",
            evaluator=lambda f, c: Signal("LONG", 3650.0, 3640.0, 3675.0, 2.5, "Long ORB", {}, strategy_name="ORB", quality_score=0.85),
            allowed_regimes=(MarketRegime.VOLATILE_BREAKOUT,),
        ),
        "ATR_COMPRESSION_BREAKOUT": DEFAULT_STRATEGY_REGISTRY["ATR_COMPRESSION_BREAKOUT"].__class__(
            name="ATR_COMPRESSION_BREAKOUT",
            evaluator=lambda f, c: Signal("SHORT", 3650.0, 3660.0, 3625.0, 2.5, "Short ATR", {}, strategy_name="ATR_COMPRESSION_BREAKOUT", quality_score=0.85),
            allowed_regimes=(MarketRegime.VOLATILE_BREAKOUT,),
        ),
    }
    conflict_learner = AdaptiveStrategyMetaLearner(cfg=cfg, state_path=tmp_path / "c.json", registry=fake_registry)
    conflict_res = select_adaptive_signal(df, cfg=cfg, meta_learner=conflict_learner)
    assert conflict_res.decision == "CONFLICT_REJECTED"
    assert conflict_res.winning_signal.direction == "NO TRADE"
    assert conflict_res.winning_signal.diagnostic_code == "CONFLICTING_SIGNALS"

    # Under UNCERTAIN (low confidence), self-confirming TREND_FOLLOWING is still permitted while RANGING blocks it
    monkeypatch.setattr(
        "services.adaptive_meta_engine.detect_market_regime",
        lambda f, c: RegimeDetectionResult(
            regime=MarketRegime.UNCERTAIN,
            confidence=0.45,
            allowed_strategies=[],
            disallowed_strategies=[],
            rationale="Mock uncertain regime",
            metrics={},
        ),
    )
    unc_res = select_adaptive_signal(df, cfg=cfg, meta_learner=learner)
    assert unc_res.decision == "ADAPTIVE_TRADE_SELECTED"
    assert unc_res.winning_signal.strategy_name == "TREND_FOLLOWING"

    monkeypatch.setattr(
        "services.adaptive_meta_engine.detect_market_regime",
        lambda f, c: RegimeDetectionResult(
            regime=MarketRegime.RANGING,
            confidence=0.80,
            allowed_strategies=[],
            disallowed_strategies=["TREND_FOLLOWING"],
            rationale="Mock ranging regime",
            metrics={},
        ),
    )
    rng_res = select_adaptive_signal(df, cfg=cfg, meta_learner=learner)
    assert rng_res.decision == "NO_ELIGIBLE_SIGNAL"
    assert ("TREND_FOLLOWING", "DISALLOWED_IN_RANGING") in rng_res.rejected_strategies


def test_self_retrain_enforces_bounds_and_oos_hysteresis(tmp_path, monkeypatch):
    cfg = ORBSettings(state_path=tmp_path / "risk.json", max_trades_per_day=2)
    learner = AdaptiveStrategyMetaLearner(cfg=cfg, state_path=tmp_path / "meta.json")

    # Insufficient bars skips cleanly
    short_df = create_synthetic_bearish_continuation_df()[:100]
    skip_rep = learner.self_retrain(short_df)
    assert skip_rep["status"] == "SKIPPED_INSUFFICIENT_DATA"
    assert skip_rep["promoted"] is False

    # Build 1000-bar frame and mock run_backtest to verify bounded clamping & promotion hysteresis
    idx = pd.date_range("2026-10-01 00:00", periods=1000, freq="5min", tz="UTC")
    long_df = pd.DataFrame(
        {"Open": 3600.0, "High": 3605.0, "Low": 3595.0, "Close": 3601.0, "Volume": 1000.0},
        index=idx,
    )
    split_ts = long_df.index[int(len(long_df) * 0.60)]
    seen_adx = []

    def fake_run_backtest(candles, initial_equity=10000.0, cfg=None, chart_output_path=None, strategy_fn=None):
        # Probe strategy_fn? Wait: inspect candidate by calling dummy or checking sequence
        # Even simpler: return deterministic metrics keyed by call count / train vs val
        probe_sig = strategy_fn(candles.iloc[:2], cfg)
        assert probe_sig.direction == "NO TRADE"
        is_val = candles.index[-1] >= split_ts and len(candles) < 1000
        # Track invocation index (2 calls per candidate: train then val)
        seen_adx.append(len(seen_adx))
        cand_idx = (len(seen_adx) - 1) // 2
        if cand_idx == 0:
            # Current baseline params: PF 1.30, Exp 0.15
            return SimpleNamespace(
                trades=5,
                profit_factor=1.30,
                average_r=0.15,
                trade_log=[
                    {"entry_time": str(split_ts + timedelta(minutes=30)), "pnl_cash": 10.0, "r": 0.25},
                    {"entry_time": str(split_ts + timedelta(minutes=60)), "pnl_cash": -5.0, "r": -0.05},
                    {"entry_time": str(split_ts + timedelta(minutes=90)), "pnl_cash": 5.0, "r": 0.25},
                ],
            )
        # Candidate 1 (clamped bounds): clearly better IS and OOS -> should promote
        return SimpleNamespace(
            trades=6,
            profit_factor=1.80,
            average_r=0.45,
            trade_log=[
                {"entry_time": str(split_ts + timedelta(minutes=30)), "pnl_cash": 15.0, "r": 0.6},
                {"entry_time": str(split_ts + timedelta(minutes=60)), "pnl_cash": -4.0, "r": -0.1},
                {"entry_time": str(split_ts + timedelta(minutes=90)), "pnl_cash": 12.0, "r": 0.7},
            ],
        )

    monkeypatch.setattr("backtest.orb_backtest.run_backtest", fake_run_backtest)
    rep = learner.self_retrain(
        long_df,
        candidates=[
            {"min_adx_1h": 20.0, "min_vol_ratio": 1.0},
            {"min_adx_1h": 5.0, "min_vol_ratio": 9.9},  # extreme out-of-bounds -> must clamp to [18.0, 1.4]!
        ],
    )
    assert rep["promoted"] is True
    assert rep["status"] == "PROMOTED"
    assert rep["active_params"]["min_adx_1h"] == 18.0
    assert rep["active_params"]["min_vol_ratio"] == 1.4
    assert len(learner.state.retraining_history) == 1


def test_cli_meta_retrain_smoke(tmp_path, monkeypatch, capsys):
    csv_path = tmp_path / "sample.csv"
    df = create_synthetic_bearish_continuation_df()[:120]
    df.to_csv(csv_path, index_label="timestamp")

    import cli
    monkeypatch.setenv("ORB_JOURNAL_PATH", str(tmp_path / "j.sqlite3"))
    monkeypatch.setenv("ADAPTIVE_META_STATE_PATH", str(tmp_path / "meta.json"))
    monkeypatch.setattr(sys, "argv", ["cli.py", "meta-retrain", "--csv", str(csv_path)])
    cli.main()
    out = capsys.readouterr().out
    assert "ADAPTIVE META-LEARNER & SELF-RETRAINING REPORT" in out
    assert "HTF_SWING_BREAKOUT" in out


def test_meta_learner_respects_adaptive_meta_start_at_epoch_cutoff(tmp_path):
    """Legacy losses prior to adaptive_meta_start_at must not suspend a strategy after a code upgrade."""
    t_old = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
    t_epoch = datetime(2026, 12, 5, 17, 30, tzinfo=timezone.utc)
    db = tmp_path / "j_epoch.sqlite3"
    tj = TradeAnalysisJournal(path=db)

    for i in range(6):
        cid = f"LEGACY_{i}"
        ts = (t_old + timedelta(hours=i)).isoformat()
        tj.record_trade_entry(
            client_order_id=cid,
            entry_timestamp=ts,
            symbol="XAUTUSD",
            direction="LONG",
            strategy_name="TREND_FOLLOWING",
            entry_price=3650.0,
            stop_loss=3640.0,
            take_profit=3675.0,
            risk_usd=0.05,
        )
        tj.record_trade_exit(
            client_order_id=cid,
            exit_timestamp=(t_old + timedelta(hours=i, minutes=30)).isoformat(),
            exit_price=3640.0,
            exit_reason="STOP_LOSS",
            gross_pnl_usd=-0.05,
            fees_usd=0.0,
            net_pnl_usd=-0.05,
        )

    # One winning post-epoch trade after 17:30 UTC
    tj.record_trade_entry(
        client_order_id="NEW_1",
        entry_timestamp=(t_epoch + timedelta(hours=1)).isoformat(),
        symbol="XAUTUSD",
        direction="LONG",
        strategy_name="TREND_FOLLOWING",
        entry_price=3750.0,
        stop_loss=3730.0,
        take_profit=3795.0,
        risk_usd=0.05,
    )
    tj.record_trade_exit(
        client_order_id="NEW_1",
        exit_timestamp=(t_epoch + timedelta(hours=2)).isoformat(),
        exit_price=3795.0,
        exit_reason="TAKE_PROFIT",
        gross_pnl_usd=0.10,
        fees_usd=0.0,
        net_pnl_usd=0.10,
    )

    cfg = ORBSettings(
        state_path=tmp_path / "risk.json",
        journal_path=db,
        adaptive_meta_start_at=t_epoch.isoformat(),
    )
    learner = AdaptiveStrategyMetaLearner(cfg=cfg, state_path=tmp_path / "meta_epoch.json")
    state = learner.sync_from_journal(journal=tj)

    tf_stats = state.strategy_stats["TREND_FOLLOWING"]
    assert tf_stats["trades_seen"] == 1
    assert tf_stats["suspended"] is False
    assert tf_stats["meta_weight"] > 1.0
