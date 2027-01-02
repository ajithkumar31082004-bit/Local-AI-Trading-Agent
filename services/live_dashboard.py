"""Real-time read-only XAUTUSD live + paper + WS shadow trading dashboard.

Serves:
- GET /dashboard          (public HTML shell; zero sensitive data)
- GET /api/live/dashboard (Bearer / X-API-Key authenticated via MONITORING_API_KEY)

Security guarantees:
- Strictly read-only (SQLite opened with mode=ro, zero disk writes, zero order methods).
- Reads .env.ema20_live strictly in-memory via allowlisted keys; never mutates os.environ
  and never logs, caches in output, or returns API keys, secrets, tokens, or webhooks.
- Caches Delta Exchange India REST ticker (3s), account state (10s), systemd (5s),
  and log filter counts (5s) with thread safety so mobile auto-refresh stays light.
"""

from __future__ import annotations

import json
import re
import sqlite3
import subprocess
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
DEFAULT_EMA20_ENV_PATH = ROOT / ".env.ema20_live"
DEFAULT_EMA20_DB = DATA_DIR / "ema20_live" / "journal.sqlite3"
DEFAULT_PAPER_DB = DATA_DIR / "orb_journal.sqlite3"
DEFAULT_EMA20_PAPER_BOTH_DB = DATA_DIR / "ema20_paper_both" / "journal.sqlite3"
DEFAULT_WS_DB = DATA_DIR / "ws_shadow" / "journal.sqlite3"
DEFAULT_WS_STATUS = DATA_DIR / "ws_shadow" / "ws_shadow_status.json"
DEFAULT_WS_NEWS = DATA_DIR / "ws_shadow" / "news_blackout_cache.json"
DEFAULT_EMA20_LOG = DATA_DIR / "ema20_live.log"
DEFAULT_PAPER_RISK = DATA_DIR / "orb_risk_state.json"
DEFAULT_EMA20_RISK = DATA_DIR / "ema20_live" / "risk_state.json"
DEFAULT_STEP1_START_UTC = datetime(2026, 12, 30, 5, 29, 0, tzinfo=timezone.utc)
IST = timezone(timedelta(hours=5, minutes=30))

_DEFAULT_API_BASE_URL = "https://api.india.delta.exchange"
_CACHE_LOCK = threading.Lock()
_CACHES: Dict[str, Tuple[float, Any]] = {}

_SERVICE_UNITS = [
    ("ema20-live", "delta-ema20-live.service"),
    ("ema20-paper-both", "delta-ema20-paper-both.service"),
    ("live-bot", "delta-live-bot.service"),
    ("monitoring-api", "delta-monitoring-api.service"),
    ("watchdog timer", "delta-watchdog.timer"),
    ("ema20-ws-shadow", "delta-ema20-ws-shadow.service"),
]

_FILTER_LABEL_MAP = {
    "OVEREXTENDED_BELOW_EMA20": "Overextended below EMA20",
    "OVEREXTENDED_ABOVE_EMA20": "Overextended above EMA20",
    "CLOSE_ABOVE_EMA20_NO_ENTRY": "Close above EMA20",
    "CLOSE_ABOVE_EMA20": "Close above EMA20",
    "LOW_VOLATILITY_CHOP": "Low volatility chop",
    "LOW_VOLUME_RATIO": "Low volume ratio",
    "EMA20_SLOPE_NOT_NEGATIVE": "EMA20 slope not negative",
    "EMA20_SLOPE_NOT_POSITIVE": "EMA20 slope not positive",
    "NON_NEGATIVE_EMA20_SLOPE": "EMA20 slope not negative",
    "HIGH_CHOP_14": "High chop (CHOP14 ≥ 61.8)",
    "HIGH_CHOP": "High chop (CHOP14 ≥ 61.8)",
    "LOW_1H_VOLUME_RATIO": "Low 1h volume ratio",
    "LOW_15M_ADX": "Low 15m ADX",
    "WEEKEND_SKIPPED": "Weekend skipped",
    "SESSION_HOUR_SKIPPED": "Afternoon IST skipped",
    "CLOSE_ABOVE_EMA20_EXIT_SHORT": "Exit check (above EMA20)",
    "INSIDE_EXIT_BUFFER_HOLD_SHORT": "Inside exit buffer (hold)",
    "EXIT_CONFIRM_PENDING_HOLD_SHORT": "Exit confirm pending (hold)",
}

# Explicit allowlist for non-secret config displayed on dashboard
_NON_SECRET_CFG_KEYS = (
    "ALLOW_HIGH_RISK_PCT",
    "ORB_MAX_RISK_PCT",
    "ORB_MAX_MARGIN_PCT_EQUITY",
    "ORB_MAX_LIVE_LOTS",
    "ORB_DAILY_LOSS_LIMIT_PCT",
    "ENABLE_MULTI_STAGE_EXITS",
    "EXIT_TRAIL_MODE",
    "PROFIT_LOCK_TRIGGER_R",
    "PROFIT_LOCK_R",
    "ENABLE_STAGNANT_BREAKEVEN",
    "EMA20_DISABLE_EMA_EXIT",
    "EMA20_ALLOW_LONG",
    "EMA20_FIXED_SL_USD",
    "EMA20_MAX_EXTENSION_ATR",
    "EMA20_MIN_ATR_USD",
    "EMA20_MIN_1H_VOLUME_RATIO",
    "EMA20_MAX_CHOP_14",
    "TRADING_MODE",
    "CONTRACT_SIZE_XAUT",
    "DEFAULT_LEVERAGE",
    "FEE_PCT_PER_SIDE",
)


def _clear_caches() -> None:
    """Clear in-memory caches (intended for unit tests)."""
    with _CACHE_LOCK:
        _CACHES.clear()


def _parse_env_file(path: Path) -> Dict[str, str]:
    """Read key=value pairs from an env file without modifying os.environ."""
    if not path.exists():
        return {}
    try:
        from dotenv import dotenv_values

        raw = dotenv_values(path)
        return {str(k): str(v) for k, v in raw.items() if k and v is not None}
    except Exception:
        data: Dict[str, str] = {}
        try:
            for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
                s = line.strip()
                if not s or s.startswith("#") or "=" not in s:
                    continue
                k, v = s.split("=", 1)
                data[k.strip()] = v.strip().strip('"').strip("'")
        except OSError:
            return {}
        return data


def _safe_float(val: Any, default: Optional[float] = None) -> Optional[float]:
    try:
        if val is None or val == "":
            return default
        return float(val)
    except (TypeError, ValueError):
        return default


def _safe_int(val: Any, default: int = 0) -> int:
    try:
        if val is None or val == "":
            return default
        return int(float(val))
    except (TypeError, ValueError):
        return default


def _safe_bool(val: Any, default: bool = False) -> bool:
    if val is None:
        return default
    return str(val).strip().lower() in {"1", "true", "yes", "on"}


def _load_json_safe(path: Path) -> Any:
    try:
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        pass
    return {}


def _read_trades_readonly(db_path: Path, strategy_filter: Optional[str] = None, limit: int = 500) -> List[Dict[str, Any]]:
    """Read trades strictly read-only; falls back to immutable=1 on RO bind-mount WAL lock."""
    if not db_path.exists():
        return []

    sql = """
        SELECT id, entry_timestamp, exit_timestamp, candle_timestamp, strategy_name,
               direction, status, entry_price, actual_entry_price, stop_loss, take_profit,
               lots, risk_usd, exit_price, exit_reason, gross_pnl_usd, fees_usd,
               net_pnl_usd, realized_r, hold_minutes, outcome_label, signal_reason
        FROM trade_analysis
    """
    params: List[Any] = []
    if strategy_filter:
        sql += " WHERE strategy_name = ?"
        params.append(strategy_filter)
    sql += " ORDER BY id ASC LIMIT ?"
    params.append(int(limit))

    for uri_suffix in ("mode=ro", "mode=ro&immutable=1"):
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = sqlite3.connect(f"file:{db_path.resolve()}?{uri_suffix}", uri=True, timeout=3.0)
            conn.row_factory = sqlite3.Row
            rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
            return rows
        except sqlite3.OperationalError:
            if uri_suffix == "mode=ro":
                continue
            return []
        finally:
            if conn is not None:
                conn.close()
    return []


def _format_trade(row: Dict[str, Any], mark_price: Optional[float] = None, is_live: bool = False) -> Dict[str, Any]:
    status = str(row.get("status") or "").upper()
    outcome = str(row.get("outcome_label") or status or "OPEN").upper()
    entry = _safe_float(row.get("actual_entry_price")) or _safe_float(row.get("entry_price")) or 0.0
    sl = _safe_float(row.get("stop_loss")) or 0.0
    tp = _safe_float(row.get("take_profit")) or 0.0
    lots = _safe_int(row.get("lots"), 0)
    direction = str(row.get("direction") or "SHORT").upper()

    is_open = status != "CLOSED" and outcome == "OPEN"
    if status == "OPEN":
        is_open = True

    est_upnl: Optional[float] = None
    if is_open and mark_price is not None and entry > 0 and lots > 0:
        sign = 1.0 if direction in {"LONG", "BUY"} else -1.0
        est_upnl = round(sign * (mark_price - entry) * lots * 0.001, 4)

    tag = ""
    if is_open:
        tag = "OPEN"
    elif is_live:
        tid = _safe_int(row.get("id"))
        if tid == 13:
            tag = "Step 1"
        elif tid >= 14:
            tag = "Step 1 · Lock"
        elif tid in (11, 12):
            tag = "Today"
    elif str(row.get("strategy_name") or "") == "EMA9_21_FVG":
        tid = _safe_int(row.get("id"))
        if 20 <= tid <= 24:
            tag = "Old sim"
        elif tid >= 25:
            exit_ts = str(row.get("exit_timestamp") or "")
            tag = "Today" if exit_ts.startswith(datetime.now(IST).strftime("%Y-%m-%d")) else "Clean"

    sr = str(row.get("signal_reason") or "").strip()
    if len(sr) > 220:
        sr = sr[:217] + "..."

    return {
        "id": _safe_int(row.get("id")),
        "tag": tag,
        "strategy": str(row.get("strategy_name") or ""),
        "direction": direction,
        "status": status,
        "outcome": "OPEN" if is_open else outcome,
        "entry_ts": row.get("entry_timestamp"),
        "exit_ts": row.get("exit_timestamp"),
        "entry": round(entry, 2),
        "sl": round(sl, 2),
        "tp": round(tp, 2),
        "exit": round(_safe_float(row.get("exit_price"), 0.0) or 0.0, 2) if not is_open else None,
        "lots": lots,
        "reason": str(row.get("exit_reason") or ("OPEN" if is_open else status)),
        "gross": round(_safe_float(row.get("gross_pnl_usd"), 0.0) or 0.0, 4) if not is_open else None,
        "fees": round(_safe_float(row.get("fees_usd"), 0.0) or 0.0, 4) if not is_open else None,
        "net": round(_safe_float(row.get("net_pnl_usd"), 0.0) or 0.0, 4) if not is_open else None,
        "r": round(_safe_float(row.get("realized_r"), 0.0) or 0.0, 3) if not is_open else None,
        "hold": round(_safe_float(row.get("hold_minutes"), 0.0) or 0.0, 1) if not is_open else None,
        "est_upnl": est_upnl,
        "note": sr,
    }


def _compute_stats(trades: List[Dict[str, Any]], today_ist_str: str) -> Dict[str, Any]:
    closed = [t for t in trades if t.get("outcome") != "OPEN" and t.get("status") == "CLOSED"]
    opens = [t for t in trades if t.get("outcome") == "OPEN" or t.get("status") == "OPEN"]
    wins = [t for t in closed if (t.get("r") or 0.0) > 0]
    losses = [t for t in closed if (t.get("r") or 0.0) <= 0]

    total_r = sum(t.get("r") or 0.0 for t in closed)
    net_usd = sum(t.get("net") or 0.0 for t in closed)
    gross_usd = sum(t.get("gross") or 0.0 for t in closed)
    fees_usd = sum(t.get("fees") or 0.0 for t in closed)

    gp_r = sum(t.get("r") or 0.0 for t in wins)
    gl_r = abs(sum(t.get("r") or 0.0 for t in losses))
    pf_r: Optional[float] = round(gp_r / gl_r, 2) if gl_r > 0 else (None if not gp_r else 99.99)

    gp_u = sum(t.get("net") or 0.0 for t in closed if (t.get("net") or 0.0) > 0)
    gl_u = abs(sum(t.get("net") or 0.0 for t in closed if (t.get("net") or 0.0) <= 0))
    pf_u: Optional[float] = round(gp_u / gl_u, 2) if gl_u > 0 else (None if not gp_u else 99.99)

    cum = 0.0
    peak = 0.0
    max_dd = 0.0
    for t in closed:
        cum += t.get("r") or 0.0
        if cum > peak:
            peak = cum
        if peak - cum > max_dd:
            max_dd = peak - cum

    today_closed = []
    for t in closed:
        ts_raw = t.get("exit_ts")
        if not ts_raw:
            continue
        try:
            dt = datetime.fromisoformat(str(ts_raw).replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            if dt.astimezone(IST).strftime("%Y-%m-%d") == today_ist_str:
                today_closed.append(t)
        except ValueError:
            continue

    tw = sum(1 for t in today_closed if (t.get("r") or 0.0) > 0)
    tl = len(today_closed) - tw

    return {
        "closed": len(closed),
        "open": len(opens),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate_pct": round((len(wins) / len(closed)) * 100.0, 1) if closed else 0.0,
        "total_r": round(total_r, 3),
        "pf_r": pf_r,
        "pf_usd": pf_u,
        "max_dd_r": round(max_dd, 3),
        "gross_usd": round(gross_usd, 4),
        "fees_usd": round(fees_usd, 4),
        "net_usd": round(net_usd, 4),
        "today_closed": len(today_closed),
        "today_wins": tw,
        "today_losses": tl,
        "today_net_usd": round(sum(t.get("net") or 0.0 for t in today_closed), 4),
        "today_r": round(sum(t.get("r") or 0.0 for t in today_closed), 3),
    }


def _fetch_ticker_cached(base_url: str, ttl_sec: float = 3.0) -> Dict[str, Any]:
    cache_key = f"ticker:{base_url}"
    now = time.monotonic()
    with _CACHE_LOCK:
        hit = _CACHES.get(cache_key)
        if hit and now - hit[0] < ttl_sec:
            return hit[1]

    stale = hit[1] if hit else None
    try:
        resp = requests.get(f"{base_url.rstrip('/')}/v2/tickers/XAUTUSD", timeout=3.0)
        resp.raise_for_status()
        res = resp.json().get("result") or {}
        quotes = res.get("quotes") or {}
        mark = _safe_float(res.get("mark_price"))
        spot = _safe_float(res.get("spot_price"))
        bid = _safe_float(quotes.get("best_bid"))
        ask = _safe_float(quotes.get("best_ask"))
        spread_bps = round(((ask - bid) / mark) * 10000.0, 2) if (ask and bid and mark and ask >= bid) else None
        payload = {
            "mark_price": round(mark, 2) if mark is not None else None,
            "spot_price": round(spot, 2) if spot is not None else None,
            "best_bid": round(bid, 2) if bid is not None else None,
            "best_ask": round(ask, 2) if ask is not None else None,
            "spread_bps": spread_bps,
            "source": "LIVE_TICKER",
            "fetched_at": datetime.now(timezone.utc).isoformat(),
        }
        with _CACHE_LOCK:
            _CACHES[cache_key] = (now, payload)
        return payload
    except Exception:
        if stale:
            return {**stale, "source": "STALE_TICKER"}
        return {
            "mark_price": None,
            "spot_price": None,
            "best_bid": None,
            "best_ask": None,
            "spread_bps": None,
            "source": "UNAVAILABLE",
            "fetched_at": None,
        }


def _fetch_account_cached(env_vals: Dict[str, str], base_url: str, ttl_sec: float = 10.0) -> Dict[str, Any]:
    api_key = (env_vals.get("DELTA_EXCHANGE_API_KEY") or "").strip()
    api_secret = (env_vals.get("DELTA_EXCHANGE_API_SECRET") or "").strip()
    if not api_key or not api_secret or api_key.startswith("<") or api_secret.startswith("<"):
        return {
            "is_valid": False,
            "source": "NO_CREDENTIALS",
            "equity": None,
            "available_margin": None,
            "used_margin": None,
            "unrealized_pnl": None,
            "open_positions": [],
            "open_orders_count": 0,
            "synced_at": None,
        }

    cache_key = "account_state"
    now = time.monotonic()
    with _CACHE_LOCK:
        hit = _CACHES.get(cache_key)
        if hit and now - hit[0] < ttl_sec:
            return hit[1]

    stale = hit[1] if hit else None
    try:
        from market_data.delta_exchange import DeltaExchangeClient
        from services.delta_account_service import DeltaAccountService

        client = DeltaExchangeClient(
            api_key=api_key,
            api_secret=api_secret,
            base_url=base_url,
            enabled=True,
        )
        st = DeltaAccountService(client=client).get_account_state()
        if not st.is_valid:
            raise RuntimeError(st.error or "Account state invalid")

        clean_positions: List[Dict[str, Any]] = []
        for p in st.open_positions:
            size = _safe_int(p.get("size"), 0)
            if size == 0:
                continue
            entry_p = _safe_float(p.get("entry_price"), 0.0) or 0.0
            clean_positions.append({
                "symbol": str(p.get("product_symbol") or p.get("symbol") or "XAUTUSD"),
                "direction": "LONG" if size > 0 else "SHORT",
                "lots": abs(size),
                "entry_price": round(entry_p, 2),
                "mark_price": round(_safe_float(p.get("mark_price"), 0.0) or 0.0, 2) or None,
                "unrealized_pnl": round(_safe_float(p.get("unrealized_pnl"), 0.0) or 0.0, 4),
                "margin": round(_safe_float(p.get("margin"), 0.0) or 0.0, 4),
            })

        payload = {
            "is_valid": True,
            "source": "LIVE_API",
            "equity": round(float(st.equity), 4),
            "available_margin": round(float(st.available_margin), 4),
            "used_margin": round(float(st.used_margin), 4),
            "unrealized_pnl": round(float(st.unrealized_pnl), 4),
            "open_positions": clean_positions,
            "open_orders_count": len(st.open_orders),
            "synced_at": st.last_synced_at.isoformat() if st.last_synced_at else datetime.now(timezone.utc).isoformat(),
        }
        with _CACHE_LOCK:
            _CACHES[cache_key] = (now, payload)
        return payload
    except Exception:
        if stale:
            return {**stale, "source": "STALE_CACHE"}
        return {
            "is_valid": False,
            "source": "UNAVAILABLE",
            "equity": None,
            "available_margin": None,
            "used_margin": None,
            "unrealized_pnl": None,
            "open_positions": [],
            "open_orders_count": 0,
            "synced_at": None,
        }


def _fetch_services_cached(ttl_sec: float = 5.0) -> List[Dict[str, Any]]:
    cache_key = "systemd_services"
    now = time.monotonic()
    with _CACHE_LOCK:
        hit = _CACHES.get(cache_key)
        if hit and now - hit[0] < ttl_sec:
            return hit[1]

    items: List[Dict[str, Any]] = []
    for label, unit in _SERVICE_UNITS:
        try:
            state = subprocess.check_output(
                ["systemctl", "is-active", unit],
                text=True,
                stderr=subprocess.DEVNULL,
                timeout=2.0,
            ).strip()
        except Exception:
            state = "unknown"
        restarts: Optional[int] = None
        if not unit.endswith(".timer"):
            try:
                raw_r = subprocess.check_output(
                    ["systemctl", "show", "-p", "NRestarts", "--value", unit],
                    text=True,
                    stderr=subprocess.DEVNULL,
                    timeout=2.0,
                ).strip()
                restarts = int(raw_r) if raw_r != "" else None
            except Exception:
                restarts = None
        items.append({"label": label, "unit": unit, "state": state or "unknown", "restarts": restarts})

    with _CACHE_LOCK:
        _CACHES[cache_key] = (now, items)
    return items


def parse_filter_outcomes(
    log_path: Path,
    today_ist_str: str,
    step1_start_utc: datetime = DEFAULT_STEP1_START_UTC,
    max_bytes: int = 1_048_576,
) -> Dict[str, List[List[Any]]]:
    """Parse recent ema20_live.log candle evaluations into sorted [label, count] lists."""
    if not log_path.exists():
        return {"step1": [], "today_ist": []}

    try:
        size = log_path.stat().st_size
        with log_path.open("rb") as fh:
            if size > max_bytes:
                fh.seek(size - max_bytes)
            txt = fh.read().decode("utf-8", errors="replace")
    except OSError:
        return {"step1": [], "today_ist": []}

    counts_step1: Dict[str, int] = {}
    counts_today: Dict[str, int] = {}

    for block in re.split(r"(?=Last Completed Candle:)", txt):
        m_ts = re.search(r"Last Completed Candle:\s*(\d{4}-\d{2}-\d{2})\s+(\d{2}:\d{2}:\d{2})", block)
        if not m_ts:
            continue
        try:
            dt_utc = datetime.strptime(f"{m_ts.group(1)} {m_ts.group(2)}", "%Y-%m-%d %H:%M:%S").replace(
                tzinfo=timezone.utc
            )
        except ValueError:
            continue
        m_status = re.search(r"Status:\s*(.+)", block)
        m_fail = re.search(r"\[FAIL\]\s*Ema20 Crossover\s*\(([^)]+)\)", block)
        m_reason = re.search(r"Engine Decision:\s*(.+)", block)

        label: Optional[str] = None
        if m_fail:
            code = m_fail.group(1).strip()
            label = _FILTER_LABEL_MAP.get(code, code.replace("_", " ").capitalize())
        elif m_status and "NO TRADE" not in m_status.group(1):
            label = "Passed"
        elif m_status and "NO TRADE" in m_status.group(1):
            rtxt = (m_reason.group(1) if m_reason else "").lower()
            if "overextended" in rtxt:
                label = "Overextended below EMA20"
            elif "above ema20" in rtxt:
                label = "Close above EMA20"
            elif "chop" in rtxt and "14" in rtxt:
                label = "High chop (CHOP14 ≥ 61.8)"
            elif "atr" in rtxt or "volatility" in rtxt:
                label = "Low volatility chop"
            elif "volume" in rtxt:
                label = "Low volume ratio"
            elif "slope" in rtxt:
                label = "EMA20 slope not negative"
            elif "cooldown" in rtxt or "daily" in rtxt or "loss" in rtxt:
                label = "Cooldown / Risk guard"
            else:
                label = "Other NO TRADE"

        if not label:
            continue
        if dt_utc.astimezone(IST).strftime("%Y-%m-%d") == today_ist_str:
            counts_today[label] = counts_today.get(label, 0) + 1
        if dt_utc >= step1_start_utc:
            counts_step1[label] = counts_step1.get(label, 0) + 1

    sort_fn = lambda d: [[k, v] for k, v in sorted(d.items(), key=lambda kv: (-kv[1], kv[0]))]
    return {"step1": sort_fn(counts_step1), "today_ist": sort_fn(counts_today)}


def _fetch_filters_cached(log_path: Path, today_ist_str: str, ttl_sec: float = 5.0) -> Dict[str, List[List[Any]]]:
    cache_key = f"filters:{log_path}:{today_ist_str}"
    now = time.monotonic()
    with _CACHE_LOCK:
        hit = _CACHES.get(cache_key)
        if hit and now - hit[0] < ttl_sec:
            return hit[1]
    res = parse_filter_outcomes(log_path, today_ist_str)
    with _CACHE_LOCK:
        _CACHES[cache_key] = (now, res)
    return res


def _extract_safe_config(env_vals: Dict[str, str], equity: Optional[float], mark_price: Optional[float]) -> Dict[str, Any]:
    filtered = {k: env_vals[k] for k in _NON_SECRET_CFG_KEYS if k in env_vals}
    risk_pct = _safe_float(filtered.get("ORB_MAX_RISK_PCT"), 2.0) or 2.0
    max_margin_pct = _safe_float(filtered.get("ORB_MAX_MARGIN_PCT_EQUITY"), 10.0) or 10.0
    max_live_lots = _safe_int(filtered.get("ORB_MAX_LIVE_LOTS"), 2)
    daily_loss_pct = _safe_float(filtered.get("ORB_DAILY_LOSS_LIMIT_PCT"), 5.0) or 5.0
    fixed_sl = _safe_float(filtered.get("EMA20_FIXED_SL_USD"), 10.0) or 10.0
    contract_size = _safe_float(filtered.get("CONTRACT_SIZE_XAUT"), 0.001) or 0.001
    leverage = _safe_float(filtered.get("DEFAULT_LEVERAGE"), 100.0) or 100.0
    fee_side = _safe_float(filtered.get("FEE_PCT_PER_SIDE"), 0.0118) or 0.0118

    est_lots: Optional[int] = None
    est_risk_usd: Optional[float] = None
    est_risk_pct: Optional[float] = None
    est_margin_usd: Optional[float] = None
    est_margin_pct: Optional[float] = None

    if equity and equity > 0 and mark_price and mark_price > 0 and fixed_sl > 0:
        from config.orb_settings import ORBSettings
        from risk.position_sizing import size_position

        sizing_cfg = ORBSettings(
            mode="LIVE",
            risk_pct=risk_pct,
            max_margin_pct_equity=max_margin_pct,
            max_live_lots=max_live_lots,
            contract_size_xaut=contract_size,
            leverage=leverage,
            fee_pct_per_side=fee_side,
        )
        dec = size_position(mark_price, mark_price + fixed_sl, equity, sizing_cfg)
        if dec.approved:
            est_lots = dec.lots
            est_risk_usd = round(dec.estimated_loss_at_sl, 4)
            est_risk_pct = round((dec.estimated_loss_at_sl / equity) * 100.0, 2)
            est_margin_usd = round(dec.estimated_margin, 4)
            est_margin_pct = round((dec.estimated_margin / equity) * 100.0, 2)

    return {
        "allow_high_risk_pct": _safe_bool(filtered.get("ALLOW_HIGH_RISK_PCT"), False),
        "risk_pct": risk_pct,
        "max_margin_pct_equity": max_margin_pct,
        "max_live_lots": max_live_lots,
        "daily_loss_limit_pct": daily_loss_pct,
        "enable_multi_stage_exits": _safe_bool(filtered.get("ENABLE_MULTI_STAGE_EXITS"), False),
        "exit_trail_mode": filtered.get("EXIT_TRAIL_MODE", "LADDER"),
        "profit_lock_trigger_r": _safe_float(filtered.get("PROFIT_LOCK_TRIGGER_R"), 1.5),
        "profit_lock_r": _safe_float(filtered.get("PROFIT_LOCK_R"), 0.75),
        "fixed_sl_usd": fixed_sl,
        "ema20_disable_ema_exit": _safe_bool(filtered.get("EMA20_DISABLE_EMA_EXIT"), False),
        "ema20_allow_long": _safe_bool(filtered.get("EMA20_ALLOW_LONG"), False),
        "ema20_max_extension_atr": _safe_float(filtered.get("EMA20_MAX_EXTENSION_ATR"), 1.25),
        "ema20_min_atr_usd": _safe_float(filtered.get("EMA20_MIN_ATR_USD"), 2.0),
        "ema20_min_1h_volume_ratio": _safe_float(filtered.get("EMA20_MIN_1H_VOLUME_RATIO"), 0.5),
        "ema20_max_chop_14": _safe_float(filtered.get("EMA20_MAX_CHOP_14"), 61.8),
        "est_lots": est_lots,
        "est_risk_usd": est_risk_usd,
        "est_risk_pct": est_risk_pct,
        "est_margin_usd": est_margin_usd,
        "est_margin_pct": est_margin_pct,
    }


def _extract_next_news(news_path: Path, now_utc: datetime) -> Optional[Dict[str, str]]:
    raw = _load_json_safe(news_path)
    events = raw.get("events", []) if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
    upcoming: List[Tuple[datetime, str]] = []
    for ev in events:
        if not isinstance(ev, dict):
            continue
        ts_raw = ev.get("timestamp")
        title = str(ev.get("title") or "").strip()
        if not ts_raw or not title:
            continue
        try:
            dt = datetime.fromisoformat(str(ts_raw).replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            if dt >= now_utc - timedelta(minutes=30):
                upcoming.append((dt, title))
        except ValueError:
            continue
    if not upcoming:
        return None
    upcoming.sort(key=lambda pair: pair[0])
    dt, title = upcoming[0]
    return {
        "title": title,
        "timestamp_utc": dt.isoformat(),
        "time_ist": dt.astimezone(IST).strftime("%d %b %H:%M IST"),
    }


def build_live_dashboard_snapshot(
    *,
    env_path: Path = DEFAULT_EMA20_ENV_PATH,
    ema20_db: Path = DEFAULT_EMA20_DB,
    paper_db: Path = DEFAULT_PAPER_DB,
    paper_both_db: Path = DEFAULT_EMA20_PAPER_BOTH_DB,
    ws_db: Path = DEFAULT_WS_DB,
    ws_status_path: Path = DEFAULT_WS_STATUS,
    ws_news_path: Path = DEFAULT_WS_NEWS,
    ema20_log: Path = DEFAULT_EMA20_LOG,
    fetch_exchange: bool = True,
    check_services: bool = True,
) -> Dict[str, Any]:
    """Assemble the strictly read-only live dashboard payload."""
    now_utc = datetime.now(timezone.utc)
    now_ist = now_utc.astimezone(IST)
    today_ist_str = now_ist.strftime("%Y-%m-%d")

    env_vals = _parse_env_file(env_path)
    base_url = (env_vals.get("DELTA_EXCHANGE_BASE_URL") or env_vals.get("DELTA_API_BASE_URL") or _DEFAULT_API_BASE_URL).strip()

    if fetch_exchange:
        ticker = _fetch_ticker_cached(base_url, ttl_sec=3.0)
        account = _fetch_account_cached(env_vals, base_url, ttl_sec=10.0)
    else:
        ticker = {
            "mark_price": None,
            "spot_price": None,
            "best_bid": None,
            "best_ask": None,
            "spread_bps": None,
            "source": "DISABLED",
            "fetched_at": None,
        }
        account = {
            "is_valid": False,
            "source": "DISABLED",
            "equity": None,
            "available_margin": None,
            "used_margin": None,
            "unrealized_pnl": None,
            "open_positions": [],
            "open_orders_count": 0,
            "synced_at": None,
        }

    ws_raw = _load_json_safe(ws_status_path)
    mark_price = ticker.get("mark_price") or _safe_float(ws_raw.get("mark_price")) or _safe_float(ws_raw.get("price"))

    live_rows = [_format_trade(r, mark_price=mark_price, is_live=True) for r in _read_trades_readonly(ema20_db)]
    paper_rows = [
        _format_trade(r, mark_price=mark_price, is_live=False)
        for r in _read_trades_readonly(paper_db, strategy_filter="EMA9_21_FVG")
    ]
    paper_both_rows = [
        _format_trade(r, mark_price=mark_price, is_live=False)
        for r in _read_trades_readonly(paper_both_db)
    ]
    ws_rows = [_format_trade(r, mark_price=mark_price, is_live=False) for r in _read_trades_readonly(ws_db)]

    # Attach open journal SL/TP onto any live exchange open position
    open_journal_live = next((t for t in reversed(live_rows) if t["outcome"] == "OPEN"), None)
    if open_journal_live and account.get("open_positions"):
        for pos in account["open_positions"]:
            pos["stop_loss"] = open_journal_live.get("sl")
            pos["take_profit"] = open_journal_live.get("tp")
            pos["journal_id"] = open_journal_live.get("id")

    live_stats = _compute_stats(live_rows, today_ist_str)
    paper_stats = _compute_stats(paper_rows, today_ist_str)
    paper_both_stats = _compute_stats(paper_both_rows, today_ist_str)
    pb_closed = [t for t in paper_both_rows if t["outcome"] != "OPEN" and t["status"] == "CLOSED"]
    pb_short = [t for t in pb_closed if t["direction"] == "SHORT"]
    pb_long = [t for t in pb_closed if t["direction"] == "LONG"]
    ws_stats = _compute_stats(ws_rows, today_ist_str)

    step1_rows = [t for t in live_rows if t["id"] >= 13 and t["outcome"] != "OPEN"]
    step1_wins = sum(1 for t in step1_rows if (t.get("r") or 0.0) > 0)
    step1_r = round(sum(t.get("r") or 0.0 for t in step1_rows), 3)

    services = _fetch_services_cached(ttl_sec=5.0) if check_services else []
    filters = _fetch_filters_cached(ema20_log, today_ist_str, ttl_sec=5.0)

    ws_status = {
        "feed_mode": str(ws_raw.get("feed_mode") or "UNKNOWN"),
        "ws_connected": bool(ws_raw.get("ws_connected", False)),
        "spread_bps": _safe_float(ws_raw.get("spread_bps")),
        "obi_top5": _safe_float(ws_raw.get("obi_top5")),
        "last_msg_age_sec": _safe_float(ws_raw.get("last_msg_age_sec")),
        "completed_1m": _safe_int(ws_raw.get("completed_1m"), 0),
        "completed_5m": _safe_int(ws_raw.get("completed_5m"), 0),
        "total_reconnects": _safe_int(ws_raw.get("total_reconnects"), 0),
        "news_blackout": bool(ws_raw.get("news_blackout", False)),
        "readiness_state": str(ws_raw.get("readiness_state") or "UNKNOWN"),
        "updated_at": ws_raw.get("updated_at"),
    }

    safe_cfg = _extract_safe_config(env_vals, account.get("equity"), mark_price)

    return {
        "snapshot_utc": now_utc.isoformat(),
        "snapshot_ist": now_ist.strftime("%d %b %Y, %H:%M:%S IST"),
        "today_ist": today_ist_str,
        "ticker": ticker,
        "mark_price": mark_price,
        "account": account,
        "config": safe_cfg,
        "services": services,
        "ws_status": ws_status,
        "next_news": _extract_next_news(ws_news_path, now_utc),
        "live_ema20": live_rows,
        "live_stats": {
            **live_stats,
            "step1_closed": len(step1_rows),
            "step1_wins": step1_wins,
            "step1_losses": len(step1_rows) - step1_wins,
            "step1_r": step1_r,
        },
        "paper_fvg": paper_rows,
        "paper_stats": paper_stats,
        "paper_both": paper_both_rows,
        "paper_both_stats": {
            **paper_both_stats,
            "short_closed": len(pb_short),
            "short_r": round(sum(t.get("r") or 0.0 for t in pb_short), 3),
            "long_closed": len(pb_long),
            "long_r": round(sum(t.get("r") or 0.0 for t in pb_long), 3),
        },
        "ws_shadow": ws_rows,
        "ws_stats": ws_stats,
        "filters": filters,
    }


LIVE_DASHBOARD_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover" />
  <title>XAUTUSD Live Trading Dashboard</title>
  <style>
    :root {
      --bg: #f5f4f0;
      --card: #ffffff;
      --subtle: #efede6;
      --ink: #1c1c1a;
      --mute: #64635c;
      --line: #e2dfd7;
      --up: #127a4b;
      --dn: #b7372f;
      --warn: #a15c07;
      --accent: #2266b3;
      --chart2: #6d4aff;
      color-scheme: light;
    }
    @media (prefers-color-scheme: dark) {
      :root:not([data-theme="light"]) {
        --bg: #151513;
        --card: #1f1f1c;
        --subtle: #282824;
        --ink: #f0efe9;
        --mute: #a3a29a;
        --line: #34332d;
        --up: #4cc88a;
        --dn: #f07a70;
        --warn: #f0b354;
        --accent: #68a4f1;
        --chart2: #a58dff;
        color-scheme: dark;
      }
    }
    :root[data-theme="dark"] {
      --bg: #151513;
      --card: #1f1f1c;
      --subtle: #282824;
      --ink: #f0efe9;
      --mute: #a3a29a;
      --line: #34332d;
      --up: #4cc88a;
      --dn: #f07a70;
      --warn: #f0b354;
      --accent: #68a4f1;
      --chart2: #a58dff;
      color-scheme: dark;
    }
    *, *::before, *::after { box-sizing: border-box; }
    html { scroll-padding-top: env(safe-area-inset-top, 0px); }
    body {
      margin: 0;
      padding: max(14px, env(safe-area-inset-top, 0px)) 14px max(24px, env(safe-area-inset-bottom, 0px));
      background: var(--bg);
      color: var(--ink);
      font: 14px/1.45 system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
    }
    main, header, footer { max-width: 1080px; margin: 0 auto; }
    .skip-link:where(:not(:focus-within, :active)) {
      position: absolute; clip-path: inset(50%); overflow: hidden;
      width: 1px; height: 1px; margin: -1px; padding: 0; border: 0; white-space: nowrap;
    }
    .skip-link:focus-visible {
      position: fixed; top: 12px; left: 12px; z-index: 50;
      padding: 8px 12px; border-radius: 8px; background: var(--accent); color: #fff; font-weight: 600;
    }
    :where(a, button, input, select, [tabindex="0"]):focus-visible {
      outline: 2px solid var(--accent); outline-offset: 2px;
    }
    header {
      display: flex; flex-wrap: wrap; justify-content: space-between; align-items: flex-end;
      gap: 10px; padding-bottom: 12px; border-bottom: 1px solid var(--line); margin-bottom: 14px;
    }
    h1 { font-size: 22px; margin: 0; letter-spacing: -0.02em; }
    h2 { font-size: 15px; margin: 0; }
    p { margin: 2px 0 0; color: var(--mute); font-size: 13px; }
    .pill-row { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; }
    .pill {
      display: inline-flex; align-items: center; gap: 6px;
      padding: 4px 10px; border-radius: 999px; font-size: 12px; font-weight: 600;
      background: var(--card); border: 1px solid var(--line);
    }
    .dot { width: 8px; height: 8px; border-radius: 999px; background: var(--mute); }
    .dot.live { background: var(--up); box-shadow: 0 0 0 3px color-mix(in srgb, var(--up) 22%, transparent); }
    .dot.warn { background: var(--warn); }
    .dot.err { background: var(--dn); }
    .btn, .select-ctl, .input-ctl {
      min-height: 34px; padding: 0 10px; border-radius: 8px;
      border: 1px solid var(--line); background: var(--card); color: var(--ink);
      font: inherit; font-size: 12px; font-weight: 600; cursor: pointer;
    }
    .input-ctl { cursor: text; font-weight: 400; min-width: 190px; flex: 1 1 190px; }
    .btn.primary { background: var(--accent); color: #fff; border-color: var(--accent); }
    .btn.ghost { background: transparent; color: var(--mute); }
    .card {
      background: var(--card); border: 1px solid var(--line);
      border-radius: 12px; padding: 14px; min-width: 0;
    }
    .auth-card { margin-bottom: 14px; }
    .auth-form { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin-top: 8px; }
    .toolbar {
      display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between;
      gap: 8px; margin-bottom: 14px;
    }
    .grid { display: grid; gap: 12px; margin-bottom: 14px; }
    .kpi-grid { grid-template-columns: repeat(auto-fit, minmax(175px, 1fr)); }
    .two-col { grid-template-columns: repeat(auto-fit, minmax(min(100%, 420px), 1fr)); }
    .kpi-label { font-size: 12px; color: var(--mute); }
    .kpi-val { font-size: 21px; font-weight: 700; margin-top: 2px; font-variant-numeric: tabular-nums; }
    .kpi-sub { font-size: 12px; color: var(--mute); margin-top: 3px; font-variant-numeric: tabular-nums; }
    .up { color: var(--up); } .dn { color: var(--dn); } .warn { color: var(--warn); }
    .mono { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-variant-numeric: tabular-nums; }
    .open-banner {
      border-color: var(--up); margin-bottom: 14px;
      display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 10px;
    }
    .card-head {
      display: flex; flex-wrap: wrap; justify-content: space-between; align-items: baseline;
      gap: 8px; margin-bottom: 8px;
    }
    figure { margin: 0 0 10px; }
    figcaption { font-size: 12px; color: var(--mute); margin-top: 4px; }
    svg.chart { width: 100%; height: auto; display: block; }
    .table-wrap {
      overflow: auto; max-inline-size: 100%; max-block-size: min(400px, 65vh);
      container-type: inline-size;
    }
    table { width: 100%; border-collapse: separate; border-spacing: 0; font-variant-numeric: tabular-nums; }
    thead { position: sticky; inset-block-start: 0; z-index: 2; background: var(--card); }
    tbody th { position: sticky; inset-inline-start: 0; z-index: 1; background: var(--card); font-weight: 600; }
    th, td {
      padding: 6px 8px; border-bottom: 1px solid var(--line);
      text-align: right; white-space: nowrap; font-size: 13px;
    }
    thead th { font-size: 12px; color: var(--mute); font-weight: 600; text-transform: uppercase; letter-spacing: 0.03em; }
    th:first-child, td:first-child { text-align: left; }
    tr.trade-row { cursor: pointer; }
    tr.trade-row:hover td, tr.trade-row:hover th { background: var(--subtle); }
    .badge {
      display: inline-block; margin-left: 6px; padding: 1px 6px; border-radius: 5px;
      font-size: 12px; font-weight: 500; color: var(--mute); background: var(--subtle);
      border: 1px solid var(--line);
    }
    .seg {
      display: inline-flex; border: 1px solid var(--line); border-radius: 8px;
      background: var(--bg); padding: 2px; gap: 2px;
    }
    .seg button {
      min-height: 28px; padding: 0 9px; border-radius: 6px; border: 1px solid transparent;
      background: transparent; color: var(--mute); font-size: 12px; font-weight: 600; cursor: pointer;
    }
    .seg button[aria-pressed="true"] {
      background: var(--card); color: var(--ink); border-color: var(--line);
    }
    .bar-wrap { display: flex; align-items: center; justify-content: flex-end; gap: 8px; }
    .bar-bg { width: 58px; height: 8px; border-radius: 999px; background: var(--subtle); overflow: hidden; }
    .bar-fill { display: block; height: 100%; border-radius: 999px; }
    .kv-list { margin-top: 10px; padding-top: 8px; border-top: 1px solid var(--line); display: grid; gap: 4px; font-size: 12px; color: var(--mute); }
    .kv-row { display: flex; flex-wrap: wrap; justify-content: space-between; gap: 8px; }
    .err-msg { color: var(--dn); font-size: 12px; margin-top: 6px; min-height: 16px; }
    .hidden { display: none !important; }
    .sr-only {
      position: absolute; width: 1px; height: 1px; overflow: hidden; clip-path: inset(50%); white-space: nowrap;
    }
    @container (width < 460px) {
      table.stack, table.stack thead, table.stack tbody, table.stack tr, table.stack th, table.stack td { display: block; }
      table.stack thead { display: none; }
      table.stack tbody tr { margin-bottom: 10px; border: 1px solid var(--line); border-radius: 8px; overflow: hidden; }
      table.stack tbody th { position: sticky; inset-block-start: 0; background: var(--subtle); text-align: left; }
      table.stack tbody td { display: flex; justify-content: space-between; gap: 10px; white-space: normal; text-align: right; }
      table.stack tbody td::before { color: var(--mute); font-weight: 500; text-align: left; }
      table.stack td:nth-child(2)::before { content: var(--l2) ": "; }
      table.stack td:nth-child(3)::before { content: var(--l3) ": "; }
      table.stack td:nth-child(4)::before { content: var(--l4) ": "; }
      table.stack td:nth-child(5)::before { content: var(--l5) ": "; }
      table.stack td:nth-child(6)::before { content: var(--l6) ": "; }
    }
    dialog {
      border: 1px solid var(--line); border-radius: 12px; padding: 16px;
      background: var(--card); color: var(--ink); width: min(92vw, 460px);
    }
    dialog::backdrop { background: rgba(0, 0, 0, 0.45); }
    .dlg-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; margin: 12px 0; }
    .dlg-tri { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 8px; margin: 10px 0; text-align: center; }
    .dlg-box { background: var(--bg); border: 1px solid var(--line); border-radius: 8px; padding: 8px 10px; font-variant-numeric: tabular-nums; }
    footer {
      display: flex; flex-wrap: wrap; justify-content: space-between; gap: 8px;
      padding-top: 10px; border-top: 1px solid var(--line); font-size: 12px; color: var(--mute);
    }
    a.link { color: var(--accent); text-decoration: none; font-weight: 600; font-size: 12px; }
    a.link:hover { text-decoration: underline; }
  </style>
</head>
<body>
  <a href="#main-content" class="skip-link">Skip to main content</a>

  <header>
    <div>
      <h1>XAUTUSD live trading dashboard</h1>
      <p id="header-sub">Real-time read-only view from EC2 · connect with your Monitoring API key.</p>
    </div>
    <div class="pill-row">
      <span class="pill" id="conn-pill" role="status" aria-live="polite">
        <span class="dot" id="conn-dot" aria-hidden="true"></span>
        <span id="conn-text">Disconnected</span>
      </span>
      <span class="pill hidden" id="news-pill"></span>
      <button type="button" class="btn ghost" id="theme-btn" aria-label="Toggle color theme">Theme</button>
      <a href="/paper" class="btn ghost" style="display:inline-flex;align-items:center;text-decoration:none;">/paper</a>
    </div>
  </header>

  <main id="main-content" tabindex="-1">
    <section class="card auth-card" id="auth-card" aria-label="Authentication">
      <h2>Connect to real-time EC2 feed</h2>
      <p>Uses the same <span class="mono">MONITORING_API_KEY</span> as <span class="mono">/paper</span>. Stored only in this browser tab (<span class="mono">sessionStorage</span>).</p>
      <form class="auth-form" id="auth-form">
        <label for="token-input" class="sr-only">Monitoring API key</label>
        <input id="token-input" type="password" autocomplete="off" placeholder="Enter MONITORING_API_KEY" class="input-ctl" required />
        <button type="submit" class="btn primary">Connect</button>
      </form>
      <div class="err-msg" id="auth-err" role="alert"></div>
    </section>

    <div id="dash-content" class="hidden">
      <div class="toolbar">
        <div class="pill-row">
          <span class="pill mono" id="live-price-pill">XAUTUSD —</span>
          <span class="pill" id="spread-pill">Spread —</span>
        </div>
        <div class="pill-row">
          <label for="interval-select" class="sr-only">Auto-refresh interval</label>
          <select id="interval-select" class="select-ctl">
            <option value="5000">Auto: 5s</option>
            <option value="10000" selected>Auto: 10s</option>
            <option value="30000">Auto: 30s</option>
            <option value="0">Auto: Paused</option>
          </select>
          <button type="button" class="btn" id="refresh-btn">Refresh</button>
          <button type="button" class="btn ghost" id="disconnect-btn">Lock</button>
        </div>
      </div>

      <section id="open-pos-banner" class="card open-banner hidden" aria-label="Open live position"></section>

      <section class="grid kpi-grid" id="kpi-grid" aria-label="Key metrics"></section>

      <section class="grid two-col" id="charts-grid" aria-label="Strategy performance"></section>

      <section class="card" id="ws-card" style="margin-bottom:14px;" aria-label="WebSocket shadow strategy"></section>

      <section class="card" id="pb-card" style="margin-bottom:14px;" aria-label="EMA20 paper L+S strategy"></section>

      <section class="grid two-col" aria-label="Operations and entry filters">
        <div class="card">
          <div class="card-head">
            <h2>Services</h2>
            <span class="kpi-label" id="svc-summary">—</span>
          </div>
          <div tabindex="0" role="region" aria-labelledby="svc-cap" class="table-wrap">
            <table>
              <caption id="svc-cap" class="sr-only">EC2 systemd services and restart counts</caption>
              <thead><tr><th scope="col">Service</th><th scope="col">State (restarts)</th></tr></thead>
              <tbody id="svc-tbody"></tbody>
            </table>
          </div>
          <div class="kv-list" id="cfg-list"></div>
        </div>

        <div class="card">
          <div class="card-head">
            <h2>Entry filter outcomes, live</h2>
            <div class="seg" role="group" aria-label="Filter timeframe">
              <button type="button" id="btn-step1" aria-pressed="true">Step 1</button>
              <button type="button" id="btn-today" aria-pressed="false">All Today IST</button>
            </div>
          </div>
          <p id="filter-sub" style="margin-bottom:8px;"></p>
          <div tabindex="0" role="region" aria-labelledby="flt-cap" class="table-wrap">
            <table>
              <caption id="flt-cap" class="sr-only">Live EMA20 entry filter outcomes</caption>
              <thead><tr><th scope="col">Outcome</th><th scope="col">Count</th><th scope="col">Share</th></tr></thead>
              <tbody id="flt-tbody"></tbody>
            </table>
          </div>
        </div>
      </section>
    </div>
  </main>

  <footer>
    <span>Strictly read-only · pauses automatically when this tab is hidden.</span>
    <span>Click any trade row for entry/exit context, SL/TP, and fees.</span>
  </footer>

  <dialog id="trade-dialog" aria-labelledby="dlg-title">
    <div style="display:flex;justify-content:space-between;align-items:flex-start;gap:10px;padding-bottom:8px;border-bottom:1px solid var(--line);">
      <div>
        <h2 id="dlg-title">Trade</h2>
        <p id="dlg-sub"></p>
      </div>
      <button type="button" class="btn" id="dlg-close">Close</button>
    </div>
    <div id="dlg-body"></div>
  </dialog>

  <script>
    const TOKEN_KEY = "paper_dash_api_key";
    const THEME_KEY = "live_dash_theme";
    let lastData = null;
    let filterMode = "step1";
    let pollTimer = null;
    let pollMs = 10000;
    let inFlight = false;

    const $ = (id) => document.getElementById(id);
    const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;" }[c]));
    const fmtS = (v, d = 3) => (v === null || v === undefined ? "—" : (v < 0 ? "−" : "+") + Math.abs(Number(v)).toFixed(d));
    const fmtUsdS = (v, d = 4) => (v === null || v === undefined ? "—" : (v < 0 ? "−$" : "+$") + Math.abs(Number(v)).toFixed(d));
    const clsS = (v) => (v === null || v === undefined ? "" : (v < 0 ? "dn" : "up"));
    function fmtIst(iso) {
      if (!iso) return "Open";
      try {
        return new Intl.DateTimeFormat("en-IN", {
          timeZone: "Asia/Kolkata", day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit", hour12: false
        }).format(new Date(iso)) + " IST";
      } catch { return String(iso); }
    }

    // Theme
    const savedTheme = localStorage.getItem(THEME_KEY);
    if (savedTheme === "dark" || savedTheme === "light") document.documentElement.dataset.theme = savedTheme;
    $("theme-btn").addEventListener("click", () => {
      const cur = document.documentElement.dataset.theme;
      const sysDark = window.matchMedia("(prefers-color-scheme: dark)").matches;
      const next = cur ? (cur === "dark" ? "light" : "dark") : (sysDark ? "light" : "dark");
      document.documentElement.dataset.theme = next;
      localStorage.setItem(THEME_KEY, next);
    });

    function setConn(state, text) {
      const dot = $("conn-dot");
      dot.className = "dot" + (state === "live" ? " live" : state === "warn" ? " warn" : state === "err" ? " err" : "");
      $("conn-text").textContent = text;
    }

    function buildChartSvg(trades, colorVar, idPrefix, title) {
      const closed = (trades || []).filter((t) => t.outcome !== "OPEN");
      let sum = 0;
      const pts = [{ label: "Start", val: 0 }, ...closed.map((t) => ({ label: `#${t.id}`, val: (sum += (t.r || 0)), r: t.r || 0 }))];
      const vals = pts.map((p) => p.val);
      const lo = Math.min(0, ...vals), hi = Math.max(0.5, ...vals);
      const span = hi - lo || 1;
      const W = 440, H = 170, pL = 42, pR = 16, pT = 14, pB = 26;
      const x = (i) => pL + (i / Math.max(1, pts.length - 1)) * (W - pL - pR);
      const y = (v) => H - pB - ((v - lo) / span) * (H - pT - pB);
      const poly = pts.map((p, i) => `${x(i).toFixed(1)},${y(p.val).toFixed(1)}`).join(" ");
      const area = `${x(0).toFixed(1)},${y(0).toFixed(1)} ${poly} ${x(pts.length - 1).toFixed(1)},${y(0).toFixed(1)}`;
      const ticks = [lo, 0, hi].filter((v, i, arr) => i === 0 || Math.abs(v - arr[i - 1]) > span * 0.14);
      const grid = ticks.map((v) => `<line x1="${pL}" x2="${W - pR}" y1="${y(v).toFixed(1)}" y2="${y(v).toFixed(1)}" stroke="var(--line)" stroke-dasharray="${v === 0 ? "" : "3 3"}"/><text x="${pL - 6}" y="${(y(v) + 4).toFixed(1)}" text-anchor="end" font-size="12" fill="var(--mute)">${v === 0 ? "0" : fmtS(v, 1)}</text>`).join("");
      const dots = pts.slice(1).map((p, idx) => {
        const i = idx + 1;
        return `<circle cx="${x(i).toFixed(1)}" cy="${y(p.val).toFixed(1)}" r="3.5" fill="${p.r >= 0 ? "var(--up)" : "var(--dn)"}" stroke="var(--card)" stroke-width="1.5"><title>${esc(p.label)}: ${fmtS(p.r, 3)}R (cum ${fmtS(p.val, 3)}R)</title></circle>`;
      }).join("");
      return `<figure><svg class="chart" role="img" viewBox="0 0 ${W} ${H}" aria-labelledby="${idPrefix}-t" aria-describedby="${idPrefix}-c">
        <title id="${idPrefix}-t">${esc(title)} cumulative R chart</title>${grid}
        <polygon points="${area}" fill="${colorVar}" fill-opacity="0.11"/>
        <polyline fill="none" stroke="${colorVar}" stroke-width="2.5" stroke-linejoin="round" stroke-linecap="round" points="${poly}"/>
        ${dots}
        <text x="${pL}" y="${H - 6}" font-size="12" fill="var(--mute)">Start</text>
        <text x="${W - pR}" y="${H - 6}" text-anchor="end" font-size="12" fill="var(--mute)">${esc(pts[pts.length - 1].label)} (${fmtS(sum, 2)}R)</text>
      </svg><figcaption id="${idPrefix}-c">${closed.length} closed trades · ending at ${fmtS(sum, 3)}R</figcaption></figure>`;
    }

    function renderStrategy(key, title, subtitle, trades, stats, colorVar) {
      const pfTxt = stats.pf_r === null || stats.pf_r === undefined ? "—" : Number(stats.pf_r).toFixed(2);
      const rows = (trades || []).map((t) => {
        const isOpen = t.outcome === "OPEN";
        const badge = t.tag ? `<span class="badge">${esc(t.tag)}</span>` : "";
        return `<tr class="trade-row" data-key="${esc(key)}" data-id="${t.id}" tabindex="0" aria-label="Trade #${t.id} details">
          <th scope="row">#${t.id}${badge}</th>
          <td style="color:var(--mute);font-size:12px;">${esc((t.reason || "").replaceAll("_", " "))}</td>
          <td class="${isOpen ? "warn" : clsS(t.r)}" style="font-weight:600;">${isOpen ? "OPEN" : fmtS(t.r, 3)}</td>
          <td class="${isOpen ? "" : clsS(t.net)}">${isOpen ? (t.est_upnl !== null ? fmtUsdS(t.est_upnl, 4) + "*" : "—") : fmtUsdS(t.net, 4)}</td>
        </tr>`;
      }).join("") || `<tr><td colspan="4" style="text-align:center;color:var(--mute);">No trades yet</td></tr>`;
      return `<article class="card">
        <div class="card-head">
          <div><h2>${esc(title)}</h2><p>${esc(subtitle)}</p></div>
          <div style="text-align:right;font-variant-numeric:tabular-nums;">
            <div class="${clsS(stats.total_r)}" style="font-weight:700;">${fmtS(stats.total_r, 3)}R</div>
            <div class="kpi-label">PF ${pfTxt} · ${stats.wins}W/${stats.losses}L · ${stats.win_rate_pct.toFixed(1)}%</div>
          </div>
        </div>
        ${buildChartSvg(trades, colorVar, `ch-${key}`, title)}
        <div tabindex="0" role="region" aria-labelledby="cap-${key}" class="table-wrap">
          <table class="stack" style="--l2:'Exit';--l3:'R';--l4:'Net $'">
            <caption id="cap-${key}" class="sr-only">${esc(title)} trades</caption>
            <thead><tr><th scope="col">Trade</th><th scope="col">Exit</th><th scope="col">R</th><th scope="col">Net $</th></tr></thead>
            <tbody>${rows}</tbody>
          </table>
        </div>
      </article>`;
    }

    function renderFilters() {
      if (!lastData) return;
      const list = filterMode === "step1" ? lastData.filters.step1 : lastData.filters.today_ist;
      const total = list.reduce((a, [, c]) => a + c, 0);
      $("filter-sub").textContent = filterMode === "step1"
        ? `Step 1 active window (since 30 Dec 10:59 IST) · ${total} evaluated 5m candles`
        : `All candles logged today (${lastData.today_ist} IST) · ${total} entries`;
      $("flt-tbody").innerHTML = list.map(([label, cnt]) => {
        const pct = total ? (cnt / total) * 100 : 0;
        const barCol = label === "Passed" ? "var(--up)" : "var(--accent)";
        return `<tr>
          <th scope="row" style="font-weight:400;">${esc(label)}</th>
          <td style="font-weight:600;">${cnt}</td>
          <td style="min-width:110px;"><div class="bar-wrap"><span class="bar-bg" aria-hidden="true"><span class="bar-fill" style="width:${Math.max(2, pct).toFixed(1)}%;background:${barCol};"></span></span><span class="kpi-label" style="min-width:34px;text-align:right;">${pct.toFixed(0)}%</span></div></td>
        </tr>`;
      }).join("") || `<tr><td colspan="3" style="text-align:center;color:var(--mute);">No log evaluations yet</td></tr>`;
      $("btn-step1").setAttribute("aria-pressed", filterMode === "step1" ? "true" : "false");
      $("btn-today").setAttribute("aria-pressed", filterMode === "today" ? "true" : "false");
    }

    function renderAll(d) {
      lastData = d;
      const acc = d.account || {};
      const cfg = d.config || {};
      const ls = d.live_stats || {};
      const ps = d.paper_stats || {};
      const ws = d.ws_status || {};
      const tk = d.ticker || {};

      $("header-sub").textContent = `Real-time EC2 snapshot · updated ${d.snapshot_ist} · account: ${acc.source || "—"}`;
      $("live-price-pill").textContent = d.mark_price ? `XAUTUSD $${Number(d.mark_price).toFixed(2)}` : "XAUTUSD —";
      $("spread-pill").textContent = tk.spread_bps !== null && tk.spread_bps !== undefined
        ? `Spread ${tk.spread_bps.toFixed(2)} bps`
        : (ws.spread_bps !== null ? `WS Spread ${ws.spread_bps.toFixed(2)} bps` : "Spread —");

      const np = $("news-pill");
      if (d.next_news) {
        np.textContent = `${d.next_news.title} · ${d.next_news.time_ist}`;
        np.classList.remove("hidden");
      } else {
        np.classList.add("hidden");
      }

      // Open position banner
      const banner = $("open-pos-banner");
      const openPos = acc.open_positions || [];
      if (openPos.length > 0) {
        const p = openPos[0];
        banner.innerHTML = `<div>
          <strong class="up">OPEN ${esc(p.direction)} · ${p.lots} lots (${esc(p.symbol)})</strong>
          <p class="mono">Entry $${Number(p.entry_price).toFixed(2)} · SL $${p.stop_loss ? Number(p.stop_loss).toFixed(2) : "—"} · TP $${p.take_profit ? Number(p.take_profit).toFixed(2) : "—"}</p>
        </div>
        <div style="text-align:right;font-variant-numeric:tabular-nums;">
          <div class="${clsS(p.unrealized_pnl)}" style="font-size:20px;font-weight:700;">uPnL ${fmtUsdS(p.unrealized_pnl, 4)}</div>
          <div class="kpi-label">Mark $${p.mark_price ? Number(p.mark_price).toFixed(2) : (d.mark_price ? Number(d.mark_price).toFixed(2) : "—")} · Margin $${Number(p.margin || 0).toFixed(4)}</div>
        </div>`;
        banner.classList.remove("hidden");
      } else {
        banner.classList.add("hidden");
      }

      // KPIs
      const eqTxt = acc.equity !== null && acc.equity !== undefined ? `$${Number(acc.equity).toFixed(4)}` : "—";
      const availTxt = acc.available_margin !== null && acc.available_margin !== undefined ? `$${Number(acc.available_margin).toFixed(4)}` : "—";
      const kpis = [
        { l: "Equity", v: eqTxt, s: `Avail ${availTxt} · ${openPos.length ? `${openPos.length} open` : "Flat"}`, c: "" },
        { l: "Live net, all time", v: fmtUsdS(ls.net_usd, 4), s: `${ls.closed} closed, ${ls.wins}W / ${ls.losses}L (${ls.win_rate_pct.toFixed(1)}%)`, c: clsS(ls.net_usd) },
        { l: "Live profit factor", v: ls.pf_r === null ? "—" : Number(ls.pf_r).toFixed(2), s: `${fmtS(ls.total_r, 3)}R · DD ${Number(ls.max_dd_r || 0).toFixed(2)}R`, c: "" },
        { l: "Today, live (IST)", v: fmtUsdS(ls.today_net_usd, 4), s: `${ls.today_closed} closed, ${ls.today_wins}W / ${ls.today_losses}L (${fmtS(ls.today_r, 3)}R)`, c: clsS(ls.today_net_usd) },
        { l: "Next sizing", v: cfg.est_lots ? `${cfg.est_lots} lots` : `Cap ${cfg.max_live_lots}`, s: cfg.est_risk_usd ? `Risk ~$${cfg.est_risk_usd.toFixed(2)} (${cfg.est_risk_pct}%)` : `Risk cap ${cfg.risk_pct}%`, c: "" },
      ];
      $("kpi-grid").innerHTML = kpis.map((k) => `<div class="card"><div class="kpi-label">${esc(k.l)}</div><div class="kpi-val ${k.c}">${esc(k.v)}</div><div class="kpi-sub">${esc(k.s)}</div></div>`).join("");

      const liveFirst = d.live_ema20.length ? d.live_ema20[0].id : 0;
      const liveLast = d.live_ema20.length ? d.live_ema20[d.live_ema20.length - 1].id : 0;
      const paperFirst = d.paper_fvg.length ? d.paper_fvg[0].id : 0;
      const paperLast = d.paper_fvg.length ? d.paper_fvg[d.paper_fvg.length - 1].id : 0;

      $("charts-grid").innerHTML =
        renderStrategy(
          "live_ema20",
          `Live EMA20 crossover (#${liveFirst}–${liveLast})`,
          `Fees $${Number(ls.fees_usd || 0).toFixed(4)} · Step 1: ${ls.step1_wins}W/${ls.step1_losses}L (${fmtS(ls.step1_r, 3)}R)`,
          d.live_ema20, ls, "var(--up)"
        ) +
        renderStrategy(
          "paper_fvg",
          `Paper EMA 9/21 FVG (#${paperFirst}–${paperLast})`,
          `${ps.closed}/30 closed · ${ps.open} open (*est. mark-to-market uPnL)`,
          d.paper_fvg, ps, "var(--chart2)"
        );

      // WS Shadow
      const wst = d.ws_stats || {};
      const wsRows = (d.ws_shadow || []).map((t) => {
        const isOpen = t.outcome === "OPEN";
        return `<tr class="trade-row" data-key="ws_shadow" data-id="${t.id}" tabindex="0" aria-label="WS shadow trade #${t.id} details">
          <th scope="row">#${t.id}</th>
          <td>$${t.entry.toFixed(2)}</td>
          <td style="color:var(--mute);font-size:12px;">$${t.sl.toFixed(2)} / $${t.tp.toFixed(2)}</td>
          <td style="color:var(--mute);font-size:12px;">${esc((t.reason || "").replaceAll("_", " "))}</td>
          <td class="${isOpen ? "warn" : clsS(t.r)}" style="font-weight:600;">${isOpen ? "OPEN" : fmtS(t.r, 3)}</td>
          <td class="${isOpen ? "" : clsS(t.net)}">${isOpen ? (t.est_upnl !== null ? fmtUsdS(t.est_upnl, 4) + "*" : "—") : fmtUsdS(t.net, 4)}</td>
        </tr>`;
      }).join("") || `<tr><td colspan="6" style="text-align:center;color:var(--mute);">No WS shadow trades yet</td></tr>`;
      $("ws-card").innerHTML = `<div class="card-head">
          <div>
            <h2>WebSocket shadow — EMA20 crossover (PAPER)</h2>
            <p class="mono">Mode=${esc(ws.feed_mode)} · Spread ${ws.spread_bps !== null ? ws.spread_bps.toFixed(2) + "bps" : "—"} · OBI5 ${ws.obi_top5 !== null ? ws.obi_top5.toFixed(2) : "—"} · ${ws.completed_1m}×1m / ${ws.completed_5m}×5m · Reconnects ${ws.total_reconnects}</p>
          </div>
          <div style="text-align:right;font-variant-numeric:tabular-nums;">
            <div class="${clsS(wst.total_r)}" style="font-weight:700;">${fmtS(wst.total_r, 3)}R</div>
            <div class="kpi-label">${wst.wins}W/${wst.losses}L closed · ${wst.open} open</div>
          </div>
        </div>
        <div tabindex="0" role="region" aria-labelledby="ws-cap" class="table-wrap">
          <table class="stack" style="--l2:'Entry';--l3:'SL/TP';--l4:'Exit';--l5:'R';--l6:'Net $'">
            <caption id="ws-cap" class="sr-only">WebSocket shadow paper trades</caption>
            <thead><tr><th scope="col">Trade</th><th scope="col">Entry</th><th scope="col">SL / TP</th><th scope="col">Exit</th><th scope="col">R</th><th scope="col">Net $</th></tr></thead>
            <tbody>${wsRows}</tbody>
          </table>
        </div>`;

      // Paper EMA20 (LONG + SHORT)
      const pbs = d.paper_both_stats || {};
      const pbRows = (d.paper_both || []).map((t) => {
        const isOpen = t.outcome === "OPEN";
        return `<tr class="trade-row" data-key="paper_both" data-id="${t.id}" tabindex="0" aria-label="Paper EMA20 L+S trade #${t.id} details">
          <th scope="row">#${t.id} <span class="badge">${esc(t.direction)}</span></th>
          <td>$${t.entry.toFixed(2)}</td>
          <td style="color:var(--mute);font-size:12px;">$${t.sl.toFixed(2)} / $${t.tp.toFixed(2)}</td>
          <td style="color:var(--mute);font-size:12px;">${esc((t.reason || "").replaceAll("_", " "))}</td>
          <td class="${isOpen ? "warn" : clsS(t.r)}" style="font-weight:600;">${isOpen ? "OPEN" : fmtS(t.r, 3)}</td>
          <td class="${isOpen ? "" : clsS(t.net)}">${isOpen ? (t.est_upnl !== null ? fmtUsdS(t.est_upnl, 4) + "*" : "—") : fmtUsdS(t.net, 4)}</td>
        </tr>`;
      }).join("") || `<tr><td colspan="6" style="text-align:center;color:var(--mute);">No paper EMA20 L+S trades yet</td></tr>`;
      $("pb-card").innerHTML = `<div class="card-head">
          <div>
            <h2>EMA20 Paper (LONG + SHORT)</h2>
            <p class="mono">SHORT: ${pbs.short_closed || 0} closed (${fmtS(pbs.short_r || 0, 3)}R) · LONG: ${pbs.long_closed || 0} closed (${fmtS(pbs.long_r || 0, 3)}R)</p>
          </div>
          <div style="text-align:right;font-variant-numeric:tabular-nums;">
            <div class="${clsS(pbs.total_r)}" style="font-weight:700;">${fmtS(pbs.total_r || 0, 3)}R</div>
            <div class="kpi-label">${pbs.wins || 0}W/${pbs.losses || 0}L closed · ${pbs.open || 0} open</div>
          </div>
        </div>
        <div tabindex="0" role="region" aria-labelledby="pb-cap" class="table-wrap">
          <table class="stack" style="--l2:'Entry';--l3:'SL/TP';--l4:'Exit';--l5:'R';--l6:'Net $'">
            <caption id="pb-cap" class="sr-only">EMA20 Paper LONG and SHORT trades</caption>
            <thead><tr><th scope="col">Trade</th><th scope="col">Entry</th><th scope="col">SL / TP</th><th scope="col">Exit</th><th scope="col">R</th><th scope="col">Net $</th></tr></thead>
            <tbody>${pbRows}</tbody>
          </table>
        </div>`;

      // Services
      const svcs = d.services || [];
      const activeCount = svcs.filter((s) => s.state === "active").length;
      $("svc-summary").textContent = `${activeCount}/${svcs.length} active`;
      $("svc-tbody").innerHTML = svcs.map((s) => `<tr>
        <th scope="row">${esc(s.label)}</th>
        <td class="${s.state === "active" ? "up" : "dn"}" style="font-weight:600;">${esc(s.state)}${s.restarts === null ? "" : ` (${s.restarts})`}</td>
      </tr>`).join("");

      $("cfg-list").innerHTML = `
        <div class="kv-row"><span>Direction</span><span class="mono" style="color:var(--ink);">${cfg.ema20_allow_long ? "Bidirectional (LONG + SHORT)" : "SHORT-ONLY"}</span></div>
        <div class="kv-row"><span>Sizing cap</span><span class="mono" style="color:var(--ink);">${cfg.max_live_lots} lots · ${cfg.max_margin_pct_equity}% mgn · ${cfg.risk_pct}% risk</span></div>
        <div class="kv-row"><span>Daily loss brake</span><span class="mono" style="color:var(--ink);">${cfg.daily_loss_limit_pct}%</span></div>
        <div class="kv-row"><span>Exit rule</span><span class="mono" style="color:var(--ink);">Fixed $${cfg.fixed_sl_usd} SL · ${cfg.enable_multi_stage_exits ? `${esc(cfg.exit_trail_mode)} +${cfg.profit_lock_r}R @ ${cfg.profit_lock_trigger_r}R` : "Pure 2.5R TP"}</span></div>
        <div class="kv-row"><span>LiqGate</span><span class="mono" style="color:var(--ink);">ATR≥$${cfg.ema20_min_atr_usd} · vol1h≥${cfg.ema20_min_1h_volume_ratio}x · CHOP&lt;${cfg.ema20_max_chop_14} · ext≤${cfg.ema20_max_extension_atr}</span></div>
      `;

      renderFilters();
    }

    async function fetchLive() {
      const token = (sessionStorage.getItem(TOKEN_KEY) || $("token-input").value || "").trim();
      if (!token || inFlight) return;
      inFlight = true;
      $("auth-err").textContent = "";
      try {
        const res = await fetch("/api/live/dashboard", { headers: { Authorization: `Bearer ${token}` } });
        if (res.status === 401) {
          sessionStorage.removeItem(TOKEN_KEY);
          $("dash-content").classList.add("hidden");
          $("auth-card").classList.remove("hidden");
          setConn("err", "Auth failed");
          $("auth-err").textContent = "Invalid MONITORING_API_KEY (HTTP 401).";
          stopPoll();
          return;
        }
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        sessionStorage.setItem(TOKEN_KEY, token);
        const data = await res.json();
        $("auth-card").classList.add("hidden");
        $("dash-content").classList.remove("hidden");
        renderAll(data);
        setConn("live", `Live · ${new Date().toLocaleTimeString([], { hour12: false })}`);
      } catch (err) {
        setConn("warn", "Retrying…");
        if (!lastData) $("auth-err").textContent = err.message || "Connection error.";
      } finally {
        inFlight = false;
      }
    }

    function stopPoll() {
      if (pollTimer) { clearInterval(pollTimer); pollTimer = null; }
    }
    function startPoll() {
      stopPoll();
      if (pollMs > 0 && !document.hidden && sessionStorage.getItem(TOKEN_KEY)) {
        pollTimer = setInterval(fetchLive, pollMs);
      }
    }

    $("auth-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      sessionStorage.setItem(TOKEN_KEY, ($("token-input").value || "").trim());
      await fetchLive();
      startPoll();
    });
    $("refresh-btn").addEventListener("click", fetchLive);
    $("disconnect-btn").addEventListener("click", () => {
      stopPoll();
      sessionStorage.removeItem(TOKEN_KEY);
      $("token-input").value = "";
      $("dash-content").classList.add("hidden");
      $("auth-card").classList.remove("hidden");
      setConn("", "Locked");
    });
    $("interval-select").addEventListener("change", (e) => {
      pollMs = Number(e.target.value);
      if (pollMs === 0) setConn("warn", "Paused");
      startPoll();
    });
    document.addEventListener("visibilitychange", () => {
      if (document.hidden) { stopPoll(); if (lastData) setConn("warn", "Tab hidden"); }
      else if (sessionStorage.getItem(TOKEN_KEY) && pollMs > 0) { fetchLive(); startPoll(); }
    });
    $("btn-step1").addEventListener("click", () => { filterMode = "step1"; renderFilters(); });
    $("btn-today").addEventListener("click", () => { filterMode = "today"; renderFilters(); });

    // Trade detail native dialog
    const dlg = $("trade-dialog");
    const names = { live_ema20: "Live EMA20_CROSSOVER", paper_fvg: "Paper EMA9_21_FVG", paper_both: "Paper EMA20 L+S", ws_shadow: "WS Shadow EMA20_CROSSOVER" };
    function openTrade(key, id) {
      if (!lastData) return;
      const t = (lastData[key] || []).find((x) => x.id === id);
      if (!t) return;
      const isOpen = t.outcome === "OPEN";
      $("dlg-title").textContent = `Trade #${t.id} · ${t.outcome}`;
      $("dlg-sub").textContent = `${names[key] || key} · ${t.direction} ${t.lots} lot(s)`;
      $("dlg-body").innerHTML = `
        <div class="dlg-grid">
          <div class="dlg-box"><div class="kpi-label">Entry</div><strong>$${t.entry.toFixed(2)}</strong><div class="kpi-label">${esc(fmtIst(t.entry_ts))}</div></div>
          <div class="dlg-box"><div class="kpi-label">Exit</div><strong>${isOpen ? "OPEN" : `$${t.exit.toFixed(2)}`}</strong><div class="kpi-label">${esc(isOpen ? "Active" : fmtIst(t.exit_ts))}</div></div>
          <div class="dlg-box"><div class="kpi-label">SL / TP</div><div class="mono" style="font-size:12px;">$${t.sl.toFixed(2)} / $${t.tp.toFixed(2)}</div></div>
          <div class="dlg-box"><div class="kpi-label">Hold / Reason</div><div style="font-size:12px;">${isOpen ? "Active" : `${t.hold.toFixed(1)} min`} · ${esc(t.reason)}</div></div>
        </div>
        ${isOpen ? (t.est_upnl !== null ? `<div class="dlg-box" style="text-align:center;"><div class="kpi-label">Est. Mark-to-Market uPnL</div><strong class="${clsS(t.est_upnl)}">${fmtUsdS(t.est_upnl, 4)}</strong></div>` : "") : `
        <div class="dlg-tri">
          <div class="dlg-box"><div class="kpi-label">Realized R</div><strong class="${clsS(t.r)}">${fmtS(t.r, 3)}R</strong></div>
          <div class="dlg-box"><div class="kpi-label">Net $</div><strong class="${clsS(t.net)}">${fmtUsdS(t.net, 4)}</strong></div>
          <div class="dlg-box"><div class="kpi-label">Fees $</div><strong>$${t.fees.toFixed(4)}</strong></div>
        </div>`}
        <div class="dlg-box" style="font-size:12px;color:var(--mute);line-height:1.45;">
          <strong style="color:var(--ink);">Context:</strong> ${esc(t.note || "—")}
        </div>`;
      dlg.showModal();
    }
    document.addEventListener("click", (e) => {
      const row = e.target.closest("tr.trade-row");
      if (row) openTrade(row.dataset.key, Number(row.dataset.id));
    });
    document.addEventListener("keydown", (e) => {
      if ((e.key === "Enter" || e.key === " ") && e.target.classList?.contains("trade-row")) {
        e.preventDefault();
        openTrade(e.target.dataset.key, Number(e.target.dataset.id));
      }
    });
    $("dlg-close").addEventListener("click", () => dlg.close());
    dlg.addEventListener("click", (e) => { if (e.target === dlg) dlg.close(); });

    // Auto-connect if /paper or earlier tab session already has the key
    if (sessionStorage.getItem(TOKEN_KEY)) {
      $("token-input").value = sessionStorage.getItem(TOKEN_KEY);
      fetchLive().then(startPoll);
    }
  </script>
</body>
</html>
"""
