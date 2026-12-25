import time
from datetime import datetime, timezone
import pandas as pd
import requests

URL = "https://api.india.delta.exchange/v2/history/candles"
SYMBOL = "XAUTUSD"
RESOLUTION = "5m"

start_ts = int(datetime(2026, 9, 15, 0, 0, tzinfo=timezone.utc).timestamp())
end_ts = int(datetime(2026, 12, 10, 23, 55, tzinfo=timezone.utc).timestamp())
chunk_sec = 10 * 24 * 60 * 60  # 10-day chunks (< 4,000 candle limit)

rows = []
cur = start_ts
while cur < end_ts:
    nxt = min(cur + chunk_sec, end_ts)
    r = requests.get(
        URL,
        params={"symbol": SYMBOL, "resolution": RESOLUTION, "start": cur, "end": nxt},
        headers={"Accept": "application/json"},
        timeout=30,
    )
    r.raise_for_status()
    batch = r.json().get("result", [])
    rows.extend(batch)
    print(f"Fetched {len(batch)} candles up to {datetime.fromtimestamp(nxt, tz=timezone.utc).strftime('%Y-%m-%d')}")
    cur = nxt
    time.sleep(0.3)

df = pd.DataFrame(rows)
df["timestamp"] = pd.to_datetime(df["time"], unit="s", utc=True)
df = (
    df[["timestamp", "open", "high", "low", "close", "volume"]]
    .drop_duplicates(subset=["timestamp"])
    .sort_values("timestamp")
    .reset_index(drop=True)
)

out_path = r"data\XAUTUSD_5m_2026-09-15_to_2026-12-10.csv"
df.to_csv(out_path, index=False)
print(f"Saved {len(df)} candles -> {out_path}")