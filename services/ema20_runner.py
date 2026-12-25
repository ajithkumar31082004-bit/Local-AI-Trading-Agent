"""Automated EMA 20 Crossover Execution Runner with Reverse Exit & Dynamic Trailing Stop.

Monitors 5-minute candle closes relative to the 20 EMA:
- Close BELOW EMA 20 -> execute a SHORT trade (closing any open LONG first).
- Close ABOVE EMA 20 -> close any open SHORT and immediately open a BUY (LONG) position.
- Continuously updates a dynamic trailing stop-loss to protect profits and minimize losses.
"""

from dataclasses import dataclass, field
from typing import Optional, List, Callable, Dict, Any, TYPE_CHECKING
import pandas as pd

from config.settings import settings
from database.models import SignalType
from services.indicators import compute_atr
from services.trailing_stop import DynamicTrailingStop, TrailingStopState
from strategies.ema20_crossover import EMA20CrossoverStrategy

if TYPE_CHECKING:
    from market_data.base import BaseMarketDataProvider


@dataclass
class AutoTradeEvent:
    """Represents an automated trade action executed on a 5-minute candle close."""

    timestamp: str
    symbol: str
    action: str  # OPEN_LONG, OPEN_SHORT, CLOSE_LONG, CLOSE_SHORT
    side: str  # LONG or SHORT
    quantity: float
    price: float
    fee: float
    stop_loss: float
    pnl: float = 0.0
    reason: str = ""
    ema_20: Optional[float] = None


@dataclass
class ActivePosition:
    """In-memory state of the currently open position managed by EMA20AutoTrader."""

    symbol: str
    side: str  # "LONG" or "SHORT"
    quantity: float
    entry_price: float
    entry_timestamp: str
    trailing_state: TrailingStopState


class EMA20AutoTrader:
    """Automated 5-minute candle monitor executing EMA 20 crossover reverse-exit trades."""

    def __init__(
        self,
        strategy: Optional[EMA20CrossoverStrategy] = None,
        trailing_stop: Optional[DynamicTrailingStop] = None,
        data_provider: Optional["BaseMarketDataProvider"] = None,
        order_quantity: float = 1.0,
        fee_pct: Optional[float] = None,
        slippage_pct: Optional[float] = None,
        on_event: Optional[Callable[[AutoTradeEvent], None]] = None,
    ):
        self.strategy = strategy or EMA20CrossoverStrategy()
        self.trailing_stop = trailing_stop or DynamicTrailingStop(
            trailing_pct=self.strategy.trailing_stop_pct,
            atr_multiplier=self.strategy.trailing_atr_multiplier,
            use_atr=self.strategy.use_atr_trailing,
            breakeven_trigger_pct=self.strategy.breakeven_trigger_pct,
        )
        self.data_provider = data_provider
        self.order_quantity = order_quantity
        self.fee_pct = fee_pct if fee_pct is not None else settings.transaction_fee_pct
        self.slippage_pct = slippage_pct if slippage_pct is not None else settings.default_slippage_pct
        self.on_event = on_event

        self.positions: Dict[str, ActivePosition] = {}
        self.events: List[AutoTradeEvent] = []
        self.last_processed_timestamp: Dict[str, str] = {}
        self.realized_pnl: float = 0.0
        self.total_fees_paid: float = 0.0

    def _apply_slippage(self, price: float, is_buy_execution: bool) -> float:
        factor = self.slippage_pct / 100.0
        if is_buy_execution:
            return round(price * (1.0 + factor), 4)
        return round(max(0.01, price * (1.0 - factor)), 4)

    def _calc_fee(self, notional: float) -> float:
        return round(notional * (self.fee_pct / 100.0), 4)

    def _emit(self, event: AutoTradeEvent) -> AutoTradeEvent:
        self.events.append(event)
        if self.on_event:
            self.on_event(event)
        return event

    def _open_position(
        self,
        symbol: str,
        side: str,
        raw_price: float,
        timestamp: str,
        atr: Optional[float],
        initial_sl: Optional[float],
        reason: str,
        ema_20: Optional[float],
    ) -> AutoTradeEvent:
        norm_side = "LONG" if side.upper() in ("LONG", "BUY") else "SHORT"
        is_buy = norm_side == "LONG"
        exec_price = self._apply_slippage(raw_price, is_buy_execution=is_buy)
        fee = self._calc_fee(exec_price * self.order_quantity)
        self.total_fees_paid = round(self.total_fees_paid + fee, 4)

        trailing_state = self.trailing_stop.create_state(
            side=norm_side,
            entry_price=exec_price,
            initial_stop_loss=initial_sl,
            current_atr=atr,
        )
        self.positions[symbol] = ActivePosition(
            symbol=symbol,
            side=norm_side,
            quantity=self.order_quantity,
            entry_price=exec_price,
            entry_timestamp=timestamp,
            trailing_state=trailing_state,
        )

        action = "OPEN_LONG" if norm_side == "LONG" else "OPEN_SHORT"
        return self._emit(
            AutoTradeEvent(
                timestamp=timestamp,
                symbol=symbol,
                action=action,
                side=norm_side,
                quantity=self.order_quantity,
                price=exec_price,
                fee=fee,
                stop_loss=trailing_state.stop_loss,
                pnl=0.0,
                reason=reason,
                ema_20=ema_20,
            )
        )

    def _close_position(
        self,
        symbol: str,
        raw_price: float,
        timestamp: str,
        reason: str,
        ema_20: Optional[float],
    ) -> AutoTradeEvent:
        pos = self.positions.pop(symbol)
        # Closing LONG is a sell execution; closing SHORT is a buy-to-cover execution
        exec_price = self._apply_slippage(raw_price, is_buy_execution=(pos.side == "SHORT"))
        fee = self._calc_fee(exec_price * pos.quantity)
        self.total_fees_paid = round(self.total_fees_paid + fee, 4)

        if pos.side == "LONG":
            gross_pnl = (exec_price - pos.entry_price) * pos.quantity
            action = "CLOSE_LONG"
        else:
            gross_pnl = (pos.entry_price - exec_price) * pos.quantity
            action = "CLOSE_SHORT"

        net_pnl = round(gross_pnl - fee, 4)
        self.realized_pnl = round(self.realized_pnl + net_pnl, 4)

        return self._emit(
            AutoTradeEvent(
                timestamp=timestamp,
                symbol=symbol,
                action=action,
                side=pos.side,
                quantity=pos.quantity,
                price=exec_price,
                fee=fee,
                stop_loss=pos.trailing_state.stop_loss,
                pnl=net_pnl,
                reason=reason,
                ema_20=ema_20,
            )
        )

    def process_candle_df(self, df: pd.DataFrame, symbol: str) -> List[AutoTradeEvent]:
        """Evaluate the latest closed 5-minute candle and execute trailing-stop / reverse-exit actions.

        Deduplicates by the latest candle timestamp so repeated polls on the same bar
        do not trigger duplicate trades.
        """
        clean_symbol = symbol.strip().upper()
        if df.empty or len(df) < self.strategy.ema_period + 2:
            return []

        candle_ts = str(df.index[-1])
        if self.last_processed_timestamp.get(clean_symbol) == candle_ts:
            return []
        self.last_processed_timestamp[clean_symbol] = candle_ts

        candle_open = float(df["Open"].iloc[-1])
        candle_high = float(df["High"].iloc[-1])
        candle_low = float(df["Low"].iloc[-1])
        candle_close = float(df["Close"].iloc[-1])

        atr_series = compute_atr(df["High"], df["Low"], df["Close"], self.strategy.atr_period)
        curr_atr_raw = atr_series.iloc[-1]
        curr_atr = float(curr_atr_raw) if pd.notna(curr_atr_raw) and float(curr_atr_raw) > 0 else None

        signal = self.strategy.generate_signal(df, clean_symbol)
        ema_key = f"ema_{self.strategy.ema_period}"
        ema_val = signal.indicators.get(ema_key) if signal.indicators else None

        emitted: List[AutoTradeEvent] = []
        pos = self.positions.get(clean_symbol)

        # 1. Check active dynamic trailing stop-loss first (look-ahead-safe)
        if pos is not None:
            hit, raw_exit = self.trailing_stop.check_hit(
                pos.trailing_state, candle_open, candle_high, candle_low
            )
            if hit:
                ev = self._close_position(
                    symbol=clean_symbol,
                    raw_price=raw_exit,
                    timestamp=candle_ts,
                    reason=f"Dynamic Trailing Stop-Loss Triggered ({pos.trailing_state.stop_loss:.2f})",
                    ema_20=ema_val,
                )
                emitted.append(ev)
                pos = None

        # 2. Reverse exit & directional entry based on candle close vs EMA 20
        if signal.signal == SignalType.BUY:
            if pos is not None and pos.side == "SHORT":
                emitted.append(
                    self._close_position(
                        symbol=clean_symbol,
                        raw_price=candle_close,
                        timestamp=candle_ts,
                        reason=f"Reverse Exit: 5m close ({candle_close:.2f}) above EMA{self.strategy.ema_period}",
                        ema_20=ema_val,
                    )
                )
                pos = None

            if pos is None:
                emitted.append(
                    self._open_position(
                        symbol=clean_symbol,
                        side="LONG",
                        raw_price=candle_close,
                        timestamp=candle_ts,
                        atr=curr_atr,
                        initial_sl=signal.suggested_stop_loss,
                        reason=signal.rationale,
                        ema_20=ema_val,
                    )
                )
            else:
                # Already LONG: ratchet trailing stop using this bar's high/low
                self.trailing_stop.ratchet(pos.trailing_state, candle_high, candle_low, curr_atr)

        elif signal.signal == SignalType.SELL:
            if pos is not None and pos.side == "LONG":
                emitted.append(
                    self._close_position(
                        symbol=clean_symbol,
                        raw_price=candle_close,
                        timestamp=candle_ts,
                        reason=f"Reverse Exit: 5m close ({candle_close:.2f}) below EMA{self.strategy.ema_period}",
                        ema_20=ema_val,
                    )
                )
                pos = None

            if pos is None:
                emitted.append(
                    self._open_position(
                        symbol=clean_symbol,
                        side="SHORT",
                        raw_price=candle_close,
                        timestamp=candle_ts,
                        atr=curr_atr,
                        initial_sl=signal.suggested_stop_loss,
                        reason=signal.rationale,
                        ema_20=ema_val,
                    )
                )
            else:
                # Already SHORT: ratchet trailing stop using this bar's high/low
                self.trailing_stop.ratchet(pos.trailing_state, candle_high, candle_low, curr_atr)

        elif pos is not None:
            # HOLD / NO_SIGNAL while in position: still trail stop
            self.trailing_stop.ratchet(pos.trailing_state, candle_high, candle_low, curr_atr)

        return emitted

    def poll_once(self, symbol: str, period: str = "5d") -> List[AutoTradeEvent]:
        """Fetch latest 5-minute candles from the configured data provider and evaluate."""
        if self.data_provider is None:
            raise ValueError("data_provider must be configured to call poll_once().")

        res = self.data_provider.get_historical_ohlcv(
            symbol=symbol.strip().upper(),
            period=period,
            interval=self.strategy.timeframe,
        )
        if not res.is_valid or res.df is None or res.df.empty:
            return []
        return self.process_candle_df(res.df, symbol)
