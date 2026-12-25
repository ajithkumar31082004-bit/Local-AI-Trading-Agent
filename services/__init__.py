"""Services package."""

from services.indicators import (
    compute_sma,
    compute_ema,
    compute_rsi,
    compute_macd,
    compute_bollinger_bands,
    compute_atr,
    compute_support_resistance,
    add_all_indicators,
    get_latest_indicators,
    IndicatorSnapshot,
)
from services.signal_engine import SignalEngine
from services.risk_manager import RiskManager, RiskCheckResult
from services.paper_broker import PaperBroker
from services.portfolio_service import PortfolioService, PortfolioSummary
from services.trailing_stop import DynamicTrailingStop, TrailingStopState
from services.ema20_runner import EMA20AutoTrader, AutoTradeEvent

__all__ = [
    "compute_sma",
    "compute_ema",
    "compute_rsi",
    "compute_macd",
    "compute_bollinger_bands",
    "compute_atr",
    "compute_support_resistance",
    "add_all_indicators",
    "get_latest_indicators",
    "IndicatorSnapshot",
    "SignalEngine",
    "RiskManager",
    "RiskCheckResult",
    "PaperBroker",
    "PortfolioService",
    "PortfolioSummary",
    "DynamicTrailingStop",
    "TrailingStopState",
    "EMA20AutoTrader",
    "AutoTradeEvent",
]
