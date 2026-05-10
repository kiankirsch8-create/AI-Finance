"""FastAPI backend for the APEX discovery engine.

The Lovable frontend (or any HTTP client) calls these endpoints to read the
latest daily picks, browse history, or trigger an on-demand analysis. CORS is
intentionally open so a browser-based frontend on any origin can connect.

Endpoints:

- ``GET  /api/latest``                 — today's top picks.
- ``GET  /api/pick/{ticker}``          — one ticker's report from today.
- ``GET  /api/history``                — list of available archive dates.
- ``GET  /api/history/{date}``         — picks for a specific date (YYYY-MM-DD).
- ``POST /api/analyze/{ticker}``       — fresh on-demand analysis.
- ``GET  /api/status``                 — pipeline health / last-run metadata.
"""

from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware

from analyzer import AnalyzerConfig, AnalyzerError, analyze_candidate
from scheduler import LATEST_PATH, RESULTS_DIR, run_pipeline
from scorer import score_report
from screener import PolygonClient, _evaluate_ticker  # type: ignore[attr-defined]

load_dotenv()

logger = logging.getLogger("apex.api")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s — %(message)s")

DAILY_FILENAME_RE = re.compile(r"^daily_picks_(\d{4}-\d{2}-\d{2})\.json$")

app = FastAPI(
    title="APEX Discovery Engine API",
    description="Autonomous AI stock discovery — daily picks, history, and on-demand analysis.",
    version="1.0.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ────────────────────────────────────────────────────────────────────────────
# Helpers
# ────────────────────────────────────────────────────────────────────────────


def _read_json(path: Path) -> Dict[str, Any]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=f"File not found: {path.name}") from exc
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=500, detail=f"Corrupt results file: {path.name}") from exc


def _list_history_dates() -> List[str]:
    if not RESULTS_DIR.exists():
        return []
    dates: List[str] = []
    for entry in RESULTS_DIR.iterdir():
        m = DAILY_FILENAME_RE.match(entry.name)
        if m:
            dates.append(m.group(1))
    dates.sort(reverse=True)
    return dates


def _validate_date(date_str: str) -> str:
    try:
        datetime.strptime(date_str, "%Y-%m-%d")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Date must be YYYY-MM-DD.") from exc
    return date_str


# ────────────────────────────────────────────────────────────────────────────
# Endpoints
# ────────────────────────────────────────────────────────────────────────────


@app.get("/api/latest")
def get_latest() -> Dict[str, Any]:
    if not LATEST_PATH.exists():
        raise HTTPException(
            status_code=404,
            detail="No picks generated yet. Run `python scheduler.py --run-now` to bootstrap.",
        )
    payload = _read_json(LATEST_PATH)
    return {
        "date": payload.get("date"),
        "generated_at": payload.get("generated_at"),
        "picks": payload.get("picks", []),
    }


@app.get("/api/pick/{ticker}")
def get_pick(ticker: str) -> Dict[str, Any]:
    if not LATEST_PATH.exists():
        raise HTTPException(status_code=404, detail="No latest results available.")
    payload = _read_json(LATEST_PATH)
    target = ticker.upper()
    for pick in payload.get("picks", []):
        if str(pick.get("ticker", "")).upper() == target:
            return pick
    raise HTTPException(status_code=404, detail=f"{target} is not in today's picks.")


@app.get("/api/history")
def get_history() -> Dict[str, Any]:
    dates = _list_history_dates()
    return {"count": len(dates), "dates": dates}


@app.get("/api/history/{date}")
def get_history_for_date(date: str) -> Dict[str, Any]:
    date = _validate_date(date)
    path = RESULTS_DIR / f"daily_picks_{date}.json"
    if not path.exists():
        raise HTTPException(status_code=404, detail=f"No archive for {date}.")
    return _read_json(path)


@app.post("/api/analyze/{ticker}")
def analyze_on_demand(ticker: str) -> Dict[str, Any]:
    """Run a fresh APEX analysis on any ticker without waiting for the daily cron."""
    symbol = ticker.upper().strip()
    if not symbol:
        raise HTTPException(status_code=400, detail="Ticker is required.")

    polygon = PolygonClient()
    if not polygon.api_key:
        raise HTTPException(status_code=503, detail="POLYGON_API_KEY not configured on server.")

    candidate_obj = _evaluate_ticker(symbol, polygon)
    if candidate_obj is None:
        candidate = {
            "ticker": symbol,
            "score": 0,
            "direction": "UP",
            "bullish_signals": [],
            "bearish_signals": [],
            "metrics": {},
        }
    else:
        candidate = candidate_obj.to_dict()

    config = AnalyzerConfig()
    try:
        report = analyze_candidate(candidate, config=config, polygon=polygon)
    except AnalyzerError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        logger.exception("On-demand analysis crashed for %s", symbol)
        raise HTTPException(status_code=500, detail=f"Unexpected error: {exc}") from exc

    return score_report(report, screener_meta=candidate)


@app.get("/api/status")
def get_status() -> Dict[str, Any]:
    if not LATEST_PATH.exists():
        return {
            "ran_today": False,
            "last_run_at": None,
            "picks_found": 0,
            "next_run_local": os.environ.get("APEX_RUN_TIME", "07:00"),
            "message": "No pipeline runs recorded yet.",
        }
    payload = _read_json(LATEST_PATH)
    last_run = payload.get("generated_at")
    last_date = payload.get("date")
    today = datetime.now(timezone.utc).date().isoformat()
    return {
        "ran_today": last_date == today,
        "last_run_at": last_run,
        "last_run_date": last_date,
        "picks_found": payload.get("picks_returned", len(payload.get("picks", []))),
        "candidates_screened": len(payload.get("candidates", [])),
        "error": payload.get("error"),
        "next_run_local": os.environ.get("APEX_RUN_TIME", "07:00"),
    }


@app.post("/api/run-now")
def trigger_run_now() -> Dict[str, Any]:
    """Convenience endpoint to manually kick off a full pipeline (Lovable can wire this to an admin button)."""
    payload = run_pipeline()
    return {
        "date": payload.get("date"),
        "generated_at": payload.get("generated_at"),
        "picks_returned": payload.get("picks_returned"),
        "error": payload.get("error"),
    }


@app.get("/")
def root() -> Dict[str, Any]:
    return {
        "service": "APEX Discovery Engine",
        "version": "1.0.0",
        "docs": "/docs",
        "endpoints": [
            "/api/latest",
            "/api/pick/{ticker}",
            "/api/history",
            "/api/history/{date}",
            "/api/analyze/{ticker} [POST]",
            "/api/run-now [POST]",
            "/api/status",
        ],
    }


if __name__ == "__main__":
    import uvicorn

    port = int(os.environ.get("PORT", "8000"))
    uvicorn.run("api:app", host="0.0.0.0", port=port, reload=False)
