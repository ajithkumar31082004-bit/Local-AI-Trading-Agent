#!/usr/bin/env python3
import sys
sys.path.insert(0, '.')
from dataclasses import dataclass
from typing import Dict, Any
import pandas as pd

from config.orb_settings import ORBSettings
from data.csv_loader import load_candles_csv
from services.orb_backtest import run_backtest
from strategy.trend_following import evaluate_trend_following

csv_path = 'data/XAUTUSD_5m_2026-09-15_to_2026-12-10.csv'
df = load_candles_csv(csv_path, 'Asia/Kolkata')
unique_days = sorted(list(dict.fromkeys(df.index.date)))
print(f'Loaded {len(df)} candles across {len(unique_days)} trading days')
print(f'Date range: {df.index[0]} to {df.index[-1]}')

split_idx = int(len(unique_days) * 0.70)
is_days = set(unique_days[:split_idx])
oos_days = set(unique_days[split_idx:])
is_df = df[[ts.date() in is_days for ts in df.index]]
oos_df = df[[ts.date() in oos_days for ts in df.index]]

print(f'IS: {unique_days[0]} to {unique_days[split_idx-1]} ({len(is_days)} days)')
print(f'OOS: {unique_days[split_idx]} to {unique_days[-1]} ({len(oos_days)} days)')

base_cfg = dict(
    symbol='XAUTUSD',
    timezone='Asia/Kolkata',
    session_start='09:00',
    session_end='23:30',
    no_entry_minutes_after_open=45,
    last_entry_time='22:00',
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
)

def build_cfg(overrides=None):
    merged = {**base_cfg, **(overrides or {})}
    return ORBSettings(**{k: v for k, v in merged.items() if k in ORBSettings.__dataclass_fields__})

def print_summary(name, res):
    print(f'\n=== {name} ===')
    print(f'  Days: {res.days} | Trades: {res.trades} | Win Rate: {res.win_rate_pct:.1f}%')
    print(f'  Avg R: {res.average_r:+.4f} | Profit Factor: {res.profit_factor:.2f}')
    print(f'  Max DD: {res.max_drawdown_pct:.2f}% ({res.max_drawdown_r:.2f}R)')
    print(f'  Net P&L: +{res.net_pnl:,.2f} | Total R: {res.total_r:+.4f}R')
    if res.trade_log:
        for t in res.trade_log[-3:]:
            pnl = t["pnl_cash"]
            pnl_str = f'+{pnl:,.2f}' if pnl >= 0 else f'-{abs(pnl):,.2f}'
            print(f'    {t["date"]} {t["direction"]:4s} @ {t["entry"]:.2f} -> {t["exit"]:.2f} ({t["exit_reason"]:11s}) {t["r"]:+.2f}R {pnl_str}')

print('\n' + '='*70)
print(' TREND_FOLLOWING BACKTEST ')
print('='*70)

for mode, long_only in [('LONG_ONLY', True), ('LONG_SHORT', False)]:
    cfg = build_cfg({'long_only': long_only})
    res_is = run_backtest(is_df, initial_equity=10000.0, cfg=cfg, chart_output_path=None, strategy_fn=evaluate_trend_following)
    print_summary(f'TREND_FOLLOWING {mode} IS', res_is)

    res_oos = run_backtest(oos_df, initial_equity=10000.0, cfg=cfg, chart_output_path=None, strategy_fn=evaluate_trend_following)
    print_summary(f'TREND_FOLLOWING {mode} OOS', res_oos)