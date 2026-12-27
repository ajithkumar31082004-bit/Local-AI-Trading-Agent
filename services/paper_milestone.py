"""Paper trading summary metrics and automated 30-trade milestone alert."""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from journal.orb_journal import send_email_alert, send_telegram_alert
from journal.trade_analysis import TradeAnalysisJournal

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
DEFAULT_PAPER_MILESTONE_TRADES = 30
DEFAULT_MILESTONE_STATE_PATH = DATA_DIR / "paper_milestone_state.json"
DEFAULT_HEARTBEAT_PATH = DATA_DIR / "paper_forward_24h_live_status.json"


def _get_target_trades(override: Optional[int] = None) -> int:
    if override is not None and int(override) > 0:
        return int(override)
    try:
        val = int(os.getenv("PAPER_MILESTONE_TRADE_COUNT", str(DEFAULT_PAPER_MILESTONE_TRADES)))
        return val if val > 0 else DEFAULT_PAPER_MILESTONE_TRADES
    except (TypeError, ValueError):
        return DEFAULT_PAPER_MILESTONE_TRADES


def _load_json_safe(path: Path) -> Dict[str, Any]:
    try:
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {}


def _save_json_atomic(path: Path, data: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Optional[Path] = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            dir=path.parent,
            prefix=f"{path.stem}_",
            suffix=".tmp",
            delete=False,
            encoding="utf-8",
        ) as tf:
            tmp_path = Path(tf.name)
            json.dump(data, tf, indent=2)
            tf.flush()
            os.fsync(tf.fileno())
        if os.name == "posix":
            os.chmod(tmp_path, 0o600)
        tmp_path.replace(path)
    except Exception:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise


def _read_trades_readonly(db_path: Path, limit: int = 500) -> List[Dict[str, Any]]:
    """Read trades from SQLite without mutating WAL/schema (safe under ProtectSystem=strict)."""
    if not db_path.exists():
        return []
    uri = f"file:{db_path.resolve()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    try:
        conn.row_factory = sqlite3.Row
        cur = conn.execute(
            "SELECT * FROM trade_analysis ORDER BY id DESC LIMIT ?",
            (int(limit),),
        )
        return [dict(r) for r in cur.fetchall()]
    except sqlite3.OperationalError:
        return []
    finally:
        conn.close()


def get_paper_summary(
    journal: Optional[TradeAnalysisJournal] = None,
    target_trades: Optional[int] = None,
    state_path: Optional[Path] = None,
    status_path: Optional[Path] = None,
    recent_limit: int = 25,
) -> Dict[str, Any]:
    """Compute paper-mode performance metrics, strategy breakdown, and milestone progress."""
    target = _get_target_trades(target_trades)
    ms_path = Path(state_path) if state_path is not None else DEFAULT_MILESTONE_STATE_PATH
    hb_path = Path(status_path) if status_path is not None else DEFAULT_HEARTBEAT_PATH

    if journal is not None:
        all_trades = journal.recent_trades(limit=500)
    else:
        all_trades = _read_trades_readonly(DATA_DIR / "orb_journal.sqlite3", limit=500)
    paper_trades = [
        t for t in all_trades
        if str(t.get("mode") or "").upper() in {"PAPER", "ALERT_ONLY"}
    ]

    closed: List[Dict[str, Any]] = []
    open_positions: List[Dict[str, Any]] = []
    for t in paper_trades:
        st = str(t.get("status") or "").upper()
        if st == "CLOSED":
            closed.append(t)
        elif st not in {"CANCELLED", "REJECTED", "EXPIRED"}:
            open_positions.append(t)

    wins = 0
    losses = 0
    breakevens = 0
    gross_win = 0.0
    gross_loss = 0.0
    total_net_pnl = 0.0
    total_r = 0.0
    by_strategy: Dict[str, Dict[str, Any]] = {}

    for t in closed:
        pnl = float(t.get("net_pnl_usd") or 0.0)
        r_val = float(t.get("realized_r") or 0.0)
        strat = str(t.get("strategy_name") or "UNKNOWN").upper()
        total_net_pnl += pnl
        total_r += r_val

        bucket = by_strategy.setdefault(
            strat,
            {"strategy": strat, "trades": 0, "wins": 0, "losses": 0, "net_pnl_usd": 0.0, "total_r": 0.0},
        )
        bucket["trades"] += 1
        bucket["net_pnl_usd"] += pnl
        bucket["total_r"] += r_val

        if pnl > 0:
            wins += 1
            gross_win += pnl
            bucket["wins"] += 1
        elif pnl < 0:
            losses += 1
            gross_loss += abs(pnl)
            bucket["losses"] += 1
        else:
            breakevens += 1

    closed_count = len(closed)
    win_rate_pct = round((wins / closed_count) * 100.0, 1) if closed_count > 0 else 0.0
    if gross_loss > 0:
        profit_factor: Optional[float] = round(gross_win / gross_loss, 2)
    elif gross_win > 0:
        profit_factor = 99.99
    else:
        profit_factor = 0.0
    avg_r = round(total_r / closed_count, 3) if closed_count > 0 else 0.0

    strategy_rows = []
    for row in sorted(by_strategy.values(), key=lambda x: x["trades"], reverse=True):
        wr = round((row["wins"] / row["trades"]) * 100.0, 1) if row["trades"] > 0 else 0.0
        strategy_rows.append({
            "strategy": row["strategy"],
            "trades": row["trades"],
            "wins": row["wins"],
            "losses": row["losses"],
            "win_rate_pct": wr,
            "net_pnl_usd": round(row["net_pnl_usd"], 4),
            "total_r": round(row["total_r"], 2),
        })

    # Sanitize recent trade rows for mobile dashboard display
    recent_rows = []
    for t in paper_trades[:recent_limit]:
        recent_rows.append({
            "id": t.get("id"),
            "timestamp": str(t.get("entry_timestamp") or t.get("created_at") or ""),
            "symbol": t.get("symbol") or "",
            "strategy": t.get("strategy_name") or "",
            "direction": t.get("direction") or "",
            "status": t.get("status") or "",
            "outcome": t.get("outcome_label") or "-",
            "entry_price": t.get("actual_entry_price") or t.get("entry_price"),
            "exit_price": t.get("exit_price"),
            "net_pnl_usd": t.get("net_pnl_usd"),
            "realized_r": t.get("realized_r"),
            "exit_reason": t.get("exit_reason") or "",
        })

    ms_state = _load_json_safe(ms_path)
    last_alerted = int(ms_state.get("last_alerted_target") or 0)
    milestone_sent = last_alerted >= target

    heartbeat = _load_json_safe(hb_path)
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "strategy_mode": "PAPER",
        "closed_count": closed_count,
        "open_count": len(open_positions),
        "target_trades": target,
        "remaining_trades": max(0, target - closed_count),
        "progress_pct": min(100.0, round((closed_count / target) * 100.0, 1)) if target > 0 else 0.0,
        "wins": wins,
        "losses": losses,
        "breakevens": breakevens,
        "win_rate_pct": win_rate_pct,
        "profit_factor": profit_factor,
        "total_net_pnl_usd": round(total_net_pnl, 4),
        "total_r": round(total_r, 2),
        "avg_r": avg_r,
        "milestone_alert_sent": milestone_sent,
        "milestone_sent_at": ms_state.get("sent_at") if milestone_sent else None,
        "by_strategy": strategy_rows,
        "recent_trades": recent_rows,
        "heartbeat": {
            "price": heartbeat.get("price"),
            "updated_at": heartbeat.get("updated_at"),
            "status_line": heartbeat.get("status_line"),
            "readiness_state": heartbeat.get("readiness_state"),
        },
    }


def check_and_notify_paper_milestone(
    journal: Optional[TradeAnalysisJournal] = None,
    target_trades: Optional[int] = None,
    state_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Send a one-time email + Telegram alert once closed paper trades reach target_trades."""
    target = _get_target_trades(target_trades)
    ms_path = Path(state_path) if state_path is not None else DEFAULT_MILESTONE_STATE_PATH
    summary = get_paper_summary(journal=journal, target_trades=target, state_path=ms_path)
    closed_count = summary["closed_count"]

    if closed_count < target:
        return {
            "triggered": False,
            "already_sent": False,
            "closed_count": closed_count,
            "target": target,
            "email_sent": False,
            "telegram_sent": False,
        }

    ms_state = _load_json_safe(ms_path)
    if int(ms_state.get("last_alerted_target") or 0) >= target:
        return {
            "triggered": False,
            "already_sent": True,
            "closed_count": closed_count,
            "target": target,
            "email_sent": False,
            "telegram_sent": False,
        }

    strat_lines = [
        f"  - {row['strategy']}: {row['trades']} trades | WR {row['win_rate_pct']:.1f}% | "
        f"P&L ${row['net_pnl_usd']:+.4f} ({row['total_r']:+.2f}R)"
        for row in summary["by_strategy"]
    ] or ["  - No strategy breakdown available"]

    subject = f"[PAPER MILESTONE] {closed_count}/{target} Paper Trades Reached (WR {summary['win_rate_pct']:.1f}%, PF {summary['profit_factor']:.2f})"
    body = (
        f"Paper trading has reached the {target}-trade review milestone.\n\n"
        f"Closed Paper Trades: {closed_count} (Wins: {summary['wins']}, Losses: {summary['losses']})\n"
        f"Win Rate: {summary['win_rate_pct']:.1f}%\n"
        f"Profit Factor: {summary['profit_factor']:.2f}\n"
        f"Total R: {summary['total_r']:+.2f}R (Avg: {summary['avg_r']:+.3f}R)\n"
        f"Net P&L: ${summary['total_net_pnl_usd']:+.4f}\n\n"
        f"By Strategy:\n" + "\n".join(strat_lines) + "\n\n"
        f"Next step: Review your dashboard (/paper) or run:\n"
        f"  .venv/bin/python cli.py analyze-trades --limit 200\n"
        f"before deciding whether to return to LIVE mode."
    )

    tg_msg = (
        f"🎯 <b>PAPER TRADING MILESTONE REACHED ({closed_count}/{target})</b>\n\n"
        f"• <b>Win Rate:</b> {summary['win_rate_pct']:.1f}% ({summary['wins']}W / {summary['losses']}L)\n"
        f"• <b>Profit Factor:</b> {summary['profit_factor']:.2f}\n"
        f"• <b>Total R:</b> {summary['total_r']:+.2f}R (Avg {summary['avg_r']:+.3f}R)\n"
        f"• <b>Net P&amp;L:</b> ${summary['total_net_pnl_usd']:+.4f}\n\n"
        f"Ready to review performance on your dashboard before considering LIVE mode."
    )

    email_ok = bool(send_email_alert(subject=subject, body=body))
    tg_ok = bool(send_telegram_alert(tg_msg))

    _save_json_atomic(
        ms_path,
        {
            "last_alerted_target": target,
            "closed_count": closed_count,
            "sent_at": datetime.now(timezone.utc).isoformat(),
            "email_sent": email_ok,
            "telegram_sent": tg_ok,
        },
    )

    return {
        "triggered": True,
        "already_sent": False,
        "closed_count": closed_count,
        "target": target,
        "email_sent": email_ok,
        "telegram_sent": tg_ok,
    }
