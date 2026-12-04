"""Tier 1 E2E Feature Coverage: >= 5 equivalence-class test cases per feature F01–F28 (>= 140 items)."""

from __future__ import annotations

import ast
import json
import re
import socket
import sqlite3
import sys
from pathlib import Path
from typing import Any

import pytest

from arb_cannon.db import init_db
try:
    from .conftest import (
        ARB_CANNON_ROOT,
        PROD_DB_PATH,
        assert_close,
        extract_eval,
        make_eval_payload,
        oracle_d_pin,
        oracle_ladders,
        oracle_p_star,
        oracle_s_arb,
        query_sqlite,
        run_cli,
    )
except ImportError:
    from conftest import (  # type: ignore[no-redef]
        ARB_CANNON_ROOT,
        PROD_DB_PATH,
        assert_close,
        extract_eval,
        make_eval_payload,
        oracle_d_pin,
        oracle_ladders,
        oracle_p_star,
        oracle_s_arb,
        query_sqlite,
        run_cli,
    )


def _find_in_dict(obj: Any, *keys: str) -> Any:
    """Recursively locate the first matching key in a nested dict/list response."""
    if isinstance(obj, dict):
        for k in keys:
            if k in obj and obj[k] is not None:
                return obj[k]
        for v in obj.values():
            found = _find_in_dict(v, *keys)
            if found is not None:
                return found
    elif isinstance(obj, list):
        for item in obj:
            found = _find_in_dict(item, *keys)
            if found is not None:
                return found
    return None


# ---------------------------------------------------------------------------
# F01: Package Layout & Build Tooling (Makefile / uv) — 5 cases
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "case_id",
    [
        "make_help_targets",
        "make_init_db_isolated",
        "make_check_port_ephemeral_free",
        "python_module_db_init_cli",
        "pyproject_required_dependencies",
    ],
)
def test_f01_package_layout_and_build_tooling(case_id: str, isolated_db_path: Path) -> None:
    if case_id == "make_help_targets":
        res = run_cli(["make", "help"])
        assert res.returncode == 0
        for target in ("venv", "init-db", "test", "seed", "serve", "check-port"):
            assert target in res.stdout
    elif case_id == "make_init_db_isolated":
        res = run_cli(["make", "init-db"], env_overrides={"ARB_CANNON_DB_PATH": str(isolated_db_path)})
        assert res.returncode == 0, res.stderr
        assert isolated_db_path.exists()
        tables = {r["name"] for r in query_sqlite(isolated_db_path, "SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"deals", "sec_forensics", "active_positions", "execution_events", "macro_snapshots", "backtest_ledger", "collector_cache"}.issubset(tables)
    elif case_id == "make_check_port_ephemeral_free":
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            free_port = sock.getsockname()[1]
        res = run_cli(["make", "check-port", f"PORT={free_port}"])
        assert res.returncode == 0, res.stderr
    elif case_id == "python_module_db_init_cli":
        res = run_cli([sys.executable, "-m", "arb_cannon.db"], env_overrides={"ARB_CANNON_DB_PATH": str(isolated_db_path)})
        assert res.returncode == 0, res.stderr
        assert isolated_db_path.exists()
    elif case_id == "pyproject_required_dependencies":
        pyproject_txt = (ARB_CANNON_ROOT / "pyproject.toml").read_text(encoding="utf-8")
        for pkg in ("fastapi", "uvicorn", "pydantic", "sqlalchemy", "httpx", "requests", "yfinance", "pytest", "pyyaml", "jinja2"):
            assert pkg in pyproject_txt


# ---------------------------------------------------------------------------
# F02: Locked Rules & Config Validation — 5 cases
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "case_id",
    [
        "rules_yaml_sleeve_constants",
        "rules_yaml_tracks_and_dec6",
        "health_reflects_locked_sleeve",
        "evaluate_reflects_cmax_and_50_30_20_weights",
        "invalid_valuation_returns_422",
    ],
)
def test_f02_locked_rules_and_config_validation(
    case_id: str, rules_yaml: dict[str, Any], api_client: Any
) -> None:
    if case_id == "rules_yaml_sleeve_constants":
        assert rules_yaml["sleeve"]["ira_sleeve_usd"] == 380000.0
        assert rules_yaml["sleeve"]["c_max_normal_usd"] == 190000.0
        assert rules_yaml["macro_stress"]["c_max_stress_usd"] == 95000.0
        assert rules_yaml["sleeve"]["tranche_weights"] == [0.50, 0.30, 0.20]
    elif case_id == "rules_yaml_tracks_and_dec6":
        assert rules_yaml["dec6_23_5"]["sip_cutoff_utc"] == "2026-12-06T21:00:00Z"
        assert rules_yaml["tracks"]["track_2a"]["p_max_star"] == 0.72
        assert rules_yaml["tracks"]["track_2b"]["p_max_star"] == 0.58
        assert rules_yaml["tracks"]["track_2c"]["p_max_star"] == 0.58
    elif case_id == "health_reflects_locked_sleeve":
        resp = api_client.get("/api/health")
        assert resp.status_code == 200
        body = resp.json()
        assert body["zero_auto_trade"] is True
        c_max = _find_in_dict(body, "c_max_usd")
        assert c_max in (190000.0, 95000.0)
    elif case_id == "evaluate_reflects_cmax_and_50_30_20_weights":
        payload = make_eval_payload("ACME")
        resp = api_client.post("/api/scoops/evaluate", json=payload)
        assert resp.status_code == 200
        ev = extract_eval(resp.json())
        assert ev["c_max_usd"] == pytest.approx(190000.0)
        l1_dollars = _find_in_dict(ev, "l1_usd", "l1_dollars", "l1_allocation_usd")
        l2_dollars = _find_in_dict(ev, "l2_usd", "l2_dollars", "l2_allocation_usd")
        l3_dollars = _find_in_dict(ev, "l3_usd", "l3_dollars", "l3_allocation_usd")
        assert l1_dollars == pytest.approx(95000.0)
        assert l2_dollars == pytest.approx(57000.0)
        assert l3_dollars == pytest.approx(38000.0)
    elif case_id == "invalid_valuation_returns_422":
        bad = make_eval_payload("ACME", valuation={"quote_basis": "PER_SHARE", "p_raw_per_share": -5.0})
        resp = api_client.post("/api/scoops/evaluate", json=bad)
        assert resp.status_code == 422


# ---------------------------------------------------------------------------
# F03: Hard GOOG/GOOGL Compliance Block — 5 cases
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "case_id",
    [
        "scoops_evaluate_rejects_goog",
        "scoops_evaluate_rejects_googl",
        "forensics_calculate_rejects_goog",
        "positions_open_rejects_googl",
        "sqlite_check_constraint_rejects_goog_insert",
    ],
)
def test_f03_goog_googl_hard_compliance_block(
    case_id: str, isolated_db_path: Path, api_client: Any
) -> None:
    if case_id == "scoops_evaluate_rejects_goog":
        resp = api_client.post("/api/scoops/evaluate", json=make_eval_payload("GOOG"))
        assert resp.status_code == 422
        assert query_sqlite(isolated_db_path, "SELECT COUNT(*) AS n FROM deals WHERE UPPER(ticker) LIKE 'GOOG%'")[0]["n"] == 0
    elif case_id == "scoops_evaluate_rejects_googl":
        resp = api_client.post("/api/scoops/evaluate", json=make_eval_payload("GOOGL"))
        assert resp.status_code == 422
    elif case_id == "forensics_calculate_rejects_goog":
        resp = api_client.post(
            "/api/forensics/calculate",
            json={"ticker": "GOOG", "quote_basis": "PER_SHARE", "p_raw_per_share": 180.0},
        )
        assert resp.status_code == 422
    elif case_id == "positions_open_rejects_googl":
        resp = api_client.post(
            "/api/positions/open",
            json={"ticker": "GOOGL", "gics_sector": "Communication Services", "acquirer_name": "TestBuyer"},
        )
        assert resp.status_code == 422
    elif case_id == "sqlite_check_constraint_rejects_goog_insert":
        init_db(isolated_db_path)
        conn = sqlite3.connect(str(isolated_db_path))
        try:
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute("INSERT INTO deals (deal_id, ticker) VALUES ('bad_1', 'GOOG')")
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# F04: SQLite WAL Schema (7 Tables + Cache) — 5 cases
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "case_id",
    [
        "wal_mode_and_foreign_keys_enabled",
        "all_7_tables_created",
        "idempotent_reinit_preserves_rows",
        "evaluate_persists_deals_and_sec_forensics",
        "delete_deal_cascades_to_children",
    ],
)
def test_f04_sqlite_wal_schema_and_cache(
    case_id: str, isolated_db_path: Path, api_client: Any
) -> None:
    if case_id == "wal_mode_and_foreign_keys_enabled":
        init_db(isolated_db_path)
        conn = sqlite3.connect(str(isolated_db_path))
        try:
            mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
            assert str(mode).lower() == "wal"
            conn.execute("PRAGMA foreign_keys=ON;")
            fk = conn.execute("PRAGMA foreign_keys;").fetchone()[0]
            assert fk == 1
        finally:
            conn.close()
    elif case_id == "all_7_tables_created":
        init_db(isolated_db_path)
        tables = {r["name"] for r in query_sqlite(isolated_db_path, "SELECT name FROM sqlite_master WHERE type='table'")}
        assert tables >= {
            "deals",
            "sec_forensics",
            "active_positions",
            "execution_events",
            "macro_snapshots",
            "backtest_ledger",
            "collector_cache",
        }
    elif case_id == "idempotent_reinit_preserves_rows":
        init_db(isolated_db_path)
        conn = sqlite3.connect(str(isolated_db_path))
        try:
            conn.execute("INSERT INTO deals (deal_id, ticker) VALUES ('idemp_1', 'ACME')")
            conn.commit()
        finally:
            conn.close()
        init_db(isolated_db_path)
        assert query_sqlite(isolated_db_path, "SELECT COUNT(*) AS n FROM deals WHERE deal_id='idemp_1'")[0]["n"] == 1
    elif case_id == "evaluate_persists_deals_and_sec_forensics":
        payload = make_eval_payload("ACME", deal_id="e2e_persist_1")
        resp = api_client.post("/api/scoops/evaluate", json=payload)
        assert resp.status_code == 200
        deals = query_sqlite(isolated_db_path, "SELECT * FROM deals WHERE deal_id='e2e_persist_1'")
        sec = query_sqlite(isolated_db_path, "SELECT * FROM sec_forensics WHERE deal_id='e2e_persist_1'")
        assert len(deals) == 1
        assert len(sec) == 1
    elif case_id == "delete_deal_cascades_to_children":
        payload = make_eval_payload("ACME", deal_id="e2e_cascade_1")
        resp = api_client.post("/api/scoops/evaluate", json=payload)
        assert resp.status_code == 200
        conn = sqlite3.connect(str(isolated_db_path))
        try:
            conn.execute("PRAGMA foreign_keys=ON;")
            conn.execute("DELETE FROM deals WHERE deal_id='e2e_cascade_1'")
            conn.commit()
        finally:
            conn.close()
        assert query_sqlite(isolated_db_path, "SELECT COUNT(*) AS n FROM sec_forensics WHERE deal_id='e2e_cascade_1'")[0]["n"] == 0


# ---------------------------------------------------------------------------
# F05: Zero Auto-Trade Architecture (HITL Only) — 5 cases
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "case_id",
    [
        "openapi_has_zero_broker_order_routes",
        "health_declares_zero_auto_trade_and_hitl",
        "evaluate_returns_hitl_ticket_without_broker_submission",
        "fill_endpoint_records_manual_fill_offline",
        "static_src_has_zero_broker_sdk_imports",
    ],
)
def test_f05_zero_auto_trade_hitl_only(
    case_id: str, mock_external_feeds: Any, api_client: Any
) -> None:
    if case_id == "openapi_has_zero_broker_order_routes":
        spec = api_client.get("/openapi.json").json()
        paths = " ".join(spec.get("paths", {}).keys()).lower()
        for forbidden in ("broker", "submit_order", "submit-order", "place_order", "execute_order", "alpaca", "ibkr", "schwab", "tradier"):
            assert forbidden not in paths
    elif case_id == "health_declares_zero_auto_trade_and_hitl":
        body = api_client.get("/api/health").json()
        assert body["zero_auto_trade"] is True
        assert body.get("hitl_only") is True
    elif case_id == "evaluate_returns_hitl_ticket_without_broker_submission":
        resp = api_client.post("/api/scoops/evaluate", json=make_eval_payload("ACME"))
        assert resp.status_code == 200
        body = resp.json()
        assert body["zero_auto_trade"] is True
        assert body.get("hitl_single_shot_only") is True or body.get("hitl_only") is True
        ev = extract_eval(body)
        assert ev["l1_final"] is not None
        assert ev["l2_final"] is not None
        assert ev["l3_final"] is not None
    elif case_id == "fill_endpoint_records_manual_fill_offline":
        ev_resp = api_client.post("/api/scoops/evaluate", json=make_eval_payload("ACME", deal_id="hitl_fill_d1"))
        assert ev_resp.status_code == 200
        open_resp = api_client.post("/api/positions/open", json={"deal_id": "hitl_fill_d1"})
        assert open_resp.status_code in (200, 201)
        pos_id = _find_in_dict(open_resp.json(), "position_id")
        mock_external_feeds.http_log.clear()
        fill_resp = api_client.post(f"/api/positions/{pos_id}/fill", json={"tranche": "L1", "price": 43.0, "shares": 2200})
        assert fill_resp.status_code == 200
        assert mock_external_feeds.http_log == []
    elif case_id == "static_src_has_zero_broker_sdk_imports":
        forbidden_pkgs = {"alpaca", "alpaca_trade_api", "ib_insync", "ibapi", "schwab", "robin_stocks", "tradier"}
        for py_file in (ARB_CANNON_ROOT / "src" / "arb_cannon").rglob("*.py"):
            tree = ast.parse(py_file.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        assert alias.name.split(".")[0].lower() not in forbidden_pkgs
                elif isinstance(node, ast.ImportFrom) and node.module:
                    assert node.module.split(".")[0].lower() not in forbidden_pkgs


# ---------------------------------------------------------------------------
# F06: IRA Capital Sleeve & Concurrency Rules — 5 cases
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "case_id",
    [
        "normal_cmax_190k_and_tranche_split",
        "open_first_deal_succeeds",
        "open_second_deal_distinct_sector_and_buyer_succeeds",
        "open_second_deal_same_gics_sector_blocked",
        "open_second_deal_same_financing_group_blocked",
    ],
)
def test_f06_ira_sleeve_and_concurrency(case_id: str, api_client: Any) -> None:
    def _eval_and_open(deal_id: str, ticker: str, sector: str, buyer: str, fin_group: str) -> Any:
        r = api_client.post(
            "/api/scoops/evaluate",
            json=make_eval_payload(
                ticker,
                deal_id=deal_id,
                gics_sector=sector,
                acquirer_name=buyer,
                financing_group=fin_group,
            ),
        )
        assert r.status_code == 200
        return api_client.post("/api/positions/open", json={"deal_id": deal_id})

    if case_id == "normal_cmax_190k_and_tranche_split":
        r = api_client.post("/api/scoops/evaluate", json=make_eval_payload("ACME"))
        ev = extract_eval(r.json())
        assert ev["c_max_usd"] == pytest.approx(190000.0)
    elif case_id == "open_first_deal_succeeds":
        r = _eval_and_open("conc_1", "ACME", "Information Technology", "BuyerOne", "FinOne")
        assert r.status_code in (200, 201)
    elif case_id == "open_second_deal_distinct_sector_and_buyer_succeeds":
        assert _eval_and_open("conc_2a", "ACME", "Information Technology", "BuyerOne", "FinOne").status_code in (200, 201)
        assert _eval_and_open("conc_2b", "TEST", "Health Care", "BuyerTwo", "FinTwo").status_code in (200, 201)
        pos_list = api_client.get("/api/positions").json()
        positions = pos_list.get("positions", pos_list if isinstance(pos_list, list) else [])
        assert len(positions) == 2
    elif case_id == "open_second_deal_same_gics_sector_blocked":
        assert _eval_and_open("conc_3a", "ACME", "Health Care", "BuyerOne", "FinOne").status_code in (200, 201)
        r2 = _eval_and_open("conc_3b", "TEST", "Health Care", "BuyerTwo", "FinTwo")
        assert r2.status_code in (409, 422)
    elif case_id == "open_second_deal_same_financing_group_blocked":
        assert _eval_and_open("conc_4a", "ACME", "Health Care", "BuyerOne", "SharedFin").status_code in (200, 201)
        r2 = _eval_and_open("conc_4b", "TEST", "Industrials", "BuyerOne", "SharedFin")
        assert r2.status_code in (409, 422)


# ---------------------------------------------------------------------------
# F07: Macro Stress Circuit Breaker — 5 cases
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "case_id",
    [
        "normal_macro_regime",
        "vix_above_28_triggers_stress",
        "hy_oas_5d_above_50bps_triggers_stress",
        "macro_endpoint_persists_snapshot_and_max_concurrent_1",
        "stress_blocks_second_concurrent_position",
    ],
)
def test_f07_macro_stress_circuit_breaker(
    case_id: str, mock_external_feeds: Any, isolated_db_path: Path, api_client: Any
) -> None:
    if case_id == "normal_macro_regime":
        r = api_client.post("/api/scoops/evaluate", json=make_eval_payload("ACME", macro={"vix": 18.5, "hy_oas_pct": 0.0320, "hy_oas_5d_chg_bps": 5.0, "r_f_pct": 0.0450}))
        ev = extract_eval(r.json())
        assert ev["c_max_usd"] == pytest.approx(190000.0)
    elif case_id == "vix_above_28_triggers_stress":
        r = api_client.post("/api/scoops/evaluate", json=make_eval_payload("ACME", macro={"vix": 30.0, "hy_oas_pct": 0.0320, "hy_oas_5d_chg_bps": 5.0, "r_f_pct": 0.0450}))
        ev = extract_eval(r.json())
        assert ev["c_max_usd"] == pytest.approx(95000.0)
    elif case_id == "hy_oas_5d_above_50bps_triggers_stress":
        r = api_client.post("/api/scoops/evaluate", json=make_eval_payload("ACME", macro={"vix": 19.0, "hy_oas_pct": 0.0385, "hy_oas_5d_chg_bps": 65.0, "r_f_pct": 0.0450}))
        ev = extract_eval(r.json())
        assert ev["c_max_usd"] == pytest.approx(95000.0)
    elif case_id == "macro_endpoint_persists_snapshot_and_max_concurrent_1":
        mock_external_feeds.vix_value = 31.0
        r = api_client.post("/api/macro/refresh", json={"force_refresh": True})
        assert r.status_code == 200
        snap = r.json()
        assert snap["stress_active"] is True
        assert snap["c_max_usd"] == pytest.approx(95000.0)
        assert snap["delta_d_stress"] == pytest.approx(0.0150)
        assert snap["max_concurrent_positions"] == 1
        assert query_sqlite(isolated_db_path, "SELECT COUNT(*) AS n FROM macro_snapshots WHERE stress_active=1")[0]["n"] >= 1
    elif case_id == "stress_blocks_second_concurrent_position":
        mock_external_feeds.vix_value = 31.0
        api_client.post("/api/macro/refresh", json={"force_refresh": True})
        stress_macro = {"vix": 31.0, "hy_oas_pct": 0.0320, "hy_oas_5d_chg_bps": 5.0, "r_f_pct": 0.0450}
        assert api_client.post("/api/scoops/evaluate", json=make_eval_payload("ACME", deal_id="st_1", gics_sector="Information Technology", acquirer_name="B1", financing_group="F1", macro=stress_macro)).status_code == 200
        assert api_client.post("/api/positions/open", json={"deal_id": "st_1"}).status_code in (200, 201)
        assert api_client.post("/api/scoops/evaluate", json=make_eval_payload("TEST", deal_id="st_2", gics_sector="Health Care", acquirer_name="B2", financing_group="F2", macro=stress_macro)).status_code == 200
        r2 = api_client.post("/api/positions/open", json={"deal_id": "st_2"})
        assert r2.status_code in (409, 422)


# ---------------------------------------------------------------------------
# F08: Gate 0 — Universe, Liquidity & Session — 5 cases
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "case_id,market_ovr,eval_ts,expected_pass",
    [
        ("valid_us_nasdaq_daytime", {}, "2026-11-10T15:00:00Z", True),
        ("rejected_entity_structure_spac", {"entity_structure": "SPAC"}, "2026-11-10T15:00:00Z", False),
        ("rejected_microcap_below_1b", {"unaffected_mcap_usd": 500_000_000.0}, "2026-11-10T15:00:00Z", False),
        ("rejected_wide_spread_or_thin_depth", {"bid_ask_spread_pct": 0.0085, "depth_within_50bps_usd": 15000.0}, "2026-11-10T15:00:00Z", False),
        ("rejected_exits_only_window_0530_et", {}, "2026-11-10T10:30:00Z", False),  # 05:30 EST
    ],
)
def test_f08_gate0_universe_liquidity_session(
    case_id: str,
    market_ovr: dict[str, Any],
    eval_ts: str,
    expected_pass: bool,
    api_client: Any,
) -> None:
    payload = make_eval_payload("ACME", market=market_ovr, eval_timestamp_utc=eval_ts)
    ev = extract_eval(api_client.post("/api/scoops/evaluate", json=payload).json())
    if expected_pass:
        assert ev["gate_status"] == "PASS"
    else:
        assert ev["gate_status"] == "REJECTED"
        assert str(ev["rejection_code"]).startswith("G0_")


# ---------------------------------------------------------------------------
# F09: Gate 1 — Wire Tiering & Pre-8K Filter — 5 cases
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "case_id,wire_ovr,expected_pass,expected_code_prefix",
    [
        ("tier1_wsj_two_way_talks", {"source_outlet": "WSJ", "confirms_two_way_talks": True}, True, None),
        ("blocked_betaville_rumor", {"source_outlet": "BETAVILLE", "confirms_two_way_talks": False}, False, "G1_BLOCKED_SOURCE"),
        ("already_signed_8k_rejected", {"source_outlet": "SEC_8K", "is_signed_8k": True}, False, "G1_ALREADY_SIGNED_8K"),
        ("hostile_board_rejected", {"source_outlet": "REUTERS", "is_hostile_or_board_rejected": True}, False, "G1_"),
        ("unanchored_leak_rejected", {"source_outlet": "BLOOMBERG", "is_unanchored": True}, False, "G1_UNANCHORED"),
    ],
)
def test_f09_gate1_wire_tiering_and_pre8k(
    case_id: str,
    wire_ovr: dict[str, Any],
    expected_pass: bool,
    expected_code_prefix: str | None,
    api_client: Any,
) -> None:
    payload = make_eval_payload("ACME", wire=wire_ovr)
    ev = extract_eval(api_client.post("/api/scoops/evaluate", json=payload).json())
    if expected_pass:
        assert ev["gate_status"] == "PASS"
    else:
        assert ev["gate_status"] == "REJECTED"
        assert str(ev["rejection_code"]).startswith(expected_code_prefix or "G1_")


# ---------------------------------------------------------------------------
# F10: Gate 2A — Track 2A Fast Convergence — 5 cases
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "case_id",
    [
        "advanced_talks_passes_track_2a_pmax_072",
        "nearing_a_deal_phrase_passes_track_2a",
        "uncommitted_lbo_debt_rejected",
        "missing_near_term_phrasing_fails_2a",
        "track_2a_p_star_at_l1_equals_072_when_prob_binds",
    ],
)
def test_f10_gate2a_fast_convergence(case_id: str, api_client: Any) -> None:
    if case_id == "advanced_talks_passes_track_2a_pmax_072":
        ev = extract_eval(api_client.post("/api/scoops/evaluate", json=make_eval_payload("ACME", market={"p_unaffected": 30.0, "p_live": 40.0, "p_session_low": 39.5})).json())
        assert ev["gate_status"] == "PASS"
        assert ev["track"] == "TRACK_2A"
        assert_close(ev["p_star_l1"], 0.72)
    elif case_id == "nearing_a_deal_phrase_passes_track_2a":
        payload = make_eval_payload(
            "ACME",
            wire={"headline": "Alpha Strategic nearing a deal for ACME at $50/sh", "scoop_text": "Finalizing terms within days."},
            track_input=None,
        )
        ev = extract_eval(api_client.post("/api/scoops/evaluate", json=payload).json())
        assert ev["gate_status"] == "PASS"
        assert ev["track"] == "TRACK_2A"
    elif case_id == "uncommitted_lbo_debt_rejected":
        payload = make_eval_payload(
            "ACME",
            wire={"headline": "PE consortium in advanced talks for ACME with uncommitted LBO debt"},
            track_input={"buyer_type": "CONSORTIUM", "single_buyer": False, "has_uncommitted_or_complex_lbo_debt": True},
        )
        ev = extract_eval(api_client.post("/api/scoops/evaluate", json=payload).json())
        assert ev["gate_status"] == "REJECTED"
        assert "G2A" in str(ev["rejection_code"])
    elif case_id == "missing_near_term_phrasing_fails_2a":
        payload = make_eval_payload(
            "ACME",
            wire={"headline": "Alpha Strategic holds talks with ACME at $50/sh", "scoop_text": "No timeline specified."},
            track_input={"has_near_term_phrasing": False, "buyer_sp_rating": "BBB", "buyer_moodys_rating": "Baa2"},
        )
        ev = extract_eval(api_client.post("/api/scoops/evaluate", json=payload).json())
        assert ev["gate_status"] == "REJECTED"
    elif case_id == "track_2a_p_star_at_l1_equals_072_when_prob_binds":
        ev = extract_eval(api_client.post("/api/scoops/evaluate", json=make_eval_payload("ACME")).json())
        assert ev["p_star_l1"] <= 0.72 + 1e-6


# ---------------------------------------------------------------------------
# F11: Gate 2B — Track 2B Strategic Bolt-On — 5 cases
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "case_id",
    [
        "insm_4part_override_passes_track_2b",
        "rating_below_a_minus_fails_2b",
        "range_width_over_25pct_fails_2b",
        "d_pin_over_3pct_fails_2b",
        "p_live_above_l1_v25_fails_2b",
    ],
)
def test_f11_gate2b_strategic_bolton(
    case_id: str, seed_deals_by_ticker: dict[str, dict[str, Any]], api_client: Any
) -> None:
    insm = json.loads(json.dumps(seed_deals_by_ticker["INSM"]["evaluation_request"]))
    if case_id == "insm_4part_override_passes_track_2b":
        ev = extract_eval(api_client.post("/api/scoops/evaluate", json=insm).json())
        assert ev["gate_status"] == "PASS"
        assert ev["track"] == "TRACK_2B"
        assert_close(ev["p_star_l1"], 0.58)
    elif case_id == "rating_below_a_minus_fails_2b":
        insm["track_input"]["buyer_sp_rating"] = "BBB+"
        insm["track_input"]["buyer_moodys_rating"] = "Baa1"
        ev = extract_eval(api_client.post("/api/scoops/evaluate", json=insm).json())
        assert ev["gate_status"] == "REJECTED"
    elif case_id == "range_width_over_25pct_fails_2b":
        insm["valuation"]["v_low"] = 80.0
        insm["valuation"]["v_high"] = 120.0
        ev = extract_eval(api_client.post("/api/scoops/evaluate", json=insm).json())
        assert ev["gate_status"] == "REJECTED"
    elif case_id == "d_pin_over_3pct_fails_2b":
        insm["antitrust"]["duration_tier"] = "C"  # 0.85 yr pushes d_pin > 3.00%
        ev = extract_eval(api_client.post("/api/scoops/evaluate", json=insm).json())
        assert ev["gate_status"] == "REJECTED"
    elif case_id == "p_live_above_l1_v25_fails_2b":
        insm["market"]["p_live"] = 88.00
        ev = extract_eval(api_client.post("/api/scoops/evaluate", json=insm).json())
        assert ev["gate_status"] == "REJECTED"


# ---------------------------------------------------------------------------
# F12: Gate 2C — Track 2C Collar & Mispricing — 5 cases
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "case_id",
    [
        "ptc_rule_6190_collar_passes_track_2c",
        "bmbl_ev_vs_eqv_passes_track_2c",
        "qgen_fx_lag_passes_track_2c",
        "unattended_resting_bid_rejected",
        "chase_past_20pct_collar_rejected",
    ],
)
def test_f12_gate2c_collar_and_mispricing(
    case_id: str, seed_deals_by_ticker: dict[str, dict[str, Any]], api_client: Any
) -> None:
    if case_id == "ptc_rule_6190_collar_passes_track_2c":
        req = json.loads(json.dumps(seed_deals_by_ticker["PTC"]["evaluation_request"]))
        ev = extract_eval(api_client.post("/api/scoops/evaluate", json=req).json())
        assert ev["gate_status"] == "PASS"
        assert ev["track"] == "TRACK_2C"
        assert ev["adverse_selection_warning"] is False
    elif case_id == "bmbl_ev_vs_eqv_passes_track_2c":
        req = json.loads(json.dumps(seed_deals_by_ticker["BMBL"]["evaluation_request"]))
        ev = extract_eval(api_client.post("/api/scoops/evaluate", json=req).json())
        assert ev["gate_status"] == "PASS"
        assert ev["track"] == "TRACK_2C"
    elif case_id == "qgen_fx_lag_passes_track_2c":
        req = json.loads(json.dumps(seed_deals_by_ticker["QGEN"]["evaluation_request"]))
        ev = extract_eval(api_client.post("/api/scoops/evaluate", json=req).json())
        assert ev["gate_status"] == "PASS"
        assert ev["track"] == "TRACK_2C"
    elif case_id == "unattended_resting_bid_rejected":
        req = json.loads(json.dumps(seed_deals_by_ticker["PTC"]["evaluation_request"]))
        req["track_input"]["unattended_resting_bid"] = True
        ev = extract_eval(api_client.post("/api/scoops/evaluate", json=req).json())
        assert ev["gate_status"] == "REJECTED"
    elif case_id == "chase_past_20pct_collar_rejected":
        req = json.loads(json.dumps(seed_deals_by_ticker["PTC"]["evaluation_request"]))
        req["market"]["p_live"] = 175.00  # > 144 * 1.20 = 172.80
        ev = extract_eval(api_client.post("/api/scoops/evaluate", json=req).json())
        assert ev["gate_status"] == "REJECTED"


# ---------------------------------------------------------------------------
# F13: Dec 6 23/5 HFT Adverse-Selection Guard — 5 cases
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "case_id",
    [
        "pre_dec6_ptc_no_warning",
        "post_dec6_sip_window_triggers_warning",
        "unconfirmed_warning_surfaces_confirmation_requirement",
        "confirmed_warning_allows_actionable_ticket",
        "post_dec6_ev_vs_eqv_exempt_from_warning",
    ],
)
def test_f13_dec6_23_5_adverse_selection_guard(
    case_id: str, seed_deals_by_ticker: dict[str, dict[str, Any]], api_client: Any
) -> None:
    if case_id == "pre_dec6_ptc_no_warning":
        req = json.loads(json.dumps(seed_deals_by_ticker["PTC"]["evaluation_request"]))
        ev = extract_eval(api_client.post("/api/scoops/evaluate", json=req).json())
        assert ev["adverse_selection_warning"] is False
    elif case_id == "post_dec6_sip_window_triggers_warning":
        req = json.loads(json.dumps(seed_deals_by_ticker["SGRY"]["evaluation_request"]))
        ev = extract_eval(api_client.post("/api/scoops/evaluate", json=req).json())
        assert ev["adverse_selection_warning"] is True
    elif case_id == "unconfirmed_warning_surfaces_confirmation_requirement":
        req = json.loads(json.dumps(seed_deals_by_ticker["SGRY"]["evaluation_request"]))
        req["track_input"]["user_adverse_selection_confirmed"] = False
        req["track_input"]["user_adverse_selection_rationale"] = None
        ev = extract_eval(api_client.post("/api/scoops/evaluate", json=req).json())
        assert ev["adverse_selection_warning"] is True
        assert ev["outcome_status"] != "ACTIONABLE" or ev.get("requires_adverse_selection_confirmation") is True
    elif case_id == "confirmed_warning_allows_actionable_ticket":
        req = json.loads(json.dumps(seed_deals_by_ticker["SGRY"]["evaluation_request"]))
        ev = extract_eval(api_client.post("/api/scoops/evaluate", json=req).json())
        assert ev["adverse_selection_warning"] is True
        assert ev["gate_status"] == "PASS"
        assert ev["outcome_status"] == "ACTIONABLE"
    elif case_id == "post_dec6_ev_vs_eqv_exempt_from_warning":
        req = json.loads(json.dumps(seed_deals_by_ticker["BMBL"]["evaluation_request"]))
        req["scoop_timestamp_utc"] = "2026-12-07T02:05:00Z"
        req["eval_timestamp_utc"] = "2026-12-07T02:15:00Z"
        ev = extract_eval(api_client.post("/api/scoops/evaluate", json=req).json())
        assert ev["gate_status"] == "PASS"
        assert ev["adverse_selection_warning"] is False


# ---------------------------------------------------------------------------
# F14: Gate 3 — Consideration & Solvency — 5 cases
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "case_id",
    [
        "all_cash_solvent_passes",
        "all_stock_rejected",
        "biopharma_approved_cvr_valued_zero",
        "non_biopharma_cvr_rejected",
        "insufficient_solvency_or_excess_leverage_rejected",
    ],
)
def test_f14_gate3_consideration_and_solvency(case_id: str, api_client: Any) -> None:
    if case_id == "all_cash_solvent_passes":
        ev = extract_eval(api_client.post("/api/scoops/evaluate", json=make_eval_payload("ACME")).json())
        assert ev["gate_status"] == "PASS"
    elif case_id == "all_stock_rejected":
        ev = extract_eval(
            api_client.post(
                "/api/scoops/evaluate",
                json=make_eval_payload("ACME", solvency={"consideration_type": "STOCK"}),
            ).json()
        )
        assert ev["gate_status"] == "REJECTED"
        assert "G3_" in str(ev["rejection_code"])
    elif case_id == "biopharma_approved_cvr_valued_zero":
        payload = make_eval_payload(
            "ACME",
            solvency={
                "consideration_type": "ALL_CASH_PLUS_CVR",
                "is_fda_approved_commercial_biopharma_bolton": True,
                "nominal_cvr_usd": 5.00,
            },
        )
        ev = extract_eval(api_client.post("/api/scoops/evaluate", json=payload).json())
        assert ev["gate_status"] == "PASS"
        assert_close(ev["p_adj"], 50.00 * (1.0 - 0.0050))
    elif case_id == "non_biopharma_cvr_rejected":
        payload = make_eval_payload(
            "ACME",
            solvency={
                "consideration_type": "ALL_CASH_PLUS_CVR",
                "is_fda_approved_commercial_biopharma_bolton": False,
                "nominal_cvr_usd": 5.00,
            },
        )
        ev = extract_eval(api_client.post("/api/scoops/evaluate", json=payload).json())
        assert ev["gate_status"] == "REJECTED"
    elif case_id == "insufficient_solvency_or_excess_leverage_rejected":
        payload = make_eval_payload(
            "ACME",
            solvency={
                "buyer_unrestricted_cash_usd": 1_000_000_000.0,
                "buyer_revolver_avail_usd": 500_000_000.0,
                "buyer_debt_capacity_at_275x_usd": 500_000_000.0,
                "buyer_pf_net_debt_to_ebitda": 3.50,
            },
        )
        ev = extract_eval(api_client.post("/api/scoops/evaluate", json=payload).json())
        assert ev["gate_status"] == "REJECTED"
        assert "G3_" in str(ev["rejection_code"])


# ---------------------------------------------------------------------------
# F15: Gate 4 — Antitrust, CFIUS & Duration Tiers — 5 cases
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "case_id",
    [
        "duration_tiers_a_b_c_change_d_pin",
        "number_1_vs_2_overlap_rejected",
        "horizontal_share_above_30pct_rejected",
        "cfius_risk_rejected",
        "buyer_vote_adds_50bps_to_d_pin",
    ],
)
def test_f15_gate4_antitrust_cfius_duration(case_id: str, api_client: Any) -> None:
    if case_id == "duration_tiers_a_b_c_change_d_pin":
        d_a = extract_eval(api_client.post("/api/scoops/evaluate", json=make_eval_payload("ACME", deal_id="g4_a", antitrust={"duration_tier": "A"})).json())["d_pin"]
        d_b = extract_eval(api_client.post("/api/scoops/evaluate", json=make_eval_payload("ACME", deal_id="g4_b", antitrust={"duration_tier": "B"})).json())["d_pin"]
        d_c = extract_eval(api_client.post("/api/scoops/evaluate", json=make_eval_payload("ACME", deal_id="g4_c", antitrust={"duration_tier": "C"}, market={"p_live": 38.0, "p_session_low": 38.0})).json())["d_pin"]
        assert d_a < d_b < d_c
        assert_close(d_b, oracle_d_pin(0.0450, 0.0320, 18.5, 0.45))
    elif case_id == "number_1_vs_2_overlap_rejected":
        ev = extract_eval(api_client.post("/api/scoops/evaluate", json=make_eval_payload("ACME", antitrust={"is_number_1_vs_number_2_horizontal_overlap": True})).json())
        assert ev["gate_status"] == "REJECTED"
        assert "G4_" in str(ev["rejection_code"])
    elif case_id == "horizontal_share_above_30pct_rejected":
        ev = extract_eval(api_client.post("/api/scoops/evaluate", json=make_eval_payload("ACME", antitrust={"horizontal_us_share": 0.35})).json())
        assert ev["gate_status"] == "REJECTED"
    elif case_id == "cfius_risk_rejected":
        ev = extract_eval(api_client.post("/api/scoops/evaluate", json=make_eval_payload("ACME", antitrust={"has_cfius_risk": True})).json())
        assert ev["gate_status"] == "REJECTED"
    elif case_id == "buyer_vote_adds_50bps_to_d_pin":
        d0 = extract_eval(api_client.post("/api/scoops/evaluate", json=make_eval_payload("ACME", deal_id="bv_0", antitrust={"duration_tier": "B", "buyer_vote_required": 0})).json())["d_pin"]
        d1 = extract_eval(api_client.post("/api/scoops/evaluate", json=make_eval_payload("ACME", deal_id="bv_1", antitrust={"duration_tier": "B", "buyer_vote_required": 1})).json())["d_pin"]
        assert_close(d1 - d0, 0.0050)


# ---------------------------------------------------------------------------
# F16: Gate 5A Forensics (N_dil, 1.5% Guard, ND_strict, Dual Matrix) — 5 cases
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "case_id",
    [
        "n_dil_tsm_options_reconciled",
        "bwin_1_5pct_convert_makewhole_guard",
        "gpn_float_strip_nd_strict",
        "ash_ambiguous_usd_flags_misread_and_selects_eqv",
        "bmbl_eqv_usd_flags_misread_opportunity",
    ],
)
def test_f16_gate5a_sec_forensics_and_dual_matrix(
    case_id: str, seed_deals_by_ticker: dict[str, dict[str, Any]], api_client: Any
) -> None:
    if case_id == "n_dil_tsm_options_reconciled":
        resp = api_client.post(
            "/api/forensics/calculate",
            json={
                "ticker": "ACME",
                "quote_basis": "PER_SHARE",
                "p_raw_per_share": 50.0,
                "p_unaffected": 40.0,
                "p_live": 43.0,
                "unaffected_mcap_usd": 4_000_000_000.0,
                "forensics_override": {
                    "n_basic": 98_000_000.0,
                    "n_rsu_psu": 2_000_000.0,
                    "option_tranches": [{"shares": 10_000_000.0, "strike_price": 25.0}],
                },
            },
        )
        assert resp.status_code == 200
        f = resp.json()["forensics_result"]
        # TSM at 50: 10M * (50 - 25)/50 = 5M net shares -> 98M + 2M + 5M = 105M
        assert_close(f["n_options_tsm"], 5_000_000.0, tol=1.0)
        assert_close(f["n_dil"], 105_000_000.0, tol=1.0)
    elif case_id == "bwin_1_5pct_convert_makewhole_guard":
        bwin = json.loads(json.dumps(seed_deals_by_ticker["BWIN"]["evaluation_request"]))
        ev = extract_eval(api_client.post("/api/scoops/evaluate", json=bwin).json())
        f = ev.get("forensics_result") or ev
        assert _find_in_dict(f, "makewhole_guard_applied") is True
        # 108M + 2.5M + 4M*(48-30)/48 (1.5M) + 3M = 115M base; * 1.015 = 116.725M
        assert_close(_find_in_dict(f, "n_dil"), 115_000_000.0 * 1.015, tol=1.0)
    elif case_id == "gpn_float_strip_nd_strict":
        resp = api_client.post(
            "/api/forensics/calculate",
            json={
                "ticker": "GPN",
                "quote_basis": "EV_USD",
                "headline_amount_usd": 47_500_000_000.0,
                "p_unaffected": 85.72,
                "p_live": 96.84,
                "unaffected_mcap_usd": 22_730_000_000.0,
                "forensics_override": {
                    "n_basic": 263_000_000.0,
                    "n_rsu_psu": 2_163_000.0,
                    "d_par": 21_912_337_000.0,
                    "c_total_cash_and_equivalents": 5_570_261_000.0,
                    "c_settlement_float": 4_280_900_000.0,
                },
            },
        )
        assert resp.status_code == 200
        f = resp.json()["forensics_result"]
        # Unrestricted = 5570.261M - 4280.9M = 1289.361M; ND_strict = 21912.337M - 1289.361M = 20622.976M
        assert_close(f["c_settlement_float"], 4_280_900_000.0, tol=1.0)
        assert_close(f["nd_strict"], 20_622_976_000.0, tol=1.0)
    elif case_id == "ash_ambiguous_usd_flags_misread_and_selects_eqv":
        ash = json.loads(json.dumps(seed_deals_by_ticker["ASH"]["evaluation_request"]))
        ev = extract_eval(api_client.post("/api/scoops/evaluate", json=ash).json())
        f = ev.get("forensics_result") or ev
        assert _find_in_dict(f, "misread_flag") == "ACCOUNTING_MISREAD_OPPORTUNITY"
        assert_close(_find_in_dict(f, "p_if_eqv"), 80.0, tol=1e-4)
        assert_close(_find_in_dict(f, "p_if_ev"), 50.0, tol=1e-4)
    elif case_id == "bmbl_eqv_usd_flags_misread_opportunity":
        bmbl = json.loads(json.dumps(seed_deals_by_ticker["BMBL"]["evaluation_request"]))
        ev = extract_eval(api_client.post("/api/scoops/evaluate", json=bmbl).json())
        f = ev.get("forensics_result") or ev
        assert _find_in_dict(f, "misread_flag") == "ACCOUNTING_MISREAD_OPPORTUNITY"
        assert_close(_find_in_dict(f, "p_if_eqv"), 1_500_000_000.0 / 170_068_000.0, tol=1e-4)


# ---------------------------------------------------------------------------
# F17: Gate 5B & 5C Closed-Form Math — 5 cases
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "case_id",
    [
        "p_adj_types_1_2_3_4",
        "s_arb_d_pin_p_pin_p_break_exact",
        "closed_form_l1_l2_l3_exact",
        "p_star_at_l1_equals_p_max_star",
        "ash_l1_below_market_low_skipped",
    ],
)
def test_f17_gate5b_5c_closed_form_math(
    case_id: str, seed_deals_by_ticker: dict[str, dict[str, Any]], api_client: Any
) -> None:
    if case_id == "p_adj_types_1_2_3_4":
        # Type I
        ev1 = extract_eval(api_client.post("/api/scoops/evaluate", json=make_eval_payload("ACME")).json())
        assert_close(ev1["p_adj"], 50.0 * 0.995)
        # Type II (EqV)
        p2 = make_eval_payload("ACME", valuation={"quote_basis": "EQV_USD", "headline_amount_usd": 5_000_000_000.0})
        ev2 = extract_eval(api_client.post("/api/scoops/evaluate", json=p2).json())
        assert_close(ev2["p_adj"], (5_000_000_000.0 / 100_000_000.0) * 0.985)
        # Type III (EV)
        p3 = make_eval_payload("ACME", valuation={"quote_basis": "EV_USD", "headline_amount_usd": 5_250_000_000.0})
        ev3 = extract_eval(api_client.post("/api/scoops/evaluate", json=p3).json())
        nd = 250_000_000.0  # d_par 500M - c 250M
        eqv_val = 5_250_000_000.0 - nd
        exp3 = (eqv_val / 100_000_000.0) * (1.0 - 0.0150 - 0.0350 * (5_250_000_000.0 / eqv_val))
        assert_close(ev3["p_adj"], exp3)
        # Type IV (Range) with ND_strict=250M > 0 applies leverage-scaled haircut, and with ND_strict=0 applies 1.50% leakage
        p4 = make_eval_payload("ACME", deal_id="padj_t4_lev", valuation={"quote_basis": "RANGE_PER_SHARE", "v_low": 48.0, "v_high": 56.0})
        ev4 = extract_eval(api_client.post("/api/scoops/evaluate", json=p4).json())
        v25 = 0.75 * 48.0 + 0.25 * 56.0  # 50.0
        eqv_t4 = v25 * 100_000_000.0
        assert_close(ev4["p_adj"], v25 * (1.0 - 0.0150 - 0.0350 * ((eqv_t4 + 250_000_000.0) / eqv_t4)))
        p4_unlev = make_eval_payload("ACME", deal_id="padj_t4_unlev", valuation={"quote_basis": "RANGE_PER_SHARE", "v_low": 48.0, "v_high": 56.0}, forensics={"d_par": 0.0, "c_unrestricted_corp": 0.0})
        ev4_unlev = extract_eval(api_client.post("/api/scoops/evaluate", json=p4_unlev).json())
        assert_close(ev4_unlev["p_adj"], v25 * 0.985)
    elif case_id == "s_arb_d_pin_p_pin_p_break_exact":
        payload = make_eval_payload(
            "ACME",
            market={"p_unaffected": 40.0, "sector_etf_now": 1.05, "sector_etf_unaffected": 1.00, "y_div_current": 0.02},
            macro={"vix": 24.0, "hy_oas_pct": 0.0400, "hy_oas_5d_chg_bps": 10.0, "r_f_pct": 0.0450},
            antitrust={"duration_tier": "B", "buyer_vote_required": 0},
        )
        ev = extract_eval(api_client.post("/api/scoops/evaluate", json=payload).json())
        exp_d = oracle_d_pin(0.0450, 0.0400, 24.0, 0.45, y_div_current=0.02)
        exp_p_pin = (50.0 * 0.995) * (1.0 - exp_d)
        exp_p_break = 40.0 * 1.05
        assert_close(ev["d_pin"], exp_d)
        assert_close(ev["p_pin"], exp_p_pin)
        assert_close(ev["p_break"], exp_p_break)
    elif case_id == "closed_form_l1_l2_l3_exact":
        ev = extract_eval(api_client.post("/api/scoops/evaluate", json=make_eval_payload("ACME")).json())
        exp_d = oracle_d_pin(0.0450, 0.0320, 18.5, 0.45)
        exp_p_pin = (50.0 * 0.995) * (1.0 - exp_d)
        l1, l2, l3 = oracle_ladders(exp_p_pin, 40.0, 0.72, 0.0450)
        assert_close(ev["l1_final"], l1)
        assert_close(ev["l2_final"], l2)
        assert_close(ev["l3_final"], l3)
    elif case_id == "p_star_at_l1_equals_p_max_star":
        ev = extract_eval(api_client.post("/api/scoops/evaluate", json=make_eval_payload("ACME", market={"p_unaffected": 30.0, "p_live": 40.0, "p_session_low": 39.5})).json())
        assert_close(ev["p_star_l1"], 0.72)
        assert_close(ev["p_star_spot"], oracle_p_star(40.0, ev["p_pin"], ev["p_break"], 0.0450))
    elif case_id == "ash_l1_below_market_low_skipped":
        ash = json.loads(json.dumps(seed_deals_by_ticker["ASH"]["evaluation_request"]))
        ev = extract_eval(api_client.post("/api/scoops/evaluate", json=ash).json())
        assert ev["gate_status"] == "SKIPPED_MARKET_LOW"
        assert ev["l1_final"] < 73.00


# ---------------------------------------------------------------------------
# F18: Order Lifecycle — Velocity Breaker, Clocks & 48h Exit — 5 cases
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "case_id",
    [
        "open_initializes_track_clocks",
        "exclusivity_extends_2a_from_t5_to_t8",
        "normal_l1_l2_fill_keeps_breaker_unpaused",
        "rapid_l1_l2_fill_under_120s_pauses_l3",
        "poll_8k_generates_exact_48h_exit_ticket",
    ],
)
def test_f18_order_lifecycle_breaker_clocks_48h_exit(
    case_id: str, mock_external_feeds: Any, api_client: Any
) -> None:
    def _open_acme(deal_id: str) -> str:
        assert api_client.post("/api/scoops/evaluate", json=make_eval_payload("ACME", deal_id=deal_id)).status_code == 200
        r = api_client.post("/api/positions/open", json={"deal_id": deal_id})
        assert r.status_code in (200, 201)
        return str(_find_in_dict(r.json(), "position_id"))

    if case_id == "open_initializes_track_clocks":
        pos_id = _open_acme("lc_clk_1")
        pos = api_client.get("/api/positions").json()["positions"][0]
        assert pos["position_id"] == pos_id
        assert pos["clock_days"] == 5
    elif case_id == "exclusivity_extends_2a_from_t5_to_t8":
        pos_id = _open_acme("lc_excl_1")
        r = api_client.post(f"/api/positions/{pos_id}/exclusivity", json={"exclusivity_pr_confirmed": True, "notes": "Signed 3-day exclusivity PR"})
        assert r.status_code == 200
        assert _find_in_dict(r.json(), "clock_days") == 8
    elif case_id == "normal_l1_l2_fill_keeps_breaker_unpaused":
        pos_id = _open_acme("lc_norm_1")
        assert api_client.post(f"/api/positions/{pos_id}/fill", json={"tranche": "L1", "price": 45.0, "shares": 2100, "filled_at_utc": "2026-11-10T15:00:00Z"}).status_code == 200
        r2 = api_client.post(f"/api/positions/{pos_id}/fill", json={"tranche": "L2", "price": 44.0, "shares": 1295, "filled_at_utc": "2026-11-10T15:05:00Z"})
        assert r2.status_code == 200
        assert _find_in_dict(r2.json(), "velocity_breaker_paused") is False
    elif case_id == "rapid_l1_l2_fill_under_120s_pauses_l3":
        pos_id = _open_acme("lc_fast_1")
        assert api_client.post(f"/api/positions/{pos_id}/fill", json={"tranche": "L1", "price": 45.0, "shares": 2100, "filled_at_utc": "2026-11-10T15:00:00Z"}).status_code == 200
        r2 = api_client.post(f"/api/positions/{pos_id}/fill", json={"tranche": "L2", "price": 44.0, "shares": 1295, "filled_at_utc": "2026-11-10T15:01:00Z"})
        assert r2.status_code == 200
        assert _find_in_dict(r2.json(), "velocity_breaker_paused") is True
    elif case_id == "poll_8k_generates_exact_48h_exit_ticket":
        mock_external_feeds.enable_8k_da_tickers.add("ACME")
        pos_id = _open_acme("lc_8k_1")
        r = api_client.post(
            f"/api/positions/{pos_id}/poll-8k",
            json={"force_refresh": True, "p_8k_override": 50.0, "d_pin_actual_override": 0.0300, "simulate_da_detected": True},
        )
        assert r.status_code == 200
        body = r.json()
        h1 = _find_in_dict(body, "exit_half1_price", "half_1_price")
        h2 = _find_in_dict(body, "exit_half2_price", "half_2_price")
        walk = body.get("exit_ticket", {}).get("mandatory_walkdown_et_label") or _find_in_dict(body, "mandatory_walkdown_et_label", "mandatory_walkdown_et")
        assert_close(h1, 50.0 * (1.0 - 0.0300))
        assert_close(h2, min(50.0, 50.0 * (1.0 - 0.0300 + 0.0035)))
        assert "15:50" in str(walk)


# ---------------------------------------------------------------------------
# F19: Regression Suite Health (Fast Scoped Checks, NO Recursive make test) — 5 cases
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "case_id",
    [
        "existing_unit_test_files_present",
        "m1_unit_test_file_passes_isolated",
        "math_unit_test_collects_cleanly",
        "gates_unit_test_collects_cleanly",
        "backtest_unit_test_collects_cleanly",
    ],
)
def test_f19_regression_suite_health(case_id: str, isolated_db_path: Path) -> None:
    if case_id == "existing_unit_test_files_present":
        for fname in (
            "test_closed_form_pstar_and_ladders.py",
            "test_ev_eqv_and_sec_float_reconciliation.py",
            "test_gates_and_dec6_23_5_guards.py",
            "test_control_universe_backtest.py",
            "test_m1_config_and_db.py",
        ):
            assert (ARB_CANNON_ROOT / "tests" / fname).exists()
    elif case_id == "m1_unit_test_file_passes_isolated":
        res = run_cli(
            [sys.executable, "-m", "pytest", "tests/test_m1_config_and_db.py", "-k", "rules", "-q"],
            env_overrides={"ARB_CANNON_DB_PATH": str(isolated_db_path)},
        )
        assert res.returncode == 0, res.stdout + res.stderr
    else:
        target_map = {
            "math_unit_test_collects_cleanly": "tests/test_closed_form_pstar_and_ladders.py",
            "gates_unit_test_collects_cleanly": "tests/test_gates_and_dec6_23_5_guards.py",
            "backtest_unit_test_collects_cleanly": "tests/test_control_universe_backtest.py",
        }
        res = run_cli([sys.executable, "-m", "pytest", target_map[case_id], "--collect-only", "-q"])
        assert res.returncode == 0, res.stdout + res.stderr


# ---------------------------------------------------------------------------
# F20: SEC EDGAR Collector & 8-K Item 1.01 Poller — 5 cases
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "case_id",
    [
        "sec_forensics_fetches_and_persists_offline",
        "sec_requests_carry_compliant_user_agent",
        "sec_rate_cap_and_cache_avoid_excess_burst",
        "poll_8k_detects_item_101_da_from_efts_submissions",
        "sec_outage_falls_back_to_collector_cache",
    ],
)
def test_f20_sec_edgar_collector_and_8k_poller(
    case_id: str, mock_external_feeds: Any, monkeypatch: pytest.MonkeyPatch, isolated_db_path: Path, api_client: Any
) -> None:
    if case_id == "sec_forensics_fetches_and_persists_offline":
        r = api_client.post(
            "/api/forensics/calculate",
            json={"ticker": "ACME", "quote_basis": "PER_SHARE", "p_raw_per_share": 50.0, "force_refresh": True},
        )
        assert r.status_code == 200
        assert r.json()["forensics_result"]["n_basic"] == pytest.approx(100_000_000.0)
        assert any("sec.gov" in entry["url"] for entry in mock_external_feeds.http_log)
    elif case_id == "sec_requests_carry_compliant_user_agent":
        api_client.post(
            "/api/forensics/calculate",
            json={"ticker": "ACME", "quote_basis": "PER_SHARE", "p_raw_per_share": 50.0, "force_refresh": True},
        )
        sec_reqs = [e for e in mock_external_feeds.http_log if "sec.gov" in e["url"]]
        assert len(sec_reqs) >= 1
        for req in sec_reqs:
            ua = req["headers"].get("user-agent", "")
            assert len(ua) >= 5 and "mozilla" not in ua.lower()
    elif case_id == "sec_rate_cap_and_cache_avoid_excess_burst":
        for _ in range(5):
            r = api_client.post(
                "/api/forensics/calculate",
                json={"ticker": "ACME", "quote_basis": "PER_SHARE", "p_raw_per_share": 50.0, "force_refresh": False},
            )
            assert r.status_code == 200
        sec_reqs = [e for e in mock_external_feeds.http_log if "companyfacts" in e["url"]]
        assert len(sec_reqs) <= 2  # cached after first hit
    elif case_id == "poll_8k_detects_item_101_da_from_efts_submissions":
        assert api_client.post("/api/scoops/evaluate", json=make_eval_payload("ACME", deal_id="da_poll_1")).status_code == 200
        pos_id = _find_in_dict(api_client.post("/api/positions/open", json={"deal_id": "da_poll_1"}).json(), "position_id")
        mock_external_feeds.enable_8k_da_tickers.add("ACME")
        r = api_client.post(f"/api/positions/{pos_id}/poll-8k", json={"force_refresh": True, "p_8k_override": 50.0})
        assert r.status_code == 200
        assert _find_in_dict(r.json(), "da_8k_detected_at", "da_detected") is not None
    elif case_id == "sec_outage_falls_back_to_collector_cache":
        monkeypatch.setattr("time.sleep", lambda _s: None)
        # Warm cache first
        assert api_client.post("/api/forensics/calculate", json={"ticker": "ACME", "quote_basis": "PER_SHARE", "p_raw_per_share": 50.0, "force_refresh": True}).status_code == 200
        mock_external_feeds.sec_outage_status = 503
        r2 = api_client.post("/api/forensics/calculate", json={"ticker": "ACME", "quote_basis": "PER_SHARE", "p_raw_per_share": 50.0, "force_refresh": True})
        assert r2.status_code == 200
        assert r2.json()["forensics_result"]["n_basic"] == pytest.approx(100_000_000.0)


# ---------------------------------------------------------------------------
# F21: FRED & yfinance Macro/Market Collector — 5 cases
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "case_id",
    [
        "macro_refresh_parses_fred_and_vix_and_persists",
        "macro_computes_5d_hy_oas_widening_bps",
        "fred_outage_falls_back_cleanly",
        "yfinance_outage_falls_back_cleanly",
        "fred_trailing_dot_and_nan_skipped",
    ],
)
def test_f21_fred_yfinance_macro_collector(
    case_id: str, mock_external_feeds: Any, monkeypatch: pytest.MonkeyPatch, isolated_db_path: Path, api_client: Any
) -> None:
    if case_id == "macro_refresh_parses_fred_and_vix_and_persists":
        r = api_client.post("/api/macro/refresh", json={"force_refresh": True})
        assert r.status_code == 200
        snap = r.json()
        assert_close(snap["vix"], 18.5, tol=1e-4)
        assert_close(snap["hy_oas_pct"], 0.0320, tol=1e-4)
        assert query_sqlite(isolated_db_path, "SELECT COUNT(*) AS n FROM macro_snapshots")[0]["n"] >= 1
    elif case_id == "macro_computes_5d_hy_oas_widening_bps":
        mock_external_feeds.hy_oas_series_pct_points = [
            ("2026-10-01", 3.00),
            ("2026-10-02", 3.10),
            ("2026-10-05", 3.20),
            ("2026-10-06", 3.30),
            ("2026-10-07", 3.45),
            ("2026-10-08", 3.65),
        ]
        r = api_client.post("/api/macro/refresh", json={"force_refresh": True})
        assert r.status_code == 200
        snap = r.json()
        assert_close(snap["hy_oas_5d_chg_bps"], 65.0, tol=0.5)
        assert snap["stress_active"] is True
    elif case_id == "fred_outage_falls_back_cleanly":
        monkeypatch.setattr("time.sleep", lambda _s: None)
        assert api_client.post("/api/macro/refresh", json={"force_refresh": True}).status_code == 200
        mock_external_feeds.fred_outage_status = "timeout"
        r = api_client.post("/api/macro/refresh", json={"force_refresh": True})
        assert r.status_code == 200
        assert r.json()["hy_oas_pct"] > 0.0
    elif case_id == "yfinance_outage_falls_back_cleanly":
        monkeypatch.setattr("time.sleep", lambda _s: None)
        assert api_client.post("/api/macro/refresh", json={"force_refresh": True}).status_code == 200
        mock_external_feeds.yfinance_outage = True
        r = api_client.post("/api/macro/refresh", json={"force_refresh": True})
        assert r.status_code == 200
        assert r.json()["vix"] > 0.0
    elif case_id == "fred_trailing_dot_and_nan_skipped":
        mock_external_feeds.fred_trailing_dot_nan = True
        r = api_client.post("/api/macro/refresh", json={"force_refresh": True})
        assert r.status_code == 200
        assert_close(r.json()["hy_oas_pct"], 0.0320, tol=1e-4)


# ---------------------------------------------------------------------------
# F22: Wire RSS & Paste/JSON Scoop Ingestor — 5 cases
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "case_id",
    [
        "wire_parses_prnewswire_and_sec_8k",
        "globenewswire_403_degrades_gracefully",
        "evaluate_accepts_pasted_tier1_headline",
        "evaluate_accepts_structured_json_scoop",
        "wire_serves_cached_items_when_rss_offline",
    ],
)
def test_f22_wire_rss_and_scoop_ingestor(
    case_id: str, mock_external_feeds: Any, api_client: Any
) -> None:
    if case_id == "wire_parses_prnewswire_and_sec_8k":
        r = api_client.get("/api/wire?refresh=true")
        assert r.status_code == 200
        items = r.json()["items"]
        assert len(items) >= 2
    elif case_id == "globenewswire_403_degrades_gracefully":
        mock_external_feeds.rss_globenewswire_status = 403
        r = api_client.get("/api/wire?refresh=true")
        assert r.status_code == 200
        assert len(r.json()["items"]) >= 1
    elif case_id == "evaluate_accepts_pasted_tier1_headline":
        r = api_client.post(
            "/api/scoops/evaluate",
            json={
                "ticker": "ACME",
                "source_outlet": "WSJ",
                "headline": "WSJ: Alpha Strategic in advanced talks to buy ACME for $50/sh cash",
                "raw_text": "Two-way talks nearing a deal within days.",
                "eval_timestamp_utc": "2026-11-10T15:00:00Z",
            },
        )
        assert r.status_code == 200
        assert extract_eval(r.json())["ticker"] == "ACME"
    elif case_id == "evaluate_accepts_structured_json_scoop":
        r = api_client.post("/api/scoops/evaluate", json=make_eval_payload("ACME"))
        assert r.status_code == 200
        assert extract_eval(r.json())["gate_status"] == "PASS"
    elif case_id == "wire_serves_cached_items_when_rss_offline":
        assert api_client.get("/api/wire?refresh=true").status_code == 200
        mock_external_feeds.rss_prnewswire_status = 503
        mock_external_feeds.rss_sec_8k_status = 503
        r = api_client.get("/api/wire?refresh=false")
        assert r.status_code == 200
        assert len(r.json()["items"]) >= 1


# ---------------------------------------------------------------------------
# F23: 17-Ticker Control Universe Seed (make seed) — 5 cases
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "case_id",
    [
        "make_seed_populates_17_deals_and_ledger",
        "cli_seed_json_reports_17_deals",
        "make_seed_is_idempotent",
        "seed_populates_macro_baseline",
        "all_17_tickers_present_in_deals",
    ],
)
def test_f23_control_universe_seed_cli(
    case_id: str, isolated_db_path: Path, seed_deals_by_ticker: dict[str, dict[str, Any]]
) -> None:
    env = {"ARB_CANNON_DB_PATH": str(isolated_db_path)}
    if case_id == "make_seed_populates_17_deals_and_ledger":
        res = run_cli(["make", "seed"], env_overrides=env)
        assert res.returncode == 0, res.stderr
        assert query_sqlite(isolated_db_path, "SELECT COUNT(*) AS n FROM deals")[0]["n"] == 17
        assert query_sqlite(isolated_db_path, "SELECT COUNT(*) AS n FROM backtest_ledger")[0]["n"] == 17
    elif case_id == "cli_seed_json_reports_17_deals":
        res = run_cli([sys.executable, "-m", "arb_cannon.engine.ledger_backtest", "--seed", "--json"], env_overrides=env)
        assert res.returncode == 0, res.stderr
        data = json.loads(res.stdout)
        assert data["summary"]["total_deals"] == 17
    elif case_id == "make_seed_is_idempotent":
        assert run_cli(["make", "seed"], env_overrides=env).returncode == 0
        assert run_cli(["make", "seed"], env_overrides=env).returncode == 0
        assert query_sqlite(isolated_db_path, "SELECT COUNT(*) AS n FROM deals")[0]["n"] == 17
        assert query_sqlite(isolated_db_path, "SELECT COUNT(*) AS n FROM backtest_ledger")[0]["n"] == 17
    elif case_id == "seed_populates_macro_baseline":
        assert run_cli(["make", "seed"], env_overrides=env).returncode == 0
        assert query_sqlite(isolated_db_path, "SELECT COUNT(*) AS n FROM macro_snapshots")[0]["n"] >= 1
    elif case_id == "all_17_tickers_present_in_deals":
        assert run_cli(["make", "seed"], env_overrides=env).returncode == 0
        db_tickers = {r["ticker"] for r in query_sqlite(isolated_db_path, "SELECT ticker FROM deals")}
        assert db_tickers == set(seed_deals_by_ticker.keys())


# ---------------------------------------------------------------------------
# F24: Full-Denominator Backtest Engine — 5 cases
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "case_id",
    [
        "control_universe_endpoint_returns_17_full_denominator",
        "control_universe_includes_oos_breakeven_ev_sgov",
        "post_backtest_run_persists_run_id",
        "live_deals_appear_in_full_denominator_deals_list",
        "rejected_and_skipped_do_not_inflate_traded_hit_rate",
    ],
)
def test_f24_full_denominator_backtest_engine(
    case_id: str, isolated_db_path: Path, api_client: Any
) -> None:
    if case_id == "control_universe_endpoint_returns_17_full_denominator":
        r = api_client.get("/api/backtest/control-universe")
        assert r.status_code == 200
        summary = r.json()["summary"]
        assert summary["total_deals"] == 17
        assert summary["filled_count"] + summary["skipped_count"] + summary["rejected_count"] == 17
    elif case_id == "control_universe_includes_oos_breakeven_ev_sgov":
        body = api_client.get("/api/backtest/control-universe").json()
        summary = body["summary"]
        for key in ("oos_hit_rate_traded", "break_even_hit_rate", "total_realized_pnl_usd", "total_expected_ev_usd"):
            assert key in summary
        assert _find_in_dict(body, "sgov_benchmark_usd", "total_sgov_opportunity_cost_usd") is not None
    elif case_id == "post_backtest_run_persists_run_id":
        r = api_client.post("/api/backtest/run", json={"run_id": "e2e_run_99", "persist": True, "include_live_deals": False})
        assert r.status_code == 200
        assert query_sqlite(isolated_db_path, "SELECT COUNT(*) AS n FROM backtest_ledger WHERE run_id='e2e_run_99'")[0]["n"] == 17
    elif case_id == "live_deals_appear_in_full_denominator_deals_list":
        assert api_client.post("/api/scoops/evaluate", json=make_eval_payload("ACME", deal_id="fd_ok")).status_code == 200
        assert api_client.post("/api/scoops/evaluate", json=make_eval_payload("TEST", deal_id="fd_rej", wire={"source_outlet": "BETAVILLE", "confirms_two_way_talks": False})).status_code == 200
        deals = api_client.get("/api/deals").json()["deals"]
        ids = {d["deal_id"] for d in deals}
        assert {"fd_ok", "fd_rej"}.issubset(ids)
    elif case_id == "rejected_and_skipped_do_not_inflate_traded_hit_rate":
        summary = api_client.get("/api/backtest/control-universe").json()["summary"]
        assert summary["filled_count"] < summary["total_deals"]
        assert 0.0 <= summary["oos_hit_rate_traded"] <= 1.0


# ---------------------------------------------------------------------------
# F25: Control Universe 17-Ticker Deterministic Outcomes — 5 grouped cases
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "group_tickers",
    [
        ("PTC", "SGRY", "BMBL", "QGEN"),
        ("BWIN", "INSM"),
        ("ASH",),
        ("GPN", "BILL", "LIND", "ZS", "KNTK"),
        ("CART", "RYTM", "TSLA", "RSSS", "TSQ"),
    ],
)
def test_f25_control_universe_17_ticker_outcomes(
    group_tickers: tuple[str, ...],
    seed_deals_by_ticker: dict[str, dict[str, Any]],
    api_client: Any,
) -> None:
    for tk in group_tickers:
        entry = seed_deals_by_ticker[tk]
        meta = entry["control_meta"]
        req = json.loads(json.dumps(entry["evaluation_request"]))
        ev = extract_eval(api_client.post("/api/scoops/evaluate", json=req).json())
        assert ev["gate_status"] == meta["expected_gate_status"], tk
        assert ev["outcome_status"] == meta["expected_outcome_status"], tk
        assert ev["track"] == meta["expected_track"], tk
        if meta["expected_rejection_code"] is not None:
            assert ev["rejection_code"] == meta["expected_rejection_code"], tk
        assert ev["adverse_selection_warning"] is meta["expected_dec6_warning"], tk


# ---------------------------------------------------------------------------
# F26: FastAPI HTTP Validation & Safety — 5 cases
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "case_id",
    [
        "scoops_evaluate_goog_422",
        "forensics_calculate_googl_422",
        "invalid_json_body_422",
        "unknown_position_id_404",
        "empty_deals_and_positions_200",
    ],
)
def test_f26_fastapi_http_validation_and_safety(case_id: str, api_client: Any) -> None:
    if case_id == "scoops_evaluate_goog_422":
        r = api_client.post("/api/scoops/evaluate", json=make_eval_payload("GOOG"))
        assert r.status_code == 422
    elif case_id == "forensics_calculate_googl_422":
        r = api_client.post("/api/forensics/calculate", json={"ticker": "GOOGL", "quote_basis": "PER_SHARE", "p_raw_per_share": 180.0})
        assert r.status_code == 422
    elif case_id == "invalid_json_body_422":
        r = api_client.post("/api/scoops/evaluate", content="{not-json", headers={"Content-Type": "application/json"})
        assert r.status_code == 422
    elif case_id == "unknown_position_id_404":
        r = api_client.post("/api/positions/does-not-exist/fill", json={"tranche": "L1", "price": 50.0, "shares": 100})
        assert r.status_code == 404
    elif case_id == "empty_deals_and_positions_200":
        assert api_client.get("/api/deals").status_code == 200
        assert api_client.get("/api/positions").status_code == 200


# ---------------------------------------------------------------------------
# F27: Dark-Mode Institutional UI (Tabs 1, 2, 3) — 5 cases
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "case_id",
    [
        "root_html_200",
        "html_contains_tabs_1_2_3",
        "html_contains_dark_mode_and_dec6_badge",
        "static_app_js_returns_200",
        "html_has_zero_broker_order_controls",
    ],
)
def test_f27_dark_mode_ui_tabs_1_2_3(case_id: str, api_client: Any) -> None:
    if case_id == "root_html_200":
        r = api_client.get("/")
        assert r.status_code == 200
        assert "text/html" in r.headers.get("content-type", "")
    elif case_id == "html_contains_tabs_1_2_3":
        html = api_client.get("/").text.lower()
        assert "forensic" in html or "scoop" in html
        assert "position" in html or "8-k" in html
        assert "denominator" in html or "control" in html
    elif case_id == "html_contains_dark_mode_and_dec6_badge":
        html = api_client.get("/").text.lower()
        assert "dark" in html or "#0" in html or "--bg" in html
        assert "23/5" in html or "adverse" in html
    elif case_id == "static_app_js_returns_200":
        r = api_client.get("/static/app.js")
        assert r.status_code == 200
        assert len(r.text) > 100
    elif case_id == "html_has_zero_broker_order_controls":
        html = api_client.get("/").text.lower()
        for bad in ("submit-order", "place-broker-order", "alpaca", "ibkr"):
            assert bad not in html


# ---------------------------------------------------------------------------
# F28: Port 8088 Cutover & Live Smoke Readiness — 5 cases
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "case_id",
    [
        "makefile_defaults_port_8088",
        "check_port_fails_when_occupied",
        "health_reports_port_8088_not_8000",
        "readme_documents_8088_and_preserves_8000",
        "prod_db_never_modified_by_e2e_tests",
    ],
)
def test_f28_port_8088_cutover_and_smoke(case_id: str, api_client: Any) -> None:
    if case_id == "makefile_defaults_port_8088":
        mk = (ARB_CANNON_ROOT / "Makefile").read_text(encoding="utf-8")
        assert re.search(r"PORT\s*\?=\s*8088", mk)
        assert re.search(r"HOST\s*\?=\s*127\.0\.0\.1", mk)
    elif case_id == "check_port_fails_when_occupied":
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            sock.listen(1)
            busy_port = sock.getsockname()[1]
            res = run_cli(["make", "check-port", f"PORT={busy_port}"])
            assert res.returncode != 0
    elif case_id == "health_reports_port_8088_not_8000":
        body = api_client.get("/api/health").json()
        assert body["port"] == 8088
        assert body["port"] != 8000
    elif case_id == "readme_documents_8088_and_preserves_8000":
        readme = (ARB_CANNON_ROOT / "README.md").read_text(encoding="utf-8")
        assert "127.0.0.1:8088" in readme
        assert "8000" in readme
    elif case_id == "prod_db_never_modified_by_e2e_tests":
        assert PROD_DB_PATH.resolve() != Path(
            __import__("os").environ["ARB_CANNON_DB_PATH"]
        ).resolve()
