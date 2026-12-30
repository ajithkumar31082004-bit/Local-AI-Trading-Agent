"""Real-time live market data feed for XAUTUSD from Delta Exchange India.

Connects to public WebSocket feed (wss://socket.india.delta.exchange) and
REST API (https://api.india.delta.exchange) without requiring trading API keys.

Features:
- Subscribes to candlestick_5m, v2/ticker, and all_trades for XAUTUSD.
- Validates product ID 131253 and symbol XAUTUSD.
- Pre-seeds completed 5m candles via REST on startup.
- Detects completed 5m candles and builds resampled 15m candles.
- Never emits incomplete/forming candles as completed signals.
- Handles WebSocket disconnects with automatic exponential backoff reconnection.
- Thread-safe access to latest prices, tickers, and completed candle DataFrames.
"""
import asyncio
import json
import logging
import threading
import time
from datetime import datetime, timezone
from typing import Optional, Dict, Any, List, Callable, Tuple
import pandas as pd
import requests
import websockets

from config.orb_settings import ORBSettings, settings as default_orb_settings
from data.delta_candles import fetch_5m_candles, DeltaCandleError
from indicators.orb_indicators import resample_to_15m
from regime.readiness import ReadinessState, SystemReadiness, evaluate_system_readiness

logger = logging.getLogger(__name__)

PRODUCT_ID_XAUTUSD = 131253
SYMBOL_XAUTUSD = "XAUTUSD"


class DeltaMarketDataError(RuntimeError):
    """Raised when market data connection or validation fails."""
    pass


class DeltaLiveMarketDataFeed:
    """Manages real-time WebSocket streaming and candle building for XAUTUSD."""

    def __init__(
        self,
        symbol: str = SYMBOL_XAUTUSD,
        product_id: int = PRODUCT_ID_XAUTUSD,
        cfg: Optional[ORBSettings] = None,
        ws_url: Optional[str] = None,
        rest_url: Optional[str] = None,
    ):
        self.symbol = symbol.strip().upper()
        self.product_id = int(product_id)
        self.cfg = cfg or default_orb_settings
        self.ws_url = ws_url or getattr(self.cfg, "ws_base_url", "wss://socket.india.delta.exchange")
        self.rest_url = rest_url or getattr(self.cfg, "api_base_url", "https://api.india.delta.exchange")

        self._lock = threading.Lock()
        self._running = False
        self._thread: Optional[threading.Thread] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None

        # Candle DataFrames
        self._completed_5m: pd.DataFrame = pd.DataFrame()
        self._completed_15m: pd.DataFrame = pd.DataFrame()
        self._completed_1m: pd.DataFrame = pd.DataFrame()
        self._current_forming_bar: Optional[Dict[str, Any]] = None
        self._current_forming_start_ts: Optional[int] = None
        self._forming_1m_bar: Optional[Dict[str, Any]] = None
        self._forming_1m_start_ts: Optional[int] = None

        # Ticker, L2 Microstructure & State
        self._latest_price: float = 0.0
        self._mark_price: float = 0.0
        self._bid: float = 0.0
        self._ask: float = 0.0
        self._spread_usd: float = 0.0
        self._spread_bps: float = 0.0
        self._obi_top5: float = 0.0
        self._volume_24h: float = 0.0
        self._last_update_ts: Optional[datetime] = None
        self._last_ws_msg_epoch: Optional[float] = None
        self._last_book_epoch: Optional[float] = None
        self._last_candle_completed_ts: Optional[datetime] = None
        self._ws_connected: bool = False
        self._rest_connected: bool = False
        self._reconnect_attempts: int = 0
        self._total_reconnects: int = 0
        self._consecutive_healthy_frames: int = 0
        self._bootstrap_lookback: int = 450
        self._last_error: Optional[str] = None
        self._is_bootstrapping: bool = False
        self._has_connected_once: bool = False

        # Callbacks
        self._candle_callbacks: List[Callable[[pd.DataFrame, pd.DataFrame, Dict[str, Any]], None]] = []
        self._tick_callbacks: List[Callable[[float, Dict[str, Any]], None]] = []

    # -------------------------------------------------------------------------
    # Public Control Methods
    # -------------------------------------------------------------------------

    def start(self, bootstrap_lookback: Optional[int] = None) -> bool:
        """Bootstrap historical candles via REST and start WebSocket streaming."""
        target_lookback = bootstrap_lookback if bootstrap_lookback is not None else getattr(self.cfg, "bootstrap_lookback_candles", 450)
        with self._lock:
            self._bootstrap_lookback = int(target_lookback)
            if self._running:
                logger.info("DeltaLiveMarketDataFeed is already running.")
                return True

            # 1. Validate Product on Delta Exchange
            val_ok, val_err = self.validate_product()
            if not val_ok:
                self._last_error = f"Product validation failed: {val_err}"
                logger.error(self._last_error)
                raise DeltaMarketDataError(self._last_error)

            # 2. Bootstrap initial historical candles
            logger.info("Bootstrapping %d completed 5m candles for %s...", target_lookback, self.symbol)
            self._is_bootstrapping = True
            try:
                seed_df = fetch_5m_candles(self.symbol, lookback_candles=target_lookback)
                if not seed_df.empty:
                    self._completed_5m = seed_df.copy()
                    self._completed_15m = resample_to_15m(self._completed_5m)
                    self._latest_price = float(seed_df["Close"].iloc[-1])
                    self._last_update_ts = datetime.now(timezone.utc)
                    self._rest_connected = True
                    logger.info("Successfully bootstrapped %d 5m candles (resampled %d 15m candles, latest close: $%.2f).", len(seed_df), len(self._completed_15m), self._latest_price)
                else:
                    logger.warning("REST seed returned empty candle frame.")
            except Exception as exc:
                self._last_error = f"REST candle bootstrap failed: {exc}"
                logger.warning(self._last_error)
            finally:
                self._is_bootstrapping = False

            # 3. Start background asyncio loop for WebSocket
            self._running = True
            self._thread = threading.Thread(target=self._run_async_loop, daemon=True, name="DeltaWSFeedThread")
            self._thread.start()
            return True

    def stop(self) -> None:
        """Stop background WebSocket feed gracefully."""
        with self._lock:
            self._running = False
            self._ws_connected = False

        if self._loop and self._loop.is_running():
            self._loop.call_soon_threadsafe(self._loop.stop)

        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        logger.info("DeltaLiveMarketDataFeed stopped.")

    def register_candle_callback(self, cb: Callable[[pd.DataFrame, pd.DataFrame, Dict[str, Any]], None]) -> None:
        """Register callback invoked whenever a new 5-minute candle completes."""
        with self._lock:
            if cb not in self._candle_callbacks:
                self._candle_callbacks.append(cb)

    def unregister_candle_callback(self, cb: Callable[[pd.DataFrame, pd.DataFrame, Dict[str, Any]], None]) -> None:
        """Unregister previously registered candle callback."""
        with self._lock:
            if cb in self._candle_callbacks:
                self._candle_callbacks.remove(cb)

    def register_tick_callback(self, cb: Callable[[float, Dict[str, Any]], None]) -> None:
        """Register callback invoked on each ticker or trade price update."""
        with self._lock:
            if cb not in self._tick_callbacks:
                self._tick_callbacks.append(cb)

    def unregister_tick_callback(self, cb: Callable[[float, Dict[str, Any]], None]) -> None:
        """Unregister previously registered tick callback."""
        with self._lock:
            if cb in self._tick_callbacks:
                self._tick_callbacks.remove(cb)

    # -------------------------------------------------------------------------
    # Thread-Safe Data Getters
    # -------------------------------------------------------------------------

    def get_latest_price(self) -> float:
        with self._lock:
            return self._latest_price

    def get_completed_5m_candles(self) -> pd.DataFrame:
        with self._lock:
            return self._completed_5m.copy()

    def get_completed_15m_candles(self) -> pd.DataFrame:
        with self._lock:
            return self._completed_15m.copy()

    def get_completed_1m_candles(self) -> pd.DataFrame:
        with self._lock:
            return self._completed_1m.copy()

    def get_microstructure_snapshot(self, now_epoch: Optional[float] = None) -> Dict[str, Any]:
        """Return lock-protected L2 orderbook and stream staleness snapshot."""
        now_ts = now_epoch if now_epoch is not None else time.time()
        with self._lock:
            msg_age = (now_ts - self._last_ws_msg_epoch) if self._last_ws_msg_epoch is not None else None
            book_age = (now_ts - self._last_book_epoch) if self._last_book_epoch is not None else None
            return {
                "best_bid": self._bid,
                "best_ask": self._ask,
                "spread_usd": self._spread_usd,
                "spread_bps": self._spread_bps,
                "obi_top5": self._obi_top5,
                "mark_price": self._mark_price,
                "latest_price": self._latest_price,
                "last_msg_age_sec": round(msg_age, 2) if msg_age is not None else None,
                "last_book_age_sec": round(book_age, 2) if book_age is not None else None,
                "ws_connected": self._ws_connected,
                "consecutive_healthy_frames": self._consecutive_healthy_frames,
                "total_reconnects": self._total_reconnects,
            }

    def is_ws_healthy(
        self,
        stale_seconds: float = 15.0,
        min_healthy_frames: int = 2,
        now_epoch: Optional[float] = None,
    ) -> bool:
        """Return True only when WS is connected, fresh, and delivered consecutive healthy frames."""
        now_ts = now_epoch if now_epoch is not None else time.time()
        with self._lock:
            if not self._ws_connected or self._last_ws_msg_epoch is None:
                return False
            if (now_ts - self._last_ws_msg_epoch) > stale_seconds:
                return False
            return self._consecutive_healthy_frames >= min_healthy_frames

    def check_spread_gate(
        self,
        max_spread_bps: float = 5.0,
        max_book_age_sec: float = 5.0,
        now_epoch: Optional[float] = None,
    ) -> Tuple[bool, str, Dict[str, Any]]:
        """Pre-trade L2 orderbook spread & staleness guard.

        Returns (allowed, reason, snapshot).
        """
        snap = self.get_microstructure_snapshot(now_epoch=now_epoch)
        book_age = snap.get("last_book_age_sec")
        bid = float(snap.get("best_bid") or 0.0)
        ask = float(snap.get("best_ask") or 0.0)
        spread_bps = float(snap.get("spread_bps") or 0.0)

        if book_age is None or bid <= 0 or ask <= 0 or ask < bid:
            return False, "SPREAD_GATE_BLOCKED: L2 orderbook unavailable or invalid.", snap
        if book_age > max_book_age_sec:
            return (
                False,
                f"SPREAD_GATE_BLOCKED: L2 orderbook stale ({book_age:.1f}s > {max_book_age_sec:.1f}s).",
                snap,
            )
        if spread_bps > max_spread_bps:
            return (
                False,
                f"SPREAD_GATE_BLOCKED: spread too wide ({spread_bps:.2f} bps > {max_spread_bps:.2f} bps, "
                f"bid={bid:.2f}, ask={ask:.2f}).",
                snap,
            )
        return True, f"SPREAD_OK ({spread_bps:.2f} bps, obi_top5={snap['obi_top5']:+.2f})", snap

    def is_candle_complete(self, timestamp_epoch: int, timeframe: str = "5m") -> bool:
        """Check whether a candle starting at timestamp_epoch has completed.
        
        A candle is complete if the current forming bar timestamp has strictly advanced past it.
        """
        interval_sec = 300 if timeframe == "5m" else (60 if timeframe == "1m" else 900)
        with self._lock:
            forming = self._forming_1m_start_ts if timeframe == "1m" else self._current_forming_start_ts
            if forming is None:
                return False
            return (timestamp_epoch + interval_sec) <= forming

    def get_readiness(self) -> SystemReadiness:
        """Evaluate and return full system readiness report."""
        with self._lock:
            max_staleness_sec = getattr(self.cfg, "max_staleness_seconds", 120)
            is_stale = False
            if self._running and self._last_update_ts and self._ws_connected and not self._completed_5m.empty:
                if (datetime.now(timezone.utc) - self._last_update_ts).total_seconds() > max_staleness_sec:
                    is_stale = True

            return evaluate_system_readiness(
                df_5m=self._completed_5m.copy(),
                is_ws_connected=self._ws_connected,
                is_feed_running=self._running,
                is_bootstrapping=self._is_bootstrapping,
                is_stale=is_stale,
                cfg=self.cfg,
            )

    def get_status(self) -> Dict[str, Any]:
        now_ts = time.time()
        with self._lock:
            max_staleness_sec = getattr(self.cfg, "max_staleness_seconds", 120)
            is_stale = False
            if self._running and self._last_update_ts and self._ws_connected and not self._completed_5m.empty:
                if (datetime.now(timezone.utc) - self._last_update_ts).total_seconds() > max_staleness_sec:
                    is_stale = True
            msg_age = round(now_ts - self._last_ws_msg_epoch, 2) if self._last_ws_msg_epoch is not None else None
            ws_healthy = bool(self._ws_connected and msg_age is not None and msg_age <= 15.0 and self._consecutive_healthy_frames >= 2)

            readiness = evaluate_system_readiness(
                df_5m=self._completed_5m.copy(),
                is_ws_connected=self._ws_connected,
                is_feed_running=self._running,
                is_bootstrapping=self._is_bootstrapping,
                is_stale=is_stale,
                cfg=self.cfg,
            )
            return {
                "symbol": self.symbol,
                "product_id": self.product_id,
                "is_running": self._running,
                "ws_connected": self._ws_connected,
                "is_connected": self._ws_connected,
                "feed_mode": "WS" if ws_healthy else "REST_FALLBACK",
                "last_msg_age_sec": msg_age,
                "rest_connected": self._rest_connected,
                "readiness": readiness.to_dict(),
                "readiness_state": readiness.state.value,
                "is_ready": readiness.is_ready,
                "latest_price": self._latest_price,
                "mark_price": self._mark_price,
                "bid": self._bid,
                "ask": self._ask,
                "spread_usd": self._spread_usd,
                "spread_bps": self._spread_bps,
                "obi_top5": self._obi_top5,
                "volume_24h": self._volume_24h,
                "completed_1m_bars": len(self._completed_1m),
                "completed_5m_bars": len(self._completed_5m),
                "completed_15m_bars": len(self._completed_15m),
                "last_update": self._last_update_ts.isoformat() if self._last_update_ts else None,
                "last_candle_completed": self._last_candle_completed_ts.isoformat() if self._last_candle_completed_ts else None,
                "reconnect_attempts": self._reconnect_attempts,
                "total_reconnects": self._total_reconnects,
                "last_error": self._last_error,
                "ws_url": self.ws_url,
                "rest_url": self.rest_url,
            }

    # -------------------------------------------------------------------------
    # Validation & Diagnostics
    # -------------------------------------------------------------------------

    def validate_product(self) -> Tuple[bool, Optional[str]]:
        """Validate with Delta Exchange REST API that the symbol and product ID match."""
        url = f"{self.rest_url}/v2/products"
        try:
            resp = requests.get(url, params={"symbol": self.symbol}, timeout=10)
            if resp.status_code != 200:
                return False, f"HTTP {resp.status_code} querying products"
            payload = resp.json()
            products = payload.get("result", []) if isinstance(payload, dict) else payload
            for p in products:
                if str(p.get("symbol", "")).upper() == self.symbol:
                    actual_id = int(p.get("id", 0))
                    if self.product_id != 0 and actual_id != self.product_id:
                        return False, f"Product ID mismatch: expected {self.product_id}, exchange reported {actual_id}."
                    logger.info("Validated %s on Delta Exchange (Product ID: %d, Contract: %s).", self.symbol, actual_id, p.get("contract_type"))
                    return True, None
            return False, f"Symbol '{self.symbol}' not found in Delta Exchange product catalog."
        except Exception as exc:
            return False, f"Network error during product validation: {exc}"

    # -------------------------------------------------------------------------
    # Internal Async Worker
    # -------------------------------------------------------------------------

    def _run_async_loop(self) -> None:
        """Run asyncio event loop in dedicated background thread."""
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        try:
            self._loop.run_until_complete(self._websocket_supervision_loop())
        except (RuntimeError, asyncio.CancelledError):
            pass
        finally:
            try:
                # Cancel all remaining tasks
                pending = asyncio.all_tasks(self._loop)
                for task in pending:
                    task.cancel()
                if pending:
                    self._loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
                self._loop.close()
            except Exception:
                pass

    def _backfill_5m_gap(self) -> int:
        """Backfill any missed completed 5m bars via REST after a WebSocket reconnect."""
        lookback = max(120, min(self._bootstrap_lookback, 1500))
        try:
            fresh_df = fetch_5m_candles(self.symbol, lookback_candles=lookback)
            if fresh_df.empty:
                return 0
            added = 0
            with self._lock:
                if self._completed_5m.empty:
                    self._completed_5m = fresh_df.copy()
                    added = len(fresh_df)
                else:
                    existing_idx = self._completed_5m.index
                    missing = fresh_df[~fresh_df.index.isin(existing_idx)]
                    if not missing.empty:
                        self._completed_5m = pd.concat([self._completed_5m, missing]).sort_index()
                        added = len(missing)
                if len(self._completed_5m) > 1500:
                    self._completed_5m = self._completed_5m.iloc[-1500:]
                self._completed_15m = resample_to_15m(self._completed_5m)
                self._rest_connected = True
            if added:
                logger.info("REST gap-fill merged %d missing 5m bar(s) after WS reconnect.", added)
            return added
        except Exception as exc:
            logger.warning("REST gap-fill after WS reconnect failed: %s", exc)
            return 0

    async def _websocket_supervision_loop(self) -> None:
        """Supervises WebSocket connection with automatic exponential backoff reconnection."""
        backoff = 1.0
        max_backoff = 30.0

        while self._running:
            try:
                logger.info("Connecting to Delta WebSocket: %s", self.ws_url)
                async with websockets.connect(
                    self.ws_url,
                    ping_interval=20,
                    ping_timeout=10,
                    open_timeout=10,
                ) as ws:
                    with self._lock:
                        is_reconnect = self._has_connected_once
                        self._has_connected_once = True
                        self._ws_connected = True
                        self._last_error = None
                        self._reconnect_attempts = 0
                        self._consecutive_healthy_frames = 0
                        if is_reconnect:
                            self._total_reconnects += 1
                    backoff = 1.0
                    logger.info("Connected to Delta WebSocket. Subscribing to channels for %s...", self.symbol)

                    # Send subscription payload (l2_orderbook deprecated Oct 31 2026 on old endpoint;
                    # top-5 depth uses REST /v2/l2orderbook/{symbol}?depth=5 alongside WS v2/ticker quotes)
                    sub_msg = {
                        "type": "subscribe",
                        "payload": {
                            "channels": [
                                {"name": "v2/ticker", "symbols": [self.symbol]},
                                {"name": "candlestick_1m", "symbols": [self.symbol]},
                                {"name": "candlestick_5m", "symbols": [self.symbol]},
                                {"name": "all_trades", "symbols": [self.symbol]},
                            ]
                        },
                    }
                    await ws.send(json.dumps(sub_msg))

                    if is_reconnect:
                        await asyncio.to_thread(self._backfill_5m_gap)

                    while self._running:
                        try:
                            raw_msg = await asyncio.wait_for(ws.recv(), timeout=20.0)
                            self._handle_raw_message(raw_msg)
                        except asyncio.TimeoutError:
                            # Send manual heartbeat ping if quiet
                            await ws.send(json.dumps({"type": "ping"}))

            except (websockets.ConnectionClosed, OSError, Exception) as exc:
                with self._lock:
                    self._ws_connected = False
                    self._consecutive_healthy_frames = 0
                    self._reconnect_attempts += 1
                    self._last_error = f"WebSocket connection drop: {exc}"

                if not self._running:
                    break

                logger.warning(
                    "WebSocket disconnected (%s). Reconnecting in %.1fs (attempt #%d)...",
                    exc,
                    backoff,
                    self._reconnect_attempts,
                )
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2.0, max_backoff)

    def refresh_l2_orderbook_rest(self, depth: int = 5) -> bool:
        """Fetch top-N L2 orderbook snapshot via REST /v2/l2orderbook/{symbol}?depth=N."""
        url = f"{self.rest_url}/v2/l2orderbook/{self.symbol}"
        try:
            resp = requests.get(url, params={"depth": int(depth)}, timeout=5)
            if resp.status_code != 200:
                logger.debug("REST L2 orderbook HTTP %s for %s", resp.status_code, self.symbol)
                return False
            payload = resp.json()
            result = payload.get("result") if isinstance(payload, dict) else None
            if not isinstance(result, dict):
                return False
            result.setdefault("symbol", self.symbol)
            self._process_l2_orderbook(result)
            return True
        except Exception as exc:
            logger.debug("REST L2 orderbook refresh failed for %s: %s", self.symbol, exc)
            return False

    def _handle_raw_message(self, raw_msg: str, now_epoch: Optional[float] = None) -> None:
        """Parse incoming WebSocket JSON messages."""
        try:
            data = json.loads(raw_msg)
        except json.JSONDecodeError:
            return
        if not isinstance(data, dict):
            return

        now_ts = now_epoch if now_epoch is not None else time.time()
        msg_type = data.get("type")
        channel = data.get("channel") or msg_type

        if msg_type == "error":
            err_msg = str(data.get("message") or data)
            with self._lock:
                self._last_error = f"WS error: {err_msg}"
            logger.warning("Delta WebSocket error frame: %s", err_msg)
            return

        # Update stream liveness on any valid non-error JSON message from the exchange
        with self._lock:
            self._last_ws_msg_epoch = now_ts
            if msg_type not in ("subscriptions",):
                self._consecutive_healthy_frames += 1

        if msg_type in ("pong", "ping", "heartbeat", "subscriptions"):
            return

        # 1. 5m Candlestick Update
        if msg_type == "candlestick_5m" or channel == "candlestick_5m":
            self._process_candlestick_5m(data)

        # 2. 1m Candlestick Update
        elif msg_type == "candlestick_1m" or channel == "candlestick_1m":
            self._process_candlestick_1m(data)

        # 3. L2 Orderbook Update
        elif msg_type == "l2_orderbook" or channel == "l2_orderbook":
            self._process_l2_orderbook(data, now_epoch=now_ts)

        # 4. Ticker Update
        elif msg_type == "v2/ticker" or channel == "v2/ticker":
            self._process_ticker(data)

        # 5. Trades Update
        elif msg_type == "all_trades" or channel == "all_trades":
            self._process_trade(data)

    def _process_candlestick_1m(self, data: Dict[str, Any]) -> None:
        """Process incoming 1m candlestick payload from Delta WebSocket."""
        if str(data.get("symbol", "")).upper() != self.symbol:
            return
        start_time_raw = data.get("candle_start_time")
        if start_time_raw is None:
            return
        start_ts = int(start_time_raw) // 1_000_000
        bar_dict = {
            "timestamp": pd.to_datetime(start_ts, unit="s", utc=True),
            "Open": float(data.get("open", 0.0)),
            "High": float(data.get("high", 0.0)),
            "Low": float(data.get("low", 0.0)),
            "Close": float(data.get("close", 0.0)),
            "Volume": float(data.get("volume", 0.0)),
            "start_ts": start_ts,
        }
        with self._lock:
            if self._forming_1m_start_ts is not None and start_ts > self._forming_1m_start_ts:
                prev_bar = self._forming_1m_bar
                if prev_bar:
                    prev_ts = prev_bar["timestamp"]
                    new_row = pd.DataFrame([{
                        "Open": prev_bar["Open"],
                        "High": prev_bar["High"],
                        "Low": prev_bar["Low"],
                        "Close": prev_bar["Close"],
                        "Volume": prev_bar["Volume"],
                    }], index=[prev_ts])
                    new_row.index.name = "timestamp"
                    if self._completed_1m.empty:
                        self._completed_1m = new_row
                    elif prev_ts not in self._completed_1m.index:
                        self._completed_1m = pd.concat([self._completed_1m, new_row]).sort_index()
                    if len(self._completed_1m) > 1500:
                        self._completed_1m = self._completed_1m.iloc[-1500:]
            self._forming_1m_start_ts = start_ts
            self._forming_1m_bar = bar_dict

    @staticmethod
    def _parse_book_side(levels: Any) -> List[Tuple[float, float]]:
        parsed: List[Tuple[float, float]] = []
        if not isinstance(levels, list):
            return parsed
        for lvl in levels:
            try:
                if isinstance(lvl, dict):
                    px = float(lvl.get("limit_price") or lvl.get("price") or 0.0)
                    sz = float(lvl.get("size") or lvl.get("qty") or 0.0)
                elif isinstance(lvl, (list, tuple)) and len(lvl) >= 2:
                    px = float(lvl[0])
                    sz = float(lvl[1])
                else:
                    continue
                if px > 0 and sz >= 0:
                    parsed.append((px, sz))
            except (ValueError, TypeError):
                continue
        return parsed

    def _process_l2_orderbook(self, data: Dict[str, Any], now_epoch: Optional[float] = None) -> None:
        """Process L2 orderbook snapshot to update spread_bps and top-5 orderbook imbalance."""
        if str(data.get("symbol", "")).upper() != self.symbol:
            return
        bids = sorted(self._parse_book_side(data.get("buy") or data.get("bids")), key=lambda x: x[0], reverse=True)
        asks = sorted(self._parse_book_side(data.get("sell") or data.get("asks")), key=lambda x: x[0])
        if not bids or not asks:
            return
        best_bid = bids[0][0]
        best_ask = asks[0][0]
        if best_ask < best_bid:
            return
        mid = 0.5 * (best_bid + best_ask)
        spread_usd = best_ask - best_bid
        spread_bps = (spread_usd / mid * 10_000.0) if mid > 0 else 0.0
        bid_vol5 = sum(sz for _, sz in bids[:5])
        ask_vol5 = sum(sz for _, sz in asks[:5])
        denom = bid_vol5 + ask_vol5
        obi_top5 = ((bid_vol5 - ask_vol5) / denom) if denom > 1e-12 else 0.0
        now_ts = now_epoch if now_epoch is not None else time.time()

        with self._lock:
            self._bid = best_bid
            self._ask = best_ask
            self._spread_usd = round(spread_usd, 4)
            self._spread_bps = round(spread_bps, 3)
            self._obi_top5 = round(obi_top5, 4)
            self._last_book_epoch = now_ts
            self._last_update_ts = datetime.now(timezone.utc)

    def _process_candlestick_5m(self, data: Dict[str, Any]) -> None:
        """Process incoming 5m candlestick payload from Delta WebSocket."""
        # Check symbol match
        if str(data.get("symbol", "")).upper() != self.symbol:
            return

        start_time_raw = data.get("candle_start_time")
        if start_time_raw is None:
            return

        # Delta candle_start_time is in microseconds
        start_ts = int(start_time_raw) // 1_000_000
        opn = float(data.get("open", 0.0))
        high = float(data.get("high", 0.0))
        low = float(data.get("low", 0.0))
        close = float(data.get("close", 0.0))
        vol = float(data.get("volume", 0.0))

        bar_dict = {
            "timestamp": pd.to_datetime(start_ts, unit="s", utc=True),
            "Open": opn,
            "High": high,
            "Low": low,
            "Close": close,
            "Volume": vol,
            "start_ts": start_ts,
        }

        candle_to_dispatch: Optional[Tuple[pd.DataFrame, pd.DataFrame, Dict[str, Any]]] = None

        with self._lock:
            # Check if forming bar start timestamp has advanced
            if self._current_forming_start_ts is not None and start_ts > self._current_forming_start_ts:
                # The previous forming bar has officially completed!
                prev_bar = self._current_forming_bar
                if prev_bar:
                    prev_ts = prev_bar["timestamp"]
                    # Append completed bar to self._completed_5m if not already present
                    new_row = pd.DataFrame([{
                        "Open": prev_bar["Open"],
                        "High": prev_bar["High"],
                        "Low": prev_bar["Low"],
                        "Close": prev_bar["Close"],
                        "Volume": prev_bar["Volume"],
                    }], index=[prev_ts])
                    new_row.index.name = "timestamp"

                    if self._completed_5m.empty:
                        self._completed_5m = new_row
                    elif prev_ts not in self._completed_5m.index:
                        self._completed_5m = pd.concat([self._completed_5m, new_row]).sort_index()

                    # Keep last 1500 completed candles in memory (supports 1200-bar 1h vol / ADX warmup)
                    if len(self._completed_5m) > 1500:
                        self._completed_5m = self._completed_5m.iloc[-1500:]

                    # Update 15m resampled candles
                    self._completed_15m = resample_to_15m(self._completed_5m)
                    self._last_candle_completed_ts = datetime.now(timezone.utc)
                    logger.info("New 5m completed candle finalized: %s Close=$%.2f Vol=%.0f", prev_ts, prev_bar["Close"], prev_bar["Volume"])

                    candle_to_dispatch = (self._completed_5m.copy(), self._completed_15m.copy(), dict(prev_bar))

            # Update currently forming bar cache
            self._current_forming_start_ts = start_ts
            self._current_forming_bar = bar_dict
            self._latest_price = close
            self._last_update_ts = datetime.now(timezone.utc)

        # Dispatch completed candle callbacks outside lock
        if candle_to_dispatch:
            df5, df15, bar_info = candle_to_dispatch
            for cb in self._candle_callbacks:
                try:
                    cb(df5, df15, bar_info)
                except Exception as exc:
                    logger.error("Error in candle callback: %s", exc, exc_info=True)

    def _process_ticker(self, data: Dict[str, Any]) -> None:
        """Process real-time ticker data."""
        if str(data.get("symbol", "")).upper() != self.symbol:
            return

        with self._lock:
            mark = float(data.get("mark_price", 0.0) or 0.0)
            close = float(data.get("close", 0.0) or mark or self._latest_price)
            if mark > 0:
                self._mark_price = mark
            if close > 0:
                self._latest_price = close
            quotes = data.get("quotes") or {}
            q_bid = float(quotes.get("best_bid") or data.get("best_bid") or 0.0)
            q_ask = float(quotes.get("best_ask") or data.get("best_ask") or 0.0)
            if q_bid > 0 and q_ask >= q_bid and self._last_book_epoch is None:
                self._bid = q_bid
                self._ask = q_ask
                mid = 0.5 * (q_bid + q_ask)
                self._spread_usd = round(q_ask - q_bid, 4)
                self._spread_bps = round((q_ask - q_bid) / mid * 10_000.0, 3) if mid > 0 else 0.0
            self._volume_24h = float(data.get("volume") or data.get("volume_24h") or 0.0)
            self._last_update_ts = datetime.now(timezone.utc)
            price = self._latest_price
            ticker_copy = {
                "price": price,
                "mark_price": self._mark_price,
                "bid": self._bid,
                "ask": self._ask,
                "spread_bps": self._spread_bps,
                "obi_top5": self._obi_top5,
                "volume_24h": self._volume_24h,
            }

        for cb in self._tick_callbacks:
            try:
                cb(price, ticker_copy)
            except Exception as exc:
                logger.debug("Error in tick callback: %s", exc)

    def _process_trade(self, data: Dict[str, Any]) -> None:
        """Process trade events."""
        if str(data.get("symbol", "")).upper() != self.symbol:
            return
        price_val = data.get("price")
        if price_val is not None:
            try:
                p = float(price_val)
                with self._lock:
                    self._latest_price = p
                    self._last_update_ts = datetime.now(timezone.utc)
                for cb in self._tick_callbacks:
                    try:
                        cb(p, {"price": p, "trade": True})
                    except Exception as exc:
                        logger.debug("Error in trade tick callback: %s", exc)
            except (ValueError, TypeError):
                pass
