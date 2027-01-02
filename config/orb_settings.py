"""Configuration for the XAUTUSD ORB + EMA20 + Volume assistant."""
from dataclasses import dataclass, field
from pathlib import Path
import os
from typing import Optional
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")

def _float(name: str, default: float) -> float:
    try: return float(os.getenv(name, str(default)))
    except (TypeError, ValueError): return default

def _int(name: str, default: int) -> int:
    try: return int(os.getenv(name, str(default)))
    except (TypeError, ValueError): return default

class ConfigurationError(ValueError):
    """Raised when application or trading mode configuration fails validation."""
    pass


@dataclass(frozen=True)
class ORBSettings:
    strategy_type: str = os.getenv("STRATEGY_TYPE", "TREND_FOLLOWING").upper()
    symbol: str = os.getenv("ORB_SYMBOL", "XAUTUSD")
    mode: str = os.getenv("TRADING_MODE", os.getenv("ORB_MODE", "PAPER")).upper()
    live_trading_enabled: bool = os.getenv("LIVE_TRADING_ENABLED", "false").lower() == "true"
    paper_trading_acknowledged: str = os.getenv("PAPER_TRADING_ACKNOWLEDGED", "YES").upper()
    live_trading_acknowledged: str = os.getenv("LIVE_TRADING_ACKNOWLEDGED", os.getenv("ORB_LIVE_TRADING_ACKNOWLEDGED", "NO")).upper()
    paper_initial_equity: float = _float("PAPER_INITIAL_EQUITY", 10000.0)
    kill_switch_active: bool = os.getenv("EMERGENCY_KILL_SWITCH", "false").lower() == "true"
    timezone: str = os.getenv("ORB_TIMEZONE", "Asia/Kolkata")
    session_start: str = os.getenv("ORB_SESSION_START", "09:00")
    session_end: str = os.getenv("ORB_SESSION_END", "23:30")
    no_entry_minutes_after_open: int = _int("ORB_NO_ENTRY_MINUTES_AFTER_OPEN", 45)
    last_entry_time: str = os.getenv("ORB_LAST_ENTRY_TIME", "22:00")
    skip_weekends: bool = os.getenv("ORB_SKIP_WEEKENDS", "false").lower() == "true"
    cooldown_bars_after_loss: int = _int("ORB_COOLDOWN_BARS_AFTER_LOSS", 6)
    daily_loss_limit_r: float = _float("ORB_DAILY_LOSS_LIMIT_R", 2.0)
    use_regime_filter: bool = os.getenv("USE_REGIME_FILTER", "false").lower() == "true"
    # Trend-following entries must agree with the last completed 1h EMA trend.
    trend_require_1h_alignment: bool = os.getenv("TREND_REQUIRE_1H_ALIGNMENT", "true").lower() == "true"
    trend_min_completed_1h_bars: int = _int("TREND_MIN_COMPLETED_1H_BARS", 12)
    trend_1h_lookback_candles: int = _int("TREND_1H_LOOKBACK_CANDLES", 1200)
    # Completed-hour ADX must confirm trend strength on every trend-following
    # entry. This floor is not gated by USE_REGIME_FILTER.
    trend_min_1h_adx: float = _float("TREND_MIN_1H_ADX", 22.0)
    # Ceiling on completed-1h ADX. 0 disables it. Feature analysis of 65
    # live-config trades showed 1h ADX > 32 lost -16.2R (19% WR) while
    # <= 32 made +10.8R (56% WR): entries at extreme trend strength are late.
    # Threshold sweep (28/30/32/34) put 30-32 on a plateau; 32 is the best
    # full-period value (+10.31R, PF 1.50, 56.1% WR over 41 trades).
    trend_max_1h_adx: float = _float("TREND_MAX_1H_ADX", 32.0)
    # Continuation bar must clear average volume (history losses often had <1.0x HTF vol).
    trend_min_vol_ratio: float = _float("TREND_MIN_VOL_RATIO", 1.0)
    # Require 15m +DI/-DI momentum agreement with EMA stack (filters early reversals).
    trend_require_15m_di: bool = os.getenv("TREND_REQUIRE_15M_DI", "true").lower() == "true"
    # ORB live history stopped out hard without HTF confirmation; require it by default.
    orb_require_1h_trend: bool = os.getenv("ORB_REQUIRE_1H_TREND", "true").lower() == "true"
    min_15m_adx: float = _float("MIN_15M_ADX", 22.0)
    min_ema_separation_atr: float = _float("MIN_EMA_SEPARATION_ATR", 0.3)
    min_stop_distance_atr: float = _float("MIN_STOP_DISTANCE_ATR", 1.0)
    max_friction_to_risk_ratio: float = _float("MAX_FRICTION_TO_RISK_RATIO", 0.25)
    # Hard ceiling on LIVE/ALERT lot count (Excel Nov 24 used 4 lots into cascading losses).
    max_live_lots: int = _int("ORB_MAX_LIVE_LOTS", 2)
    # Multi-Strategy Parameters
    bb_period: int = _int("BB_PERIOD", 20)
    bb_std: float = _float("BB_STD", 2.0)
    rsi_period: int = _int("RSI_PERIOD", 14)
    rsi_oversold: float = _float("RSI_OVERSOLD", 30.0)
    rsi_overbought: float = _float("RSI_OVERBOUGHT", 70.0)
    bb_trend_max_adx: float = _float("BB_TREND_MAX_ADX", 25.0)
    atr_compression_lookback: int = _int("ATR_COMPRESSION_LOOKBACK", 20)
    atr_compression_ratio: float = _float("ATR_COMPRESSION_RATIO", 0.85)
    liquidity_sweep_lookback: int = _int("LIQUIDITY_SWEEP_LOOKBACK", 20)
    liquidity_sweep_min_buffer_atr: float = _float("LIQUIDITY_SWEEP_MIN_BUFFER_ATR", 0.1)
    # Raised from 0.65 after live book showed quality≈0.70 weak-ADX losers still filling.
    min_signal_quality_score: float = _float("MIN_SIGNAL_QUALITY_SCORE", 0.75)
    orb_minutes: int = _int("ORB_MINUTES", 15)
    ema_period: int = _int("ORB_EMA_PERIOD", 20)
    ema_fast_period: int = _int("ORB_EMA_FAST_PERIOD", 20)
    ema_slow_period: int = _int("ORB_EMA_SLOW_PERIOD", 50)
    volume_period: int = _int("ORB_VOLUME_PERIOD", 20)
    max_ema_crosses: int = _int("ORB_MAX_EMA_CROSSES", 2)
    max_extension_atr: float = _float("ORB_MAX_EXTENSION_ATR", 1.0)
    atr_period: int = _int("ORB_ATR_PERIOD", 14)
    retest_tolerance: float = _float("ORB_RETEST_TOLERANCE", 0.15)
    rejection_wick_body_ratio: float = _float("ORB_REJECTION_WICK_BODY_RATIO", 1.0)
    max_bars_after_breakout: int = _int("ORB_MAX_BARS_AFTER_BREAKOUT", 12)
    stop_buffer: float = _float("ORB_STOP_BUFFER", 0.05)
    target_r: float = _float("ORB_TARGET_R", 2.0)
    risk_pct: float = _float("ORB_MAX_RISK_PCT", 0.5)
    daily_loss_limit_pct: float = _float("ORB_DAILY_LOSS_LIMIT_PCT", 1.5)
    max_trades_per_day: int = _int("ORB_MAX_TRADES_PER_DAY", 1)
    cooldown_after_loss_minutes: int = _int("ORB_LOSS_COOLDOWN_MINUTES", 60)
    contract_size_xaut: float = _float("ORB_CONTRACT_SIZE_XAUT", 0.001)
    lot_increment: int = _int("ORB_LOT_INCREMENT", 1)
    leverage: float = _float("ORB_LEVERAGE", 2.0)
    fee_pct_per_side: float = _float("ORB_FEE_PCT_PER_SIDE", 0.012)
    spread_pct_round_trip: float = _float("ORB_SPREAD_PCT_ROUND_TRIP", 0.005)
    slippage_pct_round_trip: float = _float("ORB_SLIPPAGE_PCT_ROUND_TRIP", 0.005)
    max_margin_pct_equity: float = _float("ORB_MAX_MARGIN_PCT_EQUITY", 10.0)
    maker_fee_pct: float = _float("DELTA_MAKER_FEE_PCT", 0.01)
    taker_fee_pct: float = _float("DELTA_TAKER_FEE_PCT", 0.05)
    gst_rate_pct: float = _float("DELTA_GST_RATE_PCT", 18.0)
    fee_scenario: str = os.getenv("DELTA_FEE_SCENARIO", "MAKER_MAKER").upper()
    # Default ON: Delta Exchange India applies 18% GST on trading fees, so the
    # live round-trip cost is 0.01% * 2 * 1.18 = 0.0236%. Defaulting this to
    # false made the backtester ~4 bps cheaper than reality, which matters when
    # a stepped-SL exit locks only a fraction of a cent at a 0.001 XAUT lot.
    # Set DELTA_APPLY_GST=false to opt out.
    apply_gst: bool = os.getenv("DELTA_APPLY_GST", "true").lower() == "true"
    enable_multi_stage_exits: bool = os.getenv("ENABLE_MULTI_STAGE_EXITS", "false").lower() == "true"
    breakeven_trigger_r: float = _float("BREAKEVEN_TRIGGER_R", 0.8)
    enable_stagnant_breakeven: bool = os.getenv("ENABLE_STAGNANT_BREAKEVEN", "false").lower() == "true"
    ema20_exit_confirm_bars: int = _int("EMA20_EXIT_CONFIRM_BARS", 2)
    ema20_disable_ema_exit: bool = os.getenv("EMA20_DISABLE_EMA_EXIT", "false").lower() == "true"
    ema20_allow_long: bool = os.getenv("EMA20_ALLOW_LONG", "false").lower() == "true"
    ema20_min_atr_usd: float = _float("EMA20_MIN_ATR_USD", 1.50)
    ema20_min_15m_adx: float = _float("EMA20_MIN_15M_ADX", 20.0)
    ema20_max_extension_atr: float = _float("EMA20_MAX_EXTENSION_ATR", 1.5)
    ema20_min_volume_ratio: float = _float("EMA20_MIN_VOLUME_RATIO", 0.0)
    ema20_min_1h_volume_ratio: float = _float("EMA20_MIN_1H_VOLUME_RATIO", 0.0)
    ema20_max_chop_14: float = _float("EMA20_MAX_CHOP_14", 0.0)
    ema20_skip_hours_ist: str = os.getenv("EMA20_SKIP_HOURS_IST", "").strip()
    ema20_fixed_sl_usd: float = _float("EMA20_FIXED_SL_USD", 0.0)
    fvg_min_sl_usd: float = _float("FVG_MIN_SL_USD", 0.0)
    fvg_max_sl_usd: float = _float("FVG_MAX_SL_USD", 0.0)
    exit_trail_mode: str = os.getenv("EXIT_TRAIL_MODE", "LADDER").upper()
    profit_lock_trigger_r: float = _float("PROFIT_LOCK_TRIGGER_R", 1.5)
    profit_lock_r: float = _float("PROFIT_LOCK_R", 0.75)
    ws_max_spread_bps: float = _float("MAX_SPREAD_BPS", 5.0)
    ws_book_max_age_seconds: float = _float("WS_BOOK_MAX_AGE_SECONDS", 5.0)
    ws_stale_fallback_seconds: float = _float("WS_STALE_FALLBACK_SECONDS", 15.0)
    enable_usd_news_blackout: bool = os.getenv("ENABLE_USD_NEWS_BLACKOUT", "false").lower() == "true"
    news_blackout_buffer_minutes: int = _int("NEWS_BLACKOUT_BUFFER_MINUTES", 15)
    news_blackout_cache_path: Path = Path(os.getenv("NEWS_BLACKOUT_CACHE_PATH", "").strip() or (ROOT / "data" / "news_blackout_cache.json"))
    allow_high_risk_pct: bool = os.getenv("ALLOW_HIGH_RISK_PCT", "false").lower() == "true"
    close_at_eod: Optional[bool] = None
    long_only: bool = os.getenv("STRATEGY_LONG_ONLY", "false").lower() == "true"
    state_path: Path = Path(os.getenv("ORB_STATE_PATH", "").strip() or (ROOT / "data" / "orb_risk_state.json"))
    journal_path: Path = Path(os.getenv("ORB_JOURNAL_PATH", "").strip() or (ROOT / "data" / "orb_journal.sqlite3"))
    api_base_url: str = os.getenv("ORB_DELTA_API_BASE_URL", os.getenv("DELTA_EXCHANGE_BASE_URL", "https://api.india.delta.exchange")).rstrip("/").replace("https://india.delta.exchange", "https://api.india.delta.exchange")
    # repr=False: never let print(cfg) / logging / tracebacks expose credentials.
    api_key: str = field(default_factory=lambda: os.getenv("DELTA_EXCHANGE_API_KEY", ""), repr=False)
    api_secret: str = field(default_factory=lambda: os.getenv("DELTA_EXCHANGE_API_SECRET", ""), repr=False)
    product_id: int = _int("ORB_DELTA_PRODUCT_ID", 131253)
    ws_base_url: str = os.getenv("DELTA_WS_BASE_URL", "wss://socket.india.delta.exchange")
    request_timeout_seconds: int = _int("DELTA_PUBLIC_TIMEOUT_SECONDS", 10)
    live_entry_order_type: str = os.getenv("LIVE_ENTRY_ORDER_TYPE", "LIMIT").upper()
    live_entry_slippage_pct: float = _float("LIVE_ENTRY_SLIPPAGE_PCT", 0.03)
    adaptive_meta_start_at: str = os.getenv("ADAPTIVE_META_START_AT", "").strip()
    bootstrap_lookback_candles: int = _int("BOOTSTRAP_LOOKBACK_CANDLES", 450)
    min_completed_15m_bars: int = _int("MIN_COMPLETED_15M_BARS", 50)
    min_completed_5m_bars: int = _int("MIN_COMPLETED_5M_BARS", 150)

    def __post_init__(self) -> None:
        """Resolve strategy-appropriate defaults while keeping explicit overrides intact."""
        if self.close_at_eod is None:
            env_val = os.getenv("ORB_CLOSE_AT_EOD")
            if env_val is not None:
                resolved = env_val.strip().lower() == "true"
            else:
                resolved = self.strategy_type.upper() not in {"HTF_SWING_BREAKOUT", "HTF_BREAKOUT"}
            object.__setattr__(self, "close_at_eod", resolved)

    @property
    def trading_mode(self) -> str:
        """Backward-compatible alias for mode to satisfy legacy scripts, CI workflows, and UI."""
        return self.mode

    def to_safe_dict(self) -> dict:
        """Return a dict of settings with credentials redacted.

        repr=False only protects print(cfg); dataclasses.asdict() and any
        structured logger would still dump api_key/api_secret. Use this
        helper (or redact_settings) wherever a dict of settings is serialized.
        """
        from dataclasses import asdict as _asdict

        data = _asdict(self)
        for key in _SECRET_FIELD_NAMES:
            if key in data:
                data[key] = "***REDACTED***" if data[key] else ""
        return data


_SECRET_FIELD_NAMES = ("api_key", "api_secret")


def redact_settings(data: dict) -> dict:
    """Redact credential fields in any settings dict (in place, returned)."""
    for key in _SECRET_FIELD_NAMES:
        if key in data:
            data[key] = "***REDACTED***" if data[key] else ""
    return data


def validate_settings(cfg: ORBSettings) -> None:
    """Strictly validate trading mode configuration without silent fallbacks."""
    if cfg.mode not in {"PAPER", "ALERT_ONLY", "LIVE"}:
        raise ConfigurationError(
            f"Invalid trading mode: '{cfg.mode}'. Supported modes are: PAPER, ALERT_ONLY, LIVE."
        )
    if cfg.mode == "LIVE":
        if cfg.live_trading_acknowledged != "YES":
            raise ConfigurationError(
                "LIVE trading mode requested but secondary confirmation switch LIVE_TRADING_ACKNOWLEDGED is not 'YES'. "
                "Refusing to execute live orders."
            )
        if not cfg.api_key or cfg.api_key.startswith("<") or not cfg.api_secret or cfg.api_secret.startswith("<"):
            raise ConfigurationError(
                "LIVE trading mode requires valid, non-placeholder DELTA_EXCHANGE_API_KEY and DELTA_EXCHANGE_API_SECRET. "
                "Please configure real exchange credentials."
            )
        if not getattr(cfg, "live_trading_enabled", False):
            raise ConfigurationError(
                "LIVE trading mode requested but LIVE_TRADING_ENABLED is false. "
                "Refusing to execute live orders."
            )
        # Fail fast on a malformed endpoint before any order is attempted.
        # The exchange itself enforces the API-key IP whitelist (HTTP 401
        # ip_not_whitelisted_for_api_key); this only catches a blank/non-TLS URL.
        if not str(getattr(cfg, "api_base_url", "")).startswith("https://"):
            raise ConfigurationError(
                "LIVE trading mode requires an https:// api_base_url, got "
                f"'{getattr(cfg, 'api_base_url', '')}'."
            )

    if getattr(cfg, "paper_initial_equity", 10000.0) <= 0:
        raise ConfigurationError(f"paper_initial_equity must be positive, got {cfg.paper_initial_equity}")

    max_allowed_risk_pct = 10.0 if getattr(cfg, "allow_high_risk_pct", False) else 5.0
    if cfg.risk_pct <= 0 or cfg.risk_pct > max_allowed_risk_pct:
        raise ConfigurationError(
            f"risk_pct must be between 0.01% and {max_allowed_risk_pct:.1f}%, got {cfg.risk_pct}%"
        )

    if cfg.daily_loss_limit_pct <= 0 or cfg.daily_loss_limit_pct > 20.0:
        raise ConfigurationError(f"daily_loss_limit_pct must be between 0.1% and 20.0%, got {cfg.daily_loss_limit_pct}%")

    if cfg.contract_size_xaut <= 0:
        raise ConfigurationError(f"contract_size_xaut must be positive, got {cfg.contract_size_xaut}")

    if cfg.orb_minutes != 15:
        raise ConfigurationError(f"orb_minutes must be exactly 15 for 3x5m ORB strategy, got {cfg.orb_minutes}")

    entry_mode = getattr(cfg, "live_entry_order_type", "LIMIT").upper()
    if entry_mode not in {"LIMIT", "MARKETABLE_LIMIT"}:
        raise ConfigurationError(
            f"Invalid live_entry_order_type: '{entry_mode}'. Supported options are: LIMIT, MARKETABLE_LIMIT."
        )
    if getattr(cfg, "live_entry_slippage_pct", 0.03) < 0 or getattr(cfg, "live_entry_slippage_pct", 0.03) > 1.0:
        raise ConfigurationError("live_entry_slippage_pct must be between 0.0% and 1.0%.")


settings = ORBSettings()
validate_settings(settings)
