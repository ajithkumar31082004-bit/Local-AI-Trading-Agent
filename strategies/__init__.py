"""Strategies package."""

from strategies.base import BaseStrategy
from strategies.moving_average import MovingAverageCrossoverStrategy
from strategies.rsi_strategy import RSIStrategy
from strategies.trend_following import TrendFollowingStrategy
from strategies.custom_strategy import CustomStrategy
from strategies.ema20_crossover import EMA20CrossoverStrategy

__all__ = [
    "BaseStrategy",
    "MovingAverageCrossoverStrategy",
    "RSIStrategy",
    "TrendFollowingStrategy",
    "CustomStrategy",
    "EMA20CrossoverStrategy",
]
