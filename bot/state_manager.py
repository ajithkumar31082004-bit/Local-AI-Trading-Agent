"""Persistent daily trading state: trade count, wins, stop-on-win, daily reset.

State survives process restarts (systemd reloads) by writing to a small JSON file.
The trading day resets at settings.daily_reset_utc_hour UTC (00:00 UTC = 05:30 IST).
"""
import json
import logging
import os
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from config import settings

logger = logging.getLogger(__name__)

STATE_FILE = os.environ.get("STATE_FILE", "state/daily_state.json")


@dataclass
class TradeRecord:
    side: str
    entry_price: float
    stop_loss: float
    take_profit: float
    size_lots: int
    entry_time: str
    exit_time: Optional[str] = None
    exit_price: Optional[float] = None
    result: Optional[str] = None  # "WIN" | "LOSS" | "CLOSED"
    pnl_usd: Optional[float] = None
    order_id: Optional[str] = None
    client_order_id: Optional[str] = None


@dataclass
class DailyState:
    trading_day: str = ""  # YYYY-MM-DD in the reset-timezone day
    trades: list[TradeRecord] = field(default_factory=list)
    halted: bool = False
    halt_reason: str = ""
    last_signal_candle: str = ""  # avoid acting twice on the same closed candle

    @property
    def trade_count(self) -> int:
        return len(self.trades)

    @property
    def wins(self) -> int:
        return sum(1 for t in self.trades if t.result == "WIN")

    @property
    def losses(self) -> int:
        return sum(1 for t in self.trades if t.result == "LOSS")

    @property
    def realized_pnl(self) -> float:
        return sum(t.pnl_usd or 0.0 for t in self.trades)


class StateManager:
    def __init__(self, state_file: str = STATE_FILE):
        self.state_file = state_file
        self.state = DailyState()
        self._load()

    def _current_trading_day(self, now: Optional[datetime] = None) -> str:
        now = now or datetime.now(timezone.utc)
        local = now - timedelta(hours=settings.daily_reset_utc_hour)
        return local.strftime("%Y-%m-%d")

    def _load(self) -> None:
        try:
            with open(self.state_file, encoding="utf-8") as fh:
                raw: dict[str, Any] = json.load(fh)
            trades = [TradeRecord(**t) for t in raw.get("trades", [])]
            self.state = DailyState(
                trading_day=raw.get("trading_day", ""),
                trades=trades,
                halted=bool(raw.get("halted", False)),
                halt_reason=raw.get("halt_reason", ""),
                last_signal_candle=raw.get("last_signal_candle", ""),
            )
            logger.info(
                "Loaded state for %s: %d trades, halted=%s",
                self.state.trading_day, self.state.trade_count, self.state.halted,
            )
        except FileNotFoundError:
            logger.info("No existing state file; starting fresh")
        except (json.JSONDecodeError, TypeError) as exc:
            logger.error("State file %s unreadable (%s); starting fresh", self.state_file, exc)

    def _save(self) -> None:
        os.makedirs(os.path.dirname(self.state_file) or ".", exist_ok=True)
        tmp = f"{self.state_file}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(asdict(self.state), fh, indent=2)
        os.replace(tmp, self.state_file)

    def check_daily_reset(self, now: Optional[datetime] = None) -> bool:
        """Roll the day at the reset boundary. Returns True if a reset happened."""
        today = self._current_trading_day(now)
        if self.state.trading_day == today:
            return False
        if self.state.trading_day:
            logger.info(
                "Daily reset %s -> %s (P&L $%.2f, %dW/%dL)",
                self.state.trading_day, today,
                self.state.realized_pnl, self.state.wins, self.state.losses,
            )
        self.state = DailyState(trading_day=today)
        self._save()
        return True

    def can_trade(self, now: Optional[datetime] = None) -> tuple[bool, str]:
        self.check_daily_reset(now)
        if self.state.halted:
            return False, f"halted today ({self.state.halt_reason})"
        if self.state.trade_count >= settings.max_daily_trades:
            return False, f"daily trade cap reached ({settings.max_daily_trades})"
        if settings.stop_on_win and self.state.wins > 0:
            return False, "stop-on-win already satisfied"
        return True, "ok"

    def already_signalled(self, candle_time: datetime) -> bool:
        return self.state.last_signal_candle == candle_time.astimezone(timezone.utc).isoformat()

    def mark_signal(self, candle_time: datetime) -> None:
        self.state.last_signal_candle = candle_time.astimezone(timezone.utc).isoformat()
        self._save()

    def record_entry(self, trade: TradeRecord) -> None:
        self.state.trades.append(trade)
        self._save()
        logger.info("Trade #%d recorded: %s %s @ %.2f",
                    self.state.trade_count, trade.side, settings.symbol, trade.entry_price)

    def halt_for_day(self, reason: str) -> None:
        self.state.halted = True
        self.state.halt_reason = reason
        self._save()
        logger.warning("Trading halted for the rest of the day: %s", reason)

    def halt_all_positions(self) -> None:
        """Halt all positions for the current trading day."""
        if not self.state.halted:
            self.state.halted = True
            self.state.halt_reason = "session_inactive"
            self._save()
            logger.warning("All positions halted: outside trading session")

    def check_and_update_halt(self) -> None:
        """Check if should halt based on daily caps and stop-on-win."""
        if self.state.halted:
            return
        if self.state.realized_pnl >= settings.max_daily_pnl:
            self.halt_for_day("daily pnl cap reached")
        if settings.stop_on_win and self.state.wins > 0:
            self.halt_for_day("stop-on-win")

    def update_open_trade(self, client_order_id: str, **changes: Any) -> None:
        for trade in reversed(self.state.trades):
            if trade.client_order_id == client_order_id:
                for key, value in changes.items():
                    setattr(trade, key, value)
                self._save()
                return
        logger.warning("Trade %s not found when applying update %s", client_order_id, changes)

    def open_trade(self) -> Optional[TradeRecord]:
        for trade in reversed(self.state.trades):
            if trade.result is None:
                return trade
        return None

    def settle_trade(self, client_order_id: str, result: str, exit_price: float, pnl_usd: float) -> None:
        self.update_open_trade(
            client_order_id, result=result, exit_price=exit_price,
            exit_time=datetime.now(timezone.utc).isoformat(timespec="seconds"),
            pnl_usd=round(pnl_usd, 4),
        )
        logger.info("Trade %s settled %s @ %.2f (P&L $%.4f)", client_order_id, result, exit_price, pnl_usd)
        if result == "WIN" and settings.stop_on_win:
            self.halt_for_day("stop-on-win")

    def summary(self, now: Optional[datetime] = None) -> str:
        self.check_daily_reset(now)
        return (
            f"day={self.state.trading_day} trades={self.state.trade_count}/"
            f"{settings.max_daily_trades} W={self.state.wins} L={self.state.losses} "
            f"realized=${self.state.realized_pnl:.2f} halted={self.state.halted}"
        )
