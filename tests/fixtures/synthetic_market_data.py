"""Reusable synthetic OHLCV market data fixtures for strategy and regression testing.

Consolidates duplicate candle generation logic across multi-strategy unit tests,
ensuring consistent market regime simulation, boundary test precision, and zero-drift test assertions.
"""

from typing import Optional
import pandas as pd


def create_synthetic_bearish_continuation_df(
    start: str = "2026-10-29 02:00",
    periods: int = 500,
    freq: str = "5min",
    tz: str = "Asia/Kolkata",
    base_close: float = 4100.0,
    slope: float = 0.8,
    base_vol: float = 100000.0,
    continuation_vol: float = 150000.0,
) -> pd.DataFrame:
    """Generate a clean 15m bearish trend with 5m pullback test and bearish rejection continuation.

    Default history is long enough for completed 1h ADX(14) warm-up (~40 hourly bars).
    """
    idx = pd.date_range(start, periods=periods, freq=freq, tz=tz)
    closes = [base_close - (i * slope) for i in range(periods)]
    opens = [c + 0.5 for c in closes]
    highs = [c + 2.0 for c in closes]
    lows = [c - 2.0 for c in closes]
    vols = [base_vol] * periods

    # Near the end, price rallies to test 5m EMA20 (pullback)
    pull_i = periods - 4
    closes[pull_i] = closes[pull_i - 1] + 5.0
    highs[pull_i] = closes[pull_i] + 4.0

    # Current bar: bearish continuation candle with upper rejection wick
    last = periods - 1
    opens[last] = closes[last - 1] + 1.0
    highs[last] = opens[last] + 3.0
    closes[last] = opens[last] - 4.0
    lows[last] = closes[last] - 0.5
    vols[last] = continuation_vol

    return pd.DataFrame(
        {"Open": opens, "High": highs, "Low": lows, "Close": closes, "Volume": vols},
        index=idx,
    )


def create_synthetic_bullish_continuation_df(
    start: str = "2026-10-29 02:00",
    periods: int = 500,
    freq: str = "5min",
    tz: str = "Asia/Kolkata",
    base_close: float = 3800.0,
    slope: float = 0.8,
    base_vol: float = 100000.0,
    continuation_vol: float = 150000.0,
) -> pd.DataFrame:
    """Generate a clean 15m bullish trend with 5m pullback test and bullish rejection continuation.

    Default history is long enough for completed 1h ADX(14) warm-up (~40 hourly bars).
    """
    idx = pd.date_range(start, periods=periods, freq=freq, tz=tz)
    closes = [base_close + (i * slope) for i in range(periods)]
    opens = [c - 0.5 for c in closes]
    highs = [c + 2.0 for c in closes]
    lows = [c - 2.0 for c in closes]
    vols = [base_vol] * periods

    # Near the end, price dips to test 5m EMA20 (pullback)
    pull_i = periods - 4
    closes[pull_i] = closes[pull_i - 1] - 5.0
    lows[pull_i] = closes[pull_i] - 4.0

    # Current bar: bullish continuation candle with lower rejection wick
    last = periods - 1
    opens[last] = closes[last - 1] - 1.0
    lows[last] = opens[last] - 3.0
    closes[last] = opens[last] + 4.0
    highs[last] = closes[last] + 0.5
    vols[last] = continuation_vol

    return pd.DataFrame(
        {"Open": opens, "High": highs, "Low": lows, "Close": closes, "Volume": vols},
        index=idx,
    )


def create_synthetic_trend_following_df(
    start: str = "2026-11-12 02:00",
    periods: int = 500,
    freq: str = "5min",
    tz: str = "Asia/Kolkata",
    base_close: float = 2750.0,
    slope: float = 0.6,
    base_vol: float = 100000.0,
) -> pd.DataFrame:
    """Generate synthetic 5m OHLCV data with a clear trend direction for TREND_FOLLOWING and VWAP_EMA strategy testing.

    Creates a DataFrame with EMA20 > EMA50 alignment for bullish trend testing,
    or EMA20 < EMA50 for bearish trend testing. Default history is long enough
    for completed 1h ADX(14) warm-up (~40 hourly bars).

    Args:
        start: Starting timestamp for the candle series
        periods: Number of candles to generate
        freq: Candle frequency (default 5min)
        tz: Timezone for the index
        base_close: Starting price level
        slope: Trend slope (positive for bullish, negative for bearish)
        base_vol: Base volume level

    Returns:
        DataFrame with Open, High, Low, Close, Volume columns
    """
    idx = pd.date_range(start, periods=periods, freq=freq, tz=tz)

    # Generate trend-based closes
    closes = [base_close + (i * slope) for i in range(periods)]

    # Build OHLCV arrays with realistic spreads
    opens = [c - 0.3 for c in closes]
    highs = [c + 1.0 for c in closes]
    lows = [c - 1.0 for c in closes]
    vols = [base_vol] * periods

    # Modify last 50 bars to create active trend setup with EMA alignment
    for i in range(-50, 0):
        idx_i = periods + i
        # Maintain trend in recent bars
        if slope > 0:
            closes[idx_i] = closes[idx_i] + 0.2
        else:
            closes[idx_i] = closes[idx_i] - 0.2
        opens[idx_i] = closes[idx_i] - 0.3
        highs[idx_i] = closes[idx_i] + 1.0
        lows[idx_i] = closes[idx_i] - 1.0

    return pd.DataFrame(
        {"Open": opens, "High": highs, "Low": lows, "Close": closes, "Volume": vols},
        index=idx,
    )
