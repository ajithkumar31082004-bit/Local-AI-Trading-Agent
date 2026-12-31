# Independent EMA20 Long-Trade Audit — 2026-12-31

## Scope and disposition

- Repository: `ajithkumar31082004-bit/Local-AI-Trading-Agent`
- Candidate source branch: `feature/phase4-1-2-ci-build-dependency-fix`
- Candidate head inspected: `0060b38b6cc4982149e0467aa86ce727eaacade1`
- Main branch head inspected: `1854ac377af5dce9bd282092c9d02a488ad2646f`
- Audit branch: `audit/ema20-loss-review-2026-12-31`
- Audit type: read-only source inspection and repository evidence review.
- No production host, exchange account, credentials, or live order endpoint was accessed.
- No strategy code was changed in this initial audit commit. A strategy change without the production config and matching trade/candle evidence would be speculative.

## Executive findings

### F1 — The candidate branch is materially newer than main (confirmed)

The current `main` ref points to `1854ac3` (2026-12-25), while the latest inspected feature-branch commit is `0060b38` (2026-12-31). The latter adds the opt-in `EMA20_ALLOW_LONG` setting and changes the strategy/executor guards to permit EMA20 LONG trades when enabled.

Therefore, an audit based only on `main` would omit the latest bidirectional-trading change. The audit branch was created from the feature branch head, not from the older main branch.

### F2 — LONG entry permission is an explicit runtime configuration switch (confirmed)

In `config/orb_settings.py`, `ema20_allow_long` is read from `EMA20_ALLOW_LONG` and defaults to false. In `strategy/ema20_crossover.py`, a LONG candidate is created only when that setting is true and the latest evaluated close is above EMA20. `services/delta_live_executor.py` independently rejects EMA20 LONG orders unless the same setting is true.

For the current strategy implementation, enabling LONG also requires `EMA20_DISABLE_EMA_EXIT=true` for the long-entry path to be reachable: with EMA-exit handling enabled, closes above EMA20 are returned as the SHORT exit / no-entry signal before LONG candidate generation. This must be checked against the actual deployed environment file; the file is not present in the repository and its contents were not accessed.

### F3 — The LONG setup is not restricted to a fresh EMA20 crossover (confirmed)

The strategy sets `cand_dir = "LONG"` whenever LONGs are enabled and the current close is above EMA20. It checks positive three-bar EMA20 slope, ATR floor, completed-15m ADX, optional completed-1h volume, extension cap, and optional 5m volume ratio. It calculates an `is_crossover` flag, but does not require that flag to be true before accepting the direction.

Consequently, the code can accept a LONG after price has already remained above EMA20 for multiple bars, provided the other filters pass. This is a plausible late-entry / pullback-exposure mechanism, but it is not proof that it caused any particular losing trade.

### F4 — The higher-timeframe filter measures strength, not bullish direction (confirmed)

The EMA20 strategy's 15m ADX gate rejects weak trend strength but does not itself require 15m or 1h bullish EMA alignment for LONGs. An optional 1h volume ratio is not a directional trend confirmation. A positive 5m EMA20 slope is also not equivalent to a confirmed higher-timeframe bullish trend.

A separate LONG-specific higher-timeframe alignment filter should be evaluated in an isolated candidate, using completed bars only and no look-ahead.

### F5 — Deployment/runtime identity cannot be established from repository files alone (open)

`deploy/delta-ema20-live.service` launches:

```bash
python -u cli.py watch --strategy EMA20_CROSSOVER --candles 1200 --poll-seconds 15
```

and reads `.env.ema20_live` from the server. That environment file is not in the public repository. The CLI has a LIVE path that calls `DeltaLiveExecutor.execute_trade()` when `settings.mode == "LIVE"`. Therefore, the service file is live-capable, but repository inspection cannot prove the current host is running this exact commit, which configuration values are active, or whether the service is currently enabled.

There is also a documentation inconsistency: the CLI module header describes the entry point as alert-only / never placing live orders, while its implementation explicitly has a LIVE execution path. Deployment documentation should be corrected after production identity is confirmed.

### F6 — Current automated evidence is not enough to validate LONG expectancy (confirmed)

The current feature branch includes LONG signal unit tests in `tests/test_ema20_short_only.py`, including permission, extension, and slope cases. Those tests validate specific code paths, not profitability or robustness. The GitHub Actions workflow runs a targeted seven-module regression set and a credential-pattern scan; it is not evidence of a full out-of-sample LONG strategy backtest.

Historical Phase 4.7 reports in the repository are dated November 2026 and document a PAPER-only / hold posture for their then-current candidate. They must not be treated as proof of the December 31 feature branch's live deployment state.

## Risk and strategy observations

1. Keep `EMA20_ALLOW_LONG=false` in production until LONGs have separate out-of-sample and paper-forward evidence. This is a containment recommendation, not a claim that the setting is currently enabled.
2. Do not infer a losing trade's cause from the direction alone. Attribute it to the exact signal timestamp, completed candle, entry fill, stop/target, fees, slippage, and exit reason.
3. Test a LONG-specific setup requiring a fresh reclaim / cross or a controlled pullback-and-reclaim, rather than treating every above-EMA state as a new entry.
4. Compare a completed 15m and 1h directional trend filter (e.g. EMA20/EMA50 alignment and slope) against the current 15m ADX-only gate. Avoid using incomplete higher-timeframe candles.
5. Validate parameter changes with chronological train/validation/test splits, walk-forward testing, realistic fees/spread/slippage, and separate LONG vs SHORT statistics. Report trade count, expectancy, profit factor, maximum drawdown, and confidence intervals; do not optimize only for win rate.
6. Do not increase risk, lot caps, or leverage as a response to losses.

## Execution and safety review

- `cli.py watch` fetches completed 5-minute candles via `fetch_5m_candles`; that function filters out the currently forming candle.
- The live CLI path obtains account equity through `DeltaAccountService`, evaluates the risk budget through `size_position`, and calls `DeltaLiveExecutor` only in LIVE mode.
- The live executor performs preflight checks including instrument/account validation, open-position/order conflict checks, candle idempotency, daily risk checks, position sizing, and available-margin checks.
- These controls reduce execution risk but do not establish strategy profitability or prove that the production host has the expected configuration.
- No API key, API secret, SSH key, or other credential should be shared for this audit.

## Evidence required to identify the actual losing LONG cause

Provide these items with all credentials, account identifiers, and personal details removed:

1. The deployed commit SHA from the host (`git rev-parse HEAD`) and the active service name/status.
2. The non-secret values only from `.env.ema20_live`: `TRADING_MODE`, `LIVE_TRADING_ENABLED`, `LIVE_TRADING_ACKNOWLEDGED`, `EMA20_ALLOW_LONG`, `EMA20_DISABLE_EMA_EXIT`, `EMA20_MIN_15M_ADX`, `EMA20_MIN_ATR_USD`, `EMA20_MAX_EXTENSION_ATR`, `EMA20_MIN_VOLUME_RATIO`, `EMA20_MIN_1H_VOLUME_RATIO`, `EMA20_FIXED_SL_USD`, `RISK_PCT`, `MAX_LIVE_LOTS`, and `ENABLE_MULTI_STAGE_EXITS`.
3. The relevant log lines for each losing LONG, from the signal reason through order submission and final trade reconciliation.
4. The corresponding 5-minute OHLCV candles for at least 30 bars before entry through exit, plus the 15-minute and 1-hour completed candles used by the filters.
5. The exchange fill price, actual quantity, fees, exit reason, and realized P&L for each trade.

Do not send `.env` files or API credentials. A redacted log/config excerpt and candle CSV are sufficient.

## Next implementation plan

After matching the production evidence, implement on this audit branch only:
- a separately testable LONG entry confirmation gate;
- completed-15m / completed-1h directional alignment (if walk-forward results support it);
- explicit signal diagnostics showing which LONG gate passed or rejected;
- tests for late-entry rejection, trend disagreement, incomplete higher-timeframe bars, and no-look-ahead behavior;
- chronological backtest comparison of baseline vs candidate with transaction costs.

No live deployment, branch merge, or exchange execution is authorized by this report.
