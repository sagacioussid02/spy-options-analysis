# Decision Engine

A local, modular Python engine that scores whether to buy **shares** of one ticker (`TICKER`, default `SPY`). It does not trade options. The engine never places orders itself: `cma_lab/` reads its decision and acts on it through the committee and risk gate.

## What it does

The engine runs these stages in order:

1. **Market Snapshot**: tracks top SPY contributors (NVDA, AAPL, MSFT, etc.)
2. **News Sentiment**: keyword-based sentiment on recent headlines
3. **Momentum** (critical gate): EMA, RSI and VWAP on real price history. If it fails, the run stops with no decision.
4. **Event-Driven** and **Price Analysis**: event weighting (index only), support/resistance, entry prices, position sizing
5. **Volatility Filter**: score penalty when VIX is above `VIX_HIGH_THRESHOLD`
6. **Final Decision**: blends the components into one score and decision

Each stage writes to the shared `MarketContext` and to a JSON report in `reports/`.

## Run

```bash
cd spy_decision_engine
TICKER=AAPL python3 main.py
```

## Output

- `snapshot.json`: market alignment and top stock movements
- `sentiment.json`: news sentiment
- `momentum.json`: EMA, RSI, VWAP
- `price_analysis.json`: levels, entries, sizing
- `volatility.json`: VIX and the volatility penalty
- `final_decision.json`: score, decision and reasoning, stamped with `ticker` and `generated_at`

`final_decision.json` is one file shared by every ticker in the basket. `cma_lab/trade_intent.load_decision` refuses a decision for a different ticker or one older than 6 hours, so a stale file is never read as a fresh signal.

## Scores

The blend lives in `utils/scoring.py`. Scores map to:

- **75+**: BUY SMALL (high confidence)
- **60–74**: BUY MICRO (medium confidence)
- **40–59**: HOLD / PASS
- **25–39**: AVOID
- **<25**: DO NOT TRADE

## Data sources

- **yfinance** (free, no key): prices, price history, VIX
- **Finnhub / NewsAPI** (free tiers, optional keys): headlines

**No mock data.** If prices, history or VIX can't be fetched, the engine raises `MarketDataUnavailable` and that ticker's run fails. With no news available, sentiment stays neutral; headlines are never invented.

## Layout

```
spy_decision_engine/
├── main.py                  # Orchestrator
├── config.py                # Thresholds
├── context/market_context.py
├── engines/                 # One file per stage
├── utils/
│   ├── data_fetcher.py      # yfinance / news fetchers (no mock fallbacks)
│   ├── scoring.py           # Score blend and decision mapping
│   └── dashboard_updater.py # HTML dashboard
└── reports/                 # JSON outputs
```

## Adding a stage

1. Create `engines/your_engine.py` with a `run(context)` method.
2. Write results to `context` and a JSON report.
3. Call it from `main.py`.
