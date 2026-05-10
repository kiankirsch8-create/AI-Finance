# APEX — Autonomous AI Stock Discovery Engine

APEX is an end-to-end Python backend that **autonomously scans the market every
morning, finds the highest-conviction opportunities, runs a deep AI investment
analysis on each, and serves the results through a FastAPI backend** ready to
be consumed by a Lovable (or any) frontend.

> The user never picks the stock. The AI finds it.

> ⚠️ Informational and research purposes only. Not financial advice. Past
> performance does not guarantee future results. Always do your own research
> and consult a licensed financial advisor before investing.

---

## Architecture

```
┌────────────┐   top 5    ┌────────────┐  structured ┌───────────┐  display  ┌─────────┐
│ screener.py│ ─────────▶ │ analyzer.py│ ──────────▶ │ scorer.py │ ───────▶  │ results │
└────────────┘ candidates └────────────┘  JSON       └───────────┘  metrics   └────┬────┘
       ▲                          ▲                                                │
       │ Polygon.io               │ Anthropic + NewsAPI + Polygon                  │
       │                                                                           ▼
                            scheduler.py (07:00 daily)                ┌──────────────────┐
                                       │                              │  api.py (FastAPI) │
                                       └──── persists to /results ───▶│  /api/* endpoints │
                                                                      └──────────────────┘
```

### Files

| File | Purpose |
| --- | --- |
| `master_prompt.py` | The exact APEX system prompt sent to Claude. |
| `screener.py` | Scans S&P 500 + Nasdaq 100 via Polygon, scores each ticker on the bullish / bearish signal set, returns the top `N`. |
| `analyzer.py` | For each candidate: pulls Polygon profile + NewsAPI headlines, calls `claude-opus-4-20250514`, returns a strict JSON APEX report. |
| `scorer.py` | Computes the customer-facing `upside_pct`, `probability_pct`, and `brief_reasoning` from the analyzer output. |
| `scheduler.py` | Runs the full pipeline at 07:00 local time daily; supports `--run-now`. |
| `api.py` | FastAPI backend (CORS-open) for the Lovable frontend. |
| `data/universe.py` | S&P 500 + Nasdaq 100 ticker snapshot, overridable via `APEX_UNIVERSE_FILE`. |
| `requirements.txt` | All Python dependencies. |
| `.env.example` | Required environment variables. |

### Pipeline outputs

- `results/daily_picks_YYYY-MM-DD.json` — immutable archive of that day's run.
- `results/latest.json` — overwritten on every run; the API reads this for `/api/latest` and `/api/status`.
- `logs/apex.log` — structured run log.

---

## Setup

```bash
git clone <this-repo>
cd AI-Finance

python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

cp .env.example .env
# Edit .env and fill in:
#   ANTHROPIC_API_KEY=...
#   POLYGON_API_KEY=...
#   NEWSAPI_KEY=...
```

---

## Run the daily pipeline

### Manually (one-shot)

```bash
python scheduler.py --run-now
```

This screens the universe, deep-analyzes the top 5, and writes
`results/latest.json` plus `results/daily_picks_<today>.json`.

### As a long-running scheduler (07:00 local time daily)

```bash
python scheduler.py
```

Override the run time or top-N via env vars:

```bash
APEX_RUN_TIME=06:30 APEX_TOP_N=8 python scheduler.py
```

---

## Run the API

```bash
python api.py
# or, with autoreload during development:
uvicorn api:app --host 0.0.0.0 --port 8000 --reload
```

The server binds to `0.0.0.0` so a Lovable frontend on any host can reach it.
Interactive docs live at `http://localhost:8000/docs`.

### Endpoints

| Method | Path | Description |
| --- | --- | --- |
| `GET`  | `/api/latest`             | Today's top 5 picks with `date`, `generated_at`, and the full `picks` array. |
| `GET`  | `/api/pick/{ticker}`      | The full APEX report for one ticker from today's run. |
| `GET`  | `/api/history`            | All available archive dates (descending). |
| `GET`  | `/api/history/{date}`     | Picks for a specific past date (`YYYY-MM-DD`). |
| `POST` | `/api/analyze/{ticker}`   | On-demand fresh analysis for any ticker. |
| `POST` | `/api/run-now`            | Manually trigger the full pipeline (useful for an admin button). |
| `GET`  | `/api/status`             | Whether today's analysis ran, when, and how many picks were found. |

CORS is enabled for `*` so the Lovable frontend can call directly from the browser.

---

## Screening signals

Each ticker is evaluated against the following heuristics. Hits accumulate into
a 0-100 raw opportunity score; the top `APEX_TOP_N` are forwarded to Claude.

**Bullish:**

- 3x or more above 30-day average volume.
- RSI between 28 and 38 (oversold but recovering).
- Price within 3% of 52-week high.
- Analyst upgrade or price target raise in the last 48 hours (parsed from Polygon news).
- Positive earnings surprise in the last 7 days.
- Insider buying in the last 14 days.
- Stock down 15–40% in the last 30 days with no fundamental driver in the news.

**Bearish:**

- RSI above 72.
- Heavy insider selling in the last 14 days.
- Earnings/revenue miss + guidance cut in the last 7 days.
- Stock extended 25%+ above its 200-day moving average.

The screener emits `direction = "UP"` or `"DOWN"` based on which side dominates;
the analyzer and scorer then handle long vs short framing throughout the report.

---

## APEX report schema

`analyzer.analyze_candidate(...)` returns a dict matching this schema (the
scorer overwrites `upside_percentage`, `probability_percentage`, and
`probability_reasoning` with deterministic computed values):

```json
{
  "ticker": "NVDA",
  "company_name": "NVIDIA Corp",
  "current_price": 142.5,
  "apex_rating": "BUY",
  "upside_percentage": 34.5,
  "downside_percentage": -18.2,
  "probability_percentage": 72,
  "probability_reasoning": "Oversold RSI recovery + fresh analyst upgrade in a bullish macro environment",
  "target_30d": 150.0,
  "target_90d": 168.0,
  "target_12m": 192.0,
  "stop_loss": 128.5,
  "composite_score": 8.4,
  "confidence_level": "HIGH",
  "thesis": "...3 paragraphs...",
  "macro_signal": "BULLISH",
  "technical_score": 8.5,
  "fundamental_score": 9.0,
  "sentiment_score": 8.0,
  "analyst_score": 9.0,
  "historical_score": 7.5,
  "risks": [
    {"name": "China export controls", "description": "...", "probability": "Medium", "impact_percentage": -12.0},
    {"name": "AI capex digestion", "description": "...", "probability": "Low",    "impact_percentage": -8.0},
    {"name": "Multiple compression", "description": "...", "probability": "Medium", "impact_percentage": -15.0}
  ],
  "historical_analog": "Resembles NVDA Q4 2016 ramp...",
  "catalysts": ["Q2 earnings May 21", "Computex keynote June 2"],
  "verdict": "Best-in-class AI compute monopoly in early innings of a multi-year capex super-cycle.",
  "direction": "UP",
  "generated_at": "2026-05-10T11:00:00+00:00"
}
```

---

## Notes & extension points

- **Analyst consensus / fundamentals**: Polygon's free tier doesn't ship a
  consensus / fundamentals feed — `analyzer.py` flags those sections as
  `DATA UNAVAILABLE` and Claude is instructed to lower the corresponding
  sub-scores. Plug in your preferred provider (Benzinga, FMP, Refinitiv,
  Tiingo, etc.) inside `analyzer.fetch_*` helpers when ready.
- **Macro context**: `analyzer.derive_macro_context()` returns a static
  baseline narrative — replace it with a live macro feed (e.g. FRED, Bloomberg)
  to keep the macro section truly current.
- **Universe**: defaults to the bundled S&P 500 + Nasdaq 100 snapshot. Set
  `APEX_UNIVERSE_FILE=/path/to/tickers.txt` to override with a custom list.
