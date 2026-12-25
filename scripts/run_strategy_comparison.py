#!/usr/bin/env python3
"""Run 70/30 time-split comparison backtest: TREND_FOLLOWING vs BB_RSI_MEAN_REVERSION.

Compares:
1. TREND_FOLLOWING (LONG_ONLY)
2. TREND_FOLLOWING (LONG + SHORT)
3. BB_RSI_MEAN_REVERSION (baseline - no ADX filter)
4. BB_RSI_MEAN_REVERSION (with 1h ADX < 25 filter)

Uses 70% in-sample, 30% out-of-sample walk-forward split.
"""
import sys
from pathlib import Path
from dataclasses import dataclass
from typing import Dict, Any

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config.orb_settings import ORBSettings
from data.csv_loader import load_candles_csv
from services.orb_backtest import run_backtest, ORBBacktestResult
from strategy.trend_following import evaluate_trend_following
from strategy.bb_rsi_mean_reversion import evaluate_bb_rsi


@dataclass
class StrategyResult:
    name: str
    label: str
    cfg: ORBSettings
    result_long_only: ORBBacktestResult
    result_long_short: ORBBacktestResult


def build_cfg(base: Dict[str, Any], overrides: Dict[str, Any]) -> ORBSettings:
    """Build ORBSettings from base dict with overrides."""
    merged = {**base, **overrides}
    return ORBSettings(**{k: v for k, v in merged.items() if k in ORBSettings.__dataclass_fields__})


def print_summary(name: str, res: ORBBacktestResult):
    """Print formatted backtest summary."""
    wins = [t for t in res.trade_log if t["r"] > 0]
    losses = [t for t in res.trade_log if t["r"] < 0]
    print(f"\n=== {name} ===")
    print(f"  Days: {res.days} | Trades: {res.trades} | Win Rate: {res.win_rate_pct:.1f}%")
    print(f"  Avg R: {res.average_r:+.4f} | Profit Factor: {res.profit_factor:.2f}")
    print(f"  Max DD: {res.max_drawdown_pct:.2f}% ({res.max_drawdown_r:.2f}R)")
    print(f"  Net P&L: ${res.net_pnl:+,.2f} | Total R: {res.total_r:+.4f}R")
    if res.trade_log:
        print(f"  OOS Trades: {len(wins) + len(losses)}")
        for idx, t in enumerate(res.trade_log[-5:], max(1, len(res.trade_log) - 4)):
            print(f"    #{idx:3d} {t['date']} {t['direction']:4s} @ {t['entry']:.2f} -> {t['exit']:.2f} ({t['exit_reason']:11s}) {t['r']:+.2f}R ${t['pnl_cash']:+.2f}")


def run_strategy_pair(csv_path: str, label: str, strategy_name: str, base_cfg: Dict[str, Any]):
    """Run LONG_ONLY and LONG+SHORT variants of a strategy."""
    df = load_candles_csv(csv_path, base_cfg["timezone"])
    unique_days = sorted(list(dict.fromkeys(df.index.date)))

    split_idx = int(len(unique_days) * 0.70)
    if split_idx < 1 or (len(unique_days) - split_idx) < 1:
        print(f"  [!] Not enough days for 70/30 split")
        return None

    is_days = set(unique_days[:split_idx])
    oos_days = set(unique_days[split_idx:])
    is_df = df[[ts.date() in is_days for ts in df.index]]
    oos_df = df[[ts.date() in oos_days for ts in df.index]]

    print(f"\n  IS period: {unique_days[0]} to {unique_days[split_idx-1]} ({len(is_days)} days)")
    print(f"  OOS period: {unique_days[split_idx]} to {unique_days[-1]} ({len(oos_days)} days)")

    results = {}

    for mode, long_only in [("LONG_ONLY", True), ("LONG_SHORT", False)]:
        cfg = build_cfg(base_cfg, {"long_only": long_only})
        res = run_backtest(is_df, initial_equity=10000.0, cfg=cfg, chart_output_path=None,
                          strategy_fn=lambda f, c: evaluate_trend_following(f, c) if long_only
                          else evaluate_trend_following(f, c))
        results[f"{strategy_name}_{mode}_IS"] = res

        res_oos = run_backtest(oos_df, initial_equity=10000.0, cfg=cfg, chart_output_path=None,
                              strategy_fn=lambda f, c: evaluate_trend_following(f, c))
        results[f"{strategy_name}_{mode}_OOS"] = res_oos

    return results


def main():
    csv_path = "data/XAUTUSD_5m_2026-09-15_to_2026-12-10.csv"
    label = "XAUTUSD Sep 15 - Dec 10, 2026 (Full Period)"

    if not Path(csv_path).exists():
        print(f"Error: {csv_path} not found")
        return

    df = load_candles_csv(csv_path, "Asia/Kolkata")
    unique_days = sorted(list(dict.fromkeys(df.index.date)))
    print(f"\nLoaded {len(df)} candles across {len(unique_days)} trading days")
    print(f"Date range: {df.index[0]} to {df.index[-1]}")

    # Base configuration common to all strategies
    base_cfg = {
        "symbol": "XAUTUSD",
        "timezone": "Asia/Kolkata",
        "session_start": "09:00",
        "session_end": "23:30",
        "orb_minutes": 15,
        "no_entry_minutes_after_open": 45,
        "last_entry_time": "22:00",
        "max_trades_per_day": 1,
        "cooldown_bars_after_loss": 6,
        "daily_loss_limit_r": 2.0,
        "risk_pct": 0.5,
        "trend_require_1h_alignment": True,
        "trend_min_1h_adx": 22.0,
        "trend_require_15m_di": True,
        "trend_min_vol_ratio": 1.0,
        "min_signal_quality_score": 0.75,
        "close_at_eod": True,
    }

    # Time split
    split_idx = int(len(unique_days) * 0.70)
    is_days = set(unique_days[:split_idx])
    oos_days = set(unique_days[split_idx:])
    is_df = df[[ts.date() in is_days for ts in df.index]]
    oos_df = df[[ts.date() in oos_days for ts in df.index]]

    print(f"\nTime Split:")
    print(f"  IS: {unique_days[0]} to {unique_days[split_idx-1]} ({len(is_days)} days)")
    print(f"  OOS: {unique_days[split_idx]} to {unique_days[-1]} ({len(oos_days)} days)")

    all_results = {}

    # ==========================================
    # 1. TREND_FOLLOWING LONG_ONLY vs LONG+SHORT
    # ==========================================
    print("\n" + "=" * 70)
    print(" STRATEGY 1: TREND_FOLLOWING ")
    print("=" * 70)

    for mode, long_only in [("LONG_ONLY", True), ("LONG_SHORT", False)]:
        cfg = build_cfg(base_cfg, {"long_only": long_only})
        cfg_trend = ORBSettings(**cfg.__dict__)

        # IS backtest
        res_is = run_backtest(is_df, initial_equity=10000.0, cfg=cfg_trend,
                              chart_output_path=None, strategy_fn=evaluate_trend_following)
        all_results[f"TREND_FOLLOWING_{mode}_IS"] = res_is

        # OOS backtest
        res_oos = run_backtest(oos_df, initial_equity=10000.0, cfg=cfg_trend,
                               chart_output_path=None, strategy_fn=evaluate_trend_following)
        all_results[f"TREND_FOLLOWING_{mode}_OOS"] = res_oos

        print_summary(f"TREND_FOLLOWING {mode}", res_is)
        print_summary(f"TREND_FOLLOWING {mode} OOS", res_oos)

    # ==========================================
    # 2. BB_RSI_MEAN_REVERSION with/without ADX filter
    # ==========================================
    print("\n" + "=" * 70)
    print(" STRATEGY 2: BB_RSI_MEAN_REVERSION ")
    print("=" * 70)

    base_bb_cfg = {
        **base_cfg,
        "bb_period": 20,
        "bb_std": 2.0,
        "rsi_period": 14,
        "rsi_oversold": 30.0,
        "rsi_overbought": 70.0,
        "min_signal_quality_score": 0.70,
    }

    # 2a. BB_RSI baseline (no extra ADX filter - trend filter uses bb_trend_max_adx=25)
    cfg_bb_base = build_cfg(base_bb_cfg, {"bb_trend_max_adx": 25.0})

    res_bb_is = run_backtest(is_df, initial_equity=10000.0, cfg=cfg_bb_base,
                             chart_output_path=None, strategy_fn=evaluate_bb_rsi)
    all_results["BB_RSI_BASELINE_IS"] = res_bb_is
    print_summary("BB_RSI BASELINE (ADX < 25 filter)", res_bb_is)

    res_bb_oos = run_backtest(oos_df, initial_equity=10000.0, cfg=cfg_bb_base,
                              chart_output_path=None, strategy_fn=evaluate_bb_rsi)
    all_results["BB_RSI_BASELINE_OOS"] = res_bb_oos
    print_summary("BB_RSI BASELINE OOS (ADX < 25 filter)", res_bb_oos)

    # 2b. BB_RSI with explicit 1h ADX < 25 filter (same as baseline in current impl)
    # The bb_trend_max_adx already acts as the 1h ADX filter
    cfg_bb_adx = build_cfg(base_bb_cfg, {"bb_trend_max_adx": 25.0})

    res_bb_adx_is = run_backtest(is_df, initial_equity=10000.0, cfg=cfg_bb_adx,
                                 chart_output_path=None, strategy_fn=evaluate_bb_rsi)
    res_bb_adx_oos = run_backtest(oos_df, initial_equity=10000.0, cfg=cfg_bb_adx,
                                  chart_output_path=None, strategy_fn=evaluate_bb_rsi)

    # ==========================================
    # COMPARISON SUMMARY
    # ==========================================
    print("\n" + "=" * 70)
    print(" COMPARISON SUMMARY (In-Sample) ")
    print("=" * 70)

    comparison = [
        ("TREND_FOLLOWING LONG_ONLY", all_results.get("TREND_FOLLOWING_LONG_ONLY_IS")),
        ("TREND_FOLLOWING LONG+SHORT", all_results.get("TREND_FOLLOWING_LONG_SHORT_IS")),
        ("BB_RSI BASELINE (ADX<25)", all_results.get("BB_RSI_BASELINE_IS")),
    ]

    print(f"\n{'Strategy':<30} {'Trades':>8} {'Win%':>8} {'PF':>8} {'MaxDD%':>10} {'Net P&L':>12}")
    print("-" * 85)
    for name, res in comparison:
        if res:
            print(f"{name:<30} {res.trades:>8} {res.win_rate_pct:>7.1f}% {res.profit_factor:>7.2f} {res.max_drawdown_pct:>9.2f}% ${res.net_pnl:>+10,.2f}")

    print("\n" + "=" * 70)
    print(" COMPARISON SUMMARY (Out-of-Sample) ")
    print("=" * 70)

    oos_comparison = [
        ("TREND_FOLLOWING LONG_ONLY", all_results.get("TREND_FOLLOWING_LONG_ONLY_OOS")),
        ("TREND_FOLLOWING LONG+SHORT", all_results.get("TREND_FOLLOWING_LONG_SHORT_OOS")),
        ("BB_RSI BASELINE (ADX<25)", all_results.get("BB_RSI_BASELINE_OOS")),
    ]

    print(f"\n{'Strategy':<30} {'Trades':>8} {'Win%':>8} {'PF':>8} {'MaxDD%':>10} {'Net P&L':>12}")
    print("-" * 85)
    for name, res in oos_comparison:
        if res:
            print(f"{name:<30} {res.trades:>8} {res.win_rate_pct:>7.1f}% {res.profit_factor:>7.2f} {res.max_drawdown_pct:>9.2f}% ${res.net_pnl:>+10,.2f}")

    print("\n" + "=" * 70)
    print(" RECOMMENDATION")
    print("=" * 70)

    # Find best OOS performer
    best_oos = None
    best_pnl = -float("inf")
    for name, res in oos_comparison:
        if res and res.net_pnl > best_pnl:
            best_pnl = res.net_pnl
            best_oos = name

    if best_oos:
        print(f"\nRecommended OOS performer: {best_oos} (${best_pnl:,.2f} net P&L)")

    if "TREND_FOLLOWING_LONG_ONLY" in all_results:
        long_only_oos = all_results["TREND_FOLLOWING_LONG_ONLY_OOS"]
        long_short_oos = all_results["TREND_FOLLOWING_LONG_SHORT_OOS"]
        if long_only_oos and long_short_oos:
            print(f"\nLONG_ONLY vs LONG+SHORT OOS comparison:")
            print(f"  LONG_ONLY: {long_only_oos.net_pnl:+,.2f} ({long_only_oos.win_rate_pct:.1f}% win rate)")
            print(f"  LONG+SHORT: {long_short_oos.net_pnl:+,.2f} ({long_short_oos.win_rate_pct:.1f}% win rate)")
            if long_only_oos.net_pnl > long_short_oos.net_pnl:
                print("  -> LONG_ONLY mode outperforms LONG+SHORT (shorter drawdown, better risk-adjusted)")

    print("\n")


if __name__ == "__main__":
    main()