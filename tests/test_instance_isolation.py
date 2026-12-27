"""Unit tests verifying complete state/DB/JSONL isolation for side-by-side bot instances."""

from pathlib import Path
from types import SimpleNamespace

from journal.trade_analysis import TradeAnalysisJournal
from services.delta_reconciliation_service import DeltaReconciliationService


def test_trade_analysis_journal_respects_isolated_env_paths(monkeypatch, tmp_path):
    iso_dir = tmp_path / "ema20_live"
    db_path = iso_dir / "journal.sqlite3"
    jsonl_path = iso_dir / "trade_history.jsonl"

    monkeypatch.setenv("ORB_JOURNAL_PATH", str(db_path))
    monkeypatch.setenv("TRADE_HISTORY_JSONL_PATH", str(jsonl_path))

    tj = TradeAnalysisJournal()
    assert tj.path == db_path
    assert tj.trade_log_path == jsonl_path
    assert db_path.exists()
    assert iso_dir.exists()


def test_reconciliation_service_respects_isolated_db_path(monkeypatch, tmp_path):
    iso_dir = tmp_path / "ema20_live"
    rec_db = iso_dir / "live_orders.sqlite3"
    monkeypatch.setenv("ORB_RECONCILIATION_DB_PATH", str(rec_db))

    cfg = SimpleNamespace(journal_path=tmp_path / "other" / "journal.sqlite3")
    svc = DeltaReconciliationService(cfg=cfg)
    assert svc.db_path == rec_db
    assert rec_db.exists()


def test_reconciliation_service_defaults_to_journal_dir(monkeypatch, tmp_path):
    monkeypatch.delenv("ORB_RECONCILIATION_DB_PATH", raising=False)
    j_dir = tmp_path / "ema20_live"
    j_dir.mkdir(parents=True)
    cfg = SimpleNamespace(journal_path=j_dir / "journal.sqlite3")
    svc = DeltaReconciliationService(cfg=cfg)
    assert svc.db_path == j_dir / "orb_live_orders.sqlite3"
    assert svc.db_path.exists()
