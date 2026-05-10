"""Command-line entry point for the APEX analyzer.

Usage
-----

    # Analyze a ticker using a JSON file containing the signal payload.
    python run_apex.py NVDA --data examples/nvda_sample.json

    # Or pipe JSON via stdin.
    cat examples/nvda_sample.json | python run_apex.py NVDA

    # Print the rendered prompt without calling the API (useful for debugging).
    python run_apex.py NVDA --data examples/nvda_sample.json --dry-run

The script expects the ``ANTHROPIC_API_KEY`` environment variable to be set
unless ``--dry-run`` is used.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Mapping

from analyzer import AnalyzerConfig, AnalyzerError, analyze_stock, build_user_message


def _load_data(path: str | None) -> Mapping[str, Any]:
    if path:
        text = Path(path).read_text(encoding="utf-8")
    elif not sys.stdin.isatty():
        text = sys.stdin.read()
    else:
        return {}
    if not text.strip():
        return {}
    return json.loads(text)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Generate an APEX daily stock report.")
    parser.add_argument("ticker", help="Stock ticker symbol, e.g. NVDA")
    parser.add_argument(
        "--data",
        "-d",
        help="Path to a JSON file containing the signal payload. If omitted, JSON may be piped via stdin.",
    )
    parser.add_argument("--date", help="Override the report date string (e.g. 'May 10, 2026').")
    parser.add_argument("--model", help="Override the Anthropic model id.")
    parser.add_argument(
        "--max-tokens",
        type=int,
        help="Override the max output tokens (default 4000).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the rendered user prompt without calling the API.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        data = _load_data(args.data)
    except (OSError, json.JSONDecodeError) as exc:
        print(f"Failed to load data payload: {exc}", file=sys.stderr)
        return 2

    if args.dry_run:
        print(build_user_message(args.ticker, data, date=args.date))
        return 0

    cfg_kwargs: dict[str, Any] = {}
    if args.model:
        cfg_kwargs["model"] = args.model
    if args.max_tokens:
        cfg_kwargs["max_tokens"] = args.max_tokens
    config = AnalyzerConfig(**cfg_kwargs) if cfg_kwargs else None

    try:
        report = analyze_stock(args.ticker, data, config=config, date=args.date)
    except AnalyzerError as exc:
        print(f"APEX analyzer error: {exc}", file=sys.stderr)
        return 1

    print(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
