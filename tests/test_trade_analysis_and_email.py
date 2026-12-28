"""Tests for SMTP email alerting, structured trade_analysis journaling, and live outcome reconciliation."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import sys
from unittest.mock import MagicMock
import pandas as pd
import pytest

from config.orb_settings import ORBSettings
from indicators.orb_indicators import resample_to_1h
from journal.orb_journal import ORBJournal, send_email_alert
from journal.trade_analysis import TradeAnalysisJournal
from market_data.delta_exchange import DeltaExchangeClient
from services.delta_account_service import DeltaAccountState
from services.delta_instrument_service import DeltaProductSpecs
from services.delta_live_executor import DeltaLiveExecutor
from services.delta_reconciliation_service import DeltaReconciliationService
from services.trade_review_service import extract_trade_context
from strategy.orb_ema_volume import Signal


def _sample_specs() -> DeltaProductSpecs:
    return DeltaProductSpecs(
        product_id=131253,
        symbol="XAUTUSD",
        description="Tether Gold Token Perpetual",
        contract_type="perpetual_futures",
        contract_value=Decimal("0.001"),
        contract_unit_currency="XAUT",
        quoting_asset="USD",
        settling_asset="USD",
        tick_size=Decimal("0.01"),
        maker_commission_rate=Decimal("0.0002"),
        taker_commission_rate=Decimal("0.0005"),
        initial_margin_rate=Decimal("0.01"),
        trading_status="operational",
        state="live",
        is_tradable=True,
    )


def _sample_5m_frame(bars: int = 800) -> pd.DataFrame:
    idx = pd.date_range("2026-11-01 00:00", periods=bars, freq="5min", tz="UTC")
    closes = [3600.0 + i * 0.08 for i in range(bars)]
    return pd.DataFrame(
        {
            "Open": [c - 0.3 for c in closes],
            "High": [c + 0.6 for c in closes],
            "Low": [c - 0.5 for c in closes],
            "Close": closes,
            "Volume": [100000.0 + (i % 10) * 5000.0 for i in range(bars)],
        },
        index=idx,
    )


def test_trade_context_excludes_forming_1h_bucket():
    """Higher-timeframe diagnostics must ignore a partial current 1h candle."""
    frame = _sample_5m_frame(800)
    expected_completed_close = float(resample_to_1h(frame)["Close"].iloc[-1])
    frame = frame.copy()
    frame.iloc[-1, frame.columns.get_loc("Close")] = 9999.0

    context = extract_trade_context(
        frame,
        Signal("SHORT", 3600.0, 3610.0, 3580.0, 2.0, "test", {}, strategy_name="TREND_FOLLOWING"),
        strategy_name="TREND_FOLLOWING",
    )

    snapshot = context["indicator_snapshot"]
    assert snapshot["close_1h"] == pytest.approx(expected_completed_close)
    assert snapshot["close_1h"] != pytest.approx(9999.0)


def test_send_email_alert_disabled_and_placeholder_guard(monkeypatch):
    monkeypatch.setenv("ALERT_EMAIL_ENABLED", "false")
    monkeypatch.setenv("SMTP_USERNAME", "bot@gmail.com")
    monkeypatch.setenv("SMTP_PASSWORD", "abcd1234efgh5678")
    monkeypatch.setenv("ALERT_EMAIL_TO", "user@gmail.com")
    assert send_email_alert("Test", "Body") is False

    # Placeholder password must also fail safely
    monkeypatch.setenv("ALERT_EMAIL_ENABLED", "true")
    monkeypatch.setenv("SMTP_PASSWORD", "<your-gmail-16-char-app-password>")
    assert send_email_alert("Test", "Body") is False


def test_send_email_alert_starttls_and_ssl_and_secret_scrubbing(monkeypatch, capsys):
    sent_messages = []

    class FakeSMTP:
        def __init__(self, host, port, timeout=10, context=None):
            self.host = host
            self.port = port
            self.calls = []

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def ehlo(self):
            self.calls.append("ehlo")

        def starttls(self, context=None):
            self.calls.append("starttls")

        def login(self, user, pwd):
            self.calls.append(("login", user, pwd))

        def send_message(self, msg):
            sent_messages.append((self.port, self.calls, msg))

    monkeypatch.setenv("ALERT_EMAIL_ENABLED", "true")
    monkeypatch.setenv("SMTP_HOST", "smtp.gmail.com")
    monkeypatch.setenv("SMTP_PORT", "587")
    monkeypatch.setenv("SMTP_USE_SSL", "false")
    monkeypatch.setenv("SMTP_USERNAME", "sender@gmail.com")
    monkeypatch.setenv("SMTP_PASSWORD", "super_secret_app_pw")
    monkeypatch.delenv("ALERT_EMAIL_FROM", raising=False)
    monkeypatch.setenv("ALERT_EMAIL_TO", "a@gmail.com, b@gmail.com")

    import smtplib
    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(smtplib, "SMTP_SSL", FakeSMTP)

    assert send_email_alert("[LIVE TRADE TAKEN]", "Rationale here") is True
    assert len(sent_messages) == 1
    port, calls, msg = sent_messages[0]
    assert port == 587
    assert "starttls" in calls
    assert msg["Subject"] == "[LIVE TRADE TAKEN]"
    assert msg["From"] == "sender@gmail.com"
    assert "a@gmail.com, b@gmail.com" == msg["To"]
    assert "Rationale here" in msg.get_content()

    # SSL path
    monkeypatch.setenv("SMTP_PORT", "465")
    monkeypatch.setenv("SMTP_USE_SSL", "true")
    assert send_email_alert("SSL Subject", "SSL Body") is True
    assert sent_messages[1][0] == 465

    # Error path must scrub password
    class BrokenSMTP(FakeSMTP):
        def login(self, user, pwd):
            raise RuntimeError(f"Auth error with {pwd}")

    monkeypatch.setattr(smtplib, "SMTP_SSL", BrokenSMTP)
    assert send_email_alert("Err", "Body") is False
    out = capsys.readouterr().out
    assert "super_secret_app_pw" not in out
    assert "***" in out


def test_trade_analysis_journal_lifecycle_analytics_and_csv(tmp_path):
    db = tmp_path / "journal.sqlite3"
    tj = TradeAnalysisJournal(path=db)

    t0 = datetime.now(timezone.utc) - timedelta(minutes=90)
    t1 = t0 + timedelta(minutes=45)
    tj.record_trade_entry(
        client_order_id="ORB_WIN_1",
        exchange_order_id="EX_WIN_1",
        candle_timestamp=t0.isoformat(),
        entry_timestamp=t0.isoformat(),
        mode="LIVE",
        symbol="XAUTUSD",
        strategy_name="HTF_SWING_BREAKOUT",
        direction="LONG",
        entry_price=3650.0,
        actual_entry_price=3650.0,
        stop_loss=3640.0,
        take_profit=3675.0,
        expected_r=2.5,
        lots=2,
        risk_usd=0.02,
        account_equity_entry=5.66,
        quality_score=85.0,
        diagnostic_code="SIGNAL_CONFIRMED",
        signal_reason="HTF 1h trend + 15m 32-bar breakout",
        checklist={"trend_1h_aligned": True, "adx_1h_ok": True},
        indicator_snapshot={"adx_1h": 24.5, "volume_ratio": 1.6, "extension_atr": 0.4},
    )
    closed_win = tj.record_trade_exit(
        client_order_id="ORB_WIN_1",
        exit_price=3675.0,
        exit_reason="TAKE_PROFIT",
        gross_pnl_usd=0.05,
        fees_usd=0.004,
        net_pnl_usd=0.046,
        exit_timestamp=t1.isoformat(),
        account_equity_exit=5.706,
    )
    assert closed_win["outcome_label"] == "WIN"
    assert closed_win["realized_r"] == 2.3
    assert closed_win["hold_minutes"] == 45.0
    assert "Take-profit target achieved" in closed_win["post_trade_review"]

    # Fast stop-out loss (<15m) with lower quality score
    t2 = datetime.now(timezone.utc) - timedelta(minutes=20)
    t3 = t2 + timedelta(minutes=8)
    tj.record_trade_entry(
        client_order_id="ORB_LOSS_1",
        exchange_order_id="EX_LOSS_1",
        entry_timestamp=t2.isoformat(),
        mode="LIVE",
        symbol="XAUTUSD",
        strategy_name="HTF_SWING_BREAKOUT",
        direction="LONG",
        entry_price=3660.0,
        actual_entry_price=3660.0,
        stop_loss=3650.0,
        take_profit=3685.0,
        expected_r=2.5,
        lots=1,
        risk_usd=0.01,
        quality_score=65.0,
        signal_reason="Weak volume breakout",
        checklist={"volume_confirmed": True},
        indicator_snapshot={"adx_1h": 18.2},
    )
    closed_loss = tj.record_trade_exit(
        client_order_id="ORB_LOSS_1",
        exit_price=3650.0,
        exit_reason="STOP_LOSS",
        gross_pnl_usd=-0.01,
        fees_usd=0.004,
        net_pnl_usd=-0.014,
        exit_timestamp=t3.isoformat(),
    )
    assert closed_loss["outcome_label"] == "LOSS"
    assert "Fast stop-out (<15m)" in closed_loss["post_trade_review"]
    assert "High fee drag" in closed_loss["post_trade_review"]
    assert "weak 1h trend (ADX=18.2 < 22.0)" in closed_loss["post_trade_review"]

    summary = tj.summarize_performance()
    assert summary["closed_trades"] == 2
    assert summary["wins"] == 1
    assert summary["losses"] == 1
    assert summary["win_rate_pct"] == 50.0
    assert summary["total_net_pnl_usd"] == pytest.approx(0.032, abs=1e-4)
    assert summary["profit_factor"] == pytest.approx(0.046 / 0.014, abs=1e-2)
    assert any("quality_score=" in n for n in summary["improvement_notes"])

    out_csv = tj.export_csv(tmp_path / "trade_analysis.csv", _safe_root=tmp_path)
    assert out_csv.exists()
    csv_text = out_csv.read_text(encoding="utf-8")
    assert "ORB_WIN_1" in csv_text
    assert "ORB_LOSS_1" in csv_text


def test_live_executor_entry_email_and_close_reconciliation(tmp_path, monkeypatch):
    emails_sent = []
    monkeypatch.setattr(
        "services.trade_review_service.send_email_alert",
        lambda subj, body, **kw: emails_sent.append({"subject": subj, "body": body}) or True,
    )
    monkeypatch.setattr("services.trade_review_service.send_telegram_alert", lambda *a, **kw: True)
    monkeypatch.setattr("services.delta_live_executor.send_telegram_alert", lambda *a, **kw: True)

    cfg = ORBSettings(
        mode="LIVE",
        live_trading_acknowledged="YES",
        api_key="test_key",
        api_secret="test_secret",
        risk_pct=1.0,
        state_path=tmp_path / "risk.json",
        journal_path=tmp_path / "journal.sqlite3",
    )
    rec_svc = DeltaReconciliationService(db_path=tmp_path / "live_orders.sqlite3")
    tj = TradeAnalysisJournal(path=tmp_path / "journal.sqlite3")
    client = DeltaExchangeClient(api_key="test_key", api_secret="test_secret")
    executor = DeltaLiveExecutor(
        cfg=cfg,
        client=client,
        reconciliation_service=rec_svc,
        trade_journal=tj,
    )

    specs = _sample_specs()
    monkeypatch.setattr(executor.instrument_service, "validate_for_strategy", lambda sym: (True, "OK", specs))

    # Open position tracker toggles from active -> flat
    pos_state = {"open": [{"product_id": 131253, "size": 1}]}

    def mock_account_state(asset="USD"):
        return DeltaAccountState(
            is_valid=True,
            equity=Decimal("500.00"),
            available_margin=Decimal("490.00"),
            used_margin=Decimal("10.00"),
            unrealized_pnl=Decimal("0.00"),
            currency="USD",
            open_positions=list(pos_state["open"]),
            open_orders=[],
            last_synced_at=datetime.now(timezone.utc),
        )

    monkeypatch.setattr(executor.account_service, "get_account_state", mock_account_state)

    import requests

    def mock_post(url, data=None, headers=None, timeout=None):
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {
            "success": True,
            "result": {
                "id": "EXCH_LIVE_77",
                "state": "filled",
                "size": 1,
                "unfilled_size": 0,
                "avg_fill_price": "3650.00",
            },
        }
        return resp

    monkeypatch.setattr(requests, "post", mock_post)

    # Start with no open position when placing entry
    pos_state["open"] = []
    frame = _sample_5m_frame(800)
    sig = Signal(
        direction="LONG",
        entry=3650.0,
        sl=3640.0,
        tp=3675.0,
        r_multiple=2.5,
        reason="1h trend aligned + 15m 32-bar breakout confirmed",
        checklist={"trend_1h_aligned": True, "breakout_15m_close": True},
        checklist_reasons={"trend_1h_aligned": "Close 3650 > EMA20 > EMA50"},
        timestamp="2026-11-28T17:15:00+00:00",
        strategy_name="HTF_SWING_BREAKOUT",
        quality_score=88.0,
        diagnostic_code="SIGNAL_CONFIRMED",
    )
    ctx = extract_trade_context(frame, sig, strategy_name="HTF_SWING_BREAKOUT", account_equity=500.0)
    assert "adx_1h" in ctx["indicator_snapshot"]
    assert "atr_15m" in ctx["indicator_snapshot"]

    res = executor.execute_trade(
        symbol="XAUTUSD",
        direction="LONG",
        entry=3650.0,
        stop_loss=3640.0,
        take_profit=3675.0,
        candle_timestamp="2026-11-28T17:15:00+00:00",
        notes=sig.reason,
        trade_context=ctx,
    )
    assert res["success"] is True
    assert len(emails_sent) == 1
    assert "[LIVE TRADE TAKEN]" in emails_sent[0]["subject"]
    assert "WHY THIS TRADE WAS TAKEN" in emails_sent[0]["body"]
    assert "1h trend aligned" in emails_sent[0]["body"]
    assert "adx_1h" in emails_sent[0]["body"]

    # Now simulate position active on exchange -> reconcile_closed_trades does nothing
    pos_state["open"] = [{"product_id": 131253, "size": 1}]
    assert executor.reconcile_closed_trades() == []
    assert len(tj.get_open_trades()) == 1

    # Now simulate TP hit -> position is flat and fills exist
    pos_state["open"] = []
    now_iso = datetime.now(timezone.utc).isoformat()
    monkeypatch.setattr(
        client,
        "get_fills",
        lambda product_id=None, page_size=50: {
            "success": True,
            "result": [
                {
                    "product_id": 131253,
                    "order_id": "EXCH_LIVE_77",
                    "client_order_id": res["client_order_id"],
                    "side": "buy",
                    "size": 1,
                    "price": "3650.00",
                    "commission": "-0.0018",
                    "realized_pnl": "0",
                    "created_at": now_iso,
                },
                {
                    "product_id": 131253,
                    "order_id": "EXCH_TP_88",
                    "side": "sell",
                    "size": 1,
                    "price": "3675.00",
                    "commission": "-0.0018",
                    "realized_pnl": "0.025",
                    "created_at": now_iso,
                },
            ],
        },
    )

    closed = executor.reconcile_closed_trades()
    assert len(closed) == 1
    assert closed[0]["outcome_label"] == "WIN"
    assert closed[0]["exit_reason"] == "TAKE_PROFIT"
    assert closed[0]["exit_price"] == 3675.0
    assert closed[0]["fees_usd"] == pytest.approx(0.0036, abs=1e-6)
    assert closed[0]["net_pnl_usd"] == pytest.approx(0.0214, abs=1e-6)
    assert len(tj.get_open_trades()) == 0

    assert len(emails_sent) == 2
    assert "[TRADE CLOSED - WIN]" in emails_sent[1]["subject"]
    assert "POST-TRADE REVIEW" in emails_sent[1]["body"]


def test_cli_analyze_trades_and_test_email(tmp_path, monkeypatch, capsys):
    db = tmp_path / "cli_journal.sqlite3"
    monkeypatch.setenv("ORB_JOURNAL_PATH", str(db))
    tj = TradeAnalysisJournal(path=db)
    tj.record_trade_entry(
        client_order_id="CLI_T1",
        symbol="XAUTUSD",
        direction="LONG",
        entry_price=3640.0,
        stop_loss=3630.0,
        take_profit=3665.0,
        signal_reason="CLI smoke check",
    )

    import cli
    monkeypatch.setattr(sys, "argv", ["cli.py", "analyze-trades", "--csv", str(tmp_path / "out.csv")])
    cli.main()
    out = capsys.readouterr().out
    assert "POST-TRADE ANALYSIS" in out
    assert "CLI smoke check" in out
    assert (tmp_path / "out.csv").exists()

    monkeypatch.setattr(cli, "send_email_alert", lambda **kw: True)
    monkeypatch.setattr(sys, "argv", ["cli.py", "test-email"])
    cli.main()
    out2 = capsys.readouterr().out
    assert "Test email sent successfully" in out2


def test_jsonl_decision_and_trade_history_persistence(tmp_path, monkeypatch, capsys):
    db = tmp_path / "persisted_j.sqlite3"
    monkeypatch.setenv("ORB_JOURNAL_PATH", str(db))

    oj = ORBJournal()
    sig = Signal(
        direction="NO TRADE",
        entry=None,
        sl=None,
        tp=None,
        r_multiple=0.0,
        reason="NO TRADE: market regime uncertain.",
        checklist={"regime_approved": False},
        timestamp="2026-11-30T16:00:00+00:00",
        diagnostic_code="NO_ELIGIBLE_ADAPTIVE_SIGNAL",
        strategy_name="ADAPTIVE_META",
    )
    oj.log(
        "skipped_setup",
        sig,
        extra={
            "adaptive_context": {
                "regime": "UNCERTAIN",
                "confidence": 0.45,
                "rejected_strategies": [("HTF_SWING_BREAKOUT", "HTF_ADX_WEAK")],
            }
        },
        send_telegram=False,
    )

    assert oj.decision_log_path.exists()
    lines = [json.loads(line) for line in oj.decision_log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(lines) == 1
    assert lines[0]["adaptive_context"]["regime"] == "UNCERTAIN"
    assert lines[0]["diagnostic_code"] == "NO_ELIGIBLE_ADAPTIVE_SIGNAL"

    diag = oj.recent_diagnostics_summary()
    assert diag["evaluations_analyzed"] == 1
    assert diag["regimes_observed"]["UNCERTAIN"] == 1

    tj = TradeAnalysisJournal(path=db)
    tj.record_trade_entry(
        client_order_id="LOG_T1",
        symbol="XAUTUSD",
        direction="LONG",
        entry_price=3630.0,
        stop_loss=3620.0,
        take_profit=3655.0,
        risk_usd=0.05,
        signal_reason="Test entry jsonl",
    )
    assert tj.update_entry_fill("LOG_T1", actual_entry_price=3630.5, exchange_order_id="EX_1") is True
    tj.record_trade_exit(
        client_order_id="LOG_T1",
        exit_price=3655.0,
        exit_reason="TAKE_PROFIT",
        gross_pnl_usd=0.12,
        fees_usd=0.004,
        net_pnl_usd=0.116,
    )
    t_lines = [json.loads(line) for line in tj.trade_log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert [x["event"] for x in t_lines] == ["TRADE_ENTRY", "TRADE_FILL_UPDATED", "TRADE_CLOSED"]

    import cli
    monkeypatch.setattr(sys, "argv", ["cli.py", "analyze-trades"])
    cli.main()
    out = capsys.readouterr().out
    assert "RECENT EVALUATION & REGIME LOG SUMMARY" in out
    assert "UNCERTAIN" in out


def test_reconcile_updates_actual_fill_and_daily_risk_cooldown(tmp_path, monkeypatch):
    monkeypatch.setattr("services.trade_review_service.send_email_alert", lambda *a, **kw: True)
    monkeypatch.setattr("services.trade_review_service.send_telegram_alert", lambda *a, **kw: True)
    monkeypatch.setattr("services.delta_live_executor.send_telegram_alert", lambda *a, **kw: True)

    from risk.position_sizing import DailyRiskState
    from services.trade_review_service import reconcile_live_trades

    cfg = ORBSettings(
        mode="LIVE",
        live_trading_acknowledged="YES",
        api_key="k",
        api_secret="s",
        risk_pct=1.0,
        max_trades_per_day=5,
        cooldown_after_loss_minutes=60,
        state_path=tmp_path / "risk.json",
        journal_path=tmp_path / "journal.sqlite3",
    )
    rec_svc = DeltaReconciliationService(db_path=tmp_path / "live_orders.sqlite3")
    tj = TradeAnalysisJournal(path=tmp_path / "journal.sqlite3")
    risk_state = DailyRiskState(path=tmp_path / "risk.json", cfg=cfg)
    client = DeltaExchangeClient(api_key="k", api_secret="s")

    # Verify Delta average_fill_price is captured during order reconciliation
    rec_svc.record_intent("ORB_FILL_TEST", "2026-12-03 20:55:00+05:30", "XAUTUSD", "buy", 1, 3749.44, 3738.67, 3774.81)
    monkeypatch.setattr(
        client,
        "get_order_by_client_id",
        lambda cid: {
            "success": True,
            "result": {"id": "EX_101", "state": "closed", "size": 1, "unfilled_size": 0, "average_fill_price": "3745.93"},
        },
    )
    reconciled = rec_svc.reconcile_with_exchange("ORB_FILL_TEST", client)
    assert reconciled is not None
    assert reconciled.avg_fill_price == pytest.approx(3745.93)

    now_dt = datetime.now(timezone.utc)
    risk_state.reserve_trade(now_dt)
    tj.record_trade_entry(
        client_order_id="ORB_FILL_TEST",
        exchange_order_id="EX_101",
        candle_timestamp="2026-12-03 20:55:00+05:30",
        entry_timestamp=(now_dt - timedelta(minutes=20)).isoformat(),
        mode="LIVE",
        symbol="XAUTUSD",
        strategy_name="TREND_FOLLOWING",
        direction="LONG",
        entry_price=3749.44,
        actual_entry_price=3749.44,
        stop_loss=3738.67,
        take_profit=3774.81,
        lots=1,
        risk_usd=0.012,
        account_equity_entry=5.53,
    )

    acc_svc = MagicMock()
    acc_svc.get_account_state.return_value = DeltaAccountState(
        is_valid=True,
        equity=Decimal("5.52"),
        available_margin=Decimal("5.52"),
        used_margin=Decimal("0.00"),
        unrealized_pnl=Decimal("0.00"),
        currency="USD",
        open_positions=[],
        open_orders=[],
        last_synced_at=now_dt,
    )
    monkeypatch.setattr(
        client,
        "get_fills",
        lambda product_id=None, page_size=50: {
            "success": True,
            "result": [
                {"product_id": 131253, "order_id": "EX_101", "side": "buy", "size": 1, "price": "3745.93", "commission": "0.00044", "created_at": (now_dt - timedelta(minutes=19)).isoformat()},
                {"product_id": 131253, "order_id": "EX_102", "side": "sell", "size": 1, "price": "3737.94", "commission": "0.00044", "created_at": now_dt.isoformat()},
            ],
        },
    )

    closed = reconcile_live_trades(
        journal=tj,
        reconciliation_service=rec_svc,
        account_service=acc_svc,
        client=client,
        symbol="XAUTUSD",
        product_id=131253,
        risk_state=risk_state,
    )
    assert len(closed) == 1
    assert closed[0]["actual_entry_price"] == pytest.approx(3745.93)
    # Gross = (3737.94 - 3745.93) * 0.001 = -0.00799; net = -0.00799 - 0.00088 = -0.00887
    assert closed[0]["net_pnl_usd"] == pytest.approx(-0.0089, abs=1e-4)

    # DailyRiskState must now reflect realized loss and enforce 60m cooldown
    allowed, reason, state_dict = risk_state.can_trade(now_dt + timedelta(minutes=5))
    assert state_dict["realized_pnl"] < 0.0
    assert state_dict["last_loss_at"] is not None
    assert allowed is False
    assert "cooldown" in reason.lower()


def test_simulated_alert_trade_reconciliation_and_why_gain_loss_logs(tmp_path, monkeypatch):
    monkeypatch.setattr("services.trade_review_service.send_email_alert", lambda *a, **kw: True)
    monkeypatch.setattr("services.trade_review_service.send_telegram_alert", lambda *a, **kw: True)

    from risk.position_sizing import DailyRiskState
    from services.trade_review_service import reconcile_simulated_alert_trades

    cfg = ORBSettings(
        mode="ALERT_ONLY",
        risk_pct=1.0,
        max_trades_per_day=5,
        state_path=tmp_path / "risk.json",
        journal_path=tmp_path / "journal.sqlite3",
        paper_initial_equity=5.52,
    )
    tj = TradeAnalysisJournal(path=tmp_path / "journal.sqlite3")
    risk_state = DailyRiskState(path=tmp_path / "risk.json", cfg=cfg)

    t0 = datetime(2026, 12, 3, 16, 0, tzinfo=timezone.utc)
    # Case 1: ALERT_ONLY LONG trade that reaches +1.2R then hits SL inside 15m EMA20 against 1h EMA
    tj.record_trade_entry(
        client_order_id="ALERT_LOSS_1",
        candle_timestamp=t0.isoformat(),
        entry_timestamp=t0.isoformat(),
        mode="ALERT_ONLY",
        symbol="XAUTUSD",
        strategy_name="TREND_FOLLOWING",
        direction="LONG",
        entry_price=3700.0,
        actual_entry_price=3700.0,
        stop_loss=3690.0,
        take_profit=3722.0,
        expected_r=2.0,
        lots=1,
        risk_usd=0.012,
        account_equity_entry=5.52,
        indicator_snapshot={
            "ema20_1h": 3690.0,
            "ema50_1h": 3710.0,
            "ema20_15m": 3685.0,
            "extension_atr": 1.65,
            "volume_ratio": 0.85,
            "adx_1h": 24.0,
        },
    )
    bars_loss = pd.DataFrame(
        {
            "Open": [3700.0, 3705.0, 3708.0],
            "High": [3702.0, 3712.0, 3709.0],
            "Low": [3699.0, 3701.0, 3689.0],
            "Close": [3701.0, 3710.0, 3690.0],
            "Volume": [1000.0, 1200.0, 1500.0],
        },
        index=pd.DatetimeIndex([t0, t0 + timedelta(minutes=5), t0 + timedelta(minutes=10)], tz="UTC"),
    )
    closed_l = reconcile_simulated_alert_trades(
        bars_loss, journal=tj, cfg=cfg, mode="ALERT_ONLY", risk_state=risk_state, send_notifications=True
    )
    assert len(closed_l) == 1
    assert closed_l[0]["outcome_label"] == "LOSS"
    rev_l = closed_l[0]["post_trade_review"]
    assert "Why LOSS:" in rev_l
    assert "entered counter to 1h EMA20/EMA50 trend" in rev_l
    assert "chased extended entry" in rev_l
    assert "sat inside 15m EMA20" in rev_l
    assert "moved +1.20R in favor" in rev_l
    assert closed_l[0]["mfe_r"] == pytest.approx(1.2)

    # Case 2: ALERT_ONLY SHORT trade that hits TP cleanly
    t1 = t0 + timedelta(minutes=30)
    tj.record_trade_entry(
        client_order_id="ALERT_WIN_1",
        candle_timestamp=t1.isoformat(),
        entry_timestamp=t1.isoformat(),
        mode="ALERT_ONLY",
        symbol="XAUTUSD",
        strategy_name="TREND_FOLLOWING",
        direction="SHORT",
        entry_price=3680.0,
        actual_entry_price=3680.0,
        stop_loss=3690.0,
        take_profit=3658.0,
        expected_r=2.0,
        lots=1,
        risk_usd=0.012,
        account_equity_entry=5.51,
        indicator_snapshot={
            "ema20_1h": 3695.0,
            "ema50_1h": 3710.0,
            "ema20_15m": 3692.0,
            "extension_atr": -0.8,
            "volume_ratio": 1.6,
            "adx_1h": 31.0,
        },
    )
    bars_win = pd.DataFrame(
        {
            "Open": [3680.0, 3675.0],
            "High": [3681.0, 3676.0],
            "Low": [3672.0, 3657.0],
            "Close": [3675.0, 3659.0],
            "Volume": [1200.0, 1800.0],
        },
        index=pd.DatetimeIndex([t1, t1 + timedelta(minutes=5)], tz="UTC"),
    )
    closed_w = reconcile_simulated_alert_trades(
        bars_win, journal=tj, cfg=cfg, mode="ALERT_ONLY", risk_state=risk_state, send_notifications=True
    )
    assert len(closed_w) == 1
    assert closed_w[0]["outcome_label"] == "WIN"
    rev_w = closed_w[0]["post_trade_review"]
    assert "Why WIN:" in rev_w
    assert "1h EMA trend aligned" in rev_w
    assert "strong 1h trend (ADX=31.0)" in rev_w

    jsonl_events = [json.loads(line) for line in tj.trade_log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert [e["event"] for e in jsonl_events] == ["TRADE_ENTRY", "TRADE_CLOSED", "TRADE_ENTRY", "TRADE_CLOSED"]


def test_extract_trade_context_captures_5m_atr_and_vol_ratio_and_completed_15m():
    df = _sample_5m_frame(bars=500)
    # Trim last bar to :00 so trailing 15m bucket has only 1 incomplete 5m bar
    while df.index[-1].minute % 15 != 0:
        df = df.iloc[:-1]
    sig = Signal(
        direction="LONG",
        entry=float(df["Close"].iloc[-1]),
        sl=float(df["Close"].iloc[-1]) - 10.0,
        tp=float(df["Close"].iloc[-1]) + 22.0,
        r_multiple=2.0,
        reason="Test trend signal",
        strategy_name="TREND_FOLLOWING",
        quality_score=0.9,
        checklist={"trend_15m_aligned": True},
        timestamp=str(df.index[-1]),
    )
    ctx = extract_trade_context(df, sig)
    snap = ctx["indicator_snapshot"]
    assert snap.get("atr_5m") is not None and snap["atr_5m"] > 0
    assert snap.get("volume_ratio_5m") is not None and snap["volume_ratio_5m"] > 0
    assert snap.get("close_15m") is not None


def test_reconcile_simulated_alert_trades_supports_multi_stage_exits(tmp_path, monkeypatch):
    from services.trade_review_service import reconcile_simulated_alert_trades
    from risk.position_sizing import DailyRiskState

    monkeypatch.setenv("ALERT_EMAIL_ENABLED", "false")
    cfg = ORBSettings(
        mode="ALERT_ONLY",
        enable_multi_stage_exits=True,
        exit_trail_mode="LADDER",
        breakeven_trigger_r=0.8,
        state_path=tmp_path / "risk.json",
        journal_path=tmp_path / "journal.sqlite3",
    )
    tj = TradeAnalysisJournal(path=cfg.journal_path)
    rs = DailyRiskState(path=cfg.state_path, cfg=cfg)
    t0 = datetime(2026, 12, 4, 9, 0, tzinfo=timezone.utc)
    tj.record_trade_entry(
        client_order_id="ALERT_RATCHET_1",
        candle_timestamp=t0.isoformat(),
        entry_timestamp=t0.isoformat(),
        mode="ALERT_ONLY",
        symbol="XAUTUSD",
        strategy_name="TREND_FOLLOWING",
        direction="LONG",
        entry_price=3600.0,
        actual_entry_price=3600.0,
        stop_loss=3590.0,
        take_profit=3625.0,
        expected_r=2.0,
        lots=1,
        risk_usd=0.011,
        account_equity_entry=5.51,
    )
    # Bar 1 spikes +1.1R -> moves SL to +0.40R (3604.0); Bar 2 retraces through 3604.0
    bars = pd.DataFrame(
        {
            "Open": [3600.0, 3602.0, 3610.0],
            "High": [3601.0, 3612.0, 3610.0],
            "Low": [3599.0, 3599.0, 3603.0],
            "Close": [3600.5, 3611.0, 3603.5],
            "Volume": [1000.0, 1400.0, 1200.0],
        },
        index=pd.DatetimeIndex([t0, t0 + timedelta(minutes=5), t0 + timedelta(minutes=10)], tz="UTC"),
    )
    closed = reconcile_simulated_alert_trades(bars, journal=tj, cfg=cfg, mode="ALERT_ONLY", risk_state=rs, send_notifications=False)
    assert len(closed) == 1
    assert closed[0]["exit_reason"] == "TRAILING_SL"
    assert closed[0]["exit_price"] == pytest.approx(3604.0)
    assert closed[0]["outcome_label"] == "WIN"
