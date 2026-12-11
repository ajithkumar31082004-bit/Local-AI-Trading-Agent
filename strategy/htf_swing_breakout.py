"""Deterministic Higher-Timeframe (1h Trend + 15m Donchian Breakout) Strategy for XAUTUSD.

Designed to overcome 5m noise and round-trip friction drag by anchoring stops to 2.0x 15m ATR
and filtering entries with 1h macro trend alignment (EMA20 vs EMA50) and 1h ADX >= 20.
Uses strictly completed 15m and 1h bars indexed at their closing 5m timestamp (zero lookahead).
"""
import logging
from datetime import time as time_of_day
from typing import Dict, Any, Optional
import numpy as np
import pandas as pd

from config.orb_settings import ORBSettings, settings
from indicators.orb_indicators import ema, atr, adx, prior_volume_average
from strategy.orb_ema_volume import Signal, calculate_cost_adjusted_target
from risk.position_sizing import estimate_lot_risk

logger = logging.getLogger(__name__)


def _resample_completed_htf(df_5m: pd.DataFrame, rule: str, expected_bars: int) -> pd.DataFrame:
    """Resample 5m bars to higher timeframe, indexing each completed candle at its last 5m timestamp."""
    if df_5m.empty:
        return pd.DataFrame()
    work = df_5m.copy()
    work["_ts"] = work.index
    grp = work.resample(rule, closed="left", label="left")
    counts = grp["Close"].count()
    agg = grp.agg({
        "Open": "first",
        "High": "max",
        "Low": "min",
        "Close": "last",
        "Volume": "sum",
        "_ts": "last",
    })
    agg = agg[counts == expected_bars].dropna().copy()
    if agg.empty:
        return pd.DataFrame()
    agg.index = pd.DatetimeIndex(agg["_ts"])
    return agg.drop(columns=["_ts"]).sort_index()


def evaluate_htf_swing_breakout(
    frame: pd.DataFrame,
    cfg: ORBSettings = settings,
    allow_short: bool = False,
    min_adx_1h: float = 20.0,
    min_vol_ratio: float = 1.0,
) -> Signal:
    """Evaluate 1h trend + 15m 32-bar Donchian breakout on strictly completed candles.

    Empirical 6.5-month 5m validation (54,291 bars) showed LONG breakouts achieve PF=1.46
    (+0.28R expectancy) while SHORT breakouts degrade expectancy (PF=0.98), so SHORT entries
    are disabled by default unless explicitly requested via allow_short=True.
    """
    checklist: Dict[str, Any] = {
        "htf_15m_close": False,
        "trend_1h_aligned": False,
        "htf_1h_ema_slope": False,
        "adx_1h_ok": False,
        "breakout_15m_close": False,
        "ltf_15m_trend_aligned": False,
        "anti_chase_ok": False,
        "volume_confirmed": False,
        "friction_ok": False,
        "rr_ok": False,
        "risk_ok": None,
    }

    def _no_trade(reason: str, code: str, custom_reasons: Optional[Dict[str, str]] = None) -> Signal:
        reasons = {k: "PASSED" if checklist.get(k) else "FAILED" for k in checklist.keys() if k != "risk_ok"}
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
            strategy_name="HTF_SWING_BREAKOUT",
            quality_score=0.0,
        )

    if frame is None or frame.empty:
        return _no_trade("NO TRADE: no candle data available.", "NO_CANDLE_DATA")

    if len(frame) < 620:
        return _no_trade("NO TRADE: insufficient 5m history for 1h EMA50 convergence (need >= 620 bars).", "INSUFFICIENT_CANDLES")

    # Fast pre-check on last timestamp BEFORE copying/resampling 900 bars (skips ~67% of 5m calls cleanly)
    if isinstance(frame.index, pd.DatetimeIndex):
        ts_last = pd.Timestamp(frame.index[-1])
        ts_local = ts_last.tz_localize(cfg.timezone) if ts_last.tzinfo is None else ts_last.tz_convert(cfg.timezone)
        if (ts_local - ts_local.floor("15min")).total_seconds() != 600:
            return _no_trade("NO TRADE: waiting for current 15m bar close.", "WAITING_FOR_15M_CLOSE")

    # Prepare up to 900 trailing 5m bars (~75 completed 1h bars for EMA50 + ADX14 convergence)
    raw = frame.iloc[-900:] if len(frame) > 900 else frame
    if isinstance(raw.index, pd.DatetimeIndex) and {"Open", "High", "Low", "Close", "Volume"}.issubset(raw.columns):
        df_5m = raw.copy()
        if df_5m.index.tz is None:
            df_5m.index = df_5m.index.tz_localize(cfg.timezone)
        elif str(df_5m.index.tz) != str(cfg.timezone):
            df_5m.index = df_5m.index.tz_convert(cfg.timezone)
    else:
        out = raw.copy()
        out.columns = [
            str(c).strip().title() if str(c).lower() in {"open", "high", "low", "close", "volume"} else c
            for c in out.columns
        ]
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

    if len(df_5m) < 620:
        return _no_trade("NO TRADE: insufficient 5m history for 1h EMA50 convergence (need >= 620 bars).", "INSUFFICIENT_CANDLES")

    now = df_5m.index[-1]

    # Fast pre-check: 15m candles on 5m grid close only at +10m offset (:10, :25, :40, :55)
    if (now - now.floor("15min")).total_seconds() != 600:
        return _no_trade("NO TRADE: waiting for current 15m bar close.", "WAITING_FOR_15M_CLOSE")

    # Resample strictly completed 15m and 1h candles
    df_15m = _resample_completed_htf(df_5m, "15min", 3)
    df_1h = _resample_completed_htf(df_5m, "1h", 12)

    if len(df_15m) < 50 or len(df_1h) < 50:
        return _no_trade("NO TRADE: insufficient completed 15m or 1h bars.", "INSUFFICIENT_HTF_BARS")

    # Only trigger once when a 15m candle finishes at `now`
    if df_15m.index[-1] != now:
        return _no_trade("NO TRADE: waiting for current 15m bar close.", "WAITING_FOR_15M_CLOSE")
    checklist["htf_15m_close"] = True

    # 1h Trend & Strength Indicators
    df_1h["EMA20"] = ema(df_1h["Close"], 20)
    df_1h["EMA50"] = ema(df_1h["Close"], 50)
    df_1h["ADX14"] = adx(df_1h["High"], df_1h["Low"], df_1h["Close"], 14)

    last_1h = df_1h.iloc[-1]
    ema20_1h = float(last_1h["EMA20"]) if pd.notna(last_1h["EMA20"]) else float("nan")
    ema20_1h_prev3 = float(df_1h["EMA20"].iloc[-4]) if len(df_1h) >= 4 and pd.notna(df_1h["EMA20"].iloc[-4]) else float("nan")
    ema50_1h = float(last_1h["EMA50"]) if pd.notna(last_1h["EMA50"]) else float("nan")
    adx_1h = float(last_1h["ADX14"]) if pd.notna(last_1h["ADX14"]) else 0.0

    if np.isnan(ema20_1h) or np.isnan(ema20_1h_prev3) or np.isnan(ema50_1h):
        return _no_trade("NO TRADE: 1h EMA indicators warming up.", "HTF_WARMING_UP")

    is_bull_1h = ema20_1h > ema50_1h
    is_bear_1h = ema20_1h < ema50_1h
    if not is_bull_1h and not is_bear_1h:
        return _no_trade("NO TRADE: 1h EMA20 and EMA50 flat/equal.", "HTF_TREND_NEUTRAL")
    checklist["trend_1h_aligned"] = True

    if is_bull_1h and not (ema20_1h > ema20_1h_prev3):
        return _no_trade("NO TRADE: 1h EMA20 is not rising vs EMA20[-4].", "HTF_1H_EMA_NOT_RISING")
    checklist["htf_1h_ema_slope"] = True

    min_adx_1h = float(min_adx_1h)
    if adx_1h < min_adx_1h:
        return _no_trade(f"NO TRADE: 1h ADX ({adx_1h:.1f}) below {min_adx_1h:.1f}.", "HTF_ADX_WEAK")
    checklist["adx_1h_ok"] = True

    # 15m Trend & Breakout Indicators (32-bar / 8h prior high/low strictly excluding current bar)
    df_15m["EMA20"] = ema(df_15m["Close"], 20)
    df_15m["EMA50"] = ema(df_15m["Close"], 50)
    df_15m["ATR14"] = atr(df_15m["High"], df_15m["Low"], df_15m["Close"], 14)
    df_15m["VolAvg20"] = prior_volume_average(df_15m["Volume"], 20)
    df_15m["PriorHigh32"] = df_15m["High"].shift(1).rolling(32, min_periods=32).max()
    df_15m["PriorLow32"] = df_15m["Low"].shift(1).rolling(32, min_periods=32).min()

    curr_15m = df_15m.iloc[-1]
    cc = float(curr_15m["Close"])
    co = float(curr_15m["Open"])
    cv = float(curr_15m["Volume"])
    ema20_15m = float(curr_15m["EMA20"]) if pd.notna(curr_15m["EMA20"]) else float("nan")
    ema50_15m = float(curr_15m["EMA50"]) if pd.notna(curr_15m["EMA50"]) else float("nan")
    catr = float(curr_15m["ATR14"]) if pd.notna(curr_15m["ATR14"]) else float("nan")
    cvavg = float(curr_15m["VolAvg20"]) if pd.notna(curr_15m["VolAvg20"]) else float("nan")
    ph32 = float(curr_15m["PriorHigh32"]) if pd.notna(curr_15m["PriorHigh32"]) else float("nan")
    pl32 = float(curr_15m["PriorLow32"]) if pd.notna(curr_15m["PriorLow32"]) else float("nan")

    if any(np.isnan(x) for x in (ema20_15m, ema50_15m, catr, cvavg, ph32, pl32)) or catr <= 0 or cvavg <= 0:
        return _no_trade("NO TRADE: 15m breakout indicators warming up.", "HTF_15M_WARMING_UP")

    direction = None
    if is_bull_1h and cc > ph32 and cc > co:
        direction = "LONG"
    elif allow_short and is_bear_1h and cc < pl32 and cc < co:
        direction = "SHORT"

    if direction is None:
        if not allow_short and is_bear_1h and cc < pl32 and cc < co:
            return _no_trade("NO TRADE: SHORT breakouts disabled for HTF_SWING_BREAKOUT (LONG_ONLY validation rule).", "HTF_SHORT_DISABLED")
        return _no_trade("NO TRADE: no 15m 32-bar breakout aligned with 1h trend.", "NO_15M_BREAKOUT")
    checklist["breakout_15m_close"] = True

    if direction == "SHORT" and not (ema20_1h < ema20_1h_prev3):
        return _no_trade("NO TRADE: 1h EMA20 is not falling vs EMA20[-4].", "HTF_1H_EMA_NOT_FALLING")

    # 15m structural trend confirmation
    ltf_aligned = (ema20_15m > ema50_15m) if direction == "LONG" else (ema20_15m < ema50_15m)
    if not ltf_aligned:
        return _no_trade(
            f"NO TRADE: 15m EMA20 ({ema20_15m:.2f}) not aligned with 15m EMA50 ({ema50_15m:.2f}) for {direction}.",
            "LTF_15M_TREND_MISALIGNED",
        )
    checklist["ltf_15m_trend_aligned"] = True

    # Anti-chase extension filter: prevent entering over-extended spikes
    max_breakout_ext_atr = 1.50
    max_ema_ext_atr = 3.50
    breakout_ext_atr = ((cc - ph32) / catr) if direction == "LONG" else ((pl32 - cc) / catr)
    ema_ext_atr = ((cc - ema20_15m) / catr) if direction == "LONG" else ((ema20_15m - cc) / catr)
    if breakout_ext_atr > max_breakout_ext_atr:
        return _no_trade(
            f"NO TRADE: breakout extension ({breakout_ext_atr:.2f} ATR) exceeds {max_breakout_ext_atr:.2f} ATR cap.",
            "LATE_BREAKOUT_EXTENSION",
        )
    if ema_ext_atr > max_ema_ext_atr:
        return _no_trade(
            f"NO TRADE: EMA20 extension ({ema_ext_atr:.2f} ATR) exceeds {max_ema_ext_atr:.2f} ATR cap.",
            "LATE_EMA_EXTENSION",
        )
    checklist["anti_chase_ok"] = True

    min_vol_ratio = float(min_vol_ratio)
    vol_ratio = cv / max(cvavg, 1e-6)
    if vol_ratio < min_vol_ratio:
        return _no_trade(f"NO TRADE: 15m breakout volume ({vol_ratio:.2f}x) below {min_vol_ratio:.1f}x avg.", "VOLUME_BELOW_THRESHOLD")
    checklist["volume_confirmed"] = True

    # Stop loss anchored to 2.0 * 15m ATR
    stop_dist = 2.0 * catr
    stop_loss = (cc - stop_dist) if direction == "LONG" else (cc + stop_dist)

    # Friction check (including 18% GST when configured)
    _, fee_cost, spread_slip_cost = estimate_lot_risk(cc, stop_loss, cfg)
    gst_mult = 1.0 + (getattr(cfg, "gst_rate_pct", 18.0) / 100.0) if getattr(cfg, "apply_gst", False) else 1.0
    total_friction = (fee_cost * gst_mult) + spread_slip_cost
    raw_risk = abs(cc - stop_loss) * cfg.contract_size_xaut
    friction_r = total_friction / max(raw_risk, 1e-12)
    max_friction = getattr(cfg, "max_friction_to_risk_ratio", 0.25)
    if friction_r > max_friction:
        return _no_trade(f"NO TRADE: friction ({friction_r:.2f}R) exceeds tolerance ({max_friction:.2f}R).", "FRICTION_EXCEEDS_TOLERANCE")
    checklist["friction_ok"] = True

    target_r = max(getattr(cfg, "target_r", 2.0), 2.5)
    target_price, net_r = calculate_cost_adjusted_target(
        direction=direction,
        entry=cc,
        sl=stop_loss,
        cfg=cfg,
        target_r=target_r,
    )
    if net_r < 2.5:
        return _no_trade(f"NO TRADE: net R:R ({net_r:.2f}R) below 2.5R.", "RISK_REWARD_BELOW_MINIMUM")
    checklist["rr_ok"] = True

    quality_score = 0.65
    if adx_1h >= 28.0:
        quality_score += 0.15
    elif adx_1h >= 24.0:
        quality_score += 0.10
    if vol_ratio >= 1.50:
        quality_score += 0.15
    elif vol_ratio >= 1.25:
        quality_score += 0.10
    if friction_r <= 0.12:
        quality_score += 0.05
    quality_score = min(1.0, round(quality_score, 2))

    return Signal(
        direction=direction,
        entry=round(cc, 4),
        sl=round(stop_loss, 4),
        tp=round(target_price, 4),
        r_multiple=net_r,
        reason=f"Confirmed {direction} 15m 32-bar Donchian breakout aligned with 1h EMA20/EMA50 trend (1h ADX={adx_1h:.1f}, Vol={vol_ratio:.2f}x).",
        checklist=checklist.copy(),
        timestamp=str(now),
        diagnostic_code="SIGNAL_CONFIRMED",
        checklist_reasons={k: "PASSED" for k in checklist.keys() if k != "risk_ok"},
        strategy_name="HTF_SWING_BREAKOUT",
        quality_score=quality_score,
    )
