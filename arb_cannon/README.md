# Arb Cannon v2.0

Personal production, **zero-auto-trade**, human-in-the-loop (HITL) merger-arbitrage decision terminal, live SEC EDGAR forensic calculator, and full-denominator event tracker.

Served strictly on **`http://127.0.0.1:8088`** (port `8000` is reserved and left untouched for `apex-terminal`).

## Non-Negotiable Guardrails

- **Zero Auto-Trading (HITL Only):** No brokerage order-submission clients or endpoints exist anywhere in `arb_cannon/`. The terminal computes forensic valuations, verifies Gates 0–5C, surfaces Dec 6 `23/5` adverse-selection warnings, and outputs copyable limit and exit tickets for human execution.
- **Hard `GOOG` / `GOOGL` Compliance Block:** Case-normalized and evasion-resistant rejection of `GOOG` and `GOOGL` enforced across three layers:
  1. Pydantic / `config.validate_ticker_allowed()` (`ComplianceBlockError`)
  2. FastAPI HTTP ingestion (`422 Unprocessable Entity`)
  3. SQLite `CHECK` constraints (`sqlite3.IntegrityError` on direct `INSERT`/`UPDATE`)
- **Strict IRA Capital Sleeve (`$380,000`, `$SGOV` Idle Carry):**
  - `C_max = $190,000` (`50%` of sleeve, `<= 5.0%` Clean NW, `0%` TLH on breaks)
  - Inverted tranches `50% / 30% / 20%` (`$95,000 / $57,000 / $38,000` across `L_1 / L_2 / L_3`)
  - Max `2` simultaneous active deals across distinct GICS sectors and buyers/financing
  - Macro Stress Circuit Breaker: if `VIX > 28.0` or `HY OAS 5d widening > +50 bps`, halves `C_max` to `$95,000`, limits concurrency to `1`, and adds `Delta d_stress = +1.50%` to `d_pin`

## Zero-Paid-API Data Sources & Offline Fallback

All collectors operate 100% via free, unauthenticated public sources with IPv4 pooling, exponential backoff, and automatic SQLite (`collector_cache`) fallback:

- **SEC EDGAR** (`data.sec.gov/submissions/`, `data.sec.gov/api/xbrl/companyfacts/`, `efts.sec.gov/LATEST/search-index`): rate-limited `<= 8 req/sec` with compliant `SEC_USER_AGENT`
- **FRED CSV** (`fred.stlouisfed.org/graph/fredgraph.csv`): `BAMLH0A0HYM2` (HY OAS), `DTB3`, `DFF`
- **`yfinance`**: 20-day `ADDV`, unaffected market cap, Sector ETF ratio (`ETF_now / ETF_unaffected`), `^VIX`, quote spread/depth
- **Wire RSS & Manual Scoop Parser**: PRNewswire, SEC 8-K, GlobeNewswire (with graceful 403/timeout fallback), plus fast paste/JSON scoop ingest

## Architecture & Directory Layout

```text
arb_cannon/
├── pyproject.toml
├── Makefile                       # make venv | init-db | test | seed | serve
├── README.md
├── config/
│   ├── rules.yaml                 # Locked thresholds, formulas, timestamps, coefficients
│   └── seed_control_deals_2026.yaml
├── data/                          # SQLite WAL database (gitignored)
├── src/arb_cannon/
│   ├── __init__.py
│   ├── config.py                  # RulesConfig, AppSettings (port 8088), GOOG/GOOGL validator
│   ├── db.py                      # SQLite WAL engine, 7 tables, CHECK constraints
│   ├── collectors/                # SEC EDGAR, FRED/yfinance, RSS/wire ingest
│   ├── engine/                    # Gates 0–5C, sizing/exits, full-denominator backtest
│   └── web/                       # FastAPI terminal on 127.0.0.1:8088 (Tabs 1–3)
└── tests/
```

## Setup & Operations (`uv` + `Makefile`)

```bash
cd "/Users/ethanking/Desktop/arb cannon dash/arb_cannon"

# 1. Provision isolated Python 3.14 .venv via uv and install editable package
make venv

# 2. Initialize SQLite WAL schema (optional; tests/seed initialize automatically)
make init-db

# 3. Run pytest suite
make test

# 4. Populate SQLite WAL with the 17-ticker Oct–Dec 2026 control universe
make seed

# 5. Serve FastAPI terminal strictly on http://127.0.0.1:8088 (fails fast if busy)
make serve
```

## Environment Variables

- `ARB_CANNON_DB_PATH` — SQLite WAL file path (default: `data/arb_cannon.db`)
- `ARB_CANNON_RULES_PATH` — Path to `rules.yaml` (default: `config/rules.yaml`)
- `SEC_USER_AGENT` — Compliant SEC EDGAR User-Agent (default: `ArbCannonMonitor arb_research@example.com`)
- `HOST` / `ARB_CANNON_HOST` — Bind host (default: `127.0.0.1`)
- `PORT` / `ARB_CANNON_PORT` — Bind port (default: `8088`)

## Dashboard Tabs (`http://127.0.0.1:8088`)

1. **Tab 1 — Live Scoop Sniper & SEC Forensic Calculator:** Paste a headline/URL or select an ingested wire item to reconcile SEC 10-Q/10-K balance-sheet numbers (`N_dil`, `1.5%` convert guard, `ND_strict` float strip, Dual `P_if_EqV` vs. `P_if_EV`), evaluate Gates 0–5C + Dec 6 `23/5` adverse-selection guard, and output exact `L_1 / L_2 / L_3` HITL limit tickets.
2. **Tab 2 — Active Positions, Anti-Waterfall & `T_5`/`T_8` Exit Co-Pilot:** Tracks live fills with `T_5`/`T_8`/`T_2` countdown clocks, `<120s` `L_1 + L_2` velocity breaker pause, automatic SEC EDGAR 8-K Item 1.01 DA polling, and instant Post-8-K 48-hour exit tickets (`Half 1 @ P_8K*(1-d_pin_actual)`, `Half 2 +35 bps`, mandatory `3:50 PM ET` `T_8K+1` walk-down).
3. **Tab 3 — Full-Denominator Audit & Control Universe (Oct–Dec 2026):** Evaluates all 17 audited control deals (`PTC, BMBL, SGRY, BWIN, QGEN, ASH, BILL, INSM, GPN, ZS, KNTK, CART, LIND, RYTM, TSLA, RSSS, TSQ`) with complete denominator accounting, break-even hit rate, and EV vs. `$SGOV`.
