"""Unit tests for the paper trading dashboard HTML and 30-trade automated milestone alert."""

from unittest.mock import MagicMock, patch
import pytest

from services.paper_dashboard import PAPER_DASHBOARD_HTML
from services.paper_milestone import check_and_notify_paper_milestone, get_paper_summary


def _make_trade(i: int, mode: str = "PAPER", status: str = "CLOSED", pnl: float = 0.05, r_mult: float = 1.0, strat: str = "EMA9_21_FVG"):
    return {
        "id": i,
        "mode": mode,
        "status": status,
        "symbol": "XAUTUSD",
        "strategy_name": strat,
        "direction": "SHORT",
        "outcome_label": "WIN" if pnl > 0 else ("LOSS" if pnl < 0 else "BREAKEVEN"),
        "entry_timestamp": f"2026-12-28T10:{i % 60:02d}:00+00:00",
        "entry_price": 3628.0,
        "exit_price": 3620.0 if pnl > 0 else 3633.0,
        "net_pnl_usd": pnl if status == "CLOSED" else None,
        "realized_r": r_mult if status == "CLOSED" else None,
        "exit_reason": "TAKE_PROFIT" if pnl > 0 else "STOP_LOSS",
    }


def test_get_paper_summary_filters_live_and_computes_metrics(tmp_path):
    trades = [
        _make_trade(1, mode="PAPER", pnl=0.10, r_mult=2.5),
        _make_trade(2, mode="PAPER", pnl=-0.04, r_mult=-1.0),
        _make_trade(3, mode="ALERT_ONLY", pnl=0.06, r_mult=1.5),
        _make_trade(4, mode="PAPER", status="OPEN", pnl=0.0, r_mult=0.0),
        # Must be excluded from paper summary
        _make_trade(5, mode="LIVE", pnl=-99.0, r_mult=-5.0),
    ]
    journal = MagicMock()
    journal.recent_trades.return_value = trades

    summary = get_paper_summary(
        journal=journal,
        target_trades=30,
        state_path=tmp_path / "ms_state.json",
        status_path=tmp_path / "hb.json",
    )
    assert summary["closed_count"] == 3
    assert summary["open_count"] == 1
    assert summary["wins"] == 2
    assert summary["losses"] == 1
    assert summary["win_rate_pct"] == pytest.approx(66.7, abs=0.1)
    assert summary["profit_factor"] == pytest.approx(4.0, abs=0.01)
    assert summary["total_net_pnl_usd"] == pytest.approx(0.12, abs=1e-4)
    assert summary["total_r"] == pytest.approx(3.0, abs=0.01)
    assert summary["progress_pct"] == pytest.approx(10.0, abs=0.1)
    assert summary["remaining_trades"] == 27
    assert summary["milestone_alert_sent"] is False
    assert summary["by_strategy"][0]["strategy"] == "EMA9_21_FVG"


def test_milestone_does_not_trigger_below_30(tmp_path):
    trades = [_make_trade(i, mode="PAPER", pnl=0.02, r_mult=0.5) for i in range(29)]
    journal = MagicMock()
    journal.recent_trades.return_value = trades
    state_path = tmp_path / "ms_state.json"

    with patch("services.paper_milestone.send_email_alert") as m_email, \
         patch("services.paper_milestone.send_telegram_alert") as m_tg:
        res = check_and_notify_paper_milestone(journal=journal, target_trades=30, state_path=state_path)
        assert res["triggered"] is False
        assert res["closed_count"] == 29
        assert not m_email.called
        assert not m_tg.called
        assert not state_path.exists()


def test_milestone_triggers_once_at_30_and_is_idempotent(tmp_path):
    trades_30 = [
        _make_trade(i, mode="PAPER", pnl=0.05 if i % 2 == 0 else -0.02, r_mult=1.2 if i % 2 == 0 else -0.5)
        for i in range(30)
    ]
    journal = MagicMock()
    journal.recent_trades.return_value = trades_30
    state_path = tmp_path / "ms_state.json"

    with patch("services.paper_milestone.send_email_alert", return_value=True) as m_email, \
         patch("services.paper_milestone.send_telegram_alert", return_value=True) as m_tg:
        first = check_and_notify_paper_milestone(journal=journal, target_trades=30, state_path=state_path)
        assert first["triggered"] is True
        assert first["already_sent"] is False
        assert first["email_sent"] is True
        assert first["telegram_sent"] is True
        assert m_email.call_count == 1
        assert m_tg.call_count == 1
        assert "30/30" in m_email.call_args.kwargs["subject"]

        # 31st trade must NOT re-send the alert
        journal.recent_trades.return_value = trades_30 + [_make_trade(31, mode="PAPER", pnl=0.1, r_mult=2.5)]
        second = check_and_notify_paper_milestone(journal=journal, target_trades=30, state_path=state_path)
        assert second["triggered"] is False
        assert second["already_sent"] is True
        assert m_email.call_count == 1
        assert m_tg.call_count == 1


def test_paper_dashboard_html_responsive_and_safe():
    assert 'name="color-scheme" content="light dark"' in PAPER_DASHBOARD_HTML
    assert "light-dark(" in PAPER_DASHBOARD_HTML
    assert "@container (width < 600px)" in PAPER_DASHBOARD_HTML
    assert 'role="region"' in PAPER_DASHBOARD_HTML
    assert 'tabindex="0"' in PAPER_DASHBOARD_HTML
    assert "/api/paper/summary" in PAPER_DASHBOARD_HTML
    assert "innerHTML" not in PAPER_DASHBOARD_HTML
