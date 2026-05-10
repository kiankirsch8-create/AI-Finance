"""APEX scheduler.

Runs the full discovery pipeline (screen → analyze → score → persist) every
morning at 7:00 AM in the host's local timezone, with a ``--run-now`` switch
for manual execution.

Pipeline outputs:

- ``results/daily_picks_YYYY-MM-DD.json`` — immutable archive of that day's run.
- ``results/latest.json`` — overwritten on every run, so the API can serve the
  freshest picks with a single read.
- ``logs/apex.log`` — structured run log with timestamps and any errors.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from dotenv import load_dotenv

from analyzer import AnalyzerConfig, AnalyzerError, analyze_candidate
from scorer import score_report
from screener import PolygonClient, screen_market

load_dotenv()

ROOT = Path(__file__).resolve().parent
RESULTS_DIR = ROOT / "results"
LOGS_DIR = ROOT / "logs"
LATEST_PATH = RESULTS_DIR / "latest.json"
LOG_PATH = LOGS_DIR / "apex.log"

DEFAULT_RUN_TIME = os.environ.get("APEX_RUN_TIME", "07:00")
DEFAULT_TOP_N = int(os.environ.get("APEX_TOP_N", "5"))


def _ensure_dirs() -> None:
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    LOGS_DIR.mkdir(parents=True, exist_ok=True)


def _configure_logging() -> logging.Logger:
    _ensure_dirs()
    logger = logging.getLogger("apex")
    if logger.handlers:
        return logger
    logger.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s — %(message)s")

    file_handler = logging.FileHandler(LOG_PATH, encoding="utf-8")
    file_handler.setFormatter(fmt)
    logger.addHandler(file_handler)

    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setFormatter(fmt)
    logger.addHandler(stream_handler)
    return logger


def _atomic_write_json(path: Path, payload: Any) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
    tmp.replace(path)


def _analyze_one(
    candidate: Dict[str, Any],
    config: AnalyzerConfig,
    polygon: PolygonClient,
    logger: logging.Logger,
) -> Optional[Dict[str, Any]]:
    ticker = candidate.get("ticker")
    try:
        report = analyze_candidate(candidate, config=config, polygon=polygon)
    except AnalyzerError as exc:
        logger.error("Analyzer failed for %s: %s", ticker, exc)
        return None
    except Exception as exc:  # noqa: BLE001 — guard the daily run from anything
        logger.exception("Unexpected error analyzing %s: %s", ticker, exc)
        return None
    return score_report(report, screener_meta=candidate)


def run_pipeline(
    *,
    top_n: int = DEFAULT_TOP_N,
    universe: Optional[List[str]] = None,
    analyzer_workers: int = 3,
) -> Dict[str, Any]:
    """Execute the full discovery pipeline once and persist results."""
    logger = _configure_logging()
    started = datetime.now(timezone.utc)
    logger.info("APEX run started (top_n=%d)", top_n)

    polygon = PolygonClient()
    if not polygon.api_key:
        logger.error("POLYGON_API_KEY missing — aborting run.")
        return _persist_failure(started, "POLYGON_API_KEY missing")

    try:
        candidates = screen_market(
            universe=universe,
            top_n=top_n,
            polygon_client=polygon,
        )
    except Exception as exc:  # noqa: BLE001
        logger.exception("Screener failed: %s", exc)
        return _persist_failure(started, f"Screener error: {exc}")

    if not candidates:
        logger.warning("Screener returned 0 candidates.")
        return _persist_failure(started, "No candidates returned")

    logger.info("Screener returned %d candidates: %s", len(candidates), [c["ticker"] for c in candidates])

    config = AnalyzerConfig()
    picks: List[Dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=analyzer_workers) as pool:
        futures = {
            pool.submit(_analyze_one, cand, config, polygon, logger): cand for cand in candidates
        }
        for future in as_completed(futures):
            result = future.result()
            if result is not None:
                picks.append(result)

    picks.sort(
        key=lambda r: (
            r.get("probability_percentage", 0),
            r.get("composite_score", 0),
        ),
        reverse=True,
    )

    finished = datetime.now(timezone.utc)
    payload = {
        "date": started.date().isoformat(),
        "generated_at": finished.isoformat(),
        "duration_seconds": round((finished - started).total_seconds(), 2),
        "top_n_requested": top_n,
        "picks_returned": len(picks),
        "candidates": candidates,
        "picks": picks,
    }

    daily_path = RESULTS_DIR / f"daily_picks_{payload['date']}.json"
    _atomic_write_json(daily_path, payload)
    _atomic_write_json(LATEST_PATH, payload)

    logger.info(
        "APEX run complete — %d picks in %.2fs (saved %s)",
        len(picks),
        payload["duration_seconds"],
        daily_path.name,
    )
    return payload


def _persist_failure(started: datetime, reason: str) -> Dict[str, Any]:
    payload = {
        "date": started.date().isoformat(),
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "picks_returned": 0,
        "picks": [],
        "candidates": [],
        "error": reason,
    }
    _ensure_dirs()
    _atomic_write_json(LATEST_PATH, payload)
    _atomic_write_json(RESULTS_DIR / f"daily_picks_{payload['date']}.json", payload)
    return payload


def schedule_daily(run_at: str = DEFAULT_RUN_TIME) -> None:
    """Block forever, running the pipeline every day at ``run_at`` (HH:MM, local time)."""
    import schedule

    logger = _configure_logging()
    schedule.every().day.at(run_at).do(run_pipeline)
    logger.info("APEX scheduler armed — next run at %s local time", run_at)
    while True:
        try:
            schedule.run_pending()
        except Exception as exc:  # noqa: BLE001
            logger.exception("Scheduler tick failed: %s", exc)
        time.sleep(30)


def _parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="APEX autonomous discovery scheduler.")
    parser.add_argument("--run-now", action="store_true", help="Execute the pipeline once and exit.")
    parser.add_argument(
        "--time",
        default=DEFAULT_RUN_TIME,
        help="Local time (HH:MM) to run the daily pipeline. Default: %(default)s.",
    )
    parser.add_argument(
        "--top-n",
        type=int,
        default=DEFAULT_TOP_N,
        help="Number of top picks to keep. Default: %(default)s.",
    )
    return parser.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = _parse_args(argv)
    if args.run_now:
        run_pipeline(top_n=args.top_n)
        return 0
    schedule_daily(run_at=args.time)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
