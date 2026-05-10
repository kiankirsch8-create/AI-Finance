"""Market screener.

Scans the configured ticker universe (S&P 500 + Nasdaq 100 by default) using
the Polygon.io REST API and returns the top opportunity candidates. Each
candidate is annotated with the bullish/bearish signals it triggered and a
raw 0-100 opportunity score derived from those signals.

Design goals:

- Resilient to missing/optional data — if a Polygon endpoint is unavailable
  on the caller's plan, the screener degrades gracefully instead of crashing.
- Bounded concurrency so we don't hammer Polygon with hundreds of requests
  in parallel.
- Pure-data outputs (lists of dicts) so downstream modules can serialize them
  to JSON or hand them to the analyzer without any object reshaping.
"""

from __future__ import annotations

import logging
import math
import os
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence

import requests
from dotenv import load_dotenv

from data.universe import get_universe

load_dotenv()

logger = logging.getLogger("apex.screener")

POLYGON_BASE = "https://api.polygon.io"
DEFAULT_TIMEOUT = 15
DEFAULT_TOP_N = 5
DEFAULT_MAX_WORKERS = 8


# ────────────────────────────────────────────────────────────────────────────
# Signal weights — drive the raw 0-100 opportunity score
# ────────────────────────────────────────────────────────────────────────────

BULLISH_WEIGHTS: Dict[str, int] = {
    "volume_spike_3x": 18,
    "rsi_oversold_recovery": 14,
    "near_52w_high": 14,
    "analyst_upgrade_recent": 12,
    "positive_earnings_surprise": 12,
    "insider_buying": 10,
    "oversold_overreaction": 10,
}

BEARISH_WEIGHTS: Dict[str, int] = {
    "rsi_extremely_overbought": 18,
    "heavy_insider_selling": 14,
    "earnings_miss_guidance_cut": 18,
    "extended_above_200dma": 12,
}


@dataclass
class ScreenerCandidate:
    """A single ticker that passed at least one screener signal."""

    ticker: str
    score: int = 0
    direction: str = "UP"  # "UP" or "DOWN"
    bullish_signals: List[str] = field(default_factory=list)
    bearish_signals: List[str] = field(default_factory=list)
    metrics: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ticker": self.ticker,
            "score": self.score,
            "direction": self.direction,
            "bullish_signals": list(self.bullish_signals),
            "bearish_signals": list(self.bearish_signals),
            "metrics": dict(self.metrics),
        }


# ────────────────────────────────────────────────────────────────────────────
# Polygon REST helpers
# ────────────────────────────────────────────────────────────────────────────


class PolygonClient:
    """Tiny wrapper around the Polygon REST endpoints we need."""

    def __init__(self, api_key: Optional[str] = None, timeout: int = DEFAULT_TIMEOUT):
        self.api_key = api_key or os.environ.get("POLYGON_API_KEY")
        self.timeout = timeout
        self.session = requests.Session()

    def _get(self, path: str, params: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
        if not self.api_key:
            logger.warning("POLYGON_API_KEY missing — skipping %s", path)
            return None
        params = dict(params or {})
        params["apiKey"] = self.api_key
        url = f"{POLYGON_BASE}{path}"
        try:
            resp = self.session.get(url, params=params, timeout=self.timeout)
        except requests.RequestException as exc:
            logger.warning("Polygon request failed (%s): %s", path, exc)
            return None
        if resp.status_code == 429:
            logger.warning("Polygon rate-limited on %s — backing off 2s", path)
            time.sleep(2)
            try:
                resp = self.session.get(url, params=params, timeout=self.timeout)
            except requests.RequestException as exc:
                logger.warning("Polygon retry failed (%s): %s", path, exc)
                return None
        if resp.status_code != 200:
            logger.debug("Polygon non-200 on %s: %s", path, resp.status_code)
            return None
        try:
            return resp.json()
        except ValueError:
            logger.warning("Polygon returned non-JSON on %s", path)
            return None

    def daily_aggregates(self, ticker: str, days: int = 260) -> List[Dict[str, Any]]:
        end = datetime.now(timezone.utc).date()
        start = end - timedelta(days=int(days * 1.5) + 5)
        path = f"/v2/aggs/ticker/{ticker}/range/1/day/{start.isoformat()}/{end.isoformat()}"
        payload = self._get(path, params={"adjusted": "true", "sort": "asc", "limit": 50000})
        if not payload:
            return []
        return payload.get("results") or []

    def ticker_details(self, ticker: str) -> Dict[str, Any]:
        payload = self._get(f"/v3/reference/tickers/{ticker}")
        if not payload:
            return {}
        return payload.get("results") or {}

    def recent_news(self, ticker: str, limit: int = 10) -> List[Dict[str, Any]]:
        payload = self._get("/v2/reference/news", params={"ticker": ticker, "limit": limit, "order": "desc"})
        if not payload:
            return []
        return payload.get("results") or []


# ────────────────────────────────────────────────────────────────────────────
# Indicator math
# ────────────────────────────────────────────────────────────────────────────


def compute_rsi(closes: Sequence[float], period: int = 14) -> Optional[float]:
    if len(closes) < period + 1:
        return None
    gains = 0.0
    losses = 0.0
    for i in range(1, period + 1):
        delta = closes[i] - closes[i - 1]
        if delta >= 0:
            gains += delta
        else:
            losses -= delta
    avg_gain = gains / period
    avg_loss = losses / period
    for i in range(period + 1, len(closes)):
        delta = closes[i] - closes[i - 1]
        gain = max(delta, 0.0)
        loss = max(-delta, 0.0)
        avg_gain = (avg_gain * (period - 1) + gain) / period
        avg_loss = (avg_loss * (period - 1) + loss) / period
    if avg_loss == 0:
        return 100.0 if avg_gain > 0 else 50.0
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))


def _ema(values: Sequence[float], period: int) -> List[float]:
    if not values:
        return []
    k = 2 / (period + 1)
    ema_series: List[float] = [values[0]]
    for v in values[1:]:
        ema_series.append(v * k + ema_series[-1] * (1 - k))
    return ema_series


def compute_macd(closes: Sequence[float]) -> Optional[Dict[str, float]]:
    if len(closes) < 35:
        return None
    ema12 = _ema(list(closes), 12)
    ema26 = _ema(list(closes), 26)
    macd_line = [a - b for a, b in zip(ema12, ema26)]
    signal_line = _ema(macd_line[-len(macd_line):], 9)
    return {
        "macd": macd_line[-1],
        "signal": signal_line[-1],
        "histogram": macd_line[-1] - signal_line[-1],
    }


def compute_bollinger(closes: Sequence[float], period: int = 20) -> Optional[Dict[str, float]]:
    if len(closes) < period:
        return None
    window = list(closes[-period:])
    mean = sum(window) / period
    variance = sum((c - mean) ** 2 for c in window) / period
    std = math.sqrt(variance)
    return {"middle": mean, "upper": mean + 2 * std, "lower": mean - 2 * std, "std": std}


def sma(values: Sequence[float], period: int) -> Optional[float]:
    if len(values) < period:
        return None
    return sum(values[-period:]) / period


# ────────────────────────────────────────────────────────────────────────────
# Per-ticker analysis
# ────────────────────────────────────────────────────────────────────────────


def _analyze_news_for_signals(news_items: Iterable[Dict[str, Any]]) -> Dict[str, bool]:
    """Heuristic scan of recent Polygon news headlines for analyst/insider/earnings cues."""
    flags = {
        "analyst_upgrade_recent": False,
        "positive_earnings_surprise": False,
        "insider_buying": False,
        "heavy_insider_selling": False,
        "earnings_miss_guidance_cut": False,
    }
    cutoff_upgrade = datetime.now(timezone.utc) - timedelta(hours=48)
    cutoff_week = datetime.now(timezone.utc) - timedelta(days=7)
    cutoff_two_week = datetime.now(timezone.utc) - timedelta(days=14)

    for item in news_items:
        title = (item.get("title") or "").lower()
        description = (item.get("description") or "").lower()
        text = f"{title} {description}"
        published_str = item.get("published_utc") or ""
        try:
            published = datetime.fromisoformat(published_str.replace("Z", "+00:00"))
        except (TypeError, ValueError):
            published = datetime.now(timezone.utc)

        if published >= cutoff_upgrade and any(
            kw in text for kw in ("upgrade", "raises price target", "raises pt", "price target raised", "overweight")
        ):
            flags["analyst_upgrade_recent"] = True
        if published >= cutoff_week and any(
            kw in text for kw in ("beats earnings", "earnings beat", "tops estimates", "above estimates", "earnings surprise")
        ):
            flags["positive_earnings_surprise"] = True
        if published >= cutoff_two_week and any(
            kw in text for kw in ("insider buy", "insider purchase", "ceo buys", "director buys", "form 4 buy")
        ):
            flags["insider_buying"] = True
        if published >= cutoff_two_week and any(
            kw in text for kw in ("insider sell", "insider sale", "ceo sells", "director sells", "form 4 sale", "$5 million")
        ):
            flags["heavy_insider_selling"] = True
        if published >= cutoff_week and (
            ("misses" in text or "missed" in text or "shortfall" in text)
            and ("guidance" in text or "outlook" in text or "guides" in text or "cuts forecast" in text)
        ):
            flags["earnings_miss_guidance_cut"] = True
    return flags


def _evaluate_ticker(ticker: str, client: PolygonClient) -> Optional[ScreenerCandidate]:
    bars = client.daily_aggregates(ticker)
    if len(bars) < 60:
        return None

    closes = [b.get("c") for b in bars if b.get("c") is not None]
    volumes = [b.get("v") for b in bars if b.get("v") is not None]
    if len(closes) < 60 or len(volumes) < 30:
        return None

    last_price = float(closes[-1])
    last_volume = float(volumes[-1])
    avg_volume_30 = sum(volumes[-31:-1]) / 30 if len(volumes) >= 31 else sum(volumes) / max(len(volumes), 1)
    high_52w = max(closes[-min(252, len(closes)):])
    low_52w = min(closes[-min(252, len(closes)):])

    rsi = compute_rsi(closes)
    macd = compute_macd(closes)
    boll = compute_bollinger(closes)
    sma200 = sma(closes, 200)
    sma50 = sma(closes, 50)
    sma20 = sma(closes, 20)

    pct_from_high = (last_price - high_52w) / high_52w * 100 if high_52w else 0.0
    pct_30d_change = (
        (last_price - closes[-31]) / closes[-31] * 100
        if len(closes) >= 31 and closes[-31]
        else 0.0
    )
    extension_vs_200 = (
        (last_price - sma200) / sma200 * 100 if sma200 else 0.0
    )

    news_items = client.recent_news(ticker, limit=15)
    news_flags = _analyze_news_for_signals(news_items)

    candidate = ScreenerCandidate(ticker=ticker)
    candidate.metrics = {
        "price": round(last_price, 4),
        "volume_last": last_volume,
        "avg_volume_30d": avg_volume_30,
        "volume_ratio": round(last_volume / avg_volume_30, 2) if avg_volume_30 else None,
        "rsi_14": round(rsi, 2) if rsi is not None else None,
        "macd": macd,
        "bollinger": boll,
        "sma_20": round(sma20, 4) if sma20 else None,
        "sma_50": round(sma50, 4) if sma50 else None,
        "sma_200": round(sma200, 4) if sma200 else None,
        "high_52w": round(high_52w, 4),
        "low_52w": round(low_52w, 4),
        "pct_from_52w_high": round(pct_from_high, 2),
        "pct_change_30d": round(pct_30d_change, 2),
        "extension_above_200dma_pct": round(extension_vs_200, 2),
        "news_count": len(news_items),
    }

    # ── Bullish signals ──────────────────────────────────────────────────────
    if avg_volume_30 and last_volume >= avg_volume_30 * 3:
        candidate.bullish_signals.append("volume_spike_3x")
    if rsi is not None and 28 <= rsi <= 38:
        candidate.bullish_signals.append("rsi_oversold_recovery")
    if high_52w and pct_from_high >= -3:
        candidate.bullish_signals.append("near_52w_high")
    if news_flags["analyst_upgrade_recent"]:
        candidate.bullish_signals.append("analyst_upgrade_recent")
    if news_flags["positive_earnings_surprise"]:
        candidate.bullish_signals.append("positive_earnings_surprise")
    if news_flags["insider_buying"]:
        candidate.bullish_signals.append("insider_buying")
    if -40 <= pct_30d_change <= -15:
        bad_news = (
            news_flags["earnings_miss_guidance_cut"]
            or news_flags["heavy_insider_selling"]
        )
        if not bad_news:
            candidate.bullish_signals.append("oversold_overreaction")

    # ── Bearish signals ──────────────────────────────────────────────────────
    if rsi is not None and rsi > 72:
        candidate.bearish_signals.append("rsi_extremely_overbought")
    if news_flags["heavy_insider_selling"]:
        candidate.bearish_signals.append("heavy_insider_selling")
    if news_flags["earnings_miss_guidance_cut"]:
        candidate.bearish_signals.append("earnings_miss_guidance_cut")
    if extension_vs_200 >= 25:
        candidate.bearish_signals.append("extended_above_200dma")

    bull_score = sum(BULLISH_WEIGHTS[s] for s in candidate.bullish_signals if s in BULLISH_WEIGHTS)
    bear_score = sum(BEARISH_WEIGHTS[s] for s in candidate.bearish_signals if s in BEARISH_WEIGHTS)

    candidate.score = max(bull_score, bear_score)
    candidate.score = min(100, candidate.score)
    candidate.direction = "DOWN" if bear_score > bull_score else "UP"

    if candidate.score < 10:
        return None
    return candidate


# ────────────────────────────────────────────────────────────────────────────
# Public API
# ────────────────────────────────────────────────────────────────────────────


def screen_market(
    universe: Optional[Sequence[str]] = None,
    *,
    top_n: int = DEFAULT_TOP_N,
    max_workers: int = DEFAULT_MAX_WORKERS,
    polygon_client: Optional[PolygonClient] = None,
) -> List[Dict[str, Any]]:
    """Scan the universe and return the ``top_n`` candidates as plain dicts."""
    tickers = list(universe) if universe is not None else get_universe()
    client = polygon_client or PolygonClient()
    candidates: List[ScreenerCandidate] = []

    if not client.api_key:
        logger.error("POLYGON_API_KEY is not set — screener cannot run.")
        return []

    logger.info("Screening %d tickers with %d workers", len(tickers), max_workers)
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = {pool.submit(_evaluate_ticker, t, client): t for t in tickers}
        for future in as_completed(futures):
            ticker = futures[future]
            try:
                cand = future.result()
            except Exception as exc:  # noqa: BLE001
                logger.warning("Ticker %s failed during screening: %s", ticker, exc)
                continue
            if cand is not None:
                candidates.append(cand)

    candidates.sort(key=lambda c: c.score, reverse=True)
    top = candidates[:top_n]
    return [c.to_dict() for c in top]


if __name__ == "__main__":  # pragma: no cover - manual smoke test
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    picks = screen_market()
    import json as _json

    print(_json.dumps(picks, indent=2, default=str))
