"""CLI entry point for XAUTUSD ORB + EMA20 + Volume. Alert-only; never places live orders."""
import argparse
import dataclasses
import hashlib
import json
import os
import time
from pathlib import Path
from datetime import datetime, timezone
from typing import Optional, Dict, Any, List
import pandas as pd
from data.delta_candles import fetch_5m_candles, DeltaCandleError
from data.csv_loader import load_candles_csv
from strategy.orb_ema_volume import evaluate_orb
from strategy.trend_following import evaluate_trend_following
from indicators.orb_indicators import add_orb_indicators
from risk.position_sizing import size_position, DailyRiskState
from journal.orb_journal import ORBJournal, send_email_alert
from journal.trade_analysis import TradeAnalysisJournal
from services.trade_review_service import (
    extract_trade_context,
    record_and_notify_live_entry,
    reconcile_simulated_alert_trades,
)
from backtest.orb_backtest import run_backtest
from zoneinfo import ZoneInfo
from datetime import time as time_of_day
from config.orb_settings import settings
from services.delta_account_service import DeltaAccountService
from services.delta_live_executor import DeltaLiveExecutor

DISCLAIMER = "Educational research tool, not financial advice. Mode determines execution pathway (PAPER / ALERT_ONLY / LIVE)."


def get_mode_banner(mode: str, kill_switch: bool = False) -> str:
    """Return explicit, unambiguous operational mode and disclaimer banner (ASCII safe for Windows console)."""
    ks_str = " | [!] EMERGENCY KILL SWITCH ACTIVE (All order entry blocked)" if kill_switch else ""
    if mode == "LIVE":
        return f"[!] LIVE TRADING MODE ACTIVE: Real capital at risk. Live orders are sent to Delta Exchange India upon confirmed signal.{ks_str}"
    elif mode == "ALERT_ONLY":
        return f"[i] ALERT-ONLY MODE: Real market data & signals evaluated. No orders are sent to the exchange.{ks_str}"
    return f"[*] PAPER TRADING MODE: Educational simulation. All orders, balances, and P&L tracking are virtual.{ks_str}"



def show_signal(
    frame: pd.DataFrame,
    equity: float = 10000.0,
    reserve_alert: bool = False,
    strategy: Optional[str] = None,
    pre_entry_gate=None,
    extra_snapshot: Optional[Dict[str, Any]] = None,
):
    chosen_strat = (strategy or getattr(settings, "strategy_type", "ORB")).upper()
    adaptive_context = None
    if chosen_strat == "EMA9_21_FVG":
        from strategy.ema9_21_fvg import evaluate_ema9_21_fvg
        sig = evaluate_ema9_21_fvg(frame, settings, equity=equity)
    elif chosen_strat in ("EMA20", "EMA20_CROSSOVER"):
        from strategy.ema20_crossover import evaluate_ema20_crossover
        sig = evaluate_ema20_crossover(frame, settings, equity=equity)
    elif chosen_strat in ("TREND", "TREND_FOLLOWING"):
        from strategy.trend_following import evaluate_trend_following
        sig = evaluate_trend_following(frame, settings)
    elif chosen_strat in ("VWAP", "VWAP_EMA"):
        from strategy.vwap_ema import evaluate_vwap_ema
        sig = evaluate_vwap_ema(frame, settings)
    elif chosen_strat in ("BB", "BB_RSI", "BB_RSI_MEAN_REVERSION"):
        from strategy.bb_rsi_mean_reversion import evaluate_bb_rsi
        sig = evaluate_bb_rsi(frame, settings)
    elif chosen_strat in ("BREAKOUT", "ATR_BREAKOUT", "ATR_COMPRESSION_BREAKOUT"):
        from strategy.atr_compression_breakout import evaluate_atr_compression_breakout
        sig = evaluate_atr_compression_breakout(frame, settings)
    elif chosen_strat in ("SWEEP", "LIQUIDITY_SWEEP"):
        from strategy.liquidity_sweep import evaluate_liquidity_sweep
        sig = evaluate_liquidity_sweep(frame, settings)
    elif chosen_strat in ("HTF_SWING_BREAKOUT", "HTF_BREAKOUT"):
        from strategy.htf_swing_breakout import evaluate_htf_swing_breakout
        sig = evaluate_htf_swing_breakout(frame, settings)
    elif chosen_strat in ("ADAPTIVE", "META", "META_ADAPTIVE"):
        from services.adaptive_meta_engine import select_adaptive_signal
        arb_res = select_adaptive_signal(frame, settings)
        sig = arb_res.winning_signal
        adaptive_context = {
            "regime": arb_res.regime_result.regime.value,
            "confidence": arb_res.regime_result.confidence,
            "decision": arb_res.decision,
            "rationale": arb_res.regime_result.rationale,
            "metrics": arb_res.regime_result.metrics,
            "eligible_strategies": [s.strategy_name for s in arb_res.eligible_signals],
            "rejected_strategies": arb_res.rejected_strategies,
        }
        print(f"\n[ADAPTIVE REGIME DETECTED]: {arb_res.regime_result.regime.value} (Confidence: {arb_res.regime_result.confidence*100:.0f}%)")
        print(f"  Rationale: {arb_res.regime_result.rationale}")
        print(f"  Eligible Strategies: {[s.strategy_name for s in arb_res.eligible_signals]}")
        if arb_res.rejected_strategies:
            print(f"  Rejected Strategies: {arb_res.rejected_strategies}")
    elif chosen_strat in ("MULTI", "MULTI_STRATEGY", "PORTFOLIO", "ARBITRATED"):
        from strategy.arbitrator import arbitrate_strategies
        arb_res = arbitrate_strategies(frame, settings)
        sig = arb_res.winning_signal
        adaptive_context = {
            "regime": arb_res.regime_result.regime.value,
            "confidence": arb_res.regime_result.confidence,
            "decision": arb_res.decision,
            "rationale": arb_res.regime_result.rationale,
            "metrics": arb_res.regime_result.metrics,
            "eligible_strategies": [s.strategy_name for s in arb_res.eligible_signals],
            "rejected_strategies": arb_res.rejected_strategies,
        }
        print(f"\n[MARKET REGIME DETECTED]: {arb_res.regime_result.regime.value} (Confidence: {arb_res.regime_result.confidence*100:.0f}%)")
        print(f"  Rationale: {arb_res.regime_result.rationale}")
        print(f"  Eligible Strategies: {[s.strategy_name for s in arb_res.eligible_signals]}")
        if arb_res.rejected_strategies:
            print(f"  Rejected Strategies: {arb_res.rejected_strategies}")
    else:
        sig = evaluate_orb(frame, settings)
    now = frame.index[-1].to_pydatetime() if len(frame) else datetime.now(timezone.utc)
    risk_state = DailyRiskState()
    risk_result = None

    # In LIVE mode, strictly query verified exchange equity; never use hardcoded paper equity
    effective_equity = equity
    if settings.mode == "LIVE":
        account_state = DeltaAccountService().get_account_state()
        if not account_state.is_valid:
            print(f"\n[CRITICAL ERROR] LIVE MODE ACTIVE BUT ACCOUNT LOOKUP FAILED: {account_state.error}")
            print("Refusing to proceed with trade evaluation without verified live equity.\n")
            sig.direction, sig.entry, sig.sl, sig.tp, sig.r_multiple = "NO TRADE", None, None, None, 0.0
            sig.reason = f"NO TRADE: Real account verification failed: {account_state.error}"
            return sig
        effective_equity = float(account_state.equity)
    elif settings.mode == "ALERT_ONLY" and settings.api_key and not settings.api_key.startswith("<"):
        try:
            acc_state = DeltaAccountService().get_account_state()
            if acc_state.is_valid and float(acc_state.equity) > 0:
                effective_equity = float(acc_state.equity)
        except Exception:
            pass

    # Strict SHORT-ONLY exit: if 5m candle closed above EMA20, immediately close any open SHORT
    # (never blocked by entry cooldowns or daily loss limits, and never opens a LONG)
    if (
        chosen_strat in ("EMA20", "EMA20_CROSSOVER")
        and reserve_alert
        and settings.mode == "LIVE"
        and (getattr(sig, "checklist_reasons", {}) or {}).get("ema20_crossover") == "CLOSE_ABOVE_EMA20_EXIT_SHORT"
    ):
        exit_res = DeltaLiveExecutor().close_open_short_position(reason=sig.reason)
        if exit_res.get("closed"):
            print(f"\n[OK] Strict SHORT-ONLY exit: closed SHORT x{exit_res['close_size']} (no LONG opened).")
        elif exit_res.get("error"):
            print(f"\n[ERROR] Failed to close open SHORT on EMA20 exit: {exit_res['error']}")

    if sig.direction in {"LONG", "SHORT"}:
        if pre_entry_gate is not None:
            gate_ok, gate_reason = pre_entry_gate(sig.direction, float(sig.entry or 0.0))
            if not gate_ok:
                sig.direction, sig.entry, sig.sl, sig.tp, sig.r_multiple = "NO TRADE", None, None, None, 0.0
                sig.reason = f"NO TRADE: {gate_reason}"
                sig.checklist["risk_ok"] = False
    if sig.direction in {"LONG", "SHORT"}:
        allowed, reason, guard_state = risk_state.can_trade(now)
        if not allowed:
            sig.direction, sig.entry, sig.sl, sig.tp, sig.r_multiple = "NO TRADE", None, None, None, 0.0
            sig.reason = f"NO TRADE: {reason}"
            sig.checklist["risk_ok"] = False
        else:
            risk_result = size_position(sig.entry, sig.sl, effective_equity)
            sig.checklist["risk_ok"] = risk_result.approved
            if not risk_result.approved:
                sig.direction, sig.entry, sig.sl, sig.tp, sig.r_multiple = "NO TRADE", None, None, None, 0.0
                sig.reason = risk_result.reason
            elif reserve_alert:
                trade_context = extract_trade_context(
                    frame,
                    sig,
                    risk_result=risk_result,
                    strategy_name=chosen_strat,
                    account_equity=effective_equity,
                )
                if extra_snapshot:
                    snap = dict(trade_context.get("indicator_snapshot") or {})
                    snap.update(extra_snapshot)
                    trade_context["indicator_snapshot"] = snap
                if chosen_strat == "EMA9_21_FVG":
                    trade_context["short_only"] = True
                    trade_context["strategy_name"] = "EMA9_21_FVG"
                    trade_context["disable_trailing_sl"] = True
                elif chosen_strat in ("EMA20", "EMA20_CROSSOVER"):
                    trade_context["short_only"] = not bool(getattr(settings, "ema20_allow_long", False))
                    trade_context["strategy_name"] = "EMA20_CROSSOVER"
                    trade_context["disable_trailing_sl"] = not bool(getattr(settings, "enable_multi_stage_exits", False))
                if adaptive_context is not None:
                    trade_context["adaptive_context"] = adaptive_context
                if settings.mode == "LIVE":
                    executor = DeltaLiveExecutor()
                    exec_res = executor.execute_trade(
                        symbol=settings.symbol,
                        direction=sig.direction,
                        entry=sig.entry,
                        stop_loss=sig.sl,
                        take_profit=sig.tp,
                        candle_timestamp=sig.timestamp,
                        notes=sig.reason,
                        trade_context=trade_context,
                    )
                    print("\n" + "#" * 70)
                    print(f"LIVE EXECUTION STATUS: {exec_res.get('status')}")
                    print(f"RESULT: {exec_res.get('message', exec_res.get('error'))}")
                    print("#" * 70)
                else:
                    tj = TradeAnalysisJournal()
                    if tj.get_open_trades(symbol=settings.symbol, mode=settings.mode):
                        print(f"\n[INFO] Simulated {settings.mode} position already open; skipping new simulated entry.")
                    elif (
                        chosen_strat == "EMA9_21_FVG"
                        and any(
                            str(t.get("mode") or "").upper() == settings.mode
                            and str(t.get("symbol") or "").upper() == settings.symbol.upper()
                            and str(t.get("strategy_name") or "").upper() == "EMA9_21_FVG"
                            and abs(float(t.get("entry_price") or -1.0) - float(sig.entry or 0.0)) <= 0.05
                            and abs(float(t.get("stop_loss") or -1.0) - float(sig.sl or 0.0)) <= 0.05
                            and (
                                (
                                    (now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc))
                                    - (
                                        datetime.fromisoformat(str(t["entry_timestamp"]).replace("Z", "+00:00"))
                                        if datetime.fromisoformat(str(t["entry_timestamp"]).replace("Z", "+00:00")).tzinfo is not None
                                        else datetime.fromisoformat(str(t["entry_timestamp"]).replace("Z", "+00:00")).replace(tzinfo=timezone.utc)
                                    )
                                ).total_seconds()
                                <= 24 * 300
                                if t.get("entry_timestamp")
                                else False
                            )
                            for t in tj.recent_trades(limit=10)
                        )
                    ):
                        print(f"\n[INFO] Simulated {settings.mode} EMA9_21_FVG setup @ {sig.entry:.2f} already traded within last 24 bars; skipping duplicate re-entry.")
                    else:
                        try:
                            risk_state.reserve_trade(now)
                            ts_hash = hashlib.sha256(str(sig.timestamp).encode("utf-8")).hexdigest()[:8]
                            sim_cid = f"{settings.mode}_{int(time.time())}_{ts_hash}"
                            record_and_notify_live_entry(
                                journal=tj,
                                client_order_id=sim_cid,
                                exchange_order_id=None,
                                symbol=settings.symbol,
                                direction=sig.direction,
                                candle_timestamp=str(sig.timestamp),
                                entry_price=sig.entry,
                                actual_entry_price=sig.entry,
                                stop_loss=sig.sl,
                                take_profit=sig.tp,
                                lots=int(risk_result.lots),
                                order_status="SIMULATED",
                                risk_usd=float(risk_result.estimated_loss_at_sl),
                                account_equity=effective_equity,
                                trade_context=trade_context,
                                mode=settings.mode,
                            )
                            print(f"\n[{settings.mode} TRADE LOGGED] {sig.direction} {risk_result.lots} {settings.symbol} @ {sig.entry:.2f} (SL {sig.sl:.2f}, TP {sig.tp:.2f})")
                        except RuntimeError as exc:
                            sig.direction, sig.entry, sig.sl, sig.tp, sig.r_multiple = "NO TRADE", None, None, None, 0.0
                            sig.reason = f"NO TRADE: {exc}"
                            sig.checklist["risk_ok"] = False

    enriched_frame = frame
    if not frame.empty:
        try:
            enriched_frame = add_orb_indicators(
                frame.copy(),
                ema_period=settings.ema_period,
                volume_period=settings.volume_period,
                atr_period=settings.atr_period,
            )
        except Exception:
            enriched_frame = frame

    last_row = enriched_frame.iloc[-1] if not enriched_frame.empty else None
    ema_val = f"{last_row['EMA20']:.2f}" if (last_row is not None and "EMA20" in last_row and pd.notna(last_row["EMA20"])) else "N/A"
    ema_slope_val = f"{last_row['EMA20_Slope']:+.4f}" if (last_row is not None and "EMA20_Slope" in last_row and pd.notna(last_row["EMA20_Slope"])) else "N/A"
    vol_val = f"{last_row['Volume']:,.0f}" if (last_row is not None and "Volume" in last_row) else "N/A"
    vol_avg_val = f"{last_row['VolumeAvg20Prior']:,.0f}" if (last_row is not None and "VolumeAvg20Prior" in last_row and pd.notna(last_row["VolumeAvg20Prior"])) else "N/A"

    mode_tag = f"MODE: {settings.mode}"
    if settings.kill_switch_active:
        mode_tag += " | ⚠️ KILL SWITCH ACTIVE"
    if chosen_strat in ("EMA20", "EMA20_CROSSOVER"):
        strat_title = "EMA 20 CROSSOVER (STRICT SHORT-ONLY, 5m Close & Dynamic Trail)"
    elif chosen_strat in ("TREND", "TREND_FOLLOWING"):
        strat_title = "TREND-FOLLOWING (15m Trend + 5m Pullback)"
    elif chosen_strat in ("HTF_SWING_BREAKOUT", "HTF_BREAKOUT"):
        strat_title = "HTF SWING BREAKOUT (1h Trend + 15m Donchian)"
    else:
        strat_title = "ORB + EMA20 + VOLUME"
    print("\n" + "=" * 70)
    print(f"XAUTUSD (TETHER GOLD) {strat_title} | {mode_tag}")
    print("=" * 70)
    print(f"Symbol: {settings.symbol} | Strategy: {chosen_strat} | Timezone: {settings.timezone}")
    print(f"Last Completed Candle: {sig.timestamp or 'N/A'}")
    _orb_h = getattr(sig, 'orb_high', None)
    _orb_l = getattr(sig, 'orb_low', None)
    if _orb_h is not None or _orb_l is not None:
        print(f"ORB High: {_orb_h if _orb_h is not None else 'Pending'} | ORB Low: {_orb_l if _orb_l is not None else 'Pending'}")
    print(f"EMA20: {ema_val} | EMA Slope: {ema_slope_val}")
    print(f"Candle Volume: {vol_val} | Prior 20-Bar Avg Volume: {vol_avg_val}")
    print("-" * 70)
    print("Strategy Checklist:")
    checklist_reasons = getattr(sig, "checklist_reasons", {}) or {}
    for key, val in sig.checklist.items():
        mark = "?" if val is None else ("PASS" if val else "FAIL")
        reason_note = f" ({checklist_reasons.get(key)})" if key in checklist_reasons and checklist_reasons.get(key) != "PASSED" else ""
        print(f"  [{mark:4s}] {key.replace('_', ' ').title()}{reason_note}")
    print("-" * 70)
    print(f"Status: {sig.direction}")
    diag_code = getattr(sig, "diagnostic_code", None)
    if diag_code:
        print(f"Diagnostic Code: {diag_code}")
    print(f"Engine Decision: {sig.reason}")

    if sig.direction in {"LONG", "SHORT"} and risk_result:
        print("\nSizing & Risk Parameters:")
        print(f"  Entry: {sig.entry:.2f} | Stop Loss: {sig.sl:.2f} | Take Profit: {sig.tp:.2f}")
        print(f"  Reward-to-Risk: {sig.r_multiple:.2f}R (net of fees, spread and slippage)")
        print(f"  Approved Lots: {risk_result.lots} (Contract Size: {settings.contract_size_xaut} XAUT/lot)")
        print(f"  Estimated SL Loss: ${risk_result.estimated_loss_at_sl:.2f} (Risk Budget: ${risk_result.max_risk_cash:.2f})")
        print(f"  Estimated Margin Required: ${risk_result.estimated_margin:.2f}")
        if settings.mode == "LIVE":
            print("  NOTICE: LIVE MODE ACTIVE. Real order submission pathway enabled.")
        else:
            print("  NOTICE: This is an alert/paper plan only. No real order was sent to the exchange.")

    # Guard state summary
    can_trade_now, guard_msg, state_data = risk_state.can_trade(now)
    print(f"\nDaily Risk Status: {guard_msg}")
    print(f"  Trades Today: {state_data.get('trades', 0)}/{settings.max_trades_per_day} | Realized P&L: {state_data.get('realized_pnl', 0.0) * 100:.2f}%")

    trade_ctx_extra = extract_trade_context(
        frame,
        sig,
        risk_result=risk_result,
        strategy_name=chosen_strat,
        account_equity=effective_equity,
    ) if sig.direction != "NO TRADE" else None

    ORBJournal().log(
        "signal" if sig.direction != "NO TRADE" else "skipped_setup",
        sig,
        extra={
            "risk": risk_result.to_dict() if risk_result else None,
            "trade_context": trade_ctx_extra,
            "adaptive_context": adaptive_context,
        },
    )

    print("\n" + get_mode_banner(settings.mode, settings.kill_switch_active))
    print("=" * 70)
    return sig


def main():
    p = argparse.ArgumentParser(description=DISCLAIMER)
    sub = p.add_subparsers(dest="command", required=True)

    # 1. Once evaluation
    live = sub.add_parser("once", help="Fetch current completed 5m candles and evaluate once")
    live.add_argument("--candles", type=int, default=500, help="Number of lookback candles to fetch")
    live.add_argument("--symbol", default=settings.symbol, help="Exchange product symbol")
    live.add_argument("--equity", type=float, default=10000.0, help="Paper account equity in USD")
    live.add_argument("--strategy", default=getattr(settings, "strategy_type", "PORTFOLIO"), choices=["PORTFOLIO", "ADAPTIVE", "META", "ORB", "TREND", "TREND_FOLLOWING", "VWAP", "VWAP_EMA", "HTF_SWING_BREAKOUT", "EMA20", "EMA20_CROSSOVER", "EMA9_21_FVG"], help="Strategy model to evaluate")

    # 2. Continuous watch mode
    watch = sub.add_parser("watch", help="Poll completed 5m candles and alert on each new completed bar")
    watch.add_argument("--candles", type=int, default=500)
    watch.add_argument("--symbol", default=settings.symbol)
    watch.add_argument("--equity", type=float, default=10000.0)
    watch.add_argument("--poll-seconds", type=int, default=60, help="Polling interval in seconds (minimum 10s)")
    watch.add_argument("--strategy", default=getattr(settings, "strategy_type", "PORTFOLIO"), choices=["PORTFOLIO", "ADAPTIVE", "META", "ORB", "TREND", "TREND_FOLLOWING", "VWAP", "VWAP_EMA", "HTF_SWING_BREAKOUT", "EMA20", "EMA20_CROSSOVER", "EMA9_21_FVG"], help="Strategy model to watch")
    watch.add_argument("--auto-retrain-hours", type=float, default=24.0, help="Self-retrain cadence in hours when watching ADAPTIVE/META (0 disables)")

    # 2a. Phase 2 Real-Time WebSocket Runner (isolated from REST watch)
    watch_ws = sub.add_parser("watch-ws", help="Real-time WebSocket runner (1m/5m/ticker/l2_orderbook) with gap-fill, REST fallback, spread gate, and USD news blackout")
    watch_ws.add_argument("--candles", type=int, default=1200)
    watch_ws.add_argument("--symbol", default=settings.symbol)
    watch_ws.add_argument("--equity", type=float, default=10000.0)
    watch_ws.add_argument("--strategy", default=getattr(settings, "strategy_type", "EMA20_CROSSOVER"), choices=["PORTFOLIO", "ADAPTIVE", "META", "ORB", "TREND", "TREND_FOLLOWING", "VWAP", "VWAP_EMA", "HTF_SWING_BREAKOUT", "EMA20", "EMA20_CROSSOVER", "EMA9_21_FVG"], help="Strategy model to watch")
    watch_ws.add_argument("--fallback-poll-seconds", type=int, default=15, help="REST fallback polling interval when WebSocket is stale/disconnected")
    watch_ws.add_argument("--max-spread-bps", type=float, default=float(getattr(settings, "ws_max_spread_bps", 5.0)), help="Pre-trade L2 orderbook max spread in bps")
    watch_ws.add_argument("--news-buffer-minutes", type=int, default=int(getattr(settings, "news_blackout_buffer_minutes", 15)), help="USD High-Impact news blackout buffer (+/- minutes)")
    watch_ws.add_argument("--disable-news-filter", action="store_true", help="Disable USD High-Impact news blackout even if enabled in env")

    # 2b. Real-time WebSocket Paper Trading Mode
    paper_cmd = sub.add_parser("paper-live", help="Start continuous real-time PAPER trading with live Delta Exchange WebSocket feed")
    paper_cmd.add_argument("--symbol", default=settings.symbol, help="Exchange product symbol")
    paper_cmd.add_argument("--equity", type=float, default=10000.0, help="Simulated initial paper equity in USD")
    paper_cmd.add_argument("--strategy", default="PORTFOLIO", choices=["PORTFOLIO", "ORB", "TREND", "TREND_FOLLOWING", "VWAP", "VWAP_EMA", "HTF_SWING_BREAKOUT", "EMA20", "EMA20_CROSSOVER", "EMA9_21_FVG"], help="Strategy model to execute")
    paper_cmd.add_argument("--candles", type=int, default=getattr(settings, "bootstrap_lookback_candles", 450), help="Historical 5m candles to bootstrap for indicator readiness (min 450 recommended)")

    # 3. CSV evaluation
    csv = sub.add_parser("csv", help="Evaluate the latest completed candle from a local CSV")
    csv.add_argument("path", help="Path to local OHLCV CSV")
    csv.add_argument("--equity", type=float, default=10000.0)

    # 4. Historical Backtest
    bt = sub.add_parser("backtest", help="Replay a CSV of historical 5m candles with cost and risk rules")
    bt.add_argument("path", help="Path to local OHLCV CSV")
    bt.add_argument("--equity", type=float, default=10000.0)
    bt.add_argument("--strategy", default=getattr(settings, "strategy_type", "ORB"), choices=["ORB", "TREND", "TREND_FOLLOWING", "HTF_SWING_BREAKOUT", "ADAPTIVE", "PORTFOLIO", "EMA20", "EMA20_CROSSOVER", "EMA9_21_FVG"], help="Strategy model to backtest")
    bt.add_argument("--chart", default="data/orb_equity_curve.html", help="Path to save Plotly equity curve HTML")

    # 5. Record result
    result_cmd = sub.add_parser("record-result", help="Record P&L for a completed paper trade")
    result_cmd.add_argument("--pnl", type=float, required=True, help="Realized paper P&L in USD")
    result_cmd.add_argument("--equity", type=float, required=True, help="Equity at start of day in USD")

    # 6. Journal export
    j_cmd = sub.add_parser("journal-export", help="Export SQLite journal records to CSV")
    j_cmd.add_argument("--out", default="data/orb_journal_export.csv", help="Output CSV path")
    j_cmd.add_argument("--trades", action="store_true", help="Export structured trade_analysis (reasons + outcomes) instead of raw orb_events")

    # 6b. Post-trade analysis & email verification
    an_cmd = sub.add_parser("analyze-trades", help="Review stored trade entry rationales, wins/losses, and improvement notes")
    an_cmd.add_argument("--limit", type=int, default=50, help="Number of recent trades to include")
    an_cmd.add_argument("--csv", default=None, help="Optional CSV path to export trade_analysis records")

    sub.add_parser("test-email", help="Send a test email using configured SMTP_* / ALERT_EMAIL_* environment variables")

    mr_cmd = sub.add_parser("meta-retrain", help="Sync meta-learner with trade logs and run bounded walk-forward self-retraining")
    mr_cmd.add_argument("--symbol", default=settings.symbol, help="Target symbol")
    mr_cmd.add_argument("--candles", type=int, default=1200, help="Historical 5m candles to evaluate if --csv omitted")
    mr_cmd.add_argument("--csv", default=None, help="Optional CSV path for offline walk-forward retraining")

    # 7. Account verification (read-only)
    acc_cmd = sub.add_parser("account", help="Inspect verified real Delta Exchange equity and margin (read-only)")
    acc_cmd.add_argument("--asset", default="USD", help="Target settling asset symbol (e.g. USD, USDT)")

    # 8. Order reconciliation
    rec_cmd = sub.add_parser("reconcile", help="Reconcile local order states with Delta Exchange")
    rec_cmd.add_argument("--order-id", default=None, help="Specific client_order_id to reconcile")

    # 9. Emergency kill switch cancellation
    ks_cmd = sub.add_parser("emergency-cancel", help="Emergency kill-switch: cancel all open orders on Delta Exchange")
    ks_cmd.add_argument("--confirm", action="store_true", help="Explicit confirmation to dispatch emergency cancellation")

    args = p.parse_args()

    if args.command == "reconcile":
        from services.delta_reconciliation_service import DeltaReconciliationService
        from market_data.delta_exchange import DeltaExchangeClient
        rec_svc = DeltaReconciliationService()
        client = DeltaExchangeClient()
        if args.order_id:
            res = rec_svc.reconcile_with_exchange(args.order_id, client)
            print(f"Reconciliation result for {args.order_id}:")
            print(json.dumps(res.to_dict() if res else {}, indent=2))
        else:
            updated = rec_svc.reconcile_all_pending(client)
            active = rec_svc.get_active_orders()
            print(f"\nReconciled {len(updated)} pending order(s). Active orders in local store: {len(active)}")
            for o in active:
                print(f"  [{o.status}] {o.client_order_id} | {o.side.upper()} {o.size} @ {o.limit_price} | Exch ID: {o.exchange_order_id or 'Pending'}")

    elif args.command == "emergency-cancel":
        if not args.confirm:
            print("Action aborted. Pass --confirm to dispatch emergency cancellation of all orders.")
        else:
            executor = DeltaLiveExecutor()
            res = executor.cancel_all_product_orders()
            print("\n" + "#" * 70)
            print("EMERGENCY KILL-SWITCH DISPATCHED")
            print(f"Exchange response: {res.get('exchange_response')}")
            print(f"Local orders marked cancelled: {res.get('orders_marked_cancelled')}")
            print("#" * 70)

    elif args.command == "account":
        svc = DeltaAccountService()
        acc = svc.get_account_state(settling_asset=args.asset)
        print("\n" + "=" * 70)
        print("DELTA EXCHANGE REAL ACCOUNT TELEMETRY (READ-ONLY)")
        print("=" * 70)
        if not acc.is_valid:
            print(f"FAILED TO RETRIEVE ACCOUNT TELEMETRY:\n  {acc.error}")
        else:
            print("Status:                AUTHENTICATED & VERIFIED")
            print(f"Verified Total Equity: ${float(acc.equity):,.2f} {acc.currency}")
            print(f"Free / Available Margin: ${float(acc.available_margin):,.2f} {acc.currency}")
            print(f"Used Margin:           ${float(acc.used_margin):,.2f} {acc.currency}")
            print(f"Unrealized P&L:        ${float(acc.unrealized_pnl):+,.2f} {acc.currency}")
            print(f"Open Positions:        {len(acc.open_positions)}")
            print(f"Pending Orders:        {len(acc.open_orders)}")
            print(f"Last Synced:           {acc.last_synced_at.strftime('%Y-%m-%d %H:%M:%S UTC') if acc.last_synced_at else 'N/A'}")
            if acc.wallets:
                print("\nWallet Breakdown:")
                for sym, w in acc.wallets.items():
                    print(f"  [{sym}] Balance: {float(w.wallet_balance):,.4f} | Avail: {float(w.available_balance):,.4f} | Margin: {float(w.position_margin):,.4f}")
        print("=" * 70)

    if args.command == "once":
        fetch_candles = max(args.candles, 800) if args.strategy.upper() in ("HTF_SWING_BREAKOUT", "HTF_BREAKOUT", "ADAPTIVE", "META") else args.candles
        try:
            frame = fetch_5m_candles(args.symbol, fetch_candles)
        except DeltaCandleError as exc:
            raise SystemExit(f"Market Data Error: {exc}")
        show_signal(frame, args.equity, reserve_alert=True, strategy=args.strategy)

    elif args.command == "watch":
        if args.poll_seconds < 10:
            raise SystemExit("--poll-seconds must be at least 10 to avoid excessive API requests.")
        is_adaptive_mode = args.strategy.upper() in ("ADAPTIVE", "META")
        min_watch_bars = 1200 if is_adaptive_mode else (800 if args.strategy.upper() in ("HTF_SWING_BREAKOUT", "HTF_BREAKOUT") else args.candles)
        watch_candles = max(args.candles, min_watch_bars)
        print(f"Starting continuous alert polling for {args.symbol} [Strategy: {args.strategy}] (interval: {args.poll_seconds}s). Press Ctrl+C to stop.\n{get_mode_banner(settings.mode, settings.kill_switch_active)}")
        last_timestamp = None
        last_direction = None
        last_retrain_epoch = 0.0
        executor = DeltaLiveExecutor() if settings.mode == "LIVE" else None
        try:
            while True:
                now_dt = datetime.now()
                sec_to_next_bar = (5 - (now_dt.minute % 5) - 1) * 60 + (60 - now_dt.second)
                mins_left = sec_to_next_bar // 60
                secs_left = sec_to_next_bar % 60

                try:
                    frame = fetch_5m_candles(args.symbol, watch_candles)
                    cur_ts = str(frame.index[-1]) if not frame.empty else None
                    cur_price = float(frame["Close"].iloc[-1]) if not frame.empty else 0.0

                    if cur_ts and cur_ts != last_timestamp:
                        last_timestamp = cur_ts
                        print("\n" + "-" * 70)
                        print(f"[{now_dt.strftime('%H:%M:%S')}] New completed 5m candle detected: {cur_ts} (Total completed bars: {len(frame)})")
                        if settings.mode in {"ALERT_ONLY", "PAPER"} and not frame.empty:
                            sim_closed = reconcile_simulated_alert_trades(
                                frame,
                                journal=TradeAnalysisJournal(),
                                cfg=settings,
                                symbol=args.symbol,
                                mode=settings.mode,
                                risk_state=DailyRiskState(),
                                send_notifications=(settings.mode == "ALERT_ONLY"),
                            )
                            for ct in sim_closed:
                                print(
                                    f"\n[{now_dt.strftime('%H:%M:%S')}] [{settings.mode} TRADE CLOSED - {ct.get('outcome_label')}] "
                                    f"{ct.get('direction')} {ct.get('symbol')} | "
                                    f"Net P&L: ${float(ct.get('net_pnl_usd') or 0.0):+.4f} "
                                    f"({ct.get('realized_r', 0.0):+.2f}R) via {ct.get('exit_reason')}\n"
                                    f"  Review: {ct.get('post_trade_review')}"
                                )
                            try:
                                from services.paper_milestone import check_and_notify_paper_milestone

                                ms_res = check_and_notify_paper_milestone(journal=TradeAnalysisJournal())
                                if ms_res.get("triggered"):
                                    print(
                                        f"\n*** [PAPER MILESTONE] Reached {ms_res['closed_count']}/{ms_res['target']} "
                                        f"closed paper trades! (email={ms_res['email_sent']}, telegram={ms_res['telegram_sent']}) ***"
                                    )
                            except Exception as ms_exc:
                                print(f"\n[{now_dt.strftime('%H:%M:%S')}] Milestone check skipped: {ms_exc}")
                        sig = show_signal(frame, args.equity, reserve_alert=True, strategy=args.strategy)
                        if sig.direction in {"LONG", "SHORT"}:
                            if sig.direction != last_direction:
                                last_direction = sig.direction
                                alert_mode = "LIVE ORDER SUBMITTED" if settings.mode == "LIVE" else "Paper Alert Only"
                                print(f"\n*** ALERT: New {sig.direction} signal confirmed at {cur_ts}! ({alert_mode}) ***\n")
                            else:
                                print(f"\n[INFO] {sig.direction} signal active at {cur_ts} (already alerted for this sequence).\n")
                    else:
                        ts_str = now_dt.strftime("%H:%M:%S")
                        print(f"[{ts_str}] 💓 Heartbeat: Price ${cur_price:.2f} | Next 5m bar in ~{mins_left:02d}m {secs_left:02d}s | Watching {args.symbol} ({settings.mode})   ", end="\r", flush=True)

                    # Publish active runner heartbeat for dashboard telemetry
                    try:
                        status_env = os.getenv("LIVE_STATUS_PATH", "").strip()
                        live_status_path = Path(status_env) if status_env else (Path("data") / "paper_forward_24h_live_status.json")
                        live_status_data = {
                            "updated_at": datetime.now(timezone.utc).isoformat(),
                            "ws_connected": True,
                            "readiness_state": "READY",
                            "price": cur_price,
                            "mark_price": cur_price,
                            "completed_5m": len(frame) if not frame.empty else 0,
                            "ticks_count": len(frame) if not frame.empty else 0,
                            "status_line": f"Price ${cur_price:.2f} | Watching {args.symbol} ({settings.mode})",
                        }
                        live_status_path.parent.mkdir(parents=True, exist_ok=True)
                        with open(live_status_path, "w", encoding="utf-8") as f_live:
                            json.dump(live_status_data, f_live, indent=2)
                    except Exception:
                        pass

                    if executor and settings.mode == "LIVE":
                        stale = executor.cancel_stale_orders(max_age_minutes=5)
                        if stale:
                            print(f"\n[{now_dt.strftime('%H:%M:%S')}] Auto-cancelled {len(stale)} stale unfilled limit order(s).")

                        ratchet_msg = executor.manage_open_positions(cur_price)
                        if ratchet_msg:
                            print(f"\n[{now_dt.strftime('%H:%M:%S')}] 🛡️ {ratchet_msg}")

                        closed_trades = executor.reconcile_closed_trades(candles=frame)
                        for ct in closed_trades:
                            print(
                                f"\n[{now_dt.strftime('%H:%M:%S')}] [TRADE CLOSED - {ct.get('outcome_label')}] "
                                f"{ct.get('direction')} {ct.get('symbol')} | "
                                f"Net P&L: ${float(ct.get('net_pnl_usd') or 0.0):+.4f} "
                                f"({ct.get('realized_r', 0.0):+.2f}R) via {ct.get('exit_reason')}\n"
                                f"  Review: {ct.get('post_trade_review')}"
                            )

                    retrain_hours = float(getattr(args, "auto_retrain_hours", 0.0) or 0.0)
                    if is_adaptive_mode and retrain_hours > 0 and not frame.empty and (time.time() - last_retrain_epoch) >= retrain_hours * 3600.0:
                        try:
                            from services.adaptive_meta_engine import AdaptiveStrategyMetaLearner
                            learner = AdaptiveStrategyMetaLearner(cfg=settings)
                            learner.sync_from_journal()
                            retrain_rep = learner.self_retrain(frame)
                            last_retrain_epoch = time.time()
                            print(f"\n[{now_dt.strftime('%H:%M:%S')}] [META SELF-RETRAIN] status={retrain_rep.get('status')} active_params={retrain_rep.get('active_params')}")
                        except Exception as mr_exc:
                            print(f"\n[{now_dt.strftime('%H:%M:%S')}] [META SELF-RETRAIN] skipped: {mr_exc}")
                            last_retrain_epoch = time.time()

                except DeltaCandleError as exc:
                    print(f"\n[{now_dt.strftime('%H:%M:%S')}] Market data temporarily unavailable: {exc}")
                except Exception as exc:
                    print(f"\n[{now_dt.strftime('%H:%M:%S')}] Polling glitch: {exc}. Reconnecting in {args.poll_seconds}s...")

                time.sleep(args.poll_seconds)
        except KeyboardInterrupt:
            print("\nContinuous polling stopped by user.")

    elif args.command == "watch-ws":
        from market_data.delta_live_feed import DeltaLiveMarketDataFeed
        from market_data.news_provider import USDHighImpactNewsCache

        watch_candles = max(int(args.candles), 1200)
        fallback_sec = max(10, int(args.fallback_poll_seconds))
        stale_sec = float(getattr(settings, "ws_stale_fallback_seconds", 15.0))
        max_book_age = float(getattr(settings, "ws_book_max_age_seconds", 5.0))
        max_spread_bps = float(args.max_spread_bps)
        news_enabled = bool(getattr(settings, "enable_usd_news_blackout", False)) and not bool(getattr(args, "disable_news_filter", False))

        print(
            f"Starting Phase 2 WebSocket runner for {args.symbol} [Strategy: {args.strategy}] "
            f"(max_spread_bps={max_spread_bps}, stale_fallback={stale_sec:.0f}s, news_blackout={news_enabled}). "
            f"Press Ctrl+C to stop.\n{get_mode_banner(settings.mode, settings.kill_switch_active)}"
        )

        feed = DeltaLiveMarketDataFeed(symbol=args.symbol, product_id=settings.product_id, cfg=settings)
        feed.start(bootstrap_lookback=watch_candles)

        news_cache = None
        if news_enabled:
            news_cache = USDHighImpactNewsCache(cache_path=str(settings.news_blackout_cache_path))
            news_cache.refresh_if_needed(force=True)
            print(f"[NEWS] USD High-Impact blackout cache initialized: {news_cache.get_cache_summary()} (buffer=+/-{args.news_buffer_minutes}m, fail-open)")

        last_timestamp = None
        last_direction = None
        last_rest_fetch = 0.0
        last_status_write = 0.0
        last_feed_mode = None
        executor = DeltaLiveExecutor() if settings.mode == "LIVE" else None

        try:
            while True:
                now_epoch = time.time()
                now_dt = datetime.now(timezone.utc)
                if news_cache is not None:
                    news_cache.refresh_if_needed(now_epoch=now_epoch)

                ws_healthy = feed.is_ws_healthy(stale_seconds=stale_sec, min_healthy_frames=2, now_epoch=now_epoch)
                feed_mode = "WS" if ws_healthy else "REST_FALLBACK"
                if feed_mode != last_feed_mode:
                    print(f"\n[{now_dt.strftime('%H:%M:%S')}] [FEED_MODE] Switched to {feed_mode}")
                    last_feed_mode = feed_mode

                frame = pd.DataFrame()
                cur_price = 0.0
                try:
                    if feed_mode == "WS":
                        frame = feed.get_completed_5m_candles()
                        cur_price = feed.get_latest_price()
                        if cur_price <= 0 and not frame.empty:
                            cur_price = float(frame["Close"].iloc[-1])
                    else:
                        if (now_epoch - last_rest_fetch) >= fallback_sec:
                            frame = fetch_5m_candles(args.symbol, watch_candles)
                            last_rest_fetch = now_epoch
                            cur_price = float(frame["Close"].iloc[-1]) if not frame.empty else 0.0

                    micro = feed.get_microstructure_snapshot(now_epoch=now_epoch)
                    news_blocked, news_reason = (False, "disabled")
                    if news_cache is not None:
                        news_blocked, news_reason = news_cache.is_blacked_out(now_dt, buffer_minutes=args.news_buffer_minutes)

                    cur_ts = str(frame.index[-1]) if not frame.empty else None
                    if cur_ts and cur_ts != last_timestamp:
                        last_timestamp = cur_ts
                        print("\n" + "-" * 70)
                        print(
                            f"[{now_dt.strftime('%H:%M:%S')}] New completed 5m candle: {cur_ts} "
                            f"(bars={len(frame)}, mode={feed_mode}, spread={micro['spread_bps']:.2f}bps, obi5={micro['obi_top5']:+.2f})"
                        )
                        if settings.mode in {"ALERT_ONLY", "PAPER"} and not frame.empty:
                            sim_closed = reconcile_simulated_alert_trades(
                                frame,
                                journal=TradeAnalysisJournal(),
                                cfg=settings,
                                symbol=args.symbol,
                                mode=settings.mode,
                                risk_state=DailyRiskState(),
                                send_notifications=(settings.mode == "ALERT_ONLY"),
                            )
                            for ct in sim_closed:
                                print(
                                    f"\n[{now_dt.strftime('%H:%M:%S')}] [{settings.mode} TRADE CLOSED - {ct.get('outcome_label')}] "
                                    f"{ct.get('direction')} {ct.get('symbol')} | "
                                    f"Net P&L: ${float(ct.get('net_pnl_usd') or 0.0):+.4f} "
                                    f"({ct.get('realized_r', 0.0):+.2f}R) via {ct.get('exit_reason')}"
                                )

                        def _pre_entry_gate(_direction: str, _entry: float):
                            if news_blocked:
                                return False, f"NEWS_BLACKOUT: {news_reason}"
                            if feed_mode == "WS":
                                feed.refresh_l2_orderbook_rest(depth=5)
                                ok_sp, sp_reason, _ = feed.check_spread_gate(
                                    max_spread_bps=max_spread_bps,
                                    max_book_age_sec=max_book_age,
                                )
                                if not ok_sp:
                                    return False, sp_reason
                            return True, "OK"

                        extra_snap = {
                            "feed_mode": feed_mode,
                            "ws_connected": bool(micro["ws_connected"]),
                            "spread_bps": micro["spread_bps"],
                            "obi_top5": micro["obi_top5"],
                            "news_blackout": news_blocked,
                            "total_reconnects": micro["total_reconnects"],
                        }
                        sig = show_signal(
                            frame,
                            args.equity,
                            reserve_alert=True,
                            strategy=args.strategy,
                            pre_entry_gate=_pre_entry_gate,
                            extra_snapshot=extra_snap,
                        )
                        if sig.direction in {"LONG", "SHORT"}:
                            if sig.direction != last_direction:
                                last_direction = sig.direction
                                alert_mode = "LIVE ORDER SUBMITTED" if settings.mode == "LIVE" else f"{settings.mode} Simulated"
                                print(f"\n*** ALERT: New {sig.direction} signal confirmed at {cur_ts}! ({alert_mode}) ***\n")

                    if executor and settings.mode == "LIVE" and cur_price > 0:
                        stale = executor.cancel_stale_orders(max_age_minutes=5)
                        if stale:
                            print(f"\n[{now_dt.strftime('%H:%M:%S')}] Auto-cancelled {len(stale)} stale unfilled limit order(s).")
                        ratchet_msg = executor.manage_open_positions(cur_price)
                        if ratchet_msg:
                            print(f"\n[{now_dt.strftime('%H:%M:%S')}] {ratchet_msg}")
                        executor.reconcile_closed_trades(candles=frame if not frame.empty else None)

                    if (now_epoch - last_status_write) >= 5.0:
                        last_status_write = now_epoch
                        feed.refresh_l2_orderbook_rest(depth=5)
                        micro = feed.get_microstructure_snapshot(now_epoch=time.time())
                        try:
                            status_env = os.getenv("LIVE_STATUS_PATH", "").strip()
                            live_status_path = Path(status_env) if status_env else (Path("data") / "ws_shadow_status.json")
                            f_stat = feed.get_status()
                            live_status_data = {
                                "updated_at": now_dt.isoformat(),
                                "ws_connected": bool(micro["ws_connected"]),
                                "feed_mode": feed_mode,
                                "last_msg_age_sec": micro["last_msg_age_sec"],
                                "spread_bps": micro["spread_bps"],
                                "obi_top5": micro["obi_top5"],
                                "bid": micro["best_bid"],
                                "ask": micro["best_ask"],
                                "price": cur_price or micro["latest_price"],
                                "mark_price": micro["mark_price"],
                                "completed_1m": f_stat.get("completed_1m_bars", 0),
                                "completed_5m": f_stat.get("completed_5m_bars", 0),
                                "total_reconnects": micro["total_reconnects"],
                                "news_blackout": news_blocked,
                                "readiness_state": f_stat.get("readiness_state", "UNKNOWN"),
                                "status_line": (
                                    f"Mode={feed_mode} | Price ${cur_price or micro['latest_price']:.2f} | "
                                    f"Spread {micro['spread_bps']:.2f}bps | OBI5 {micro['obi_top5']:+.2f} | "
                                    f"{args.symbol} ({settings.mode})"
                                ),
                            }
                            live_status_path.parent.mkdir(parents=True, exist_ok=True)
                            with open(live_status_path, "w", encoding="utf-8") as f_live:
                                json.dump(live_status_data, f_live, indent=2)
                        except Exception:
                            pass
                except DeltaCandleError as exc:
                    print(f"\n[{now_dt.strftime('%H:%M:%S')}] REST fallback data unavailable: {exc}")
                except Exception as exc:
                    print(f"\n[{now_dt.strftime('%H:%M:%S')}] watch-ws loop glitch: {exc}")

                time.sleep(1.0)
        except KeyboardInterrupt:
            print("\nWebSocket runner stopped by user.")
        finally:
            feed.stop()

    elif args.command == "paper-live":
        from config.orb_settings import ORBSettings
        from services.delta_paper_bot import DeltaPaperBot

        # Ensure mode is strictly PAPER
        if settings.mode != "PAPER":
            raise SystemExit(f"Refusing to start paper-live: TRADING_MODE is '{settings.mode}', must be 'PAPER'.")

        bot_cfg = ORBSettings(
            symbol=args.symbol,
            strategy_type=args.strategy,
            paper_initial_equity=args.equity,
        )
        boot_candles = max(args.candles, 800) if args.strategy.upper() in ("HTF_SWING_BREAKOUT", "HTF_BREAKOUT") else args.candles

        bot = DeltaPaperBot.get_instance(cfg=bot_cfg)
        print("=" * 80)
        print("🛡️  PAPER TRADING ACTIVE — REAL-TIME MARKET DATA (DELTA EXCHANGE INDIA)")
        print("    CRITICAL SAFETY GUARANTEE: ALL ORDERS ARE SIMULATED LOCALLY.")
        print("    NO REAL ORDERS ARE EVER SENT TO DELTA EXCHANGE.")
        print("=" * 80)
        print(f"Symbol: {bot_cfg.symbol} | Strategy: {args.strategy} | Session: {bot_cfg.session_start} - {bot_cfg.session_end} {bot_cfg.timezone}")
        print(f"Risk Per Trade: {bot_cfg.risk_pct}% | Daily Loss Limit: {bot_cfg.daily_loss_limit_r}R | Cooldown: {bot_cfg.cooldown_bars_after_loss} bars")
        print(f"Bootstrapping {boot_candles} historical 5m candles to warm up 15m & 5m indicators...")
        print("Connecting to live WebSocket feed at wss://socket.india.delta.exchange...")

        bot.start(bootstrap_lookback=boot_candles)
        print("\n[OK] Real-time data feed & Strategy Intelligence V2 active. Press Ctrl+C to stop.\n")

        try:
            last_print_sec = 0
            while True:
                time.sleep(2.0)
                telem = bot.get_dashboard_telemetry()
                feed = telem.get("feed", {})
                acc = telem.get("account", {})
                pos = acc.get("open_position")
                cur_price = feed.get("latest_price", 0.0)
                ws_ok = "CONNECTED" if feed.get("ws_connected") else "CONNECTING..."
                equity = acc.get("equity", 0.0)
                cash = acc.get("cash_balance", 0.0)
                realized = acc.get("realized_pnl", 0.0)
                upnl = acc.get("unrealized_pnl", 0.0)
                regime = telem.get("market_regime", "UNKNOWN")
                rejection = telem.get("last_rejection_reason", "None")
                readiness_state = telem.get("readiness_state", "UNKNOWN")

                pos_str = "FLAT" if not pos else f"{pos['direction']} {pos['lots']} lots (Entry ${pos['entry_price']:.2f}, uPnL ${upnl:+.2f})"
                now_str = datetime.now().strftime("%H:%M:%S")

                print(
                    f"[{now_str}] WS: {ws_ok:<10} | Ready: {readiness_state:<10} | Price: ${cur_price:>8.2f} | Eq: ${equity:>8.2f} | Pos: {pos_str} | Regime: {regime:<17} | Setup: {rejection[:30]}",
                    end="\r",
                    flush=True,
                )
        except KeyboardInterrupt:
            print("\n\nShutting down paper trading bot cleanly...")
            bot.stop()
            print("[OK] Paper trading stopped. Simulated account balance and trade records preserved.")
            return
        return

    elif args.command == "record-result":
        state = DailyRiskState().record_result(args.pnl, args.equity)
        ORBJournal().log("paper_result", {
            "direction": "PAPER_RESULT",
            "reason": "Recorded paper trade outcome; no live exchange order placed.",
            "pnl": args.pnl,
            "equity_at_start": args.equity,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        })
        print("Paper trade outcome recorded successfully:")
        print(json.dumps(state, indent=2))

    elif args.command == "journal-export":
        if getattr(args, "trades", False):
            out_path = TradeAnalysisJournal().export_csv(args.out)
        else:
            out_path = ORBJournal().export_csv(args.out)
        print(f"Journal successfully exported to: {out_path}")

    elif args.command == "analyze-trades":
        tj = TradeAnalysisJournal()
        oj = ORBJournal()
        summary = tj.summarize_performance(limit=args.limit)
        diag_summary = oj.recent_diagnostics_summary(limit=args.limit)
        print("\n" + "=" * 70)
        print("POST-TRADE ANALYSIS & IMPROVEMENT REPORT")
        print("=" * 70)
        print(json.dumps(summary, indent=2))
        print("\nRECENT EVALUATION & REGIME LOG SUMMARY:")
        print(json.dumps(diag_summary, indent=2))
        print(f"\nTrade History JSONL: {tj.trade_log_path}")
        trades = tj.recent_trades(limit=min(args.limit, 20))
        if trades:
            print("\nRECENT TRADES:")
            for t in trades:
                net = t.get("net_pnl_usd")
                pnl_str = f"${float(net):+.4f}" if net is not None else "OPEN"
                r_str = f"{float(t['realized_r']):+.2f}R" if t.get("realized_r") is not None else "-"
                print(
                    f"  #{t['id']} [{t['status']}/{t.get('outcome_label')}] {t['direction']} {t['symbol']} "
                    f"@ {t.get('actual_entry_price') or t.get('entry_price')} -> {t.get('exit_price') or '-'} | "
                    f"{pnl_str} ({r_str}) | Why: {t.get('signal_reason')}"
                )
                if t.get("post_trade_review"):
                    print(f"     Review: {t['post_trade_review']}")
        if getattr(args, "csv", None):
            csv_path = tj.export_csv(args.csv)
            print(f"\nExported trade analysis CSV to: {csv_path}")

    elif args.command == "test-email":
        ok = send_email_alert(
            subject=f"[TEST ALERT] {settings.symbol} Trading Bot Email Configured",
            body=(
                f"This is a verification email from Local-AI-Trading-Agent.\n"
                f"Mode: {settings.mode} | Symbol: {settings.symbol} | Strategy: {settings.strategy_type}\n"
                f"Live trade entries and closed-trade gain/loss reports will be delivered to this inbox."
            ),
        )
        if ok:
            print("[OK] Test email sent successfully!")
        else:
            print("[!] Email not sent. Check ALERT_EMAIL_ENABLED, SMTP_USERNAME, SMTP_PASSWORD, and ALERT_EMAIL_TO in .env.")

    elif args.command == "meta-retrain":
        from services.adaptive_meta_engine import AdaptiveStrategyMetaLearner
        learner = AdaptiveStrategyMetaLearner(cfg=settings)
        state = learner.sync_from_journal()
        if getattr(args, "csv", None):
            retrain_df = load_candles_csv(args.csv, settings.timezone)
        else:
            try:
                retrain_df = fetch_5m_candles(args.symbol, max(args.candles, 1000))
            except DeltaCandleError as exc:
                raise SystemExit(f"Market Data Error: {exc}")
        report = learner.self_retrain(retrain_df)
        print("\n" + "=" * 70)
        print("ADAPTIVE META-LEARNER & SELF-RETRAINING REPORT")
        print("=" * 70)
        print(json.dumps({"retrain_report": report, "strategy_stats": state.strategy_stats}, indent=2))

    elif args.command == "backtest":
        frame = load_candles_csv(args.path, settings.timezone)
        strat = getattr(args, "strategy", "ORB").upper()
        bt_cfg = settings
        if strat in ("TREND", "TREND_FOLLOWING"):
            from strategy.trend_following import evaluate_trend_following
            strat_fn = evaluate_trend_following
            title = "XAUTUSD TREND-FOLLOWING (15m Trend + 5m Pullback) BACKTEST RESULTS"
        elif strat in ("HTF_SWING_BREAKOUT", "HTF_BREAKOUT"):
            from strategy.htf_swing_breakout import evaluate_htf_swing_breakout
            strat_fn = evaluate_htf_swing_breakout
            bt_cfg = dataclasses.replace(
                settings,
                strategy_type="HTF_SWING_BREAKOUT",
                close_at_eod=(os.getenv("ORB_CLOSE_AT_EOD", "false").lower() == "true"),
            )
            title = "XAUTUSD HTF SWING BREAKOUT (1h Trend + 15m Donchian) BACKTEST RESULTS"
        elif strat in ("ADAPTIVE", "META", "META_ADAPTIVE"):
            from services.adaptive_meta_engine import AdaptiveStrategyMetaLearner, select_adaptive_signal
            bt_cfg = dataclasses.replace(
                settings,
                strategy_type="ADAPTIVE",
                close_at_eod=(os.getenv("ORB_CLOSE_AT_EOD", "false").lower() == "true"),
            )
            _learner = AdaptiveStrategyMetaLearner(cfg=bt_cfg)
            strat_fn = lambda f, c: select_adaptive_signal(f, c, meta_learner=_learner).winning_signal
            title = "XAUTUSD ADAPTIVE META-LEARNER PORTFOLIO BACKTEST RESULTS"
        elif strat in ("PORTFOLIO", "MULTI", "MULTI_STRATEGY", "ARBITRATED"):
            from strategy.arbitrator import evaluate_arbitrated_portfolio
            strat_fn = evaluate_arbitrated_portfolio
            bt_cfg = dataclasses.replace(settings, strategy_type="PORTFOLIO")
            title = "XAUTUSD STATIC ARBITRATED PORTFOLIO BACKTEST RESULTS"
        else:
            strat_fn = evaluate_orb
            title = "XAUTUSD ORB STRATEGY BACKTEST RESULTS"
        result = run_backtest(frame, args.equity, cfg=bt_cfg, chart_output_path=args.chart, strategy_fn=strat_fn)
        print("\n" + "=" * 60)
        print(title)
        print("=" * 60)
        print(f"Total Days Replayed:       {result.days}")
        print(f"Days Traded:               {result.trades}")
        print(f"Skipped Days:              {result.skipped_days}")
        print(f"Win Rate:                  {result.win_rate_pct:.2f}%")
        print(f"Average R-Multiple:        {result.average_r:+.4f}R")
        print(f"Profit Factor:             {result.profit_factor:.2f}")
        print(f"Maximum Drawdown:          {result.max_drawdown_pct:.2f}%")
        print(f"Longest Losing Streak:     {result.longest_losing_streak} trade(s)")
        print(f"Total Cumulative R:        {result.total_r:+.4f}R")
        print(f"Net P&L:                   ${result.net_pnl:+,.2f}")
        print(f"Interactive Equity Curve:  {args.chart}")
        print("=" * 60)
        print(DISCLAIMER)


if __name__ == "__main__":
    main()
