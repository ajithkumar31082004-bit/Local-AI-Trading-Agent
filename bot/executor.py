"""Order execution with bracket SL/TP and DRY_RUN/PAPER/LIVE modes."""
import logging
import os
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

from config import settings
from delta_client import create_bracket_order_payload
from strategy import Signal

logger = logging.getLogger(__name__)


@dataclass
class ExecutionResult:
    success: bool
    side: str
    entry_price: float
    stop_loss: float
    take_profit: float
    order_id: Optional[str] = None
    client_order_id: Optional[str] = None
    error: str = ""

    def to_dict(self) -> dict:
        return {
            "success": self.success,
            "side": self.side,
            "entry_price": self.entry_price,
            "stop_loss": self.stop_loss,
            "take_profit": self.take_profit,
            "order_id": self.order_id,
            "client_order_id": self.client_order_id,
            "error": self.error,
        }


class Executor:
    """Handles order entry with DRY_RUN mode for safety."""

    def __init__(self, client, dry_run: Optional[bool] = None):
        from delta_client import DeltaExchangeClient
        self.client: DeltaExchangeClient = client
        self._dry_run = dry_run if dry_run is not None else settings.dry_run
        self._order_counter = 0
        self._emergency_triggered = False

    def _next_client_order_id(self, side: str) -> str:
        t = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
        self._order_counter += 1
        return f"bot-{t}-{side[:1].upper()}-{self._order_counter:03d}"

    def place_bracket(
        self,
        signal: Signal,
        size_lots: int,
        position_id: Optional[int] = None,
    ) -> ExecutionResult:
        side = signal.side.lower()
        sl_side = "buy" if side == "sell" else "sell"

        client_order_id = self._next_client_order_id(side)

        if self._dry_run:
            logger.info(
                "[DRY_RUN] Would place %s bracket: %s @ %.2f SL %.2f TP %.2f (size=%d lots)",
                signal.side, settings.symbol, signal.entry_price,
                signal.stop_loss, signal.take_profit, size_lots,
            )
            return ExecutionResult(
                success=True,
                side=signal.side,
                entry_price=signal.entry_price,
                stop_loss=signal.stop_loss,
                take_profit=signal.take_profit,
                client_order_id=client_order_id,
                error="[DRY_RUN] order not sent",
            )

        logger.info("Placing %s bracket on %s @ %.2f (dry_run=%s)",
                    signal.side, settings.symbol, signal.entry_price, self._dry_run)

        if settings.trading_mode == "PAPER":
            logger.info("PAPER mode: simulating order execution")
            return ExecutionResult(
                success=True,
                side=signal.side,
                entry_price=signal.entry_price,
                stop_loss=signal.stop_loss,
                take_profit=signal.take_profit,
                client_order_id=client_order_id,
                order_id=f"paper-{client_order_id}",
            )

        try:
            payload = create_bracket_order_payload(
                product_id=settings.product_id,
                size=size_lots,
                side=sl_side,
                entry_price=signal.entry_price,
                stop_loss_price=signal.stop_loss,
                take_profit_price=signal.take_profit,
                client_order_id=client_order_id,
                leverage=settings.leverage,
            )

            resp = self.client.place_order(payload)
            resp_result = resp.get("result", {})
            order_id = str(resp_result.get("id", ""))

            logger.info("Order placed: id=%s client_id=%s", order_id, client_order_id)

            return ExecutionResult(
                success=True,
                side=signal.side,
                entry_price=signal.entry_price,
                stop_loss=signal.stop_loss,
                take_profit=signal.take_profit,
                order_id=order_id,
                client_order_id=client_order_id,
            )

        except Exception as exc:
            logger.exception("Order placement failed: %s", exc)
            return ExecutionResult(
                success=False,
                side=signal.side,
                entry_price=signal.entry_price,
                stop_loss=signal.stop_loss,
                take_profit=signal.take_profit,
                error=str(exc),
            )

    def cancel_order(self, order_id: str) -> bool:
        if self._dry_run:
            logger.info("[DRY_RUN] Would cancel order %s", order_id)
            return True
        try:
            self.client.cancel_order(order_id)
            logger.info("Cancelled order %s", order_id)
            return True
        except Exception as exc:
            logger.error("Failed to cancel %s: %s", order_id, exc)
            return False

    def get_position(self) -> Optional[dict]:
        positions = self.client.get_positions()
        for p in positions:
            if p.get("product_id") == settings.product_id:
                return p
        return None

    def close_position(self, side: str, emergency_sl_price: float = None) -> bool:
        pos = self.get_position()
        if not pos:
            logger.info("No position to close")
            return True

        qty = float(pos.get("size", 0))
        current_pnl = float(pos.get("realised_pnl", 0)) or 0.0
        mark_price = float(pos.get("mark_price", 0)) or 0.0

        if qty == 0:
            return True

        opposite = "buy" if side == "sell" else "sell"

        client_order_id = self._next_client_order_id(side)

        if self._dry_run:
            logger.info("[DRY_RUN] Would close position: %s %s @ %.2f", side, settings.symbol, mark_price)
            return True

        if settings.trading_mode == "PAPER":
            logger.info("PAPER mode: simulating position close")
            return True

        try:
            close_price = emergency_sl_price if emergency_sl_price else mark_price
            payload = create_bracket_order_payload(
                product_id=settings.product_id,
                size=int(qty),
                side=opposite,
                entry_price=close_price,
                stop_loss_price=close_price - 0.01 if opposite == "buy" else close_price + 0.01,
                take_profit_price=close_price,
                client_order_id=client_order_id,
            )
            self.client.place_order(payload)
            logger.info("Position closed: side=%s qty=%.4f price=%.2f", side, qty, close_price)
            return True
        except Exception as exc:
            logger.exception("Position close failed: %s", exc)
            return False

    def check_emergency_sl(self) -> bool:
        """Check for emergency stop loss based on per-trade price distance from entry."""
        pos = self.get_position()
        if not pos:
            return False

        qty = float(pos.get("size", 0))
        avg_price = float(pos.get("avg_price", 0))
        mark_price = float(pos.get("mark_price", 0))

        if qty == 0 or avg_price == 0 or mark_price == 0:
            return False

        side = pos.get("side", "").upper()
        price_distance = abs(mark_price - avg_price)

        if price_distance >= settings.emergency_sl_usd:
            logger.warning("Emergency SL triggered: price distance %.2f >= %.2f USD from entry",
                           price_distance, settings.emergency_sl_usd)

            if self._dry_run:
                logger.info("[DRY_RUN] Would trigger emergency SL close")
                return True

            if settings.trading_mode == "PAPER":
                logger.info("PAPER mode: emergency SL close simulated")
                return True

            if settings.trading_mode == "LIVE":
                try:
                    self.close_position(side)
                    self._emergency_triggered = True
                    return True
                except Exception as exc:
                    logger.exception("Emergency SL close failed: %s", exc)

        return False

    def reconcile_order(self, client_order_id: str) -> dict:
        """Check order status by client_order_id via open orders."""
        orders = self.client.get_open_orders()
        for o in orders:
            if o.get("client_order_id") == client_order_id:
                return o
        return {}

    @property
    def dry_run_mode(self) -> bool:
        return self._dry_run


def round_lots(qty: float, lot_size: float = 0.001) -> int:
    """Round quantity to nearest lot size."""
    lots = qty / lot_size
    return max(1, int(round(lots)))