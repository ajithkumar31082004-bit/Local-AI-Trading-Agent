"""EMA20 Crossover strategy - direct entries on 5m EMA20 crossovers without 1h filters."""
import math
from dataclasses import dataclass, asdict
from typing import Any, Optional, Dict, List
import pandas as pd
from zoneinfo import ZoneInfo
from config.orb_settings import ORBSettings, settings
from risk.position_sizing import estimate_lot_risk, size_position


@dataclass
class Signal:
    direction: str  # "LONG", "SHORT", or "NO TRADE"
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
    strategy_name: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class SteppedSLState:
    entry: float
    initial_sl: float
    stepped_at_entry: bool = False
    stepped_price: Optional[float] = None
    activation_price: Optional[float] = None
    profit_lock_pct_of_target: float = 0.50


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
    )


def calculate_cost_adjusted_target(
    direction: str,
    entry: float,
    sl: float,
    cfg: ORBSettings,
    target_r: float = 2.0,
) -> tuple[float, float]:
    """Calculate target price such that net reward-to-risk ratio is at least target_r after all trading costs.

    Returns (target_price, net_r).
    """
    round_trip_cost_rate = (2.0 * cfg.fee_pct_per_side + cfg.spread_pct_round_trip + cfg.slippage_pct_round_trip) / 100.0
    cost_per_unit = entry * round_trip_cost_rate

    raw_risk = abs(entry - sl)
    effective_risk = raw_risk + cost_per_unit
    effective_reward_needed = target_r * effective_risk
    raw_reward = effective_reward_needed + cost_per_unit

    if direction == "LONG":
        target = entry + raw_reward
        net_reward = (target - entry) - cost_per_unit
        net_r = net_reward / max(effective_risk, 1e-12)
    else:
        target = entry - raw_reward
        net_reward = (entry - target) - cost_per_unit
        net_r = net_reward / max(effective_risk, 1e-12)

    return round(target, 4), round(net_r, 4)


def calculate_stepped_sl(
    direction: str,
    entry: float,
    target: float,
    profit_lock_pct: float = 0.50,
) -> tuple[float, float]:
    """Calculate stepped stop-loss level.

    Moves SL to entry level when unrealized profit reaches profit_lock_pct of target distance.
    This locks in +0.25R gain (0.50 * 0.50R = 0.25R).

    Returns (stepped_sl_price, activation_price).
    """
    target_distance = abs(target - entry)
    activation_distance = profit_lock_pct * target_distance

    if direction == "LONG":
        activation_price = entry + activation_distance
        stepped_price = entry
    else:
        activation_price = entry - activation_distance
        stepped_price = entry

    return stepped_price, activation_price


def update_stepped_sl_state(
    state: SteppedSLState,
    direction: str,
    current_price: float,
    cfg: ORBSettings,
) -> SteppedSLState:
    """Update stepped SL state based on current price.

    Once price moves in favor by the activation threshold, move SL to entry level.
    """
    if state.stepped_at_entry:
        return state

    activation_distance = abs(state.activation_price - state.entry) if state.activation_price else 0
    if direction == "LONG":
        if current_price >= state.activation_price:
            return SteppedSLState(
                entry=state.entry,
                initial_sl=state.initial_sl,
                stepped_at_entry=True,
                stepped_price=state.stepped_price,
                activation_price=state.activation_price,
                profit_lock_pct_of_target=state.profit_lock_pct_of_target,
            )
    else:
        if current_price <= state.activation_price:
            return SteppedSLState(
                entry=state.entry,
                initial_sl=state.initial_sl,
                stepped_at_entry=True,
                stepped_price=state.stepped_price,
                activation_price=state.activation_price,
                profit_lock_pct_of_target=state.profit_lock_pct_of_target,
            )

    return state


def calculate_position_sizing(
    direction: str,
    entry: float,
    sl: float,
    cfg: ORBSettings = settings,
) -> tuple[int, float]:
    """Calculate position size using the risk module's size_position function.

    Returns (lots, risk_per_lot).
    """
    equity = cfg.equity if hasattr(cfg, 'equity') else 10000.0
    risk_decision = size_position(entry, sl, equity, cfg)
    if not risk_decision.approved:
        return 0, 0.0
    risk_per_lot = risk_decision.estimated_loss_at_sl
    return risk_decision.lots, risk_per_lot


def evaluate_ema20_crossover(
    frame: pd.DataFrame,
    cfg: ORBSettings = settings,
    equity: Optional[float] = None,
) -> Signal:
    """Evaluate EMA20 crossovers on 5m candles for direct entry.

    No 1h trend alignment or ADX filters - enters directly on EMA20 crossover.
    Uses stepped auto-switching stop-loss: moves SL to entry level when
    unrealized profit reaches 50% of target distance (locking +0.25R gain).
    """
    checklist = {
        "ema20_crossover": False,
        "candle_confirm": False,
        "volume_ok": False,
        "rr_ok": False,
        "risk_ok": None,
    }

    if frame.empty:
        return _no_trade(
            "NO TRADE: no candle data available.",
            checklist,
            checklist_reasons={"ema20_crossover": "NO_CANDLE_DATA"},
        )

    df = frame.copy()
    if isinstance(df.index, pd.DatetimeIndex) and df.index.tz is None:
        df.index = df.index.tz_localize(cfg.timezone)

    min_candles = max(cfg.ema_period + 5, 20)
    if len(df) < min_candles:
        return _no_trade(
            f"NO TRADE: insufficient candles for EMA20 crossover ({len(df)} < {min_candles}).",
            checklist,
            checklist_reasons={"ema20_crossover": "INSUFFICIENT_CANDLES"},
        )

    close = float(df["Close"].iloc[-1])
    prev_close = float(df["Close"].iloc[-2]) if len(df) >= 2 else close
    high = float(df["High"].iloc[-1])
    low = float(df["Low"].iloc[-1])
    vol = float(df["Volume"].iloc[-1]) if "Volume" in df.columns else None

    ema_period = int(getattr(cfg, "ema_period", 20) or 20)
    ema20_series = df["Close"].ewm(span=ema_period, adjust=False, min_periods=1).mean()
    ema20_current = float(ema20_series.iloc[-1])
    ema20_prev = float(ema20_series.iloc[-2]) if len(df) >= 2 else ema20_current
    # Use 3-bar slope (15m trend direction on 5m bars); a 1-bar EMA slope is
    # mathematically identical in sign to (close - ema20_current).
    ema20_slope_ref = float(ema20_series.iloc[-4]) if len(df) >= 4 else ema20_prev
    ema20_slope = ema20_current - ema20_slope_ref

    if vol is not None:
        if len(df) >= 21:
            vol_avg = float(df["Volume"].iloc[-21:-1].mean())
        else:
            vol_avg = float(df["Volume"].iloc[:-1].mean()) if len(df) >= 2 else float(df["Volume"].mean())
    else:
        vol_avg = None

    atr_period = int(getattr(cfg, "atr_period", 14) or 14)
    has_ohlc = "High" in df.columns and "Low" in df.columns and "Close" in df.columns
    if has_ohlc:
        highs = df["High"]
        lows = df["Low"]
        closes = df["Close"]
        prev_closes = closes.shift(1)
        tr = pd.DataFrame({
            "tr1": highs - lows,
            "tr2": (highs - prev_closes).abs(),
            "tr3": (lows - prev_closes).abs(),
        }).max(axis=1)
        atr_series = tr.rolling(window=atr_period, min_periods=1).mean()
        atr = float(atr_series.iloc[-1])
        prev_atr = float(atr_series.iloc[-2]) if len(atr_series) >= 2 else atr
    else:
        atr = 0.0
        prev_atr = 0.0

    # Strict SHORT-ONLY EMA 20 Crossover (5-minute candle close relative to EMA 20):
    #   When ema20_disable_ema_exit=True: pure Fixed Bracket mode (no early EMA exit;
    #   close > EMA20 simply blocks new SHORT entries).
    #   When ema20_disable_ema_exit=False: 2 consec closes > EMA20 + exit_buffer -> CLOSE SHORT.
    exit_buffer = max(0.25 * atr, 0.50)
    prev_exit_buffer = max(0.25 * prev_atr, 0.50)
    exit_confirm_bars = max(1, int(getattr(cfg, "ema20_exit_confirm_bars", 2) or 2))
    disable_ema_exit = bool(getattr(cfg, "ema20_disable_ema_exit", False))
    allow_long = bool(getattr(cfg, "ema20_allow_long", False))
    min_atr_entry = float(getattr(cfg, "ema20_min_atr_usd", 1.50))
    min_15m_adx = float(getattr(cfg, "ema20_min_15m_adx", 20.0))
    min_1h_vol_ratio = float(getattr(cfg, "ema20_min_1h_volume_ratio", 0.0) or 0.0)
    max_chop_14 = float(getattr(cfg, "ema20_max_chop_14", 0.0) or 0.0)

    if disable_ema_exit and close > ema20_current and not allow_long:
        return Signal(
            direction="NO TRADE",
            entry=None,
            sl=None,
            tp=None,
            r_multiple=0.0,
            reason=(
                f"NO TRADE: 5m close above EMA{ema_period} ({close:.2f} > {ema20_current:.2f}). "
                f"Pure fixed-bracket mode active (EMA20_DISABLE_EMA_EXIT=true) — holding any open SHORT to SL/TP."
            ),
            checklist=checklist,
            timestamp=str(df.index[-1]),
            checklist_reasons={"ema20_crossover": "CLOSE_ABOVE_EMA20_NO_ENTRY"},
            strategy_name="EMA20_CROSSOVER",
        )

    if not disable_ema_exit:
        curr_above_buf = close > ema20_current + exit_buffer
        if curr_above_buf:
            if exit_confirm_bars >= 2:
                prev_above_buf = prev_close > ema20_prev + prev_exit_buffer
                confirmed_exit = prev_above_buf
            else:
                confirmed_exit = True

            if confirmed_exit:
                is_crossover = prev_close <= ema20_prev
                return Signal(
                    direction="NO TRADE",
                    entry=None,
                    sl=None,
                    tp=None,
                    r_multiple=0.0,
                    reason=(
                        f"EMA{ema_period} {exit_confirm_bars}-bar confirmed close above buffer "
                        f"({close:.2f} > {ema20_current + exit_buffer:.2f}, EMA={ema20_current:.2f}, buf={exit_buffer:.2f})"
                        f"{' [CROSSOVER]' if is_crossover else ''}: "
                        f"Strict SHORT-ONLY mode — close any open SHORT immediately; never open LONG."
                    ),
                    checklist=checklist,
                    timestamp=str(df.index[-1]),
                    checklist_reasons={"ema20_crossover": "CLOSE_ABOVE_EMA20_EXIT_SHORT"},
                    strategy_name="EMA20_CROSSOVER",
                )
            return Signal(
                direction="NO TRADE",
                entry=None,
                sl=None,
                tp=None,
                r_multiple=0.0,
                reason=(
                    f"NO TRADE: 1st 5m close above EMA{ema_period} buffer "
                    f"({close:.2f} > {ema20_current + exit_buffer:.2f}, awaiting bar 2/{exit_confirm_bars}). "
                    f"Holding any open SHORT to filter single-bar spikes."
                ),
                checklist=checklist,
                timestamp=str(df.index[-1]),
                checklist_reasons={"ema20_crossover": "EXIT_CONFIRM_PENDING_HOLD_SHORT"},
                strategy_name="EMA20_CROSSOVER",
            )
        elif close > ema20_current:
            return Signal(
                direction="NO TRADE",
                entry=None,
                sl=None,
                tp=None,
                r_multiple=0.0,
                reason=(
                    f"NO TRADE: 5m close inside EMA{ema_period} exit buffer "
                    f"({ema20_current:.2f} < {close:.2f} <= {ema20_current + exit_buffer:.2f}, buf={exit_buffer:.2f}). "
                    f"Holding any open SHORT to avoid fee-bleed whipsaws."
                ),
                checklist=checklist,
                timestamp=str(df.index[-1]),
                checklist_reasons={"ema20_crossover": "INSIDE_EXIT_BUFFER_HOLD_SHORT"},
                strategy_name="EMA20_CROSSOVER",
            )

    cand_dir: Optional[str] = None
    if close < ema20_current:
        cand_dir = "SHORT"
    elif allow_long and close > ema20_current:
        cand_dir = "LONG"

    direction = None
    is_crossover = False
    adx_15m_val: Optional[float] = None
    chop_14_val: Optional[float] = None
    vol_1h_val: Optional[float] = None

    if cand_dir is not None:
        # Respect ORB_SKIP_WEEKENDS for new entries (exits above are still allowed)
        if getattr(cfg, "skip_weekends", False) and isinstance(df.index, pd.DatetimeIndex):
            bar_dt = df.index[-1].tz_convert(ZoneInfo(cfg.timezone))
            if bar_dt.weekday() >= 5:
                return Signal(
                    direction="NO TRADE",
                    entry=None,
                    sl=None,
                    tp=None,
                    r_multiple=0.0,
                    reason=(
                        f"NO TRADE: weekend session skipped (ORB_SKIP_WEEKENDS=true, "
                        f"{bar_dt.strftime('%A')} in {cfg.timezone})."
                    ),
                    checklist=checklist,
                    timestamp=str(df.index[-1]),
                    checklist_reasons={"ema20_crossover": "WEEKEND_SKIPPED"},
                    strategy_name="EMA20_CROSSOVER",
                )

        # Skip configured hours in cfg.timezone (e.g. "12,13,14,15,16,17" to avoid afternoon chop)
        skip_hours_raw = str(getattr(cfg, "ema20_skip_hours_ist", "") or "").strip()
        if skip_hours_raw and isinstance(df.index, pd.DatetimeIndex):
            try:
                skip_hours = {int(h.strip()) for h in skip_hours_raw.split(",") if h.strip() != ""}
            except ValueError:
                skip_hours = set()
            bar_dt = df.index[-1].tz_convert(ZoneInfo(cfg.timezone))
            if bar_dt.hour in skip_hours:
                return Signal(
                    direction="NO TRADE",
                    entry=None,
                    sl=None,
                    tp=None,
                    r_multiple=0.0,
                    reason=(
                        f"NO TRADE: session hour {bar_dt.hour:02d}:xx {cfg.timezone} skipped "
                        f"(EMA20_SKIP_HOURS_IST={skip_hours_raw})."
                    ),
                    checklist=checklist,
                    timestamp=str(df.index[-1]),
                    checklist_reasons={"ema20_crossover": "SESSION_HOUR_SKIPPED"},
                    strategy_name="EMA20_CROSSOVER",
                )

        # Chop / volatility entry filter: require ATR(14) >= min_atr_entry and aligned 3-bar EMA20 slope
        if has_ohlc and atr < min_atr_entry:
            return Signal(
                direction="NO TRADE",
                entry=None,
                sl=None,
                tp=None,
                r_multiple=0.0,
                reason=(
                    f"NO TRADE: low-volatility chop filter blocked {cand_dir} "
                    f"(5m ATR({atr_period})=${atr:.2f} < ${min_atr_entry:.2f})."
                ),
                checklist=checklist,
                timestamp=str(df.index[-1]),
                checklist_reasons={"ema20_crossover": "LOW_VOLATILITY_CHOP"},
                strategy_name="EMA20_CROSSOVER",
            )
        if cand_dir == "SHORT" and ema20_slope >= 0:
            return Signal(
                direction="NO TRADE",
                entry=None,
                sl=None,
                tp=None,
                r_multiple=0.0,
                reason=(
                    f"NO TRADE: EMA{ema_period} 3-bar slope is not negative "
                    f"({ema20_slope:+.4f} >= 0); skipping counter-drift SHORT."
                ),
                checklist=checklist,
                timestamp=str(df.index[-1]),
                checklist_reasons={"ema20_crossover": "EMA20_SLOPE_NOT_NEGATIVE"},
                strategy_name="EMA20_CROSSOVER",
            )
        if cand_dir == "LONG" and ema20_slope <= 0:
            return Signal(
                direction="NO TRADE",
                entry=None,
                sl=None,
                tp=None,
                r_multiple=0.0,
                reason=(
                    f"NO TRADE: EMA{ema_period} 3-bar slope is not positive "
                    f"({ema20_slope:+.4f} <= 0); skipping counter-drift LONG."
                ),
                checklist=checklist,
                timestamp=str(df.index[-1]),
                checklist_reasons={"ema20_crossover": "EMA20_SLOPE_NOT_POSITIVE"},
                strategy_name="EMA20_CROSSOVER",
            )

        # Completed 15m ADX(14) >= 20 chop filter (zero look-ahead via shift(1))
        if has_ohlc and min_15m_adx > 0 and isinstance(df.index, pd.DatetimeIndex):
            r15 = df.resample("15min").agg({
                "Open": "first", "High": "max", "Low": "min", "Close": "last"
            }).dropna()
            if len(r15) >= 29:
                up = r15["High"].diff()
                down = -r15["Low"].diff()
                plus_dm = up.where((up > down) & (up > 0), 0.0)
                minus_dm = down.where((down > up) & (down > 0), 0.0)
                prev_c15 = r15["Close"].shift(1)
                tr15 = pd.concat([
                    r15["High"] - r15["Low"],
                    (r15["High"] - prev_c15).abs(),
                    (r15["Low"] - prev_c15).abs(),
                ], axis=1).max(axis=1)
                atr15 = tr15.ewm(alpha=1.0 / 14.0, adjust=False, min_periods=14).mean()
                pdi = 100.0 * plus_dm.ewm(alpha=1.0 / 14.0, adjust=False, min_periods=14).mean() / atr15.replace(0, float("nan"))
                mdi = 100.0 * minus_dm.ewm(alpha=1.0 / 14.0, adjust=False, min_periods=14).mean() / atr15.replace(0, float("nan"))
                dx = 100.0 * (pdi - mdi).abs() / (pdi + mdi).replace(0, float("nan"))
                adx15_series = dx.ewm(alpha=1.0 / 14.0, adjust=False, min_periods=14).mean()
                # Use last COMPLETED 15m bar (shift 1) to prevent look-ahead
                adx_15m = float(adx15_series.iloc[-2])
                if pd.notna(adx_15m):
                    adx_15m_val = adx_15m
                if pd.notna(adx_15m) and adx_15m < min_15m_adx:
                    return Signal(
                        direction="NO TRADE",
                        entry=None,
                        sl=None,
                        tp=None,
                        r_multiple=0.0,
                        reason=(
                            f"NO TRADE: 15m ADX(14) too weak for {cand_dir} "
                            f"({adx_15m:.1f} < {min_15m_adx:.1f}); skipping choppy market."
                        ),
                        checklist=checklist,
                        timestamp=str(df.index[-1]),
                        checklist_reasons={"ema20_crossover": "LOW_15M_ADX"},
                        strategy_name="EMA20_CROSSOVER",
                    )

        # Liquidity gate 1: 5m Choppiness Index(14) < max_chop_14 (completed 5m bars)
        if has_ohlc and len(df) >= 15:
            tr_sum_14 = tr.rolling(window=14, min_periods=14).sum().iloc[-1]
            hh_14 = highs.rolling(window=14, min_periods=14).max().iloc[-1]
            ll_14 = lows.rolling(window=14, min_periods=14).min().iloc[-1]
            rng_14 = float(hh_14 - ll_14)
            if pd.notna(tr_sum_14) and rng_14 > 1e-12:
                chop_14_val = 100.0 * math.log10(max(float(tr_sum_14) / rng_14, 1e-9)) / math.log10(14.0)
        if max_chop_14 > 0 and chop_14_val is not None and chop_14_val >= max_chop_14:
            return Signal(
                direction="NO TRADE",
                entry=None,
                sl=None,
                tp=None,
                r_multiple=0.0,
                reason=(
                    f"NO TRADE: 5m Choppiness Index(14) too high for {cand_dir} "
                    f"({chop_14_val:.1f} >= {max_chop_14:.1f}); skipping choppy sideways range."
                ),
                checklist=checklist,
                timestamp=str(df.index[-1]),
                checklist_reasons={"ema20_crossover": "HIGH_CHOP_14"},
                strategy_name="EMA20_CROSSOVER",
            )

        # Liquidity gate 2: strictly completed 1h volume ratio >= min_1h_vol_ratio
        if "Volume" in df.columns and isinstance(df.index, pd.DatetimeIndex):
            r1h = df["Volume"].resample("1h", label="left", closed="left").sum()
            if len(r1h) >= 7:
                last_5m_end = df.index[-1] + pd.Timedelta(minutes=5)
                last_1h_end = r1h.index[-1] + pd.Timedelta(hours=1)
                completed_1h = r1h if last_1h_end <= last_5m_end else r1h.iloc[:-1]
                if len(completed_1h) >= 6:
                    prior_window = completed_1h.iloc[-21:-1] if len(completed_1h) >= 21 else completed_1h.iloc[:-1]
                    prior_avg = float(prior_window.mean()) if len(prior_window) > 0 else 0.0
                    if prior_avg > 1e-9:
                        vol_1h_val = float(completed_1h.iloc[-1]) / prior_avg
        if min_1h_vol_ratio > 0 and vol_1h_val is not None and vol_1h_val < min_1h_vol_ratio:
            return Signal(
                direction="NO TRADE",
                entry=None,
                sl=None,
                tp=None,
                r_multiple=0.0,
                reason=(
                    f"NO TRADE: completed 1h volume ratio too low for {cand_dir} "
                    f"({vol_1h_val:.2f}x < {min_1h_vol_ratio:.2f}x prior 20h avg); skipping dead liquidity."
                ),
                checklist=checklist,
                timestamp=str(df.index[-1]),
                checklist_reasons={"ema20_crossover": "LOW_1H_VOLUME_RATIO"},
                strategy_name="EMA20_CROSSOVER",
            )

        # Max extension cap: avoid chasing stretched moves far from 5m EMA20
        max_ext_atr = float(getattr(cfg, "ema20_max_extension_atr", 1.5))
        if has_ohlc and max_ext_atr > 0 and atr > 1e-9:
            ext_atr = ((ema20_current - close) if cand_dir == "SHORT" else (close - ema20_current)) / atr
            if ext_atr > max_ext_atr:
                rel_word = "below" if cand_dir == "SHORT" else "above"
                code = "OVEREXTENDED_BELOW_EMA20" if cand_dir == "SHORT" else "OVEREXTENDED_ABOVE_EMA20"
                return Signal(
                    direction="NO TRADE",
                    entry=None,
                    sl=None,
                    tp=None,
                    r_multiple=0.0,
                    reason=(
                        f"NO TRADE: price overextended {rel_word} EMA{ema_period} "
                        f"({ext_atr:.2f} ATR > {max_ext_atr:.2f} ATR); skipping chase {cand_dir}."
                    ),
                    checklist=checklist,
                    timestamp=str(df.index[-1]),
                    checklist_reasons={"ema20_crossover": code},
                    strategy_name="EMA20_CROSSOVER",
                )

        # Optional 5m volume participation gate (compared against strictly prior 20-bar avg)
        min_vol_ratio = float(getattr(cfg, "ema20_min_volume_ratio", 0.0))
        if min_vol_ratio > 0 and vol is not None and vol_avg is not None and vol_avg > 1e-9:
            curr_vol_ratio = vol / vol_avg
            if curr_vol_ratio < min_vol_ratio:
                return Signal(
                    direction="NO TRADE",
                    entry=None,
                    sl=None,
                    tp=None,
                    r_multiple=0.0,
                    reason=(
                        f"NO TRADE: 5m volume ratio too low for {cand_dir} "
                        f"({curr_vol_ratio:.2f}x < {min_vol_ratio:.2f}x prior 20-bar avg)."
                    ),
                    checklist=checklist,
                    timestamp=str(df.index[-1]),
                    checklist_reasons={"ema20_crossover": "LOW_VOLUME_RATIO"},
                    strategy_name="EMA20_CROSSOVER",
                )

        direction = cand_dir
        is_crossover = (prev_close >= ema20_prev) if cand_dir == "SHORT" else (prev_close <= ema20_prev)

    if direction is None:
        return Signal(
            direction="NO TRADE",
            entry=None,
            sl=None,
            tp=None,
            r_multiple=0.0,
            reason=f"NO TRADE: 5m candle closed exactly at EMA{ema_period} ({ema20_current:.2f}).",
            checklist=checklist,
            timestamp=str(df.index[-1]),
            checklist_reasons={"ema20_crossover": "AT_EMA20"},
            strategy_name="EMA20_CROSSOVER",
        )

    checklist["ema20_crossover"] = True
    checklist["candle_confirm"] = True

    if vol_avg is not None and vol is not None:
        vol_ratio = vol / max(vol_avg, 1e-6)
        if vol_ratio >= 1.0:
            checklist["volume_ok"] = True

    if has_ohlc:
        entry = close
        fixed_sl_usd = float(getattr(cfg, "ema20_fixed_sl_usd", 0.0) or 0.0)
        if fixed_sl_usd > 0:
            sl_distance = max(fixed_sl_usd, entry * 0.0015)
        else:
            sl_distance = max(atr * 1.5, entry * 0.0015)
        if direction == "LONG":
            sl = close - sl_distance
        else:
            sl = close + sl_distance
    else:
        if direction == "LONG":
            entry = close
            sl = close * 0.995
        else:
            entry = close
            sl = close * 1.005

    target_r = max(getattr(cfg, 'target_r', 2.0), 2.0)
    target_price, net_r = calculate_cost_adjusted_target(direction, entry, sl, cfg, target_r)

    if net_r < 2.0:
        return _no_trade(
            f"NO TRADE: net R ({net_r:.2f}) below 2.0 after costs.",
            checklist,
            checklist_reasons={"rr_ok": "R_BELOW_MINIMUM"},
        )

    checklist["rr_ok"] = True

    profit_lock_pct = getattr(cfg, 'stepped_sl_profit_lock_pct', 0.50)
    stepped_price, activation_price = calculate_stepped_sl(direction, entry, target_price, profit_lock_pct)

    stepped_state = SteppedSLState(
        entry=entry,
        initial_sl=sl,
        stepped_price=stepped_price,
        activation_price=activation_price,
        profit_lock_pct_of_target=profit_lock_pct,
    )

    eff_equity = float(equity) if equity is not None else float(getattr(cfg, 'paper_initial_equity', 10000.0))
    sizing = size_position(entry, sl, eff_equity, cfg)
    checklist["risk_ok"] = bool(sizing.approved)
    if not sizing.approved or sizing.lots <= 0:
        return _no_trade(
            f"NO TRADE: position sizing rejected ({sizing.reason}).",
            checklist,
            timestamp=str(df.index[-1]),
            checklist_reasons={
                "ema20_crossover": "PASSED",
                "candle_confirm": "PASSED",
                "volume_ok": "PASSED" if checklist["volume_ok"] else "BELOW_THRESHOLD",
                "rr_ok": "PASSED",
                "risk_ok": "SIZING_REJECTED",
            },
        )

    quality_score = 0.85 if is_crossover else 0.78
    if checklist.get("volume_ok"):
        quality_score += 0.08
    if net_r >= 2.2:
        quality_score += 0.07
    quality_score = min(1.0, round(quality_score, 2))

    ext_dist = (close - ema20_current) if direction == "LONG" else (ema20_current - close)
    ext_str = f"{(ext_dist / atr):.2f}" if (has_ohlc and atr > 1e-9) else "n/a"
    vol_str = f"{(vol / max(vol_avg, 1e-6)):.2f}x" if (vol is not None and vol_avg is not None) else "n/a"
    adx_str = f"{adx_15m_val:.1f}" if adx_15m_val is not None else "n/a"
    chop_str = f"{chop_14_val:.1f}" if chop_14_val is not None else "n/a"
    vol1h_str = f"{vol_1h_val:.2f}x" if vol_1h_val is not None else "n/a"
    hr_str = df.index[-1].tz_convert(ZoneInfo(cfg.timezone)).strftime("%H:%M") if isinstance(df.index, pd.DatetimeIndex) else "n/a"
    fixed_sl_cfg = float(getattr(cfg, "ema20_fixed_sl_usd", 0.0) or 0.0)
    use_trailing = bool(getattr(cfg, "enable_multi_stage_exits", False))
    exit_tag = ", pure bracket / no EMA exit" if disable_ema_exit else ""
    if fixed_sl_cfg > 0 and not use_trailing:
        sl_desc = f"fixed ${abs(sl - entry):.2f} SL ({sl:.2f}, no trailing{exit_tag})"
    elif not use_trailing:
        sl_desc = f"fixed ATR SL ({sl:.2f}, no trailing{exit_tag})"
    else:
        sl_desc = f"trailing SL ({str(getattr(cfg, 'exit_trail_mode', 'LADDER')).upper()}, initial {sl:.2f}{exit_tag})"
    mode_label = "Bidirectional (L+S)" if allow_long else "Strict SHORT-ONLY"

    return Signal(
        direction=direction,
        entry=round(entry, 4),
        sl=round(sl, 4),
        tp=round(target_price, 4),
        r_multiple=net_r,
        reason=(
            f"EMA{ema_period} 5m close {'above' if direction == 'LONG' else 'below'} "
            f"({close:.2f} {'>' if direction == 'LONG' else '<'} {ema20_current:.2f})"
            f"{' [CROSSOVER]' if is_crossover else ''}. "
            f"Why taken: ext={ext_str} ATR, slope={ema20_slope:+.4f}, vol={vol_str}, "
            f"vol1h={vol1h_str}, CHOP14={chop_str}, 15m_ADX={adx_str}, ATR5=${atr:.2f}, time={hr_str} {cfg.timezone}. "
            f"{mode_label} {direction} with {sl_desc}, TP={target_price:.2f} ({net_r:.2f}R)."
        ),
        checklist=checklist,
        timestamp=str(df.index[-1]),
        stepped_sl=stepped_price,
        quality_score=quality_score,
        checklist_reasons={
            "ema20_crossover": "PASSED",
            "candle_confirm": "PASSED",
            "volume_ok": "PASSED" if checklist["volume_ok"] else "BELOW_THRESHOLD",
            "rr_ok": "PASSED",
            "risk_ok": "PASSED",
        },
        strategy_name="EMA20_CROSSOVER",
    )


def check_opposite_cross_exit(
    signal: Signal,
    current_price: float,
    direction: str,
) -> Optional[str]:
    """Check if opposite EMA20 crossover has developed.

    Returns 'EXIT' if opposite cross detected, None otherwise.
    """
    if direction == "LONG" and current_price < signal.entry:
        ema20_prev = signal.entry * 0.999
        if current_price < ema20_prev:
            return "EXIT_OPPOSITE_CROSS"
    elif direction == "SHORT" and current_price > signal.entry:
        ema20_prev = signal.entry * 1.001
        if current_price > ema20_prev:
            return "EXIT_OPPOSITE_CROSS"
    return None


def evaluate_orb_ema20_crossover(
    frame: pd.DataFrame,
    cfg: ORBSettings = settings,
) -> Signal:
    """Alias for evaluate_ema20_crossover for backtest dispatcher compatibility."""
    return evaluate_ema20_crossover(frame, cfg)