"""Deterministic Multi-Timeframe Trend-Following Strategy for XAUTUSD on Delta Exchange India.

Rules:
1. Higher Timeframe (15m): EMA20 vs EMA50 alignment for macro trend direction.
   - Bullish Trend: 15m Close > 15m EMA20 > 15m EMA50.
   - Bearish Trend: 15m Close < 15m EMA20 < 15m EMA50.
2. Execution Timeframe (5m):
   - Bullish Setup: 5m price pulls back to 5m EMA20 or structure, holds, and confirms with a bullish rejection/continuation candle.
   - Bearish Setup: 5m price rallies back to 5m EMA20 or structure, holds, and confirms with a bearish rejection/continuation candle.
3. Higher Timeframe Strength (1h):
   - Direction must agree with the completed 1h EMA20/EMA50 stack when that gate is enabled.
   - Completed 1h ADX must be at least trend_min_1h_adx (default 22). A directional
     EMA stack with ADX below that floor is not a tradable trend.
4. Risk & Structure:
   - Stop Loss placed beyond pullback swing extreme + ATR buffer.
   - Take Profit calculated for >= 2.0R net after exchange fees, spread, and slippage.
   - Forbids chasing extended prices (> 2.5 * 5m ATR from EMA20).
4. Trading Hours:
   - Operates throughout active market window (e.g., 09:00 - 23:30 Asia/Kolkata).
"""
import logging
from dataclasses import dataclass, asdict
from datetime import datetime, timedelta, time as time_of_day
from typing import Dict, Any, Optional, Tuple
import numpy as np
import pandas as pd

from config.orb_settings import ORBSettings, settings
from indicators.orb_indicators import add_orb_indicators, ema, atr, adx, directional_indicators, resample_to_15m, resample_to_1h, htf_1h_context
from strategy.orb_ema_volume import Signal, calculate_cost_adjusted_target
from risk.position_sizing import estimate_lot_risk

logger = logging.getLogger(__name__)


def evaluate_trend_following(frame: pd.DataFrame, cfg: ORBSettings = settings) -> Signal:
    """Evaluate completed 5m candle using multi-timeframe 15m trend + 5m pullback rules."""
    checklist = {
        "trend_15m_aligned": False,
        "trend_1h_aligned": False,
        "trend_1h_strength": False,
        "pullback_confirmed": False,
        "continuation_candle": False,
        "volume_confirmed": False,
        "not_overextended": False,
        "rr_ok": False,
        "risk_ok": None,
        "regime_trending": False,
    }

    def _no_trade(reason: str, code: str, custom_reasons: Optional[Dict[str, str]] = None) -> Signal:
        reasons = {k: "PASSED" if checklist.get(k) else "FAILED" for k in checklist.keys()}
        if custom_reasons:
            reasons.update(custom_reasons)
        return Signal(
            direction="NO TRADE",
            entry=None,
            sl=None,
            tp=None,
            r_multiple=0.0,
            reason=reason,
            checklist=checklist,
            timestamp=str(frame.index[-1]) if not frame.empty else None,
            diagnostic_code=code,
            checklist_reasons=reasons,
        )

    if frame.empty:
        return _no_trade("NO TRADE: no candle data available.", "NO_CANDLE_DATA")

    # 1. Clean and timezone-align dataframe. Keep enough history for the
    # completed-1h EMA50 gate; the 15m/5m calculations still use bounded
    # windows below for predictable runtime.
    trend_1h_lookback = max(300, int(getattr(cfg, "trend_1h_lookback_candles", 1200)))
    raw = frame.iloc[-trend_1h_lookback:] if len(frame) > trend_1h_lookback else frame
    if isinstance(raw.index, pd.DatetimeIndex) and {"Open", "High", "Low", "Close", "Volume"}.issubset(raw.columns):
        df_5m = raw.copy()
        if df_5m.index.tz is None:
            df_5m.index = df_5m.index.tz_localize(cfg.timezone)
        else:
            df_5m.index = df_5m.index.tz_convert(cfg.timezone)
    else:
        out = raw.copy()
        out.columns = [str(c).strip().title() if str(c).lower() in {"open", "high", "low", "close", "volume"} else c for c in out.columns]
        idx = pd.DatetimeIndex(pd.to_datetime(out.index))
        if idx.tz is None:
            idx = idx.tz_localize(cfg.timezone)
        else:
            idx = idx.tz_convert(cfg.timezone)
        out.index = idx
        out = out[~out.index.duplicated(keep="last")].sort_index()
        for col in ["Open", "High", "Low", "Close", "Volume"]:
            out[col] = pd.to_numeric(out[col], errors="coerce")
        df_5m = out.dropna(subset=["Open", "High", "Low", "Close", "Volume"])

    # Need at least 50 bars on 15m -> ~150 bars on 5m
    if len(df_5m) < 60:
        return _no_trade("NO TRADE: insufficient candle history for trend and indicator calculation.", "INSUFFICIENT_CANDLES")

    # 2. Check active trading days and session hours
    now = df_5m.index[-1]
    if getattr(cfg, "skip_weekends", False) and now.weekday() >= 5:
        return _no_trade(
            f"NO TRADE: weekend filter active (Mon-Fri only in {cfg.timezone}).",
            "WEEKEND_FILTER",
            {"trend_15m_aligned": "WEEKEND_FILTER"},
        )

    start_t = time_of_day.fromisoformat(cfg.session_start)
    end_t = time_of_day.fromisoformat(getattr(cfg, "session_end", "23:30"))
    now_t = now.time()

    if now_t < start_t or now_t > end_t:
        return _no_trade(
            f"NO TRADE: outside active trading window ({cfg.session_start} - {getattr(cfg, 'session_end', '23:30')} {cfg.timezone}).",
            "OUTSIDE_SESSION_HOURS",
            {"trend_15m_aligned": "OUTSIDE_SESSION_HOURS"}
        )

    # 2a. Session-open filter (block entries during first N minutes after open)
    no_entry_mins = getattr(cfg, "no_entry_minutes_after_open", 45)
    if no_entry_mins > 0:
        start_dt = datetime.combine(now.date(), start_t)
        open_cutoff_t = (start_dt + timedelta(minutes=no_entry_mins)).time()
        if now_t <= open_cutoff_t:
            return _no_trade(
                f"NO TRADE: within session-open filter ({no_entry_mins}m buffer after open; cutoff {open_cutoff_t.strftime('%H:%M')} {cfg.timezone}).",
                "SESSION_OPEN_FILTER",
                {"trend_15m_aligned": "SESSION_OPEN_FILTER"}
            )

    # 2b. Late-entry cutoff (no new positions at or after last_entry_time)
    last_entry_str = getattr(cfg, "last_entry_time", "22:00")
    if last_entry_str:
        last_entry_t = time_of_day.fromisoformat(last_entry_str)
        if now_t >= last_entry_t:
            return _no_trade(
                f"NO TRADE: at or after late-entry cutoff ({last_entry_str} {cfg.timezone}; session closes at {getattr(cfg, 'session_end', '23:30')}).",
                "LATE_ENTRY_FILTER",
                {"trend_15m_aligned": "LATE_ENTRY_FILTER"}
            )

    # 3. Compute 15m Multi-Timeframe Trend (EMA20 vs EMA50)
    # Use trailing lookback window (up to 300 5m bars = 100 15m bars) for indicator warm-up & performance
    calc_window = df_5m.iloc[-300:].copy() if len(df_5m) > 300 else df_5m.copy()
    df_15m = resample_to_15m(calc_window)
    if len(df_15m) < 50:
        return _no_trade("NO TRADE: insufficient 15m resampled candles for EMA50 baseline.", "INSUFFICIENT_15M_BARS")

    df_15m["EMA20"] = ema(df_15m["Close"], 20)
    df_15m["EMA50"] = ema(df_15m["Close"], 50)

    last_15m = df_15m.iloc[-1]
    close_15m = float(last_15m["Close"])
    ema20_15m = float(last_15m["EMA20"])
    ema50_15m = float(last_15m["EMA50"])

    is_bullish_15m = (close_15m > ema20_15m) and (ema20_15m > ema50_15m)
    is_bearish_15m = (close_15m < ema20_15m) and (ema20_15m < ema50_15m)

    if not is_bullish_15m and not is_bearish_15m:
        return _no_trade(
            f"NO TRADE: 15m trend neutral or conflicting (15m Close: {close_15m:.2f}, EMA20: {ema20_15m:.2f}, EMA50: {ema50_15m:.2f}).",
            "TREND_15M_NEUTRAL",
            {"trend_15m_aligned": "TREND_15M_NEUTRAL"}
        )

    macro_trend = "LONG" if is_bullish_15m else "SHORT"
    checklist["trend_15m_aligned"] = True

    if macro_trend == "SHORT" and getattr(cfg, "long_only", False):
        return _no_trade(
            f"NO TRADE: SHORT signal but long_only mode enabled.",
            "LONG_ONLY_FILTERED",
            {"trend_15m_aligned": "LONG_ONLY_FILTERED"},
        )

    # 3a. Higher-timeframe direction guard. Only completed 1h bars are used;
    # the current partial hour must never authorize a 5m/15m entry.
    # One shared helper (htf_1h_context) feeds both this gate and the trade
    # context snapshot, so the gate and the post-trade review can never
    # disagree on the same candle.
    htf = htf_1h_context(df_5m, trend_1h_lookback, resample_fn=resample_to_1h, adx_fn=adx)
    adx_1h = htf["adx_1h"]
    ema20_1h = htf["ema20_1h"]
    ema50_1h = htf["ema50_1h"]
    if getattr(cfg, "trend_require_1h_alignment", True):
        min_1h_bars = max(1, int(getattr(cfg, "trend_min_completed_1h_bars", 12)))
        if htf["bars_1h"] < min_1h_bars:
            return _no_trade(
                f"NO TRADE: insufficient completed 1h candles for trend confirmation ({htf['bars_1h']} < {min_1h_bars}).",
                "INSUFFICIENT_1H_BARS",
                {"trend_1h_aligned": "INSUFFICIENT_1H_BARS"},
            )

        # Use a bounded EMA for the directional gate. The minimum-bar setting
        # prevents this from being evaluated during the first few hourly bars.
        htf_aligned = (
            (macro_trend == "LONG" and ema20_1h > ema50_1h)
            or (macro_trend == "SHORT" and ema20_1h < ema50_1h)
        )
        if not htf_aligned:
            return _no_trade(
                f"NO TRADE: {macro_trend} conflicts with completed 1h EMA20/EMA50 trend "
                f"(EMA20={ema20_1h:.2f}, EMA50={ema50_1h:.2f}).",
                "TREND_1H_MISALIGNED",
                {"trend_1h_aligned": "TREND_1H_MISALIGNED"},
            )
    checklist["trend_1h_aligned"] = True

    # 3b. Trend strength & overextension filter
    df_15m["ADX"] = adx(df_15m["High"], df_15m["Low"], df_15m["Close"], 14)
    _, pdi_15m_s, mdi_15m_s = directional_indicators(df_15m["High"], df_15m["Low"], df_15m["Close"], 14)
    adx_15m = float(df_15m["ADX"].iloc[-1]) if pd.notna(df_15m["ADX"].iloc[-1]) else 0.0
    pdi_15m = float(pdi_15m_s.iloc[-1]) if pd.notna(pdi_15m_s.iloc[-1]) else None
    mdi_15m = float(mdi_15m_s.iloc[-1]) if pd.notna(mdi_15m_s.iloc[-1]) else None

    # Empirical finding: Setups in gold require confirmed 15m trend strength (ADX >= 24)
    if adx_15m < 24.0:
        code = "WEAK_BULLISH_TREND_ADX" if macro_trend == "LONG" else "WEAK_BEARISH_TREND_ADX"
        return _no_trade(
            f"NO TRADE: {macro_trend.lower()} trend strength insufficient (15m ADX {adx_15m:.1f} < 24.0).",
            code,
            {"regime_trending": code}
        )

    if getattr(cfg, "trend_require_15m_di", True) and pdi_15m is not None and mdi_15m is not None:
        di_aligned = (macro_trend == "LONG" and pdi_15m > mdi_15m) or (macro_trend == "SHORT" and mdi_15m > pdi_15m)
        if not di_aligned:
            return _no_trade(
                f"NO TRADE: 15m directional momentum opposes {macro_trend} (+DI={pdi_15m:.1f}, -DI={mdi_15m:.1f}).",
                "TREND_15M_DI_MISALIGNED",
                {"regime_trending": "TREND_15M_DI_MISALIGNED"},
            )

    # 3b. Optional detailed regime filter (if explicitly enabled)
    if getattr(cfg, "use_regime_filter", False):
        df_15m["ATR"] = atr(df_15m["High"], df_15m["Low"], df_15m["Close"], 14)
        atr_15m = float(df_15m["ATR"].iloc[-1]) if pd.notna(df_15m["ATR"].iloc[-1]) else 2.0

        if adx_15m < cfg.min_15m_adx:
            return _no_trade(
                f"NO TRADE: market regime is choppy/ranging (15m ADX {adx_15m:.1f} < {cfg.min_15m_adx:.1f}).",
                "REGIME_CHOPPY_LOW_ADX",
                {"regime_trending": "REGIME_CHOPPY_LOW_ADX"}
            )

        ema_sep = abs(ema20_15m - ema50_15m)
        min_sep = cfg.min_ema_separation_atr * atr_15m
        if ema_sep < min_sep:
            return _no_trade(
                f"NO TRADE: market regime has flat/converging EMAs (separation {ema_sep:.2f} < {min_sep:.2f}).",
                "REGIME_FLAT_EMA_SLOPE",
                {"regime_trending": "REGIME_FLAT_EMA_SLOPE"}
            )

    # Completed-hour ADX is required on every trend-following entry. The
    # optional 15m regime filter above stays opt-in; this floor does not.
    # ADX 12–20 is a non-trend even when EMA20 and EMA50 are ordered correctly.
    # Run after the 15m checks so those diagnostics stay specific.
    min_1h_adx = float(getattr(cfg, "trend_min_1h_adx", 22.0))
    if not getattr(cfg, "trend_require_1h_alignment", True):
        min_1h_bars = max(1, int(getattr(cfg, "trend_min_completed_1h_bars", 12)))
        if htf["bars_1h"] < min_1h_bars:
            return _no_trade(
                f"NO TRADE: insufficient completed 1h candles for ADX confirmation ({htf['bars_1h']} < {min_1h_bars}).",
                "INSUFFICIENT_1H_BARS",
                {"trend_1h_strength": "INSUFFICIENT_1H_BARS"},
            )
    if adx_1h is None:
        return _no_trade(
            "NO TRADE: insufficient completed 1h history for ADX confirmation.",
            "INSUFFICIENT_1H_ADX",
            {"trend_1h_strength": "INSUFFICIENT_1H_ADX", "regime_trending": "INSUFFICIENT_1H_ADX"},
        )
    if adx_1h < min_1h_adx:
        return _no_trade(
            f"NO TRADE: completed 1h trend is too weak (ADX {adx_1h:.1f} < {min_1h_adx:.1f}).",
            "REGIME_1H_WEAK_ADX",
            {"trend_1h_strength": "REGIME_1H_WEAK_ADX", "regime_trending": "REGIME_1H_WEAK_ADX"},
        )
    max_1h_adx = float(getattr(cfg, "trend_max_1h_adx", 0.0) or 0.0)
    if max_1h_adx > 0 and adx_1h > max_1h_adx:
        return _no_trade(
            f"NO TRADE: completed 1h trend is already overextended (ADX {adx_1h:.1f} > {max_1h_adx:.1f}).",
            "REGIME_1H_OVEREXTENDED_ADX",
            {"trend_1h_strength": "REGIME_1H_OVEREXTENDED_ADX", "regime_trending": "REGIME_1H_OVEREXTENDED_ADX"},
        )
    checklist["trend_1h_strength"] = True
    checklist["regime_trending"] = True

    # 4. Compute 5m Indicators (EMA20, 20-bar Volume Avg, ATR14)
    df_5m_ind = add_orb_indicators(calc_window, ema_period=20, volume_period=20, atr_period=14)
    curr_bar = df_5m_ind.iloc[-1]
    prev_bar = df_5m_ind.iloc[-2]

    curr_close = float(curr_bar["Close"])
    curr_open = float(curr_bar["Open"])
    curr_high = float(curr_bar["High"])
    curr_low = float(curr_bar["Low"])
    curr_vol = float(curr_bar["Volume"])
    curr_ema20 = float(curr_bar["EMA20"])
    curr_atr = float(curr_bar["ATR"]) if pd.notna(curr_bar["ATR"]) else 2.0
    vol_avg = float(curr_bar["VolumeAvg20Prior"]) if pd.notna(curr_bar["VolumeAvg20Prior"]) else 0.0
    # Volume ratios are labelled by timeframe so an alert can never show a 15m
    # ratio next to a 5m gate threshold and look like a contradiction.
    vol_ratio_5m = (curr_vol / vol_avg) if vol_avg > 0 else 0.0
    vol_ratio_15m = None
    vol_ratio_1h = None
    try:
        if len(df_15m) >= 2:
            v15 = df_15m["Volume"].astype(float)
            prior15 = v15.shift(1).rolling(20, min_periods=5).mean().iloc[-1]
            if pd.notna(prior15) and prior15 > 0:
                vol_ratio_15m = float(v15.iloc[-1] / prior15)
        df_1h_vol = resample_to_1h(df_5m)
        if len(df_1h_vol) >= 2:
            v1h = df_1h_vol["Volume"].astype(float)
            prior1h = v1h.shift(1).rolling(20, min_periods=5).mean().iloc[-1]
            if pd.notna(prior1h) and prior1h > 0:
                vol_ratio_1h = float(v1h.iloc[-1] / prior1h)
    except Exception:
        pass

    # 5. Overextension Filter: Do not enter if price is stretched > 2.5 * ATR from EMA20
    dist_from_ema = abs(curr_close - curr_ema20)
    max_extension = 2.5 * curr_atr
    if dist_from_ema > max_extension:
        return _no_trade(
            f"NO TRADE: price too extended from 5m EMA20 ({dist_from_ema:.2f} > {max_extension:.2f}); avoid chasing.",
            "PRICE_OVEREXTENDED",
            {"not_overextended": "PRICE_OVEREXTENDED"}
        )
    checklist["not_overextended"] = True

    # 6. Pullback and Continuation Confirmation
    recent_bars = df_5m_ind.iloc[-5:-1]
    tolerance = 0.5 * curr_atr
    total_range = max(curr_high - curr_low, 1e-6)
    body = max(abs(curr_close - curr_open), 1e-6)

    def _has_continuation_candle(side: str) -> bool:
        if side == "SHORT":
            directional_close = (curr_close < curr_open) and (curr_close < curr_ema20)
            wick = curr_high - max(curr_open, curr_close)
            close_pos = (curr_close - curr_low) / total_range
        else:
            directional_close = (curr_close > curr_open) and (curr_close > curr_ema20)
            wick = min(curr_open, curr_close) - curr_low
            close_pos = (curr_high - curr_close) / total_range
        has_wick = (wick >= 0.25 * total_range) or (wick >= 0.5 * body)
        has_strong_body = (body >= 0.55 * total_range) and (close_pos <= 0.25)
        return directional_close and (close_pos <= 0.45) and (has_wick or has_strong_body)

    if macro_trend == "SHORT":
        # Pullback: In the last 4 bars, did high rally back toward or above EMA20?
        pulled_back = any(float(row["High"]) >= (float(row["EMA20"]) - tolerance) for _, row in recent_bars.iterrows())
        if not pulled_back and curr_high < (curr_ema20 - tolerance):
            return _no_trade("NO TRADE: waiting for bearish rally pullback toward 5m EMA20.", "NO_PULLBACK_DETECTED")
        checklist["pullback_confirmed"] = True

        if not _has_continuation_candle("SHORT"):
            return _no_trade("NO TRADE: waiting for confirmed bearish rejection or momentum candle closing in lower range below 5m EMA20.", "REJECTION_NOT_CONFIRMED")
        checklist["continuation_candle"] = True

        # Volume Confirmation: current bar must clear configured average multiple (default 1.0x).
        min_vol_ratio = float(getattr(cfg, "trend_min_vol_ratio", 1.0))
        if vol_avg <= 0 or curr_vol < (min_vol_ratio * vol_avg):
            return _no_trade(
                f"NO TRADE: continuation volume ({curr_vol:,.0f}) below {min_vol_ratio:.2f}x average ({vol_avg:,.0f}).",
                "VOLUME_BELOW_THRESHOLD",
            )
        checklist["volume_confirmed"] = True
        volume_detail = f"5m {vol_ratio_5m:.2f}x >= {min_vol_ratio:.2f}x"

        # Stop loss: beyond recent 5-bar swing and 15m EMA20 support/resistance buffer
        recent_high = float(df_5m_ind["High"].iloc[-5:].max())
        min_stop_dist = getattr(cfg, "min_stop_distance_atr", 1.0) * curr_atr
        stop_loss = max(recent_high + (0.5 * curr_atr), curr_close + min_stop_dist, ema20_15m + (0.25 * curr_atr))

    else:  # LONG
        pulled_back = any(float(row["Low"]) <= (float(row["EMA20"]) + tolerance) for _, row in recent_bars.iterrows())
        if not pulled_back and curr_low > (curr_ema20 + tolerance):
            return _no_trade("NO TRADE: waiting for bullish dip pullback toward 5m EMA20.", "NO_PULLBACK_DETECTED")
        checklist["pullback_confirmed"] = True

        if not _has_continuation_candle("LONG"):
            return _no_trade("NO TRADE: waiting for confirmed bullish rejection or momentum candle closing in upper range above 5m EMA20.", "REJECTION_NOT_CONFIRMED")
        checklist["continuation_candle"] = True

        min_vol_ratio = float(getattr(cfg, "trend_min_vol_ratio", 1.0))
        if vol_avg <= 0 or curr_vol < (min_vol_ratio * vol_avg):
            return _no_trade(
                f"NO TRADE: continuation volume ({curr_vol:,.0f}) below {min_vol_ratio:.2f}x average ({vol_avg:,.0f}).",
                "VOLUME_BELOW_THRESHOLD",
            )
        checklist["volume_confirmed"] = True
        volume_detail = f"5m {vol_ratio_5m:.2f}x >= {min_vol_ratio:.2f}x"

        recent_low = float(df_5m_ind["Low"].iloc[-5:].min())
        min_stop_dist = getattr(cfg, "min_stop_distance_atr", 1.0) * curr_atr
        stop_loss = min(recent_low - (0.5 * curr_atr), curr_close - min_stop_dist, ema20_15m - (0.25 * curr_atr))

    # 6a. Trading Friction Tolerance Check
    per_lot_risk, fee_cost, spread_slip_cost = estimate_lot_risk(curr_close, stop_loss, cfg)
    raw_risk = abs(curr_close - stop_loss) * cfg.contract_size_xaut
    total_friction = fee_cost + spread_slip_cost
    friction_r = total_friction / max(raw_risk, 1e-12)
    max_friction = getattr(cfg, "max_friction_to_risk_ratio", 0.25)
    if friction_r > max_friction:
        return _no_trade(
            f"NO TRADE: round-trip friction ({friction_r:.2f}R) exceeds tolerance ({max_friction:.2f}R).",
            "FRICTION_EXCEEDS_TOLERANCE",
        )

    # 7. Reward-to-Risk Calculation (Cost-Adjusted 2R)
    target_price, net_r = calculate_cost_adjusted_target(
        direction=macro_trend,
        entry=curr_close,
        sl=stop_loss,
        cfg=cfg,
        target_r=max(cfg.target_r, 2.0),
    )

    if net_r < 2.0:
        return _no_trade(f"NO TRADE: reward-to-risk ratio ({net_r:.2f}R) after fees and slippage is below 1:2.", "RISK_REWARD_BELOW_MINIMUM")
    checklist["rr_ok"] = True

    # Transparent Signal Quality Score (0.0 to 1.0)
    quality_score = 0.60
    if adx_1h is not None and adx_1h >= 28.0:
        quality_score += 0.10
    elif adx_1h is not None and adx_1h >= 25.0:
        quality_score += 0.05
    if adx_15m >= 28.0:
        quality_score += 0.15
    elif adx_15m >= 25.0:
        quality_score += 0.10
    if curr_vol >= (1.30 * vol_avg):
        quality_score += 0.15
    elif curr_vol >= (1.0 * vol_avg):
        quality_score += 0.10
    if dist_from_ema <= (1.2 * curr_atr):
        quality_score += 0.10
    quality_score = min(1.0, round(quality_score, 2))
    min_quality = float(getattr(cfg, "min_signal_quality_score", 0.75))
    if quality_score < min_quality:
        return _no_trade(
            f"NO TRADE: signal quality {quality_score:.2f} below minimum {min_quality:.2f}.",
            "QUALITY_BELOW_MINIMUM",
            {"rr_ok": "QUALITY_BELOW_MINIMUM"},
        )

    reasons = {k: "PASSED" for k in checklist.keys() if k != "risk_ok"}
    # Print the actual threshold each gate compared against, so the alert can
    # never show a passing gate next to a failing indicator number.
    reasons["trend_1h_strength"] = f"PASSED (1h ADX {adx_1h:.1f} >= {min_1h_adx:.1f})"
    reasons["volume_confirmed"] = f"PASSED ({volume_detail})"
    reasons["regime_trending"] = f"PASSED (15m ADX {adx_15m:.1f} >= 24.0)"
    return Signal(
        direction=macro_trend,
        entry=round(curr_close, 4),
        sl=round(stop_loss, 4),
        tp=round(target_price, 4),
        r_multiple=net_r,
        reason=f"Confirmed {macro_trend} 15m trend alignment + 5m EMA20 pullback + rejection continuation.",
        checklist=checklist.copy(),
        timestamp=str(now),
        diagnostic_code="SIGNAL_CONFIRMED",
        checklist_reasons=reasons,
        strategy_name="TREND_FOLLOWING",
        quality_score=quality_score,
    )

