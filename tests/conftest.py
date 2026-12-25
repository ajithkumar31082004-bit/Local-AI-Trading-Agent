"""Root pytest configuration and global safety isolation fixtures."""
from pathlib import Path
import os
import pytest

# Ensure global test environment defaults to safe PAPER mode and isolated risk settings
os.environ["TRADING_MODE"] = "PAPER"
os.environ["ORB_MODE"] = "PAPER"
os.environ["LIVE_TRADING_ENABLED"] = "false"
os.environ["ORB_LIVE_TRADING_ENABLED"] = "false"
os.environ["LIVE_TRADING_ACKNOWLEDGED"] = "NO"
os.environ["ORB_LIVE_TRADING_ACKNOWLEDGED"] = "NO"
os.environ["ORB_MAX_RISK_PCT"] = "0.5"
os.environ["ORB_DAILY_LOSS_LIMIT_PCT"] = "1.5"
os.environ["ORB_MAX_TRADES_PER_DAY"] = "1"
os.environ["MAX_TRADES_PER_DAY"] = "1"
os.environ["ALERT_EMAIL_ENABLED"] = "false"
os.environ["ORB_FEE_PCT_PER_SIDE"] = "0.01"
os.environ["ORB_SPREAD_PCT_ROUND_TRIP"] = "0.02"
os.environ["ORB_SLIPPAGE_PCT_ROUND_TRIP"] = "0.02"
os.environ["ORB_LEVERAGE"] = "2.0"
os.environ["ORB_MAX_MARGIN_PCT_EQUITY"] = "10.0"
os.environ["ORB_TARGET_R"] = "2.0"
os.environ["MIN_SIGNAL_QUALITY_SCORE"] = "0.65"
os.environ["LIVE_ENTRY_ORDER_TYPE"] = "LIMIT"
os.environ["LIVE_ENTRY_SLIPPAGE_PCT"] = "0.03"
os.environ["ADAPTIVE_META_START_AT"] = ""

import config.orb_settings
config.orb_settings.settings = config.orb_settings.ORBSettings(
    mode="PAPER",
    risk_pct=0.5,
    max_trades_per_day=1,
    live_trading_enabled=False,
    live_trading_acknowledged="NO",
)

from services.governance_supervisor import GovernanceSupervisor


@pytest.fixture(autouse=True)
def isolate_test_governance_ledger(tmp_path, monkeypatch):
    """Automatically isolate GovernanceSupervisor incident ledger per test function.

    Prevents tests that intentionally exercise safety violation paths (e.g. testing live order rejection)
    from persisting an active breach into the repository data/ directory and tripping the global
    fail-closed circuit breaker for downstream tests.
    """
    test_ledger = tmp_path / "gov_incidents_test.json"
    monkeypatch.setattr(GovernanceSupervisor, "DEFAULT_LEDGER_PATH", test_ledger)
    monkeypatch.setenv("TRADING_MODE", "PAPER")
    monkeypatch.setenv("ORB_MODE", "PAPER")
    monkeypatch.setenv("LIVE_TRADING_ENABLED", "false")
    monkeypatch.setenv("ORB_LIVE_TRADING_ENABLED", "false")
    monkeypatch.setenv("LIVE_TRADING_ACKNOWLEDGED", "NO")
    monkeypatch.setenv("ORB_LIVE_TRADING_ACKNOWLEDGED", "NO")
    monkeypatch.setenv("ORB_MAX_RISK_PCT", "0.5")
    monkeypatch.setenv("ORB_DAILY_LOSS_LIMIT_PCT", "1.5")
    monkeypatch.setenv("ORB_MAX_TRADES_PER_DAY", "1")
    monkeypatch.setenv("MAX_TRADES_PER_DAY", "1")
    monkeypatch.setenv("ALERT_EMAIL_ENABLED", "false")
    monkeypatch.setenv("ORB_FEE_PCT_PER_SIDE", "0.01")
    monkeypatch.setenv("ORB_SPREAD_PCT_ROUND_TRIP", "0.02")
    monkeypatch.setenv("ORB_SLIPPAGE_PCT_ROUND_TRIP", "0.02")
    monkeypatch.setenv("ORB_LEVERAGE", "2.0")
    monkeypatch.setenv("ORB_MAX_MARGIN_PCT_EQUITY", "10.0")
    monkeypatch.setenv("ORB_TARGET_R", "2.0")
    monkeypatch.setenv("MIN_SIGNAL_QUALITY_SCORE", "0.65")
    monkeypatch.setenv("LIVE_ENTRY_ORDER_TYPE", "LIMIT")
    monkeypatch.setenv("LIVE_ENTRY_SLIPPAGE_PCT", "0.03")
    monkeypatch.setenv("ADAPTIVE_META_START_AT", "")
    monkeypatch.delenv("ALERT_EMAIL_FROM", raising=False)
    monkeypatch.delenv("ALERT_EMAIL_TO", raising=False)
    monkeypatch.delenv("SMTP_USERNAME", raising=False)
    monkeypatch.delenv("SMTP_PASSWORD", raising=False)
    monkeypatch.setenv("ORB_JOURNAL_PATH", str(tmp_path / "orb_journal.sqlite3"))
    monkeypatch.setenv("ADAPTIVE_META_STATE_PATH", str(tmp_path / "adaptive_meta_state.json"))

    # Isolate dry_run_runner from local uncommitted .env file
    dummy_env_dir = tmp_path / "dummy_root"
    dummy_env_dir.mkdir(parents=True, exist_ok=True)
    safe_env = dummy_env_dir / ".env"
    safe_env.write_text("TRADING_MODE=PAPER\nLIVE_TRADING_ENABLED=false\nLIVE_TRADING_ACKNOWLEDGED=NO\n", encoding="utf-8")
    try:
        import services.shadow_observer.dry_run_runner as drr
        monkeypatch.setattr(drr, "PROJECT_ROOT", dummy_env_dir, raising=False)
        monkeypatch.setattr(drr, "ROOT_DIR", dummy_env_dir, raising=False)
    except Exception:
        pass
