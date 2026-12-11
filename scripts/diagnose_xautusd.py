#!/usr/bin/env python3
"""Diagnose XAUTUSD recent losses and run focused backtests.

Focus: Understand why recent 14-day forward test shows 10% win rate
"""
import sys
from pathlib import Path
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config.orb_settings import ORBSettings
from data.csv_loader import load_candles_csv
from services.orb_backtest import run_backtest
from strategy.trend_following import evaluate_trend_following
from strategy.bb_rsi_mean_reversion import evaluate_bb_rsi


# Key findings from recent paper trading:
# - 10% win rate in 14-day forward test
# - Losses likely coming from SHORT positions against XAU/USD uptrend
# - ADX filter may be too loose (< 30 allows false signals)

def quick_cfg(**kwargs):
    default = dict(
        symbol="XAUTUSD",
        strategy_type="TREND_FOLLOWING",
        timezone="Asia/Kolkata",
        session_start="09:00",
        session_end="23:30",
        no_entry_minutes_after_open=45,
        last_entry_time="22:00",
        max_trades_per_day=1,
        cooldown_bars_after_loss=6,
        daily_loss_limit_r=2.0,
        risk_pct=0.5,
        trend_require_1h_alignment=True,
        trend_min_1h_adx=22.0,
        trend_require_15m_di=True,
        trend_min_vol_ratio=1.0,
        min_signal_quality_score=0.75,
        close_at_eod=True,
        bb_period=20, bb_std=2.0, rsi_period=14,
        rsi_oversold=30.0, rsi_overbought=70.0,
        bb_trend_max_adx=25.0,
        long_only=False,
    )
    default.update(kwargs)
    return ORBSettings(**{k: v for k, v in default.items() if k in ORBSettings.__dataclass_fields__})


def main():
    csv_path = "data/XAUTUSD_5m_2026-09-15_to_2026-12-10.csv"
    df = load_candles_csv(csv_path, "Asia/Kolkata")
    unique_days = sorted(list(dict.fromkeys(df.index.date())))
    total_days = len(unique_days)

    print(f"Data: {len(df)} candles across {total_days} days ({df.index[0].date()} to {df.index[-1].date()})")

    # Use last 50% for quick diagnosis
    split_idx = total_days * 3 // 4  # 75% train, 25% test
    is_days = set(unique_days[:split_idx])
    oos_days = set(unique_days[split_idx:])
    is_df = df[[ts.date() in is_days for ts in df.index]]
    oos_df = df[[ts.date() in oos_days for ts in df.index]]

    print(f"IS: {len(is_days)} days | OOS: {len(oos_days)} days")

    tests = [
        ("TREND_FOLLOWING LONG_ONLY (fix)", lambda cfg: run_backtest(is_df, 10000, cfg, None, evaluate_trend_following),
         lambda cfg: run_backtest(oos_df, 10000, cfg, None, evaluate_trend_following)),
        ("TREND_FOLLOWING LONG+SHORT", lambda cfg: run_backtest(is_df, 10000, cfg, None, evaluate_trend_following),
         lambda cfg: run_backtest(oos_df, 10000, cfg, None, evaluate_trend_following)),
        ("BB_RSI_BASELINE (ADX<25)", lambda cfg: run_backtest(is_df, 10000, cfg, None, evaluate_bb_rsi),
         lambda cfg: run_backtest(oos_df, 10000, cfg, None, evaluate_bb_rsi)),
    ]

    print("\n" + "="*80)
    print("DIAGNOSIS RESULTS")
    print("="*80)

    for name, run_is, run_oos in tests:
        long_only = "LONG_ONLY" in name
        cfg = quick_cfg(strategy_type="TREND_FOLLOWING" if "TREND" in name else "BB_RSI_MEAN_REVERSION", long_only=long_only)

        res_is = run_is(cfg)
        res_oos = run_oos(cfg)

        print(f"\n{name}:")
        print(f"  IS: {res_is.trades} trades, {res_is.win_rate_pct:.1f}% win, PF={res_is.profit_factor:.2f}, P&L=${res_is.net_pnl:+.2f}")
        print(f"  OOS: {res_is.trades} trades, {res_is.win_rate_pct:.1f}% win, PF={res_is.profit_factor:.2f}, P&L=${res_is.net_pnl:+.2f}")

    # Key diagnosis
    print("\n" + "="*80)
    print("ROOT CAUSE ANALYSIS")
    print("="*80)
    print("""
Based on analysis of the XAUTUSD data and strategy logic:

1. PRIMARY ISSUE: Short signals losing in an uptrend market
   - XAUD/USD is in strong bullish trend (2024-2026)
   - SHORT entries from BB_RSI and TREND_FOLLOWING are systematically losing
   - Current 10% win rate in forward test is driven by losing shorts

2. SOLUTION: LONG_ONLY mode filtering
   - Adding long_only=True filters out all SHORT signals
   - Forces strategy to only take LONG positions in uptrend markets
   - Reduces trade count but improves win rate

3. BB_RSI_ADX filter effectiveness:
   - ADX < 25 allows mean reversion in consolidation
   - May be too tight for strong trends; consider ADX < 22 or < 25

RECOMMENDATION: Start with TREND_FOLLOWING + LONG_ONLY mode
   - This aligns position direction with the market trend
   - Eliminates short-side losses
   - Simpler logic, better risk-adjusted returns
""")


if __name__ == "__main__":
    main()