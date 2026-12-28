"""Trade context extraction, exchange fill reconciliation, and post-trade email/journal workflow."""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import time
from typing import Any, Dict, List, Optional
import pandas as pd
import requests

from indicators.orb_indicators import add_orb_indicators, adx, atr, resample_to_15m, resample_to_1h, htf_1h_context
from journal.orb_journal import send_email_alert, send_telegram_alert
from journal.trade_analysis import (
    TradeAnalysisJournal,
    _parse_iso,
    _safe_float,
    format_trade_close_email,
    format_trade_entry_email,
)


def extract_trade_context(
    frame: Optional[pd.DataFrame],
    signal: Any,
    risk_result: Optional[Any] = None,
    strategy_name: Optional[str] = None,
    account_equity: Optional[float] = None,
) -> Dict[str, Any]:
    """Capture complete signal rationale, checklist, sizing, and multi-timeframe indicator snapshot."""
    sig_dict = signal.to_dict() if hasattr(signal, "to_dict") else dict(signal or {})
    strat = sig_dict.get("strategy_name") or strategy_name or "ORB_EMA_VOLUME"
    snapshot: Dict[str, Any] = {}

    if frame is not None and not frame.empty:
        try:
            src = frame.tail(1500).copy()
            prep = add_orb_indicators(src.tail(300).copy())
            last = prep.iloc[-1]
            vol_avg = float(last.get("VolumeAvg20Prior") or last.get("VOL_AVG") or 0.0)
            vol = float(last.get("Volume") or 0.0)
            snapshot["close_5m"] = round(float(last["Close"]), 4)
            if pd.notna(last.get("EMA20")):
                snapshot["ema20_5m"] = round(float(last["EMA20"]), 4)
            atr_5m_val = last.get("ATR") if pd.notna(last.get("ATR")) else last.get("ATR14")
            if pd.notna(atr_5m_val):
                snapshot["atr_5m"] = round(float(atr_5m_val), 4)
            if vol_avg > 0:
                snapshot["volume_ratio_5m"] = round(vol / vol_avg, 3)

            if isinstance(src.index, pd.DatetimeIndex):
                ohlcv_15m = resample_to_15m(src[["Open", "High", "Low", "Close", "Volume"]])
                if len(ohlcv_15m) >= 35:
                    ema20_15 = ohlcv_15m["Close"].ewm(span=20, adjust=False).mean()
                    atr14_15 = atr(ohlcv_15m["High"], ohlcv_15m["Low"], ohlcv_15m["Close"], 14)
                    vol_avg_15 = ohlcv_15m["Volume"].rolling(20).mean().shift(1)
                    prior_high_32 = ohlcv_15m["High"].shift(1).rolling(32).max()
                    c15 = float(ohlcv_15m["Close"].iloc[-1])
                    e15 = float(ema20_15.iloc[-1])
                    a15 = float(atr14_15.iloc[-1]) if pd.notna(atr14_15.iloc[-1]) else 0.0
                    va15 = float(vol_avg_15.iloc[-1]) if pd.notna(vol_avg_15.iloc[-1]) else 0.0
                    ph32 = float(prior_high_32.iloc[-1]) if pd.notna(prior_high_32.iloc[-1]) else 0.0
                    snapshot["close_15m"] = round(c15, 4)
                    snapshot["ema20_15m"] = round(e15, 4)
                    if a15 > 0:
                        snapshot["atr_15m"] = round(a15, 4)
                        snapshot["extension_atr"] = round((c15 - e15) / a15, 3)
                    if va15 > 0:
                        snapshot["volume_ratio_15m"] = round(float(ohlcv_15m["Volume"].iloc[-1]) / va15, 3)
                    if ph32 > 0:
                        snapshot["prior_high_32"] = round(ph32, 4)

                # Keep the diagnostic aligned with the strategy: one shared helper
                # with the same lookback the gate uses (trend_1h_lookback_candles,
                # default 1200) so trend_1h_strength and the post-trade review
                # cannot disagree on the same candle.
                from config.orb_settings import settings as _cfg_settings
                lookback = int(getattr(_cfg_settings, "trend_1h_lookback_candles", 1200))
                htf = htf_1h_context(src, lookback)
                if htf["bars_1h"] >= 30:
                    snapshot["close_1h"] = round(htf["close_1h"], 4)
                    snapshot["ema20_1h"] = round(htf["ema20_1h"], 4)
                    snapshot["ema50_1h"] = round(htf["ema50_1h"], 4)
                    if htf["adx_1h"] is not None:
                        snapshot["adx_1h"] = round(htf["adx_1h"], 2)
                # 1h volume ratio, labelled explicitly by timeframe.
                ohlcv_1h = resample_to_1h(src[["Open", "High", "Low", "Close", "Volume"]])
                if len(ohlcv_1h) >= 2:
                    v1h = ohlcv_1h["Volume"].astype(float)
                    prior1h = v1h.shift(1).rolling(20, min_periods=5).mean().iloc[-1]
                    if pd.notna(prior1h) and prior1h > 0:
                        snapshot["volume_ratio_1h"] = round(float(v1h.iloc[-1] / prior1h), 3)
        except Exception:
            pass

    risk_dict: Dict[str, Any] = {}
    if risk_result is not None:
        risk_dict = risk_result.to_dict() if hasattr(risk_result, "to_dict") else dict(risk_result)

    return {
        "strategy_name": strat,
        "signal_reason": sig_dict.get("reason"),
        "diagnostic_code": sig_dict.get("diagnostic_code"),
        "quality_score": sig_dict.get("quality_score"),
        "expected_r": sig_dict.get("r_multiple"),
        "checklist": sig_dict.get("checklist") or {},
        "checklist_reasons": sig_dict.get("checklist_reasons") or {},
        "indicator_snapshot": snapshot,
        "risk": risk_dict,
        "account_equity_entry": account_equity,
    }


def fetch_delta_fills(client: Any, product_id: Optional[int] = None, page_size: int = 50) -> List[Dict[str, Any]]:
    """Fetch recent authenticated trade fills from Delta Exchange (/v2/fills)."""
    if hasattr(client, "get_fills"):
        res = client.get_fills(product_id=product_id, page_size=page_size)
        if isinstance(res, dict) and res.get("success"):
            return list(res.get("result") or [])
        return []

    if not getattr(client, "api_key", "") or not getattr(client, "api_secret", ""):
        return []

    path = "/v2/fills"
    params: Dict[str, Any] = {"page_size": int(page_size)}
    if product_id is not None:
        params["product_id"] = int(product_id)
    query_str = "&".join(f"{k}={v}" for k, v in params.items())
    try:
        headers = client._get_headers("GET", path, query_string=query_str)
        resp = requests.get(f"{client.base_url}{path}", headers=headers, params=params, timeout=getattr(client, "timeout", 10))
        if resp.status_code == 200:
            payload = resp.json()
            if payload.get("success"):
                return list(payload.get("result") or [])
    except Exception:
        return []
    return []


def record_and_notify_live_entry(
    *,
    journal: TradeAnalysisJournal,
    client_order_id: str,
    exchange_order_id: Optional[str],
    symbol: str,
    direction: str,
    candle_timestamp: str,
    entry_price: float,
    stop_loss: float,
    take_profit: float,
    lots: int,
    order_status: str,
    actual_entry_price: Optional[float] = None,
    risk_usd: Optional[float] = None,
    account_equity: Optional[float] = None,
    trade_context: Optional[Dict[str, Any]] = None,
    mode: str = "LIVE",
) -> None:
    """Persist structured live trade entry rationale and send email alert."""
    ctx = trade_context or {}
    expected_r = _safe_float(ctx.get("expected_r"))
    if expected_r is None and abs(entry_price - stop_loss) > 1e-9:
        expected_r = round(abs(take_profit - entry_price) / abs(entry_price - stop_loss), 3)

    entry_ts = datetime.now(timezone.utc).isoformat()
    strategy_name = ctx.get("strategy_name") or "HTF_SWING_BREAKOUT"
    eq = _safe_float(ctx.get("account_equity_entry"))
    if eq is None:
        eq = _safe_float(account_equity)

    resolved_actual_entry = _safe_float(actual_entry_price)
    if resolved_actual_entry is None and order_status == "FILLED":
        resolved_actual_entry = entry_price

    journal.record_trade_entry(
        client_order_id=client_order_id,
        exchange_order_id=exchange_order_id,
        candle_timestamp=candle_timestamp,
        entry_timestamp=entry_ts,
        mode=mode,
        symbol=symbol,
        strategy_name=strategy_name,
        direction=direction,
        entry_price=entry_price,
        actual_entry_price=resolved_actual_entry,
        stop_loss=stop_loss,
        take_profit=take_profit,
        expected_r=expected_r,
        lots=lots,
        risk_usd=risk_usd,
        account_equity_entry=eq,
        quality_score=_safe_float(ctx.get("quality_score")),
        diagnostic_code=ctx.get("diagnostic_code"),
        signal_reason=ctx.get("signal_reason"),
        checklist=ctx.get("checklist"),
        checklist_reasons=ctx.get("checklist_reasons"),
        indicator_snapshot=ctx.get("indicator_snapshot"),
    )

    subject, body = format_trade_entry_email(
        {
            "mode": mode,
            "symbol": symbol,
            "direction": direction,
            "strategy_name": strategy_name,
            "entry_timestamp": entry_ts,
            "candle_timestamp": candle_timestamp,
            "order_status": order_status,
            "lots": lots,
            "entry_price": entry_price,
            "stop_loss": stop_loss,
            "take_profit": take_profit,
            "expected_r": expected_r,
            "risk_usd": risk_usd,
            "account_equity_entry": eq,
            "client_order_id": client_order_id,
            "exchange_order_id": exchange_order_id,
            "signal_reason": ctx.get("signal_reason"),
            "diagnostic_code": ctx.get("diagnostic_code"),
            "quality_score": ctx.get("quality_score"),
            "checklist": ctx.get("checklist"),
            "checklist_reasons": ctx.get("checklist_reasons"),
            "indicator_snapshot": ctx.get("indicator_snapshot"),
        }
    )
    send_email_alert(subject, body)


def _infer_exit_reason(direction: str, exit_price: Optional[float], sl: Optional[float], tp: Optional[float]) -> str:
    if exit_price is None:
        return "EXCHANGE_CLOSED"
    tol = max(0.02, exit_price * 0.0005)
    if direction == "LONG":
        if tp is not None and exit_price >= tp - tol:
            return "TAKE_PROFIT"
        if sl is not None and exit_price <= sl + tol:
            return "STOP_LOSS"
    else:
        if tp is not None and exit_price <= tp + tol:
            return "TAKE_PROFIT"
        if sl is not None and exit_price >= sl - tol:
            return "STOP_LOSS"
    return "EXCHANGE_CLOSED"


def _fill_timestamp_seconds(fill: Dict[str, Any]) -> Optional[float]:
    raw = fill.get("created_at") or fill.get("timestamp")
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        return val / 1e6 if val > 1e14 else (val / 1e3 if val > 1e11 else val)
    dt = _parse_iso(str(raw))
    return dt.timestamp() if dt else None


def reconcile_live_trades(
    *,
    journal: TradeAnalysisJournal,
    reconciliation_service: Any,
    account_service: Any,
    client: Any,
    symbol: str,
    product_id: int,
    settling_asset: str = "USD",
    contract_value: float = 0.001,
    mode: str = "LIVE",
    risk_state: Any = None,
    candles: Optional[pd.DataFrame] = None,
    cfg: Optional[Any] = None,
) -> List[Dict[str, Any]]:
    """Detect closed or cancelled live trades, log gain/loss analysis, and send close emails."""
    open_trades = journal.get_open_trades(symbol=symbol, mode=mode)
    if not open_trades:
        return []

    closed_results: List[Dict[str, Any]] = []
    acc_state = None
    fills_cache: Optional[List[Dict[str, Any]]] = None

    cancelled_states = {
        "CANCELLED",
        "EXPIRED_UNFILLED",
        "CANCELLED_BY_KILL_SWITCH",
        "NOT_FOUND_ON_EXCHANGE",
        "REJECTED",
        "FAILED",
    }

    for idx, trade in enumerate(open_trades):
        cid = trade["client_order_id"]
        rec = reconciliation_service.get_order(cid) if reconciliation_service else None
        if rec and rec.status in {"PENDING", "ACCEPTED", "OPEN", "PARTIALLY_FILLED"}:
            rec = reconciliation_service.reconcile_with_exchange(cid, client)

        if rec and rec.status in cancelled_states and (rec.filled_size or 0) == 0:
            journal.mark_order_cancelled(cid, reason=rec.status)
            continue

        entry_filled = bool(
            (rec and (rec.status == "FILLED" or (rec.filled_size or 0) > 0))
            or trade.get("actual_entry_price") is not None
        )
        if rec and rec.avg_fill_price is not None:
            journal.update_entry_fill(
                cid,
                actual_entry_price=rec.avg_fill_price,
                exchange_order_id=rec.exchange_order_id,
            )
            trade["actual_entry_price"] = rec.avg_fill_price
            trade["exchange_order_id"] = rec.exchange_order_id or trade.get("exchange_order_id")

        if not entry_filled:
            continue

        if acc_state is None:
            acc_state = account_service.get_account_state(settling_asset)
        if not acc_state or not acc_state.is_valid:
            continue

        has_open_position = any(
            int(pos.get("product_id", 0) or 0) == int(product_id)
            and abs(float(pos.get("size") or 0)) > 0
            for pos in (acc_state.open_positions or [])
        )
        if has_open_position:
            continue

        if fills_cache is None:
            fills_cache = fetch_delta_fills(client, product_id=product_id, page_size=50)

        entry_dt = _parse_iso(trade.get("entry_timestamp"))
        entry_sec = (entry_dt.timestamp() - 5.0) if entry_dt else 0.0
        next_entry_sec = float("inf")
        if idx + 1 < len(open_trades):
            next_dt = _parse_iso(open_trades[idx + 1].get("entry_timestamp"))
            if next_dt:
                next_entry_sec = next_dt.timestamp()

        direction = trade.get("direction", "LONG")
        entry_side = "buy" if direction == "LONG" else "sell"
        close_side = "sell" if direction == "LONG" else "buy"
        ex_order_id = str(trade.get("exchange_order_id") or "")

        entry_fills: List[Dict[str, Any]] = []
        closing_fills: List[Dict[str, Any]] = []

        for f in fills_cache:
            f_pid = f.get("product_id")
            if f_pid is not None and int(f_pid) != int(product_id):
                continue
            ts = _fill_timestamp_seconds(f)
            if ts is not None and (ts < entry_sec or ts > next_entry_sec):
                continue
            f_side = str(f.get("side") or "").lower()
            f_oid = str(f.get("order_id") or "")
            f_cid = str(f.get("client_order_id") or "")
            if (ex_order_id and f_oid == ex_order_id) or (f_cid and f_cid == cid) or f_side == entry_side:
                entry_fills.append(f)
            elif f_side == close_side:
                closing_fills.append(f)

        if not closing_fills:
            continue

        total_qty = sum(abs(float(f.get("size") or 0)) for f in closing_fills)
        if total_qty <= 0:
            continue

        weighted_px = sum(
            abs(float(f.get("size") or 0)) * float(f.get("price") or 0)
            for f in closing_fills
        ) / total_qty

        entry_qty = sum(abs(float(f.get("size") or 0)) for f in entry_fills)
        if entry_qty > 0:
            fill_entry_px = sum(
                abs(float(f.get("size") or 0)) * float(f.get("price") or 0)
                for f in entry_fills
            ) / entry_qty
            if fill_entry_px > 0:
                journal.update_entry_fill(
                    cid,
                    actual_entry_price=round(fill_entry_px, 4),
                    exchange_order_id=trade.get("exchange_order_id"),
                )
                trade["actual_entry_price"] = round(fill_entry_px, 4)

        entry_px = _safe_float(trade.get("actual_entry_price")) or _safe_float(trade.get("entry_price")) or weighted_px
        has_exchange_rpnl = any(f.get("realized_pnl") is not None and f.get("realized_pnl") != "" for f in closing_fills)
        if has_exchange_rpnl:
            gross_pnl = sum(float(f.get("realized_pnl") or 0.0) for f in closing_fills)
        else:
            sign = 1.0 if direction == "LONG" else -1.0
            gross_pnl = sign * (weighted_px - entry_px) * total_qty * float(contract_value)

        # Delta fills typically report commission as a fee value (sometimes signed negative)
        fees_paid = sum(abs(float(f.get("commission") or 0.0)) for f in (entry_fills + closing_fills))
        net_pnl = gross_pnl - fees_paid

        last_fill_ts = max((_fill_timestamp_seconds(f) or time.time()) for f in closing_fills)
        exit_dt = datetime.fromtimestamp(last_fill_ts, tz=timezone.utc)
        exit_iso = exit_dt.isoformat()
        exit_reason = _infer_exit_reason(
            direction,
            weighted_px,
            _safe_float(trade.get("stop_loss")),
            _safe_float(trade.get("take_profit")),
        )

        mfe_r = _compute_mfe_r(
            direction=direction,
            entry_price=entry_px,
            stop_loss=_safe_float(trade.get("stop_loss")),
            candles=candles,
            start_iso=trade.get("candle_timestamp") or trade.get("entry_timestamp"),
            end_iso=exit_iso,
        )

        closed = journal.record_trade_exit(
            client_order_id=cid,
            exit_price=round(weighted_px, 4),
            exit_reason=exit_reason,
            gross_pnl_usd=gross_pnl,
            fees_usd=fees_paid,
            net_pnl_usd=net_pnl,
            exit_timestamp=exit_iso,
            account_equity_exit=float(acc_state.equity) if acc_state.equity is not None else None,
            mfe_r=mfe_r,
        )
        if closed:
            if risk_state is not None:
                try:
                    eq_base = _safe_float(trade.get("account_equity_entry")) or float(acc_state.equity or 1.0)
                    risk_state.record_result(net_pnl, eq_base, now=exit_dt)
                except Exception:
                    pass
            try:
                from services.adaptive_meta_engine import AdaptiveStrategyMetaLearner
                learner_kwargs: Dict[str, Any] = {
                    "state_path": journal.path.parent / "adaptive_meta_state.json",
                }
                if cfg is not None:
                    learner_kwargs["cfg"] = cfg
                AdaptiveStrategyMetaLearner(**learner_kwargs).sync_from_journal(journal=journal)
            except Exception:
                pass
            summary = journal.summarize_performance(limit=200)
            subj, body = format_trade_close_email(closed, summary=summary)
            send_email_alert(subj, body)
            send_telegram_alert(
                f"🏁 [TRADE CLOSED - {closed['outcome_label']}] {direction} {symbol}\n"
                f"Exit: ${weighted_px:.2f} ({exit_reason}) | Net P&L: ${net_pnl:+.4f} ({closed.get('realized_r', 0.0):+.2f}R)\n"
                f"Review: {closed.get('post_trade_review')}"
            )
            closed_results.append(closed)

    return closed_results


def _compute_mfe_r(
    *,
    direction: str,
    entry_price: Optional[float],
    stop_loss: Optional[float],
    candles: Optional[pd.DataFrame],
    start_iso: Optional[str],
    end_iso: Optional[str],
) -> Optional[float]:
    """Compute max favorable excursion (in R) between entry and exit from completed OHLCV bars."""
    if candles is None or candles.empty or entry_price is None or stop_loss is None:
        return None
    risk = abs(float(entry_price) - float(stop_loss))
    if risk <= 1e-9:
        return None
    try:
        idx = pd.to_datetime(candles.index, utc=True)
        dt_start = _parse_iso(start_iso)
        dt_end = _parse_iso(end_iso)
        mask = pd.Series(True, index=candles.index)
        if dt_start is not None:
            mask &= idx >= dt_start
        if dt_end is not None:
            mask &= idx <= dt_end
        sub = candles.loc[mask]
        if sub.empty:
            return None
        if str(direction).upper() == "LONG":
            fav = float(sub["High"].max()) - float(entry_price)
        else:
            fav = float(entry_price) - float(sub["Low"].min())
        return round(max(0.0, fav / risk), 3)
    except Exception:
        return None


def reconcile_simulated_alert_trades(
    frame: Optional[pd.DataFrame],
    *,
    journal: TradeAnalysisJournal,
    cfg: Any,
    symbol: str = "XAUTUSD",
    mode: str = "ALERT_ONLY",
    risk_state: Any = None,
    send_notifications: bool = True,
) -> List[Dict[str, Any]]:
    """Simulate SL/TP exits on open ALERT_ONLY trades using completed 5m bars so logs track win/loss causes."""
    if frame is None or frame.empty:
        return []
    open_trades = journal.get_open_trades(symbol=symbol, mode=mode)
    if not open_trades:
        return []

    from risk.position_sizing import estimate_lot_risk

    idx_utc = pd.to_datetime(frame.index, utc=True)
    closed_results: List[Dict[str, Any]] = []

    for trade in open_trades:
        cid = trade["client_order_id"]
        direction = str(trade.get("direction") or "LONG").upper()
        entry_px = _safe_float(trade.get("actual_entry_price")) or _safe_float(trade.get("entry_price"))
        sl_px = _safe_float(trade.get("stop_loss"))
        tp_px = _safe_float(trade.get("take_profit"))
        lots = int(trade.get("lots") or 1)
        if entry_px is None or sl_px is None or tp_px is None:
            continue

        start_dt = _parse_iso(trade.get("candle_timestamp")) or _parse_iso(trade.get("entry_timestamp"))
        if start_dt is None:
            continue

        sub = frame.loc[idx_utc > start_dt]
        if sub.empty:
            continue

        strategy_name = str(trade.get("strategy_name") or getattr(cfg, "strategy_type", "")).upper()
        risk_dist = abs(entry_px - sl_px)
        active_sl = sl_px
        current_stage = 0
        # Match DeltaLiveExecutor: EMA9_21_FVG uses fixed 2.5R TP with trailing SL disabled.
        multi_stage = bool(getattr(cfg, "enable_multi_stage_exits", False)) and strategy_name != "EMA9_21_FVG"
        be_trigger_r = float(getattr(cfg, "breakeven_trigger_r", 0.8))
        enable_stag_be = bool(getattr(cfg, "enable_stagnant_breakeven", False))
        trail_mode = str(getattr(cfg, "exit_trail_mode", "LADDER")).upper()
        lock_trigger = float(getattr(cfg, "profit_lock_trigger_r", 1.5))
        lock_r = float(getattr(cfg, "profit_lock_r", 0.75))
        fee_pct_rt = 2.0 * float(getattr(cfg, "fee_pct_per_side", 0.012))
        if getattr(cfg, "apply_gst", True):
            fee_pct_rt *= 1.0 + float(getattr(cfg, "gst_rate_pct", 18.0)) / 100.0
        total_cost_pct = (
            fee_pct_rt
            + float(getattr(cfg, "spread_pct_round_trip", 0.005))
            + float(getattr(cfg, "slippage_pct_round_trip", 0.005))
        ) / 100.0
        be_offset = max(0.10, entry_px * total_cost_pct)
        sign = 1.0 if direction == "LONG" else -1.0
        best_fav = 0.0
        exit_price: Optional[float] = None
        exit_reason: Optional[str] = None
        exit_ts: Optional[str] = None

        for bar_ts, bar in sub.iterrows():
            hi = float(bar["High"])
            lo = float(bar["Low"])
            fav = (hi - entry_px) if direction == "LONG" else (entry_px - lo)
            best_fav = max(best_fav, fav)

            if direction == "LONG":
                hit_sl = lo <= active_sl
                hit_tp = hi >= tp_px
            else:
                hit_sl = hi >= active_sl
                hit_tp = lo <= tp_px

            # Strict causality: check SL/TP against prior active_sl before updating ratchet from this bar
            if hit_sl:
                exit_price = active_sl
                exit_reason = "STOP_LOSS" if current_stage == 0 else ("BREAKEVEN_SL" if current_stage == 1 else "TRAILING_SL")
            elif hit_tp:
                exit_price = tp_px
                exit_reason = "TAKE_PROFIT"

            if exit_price is not None:
                exit_dt = bar_ts.to_pydatetime() if hasattr(bar_ts, "to_pydatetime") else _parse_iso(str(bar_ts))
                if exit_dt and exit_dt.tzinfo is None:
                    exit_dt = exit_dt.replace(tzinfo=timezone.utc)
                exit_ts = (exit_dt or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat()
                break

            if multi_stage and risk_dist > 1e-9:
                r_achieved = fav / risk_dist
                bar_dt = bar_ts.to_pydatetime() if hasattr(bar_ts, "to_pydatetime") else _parse_iso(str(bar_ts))
                if bar_dt and bar_dt.tzinfo is None:
                    bar_dt = bar_dt.replace(tzinfo=timezone.utc)
                age_minutes = ((bar_dt - start_dt).total_seconds() / 60.0) if bar_dt else 0.0
                is_stagnant_in_profit = enable_stag_be and (age_minutes >= 45.0 and r_achieved >= 0.20)
                if trail_mode == "PROFIT_LOCK":
                    if r_achieved >= lock_trigger and current_stage < 4:
                        current_stage = 4
                        active_sl = round(entry_px + sign * (lock_r * risk_dist), 2)
                elif r_achieved >= 2.0:
                    locked_r = round(r_achieved - 0.50, 2)
                    cand_sl = round(entry_px + sign * (locked_r * risk_dist), 2)
                    if (direction == "LONG" and cand_sl > active_sl + 0.05) or (direction == "SHORT" and cand_sl < active_sl - 0.05):
                        active_sl = cand_sl
                        current_stage = max(current_stage, 5)
                elif r_achieved >= 1.8 and current_stage < 4:
                    current_stage = 4
                    active_sl = round(entry_px + sign * (1.30 * risk_dist), 2)
                elif r_achieved >= 1.4 and current_stage < 3:
                    current_stage = 3
                    active_sl = round(entry_px + sign * (0.90 * risk_dist), 2)
                elif r_achieved >= 1.0 and current_stage < 2:
                    current_stage = 2
                    active_sl = round(entry_px + sign * (0.40 * risk_dist), 2)
                elif (r_achieved >= be_trigger_r or is_stagnant_in_profit) and current_stage < 1:
                    if fav >= be_offset + 0.05:
                        current_stage = 1
                        active_sl = round(entry_px + sign * be_offset, 2)

        if exit_price is None or exit_reason is None:
            continue

        contract_val = float(getattr(cfg, "contract_size_xaut", 0.001))
        sign = 1.0 if direction == "LONG" else -1.0
        gross_pnl = sign * (exit_price - entry_px) * lots * contract_val
        _, fee_per_lot, slip_per_lot = estimate_lot_risk(entry_px, sl_px, cfg)
        fees_paid = (fee_per_lot + slip_per_lot) * lots
        net_pnl = gross_pnl - fees_paid
        mfe_r = round(best_fav / risk_dist, 3) if risk_dist > 1e-9 else None
        eq_start = _safe_float(trade.get("account_equity_entry")) or float(getattr(cfg, "paper_initial_equity", 10000.0))

        closed = journal.record_trade_exit(
            client_order_id=cid,
            exit_price=round(exit_price, 4),
            exit_reason=exit_reason,
            gross_pnl_usd=gross_pnl,
            fees_usd=fees_paid,
            net_pnl_usd=net_pnl,
            exit_timestamp=exit_ts,
            account_equity_exit=round(eq_start + net_pnl, 6),
            mfe_r=mfe_r,
        )
        if closed:
            if risk_state is not None:
                try:
                    risk_state.record_result(net_pnl, eq_start, now=_parse_iso(exit_ts))
                except Exception:
                    pass
            try:
                from services.adaptive_meta_engine import AdaptiveStrategyMetaLearner
                AdaptiveStrategyMetaLearner(
                    cfg=cfg,
                    state_path=journal.path.parent / "adaptive_meta_state.json",
                ).sync_from_journal(journal=journal)
            except Exception:
                pass
            if send_notifications:
                summary = journal.summarize_performance(limit=200)
                subj, body = format_trade_close_email(closed, summary=summary)
                send_email_alert(subj, body)
                send_telegram_alert(
                    f"🏁 [{mode} TRADE CLOSED - {closed['outcome_label']}] {direction} {symbol}\n"
                    f"Exit: ${exit_price:.2f} ({exit_reason}) | Net P&L: ${net_pnl:+.4f} ({closed.get('realized_r', 0.0):+.2f}R)\n"
                    f"Review: {closed.get('post_trade_review')}"
                )
            closed_results.append(closed)

    return closed_results
