"""APEX stock analyzer.

Wraps the Anthropic Messages API with the APEX master analyst system prompt
to produce a structured daily investment thesis for a single ticker.

The public surface is intentionally small:

    from analyzer import analyze_stock

    report = analyze_stock("NVDA", data={
        "price": 142.50,
        "sector": "Semiconductors",
        "company_name": "NVIDIA Corp",
        "technicals": {...},
        "news": [...],
        "analysts": {...},
        "fundamentals": {...},
        "macro_context": "...",
    })

The function returns the raw markdown report produced by the model. Callers
are responsible for persisting, rendering, or post-processing the output.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Mapping, Optional

from master_analyst_prompt import MASTER_ANALYST_SYSTEM_PROMPT

DEFAULT_MODEL = "claude-opus-4-20250514"
DEFAULT_MAX_TOKENS = 4000


class AnalyzerError(RuntimeError):
    """Raised when the analyzer cannot produce a report."""


@dataclass
class AnalyzerConfig:
    """Runtime configuration for :func:`analyze_stock`."""

    model: str = DEFAULT_MODEL
    max_tokens: int = DEFAULT_MAX_TOKENS
    api_key: Optional[str] = None

    def resolved_api_key(self) -> str:
        key = self.api_key or os.environ.get("ANTHROPIC_API_KEY")
        if not key:
            raise AnalyzerError(
                "No Anthropic API key found. Pass api_key=... or set the "
                "ANTHROPIC_API_KEY environment variable."
            )
        return key


def _format_section(title: str, payload: Any) -> str:
    """Render a single labelled section of the user prompt.

    Dicts and lists are pretty-printed as JSON so the model receives a stable,
    parseable structure even when fields are missing or partially populated.
    Strings and numbers are passed through verbatim. ``None`` becomes the
    sentinel ``DATA UNAVAILABLE`` so the operating rules in the system prompt
    can react accordingly.
    """
    if payload is None:
        body = "DATA UNAVAILABLE"
    elif isinstance(payload, (dict, list)):
        body = json.dumps(payload, indent=2, default=str, sort_keys=True)
    else:
        body = str(payload)
    return f"=== {title} ===\n{body}"


def build_user_message(ticker: str, data: Mapping[str, Any], date: Optional[str] = None) -> str:
    """Assemble the user-facing prompt sent alongside the system prompt.

    ``data`` mirrors the schema shown in the project README. Missing keys are
    tolerated; the model will report ``DATA UNAVAILABLE`` for any section that
    lacks information, per the APEX operating rules.
    """
    report_date = date or datetime.utcnow().strftime("%B %d, %Y")
    sections = [
        f"Analyze the following stock and produce your full APEX report.\n",
        f"TICKER: {ticker.upper()}",
        f"COMPANY: {data.get('company_name', 'DATA UNAVAILABLE')}",
        f"SECTOR: {data.get('sector', 'DATA UNAVAILABLE')}",
        f"CURRENT PRICE: {data.get('price', 'DATA UNAVAILABLE')}",
        f"DATE: {report_date}",
        "",
        _format_section("MARKET DATA / TECHNICALS", data.get("technicals")),
        _format_section("RECENT NEWS (last 7 days)", data.get("news")),
        _format_section("ANALYST RATINGS", data.get("analysts")),
        _format_section("FUNDAMENTALS", data.get("fundamentals")),
        _format_section("MACRO CONTEXT", data.get("macro_context")),
    ]
    return "\n".join(sections)


def analyze_stock(
    ticker: str,
    data: Mapping[str, Any],
    *,
    config: Optional[AnalyzerConfig] = None,
    date: Optional[str] = None,
) -> str:
    """Generate an APEX daily report for ``ticker``.

    Parameters
    ----------
    ticker:
        Equity ticker symbol (case-insensitive).
    data:
        Mapping of signal payloads. See :func:`build_user_message` for keys.
    config:
        Optional :class:`AnalyzerConfig` overriding the model, token budget,
        or API key.
    date:
        Optional human-readable date string used in the report header. Defaults
        to today's UTC date.
    """
    cfg = config or AnalyzerConfig()
    api_key = cfg.resolved_api_key()

    try:
        import anthropic
    except ImportError as exc:
        raise AnalyzerError(
            "The 'anthropic' package is required. Install it with "
            "`pip install -r requirements.txt`."
        ) from exc

    client = anthropic.Anthropic(api_key=api_key)
    user_message = build_user_message(ticker, data, date=date)

    response = client.messages.create(
        model=cfg.model,
        max_tokens=cfg.max_tokens,
        system=MASTER_ANALYST_SYSTEM_PROMPT,
        messages=[{"role": "user", "content": user_message}],
    )

    if not response.content:
        raise AnalyzerError("Anthropic API returned an empty response.")

    first_block = response.content[0]
    text = getattr(first_block, "text", None)
    if not text:
        raise AnalyzerError("Anthropic response did not contain a text block.")
    return text


__all__ = [
    "AnalyzerConfig",
    "AnalyzerError",
    "analyze_stock",
    "build_user_message",
    "DEFAULT_MODEL",
    "DEFAULT_MAX_TOKENS",
]
