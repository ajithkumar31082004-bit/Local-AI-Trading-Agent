"""Configuration for the standalone Delta Exchange India trading bot.

Loads settings from environment variables with safe defaults.
All secrets must come from .env (never committed).
"""
import os
from dataclasses import dataclass, field
from typing import Optional


@dataclass(frozen=True)
class Settings:
    # Delta Exchange India API
    delta_base_url: str = "https://api.india.delta.exchange"
    delta_ws_url: str = "wss://socket.india.delta.exchange"
    delta_api_key: str = ""
    delta_api_secret: str = ""

    # Trading mode
    trading_mode: str = "PAPER"  # PAPER or LIVE
    dry_run: bool = True  # If True, no real orders are placed

    # Instrument
    product_id: int = 131253
    symbol: str = "XAUTUSD"
    contract_size_xaut: float = 0.001  # 1 Lot = 0.001 XAUT
    leverage: int = 100
    fee_bps: float = 1.0  # 0.01% = 1 bp

    # Timeframe
    timeframe: str = "5m"
    timezone: str = "Asia/Kolkata"

    # Strategy: 20 EMA Dip & Reclaim (default)
    ema_fast: int = 20
    ema_slow: int = 50
    anti_chop_lookback: int = 12
    anti_chop_max_crosses: int = 3
    trade_direction: str = "SHORT_ONLY"  # LONG_ONLY | SHORT_ONLY | BOTH

    # EMA9 Candle Cross Strategy (alternative)
    ema_period: int = 9
    min_ema9_cross_buffer: float = 0.35
    emergency_sl_usd: float = 10.0
    strategy_type: str = "EMA9_CANDLE_CROSS"  # EMA_20_DIP_RECLAIM | EMA9_CANDLE_CROSS

    # Risk / Sizing
    risk_pct_per_trade: float = 0.5  # 0.5% of equity per trade
    max_trades_per_day: int = 2
    stop_on_win: bool = True  # Stop after first winning trade
    rr_ratio: float = 2.5  # Risk:Reward 1:2.5

    # SL buffer (price offset from wick)
    sl_buffer_long: float = 1.50  # $ below low for longs
    sl_buffer_short: float = 2.00  # $ above high for shorts

    # Session / Daily reset
    daily_reset_utc_hour: int = 0  # 00:00 UTC = 05:30 IST
    session_start_ist: str = "09:00"
    session_end_ist: str = "23:30"
    no_entry_after_open_min: int = 45
    last_entry_time_ist: str = "22:00"

    # Polling / Loop
    poll_interval_seconds: int = 2  # How often to check for closed candle
    candle_lookback: int = 200  # Candles to fetch for indicators

    # Logging
    log_level: str = "INFO"
    log_file: Optional[str] = "logs/bot.log"

    # Extended settings (not from env by default)
    account_balance: float = field(default=10000.0)
    default_lot_size: int = field(default=10)
    min_time_between_trades_minutes: int = field(default=5)
    state_file: str = field(default="state/daily_state.json")

    @classmethod
    def from_env(cls) -> "Settings":
        """Create settings from environment variables."""
        return cls(
            delta_base_url=os.getenv("DELTA_BASE_URL", "https://api.india.delta.exchange"),
            delta_ws_url=os.getenv("DELTA_WS_URL", "wss://socket.india.delta.exchange"),
            delta_api_key=os.getenv("DELTA_API_KEY", ""),
            delta_api_secret=os.getenv("DELTA_API_SECRET", ""),
            trading_mode=os.getenv("TRADING_MODE", "PAPER").upper(),
            dry_run=os.getenv("DRY_RUN", "true").lower() == "true",
            product_id=int(os.getenv("PRODUCT_ID", "131253")),
            symbol=os.getenv("SYMBOL", "XAUTUSD"),
            contract_size_xaut=float(os.getenv("CONTRACT_SIZE_XAUT", "0.001")),
            leverage=int(os.getenv("LEVERAGE", "100")),
            fee_bps=float(os.getenv("FEE_BPS", "1.0")),
            timeframe=os.getenv("TIMEFRAME", "5m"),
            timezone=os.getenv("TIMEZONE", "Asia/Kolkata"),
            ema_fast=int(os.getenv("EMA_FAST", "20")),
            ema_slow=int(os.getenv("EMA_SLOW", "50")),
            anti_chop_lookback=int(os.getenv("ANTI_CHOP_LOOKBACK", "12")),
            anti_chop_max_crosses=int(os.getenv("ANTI_CHOP_MAX_CROSSES", "3")),
            trade_direction=os.getenv("TRADE_DIRECTION", "SHORT_ONLY").upper(),
            ema_period=int(os.getenv("EMA_PERIOD", "9")),
            min_ema9_cross_buffer=float(os.getenv("MIN_EMA9_CROSS_BUFFER", "0.35")),
            emergency_sl_usd=float(os.getenv("EMERGENCY_SL_USD", "10.0")),
            strategy_type=os.getenv("STRATEGY_TYPE", "EMA9_CANDLE_CROSS"),
            risk_pct_per_trade=float(os.getenv("RISK_PCT_PER_TRADE", "0.5")),
            max_trades_per_day=int(os.getenv("MAX_TRADES_PER_DAY", "2")),
            stop_on_win=os.getenv("STOP_ON_WIN", "true").lower() == "true",
            rr_ratio=float(os.getenv("RR_RATIO", "2.5")),
            sl_buffer_long=float(os.getenv("SL_BUFFER_LONG", "1.50")),
            sl_buffer_short=float(os.getenv("SL_BUFFER_SHORT", "2.00")),
            daily_reset_utc_hour=int(os.getenv("DAILY_RESET_UTC_HOUR", "0")),
            session_start_ist=os.getenv("SESSION_START_IST", "09:00"),
            session_end_ist=os.getenv("SESSION_END_IST", "23:30"),
            no_entry_after_open_min=int(os.getenv("NO_ENTRY_AFTER_OPEN_MIN", "45")),
            last_entry_time_ist=os.getenv("LAST_ENTRY_TIME_IST", "22:00"),
            poll_interval_seconds=int(os.getenv("POLL_INTERVAL_SECONDS", "2")),
            candle_lookback=int(os.getenv("CANDLE_LOOKBACK", "200")),
            log_level=os.getenv("LOG_LEVEL", "INFO"),
            log_file=os.getenv("LOG_FILE", "logs/bot.log"),
        )

    @property
    def api_endpoint(self) -> str:
        return self.delta_base_url

    def validate(self) -> list[str]:
        """Validate settings and return list of errors."""
        errors = []
        if self.trading_mode not in ("PAPER", "LIVE"):
            errors.append(f"TRADING_MODE must be PAPER or LIVE, got {self.trading_mode}")
        if self.trading_mode == "LIVE" and not self.delta_api_key:
            errors.append("DELTA_API_KEY required for LIVE mode")
        if self.trading_mode == "LIVE" and not self.delta_api_secret:
            errors.append("DELTA_API_SECRET required for LIVE mode")
        if self.risk_pct_per_trade <= 0 or self.risk_pct_per_trade > 10:
            errors.append("RISK_PCT_PER_TRADE must be between 0 and 10")
        if self.max_trades_per_day <= 0:
            errors.append("MAX_TRADES_PER_DAY must be positive")
        if self.rr_ratio <= 1:
            errors.append("RR_RATIO must be > 1")
        if self.strategy_type not in ("EMA_20_DIP_RECLAIM", "EMA9_CANDLE_CROSS"):
            errors.append(f"STRATEGY_TYPE must be EMA_20_DIP_RECLAIM or EMA9_CANDLE_CROSS, got {self.strategy_type}")
        if self.ema_period <= 0:
            errors.append("EMA_PERIOD must be positive")
        if self.min_ema9_cross_buffer < 0:
            errors.append("MIN_EMA9_CROSS_BUFFER must be non-negative")
        if self.emergency_sl_usd <= 0:
            errors.append("EMERGENCY_SL_USD must be positive")
        return errors


# Global settings instance
settings = Settings.from_env()