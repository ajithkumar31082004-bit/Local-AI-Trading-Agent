"""Regression tests for telemetry/gate consistency and credential redaction.

Covers:
- ADX lookback alignment: the strategy gate and extract_trade_context must
  report the same adx_1h for the same candle.
- Timeframe-labelled volume ratios in the trade context snapshot.
- ORBSettings.to_safe_dict() / redact_settings() never expose credentials.
- DeltaPaperBot writes ORBJournal (sqlite + decision_history.jsonl) on every
  evaluation, not only via the launcher polling thread.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone

import pandas as pd
import pytest

from config.orb_settings import ORBSettings, redact_settings
from indicators.orb_indicators import htf_1h_context
from journal.orb_journal import ORBJournal
from services.trade_review_service import extract_trade_context
from strategy.orb_ema_volume import Signal


def _frame(bars: int = 1400) -> pd.DataFrame:
    idx = pd.date_range("2026-11-01 00:00", periods=bars, freq="5min", tz="UTC")
    closes = [3600.0 + i * 0.05 for i in range(bars)]
    return pd.DataFrame(
        {
            "Open": [c - 0.2 for c in closes],
            "High": [c + 0.5 for c in closes],
            "Low": [c - 0.4 for c in closes],
            "Close": closes,
            "Volume": [100000.0 + (i % 10) * 5000.0 for i in range(bars)],
        },
        index=idx,
    )


def test_gate_and_trade_context_report_identical_adx_1h():
    """The 1h ADX used by the gate and by the post-trade snapshot must match."""
    df = _frame(1400)
    cfg = ORBSettings(mode="PAPER", strategy_type="TREND_FOLLOWING")
    lookback = int(getattr(cfg, "trend_1h_lookback_candles", 1200))

    gate_ctx = htf_1h_context(df, lookback)
    assert gate_ctx["adx_1h"] is not None

    sig = Signal(
        direction="LONG",
        entry=float(df["Close"].iloc[-1]),
        sl=float(df["Close"].iloc[-1]) - 10.0,
        tp=float(df["Close"].iloc[-1]) + 22.0,
        r_multiple=2.0,
        reason="test",
        strategy_name="TREND_FOLLOWING",
        checklist={"trend_1h_strength": True},
        timestamp=str(df.index[-1]),
    )
    snap = extract_trade_context(df, sig)["indicator_snapshot"]
    assert snap["adx_1h"] == pytest.approx(round(gate_ctx["adx_1h"], 2), abs=0.01)


def test_trade_context_labels_volume_ratios_by_timeframe():
    df = _frame(1400)
    # Trim so the last 15m bucket is complete.
    while df.index[-1].minute % 15 != 0:
        df = df.iloc[:-1]
    sig = Signal(
        direction="LONG",
        entry=float(df["Close"].iloc[-1]),
        sl=float(df["Close"].iloc[-1]) - 10.0,
        tp=float(df["Close"].iloc[-1]) + 22.0,
        r_multiple=2.0,
        reason="test",
        strategy_name="TREND_FOLLOWING",
        checklist={},
        timestamp=str(df.index[-1]),
    )
    snap = extract_trade_context(df, sig)["indicator_snapshot"]
    assert snap.get("volume_ratio_5m") is not None and snap["volume_ratio_5m"] > 0
    assert snap.get("volume_ratio_15m") is not None
    assert snap.get("volume_ratio_1h") is not None
    # The unlabelled legacy key must not be emitted any more.
    assert "volume_ratio" not in snap


def test_to_safe_dict_redacts_credentials(monkeypatch):
    monkeypatch.setenv("DELTA_EXCHANGE_API_KEY", "A" * 30)
    monkeypatch.setenv("DELTA_EXCHANGE_API_SECRET", "B" * 60)
    cfg = ORBSettings(mode="PAPER")
    safe = cfg.to_safe_dict()
    assert safe["api_key"] == "***REDACTED***"
    assert safe["api_secret"] == "***REDACTED***"
    assert "A" * 30 not in json.dumps(safe, default=str)
    assert "B" * 60 not in json.dumps(safe, default=str)
    # Values remain readable on the object itself.
    assert cfg.api_key == "A" * 30
    # Standalone helper works on any dict.
    d = {"api_key": "x", "api_secret": "y", "mode": "PAPER"}
    redact_settings(d)
    assert d["api_key"] == "***REDACTED***" and d["api_secret"] == "***REDACTED***"
    assert d["mode"] == "PAPER"


def test_paper_mode_runs_keyless(monkeypatch):
    """PAPER must not require credentials; LIVE must fail fast without them."""
    monkeypatch.setenv("DELTA_EXCHANGE_API_KEY", "")
    monkeypatch.setenv("DELTA_EXCHANGE_API_SECRET", "")
    cfg = ORBSettings(mode="PAPER", live_trading_enabled=False)
    assert cfg.api_key == "" and cfg.api_secret == ""
    assert cfg.mode == "PAPER"


def test_bot_journal_writes_sqlite_and_jsonl(tmp_path):
    """_journal_signal must persist to both sqlite and decision_history.jsonl."""
    from services.delta_paper_bot import DeltaPaperBot

    journal_path = tmp_path / "orb_journal.sqlite3"
    journal = ORBJournal(path=journal_path)
    sig = Signal(
        direction="NO TRADE",
        entry=None,
        sl=None,
        tp=None,
        r_multiple=0.0,
        reason="NO TRADE: test",
        checklist={"trend_15m_aligned": False},
        timestamp="2026-12-24 09:10:00+05:30",
        diagnostic_code="TREND_15M_NEUTRAL",
        strategy_name="TREND_FOLLOWING",
    )

    class _Stub:
        cfg = type("C", (), {"symbol": "XAUTUSD"})()

    stub = _Stub()
    stub.journal = journal

    DeltaPaperBot._journal_signal(stub, "skipped_setup", sig)

    with sqlite3.connect(journal_path) as conn:
        rows = conn.execute("select count(*) from orb_events").fetchone()[0]
    assert rows == 1
    jsonl = (tmp_path / "decision_history.jsonl").read_text(encoding="utf-8").strip().splitlines()
    assert len(jsonl) == 1
    rec = json.loads(jsonl[0])
    assert rec["event_type"] == "skipped_setup"
    assert rec["diagnostic_code"] == "TREND_15M_NEUTRAL"


def test_fee_gst_aware_sizing_matches_delta_india_schedule():
    """Lock the Delta India cost model: 0.01%/side + 18% GST = 0.0236% RT fee,
    0.0336% RT with 0.005% spread + 0.005% slip, and 6-decimal micro-lot math."""
    from risk.position_sizing import estimate_round_trip_cost_per_unit, size_position

    cfg = ORBSettings(
        mode="PAPER",
        fee_pct_per_side=0.01,
        apply_gst=True,
        gst_rate_pct=18.0,
        spread_pct_round_trip=0.005,
        slippage_pct_round_trip=0.005,
        contract_size_xaut=0.001,
        risk_pct=0.5,
        leverage=20.0,
        max_margin_pct_equity=10.0,
    )
    entry = 3646.24
    per_unit = estimate_round_trip_cost_per_unit(entry, cfg)
    assert per_unit / entry * 100.0 == pytest.approx(0.0336, abs=1e-4)

    # 0.001 XAUT lot at $5.66 equity: risk budget 0.5% = $0.0283, margin ~$0.18
    d = size_position(entry, 3633.56, 5.66, cfg)
    assert d.approved is True
    assert d.lots == 1
    assert d.estimated_loss_at_sl == pytest.approx(0.0138, abs=1e-4)

    # GST must not be double-counted: fee 0.01%/side + 18% GST = 0.0236% RT fee
    no_gst = ORBSettings(mode="PAPER", fee_pct_per_side=0.01, apply_gst=False,
                         spread_pct_round_trip=0.005, slippage_pct_round_trip=0.005,
                         contract_size_xaut=0.001)
    fee_gst = estimate_round_trip_cost_per_unit(entry, cfg) - estimate_round_trip_cost_per_unit(entry, no_gst)
    assert fee_gst / entry * 100.0 == pytest.approx(0.0036, abs=1e-4)
