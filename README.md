# AI-Finance — APEX Daily Stock Analyzer

APEX is an LLM-powered investment research assistant. Given a ticker and a
bundle of market signals, it produces a single, opinionated daily investment
thesis in the structured "APEX report" format used by the system prompt in
`master_analyst_prompt.py`.

> ⚠️ This is for informational and research purposes only. Not financial advice.
> Past performance does not guarantee future results. Always do your own research
> and consult a licensed financial advisor before investing.

## Layout

| File | Purpose |
| --- | --- |
| `master_analyst_prompt.py` | Defines `MASTER_ANALYST_SYSTEM_PROMPT` — the APEX persona, framework, output format, and operating rules. |
| `analyzer.py` | `analyze_stock(ticker, data)` wraps the Anthropic Messages API with the APEX system prompt. |
| `run_apex.py` | CLI driver. Reads a JSON signal payload and prints the rendered report. |
| `examples/nvda_sample.json` | Example signal payload showing the expected schema. |
| `requirements.txt` | Python dependencies. |

## Setup

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
export ANTHROPIC_API_KEY="sk-ant-..."
```

## Quickstart

```bash
# Generate a full report
python run_apex.py NVDA --data examples/nvda_sample.json

# Inspect the prompt that would be sent (no API call)
python run_apex.py NVDA --data examples/nvda_sample.json --dry-run
```

## Programmatic usage

```python
from analyzer import analyze_stock

data = {
    "company_name": "NVIDIA Corp",
    "sector": "Semiconductors",
    "price": 142.50,
    "technicals": {"rsi_14": 58, "macd": "bullish crossover"},
    "news": [{"date": "2026-05-08", "headline": "Blackwell ramp accelerating"}],
    "analysts": {"consensus": "Strong Buy", "avg_target": 175, "num_analysts": 58},
    "fundamentals": {"pe_ttm": 38.4, "revenue_growth_yoy": "62%"},
    "macro_context": "Fed in extended pause, soft-landing narrative dominant.",
}

report = analyze_stock("NVDA", data)
print(report)
```

### Signal payload schema

All fields are optional; missing keys are reported as `DATA UNAVAILABLE` in the
prompt and the model will lower the composite score per the operating rules.

| Key | Type | Notes |
| --- | --- | --- |
| `company_name` | str | Surfaced in the report header. |
| `sector` | str | Surfaced in the report header. |
| `price` | number | Current quote. |
| `technicals` | dict | Free-form indicators (RSI, MACD, MAs, volume, S/R levels). |
| `news` | list[dict] | Each item should include `date` and `headline`. |
| `analysts` | dict | Consensus rating, average price target, recent changes. |
| `fundamentals` | dict | Growth, margins, valuation multiples, balance sheet. |
| `macro_context` | str | Short narrative on the current macro regime. |

### Configuration

`AnalyzerConfig` lets you override the model, token budget, and API key
without touching environment variables:

```python
from analyzer import AnalyzerConfig, analyze_stock

cfg = AnalyzerConfig(model="claude-opus-4-20250514", max_tokens=4000, api_key="sk-ant-...")
report = analyze_stock("NVDA", data, config=cfg)
```
