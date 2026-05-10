"""APEX deep analyzer.

For each screener candidate, the analyzer:

1. Pulls supplemental data (company profile, recent news from NewsAPI,
   analyst-style snapshot derivable from Polygon, fundamentals if available).
2. Assembles a rich JSON-friendly user message describing every signal.
3. Calls the Anthropic Messages API using the APEX system prompt and asks
   the model to return raw JSON that matches the schema below.
4. Validates / coerces the response into a stable Python dict so downstream
   modules (scorer, scheduler, API) can rely on every field being present.

Every external call is wrapped in try/except. Missing data sources downgrade
the report rather than aborting the pipeline.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import requests
from dotenv import load_dotenv

from master_prompt import MASTER_ANALYST_SYSTEM_PROMPT
from screener import PolygonClient

load_dotenv()

logger = logging.getLogger("apex.analyzer")

DEFAULT_MODEL = "claude-opus-4-20250514"
DEFAULT_MAX_TOKENS = 4000


# ────────────────────────────────────────────────────────────────────────────
# Output schema
# ────────────────────────────────────────────────────────────────────────────

REPORT_SCHEMA: Dict[str, Any] = {
    "ticker": "string",
    "company_name": "string",
    "current_price": "number",
    "apex_rating": "BUY | SPECULATIVE_BUY | AVOID | SHORT",
    "upside_percentage": "number",
    "downside_percentage": "number",
    "probability_percentage": "number 0-100",
    "probability_reasoning": "string (1 sentence max)",
    "target_30d": "number",
    "target_90d": "number",
    "target_12m": "number",
    "stop_loss": "number",
    "composite_score": "number out of 10",
    "confidence_level": "HIGH | MEDIUM | SPECULATIVE",
    "thesis": "string (3 paragraphs)",
    "macro_signal": "BULLISH | NEUTRAL | BEARISH",
    "technical_score": "number out of 10",
    "fundamental_score": "number out of 10",
    "sentiment_score": "number out of 10",
    "analyst_score": "number out of 10",
    "historical_score": "number out of 10",
    "risks": [
        {
            "name": "string",
            "description": "string",
            "probability": "Low | Medium | High",
            "impact_percentage": "number (negative for downside)",
        }
    ],
    "historical_analog": "string",
    "catalysts": ["string"],
    "verdict": "string (1 sentence)",
    "direction": "UP | DOWN",
    "generated_at": "ISO 8601 timestamp",
}

REQUIRED_FIELDS = list(REPORT_SCHEMA.keys())


@dataclass
class AnalyzerConfig:
    """Runtime configuration for :func:`analyze_candidate`."""

    model: str = DEFAULT_MODEL
    max_tokens: int = DEFAULT_MAX_TOKENS
    anthropic_api_key: Optional[str] = None
    newsapi_key: Optional[str] = None
    polygon_api_key: Optional[str] = None

    def resolved_anthropic_key(self) -> str:
        key = self.anthropic_api_key or os.environ.get("ANTHROPIC_API_KEY")
        if not key:
            raise AnalyzerError("ANTHROPIC_API_KEY is not set.")
        return key


class AnalyzerError(RuntimeError):
    """Raised when the analyzer cannot produce a report."""


# ────────────────────────────────────────────────────────────────────────────
# External data helpers
# ────────────────────────────────────────────────────────────────────────────


def fetch_news_headlines(
    ticker: str,
    company_name: Optional[str] = None,
    api_key: Optional[str] = None,
    days: int = 7,
    limit: int = 12,
) -> List[Dict[str, Any]]:
    """Pull recent headlines from NewsAPI. Returns [] on failure."""
    api_key = api_key or os.environ.get("NEWSAPI_KEY")
    if not api_key:
        logger.info("NEWSAPI_KEY not set — skipping NewsAPI lookup for %s", ticker)
        return []
    query = company_name or ticker
    try:
        from newsapi import NewsApiClient  # imported lazily so optional dep stays optional
    except ImportError:
        logger.info("newsapi-python not installed — falling back to direct REST call.")
        return _fetch_news_via_rest(query, ticker, api_key, limit=limit, days=days)

    try:
        client = NewsApiClient(api_key=api_key)
        resp = client.get_everything(
            q=f"{query} OR {ticker}",
            language="en",
            sort_by="publishedAt",
            page_size=limit,
        )
    except Exception as exc:  # noqa: BLE001 — third-party client may raise anything
        logger.warning("NewsAPI lookup failed for %s: %s", ticker, exc)
        return []
    return [
        {
            "date": art.get("publishedAt"),
            "source": (art.get("source") or {}).get("name"),
            "headline": art.get("title"),
            "url": art.get("url"),
            "summary": art.get("description"),
        }
        for art in (resp.get("articles") or [])[:limit]
    ]


def _fetch_news_via_rest(query: str, ticker: str, api_key: str, *, limit: int, days: int) -> List[Dict[str, Any]]:
    try:
        resp = requests.get(
            "https://newsapi.org/v2/everything",
            params={
                "q": f"{query} OR {ticker}",
                "language": "en",
                "sortBy": "publishedAt",
                "pageSize": limit,
                "apiKey": api_key,
            },
            timeout=15,
        )
    except requests.RequestException as exc:
        logger.warning("NewsAPI REST call failed for %s: %s", ticker, exc)
        return []
    if resp.status_code != 200:
        logger.warning("NewsAPI status %s for %s", resp.status_code, ticker)
        return []
    payload = resp.json()
    return [
        {
            "date": art.get("publishedAt"),
            "source": (art.get("source") or {}).get("name"),
            "headline": art.get("title"),
            "url": art.get("url"),
            "summary": art.get("description"),
        }
        for art in (payload.get("articles") or [])[:limit]
    ]


def fetch_company_profile(ticker: str, polygon: Optional[PolygonClient] = None) -> Dict[str, Any]:
    """Best-effort company profile from Polygon (sector, market cap, name, etc.)."""
    polygon = polygon or PolygonClient()
    details = polygon.ticker_details(ticker)
    if not details:
        return {}
    return {
        "company_name": details.get("name"),
        "sector": (details.get("sic_description") or "").strip() or None,
        "market_cap": details.get("market_cap"),
        "share_class_shares_outstanding": details.get("share_class_shares_outstanding"),
        "weighted_shares_outstanding": details.get("weighted_shares_outstanding"),
        "primary_exchange": details.get("primary_exchange"),
        "homepage_url": details.get("homepage_url"),
        "description": details.get("description"),
    }


def derive_macro_context() -> str:
    """Static narrative — replace with a live macro feed when one is wired in."""
    return (
        "Macro snapshot (auto-generated, replace with live feed): Fed posture mixed, "
        "10Y yield range-bound, inflation prints cooling but services sticky. "
        "Risk-on tone with sector rotation favouring AI and quality mega-cap tech; "
        "energy and defense bid on geopolitical tension. Treat as NEUTRAL baseline "
        "and adjust per the stock's specific exposure."
    )


# ────────────────────────────────────────────────────────────────────────────
# Prompt assembly
# ────────────────────────────────────────────────────────────────────────────


def _build_user_message(
    ticker: str,
    candidate: Dict[str, Any],
    profile: Dict[str, Any],
    news: List[Dict[str, Any]],
    macro_context: str,
) -> str:
    metrics = candidate.get("metrics", {}) or {}
    company_name = profile.get("company_name") or ticker
    sector = profile.get("sector") or "Unknown"
    price = metrics.get("price", "DATA UNAVAILABLE")

    technicals = {
        "rsi_14": metrics.get("rsi_14"),
        "macd": metrics.get("macd"),
        "bollinger_bands": metrics.get("bollinger"),
        "moving_averages": {
            "sma_20": metrics.get("sma_20"),
            "sma_50": metrics.get("sma_50"),
            "sma_200": metrics.get("sma_200"),
        },
        "volume_ratio_vs_30d_avg": metrics.get("volume_ratio"),
        "fifty_two_week_high": metrics.get("high_52w"),
        "fifty_two_week_low": metrics.get("low_52w"),
        "pct_from_52w_high": metrics.get("pct_from_52w_high"),
        "pct_change_30d": metrics.get("pct_change_30d"),
        "extension_above_200dma_pct": metrics.get("extension_above_200dma_pct"),
    }

    fundamentals = {
        "market_cap": profile.get("market_cap"),
        "shares_outstanding": profile.get("weighted_shares_outstanding"),
        "primary_exchange": profile.get("primary_exchange"),
        "note": "P/E, revenue growth, margin and earnings history are unavailable from the configured data sources; "
        "infer qualitatively from news + sector knowledge if needed.",
    }

    analysts = {
        "note": "Real-time analyst consensus feed not configured; rely on recent news headlines below for "
        "rating actions / price target changes and reason about the consensus accordingly.",
    }

    payload = {
        "ticker": ticker,
        "company_name": company_name,
        "sector": sector,
        "current_price": price,
        "screener_signals": {
            "raw_score": candidate.get("score"),
            "direction": candidate.get("direction"),
            "bullish": candidate.get("bullish_signals", []),
            "bearish": candidate.get("bearish_signals", []),
        },
        "technicals": technicals,
        "news_last_7_days": news,
        "analysts": analysts,
        "fundamentals": fundamentals,
        "macro_context": macro_context,
    }

    schema_block = json.dumps(REPORT_SCHEMA, indent=2)
    data_block = json.dumps(payload, indent=2, default=str)

    return (
        f"Run a complete APEX analysis on {ticker} ({company_name}).\n"
        f"Date: {datetime.now(timezone.utc).strftime('%B %d, %Y')}\n\n"
        "Use every data point below. If a section is missing data, mark it as DATA UNAVAILABLE in your "
        "reasoning and lower the relevant sub-score.\n\n"
        "=== INPUT DATA (JSON) ===\n"
        f"{data_block}\n\n"
        "=== REQUIRED OUTPUT SCHEMA (JSON) ===\n"
        "Return ONLY a JSON object that matches this schema. Do not include markdown fences, "
        "commentary, or any text outside the JSON. All numeric fields must be numbers (not strings). "
        "Risks must be an array of exactly 3 objects.\n"
        f"{schema_block}\n"
    )


# ────────────────────────────────────────────────────────────────────────────
# Response parsing / validation
# ────────────────────────────────────────────────────────────────────────────


def _extract_json(text: str) -> Dict[str, Any]:
    text = text.strip()
    if text.startswith("```"):
        # Strip a fenced code block if the model ignored the rule.
        text = text.strip("`")
        if text.lower().startswith("json"):
            text = text[4:].strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end != -1 and end > start:
            return json.loads(text[start : end + 1])
        raise


def _coerce_number(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _coerce_int(value: Any, default: int = 0) -> int:
    try:
        return int(round(float(value)))
    except (TypeError, ValueError):
        return default


def _normalize_report(raw: Dict[str, Any], ticker: str, candidate: Dict[str, Any], profile: Dict[str, Any]) -> Dict[str, Any]:
    """Coerce model output into the strict schema with safe defaults."""
    metrics = candidate.get("metrics", {}) or {}
    fallback_price = _coerce_number(metrics.get("price"), 0.0)

    risks_raw = raw.get("risks") or []
    risks: List[Dict[str, Any]] = []
    for r in risks_raw[:3]:
        if not isinstance(r, dict):
            continue
        risks.append(
            {
                "name": str(r.get("name") or "Unspecified risk"),
                "description": str(r.get("description") or ""),
                "probability": str(r.get("probability") or "Medium"),
                "impact_percentage": _coerce_number(r.get("impact_percentage"), 0.0),
            }
        )
    while len(risks) < 3:
        risks.append(
            {
                "name": "DATA UNAVAILABLE",
                "description": "Risk slot left empty by model — treat composite score as reduced.",
                "probability": "Medium",
                "impact_percentage": 0.0,
            }
        )

    catalysts_raw = raw.get("catalysts") or []
    catalysts = [str(c) for c in catalysts_raw if c]

    direction = str(raw.get("direction") or candidate.get("direction") or "UP").upper()
    if direction not in {"UP", "DOWN"}:
        direction = "UP"

    rating = str(raw.get("apex_rating") or "AVOID").upper().replace("-", "_").replace(" ", "_")
    if rating not in {"BUY", "SPECULATIVE_BUY", "AVOID", "SHORT"}:
        rating = "AVOID"

    confidence = str(raw.get("confidence_level") or "MEDIUM").upper()
    if confidence not in {"HIGH", "MEDIUM", "SPECULATIVE"}:
        confidence = "MEDIUM"

    macro_signal = str(raw.get("macro_signal") or "NEUTRAL").upper()
    if macro_signal not in {"BULLISH", "NEUTRAL", "BEARISH"}:
        macro_signal = "NEUTRAL"

    return {
        "ticker": ticker.upper(),
        "company_name": str(raw.get("company_name") or profile.get("company_name") or ticker),
        "current_price": _coerce_number(raw.get("current_price"), fallback_price),
        "apex_rating": rating,
        "upside_percentage": _coerce_number(raw.get("upside_percentage"), 0.0),
        "downside_percentage": _coerce_number(raw.get("downside_percentage"), 0.0),
        "probability_percentage": _coerce_number(raw.get("probability_percentage"), 0.0),
        "probability_reasoning": str(raw.get("probability_reasoning") or ""),
        "target_30d": _coerce_number(raw.get("target_30d"), fallback_price),
        "target_90d": _coerce_number(raw.get("target_90d"), fallback_price),
        "target_12m": _coerce_number(raw.get("target_12m"), fallback_price),
        "stop_loss": _coerce_number(raw.get("stop_loss"), fallback_price * 0.9 if fallback_price else 0.0),
        "composite_score": _coerce_number(raw.get("composite_score"), 0.0),
        "confidence_level": confidence,
        "thesis": str(raw.get("thesis") or ""),
        "macro_signal": macro_signal,
        "technical_score": _coerce_number(raw.get("technical_score"), 0.0),
        "fundamental_score": _coerce_number(raw.get("fundamental_score"), 0.0),
        "sentiment_score": _coerce_number(raw.get("sentiment_score"), 0.0),
        "analyst_score": _coerce_number(raw.get("analyst_score"), 0.0),
        "historical_score": _coerce_number(raw.get("historical_score"), 0.0),
        "risks": risks,
        "historical_analog": str(raw.get("historical_analog") or ""),
        "catalysts": catalysts,
        "verdict": str(raw.get("verdict") or ""),
        "direction": direction,
        "generated_at": str(raw.get("generated_at") or datetime.now(timezone.utc).isoformat()),
    }


# ────────────────────────────────────────────────────────────────────────────
# Public entry point
# ────────────────────────────────────────────────────────────────────────────


def analyze_candidate(
    candidate: Dict[str, Any],
    *,
    config: Optional[AnalyzerConfig] = None,
    polygon: Optional[PolygonClient] = None,
) -> Dict[str, Any]:
    """Run a full APEX analysis on a single screener candidate.

    Parameters
    ----------
    candidate:
        Output of :func:`screener.screen_market` — must include ``ticker``.
    config:
        Optional :class:`AnalyzerConfig` overriding model / keys.
    polygon:
        Optional shared :class:`PolygonClient` to reuse the screener's HTTP session.
    """
    cfg = config or AnalyzerConfig()
    ticker = str(candidate.get("ticker") or "").upper()
    if not ticker:
        raise AnalyzerError("Candidate is missing a ticker symbol.")

    polygon = polygon or PolygonClient(api_key=cfg.polygon_api_key)
    profile = fetch_company_profile(ticker, polygon=polygon)
    news = fetch_news_headlines(ticker, company_name=profile.get("company_name"), api_key=cfg.newsapi_key)
    macro_context = derive_macro_context()
    user_message = _build_user_message(ticker, candidate, profile, news, macro_context)

    api_key = cfg.resolved_anthropic_key()
    try:
        import anthropic
    except ImportError as exc:
        raise AnalyzerError("The 'anthropic' package is required. Install dependencies first.") from exc

    client = anthropic.Anthropic(api_key=api_key)
    try:
        response = client.messages.create(
            model=cfg.model,
            max_tokens=cfg.max_tokens,
            system=MASTER_ANALYST_SYSTEM_PROMPT,
            messages=[{"role": "user", "content": user_message}],
        )
    except Exception as exc:  # noqa: BLE001 — anthropic raises subclassed errors
        raise AnalyzerError(f"Anthropic API call failed for {ticker}: {exc}") from exc

    if not response.content:
        raise AnalyzerError(f"Anthropic API returned empty content for {ticker}.")

    text_block = next((b for b in response.content if getattr(b, "type", None) == "text"), response.content[0])
    text = getattr(text_block, "text", "")
    if not text:
        raise AnalyzerError(f"Anthropic API returned a non-text block for {ticker}.")

    try:
        raw = _extract_json(text)
    except json.JSONDecodeError as exc:
        raise AnalyzerError(f"Could not parse JSON from Anthropic response for {ticker}: {exc}") from exc

    return _normalize_report(raw, ticker, candidate, profile)


__all__ = [
    "AnalyzerConfig",
    "AnalyzerError",
    "REPORT_SCHEMA",
    "REQUIRED_FIELDS",
    "analyze_candidate",
    "fetch_company_profile",
    "fetch_news_headlines",
    "derive_macro_context",
]
