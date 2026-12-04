# Project: Arb Cannon v2.0

## Architecture
Arb Cannon v2.0 is a self-contained, zero-auto-trade, human-in-the-loop (HITL) merger-arbitrage decision terminal, live SEC EDGAR forensic calculator, and denominator-complete event tracker built inside `/Users/ethanking/Desktop/arb cannon dash/arb_cannon/` alongside the existing v1.0 root files (`app.py`, `arb_engine.py`, `start.sh`, `config.json`, `tests/`, etc.), while serving Arb Cannon v2.0 on `127.0.0.1:8088` and leaving `apex-terminal` on `127.0.0.1:8000` untouched.

### Runtime & Environment
- Dedicated virtual environment at `/Users/ethanking/Desktop/arb cannon dash/arb_cannon/.venv` managed via `uv` (`Python 3.14.7`, OpenSSL `3.6.3`) so root v1.0 `.venv` (`Python 3.9.6`) and `sidecar.json` remain undisturbed.
- Dependencies (`pyproject.toml`): `fastapi`, `uvicorn`, `pydantic`, `sqlalchemy`, `httpx`, `requests`, `yfinance`, `pytest`, `pyyaml`.
- Database: SQLite WAL mode at `arb_cannon/data/arb_cannon.db` (overrideable via `ARB_CANNON_DB_PATH` env var).
- Live Server: FastAPI served via Uvicorn on `http://127.0.0.1:8088` (`make serve`).
  - *Port Override Note*: `127.0.0.1:8000` is occupied by `/Users/ethanking/Desktop/apex-terminal/backend` (PID `2086`) and MUST NOT be stopped or touched. Instead, M4 cutover stops Arb Cannon v1.0 on `127.0.0.1:8088` (PIDs `10680`/`11019`) and serves Arb Cannon v2.0 on `127.0.0.1:8088`.

### Data Flow
1. **Ingestion (`collectors/wire_ingest.py`)**: Polls free RSS feeds (PRNewswire, SEC 8-K, GlobeNewswire with graceful 403/timeout fallback) or accepts pasted headlines/URLs/JSON scoops via HTTP API. Hard-rejects `GOOG`/`GOOGL`.
2. **Macro & Market Telemetry (`collectors/macro_market.py`)**: Fetches FRED CSV (`BAMLH0A0HYM2`, `DTB3`, `DFF`) and `yfinance` (20d `ADDV`, unaffected market cap, Sector ETF ratio `ETF_now / ETF_unaffected`, `^VIX`, quote spread/depth) with backoff and SQLite/disk cache fallback.
3. **SEC EDGAR Forensics (`collectors/sec_forensics.py`)**: Rate-limited (`<= 8 req/sec`) unauthenticated client with compliant `User-Agent` querying `data.sec.gov/submissions/`, `data.sec.gov/api/xbrl/companyfacts/`, and `efts.sec.gov/LATEST/search-index` (plus 8-K Item 1.01 DA poller) with SQLite/disk cache fallback. Extracts `N_dil` (with `1.5%` Convertible Make-Whole Guard), `ND_strict` (stripping `RestrictedCash`, `SettlementAssets / MerchantFloat`, `CustomerCustodialFunds`), and Dual EV-vs-EqV flags.
4. **Gate & Math Engine (`engine/gates.py`, `engine/sizing_and_exits.py`)**: Deterministically evaluates Gates 0–5C, Track 2A/2B/2C, Dec 6 `23/5` (`>= 2026-12-06T21:00Z` in `21:00–04:00 ET` with `misread_type == NONE`) `HIGH_HFT_ADVERSE_SELECTION_WARNING`, macro stress circuit breaker (`VIX > 28.0` or `HY OAS 5d chg > +50 bps` -> `$95k` cap, max 1 pos, `+1.50%` `Delta_d_stress`), `P_adj` Types I–IV, `s_arb`, `d_pin`, `P_pin`, `P_break`, closed-form `L_1^final`/`L_2`/`L_3`, spot implied `p*`, velocity breaker (`<120s L1+L2`), `T_5`/`T_8`/`T_2` clocks, and Post-8-K 48h exit ticket.
5. **Full-Denominator Persistence & Backtest (`db.py`, `engine/ledger_backtest.py`)**: Persists every evaluated deal (traded, skipped, failed, take-under) in SQLite WAL (`deals`, `sec_forensics`, `active_positions`, `execution_events`, `macro_snapshots`, `backtest_ledger`) and executes the 17-ticker Oct–Dec 2026 control universe scorecard.
6. **Web Terminal (`web/app.py`, `web/templates/index.html`, `web/static/app.js`)**: Dark-mode institutional UI with Tabs 1, 2, and 3, copyable HITL limit/exit tickets, zero auto-trading.

## Code Layout
```text
arb_cannon/
├── pyproject.toml
├── Makefile                       # make test | seed | serve
├── README.md
├── config/
│   ├── rules.yaml                 # Locked thresholds, formulas, timestamps, coefficients
│   └── seed_control_deals_2026.yaml # Audited Oct–Dec 2026 17-ticker universe
├── data/                          # Runtime SQLite WAL & offline cache (gitignored)
├── src/arb_cannon/
│   ├── __init__.py
│   ├── config.py                  # Settings, YAML loader, hard GOOG/GOOGL validator
│   ├── db.py                      # SQLite WAL engine, 6 tables + cache, CHECK GOOG/GOOGL block
│   ├── collectors/
│   │   ├── __init__.py
│   │   ├── sec_forensics.py       # SEC EDGAR submissions, XBRL, cash-float strip, 8-K Item 1.01 poller
│   │   ├── macro_market.py        # FRED HY OAS/DTB3/DFF + yfinance ADDV/VIX/SectorETF/quote check
│   │   └── wire_ingest.py         # GlobeNewswire/PRNewswire/SEC RSS + paste/JSON scoop parser
│   ├── engine/
│   │   ├── __init__.py
│   │   ├── gates.py               # Gates 0..5C + Track 2A/2B/2C + Dec 6 23/5 HFT adverse-selection detector
│   │   ├── sizing_and_exits.py    # Exact closed-form L1/L2/L3, velocity breaker (<120s), T_5/T_8/T_2, 48h exit ticket
│   │   └── ledger_backtest.py     # Full-denominator backtest & live realized vs counterfactual P&L
│   └── web/
│       ├── __init__.py
│       ├── app.py                 # FastAPI on 127.0.0.1:8088 (HITL only, zero auto-trade)
│       ├── templates/index.html   # Crisp dark-mode institutional M&A command center (Tabs 1–3)
│       └── static/app.js          # Reactive forensic calculator, timers, adverse-selection & denominator tabs
└── tests/
    ├── test_closed_form_pstar_and_ladders.py
    ├── test_ev_eqv_and_sec_float_reconciliation.py
    ├── test_gates_and_dec6_23_5_guards.py
    ├── test_control_universe_backtest.py
    ├── test_compliance_goog_block_and_api.py
    └── e2e/                       # Opaque-box E2E test suite (Tiers 1–4 + Tier 5 adversarial)
```

## Feature Inventory
Every feature extracted from `ORIGINAL_REQUEST.md` (R1–R4, Acceptance Criteria, Follow-up) is assigned to a milestone below:

| # | Feature | Description | Milestone | Source |
|---|---------|-------------|-----------|--------|
| 1 | Package Layout & Build Tooling | `arb_cannon/` layout, `pyproject.toml`, `Makefile` (`test`, `seed`, `serve`), `README.md`, `uv` Python 3.14 `.venv` | M1 | survey_3 #1, #2 |
| 2 | Locked Rules & Config Validator | `config/rules.yaml` + `src/arb_cannon/config.py` with all locked constants and Pydantic validation | M1 | survey_3 #3 |
| 3 | Hard `GOOG`/`GOOGL` Block (Config/Pydantic/DB) | Case-normalized `GOOG`/`GOOGL` rejection in Pydantic models and SQLite `CHECK` constraints (`IntegrityError`) | M1 | survey_3 #6 |
| 4 | SQLite WAL Schema (6 Tables + Cache) | `deals`, `sec_forensics`, `active_positions`, `execution_events`, `macro_snapshots`, `backtest_ledger` + cache storage | M1 | survey_3 #28 |
| 5 | Zero Auto-Trade Architecture (HITL Only) | Strictly no brokerage order-submission clients or endpoints anywhere in `arb_cannon/` | M1, M4 | survey_3 #5 |
| 6 | IRA Capital Sleeve & Concurrency Rules | `$380,000` sleeve (`$SGOV`), `C_max = $190,000`, `50/30/20` (`$95k/$57k/$38k`), max `2` deals across distinct GICS/buyers | M2 | survey_3 #7 |
| 7 | Macro Stress Circuit Breaker | `VIX > 28.0` or `HY OAS 5d widening > +50 bps` halves `C_max` to `$95,000`, max `1` deal, adds `Delta_d_stress = +1.50%` | M2 | survey_3 #8 |
| 8 | Gate 0 — Universe, Liquidity & Session | US NYSE/Nasdaq, `M_0 >= $1.00B`, `ADDV_20d >= $25.0M`, spread `<= 0.60%`, depth `>= $25k` w/in 50bps, ET windows | M2 | survey_3 #12 |
| 9 | Gate 1 — Wire Tiering & Pre-8K Filter | Tier-1 primary sources/SIX Ad Hoc/8-K/13D; hard-reject Betaville, Benzinga, social, signed 8-K, hostile, activist, unanchored | M2 | survey_3 #13 |
| 10 | Gate 2A — Track 2A Fast Convergence | `p_max* = 0.72`, `T_5` (extendable to `T_8` on formal exclusivity PR), near-term phrasing, zero uncommitted LBO debt (`GPN` blocked) | M2 | survey_3 #14 |
| 11 | Gate 2B — Track 2B Strategic Bolt-On | `p_max* = 0.58`, hard `T_8`, 4-condition override (`A-/A3+` strategic, `d_pin<=3%`, width `<=25%`, `P_live <= L_1(V_25)`) (`INSM`) | M2 | survey_3 #15 |
| 12 | Gate 2C — Track 2C Collar / Mispricing | `p_max* = 0.58`, hard `T_2`, Rule 6190 `+20%` collar (`PTC`, `SGRY`) or EV-EqV (`BMBL`) / EUR-USD FX lag (`QGEN`) w/ `>= +10%` spread | M2 | survey_3 #16 |
| 13 | Dec 6 `23/5` HFT Adverse-Selection Guard | `current_time >= 2026-12-06T21:00Z` & `21:00–04:00 ET` & Track 2C & `misread_type == NONE` -> `HIGH_HFT_ADVERSE_SELECTION_WARNING` | M2 | survey_3 #17 |
| 14 | Gate 3 — Consideration & Solvency | 100% cash (biopharma CVR `$0.00`), `(Cash + Revolver + 2.75x Debt Cap) >= 1.25 * Target EV` (blocks `ZS`, `CRWD`, `TRGP`) | M2 | survey_3 #18 |
| 15 | Gate 4 — Antitrust, CFIUS & Duration Tiers | Reject `#1 vs #2` / `>30%` / FTC-DOJ (`CART`, `KNTK`) / CFIUS; Duration Tiers A (`0.25 yr`), B (`0.45 yr`), C (`0.85 yr`, `ASH`), `1_buyer_vote` | M2 | survey_3 #19 |
| 16 | Gate 5A Math — `N_dil`, 1.5% Guard, `ND_strict`, Dual Matrix | Exact `N_dil` (TSM + 1.5% convert guard), `ND_strict` (`0.79*L_env/lit`, float strip), Dual `P_if_EqV` vs `P_if_EV` (`ACCOUNTING_MISREAD_OPPORTUNITY`) | M2 | survey_3 #20, #21, #22 |
| 17 | Gate 5B & 5C — `P_adj`, `s_arb`, `d_pin`, `L1/L2/L3`, `p*` | Exact `P_adj` Types I–IV, `s_arb`, `y_div_perm`, `d_pin >= 1.25%`, `P_pin`, `P_break`, closed-form `L_1^final`, `L_2`, `L_3`, spot `p*` | M2 | survey_3 #23, #24, #25 |
| 18 | Order Lifecycle — Velocity Breaker, Clocks & 48h Exit | `<120s` `L1+L2` rapid-fill pause, `T_5`/`T_8`/`T_2` clocks, Post-8-K 48h Exit Ticket (Half 1, Half 2 `+35 bps`, `3:50 PM ET T_8K+1` walk-down) | M2 | survey_3 #26, #27 |
| 19 | Pytest Suites: Math & Gate Guards | `tests/test_closed_form_pstar_and_ladders.py` & `tests/test_gates_and_dec6_23_5_guards.py` | M2 | survey_3 #31 |
| 20 | SEC EDGAR Collector & 8-K Item 1.01 Poller | Unauth SEC EDGAR (`<= 8 req/sec`, `User-Agent`, backoff, SQLite cache), XBRL float strip + make-whole + 8-K Item 1.01 poller | M3 | survey_3 #9, #27 |
| 21 | FRED & `yfinance` Macro/Market Collector | FRED CSV (`BAMLH0A0HYM2`, `DTB3`, `DFF`) + `yfinance` (`ADDV`, `MCap`, Sector ETF ratio, `^VIX`, spread/depth) + offline cache fallback | M3 | survey_3 #10 |
| 22 | Wire RSS & Paste/JSON Scoop Ingestor | GlobeNewswire (graceful 403), PRNewswire, SEC 8-K RSS + paste/JSON scoop parser (`ScoopEvent`) | M3 | survey_3 #11 |
| 23 | 17-Ticker Control Universe Seed (`seed_control_deals_2026.yaml`) | All 17 Oct–Dec 2026 tickers (`PTC, BMBL, SGRY, BWIN, QGEN, ASH, BILL, INSM, GPN, ZS, KNTK, CART, LIND, RYTM, TSLA, RSSS, TSQ`) + `make seed` | M3 | survey_3 #4 |
| 24 | Full-Denominator Backtest Engine (`ledger_backtest.py`) | Evaluates all 17 control deals + live deals, persists every outcome to `backtest_ledger`, computes OOS hit rate, break-even hit rate, EV vs `$SGOV` | M3 | survey_3 #29 |
| 25 | Pytest Suites: SEC Forensics & 17-Deal Backtest | `tests/test_ev_eqv_and_sec_float_reconciliation.py` & `tests/test_control_universe_backtest.py` | M3 | survey_3 #31 |
| 26 | FastAPI Backend & HTTP `GOOG`/`GOOGL` Block | `src/arb_cannon/web/app.py` serving all JSON/HTML endpoints, HTTP `GOOG`/`GOOGL` rejection, zero auto-trading | M4 | survey_3 #6, #30 |
| 27 | Dark-Mode Institutional UI (Tabs 1, 2, 3) | `index.html` & `app.js`: Tab 1 (Scoop Sniper & SEC Calculator), Tab 2 (Active Positions, Velocity Breaker, Clocks, 8-K Poller & 48h Exit), Tab 3 (17-Deal Denominator Audit) | M4 | survey_3 #30 |
| 28 | Pytest Compliance & API Suite + Port `8088` Cutover | `tests/test_compliance_goog_block_and_api.py` + `make serve` live on `127.0.0.1:8088` + HTTP 200 smoke test | M4 | survey_3 #30, #31 |
| 29 | E2E Test Infrastructure & Tier 1–4 Opaque-Box Suite | `TEST_INFRA.md`, opaque-box Tier 1–4 tests derived from `ORIGINAL_REQUEST.md`, `TEST_READY.md` | E2E_TRACK | Dual Track |
| 30 | Final E2E Verification & Tier 5 Adversarial Hardening | Pass 100% E2E Tiers 1–4 (Phase 1) + white-box Challenger adversarial coverage hardening (Phase 2) | M5 | Final Milestone |

## Milestones

| # | Name | Scope | Dependencies | Status |
|---|------|-------|-------------|--------|
| M1 | `core_config_db` | `pyproject.toml`, `Makefile`, `README.md`, `uv` Python 3.14 `.venv`, `config/rules.yaml`, `config.py`, `db.py` (6 WAL tables + cache + `GOOG`/`GOOGL` Pydantic & SQLite `CHECK`) | none | DONE (`98 passed`, atomic `cache_set`, `CHECK` + `WAL` verified) |
| M2 | `engine_math_gates` | `engine/gates.py`, `engine/sizing_and_exits.py`, `tests/test_closed_form_pstar_and_ladders.py`, `tests/test_gates_and_dec6_23_5_guards.py` | M1 | DONE (`149 passed`, 3,000+ randomized trials & 17 control archetypes verified, Auditor CLEAN) |
| M3 | `collectors_seed_backtest` | `collectors/sec_forensics.py`, `collectors/macro_market.py`, `collectors/wire_ingest.py`, `config/seed_control_deals_2026.yaml`, `make seed`, `engine/ledger_backtest.py`, `tests/test_ev_eqv_and_sec_float_reconciliation.py`, `tests/test_control_universe_backtest.py` | M1, M2 | DONE (`166 passed`, idempotent `make seed` `17/9/17/1`, 20T rate-limiter & NaN/regex/XBRL stress verified, Auditor CLEAN) |
| M4 | `web_terminal_cutover` | `web/app.py`, `web/templates/index.html`, `web/static/app.js` (Tabs 1–3, adverse-selection confirmation, HITL limit/exit tickets), `tests/test_compliance_goog_block_and_api.py`, live `127.0.0.1:8088` cutover (leaving `:8000` untouched) | M1, M2, M3 | DONE (`198` unit/API + `345` E2E PASS; `:8088` PID `23665` live, `:8000` PID `2086` untouched, Auditor CLEAN) |
| E2E_TRACK | `e2e_testing_track` | `TEST_INFRA.md`, opaque-box E2E test suite (`tests/e2e/`) Tiers 1–4, `TEST_READY.md` | none (parallel) | DONE (`345/345` passed offline with `ARB_E2E_REQUIRE_ALL=1`; `TEST_READY.md` published) |
| M5 | `final_e2e_hardening` | Phase 1: pass 100% E2E Tiers 1–4; Phase 2: Tier 5 white-box adversarial coverage hardening (`Challenger -> Worker -> Reviewer`); final `.gitignore` check (`.venv`, caches, SQLite WAL/SHM, `.agents/`) + git commit & push to GitHub remote | M4, E2E_TRACK (`TEST_READY.md`) | DONE (`574/574` passed: `229` unit+Tier 5 + `345` E2E; Both Confirming Challengers NO REMAINING GAPS; Auditor CLEAN; ready for `main` commit & push) |

## Interface Contracts

### 1. `config.py` ↔ All Modules
- `RulesConfig` (frozen/validated Pydantic v2 model loaded from `config/rules.yaml`):
  - Sleeve: `ira_sleeve_usd = 380_000.0`, `c_max_normal_usd = 190_000.0`, `c_max_stress_usd = 95_000.0`, `tranche_weights = (0.50, 0.30, 0.20)`, `max_concurrent_normal = 2`, `max_concurrent_stress = 1`
  - Macro Stress: `vix_stress_threshold = 28.0`, `hy_oas_5d_widening_bps_threshold = 50.0`, `delta_d_stress = 0.0150`
  - Dec 6 23/5: `dec6_sip_cutoff_utc = "2026-12-06T21:00:00Z"`
  - Tracks: `p_max_2a = 0.72`, `p_max_2b = 0.58`, `p_max_2c = 0.58`, `clocks_td = {"2A": 5, "2A_EXTENDED": 8, "2B": 8, "2C": 2}`
  - Gates: `min_mcap_usd = 1_000_000_000.0`, `min_addv_usd = 25_000_000.0`, `max_spread_pct = 0.0060`, `min_depth_usd = 25_000.0`, `solvency_ratio = 1.25`, `max_pf_net_debt_ebitda = 2.75`, `track_2c_min_net_spread = 0.10`, `velocity_breaker_seconds = 120`
  - Duration tiers: `{"A": 0.25, "B": 0.45, "C": 0.85}`
- `validate_ticker_allowed(ticker: str) -> str`:
  - Normalizes `ticker.strip().upper()`, raises `ComplianceBlockError(ValueError)` if `ticker in {"GOOG", "GOOGL"}` or empty. Used as Pydantic `field_validator` on every request/deal/position/forensic model.

### 2. `db.py` ↔ `engine/` & `collectors/` & `web/`
- SQLite WAL connection (`PRAGMA journal_mode=WAL; PRAGMA foreign_keys=ON; PRAGMA busy_timeout=5000;`).
- Tables (with `CHECK (UPPER(TRIM(ticker)) NOT IN ('GOOG', 'GOOGL'))` on every ticker-bearing table):
  1. `deals` (`deal_id PK`, `ticker`, `target_name`, `acquirer_name`, `gics_sector`, `source_outlet`, `source_tier`, `headline`, `scoop_timestamp_utc`, `eval_timestamp_utc`, `track`, `gate_status`, `rejection_code`, `rejection_reason`, `outcome_status`, `misread_type`, `adverse_selection_warning`, `p_unaffected`, `p_live`, `p_adj`, `p_pin`, `p_break`, `d_pin`, `l1_final`, `l2_final`, `l3_final`, `p_star_spot`, `p_star_l1`, `c_max_usd`, `payload_json`, `created_at`)
  2. `sec_forensics` (`id PK`, `deal_id FK`, `ticker`, `cik`, `filing_form`, `filing_date`, `n_basic`, `n_rsu_psu`, `n_options_tsm`, `n_converts`, `n_makewhole_buf`, `n_dil`, `makewhole_guard_applied`, `d_par`, `pref_coc`, `nci_redeemable`, `l_env_lit`, `c_unrestricted_corp`, `c_restricted`, `c_settlement_float`, `c_custodial_funds`, `nd_strict`, `p_if_eqv`, `p_if_ev`, `misread_flag`, `raw_json`, `fetched_at`)
  3. `active_positions` (`position_id PK`, `deal_id FK`, `ticker`, `gics_sector`, `acquirer_name`, `track`, `c_max_usd`, `l1_price`, `l2_price`, `l3_price`, `l1_shares`, `l2_shares`, `l3_shares`, `l1_filled_at`, `l2_filled_at`, `l3_filled_at`, `velocity_breaker_paused`, `clock_days`, `clock_started_at`, `exclusivity_extended`, `clock_expires_at`, `da_8k_detected_at`, `p_8k`, `d_pin_actual`, `exit_half1_price`, `exit_half2_price`, `exit_walkdown_at`, `status`, `created_at`)
  4. `execution_events` (`event_id PK`, `position_id FK`, `deal_id FK`, `ticker`, `event_type`, `tranche`, `price`, `shares`, `notes`, `event_timestamp_utc`)
  5. `macro_snapshots` (`snapshot_id PK`, `vix`, `hy_oas_pct`, `hy_oas_5d_chg_bps`, `dtb3_pct`, `dff_pct`, `stress_active`, `c_max_usd`, `delta_d_stress`, `source`, `fetched_at`)
  6. `backtest_ledger` (`ledger_id PK`, `run_id`, `deal_id FK`, `ticker`, `control_group`, `track`, `gate_status`, `rejection_reason`, `fill_status`, `l1_final`, `d_pin`, `p_star_l1`, `realized_pnl_usd`, `expected_ev_usd`, `sgov_benchmark_usd`, `notes`, `recorded_at`)
  7. `collector_cache` (`cache_key PK`, `source`, `payload_json`, `fetched_at`, `expires_at`) for offline/rate-limited SEC/FRED/yfinance/RSS fallback.

### 3. `engine/gates.py` & `engine/sizing_and_exits.py` Contracts
- **Exact `s_arb` scaling note**: `HY_OAS_pct` in decimal (e.g. `0.040` for `4.0%`), `VIX` in index points (e.g. `25.0`): `s_arb = 0.0100 + 0.15 * max(0.0, HY_OAS_pct - 0.0300) + 0.0005 * max(0.0, VIX - 20.0)` (`0.05%` per VIX point above `20.0`).
- **Exact `d_pin`**: `max(0.0125, (r_f + s_arb - y_div_perm) * T_exp + 0.0050 + 0.0050 * i_buyer_vote + delta_d_stress)`.
- **Exact `P_adj`**:
  - Type I: `P_raw * (1.0 - 0.0050)`
  - Type II: `(EqV / N_dil) * (1.0 - 0.0150)`
  - Type III: `((EV - ND_strict) / N_dil) * (1.0 - 0.0150 - 0.0350 * (EV / (EV - ND_strict)))` (guarding `EV - ND_strict <= 0` -> take-under/reject)
  - Type IV: `V_25 = 0.75 * V_low + 0.25 * V_high`; if EV-quoted with `ND_strict > 0`: `((V_25 - ND_strict) / N_dil) * (1.0 - 0.0150 - 0.0350 * (V_25 / (V_25 - ND_strict)))`; if EqV/per-share quoted: `(V_25_per_share) * (1.0 - 0.0150)` (with leverage-scaled rounding haircut if `ND_strict > 0`, documented in `rules.yaml`).
- **Exact Closed-Form `L_1^final`, `L_2`, `L_3`, `p*`**:
  - `r_f_5d = r_f * (7.0 / 365.0)`
  - `L_1_final = min(0.9475 * P_pin, (p_max_star * P_pin + (1.0 - p_max_star) * P_break) / (1.0 + r_f_5d))`
  - `L_2 = L_1_final * (0.9350 / 0.9475)`
  - `L_3 = L_1_final * (0.9200 / 0.9475)`
  - `p_star(price) = (price * (1.0 + r_f_5d) - P_break) / (P_pin - P_break)`
- **Post-8-K 48h Exit Ticket**:
  - `half_1_price = P_8K * (1.0 - d_pin_actual)`
  - `half_2_price = min(P_8K, P_8K * (1.0 - d_pin_actual + 0.0035))` (`+35 bps` spread tightening toward `P_8K`)
  - `mandatory_walkdown_et = "15:50 ET on T_8K + 1"`
- **Dec 6 `23/5` Guard**:
  - `HIGH_HFT_ADVERSE_SELECTION_WARNING` triggers iff `eval_time_utc >= 2026-12-06T21:00:00Z` AND ET session in `21:00–04:00` AND `track == "TRACK_2C"` AND `misread_type == "NONE"`.

### 4. `web/app.py` HTTP Endpoints (`127.0.0.1:8088`)
- `GET /` — Dark-mode institutional M&A command center HTML (`templates/index.html`, HTTP 200) with Tabs 1–3
- `GET /api/health` — Service & macro stress status (`zero_auto_trade: true`)
- `GET /api/macro` — Current FRED + VIX macro snapshot & stress breaker state
- `GET /api/wire` — Ingested wire RSS / scoop items
- `POST /api/scoops/evaluate` — Ingest headline/URL/JSON scoop (rejects `GOOG`/`GOOGL` HTTP 422), fetch/reconcile SEC forensics + market telemetry, run Gates 0–5C, persist to SQLite WAL, return full audit breakdown + HITL limit ticket
- `POST /api/forensics/calculate` — Live SEC 10-Q/10-K forensic balance sheet & Dual EV-vs-EqV calculator (rejects `GOOG`/`GOOGL` HTTP 422)
- `GET /api/deals` — Full-denominator list of all persisted evaluated deals
- `GET /api/positions` & `POST /api/positions/open` & `POST /api/positions/{id}/fill` & `POST /api/positions/{id}/poll-8k` & `POST /api/positions/{id}/exclusivity` — Active positions, `T_5`/`T_8`/`T_2` clocks, `<120s` velocity breaker, 8-K Item 1.01 DA check, Post-8-K 48h exit ticket (zero auto-trade: logs manual user fills & generates tickets only)
- `GET /api/backtest/control-universe` & `POST /api/backtest/run` — Runs/returns `ledger_backtest.py` 17-ticker Oct–Dec 2026 full-denominator scorecard + break-even hit rate + EV vs `$SGOV`
- **Strictly NO endpoints** for submitting orders to any broker.
