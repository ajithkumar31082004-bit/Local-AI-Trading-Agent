"""Candle-by-candle event backtesting engine with look-ahead protection and realistic slippage/fees."""

from dataclasses import dataclass, field
from typing import List, Dict, Any, Optional
import pandas as pd
import numpy as np

from database.models import SignalType
from services.indicators import compute_atr
from services.trailing_stop import DynamicTrailingStop, TrailingStopState
from strategies.base import BaseStrategy


@dataclass
class BacktestTrade:
    """Represents a simulated executed trade in the backtest."""
    entry_date: str
    exit_date: str
    symbol: str
    side: str
    quantity: float
    entry_price: float
    exit_price: float
    fee_paid: float
    pnl: float
    pnl_pct: float
    exit_reason: str


@dataclass
class BacktestResult:
    """Summary metrics and curves produced by the backtest simulation."""
    symbol: str
    strategy_name: str
    initial_capital: float
    final_equity: float
    total_return_pct: float
    annualized_return_pct: float
    max_drawdown_pct: float
    sharpe_ratio: float
    win_rate_pct: float
    profit_factor: float
    total_trades: int
    winning_trades: int
    losing_trades: int
    avg_win: float
    avg_loss: float
    benchmark_return_pct: float
    trades: List[BacktestTrade] = field(default_factory=list)
    equity_curve: pd.DataFrame = field(default_factory=pd.DataFrame)


class BacktestEngine:
    """Strict next-bar execution event backtester."""

    def __init__(
        self,
        initial_capital: float = 100000.0,
        fee_pct: float = 0.1,
        slippage_pct: float = 0.05,
        risk_per_trade_pct: float = 2.0,
        max_allocation_pct: float = 20.0,
        allow_short: bool = False,
        use_trailing_stop: bool = False,
        trailing_stop_pct: float = 1.0,
        trailing_atr_multiplier: float = 1.5,
        use_atr_trailing: bool = True,
        breakeven_trigger_pct: float = 0.5,
    ):
        self.initial_capital = initial_capital
        self.fee_pct = fee_pct
        self.slippage_pct = slippage_pct
        self.risk_per_trade_pct = risk_per_trade_pct
        self.max_allocation_pct = max_allocation_pct
        self.allow_short = allow_short
        self.use_trailing_stop = use_trailing_stop
        self.trailing_stop = (
            DynamicTrailingStop(
                trailing_pct=trailing_stop_pct,
                atr_multiplier=trailing_atr_multiplier,
                use_atr=use_atr_trailing,
                breakeven_trigger_pct=breakeven_trigger_pct,
            )
            if use_trailing_stop
            else None
        )

    def run(
        self,
        strategy: BaseStrategy,
        df: pd.DataFrame,
        symbol: str,
        warmup_period: int = 50,
    ) -> BacktestResult:
        """Run candle-by-candle simulation.
        
        Look-ahead protection:
        At candle i:
          - Check stop-loss / take-profit on open position using candle i Open, High, Low.
          - Evaluate strategy on slice df[0:i+1].
          - Any new order generated at candle i close is scheduled to execute at candle i+1 OPEN.
        """
        if df.empty or len(df) <= warmup_period + 5:
            return BacktestResult(
                symbol=symbol,
                strategy_name=strategy.name,
                initial_capital=self.initial_capital,
                final_equity=self.initial_capital,
                total_return_pct=0.0,
                annualized_return_pct=0.0,
                max_drawdown_pct=0.0,
                sharpe_ratio=0.0,
                win_rate_pct=0.0,
                profit_factor=0.0,
                total_trades=0,
                winning_trades=0,
                losing_trades=0,
                avg_win=0.0,
                avg_loss=0.0,
                benchmark_return_pct=0.0,
            )

        cash = self.initial_capital
        position_qty = 0.0  # > 0 LONG, < 0 SHORT
        position_entry_price = 0.0
        position_entry_date = ""
        position_sl = 0.0
        position_tp = 0.0
        trailing_state: Optional[TrailingStopState] = None
        pending_order = None  # (action, target_qty, sl, tp, reason)

        equity_history = []
        trades: List[BacktestTrade] = []
        dates = df.index
        atr_series = compute_atr(df["High"], df["Low"], df["Close"], 14) if self.trailing_stop else None

        # Benchmark calculation
        bench_start = float(df["Close"].iloc[warmup_period])
        bench_end = float(df["Close"].iloc[-1])
        benchmark_return_pct = round(((bench_end - bench_start) / bench_start) * 100.0, 2)

        def _record_close_trade(side_label: str, qty_abs: float, exec_p: float, fee_amt: float, reason_str: str, date_str: str):
            if side_label == "BUY":
                pnl_val = (exec_p - position_entry_price) * qty_abs - fee_amt
                pnl_pct_val = ((exec_p - position_entry_price) / position_entry_price) * 100.0
            else:
                pnl_val = (position_entry_price - exec_p) * qty_abs - fee_amt
                pnl_pct_val = ((position_entry_price - exec_p) / position_entry_price) * 100.0
            trades.append(
                BacktestTrade(
                    entry_date=position_entry_date,
                    exit_date=date_str,
                    symbol=symbol,
                    side=side_label,
                    quantity=qty_abs,
                    entry_price=position_entry_price,
                    exit_price=exec_p,
                    fee_paid=fee_amt,
                    pnl=round(pnl_val, 2),
                    pnl_pct=round(pnl_pct_val, 2),
                    exit_reason=reason_str,
                )
            )

        for i in range(warmup_period, len(df)):
            curr_date_str = str(dates[i])
            candle_open = float(df["Open"].iloc[i])
            candle_high = float(df["High"].iloc[i])
            candle_low = float(df["Low"].iloc[i])
            candle_close = float(df["Close"].iloc[i])
            curr_atr = (
                float(atr_series.iloc[i])
                if atr_series is not None and pd.notna(atr_series.iloc[i]) and float(atr_series.iloc[i]) > 0
                else None
            )

            # 1. Execute any pending order from the PREVIOUS bar at CURRENT candle OPEN
            if pending_order:
                order_side, order_qty, order_sl, order_tp, order_reason = pending_order
                pending_order = None

                slip_factor = self.slippage_pct / 100.0

                if order_side == "BUY":
                    # If currently SHORT and allow_short is enabled, close SHORT first (reverse exit)
                    if position_qty < 0 and self.allow_short:
                        short_abs = abs(position_qty)
                        cover_price = candle_open * (1 + slip_factor)
                        cover_val = short_abs * cover_price
                        cover_fee = cover_val * (self.fee_pct / 100.0)
                        cash += (position_entry_price - cover_price) * short_abs - cover_fee
                        _record_close_trade("SHORT", short_abs, cover_price, cover_fee, f"Reverse Exit: {order_reason}", curr_date_str)
                        position_qty = 0.0
                        trailing_state = None

                    if position_qty == 0:
                        exec_price = candle_open * (1 + slip_factor)
                        trade_val = order_qty * exec_price
                        fee = trade_val * (self.fee_pct / 100.0)
                        if cash >= trade_val + fee:
                            cash -= (trade_val + fee)
                            position_qty = order_qty
                            position_entry_price = exec_price
                            position_entry_date = curr_date_str
                            position_sl = order_sl
                            position_tp = order_tp
                            if self.trailing_stop:
                                trailing_state = self.trailing_stop.create_state(
                                    side="LONG",
                                    entry_price=exec_price,
                                    initial_stop_loss=order_sl if order_sl > 0 else None,
                                    current_atr=curr_atr,
                                )
                                position_sl = trailing_state.stop_loss

                elif order_side == "SELL":
                    # Close LONG if open
                    if position_qty > 0:
                        exec_price = candle_open * (1 - slip_factor)
                        trade_val = position_qty * exec_price
                        fee = trade_val * (self.fee_pct / 100.0)
                        cash += (trade_val - fee)
                        _record_close_trade("BUY", position_qty, exec_price, fee, order_reason, curr_date_str)
                        position_qty = 0.0
                        trailing_state = None

                    # Open SHORT if allow_short is enabled
                    if position_qty == 0 and self.allow_short and order_qty > 0:
                        short_price = candle_open * (1 - slip_factor)
                        trade_val = order_qty * short_price
                        fee = trade_val * (self.fee_pct / 100.0)
                        if cash >= fee:
                            cash -= fee
                            position_qty = -order_qty
                            position_entry_price = short_price
                            position_entry_date = curr_date_str
                            position_sl = order_sl
                            position_tp = order_tp
                            if self.trailing_stop:
                                trailing_state = self.trailing_stop.create_state(
                                    side="SHORT",
                                    entry_price=short_price,
                                    initial_stop_loss=order_sl if order_sl > 0 else None,
                                    current_atr=curr_atr,
                                )
                                position_sl = trailing_state.stop_loss

            # 2. Check intraday stop loss / trailing stop / take profit on active position
            if position_qty > 0:
                if self.trailing_stop and trailing_state is not None:
                    hit_sl, raw_sl_exit = self.trailing_stop.check_hit(trailing_state, candle_open, candle_high, candle_low)
                    sl_reason = f"Trailing Stop-Loss Triggered ({trailing_state.stop_loss:.2f})"
                else:
                    hit_sl = position_sl > 0 and candle_low <= position_sl
                    raw_sl_exit = min(candle_open, position_sl)
                    sl_reason = "Stop Loss Triggered"

                hit_tp = position_tp > 0 and candle_high >= position_tp

                # Conservative tie-breaker: If both hit within the same candle, assume STOP LOSS hit first
                if hit_sl:
                    exec_price = raw_sl_exit * (1 - (self.slippage_pct / 100.0))
                    trade_val = position_qty * exec_price
                    fee = trade_val * (self.fee_pct / 100.0)
                    cash += (trade_val - fee)
                    _record_close_trade("BUY", position_qty, exec_price, fee, sl_reason, curr_date_str)
                    position_qty = 0.0
                    trailing_state = None

                elif hit_tp:
                    exec_price = max(candle_open, position_tp) * (1 - (self.slippage_pct / 100.0))
                    trade_val = position_qty * exec_price
                    fee = trade_val * (self.fee_pct / 100.0)
                    cash += (trade_val - fee)
                    _record_close_trade("BUY", position_qty, exec_price, fee, "Take Profit Triggered", curr_date_str)
                    position_qty = 0.0
                    trailing_state = None

                elif self.trailing_stop and trailing_state is not None:
                    self.trailing_stop.ratchet(trailing_state, candle_high, candle_low, curr_atr)
                    position_sl = trailing_state.stop_loss

            elif position_qty < 0:
                short_abs = abs(position_qty)
                if self.trailing_stop and trailing_state is not None:
                    hit_sl, raw_sl_exit = self.trailing_stop.check_hit(trailing_state, candle_open, candle_high, candle_low)
                    sl_reason = f"Trailing Stop-Loss Triggered ({trailing_state.stop_loss:.2f})"
                else:
                    hit_sl = position_sl > 0 and candle_high >= position_sl
                    raw_sl_exit = max(candle_open, position_sl)
                    sl_reason = "Stop Loss Triggered"

                hit_tp = position_tp > 0 and candle_low <= position_tp

                if hit_sl:
                    exec_price = raw_sl_exit * (1 + (self.slippage_pct / 100.0))
                    cover_val = short_abs * exec_price
                    fee = cover_val * (self.fee_pct / 100.0)
                    cash += (position_entry_price - exec_price) * short_abs - fee
                    _record_close_trade("SHORT", short_abs, exec_price, fee, sl_reason, curr_date_str)
                    position_qty = 0.0
                    trailing_state = None

                elif hit_tp:
                    exec_price = min(candle_open, position_tp) * (1 + (self.slippage_pct / 100.0))
                    cover_val = short_abs * exec_price
                    fee = cover_val * (self.fee_pct / 100.0)
                    cash += (position_entry_price - exec_price) * short_abs - fee
                    _record_close_trade("SHORT", short_abs, exec_price, fee, "Take Profit Triggered", curr_date_str)
                    position_qty = 0.0
                    trailing_state = None

                elif self.trailing_stop and trailing_state is not None:
                    self.trailing_stop.ratchet(trailing_state, candle_high, candle_low, curr_atr)
                    position_sl = trailing_state.stop_loss

            # 3. Mark to market at candle close
            if position_qty > 0:
                equity = cash + (position_qty * candle_close)
            elif position_qty < 0:
                equity = cash + ((position_entry_price - candle_close) * abs(position_qty))
            else:
                equity = cash
            equity_history.append({"Date": dates[i], "Equity": equity, "Cash": cash, "Close": candle_close})

            # 4. Strategy evaluation strictly on past candles up to candle i close
            window_df = df.iloc[: i + 1]
            signal = strategy.generate_signal(window_df, symbol)

            # Sizing and scheduling next bar execution
            if signal.signal == SignalType.BUY and (position_qty == 0 or (position_qty < 0 and self.allow_short)):
                sl_price = signal.suggested_stop_loss or (candle_close * 0.97)
                tp_price = (
                    signal.suggested_take_profit
                    if signal.suggested_take_profit is not None
                    else (0.0 if self.use_trailing_stop else candle_close * 1.05)
                )
                risk_budget = equity * (self.risk_per_trade_pct / 100.0)
                stop_dist = max(0.01, candle_close - sl_price)
                risk_qty = risk_budget / stop_dist
                alloc_qty = (equity * (self.max_allocation_pct / 100.0)) / candle_close
                cash_qty = (equity * 0.98) / candle_close

                qty = max(0.0, min(risk_qty, alloc_qty, cash_qty))
                if qty >= 1:
                    pending_order = ("BUY", int(qty), sl_price, tp_price, signal.rationale)

            elif signal.signal == SignalType.SELL and position_qty > 0:
                if self.allow_short:
                    sl_price = signal.suggested_stop_loss or (candle_close * 1.03)
                    tp_price = (
                        signal.suggested_take_profit
                        if signal.suggested_take_profit is not None
                        else (0.0 if self.use_trailing_stop else candle_close * 0.95)
                    )
                    risk_budget = equity * (self.risk_per_trade_pct / 100.0)
                    stop_dist = max(0.01, sl_price - candle_close)
                    risk_qty = risk_budget / stop_dist
                    alloc_qty = (equity * (self.max_allocation_pct / 100.0)) / candle_close
                    qty = max(0.0, min(risk_qty, alloc_qty))
                    pending_order = ("SELL", int(qty) if qty >= 1 else 0, sl_price, tp_price, signal.rationale)
                else:
                    pending_order = ("SELL", position_qty, 0.0, 0.0, signal.rationale)

            elif signal.signal == SignalType.SELL and position_qty == 0 and self.allow_short:
                sl_price = signal.suggested_stop_loss or (candle_close * 1.03)
                tp_price = (
                    signal.suggested_take_profit
                    if signal.suggested_take_profit is not None
                    else (0.0 if self.use_trailing_stop else candle_close * 0.95)
                )
                risk_budget = equity * (self.risk_per_trade_pct / 100.0)
                stop_dist = max(0.01, sl_price - candle_close)
                risk_qty = risk_budget / stop_dist
                alloc_qty = (equity * (self.max_allocation_pct / 100.0)) / candle_close
                qty = max(0.0, min(risk_qty, alloc_qty))
                if qty >= 1:
                    pending_order = ("SELL", int(qty), sl_price, tp_price, signal.rationale)

        # Build equity curve DataFrame
        equity_df = pd.DataFrame(equity_history).set_index("Date")
        if equity_df.empty:
            final_equity = self.initial_capital
        else:
            final_equity = float(equity_df["Equity"].iloc[-1])

        # Compute drawdown series
        equity_df["Peak"] = equity_df["Equity"].cummax()
        equity_df["Drawdown"] = (equity_df["Equity"] - equity_df["Peak"]) / equity_df["Peak"]
        max_drawdown_pct = abs(float(equity_df["Drawdown"].min())) * 100.0 if not equity_df.empty else 0.0

        # Returns and Sharpe
        total_return_pct = round(((final_equity - self.initial_capital) / self.initial_capital) * 100.0, 2)
        n_days = max(1, len(equity_df))
        annualized_return_pct = (
            round((((final_equity / self.initial_capital) ** (252.0 / n_days)) - 1.0) * 100.0, 2)
            if final_equity > 0 and n_days > 10
            else total_return_pct
        )

        daily_returns = equity_df["Equity"].pct_change().dropna()
        if len(daily_returns) > 10 and daily_returns.std() > 0:
            sharpe_ratio = round(float((daily_returns.mean() / daily_returns.std()) * np.sqrt(252)), 2)
        else:
            sharpe_ratio = 0.0

        # Trade metrics
        total_trades = len(trades)
        wins = [t for t in trades if t.pnl > 0]
        losses = [t for t in trades if t.pnl <= 0]
        winning_trades = len(wins)
        losing_trades = len(losses)
        win_rate_pct = round((winning_trades / total_trades * 100.0), 1) if total_trades > 0 else 0.0

        sum_win = sum(t.pnl for t in wins)
        sum_loss = abs(sum(t.pnl for t in losses))
        profit_factor = round(sum_win / sum_loss, 2) if sum_loss > 0 else (99.0 if sum_win > 0 else 0.0)
        avg_win = round(sum_win / winning_trades, 2) if winning_trades > 0 else 0.0
        avg_loss = round(sum_loss / losing_trades, 2) if losing_trades > 0 else 0.0

        return BacktestResult(
            symbol=symbol,
            strategy_name=strategy.name,
            initial_capital=self.initial_capital,
            final_equity=round(final_equity, 2),
            total_return_pct=total_return_pct,
            annualized_return_pct=annualized_return_pct,
            max_drawdown_pct=round(max_drawdown_pct, 2),
            sharpe_ratio=sharpe_ratio,
            win_rate_pct=win_rate_pct,
            profit_factor=profit_factor,
            total_trades=total_trades,
            winning_trades=winning_trades,
            losing_trades=losing_trades,
            avg_win=avg_win,
            avg_loss=avg_loss,
            benchmark_return_pct=benchmark_return_pct,
            trades=trades,
            equity_curve=equity_df,
        )
