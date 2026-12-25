#!/usr/bin/env python3
"""Main bot loop for XAUTUSD 5-min trading on Delta Exchange India."""
import asyncio
import logging
import os
import signal
import sys
import time
from datetime import datetime, timezone, timedelta
from typing import Optional

from config import settings
from candles import CandleData, CandleFetcher
from delta_client import DeltaExchangeClient
from executor import Executor, round_lots
from state_manager import StateManager
from strategy import EmaDipReclaimStrategy, Ema9CandleCrossStrategy, Signal, CrossSignal, SignalType

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(name)s %(levelname)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger(__name__)


class TradingBot:
    """24/7 trading bot for XAUTUSD on 5-min timeframe."""

    def __init__(self):
        self.client = DeltaExchangeClient(
            api_key=settings.delta_api_key,
            api_secret=settings.delta_api_secret,
            base_url=settings.delta_base_url,
        )
        self.fetcher = CandleFetcher(self.client)
        self.strategy = self._create_strategy()
        self.executor = Executor(self.client, dry_run=settings.dry_run)
        self.state = StateManager(settings.state_file)
        self.last_processed_ts: Optional[float] = None
        self._running = True
        self._last_entry_ts: Optional[float] = None
        self._session_start_utc = datetime(1970, 1, 1, tzinfo=timezone.utc)
        self._session_end_utc = datetime(1970, 1, 1, tzinfo=timezone.utc)

    def _create_strategy(self):
        """Create strategy instance based on configured strategy type."""
        if settings.strategy_type == "EMA9_CANDLE_CROSS":
            return Ema9CandleCrossStrategy()
        return EmaDipReclaimStrategy()

    def _is_session_active(self) -> bool:
        """Check if current time is within trading session (09:00-23:30 IST)."""
        now = datetime.now(timezone.utc)
        now_ist = now.astimezone(timezone(timedelta(hours=5, minutes=30)))
        istd = now_ist.strftime("%Y-%m-%d")

        session_start = datetime.strptime(f"{istd} 09:00", "%Y-%m-%d %H:%M").replace(tzinfo=timezone(timedelta(hours=5, minutes=30)))
        session_end = datetime.strptime(f"{istd} 23:30", "%Y-%m-%d %H:%M").replace(tzinfo=timezone(timedelta(hours=5, minutes=30)))

        start_utc = session_start.astimezone(timezone.utc)
        end_utc = session_end.astimezone(timezone.utc)

        if time.time() >= start_utc.timestamp() and now < end_utc:
            if start_utc != self._session_start_utc or end_utc != self._session_end_utc:
                logger.info("Trading session active: %s IST", istd)
            self._session_start_utc = start_utc
            self._session_end_utc = end_utc
            return True

        if self._session_start_utc != start_utc or self._session_end_utc != end_utc:
            logger.info("Trading session inactive (outside 09:00-23:30 IST)")
            self.state.halt_all_positions()
        self._session_start_utc = start_utc
        self._session_end_utc = end_utc
        return False

    def _is_recovery_window_elapsed(self) -> bool:
        """Check if first 45 minutes of session have passed."""
        now = datetime.now(timezone.utc)
        now_ist = now.astimezone(timezone(timedelta(hours=5, minutes=30)))

        session_start_ist = datetime.strptime(now_ist.strftime("%Y-%m-%d"), "%Y-%m-%d")\
            .replace(hour=9, minute=0, second=0, microsecond=0)\
            .replace(tzinfo=timezone(timedelta(hours=5, minutes=30)))

        if now < session_start_ist + timedelta(minutes=45):
            remaining = (session_start_ist + timedelta(minutes=45) - now).seconds // 60
            logger.info("Recovery window: %d min remaining", remaining)
            return False
        return True

    def _is_within_last_entry_window(self) -> bool:
        """Check if we're before the 22:00 IST last entry cutoff."""
        now = datetime.now(timezone.utc)
        now_ist = now.astimezone(timezone(timedelta(hours=5, minutes=30)))

        last_entry_cutoff = now_ist.replace(hour=22, minute=0, second=0, microsecond=0)

        if now_ist >= last_entry_cutoff:
            logger.info("Last entry cutoff (22:00 IST) reached")
            return False
        return True

    def _calculate_lot_size(self, entry_price: float, sl_price: float) -> int:
        """Calculate position size based on risk configuration."""
        stop_distance = abs(entry_price - sl_price)
        if stop_distance == 0:
            return round_lots(settings.default_lot_size)

        risk_per_trade = stop_distance * settings.risk_pct_per_trade

        account_balance = settings.account_balance or 10000

        max_risk_usd = account_balance * settings.risk_pct_per_trade

        if risk_per_trade > max_risk_usd:
            size = int(max_risk_usd / stop_distance)
        else:
            size = settings.default_lot_size

        return max(1, round_lots(float(size)))

    def _generate_client_order_id(self, side: str) -> str:
        t = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
        ts = time.time()
        return f"bot-{t}-{side[:1].upper()}-{int(ts % 1000000):06d}"

    def _place_bracket_order(self, signal: Signal) -> bool:
        """Place bracket order via API."""
        if not self._is_within_last_entry_window():
            logger.info("Skipping order - past 22:00 IST cutoff")
            return False

        size = self._calculate_lot_size(signal.entry_price, signal.stop_loss)

        logger.info("Placing %s order: size=%d lots entry=%.2f SL=%.2f TP=%.2f reason=%s",
                    signal.side, size, signal.entry_price, signal.stop_loss,
                    signal.take_profit, signal.reason)

        sl_side = "buy" if signal.side == "sell" else "sell"

        if settings.trading_mode == "PAPER":
            logger.info("PAPER mode: order simulated")
            self.state.record_entry(signal.side, size, signal.entry_price, signal.stop_loss, signal.take_profit)
            self._last_entry_ts = time.time()
            return True

        if settings.trading_mode == "LIVE":
            client_order_id = self._generate_client_order_id(signal.side)

            payload = {
                "product_id": settings.product_id,
                "size": size,
                "side": sl_side,
                "order_type": "limit",
                "price": signal.entry_price,
                "client_order_id": client_order_id,
                "leverage": settings.leverage,
                "stop_loss": signal.stop_loss,
                "stop_loss_side": sl_side,
                "take_profit": signal.take_profit,
                "take_profit_side": sl_side,
            }

            try:
                resp = self.client._post("/v2/orders/bracket", payload)
                order_id = resp.get("result", {}).get("id")
                logger.info("Order placed: id=%s client_id=%s", order_id, client_order_id)
                self.state.record_entry(signal.side, size, signal.entry_price, signal.stop_loss, signal.take_profit)
                self._last_entry_ts = time.time()
                self.state.check_and_update_halt()
                return True
            except Exception as exc:
                logger.exception("Order placement failed: %s", exc)
                return False

        logger.warning("Unknown trading mode: %s", settings.trading_mode)
        return False

    def _process_candle(self, data: CandleData) -> None:
        """Process a closed candle for signals."""
        if len(data.df) < 13:
            logger.warning("Insufficient data: %d bars", len(data.df))
            return

        position = self.executor.get_position()
        current_position = "FLAT"
        if position:
            pos_size = float(position.get("size", 0))
            pos_side = position.get("side", "").upper()
            if pos_size != 0 and pos_side:
                current_position = "LONG" if pos_side == "buy" else "SHORT"

        if isinstance(self.strategy, Ema9CandleCrossStrategy):
            signal = self.strategy.evaluate(data, position=current_position)
        else:
            signal = self.strategy.evaluate(data)

        if signal is None:
            logger.debug("No signal from strategy")
            return

        logger.info("Signal generated: %s entry=%.2f reason=%s", signal.action.value if hasattr(signal, 'action') else signal.side, signal.entry_price, signal.reason)

        if settings.trade_direction == "SHORT_ONLY" and signal.side == "LONG":
            logger.info("LONG signal ignored (SHORT_ONLY mode)")
            return

        if settings.trade_direction == "LONG_ONLY" and signal.side == "SHORT":
            logger.info("SHORT signal ignored (LONG_ONLY mode)")
            return

        if hasattr(signal, 'action'):
            if signal.action == SignalType.EXIT_LONG:
                self._handle_exit(signal, "LONG")
                return
            if signal.action == SignalType.EXIT_SHORT:
                self._handle_exit(signal, "SHORT")
                return
            if signal.action in (SignalType.ENTER_LONG, SignalType.ENTER_SHORT):
                if self._handle_position_checks(signal):
                    self._place_bracket_order(signal)
                return

        if self._handle_position_checks(signal):
            self._place_bracket_order(signal)

    def _handle_exit(self, signal: CrossSignal, side: str) -> None:
        """Handle exit signal by closing position immediately."""
        logger.info("Exit signal: %s closing position @ %.2f (reason=%s)",
                    side, signal.entry_price, signal.reason)

        if self.executor.dry_run_mode:
            logger.info("PAPER/DRY_RUN mode: exit simulated")
            self._record_exit(side, signal.entry_price)
            return

        if settings.trading_mode == "PAPER":
            logger.info("PAPER mode: exit simulated")
            self._record_exit(side, signal.entry_price)
            return

        if settings.trading_mode == "LIVE":
            try:
                if not self.executor.close_position(side):
                    logger.error("Failed to close position for exit signal")
                    return
                self._record_exit(side, signal.entry_price)
                self.state.check_and_update_halt()
            except Exception as exc:
                logger.exception("Exit handling failed: %s", exc)
            return

        logger.warning("Unknown trading mode: %s", settings.trading_mode)

    def _record_exit(self, side: str, exit_price: float) -> None:
        """Record the exit in state manager for PnL tracking."""
        position = self.executor.get_position()
        if position:
            qty = float(position.get("size", 0))
            entry_price = float(position.get("avg_price", exit_price))
            pnl_usd = 0.0
            if side == "LONG":
                pnl_usd = (exit_price - entry_price) * qty * settings.leverage
            else:
                pnl_usd = (entry_price - exit_price) * qty * settings.leverage

            trade = self.state.open_trade()
            if trade:
                self.state.settle_trade(
                    trade.client_order_id,
                    "WIN" if pnl_usd > 0 else "LOSS",
                    exit_price,
                    pnl_usd
                )

    def _handle_position_checks(self, signal: Signal) -> bool:
        """Handle position size limits and stop-on-win."""
        position = self.executor.get_position()
        current_position = 0

        if position:
            current_position = abs(float(position.get("size", 0)))

        if current_position > 0:
            logger.info("Position already open: %d lots", current_position)
            return False

        if self._last_entry_ts:
            time_since_entry = (time.time() - self._last_entry_ts) / 60
            if time_since_entry < settings.min_time_between_trades_minutes:
                logger.info("Cooldown: %.1f min since last entry", time_since_entry)
                return False

        if settings.max_trades_per_day is not None:
            trades_today = self.state.count_trades_today()
            if trades_today >= settings.max_trades_per_day:
                logger.info("Trade limit reached: %d/%d trades today", trades_today, settings.max_trades_per_day)
                return False

        return True

    def run(self) -> None:
        """Main run loop (blocking)."""
        logger.info("Starting XAUTUSD trading bot (mode=%s, dry_run=%s)",
                    settings.trading_mode, settings.dry_run)

        def handle_signal(signum, frame):
            logger.info("Received signal, shutting down...")
            self._running = False

        signal.signal(signal.SIGINT, handle_signal)
        signal.signal(signal.SIGTERM, handle_signal)

        self.state.load()
        self.state.check_and_update_halt()

        while self._running:
            try:
                self._run_cycle()
            except Exception as exc:
                logger.exception("Cycle error: %s", exc)
                time.sleep(settings.poll_interval_seconds * 2)

        logger.info("Bot stopped")

    def _run_cycle(self) -> None:
        """Single iteration of the main loop."""
        if not self._is_session_active():
            self._wait_for_next_cycle()
            return

        if not self._is_recovery_window_elapsed():
            self._wait_for_next_cycle()
            return

        data = self.fetcher.prepare_data()

        if data is None or len(data.df) == 0:
            logger.warning("No candle data received")
            self._wait_for_next_cycle()
            return

        # Strategies trade the last CLOSED candle (df.iloc[-2]); the final row is
        # still forming, so gate on the closed candle's time, not the raw last index.
        latest_ts = data.last_closed_time.timestamp()

        if self.last_processed_ts is not None and latest_ts <= self.last_processed_ts:
            logger.debug("No new candle (last_ts=%.0f)", self.last_processed_ts)
            self._wait_for_next_cycle()
            return

        logger.info("Processing new candle: %.0f", latest_ts)
        self._process_candle(data)
        self.last_processed_ts = latest_ts

        self._wait_for_next_cycle()

    def _wait_for_next_cycle(self) -> None:
        """Wait for next polling cycle."""
        time.sleep(settings.poll_interval_seconds)


def main():
    bot = TradingBot()
    bot.run()


if __name__ == "__main__":
    main()