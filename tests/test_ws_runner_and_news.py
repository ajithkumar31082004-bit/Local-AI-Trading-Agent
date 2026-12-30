"""Unit tests for Phase 2 WebSocket feed extensions and fail-open USD news blackout cache."""

import json
from datetime import datetime, timezone
from unittest.mock import patch, MagicMock
import pandas as pd

from market_data.delta_live_feed import DeltaLiveMarketDataFeed
from market_data.news_provider import USDHighImpactNewsCache


def _make_feed():
    return DeltaLiveMarketDataFeed(symbol="XAUTUSD", product_id=131253)


def test_candlestick_1m_completion_and_buffer():
    feed = _make_feed()
    base_ts = 1767000000  # epoch seconds
    bar1 = {
        "type": "candlestick_1m",
        "symbol": "XAUTUSD",
        "candle_start_time": base_ts * 1_000_000,
        "open": 3550.0,
        "high": 3551.0,
        "low": 3549.5,
        "close": 3550.2,
        "volume": 120.0,
    }
    bar2 = {
        "type": "candlestick_1m",
        "symbol": "XAUTUSD",
        "candle_start_time": (base_ts + 60) * 1_000_000,
        "open": 3550.2,
        "high": 3550.8,
        "low": 3549.8,
        "close": 3550.4,
        "volume": 95.0,
    }
    feed._handle_raw_message(json.dumps(bar1), now_epoch=1000.0)
    assert feed.get_completed_1m_candles().empty
    feed._handle_raw_message(json.dumps(bar2), now_epoch=1060.0)
    df1 = feed.get_completed_1m_candles()
    assert len(df1) == 1
    assert float(df1["Close"].iloc[0]) == 3550.2
    assert feed.is_candle_complete(base_ts, timeframe="1m") is True


def test_l2_orderbook_spread_obi_and_pretrade_gate():
    feed = _make_feed()
    book_msg = {
        "type": "l2_orderbook",
        "symbol": "XAUTUSD",
        "buy": [
            {"limit_price": "3549.00", "size": 5},
            {"limit_price": "3550.00", "size": 15},  # best bid (unsorted order test)
        ],
        "sell": [
            {"limit_price": "3551.00", "size": 10},
            {"limit_price": "3550.50", "size": 10},  # best ask (unsorted order test)
        ],
    }
    feed._handle_raw_message(json.dumps(book_msg), now_epoch=2000.0)
    snap = feed.get_microstructure_snapshot(now_epoch=2001.0)
    assert snap["best_bid"] == 3550.0
    assert snap["best_ask"] == 3550.5
    # spread_bps = 0.5 / 3550.25 * 10000 = ~1.408 bps; obi_top5 = (20-20)/40 = 0.0
    assert 1.3 < snap["spread_bps"] < 1.5
    assert snap["obi_top5"] == 0.0

    ok, reason, _ = feed.check_spread_gate(max_spread_bps=5.0, max_book_age_sec=5.0, now_epoch=2001.0)
    assert ok is True
    assert "SPREAD_OK" in reason

    # Wide spread blocked
    ok_wide, reason_wide, _ = feed.check_spread_gate(max_spread_bps=1.0, max_book_age_sec=5.0, now_epoch=2001.0)
    assert ok_wide is False
    assert "spread too wide" in reason_wide

    # Stale book blocked
    ok_stale, reason_stale, _ = feed.check_spread_gate(max_spread_bps=5.0, max_book_age_sec=5.0, now_epoch=2010.0)
    assert ok_stale is False
    assert "stale" in reason_stale


def test_ws_health_requires_consecutive_frames_and_detects_staleness():
    feed = _make_feed()
    feed._ws_connected = True
    assert feed.is_ws_healthy(stale_seconds=15.0, now_epoch=100.0) is False

    feed._handle_raw_message(json.dumps({"type": "pong"}), now_epoch=100.0)
    assert feed.is_ws_healthy(stale_seconds=15.0, min_healthy_frames=2, now_epoch=101.0) is False

    feed._handle_raw_message(json.dumps({"type": "pong"}), now_epoch=102.0)
    assert feed.is_ws_healthy(stale_seconds=15.0, min_healthy_frames=2, now_epoch=110.0) is True
    assert feed.is_ws_healthy(stale_seconds=15.0, min_healthy_frames=2, now_epoch=125.0) is False


def test_reconnect_rest_gap_fill_merges_missing_bars():
    feed = _make_feed()
    idx_existing = pd.date_range("2026-12-30 00:00", periods=2, freq="5min", tz="UTC")
    feed._completed_5m = pd.DataFrame(
        {"Open": [3550, 3551], "High": [3552, 3553], "Low": [3549, 3550], "Close": [3551, 3552], "Volume": [100, 110]},
        index=idx_existing,
    )
    idx_full = pd.date_range("2026-12-30 00:00", periods=4, freq="5min", tz="UTC")
    fresh_df = pd.DataFrame(
        {"Open": [3550, 3551, 3552, 3553], "High": [3552, 3553, 3554, 3555], "Low": [3549, 3550, 3551, 3552], "Close": [3551, 3552, 3553, 3554], "Volume": [100, 110, 120, 130]},
        index=idx_full,
    )
    with patch("market_data.delta_live_feed.fetch_5m_candles", return_value=fresh_df):
        added = feed._backfill_5m_gap()
    assert added == 2
    assert len(feed.get_completed_5m_candles()) == 4


def test_usd_news_cache_filters_high_impact_and_fails_open(tmp_path):
    cache_file = tmp_path / "news_cache.json"
    cache = USDHighImpactNewsCache(cache_path=str(cache_file), refresh_hours=6.0, max_stale_hours=48.0)

    # Missing cache -> fail-open
    blocked, reason = cache.is_blacked_out(datetime(2026, 12, 30, 13, 30, tzinfo=timezone.utc), buffer_minutes=15)
    assert blocked is False
    assert "fail-open" in reason

    sample_payload = [
        {"title": "CPI y/y", "country": "USD", "impact": "High", "date": "2026-12-30T13:30:00Z"},
        {"title": "Minor speech", "country": "USD", "impact": "Low", "date": "2026-12-30T15:00:00Z"},
        {"title": "ECB Rate", "country": "EUR", "impact": "High", "date": "2026-12-30T12:00:00Z"},
    ]
    mock_resp = MagicMock(status_code=200)
    mock_resp.json.return_value = sample_payload
    base_epoch = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc).timestamp()

    with patch("market_data.news_provider.requests.get", return_value=mock_resp):
        refreshed = cache.refresh_if_needed(force=True, now_epoch=base_epoch)
    assert refreshed is True
    assert cache.get_cache_summary()["event_count"] == 1

    # Inside +/-15m of CPI -> blocked
    b_in, r_in = cache.is_blacked_out(datetime(2026, 12, 30, 13, 20, tzinfo=timezone.utc), buffer_minutes=15)
    assert b_in is True
    assert "CPI y/y" in r_in

    # Outside +/-15m -> allowed
    b_out, _ = cache.is_blacked_out(datetime(2026, 12, 30, 14, 0, tzinfo=timezone.utc), buffer_minutes=15)
    assert b_out is False

    # Stale cache (>48h) -> fail-open
    b_stale, r_stale = cache.is_blacked_out(datetime(2027, 1, 2, 13, 30, tzinfo=timezone.utc), buffer_minutes=15)
    assert b_stale is False
    assert "fail-open" in r_stale

    # Network error -> fail-open (never raises)
    with patch("market_data.news_provider.requests.get", side_effect=RuntimeError("timeout")):
        assert cache.refresh_if_needed(force=True, now_epoch=base_epoch + 99999) is False


def test_ws_error_frame_not_counted_healthy_and_rest_l2_refresh():
    feed = _make_feed()
    feed._ws_connected = True
    feed._handle_raw_message(
        json.dumps({"type": "error", "message": "Subscription forbidden: Invalid channel array"}),
        now_epoch=500.0,
    )
    assert feed.is_ws_healthy(stale_seconds=15.0, min_healthy_frames=1, now_epoch=501.0) is False
    assert "Invalid channel array" in (feed._last_error or "")

    mock_resp = MagicMock(status_code=200)
    mock_resp.json.return_value = {
        "success": True,
        "result": {
            "symbol": "XAUTUSD",
            "buy": [{"size": 3000, "price": "3547.00"}, {"size": 2000, "price": "3546.99"}],
            "sell": [{"size": 1000, "price": "3547.05"}, {"size": 1000, "price": "3547.10"}],
        },
    }
    with patch("market_data.delta_live_feed.requests.get", return_value=mock_resp):
        ok = feed.refresh_l2_orderbook_rest(depth=5)
    assert ok is True
    snap = feed.get_microstructure_snapshot()
    assert snap["best_bid"] == 3547.00
    assert snap["best_ask"] == 3547.05
    assert snap["spread_bps"] > 0
    assert snap["obi_top5"] > 0

