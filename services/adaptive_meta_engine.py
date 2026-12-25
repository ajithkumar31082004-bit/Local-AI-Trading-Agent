"""Modular Dynamic Strategy Selection & Self-Retraining Meta-Learning Engine.

Provides:
1. Declarative modular StrategyRegistry covering all registered strategies with explicit regime suitability
   and strictly bounded tunable parameter spaces (never relaxing risk/SL/daily-loss guardrails).
2. AdaptiveStrategyMetaLearner combining:
   - Exponentially decayed Bayesian performance weighting from TradeAnalysisJournal closed trade logs
   - Automatic suspension of strategies with persistent negative expectancy (preventing regime bleed)
   - Bounded walk-forward self-retraining (60% train / 40% out-of-sample validation with promotion hysteresis)
3. select_adaptive_signal(): regime-aware dynamic strategy arbitration using learned meta-weights and
   adapted parameters, preserving conflict rejection and deterministic risk invariants.
"""
from __future__ import annotations

from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
import pandas as pd

from config.orb_settings import ORBSettings, settings
from journal.trade_analysis import TradeAnalysisJournal
from regime.market_regime import MarketRegime, RegimeDetectionResult, detect_market_regime
from strategy.arbitrator import ArbitrationResult
from strategy.atr_compression_breakout import evaluate_atr_compression_breakout
from strategy.bb_rsi_mean_reversion import evaluate_bb_rsi
from strategy.htf_swing_breakout import evaluate_htf_swing_breakout
from strategy.liquidity_sweep import evaluate_liquidity_sweep
from strategy.orb_ema_volume import Signal, evaluate_orb
from strategy.trend_following import evaluate_trend_following
from strategy.vwap_ema import evaluate_vwap_ema


@dataclass(frozen=True)
class StrategyModule:
    """Declarative strategy plugin specification for dynamic selection."""

    name: str
    evaluator: Callable[..., Signal]
    allowed_regimes: Tuple[MarketRegime, ...]
    default_prior_weight: float = 1.0
    enabled_by_default: bool = True
    default_suspension_reason: str = ""
    self_regime_gated: bool = False
    tunable_bounds: Dict[str, Tuple[float, float]] = field(default_factory=dict)


DEFAULT_STRATEGY_REGISTRY: Dict[str, StrategyModule] = {
    "HTF_SWING_BREAKOUT": StrategyModule(
        name="HTF_SWING_BREAKOUT",
        evaluator=evaluate_htf_swing_breakout,
        allowed_regimes=(MarketRegime.TRENDING_BULLISH, MarketRegime.VOLATILE_BREAKOUT),
        default_prior_weight=0.0,
        enabled_by_default=False,
        default_suspension_reason="Disabled: no saved backtest edge versus trend-following.",
        self_regime_gated=True,
        tunable_bounds={"min_adx_1h": (18.0, 24.0), "min_vol_ratio": (1.0, 1.4)},
    ),
    "TREND_FOLLOWING": StrategyModule(
        name="TREND_FOLLOWING",
        evaluator=evaluate_trend_following,
        allowed_regimes=(
            MarketRegime.TRENDING_BULLISH,
            MarketRegime.TRENDING_BEARISH,
            MarketRegime.UNCERTAIN,
            MarketRegime.VOLATILE_BREAKOUT,
        ),
        default_prior_weight=1.0,
    ),
    "VWAP_EMA": StrategyModule(
        name="VWAP_EMA",
        evaluator=evaluate_vwap_ema,
        allowed_regimes=(MarketRegime.TRENDING_BULLISH, MarketRegime.TRENDING_BEARISH),
        default_prior_weight=0.0,
        enabled_by_default=False,
        default_suspension_reason="Disabled by default: negative recent expectancy (PF 0.82 live, 18% long WR) pending positive walk-forward validation.",
    ),
    "ORB": StrategyModule(
        name="ORB",
        evaluator=evaluate_orb,
        allowed_regimes=(MarketRegime.VOLATILE_BREAKOUT,),
        default_prior_weight=0.0,
        enabled_by_default=False,
        default_suspension_reason="Disabled: live book was mostly ORB stop-outs (about 25% win rate) and the backtest sample was only 6 trades.",
    ),
    "ATR_COMPRESSION_BREAKOUT": StrategyModule(
        name="ATR_COMPRESSION_BREAKOUT",
        evaluator=evaluate_atr_compression_breakout,
        allowed_regimes=(MarketRegime.VOLATILE_BREAKOUT, MarketRegime.TRENDING_BULLISH, MarketRegime.TRENDING_BEARISH),
        default_prior_weight=0.0,
        enabled_by_default=False,
        default_suspension_reason="Disabled by default: negative historical expectancy (PF 0.89) pending positive walk-forward validation.",
    ),
    "BB_RSI_MEAN_REVERSION": StrategyModule(
        name="BB_RSI_MEAN_REVERSION",
        evaluator=evaluate_bb_rsi,
        allowed_regimes=(MarketRegime.RANGING,),
        default_prior_weight=0.0,
        enabled_by_default=False,
        default_suspension_reason="Disabled by default: negative historical expectancy (PF 0.39) pending positive walk-forward validation.",
    ),
    "LIQUIDITY_SWEEP": StrategyModule(
        name="LIQUIDITY_SWEEP",
        evaluator=evaluate_liquidity_sweep,
        allowed_regimes=(MarketRegime.RANGING,),
        default_prior_weight=0.0,
        enabled_by_default=False,
        default_suspension_reason="Disabled by default: negative historical expectancy (PF 0.69) pending positive walk-forward validation.",
    ),
}


@dataclass
class StrategyPerformanceStats:
    """Learned performance statistics and meta-weight for a single strategy."""

    strategy_name: str
    trades_seen: int = 0
    decayed_win_rate: float = 0.0
    decayed_exp_r: float = 0.0
    bayes_exp_r: float = 0.0
    profit_factor: float = 1.0
    meta_weight: float = 1.0
    suspended: bool = False
    suspension_reason: str = ""
    last_updated_at: Optional[str] = None


@dataclass
class AdaptiveMetaState:
    """Persistent state storing learned strategy weights, adapted thresholds, and retrain history."""

    version: int = 1
    strategy_stats: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    adapted_params: Dict[str, float] = field(
        default_factory=lambda: {
            "min_adx_1h": 20.0,
            "min_vol_ratio": 1.0,
            "min_signal_quality_score": 0.65,
        }
    )
    last_synced_at: Optional[str] = None
    last_retrain_at: Optional[str] = None
    retraining_history: List[Dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _clamp(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, float(value)))


def _resolve_state_path(cfg: ORBSettings, explicit_path: Optional[Path] = None) -> Path:
    if explicit_path is not None:
        return Path(explicit_path)
    env_p = os.getenv("ADAPTIVE_META_STATE_PATH", "").strip()
    if env_p:
        return Path(env_p)
    return Path(cfg.state_path).parent / "adaptive_meta_state.json"


class AdaptiveStrategyMetaLearner:
    """Continuously adapts strategy weights and bounded entry parameters from realized logs and data."""

    HALF_LIFE_TRADES: float = 15.0
    PRIOR_PSEUDOCOUNT: float = 5.0
    SUSPEND_MIN_TRADES: int = 5
    SUSPEND_EXP_R_FLOOR: float = -0.10
    SUSPEND_PF_FLOOR: float = 0.80

    def __init__(
        self,
        cfg: ORBSettings = settings,
        state_path: Optional[Path] = None,
        registry: Optional[Dict[str, StrategyModule]] = None,
    ):
        self.cfg = cfg
        self.state_path = _resolve_state_path(cfg, state_path)
        self.registry = registry or DEFAULT_STRATEGY_REGISTRY
        self.state = self._load_state()

    def _default_state(self) -> AdaptiveMetaState:
        stats = {
            name: asdict(
                StrategyPerformanceStats(
                    strategy_name=name,
                    meta_weight=mod.default_prior_weight if mod.enabled_by_default else 0.0,
                    suspended=not mod.enabled_by_default,
                    suspension_reason=mod.default_suspension_reason if not mod.enabled_by_default else "",
                )
            )
            for name, mod in self.registry.items()
        }
        return AdaptiveMetaState(
            strategy_stats=stats,
            adapted_params={
                "min_adx_1h": 20.0,
                "min_vol_ratio": 1.0,
                "min_signal_quality_score": float(getattr(self.cfg, "min_signal_quality_score", 0.65)),
            },
        )

    def _load_state(self) -> AdaptiveMetaState:
        if self.state_path.exists():
            try:
                raw = json.loads(self.state_path.read_text(encoding="utf-8"))
                base = self._default_state()
                for k, v in (raw.get("strategy_stats") or {}).items():
                    if k in base.strategy_stats and isinstance(v, dict):
                        base.strategy_stats[k].update(v)
                        mod = self.registry.get(k)
                        if mod and (not mod.enabled_by_default) and int(base.strategy_stats[k].get("trades_seen", 0) or 0) == 0:
                            base.strategy_stats[k]["suspended"] = True
                            base.strategy_stats[k]["meta_weight"] = 0.0
                            base.strategy_stats[k]["suspension_reason"] = mod.default_suspension_reason
                for k, v in (raw.get("adapted_params") or {}).items():
                    base.adapted_params[k] = float(v)
                base.last_synced_at = raw.get("last_synced_at")
                base.last_retrain_at = raw.get("last_retrain_at")
                base.retraining_history = list(raw.get("retraining_history") or [])[-20:]
                return base
            except Exception:
                pass
        return self._default_state()

    def save_state(self) -> Path:
        """Persist meta-learner state atomically."""
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state.to_dict(), indent=2), encoding="utf-8")
        tmp.replace(self.state_path)
        return self.state_path

    def get_strategy_weight(self, strategy_name: str) -> float:
        entry = self.state.strategy_stats.get(strategy_name)
        if not entry:
            return 1.0
        if entry.get("suspended", False):
            return 0.0
        return float(entry.get("meta_weight", 1.0))

    def is_suspended(self, strategy_name: str) -> Tuple[bool, str]:
        entry = self.state.strategy_stats.get(strategy_name, {})
        return bool(entry.get("suspended", False)), str(entry.get("suspension_reason", ""))

    def update_from_trades(self, closed_trades: List[Dict[str, Any]], save: bool = True) -> AdaptiveMetaState:
        """Update exponentially decayed strategy performance stats and weights from closed trade history."""
        now_iso = datetime.now(timezone.utc).isoformat()
        by_strategy: Dict[str, List[Dict[str, Any]]] = {name: [] for name in self.registry.keys()}

        start_raw = str(getattr(self.cfg, "adaptive_meta_start_at", "") or "").strip()
        start_dt: Optional[datetime] = None
        if start_raw:
            try:
                start_dt = datetime.fromisoformat(start_raw.replace("Z", "+00:00"))
                if start_dt.tzinfo is None:
                    start_dt = start_dt.replace(tzinfo=timezone.utc)
            except ValueError:
                start_dt = None

        def _after_epoch(trade: Dict[str, Any]) -> bool:
            if start_dt is None:
                return True
            ts_str = str(trade.get("exit_timestamp") or trade.get("entry_timestamp") or "").strip()
            if not ts_str:
                return False
            try:
                dt = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return dt >= start_dt
            except ValueError:
                return ts_str >= start_raw

        # Expect trades sorted oldest -> newest when computing sequential exponential weights
        ordered = sorted(
            [
                t
                for t in closed_trades
                if str(t.get("status", "CLOSED")).upper() == "CLOSED" and _after_epoch(t)
            ],
            key=lambda x: str(x.get("exit_timestamp") or x.get("entry_timestamp") or x.get("id") or ""),
        )
        for t in ordered:
            sname = str(t.get("strategy_name") or "").upper()
            if sname in by_strategy:
                by_strategy[sname].append(t)

        decay_lambda = math.pow(0.5, 1.0 / self.HALF_LIFE_TRADES)
        recent_portfolio_rs: List[float] = []

        for t in ordered[-10:]:
            r_val = t.get("realized_r")
            if r_val is None:
                r_val = t.get("r")
            if r_val is not None:
                recent_portfolio_rs.append(float(r_val))

        for name, mod in self.registry.items():
            strat_trades = by_strategy[name]
            n = len(strat_trades)
            if not mod.enabled_by_default:
                self.state.strategy_stats[name] = asdict(
                    StrategyPerformanceStats(
                        strategy_name=name,
                        trades_seen=n,
                        meta_weight=0.0,
                        suspended=True,
                        suspension_reason=mod.default_suspension_reason or "Disabled: negative historical expectancy.",
                        last_updated_at=now_iso,
                    )
                )
                continue
            if n == 0:
                self.state.strategy_stats[name] = asdict(
                    StrategyPerformanceStats(
                        strategy_name=name,
                        meta_weight=mod.default_prior_weight if mod.enabled_by_default else 0.0,
                        suspended=not mod.enabled_by_default,
                        suspension_reason=mod.default_suspension_reason if not mod.enabled_by_default else "",
                        last_updated_at=now_iso,
                    )
                )
                continue

            weights = [decay_lambda ** (n - 1 - idx) for idx in range(n)]
            r_vals: List[float] = []
            for t in strat_trades:
                rv = t.get("realized_r")
                if rv is None:
                    rv = t.get("r")
                if rv is None:
                    net_pnl = float(t.get("net_pnl_usd") or t.get("pnl_cash") or 0.0)
                    risk_usd = float(t.get("risk_usd") or 0.0)
                    rv = (net_pnl / risk_usd) if risk_usd > 0 else (1.0 if net_pnl > 0 else (-1.0 if net_pnl < 0 else 0.0))
                r_vals.append(float(rv))

            w_sum = sum(weights)
            decayed_exp = sum(w * r for w, r in zip(weights, r_vals)) / max(w_sum, 1e-9)
            decayed_wins = sum(w for w, r in zip(weights, r_vals) if r > 0) / max(w_sum, 1e-9)
            pos_w_sum = sum(w * r for w, r in zip(weights, r_vals) if r > 0)
            neg_w_sum = abs(sum(w * r for w, r in zip(weights, r_vals) if r < 0))
            pf = (pos_w_sum / neg_w_sum) if neg_w_sum > 1e-9 else (3.0 if pos_w_sum > 0 else 1.0)

            # Bayesian shrinkage toward neutral prior so 1-2 outlier trades never overfit weights
            bayes_exp = (decayed_exp * n) / (n + self.PRIOR_PSEUDOCOUNT)

            suspended = False
            reason = ""
            if n >= self.SUSPEND_MIN_TRADES and (bayes_exp < self.SUSPEND_EXP_R_FLOOR or pf < self.SUSPEND_PF_FLOOR):
                suspended = True
                reason = f"Auto-suspended: {n} trades, BayesExp={bayes_exp:+.3f}R, PF={pf:.2f}"
                meta_weight = 0.0
            else:
                # Avoid double-penalizing small early samples (<5 trades) into an unintended quality lockout
                weight_floor = 0.92 if n < self.SUSPEND_MIN_TRADES else 0.40
                meta_weight = _clamp(mod.default_prior_weight + bayes_exp, weight_floor, 1.50)

            self.state.strategy_stats[name] = asdict(
                StrategyPerformanceStats(
                    strategy_name=name,
                    trades_seen=n,
                    decayed_win_rate=round(decayed_wins * 100.0, 2),
                    decayed_exp_r=round(decayed_exp, 4),
                    bayes_exp_r=round(bayes_exp, 4),
                    profit_factor=round(pf, 3),
                    meta_weight=round(meta_weight, 3),
                    suspended=suspended,
                    suspension_reason=reason,
                    last_updated_at=now_iso,
                )
            )

        # Adaptive drawdown protection: raise signal quality floor during negative streaks
        base_q = float(getattr(self.cfg, "min_signal_quality_score", 0.65))
        if len(recent_portfolio_rs) >= 3 and sum(recent_portfolio_rs[-3:]) <= -2.0:
            self.state.adapted_params["min_signal_quality_score"] = round(_clamp(base_q + 0.08, 0.60, 0.85), 2)
        else:
            self.state.adapted_params["min_signal_quality_score"] = round(_clamp(base_q, 0.60, 0.80), 2)

        self.state.last_synced_at = now_iso
        if save:
            self.save_state()
        return self.state

    def sync_from_journal(self, journal: Optional[TradeAnalysisJournal] = None, limit: int = 200) -> AdaptiveMetaState:
        """Reload historical closed trades from TradeAnalysisJournal and update learned state."""
        tj = journal or TradeAnalysisJournal(path=self.cfg.journal_path)
        trades = tj.recent_trades(limit=limit)
        return self.update_from_trades(trades, save=True)

    def self_retrain(
        self,
        frame: pd.DataFrame,
        *,
        train_ratio: float = 0.60,
        candidates: Optional[List[Dict[str, float]]] = None,
    ) -> Dict[str, Any]:
        """Run bounded walk-forward retraining over trailing historical candles without risking live guards.

        Promotes new bounded HTF_SWING_BREAKOUT parameters only if BOTH train and validation slices
        meet minimum profitability and improve over the current active parameters.
        """
        now_iso = datetime.now(timezone.utc).isoformat()
        if frame is None or len(frame) < 900:
            report = {
                "status": "SKIPPED_INSUFFICIENT_DATA",
                "bars": 0 if frame is None else len(frame),
                "promoted": False,
                "active_params": dict(self.state.adapted_params),
                "timestamp": now_iso,
            }
            return report

        from backtest.orb_backtest import run_backtest

        candidate_grid = candidates or [
            {"min_adx_1h": 20.0, "min_vol_ratio": 1.0},
            {"min_adx_1h": 20.0, "min_vol_ratio": 1.2},
            {"min_adx_1h": 22.0, "min_vol_ratio": 1.0},
            {"min_adx_1h": 18.0, "min_vol_ratio": 1.2},
        ]

        # Enforce declarative bounds strictly
        bounds = self.registry["HTF_SWING_BREAKOUT"].tunable_bounds
        sanitized_grid: List[Dict[str, float]] = []
        for cand in candidate_grid:
            adx_val = _clamp(cand.get("min_adx_1h", 20.0), *bounds["min_adx_1h"])
            vol_val = _clamp(cand.get("min_vol_ratio", 1.0), *bounds["min_vol_ratio"])
            entry_c = {"min_adx_1h": round(adx_val, 2), "min_vol_ratio": round(vol_val, 2)}
            if entry_c not in sanitized_grid:
                sanitized_grid.append(entry_c)

        bt_cfg = ORBSettings(
            mode="PAPER",
            strategy_type="HTF_SWING_BREAKOUT",
            timezone=self.cfg.timezone,
            session_start="00:00",
            session_end="23:59",
            last_entry_time="23:59",
            no_entry_minutes_after_open=0,
            risk_pct=self.cfg.risk_pct,
            max_trades_per_day=self.cfg.max_trades_per_day,
            close_at_eod=False,
            enable_multi_stage_exits=False,
        )

        split_idx = int(len(frame) * _clamp(train_ratio, 0.50, 0.75))
        train_df = frame.iloc[:split_idx]
        # Include 650-bar warmup context before validation split so 1h indicators converge cleanly
        val_warmup = max(0, split_idx - 650)
        val_df_full = frame.iloc[val_warmup:]
        val_cutoff_ts = frame.index[split_idx]

        def _eval_candidate(cand_params: Dict[str, float]) -> Dict[str, Any]:
            def _fn(sub_f, c):
                return evaluate_htf_swing_breakout(
                    sub_f,
                    c,
                    allow_short=False,
                    min_adx_1h=cand_params["min_adx_1h"],
                    min_vol_ratio=cand_params["min_vol_ratio"],
                )

            tr_res = run_backtest(train_df, initial_equity=10000.0, cfg=bt_cfg, chart_output_path=None, strategy_fn=_fn)
            val_res = run_backtest(val_df_full, initial_equity=10000.0, cfg=bt_cfg, chart_output_path=None, strategy_fn=_fn)
            val_trades = [t for t in val_res.trade_log if pd.Timestamp(t["entry_time"]) >= pd.Timestamp(val_cutoff_ts)]
            val_wins = sum(1 for t in val_trades if t["pnl_cash"] > 0)
            val_gw = sum(t["pnl_cash"] for t in val_trades if t["pnl_cash"] > 0)
            val_gl = abs(sum(t["pnl_cash"] for t in val_trades if t["pnl_cash"] <= 0))
            val_pf = (val_gw / val_gl) if val_gl > 1e-9 else (3.0 if val_gw > 0 else 0.0)
            val_exp = (sum(t["r"] for t in val_trades) / len(val_trades)) if val_trades else 0.0
            return {
                "params": cand_params,
                "train_trades": tr_res.trades,
                "train_pf": tr_res.profit_factor,
                "train_exp_r": tr_res.average_r,
                "val_trades": len(val_trades),
                "val_win_rate": round(val_wins / len(val_trades) * 100.0, 1) if val_trades else 0.0,
                "val_pf": round(val_pf, 3),
                "val_exp_r": round(val_exp, 4),
            }

        results = [_eval_candidate(c) for c in sanitized_grid]
        cur_adx = round(float(self.state.adapted_params.get("min_adx_1h", 20.0)), 2)
        cur_vol = round(float(self.state.adapted_params.get("min_vol_ratio", 1.0)), 2)
        cur_entry = next((r for r in results if r["params"] == {"min_adx_1h": cur_adx, "min_vol_ratio": cur_vol}), results[0])

        eligible = [
            r for r in results
            if r["train_trades"] >= 3 and r["train_pf"] >= 1.15 and r["val_trades"] >= 2 and r["val_pf"] >= 1.25 and r["val_exp_r"] > 0.0
        ]
        promoted = False
        best = cur_entry
        if eligible:
            eligible.sort(key=lambda r: (r["val_exp_r"], r["val_pf"], r["train_exp_r"]), reverse=True)
            top = eligible[0]
            # Promote only if out-of-sample expectancy clearly improves beyond hysteresis margin
            if top["val_exp_r"] >= cur_entry["val_exp_r"] + 0.03 and top["val_pf"] >= cur_entry["val_pf"] + 0.05:
                self.state.adapted_params["min_adx_1h"] = top["params"]["min_adx_1h"]
                self.state.adapted_params["min_vol_ratio"] = top["params"]["min_vol_ratio"]
                promoted = True
                best = top

        report = {
            "status": "PROMOTED" if promoted else "BASELINE_RETAINED",
            "promoted": promoted,
            "bars": len(frame),
            "chosen_params": best["params"],
            "active_params": dict(self.state.adapted_params),
            "candidates_evaluated": results,
            "timestamp": now_iso,
        }
        self.state.last_retrain_at = now_iso
        self.state.retraining_history.append(
            {
                "timestamp": now_iso,
                "status": report["status"],
                "promoted": promoted,
                "chosen_params": best["params"],
                "val_pf": best["val_pf"],
                "val_exp_r": best["val_exp_r"],
            }
        )
        self.state.retraining_history = self.state.retraining_history[-20:]
        self.save_state()
        return report


def select_adaptive_signal(
    frame: pd.DataFrame,
    cfg: ORBSettings = settings,
    meta_learner: Optional[AdaptiveStrategyMetaLearner] = None,
) -> ArbitrationResult:
    """Select the optimal signal dynamically using MarketRegime + learned meta-weights + adapted bounds."""
    learner = meta_learner or AdaptiveStrategyMetaLearner(cfg=cfg)
    regime_res = detect_market_regime(frame, cfg)
    regime_val = getattr(regime_res.regime, "value", str(regime_res.regime))
    ts_str = str(frame.index[-1]) if frame is not None and not frame.empty else None

    def _dummy_signal(name: str, reason: str, code: str) -> Signal:
        return Signal(
            direction="NO TRADE",
            entry=None,
            sl=None,
            tp=None,
            r_multiple=0.0,
            reason=reason,
            checklist={},
            timestamp=ts_str,
            diagnostic_code=code,
            strategy_name=name,
            quality_score=0.0,
        )

    is_warming_up = (
        "WARMING_UP" in regime_res.rationale
        or regime_res.metrics.get("readiness", {}).get("state") == "WARMING_UP"
        or "Insufficient" in regime_res.rationale
    )
    if regime_val == "SHOCK_CRASH" or is_warming_up:
        code = "SHOCK_CRASH_BLOCKED" if regime_val == "SHOCK_CRASH" else "REGIME_UNCERTAIN"
        msg = f"NO TRADE: adaptive selector paused under regime {regime_val} ({regime_res.rationale})."
        raw_signals = {name: _dummy_signal(name, msg, code) for name in learner.registry.keys()}
        return ArbitrationResult(
            winning_signal=_dummy_signal("ADAPTIVE_META", msg, code),
            all_signals=raw_signals,
            regime_result=regime_res,
            eligible_signals=[],
            rejected_strategies=[(n, code) for n in learner.registry.keys()],
            decision=code,
        )

    low_conf_uncertain = regime_val in {"UNCERTAIN", "UNKNOWN"} or regime_res.confidence < 0.60

    raw_signals: Dict[str, Signal] = {}
    rejected: List[Tuple[str, str]] = []
    eligible: List[Signal] = []

    adapted_adx = float(learner.state.adapted_params.get("min_adx_1h", 20.0))
    adapted_vol = float(learner.state.adapted_params.get("min_vol_ratio", 1.0))
    min_quality = float(
        learner.state.adapted_params.get(
            "min_signal_quality_score",
            getattr(cfg, "min_signal_quality_score", 0.65),
        )
    )

    for name, mod in learner.registry.items():
        if mod.self_regime_gated:
            # Self-gated HTF modules enforce their own 1h trend + ADX filter; only block on TRENDING_BEARISH / SHOCK_CRASH
            if regime_res.regime == MarketRegime.TRENDING_BEARISH:
                raw_signals[name] = _dummy_signal(name, "NO TRADE: disallowed in TRENDING_BEARISH.", "DISALLOWED_IN_TRENDING_BEARISH")
                rejected.append((name, "DISALLOWED_IN_TRENDING_BEARISH"))
                continue
        else:
            allows_uncertain = MarketRegime.UNCERTAIN in mod.allowed_regimes
            if regime_res.regime not in mod.allowed_regimes:
                code = "REGIME_UNCERTAIN" if low_conf_uncertain else f"DISALLOWED_IN_{regime_val}"
                raw_signals[name] = _dummy_signal(name, f"NO TRADE: disallowed in {regime_val}.", code)
                rejected.append((name, code))
                continue
            if low_conf_uncertain and not allows_uncertain:
                raw_signals[name] = _dummy_signal(name, f"NO TRADE: disallowed in {regime_val}.", "REGIME_UNCERTAIN")
                rejected.append((name, "REGIME_UNCERTAIN"))
                continue

        suspended, susp_reason = learner.is_suspended(name)
        if suspended:
            raw_signals[name] = _dummy_signal(name, f"NO TRADE: {susp_reason}", "META_SUSPENDED_NEGATIVE_EDGE")
            rejected.append((name, "META_SUSPENDED_NEGATIVE_EDGE"))
            continue

        if name == "HTF_SWING_BREAKOUT":
            sig = mod.evaluator(
                frame,
                cfg,
                allow_short=False,
                min_adx_1h=adapted_adx,
                min_vol_ratio=adapted_vol,
            )
        else:
            sig = mod.evaluator(frame, cfg)

        if not sig.strategy_name:
            sig.strategy_name = name
        raw_signals[name] = sig

        if sig.direction not in {"LONG", "SHORT"}:
            rejected.append((name, sig.diagnostic_code or "NO_SIGNAL"))
            continue

        if regime_res.regime == MarketRegime.TRENDING_BULLISH and sig.direction != "LONG":
            rejected.append((name, "COUNTER_TREND_SHORT_FORBIDDEN"))
            continue
        if regime_res.regime == MarketRegime.TRENDING_BEARISH and sig.direction != "SHORT":
            rejected.append((name, "COUNTER_TREND_LONG_FORBIDDEN"))
            continue

        weight = learner.get_strategy_weight(name)
        weighted_q = round(min(1.0, sig.quality_score * weight), 4)
        reasons = dict(sig.checklist_reasons or {})
        reasons["meta_regime"] = f"{regime_val} ({regime_res.confidence:.2f})"
        reasons["meta_weight"] = f"{weight:.3f} (raw_q={sig.quality_score:.2f}, adj_q={weighted_q:.2f})"
        reasons["meta_adapted_params"] = json.dumps(learner.state.adapted_params)
        sig.checklist_reasons = reasons

        if weighted_q < min_quality:
            rejected.append((name, "META_QUALITY_BELOW_THRESHOLD"))
            continue

        eligible.append(sig)

    has_long = any(s.direction == "LONG" for s in eligible)
    has_short = any(s.direction == "SHORT" for s in eligible)
    if has_long and has_short:
        msg = "NO TRADE: conflicting directional signals across active strategies; adaptive selector rejected entry."
        return ArbitrationResult(
            winning_signal=_dummy_signal("ADAPTIVE_META", msg, "CONFLICTING_SIGNALS"),
            all_signals=raw_signals,
            regime_result=regime_res,
            eligible_signals=eligible,
            rejected_strategies=[(s.strategy_name or "UNKNOWN", "CONFLICT_REJECTED") for s in eligible],
            decision="CONFLICT_REJECTED",
        )

    if not eligible:
        msg = f"NO TRADE: no strategy cleared regime={regime_val}, meta weights, and quality>={min_quality:.2f}."
        return ArbitrationResult(
            winning_signal=_dummy_signal("ADAPTIVE_META", msg, "NO_ELIGIBLE_ADAPTIVE_SIGNAL"),
            all_signals=raw_signals,
            regime_result=regime_res,
            eligible_signals=[],
            rejected_strategies=rejected,
            decision="NO_ELIGIBLE_SIGNAL",
        )

    eligible.sort(
        key=lambda s: (
            min(1.0, s.quality_score * learner.get_strategy_weight(s.strategy_name or "")),
            s.r_multiple,
        ),
        reverse=True,
    )
    winner = eligible[0]
    return ArbitrationResult(
        winning_signal=winner,
        all_signals=raw_signals,
        regime_result=regime_res,
        eligible_signals=eligible,
        rejected_strategies=rejected,
        decision="ADAPTIVE_TRADE_SELECTED",
    )


def evaluate_adaptive_portfolio(frame: pd.DataFrame, cfg: ORBSettings = settings) -> Signal:
    """Drop-in Signal evaluator for backtesting and CLI integration."""
    return select_adaptive_signal(frame, cfg).winning_signal
