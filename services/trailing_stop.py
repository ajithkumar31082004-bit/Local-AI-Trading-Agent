"""Dynamic Trailing Stop-Loss engine for LONG and SHORT positions.

Automatically ratchets stop-loss levels to lock in profits and minimize losses
while allowing winning trades to run. Never loosens an existing stop.
"""

from dataclasses import dataclass
from typing import Optional, Tuple


@dataclass
class TrailingStopState:
    """Tracks active trailing stop state for an open position."""

    side: str  # "LONG" or "SHORT"
    entry_price: float
    stop_loss: float
    highest_price: float
    lowest_price: float
    breakeven_activated: bool = False
    updates_count: int = 0

    @property
    def is_long(self) -> bool:
        return self.side.upper() in ("LONG", "BUY")

    @property
    def is_short(self) -> bool:
        return self.side.upper() in ("SHORT", "SELL")


class DynamicTrailingStop:
    """Stateless + stateful helper for monotonic dynamic trailing stop-loss management.

    Supports both:
    - ATR-based dynamic trailing distance (adapts to volatility automatically)
    - Percentage-based trailing distance (fallback or explicit mode)
    - Optional breakeven lock-in once favorable excursion reaches ``breakeven_trigger_pct``
    """

    def __init__(
        self,
        trailing_pct: float = 1.0,
        atr_multiplier: float = 1.5,
        use_atr: bool = True,
        breakeven_trigger_pct: float = 0.5,
    ):
        if trailing_pct <= 0:
            raise ValueError("trailing_pct must be strictly positive.")
        if atr_multiplier <= 0:
            raise ValueError("atr_multiplier must be strictly positive.")
        if breakeven_trigger_pct < 0:
            raise ValueError("breakeven_trigger_pct cannot be negative.")

        self.trailing_pct = trailing_pct
        self.atr_multiplier = atr_multiplier
        self.use_atr = use_atr
        self.breakeven_trigger_pct = breakeven_trigger_pct

    def _compute_distance(self, reference_price: float, current_atr: Optional[float] = None) -> float:
        """Calculate trailing distance using ATR when enabled/available, else percentage."""
        if self.use_atr and current_atr is not None and current_atr > 0:
            return current_atr * self.atr_multiplier
        return reference_price * (self.trailing_pct / 100.0)

    def create_state(
        self,
        side: str,
        entry_price: float,
        initial_stop_loss: Optional[float] = None,
        current_atr: Optional[float] = None,
    ) -> TrailingStopState:
        """Initialize trailing stop state upon opening a position."""
        norm_side = "LONG" if side.upper() in ("LONG", "BUY") else "SHORT"
        distance = self._compute_distance(entry_price, current_atr)

        if initial_stop_loss is not None and initial_stop_loss > 0:
            sl = initial_stop_loss
        elif norm_side == "LONG":
            sl = max(0.01, round(entry_price - distance, 4))
        else:
            sl = round(entry_price + distance, 4)

        return TrailingStopState(
            side=norm_side,
            entry_price=entry_price,
            stop_loss=sl,
            highest_price=entry_price,
            lowest_price=entry_price,
        )

    def check_hit(
        self,
        state: TrailingStopState,
        candle_open: float,
        candle_high: float,
        candle_low: float,
    ) -> Tuple[bool, float]:
        """Check if the currently active stop-loss was hit during the candle.

        Evaluates strictly against the stop price that was active *entering* the candle
        to prevent look-ahead bias.

        Returns:
            (hit, raw_exit_price) before slippage/fees.
        """
        if state.stop_loss <= 0:
            return False, 0.0

        if state.is_long:
            if candle_low <= state.stop_loss:
                return True, min(candle_open, state.stop_loss)
        else:
            if candle_high >= state.stop_loss:
                return True, max(candle_open, state.stop_loss)

        return False, 0.0

    def ratchet(
        self,
        state: TrailingStopState,
        candle_high: float,
        candle_low: float,
        current_atr: Optional[float] = None,
    ) -> TrailingStopState:
        """Advance the trailing stop monotonically in the favorable direction.

        - LONG: tracks highest_price and only moves stop_loss UP.
        - SHORT: tracks lowest_price and only moves stop_loss DOWN.
        """
        if state.is_long:
            if candle_high > state.highest_price:
                state.highest_price = candle_high

            distance = self._compute_distance(state.highest_price, current_atr)
            candidate_stop = max(0.01, round(state.highest_price - distance, 4))

            # Lock in breakeven once favorable move hits trigger
            if self.breakeven_trigger_pct > 0 and state.entry_price > 0:
                gain_pct = ((state.highest_price - state.entry_price) / state.entry_price) * 100.0
                if gain_pct >= self.breakeven_trigger_pct:
                    candidate_stop = max(candidate_stop, state.entry_price)
                    state.breakeven_activated = True

            if candidate_stop > state.stop_loss:
                state.stop_loss = round(candidate_stop, 4)
                state.updates_count += 1
        else:
            if candle_low < state.lowest_price:
                state.lowest_price = candle_low

            distance = self._compute_distance(state.lowest_price, current_atr)
            candidate_stop = round(state.lowest_price + distance, 4)

            # Lock in breakeven once favorable move hits trigger
            if self.breakeven_trigger_pct > 0 and state.entry_price > 0:
                gain_pct = ((state.entry_price - state.lowest_price) / state.entry_price) * 100.0
                if gain_pct >= self.breakeven_trigger_pct:
                    candidate_stop = min(candidate_stop, state.entry_price)
                    state.breakeven_activated = True

            if candidate_stop < state.stop_loss:
                state.stop_loss = round(candidate_stop, 4)
                state.updates_count += 1

        return state

    def evaluate_and_update(
        self,
        state: TrailingStopState,
        candle_open: float,
        candle_high: float,
        candle_low: float,
        current_atr: Optional[float] = None,
    ) -> Tuple[bool, float, TrailingStopState]:
        """Look-ahead-safe combined step: check active stop first, then ratchet if still open."""
        hit, exit_price = self.check_hit(state, candle_open, candle_high, candle_low)
        if hit:
            return True, exit_price, state
        self.ratchet(state, candle_high, candle_low, current_atr)
        return False, 0.0, state
