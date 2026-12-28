"""Unit tests for strictly read-only EC2 watchdog (scripts/ec2_watchdog.py)."""
from datetime import datetime, timedelta, timezone
import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import MagicMock

from scripts.ec2_watchdog import (
    check_consecutive_losses,
    check_daily_loss_limit,
    check_open_position_brackets,
    check_recent_log_errors,
    check_rejected_orders,
    check_systemd_services,
    run_watchdog,
)


def _mock_systemctl(states):
    def _runner(cmd, **kwargs):
        svc = cmd[2]
        active, sub, restarts = states[svc]
        return SimpleNamespace(
            stdout=f"ActiveState={active}\nSubState={sub}\nNRestarts={restarts}\n",
            returncode=0,
        )
    return _runner


def test_systemd_detects_down_service_and_restart_loop():
    state = {"last_nrestarts": {"delta-ema20-live.service": 1, "delta-live-bot.service": 0}}
    runner = _mock_systemctl({
        "delta-ema20-live.service": ("active", "running", 4),
        "delta-live-bot.service": ("failed", "failed", 0),
        "delta-monitoring-api.service": ("active", "running", 0),
    })
    alerts = check_systemd_services(
        services=("delta-ema20-live.service", "delta-live-bot.service", "delta-monitoring-api.service"),
        state=state,
        runner=runner,
    )
    keys = [k for k, _ in alerts]
    assert "svc_restart:delta-ema20-live.service" in keys
    assert "svc_down:delta-live-bot.service" in keys
    assert not any("delta-monitoring-api.service" in k for k in keys)
    assert state["last_nrestarts"]["delta-ema20-live.service"] == 4


def test_check_rejected_orders_reads_recent_only_and_deduplicates(tmp_path):
    db = tmp_path / "live_orders.sqlite3"
    now = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE live_orders (client_order_id TEXT, status TEXT, side TEXT, size INT, limit_price REAL, error_message TEXT, updated_at TEXT)"
    )
    conn.execute(
        "INSERT INTO live_orders VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("ORD_NEW", "REJECTED", "sell", 9, 3585.0, "insufficient margin", (now - timedelta(minutes=5)).isoformat()),
    )
    conn.execute(
        "INSERT INTO live_orders VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("ORD_OLD", "REJECTED", "sell", 9, 3585.0, "old err", (now - timedelta(hours=3)).isoformat()),
    )
    conn.commit()
    conn.close()

    state = {}
    alerts = check_rejected_orders(db, state=state, lookback_minutes=30, now=now)
    assert [k for k, _ in alerts] == ["order_rejected:ORD_NEW"]
    # Second check should not repeat the same seen rejected order
    alerts_again = check_rejected_orders(db, state=state, lookback_minutes=30, now=now)
    assert alerts_again == []


def test_check_recent_log_errors(tmp_path):
    log = tmp_path / "ema20_live.log"
    log.write_text("Heartbeat OK\nCRITICAL ERROR: account lookup failed\n", encoding="utf-8")
    alerts = check_recent_log_errors(log)
    assert len(alerts) == 1
    assert alerts[0][0] == "log_error:ema20_live.log"


def test_check_consecutive_losses_triggers_at_two(tmp_path):
    db = tmp_path / "journal.sqlite3"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE trade_analysis (id INT, status TEXT, outcome_label TEXT, net_pnl_usd REAL, realized_r REAL, exit_reason TEXT)"
    )
    conn.executemany(
        "INSERT INTO trade_analysis VALUES (?, ?, ?, ?, ?, ?)",
        [
            (1, "CLOSED", "WIN", 0.04, 1.88, "TAKE_PROFIT"),
            (2, "CLOSED", "LOSS", -0.11, -1.04, "STOP_LOSS"),
            (3, "CLOSED", "LOSS", -0.12, -1.26, "STOP_LOSS"),
        ],
    )
    conn.commit()
    conn.close()

    alerts = check_consecutive_losses(db, threshold=2)
    assert len(alerts) == 1
    assert "loss_streak:EMA20_CROSSOVER:3" == alerts[0][0]
    assert "2 consecutive losses" in alerts[0][1]


def test_check_daily_loss_limit_warn_and_hit(tmp_path):
    rs = tmp_path / "risk_state.json"
    rs.write_text(json.dumps({"date": "2026-12-28", "realized_pnl": -0.042, "trades": 6}), encoding="utf-8")
    warn = check_daily_loss_limit(rs, daily_loss_limit_pct=5.0, warn_ratio=0.80)
    assert len(warn) == 1 and warn[0][0].endswith(":warn")

    rs.write_text(json.dumps({"date": "2026-12-28", "realized_pnl": -0.051, "trades": 7}), encoding="utf-8")
    hit = check_daily_loss_limit(rs, daily_loss_limit_pct=5.0, warn_ratio=0.80)
    assert len(hit) == 1 and hit[0][0].endswith(":hit")


def test_check_open_position_brackets_detects_missing_sl_or_tp():
    acc = MagicMock()
    acc._fetch_open_positions.return_value = {
        "success": True,
        "result": [{"size": -9, "entry_price": "3585.0"}],
    }
    # Only TP present, SL missing
    acc._fetch_open_orders.return_value = {
        "success": True,
        "result": [{"side": "buy", "stop_order_type": "take_profit_order", "stop_price": "3558.0"}],
    }
    alerts = check_open_position_brackets(acc, product_id=131253)
    assert len(alerts) == 1
    assert "STOP_LOSS" in alerts[0][1]
    assert "TAKE_PROFIT" not in alerts[0][1]

    # Both SL and TP present -> clean
    acc._fetch_open_orders.return_value = {
        "success": True,
        "result": [
            {"side": "buy", "stop_order_type": "take_profit_order", "stop_price": "3558.0"},
            {"side": "buy", "stop_order_type": "stop_loss_order", "stop_price": "3595.0"},
        ],
    }
    assert check_open_position_brackets(acc, product_id=131253) == []


def test_run_watchdog_enforces_cooldown(tmp_path, monkeypatch):
    ema_dir = tmp_path / "data" / "ema20_live"
    ema_dir.mkdir(parents=True)
    (ema_dir / "risk_state.json").write_text(
        json.dumps({"date": "2026-12-28", "realized_pnl": -0.045, "trades": 6}),
        encoding="utf-8",
    )
    sent_msgs = []

    def fake_send(msg):
        sent_msgs.append(msg)
        return True

    t0 = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
    r1 = run_watchdog(
        root=tmp_path,
        services=(),
        check_exchange=False,
        daily_loss_limit_pct=5.0,
        cooldown_seconds=1800,
        now=t0,
        send_alert=fake_send,
    )
    assert r1["sent"] == ["daily_loss:EMA20_CROSSOVER:2026-12-28:warn"]

    # 10 minutes later -> suppressed by 30m cooldown
    r2 = run_watchdog(
        root=tmp_path,
        services=(),
        check_exchange=False,
        daily_loss_limit_pct=5.0,
        cooldown_seconds=1800,
        now=t0 + timedelta(minutes=10),
        send_alert=fake_send,
    )
    assert r2["sent"] == []
    assert r2["suppressed"] == ["daily_loss:EMA20_CROSSOVER:2026-12-28:warn"]

    # 31 minutes later -> sent again
    r3 = run_watchdog(
        root=tmp_path,
        services=(),
        check_exchange=False,
        daily_loss_limit_pct=5.0,
        cooldown_seconds=1800,
        now=t0 + timedelta(minutes=31),
        send_alert=fake_send,
    )
    assert r3["sent"] == ["daily_loss:EMA20_CROSSOVER:2026-12-28:warn"]
    assert len(sent_msgs) == 2
