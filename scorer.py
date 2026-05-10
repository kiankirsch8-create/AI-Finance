"""APEX scorer.

Takes a normalized analyzer report (and optional screener metadata) and computes
the three customer-facing display metrics:

- ``upside_pct``: signed price-move expectation, capped at +300%.
- ``probability_pct``: weighted blend of sub-scores, multiplied by the
  confidence multiplier and clamped to [30, 92].
- ``brief_reasoning``: a short, human-readable sentence built from the two
  highest-impact signals on the report.

All functions are pure so they're trivially unit-testable.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

PROBABILITY_WEIGHTS: Dict[str, float] = {
    "technical_score": 0.25,
    "fundamental_score": 0.20,
    "sentiment_score": 0.20,
    "analyst_score": 0.20,
    "historical_score": 0.15,
}

CONFIDENCE_MULTIPLIERS: Dict[str, float] = {
    "HIGH": 1.0,
    "MEDIUM": 0.82,
    "SPECULATIVE": 0.65,
}

PROBABILITY_FLOOR = 30
PROBABILITY_CEIL = 92
UPSIDE_CAP_PCT = 300.0


SIGNAL_LABELS: Dict[str, str] = {
    # Bullish signals (from screener)
    "volume_spike_3x": "3x volume spike",
    "rsi_oversold_recovery": "oversold RSI recovery",
    "near_52w_high": "52-week high breakout",
    "analyst_upgrade_recent": "fresh analyst upgrade",
    "positive_earnings_surprise": "earnings beat",
    "insider_buying": "insider buying",
    "oversold_overreaction": "oversold overreaction",
    # Bearish signals (from screener)
    "rsi_extremely_overbought": "extreme overbought RSI",
    "heavy_insider_selling": "heavy insider selling",
    "earnings_miss_guidance_cut": "guidance cut after earnings miss",
    "extended_above_200dma": "stretched 25%+ above 200-day MA",
}

SUBSCORE_LABELS: Dict[str, str] = {
    "technical_score": "strong technical setup",
    "fundamental_score": "solid fundamentals",
    "sentiment_score": "positive news sentiment",
    "analyst_score": "supportive analyst consensus",
    "historical_score": "favorable historical analog",
}


def calculate_upside_pct(report: Dict[str, Any]) -> float:
    """Return the directional upside percentage, rounded to one decimal."""
    direction = str(report.get("direction") or "UP").upper()
    current = float(report.get("current_price") or 0.0)
    if current <= 0:
        return 0.0
    if direction == "DOWN":
        stop = float(report.get("stop_loss") or 0.0)
        if stop <= 0:
            return 0.0
        upside = (current - stop) / current * 100.0
    else:
        target = float(report.get("target_12m") or 0.0)
        if target <= 0:
            return 0.0
        upside = (target - current) / current * 100.0
    upside = max(min(upside, UPSIDE_CAP_PCT), -UPSIDE_CAP_PCT)
    return round(upside, 1)


def calculate_probability_pct(report: Dict[str, Any]) -> int:
    """Return the weighted probability percentage (whole number, clamped)."""
    weighted = 0.0
    for key, weight in PROBABILITY_WEIGHTS.items():
        weighted += float(report.get(key) or 0.0) * weight
    base = weighted * 10.0  # convert 0-10 sub-scores to a 0-100 base
    confidence = str(report.get("confidence_level") or "MEDIUM").upper()
    multiplier = CONFIDENCE_MULTIPLIERS.get(confidence, CONFIDENCE_MULTIPLIERS["MEDIUM"])
    probability = base * multiplier
    probability = max(PROBABILITY_FLOOR, min(PROBABILITY_CEIL, probability))
    return int(round(probability))


def _top_signal_phrases(
    report: Dict[str, Any],
    screener_meta: Optional[Dict[str, Any]] = None,
) -> List[str]:
    """Pick at most two short phrases describing the strongest drivers."""
    phrases: List[str] = []
    seen: set[str] = set()

    direction = str(report.get("direction") or "UP").upper()
    if screener_meta:
        if direction == "UP":
            for sig in screener_meta.get("bullish_signals", []) or []:
                label = SIGNAL_LABELS.get(sig)
                if label and label not in seen:
                    phrases.append(label)
                    seen.add(label)
        else:
            for sig in screener_meta.get("bearish_signals", []) or []:
                label = SIGNAL_LABELS.get(sig)
                if label and label not in seen:
                    phrases.append(label)
                    seen.add(label)

    if len(phrases) < 2:
        ranked: List[Tuple[str, float]] = sorted(
            ((k, float(report.get(k) or 0.0)) for k in PROBABILITY_WEIGHTS.keys()),
            key=lambda kv: kv[1],
            reverse=True,
        )
        for key, value in ranked:
            if value < 6:
                continue
            label = SUBSCORE_LABELS.get(key)
            if label and label not in seen:
                phrases.append(label)
                seen.add(label)
            if len(phrases) >= 2:
                break
    return phrases[:2]


def _macro_phrase(report: Dict[str, Any]) -> str:
    macro = str(report.get("macro_signal") or "NEUTRAL").upper()
    return {
        "BULLISH": "in a bullish macro environment",
        "BEARISH": "against a bearish macro backdrop",
        "NEUTRAL": "in a neutral macro tape",
    }.get(macro, "in a neutral macro tape")


def build_brief_reasoning(
    report: Dict[str, Any],
    screener_meta: Optional[Dict[str, Any]] = None,
) -> str:
    """Build a concise, <15-word reasoning sentence from the top signals."""
    phrases = _top_signal_phrases(report, screener_meta)
    macro = _macro_phrase(report)
    if not phrases:
        sentence = f"Mixed setup {macro} — see full APEX thesis for details"
    elif len(phrases) == 1:
        sentence = f"{phrases[0].capitalize()} {macro}"
    else:
        sentence = f"{phrases[0].capitalize()} + {phrases[1]} {macro}"
    words = sentence.split()
    if len(words) > 15:
        sentence = " ".join(words[:15]).rstrip(",.;:") + "…"
    return sentence


def score_report(
    report: Dict[str, Any],
    screener_meta: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Apply scoring and return a copy of the report with display fields filled in.

    The original report is not mutated. ``upside_percentage``,
    ``probability_percentage``, and ``probability_reasoning`` are overwritten
    with deterministic, schema-stable values.
    """
    enriched = dict(report)
    enriched["upside_percentage"] = calculate_upside_pct(report)
    enriched["probability_percentage"] = calculate_probability_pct(report)
    enriched["probability_reasoning"] = build_brief_reasoning(report, screener_meta)
    return enriched


__all__ = [
    "PROBABILITY_WEIGHTS",
    "CONFIDENCE_MULTIPLIERS",
    "PROBABILITY_FLOOR",
    "PROBABILITY_CEIL",
    "UPSIDE_CAP_PCT",
    "calculate_upside_pct",
    "calculate_probability_pct",
    "build_brief_reasoning",
    "score_report",
]
