"""Unit tests for the real-time read-only live dashboard backend, auth, and HTML shell."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from services.live_dashboard import (
    LIVE_DASHBOARD_HTML,
    _clear_caches,
    _fetch_ticker_cached,
    build_live_dashboard_snapshot,
    parse_filter_outcomes,
)


def _init_db(db_path: Path, rows: list[dict]) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db_path)
    con.execute(
        """
        CREATE TABLE trade_analysis (
            id INTEGER PRIMARY KEY,
            entry_timestamp TEXT,
            exit_timestamp TEXT,
            candle_timestamp TEXT,
            strategy_name TEXT,
            direction TEXT,
            status TEXT,
            entry_price REAL,
            actual_entry_price REAL,
            stop_loss REAL,
            take_profit REAL,
            lots INTEGER,
            risk_usd REAL,
            exit_price REAL,
            exit_reason TEXT,
            gross_pnl_usd REAL,
            fees_usd REAL,
            net_pnl_usd REAL,
            realized_r REAL,
            hold_minutes REAL,
            outcome_label TEXT,
            signal_reason TEXT
        )
        """
    )
    for r in rows:
        cols = list(r.keys())
        placeholders = ",".join("?" for _ in cols)
        con.execute(f"INSERT INTO trade_analysis ({','.join(cols)}) VALUES ({placeholders})", [r[c] for c in cols])
    con.commit()
    con.close()


def test_build_snapshot_computes_metrics_and_scrubs_secrets(tmp_path):
    _clear_caches()
    env_file = tmp_path / ".env.ema20_live"
    env_file.write_text(
        "\n".join(
            [
                "DELTA_EXCHANGE_API_KEY=SUPER_SECRET_KEY_1234567890",
                "DELTA_EXCHANGE_API_SECRET=ULTRA_SECRET_VALUE_9876543210",
                "TELEGRAM_BOT_TOKEN=BOT_TOKEN_SHOULD_NOT_LEAK",
                "ALLOW_HIGH_RISK_PCT=true",
                "ORB_MAX_RISK_PCT=10.0",
                "ORB_MAX_MARGIN_PCT_EQUITY=30.0",
                "ORB_MAX_LIVE_LOTS=48",
                "ORB_DAILY_LOSS_LIMIT_PCT=10.0",
                "ENABLE_MULTI_STAGE_EXITS=true",
                "EXIT_TRAIL_MODE=PROFIT_LOCK",
                "PROFIT_LOCK_TRIGGER_R=1.5",
                "PROFIT_LOCK_R=0.75",
                "EMA20_FIXED_SL_USD=10.0",
            ]
        )
    )

    ema20_db = tmp_path / "ema20.sqlite3"
    _init_db(
        ema20_db,
        [
            {
                "id": 13,
                "entry_timestamp": "2026-12-30T07:10:00+00:00",
                "exit_timestamp": "2026-12-30T11:57:00+00:00",
                "candle_timestamp": "2026-12-30 07:05:00+00:00",
                "strategy_name": "EMA20_CROSSOVER",
                "direction": "SHORT",
                "status": "CLOSED",
                "entry_price": 3560.8,
                "actual_entry_price": 3560.8,
                "stop_loss": 3570.75,
                "take_profit": 3531.51,
                "lots": 9,
                "risk_usd": 0.1009,
                "exit_price": 3531.41,
                "exit_reason": "TAKE_PROFIT",
                "gross_pnl_usd": 0.2645,
                "fees_usd": 0.0075,
                "net_pnl_usd": 0.2570,
                "realized_r": 2.547,
                "hold_minutes": 287.6,
                "outcome_label": "WIN",
                "signal_reason": "Step 1 test trade",
            },
            {
                "id": 14,
                "entry_timestamp": "2026-12-30T15:35:00+00:00",
                "exit_timestamp": "2026-12-30T17:06:00+00:00",
                "candle_timestamp": "2026-12-30 15:30:00+00:00",
                "strategy_name": "EMA20_CROSSOVER",
                "direction": "SHORT",
                "status": "CLOSED",
                "entry_price": 3540.07,
                "actual_entry_price": 3540.07,
                "stop_loss": 3549.64,
                "take_profit": 3510.43,
                "lots": 9,
                "risk_usd": 0.1008,
                "exit_price": 3519.87,
                "exit_reason": "EXCHANGE_CLOSED",
                "gross_pnl_usd": 0.1818,
                "fees_usd": 0.0075,
                "net_pnl_usd": 0.1743,
                "realized_r": 1.729,
                "hold_minutes": 91.0,
                "outcome_label": "WIN",
                "signal_reason": "Profit lock exit",
            },
        ],
    )

    paper_db = tmp_path / "paper.sqlite3"
    _init_db(
        paper_db,
        [
            {
                "id": 7,
                "strategy_name": "HTF_SWING_BREAKOUT",
                "direction": "LONG",
                "status": "OPEN",
                "entry_price": 3500.0,
                "stop_loss": 3480.0,
                "take_profit": 3540.0,
                "lots": 1,
                "outcome_label": "OPEN",
            },
            {
                "id": 25,
                "entry_timestamp": "2026-12-30T10:00:00+00:00",
                "exit_timestamp": "2026-12-30T11:00:00+00:00",
                "strategy_name": "EMA9_21_FVG",
                "direction": "SHORT",
                "status": "CLOSED",
                "entry_price": 3583.71,
                "actual_entry_price": 3583.71,
                "stop_loss": 3591.12,
                "take_profit": 3563.81,
                "lots": 1,
                "exit_price": 3591.12,
                "exit_reason": "STOP_LOSS",
                "gross_pnl_usd": -0.0074,
                "fees_usd": 0.0012,
                "net_pnl_usd": -0.0086,
                "realized_r": -1.004,
                "hold_minutes": 60.0,
                "outcome_label": "LOSS",
                "signal_reason": "FVG short",
            },
        ],
    )

    paper_both_db = tmp_path / "ema20_paper_both.sqlite3"
    _init_db(
        paper_both_db,
        [
            {
                "id": 1,
                "entry_timestamp": "2027-01-02T01:00:00+00:00",
                "exit_timestamp": "2027-01-02T02:00:00+00:00",
                "strategy_name": "EMA20_CROSSOVER",
                "direction": "SHORT",
                "status": "CLOSED",
                "entry_price": 3550.0,
                "actual_entry_price": 3550.0,
                "stop_loss": 3560.0,
                "take_profit": 3525.0,
                "lots": 2,
                "exit_price": 3525.0,
                "exit_reason": "TAKE_PROFIT",
                "gross_pnl_usd": 0.05,
                "fees_usd": 0.002,
                "net_pnl_usd": 0.048,
                "realized_r": 2.4,
                "hold_minutes": 60.0,
                "outcome_label": "WIN",
                "signal_reason": "Short test",
            },
            {
                "id": 2,
                "entry_timestamp": "2027-01-02T03:00:00+00:00",
                "exit_timestamp": "2027-01-02T03:30:00+00:00",
                "strategy_name": "EMA20_CROSSOVER",
                "direction": "LONG",
                "status": "CLOSED",
                "entry_price": 3540.0,
                "actual_entry_price": 3540.0,
                "stop_loss": 3530.0,
                "take_profit": 3565.0,
                "lots": 2,
                "exit_price": 3530.0,
                "exit_reason": "STOP_LOSS",
                "gross_pnl_usd": -0.02,
                "fees_usd": 0.002,
                "net_pnl_usd": -0.022,
                "realized_r": -1.1,
                "hold_minutes": 30.0,
                "outcome_label": "LOSS",
                "signal_reason": "Long test",
            },
        ],
    )

    ws_status = tmp_path / "ws_status.json"
    ws_status.write_text(json.dumps({"feed_mode": "WS", "ws_connected": True, "mark_price": 3517.25, "spread_bps": 0.06, "obi_top5": -0.88}))
    ws_news = tmp_path / "news.json"
    ws_news.write_text(json.dumps({"events": [{"title": "FOMC Minutes", "timestamp": "2099-12-30T19:00:00+00:00"}]}))

    snap = build_live_dashboard_snapshot(
        env_path=env_file,
        ema20_db=ema20_db,
        paper_db=paper_db,
        paper_both_db=paper_both_db,
        ws_db=tmp_path / "missing_ws.sqlite3",
        ws_status_path=ws_status,
        ws_news_path=ws_news,
        ema20_log=tmp_path / "missing.log",
        fetch_exchange=False,
        check_services=False,
    )

    serialized = json.dumps(snap)
    assert "SUPER_SECRET_KEY" not in serialized
    assert "ULTRA_SECRET_VALUE" not in serialized
    assert "BOT_TOKEN_SHOULD_NOT_LEAK" not in serialized
    assert snap["live_stats"]["closed"] == 2
    assert snap["live_stats"]["wins"] == 2
    assert snap["live_stats"]["total_r"] == pytest.approx(4.276, abs=0.001)
    assert snap["live_stats"]["net_usd"] == pytest.approx(0.4313, abs=0.0001)
    assert snap["paper_stats"]["closed"] == 1  # legacy HTF_SWING_BREAKOUT excluded
    assert len(snap["paper_fvg"]) == 1
    assert len(snap["paper_both"]) == 2
    assert snap["paper_both_stats"]["closed"] == 2
    assert snap["paper_both_stats"]["short_closed"] == 1
    assert snap["paper_both_stats"]["short_r"] == pytest.approx(2.4, abs=0.001)
    assert snap["paper_both_stats"]["long_closed"] == 1
    assert snap["paper_both_stats"]["long_r"] == pytest.approx(-1.1, abs=0.001)
    assert snap["ws_status"]["feed_mode"] == "WS"
    assert snap["config"]["max_live_lots"] == 48
    assert snap["config"]["exit_trail_mode"] == "PROFIT_LOCK"
    assert snap["next_news"]["title"] == "FOMC Minutes"


def test_missing_paper_both_db_returns_empty_safely(tmp_path):
    _clear_caches()
    env_file = tmp_path / ".env.ema20_live"
    env_file.write_text("ORB_MAX_RISK_PCT=5.0\n")
    snap = build_live_dashboard_snapshot(
        env_path=env_file,
        ema20_db=tmp_path / "missing_live.sqlite3",
        paper_db=tmp_path / "missing_paper.sqlite3",
        paper_both_db=tmp_path / "missing_paper_both.sqlite3",
        ws_db=tmp_path / "missing_ws.sqlite3",
        ws_status_path=tmp_path / "missing_ws.json",
        ws_news_path=tmp_path / "missing_news.json",
        ema20_log=tmp_path / "missing.log",
        fetch_exchange=False,
        check_services=False,
    )
    assert snap["paper_both"] == []
    assert snap["paper_both_stats"]["closed"] == 0
    assert snap["paper_both_stats"]["short_closed"] == 0
    assert snap["paper_both_stats"]["long_closed"] == 0



def test_parse_filter_outcomes_splits_step1_and_today(tmp_path):
    log_file = tmp_path / "ema20_live.log"
    log_file.write_text(
        "\n".join(
            [
                "Last Completed Candle: 2026-12-30 04:00:00+00:00",
                "  [FAIL] Ema20 Crossover (LOW_VOLATILITY_CHOP)",
                "Status: NO TRADE",
                "Last Completed Candle: 2026-12-30 06:00:00+00:00",
                "  [FAIL] Ema20 Crossover (OVEREXTENDED_BELOW_EMA20)",
                "Status: NO TRADE",
                "Last Completed Candle: 2026-12-30 06:05:00+00:00",
                "Status: SHORT",
            ]
        )
    )
    res = parse_filter_outcomes(
        log_file,
        today_ist_str="2026-12-30",
        step1_start_utc=datetime(2026, 12, 30, 5, 29, 0, tzinfo=timezone.utc),
    )
    assert dict(res["step1"]) == {"Overextended below EMA20": 1, "Passed": 1}
    assert dict(res["today_ist"]) == {
        "Low volatility chop": 1,
        "Overextended below EMA20": 1,
        "Passed": 1,
    }


def test_ticker_cache_avoids_repeat_upstream_calls():
    _clear_caches()
    mock_resp = MagicMock()
    mock_resp.json.return_value = {"result": {"mark_price": "3518.50", "spot_price": "3518.20", "quotes": {"best_bid": "3518.40", "best_ask": "3518.60"}}}
    mock_resp.raise_for_status.return_value = None

    with patch("services.live_dashboard.requests.get", return_value=mock_resp) as m_get:
        first = _fetch_ticker_cached("https://api.india.delta.exchange", ttl_sec=30.0)
        second = _fetch_ticker_cached("https://api.india.delta.exchange", ttl_sec=30.0)
        assert m_get.call_count == 1
        assert first["mark_price"] == 3518.5
        assert second["spread_bps"] == pytest.approx(0.57, abs=0.05)


def test_live_dashboard_html_uses_shared_auth_and_no_cdn():
    assert "paper_dash_api_key" in LIVE_DASHBOARD_HTML
    assert "/api/live/dashboard" in LIVE_DASHBOARD_HTML
    assert "https://cdn." not in LIVE_DASHBOARD_HTML
    assert "DELTA_EXCHANGE_API_KEY" not in LIVE_DASHBOARD_HTML
    assert "visibilitychange" in LIVE_DASHBOARD_HTML
