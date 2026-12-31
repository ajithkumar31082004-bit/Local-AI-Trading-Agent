# EMA20 Backtest Execution Status — 2026-12-31

## Result: blocked by missing raw candle dataset

The audit branch was checked for raw XAUTUSD 5-minute OHLCV data. The repository contains prior trade ledgers and summary CSVs, but it does not contain the raw file required by the existing walk-forward runner:

`data/xautusd_multi_month_5m.csv`

The existing runner `scripts/run_walk_forward_backtest.py` exits with `Dataset not found` when this file is absent. Therefore, no valid baseline-vs-candidate EMA20 candle replay was executed in this pass. Synthetic candles or previously generated trade summaries must not be presented as a backtest of the current EMA20 candidate.

## Related historical repository results (context only; not this EMA20 test)

The checked-in `data/multi_strategy_backtest_summary.csv` reports the existing TREND_FOLLOWING baseline over its historical full-period run:

- 45 total trades.
- 13 LONG trades: 15.38% win rate, -$22.50 net P&L.
- 32 SHORT trades: 46.88% win rate, +$39.69 net P&L.
- All-direction result: +$17.20 net P&L, 1.09 profit factor.

These results are from the repository's TREND_FOLLOWING baseline, not the EMA20_CROSSOVER strategy under review. They are a warning to inspect long-side performance separately, not proof of the EMA20 candidate's expectancy.

The repository's V2 summary shows the same trend-following directional split at approximately 13 LONG trades (-$22.49) and 32 SHORT trades (+$39.66). This is also contextual evidence only.

## Required input to run the requested test

Upload the raw historical candle file expected by the runner:

`data/xautusd_multi_month_5m.csv`

Required columns: timestamp index plus `Open`, `High`, `Low`, `Close`, and `Volume` (case-sensitive as consumed by the repository loader). Use XAUTUSD 5-minute traded-price candles, not mark-price candles, unless the strategy's actual execution uses mark prices. Include enough warm-up history before the scored period for EMA/ATR/ADX calculations. Prefer at least 3–6 months, with chronological train/validation/test partitions.

The Delta Exchange public historical candle API supports unauthenticated OHLCV retrieval through `GET /v2/history/candles`, using `resolution=5m`, `symbol=XAUTUSD`, Unix-second `start` and `end`, and a maximum of 2,000 candles per request. This was confirmed from the official Delta API documentation: https://docs.delta.exchange/ (Historical OHLC Candles/Sparklines). No account credentials are required to fetch public candles.

## Planned experiment after data is supplied

1. Reproduce the existing EMA20 candidate exactly as implemented at source commit `0060b38b6cc4982149e0467aa86ce727eaacade1`.
2. Build a separate LONG-confirmation variant requiring a fresh EMA20 reclaim / cross or defined pullback-and-reclaim, plus completed higher-timeframe directional alignment.
3. Preserve the SHORT logic as a separate cohort and report LONG and SHORT metrics independently.
4. Use next-bar execution, stop/target logic, conservative same-candle stop/target resolution, actual contract sizing, maker/taker fee scenario and GST settings, spread, and slippage.
5. Use chronological train/validation/test splits and avoid parameter selection on the final test period.
6. Report trades, win rate, expectancy in R, profit factor, net P&L, max drawdown, average win/loss, LONG/SHORT split, and sensitivity to higher friction.

## Safety disposition

No strategy code was modified, no live service was accessed, and no exchange order was sent. Keep LONG trading disabled in production until the candidate has passed out-of-sample and paper-forward validation.
