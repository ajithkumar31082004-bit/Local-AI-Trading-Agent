"""Structured pre-trade rationale and post-trade outcome journal with performance analytics and email formatters."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import tempfile
from typing import Any, Dict, List, Optional, Tuple
import pandas as pd

from config.orb_settings import settings


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _safe_float(val: Any) -> Optional[float]:
    if val is None or val == "":
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _parse_iso(ts: Optional[str]) -> Optional[datetime]:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def _build_post_trade_review(
    *,
    outcome_label: str,
    exit_reason: str,
    net_pnl_usd: float,
    realized_r: Optional[float],
    fees_usd: float,
    risk_usd: Optional[float],
    hold_minutes: Optional[float],
    checklist: Dict[str, Any],
    snapshot: Dict[str, Any],
    direction: Optional[str] = None,
    stop_loss: Optional[float] = None,
    mfe_r: Optional[float] = None,
) -> str:
    """Create a deterministic human-readable diagnostic review explaining why a trade won or lost."""
    parts: List[str] = []
    r_str = f"{realized_r:+.2f}R" if realized_r is not None else "N/A"
    parts.append(f"Result: {outcome_label} (${net_pnl_usd:+.4f}, {r_str}) via {exit_reason}.")

    if hold_minutes is not None:
        parts.append(f"Hold duration: {hold_minutes:.1f} min.")

    if mfe_r is not None:
        parts.append(f"Max Favorable Excursion: +{mfe_r:.2f}R.")

    if risk_usd and risk_usd > 0 and fees_usd > 0:
        fee_pct_of_risk = (fees_usd / risk_usd) * 100.0
        parts.append(f"Fees=${fees_usd:.4f} ({fee_pct_of_risk:.1f}% of planned risk).")
        if fee_pct_of_risk > 30.0:
            parts.append("Observation: High fee drag relative to risk budget; avoid tight stops or oversizing fees.")

    dir_upper = str(direction or "").upper()
    ema20_1h = _safe_float(snapshot.get("ema20_1h"))
    ema50_1h = _safe_float(snapshot.get("ema50_1h"))
    ema20_15m = _safe_float(snapshot.get("ema20_15m"))
    adx_1h = _safe_float(snapshot.get("adx_1h"))
    ext_atr = _safe_float(snapshot.get("extension_atr"))
    # Volume ratios are timeframe-labelled. The 5m ratio is the one the entry
    # gate actually compares against trend_min_vol_ratio; the 15m/1h ratios are
    # context only. Fall back to the legacy unlabelled key for old records.
    vol_ratio_5m = _safe_float(snapshot.get("volume_ratio_5m"))
    if vol_ratio_5m is None:
        vol_ratio_5m = _safe_float(snapshot.get("volume_ratio"))
    vol_ratio_15m = _safe_float(snapshot.get("volume_ratio_15m"))
    vol_ratio_1h = _safe_float(snapshot.get("volume_ratio_1h"))
    vol_ratio = vol_ratio_5m

    why_reasons: List[str] = []
    if outcome_label == "LOSS":
        if hold_minutes is not None and hold_minutes < 15.0:
            parts.append("Lesson: Fast stop-out (<15m); verify breakout bar was not overextended above 15m EMA20.")
        elif exit_reason == "STOP_LOSS":
            parts.append("Lesson: Protective SL respected; review HTF alignment, stop placement, and pullback momentum.")

        if dir_upper in {"LONG", "SHORT"} and ema20_1h is not None and ema50_1h is not None:
            counter_1h = (dir_upper == "LONG" and ema20_1h < ema50_1h) or (dir_upper == "SHORT" and ema20_1h > ema50_1h)
            if counter_1h:
                why_reasons.append("entered counter to 1h EMA20/EMA50 trend")
        if ext_atr is not None and abs(ext_atr) >= 1.5:
            why_reasons.append(f"chased extended entry ({abs(ext_atr):.2f} ATR from EMA)")
        if vol_ratio is not None and vol_ratio < 1.0:
            why_reasons.append(f"below-average 5m entry volume ({vol_ratio:.2f}x < 1.0x)")
        min_1h_adx = float(getattr(settings, "trend_min_1h_adx", 22.0))
        if adx_1h is not None and adx_1h < min_1h_adx:
            why_reasons.append(f"weak 1h trend (ADX={adx_1h:.1f} < {min_1h_adx:.1f})")
        if stop_loss is not None and ema20_15m is not None and dir_upper in {"LONG", "SHORT"}:
            sl_inside_15m = (dir_upper == "LONG" and stop_loss > ema20_15m) or (dir_upper == "SHORT" and stop_loss < ema20_15m)
            if sl_inside_15m:
                why_reasons.append(f"SL ({stop_loss:.2f}) sat inside 15m EMA20 ({ema20_15m:.2f}) pullback zone")
        if mfe_r is not None:
            if mfe_r >= 1.0:
                why_reasons.append(f"moved +{mfe_r:.2f}R in favor before reversing ahead of TP")
            elif mfe_r < 0.35:
                why_reasons.append(f"weak follow-through (peak +{mfe_r:.2f}R before reversal)")
        if not why_reasons:
            why_reasons.append("adverse post-entry price reversal tagged protective stop")
        parts.append("Why LOSS: " + "; ".join(why_reasons) + ".")
    elif outcome_label == "WIN":
        if exit_reason == "TAKE_PROFIT":
            parts.append("Lesson: Take-profit target achieved; HTF trend + breakout confirmation worked as designed.")
        else:
            parts.append("Lesson: Profitable exit captured; compare realized R against target.")
        if dir_upper in {"LONG", "SHORT"} and ema20_1h is not None and ema50_1h is not None:
            aligned_1h = (dir_upper == "LONG" and ema20_1h > ema50_1h) or (dir_upper == "SHORT" and ema20_1h < ema50_1h)
            if aligned_1h:
                why_reasons.append("1h EMA trend aligned")
        if adx_1h is not None and adx_1h >= 22.0:
            why_reasons.append(f"strong 1h trend (ADX={adx_1h:.1f})")
        if vol_ratio is not None and vol_ratio >= 1.0:
            why_reasons.append(f"confirmed 5m volume ({vol_ratio:.2f}x)")
        if ext_atr is not None and abs(ext_atr) <= 1.2:
            why_reasons.append(f"disciplined non-extended entry ({abs(ext_atr):.2f} ATR)")
        if not why_reasons:
            why_reasons.append("clean post-entry momentum reached exit target")
        parts.append("Why WIN: " + "; ".join(why_reasons) + ".")

    diag_bits = []
    for key in ("adx_1h", "volume_ratio_5m", "volume_ratio_15m", "volume_ratio_1h", "extension_atr", "atr_15m"):
        if snapshot.get(key) is not None:
            diag_bits.append(f"{key}={snapshot[key]}")
    if diag_bits:
        parts.append("Entry context: " + ", ".join(diag_bits) + ".")

    failed_checks = [k for k, v in (checklist or {}).items() if v is False]
    if failed_checks:
        parts.append("Checks failed at entry: " + ", ".join(failed_checks) + ".")

    return " ".join(parts)


class TradeAnalysisJournal:
    """SQLite journal tracking why each trade was taken and its realized outcome for continuous review."""

    def __init__(self, path: Optional[Path] = None):
        env_path = os.getenv("ORB_JOURNAL_PATH", "").strip()
        resolved = Path(path) if path is not None else (Path(env_path) if env_path else Path(settings.journal_path))
        self.path = resolved
        jsonl_env = os.getenv("TRADE_HISTORY_JSONL_PATH", "").strip()
        self.trade_log_path = Path(jsonl_env) if jsonl_env else (self.path.parent / "trade_history.jsonl")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.trade_log_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _append_trade_jsonl(self, event: str, payload: Dict[str, Any]) -> None:
        try:
            line = {"logged_at": _utcnow_iso(), "event": event, **payload}
            with open(self.trade_log_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(line, default=str) + "\n")
        except Exception:
            pass

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path)
        conn.execute("PRAGMA journal_mode=WAL;")
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS trade_analysis (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    client_order_id TEXT UNIQUE NOT NULL,
                    exchange_order_id TEXT,
                    candle_timestamp TEXT,
                    entry_timestamp TEXT NOT NULL,
                    exit_timestamp TEXT,
                    mode TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    strategy_name TEXT,
                    direction TEXT NOT NULL,
                    status TEXT NOT NULL,
                    entry_price REAL,
                    actual_entry_price REAL,
                    stop_loss REAL,
                    take_profit REAL,
                    expected_r REAL,
                    lots INTEGER,
                    risk_usd REAL,
                    account_equity_entry REAL,
                    quality_score REAL,
                    diagnostic_code TEXT,
                    signal_reason TEXT,
                    checklist_json TEXT,
                    checklist_reasons_json TEXT,
                    indicator_snapshot_json TEXT,
                    exit_price REAL,
                    exit_reason TEXT,
                    gross_pnl_usd REAL,
                    fees_usd REAL,
                    net_pnl_usd REAL,
                    realized_r REAL,
                    hold_minutes REAL,
                    account_equity_exit REAL,
                    outcome_label TEXT,
                    post_trade_review TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.commit()

    def record_trade_entry(
        self,
        *,
        client_order_id: str,
        symbol: str,
        direction: str,
        mode: str = "LIVE",
        exchange_order_id: Optional[str] = None,
        candle_timestamp: Optional[str] = None,
        entry_timestamp: Optional[str] = None,
        strategy_name: Optional[str] = None,
        entry_price: Optional[float] = None,
        actual_entry_price: Optional[float] = None,
        stop_loss: Optional[float] = None,
        take_profit: Optional[float] = None,
        expected_r: Optional[float] = None,
        lots: Optional[int] = None,
        risk_usd: Optional[float] = None,
        account_equity_entry: Optional[float] = None,
        quality_score: Optional[float] = None,
        diagnostic_code: Optional[str] = None,
        signal_reason: Optional[str] = None,
        checklist: Optional[Dict[str, Any]] = None,
        checklist_reasons: Optional[Dict[str, Any]] = None,
        indicator_snapshot: Optional[Dict[str, Any]] = None,
    ) -> int:
        """Persist full entry rationale and setup telemetry for a taken trade."""
        now = _utcnow_iso()
        entry_ts = entry_timestamp or now
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO trade_analysis (
                    client_order_id, exchange_order_id, candle_timestamp, entry_timestamp,
                    mode, symbol, strategy_name, direction, status,
                    entry_price, actual_entry_price, stop_loss, take_profit, expected_r,
                    lots, risk_usd, account_equity_entry, quality_score, diagnostic_code,
                    signal_reason, checklist_json, checklist_reasons_json, indicator_snapshot_json,
                    outcome_label, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', ?, ?)
                ON CONFLICT(client_order_id) DO UPDATE SET
                    exchange_order_id = COALESCE(excluded.exchange_order_id, trade_analysis.exchange_order_id),
                    actual_entry_price = COALESCE(excluded.actual_entry_price, trade_analysis.actual_entry_price),
                    updated_at = excluded.updated_at
                """,
                (
                    client_order_id,
                    exchange_order_id,
                    candle_timestamp,
                    entry_ts,
                    mode,
                    symbol,
                    strategy_name,
                    direction,
                    _safe_float(entry_price),
                    _safe_float(actual_entry_price),
                    _safe_float(stop_loss),
                    _safe_float(take_profit),
                    _safe_float(expected_r),
                    int(lots) if lots is not None else None,
                    _safe_float(risk_usd),
                    _safe_float(account_equity_entry),
                    _safe_float(quality_score),
                    diagnostic_code,
                    signal_reason,
                    json.dumps(checklist or {}, default=str),
                    json.dumps(checklist_reasons or {}, default=str),
                    json.dumps(indicator_snapshot or {}, default=str),
                    now,
                    now,
                ),
            )
            conn.commit()
            row_id = int(cur.lastrowid or 0)
        self._append_trade_jsonl(
            "TRADE_ENTRY",
            {
                "client_order_id": client_order_id,
                "exchange_order_id": exchange_order_id,
                "symbol": symbol,
                "mode": mode,
                "strategy_name": strategy_name,
                "direction": direction,
                "entry_price": entry_price,
                "stop_loss": stop_loss,
                "take_profit": take_profit,
                "expected_r": expected_r,
                "lots": lots,
                "risk_usd": risk_usd,
                "account_equity_entry": account_equity_entry,
                "quality_score": quality_score,
                "diagnostic_code": diagnostic_code,
                "signal_reason": signal_reason,
                "checklist": checklist or {},
                "indicator_snapshot": indicator_snapshot or {},
            },
        )
        return row_id

    def mark_order_cancelled(self, client_order_id: str, reason: str = "EXPIRED_UNFILLED") -> bool:
        """Mark an unfilled open entry as CANCELLED so it is not reconciled as an active trade."""
        now = _utcnow_iso()
        with self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE trade_analysis
                SET status = 'CANCELLED',
                    exit_timestamp = ?,
                    exit_reason = ?,
                    outcome_label = 'CANCELLED',
                    post_trade_review = ?,
                    updated_at = ?
                WHERE client_order_id = ? AND status = 'OPEN'
                """,
                (now, reason, f"Entry order cancelled before fill ({reason}).", now, client_order_id),
            )
            conn.commit()
            changed = cur.rowcount > 0
        if changed:
            self._append_trade_jsonl("TRADE_CANCELLED", {"client_order_id": client_order_id, "reason": reason})
        return changed

    def update_entry_fill(
        self,
        client_order_id: str,
        *,
        actual_entry_price: Optional[float] = None,
        exchange_order_id: Optional[str] = None,
    ) -> bool:
        """Update actual entry fill price or exchange order ID for an open trade."""
        now = _utcnow_iso()
        with self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE trade_analysis
                SET actual_entry_price = COALESCE(?, actual_entry_price),
                    exchange_order_id = COALESCE(?, exchange_order_id),
                    updated_at = ?
                WHERE client_order_id = ? AND status = 'OPEN'
                """,
                (_safe_float(actual_entry_price), exchange_order_id, now, client_order_id),
            )
            conn.commit()
            changed = cur.rowcount > 0
        if changed:
            self._append_trade_jsonl(
                "TRADE_FILL_UPDATED",
                {
                    "client_order_id": client_order_id,
                    "actual_entry_price": actual_entry_price,
                    "exchange_order_id": exchange_order_id,
                },
            )
        return changed

    def record_trade_exit(
        self,
        *,
        client_order_id: str,
        exit_price: Optional[float],
        exit_reason: str,
        gross_pnl_usd: float,
        fees_usd: float = 0.0,
        net_pnl_usd: Optional[float] = None,
        exit_timestamp: Optional[str] = None,
        account_equity_exit: Optional[float] = None,
        mfe_r: Optional[float] = None,
    ) -> Optional[Dict[str, Any]]:
        """Close an OPEN trade with realized P&L, R-multiple, and diagnostic post-trade review."""
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT * FROM trade_analysis WHERE client_order_id = ?",
                (client_order_id,),
            ).fetchone()
            if row is None or row["status"] != "OPEN":
                return None

            trade = dict(row)
            exit_ts = exit_timestamp or _utcnow_iso()
            gross = float(gross_pnl_usd)
            fees = float(fees_usd)
            net = float(net_pnl_usd) if net_pnl_usd is not None else (gross - fees)

            risk_usd = _safe_float(trade.get("risk_usd"))
            entry_px = _safe_float(trade.get("actual_entry_price")) or _safe_float(trade.get("entry_price"))
            sl_px = _safe_float(trade.get("stop_loss"))

            realized_r: Optional[float] = None
            if risk_usd is not None and risk_usd > 0:
                realized_r = round(net / risk_usd, 3)
            elif entry_px is not None and sl_px is not None and exit_price is not None and abs(entry_px - sl_px) > 1e-9:
                risk_dist = abs(entry_px - sl_px)
                raw_move = (exit_price - entry_px) if trade.get("direction") == "LONG" else (entry_px - exit_price)
                realized_r = round(raw_move / risk_dist, 3)

            hold_minutes: Optional[float] = None
            dt_in = _parse_iso(trade.get("entry_timestamp"))
            dt_out = _parse_iso(exit_ts)
            if dt_in is not None and dt_out is not None:
                hold_minutes = max(0.0, round((dt_out - dt_in).total_seconds() / 60.0, 2))

            if net > 1e-4:
                outcome_label = "WIN"
            elif net < -1e-4:
                outcome_label = "LOSS"
            else:
                outcome_label = "BREAKEVEN"

            checklist = json.loads(trade.get("checklist_json") or "{}")
            snapshot = json.loads(trade.get("indicator_snapshot_json") or "{}")
            review = _build_post_trade_review(
                outcome_label=outcome_label,
                exit_reason=exit_reason,
                net_pnl_usd=net,
                realized_r=realized_r,
                fees_usd=fees,
                risk_usd=risk_usd,
                hold_minutes=hold_minutes,
                checklist=checklist,
                snapshot=snapshot,
                direction=trade.get("direction"),
                stop_loss=sl_px,
                mfe_r=mfe_r,
            )

            now = _utcnow_iso()
            conn.execute(
                """
                UPDATE trade_analysis
                SET status = 'CLOSED',
                    exit_timestamp = ?,
                    exit_price = ?,
                    exit_reason = ?,
                    gross_pnl_usd = ?,
                    fees_usd = ?,
                    net_pnl_usd = ?,
                    realized_r = ?,
                    hold_minutes = ?,
                    account_equity_exit = ?,
                    outcome_label = ?,
                    post_trade_review = ?,
                    updated_at = ?
                WHERE client_order_id = ?
                """,
                (
                    exit_ts,
                    _safe_float(exit_price),
                    exit_reason,
                    round(gross, 6),
                    round(fees, 6),
                    round(net, 6),
                    realized_r,
                    hold_minutes,
                    _safe_float(account_equity_exit),
                    outcome_label,
                    review,
                    now,
                    client_order_id,
                ),
            )
            conn.commit()
            updated_row = conn.execute(
                "SELECT * FROM trade_analysis WHERE client_order_id = ?",
                (client_order_id,),
            ).fetchone()
            hydrated = self._hydrate_row(dict(updated_row)) if updated_row else None
        if hydrated:
            if mfe_r is not None:
                hydrated["mfe_r"] = round(float(mfe_r), 3)
            self._append_trade_jsonl("TRADE_CLOSED", hydrated)
        return hydrated

    @staticmethod
    def _hydrate_row(row: Dict[str, Any]) -> Dict[str, Any]:
        for json_col, out_col in (
            ("checklist_json", "checklist"),
            ("checklist_reasons_json", "checklist_reasons"),
            ("indicator_snapshot_json", "indicator_snapshot"),
        ):
            try:
                row[out_col] = json.loads(row.get(json_col) or "{}")
            except Exception:
                row[out_col] = {}
        return row

    def get_open_trades(self, symbol: Optional[str] = None, mode: Optional[str] = None) -> List[Dict[str, Any]]:
        query = "SELECT * FROM trade_analysis WHERE status = 'OPEN'"
        params: List[Any] = []
        if symbol:
            query += " AND symbol = ?"
            params.append(symbol)
        if mode:
            query += " AND mode = ?"
            params.append(mode)
        query += " ORDER BY id ASC"
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(query, params).fetchall()
            return [self._hydrate_row(dict(r)) for r in rows]

    def recent_trades(self, limit: int = 50) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT * FROM trade_analysis ORDER BY id DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
            return [self._hydrate_row(dict(r)) for r in rows]

    def summarize_performance(self, limit: int = 200) -> Dict[str, Any]:
        """Compute aggregate win/loss/expectancy metrics and improvement notes over stored trades."""
        trades = self.recent_trades(limit=limit)
        open_count = sum(1 for t in trades if t.get("status") == "OPEN")
        cancelled_count = sum(1 for t in trades if t.get("status") == "CANCELLED")
        closed = [t for t in trades if t.get("status") == "CLOSED"]

        wins = [t for t in closed if (t.get("net_pnl_usd") or 0.0) > 1e-4]
        losses = [t for t in closed if (t.get("net_pnl_usd") or 0.0) < -1e-4]
        breakevens = [t for t in closed if -1e-4 <= (t.get("net_pnl_usd") or 0.0) <= 1e-4]

        total_net = sum(float(t.get("net_pnl_usd") or 0.0) for t in closed)
        total_fees = sum(float(t.get("fees_usd") or 0.0) for t in closed)
        gross_wins = sum(float(t.get("net_pnl_usd") or 0.0) for t in wins)
        gross_losses_abs = abs(sum(float(t.get("net_pnl_usd") or 0.0) for t in losses))

        win_r_vals = [float(t["realized_r"]) for t in wins if t.get("realized_r") is not None]
        loss_r_vals = [float(t["realized_r"]) for t in losses if t.get("realized_r") is not None]
        all_r_vals = [float(t["realized_r"]) for t in closed if t.get("realized_r") is not None]

        win_rate = (len(wins) / len(closed) * 100.0) if closed else 0.0
        profit_factor = (gross_wins / gross_losses_abs) if gross_losses_abs > 1e-9 else (float("inf") if gross_wins > 0 else 0.0)

        exit_breakdown: Dict[str, int] = {}
        for t in closed:
            key = str(t.get("exit_reason") or "UNKNOWN")
            exit_breakdown[key] = exit_breakdown.get(key, 0) + 1

        win_q = [float(t["quality_score"]) for t in wins if t.get("quality_score") is not None]
        loss_q = [float(t["quality_score"]) for t in losses if t.get("quality_score") is not None]

        notes: List[str] = []
        if not closed:
            notes.append("No closed trades recorded yet; keep accumulating trades before tuning thresholds.")
        else:
            if len(losses) > len(wins) and win_rate < 40.0:
                notes.append(f"Win rate is {win_rate:.1f}% across {len(closed)} closed trades; review losing stop-outs before scaling size.")
            if win_q and loss_q:
                avg_wq = sum(win_q) / len(win_q)
                avg_lq = sum(loss_q) / len(loss_q)
                if avg_wq - avg_lq >= 10.0:
                    notes.append(f"Winning setups averaged quality_score={avg_wq:.1f} vs {avg_lq:.1f} on losses; favor higher-quality breakouts.")
            if losses and total_fees > 0 and gross_losses_abs > 0 and (total_fees / (abs(total_net) + gross_losses_abs + 1e-9)) > 0.2:
                notes.append(f"Fees total ${total_fees:.4f}; prefer limit maker entries and avoid choppy low-ATR setups.")
            if not notes:
                notes.append("Expectancy is tracking within normal bounds; keep current risk and 1h trend + 15m breakout discipline.")

        return {
            "total_records": len(trades),
            "open_trades": open_count,
            "cancelled_trades": cancelled_count,
            "closed_trades": len(closed),
            "wins": len(wins),
            "losses": len(losses),
            "breakevens": len(breakevens),
            "win_rate_pct": round(win_rate, 2),
            "total_net_pnl_usd": round(total_net, 4),
            "total_fees_usd": round(total_fees, 4),
            "avg_win_r": round(sum(win_r_vals) / len(win_r_vals), 3) if win_r_vals else 0.0,
            "avg_loss_r": round(sum(loss_r_vals) / len(loss_r_vals), 3) if loss_r_vals else 0.0,
            "expectancy_r": round(sum(all_r_vals) / len(all_r_vals), 3) if all_r_vals else 0.0,
            "profit_factor": round(profit_factor, 3) if profit_factor != float("inf") else None,
            "exit_reasons": exit_breakdown,
            "improvement_notes": notes,
        }

    def export_csv(self, output_path: str | Path, _safe_root: Optional[Path] = None) -> Path:
        """Export structured trade_analysis records to CSV for offline review."""
        out = Path(output_path).resolve()
        safe_bases = [Path.cwd().resolve(), Path(tempfile.gettempdir()).resolve()]
        if _safe_root:
            safe_bases.append(Path(_safe_root).resolve())
        if not any(out.is_relative_to(base) for base in safe_bases):
            raise ValueError(f"export_csv path outside allowed directories: {out}")
        out.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.path) as conn:
            df = pd.read_sql_query("SELECT * FROM trade_analysis ORDER BY id ASC", conn)
        df.to_csv(out, index=False)
        return out


def format_trade_entry_email(trade_info: Dict[str, Any]) -> Tuple[str, str]:
    """Format subject and body explaining why a trade was taken."""
    symbol = trade_info.get("symbol", "XAUTUSD")
    direction = trade_info.get("direction", "LONG")
    strategy = trade_info.get("strategy_name") or "HTF_SWING_BREAKOUT"
    mode = trade_info.get("mode", "LIVE")
    entry = _safe_float(trade_info.get("entry_price"))
    sl = _safe_float(trade_info.get("stop_loss"))
    tp = _safe_float(trade_info.get("take_profit"))
    expected_r = _safe_float(trade_info.get("expected_r"))
    lots = trade_info.get("lots")
    risk_usd = _safe_float(trade_info.get("risk_usd"))
    equity = _safe_float(trade_info.get("account_equity_entry"))

    entry_str = f"${entry:.2f}" if entry is not None else "N/A"
    sl_str = f"${sl:.2f}" if sl is not None else "N/A"
    tp_str = f"${tp:.2f}" if tp is not None else "N/A"
    r_str = f"{expected_r:.2f}R" if expected_r is not None else "N/A"
    risk_str = f"${risk_usd:.4f}" if risk_usd is not None else "N/A"
    eq_str = f"${equity:.4f}" if equity is not None else "N/A"

    subject = f"[{mode} TRADE TAKEN] {direction} {symbol} @ {entry_str} ({strategy})"

    checklist = trade_info.get("checklist") or {}
    checklist_reasons = trade_info.get("checklist_reasons") or {}
    snapshot = trade_info.get("indicator_snapshot") or {}

    check_lines = []
    for key, passed in checklist.items():
        tag = "PASS" if passed else "FAIL"
        detail = checklist_reasons.get(key)
        check_lines.append(f"  - [{tag}] {key}" + (f": {detail}" if detail else ""))

    snap_lines = [f"  - {k}: {v}" for k, v in snapshot.items()]

    body_lines = [
        f"Mode: {mode} | Strategy: {strategy} | Symbol: {symbol} | Direction: {direction}",
        f"Timestamp (UTC): {trade_info.get('entry_timestamp') or _utcnow_iso()}",
        f"Candle Timestamp: {trade_info.get('candle_timestamp') or 'N/A'}",
        "",
        "EXECUTION & RISK",
        f"  Order Status: {trade_info.get('order_status') or 'ACCEPTED'}",
        f"  Lots: {lots if lots is not None else 'N/A'}",
        f"  Entry: {entry_str} | Stop Loss: {sl_str} | Take Profit: {tp_str} | Target R: {r_str}",
        f"  Planned Risk: {risk_str} | Account Equity: {eq_str}",
        f"  Client Order ID: {trade_info.get('client_order_id') or 'N/A'}",
        f"  Exchange Order ID: {trade_info.get('exchange_order_id') or 'N/A'}",
        "",
        "WHY THIS TRADE WAS TAKEN",
        f"  Signal Reason: {trade_info.get('signal_reason') or 'N/A'}",
        f"  Diagnostic Code: {trade_info.get('diagnostic_code') or 'N/A'}",
        f"  Quality Score: {trade_info.get('quality_score', 'N/A')}",
    ]
    if check_lines:
        body_lines.append("  Checklist:")
        body_lines.extend(check_lines)
    if snap_lines:
        body_lines.append("  Indicator Snapshot:")
        body_lines.extend(snap_lines)

    return subject, "\n".join(body_lines)


def format_trade_close_email(
    trade_record: Dict[str, Any],
    summary: Optional[Dict[str, Any]] = None,
) -> Tuple[str, str]:
    """Format subject and body reporting realized gain/loss and post-trade review notes."""
    symbol = trade_record.get("symbol", "XAUTUSD")
    direction = trade_record.get("direction", "LONG")
    outcome = trade_record.get("outcome_label", "CLOSED")
    net_pnl = float(trade_record.get("net_pnl_usd") or 0.0)
    gross_pnl = float(trade_record.get("gross_pnl_usd") or 0.0)
    fees = float(trade_record.get("fees_usd") or 0.0)
    realized_r = _safe_float(trade_record.get("realized_r"))
    entry = _safe_float(trade_record.get("actual_entry_price")) or _safe_float(trade_record.get("entry_price"))
    exit_px = _safe_float(trade_record.get("exit_price"))

    r_str = f"{realized_r:+.2f}R" if realized_r is not None else "N/A"
    subject = f"[TRADE CLOSED - {outcome}] {direction} {symbol} {net_pnl:+.4f} USD ({r_str})"

    lines = [
        f"Outcome: {outcome} via {trade_record.get('exit_reason') or 'EXCHANGE_CLOSED'}",
        f"Symbol: {symbol} | Direction: {direction} | Strategy: {trade_record.get('strategy_name') or 'HTF_SWING_BREAKOUT'}",
        f"Entry Time: {trade_record.get('entry_timestamp')} -> Exit Time: {trade_record.get('exit_timestamp')}",
        f"Hold Duration: {trade_record.get('hold_minutes', 'N/A')} min",
        "",
        "PRICES & P&L",
        f"  Entry Price: ${entry:.2f}" if entry is not None else "  Entry Price: N/A",
        f"  Exit Price:  ${exit_px:.2f}" if exit_px is not None else "  Exit Price:  N/A",
        f"  Gross P&L:   ${gross_pnl:+.4f}",
        f"  Fees:        ${fees:.4f}",
        f"  Net P&L:     ${net_pnl:+.4f} ({r_str})",
        f"  Client Order ID: {trade_record.get('client_order_id')}",
        "",
        "ORIGINAL ENTRY RATIONALE",
        f"  {trade_record.get('signal_reason') or 'N/A'}",
        "",
        "POST-TRADE REVIEW (FOR NEXT TRADE IMPROVEMENT)",
        f"  {trade_record.get('post_trade_review') or 'N/A'}",
    ]
    if summary:
        lines.extend([
            "",
            "CUMULATIVE PERFORMANCE",
            f"  Closed Trades: {summary.get('closed_trades', 0)} (Wins: {summary.get('wins', 0)}, Losses: {summary.get('losses', 0)}, Win Rate: {summary.get('win_rate_pct', 0.0):.1f}%)",
            f"  Total Net P&L: ${summary.get('total_net_pnl_usd', 0.0):+.4f} | Expectancy: {summary.get('expectancy_r', 0.0):+.3f}R | PF: {summary.get('profit_factor')}",
        ])
        for note in summary.get("improvement_notes", []):
            lines.append(f"  - {note}")

    return subject, "\n".join(lines)
