"""NewsAPI Client for gold & macro market headlines and high-impact event blackout filter."""

from datetime import datetime, timezone, timedelta
import logging
from typing import List, Dict, Any, Optional, Tuple
import requests

from config.settings import settings

logger = logging.getLogger(__name__)

GOLD_SYMBOLS = {"XAUUSD", "XAUTUSD", "XAU", "XAUT", "GC=F", "GOLD"}
GOLD_MACRO_QUERY = "gold price OR Federal Reserve OR CPI OR dollar index OR FOMC"


def is_news_blackout(
    current_time: Optional[datetime] = None,
    blackout_windows: Optional[List[str]] = None,
    buffer_minutes: int = 30,
) -> Tuple[bool, str]:
    """Check if current time falls within ±buffer_minutes of any configured high-impact event (CPI, NFP, FOMC).
    
    blackout_windows contains ISO-formatted timestamps of scheduled events.
    Returns (is_blacked_out: bool, reason: str).
    """
    if not blackout_windows:
        return False, "No blackout windows configured."

    now_dt = current_time or datetime.now(timezone.utc)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=timezone.utc)
    now_utc = now_dt.astimezone(timezone.utc)

    buffer_delta = timedelta(minutes=buffer_minutes)

    for event_str in blackout_windows:
        try:
            event_dt = datetime.fromisoformat(event_str)
            if event_dt.tzinfo is None:
                event_dt = event_dt.replace(tzinfo=timezone.utc)
            event_utc = event_dt.astimezone(timezone.utc)

            start_window = event_utc - buffer_delta
            end_window = event_utc + buffer_delta

            if start_window <= now_utc <= end_window:
                remaining = (end_window - now_utc).total_seconds() / 60.0
                return True, (
                    f"NO TRADE: Trading blacked out within ±{buffer_minutes}m of high-impact macro event "
                    f"at {event_utc.strftime('%Y-%m-%d %H:%M UTC')} ({remaining:.1f}m remaining)."
                )
        except Exception as exc:
            logger.warning("Could not parse blackout window timestamp '%s': %s", event_str, exc)
            continue

    return False, "No active macro news blackout."


class NewsProvider:
    """Retrieves financial and gold headlines and computes sentiment summaries using NewsAPI.
    
    Security: Always transmits API key via HTTP headers (X-Api-Key), never in URL parameters.
    """

    def __init__(self, api_key: Optional[str] = None):
        self.api_key = api_key if api_key is not None else settings.newsapi_key
        self.base_url = "https://newsapi.org/v2"

    def get_market_news(self, symbol: str = "XAUTUSD", page_size: int = 5) -> List[Dict[str, Any]]:
        """Fetch latest financial news articles with specialized macro queries for Gold."""
        if not self.api_key:
            return []

        clean_symbol = symbol.upper().strip()
        if clean_symbol in GOLD_SYMBOLS or "XAU" in clean_symbol:
            query = GOLD_MACRO_QUERY
        else:
            search_term = symbol.split(".")[0]
            query = f"{search_term} stock OR shares OR market"

        params = {
            "q": query,
            "sortBy": "publishedAt",
            "pageSize": page_size,
            "language": "en",
        }
        headers = {
            "X-Api-Key": self.api_key,
            "Accept": "application/json",
            "User-Agent": "LocalAITradingAgent/1.0",
        }

        try:
            res = requests.get(f"{self.base_url}/everything", params=params, headers=headers, timeout=6)
            if res.status_code == 200:
                data = res.json()
                articles = data.get("articles", [])
                cleaned = []
                for a in articles:
                    cleaned.append({
                        "title": a.get("title", ""),
                        "description": a.get("description", "") or "",
                        "source": a.get("source", {}).get("name", "News"),
                        "published_at": a.get("publishedAt", "")[:10],
                        "url": a.get("url", ""),
                    })
                return cleaned
            logger.warning("NewsAPI error HTTP %s: %s", res.status_code, res.text[:100])
            return []
        except Exception as e:
            logger.warning("Error fetching news for %s: %s", symbol, e)
            return []

    def get_sentiment_summary(self, symbol: str = "XAUTUSD") -> Dict[str, Any]:
        """Compute headline sentiment and summary for info panels."""
        articles = self.get_market_news(symbol, page_size=5)
        if not articles:
            return {"symbol": symbol, "sentiment": "Neutral", "score": 0.0, "articles": []}

        # Rule-based sentiment analysis on headlines
        bullish_words = {"gain", "jump", "surge", "record", "growth", "buy", "profit", "bull", "upgrade", "rise", "soar", "high"}
        bearish_words = {"drop", "fall", "slide", "crash", "loss", "sell", "bear", "downgrade", "decline", "plunge", "low", "risk"}

        score = 0
        for a in articles:
            text = (a["title"] + " " + a["description"]).lower()
            bull_hits = sum(1 for w in bullish_words if w in text)
            bear_hits = sum(1 for w in bearish_words if w in text)
            score += (bull_hits - bear_hits)

        sentiment = "Bullish" if score > 1 else "Bearish" if score < -1 else "Neutral"
        return {
            "symbol": symbol,
            "sentiment": sentiment,
            "score": score,
            "article_count": len(articles),
            "articles": articles,
        }


DEFAULT_FF_CALENDAR_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"


class USDHighImpactNewsCache:
    """Fetches and caches free USD High-Impact macro events (FOMC, CPI, NFP, PPI) with fail-open safety.

    Never raises on network/parsing failures: if the feed is unreachable or the cache
    is older than max_stale_hours (default 48h), entries are allowed with a warning log.
    """

    def __init__(
        self,
        cache_path: Optional[str] = None,
        calendar_url: str = DEFAULT_FF_CALENDAR_URL,
        refresh_hours: float = 6.0,
        max_stale_hours: float = 48.0,
        timeout_seconds: int = 8,
    ):
        from pathlib import Path
        import threading

        self.cache_path = Path(cache_path) if cache_path else Path("data/news_blackout_cache.json")
        self.calendar_url = calendar_url
        self.refresh_hours = float(refresh_hours)
        self.max_stale_hours = float(max_stale_hours)
        self.timeout_seconds = int(timeout_seconds)
        self._lock = threading.Lock()
        self._last_refresh_epoch: float = 0.0
        self._events: List[Dict[str, str]] = []
        self._load_cache_from_disk()

    def _load_cache_from_disk(self) -> None:
        import json

        if not self.cache_path.exists():
            return
        try:
            payload = json.loads(self.cache_path.read_text(encoding="utf-8"))
            self._events = list(payload.get("events") or [])
            fetched_at = payload.get("fetched_at_utc")
            if fetched_at:
                dt = datetime.fromisoformat(str(fetched_at).replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                self._last_refresh_epoch = dt.timestamp()
        except Exception as exc:
            logger.warning("Could not load news blackout cache from %s: %s", self.cache_path, exc)

    def refresh_if_needed(self, force: bool = False, now_epoch: Optional[float] = None) -> bool:
        """Refresh USD high-impact events if cache is older than refresh_hours. Fail-open on errors."""
        import json
        import time as _time

        now_ts = now_epoch if now_epoch is not None else _time.time()
        with self._lock:
            if not force and self._last_refresh_epoch > 0 and (now_ts - self._last_refresh_epoch) < self.refresh_hours * 3600.0:
                return False

        try:
            resp = requests.get(
                self.calendar_url,
                timeout=self.timeout_seconds,
                headers={"User-Agent": "LocalAITradingAgent/1.0", "Accept": "application/json"},
            )
            if resp.status_code != 200:
                logger.warning("USD news calendar fetch returned HTTP %s (fail-open).", resp.status_code)
                return False
            raw_items = resp.json()
            if not isinstance(raw_items, list):
                logger.warning("USD news calendar payload was not a list (fail-open).")
                return False

            events: List[Dict[str, str]] = []
            for item in raw_items:
                if not isinstance(item, dict):
                    continue
                if str(item.get("country", "")).upper() != "USD":
                    continue
                if str(item.get("impact", "")).upper() != "HIGH":
                    continue
                date_raw = str(item.get("date", "")).strip()
                if not date_raw:
                    continue
                try:
                    dt = datetime.fromisoformat(date_raw.replace("Z", "+00:00"))
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    events.append({
                        "title": str(item.get("title", "USD High-Impact")),
                        "timestamp": dt.astimezone(timezone.utc).isoformat(),
                    })
                except ValueError:
                    continue

            fetched_iso = datetime.fromtimestamp(now_ts, tz=timezone.utc).isoformat()
            with self._lock:
                self._events = events
                self._last_refresh_epoch = now_ts
                self.cache_path.parent.mkdir(parents=True, exist_ok=True)
                tmp_path = self.cache_path.with_suffix(".tmp")
                tmp_path.write_text(
                    json.dumps({"fetched_at_utc": fetched_iso, "events": events}, indent=2),
                    encoding="utf-8",
                )
                tmp_path.replace(self.cache_path)
            logger.info("Refreshed USD High-Impact news blackout cache (%d event(s)).", len(events))
            return True
        except Exception as exc:
            logger.warning("USD news calendar refresh failed (fail-open): %s", exc)
            return False

    def is_blacked_out(
        self,
        current_time: Optional[datetime] = None,
        buffer_minutes: int = 15,
    ) -> Tuple[bool, str]:
        """Return (is_blacked_out, reason). Always fail-open if cache is missing or stale > max_stale_hours."""
        now_dt = current_time or datetime.now(timezone.utc)
        if now_dt.tzinfo is None:
            now_dt = now_dt.replace(tzinfo=timezone.utc)
        now_ts = now_dt.timestamp()

        with self._lock:
            last_ts = self._last_refresh_epoch
            events = list(self._events)

        if last_ts <= 0 or (now_ts - last_ts) > self.max_stale_hours * 3600.0:
            return False, "USD news cache unavailable/stale (fail-open)."

        windows = [e["timestamp"] for e in events if e.get("timestamp")]
        blocked, reason = is_news_blackout(now_dt, blackout_windows=windows, buffer_minutes=buffer_minutes)
        if blocked:
            # Enrich reason with matching event title when available
            buf = timedelta(minutes=buffer_minutes)
            for e in events:
                try:
                    ev_dt = datetime.fromisoformat(e["timestamp"].replace("Z", "+00:00")).astimezone(timezone.utc)
                    if (ev_dt - buf) <= now_dt.astimezone(timezone.utc) <= (ev_dt + buf):
                        return True, f"{reason} Event: {e.get('title', 'USD High-Impact')}."
                except Exception:
                    continue
        return blocked, reason

    def get_cache_summary(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "event_count": len(self._events),
                "last_refresh_utc": (
                    datetime.fromtimestamp(self._last_refresh_epoch, tz=timezone.utc).isoformat()
                    if self._last_refresh_epoch > 0
                    else None
                ),
            }

