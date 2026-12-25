"""EMA 20 Crossover Strategy with reverse exit logic and dynamic trailing stop-loss."""

from typing import Dict, Any, Optional
import pandas as pd

from strategies.base import BaseStrategy
from database.models import StrategySignal, SignalType
from services.indicators import compute_ema, compute_atr


class EMA20CrossoverStrategy(BaseStrategy):
    """Monitors 5-minute candle closes relative to the 20 EMA with reverse exit logic.

    Rules:
    - Candle closes BELOW the 20 EMA -> SELL (close any LONG and immediately open SHORT).
    - Candle closes ABOVE the 20 EMA -> BUY (close any SHORT and immediately open LONG).
    - Uses a dynamic trailing stop-loss (ATR-based or percentage-based) with optional
      breakeven lock-in to minimize losses while letting winning trades run.
    """

    def __init__(
        self,
        ema_period: int = 20,
        timeframe: str = "5m",
        atr_period: int = 14,
        initial_atr_multiplier: float = 2.0,
        trailing_stop_pct: float = 1.0,
        use_atr_trailing: bool = True,
        trailing_atr_multiplier: float = 1.5,
        breakeven_trigger_pct: float = 0.5,
    ):
        if ema_period < 2:
            raise ValueError("ema_period must be at least 2.")
        if trailing_stop_pct <= 0:
            raise ValueError("trailing_stop_pct must be strictly positive.")
        if initial_atr_multiplier <= 0 or trailing_atr_multiplier <= 0:
            raise ValueError("ATR multipliers must be strictly positive.")

        self.ema_period = ema_period
        self.timeframe = timeframe
        self.atr_period = atr_period
        self.initial_atr_multiplier = initial_atr_multiplier
        self.trailing_stop_pct = trailing_stop_pct
        self.use_atr_trailing = use_atr_trailing
        self.trailing_atr_multiplier = trailing_atr_multiplier
        self.breakeven_trigger_pct = breakeven_trigger_pct

    @property
    def name(self) -> str:
        return "EMA 20 Crossover (Reverse & Trail)"

    @property
    def description(self) -> str:
        trail_mode = (
            f"ATR({self.atr_period}) x {self.trailing_atr_multiplier}"
            if self.use_atr_trailing
            else f"{self.trailing_stop_pct}%"
        )
        return (
            f"Monitors {self.timeframe} candle close relative to {self.ema_period}-EMA. "
            f"Closes below EMA{self.ema_period} trigger a SHORT trade; closes above close the SHORT "
            f"and immediately open a BUY position (reverse exit). "
            f"Protected by a dynamic trailing stop-loss ({trail_mode})."
        )

    def get_parameters(self) -> Dict[str, Any]:
        return {
            "ema_period": self.ema_period,
            "timeframe": self.timeframe,
            "atr_period": self.atr_period,
            "initial_atr_multiplier": self.initial_atr_multiplier,
            "trailing_stop_pct": self.trailing_stop_pct,
            "use_atr_trailing": self.use_atr_trailing,
            "trailing_atr_multiplier": self.trailing_atr_multiplier,
            "breakeven_trigger_pct": self.breakeven_trigger_pct,
        }

    def compute_initial_stop(
        self,
        entry_price: float,
        side: str,
        atr: Optional[float] = None,
    ) -> float:
        """Compute initial protective stop-loss for a LONG or SHORT entry."""
        if self.use_atr_trailing and atr is not None and atr > 0:
            distance = atr * self.initial_atr_multiplier
        else:
            distance = entry_price * (self.trailing_stop_pct / 100.0)

        if side.upper() in ("BUY", "LONG"):
            return max(0.01, round(entry_price - distance, 4))
        return round(entry_price + distance, 4)

    def generate_signal(self, df: pd.DataFrame, symbol: str) -> StrategySignal:
        min_required = self.ema_period + 2
        if df.empty or len(df) < min_required:
            return StrategySignal(
                symbol=symbol,
                strategy_name=self.name,
                signal=SignalType.NO_SIGNAL,
                rationale=(
                    f"Insufficient {self.timeframe} candles ({len(df)}) "
                    f"for EMA({self.ema_period}) evaluation (need >= {min_required})."
                ),
            )

        close = df["Close"]
        ema = compute_ema(close, self.ema_period)
        atr = compute_atr(df["High"], df["Low"], close, self.atr_period)

        curr_close = float(close.iloc[-1])
        prev_close = float(close.iloc[-2])
        curr_ema = float(ema.iloc[-1])
        prev_ema = float(ema.iloc[-2])

        if pd.isna(curr_ema) or pd.isna(prev_ema):
            return StrategySignal(
                symbol=symbol,
                strategy_name=self.name,
                signal=SignalType.NO_SIGNAL,
                rationale=f"EMA({self.ema_period}) values are not yet defined.",
            )

        curr_atr_raw = atr.iloc[-1]
        curr_atr = (
            float(curr_atr_raw)
            if pd.notna(curr_atr_raw) and float(curr_atr_raw) > 0
            else curr_close * (self.trailing_stop_pct / 100.0)
        )

        # Bullish: candle closed above EMA 20
        if curr_close > curr_ema:
            is_crossover = prev_close <= prev_ema
            stop_loss = self.compute_initial_stop(curr_close, "LONG", curr_atr)
            indicators = {
                f"ema_{self.ema_period}": curr_ema,
                f"prev_ema_{self.ema_period}": prev_ema,
                "close": curr_close,
                "prev_close": prev_close,
                "atr": curr_atr,
                "distance_from_ema_pct": round(((curr_close - curr_ema) / curr_ema) * 100.0, 4),
                "timeframe": self.timeframe,
                "crossover": is_crossover,
                "reverse_exit": True,
                "trailing_stop_pct": self.trailing_stop_pct,
                "trailing_atr_multiplier": self.trailing_atr_multiplier,
                "use_atr_trailing": self.use_atr_trailing,
                "breakeven_trigger_pct": self.breakeven_trigger_pct,
            }
            if is_crossover:
                rationale = (
                    f"Bullish EMA {self.ema_period} crossover on {self.timeframe} close: "
                    f"close ({curr_close:.2f}) crossed above EMA{self.ema_period} ({curr_ema:.2f}) "
                    f"from {prev_close:.2f} <= {prev_ema:.2f}. "
                    f"Reverse exit: close any SHORT and immediately open BUY with dynamic trailing SL at {stop_loss:.2f}."
                )
                strength = 0.90
            else:
                rationale = (
                    f"{self.timeframe} candle closed above EMA{self.ema_period} "
                    f"({curr_close:.2f} > {curr_ema:.2f}). "
                    f"Maintain BUY / reverse any SHORT with dynamic trailing SL at {stop_loss:.2f}."
                )
                strength = 0.75

            return StrategySignal(
                symbol=symbol,
                strategy_name=self.name,
                signal=SignalType.BUY,
                strength=strength,
                price=curr_close,
                indicators=indicators,
                rationale=rationale,
                invalidation_criteria=(
                    f"Invalidated if {self.timeframe} candle closes below EMA{self.ema_period} "
                    f"({curr_ema:.2f}) or dynamic trailing stop-loss ({stop_loss:.2f}) is hit."
                ),
                suggested_stop_loss=stop_loss,
            )

        # Bearish: candle closed below EMA 20
        elif curr_close < curr_ema:
            is_crossover = prev_close >= prev_ema
            stop_loss = self.compute_initial_stop(curr_close, "SHORT", curr_atr)
            indicators = {
                f"ema_{self.ema_period}": curr_ema,
                f"prev_ema_{self.ema_period}": prev_ema,
                "close": curr_close,
                "prev_close": prev_close,
                "atr": curr_atr,
                "distance_from_ema_pct": round(((curr_close - curr_ema) / curr_ema) * 100.0, 4),
                "timeframe": self.timeframe,
                "crossover": is_crossover,
                "reverse_exit": True,
                "trailing_stop_pct": self.trailing_stop_pct,
                "trailing_atr_multiplier": self.trailing_atr_multiplier,
                "use_atr_trailing": self.use_atr_trailing,
                "breakeven_trigger_pct": self.breakeven_trigger_pct,
            }
            if is_crossover:
                rationale = (
                    f"Bearish EMA {self.ema_period} crossover on {self.timeframe} close: "
                    f"close ({curr_close:.2f}) crossed below EMA{self.ema_period} ({curr_ema:.2f}) "
                    f"from {prev_close:.2f} >= {prev_ema:.2f}. "
                    f"Reverse exit: close any LONG and immediately open SHORT with dynamic trailing SL at {stop_loss:.2f}."
                )
                strength = 0.90
            else:
                rationale = (
                    f"{self.timeframe} candle closed below EMA{self.ema_period} "
                    f"({curr_close:.2f} < {curr_ema:.2f}). "
                    f"Maintain SHORT / reverse any LONG with dynamic trailing SL at {stop_loss:.2f}."
                )
                strength = 0.75

            return StrategySignal(
                symbol=symbol,
                strategy_name=self.name,
                signal=SignalType.SELL,
                strength=strength,
                price=curr_close,
                indicators=indicators,
                rationale=rationale,
                invalidation_criteria=(
                    f"Invalidated if {self.timeframe} candle closes above EMA{self.ema_period} "
                    f"({curr_ema:.2f}) or dynamic trailing stop-loss ({stop_loss:.2f}) is hit."
                ),
                suggested_stop_loss=stop_loss,
            )

        # Exact equality (rare)
        return StrategySignal(
            symbol=symbol,
            strategy_name=self.name,
            signal=SignalType.HOLD,
            strength=0.5,
            price=curr_close,
            indicators={
                f"ema_{self.ema_period}": curr_ema,
                "close": curr_close,
                "atr": curr_atr,
                "timeframe": self.timeframe,
                "crossover": False,
                "reverse_exit": True,
            },
            rationale=f"{self.timeframe} candle closed exactly at EMA{self.ema_period} ({curr_ema:.2f}). Holding.",
            invalidation_criteria="N/A",
        )
