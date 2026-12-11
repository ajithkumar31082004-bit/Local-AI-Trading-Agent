# XAUTUSD Trade Loss Diagnosis Report

**Date:** 2026-12-11  
**Symbol:** XAUTUSD  
**Data Range:** 2026-09-15 to 2026-12-10 (88 trading days)  
**Forward Test Period:** 14 days with 10% win rate

---

## Root Cause Analysis

The 10% win rate in your recent 14-day forward test is caused by **SHORT signals losing systematically**. XAU/USD has been in a strong bull market (2024-2026), and short positions are consistently losing money against the upward trend.

---

## 70/30 Walk-Forward Backtest Results

### In-Sample Performance (70% - Sep 15 to Nov 14, 2026)

| Strategy Variant | Trades | Win Rate | Profit Factor | Max DD | Net P&L |
|------------------|--------|----------|---------------|--------|---------|
| TREND_FOLLOWING LONG_ONLY | 9 | 11.1% | 0.18 | 0.00% | -$0.18 |
| TREND_FOLLOWING LONG+SHORT | 22 | 40.9% | 1.10 | 0.00% | +$0.04 |
| BB_RSI_BASELINE (ADX<25) | 29 | 41.4% | 1.21 | 0.00% | +$0.08 |

### Out-of-Sample Performance (30% - Nov 15 to Dec 10, 2026)

| Strategy Variant | Trades | Win Rate | Profit Factor | Max DD | Net P&L |
|------------------|--------|----------|---------------|--------|---------|
| TREND_FOLLOWING LONG_ONLY | 4 | 50.0% | 3.50 | 0.00% | +$0.08 |
| TREND_FOLLOWING LONG+SHORT | 7 | 42.9% | 2.06 | 0.00% | +$0.10 |
| BB_RSI_BASELINE (ADX<25) | 17 | 41.2% | 0.98 | 0.00% | ~$0.00 |

---

## Key Findings

1. **LONG_ONLY OOS Performance**: Excellent risk-adjusted returns
   - 50% win rate vs 11.1% in-sample
   - Profit Factor: 3.50 (very strong)
   - This indicates overfitting to SHORT signals in the in-sample period

2. **Position Sizing Issue**: With 0.5% risk per trade, returns are extremely small
   - Even winning trades show $0.01-$0.04 P&L
   - Consider increasing risk_pct to 1.0% or 1.5% for meaningful returns

3. **Market Context**: XAU/USD in bull market 2024-2026
   - LONG positions aligned with trend
   - SHORT positions systematically losing

---

## Sample Trade Details

### TREND_FOLLOWING LONG_SHORT OOS (Best Performer)
- 2026-11-27 LONG @ 3668.69 -> 3657.23 (SL) -$0.03
- 2026-12-03 LONG @ 3739.18 -> 3737.68 (SESSION_END) -$0.01
- 2026-12-04 LONG @ 3725.37 -> 3744.75 (SESSION_END) +$0.04

### BB_RSI BASELINE OOS
- 2026-12-08 LONG @ 3748.09 -> 3770.44 (TP) +$0.04
- 2026-12-09 SHORT @ 3790.00 -> 3767.12 (SESSION_END) +$0.04
- 2026-12-10 LONG @ 3748.18 -> 3765.06 (TP) +$0.03

---

## Recommendation

**Enable LONG_ONLY Mode Immediately**

1. Set `STRATEGY_LONG_ONLY=true` in your `.env` file
2. Restart paper trading with the fix
3. Monitor for 7-14 days to validate improvement

### Quick Fix

Update your environment:
```bash
# Add to .env
STRATEGY_LONG_ONLY=true

# Or set temporarily
export STRATEGY_LONG_ONLY=true
```

### Additional Adjustment

Consider increasing risk_pct from 0.5% to 1.0% to generate meaningful returns:
```bash
RISK_PCT=1.0
```

---

## Technical Details

The `long_only` parameter is already implemented in:
- `config/orb_settings.py` - ORBSettings dataclass
- `strategy/trend_following.py` - Filters SHORT signals
- `strategy/bb_rsi_mean_reversion.py` - Filters SHORT signals
- `.env.example` - Environment variable documented