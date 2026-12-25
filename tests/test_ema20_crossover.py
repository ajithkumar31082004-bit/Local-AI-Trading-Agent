"""Unit tests for EMA 20 Crossover strategy, Dynamic Trailing Stop, and Auto Trader."""

import pandas as pd
import pytest

from database.models import SignalType
from market_data.base import BaseMarketDataProvider, MarketDataResult, MarketDataMeta
from services.backtester import BacktestEngine
from services.ema20_runner import EMA20AutoTrader
from services.signal_engine import SignalEngine
from services.trailing_stop import DynamicTrailingStop
from strategies.ema20_crossover import EMA20CrossoverStrategy


def _make_5m_df(closes, spread_pct=0.005):
    n = len(closes)
    dates = pd.date_range("2026-01-05 09:30", periods=n, freq="5min")
    return pd.DataFrame(
        {
            "Open": closes,
            "High": [p * (1.0 + spread_pct) for p in closes],
            "Low": [p * (1.0 - spread_pct) for p in closes],
            "Close": closes,
            "Volume": [10000] * n,
        },
        index=dates,
    )


def test_ema20_insufficient_data_returns_no_signal():
    df = _make_5m_df([100.0] * 10)
    strat = EMA20CrossoverStrategy()
    sig = strat.generate_signal(df, "BTCUSD")
    assert sig.signal == SignalType.NO_SIGNAL


def test_ema20_signal_below_and_above_with_reverse_exit_metadata():
    # Stable at 100, then drop sharply below EMA20 -> SELL (SHORT)
    closes_down = [100.0] * 25 + [95.0]
    df_down = _make_5m_df(closes_down)
    strat = EMA20CrossoverStrategy(ema_period=20, timeframe="5m")
    sig_down = strat.generate_signal(df_down, "AAPL")
    assert sig_down.signal == SignalType.SELL
    assert sig_down.indicators["crossover"] is True
    assert sig_down.indicators["reverse_exit"] is True
    assert sig_down.indicators["timeframe"] == "5m"
    assert sig_down.suggested_stop_loss > 95.0

    # Rally sharply above EMA20 -> BUY (close SHORT, open LONG)
    closes_up = [100.0] * 25 + [95.0, 108.0]
    df_up = _make_5m_df(closes_up)
    sig_up = strat.generate_signal(df_up, "AAPL")
    assert sig_up.signal == SignalType.BUY
    assert sig_up.indicators["crossover"] is True
    assert sig_up.indicators["reverse_exit"] is True
    assert sig_up.suggested_stop_loss < 108.0


def test_ema20_registered_in_signal_engine():
    engine = SignalEngine()
    assert "EMA 20 Crossover (Reverse & Trail)" in engine.get_available_strategies()


def test_dynamic_trailing_stop_long_monotonic_and_breakeven():
    ts = DynamicTrailingStop(trailing_pct=2.0, use_atr=False, breakeven_trigger_pct=1.0)
    state = ts.create_state("LONG", entry_price=100.0)
    assert pytest.approx(state.stop_loss) == 98.0

    # Rally to 105 -> breakeven triggered and stop trails up to 102.9
    hit, _, state = ts.evaluate_and_update(state, candle_open=101.0, candle_high=105.0, candle_low=100.5)
    assert not hit
    assert state.breakeven_activated is True
    assert state.stop_loss == pytest.approx(102.9, abs=0.01)

    # Pullback to 103.5 does NOT loosen stop
    hit, _, state = ts.evaluate_and_update(state, candle_open=104.0, candle_high=104.0, candle_low=103.5)
    assert not hit
    assert state.stop_loss == pytest.approx(102.9, abs=0.01)

    # Drop through stop triggers exit at stop price
    hit, exit_price, _ = ts.evaluate_and_update(state, candle_open=103.2, candle_high=103.3, candle_low=102.0)
    assert hit
    assert exit_price == pytest.approx(102.9, abs=0.01)


def test_dynamic_trailing_stop_short_monotonic_and_atr():
    ts = DynamicTrailingStop(trailing_pct=2.0, atr_multiplier=1.5, use_atr=True, breakeven_trigger_pct=1.0)
    state = ts.create_state("SHORT", entry_price=100.0, current_atr=1.0)
    assert pytest.approx(state.stop_loss) == 101.5

    # Drop to 94 with ATR=1.0 -> stop trails down to 95.5 (locking in profit)
    hit, _, state = ts.evaluate_and_update(state, candle_open=99.0, candle_high=99.5, candle_low=94.0, current_atr=1.0)
    assert not hit
    assert state.breakeven_activated is True
    assert state.stop_loss == pytest.approx(95.5, abs=0.01)

    # Bounce to 95.0 does NOT raise stop back up
    hit, _, state = ts.evaluate_and_update(state, candle_open=94.5, candle_high=95.0, candle_low=94.2, current_atr=1.5)
    assert not hit
    assert state.stop_loss == pytest.approx(95.5, abs=0.01)

    # Spike above stop triggers exit
    hit, exit_price, _ = ts.evaluate_and_update(state, candle_open=95.0, candle_high=96.0, candle_low=94.9, current_atr=1.0)
    assert hit
    assert exit_price == pytest.approx(95.5, abs=0.01)


def test_auto_trader_reverse_exit_and_deduplication():
    strat = EMA20CrossoverStrategy(ema_period=20, timeframe="5m", use_atr_trailing=False, trailing_stop_pct=5.0)
    trader = EMA20AutoTrader(strategy=strat, order_quantity=10.0, fee_pct=0.0, slippage_pct=0.0)

    # 1. Close below EMA 20 -> OPEN_SHORT
    closes_1 = [100.0] * 25 + [95.0]
    df1 = _make_5m_df(closes_1)
    events1 = trader.process_candle_df(df1, "AAPL")
    assert [e.action for e in events1] == ["OPEN_SHORT"]
    assert trader.positions["AAPL"].side == "SHORT"

    # Re-polling the exact same candle must be ignored
    assert trader.process_candle_df(df1, "AAPL") == []

    # 2. Next 5m candle closes above EMA 20 -> CLOSE_SHORT then immediately OPEN_LONG
    closes_2 = closes_1 + [108.0]
    df2 = _make_5m_df(closes_2)
    events2 = trader.process_candle_df(df2, "AAPL")
    assert [e.action for e in events2] == ["CLOSE_SHORT", "OPEN_LONG"]
    assert trader.positions["AAPL"].side == "LONG"

    # 3. Next 5m candle closes back below EMA 20 -> CLOSE_LONG then immediately OPEN_SHORT
    closes_3 = closes_2 + [92.0]
    df3 = _make_5m_df(closes_3)
    events3 = trader.process_candle_df(df3, "AAPL")
    # Note: trailing stop might hit on the way down before reverse exit; either way position ends SHORT
    assert trader.positions["AAPL"].side == "SHORT"
    assert any(e.action == "CLOSE_LONG" for e in events3)
    assert events3[-1].action == "OPEN_SHORT"


def test_auto_trader_poll_once_uses_5m_interval():
    captured = {}

    class DummyProvider(BaseMarketDataProvider):
        @property
        def provider_name(self):
            return "dummy"

        def get_historical_ohlcv(self, symbol, period="6mo", interval="1d"):
            captured["symbol"] = symbol
            captured["period"] = period
            captured["interval"] = interval
            df = _make_5m_df([100.0] * 25 + [96.0])
            meta = MarketDataMeta(symbol=symbol, provider="dummy", interval=interval, row_count=len(df))
            return MarketDataResult(df=df, meta=meta)

        def get_latest_price(self, symbol):
            return 96.0

        def get_ticker_info(self, symbol):
            return {}

    trader = EMA20AutoTrader(data_provider=DummyProvider(), fee_pct=0.0, slippage_pct=0.0)
    events = trader.poll_once("ETH-USD", period="5d")
    assert captured == {"symbol": "ETH-USD", "period": "5d", "interval": "5m"}
    assert len(events) == 1
    assert events[0].action == "OPEN_SHORT"


def test_backtester_ema20_short_reverse_and_trailing_stop():
    # Oscillating 5m series: drop below EMA20, rally above, drop again
    closes = [100.0] * 25
    for _ in range(10):
        closes.append(closes[-1] - 1.5)
    for _ in range(15):
        closes.append(closes[-1] + 2.0)
    for _ in range(12):
        closes.append(closes[-1] - 2.0)

    df = _make_5m_df(closes, spread_pct=0.004)
    strat = EMA20CrossoverStrategy(ema_period=20, timeframe="5m", trailing_stop_pct=2.0, use_atr_trailing=False)
    engine = BacktestEngine(
        initial_capital=100000.0,
        fee_pct=0.05,
        slippage_pct=0.02,
        allow_short=True,
        use_trailing_stop=True,
        trailing_stop_pct=2.0,
        use_atr_trailing=False,
        breakeven_trigger_pct=0.5,
    )
    result = engine.run(strat, df, "TEST5M", warmup_period=22)

    assert result.total_trades >= 2
    sides = {t.side for t in result.trades}
    assert "SHORT" in sides
    assert "BUY" in sides
    assert len(result.equity_curve) == len(df) - 22
