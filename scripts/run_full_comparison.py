#!/usr/bin/env python3
"""70/30 Time-Split Comparison Backtest for XAUTUSD (Sep 15 - Dec 10, 2026).

Compares:
1. TREND_FOLLOWING (LONG_ONLY)
2. TREND_FOLLOWING (LONG + SHORT)
3. BB_RSI_MEAN_REVERSION (baseline with 15m/1h ADX < 25 filter)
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


def main():
    csv_path = "data/XAUTUSD_5m_2026-09-15_to_2026-12-10.csv"
    if not Path(csv_path).exists():
        print(f"Error: {csv_path} not found")
        return

    df = load_candles_csv(csv_path, "Asia/Kolkata")
    unique_days = sorted(list(dict.fromkeys(df.index.date)))
    print(f"Loaded {len(df)} candles across {len(unique_days)} trading days ({df.index[0].date()} to {df.index[-1].date()})")

    split_idx = int(len(unique_days) * 0.70)
    is_days = set(unique_days[:split_idx])
    oos_days = set(unique_days[split_idx:])

    is_df = df[[ts.date() in is_days for ts in df.index]]
    oos_df = df[[ts.date() in oos_days for ts in df.index]]

    print(f"\n70/30 Time-Split:")
    print(f"  In-Sample  (70%): {unique_days[0]} to {unique_days[split_idx-1]} ({len(is_days)} days, {len(is_df)} candles)")
    print(f"  Out-Sample (30%): {unique_days[split_idx]} to {unique_days[-1]} ({len(oos_days)} days, {len(oos_df)} candles)")

    base_cfg_trend = {
        "symbol": "XAUTUSD",
        "strategy_type": "TREND_FOLLOWING",
        "timezone": "Asia/Kolkata",
        "session_start": "09:00",
        "session_end": "23:30",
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

    base_cfg_bb = {
        "symbol": "XAUTUSD",
        "strategy_type": "BB_RSI_MEAN_REVERSION",
        "timezone": "Asia/Kolkata",
        "session_start": "09:00",
        "session_end": "23:30",
        "no_entry_minutes_after_open": 45,
        "last_entry_time": "22:00",
        "max_trades_per_day": 1,
        "cooldown_bars_after_loss": 6,
        "daily_loss_limit_r": 2.0,
        "risk_pct": 0.5,
        "bb_period": 20,
        "bb_std": 2.0,
        "rsi_period": 14,
        "rsi_oversold": 30.0,
        "rsi_overbought": 70.0,
        "bb_trend_max_adx": 25.0,
        "min_signal_quality_score": 0.70,
        "close_at_eod": True,
    }

    def make_cfg(d):
        return ORBSettings(**{k: v for k, v in d.items() if k in ORBSettings.__dataclass_fields__})

    runs = [
        ("TREND_FOLLOWING (LONG_ONLY)", evaluate_trend_following, make_cfg({**base_cfg_trend, "long_only": True})),
        ("TREND_FOLLOWING (LONG+SHORT)", evaluate_trend_following, make_cfg({**base_cfg_trend, "long_only": False})),
        ("BB_RSI_MEAN_REVERSION (ADX < 25)", evaluate_bb_rsi, make_cfg({**base_cfg_bb, "long_only": False})),
        ("BB_RSI_MEAN_REVERSION (LONG_ONLY)", evaluate_bb_rsi, make_cfg({**base_cfg_bb, "long_only": True})),
    ]

    results = []

    for name, fn, cfg in runs:
        print(f"\nRunning backtest for: {name}...")
        res_is = run_backtest(is_df, initial_equity=10000.0, cfg=cfg, chart_output_path=None, strategy_fn=fn)
        res_oos = run_backtest(oos_df, initial_equity=10000.0, cfg=cfg, chart_output_path=None, strategy_fn=fn)

        results.append({
            "name": name,
            "is": res_is,
            "oos": res_oos,
        })

    print("\n" + "=" * 90)
    print(" IN-SAMPLE PERFORMANCE (70% - Sep 15 to Nov 14, 2026) ")
    print("=" * 90)
    print(f"{'Strategy Variant':<40} {'Trades':>7} {'Win Rate':>9} {'ProfitFactor':>13} {'MaxDD %':>9} {'Net P&L ($)':>14}")
    print("-" * 90)
    for r in results:
        res = r["is"]
        pf_str = f"{res.profit_factor:.2f}" if res.profit_factor < 900 else "N/A"
        print(f"{r['name']:<40} {res.trades:>7d} {res.win_rate_pct:>8.1f}% {pf_str:>13s} {res.max_drawdown_pct:>8.2f}% {res.net_pnl:>+14.2f}")

    print("\n" + "=" * 90)
    print(" OUT-OF-SAMPLE PERFORMANCE (30% - Nov 15 to Dec 10, 2026) ")
    print("=" * 90)
    print(f"{'Strategy Variant':<40} {'Trades':>7} {'Win Rate':>9} {'ProfitFactor':>13} {'MaxDD %':>9} {'Net P&L ($)':>14}")
    print("-" * 90)
    for r in results:
        res = r["oos"]
        pf_str = f"{res.profit_factor:.2f}" if res.profit_factor < 900 else "N/A"
        print(f"{r['name']:<40} {res.trades:>7d} {res.win_rate_pct:>8.1f}% {pf_str:>13s} {res.max_drawdown_pct:>8.2f}% {res.net_pnl:>+14.2f}")

    print("\n" + "=" * 90)
    print(" OUT-OF-SAMPLE TRADE LOG DETAILS ")
    print("=" * 90)
    for r in results:
        res = r["oos"]
        print(f"\n--- {r['name']} (OOS: {res.trades} trades) ---")
        if not res.trade_log:
            print("  No trades executed during OOS period.")
        else:
            for idx, t in enumerate(res.trade_log, 1):
                pnl_str = f"+${t['pnl_cash']:.2f}" if t['pnl_cash'] >= 0 else f"-${abs(t['pnl_cash']):.2f}"
                print(f"  #{idx:2d} {t['date']} | {t['direction']:5s} | Entry: {t['entry']:.2f} -> Exit: {t['exit']:.2f} ({t['exit_reason']:11s}) | R: {t['r']:+.2f}R | P&L: {pnl_str}")


if __name__ == "__main__":
    main()