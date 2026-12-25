"""Candle fetching and indicator calculation for the trading bot."""
import logging
import time
from dataclasses import dataclass
from typing import Optional

import numpy as np
import pandas as pd

from config import settings
from delta_client import DeltaExchangeClient

logger = logging.getLogger(__name__)


@dataclass
class CandleData:
    """Container for candle data with indicators."""
    df: pd.DataFrame
    last_closed_time: pd.Timestamp
    ema_fast: pd.Series
    ema_slow: pd.Series
    ema9: pd.Series
    anti_chop_flag: bool


class CandleFetcher:
    """Fetches candles from Delta Exchange and computes indicators."""

    def __init__(self, client: Optional[DeltaExchangeClient] = None):
        self.client = client or DeltaExchangeClient()
        self._cache: Optional[CandleData] = None

    def fetch_candles(self, lookback: Optional[int] = None) -> pd.DataFrame:
        """Fetch recent candles from Delta Exchange.

        Args:
            lookback: Number of candles to fetch (default from settings)

        Returns:
            DataFrame with columns: time, open, high, low, close, volume
            Index is UTC datetime
        """
        lookback = lookback or settings.candle_lookback
        end_ts = int(time.time())
        # Fetch extra candles to account for incomplete current candle
        start_ts = end_ts - (lookback + 10) * 300  # 5m = 300 seconds

        raw_candles = self.client.get_candles(
            symbol=settings.symbol,
            resolution=settings.timeframe,
            start=start_ts,
            end=end_ts,
        )

        if not raw_candles:
            raise ValueError("No candles returned from Delta Exchange")

        df = pd.DataFrame(raw_candles)
        # Expected columns: time, open, high, low, close, volume
        df["time"] = pd.to_datetime(df["time"], unit="s", utc=True)
        df = df.set_index("time").sort_index()

        # Ensure numeric types
        for col in ["open", "high", "low", "close", "volume"]:
            df[col] = pd.to_numeric(df[col], errors="coerce")

        df = df.dropna(subset=["open", "high", "low", "close"])
        return df

    def compute_indicators(self, df: pd.DataFrame) -> tuple[pd.Series, pd.Series, pd.Series]:
        """Compute EMA indicators.

        Args:
            df: DataFrame with close prices

        Returns:
            (ema_fast, ema_slow, ema9) as pandas Series
        """
        ema_fast = df["close"].ewm(span=settings.ema_fast, adjust=False).mean()
        ema_slow = df["close"].ewm(span=settings.ema_slow, adjust=False).mean()
        ema9 = df["close"].ewm(span=settings.ema_period, adjust=False).mean()
        return ema_fast, ema_slow, ema9

    def check_anti_chop(self, ema_fast: pd.Series, ema_slow: pd.Series, lookback: Optional[int] = None) -> bool:
        """Check if EMA cross count exceeds threshold (anti-chop filter).

        Args:
            ema_fast: Fast EMA series
            ema_slow: Slow EMA series
            lookback: Lookback period (default from settings)

        Returns:
            True if chop detected (too many crosses), False if clean
        """
        lookback = lookback or settings.anti_chop_lookback
        # Count crosses in the last `lookback` bars
        diff = ema_fast - ema_slow
        crosses = ((diff.shift(1) * diff) < 0).astype(int)
        recent_crosses = crosses.tail(lookback).sum()
        return recent_crosses > settings.anti_chop_max_crosses

    def get_latest_closed_candle(self, df: pd.DataFrame) -> tuple[pd.Timestamp, pd.Series]:
        """Get the latest fully closed candle.

        The most recent candle may still be forming, so we return the one before it.

        Args:
            df: DataFrame with candle data

        Returns:
            (timestamp, candle_series) of the last closed candle
        """
        # Last row is the current (possibly forming) candle
        # Second to last is the last fully closed candle
        if len(df) < 2:
            raise ValueError("Need at least 2 candles to identify closed candle")
        last_closed_time = df.index[-2]
        last_closed_candle = df.iloc[-2]
        return last_closed_time, last_closed_candle

    def prepare_data(self, lookback: Optional[int] = None) -> CandleData:
        """Fetch candles and compute all indicators.

        Args:
            lookback: Number of candles to fetch

        Returns:
            CandleData with DataFrame, indicators, and anti-chop flag
        """
        df = self.fetch_candles(lookback)
        ema_fast, ema_slow, ema9 = self.compute_indicators(df)
        anti_chop = self.check_anti_chop(ema_fast, ema_slow)
        last_closed_time, _ = self.get_latest_closed_candle(df)

        self._cache = CandleData(
            df=df,
            last_closed_time=last_closed_time,
            ema_fast=ema_fast,
            ema_slow=ema_slow,
            ema9=ema9,
            anti_chop_flag=anti_chop,
        )
        return self._cache

    def get_cached_data(self) -> Optional[CandleData]:
        """Get cached candle data."""
        return self._cache