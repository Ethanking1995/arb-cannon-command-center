# Arb Cannon v2.0 — Opaque-Box E2E Test Infrastructure (`TEST_INFRA.md`)

## Test Philosophy

- **Opaque-Box, Requirement-Driven:** Every test in `arb_cannon/tests/e2e/` is derived strictly from `ORIGINAL_REQUEST.md` (R1–R4, Acceptance Criteria, Follow-ups) and `PROJECT.md` (Feature Inventory `#1–#28` and Interface Contracts §1–§4), alongside `arb_cannon/config/rules.yaml` and `arb_cannon/config/seed_control_deals_2026.yaml` as declarative reference data.
- **Zero Internal Engine/Collector Coupling:** `tests/e2e/` MUST NOT import from `arb_cannon.engine.*` or `arb_cannon.collectors.*`. All verification operates strictly across black-box external boundaries:
  1. **HTTP / UI Boundary (`FastAPI TestClient`):** Exercises `arb_cannon.web.app:app` endpoints (`GET /`, `/static/app.js`, `/openapi.json`, `/api/health`, `/api/macro`, `/api/wire`, `/api/deals`, `/api/positions`, `/api/backtest/control-universe`, and `POST` routes `/api/macro/refresh`, `/api/wire/poll`, `/api/forensics/calculate`, `/api/scoops/evaluate`, `/api/positions/open`, `/api/positions/{id}/fill`, `/api/positions/{id}/poll-8k`, `/api/positions/{id}/exclusivity`, `/api/positions/{id}/close`, `/api/backtest/run`).
  2. **CLI & `Makefile` Subprocess Boundary:** Executes `make help`, `make init-db`, `make seed`, `make check-port`, `python -m arb_cannon.db`, and `python -m arb_cannon.engine.ledger_backtest --seed --json` in isolated subprocess environments (never invoking recursive `make test` inside pytest).
  3. **SQLite WAL Persistence Boundary (`sqlite3`):** Inspects `PRAGMA journal_mode`, `PRAGMA foreign_keys`, table schemas, row state across all 7 tables (`deals`, `sec_forensics`, `active_positions`, `execution_events`, `macro_snapshots`, `backtest_ledger`, `collector_cache`), `ON DELETE CASCADE`, and SQL-level `CHECK` constraints (`sqlite3.IntegrityError` on `GOOG`/`GOOGL` evasion vectors).
  4. **Static Package & Config Boundary:** Validates `config/rules.yaml`, `config/seed_control_deals_2026.yaml`, `pyproject.toml`, `Makefile`, `README.md`, and scans `src/arb_cannon/` AST/text for absence of live brokerage order-submission clients or endpoints.
- **Zero Flakiness & Offline Determinism:**
  - Every test receives an isolated `tmp_path / "e2e_arb_cannon.db"` via `ARB_CANNON_DB_PATH` plus `dispose_engines()` cleanup, guaranteeing `arb_cannon/data/arb_cannon.db` is never touched.
  - Outbound network calls are intercepted strictly at the HTTP / library transport boundary (`httpx.Client.send`, `httpx.AsyncClient.send`, `requests.Session.send`, `urllib.request.urlopen`, `yfinance.Ticker`) — while passing ASGI `testserver` requests through cleanly to FastAPI `TestClient`.
  - Live `127.0.0.1:8000` (`apex-terminal`) is never contacted or disturbed.

---

## Feature Inventory (`N = 28` Functional Features)

| ID | `PROJECT.md` # | Feature Name | Black-Box Entry Point(s) | Equivalence Classes | Key Boundary Dimensions | Tiers |
|----|----------------|--------------|--------------------------|---------------------|-------------------------|-------|
| `F01` | #1 | Package Layout & Build Tooling (`Makefile` / `uv`) | `Makefile`, `pyproject.toml`, `make help`, `make init-db`, `make check-port`, `python -m arb_cannon.db` | Valid target execution, custom `ARB_CANNON_DB_PATH`, busy-port fail-fast, free-port pass, CLI exit codes | Port `8088` free vs occupied; nested parent dir creation; empty/custom `DB_PATH` | T1, T2, T4 |
| `F02` | #2 | Locked Rules & Config Validation | `config/rules.yaml`, `GET /api/health`, `POST /api/scoops/evaluate` | Valid `rules.yaml` constants reflected in API responses; invalid/missing request fields return `422` | `ira_sleeve_usd=380000`, `c_max=190000`, `weights=(0.5,0.3,0.2)`, `p_max*=0.72/0.58/0.58`, `1e-6` precision | T1, T2 |
| `F03` | #3 | Hard `GOOG`/`GOOGL` Block (Pydantic + SQLite `CHECK`) | `POST /api/scoops/evaluate`, `POST /api/forensics/calculate`, `POST /api/positions/open`, `sqlite3` `INSERT`/`UPDATE` | `GOOG`, `GOOGL`, mixed case, whitespace/Unicode evasion, direct SQL insert/update | Empty ticker, null byte, `NASDAQ:GOOG`, `\u200bGOOGL`, `GOOG` vs valid `GOO`/`GOG` | T1, T2, T3, T4 |
| `F04` | #4 | SQLite WAL Schema (7 Tables + Cache) | `python -m arb_cannon.db`, `sqlite3` `PRAGMA`, `collector_cache` | WAL mode enabled, foreign keys ON, all 7 tables created, idempotent re-init, `ON DELETE CASCADE` | `:memory:`, empty DB path, populated DB re-init, `busy_timeout=5000`, null/orphan FK constraints | T1, T2, T4 |
| `F05` | #5 | Zero Auto-Trade Architecture (HITL Only) | `GET /openapi.json`, `GET /api/health`, `GET /`, `src/` AST scan | `zero_auto_trade == true`, copyable HITL limit/exit tickets, zero broker routes, zero broker SDK imports | All OpenAPI paths/methods; `extra="forbid"` request schemas; invalid tranche `L4` (`422`) | T1, T2, T3, T4 |
| `F06` | #6 | IRA Capital Sleeve & Concurrency Rules | `POST /api/scoops/evaluate`, `POST /api/positions/open`, `GET /api/positions` | Normal `$190k` (`$95k/$57k/$38k`), 2 distinct-sector+buyer deals (`$380k`), same GICS blocked, same buyer/financing blocked, 3rd deal blocked | `2` open deals vs `3rd`; closing 1 frees slot; normalized `gics_sector` & `financing_group` collision | T1, T2, T3, T4 |
| `F07` | #7 | Macro Stress Circuit Breaker | `GET /api/macro`, `POST /api/macro/refresh`, `POST /api/scoops/evaluate`, `POST /api/positions/open` | Normal (`VIX<=28`, `HY<=+50bps`), VIX-triggered stress, HY-OAS-triggered stress, dual trigger (no double-halving), recovery to normal | `VIX=28.0` vs `28.01`; `HY_5d=+50.0` vs `+50.01` bps; `$95k` (`$47.5k/$28.5k/$19k`), max `1` pos, `+1.50%` `d_pin` | T1, T2, T3, T4 |
| `F08` | #8 | Gate 0 — Universe, Liquidity & Session | `POST /api/scoops/evaluate` | Valid US NYSE/Nasdaq; rejected OTC/SPAC/VIE/UK/ASX/Euronext; microcap/illiquid; wide spread/thin depth; ET session windows | `MCap=$1.00B` vs `$999.99M`; `ADDV=$25.0M` vs `$24.99M`; `spread=0.60%` vs `0.601%`; `depth=$25k` vs `$24,999`; `06:59:59`/`07:00:00`/`19:59:59`/`20:00:00` ET | T1, T2, T3 |
| `F09` | #9 | Gate 1 — Wire Tiering & Pre-8K Filter | `POST /api/scoops/evaluate` | Tier-1 outlets (`WSJ`, `BLOOMBERG`, `REUTERS`, `FT`, `CNBC`, `SIX_AD_HOC`, `SEC_13D`); blocked (`BETAVILLE`, `BENZINGA`, `SOCIAL`, `OPTIONS_FLOW`, `PLAINTIFF_PR`); signed `8-K`; hostile; activist; unanchored | `confirms_two_way_talks=false` vs `true`; `is_signed_8k=true`; case-insensitive outlet; empty headline | T1, T2, T3, T4 |
| `F10` | #10 | Gate 2A — Track 2A Fast Convergence | `POST /api/scoops/evaluate` | Near-term phrasing (`advanced talks`, `nearing a deal`, `finalizing terms`, `within days`, `as soon as tomorrow/monday/this week`), committed financing (`p_max*=0.72`, `T_5`); uncommitted/complex LBO debt rejected (`GPN`) | Case-insensitive phrasing; `p_max*=0.72`; uncommitted phrasing override rejection | T1, T2, T3 |
| `F11` | #11 | Gate 2B — Track 2B Strategic Bolt-On | `POST /api/scoops/evaluate` | 4-part override (`A-/A3+` single strategic, `d_pin<=3.00%`, `T_exp<=0.45`, `1_buyer_vote=0`, range width `<=25.0%`, `P_live <= L_1(V_25)` at `p_max*=0.58`, `T_8`); failure on any condition | `A-` vs `BBB+`; `A3` vs `Baa1`; `d_pin=3.00%` vs `3.01%`; `T_exp=0.45` vs `0.85`; width `25.0%` vs `25.01%`; `P_live == L_1` vs `L_1 + 0.01`; `buyer_vote=1` | T1, T2, T3, T4 |
| `F12` | #12 | Gate 2C — Track 2C Collar / Mispricing | `POST /api/scoops/evaluate` | `+20%` Rule 6190 collar (`PTC`, `SGRY`), `EV_VS_EQV` (`BMBL`), `FX_LAG` (`QGEN`), `20:00-21:00 ET` pre-SIP vs `21:00-04:00 ET` SIP, net spread `>= +10.0%` (`p_max*=0.58`, `T_2`) | Net spread `10.0%` vs `9.99%`; collar chase `20.00%` vs `20.01%`; `unattended_resting_bid=true` rejected; `active_human_monitoring=false` rejected | T1, T2, T3, T4 |
| `F13` | #13 | Dec 6 `23/5` HFT Adverse-Selection Guard | `POST /api/scoops/evaluate`, `POST /api/positions/open` | `HIGH_HFT_ADVERSE_SELECTION_WARNING` when `>=2026-12-06T21:00Z`, `21:00-04:00 ET`, `TRACK_2C`, `misread_type==NONE`; exempt for `EV_VS_EQV`/`FX_LAG`; requires HITL confirmation | `2026-12-06T20:59:59Z`, `21:00:00Z` (16:00 EST), `2026-12-07T01:59:59Z` (20:59:59 EST), `02:00:00Z` (21:00 EST), `08:59:59Z` (03:59:59 EST), `09:00:00Z` (04:00 EST) | T1, T2, T3, T4 |
| `F14` | #14 | Gate 3 — Consideration & Solvency | `POST /api/scoops/evaluate` | `ALL_CASH`; biopharma approved CVR (`$0.00` in `P_adj`); `STOCK`/mixed rejected (`ZS`); non-biopharma CVR rejected; `(Cash+Rev+DebtCap) >= 1.25 * Target EV` & `PF ND/EBITDA <= 2.75x` | Solvency `1.2500` vs `1.2499`; PF leverage `2.75x` vs `2.76x`; CVR `$0.00` valuation; `Target_EV <= 0` rejected | T1, T2, T3 |
| `F15` | #15 | Gate 4 — Antitrust, CFIUS & Duration Tiers | `POST /api/scoops/evaluate` | Clean horizontal `<=30%`; Tiers A (`0.25`), B (`0.45`), C (`0.85`, `ASH`); `#1 vs #2` / `>30%` / FTC-DOJ rejected (`CART`); CFIUS rejected; `buyer_vote=1` penalty | Horizontal share `30.0%` vs `30.01%`; `duration_tier` A/B/C/invalid `"D"`; `buyer_vote` 0 vs 1 | T1, T2, T3 |
| `F16` | #16 | Gate 5A Forensics (`N_dil`, 1.5% Guard, `ND_strict`, Dual Matrix) | `POST /api/forensics/calculate`, `POST /api/scoops/evaluate` | `N_dil` w/ TSM options; `1.5%` convert make-whole guard (`BWIN`); `ND_strict` (`0.79*L_env/lit`, float strip `GPN`); Dual `P_if_EqV` vs `P_if_EV` (`BMBL`, `ASH` `ACCOUNTING_MISREAD_OPPORTUNITY`) | Convert debt `5.00%` vs `5.01%` of MCap; grid parsed vs unparsed; ITM/ATM/OTM option TSM; `P_if_EV < P_unaffected`; `c_settlement_float` excluded | T1, T2, T3, T4 |
| `F17` | #17 | Gate 5B & 5C Math (`P_adj`, `s_arb`, `d_pin`, `L1/L2/L3`, `p*`) | `POST /api/scoops/evaluate`, `POST /api/forensics/calculate` | `P_adj` Types I–IV; `s_arb`; `y_div_perm=0.25*y_div`; `d_pin >= 1.25%`; `P_pin`; `P_break`; closed-form `L1/L2/L3`; spot `p*`; `L1 < P_session_low` -> `SKIPPED_MARKET_LOW` (`ASH`) | `d_pin` floor `1.25%`; `s_arb` thresholds (`HY=3.0%`, `VIX=20.0`); `EV - ND_strict <= 0` guard; `0.9475*P_pin` cap crossover; `L1 == P_session_low` vs `-0.01` | T1, T2, T3, T4 |
| `F18` | #18 | Order Lifecycle — Velocity Breaker, Clocks & 48h Exit | `POST /api/positions/open`, `/fill`, `/exclusivity`, `/poll-8k`, `/close`, `GET /api/positions` | `T_5`/`T_8`/`T_2` clock init; `2A` `+3d` exclusivity -> `T_8`; normal L1->L2 `>=120s` (L3 active); `<120s` breaker pauses L3; Post-8-K 48h Exit Ticket (Half 1, Half 2 `+35 bps`, `15:50 ET T_8K+1`) | Fill delta `119.9s` vs `120.0s`; `L2` before `L1` (`422`); non-2A exclusivity (`409`/`422`); `d_pin_actual=0.0020` clamping `half_2 <= P_8K` | T1, T2, T3, T4 |
| `F19` | #19 | Pytest Suites — Math & Gate Guards Regression | `tests/test_*.py`, `pytest --collect-only`, `config/rules.yaml` | Existing M1–M3 regression suites present and discoverable alongside `tests/e2e/` with zero DB contamination | Zero import errors; `ARB_CANNON_DB_PATH` isolation leaves `data/arb_cannon.db` untouched | T1, T2, T4 |
| `F20` | #20 | SEC EDGAR Collector & 8-K Item 1.01 Poller | `POST /api/forensics/calculate`, `POST /api/positions/{id}/poll-8k`, `collector_cache` | Transport-mocked SEC submissions/companyfacts/EFTS; `User-Agent` compliance; `<= 8 req/sec` throttle; 8-K Item 1.01 DA detection; offline `collector_cache` fallback | HTTP `429`/`503`/timeout fallback to `collector_cache`; missing CIK `404`/`422`/`503`; DA found vs empty EFTS | T1, T2, T3, T4 |
| `F21` | #21 | FRED & `yfinance` Macro/Market Collector | `GET /api/macro`, `POST /api/macro/refresh`, `POST /api/scoops/evaluate`, `macro_snapshots` | Transport-mocked FRED CSV (`BAMLH0A0HYM2`, `DTB3`, `DFF`) + `yfinance` (`ADDV`, `MCap`, Sector ETF, `^VIX`); `.`/`NaN` skipping; offline cache fallback | Trailing `.` / `NaN` rows; HTTP `500`/timeout fallback to `collector_cache` / `macro_snapshots`; short `<6` row history | T1, T2, T3, T4 |
| `F22` | #22 | Wire RSS & Paste/JSON Scoop Ingestor | `GET /api/wire`, `POST /api/wire/poll`, `POST /api/scoops/evaluate` | PRNewswire/SEC 8-K/GlobeNewswire RSS ingestion; GlobeNewswire `403` graceful degradation; raw headline paste parser; structured JSON scoop | `403` partial outage; malformed XML RSS skipped; empty paste `422`; `GOOG` in pasted URL `422`; `10KB` text | T1, T2, T3, T4 |
| `F23` | #23 | 17-Ticker Control Universe Seed (`make seed`) | `make seed`, `python -m arb_cannon.engine.ledger_backtest --seed`, `sqlite3` | Seeds all `17` tickers into `deals` & `backtest_ledger` & `macro_snapshots`; idempotent re-seed; `--json` output | Exact `17` deals; custom `--run-id`; invalid `--seed-path` error; nested parent dir auto-created | T1, T2, T3, T4 |
| `F24` | #24 | Full-Denominator Backtest Engine (`ledger_backtest.py`) | `GET /api/backtest/control-universe`, `POST /api/backtest/run`, `GET /api/deals` | Evaluates all 17 control deals + live deals; persists traded, skipped, rejected, take-under; OOS hit rate, break-even hit rate, EV vs `$SGOV` | Denominator == `17` (+ live deals); `0` filled -> `0.0` hit rate (no `ZeroDivisionError`); multi-`run_id` isolation | T1, T2, T3, T4 |
| `F25` | #25 | Pytest Suites — SEC Forensics & 17-Deal Backtest | `GET /api/backtest/control-universe`, `POST /api/scoops/evaluate` | Control universe matches `GPN` `$4,280.9M` float strip (`ND_strict=$20,622.976M`), `ASH` skip, `RYTM` Betaville block, `INSM` 2B, `PTC`/`SGRY`/`BMBL`/`QGEN` 2C, `BWIN` 2A | Exact `17/17` gate/track/rejection statuses & `$4,280.9M` float reconciliation | T1, T2, T4 |
| `F26` | #26 | FastAPI Backend & HTTP `GOOG`/`GOOGL` Block | `web/app.py` (`TestClient`) | All routes return `200`/`404`/`409`/`422` cleanly; `GOOG`/`GOOGL` rejected `422`; zero unhandled `500`s on bad JSON/types/NaN | `extra="forbid"`, `NaN`/`Infinity` JSON `422`, `GET` on `POST` route `405`, unknown `position_id` `404` | T1, T2, T4 |
| `F27` | #27 | Dark-Mode Institutional UI (Tabs 1, 2, 3) | `GET /`, `GET /static/app.js` | `200 OK` `text/html`; Tab 1 (Scoop Sniper & SEC Calculator), Tab 2 (Active Positions, Velocity Breaker, Clocks, 8-K Exit), Tab 3 (Full-Denominator Audit); zero auto-trade controls | `/static/nonexistent.js` `404`; dark-mode CSS tokens; Dec 6 badge container; zero `GOOG`/`GOOGL` defaults | T1, T2, T3, T4 |
| `F28` | #28 | Port `8088` Cutover & Live Smoke Readiness | `Makefile`, `README.md`, `GET /api/health`, `make check-port` | Default host `127.0.0.1` and port `8088` (NOT `8000`); `make check-port` passes when free and fails when bound; `/api/health` reports `port: 8088` | Default `PORT=8088`; `PORT=8000` untouched; `make check-port` fail-fast on bound ephemeral port | T1, T2, T4 |

*(Note: `PROJECT.md` #29 and #30 govern the E2E testing track and M5 final verification/Tier 5 adversarial hardening.)*

---

## Test Architecture

```text
arb_cannon/tests/e2e/
├── __init__.py
├── conftest.py                           # Isolated tmp_path WAL DB, transport-boundary offline guard, TestClient, CLI helpers
├── test_tier1_feature_coverage.py        # >= 140 parametrized cases (>= 5 per F01–F28)
├── test_tier2_boundary_and_corners.py    # >= 140 parametrized boundary/corner cases (>= 5 per F01–F28)
├── test_tier3_cross_feature_pairwise.py  # >= 28 pairwise cross-feature interaction tests
└── test_tier4_real_world_workloads.py    # >= 14 end-to-end operator workflow tests
```

- **Pre-M4 Safe Skip Guard (`ARB_E2E_REQUIRE_ALL`):**
  - When `arb_cannon.web.app` does not yet exist and `ARB_E2E_REQUIRE_ALL != "1"`, HTTP `TestClient` tests skip cleanly with `"M4 arb_cannon.web.app not yet implemented"` while CLI, `Makefile`, SQLite WAL, YAML, and static-compliance tests execute immediately.
  - Once M4 lands or when `ARB_E2E_REQUIRE_ALL=1` is set, missing `arb_cannon.web.app` fails hard (`pytest.fail`).
- **Execution Commands:**
  - Collection verification: `cd "/Users/ethanking/Desktop/arb cannon dash/arb_cannon" && .venv/bin/pytest tests/e2e --collect-only -q`
  - Standard offline run: `cd "/Users/ethanking/Desktop/arb cannon dash/arb_cannon" && .venv/bin/pytest tests/e2e -q`
  - Strict M5 Phase 1 gate: `cd "/Users/ethanking/Desktop/arb cannon dash/arb_cannon" && ARB_E2E_REQUIRE_ALL=1 .venv/bin/pytest tests/e2e -v`
- **Estimated Runtime:** `< 15 seconds` for full suite execution (in-process ASGI `TestClient` + `tmp_path` SQLite WAL + mocked network transport + scoped CLI subprocesses).

---

## Real-World Application Scenarios (Tier 4)

1. **Workflow 1 (`BWIN` Happy-Path Lifecycle):** Health -> Macro -> `BWIN` Track 2A (`1.5%` convert guard, `$95k/$57k/$38k`) -> Open Position -> `L1+L2` `<120s` velocity breaker pause -> Exclusivity `+3d` (`T_5 -> T_8`) -> 8-K DA `$48.00` -> Post-8-K 48h exit ticket (`Half 1`, `Half 2 +35bps`, `15:50 ET T_8K+1`).
2. **Workflow 2 (`SGRY` Post-Dec 6 `23/5` Collar):** Evaluate `SGRY` at `2026-12-07T02:15:00Z` (`21:15 EST`) unconfirmed -> blocked/warned -> confirm with rationale -> Open `TRACK_2C` (`T_2`) -> Fill `L1` -> 8-K DA `$25.00` -> 48h exit ticket.
3. **Workflow 3 (`GPN` Float Strip & Gate 2A Reject):** `POST /api/forensics/calculate` strips `$4,280.9M` settlement float (`ND_strict = $20,622.976M`) -> `POST /api/scoops/evaluate` rejects (`G2A_UNCOMMITTED_LBO_DEBT`) -> persisted in `deals` & `sec_forensics`.
4. **Workflow 4 (`ASH` Dual Matrix & Market-Low Skip):** `ASH` `$4.0B` `AMBIGUOUS_USD`, Tier C `0.85 yr`, `P_session_low=$73.00` -> `ACCOUNTING_MISREAD_OPPORTUNITY` (`P_if_EV < $60` invalidated, adopts `P_if_EqV`) -> `L1 < $73.00` -> `SKIPPED_MARKET_LOW` persisted without opening position.
5. **Workflow 5 (`make seed` + Tab 3 17-Deal Full-Denominator Audit):** `make seed` CLI -> `GET /api/backtest/control-universe` & `POST /api/backtest/run` -> verifies all 17 tickers, `oos_hit_rate_traded`, `break_even_hit_rate`, `$SGOV` benchmark, and `backtest_ledger` WAL rows.
6. **Workflow 6 (`BMBL` Up-C `EV_VS_EQV` Misread):** `BMBL` `$1.50B` EqV (`$8.82/sh` vs `$7.32/sh` EV) pre-Dec 6 -> `TRACK_2C`, `ACCOUNTING_MISREAD_OPPORTUNITY` -> Open -> Fill `L1` -> 8-K DA `$8.95` -> 48h exit ticket.
7. **Workflow 7 (`QGEN` EUR/USD ADR FX Lag):** `QGEN` (`EUR 46.50 * 1.08495 = $50.45` vs `$43.00` ADR spot, NYSE US-domiciled) -> `TRACK_2C`, `FX_LAG` -> Open -> Fill -> 8-K DA -> Exit ticket.
8. **Workflow 8 (`INSM` Track 2B + `T_8` Expiration):** `INSM` (`Merck A+/A1`, `$90–$110`, `V_25=$95`, `d_pin<=3%`) -> `TRACK_2B`, `T_8` -> Open -> `poll-8k` no DA -> Close/exit cleanly.
9. **Workflow 9 (`PTC` Pre-SIP `+20%` Rule 6190 Collar):** `PTC` (`144.00 -> 172.80`) pre-SIP -> `TRACK_2C`, `adverse_selection_warning=False` -> Open -> `L1+L2` `>= 120s` (no breaker pause) -> 8-K DA `$205` -> Exit ticket.
10. **Workflow 10 (Compliance Attack Probe — `GOOG`/`GOOGL` & Auto-Trade):** Sequential attack across HTTP endpoints, Unicode/prefix evasions, raw SQLite `INSERT`/`UPDATE`, and OpenAPI broker scan -> 100% rejected, `0` `GOOG`/`GOOGL` rows persisted.
11. **Workflow 11 (Macro Stress Regime Transition):** Calm macro (`$190k`, max 2) -> close -> Macro stress (`VIX=31.0`, `HY+5d=+75bps`) -> `c_max` halves to `$95k`, `d_pin` jumps `+1.50%`, max concurrency drops to `1`.
12. **Workflow 12 (Two-Deal Concurrency & Sector/Buyer Rotation):** Open `PTC` (IT / Autodesk) + `BMBL` (Comm Svcs / Blackstone) -> `$380k` sleeve full -> `INSM` blocked at 3rd position -> Close `PTC` -> `INSM` opens cleanly.
13. **Workflow 13 (Offline Collector Outage & `collector_cache` Continuity):** Pre-warm `collector_cache` (`SEC`, `FRED`, `yfinance`, `RSS`) -> simulate `503`/timeout outages across all transports -> `GET /api/macro`, `GET /api/wire`, `POST /api/forensics/calculate`, `POST /api/scoops/evaluate` continue operating offline.
14. **Workflow 14 (Web Terminal HTML/JS + `Makefile` Operational Smoke):** `make init-db` -> `make seed` -> `make check-port` (free ephemeral port) -> `GET /` (Tabs 1–3, dark mode, `/static/app.js` `200`) -> `GET /api/health` -> `GET /api/deals` -> `GET /api/backtest/control-universe` on `8088` without touching `:8000`.

---

## Coverage Thresholds

- **Tier 1 (`test_tier1_feature_coverage.py`):** `>= 140` cases (`>= 5` per feature across `F01`–`F28`)
- **Tier 2 (`test_tier2_boundary_and_corners.py`):** `>= 140` cases (`>= 5` per feature across `F01`–`F28`)
- **Tier 3 (`test_tier3_cross_feature_pairwise.py`):** `>= 28` pairwise cross-feature cases
- **Tier 4 (`test_tier4_real_world_workloads.py`):** `>= 14` real-world E2E operator workflows
- **Total E2E Suite Minimum:** `>= 322` collected test items
- **M5 Phase 1 Pass Threshold:** `100%` pass rate (`0` failures, `0` skips with `ARB_E2E_REQUIRE_ALL=1`, `0` outbound network calls, `0` modifications to `arb_cannon/data/arb_cannon.db` or `127.0.0.1:8000`).
