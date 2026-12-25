#!/bin/bash
set -euo pipefail
cd /home/ubuntu/Local-AI-Trading-Agent
install -m 644 tmp_deploy/orb_settings.py config/orb_settings.py
install -m 644 tmp_deploy/trade_analysis.py journal/trade_analysis.py
install -m 644 tmp_deploy/position_sizing.py risk/position_sizing.py
install -m 644 tmp_deploy/adaptive_meta_engine.py services/adaptive_meta_engine.py
install -m 644 tmp_deploy/delta_live_executor.py services/delta_live_executor.py
install -m 644 tmp_deploy/arbitrator.py strategy/arbitrator.py
install -m 644 tmp_deploy/orb_ema_volume.py strategy/orb_ema_volume.py
install -m 644 tmp_deploy/trend_following.py strategy/trend_following.py
install -m 644 tmp_deploy/orb_setup.py ui/orb_setup.py
rm -rf tmp_deploy
.venv/bin/python - <<'PY'
from services.adaptive_meta_engine import DEFAULT_STRATEGY_REGISTRY as R
assert R["ORB"].enabled_by_default is False
assert R["TREND_FOLLOWING"].enabled_by_default is True
print("IMPORT_OK")
PY
sudo systemctl restart delta-live-bot.service
sleep 4
systemctl is-active delta-live-bot.service
echo "---LOG---"
tail -n 40 data/live_trading.log
