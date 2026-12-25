#!/usr/bin/env python3
"""Forward PAPER run of HTF_SWING_BREAKOUT (long-only) with pinned costs.

Pins every value in code BEFORE config.orb_settings is imported, because
ORBSettings reads .env at class-definition time and the server .env is LIVE.

Pinned:
  fee 0.01%/side + 18% GST  -> 0.0236% round-trip
  spread 0.005% + slip 0.005% round-trip
  risk_pct 0.5, leverage 20x, max_margin_pct_equity 10%
  contract_size_xaut 0.001, paper equity $5.66
  short_only False (HTF is long-only), allow_short False

Logs (dedicated, never the live bot's files):
  data/htf_forward/paper_account.json     broker state + closed trades
  data/htf_forward/orb_journal.sqlite3    journal events
  data/htf_forward/decision_history.jsonl one JSON line per evaluation
  data/htf_forward/htf_forward.log        stdout/stderr (from the shell)
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

OUT_DIR = ROOT / "data" / "htf_forward"
OUT_DIR.mkdir(parents=True, exist_ok=True)

# --- pin environment BEFORE importing config.orb_settings -------------------
PINNED_ENV = {
    "TRADING_MODE": "PAPER",
    "ORB_MODE": "PAPER",
    "LIVE_TRADING_ENABLED": "false",
    "ORB_LIVE_TRADING_ENABLED": "false",
    "LIVE_TRADING_ACKNOWLEDGED": "NO",
    "ORB_LIVE_TRADING_ACKNOWLEDGED": "NO",
    "STRATEGY_TYPE": "HTF_SWING_BREAKOUT",
    "ORB_SYMBOL": "XAUTUSD",
    "ORB_FEE_PCT_PER_SIDE": "0.01",
    "DELTA_APPLY_GST": "true",
    "DELTA_GST_RATE_PCT": "18.0",
    "ORB_SPREAD_PCT_ROUND_TRIP": "0.005",
    "ORB_SLIPPAGE_PCT_ROUND_TRIP": "0.005",
    "ORB_MAX_RISK_PCT": "0.5",
    "ORB_LEVERAGE": "20.0",
    "ORB_MAX_MARGIN_PCT_EQUITY": "10.0",
    "ORB_CONTRACT_SIZE_XAUT": "0.001",
    "PAPER_INITIAL_EQUITY": "5.66",
    "STRATEGY_SHORT_ONLY": "false",
    "STRATEGY_LONG_ONLY": "false",
    "ORB_SESSION_START": "09:00",
    "ORB_SESSION_END": "23:30",
    "ORB_NO_ENTRY_MINUTES_AFTER_OPEN": "45",
    "ORB_LAST_ENTRY_TIME": "22:00",
    "ORB_MAX_TRADES_PER_DAY": "1",
    "ORB_COOLDOWN_BARS_AFTER_LOSS": "6",
    "ORB_DAILY_LOSS_LIMIT_R": "2.0",
    "EMERGENCY_KILL_SWITCH": "false",
}
for _k, _v in PINNED_ENV.items():
    os.environ[_k] = _v

from config.orb_settings import ORBSettings  # noqa: E402
from services.delta_paper_broker import DeltaPaperBroker  # noqa: E402
from services.delta_paper_bot import DeltaPaperBot  # noqa: E402
from strategy.htf_swing_breakout import evaluate_htf_swing_breakout  # noqa: E402

EQUITY = 5.66
LOT = 0.001


def build_cfg() -> ORBSettings:
    cfg = ORBSettings(
        strategy_type="HTF_SWING_BREAKOUT",
        symbol="XAUTUSD",
        mode="PAPER",
        live_trading_enabled=False,
        paper_initial_equity=EQUITY,
        fee_pct_per_side=0.010,
        apply_gst=True,
        gst_rate_pct=18.0,
        spread_pct_round_trip=0.005,
        slippage_pct_round_trip=0.005,
        risk_pct=0.5,
        leverage=20.0,
        max_margin_pct_equity=10.0,
        contract_size_xaut=LOT,
        session_start="09:00",
        session_end="23:30",
        no_entry_minutes_after_open=45,
        last_entry_time="22:00",
        max_trades_per_day=1,
        cooldown_bars_after_loss=6,
        daily_loss_limit_r=2.0,
        close_at_eod=True,
    )
    # Frozen dataclass: pin the fields that are not constructor args on every
    # ORBSettings revision, and redirect the logs to the dedicated folder.
    object.__setattr__(cfg, "short_only", False)
    object.__setattr__(cfg, "long_only", False)
    object.__setattr__(cfg, "state_path", OUT_DIR / "orb_risk_state.json")
    object.__setattr__(cfg, "journal_path", OUT_DIR / "orb_journal.sqlite3")
    # Startup assertion: .env flags must never silently mute HTF (long-only).
    assert cfg.short_only is False, "HTF_SWING_BREAKOUT is long-only; short_only must be False"
    assert cfg.long_only is False, "long_only is a TREND_FOLLOWING flag; HTF ignores it"
    assert cfg.strategy_type == "HTF_SWING_BREAKOUT"
    assert cfg.mode == "PAPER" and cfg.live_trading_enabled is False
    return cfg


def _setup_logging() -> None:
    """Log the bot's INFO lines to the forward log (the launcher had no logging)."""
    import logging

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


def _decision_logger(bot, stop_evt) -> None:
    """Append one JSON line per evaluation to decision_history.jsonl.

    DeltaPaperBot constructs self.journal but never calls journal.log(), so the
    bot itself writes no decision history. Poll the dashboard telemetry and
    emit a line once per completed 5m candle.

    Dedup key is the CANDLE timestamp (last completed 5m bar), not the
    wall-clock evaluation time: last_evaluation_time is a "%H:%M:%S" string
    that changes on every poll, which would write a duplicate row every 20s.
    Each line is written with an explicit flush + fsync so a crash cannot
    lose the last evaluation, and every error is caught inside the loop so
    one bad poll cannot kill the thread.
    """
    import json
    from datetime import datetime, timezone

    path = OUT_DIR / "decision_history.jsonl"
    last_candle = None
    while not stop_evt.is_set():
        try:
            df5 = bot.feed.get_completed_5m_candles()
            candle_ts = str(df5.index[-1]) if len(df5) else None
            if candle_ts and candle_ts != last_candle:
                t = bot.get_dashboard_telemetry()
                sig = t.get("last_signal") or {}
                rec = {
                    "logged_at": datetime.now(timezone.utc).isoformat(),
                    "candle_ts": candle_ts,
                    "evaluation_time": t.get("last_evaluation_time"),
                    "strategy": t.get("active_strategy"),
                    "readiness_state": t.get("readiness_state"),
                    "is_ready": t.get("is_ready"),
                    "market_regime": t.get("market_regime"),
                    "direction": sig.get("direction"),
                    "entry": sig.get("entry"),
                    "sl": sig.get("sl"),
                    "tp": sig.get("tp"),
                    "diagnostic_code": sig.get("diagnostic_code"),
                    "reason": sig.get("reason"),
                    "rejection_reason": t.get("last_rejection_reason"),
                    "account": t.get("account"),
                }
                with open(path, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(rec, default=str) + "\n")
                    fh.flush()
                    try:
                        import os
                        os.fsync(fh.fileno())
                    except OSError:
                        pass
                last_candle = candle_ts
        except Exception as exc:  # never let the logger kill the bot
            try:
                print(f"[decision_logger] {type(exc).__name__}: {exc}", flush=True)
            except Exception:
                pass
        stop_evt.wait(20)


def main() -> None:
    _setup_logging()
    cfg = build_cfg()
    print("HTF_SWING_BREAKOUT forward PAPER")
    print(f"  mode={cfg.mode} live_trading_enabled={cfg.live_trading_enabled}")
    print(f"  fee={cfg.fee_pct_per_side}/side apply_gst={cfg.apply_gst} gst={cfg.gst_rate_pct}%")
    print(f"  spread={cfg.spread_pct_round_trip} slip={cfg.slippage_pct_round_trip} RT")
    print(f"  risk_pct={cfg.risk_pct} leverage={cfg.leverage} margin_cap={cfg.max_margin_pct_equity}%")
    print(f"  contract_size={cfg.contract_size_xaut} equity=${cfg.paper_initial_equity}")
    print(f"  short_only={getattr(cfg, 'short_only', None)} allow_short=False")
    print(f"  logs -> {OUT_DIR}")

    broker = DeltaPaperBroker(
        cfg=cfg,
        state_file=OUT_DIR / "paper_account.json",
        initial_equity=EQUITY,
    )
    DeltaPaperBot._instance = None
    bot = DeltaPaperBot(cfg=cfg, broker=broker)
    bot.start(bootstrap_lookback=450)
    print("[RUNNING] Ctrl+C to stop.")

    import threading
    stop_evt = threading.Event()
    t = threading.Thread(target=_decision_logger, args=(bot, stop_evt), daemon=True)
    t.start()
    try:
        import time
        while True:
            time.sleep(5)
    except KeyboardInterrupt:
        stop_evt.set()
        bot.stop()
        print("Stopped.")


if __name__ == "__main__":
    main()
