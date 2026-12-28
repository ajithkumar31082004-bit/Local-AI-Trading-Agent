#!/usr/bin/env python3
"""Strictly read-only EC2 health, risk, and bracket watchdog for Delta trading bots.

Checks:
  1. systemd service health (ActiveState != active, or NRestarts increasing).
  2. Live order rejections/errors in data/ema20_live/live_orders.sqlite3.
  3. Recent critical errors in data/ema20_live.log.
  4. Any open live position missing a protective SL or TP bracket order.
  5. 2+ consecutive closed losses on EMA20_CROSSOVER.
  6. Approaching or hitting the daily loss limit in data/ema20_live/risk_state.json.

Sends Telegram alerts with a per-alert cooldown (default 30 minutes) persisted in
data/watchdog_state.json. Never restarts services, edits .env files, modifies risk
caps, or places/cancels exchange orders.
"""
from __future__ import annotations

import argparse
import html
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

DEFAULT_SERVICES = (
    "delta-ema20-live.service",
    "delta-live-bot.service",
    "delta-monitoring-api.service",
)
DEFAULT_COOLDOWN_SECONDS = 1800  # 30 minutes
DEFAULT_LOSS_LIMIT_WARN_RATIO = 0.80  # Alert at >= 80% of daily loss limit
DEFAULT_CONSECUTIVE_LOSS_THRESHOLD = 2

LOG_ERROR_RE = re.compile(
    r"(CRITICAL ERROR|Traceback \(most recent call last\)|Order submission failed|HTTP 5\d\d|ip_not_whitelisted)",
    re.IGNORECASE,
)


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _parse_iso(raw: Optional[str]) -> Optional[datetime]:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def load_watchdog_state(state_path: Path) -> Dict[str, Any]:
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data.setdefault("last_alerts", {})
            data.setdefault("last_nrestarts", {})
            data.setdefault("seen_rejected_orders", [])
            return data
    except (OSError, ValueError):
        pass
    return {
        "last_alerts": {},
        "last_nrestarts": {},
        "seen_rejected_orders": [],
    }


def save_watchdog_state(state_path: Path, state: Dict[str, Any]) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Optional[Path] = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            dir=state_path.parent,
            prefix=f"{state_path.stem}_",
            suffix=".tmp",
            delete=False,
            encoding="utf-8",
        ) as tf:
            tmp_path = Path(tf.name)
            json.dump(state, tf, indent=2)
            tf.flush()
            os.fsync(tf.fileno())
        if os.name == "posix":
            os.chmod(tmp_path, 0o600)
        tmp_path.replace(state_path)
    except Exception:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise


def should_send_alert(
    state: Dict[str, Any],
    alert_key: str,
    cooldown_seconds: int = DEFAULT_COOLDOWN_SECONDS,
    now: Optional[datetime] = None,
) -> bool:
    cur = now or _now_utc()
    last_raw = (state.get("last_alerts") or {}).get(alert_key)
    last_dt = _parse_iso(last_raw)
    if last_dt is not None and (cur - last_dt).total_seconds() < cooldown_seconds:
        return False
    return True


def mark_alert_sent(
    state: Dict[str, Any],
    alert_key: str,
    now: Optional[datetime] = None,
) -> None:
    cur = now or _now_utc()
    state.setdefault("last_alerts", {})[alert_key] = cur.isoformat()


def check_systemd_services(
    services: Tuple[str, ...] = DEFAULT_SERVICES,
    state: Optional[Dict[str, Any]] = None,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> List[Tuple[str, str]]:
    """Return list of (alert_key, message) for inactive/failed services or restart loops."""
    alerts: List[Tuple[str, str]] = []
    last_nrestarts = (state or {}).setdefault("last_nrestarts", {})

    for svc in services:
        try:
            proc = runner(
                ["systemctl", "show", svc, "-p", "ActiveState", "-p", "SubState", "-p", "NRestarts"],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            props: Dict[str, str] = {}
            for line in (proc.stdout or "").splitlines():
                if "=" in line:
                    k, v = line.split("=", 1)
                    props[k.strip()] = v.strip()
        except Exception as exc:
            alerts.append((
                f"svc_check_err:{svc}",
                f"<b>Watchdog Error</b>: Could not inspect <code>{html.escape(svc)}</code> ({html.escape(str(exc))}).",
            ))
            continue

        active_state = props.get("ActiveState", "unknown")
        sub_state = props.get("SubState", "unknown")
        try:
            n_restarts = int(props.get("NRestarts", "0") or 0)
        except ValueError:
            n_restarts = 0

        if active_state != "active":
            alerts.append((
                f"svc_down:{svc}",
                f"🚨 <b>SERVICE DOWN</b>: <code>{html.escape(svc)}</code> is "
                f"<b>{html.escape(active_state)}</b> ({html.escape(sub_state)}). "
                f"No auto-restart performed (read-only watchdog).",
            ))

        prev_restarts = last_nrestarts.get(svc)
        if prev_restarts is not None and n_restarts > int(prev_restarts):
            delta = n_restarts - int(prev_restarts)
            alerts.append((
                f"svc_restart:{svc}",
                f"⚠️ <b>RESTART LOOP DETECTED</b>: <code>{html.escape(svc)}</code> "
                f"restarted +{delta} time(s) (NRestarts: {prev_restarts} → {n_restarts}).",
            ))
        last_nrestarts[svc] = n_restarts

    return alerts


def check_rejected_orders(
    orders_db_path: Path,
    state: Optional[Dict[str, Any]] = None,
    lookback_minutes: int = 30,
    now: Optional[datetime] = None,
) -> List[Tuple[str, str]]:
    """Inspect live_orders.sqlite3 read-only for recent REJECTED/ERROR/TIMEOUT_HOLD orders."""
    if not orders_db_path.exists():
        return []
    cur = now or _now_utc()
    seen = set((state or {}).get("seen_rejected_orders") or [])
    alerts: List[Tuple[str, str]] = []
    try:
        conn = sqlite3.connect(f"file:{orders_db_path}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """
            SELECT client_order_id, status, side, size, limit_price, error_message, updated_at
            FROM live_orders
            WHERE status IN ('REJECTED', 'ERROR', 'TIMEOUT_HOLD', 'FAILED')
            ORDER BY updated_at DESC
            LIMIT 20
            """
        ).fetchall()
        conn.close()
    except Exception:
        return []

    for r in rows:
        cid = str(r["client_order_id"])
        if cid in seen:
            continue
        upd_dt = _parse_iso(r["updated_at"])
        if upd_dt is not None and (cur - upd_dt).total_seconds() > lookback_minutes * 60:
            continue
        err_short = str(r["error_message"] or "")[:180]
        alerts.append((
            f"order_rejected:{cid}",
            f"🛑 <b>LIVE ORDER {html.escape(str(r['status']))}</b>\n"
            f"• Order: <code>{html.escape(cid)}</code> ({html.escape(str(r['side'] or '').upper())} x{r['size']} @ {r['limit_price']})\n"
            f"• Error: {html.escape(err_short)}",
        ))
        if state is not None:
            seen.add(cid)
            state["seen_rejected_orders"] = sorted(seen)[-200:]
    return alerts


def check_recent_log_errors(
    log_path: Path,
    tail_lines: int = 120,
) -> List[Tuple[str, str]]:
    """Scan the tail of a bot log for critical errors or tracebacks."""
    if not log_path.exists():
        return []
    try:
        lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-tail_lines:]
    except OSError:
        return []
    matches = [ln.strip() for ln in lines if LOG_ERROR_RE.search(ln)]
    if not matches:
        return []
    latest = matches[-1][:220]
    return [(
        f"log_error:{log_path.name}",
        f"⚠️ <b>LOG ERROR ({html.escape(log_path.name)})</b>\n"
        f"• Found {len(matches)} matching line(s) in last {tail_lines} lines.\n"
        f"• Latest: <code>{html.escape(latest)}</code>",
    )]


def check_consecutive_losses(
    journal_db_path: Path,
    threshold: int = DEFAULT_CONSECUTIVE_LOSS_THRESHOLD,
    strategy_label: str = "EMA20_CROSSOVER",
) -> List[Tuple[str, str]]:
    """Inspect journal.sqlite3 read-only for 2+ consecutive closed losses."""
    if not journal_db_path.exists():
        return []
    try:
        conn = sqlite3.connect(f"file:{journal_db_path}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """
            SELECT id, outcome_label, net_pnl_usd, realized_r, exit_reason
            FROM trade_analysis
            WHERE status = 'CLOSED'
            ORDER BY id DESC
            LIMIT 10
            """
        ).fetchall()
        conn.close()
    except Exception:
        return []

    streak = 0
    loss_sum = 0.0
    r_sum = 0.0
    for r in rows:
        label = str(r["outcome_label"] or "").upper()
        net = float(r["net_pnl_usd"] or 0.0)
        if label == "LOSS" or (not label and net < 0):
            streak += 1
            loss_sum += net
            r_sum += float(r["realized_r"] or 0.0)
        else:
            break

    if streak < threshold or not rows:
        return []

    latest_id = rows[0]["id"]
    return [(
        f"loss_streak:{strategy_label}:{latest_id}",
        f"📉 <b>CONSECUTIVE LOSS ALERT ({html.escape(strategy_label)})</b>\n"
        f"• Streak: <b>{streak} consecutive losses</b> (latest trade #{latest_id})\n"
        f"• Streak Net: <b>${loss_sum:+.4f}</b> ({r_sum:+.2f}R)\n"
        f"• No auto-changes applied — review recommended.",
    )]


def check_daily_loss_limit(
    risk_state_path: Path,
    daily_loss_limit_pct: float,
    warn_ratio: float = DEFAULT_LOSS_LIMIT_WARN_RATIO,
    label: str = "EMA20_CROSSOVER",
) -> List[Tuple[str, str]]:
    """Warn when realized daily loss reaches >= 80% of ORB_DAILY_LOSS_LIMIT_PCT."""
    if not risk_state_path.exists() or daily_loss_limit_pct <= 0:
        return []
    try:
        data = json.loads(risk_state_path.read_text(encoding="utf-8"))
        realized_pnl_frac = float(data.get("realized_pnl", 0.0) or 0.0)
        trades = int(data.get("trades", 0) or 0)
        day = str(data.get("date") or "")
    except (OSError, ValueError):
        return []

    loss_pct = -realized_pnl_frac * 100.0
    if loss_pct < daily_loss_limit_pct * warn_ratio:
        return []

    hit = loss_pct >= daily_loss_limit_pct
    heading = "DAILY LOSS LIMIT HIT" if hit else "APPROACHING DAILY LOSS LIMIT"
    remaining = max(0.0, daily_loss_limit_pct - loss_pct)
    return [(
        f"daily_loss:{label}:{day}:{'hit' if hit else 'warn'}",
        f"{'🛑' if hit else '⚠️'} <b>{heading} ({html.escape(label)})</b>\n"
        f"• Date: {html.escape(day)} | Trades: {trades}\n"
        f"• Realized P&amp;L: <b>{-loss_pct:+.2f}%</b> vs limit <b>-{daily_loss_limit_pct:.2f}%</b> "
        f"(remaining: {remaining:.2f}%)",
    )]


def check_open_position_brackets(
    account_service: Any,
    product_id: int,
    symbol: str = "XAUTUSD",
) -> List[Tuple[str, str]]:
    """Verify every open live position has both protective SL and TP reduce-only orders."""
    try:
        pos_res = account_service._fetch_open_positions(product_id)
        if not isinstance(pos_res, dict) or not pos_res.get("success"):
            return []
        positions = [p for p in (pos_res.get("result") or []) if int(p.get("size", 0) or 0) != 0]
        if not positions:
            return []

        ord_res = account_service._fetch_open_orders(product_id)
        if not isinstance(ord_res, dict) or not ord_res.get("success"):
            return [(
                f"bracket_fetch_err:{symbol}",
                f"⚠️ <b>BRACKET CHECK FAILED</b>: {html.escape(symbol)} has an open position, "
                f"but open orders could not be fetched.",
            )]
        open_orders = ord_res.get("result") or []
    except Exception as exc:
        return [(
            f"bracket_exc:{symbol}",
            f"⚠️ <b>BRACKET CHECK ERROR</b>: {html.escape(symbol)} ({html.escape(str(exc))}).",
        )]

    alerts: List[Tuple[str, str]] = []
    for pos in positions:
        size = int(pos.get("size", 0))
        entry_px = pos.get("entry_price")
        expected_side = "sell" if size > 0 else "buy"
        side_label = "LONG" if size > 0 else "SHORT"
        has_sl = False
        has_tp = False
        for o in open_orders:
            if str(o.get("side") or "").lower() != expected_side:
                continue
            stop_type = str(o.get("stop_order_type") or "").lower()
            if stop_type == "stop_loss_order" or (
                stop_type != "take_profit_order"
                and (o.get("stop_price") is not None or o.get("order_type") in ("stop_order", "stop_limit_order"))
            ):
                has_sl = True
            if stop_type == "take_profit_order":
                has_tp = True

        if not has_sl or not has_tp:
            missing = []
            if not has_sl:
                missing.append("STOP_LOSS")
            if not has_tp:
                missing.append("TAKE_PROFIT")
            alerts.append((
                f"missing_bracket:{symbol}:{side_label}:{'+'.join(missing)}",
                f"🚨 <b>OPEN POSITION MISSING BRACKET</b>\n"
                f"• Symbol: {html.escape(symbol)} | {side_label} x{abs(size)} @ {html.escape(str(entry_px))}\n"
                f"• Missing: <b>{', '.join(missing)}</b>\n"
                f"• Check Delta Exchange immediately (watchdog is read-only).",
            ))
    return alerts


def run_watchdog(
    *,
    root: Path = ROOT,
    state_path: Optional[Path] = None,
    services: Tuple[str, ...] = DEFAULT_SERVICES,
    cooldown_seconds: int = DEFAULT_COOLDOWN_SECONDS,
    check_exchange: bool = True,
    dry_run: bool = False,
    now: Optional[datetime] = None,
    send_alert: Optional[Callable[[str], bool]] = None,
    account_service: Any = None,
    daily_loss_limit_pct: Optional[float] = None,
    product_id: Optional[int] = None,
    symbol: str = "XAUTUSD",
) -> Dict[str, Any]:
    """Execute all read-only watchdog checks and deliver non-cooled-down Telegram alerts."""
    cur = now or _now_utc()
    st_path = state_path or (root / "data" / "watchdog_state.json")
    state = load_watchdog_state(st_path)

    # Load EMA20 live env values (read-only) for limit & credentials if not supplied
    if daily_loss_limit_pct is None or product_id is None or (check_exchange and account_service is None):
        env_file = root / ".env.ema20_live"
        if env_file.exists():
            from dotenv import dotenv_values
            vals = dotenv_values(env_file)
            if daily_loss_limit_pct is None:
                try:
                    daily_loss_limit_pct = float(vals.get("ORB_DAILY_LOSS_LIMIT_PCT") or 5.0)
                except ValueError:
                    daily_loss_limit_pct = 5.0
            if product_id is None:
                try:
                    product_id = int(vals.get("ORB_DELTA_PRODUCT_ID") or 131253)
                except ValueError:
                    product_id = 131253
            if not symbol:
                symbol = str(vals.get("ORB_SYMBOL") or "XAUTUSD")
            if check_exchange and account_service is None:
                api_key = str(vals.get("DELTA_EXCHANGE_API_KEY") or "").strip()
                api_secret = str(vals.get("DELTA_EXCHANGE_API_SECRET") or "").strip()
                base_url = str(
                    vals.get("ORB_DELTA_API_BASE_URL")
                    or vals.get("DELTA_EXCHANGE_BASE_URL")
                    or "https://api.india.delta.exchange"
                ).rstrip("/")
                if api_key and api_secret and not api_key.startswith("<"):
                    from config.orb_settings import ORBSettings
                    from market_data.delta_exchange import DeltaExchangeClient
                    from services.delta_account_service import DeltaAccountService
                    client = DeltaExchangeClient(
                        api_key=api_key,
                        api_secret=api_secret,
                        base_url=base_url,
                        enabled=True,
                    )
                    account_service = DeltaAccountService(client=client, cfg=ORBSettings())

    ema20_dir = root / "data" / "ema20_live"
    candidates: List[Tuple[str, str]] = []
    candidates.extend(check_systemd_services(services=services, state=state))
    candidates.extend(check_rejected_orders(ema20_dir / "live_orders.sqlite3", state=state, now=cur))
    candidates.extend(check_recent_log_errors(root / "data" / "ema20_live.log"))
    candidates.extend(check_consecutive_losses(ema20_dir / "journal.sqlite3"))
    candidates.extend(
        check_daily_loss_limit(
            ema20_dir / "risk_state.json",
            float(daily_loss_limit_pct if daily_loss_limit_pct is not None else 5.0),
        )
    )
    if check_exchange and account_service is not None and product_id is not None:
        candidates.extend(check_open_position_brackets(account_service, product_id=product_id, symbol=symbol))

    if send_alert is None:
        from journal.orb_journal import send_telegram_alert
        send_alert = send_telegram_alert

    sent: List[str] = []
    suppressed: List[str] = []
    for key, msg in candidates:
        if not should_send_alert(state, key, cooldown_seconds=cooldown_seconds, now=cur):
            suppressed.append(key)
            continue
        if dry_run:
            sent.append(key)
            print(f"[DRY-RUN ALERT] {key}\n{msg}\n")
        else:
            if send_alert(msg):
                mark_alert_sent(state, key, now=cur)
                sent.append(key)
            else:
                # Avoid hammering Telegram if credentials are missing or endpoint is down
                suppressed.append(key)

    if not dry_run:
        save_watchdog_state(st_path, state)

    return {
        "checked_at": cur.isoformat(),
        "total_alerts": len(candidates),
        "sent": sent,
        "suppressed": suppressed,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Read-only EC2 trading watchdog")
    parser.add_argument("--dry-run", action="store_true", help="Print alerts without sending Telegram or updating state")
    parser.add_argument("--no-exchange", action="store_true", help="Skip read-only Delta Exchange bracket check")
    parser.add_argument("--cooldown-seconds", type=int, default=DEFAULT_COOLDOWN_SECONDS)
    args = parser.parse_args()

    result = run_watchdog(
        dry_run=args.dry_run,
        check_exchange=not args.no_exchange,
        cooldown_seconds=args.cooldown_seconds,
    )
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
