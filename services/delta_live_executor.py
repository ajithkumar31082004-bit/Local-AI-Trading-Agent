"""Live order execution engine for Delta Exchange India with strict safety gates."""
import hashlib
import json
import logging
import time
from abc import ABC, abstractmethod
from datetime import datetime, timezone
from decimal import Decimal
from typing import Optional, Dict, Any, Tuple, List
import requests

from config.orb_settings import ORBSettings, settings as default_orb_settings
from market_data.delta_exchange import DeltaExchangeClient
from risk.position_sizing import size_position, DailyRiskState, RiskDecision
from services.delta_account_service import DeltaAccountService, DeltaAccountState
from services.delta_instrument_service import DeltaInstrumentService
from services.delta_reconciliation_service import DeltaReconciliationService, LiveOrderRecord
from journal.orb_journal import send_telegram_alert, send_email_alert
from journal.trade_analysis import TradeAnalysisJournal
from services.trade_review_service import (
    record_and_notify_live_entry,
    reconcile_live_trades,
)

logger = logging.getLogger(__name__)


class LiveExecutionError(RuntimeError):
    """Raised when an order fails pre-flight validation or exchange execution."""
    pass


class BaseExecutionEngine(ABC):
    """Abstract interface for trade execution engines (Paper vs Live)."""

    @abstractmethod
    def execute_trade(
        self,
        symbol: str,
        direction: str,
        entry: float,
        stop_loss: float,
        take_profit: float,
        candle_timestamp: str,
        equity: Optional[float] = None,
        notes: str = "",
        trade_context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Execute a trade setup according to the engine's operational mode."""
        pass


class DeltaLiveExecutor(BaseExecutionEngine):
    """Live execution engine enforcing strict 10-point pre-flight checks and protective bracket orders."""

    def __init__(
        self,
        cfg: Optional[ORBSettings] = None,
        client: Optional[DeltaExchangeClient] = None,
        account_service: Optional[DeltaAccountService] = None,
        instrument_service: Optional[DeltaInstrumentService] = None,
        reconciliation_service: Optional[DeltaReconciliationService] = None,
        trade_journal: Optional[TradeAnalysisJournal] = None,
    ):
        self.cfg = cfg or default_orb_settings
        self.client = client or DeltaExchangeClient(
            api_key=self.cfg.api_key,
            api_secret=self.cfg.api_secret,
            base_url=self.cfg.api_base_url,
            enabled=True,
        )
        self.account_service = account_service or DeltaAccountService(client=self.client, cfg=self.cfg)
        self.instrument_service = instrument_service or DeltaInstrumentService(cfg=self.cfg)
        self.reconciliation_service = reconciliation_service or DeltaReconciliationService(cfg=self.cfg)
        if trade_journal is not None:
            self.trade_journal = trade_journal
        elif self.cfg.journal_path != default_orb_settings.journal_path:
            self.trade_journal = TradeAnalysisJournal(path=self.cfg.journal_path)
        elif self.cfg.state_path != default_orb_settings.state_path:
            self.trade_journal = TradeAnalysisJournal(path=self.cfg.state_path.parent / "orb_journal.sqlite3")
        else:
            self.trade_journal = TradeAnalysisJournal(path=self.cfg.journal_path)
        self.risk_state = DailyRiskState(path=self.cfg.state_path, cfg=self.cfg)
        self._ratcheted_positions: set = set()
        self._position_initial_sl: Dict[str, float] = {}
        self._position_stage: Dict[str, int] = {}
        self._position_start_time: Dict[str, datetime] = {}

    def close_open_short_position(
        self,
        reason: str = "",
    ) -> Dict[str, Any]:
        """Immediately close any open SHORT position (reduce-only market buy).

        Used by strict SHORT-ONLY EMA 20 Crossover when a 5m candle closes above EMA 20.
        Never opens a LONG position under any circumstances.
        """
        account_state = self.account_service.get_account_state()
        if not account_state.is_valid:
            return {"closed": False, "error": f"Account lookup failed: {account_state.error}"}

        if not account_state.open_positions:
            return {"closed": False, "error": None}

        pos = account_state.open_positions[0]
        size = int(pos.get("size", 0))
        if size >= 0:
            # Flat or non-short; do nothing (strict SHORT-ONLY close helper)
            return {"closed": False, "error": None}

        close_size = abs(size)
        product_id = int(pos.get("product_id", self.cfg.product_id))

        # 1. Cancel resting SL/TP bracket orders cleanly
        self.cancel_all_product_orders()

        # 2. Submit reduce-only market BUY to cover SHORT immediately
        client_order_id = f"EXITSHORT_{int(time.time())}"
        payload = {
            "product_id": product_id,
            "size": close_size,
            "side": "buy",
            "order_type": "market_order",
            "reduce_only": True,
            "client_order_id": client_order_id,
        }
        compact_payload = json.dumps(payload, separators=(",", ":"))
        path = "/v2/orders"
        try:
            headers = self.client._get_headers("POST", path, payload=compact_payload)
            url = f"{self.client.base_url}{path}"
            res = requests.post(
                url,
                data=compact_payload,
                headers=headers,
                timeout=self.cfg.request_timeout_seconds,
            )
            if res.status_code not in (200, 201):
                return {"closed": False, "error": f"Close SHORT HTTP {res.status_code}: {res.text[:200]}"}
        except Exception as exc:
            return {"closed": False, "error": f"Close SHORT error: {exc}"}

        pos_key = str(product_id)
        self._position_stage.pop(pos_key, None)
        self._position_initial_sl.pop(pos_key, None)
        self._position_start_time.pop(pos_key, None)
        self._ratcheted_positions.discard(pos_key)

        logger.info("Strict SHORT-ONLY exit closed SHORT x%d (%s). No LONG opened.", close_size, reason)
        try:
            send_telegram_alert(
                f"🛑 <b>SHORT POSITION CLOSED (EMA20 EXIT)</b>\n\n"
                f"• <b>Symbol:</b> {self.cfg.symbol}\n"
                f"• <b>Closed:</b> SHORT x{close_size}\n"
                f"• <b>Mode:</b> STRICT SHORT-ONLY (no LONG opened)\n"
                f"• <b>Reason:</b> {reason}"
            )
        except Exception:
            pass
        return {"closed": True, "close_size": close_size, "error": None}

    def close_opposite_position_for_reversal(
        self,
        target_direction: str,
        reason: str = "",
    ) -> Dict[str, Any]:
        """Close any open opposite position on Delta Exchange to execute a reverse exit.

        Returns dict with keys:
          - reversed: bool (True if an opposite position was closed)
          - same_direction: bool (True if already holding target_direction)
          - error: Optional[str]
        """
        account_state = self.account_service.get_account_state()
        if not account_state.is_valid:
            return {"reversed": False, "same_direction": False, "error": f"Account lookup failed: {account_state.error}"}

        clean_target = target_direction.upper()
        if not account_state.open_positions:
            return {"reversed": False, "same_direction": False, "error": None}

        pos = account_state.open_positions[0]
        size = int(pos.get("size", 0))
        if size == 0:
            return {"reversed": False, "same_direction": False, "error": None}

        current_side = "LONG" if size > 0 else "SHORT"
        if current_side == clean_target:
            return {"reversed": False, "same_direction": True, "error": None}

        close_side = "sell" if size > 0 else "buy"
        close_size = abs(size)
        product_id = int(pos.get("product_id", self.cfg.product_id))

        # 1. Cancel existing bracket / pending orders so reduce-only close is clean
        self.cancel_all_product_orders()

        # 2. Submit reduce-only market close order
        client_order_id = f"REV_{int(time.time())}_{close_side}"
        payload = {
            "product_id": product_id,
            "size": close_size,
            "side": close_side,
            "order_type": "market_order",
            "reduce_only": True,
            "client_order_id": client_order_id,
        }
        compact_payload = json.dumps(payload, separators=(",", ":"))
        path = "/v2/orders"
        try:
            headers = self.client._get_headers("POST", path, payload=compact_payload)
            url = f"{self.client.base_url}{path}"
            res = requests.post(
                url,
                data=compact_payload,
                headers=headers,
                timeout=self.cfg.request_timeout_seconds,
            )
            if res.status_code not in (200, 201):
                return {
                    "reversed": False,
                    "same_direction": False,
                    "error": f"Reverse close HTTP {res.status_code}: {res.text[:200]}",
                }
        except Exception as exc:
            return {"reversed": False, "same_direction": False, "error": f"Reverse close error: {exc}"}

        # 3. Reset trailing-stop tracking for the closed position
        pos_key = str(product_id)
        self._position_stage.pop(pos_key, None)
        self._position_initial_sl.pop(pos_key, None)
        self._position_start_time.pop(pos_key, None)
        self._ratcheted_positions.discard(pos_key)

        logger.info("Reverse exit closed %s x%d (%s). Opening %s.", current_side, close_size, reason, clean_target)
        try:
            send_telegram_alert(
                f"🔄 <b>REVERSE EXIT EXECUTED</b>\n\n"
                f"• <b>Symbol:</b> {self.cfg.symbol}\n"
                f"• <b>Closed:</b> {current_side} x{close_size}\n"
                f"• <b>Opening:</b> {clean_target}\n"
                f"• <b>Reason:</b> {reason}"
            )
        except Exception:
            pass

        # Brief settle window for exchange position update before opening opposite leg
        time.sleep(0.5)
        return {"reversed": True, "same_direction": False, "closed_side": current_side, "close_size": close_size, "error": None}

    def validate_preflight(
        self,
        direction: str,
        entry: float,
        stop_loss: float,
        take_profit: float,
        candle_timestamp: str,
    ) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
        """Execute the mandatory 10-point pre-flight safety audit.
        
        Returns (is_approved, reason, details_dict).
        """
        # Gate 0: Strict Direction Validation and Price Geometry
        clean_dir = str(direction).strip().upper() if direction else ""
        if clean_dir not in ("LONG", "SHORT"):
            return False, f"Live executor rejected: invalid trade direction '{direction}'. Must be LONG or SHORT.", None

        if clean_dir == "LONG" and not (stop_loss < entry < take_profit):
            return False, f"Invalid LONG price geometry: SL (${stop_loss}) must be below Entry (${entry}) and TP (${take_profit}) above Entry.", None

        if clean_dir == "SHORT" and not (take_profit < entry < stop_loss):
            return False, f"Invalid SHORT price geometry: SL (${stop_loss}) must be above Entry (${entry}) and TP (${take_profit}) below Entry.", None

        # Gate 1: Check Mode is LIVE
        if self.cfg.mode != "LIVE":
            return False, f"Live executor rejected: mode is '{self.cfg.mode}', not 'LIVE'.", None

        # Gate 2: Secondary confirmation acknowledged
        if self.cfg.live_trading_acknowledged != "YES":
            return False, "Live executor rejected: LIVE_TRADING_ACKNOWLEDGED is not 'YES'.", None

        # Gate 3: Emergency Kill Switch
        if self.cfg.kill_switch_active:
            return False, "CRITICAL: Emergency Kill Switch is ACTIVE. Order execution blocked.", None

        # Gate 4: API Credentials present & non-placeholder
        if not self.client.api_key or self.client.api_key.startswith("<") or not self.client.api_secret or self.client.api_secret.startswith("<"):
            return False, "Live executor rejected: API credentials missing or placeholder.", None

        # Gate 5: Instrument validation & tradability
        inst_ok, inst_msg, specs = self.instrument_service.validate_for_strategy(self.cfg.symbol)
        if not inst_ok or not specs:
            return False, f"Instrument validation failed: {inst_msg}", None

        # Gate 6: Account equity & available margin retrieval
        account_state = self.account_service.get_account_state(specs.settling_asset)
        if not account_state.is_valid:
            return False, f"Real account validation failed: {account_state.error}", None

        if account_state.equity <= 0:
            return False, f"Account equity is zero or negative (${account_state.equity}).", None

        # Gate 7: Conflicting open positions or pending orders
        if account_state.open_positions:
            return False, f"Conflicting open positions exist ({len(account_state.open_positions)}). Only 1 active position permitted.", None
        if account_state.open_orders:
            return False, f"Conflicting pending orders exist ({len(account_state.open_orders)}).", None

        # Gate 8: Signal freshness and idempotency
        if self.reconciliation_service.is_candle_already_ordered(candle_timestamp):
            return False, f"Idempotency rejection: candle timestamp '{candle_timestamp}' was already processed.", None

        # Gate 9: Daily Risk Limit & Loss Cooldown Guard
        now_dt = datetime.now(timezone.utc)
        allowed, guard_reason, _ = self.risk_state.can_trade(now_dt)
        if not allowed:
            return False, f"Daily risk guard blocked entry: {guard_reason}", None

        # Gate 10: Position Sizing & Margin Budget Check using verified real equity
        equity_float = float(account_state.equity)
        risk_decision: RiskDecision = size_position(entry, stop_loss, equity_float, self.cfg)
        if not risk_decision.approved:
            return False, f"Risk sizing rejected: {risk_decision.reason}", {"risk_decision": risk_decision.to_dict()}

        if risk_decision.lots < 1:
            return False, "Sized order quantity is less than minimum 1 contract lot.", None

        # Verify margin requirement against available free collateral
        if Decimal(str(risk_decision.estimated_margin)) > account_state.available_margin:
            return False, (
                f"Required margin (${risk_decision.estimated_margin:.2f}) exceeds free available collateral "
                f"(${account_state.available_margin:.2f})."
            ), None

        details = {
            "specs": specs,
            "account_state": account_state,
            "risk_decision": risk_decision,
            "aligned_entry": self.instrument_service.align_price_to_tick(entry, specs.tick_size),
            "aligned_sl": self.instrument_service.align_price_to_tick(stop_loss, specs.tick_size),
            "aligned_tp": self.instrument_service.align_price_to_tick(take_profit, specs.tick_size),
        }
        return True, "Pre-flight safety audit passed.", details

    def execute_trade(
        self,
        symbol: str,
        direction: str,
        entry: float,
        stop_loss: float,
        take_profit: float,
        candle_timestamp: str,
        equity: Optional[float] = None,
        notes: str = "",
        trade_context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Execute a real live order on Delta Exchange with attached protective bracket SL/TP."""
        clean_dir = str(direction).strip().upper() if direction else ""
        if clean_dir not in ("LONG", "SHORT"):
            logger.error("Live executor rejected: invalid trade direction '%s'. Must be LONG or SHORT.", direction)
            return {
                "success": False,
                "error": f"Invalid trade direction '{direction}'. Must be LONG or SHORT.",
                "status": "REJECTED",
                "details": None,
            }
        if clean_dir == "LONG" and not (stop_loss < entry < take_profit):
            return {
                "success": False,
                "error": f"Invalid LONG price geometry: SL (${stop_loss}) must be below Entry (${entry}) and TP (${take_profit}) above Entry.",
                "status": "REJECTED",
                "details": None,
            }
        if clean_dir == "SHORT" and not (take_profit < entry < stop_loss):
            return {
                "success": False,
                "error": f"Invalid SHORT price geometry: SL (${stop_loss}) must be above Entry (${entry}) and TP (${take_profit}) below Entry.",
                "status": "REJECTED",
                "details": None,
            }
        if self.cfg.kill_switch_active:
            return {
                "success": False,
                "error": "CRITICAL: Emergency Kill Switch is ACTIVE. Order execution blocked.",
                "status": "REJECTED",
                "details": None,
            }
        # Defense in depth: direct callers must not bypass the strategy-level
        # completed-1h alignment gate before reaching the live order path.
        ctx = trade_context or {}
        strategy_name = str(ctx.get("strategy_name") or getattr(self.cfg, "strategy_type", "")).upper()
        if strategy_name in {"TREND", "TREND_FOLLOWING"}:
            checklist = ctx.get("checklist") or {}
            if checklist.get("trend_1h_aligned") is not True:
                return {
                    "success": False,
                    "error": "Live trend-following order rejected: completed 1h EMA20/EMA50 alignment was not confirmed.",
                    "status": "REJECTED",
                    "details": {"diagnostic_code": "TREND_1H_ALIGNMENT_REQUIRED"},
                }
            if checklist.get("trend_1h_strength") is not True:
                return {
                    "success": False,
                    "error": "Live trend-following order rejected: completed 1h ADX strength was not confirmed.",
                    "status": "REJECTED",
                    "details": {"diagnostic_code": "TREND_1H_STRENGTH_REQUIRED"},
                }
        if strategy_name in {"ORB", "ORB_EMA_VOLUME"} and getattr(self.cfg, "orb_require_1h_trend", True):
            checklist = ctx.get("checklist") or {}
            if checklist.get("trend_1h_aligned") is not True or checklist.get("trend_1h_strength") is not True:
                return {
                    "success": False,
                    "error": "Live ORB order rejected: completed 1h trend alignment/strength was not confirmed.",
                    "status": "REJECTED",
                    "details": {"diagnostic_code": "ORB_1H_TREND_REQUIRED"},
                }
        min_quality = float(getattr(self.cfg, "min_signal_quality_score", 0.75))
        quality = ctx.get("quality_score")
        try:
            quality_f = float(quality) if quality is not None else None
        except (TypeError, ValueError):
            quality_f = None
        if quality_f is not None and quality_f < min_quality:
            return {
                "success": False,
                "error": f"Live order rejected: signal quality {quality_f:.2f} below minimum {min_quality:.2f}.",
                "status": "REJECTED",
                "details": {"diagnostic_code": "QUALITY_BELOW_MINIMUM"},
            }

        # Strict SHORT-ONLY safety guard: EMA9_21_FVG always, EMA20_CROSSOVER unless EMA20_ALLOW_LONG=true
        if strategy_name in {"EMA20", "EMA20_CROSSOVER", "EMA9_21_FVG"}:
            allow_long_ema20 = (
                strategy_name in {"EMA20", "EMA20_CROSSOVER"}
                and bool(getattr(self.cfg, "ema20_allow_long", False))
            )
            if clean_dir == "LONG" and not allow_long_ema20:
                logger.warning("Blocked LONG order in strict SHORT-ONLY %s mode.", strategy_name)
                return {
                    "success": False,
                    "error": "Strict SHORT-ONLY mode: LONG positions are prohibited under all circumstances.",
                    "status": "REJECTED",
                    "details": {"diagnostic_code": "SHORT_ONLY_ENFORCED"},
                }
            # If already holding a position in the same direction, skip duplicate entry
            if ctx.get("short_only") or allow_long_ema20:
                acc_chk = self.account_service.get_account_state()
                if acc_chk.is_valid and acc_chk.open_positions:
                    pos_size = int(acc_chk.open_positions[0].get("size", 0))
                    if (clean_dir == "SHORT" and pos_size < 0) or (clean_dir == "LONG" and pos_size > 0):
                        return {
                            "success": False,
                            "error": f"Already holding {clean_dir} position; holding and managing stop-loss.",
                            "status": "SKIPPED",
                            "details": {"diagnostic_code": "SAME_DIRECTION_HOLD"},
                        }

        side = "buy" if clean_dir == "LONG" else "sell"
        audit_ok, audit_msg, details = self.validate_preflight(
            direction=clean_dir,
            entry=entry,
            stop_loss=stop_loss,
            take_profit=take_profit,
            candle_timestamp=candle_timestamp,
        )

        if not audit_ok:
            logger.warning("Pre-flight safety check failed: %s", audit_msg)
            return {
                "success": False,
                "error": audit_msg,
                "status": "REJECTED",
                "details": details,
            }

        specs = details["specs"]
        risk_dec: RiskDecision = details["risk_decision"]
        aligned_entry = details["aligned_entry"]
        aligned_sl = details["aligned_sl"]
        aligned_tp = details["aligned_tp"]

        submit_entry_px = aligned_entry
        if str(getattr(self.cfg, "live_entry_order_type", "LIMIT")).upper() == "MARKETABLE_LIMIT":
            slip_pct = max(0.0, float(getattr(self.cfg, "live_entry_slippage_pct", 0.03)))
            tick = float(specs.tick_size)
            raw_mkt_limit = aligned_entry * (1.0 + slip_pct / 100.0) if clean_dir == "LONG" else aligned_entry * (1.0 - slip_pct / 100.0)
            cand_px = self.instrument_service.align_price_to_tick(raw_mkt_limit, specs.tick_size)
            if clean_dir == "LONG":
                submit_entry_px = min(cand_px, self.instrument_service.align_price_to_tick(aligned_tp - tick, specs.tick_size))
                submit_entry_px = max(submit_entry_px, aligned_entry)
            else:
                submit_entry_px = max(cand_px, self.instrument_service.align_price_to_tick(aligned_tp + tick, specs.tick_size))
                submit_entry_px = min(submit_entry_px, aligned_entry)

        # Form unique idempotency client_order_id
        ts_hash = hashlib.sha256(str(candle_timestamp).encode("utf-8")).hexdigest()[:8]
        client_order_id = f"ORB_{int(time.time())}_{ts_hash}"

        # Record intent before dispatching
        self.reconciliation_service.record_intent(
            client_order_id=client_order_id,
            candle_timestamp=candle_timestamp,
            symbol=symbol,
            side=side,
            size=risk_dec.lots,
            limit_price=submit_entry_px,
            stop_loss_price=aligned_sl,
            take_profit_price=aligned_tp,
        )

        # Build official Delta Exchange bracket order payload
        # Omit bracket_stop_loss_limit_price so Stop-Loss triggers as a Stop-Market order,
        # guaranteeing 100% immediate fill without resting limit slippage traps.
        payload = {
            "product_id": specs.product_id,
            "size": risk_dec.lots,
            "side": side,
            "order_type": "limit_order",
            "limit_price": f"{submit_entry_px:.2f}",
            "time_in_force": "gtc",
            "stop_trigger_method": "last_traded_price",
            "bracket_stop_loss_price": f"{aligned_sl:.2f}",
            "bracket_take_profit_price": f"{aligned_tp:.2f}",
            "bracket_take_profit_limit_price": f"{aligned_tp:.2f}",
            "client_order_id": client_order_id,
        }

        compact_payload = json.dumps(payload, separators=(",", ":"))
        path = "/v2/orders"

        try:
            headers = self.client._get_headers("POST", path, payload=compact_payload)
            url = f"{self.client.base_url}{path}"
            res = requests.post(
                url,
                data=compact_payload,
                headers=headers,
                timeout=self.cfg.request_timeout_seconds,
            )

            if res.status_code in (200, 201):
                data = res.json()
                order_result = data.get("result", {})
                exchange_id = str(order_result.get("id", ""))
                raw_state = str(order_result.get("state", "ACCEPTED")).upper()
                status_map = {
                    "OPEN": "ACCEPTED",
                    "PENDING": "PENDING",
                    "ACCEPTED": "ACCEPTED",
                    "FILLED": "FILLED",
                    "CLOSED": "FILLED",
                    "CANCELLED": "CANCELLED",
                    "REJECTED": "REJECTED",
                    "PARTIALLY_FILLED": "PARTIALLY_FILLED",
                }
                status = status_map.get(raw_state, raw_state)
                if "size" in order_result:
                    total_size = int(order_result["size"])
                    unfilled_size = int(order_result.get("unfilled_size", total_size))
                    filled_size = max(0, total_size - unfilled_size)
                elif status == "FILLED":
                    filled_size = risk_dec.lots
                else:
                    filled_size = 0

                raw_avg = order_result.get("average_fill_price")
                if raw_avg in (None, ""):
                    raw_avg = order_result.get("avg_fill_price")
                try:
                    actual_avg_fill = float(raw_avg) if raw_avg not in (None, "") else None
                except (TypeError, ValueError):
                    actual_avg_fill = None

                self.reconciliation_service.update_result(
                    client_order_id=client_order_id,
                    status=status,
                    exchange_order_id=exchange_id,
                    filled_size=filled_size,
                    avg_fill_price=actual_avg_fill,
                    raw_response=data,
                )

                # Reserve daily trade slot
                try:
                    self.risk_state.reserve_trade(datetime.now(timezone.utc))
                except Exception as exc:
                    logger.warning("Daily trade reservation noted: %s", exc)

                # Send Telegram notification if configured
                try:
                    alert_text = (
                        f"🟢 <b>DELTA LIVE ORDER SUBMITTED</b>\n\n"
                        f"• <b>Symbol:</b> {symbol}\n"
                        f"• <b>Side:</b> {side.upper()}\n"
                        f"• <b>Lots:</b> {risk_dec.lots} (0.001 XAUT/lot)\n"
                        f"• <b>Entry:</b> ${aligned_entry:.2f}\n"
                        f"• <b>Stop Loss:</b> ${aligned_sl:.2f}\n"
                        f"• <b>Take Profit:</b> ${aligned_tp:.2f}\n"
                        f"• <b>Order ID:</b> <code>{client_order_id}</code>\n"
                        f"• <b>Exchange ID:</b> <code>{exchange_id}</code>"
                    )
                    send_telegram_alert(alert_text)
                except Exception as tg_err:
                    logger.warning("Telegram notification failed: %s", tg_err)

                try:
                    ctx_payload = dict(trade_context or {})
                    if notes and not ctx_payload.get("signal_reason"):
                        ctx_payload["signal_reason"] = notes
                    if not ctx_payload.get("strategy_name"):
                        ctx_payload["strategy_name"] = getattr(self.cfg, "strategy_type", "HTF_SWING_BREAKOUT")
                    acc_state = details.get("account_state")
                    eq_val = float(acc_state.equity) if acc_state and acc_state.equity is not None else equity
                    risk_usd_val = getattr(risk_dec, "estimated_loss_at_sl", None)
                    if risk_usd_val is None:
                        risk_usd_val = getattr(risk_dec, "risk_cash", None)
                    record_and_notify_live_entry(
                        journal=self.trade_journal,
                        client_order_id=client_order_id,
                        exchange_order_id=exchange_id,
                        symbol=symbol,
                        direction=clean_dir,
                        candle_timestamp=candle_timestamp,
                        entry_price=aligned_entry,
                        actual_entry_price=actual_avg_fill,
                        stop_loss=aligned_sl,
                        take_profit=aligned_tp,
                        lots=int(risk_dec.lots),
                        order_status=status,
                        risk_usd=float(risk_usd_val) if risk_usd_val is not None else None,
                        account_equity=eq_val,
                        trade_context=ctx_payload,
                        mode=self.cfg.mode,
                    )
                except Exception as tj_err:
                    logger.warning("Trade journal/email notification failed: %s", tj_err)

                return {
                    "success": True,
                    "client_order_id": client_order_id,
                    "exchange_order_id": exchange_id,
                    "status": status,
                    "order": order_result,
                    "message": f"Successfully submitted {side.upper()} {risk_dec.lots} {symbol} @ {aligned_entry:.2f} with attached SL/TP.",
                }

            error_msg = f"Order submission failed with HTTP {res.status_code}: {res.text[:150]}"
            self.reconciliation_service.update_result(
                client_order_id=client_order_id,
                status="REJECTED",
                error_message=error_msg,
            )
            return {"success": False, "error": error_msg, "status": "REJECTED"}

        except requests.exceptions.Timeout:
            # SAFETY RECONCILIATION: Never blindly retry on timeout!
            logger.error("Order submission timed out for %s. Triggering immediate reconciliation.", client_order_id)
            self.reconciliation_service.update_result(
                client_order_id=client_order_id,
                status="PENDING_RECONCILIATION",
                error_message="Submission timed out. Awaiting exchange confirmation.",
            )
            return {
                "success": False,
                "error": "Order submission timed out. Entered safety hold to reconcile with exchange.",
                "status": "TIMEOUT_HOLD",
                "client_order_id": client_order_id,
            }
        except Exception as exc:
            err = f"Order transmission exception: {exc}"
            logger.error(err)
            self.reconciliation_service.update_result(
                client_order_id=client_order_id,
                status="ERROR",
                error_message=err,
            )
            return {"success": False, "error": err, "status": "ERROR"}

    def cancel_all_product_orders(self) -> Dict[str, Any]:
        """Emergency kill-switch: cancel all open orders on Delta Exchange and reconcile local state."""
        logger.warning("Executing emergency kill-switch cancel all orders for product %s.", self.cfg.product_id)
        res = self.client.cancel_all_orders(product_id=self.cfg.product_id)
        
        # Mark all local active orders as cancelled
        active_orders = self.reconciliation_service.get_active_orders()
        for ord_rec in active_orders:
            self.reconciliation_service.update_result(
                client_order_id=ord_rec.client_order_id,
                status="CANCELLED_BY_KILL_SWITCH",
                error_message="Order cancelled during emergency kill-switch activation.",
            )

        try:
            send_telegram_alert(
                f"🚨 <b>EMERGENCY KILL-SWITCH ACTIVATED</b>\n\n"
                f"• All open orders on Delta Exchange cancelled.\n"
                f"• Local active orders marked cancelled: {len(active_orders)}"
            )
        except Exception as tg_err:
            logger.warning("Telegram kill-switch notification failed: %s", tg_err)

        return {
            "success": res.get("success", False),
            "exchange_response": res,
            "orders_marked_cancelled": len(active_orders),
        }

    def cancel_stale_orders(self, max_age_minutes: int = 5) -> List[Dict[str, Any]]:
        """Cancel unfilled limit orders older than max_age_minutes to avoid stale entries."""
        now = datetime.now(timezone.utc)
        cancelled = []
        active_orders = self.reconciliation_service.get_active_orders()
        for ord_rec in active_orders:
            if ord_rec.status in ("PENDING", "ACCEPTED", "OPEN") and ord_rec.created_at:
                try:
                    created_dt = datetime.fromisoformat(ord_rec.created_at)
                    age_seconds = (now - created_dt).total_seconds()
                    if age_seconds >= (max_age_minutes * 60):
                        logger.warning(
                            "Order %s is stale (age: %.1f mins >= %d mins). Auto-cancelling.",
                            ord_rec.client_order_id, age_seconds / 60.0, max_age_minutes
                        )
                        if ord_rec.exchange_order_id:
                            cancel_res = self.client.cancel_order(ord_rec.exchange_order_id, self.cfg.product_id)
                            if isinstance(cancel_res, dict) and cancel_res.get("success") is False:
                                rec = self.reconciliation_service.reconcile_with_exchange(ord_rec.client_order_id, self.client)
                                if rec and rec.status in ("FILLED", "PARTIALLY_FILLED", "CANCELLED"):
                                    logger.info("Stale check skipped expiry for %s; reconciled status is %s.", ord_rec.client_order_id, rec.status)
                                    continue

                        self.reconciliation_service.update_result(
                            client_order_id=ord_rec.client_order_id,
                            status="EXPIRED_UNFILLED",
                            error_message=f"Auto-cancelled: order remained unfilled for >{max_age_minutes} minutes.",
                        )
                        cancelled.append({"client_order_id": ord_rec.client_order_id, "age_minutes": age_seconds / 60.0})
                        try:
                            send_telegram_alert(
                                f"⚠️ <b>STALE ORDER AUTO-CANCELLED</b>\n\n"
                                f"• Order <code>{ord_rec.client_order_id}</code> cancelled.\n"
                                f"• Unfilled after {int(age_seconds / 60)} minutes."
                            )
                        except Exception as tg_err:
                            logger.warning("Telegram stale notification failed: %s", tg_err)
                except Exception as exc:
                    logger.warning("Could not assess age for order %s: %s", ord_rec.client_order_id, exc)
        return cancelled


    def reconcile_order(self, client_order_id: str) -> Optional[LiveOrderRecord]:
        """Reconcile a specific order with the exchange."""
        return self.reconciliation_service.reconcile_with_exchange(client_order_id, self.client)

    def reconcile_all_pending(self) -> List[LiveOrderRecord]:
        """Reconcile all unconfirmed or pending orders with the exchange."""
        return self.reconciliation_service.reconcile_all_pending(self.client)

    def reconcile_closed_trades(self, candles: Optional[Any] = None) -> List[Dict[str, Any]]:
        """Detect closed or cancelled live trades, log realized outcome + review, and send alerts."""
        try:
            _, _, specs = self.instrument_service.validate_for_strategy(self.cfg.symbol)
            product_id = int(specs.product_id) if specs else int(self.cfg.product_id)
            settling_asset = specs.settling_asset if specs else "USD"
            contract_value = float(specs.contract_value) if specs else float(self.cfg.contract_size_xaut)
        except Exception:
            product_id = int(self.cfg.product_id)
            settling_asset = "USD"
            contract_value = float(self.cfg.contract_size_xaut)

        return reconcile_live_trades(
            journal=self.trade_journal,
            reconciliation_service=self.reconciliation_service,
            account_service=self.account_service,
            client=self.client,
            symbol=self.cfg.symbol,
            product_id=product_id,
            settling_asset=settling_asset,
            contract_value=contract_value,
            mode=self.cfg.mode,
            risk_state=self.risk_state,
            candles=candles,
            cfg=self.cfg,
        )

    def manage_open_positions(self, current_price: float) -> Optional[str]:
        """Audit live position excursion and ratchet stop-loss to Breakeven when reaching threshold R."""
        if not getattr(self.cfg, "enable_multi_stage_exits", True):
            return None
        if str(getattr(self.cfg, "strategy_type", "")).upper() == "EMA9_21_FVG":
            return None

        be_trigger_r = float(getattr(self.cfg, "breakeven_trigger_r", 0.8))

        try:
            pos_res = self.account_service._fetch_open_positions(self.cfg.product_id)
            if not pos_res.get("success"):
                return None

            positions = pos_res.get("result", [])
            if not positions:
                self._ratcheted_positions.clear()
                self._position_initial_sl.clear()
                self._position_stage.clear()
                self._position_start_time.clear()
                return None

            for pos in positions:
                size = int(pos.get("size", 0))
                entry_price = float(pos.get("entry_price", 0))
                if size == 0 or entry_price <= 0:
                    continue

                pos_key = f"{self.cfg.product_id}_{entry_price}_{size}"
                current_stage = self._position_stage.get(pos_key, 0)
                if current_stage >= 4:
                    continue

                if pos_key not in self._position_start_time:
                    self._position_start_time[pos_key] = datetime.now(timezone.utc)
                age_minutes = (datetime.now(timezone.utc) - self._position_start_time[pos_key]).total_seconds() / 60.0

                # Query open protective stop orders on Delta Exchange
                ord_res = self.account_service._fetch_open_orders(self.cfg.product_id)
                if not ord_res.get("success"):
                    continue

                open_orders = ord_res.get("result", [])

                # Identify the protective stop-loss order (never pick take_profit_order)
                expected_side = "sell" if size > 0 else "buy"
                sl_candidates = []
                for ord_item in open_orders:
                    if ord_item.get("side") != expected_side:
                        continue
                    stop_type = str(ord_item.get("stop_order_type") or "").lower()
                    if stop_type == "take_profit_order":
                        continue
                    is_stop = (
                        stop_type == "stop_loss_order"
                        or ord_item.get("stop_price") is not None
                        or ord_item.get("bracket_stop_loss_price") is not None
                        or ord_item.get("order_type") in ("stop_order", "stop_limit_order")
                    )
                    if is_stop:
                        sl_candidates.append(ord_item)

                stop_order = None
                explicit_sl = [o for o in sl_candidates if str(o.get("stop_order_type") or "").lower() == "stop_loss_order"]
                if explicit_sl:
                    stop_order = explicit_sl[0]
                elif sl_candidates:
                    # SL is always strictly below TP on LONG and strictly above TP on SHORT
                    stop_order = (min if size > 0 else max)(
                        sl_candidates,
                        key=lambda o: float(o.get("stop_price") or o.get("limit_price") or 0.0),
                    )

                if not stop_order:
                    continue

                stop_id = str(stop_order.get("id"))
                current_sl = float(stop_order.get("stop_price") or stop_order.get("limit_price") or 0)
                if current_sl <= 0:
                    continue

                if pos_key not in self._position_initial_sl:
                    seeded_sl = current_sl
                    try:
                        expected_dir = "LONG" if size > 0 else "SHORT"
                        for open_t in self.trade_journal.get_open_trades(symbol=self.cfg.symbol, mode=self.cfg.mode):
                            if str(open_t.get("direction") or "").upper() == expected_dir and open_t.get("stop_loss"):
                                cand_init_sl = float(open_t["stop_loss"])
                                if (size > 0 and cand_init_sl < entry_price) or (size < 0 and cand_init_sl > entry_price):
                                    seeded_sl = cand_init_sl
                                    break
                    except Exception:
                        pass
                    self._position_initial_sl[pos_key] = seeded_sl
                initial_sl = self._position_initial_sl[pos_key]

                side_label = "LONG" if size > 0 else "SHORT"
                sign = 1.0 if size > 0 else -1.0
                risk_dist = sign * (entry_price - initial_sl)
                if risk_dist <= 0:
                    risk_dist = max(sign * (entry_price - current_sl), 1.0)
                excursion = sign * (current_price - entry_price)
                r_achieved = excursion / risk_dist
                enable_stag_be = bool(getattr(self.cfg, "enable_stagnant_breakeven", False))
                is_stagnant_in_profit = enable_stag_be and (age_minutes >= 45.0 and r_achieved >= 0.20)

                # Fee-aware breakeven offset: covers round-trip fees (incl. GST if enabled) + spread + slippage
                fee_pct_rt = 2.0 * float(getattr(self.cfg, "fee_pct_per_side", 0.012))
                if getattr(self.cfg, "apply_gst", True):
                    fee_pct_rt *= (1.0 + float(getattr(self.cfg, "gst_rate_pct", 18.0)) / 100.0)
                total_cost_pct = (
                    fee_pct_rt
                    + float(getattr(self.cfg, "spread_pct_round_trip", 0.005))
                    + float(getattr(self.cfg, "slippage_pct_round_trip", 0.005))
                ) / 100.0
                be_offset = max(0.10, entry_price * total_cost_pct)

                target_sl = None
                target_stage = 0
                stage_desc = ""
                trail_mode = str(getattr(self.cfg, "exit_trail_mode", "LADDER")).upper()

                if trail_mode == "PROFIT_LOCK":
                    lock_trigger = float(getattr(self.cfg, "profit_lock_trigger_r", 1.5))
                    lock_r = float(getattr(self.cfg, "profit_lock_r", 0.75))
                    if r_achieved >= lock_trigger and current_stage < 4:
                        target_sl = round(entry_price + sign * (lock_r * risk_dist), 2)
                        target_stage = 4
                        stage_desc = f"Ratcheted {side_label} Stop-Loss to Lock +{lock_r:.2f}R Profit (${target_sl:.2f})"
                elif r_achieved >= 2.0:
                    # Continuous dynamic trailing stop: always trails 0.50R behind peak excursion
                    locked_r = round(r_achieved - 0.50, 2)
                    cand_sl = round(entry_price + sign * (locked_r * risk_dist), 2)
                    if (size > 0 and cand_sl > current_sl + 0.05) or (size < 0 and cand_sl < current_sl - 0.05):
                        target_sl = cand_sl
                        target_stage = max(current_stage, 5)
                        stage_desc = f"Dynamic Trailing {side_label} SL Locked +{locked_r:.2f}R (${target_sl:.2f})"
                elif r_achieved >= 1.8 and current_stage < 4:
                    target_sl = round(entry_price + sign * (1.30 * risk_dist), 2)
                    target_stage = 4
                    stage_desc = f"Ratcheted {side_label} Stop-Loss to Lock +1.30R Profit (${target_sl:.2f})"
                elif r_achieved >= 1.4 and current_stage < 3:
                    target_sl = round(entry_price + sign * (0.90 * risk_dist), 2)
                    target_stage = 3
                    stage_desc = f"Ratcheted {side_label} Stop-Loss to Lock +0.90R Profit (${target_sl:.2f})"
                elif r_achieved >= 1.0 and current_stage < 2:
                    target_sl = round(entry_price + sign * (0.40 * risk_dist), 2)
                    target_stage = 2
                    stage_desc = f"Ratcheted {side_label} Stop-Loss to Lock +0.40R Profit (${target_sl:.2f})"
                elif (r_achieved >= be_trigger_r or is_stagnant_in_profit) and current_stage < 1:
                    if excursion >= be_offset + 0.05:
                        target_sl = round(entry_price + sign * be_offset, 2)
                        target_stage = 1
                        stage_desc = f"Ratcheted {side_label} Stop-Loss to Fee-Aware Breakeven (${target_sl:.2f}, offset=${be_offset:.2f})"

                # Guard target_sl BEFORE comparing: for a LONG (size > 0) the old
                # one-liner evaluated `None > current_sl + 0.05` whenever no
                # ratchet stage was reached, raising TypeError every poll.
                if target_sl is None:
                    sl_tightened = False
                elif size > 0:
                    sl_tightened = target_sl > current_sl + 0.05
                else:
                    sl_tightened = target_sl < current_sl - 0.05
                if target_sl is not None and (sl_tightened or current_stage < target_stage):
                    is_limit_stop = str(stop_order.get("order_type") or "").lower() in ("stop_limit_order", "limit_order")
                    new_limit = round(target_sl - sign * 0.05, 2) if is_limit_stop else None
                    chg_res = self.client.change_order(
                        order_id=stop_id,
                        product_id=self.cfg.product_id,
                        stop_price=target_sl,
                        limit_price=new_limit,
                    )
                    if chg_res.get("success"):
                        self._position_stage[pos_key] = target_stage
                        self._ratcheted_positions.add(pos_key)
                        msg = f"Multi-Stage Exit: {stage_desc} at +{r_achieved:.2f}R excursion!"
                        logger.info(msg)
                        try:
                            send_telegram_alert(
                                f"🛡️ <b>STOP RATCHET ACTIVATED</b>\n\n"
                                f"• <b>Symbol:</b> {self.cfg.symbol}\n"
                                f"• <b>Side:</b> {side_label}\n"
                                f"• <b>Entry:</b> ${entry_price:.2f}\n"
                                f"• <b>New Stop:</b> ${target_sl:.2f}\n"
                                f"• <b>Excursion:</b> +{r_achieved:.2f}R\n"
                                f"• <b>Protection Stage:</b> {target_stage}/4"
                            )
                        except Exception:
                            pass
                        return msg
                    logger.warning(
                        "Failed to ratchet %s stop order %s to %.2f: %s",
                        side_label, stop_id, target_sl, chg_res.get("error", chg_res),
                    )

        except Exception as exc:
            logger.warning("Error during open position management: %s", exc)

        return None


