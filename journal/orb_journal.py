"""Append-only SQLite journal for signals, skipped setups, and paper results with CSV export and Telegram alerts."""
from pathlib import Path
from typing import Dict, Any, List, Optional
from datetime import datetime, timezone
import json
import logging
import os
import sqlite3
import tempfile
import pandas as pd
import requests
from config.orb_settings import settings

logger = logging.getLogger(__name__)

CONFIG_VERSION = "1.0.0-orb-ema20-vol"


def send_telegram_alert(
    message: str,
    bot_token: Optional[str] = None,
    chat_id: Optional[str] = None,
    timeout: int = 5,
) -> bool:
    """Send alert to Telegram chat if credentials are configured in .env.
    
    Off by default if TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID is not provided.
    Token is never logged.
    """
    token = bot_token or os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    target_chat = chat_id or os.getenv("TELEGRAM_CHAT_ID", "").strip()

    if not token or not target_chat:
        return False  # Disabled by default

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {
        "chat_id": target_chat,
        "text": message,
        "parse_mode": "HTML",
    }
    try:
        res = requests.post(url, json=payload, timeout=timeout)
        if res.status_code == 200:
            logger.info("Telegram alert delivered successfully.")
            return True
        logger.warning("Telegram alert failed with HTTP %d: %s", res.status_code, res.text[:100])
        return False
    except Exception as exc:
        logger.warning("Could not send Telegram alert: %s", exc)
        return False


class ORBJournal:
    """Persistent SQLite journal recording strategy decisions, checklists, and outcomes."""

    def __init__(self, path: Optional[Path] = None):
        env_path = os.getenv("ORB_JOURNAL_PATH", "").strip()
        resolved = Path(path) if path is not None else (Path(env_path) if env_path else Path(settings.journal_path))
        self.path = resolved
        self.decision_log_path = self.path.parent / "decision_history.jsonl"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _init_db(self):
        with sqlite3.connect(self.path) as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS orb_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    direction TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    orb_high REAL,
                    orb_low REAL,
                    entry REAL,
                    stop_loss REAL,
                    take_profit REAL,
                    risk_amount REAL,
                    fees REAL,
                    slippage REAL,
                    config_version TEXT NOT NULL,
                    checklist_json TEXT,
                    payload_json TEXT NOT NULL
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_orb_events_timestamp ON orb_events(timestamp)")

    def log(
        self,
        event_type: str,
        signal: Any,
        symbol: str = settings.symbol,
        extra: Optional[Dict[str, Any]] = None,
        send_telegram: bool = True,
    ):
        """Record an event, signal, skipped setup, or paper-trade outcome and optionally send alert."""
        payload = signal.to_dict() if hasattr(signal, "to_dict") else dict(signal)
        if extra:
            payload.update(extra)

        ts = payload.get("timestamp") or datetime.now(timezone.utc).isoformat()
        direction = str(payload.get("direction", "NO TRADE"))
        reason = str(payload.get("reason", ""))
        orb_high = payload.get("orb_high")
        orb_low = payload.get("orb_low")
        entry = payload.get("entry")
        sl = payload.get("sl")
        tp = payload.get("tp")

        risk_data = payload.get("risk") or {}
        risk_amount = risk_data.get("estimated_loss_at_sl")
        fees = risk_data.get("estimated_fees")
        slippage = risk_data.get("estimated_spread_slippage")

        checklist_json = json.dumps(payload.get("checklist", {}), default=str)
        payload_json = json.dumps(payload, default=str)

        with sqlite3.connect(self.path) as conn:
            conn.execute(
                """
                INSERT INTO orb_events (
                    timestamp, event_type, symbol, direction, reason,
                    orb_high, orb_low, entry, stop_loss, take_profit,
                    risk_amount, fees, slippage, config_version,
                    checklist_json, payload_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(ts),
                    event_type,
                    symbol,
                    direction,
                    reason,
                    orb_high,
                    orb_low,
                    entry,
                    sl,
                    tp,
                    risk_amount,
                    fees,
                    slippage,
                    CONFIG_VERSION,
                    checklist_json,
                    payload_json,
                ),
            )

        # Append structured JSONL audit log for human/offline analysis
        try:
            extra_dict = extra or {}
            record_line = {
                "logged_at": datetime.now(timezone.utc).isoformat(),
                "event_type": event_type,
                "symbol": symbol,
                "strategy_name": payload.get("strategy_name"),
                "direction": direction,
                "diagnostic_code": payload.get("diagnostic_code"),
                "reason": reason,
                "entry": entry,
                "stop_loss": sl,
                "take_profit": tp,
                "r_multiple": payload.get("r_multiple"),
                "candle_timestamp": payload.get("timestamp"),
                "adaptive_context": extra_dict.get("adaptive_context"),
                "risk": risk_data or None,
                "trade_context": extra_dict.get("trade_context"),
            }
            with open(self.decision_log_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(record_line, default=str) + "\n")
        except Exception as exc:
            logging.getLogger(__name__).warning("Failed writing decision_history.jsonl: %s", exc)

        # Trigger optional Telegram notification on valid completed signal
        if send_telegram and direction in {"LONG", "SHORT"}:
            msg = (
                f"🔔 <b>ORB Signal Alert: {symbol} {direction}</b>\n"
                f"<b>Entry:</b> ${entry}\n"
                f"<b>Stop-Loss:</b> ${sl}\n"
                f"<b>Take-Profit:</b> ${tp}\n"
                f"<b>Reason:</b> {reason}\n"
                f"<i>Educational tool, not financial advice. Alert-only.</i>"
            )
            send_telegram_alert(msg)

    def recent(self, limit: int = 50) -> List[Dict[str, Any]]:
        """Retrieve recent events sorted by id descending."""
        with sqlite3.connect(self.path) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT * FROM orb_events ORDER BY id DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
            return [dict(r) for r in rows]

    def recent_diagnostics_summary(self, limit: int = 100) -> Dict[str, Any]:
        """Summarize recent evaluated setups, diagnostic codes, and detected adaptive regimes."""
        rows = self.recent(limit=limit)
        by_event: Dict[str, int] = {}
        by_diag: Dict[str, int] = {}
        by_regime: Dict[str, int] = {}
        for row in rows:
            ev = str(row.get("event_type") or "unknown")
            by_event[ev] = by_event.get(ev, 0) + 1
            try:
                payload = json.loads(row.get("payload_json") or "{}")
            except Exception:
                payload = {}
            diag = str(payload.get("diagnostic_code") or row.get("direction") or "UNKNOWN")
            by_diag[diag] = by_diag.get(diag, 0) + 1
            extra = payload.get("extra") or {}
            ac = payload.get("adaptive_context") or (extra.get("adaptive_context") if isinstance(extra, dict) else None)
            if isinstance(ac, dict) and ac.get("regime"):
                reg = str(ac["regime"])
                by_regime[reg] = by_regime.get(reg, 0) + 1
        return {
            "evaluations_analyzed": len(rows),
            "event_types": by_event,
            "diagnostic_codes": by_diag,
            "regimes_observed": by_regime,
            "sqlite_path": str(self.path),
            "decision_log_jsonl": str(self.decision_log_path),
        }

    def export_csv(self, output_path: str | Path, _safe_root: Optional[Path] = None) -> Path:
        """Export all journal records to a CSV file.

        output_path is resolved and restricted to allowed directories (workspace or system temp directory)
        to prevent path traversal when the argument originates from untrusted input.
        """
        out = Path(output_path).resolve()
        safe_bases = [Path.cwd().resolve(), Path(tempfile.gettempdir()).resolve()]
        if _safe_root:
            safe_bases.append(Path(_safe_root).resolve())
        if not any(out.is_relative_to(base) for base in safe_bases):
            raise ValueError(f"export_csv path outside allowed directories: {out}")
        out.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.path) as conn:
            df = pd.read_sql_query("SELECT * FROM orb_events ORDER BY id ASC", conn)
        df.to_csv(out, index=False)
        return out


def _is_placeholder_value(val: str) -> bool:
    v = (val or "").strip()
    return (not v) or (v.startswith("<") and v.endswith(">"))


def send_email_alert(
    subject: str,
    body: str,
    to_email: Optional[str] = None,
    smtp_host: Optional[str] = None,
    smtp_port: Optional[int] = None,
    smtp_username: Optional[str] = None,
    smtp_password: Optional[str] = None,
    from_email: Optional[str] = None,
    use_ssl: Optional[bool] = None,
    timeout: int = 10,
) -> bool:
    """Send an optional email notification using stdlib smtplib (returns False safely when disabled/unconfigured)."""
    import os
    import smtplib
    import ssl
    from email.message import EmailMessage

    enabled_raw = os.getenv("ALERT_EMAIL_ENABLED", "").strip().lower()
    explicit_creds = bool(smtp_username and smtp_password and to_email)
    if enabled_raw in {"0", "false", "no", "off"} and not explicit_creds:
        return False

    user = (smtp_username if smtp_username is not None else os.getenv("SMTP_USERNAME", "")).strip()
    password = (smtp_password if smtp_password is not None else os.getenv("SMTP_PASSWORD", "")).strip()
    recipients_raw = (to_email if to_email is not None else os.getenv("ALERT_EMAIL_TO", "")).strip()
    host = (smtp_host if smtp_host is not None else os.getenv("SMTP_HOST", "smtp.gmail.com")).strip()
    sender = (from_email if from_email is not None else os.getenv("ALERT_EMAIL_FROM", "")).strip() or user

    if _is_placeholder_value(host) or _is_placeholder_value(user) or _is_placeholder_value(password) or _is_placeholder_value(recipients_raw):
        return False

    recipients = [addr.strip() for addr in recipients_raw.split(",") if addr.strip()]
    if not recipients:
        return False

    if smtp_port is not None:
        port = int(smtp_port)
    else:
        try:
            port = int(os.getenv("SMTP_PORT", "587").strip() or "587")
        except ValueError:
            port = 587

    if use_ssl is not None:
        ssl_enabled = bool(use_ssl)
    else:
        ssl_raw = os.getenv("SMTP_USE_SSL", "").strip().lower()
        ssl_enabled = (ssl_raw in {"1", "true", "yes", "on"}) or (port == 465 and ssl_raw not in {"0", "false", "no"})

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = sender
    msg["To"] = ", ".join(recipients)
    msg.set_content(body)

    try:
        ssl_context = ssl.create_default_context()
        if ssl_enabled:
            with smtplib.SMTP_SSL(host, port, timeout=timeout, context=ssl_context) as server:
                server.login(user, password)
                server.send_message(msg)
        else:
            with smtplib.SMTP(host, port, timeout=timeout) as server:
                server.ehlo()
                server.starttls(context=ssl_context)
                server.ehlo()
                server.login(user, password)
                server.send_message(msg)
        return True
    except Exception as exc:
        err_msg = str(exc)
        if password:
            err_msg = err_msg.replace(password, "***")
        print(f"[EmailAlert] Failed to send email alert ({type(exc).__name__}): {err_msg}")
        return False
