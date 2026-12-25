"""Chronological day-by-day replay of historical 5m candles with identical strategy and risk rules."""
import logging
import tempfile
from dataclasses import dataclass, asdict, field
from datetime import time as time_of_day
from pathlib import Path
from typing import List, Dict, Any, Optional, Tuple
import pandas as pd
from config.orb_settings import ORBSettings, settings
from strategy.orb_ema_volume import evaluate_orb
from risk.position_sizing import estimate_lot_risk, size_position

logger = logging.getLogger(__name__)


@dataclass
class ORBBacktestResult:
    days: int
    trades: int
    skipped_days: int
    win_rate_pct: float
    average_r: float
    profit_factor: float
    max_drawdown_pct: float
    longest_losing_streak: int
    total_r: float
    net_pnl: float
    equity_curve: List[Dict[str, Any]]
    trade_log: List[Dict[str, Any]]
    max_drawdown_r: float = 0.0
    no_setup_pct: float = 0.0
    open_positions: List[Dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def save_equity_curve_html(equity_curve: List[Dict[str, Any]], output_path: str | Path = "data/orb_equity_curve.html") -> Optional[Path]:
    """Generate and save an interactive Plotly HTML equity curve chart.

    output_path is resolved and restricted to the workspace or system temp directory
    to prevent path traversal when the argument originates from untrusted input.
    """
    if not equity_curve:
        return None
    out = Path(output_path).resolve()
    safe_bases = (Path.cwd().resolve(), Path(tempfile.gettempdir()).resolve())
    if not any(out.is_relative_to(base) for base in safe_bases):
        logger.warning("Rejected equity curve output path outside allowed directories: %s", out)
        return None
    try:
        import plotly.graph_objects as go
        dates = [p["date"] for p in equity_curve]
        equities = [p["equity"] for p in equity_curve]

        fig = go.Figure()
        fig.add_trace(go.Scatter(
            x=dates,
            y=equities,
            mode="lines+markers",
            name="Portfolio Equity",
            line=dict(color="#2563EB", width=2),
            marker=dict(size=4),
        ))
        fig.update_layout(
            title="XAUTUSD ORB Strategy Backtest Equity Curve",
            xaxis_title="Trading Session Date",
            yaxis_title="Account Equity ($)",
            template="plotly_white",
            hovermode="x unified",
        )
        out.parent.mkdir(parents=True, exist_ok=True)
        fig.write_html(out)
        return out
    except Exception as exc:  # noqa: BLE001  – plotly is optional
        logger.debug("Could not save equity curve HTML (plotly unavailable?): %s", exc)
        return None


def _build_backtest_trade_record(
    pending_trade: Dict[str, Any],
    exit_price: float,
    exit_ts: Any,
    day: Any,
    equity: float,
    exit_reason: str,
    cfg: ORBSettings,
) -> Tuple[Dict[str, Any], float, float]:
    """Compute friction-adjusted P&L, R-multiple, and trade log dict for a closed backtest trade."""
    side = pending_trade["direction"]
    lots = pending_trade["lots"]
    initial_sl = pending_trade.get("initial_sl", pending_trade["sl"])
    contract_qty = lots * cfg.contract_size_xaut
    price_delta = (exit_price - pending_trade["entry"]) if side == "LONG" else (pending_trade["entry"] - exit_price)
    gross_pnl_cash = contract_qty * price_delta

    _, _, spread_slip_cost = estimate_lot_risk(pending_trade["entry"], initial_sl, cfg)
    entry_fee = pending_trade["entry"] * cfg.contract_size_xaut * (cfg.fee_pct_per_side / 100.0)
    exit_fee = exit_price * cfg.contract_size_xaut * (cfg.fee_pct_per_side / 100.0)
    fee_cost_per_lot = entry_fee + exit_fee
    gst_rate = getattr(cfg, "gst_rate_pct", 18.0) if getattr(cfg, "apply_gst", False) else 0.0
    gst_cost_per_lot = fee_cost_per_lot * (gst_rate / 100.0)
    total_friction = (fee_cost_per_lot + gst_cost_per_lot + spread_slip_cost) * lots
    pnl_cash = gross_pnl_cash - total_friction

    risk_budget = equity * (cfg.risk_pct / 100.0)
    net_r = pnl_cash / risk_budget if risk_budget > 0 else 0.0

    record = {
        "date": str(day),
        "direction": side,
        "strategy_name": pending_trade.get("strategy_name", getattr(cfg, "strategy_type", "ORB")),
        "entry_time": str(pending_trade["time"]),
        "exit_time": str(exit_ts),
        "entry": pending_trade["entry"],
        "sl": pending_trade["sl"],
        "tp": pending_trade["tp"],
        "exit": exit_price,
        "lots": lots,
        "contract_qty": round(contract_qty, 6),
        # P&L fields are kept at full precision: at a 0.001 XAUT lot a single
        # trade can be worth well under a cent, so rounding to $0.01 destroys
        # the result. Only the display layer should round.
        "gross_pnl": round(gross_pnl_cash, 6),
        "fee_cost": round(fee_cost_per_lot * lots, 6),
        "gst_cost": round(gst_cost_per_lot * lots, 6),
        "spread_slip_cost": round(spread_slip_cost * lots, 6),
        "total_friction": round(total_friction, 6),
        "r": round(net_r, 6),
        "pnl_cash": round(pnl_cash, 6),
        "exit_reason": exit_reason,
    }
    return record, pnl_cash, net_r


def run_backtest(
    candles: pd.DataFrame,
    initial_equity: float = 10000.0,
    cfg: ORBSettings = settings,
    chart_output_path: Optional[str | Path] = "data/orb_equity_curve.html",
    strategy_fn: Optional[Any] = None,
) -> ORBBacktestResult:
    """Execute realistic chronological backtest replay across historical 5m bars.
    
    - Replays each day chronologically without future lookahead.
    - Retains prior candles for indicator warm-up.
    - Applies conservative same-candle stop/target collision resolution (SL hit).
    - Closes open positions at session close.
    - Strictly deducts commissions, spread, and slippage.
    - Accounts for zero-trade and skipped days as 0R.
    """
    if candles.empty:
        raise ValueError("No candles supplied for backtest replay.")

    if strategy_fn is None:
        strat_type = getattr(cfg, "strategy_type", "ORB").upper()
        if strat_type in {"TREND", "TREND_FOLLOWING"}:
            from strategy.trend_following import evaluate_trend_following
            strategy_eval_fn = evaluate_trend_following
        elif strat_type in {"VWAP", "VWAP_EMA"}:
            from strategy.vwap_ema import evaluate_vwap_ema
            strategy_eval_fn = evaluate_vwap_ema
        elif strat_type in {"BB", "BB_RSI", "BB_RSI_MEAN_REVERSION"}:
            from strategy.bb_rsi_mean_reversion import evaluate_bb_rsi
            strategy_eval_fn = evaluate_bb_rsi
        elif strat_type in {"BREAKOUT", "ATR_BREAKOUT", "ATR_COMPRESSION_BREAKOUT"}:
            from strategy.atr_compression_breakout import evaluate_atr_compression_breakout
            strategy_eval_fn = evaluate_atr_compression_breakout
        elif strat_type in {"SWEEP", "LIQUIDITY_SWEEP"}:
            from strategy.liquidity_sweep import evaluate_liquidity_sweep
            strategy_eval_fn = evaluate_liquidity_sweep
        elif strat_type in {"HTF_SWING_BREAKOUT", "HTF_BREAKOUT"}:
            from strategy.htf_swing_breakout import evaluate_htf_swing_breakout
            strategy_eval_fn = evaluate_htf_swing_breakout
        elif strat_type in {"MULTI", "MULTI_STRATEGY", "PORTFOLIO", "ARBITRATED"}:
            from strategy.arbitrator import evaluate_arbitrated_portfolio
            strategy_eval_fn = evaluate_arbitrated_portfolio
        elif strat_type in {"ADAPTIVE", "META", "META_ADAPTIVE"}:
            from services.adaptive_meta_engine import AdaptiveStrategyMetaLearner, select_adaptive_signal
            _bt_learner = AdaptiveStrategyMetaLearner(cfg=cfg)
            strategy_eval_fn = lambda f, c: select_adaptive_signal(f, c, meta_learner=_bt_learner).winning_signal
        else:
            strategy_eval_fn = evaluate_orb
    else:
        strategy_eval_fn = strategy_fn

    df = candles.copy()
    idx = pd.DatetimeIndex(pd.to_datetime(df.index))
    if idx.tz is None:
        idx = idx.tz_localize(cfg.timezone, ambiguous="raise", nonexistent="raise")
    else:
        idx = idx.tz_convert(cfg.timezone)
    df.index = idx
    if not df.index.is_monotonic_increasing:
        df = df.sort_index()

    ts_to_iloc = {t: idx for idx, t in enumerate(df.index)}
    day_groups = {d: group for d, group in df.groupby(df.index.date)}
    days = list(day_groups.keys())
    equity = float(initial_equity)
    peak_equity = equity
    max_drawdown = 0.0

    curve: List[Dict[str, Any]] = []
    trades: List[Dict[str, Any]] = []
    skipped_days = 0
    current_losing_streak = 0
    longest_losing_streak = 0

    session_start_t = time_of_day.fromisoformat(getattr(cfg, "session_start", "09:00"))
    strat_type = getattr(cfg, "strategy_type", "ORB")
    if strat_type == "ORB":
        min_offset = getattr(cfg, "orb_minutes", 15)
    else:
        min_offset = getattr(cfg, "no_entry_minutes_after_open", 0)
    earliest_min = session_start_t.hour * 60 + session_start_t.minute + min_offset
    earliest_entry_t = time_of_day(hour=min(23, earliest_min // 60), minute=earliest_min % 60)
    last_entry_t = time_of_day.fromisoformat(getattr(cfg, "last_entry_time", "22:00"))
    session_end_t = time_of_day.fromisoformat(getattr(cfg, "session_end", "23:30"))

    pending_trade = None
    for day in days:
        day_frame = day_groups[day]
        day_r = 0.0
        trades_today = 0
        last_loss_exit_i: Optional[int] = None

        for i in range(1, len(day_frame) + 1):
            ts = day_frame.index[i - 1]
            candle = day_frame.iloc[i - 1]

            # If in an active position, check if current bar hits Stop Loss or Take Profit or Session End
            if pending_trade and (ts > pending_trade["time"]):
                side = pending_trade["direction"]
                sl = pending_trade["sl"]
                tp = pending_trade["tp"]
                initial_sl = pending_trade.get("initial_sl", sl)
                current_stage = pending_trade.get("stage", 0)

                # Strict chronological causality: check exit against existing SL/TP from bar i-1 FIRST
                hit_sl = float(candle["Low"]) <= sl if side == "LONG" else float(candle["High"]) >= sl
                hit_tp = float(candle["High"]) >= tp if side == "LONG" else float(candle["Low"]) <= tp
                hit_session_end = getattr(cfg, "close_at_eod", True) and (ts.time() >= session_end_t)

                if hit_sl or hit_tp or hit_session_end:
                    # Conservative rule: if both SL and TP are touched in the same 5m bar, SL wins
                    if hit_sl:
                        exit_price = sl
                        exit_reason = "SL" if current_stage == 0 else ("BE" if current_stage == 1 else "TRAILING_SL")
                    elif hit_tp:
                        exit_price = tp
                        exit_reason = "TP"
                    else:
                        exit_price = float(candle["Close"])
                        exit_reason = "SESSION_END"

                    record, pnl_cash, net_r = _build_backtest_trade_record(
                        pending_trade, exit_price, ts, day, equity, exit_reason, cfg
                    )
                    equity += pnl_cash
                    day_r += net_r
                    trades_today += 1
                    trades.append(record)

                    if net_r < 0:
                        current_losing_streak += 1
                        longest_losing_streak = max(longest_losing_streak, current_losing_streak)
                        last_loss_exit_i = i - 1
                    else:
                        current_losing_streak = 0

                    pending_trade = None

                    # If hit max trades or daily loss limit, stop trading for the day
                    max_trades = getattr(cfg, "max_trades_per_day", 1)
                    daily_loss_limit = getattr(cfg, "daily_loss_limit_r", 2.0)
                    if trades_today >= max_trades or day_r <= -daily_loss_limit:
                        break
                elif getattr(cfg, "enable_multi_stage_exits", False):
                    # Trade survived bar i: evaluate excursion to ratchet SL for subsequent bar i+1
                    risk_dist = abs(pending_trade["entry"] - initial_sl)
                    if risk_dist > 0:
                        c_high = float(candle["High"])
                        c_low = float(candle["Low"])
                        favorable = (c_high - pending_trade["entry"]) if side == "LONG" else (pending_trade["entry"] - c_low)
                        r_achieved = favorable / risk_dist
                        be_trigger = getattr(cfg, "breakeven_trigger_r", 1.0)
                        trail_mode = str(getattr(cfg, "exit_trail_mode", "LADDER")).upper()

                        if trail_mode == "PROFIT_LOCK":
                            lock_trigger = float(getattr(cfg, "profit_lock_trigger_r", 1.5))
                            lock_r = float(getattr(cfg, "profit_lock_r", 0.75))
                            if r_achieved >= lock_trigger and current_stage < 4:
                                pending_trade["stage"] = 4
                                pending_trade["sl"] = (
                                    round(pending_trade["entry"] + (lock_r * risk_dist), 2)
                                    if side == "LONG"
                                    else round(pending_trade["entry"] - (lock_r * risk_dist), 2)
                                )
                        else:
                            # Calibrated 4-stage ladder matching DeltaLiveExecutor within [0, 2.0R] target window:
                            # Stage 4: +1.8R -> lock +1.30R (reachable prior to +2.0R Take-Profit)
                            # Stage 3: +1.4R -> lock +0.90R
                            # Stage 2: +1.0R -> lock +0.40R
                            # Stage 1: +be_trigger -> Breakeven (+/- 0.10)
                            if r_achieved >= 1.8 and current_stage < 4:
                                pending_trade["stage"] = 4
                                pending_trade["sl"] = round(pending_trade["entry"] + (1.30 * risk_dist), 2) if side == "LONG" else round(pending_trade["entry"] - (1.30 * risk_dist), 2)
                            elif r_achieved >= 1.4 and current_stage < 3:
                                pending_trade["stage"] = 3
                                pending_trade["sl"] = round(pending_trade["entry"] + (0.90 * risk_dist), 2) if side == "LONG" else round(pending_trade["entry"] - (0.90 * risk_dist), 2)
                            elif r_achieved >= 1.0 and current_stage < 2:
                                pending_trade["stage"] = 2
                                pending_trade["sl"] = round(pending_trade["entry"] + (0.40 * risk_dist), 2) if side == "LONG" else round(pending_trade["entry"] - (0.40 * risk_dist), 2)
                            elif r_achieved >= be_trigger and current_stage < 1:
                                pending_trade["stage"] = 1
                                pending_trade["sl"] = round(pending_trade["entry"] + 0.10, 2) if side == "LONG" else round(pending_trade["entry"] - 0.10, 2)

            # If no active trade and past last entry cutoff, skip remaining bars of the day
            if pending_trade is None and ts.time() > last_entry_t:
                break

            # Evaluate strategy on current completed candle prefix if no active trade and guards pass
            max_trades = getattr(cfg, "max_trades_per_day", 1)
            daily_loss_limit = getattr(cfg, "daily_loss_limit_r", 2.0)
            cooldown_bars = getattr(cfg, "cooldown_bars_after_loss", 6)
            cooldown_active = (last_loss_exit_i is not None) and ((i - 1) < last_loss_exit_i + cooldown_bars)
            in_window = earliest_entry_t <= ts.time() <= last_entry_t

            can_evaluate = (
                in_window
                and pending_trade is None
                and trades_today < max_trades
                and day_r > -daily_loss_limit
                and not cooldown_active
            )

            if can_evaluate:
                loc = ts_to_iloc[ts]
                needs_htf_bars = (
                    strat_type.upper() in {
                        "TREND", "TREND_FOLLOWING", "ORB", "ORB_EMA_VOLUME",
                        "HTF_SWING_BREAKOUT", "HTF_BREAKOUT",
                        "ADAPTIVE", "META", "META_ADAPTIVE",
                        "MULTI", "MULTI_STRATEGY", "PORTFOLIO", "ARBITRATED",
                    }
                    or getattr(strategy_eval_fn, "__name__", "") in {"evaluate_htf_swing_breakout", "evaluate_trend_following", "evaluate_orb"}
                )
                lookback_bars = max(900, int(getattr(cfg, "trend_1h_lookback_candles", 1200))) if needs_htf_bars else 300
                prefix = df.iloc[max(0, loc - lookback_bars):loc + 1]
                sig = strategy_eval_fn(prefix, cfg)
                if sig.direction in {"LONG", "SHORT"} and sig.timestamp == str(ts):
                    # Size trade with risk engine
                    decision = size_position(sig.entry, sig.sl, equity, cfg)
                    if decision.approved:
                        pending_trade = {
                            "direction": sig.direction,
                            "strategy_name": getattr(sig, "strategy_name", getattr(cfg, "strategy_type", "ORB")),
                            "entry": float(sig.entry),
                            "sl": float(sig.sl),
                            "initial_sl": float(sig.sl),
                            "tp": float(sig.tp),
                            "lots": decision.lots,
                            "stage": 0,
                            "entry_i": i - 1,
                            "time": ts,
                        }

        # Close any position still open at the end of the day at the day's final close price (if close_at_eod)
        close_at_eod = getattr(cfg, "close_at_eod", True)
        if pending_trade is not None and close_at_eod:
            last_ts = day_frame.index[-1]
            exit_price = float(day_frame["Close"].iloc[-1])
            record, pnl_cash, net_r = _build_backtest_trade_record(
                pending_trade, exit_price, last_ts, day, equity, "END_OF_DAY", cfg
            )
            equity += pnl_cash
            day_r += net_r
            trades_today += 1
            trades.append(record)

            if net_r < 0:
                current_losing_streak += 1
                longest_losing_streak = max(longest_losing_streak, current_losing_streak)
            else:
                current_losing_streak = 0

            pending_trade = None

        if trades_today == 0:
            skipped_days += 1

        peak_equity = max(peak_equity, equity)
        drawdown_pct = ((peak_equity - equity) / peak_equity * 100.0) if peak_equity > 0 else 0.0
        max_drawdown = max(max_drawdown, drawdown_pct)

        curve.append({
            "date": str(day),
            "equity": round(equity, 6),
            "daily_r": round(day_r, 6),
        })

    # Record any unclosed open position at the end of the backtest replay
    open_positions_report: List[Dict[str, Any]] = []
    if pending_trade is not None:
        last_candle_close = float(df["Close"].iloc[-1])
        contract_qty = pending_trade["lots"] * cfg.contract_size_xaut
        side = pending_trade["direction"]
        unrealized = contract_qty * (
            (last_candle_close - pending_trade["entry"])
            if side == "LONG"
            else (pending_trade["entry"] - last_candle_close)
        )
        open_positions_report.append({
            **pending_trade,
            "current_price": last_candle_close,
            "unrealized_pnl": round(unrealized, 2),
            "contract_qty": round(contract_qty, 4),
        })

    r_multiples = [t["r"] for t in trades]
    wins = [r for r in r_multiples if r > 0]
    losses = [r for r in r_multiples if r < 0]
    win_rate = (len(wins) / len(trades) * 100.0) if trades else 0.0
    avg_r = (sum(r_multiples) / len(r_multiples)) if r_multiples else 0.0

    sum_wins = sum(wins)
    sum_losses = abs(sum(losses))
    profit_factor = (sum_wins / sum_losses) if sum_losses > 0 else (float("inf") if sum_wins > 0 else 0.0)
    # Kept at full precision: on a $5.66 account with a 0.001 XAUT lot a whole
    # split can be worth less than a cent. Rounding here is what previously
    # turned a +0.06R OOS split into a reported "$+0.0000".
    net_pnl = round(equity - float(initial_equity), 6)

    # Compute max drawdown in R terms
    cum_r = 0.0
    peak_r = 0.0
    max_dd_r = 0.0
    for t in trades:
        cum_r += t["r"]
        if cum_r > peak_r:
            peak_r = cum_r
        dd_r = peak_r - cum_r
        if dd_r > max_dd_r:
            max_dd_r = dd_r

    no_setup_pct = round((skipped_days / len(days) * 100.0) if days else 0.0, 2)

    if chart_output_path:
        save_equity_curve_html(curve, chart_output_path)

    return ORBBacktestResult(
        days=len(days),
        trades=len(trades),
        skipped_days=skipped_days,
        win_rate_pct=round(win_rate, 2),
        average_r=round(avg_r, 6),
        profit_factor=round(profit_factor, 2) if profit_factor != float("inf") else 999.0,
        max_drawdown_pct=round(max_drawdown, 2),
        longest_losing_streak=longest_losing_streak,
        total_r=round(sum(r_multiples), 6),
        net_pnl=net_pnl,
        equity_curve=curve,
        trade_log=trades,
        max_drawdown_r=round(max_dd_r, 4),
        no_setup_pct=no_setup_pct,
        open_positions=open_positions_report,
    )
