"""'20 EMA Dip & Reclaim' strategy for XAUTUSD 5m candles.

Evaluation always happens on the last FULLY CLOSED candle; the forming
candle is never used for signals.
"""
import logging
from dataclasses import dataclass
from enum import Enum
from typing import Optional

import pandas as pd

from candles import CandleData
from config import settings

logger = logging.getLogger(__name__)


class SignalType(Enum):
    """Signal types for trading actions."""
    NONE = "NONE"
    EXIT_LONG = "EXIT_LONG"
    EXIT_SHORT = "EXIT_SHORT"
    ENTER_LONG = "ENTER_LONG"
    ENTER_SHORT = "ENTER_SHORT"


@dataclass
class Signal:
    side: str  # "LONG" | "SHORT"
    entry_price: float
    stop_loss: float
    take_profit: float
    candle_time: pd.Timestamp
    risk: float
    reward: float
    rr: float
    reason: str

    def __str__(self) -> str:
        return (
            f"{self.side} {settings.symbol} @ {self.entry_price:.2f} "
            f"SL {self.stop_loss:.2f} TP {self.take_profit:.2f} "
            f"R:R 1:{self.rr:.2f} [{self.candle_time:%Y-%m-%d %H:%M} UTC] {self.reason}"
        )


@dataclass
class CrossSignal:
    """Signal for EMA9 Candle Cross strategy with explicit action types."""
    action: SignalType
    side: str  # "LONG" | "SHORT"
    entry_price: float
    stop_loss: float
    take_profit: float
    candle_time: pd.Timestamp
    risk: float
    reward: float
    rr: float
    reason: str

    def __str__(self) -> str:
        return (
            f"{self.action.value}: {self.side} {settings.symbol} @ {self.entry_price:.2f} "
            f"SL {self.stop_loss:.2f} TP {self.take_profit:.2f} "
            f"[{self.candle_time:%Y-%m-%d %H:%M} UTC] {self.reason}"
        )


class EmaDipReclaimStrategy:
    """Dip below the 20 EMA followed by a reclaim close, in the direction of the EMA trend."""

    def __init__(
        self,
        dip_lookback: int = 4,
        direction: Optional[str] = None,
        require_engulfing: bool = False,
    ):
        # Bars (excluding the signal bar) in which the EMA must have been pierced
        self.dip_lookback = dip_lookback
        self.direction = self._normalise_direction(direction or settings.trade_direction)
        self.require_engulfing = require_engulfing

    @staticmethod
    def _normalise_direction(value: str) -> str:
        value = value.upper().replace("_ONLY", "")
        if value not in ("LONG", "SHORT", "BOTH"):
            raise ValueError(f"TRADE_DIRECTION must be LONG_ONLY, SHORT_ONLY or BOTH, got {value}")
        return value

    def evaluate(self, data: CandleData) -> Optional[Signal]:
        if len(data.df) < settings.ema_slow + self.dip_lookback + 2:
            logger.debug("Insufficient candles for signal evaluation")
            return None

        if data.anti_chop_flag:
            logger.info(
                "Anti-chop: EMA %s/%s crossed more than %d times in %d bars - skipping",
                settings.ema_fast, settings.ema_slow,
                settings.anti_chop_max_crosses, settings.anti_chop_lookback,
            )
            return None

        df = data.df
        ema_f, ema_s = data.ema_fast, data.ema_slow

        # -1 is the forming candle, so -2 is the last closed candle that we trade on.
        bar = df.iloc[-2]
        prev = df.iloc[-3]
        ef = float(ema_f.iloc[-2])
        ef_prev = float(ema_f.iloc[-3])
        es = float(ema_s.iloc[-2])

        closed = df.iloc[-(1 + self.dip_lookback):-1]
        closed_ema = ema_f.iloc[-(1 + self.dip_lookback):-1]

        if self.direction in ("BOTH", "LONG"):
            signal = self._check_long(bar, prev, ef, ef_prev, es, closed, closed_ema)
            if signal:
                return signal
        if self.direction in ("BOTH", "SHORT"):
            signal = self._check_short(bar, prev, ef, ef_prev, es, closed, closed_ema)
            if signal:
                return signal
        return None

    def _check_long(self, bar, prev, ef, ef_prev, es, closed, closed_ema) -> Optional[Signal]:
        if ef <= es:
            return None
        if bar["close"] <= ef:
            return None
        if bar["close"] <= bar["open"]:
            return None
        if self.require_engulfing and not (bar["close"] > prev["high"] and bar["open"] < prev["close"]):
            return None

        pierced = (bar["low"] < ef) or bool((closed["low"] < closed_ema).any())
        was_below = prev["close"] < ef_prev or bool((closed["close"] < closed_ema).any())
        if not (pierced and was_below):
            return None

        entry = float(bar["close"])
        swing_low = float(min(bar["low"], closed["low"].min()))
        stop_loss = swing_low - settings.sl_buffer_long
        risk = entry - stop_loss
        if risk <= 0:
            return None
        take_profit = entry + risk * settings.rr_ratio
        return Signal(
            side="LONG", entry_price=entry, stop_loss=round(stop_loss, 2),
            take_profit=round(take_profit, 2), candle_time=bar.name,
            risk=risk, reward=take_profit - entry, rr=settings.rr_ratio,
            reason=f"dip to {swing_low:.2f} reclaimed over EMA{settings.ema_fast}",
        )

    def _check_short(self, bar, prev, ef, ef_prev, es, closed, closed_ema) -> Optional[Signal]:
        if ef >= es:
            return None
        if bar["close"] >= ef:
            return None
        if bar["close"] >= bar["open"]:
            return None
        if self.require_engulfing and not (bar["close"] < prev["low"] and bar["open"] > prev["close"]):
            return None

        pierced = (bar["high"] > ef) or bool((closed["high"] > closed_ema).any())
        was_above = prev["close"] > ef_prev or bool((closed["close"] > closed_ema).any())
        if not (pierced and was_above):
            return None

        entry = float(bar["close"])
        swing_high = float(max(bar["high"], closed["high"].max()))
        stop_loss = swing_high + settings.sl_buffer_short
        risk = stop_loss - entry
        if risk <= 0:
            return None
        take_profit = entry - risk * settings.rr_ratio
        return Signal(
            side="SHORT", entry_price=entry, stop_loss=round(stop_loss, 2),
            take_profit=round(take_profit, 2), candle_time=bar.name,
            risk=risk, reward=entry - take_profit, rr=settings.rr_ratio,
            reason=f"rally to {swing_high:.2f} rejected under EMA{settings.ema_fast}",
        )


class Ema9CandleCrossStrategy:
    """EMA9 Candle Cross strategy for XAUTUSD 5m candles.

    Uses 5-minute closed candles crossing the 9 EMA to handle both
    trade entries and exits. Four explicit signal actions are defined:
    EXIT_LONG, EXIT_SHORT, ENTER_LONG, ENTER_SHORT.
    Exit priority comes first, followed by new entries.
    """

    def __init__(self, position: str = "FLAT"):
        self.position = position

    def evaluate(self, data: CandleData, position: str = "FLAT") -> Optional[CrossSignal]:
        if len(data.df) < 3:
            logger.debug("Insufficient candles for EMA9 cross signal evaluation")
            return None

        df = data.df
        ema9 = data.ema9

        bar = df.iloc[-2]
        prev = df.iloc[-3]

        ema9_current = float(ema9.iloc[-2])
        ema9_prev = float(ema9.iloc[-3])

        buffer = settings.min_ema9_cross_buffer

        if position == "LONG":
            signal = self._check_exit_long(bar, prev, ema9_current, ema9_prev, buffer)
            if signal:
                return signal

        if position == "SHORT":
            signal = self._check_exit_short(bar, prev, ema9_current, ema9_prev, buffer)
            if signal:
                return signal

        if position == "FLAT":
            signal = self._check_enter_long(bar, prev, ema9_current, ema9_prev, buffer)
            if signal:
                return signal

            signal = self._check_enter_short(bar, prev, ema9_current, ema9_prev, buffer)
            if signal:
                return signal

        return None

    def _check_exit_long(
        self, bar, prev, ema9_current: float, ema9_prev: float, buffer: float
    ) -> Optional[CrossSignal]:
        if bar["close"] >= bar["open"]:
            return None
        if bar["close"] >= ema9_current - buffer:
            return None
        if prev["close"] >= ema9_prev - buffer:
            return None

        entry = float(bar["close"])
        stop_loss = entry + settings.emergency_sl_usd
        risk = settings.emergency_sl_usd

        return CrossSignal(
            action=SignalType.EXIT_LONG,
            side="LONG",
            entry_price=entry,
            stop_loss=round(stop_loss, 2),
            take_profit=0.0,
            candle_time=bar.name,
            risk=risk,
            reward=0.0,
            rr=0.0,
            reason=f"red candle close {entry:.2f} < EMA9 {ema9_current:.2f} - {buffer:.2f}",
        )

    def _check_exit_short(
        self, bar, prev, ema9_current: float, ema9_prev: float, buffer: float
    ) -> Optional[CrossSignal]:
        if bar["close"] <= bar["open"]:
            return None
        if bar["close"] <= ema9_current + buffer:
            return None
        if prev["close"] <= ema9_prev + buffer:
            return None

        entry = float(bar["close"])
        stop_loss = entry - settings.emergency_sl_usd
        risk = entry - stop_loss

        return CrossSignal(
            action=SignalType.EXIT_SHORT,
            side="SHORT",
            entry_price=entry,
            stop_loss=round(stop_loss, 2),
            take_profit=0.0,
            candle_time=bar.name,
            risk=risk,
            reward=0.0,
            rr=0.0,
            reason=f"green candle close {entry:.2f} > EMA9 {ema9_current:.2f} + {buffer:.2f}, prev close {prev['close']:.2f} also above",
        )

    def _check_enter_long(
        self, bar, prev, ema9_current: float, ema9_prev: float, buffer: float
    ) -> Optional[CrossSignal]:
        if bar["close"] <= ema9_current + buffer:
            return None
        if prev["close"] >= ema9_prev + buffer:
            return None

        entry = float(bar["close"])
        stop_loss = entry - settings.emergency_sl_usd
        risk = entry - stop_loss

        take_profit = entry + 2 * risk
        rr = 2.0

        return CrossSignal(
            action=SignalType.ENTER_LONG,
            side="LONG",
            entry_price=entry,
            stop_loss=round(stop_loss, 2),
            take_profit=round(take_profit, 2),
            candle_time=bar.name,
            risk=risk,
            reward=take_profit - entry,
            rr=rr,
            reason=f"cross up: close {entry:.2f} > EMA9 {ema9_current:.2f} + {buffer:.2f}, prev close {prev['close']:.2f} below",
        )

    def _check_enter_short(
        self, bar, prev, ema9_current: float, ema9_prev: float, buffer: float
    ) -> Optional[CrossSignal]:
        if bar["close"] >= ema9_current - buffer:
            return None
        if prev["close"] <= ema9_prev - buffer:
            return None

        entry = float(bar["close"])
        stop_loss = entry + settings.emergency_sl_usd
        risk = stop_loss - entry

        take_profit = entry - 2 * risk
        rr = 2.0

        return CrossSignal(
            action=SignalType.ENTER_SHORT,
            side="SHORT",
            entry_price=entry,
            stop_loss=round(stop_loss, 2),
            take_profit=round(take_profit, 2),
            candle_time=bar.name,
            risk=risk,
            reward=entry - take_profit,
            rr=rr,
            reason=f"cross down: close {entry:.2f} < EMA9 {ema9_current:.2f} - {buffer:.2f}, prev close {prev['close']:.2f} above",
        )
