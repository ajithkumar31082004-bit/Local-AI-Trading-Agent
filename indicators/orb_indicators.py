"""Pure deterministic EMA20, EMA slope, prior-volume average, ATR and EMA chop indicators."""
from typing import Optional, Tuple, List, Dict, Any
import numpy as np
import pandas as pd


def ema(series: pd.Series, period: int = 20) -> pd.Series:
    """Calculate Exponential Moving Average (EMA).
    
    Includes the current candle close.
    The first (period - 1) bars return NaN.
    """
    if period < 1:
        raise ValueError("period must be >= 1")
    if series.empty:
        return pd.Series(dtype=float, index=series.index)
    return series.astype(float).ewm(span=period, adjust=False, min_periods=period).mean()


def ema_slope(series: pd.Series, period: int = 1) -> pd.Series:
    """Calculate the deterministic slope (first difference) of an EMA series.
    
    Slope = EMA[i] - EMA[i - period].
    Positive value indicates upward slope, negative indicates downward slope.
    Includes the current candle; avoids look-ahead bias.
    Returns NaN for bars where historical data is insufficient or series contains NaN.
    """
    if period < 1:
        raise ValueError("period must be >= 1")
    if series.empty:
        return pd.Series(dtype=float, index=series.index)
    return series.astype(float).diff(periods=period)


def prior_volume_average(volume: pd.Series, period: int = 20) -> pd.Series:
    """Calculate the rolling mean of volume for previous N bars, strictly EXCLUDING the current bar.
    
    Uses volume.shift(1).rolling(period, min_periods=period).mean().
    The current candle is never included in the volume baseline.
    Returns NaN if there are fewer than `period` prior completed bars.
    """
    if period < 1:
        raise ValueError("period must be >= 1")
    if volume.empty:
        return pd.Series(dtype=float, index=volume.index)
    return volume.astype(float).shift(1).rolling(period, min_periods=period).mean()


def atr(high: pd.Series, low: pd.Series, close: pd.Series, period: int = 14) -> pd.Series:
    """Calculate Average True Range (ATR) as volatility measure for the extension filter.
    
    True Range = max(High - Low, abs(High - Close_prev), abs(Low - Close_prev)).
    Includes current candle high and low, comparing against previous close.
    First (period - 1) bars return NaN.
    """
    if period < 1:
        raise ValueError("period must be >= 1")
    if high.empty or low.empty or close.empty:
        return pd.Series(dtype=float)
    prev_close = close.astype(float).shift(1)
    tr1 = high.astype(float) - low.astype(float)
    tr2 = (high.astype(float) - prev_close).abs()
    tr3 = (low.astype(float) - prev_close).abs()
    tr = pd.concat([tr1, tr2, tr3], axis=1).max(axis=1)
    return tr.rolling(period, min_periods=period).mean()


def ema_cross_count(close: pd.Series, ema_line: pd.Series, lookback: int = 10) -> int:
    """Count how many times price crossed the EMA line within the last `lookback` completed bars.
    
    A cross occurs when sign(close[i] - ema[i]) != sign(close[i-1] - ema[i-1]).
    Used as an explicit chop filter (e.g. >= 3 crosses indicates indecision/range bound).
    """
    if lookback < 1:
        raise ValueError("lookback must be >= 1")
    if close.empty or ema_line.empty:
        return 0
    delta = (close.astype(float) - ema_line.astype(float)).tail(lookback).dropna()
    signs = np.sign(delta.to_numpy())
    signs = signs[signs != 0]
    if len(signs) < 2:
        return 0
    return int(np.count_nonzero(signs[1:] != signs[:-1]))


def directional_indicators(
    high: pd.Series, low: pd.Series, close: pd.Series, period: int = 14
) -> Tuple[pd.Series, pd.Series, pd.Series]:
    """Calculate Welles Wilder ADX, +DI, and -DI without lookahead bias."""
    if period < 1:
        raise ValueError("period must be >= 1")
    if high.empty or low.empty or close.empty:
        empty = pd.Series(dtype=float)
        return empty, empty, empty

    prev_close = close.astype(float).shift(1)
    tr1 = high.astype(float) - low.astype(float)
    tr2 = (high.astype(float) - prev_close).abs()
    tr3 = (low.astype(float) - prev_close).abs()
    tr = pd.concat([tr1, tr2, tr3], axis=1).max(axis=1)

    up_move = high.astype(float) - high.astype(float).shift(1)
    down_move = low.astype(float).shift(1) - low.astype(float)

    pos_dm = np.where((up_move > down_move) & (up_move > 0), up_move, 0.0)
    neg_dm = np.where((down_move > up_move) & (down_move > 0), down_move, 0.0)

    alpha = 1.0 / period
    tr_smooth = pd.Series(tr).ewm(alpha=alpha, adjust=False, min_periods=period).mean()
    pos_dm_smooth = pd.Series(pos_dm, index=close.index).ewm(alpha=alpha, adjust=False, min_periods=period).mean()
    neg_dm_smooth = pd.Series(neg_dm, index=close.index).ewm(alpha=alpha, adjust=False, min_periods=period).mean()

    pos_di = 100.0 * (pos_dm_smooth / tr_smooth.add(1e-12))
    neg_di = 100.0 * (neg_dm_smooth / tr_smooth.add(1e-12))

    dx = 100.0 * (pos_di - neg_di).abs() / (pos_di + neg_di + 1e-12)
    adx_series = dx.ewm(alpha=alpha, adjust=False, min_periods=period).mean()
    return adx_series, pos_di, neg_di


def adx(high: pd.Series, low: pd.Series, close: pd.Series, period: int = 14) -> pd.Series:
    """Calculate Welles Wilder's Average Directional Index (ADX) without lookahead bias.
    
    Returns NaN for bars before min_periods is satisfied.
    ADX >= 22-25 indicates trending market regime; ADX < 20 indicates ranging/choppy regime.
    """
    return directional_indicators(high, low, close, period=period)[0]


def vwap(high: pd.Series, low: pd.Series, close: pd.Series, volume: pd.Series) -> pd.Series:
    """Session or rolling cumulative Volume Weighted Average Price (VWAP).
    
    If index is a DatetimeIndex, VWAP resets daily at session date boundary.
    Otherwise, computes cumulative rolling VWAP.
    """
    if close.empty or volume.empty:
        return pd.Series(dtype=float)
    typical_price = (high.astype(float) + low.astype(float) + close.astype(float)) / 3.0
    vol = volume.astype(float).clip(lower=0.0)
    vp = typical_price * vol
    
    if isinstance(close.index, pd.DatetimeIndex):
        dates = close.index.date
        cum_vp = vp.groupby(dates).cumsum()
        cum_vol = vol.groupby(dates).cumsum()
    else:
        cum_vp = vp.cumsum()
        cum_vol = vol.cumsum()
        
    return cum_vp / cum_vol.replace(0, np.nan)


def bollinger_bands(close: pd.Series, period: int = 20, num_std: float = 2.0) -> Tuple[pd.Series, pd.Series, pd.Series, pd.Series]:
    """Bollinger Bands.
    
    Returns (upper, middle, lower, bandwidth) where bandwidth = (upper - lower) / middle.
    """
    if len(close) < period:
        empty = pd.Series(index=close.index, dtype=float)
        return empty, empty, empty, empty
    middle = close.rolling(window=period, min_periods=period).mean()
    std = close.rolling(window=period, min_periods=period).std()
    upper = middle + (std * num_std)
    lower = middle - (std * num_std)
    bandwidth = (upper - lower) / middle.replace(0, np.nan)
    return upper, middle, lower, bandwidth


def rsi(close: pd.Series, period: int = 14) -> pd.Series:
    """Welles Wilder's Relative Strength Index (RSI)."""
    if len(close) < period + 1:
        return pd.Series(index=close.index, dtype=float)
    delta = close.astype(float).diff()
    gain = delta.clip(lower=0.0)
    loss = -delta.clip(upper=0.0)
    
    alpha = 1.0 / period
    avg_gain = gain.ewm(alpha=alpha, adjust=False, min_periods=period).mean()
    avg_loss = loss.ewm(alpha=alpha, adjust=False, min_periods=period).mean()
    
    rs = avg_gain / avg_loss.replace(0, np.nan)
    rsi_val = 100.0 - (100.0 / (1.0 + rs))
    return rsi_val.fillna(100.0 * (avg_gain > 0))


def keltner_channels(high: pd.Series, low: pd.Series, close: pd.Series, ema_period: int = 20, atr_period: int = 14, multiplier: float = 1.5) -> Tuple[pd.Series, pd.Series, pd.Series]:
    """Keltner Channels for volatility squeeze detection."""
    mid = ema(close, ema_period)
    atr_val = atr(high, low, close, atr_period)
    upper = mid + (multiplier * atr_val)
    lower = mid - (multiplier * atr_val)
    return upper, mid, lower


def rolling_swing_levels(high: pd.Series, low: pd.Series, lookback: int = 20) -> Tuple[pd.Series, pd.Series]:
    """Calculate rolling prior swing highs and lows strictly excluding current bar (shift 1)."""
    prior_high = high.shift(1).rolling(window=lookback, min_periods=max(5, lookback // 2)).max()
    prior_low = low.shift(1).rolling(window=lookback, min_periods=max(5, lookback // 2)).min()
    return prior_high, prior_low


def resample_to_15m(df_5m: pd.DataFrame) -> pd.DataFrame:
    """Resample completed 5m OHLCV bars into strictly completed 15m OHLCV bars.

    Excludes any incomplete current 15m bucket with fewer than 3 completed 5m bars
    to strictly eliminate look-ahead and partial-bar bias.
    """
    if df_5m.empty:
        return pd.DataFrame()
    ohlc = {
        "Open": "first",
        "High": "max",
        "Low": "min",
        "Close": "last",
        "Volume": "sum",
    }
    grouped = df_5m.resample("15min", closed="left", label="left")
    counts = grouped["Close"].count()
    df_15m = grouped.agg(ohlc).dropna()
    df_15m = df_15m[counts.reindex(df_15m.index, fill_value=0) == 3]
    return df_15m


def resample_to_1h(df_5m: pd.DataFrame) -> pd.DataFrame:
    """Resample completed 5m OHLCV bars into strictly completed 1h bars.

    A complete hourly bar contains exactly twelve 5m candles. Partial current
    hours are excluded so higher-timeframe filters and trade diagnostics cannot
    use a still-forming candle.
    """
    if df_5m.empty:
        return pd.DataFrame()
    ohlc = {
        "Open": "first",
        "High": "max",
        "Low": "min",
        "Close": "last",
        "Volume": "sum",
    }
    grouped = df_5m.resample("1h", closed="left", label="left")
    counts = grouped["Close"].count()
    df_1h = grouped.agg(ohlc).dropna()
    return df_1h[counts.reindex(df_1h.index, fill_value=0) == 12]


def add_orb_indicators(frame: pd.DataFrame, ema_period: int = 20,
                       volume_period: int = 20, atr_period: int = 14) -> pd.DataFrame:
    """Enrich OHLCV DataFrame with deterministic ORB indicators without lookahead bias."""
    out = frame.copy()
    out["EMA20"] = ema(out["Close"], ema_period)
    out["EMA20_Slope"] = ema_slope(out["EMA20"], period=1)
    out["VolumeAvg20Prior"] = prior_volume_average(out["Volume"], volume_period)
    out["ATR"] = atr(out["High"], out["Low"], out["Close"], atr_period)
    return out


def htf_1h_context(
    df_5m: pd.DataFrame,
    lookback_candles: int = 1200,
    resample_fn=None,
    adx_fn=None,
) -> Dict[str, Any]:
    """Single source of truth for the completed-1h context used by gates AND diagnostics.

    Both the strategy gate (trend_1h_strength) and the trade-context snapshot must
    call this with the same lookback so they cannot disagree on the same candle.
    Returns adx_1h, ema20_1h, ema50_1h, close_1h and the completed-1h bar count.
    resample_fn / adx_fn let callers pass the module-level functions their tests
    patch, so the helper and the gate stay on the same code path.
    """
    _resample = resample_fn or resample_to_1h
    _adx = adx_fn or adx
    out: Dict[str, Any] = {
        "adx_1h": None,
        "ema20_1h": None,
        "ema50_1h": None,
        "close_1h": None,
        "bars_1h": 0,
        "lookback_candles": int(lookback_candles),
    }
    if df_5m is None or df_5m.empty:
        return out
    window = df_5m.iloc[-int(lookback_candles):] if len(df_5m) > int(lookback_candles) else df_5m
    df_1h = _resample(window)
    out["bars_1h"] = int(len(df_1h))
    if df_1h.empty:
        return out
    out["close_1h"] = float(df_1h["Close"].iloc[-1])
    out["ema20_1h"] = float(df_1h["Close"].ewm(span=20, adjust=False, min_periods=1).mean().iloc[-1])
    out["ema50_1h"] = float(df_1h["Close"].ewm(span=50, adjust=False, min_periods=1).mean().iloc[-1])
    adx_series = _adx(df_1h["High"], df_1h["Low"], df_1h["Close"], 14)
    if pd.notna(adx_series.iloc[-1]):
        out["adx_1h"] = float(adx_series.iloc[-1])
    return out
