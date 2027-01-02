"""9/21 EMA + Bearish MSS + FVG Retest Strategy (Strict Short-Only, Fixed 2.5R TP).

Exact winning variant validated on 60-day Delta Exchange India 5m XAUTUSD data:
- Strict Short-Only: 9 EMA < 21 EMA
- Bearish MSS: 5m close below most recent confirmed fractal swing low (zero look-ahead)
- Bearish FVG: High[i] < Low[i-2] with gap >= 0.3 * ATR(14) formed within 10 bars of MSS
- Entry: LIMIT order at fvg_low (expires after 24 bars or if close > SL or EMA9 >= EMA21)
- Stop-Loss: above confirmed swing high + max(0.25 * ATR, $0.50), with 0.15% minimum floor
- Take-Profit: FIXED 2.5R cost-adjusted (trailing SL ladder disabled for this strategy)
- Weekend gate: respects ORB_SKIP_WEEKENDS=true
"""

from dataclasses import dataclass, asdict
from typing import Any, Dict, Optional
from zoneinfo import ZoneInfo
import numpy as np
import pandas as pd

from config.orb_settings import ORBSettings, settings
from risk.position_sizing import size_position


@dataclass
class Signal:
    direction: str  # "SHORT" or "NO TRADE" (never "LONG")
    entry: Optional[float]
    sl: Optional[float]
    tp: Optional[float]
    r_multiple: float
    reason: str
    checklist: Dict[str, Any]
    timestamp: Optional[str] = None
    stepped_sl: Optional[float] = None
    quality_score: float = 0.0
    checklist_reasons: Optional[Dict[str, str]] = None
    strategy_name: Optional[str] = "EMA9_21_FVG"
    order_type: str = "LIMIT"
    expiry_bars: int = 24
    fvg_low: Optional[float] = None
    fvg_high: Optional[float] = None
    swing_high: Optional[float] = None
    disable_trailing_sl: bool = True

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _no_trade(
    reason: str,
    checklist: Dict[str, Any],
    timestamp: Optional[str] = None,
    checklist_reasons: Optional[Dict[str, str]] = None,
) -> Signal:
    return Signal(
        direction="NO TRADE",
        entry=None,
        sl=None,
        tp=None,
        r_multiple=0.0,
        reason=reason,
        checklist=checklist,
        timestamp=timestamp,
        checklist_reasons=checklist_reasons or {},
        strategy_name="EMA9_21_FVG",
    )


def _round_trip_cost_pct(cfg: ORBSettings) -> float:
    """Estimate round-trip transaction cost fraction (fees incl. GST + spread + slippage)."""
    fee_pct_rt = 2.0 * float(getattr(cfg, "fee_pct_per_side", 0.012))
    if getattr(cfg, "apply_gst", True):
        fee_pct_rt *= 1.0 + float(getattr(cfg, "gst_rate_pct", 18.0)) / 100.0
    total_pct = (
        fee_pct_rt
        + float(getattr(cfg, "spread_pct_round_trip", 0.005))
        + float(getattr(cfg, "slippage_pct_round_trip", 0.005))
    )
    return total_pct / 100.0


def evaluate_ema9_21_fvg(
    frame: pd.DataFrame,
    cfg: ORBSettings = settings,
    equity: Optional[float] = None,
    pivot_lb: int = 3,
    min_fvg_atr: float = 0.30,
    mss_lookback: int = 10,
    max_wait_bars: int = 24,
    target_r: float = 2.5,
) -> Signal:
    """Evaluate 5m candles for a Strict Short-Only 9/21 EMA + Bearish MSS + FVG retest setup.

    Uses strictly causal (zero look-ahead) fractal swing highs/lows confirmed after
    ``pivot_lb`` bars on each side. Returns a SHORT LIMIT signal at ``fvg_low`` with
    structure SL above the confirmed swing high (plus buffer and 0.15% floor) and a
    FIXED 2.5R cost-adjusted Take-Profit.
    """
    checklist: Dict[str, Any] = {
        "ema9_below_ema21": False,
        "bearish_mss": False,
        "fvg_confirmed": False,
        "retest_active": False,
        "rr_ok": False,
        "risk_ok": None,
    }

    if frame.empty:
        return _no_trade(
            "NO TRADE: no candle data available.",
            checklist,
            checklist_reasons={"ema9_below_ema21": "NO_CANDLE_DATA"},
        )

    df = frame.copy()
    if isinstance(df.index, pd.DatetimeIndex) and df.index.tz is None:
        df.index = df.index.tz_localize(cfg.timezone)

    min_candles = max(30, pivot_lb * 2 + 15)
    if len(df) < min_candles:
        return _no_trade(
            f"NO TRADE: insufficient candles for EMA9_21_FVG ({len(df)} < {min_candles}).",
            checklist,
            timestamp=str(df.index[-1]),
            checklist_reasons={"ema9_below_ema21": "INSUFFICIENT_CANDLES"},
        )

    ts = str(df.index[-1])

    # Respect ORB_SKIP_WEEKENDS for new SHORT entries
    if getattr(cfg, "skip_weekends", False) and isinstance(df.index, pd.DatetimeIndex):
        bar_dt = df.index[-1].tz_convert(ZoneInfo(cfg.timezone))
        if bar_dt.weekday() >= 5:
            return _no_trade(
                f"NO TRADE: weekend session skipped (ORB_SKIP_WEEKENDS=true, {bar_dt.strftime('%A')} in {cfg.timezone}).",
                checklist,
                timestamp=ts,
                checklist_reasons={"ema9_below_ema21": "WEEKEND_SKIPPED"},
            )

    highs = df["High"].astype(float).values
    lows = df["Low"].astype(float).values
    closes = df["Close"].astype(float).values

    ema9 = df["Close"].astype(float).ewm(span=9, adjust=False, min_periods=1).mean().values
    ema21 = df["Close"].astype(float).ewm(span=21, adjust=False, min_periods=1).mean().values

    prev_c = df["Close"].astype(float).shift(1)
    tr = pd.concat(
        [
            df["High"].astype(float) - df["Low"].astype(float),
            (df["High"].astype(float) - prev_c).abs(),
            (df["Low"].astype(float) - prev_c).abs(),
        ],
        axis=1,
    ).max(axis=1)
    atr_period = int(getattr(cfg, "atr_period", 14) or 14)
    atr_vals = tr.rolling(window=atr_period, min_periods=1).mean().values

    min_sl_usd = max(0.0, float(getattr(cfg, "fvg_min_sl_usd", 0.0) or 0.0))
    max_sl_usd = max(0.0, float(getattr(cfg, "fvg_max_sl_usd", 0.0) or 0.0))

    # Scan strictly causally from warmup to latest bar to track confirmed swings,
    # bearish MSS, and active pending FVG limit setup (expiry + invalidation).
    last_swing_high = np.nan
    last_swing_low = np.nan
    last_mss_bar = -999
    pending: Optional[Dict[str, Any]] = None
    last_invalid_reason: Optional[str] = None

    for i in range(len(df)):
        h, l, c = highs[i], lows[i], closes[i]
        e9, e21, atr = ema9[i], ema21[i], atr_vals[i]

        # Confirm fractal swing high/low strictly after pivot_lb bars (zero look-ahead)
        p = i - pivot_lb
        if p >= pivot_lb:
            win_h = highs[p - pivot_lb : p + pivot_lb + 1]
            win_l = lows[p - pivot_lb : p + pivot_lb + 1]
            if highs[p] == win_h.max():
                last_swing_high = float(highs[p])
            if lows[p] == win_l.min():
                last_swing_low = float(lows[p])

        # Bearish MSS: close below most recent confirmed swing low
        if not np.isnan(last_swing_low) and c < last_swing_low:
            last_mss_bar = i

        # Check invalidation / expiry of existing pending setup
        if pending is not None:
            if i > pending["expires_i"]:
                pending = None
                last_invalid_reason = "FVG_EXPIRED"
            elif c > pending["sl"]:
                pending = None
                last_invalid_reason = "FVG_INVALIDATED_ABOVE_SL"
            elif e9 >= e21:
                pending = None
                last_invalid_reason = "FVG_INVALIDATED_EMA9_ABOVE_EMA21"

        # Detect new Bearish FVG after Bearish MSS while EMA9 < EMA21
        if (
            pending is None
            and i >= 2
            and (i - last_mss_bar) <= mss_lookback
            and e9 < e21
            and not np.isnan(last_swing_high)
        ):
            fvg_low = float(h)
            fvg_high = float(lows[i - 2])
            gap = fvg_high - fvg_low
            if gap > 0 and gap >= min_fvg_atr * atr:
                buf = max(0.25 * atr, 0.50)
                sl_cand = last_swing_high + buf
                if sl_cand > fvg_low + 0.50:
                    eff_sl_dist = max(sl_cand - fvg_low, fvg_low * 0.0015, min_sl_usd)
                    if max_sl_usd > 0 and eff_sl_dist > max_sl_usd:
                        last_invalid_reason = "FVG_SL_ABOVE_MAX_CAP"
                    else:
                        pending = {
                            "fvg_low": fvg_low,
                            "fvg_high": fvg_high,
                            "swing_high": last_swing_high,
                            "sl": fvg_low + eff_sl_dist,
                            "atr": float(atr),
                            "gap": float(gap),
                            "created_i": i,
                            "expires_i": i + max_wait_bars,
                        }
                        last_invalid_reason = None

    curr_e9 = float(ema9[-1])
    curr_e21 = float(ema21[-1])
    if curr_e9 < curr_e21:
        checklist["ema9_below_ema21"] = True
    else:
        return _no_trade(
            f"NO TRADE: EMA9 ({curr_e9:.2f}) >= EMA21 ({curr_e21:.2f}); strict SHORT-ONLY requires bearish EMA stack.",
            checklist,
            timestamp=ts,
            checklist_reasons={"ema9_below_ema21": last_invalid_reason or "EMA9_NOT_BELOW_EMA21"},
        )

    if last_mss_bar < 0:
        return _no_trade(
            "NO TRADE: no confirmed bearish Market Structure Shift (MSS) detected.",
            checklist,
            timestamp=ts,
            checklist_reasons={"bearish_mss": "NO_BEARISH_MSS"},
        )
    checklist["bearish_mss"] = True

    if pending is None:
        return _no_trade(
            f"NO TRADE: awaiting qualifying Bearish FVG (gap >= {min_fvg_atr:.2f}*ATR) after MSS.",
            checklist,
            timestamp=ts,
            checklist_reasons={"fvg_confirmed": last_invalid_reason or "NO_QUALIFYING_FVG"},
        )

    checklist["fvg_confirmed"] = True
    checklist["retest_active"] = True

    entry = pending["fvg_low"]
    # Stop-loss above confirmed swing high + buffer, respecting 0.15% floor and optional Fix 2b SL floor/cap
    min_floor = entry * 0.0015
    sl_dist = max(pending["sl"] - entry, min_floor, min_sl_usd)
    if max_sl_usd > 0 and sl_dist > max_sl_usd:
        return _no_trade(
            f"NO TRADE: FVG SL distance (${sl_dist:.2f}) exceeds FVG_MAX_SL_USD (${max_sl_usd:.2f}).",
            checklist,
            timestamp=ts,
            checklist_reasons={
                "ema9_below_ema21": "PASSED",
                "bearish_mss": "PASSED",
                "fvg_confirmed": "PASSED",
                "retest_active": "PASSED",
                "rr_ok": "SL_ABOVE_MAX_CAP",
            },
        )
    sl = entry + sl_dist

    # FIXED 2.5R cost-adjusted Take-Profit (trailing SL ladder disabled for this strategy)
    cost_pct = _round_trip_cost_pct(cfg)
    fixed_r = float(target_r)
    tp_dist = fixed_r * sl_dist + entry * cost_pct
    tp = max(0.01, entry - tp_dist)
    checklist["rr_ok"] = True

    eff_equity = float(equity) if equity is not None else float(getattr(cfg, "paper_initial_equity", 10000.0))
    sizing = size_position(entry, sl, eff_equity, cfg)
    checklist["risk_ok"] = bool(sizing.approved)
    if not sizing.approved or sizing.lots <= 0:
        return _no_trade(
            f"NO TRADE: position sizing rejected ({sizing.reason}).",
            checklist,
            timestamp=ts,
            checklist_reasons={
                "ema9_below_ema21": "PASSED",
                "bearish_mss": "PASSED",
                "fvg_confirmed": "PASSED",
                "retest_active": "PASSED",
                "rr_ok": "PASSED",
                "risk_ok": "SIZING_REJECTED",
            },
        )

    bars_remaining = max(0, pending["expires_i"] - (len(df) - 1))
    return Signal(
        direction="SHORT",
        entry=round(entry, 4),
        sl=round(sl, 4),
        tp=round(tp, 4),
        r_multiple=round(fixed_r, 2),
        reason=(
            f"9/21 EMA Bearish MSS + FVG LIMIT SHORT @ {entry:.2f} "
            f"(FVG [{pending['fvg_low']:.2f}-{pending['fvg_high']:.2f}], gap={pending['gap']:.2f}, "
            f"swingH={pending['swing_high']:.2f}, SL={sl:.2f}, FIXED {fixed_r:.1f}R TP={tp:.2f}, "
            f"expires in {bars_remaining} bars)."
        ),
        checklist=checklist,
        timestamp=ts,
        quality_score=0.90,
        checklist_reasons={
            "ema9_below_ema21": "PASSED",
            "bearish_mss": "PASSED",
            "fvg_confirmed": "PASSED",
            "retest_active": "PASSED",
            "rr_ok": "PASSED",
            "risk_ok": "PASSED",
        },
        strategy_name="EMA9_21_FVG",
        order_type="LIMIT",
        expiry_bars=bars_remaining,
        fvg_low=round(pending["fvg_low"], 4),
        fvg_high=round(pending["fvg_high"], 4),
        swing_high=round(pending["swing_high"], 4),
        disable_trailing_sl=True,
    )
