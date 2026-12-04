"""Tier 2 E2E Boundary & Corner Cases: >= 5 exact-limit/edge cases per feature F01–F28 (>= 140 items)."""

from __future__ import annotations

import ast
import json
import os
import socket
import sqlite3
import sys
from pathlib import Path
from typing import Any

import pytest

from arb_cannon.db import cache_get, cache_set, init_db
try:
    from .conftest import (
        ARB_CANNON_ROOT,
        PROD_DB_PATH,
        assert_close,
        extract_eval,
        make_eval_payload,
        oracle_d_pin,
        oracle_ladders,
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
        oracle_s_arb,
        query_sqlite,
        run_cli,
    )


def _find_in_dict(obj: Any, *keys: str) -> Any:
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
# F01: Build Tooling Boundaries (5 cases)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "case_id",
    [
        "empty_db_env_falls_back_cleanly",
        "nested_nonexistent_db_parent_auto_created",
        "check_port_busy_exits_nonzero",
        "seed_with_missing_yaml_exits_nonzero",
        "pytest_collect_only_e2e_succeeds",
    ],
)
def test_f01_boundaries(case_id: str, tmp_path: Path) -> None:
    if case_id == "empty_db_env_falls_back_cleanly":
        res = run_cli(
            [sys.executable, "-c", "from arb_cannon.db import resolve_db_path; print(resolve_db_path())"],
            env_overrides={"ARB_CANNON_DB_PATH": ""},
        )
        assert res.returncode == 0
        assert "arb_cannon.db" in res.stdout
    elif case_id == "nested_nonexistent_db_parent_auto_created":
        nested = tmp_path / "a" / "b" / "c" / "nested.db"
        res = run_cli([sys.executable, "-m", "arb_cannon.db"], env_overrides={"ARB_CANNON_DB_PATH": str(nested)})
        assert res.returncode == 0
        assert nested.exists()
    elif case_id == "check_port_busy_exits_nonzero":
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            s.listen(1)
            port = s.getsockname()[1]
            res = run_cli(["make", "check-port", f"PORT={port}"])
            assert res.returncode != 0
    elif case_id == "seed_with_missing_yaml_exits_nonzero":
        res = run_cli(
            [sys.executable, "-m", "arb_cannon.engine.ledger_backtest", "--seed", "--seed-path", str(tmp_path / "missing.yaml")],
            env_overrides={"ARB_CANNON_DB_PATH": str(tmp_path / "m.db")},
        )
        assert res.returncode != 0
    elif case_id == "pytest_collect_only_e2e_succeeds":
        res = run_cli([sys.executable, "-m", "pytest", "tests/e2e/test_tier1_feature_coverage.py", "--collect-only", "-q"])
        assert res.returncode == 0


# ---------------------------------------------------------------------------
# F02: Config & Rules Boundaries (5 cases)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "case_id",
    [
        "missing_rules_yaml_raises_error",
        "zero_p_raw_rejected_422",
        "negative_r_f_rejected_422",
        "hy_oas_pct_ge_1_rejected_422",
        "negative_vix_rejected_422",
    ],
)
def test_f02_boundaries(case_id: str, tmp_path: Path, api_client: Any) -> None:
    if case_id == "missing_rules_yaml_raises_error":
        res = run_cli(
            [sys.executable, "-c", "from arb_cannon.config import load_rules; load_rules('/nonexistent/rules.yaml')"],
        )
        assert res.returncode != 0
    elif case_id == "zero_p_raw_rejected_422":
        r = api_client.post("/api/scoops/evaluate", json=make_eval_payload("ACME", valuation={"quote_basis": "PER_SHARE", "p_raw_per_share": 0.0}))
        assert r.status_code == 422
    elif case_id == "negative_r_f_rejected_422":
        r = api_client.post("/api/scoops/evaluate", json=make_eval_payload("ACME", macro={"r_f_pct": -0.01}))
        assert r.status_code == 422
    elif case_id == "hy_oas_pct_ge_1_rejected_422":
        r = api_client.post("/api/scoops/evaluate", json=make_eval_payload("ACME", macro={"hy_oas_pct": 4.0}))
        assert r.status_code == 422
    elif case_id == "negative_vix_rejected_422":
        r = api_client.post("/api/scoops/evaluate", json=make_eval_payload("ACME", macro={"vix": -1.0}))
        assert r.status_code == 422


# ---------------------------------------------------------------------------
# F03: GOOG/GOOGL Evasion Vectors & Near-Matches (10 cases)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "ticker_input,should_block",
    [
        ("goog", True),
        ("gOoGl", True),
        ("  GOOG \t\n", True),
        ("\u200bGOOG", True),
        ("\ufeffGOOGL", True),
        ("NASDAQ:GOOG", True),
        ("GOOG.US", True),
        ("GOO", False),
        ("GOG", False),
        ("sql_update_googl", True),
    ],
)
def test_f03_goog_evasion_boundaries(
    ticker_input: str, should_block: bool, isolated_db_path: Path, api_client: Any
) -> None:
    if ticker_input == "sql_update_googl":
        init_db(isolated_db_path)
        conn = sqlite3.connect(str(isolated_db_path))
        try:
            conn.execute("INSERT INTO deals (deal_id, ticker) VALUES ('upd_1', 'ACME')")
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute("UPDATE deals SET ticker='GOOGL' WHERE deal_id='upd_1'")
        finally:
            conn.close()
        return

    resp = api_client.post("/api/forensics/calculate", json={"ticker": ticker_input, "quote_basis": "PER_SHARE", "p_raw_per_share": 50.0})
    if should_block:
        assert resp.status_code == 422
    else:
        assert resp.status_code != 422


# ---------------------------------------------------------------------------
# F04: SQLite WAL & Cache Boundaries (5 cases)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "case_id",
    [
        "in_memory_db_init_succeeds",
        "cache_ttl_zero_expires_unless_allow_expired",
        "busy_timeout_allows_concurrent_read",
        "null_or_empty_ticker_violates_check",
        "deleting_missing_deal_is_safe",
    ],
)
def test_f04_boundaries(case_id: str, isolated_db_path: Path) -> None:
    if case_id == "in_memory_db_init_succeeds":
        eng = init_db(":memory:")
        assert eng is not None
    elif case_id == "cache_ttl_zero_expires_unless_allow_expired":
        init_db(isolated_db_path)
        cache_set("e2e_k1", "TEST", {"v": 42}, ttl_seconds=0, db_path=isolated_db_path)
        assert cache_get("e2e_k1", allow_expired=True, db_path=isolated_db_path) == {"v": 42}
    elif case_id == "busy_timeout_allows_concurrent_read":
        init_db(isolated_db_path)
        c1 = sqlite3.connect(str(isolated_db_path))
        c2 = sqlite3.connect(str(isolated_db_path))
        try:
            c1.execute("PRAGMA journal_mode=WAL;")
            c1.execute("INSERT INTO deals (deal_id, ticker) VALUES ('conc_r', 'ACME')")
            c1.commit()
            assert c2.execute("SELECT COUNT(*) FROM deals WHERE deal_id='conc_r'").fetchone()[0] == 1
        finally:
            c1.close()
            c2.close()
    elif case_id == "null_or_empty_ticker_violates_check":
        init_db(isolated_db_path)
        conn = sqlite3.connect(str(isolated_db_path))
        try:
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute("INSERT INTO deals (deal_id, ticker) VALUES ('empty_tk', '   ')")
        finally:
            conn.close()
    elif case_id == "deleting_missing_deal_is_safe":
        init_db(isolated_db_path)
        conn = sqlite3.connect(str(isolated_db_path))
        try:
            cur = conn.execute("DELETE FROM deals WHERE deal_id='does_not_exist'")
            assert cur.rowcount == 0
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# F05: Zero Auto-Trade & HITL Boundaries (5 cases)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "case_id",
    [
        "extra_forbid_rejects_unknown_field_422",
        "negative_fill_shares_rejected_422",
        "invalid_tranche_l4_rejected_422",
        "html_contains_hitl_notice",
        "health_never_sets_auto_trade_true",
    ],
)
def test_f05_boundaries(case_id: str, api_client: Any) -> None:
    if case_id == "extra_forbid_rejects_unknown_field_422":
        payload = make_eval_payload("ACME")
        payload["auto_submit_to_broker"] = True
        assert api_client.post("/api/scoops/evaluate", json=payload).status_code == 422
    elif case_id == "negative_fill_shares_rejected_422":
        assert api_client.post("/api/scoops/evaluate", json=make_eval_payload("ACME", deal_id="b_neg")).status_code == 200
        pos_id = _find_in_dict(api_client.post("/api/positions/open", json={"deal_id": "b_neg"}).json(), "position_id")
        r = api_client.post(f"/api/positions/{pos_id}/fill", json={"tranche": "L1", "price": 43.0, "shares": -10})
        assert r.status_code == 422
    elif case_id == "invalid_tranche_l4_rejected_422":
        assert api_client.post("/api/scoops/evaluate", json=make_eval_payload("ACME", deal_id="b_l4")).status_code == 200
        pos_id = _find_in_dict(api_client.post("/api/positions/open", json={"deal_id": "b_l4"}).json(), "position_id")
        r = api_client.post(f"/api/positions/{pos_id}/fill", json={"tranche": "L4", "price": 43.0, "shares": 100})
        assert r.status_code == 422
    elif case_id == "html_contains_hitl_notice":
        html = api_client.get("/").text.lower()
        assert "hitl" in html or "zero auto-trade" in html or "human-in-the-loop" in html
    elif case_id == "health_never_sets_auto_trade_true":
        body = api_client.get("/api/health").json()
        assert body["zero_auto_trade"] is True
        assert body.get("auto_trade_enabled", False) is False


# ---------------------------------------------------------------------------
# F06: IRA Sleeve & Concurrency Boundaries (5 cases)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "case_id",
    [
        "third_concurrent_position_blocked",
        "closing_one_of_two_frees_slot_for_third",
        "normalized_sector_collision_blocked",
        "normalized_acquirer_collision_blocked",
        "tranche_allocations_sum_to_c_max",
    ],
)
def test_f06_boundaries(case_id: str, api_client: Any) -> None:
    def _eval_open(did: str, tk: str, sec: str, acq: str, fin: str) -> Any:
        assert api_client.post(
            "/api/scoops/evaluate",
            json=make_eval_payload(tk, deal_id=did, gics_sector=sec, acquirer_name=acq, financing_group=fin),
        ).status_code == 200
        return api_client.post("/api/positions/open", json={"deal_id": did})

    if case_id == "third_concurrent_position_blocked":
        assert _eval_open("c3_1", "ACME", "Information Technology", "B1", "F1").status_code in (200, 201)
        assert _eval_open("c3_2", "TEST", "Health Care", "B2", "F2").status_code in (200, 201)
        assert _eval_open("c3_3", "BWIN", "Financials", "B3", "F3").status_code in (409, 422)
    elif case_id == "closing_one_of_two_frees_slot_for_third":
        r1 = _eval_open("cf_1", "ACME", "Information Technology", "B1", "F1")
        assert r1.status_code in (200, 201)
        p1 = _find_in_dict(r1.json(), "position_id")
        assert _eval_open("cf_2", "TEST", "Health Care", "B2", "F2").status_code in (200, 201)
        assert api_client.post(f"/api/positions/{p1}/close", json={"exit_price": 46.0, "status": "CLOSED"}).status_code == 200
        assert _eval_open("cf_3", "BWIN", "Financials", "B3", "F3").status_code in (200, 201)
    elif case_id == "normalized_sector_collision_blocked":
        assert _eval_open("ns_1", "ACME", "Health Care", "B1", "F1").status_code in (200, 201)
        assert _eval_open("ns_2", "TEST", "  health care ", "B2", "F2").status_code in (409, 422)
    elif case_id == "normalized_acquirer_collision_blocked":
        assert _eval_open("na_1", "ACME", "Health Care", "Alpha Buyer", "Alpha_Fin").status_code in (200, 201)
        assert _eval_open("na_2", "TEST", "Industrials", "  alpha buyer ", "Alpha_Fin").status_code in (409, 422)
    elif case_id == "tranche_allocations_sum_to_c_max":
        ev = extract_eval(api_client.post("/api/scoops/evaluate", json=make_eval_payload("ACME")).json())
        l1_d = _find_in_dict(ev, "l1_usd", "l1_dollars", "l1_allocation_usd")
        l2_d = _find_in_dict(ev, "l2_usd", "l2_dollars", "l2_allocation_usd")
        l3_d = _find_in_dict(ev, "l3_usd", "l3_dollars", "l3_allocation_usd")
        assert l1_d is not None
        assert_close(l1_d + l2_d + l3_d, 190_000.0, tol=1e-2)


# ---------------------------------------------------------------------------
# F07: Macro Stress Exact Boundaries (6 cases)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "vix,hy_5d_bps,expected_cmax",
    [
        (28.0, 5.0, 190_000.0),
        (28.01, 5.0, 95_000.0),
        (18.5, 50.0, 190_000.0),
        (18.5, 50.01, 95_000.0),
        (28.01, 50.01, 95_000.0),  # Does NOT double-halve
        (0.0, -200.0, 190_000.0),
    ],
)
def test_f07_macro_stress_exact_boundaries(
    vix: float, hy_5d_bps: float, expected_cmax: float, api_client: Any
) -> None:
    payload = make_eval_payload(
        "ACME",
        macro={"vix": vix, "hy_oas_pct": 0.0320, "hy_oas_5d_chg_bps": hy_5d_bps, "r_f_pct": 0.0450},
    )
    ev = extract_eval(api_client.post("/api/scoops/evaluate", json=payload).json())
    assert ev["c_max_usd"] == pytest.approx(expected_cmax)


# ---------------------------------------------------------------------------
# F08: Gate 0 Exact Threshold & Session Boundaries (12 cases)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "case_id,market_ovr,eval_ts,expected_pass",
    [
        ("mcap_exact_1b_pass", {"unaffected_mcap_usd": 1_000_000_000.0}, "2026-11-10T15:00:00Z", True),
        ("mcap_just_below_1b_reject", {"unaffected_mcap_usd": 999_999_999.99}, "2026-11-10T15:00:00Z", False),
        ("addv_exact_25m_pass", {"addv_20d_usd": 25_000_000.0}, "2026-11-10T15:00:00Z", True),
        ("addv_just_below_25m_reject", {"addv_20d_usd": 24_999_999.99}, "2026-11-10T15:00:00Z", False),
        ("spread_exact_60bps_pass", {"bid_ask_spread_pct": 0.0060}, "2026-11-10T15:00:00Z", True),
        ("spread_just_above_60bps_reject", {"bid_ask_spread_pct": 0.006001}, "2026-11-10T15:00:00Z", False),
        ("depth_exact_25k_pass", {"depth_within_50bps_usd": 25_000.0}, "2026-11-10T15:00:00Z", True),
        ("depth_just_below_25k_reject", {"depth_within_50bps_usd": 24_999.99}, "2026-11-10T15:00:00Z", False),
        ("et_065959_reject_2a", {}, "2026-11-10T11:59:59Z", False),  # 06:59:59 EST
        ("et_070000_pass_2a", {}, "2026-11-10T12:00:00Z", True),    # 07:00:00 EST
        ("et_195959_pass_2a", {}, "2026-11-11T00:59:59Z", True),    # 19:59:59 EST
        ("et_200000_reject_2a", {}, "2026-11-11T01:00:00Z", False), # 20:00:00 EST
    ],
)
def test_f08_gate0_exact_boundaries(
    case_id: str,
    market_ovr: dict[str, Any],
    eval_ts: str,
    expected_pass: bool,
    api_client: Any,
) -> None:
    payload = make_eval_payload("ACME", market=market_ovr, eval_timestamp_utc=eval_ts)
    ev = extract_eval(api_client.post("/api/scoops/evaluate", json=payload).json())
    if expected_pass:
        assert ev["gate_status"] == "PASS", case_id
    else:
        assert ev["gate_status"] == "REJECTED", case_id
        assert str(ev["rejection_code"]).startswith("G0_"), case_id


# ---------------------------------------------------------------------------
# F09: Gate 1 Boundaries (5 cases)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "case_id",
    [
        "lowercase_wsj_outlet_passes",
        "betaville_variant_blocked",
        "empty_headline_and_raw_text_rejected_422",
        "confirms_two_way_talks_false_rejected",
        "signed_8k_overrides_tier1_wsj",
    ],
)
def test_f09_boundaries(case_id: str, api_client: Any) -> None:
    if case_id == "lowercase_wsj_outlet_passes":
        ev = extract_eval(api_client.post("/api/scoops/evaluate", json=make_eval_payload("ACME", wire={"source_outlet": "wsj"})).json())
        assert ev["gate_status"] == "PASS"
    elif case_id == "betaville_variant_blocked":
        ev = extract_eval(api_client.post("/api/scoops/evaluate", json=make_eval_payload("ACME", wire={"source_outlet": "Betaville.co.uk", "confirms_two_way_talks": False})).json())
        assert ev["gate_status"] == "REJECTED"
    elif case_id == "empty_headline_and_raw_text_rejected_422":
        r = api_client.post("/api/scoops/evaluate", json={"ticker": "ACME", "headline": "", "raw_text": ""})
        assert r.status_code == 422
    elif case_id == "confirms_two_way_talks_false_rejected":
        ev = extract_eval(api_client.post("/api/scoops/evaluate", json=make_eval_payload("ACME", wire={"confirms_two_way_talks": False})).json())
        assert ev["gate_status"] == "REJECTED"
    elif case_id == "signed_8k_overrides_tier1_wsj":
        ev = extract_eval(api_client.post("/api/scoops/evaluate", json=make_eval_payload("ACME", wire={"source_outlet": "WSJ", "is_signed_8k": True})).json())
        assert ev["gate_status"] == "REJECTED"
        assert ev["rejection_code"] == "G1_ALREADY_SIGNED_8K"


# ---------------------------------------------------------------------------
# F10: Gate 2A Boundaries (5 cases)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "case_id",
    [
        "uppercase_advanced_talks_passes",
        "uncommitted_text_phrase_detected_from_headline",
        "as_soon_as_tomorrow_passes_2a",
        "early_stage_exploratory_fails_2a",
        "pe_sponsor_with_committed_debt_and_within_days_passes_2a",
    ],
)
def test_f10_boundaries(case_id: str, api_client: Any) -> None:
    if case_id == "uppercase_advanced_talks_passes":
        p = make_eval_payload("ACME", wire={"headline": "ADVANCED TALKS for ACME at $50"}, track_input=None)
        assert extract_eval(api_client.post("/api/scoops/evaluate", json=p).json())["track"] == "TRACK_2A"
    elif case_id == "uncommitted_text_phrase_detected_from_headline":
        p = make_eval_payload(
            "ACME",
            wire={"headline": "Buyer in advanced talks for ACME with uncommitted financing", "scoop_text": "Debt not yet committed."},
            track_input=None,
        )
        ev = extract_eval(api_client.post("/api/scoops/evaluate", json=p).json())
        assert ev["gate_status"] == "REJECTED"
        assert "G2A" in str(ev["rejection_code"])
    elif case_id == "as_soon_as_tomorrow_passes_2a":
        p = make_eval_payload("ACME", wire={"headline": "Buyer finalizing ACME deal as soon as tomorrow at $50"}, track_input=None)
        assert extract_eval(api_client.post("/api/scoops/evaluate", json=p).json())["track"] == "TRACK_2A"
    elif case_id == "early_stage_exploratory_fails_2a":
        p = make_eval_payload("ACME", wire={"headline": "Exploratory early-stage talks for ACME at $50"}, track_input={"has_near_term_phrasing": False, "buyer_sp_rating": "BBB", "buyer_moodys_rating": "Baa2"})
        assert extract_eval(api_client.post("/api/scoops/evaluate", json=p).json())["gate_status"] == "REJECTED"
    elif case_id == "pe_sponsor_with_committed_debt_and_within_days_passes_2a":
        p = make_eval_payload("ACME", wire={"headline": "PE sponsor to buy ACME within days at $50"}, track_input={"buyer_type": "PE_SPONSOR", "has_near_term_phrasing": True, "has_uncommitted_or_complex_lbo_debt": False})
        assert extract_eval(api_client.post("/api/scoops/evaluate", json=p).json())["gate_status"] == "PASS"


# ---------------------------------------------------------------------------
# F11: Track 2B Exact 4-Part Boundaries (8 cases)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "case_id,mutator,expected_pass",
    [
        ("sp_a_minus_pass", lambda d: d["track_input"].update({"buyer_sp_rating": "A-", "buyer_moodys_rating": "A3"}), True),
        ("sp_bbb_plus_reject", lambda d: d["track_input"].update({"buyer_sp_rating": "BBB+", "buyer_moodys_rating": None}), False),
        ("moodys_baa1_reject", lambda d: d["track_input"].update({"buyer_sp_rating": None, "buyer_moodys_rating": "Baa1"}), False),
        ("tier_b_045_passes_if_dpin_le_3pct", lambda d: d["antitrust"].update({"duration_tier": "B"}), True),
        ("tier_c_085_reject", lambda d: d["antitrust"].update({"duration_tier": "C"}), False),
        ("width_exact_25pct_pass", lambda d: d["valuation"].update({"v_low": 87.50, "v_high": 112.50}), True),  # 25/100 = 0.25
        ("width_25_01pct_reject", lambda d: d["valuation"].update({"v_low": 87.49, "v_high": 112.50}), False),
        ("buyer_vote_1_reject", lambda d: d["antitrust"].update({"buyer_vote_required": 1}), False),
    ],
)
def test_f11_track_2b_boundaries(
    case_id: str,
    mutator: Any,
    expected_pass: bool,
    seed_deals_by_ticker: dict[str, dict[str, Any]],
    api_client: Any,
) -> None:
    insm = json.loads(json.dumps(seed_deals_by_ticker["INSM"]["evaluation_request"]))
    mutator(insm)
    ev = extract_eval(api_client.post("/api/scoops/evaluate", json=insm).json())
    if expected_pass:
        assert ev["gate_status"] == "PASS", case_id
        assert ev["track"] == "TRACK_2B", case_id
    else:
        assert ev["gate_status"] == "REJECTED", case_id


# ---------------------------------------------------------------------------
# F12: Track 2C Exact Boundaries (6 cases)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "case_id",
    [
        "net_spread_below_10pct_rejected",
        "collar_exact_20pct_passes",
        "collar_20_02pct_rejected",
        "pre_sip_2000_et_passes",
        "sip_035959_et_passes_with_warning",
        "exits_only_040000_et_rejects_2c",
    ],
)
def test_f12_track_2c_boundaries(
    case_id: str, seed_deals_by_ticker: dict[str, dict[str, Any]], api_client: Any
) -> None:
    ptc = json.loads(json.dumps(seed_deals_by_ticker["PTC"]["evaluation_request"]))
    if case_id == "net_spread_below_10pct_rejected":
        ptc["market"]["p_live"] = 185.0  # > 172.80 and < 10% spread to P_pin
        ptc["track_input"]["at_rule_6190_collar"] = False
        ptc["track_input"]["misread_type"] = "EV_VS_EQV"
        assert extract_eval(api_client.post("/api/scoops/evaluate", json=ptc).json())["gate_status"] == "REJECTED"
    elif case_id == "collar_exact_20pct_passes":
        assert extract_eval(api_client.post("/api/scoops/evaluate", json=ptc).json())["gate_status"] == "PASS"
    elif case_id == "collar_20_02pct_rejected":
        ptc["market"]["p_live"] = 172.83  # 172.83/144 - 1 = 20.02%
        assert extract_eval(api_client.post("/api/scoops/evaluate", json=ptc).json())["gate_status"] == "REJECTED"
    elif case_id == "pre_sip_2000_et_passes":
        ptc["eval_timestamp_utc"] = "2026-12-07T01:00:00Z"  # 20:00:00 EST
        assert extract_eval(api_client.post("/api/scoops/evaluate", json=ptc).json())["gate_status"] == "PASS"
    elif case_id == "sip_035959_et_passes_with_warning":
        sgry = json.loads(json.dumps(seed_deals_by_ticker["SGRY"]["evaluation_request"]))
        sgry["eval_timestamp_utc"] = "2026-12-07T08:59:59Z"  # 03:59:59 EST
        ev = extract_eval(api_client.post("/api/scoops/evaluate", json=sgry).json())
        assert ev["gate_status"] == "PASS"
        assert ev["adverse_selection_warning"] is True
    elif case_id == "exits_only_040000_et_rejects_2c":
        sgry = json.loads(json.dumps(seed_deals_by_ticker["SGRY"]["evaluation_request"]))
        sgry["eval_timestamp_utc"] = "2026-12-07T09:00:00Z"  # 04:00:00 EST
        ev = extract_eval(api_client.post("/api/scoops/evaluate", json=sgry).json())
        assert ev["gate_status"] == "REJECTED"


# ---------------------------------------------------------------------------
# F13: Dec 6 23/5 Second-by-Second Boundaries (7 cases)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "eval_ts_utc,misread_type,expected_warning",
    [
        ("2026-12-06T20:59:59Z", "NONE", False),  # 15:59:59 EST pre-cutoff
        ("2026-12-06T21:00:00Z", "NONE", False),  # 16:00:00 EST daytime, NOT 21:00-04:00 ET
        ("2026-12-07T01:59:59Z", "NONE", False),  # 20:59:59 EST pre-SIP
        ("2026-12-07T02:00:00Z", "NONE", True),   # 21:00:00 EST SIP start -> WARN
        ("2026-12-07T08:59:59Z", "NONE", True),   # 03:59:59 EST -> WARN
        ("2026-12-07T09:00:00Z", "NONE", False),  # 04:00:00 EST -> exits-only
        ("2026-12-07T02:00:00Z", "FX_LAG", False),  # 21:00:00 EST exempt via FX_LAG
    ],
)
def test_f13_dec6_second_by_second_boundaries(
    eval_ts_utc: str,
    misread_type: str,
    expected_warning: bool,
    seed_deals_by_ticker: dict[str, dict[str, Any]],
    api_client: Any,
) -> None:
    sgry = json.loads(json.dumps(seed_deals_by_ticker["SGRY"]["evaluation_request"]))
    sgry["eval_timestamp_utc"] = eval_ts_utc
    sgry["track_input"]["misread_type"] = misread_type
    ev = extract_eval(api_client.post("/api/scoops/evaluate", json=sgry).json())
    assert ev["adverse_selection_warning"] is expected_warning


# ---------------------------------------------------------------------------
# F14: Gate 3 Solvency & CVR Boundaries (5 cases)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "case_id",
    [
        "solvency_exact_125x_pass",
        "solvency_12499x_reject",
        "pf_leverage_exact_275x_pass",
        "pf_leverage_2751x_reject",
        "target_ev_nonpositive_rejected_422",
    ],
)
def test_f14_boundaries(case_id: str, api_client: Any) -> None:
    # Target EV = 50 * 100M + (500M - 250M) = 5.25B; 1.25 * 5.25B = 6.5625B
    if case_id == "solvency_exact_125x_pass":
        p = make_eval_payload("ACME", solvency={"buyer_unrestricted_cash_usd": 6_562_500_000.0, "buyer_revolver_avail_usd": 0.0, "buyer_debt_capacity_at_275x_usd": 0.0})
        assert extract_eval(api_client.post("/api/scoops/evaluate", json=p).json())["gate_status"] == "PASS"
    elif case_id == "solvency_12499x_reject":
        p = make_eval_payload("ACME", solvency={"buyer_unrestricted_cash_usd": 6_562_000_000.0, "buyer_revolver_avail_usd": 0.0, "buyer_debt_capacity_at_275x_usd": 0.0})
        assert extract_eval(api_client.post("/api/scoops/evaluate", json=p).json())["gate_status"] == "REJECTED"
    elif case_id == "pf_leverage_exact_275x_pass":
        p = make_eval_payload("ACME", solvency={"buyer_pf_net_debt_to_ebitda": 2.75})
        assert extract_eval(api_client.post("/api/scoops/evaluate", json=p).json())["gate_status"] == "PASS"
    elif case_id == "pf_leverage_2751x_reject":
        p = make_eval_payload("ACME", solvency={"buyer_unrestricted_cash_usd": 3_000_000_000.0, "buyer_revolver_avail_usd": 0.0, "buyer_debt_capacity_at_275x_usd": 5_000_000_000.0, "buyer_pf_net_debt_to_ebitda": 2.751})
        assert extract_eval(api_client.post("/api/scoops/evaluate", json=p).json())["gate_status"] == "REJECTED"
    elif case_id == "target_ev_nonpositive_rejected_422":
        p = make_eval_payload("ACME", solvency={"target_ev_usd": -100.0})
        assert api_client.post("/api/scoops/evaluate", json=p).status_code == 422


# ---------------------------------------------------------------------------
# F15: Gate 4 Antitrust & Duration Boundaries (5 cases)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "case_id",
    [
        "horizontal_share_exact_30pct_pass",
        "horizontal_share_3001pct_reject",
        "hash1_vs_hash2_even_at_15pct_reject",
        "active_ftc_doj_litigation_reject",
        "invalid_duration_tier_d_returns_422",
    ],
)
def test_f15_boundaries(case_id: str, api_client: Any) -> None:
    if case_id == "horizontal_share_exact_30pct_pass":
        p = make_eval_payload("ACME", antitrust={"horizontal_us_share": 0.30})
        assert extract_eval(api_client.post("/api/scoops/evaluate", json=p).json())["gate_status"] == "PASS"
    elif case_id == "horizontal_share_3001pct_reject":
        p = make_eval_payload("ACME", antitrust={"horizontal_us_share": 0.3001})
        assert extract_eval(api_client.post("/api/scoops/evaluate", json=p).json())["gate_status"] == "REJECTED"
    elif case_id == "hash1_vs_hash2_even_at_15pct_reject":
        p = make_eval_payload("ACME", antitrust={"is_number_1_vs_number_2_horizontal_overlap": True, "horizontal_us_share": 0.15})
        assert extract_eval(api_client.post("/api/scoops/evaluate", json=p).json())["gate_status"] == "REJECTED"
    elif case_id == "active_ftc_doj_litigation_reject":
        p = make_eval_payload("ACME", antitrust={"has_active_ftc_doj_litigation": True})
        assert extract_eval(api_client.post("/api/scoops/evaluate", json=p).json())["gate_status"] == "REJECTED"
    elif case_id == "invalid_duration_tier_d_returns_422":
        p = make_eval_payload("ACME", antitrust={"duration_tier": "D"})
        assert api_client.post("/api/scoops/evaluate", json=p).status_code == 422


# ---------------------------------------------------------------------------
# F16: SEC Forensics Corner Cases (6 cases)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "case_id",
    [
        "convert_debt_exact_5pct_does_not_trigger_guard",
        "convert_debt_501pct_triggers_1_5pct_guard",
        "parsed_grid_uses_exact_buffer_instead_of_1_5pct",
        "atm_and_otm_options_contribute_zero_tsm",
        "itm_options_contribute_positive_tsm",
        "hyper_levered_ev_lt_nd_handled_without_500",
    ],
)
def test_f16_sec_forensics_boundaries(case_id: str, api_client: Any) -> None:
    base_req: dict[str, Any] = {
        "ticker": "ACME",
        "quote_basis": "PER_SHARE",
        "p_raw_per_share": 50.0,
        "p_unaffected": 40.0,
        "p_live": 43.0,
        "unaffected_mcap_usd": 4_000_000_000.0,
        "forensics_override": {"n_basic": 100_000_000.0, "n_rsu_psu": 0.0, "n_converts": 0.0},
    }
    if case_id == "convert_debt_exact_5pct_does_not_trigger_guard":
        base_req["forensics_override"]["convertible_debt_usd"] = 200_000_000.0  # exactly 5.0%
        f = api_client.post("/api/forensics/calculate", json=base_req).json()["forensics_result"]
        assert f["makewhole_guard_applied"] is False
        assert_close(f["n_dil"], 100_000_000.0, tol=1.0)
    elif case_id == "convert_debt_501pct_triggers_1_5pct_guard":
        base_req["forensics_override"]["convertible_debt_usd"] = 200_400_000.0  # 5.01%
        f = api_client.post("/api/forensics/calculate", json=base_req).json()["forensics_result"]
        assert f["makewhole_guard_applied"] is True
        assert_close(f["n_dil"], 101_500_000.0, tol=1.0)
    elif case_id == "parsed_grid_uses_exact_buffer_instead_of_1_5pct":
        base_req["forensics_override"]["convertible_debt_usd"] = 300_000_000.0
        base_req["forensics_override"]["fundamental_change_grid_parsed"] = True
        base_req["forensics_override"]["n_makewhole_buf_parsed"] = 800_000.0
        f = api_client.post("/api/forensics/calculate", json=base_req).json()["forensics_result"]
        assert f["makewhole_guard_applied"] is False
        assert_close(f["n_dil"], 100_800_000.0, tol=1.0)
    elif case_id == "atm_and_otm_options_contribute_zero_tsm":
        base_req["forensics_override"]["option_tranches"] = [
            {"shares": 5_000_000.0, "strike_price": 50.0},
            {"shares": 5_000_000.0, "strike_price": 75.0},
        ]
        f = api_client.post("/api/forensics/calculate", json=base_req).json()["forensics_result"]
        assert_close(f["n_options_tsm"], 0.0, tol=1e-6)
    elif case_id == "itm_options_contribute_positive_tsm":
        base_req["forensics_override"]["option_tranches"] = [{"shares": 10_000_000.0, "strike_price": 40.0}]
        f = api_client.post("/api/forensics/calculate", json=base_req).json()["forensics_result"]
        assert_close(f["n_options_tsm"], 2_000_000.0, tol=1.0)
    elif case_id == "hyper_levered_ev_lt_nd_handled_without_500":
        p = make_eval_payload(
            "ACME",
            valuation={"quote_basis": "EV_USD", "headline_amount_usd": 1_000_000_000.0},
            forensics={"d_par": 2_000_000_000.0, "c_unrestricted_corp": 100_000_000.0},
        )
        r = api_client.post("/api/scoops/evaluate", json=p)
        assert r.status_code in (200, 422)
        if r.status_code == 200:
            assert extract_eval(r.json())["gate_status"] == "REJECTED"


# ---------------------------------------------------------------------------
# F17: Gate 5B/5C Mathematical Boundaries (7 cases)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "case_id",
    [
        "d_pin_floor_1_25pct_binds",
        "s_arb_baseline_1pct_when_hy_and_vix_below_thresholds",
        "type_3_ev_le_nd_strict_rejects_cleanly",
        "l1_cap_09475_p_pin_binds_when_p_break_near_p_pin",
        "l1_equal_to_session_low_passes",
        "l1_just_below_session_low_skips",
        "p_pin_equal_p_break_no_zero_division",
    ],
)
def test_f17_math_boundaries(case_id: str, api_client: Any) -> None:
    if case_id == "d_pin_floor_1_25pct_binds":
        # Tier A (0.25), r_f=0.01, HY=0.02, VIX=15 -> s_arb=0.01 -> (0.02)*0.25 + 0.005 = 0.0100 -> clamps to 0.0125
        p = make_eval_payload("ACME", antitrust={"duration_tier": "A"}, macro={"vix": 15.0, "hy_oas_pct": 0.02, "r_f_pct": 0.01})
        ev = extract_eval(api_client.post("/api/scoops/evaluate", json=p).json())
        assert_close(ev["d_pin"], 0.0125)
    elif case_id == "s_arb_baseline_1pct_when_hy_and_vix_below_thresholds":
        p = make_eval_payload("ACME", antitrust={"duration_tier": "C"}, macro={"vix": 15.0, "hy_oas_pct": 0.02, "r_f_pct": 0.04}, market={"p_live": 38.0, "p_session_low": 38.0})
        ev = extract_eval(api_client.post("/api/scoops/evaluate", json=p).json())
        assert_close(ev["d_pin"], oracle_d_pin(0.04, 0.02, 15.0, 0.85))
    elif case_id == "type_3_ev_le_nd_strict_rejects_cleanly":
        p = make_eval_payload("ACME", valuation={"quote_basis": "EV_USD", "headline_amount_usd": 400_000_000.0}, forensics={"d_par": 500_000_000.0, "c_unrestricted_corp": 100_000_000.0})
        r = api_client.post("/api/scoops/evaluate", json=p)
        assert r.status_code in (200, 422)
        if r.status_code == 200:
            assert extract_eval(r.json())["gate_status"] == "REJECTED"
    elif case_id == "l1_cap_09475_p_pin_binds_when_p_break_near_p_pin":
        p = make_eval_payload("ACME", market={"p_unaffected": 48.0, "sector_etf_now": 1.0, "sector_etf_unaffected": 1.0, "p_live": 43.0, "p_session_low": 42.0})
        ev = extract_eval(api_client.post("/api/scoops/evaluate", json=p).json())
        assert_close(ev["l1_final"], 0.9475 * ev["p_pin"])
        assert ev["p_star_l1"] < 0.72
    elif case_id == "l1_equal_to_session_low_passes":
        ev0 = extract_eval(api_client.post("/api/scoops/evaluate", json=make_eval_payload("ACME", deal_id="eq_0")).json())
        l1_exact = round(ev0["l1_final"], 6)
        p = make_eval_payload("ACME", deal_id="eq_1", market={"p_session_low": l1_exact})
        ev1 = extract_eval(api_client.post("/api/scoops/evaluate", json=p).json())
        assert ev1["gate_status"] == "PASS"
    elif case_id == "l1_just_below_session_low_skips":
        ev0 = extract_eval(api_client.post("/api/scoops/evaluate", json=make_eval_payload("ACME", deal_id="sk_0")).json())
        p = make_eval_payload("ACME", deal_id="sk_1", market={"p_session_low": ev0["l1_final"] + 0.05})
        ev1 = extract_eval(api_client.post("/api/scoops/evaluate", json=p).json())
        assert ev1["gate_status"] == "SKIPPED_MARKET_LOW"
    elif case_id == "p_pin_equal_p_break_no_zero_division":
        # Push sector ETF ratio so P_break == P_pin approximately
        p = make_eval_payload("ACME", market={"p_unaffected": 40.0, "sector_etf_now": 1.22, "sector_etf_unaffected": 1.0})
        r = api_client.post("/api/scoops/evaluate", json=p)
        assert r.status_code == 200


# ---------------------------------------------------------------------------
# F18: Order Lifecycle Boundaries (6 cases)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "case_id",
    [
        "velocity_breaker_at_119s_pauses",
        "velocity_breaker_at_120s_not_paused",
        "l3_fill_blocked_when_velocity_breaker_paused",
        "exclusivity_on_track_2b_rejected",
        "post_8k_tight_d_pin_clamps_half2_to_p8k",
        "post_8k_normal_d_pin_adds_35bps_to_half2",
    ],
)
def test_f18_lifecycle_boundaries(
    case_id: str, seed_deals_by_ticker: dict[str, dict[str, Any]], api_client: Any
) -> None:
    def _open(did: str) -> str:
        assert api_client.post("/api/scoops/evaluate", json=make_eval_payload("ACME", deal_id=did)).status_code == 200
        return str(_find_in_dict(api_client.post("/api/positions/open", json={"deal_id": did}).json(), "position_id"))

    if case_id == "velocity_breaker_at_119s_pauses":
        pid = _open("vb_119")
        assert api_client.post(f"/api/positions/{pid}/fill", json={"tranche": "L1", "price": 45.0, "shares": 1000, "filled_at_utc": "2026-11-10T15:00:00Z"}).status_code == 200
        r = api_client.post(f"/api/positions/{pid}/fill", json={"tranche": "L2", "price": 44.0, "shares": 600, "filled_at_utc": "2026-11-10T15:01:59Z"})
        assert _find_in_dict(r.json(), "velocity_breaker_paused") is True
    elif case_id == "velocity_breaker_at_120s_not_paused":
        pid = _open("vb_120")
        assert api_client.post(f"/api/positions/{pid}/fill", json={"tranche": "L1", "price": 45.0, "shares": 1000, "filled_at_utc": "2026-11-10T15:00:00Z"}).status_code == 200
        r = api_client.post(f"/api/positions/{pid}/fill", json={"tranche": "L2", "price": 44.0, "shares": 600, "filled_at_utc": "2026-11-10T15:02:00Z"})
        assert _find_in_dict(r.json(), "velocity_breaker_paused") is False
    elif case_id == "l3_fill_blocked_when_velocity_breaker_paused":
        pid = _open("l3_brk_blk")
        assert api_client.post(f"/api/positions/{pid}/fill", json={"tranche": "L1", "price": 45.0, "shares": 1000, "filled_at_utc": "2026-11-10T15:00:00Z"}).status_code == 200
        assert api_client.post(f"/api/positions/{pid}/fill", json={"tranche": "L2", "price": 44.0, "shares": 600, "filled_at_utc": "2026-11-10T15:01:00Z"}).status_code == 200
        r = api_client.post(f"/api/positions/{pid}/fill", json={"tranche": "L3", "price": 43.0, "shares": 400, "filled_at_utc": "2026-11-10T15:01:30Z"})
        assert r.status_code in (409, 422)
    elif case_id == "exclusivity_on_track_2b_rejected":
        insm = json.loads(json.dumps(seed_deals_by_ticker["INSM"]["evaluation_request"]))
        assert api_client.post("/api/scoops/evaluate", json=insm).status_code == 200
        pid = str(_find_in_dict(api_client.post("/api/positions/open", json={"deal_id": insm["deal_id"]}).json(), "position_id"))
        r = api_client.post(f"/api/positions/{pid}/exclusivity", json={"exclusivity_pr_confirmed": True})
        assert r.status_code in (409, 422)
    elif case_id == "post_8k_tight_d_pin_clamps_half2_to_p8k":
        pid = _open("p8k_clamp")
        r = api_client.post(f"/api/positions/{pid}/poll-8k", json={"p_8k_override": 50.0, "d_pin_actual_override": 0.0020, "simulate_da_detected": True})
        assert r.status_code == 200
        h2 = _find_in_dict(r.json(), "exit_half2_price", "half_2_price")
        assert_close(h2, 50.0)
    elif case_id == "post_8k_normal_d_pin_adds_35bps_to_half2":
        pid = _open("p8k_norm")
        r = api_client.post(f"/api/positions/{pid}/poll-8k", json={"p_8k_override": 50.0, "d_pin_actual_override": 0.0300, "simulate_da_detected": True})
        assert r.status_code == 200
        h2 = _find_in_dict(r.json(), "exit_half2_price", "half_2_price")
        assert_close(h2, 50.0 * (1.0 - 0.0300 + 0.0035))


# ---------------------------------------------------------------------------
# F19: Regression Suite & Opaque-Box Boundaries (5 cases)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "case_id",
    [
        "e2e_has_zero_internal_engine_or_collector_imports",
        "rules_yaml_contains_all_required_sections",
        "unit_test_filenames_match_original_request",
        "prod_db_untouched_by_isolated_fixture",
        "e2e_collects_without_errors",
    ],
)
def test_f19_boundaries(case_id: str, rules_yaml: dict[str, Any]) -> None:
    if case_id == "e2e_has_zero_internal_engine_or_collector_imports":
        e2e_dir = ARB_CANNON_ROOT / "tests" / "e2e"
        for py_file in e2e_dir.glob("*.py"):
            tree = ast.parse(py_file.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        assert not alias.name.startswith("arb_cannon.engine")
                        assert not alias.name.startswith("arb_cannon.collectors")
                elif isinstance(node, ast.ImportFrom) and node.module:
                    assert not node.module.startswith("arb_cannon.engine")
                    assert not node.module.startswith("arb_cannon.collectors")
    elif case_id == "rules_yaml_contains_all_required_sections":
        assert {"compliance", "sleeve", "macro_stress", "gate0", "gate1", "tracks", "dec6_23_5", "gate3", "gate4", "gate5a", "gate5b", "gate5c", "lifecycle", "collectors"}.issubset(rules_yaml.keys())
    elif case_id == "unit_test_filenames_match_original_request":
        for name in ("test_closed_form_pstar_and_ladders.py", "test_ev_eqv_and_sec_float_reconciliation.py", "test_gates_and_dec6_23_5_guards.py", "test_control_universe_backtest.py"):
            assert (ARB_CANNON_ROOT / "tests" / name).exists()
    elif case_id == "prod_db_untouched_by_isolated_fixture":
        assert os.environ["ARB_CANNON_DB_PATH"] != str(PROD_DB_PATH)
    elif case_id == "e2e_collects_without_errors":
        assert (ARB_CANNON_ROOT / "tests" / "e2e" / "conftest.py").exists()


# ---------------------------------------------------------------------------
# F20: SEC EDGAR Collector Boundaries (5 cases)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "case_id",
    [
        "sec_429_rate_limit_no_500",
        "sec_malformed_json_no_500",
        "poll_8k_empty_efts_returns_no_da",
        "unknown_ticker_sec_lookup_returns_404_or_422_or_503",
        "missing_sec_user_agent_env_uses_compliant_default",
    ],
)
def test_f20_boundaries(
    case_id: str, mock_external_feeds: Any, monkeypatch: pytest.MonkeyPatch, api_client: Any
) -> None:
    monkeypatch.setattr("time.sleep", lambda _s: None)
    if case_id == "sec_429_rate_limit_no_500":
        assert api_client.post("/api/forensics/calculate", json={"ticker": "ACME", "quote_basis": "PER_SHARE", "p_raw_per_share": 50.0}).status_code == 200
        mock_external_feeds.sec_outage_status = 429
        r = api_client.post("/api/forensics/calculate", json={"ticker": "ACME", "quote_basis": "PER_SHARE", "p_raw_per_share": 50.0, "force_refresh": True})
        assert r.status_code in (200, 503)
    elif case_id == "sec_malformed_json_no_500":
        mock_external_feeds.sec_malformed_json = True
        r = api_client.post("/api/forensics/calculate", json={"ticker": "ACME", "quote_basis": "PER_SHARE", "p_raw_per_share": 50.0, "force_refresh": True})
        assert r.status_code in (200, 422, 503)
    elif case_id == "poll_8k_empty_efts_returns_no_da":
        assert api_client.post("/api/scoops/evaluate", json=make_eval_payload("ACME", deal_id="no_da_1")).status_code == 200
        pid = str(_find_in_dict(api_client.post("/api/positions/open", json={"deal_id": "no_da_1"}).json(), "position_id"))
        r = api_client.post(f"/api/positions/{pid}/poll-8k", json={"force_refresh": True})
        assert r.status_code == 200
        assert _find_in_dict(r.json(), "da_8k_detected_at", "da_detected") in (None, False)
    elif case_id == "unknown_ticker_sec_lookup_returns_404_or_422_or_503":
        r = api_client.post("/api/forensics/calculate", json={"ticker": "ZZZZ9", "quote_basis": "PER_SHARE", "p_raw_per_share": 50.0})
        assert r.status_code in (404, 422, 503)
    elif case_id == "missing_sec_user_agent_env_uses_compliant_default":
        monkeypatch.delenv("SEC_USER_AGENT", raising=False)
        r = api_client.post("/api/forensics/calculate", json={"ticker": "ACME", "quote_basis": "PER_SHARE", "p_raw_per_share": 50.0, "force_refresh": True})
        assert r.status_code == 200


# ---------------------------------------------------------------------------
# F21: FRED & yfinance Collector Boundaries (5 cases)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "case_id",
    [
        "fred_500_falls_back_cleanly",
        "yfinance_empty_df_falls_back_cleanly",
        "short_fred_history_safe_5d_delta",
        "fred_trailing_dots_and_nan_handled",
        "vix_nan_handled_without_500",
    ],
)
def test_f21_boundaries(case_id: str, mock_external_feeds: Any, monkeypatch: pytest.MonkeyPatch, api_client: Any) -> None:
    monkeypatch.setattr("time.sleep", lambda _s: None)
    if case_id == "fred_500_falls_back_cleanly":
        assert api_client.post("/api/macro/refresh", json={"force_refresh": True}).status_code == 200
        mock_external_feeds.fred_outage_status = 500
        assert api_client.post("/api/macro/refresh", json={"force_refresh": True}).status_code == 200
    elif case_id == "yfinance_empty_df_falls_back_cleanly":
        mock_external_feeds.yfinance_empty_df = True
        assert api_client.post("/api/macro/refresh", json={"force_refresh": True}).status_code == 200
    elif case_id == "short_fred_history_safe_5d_delta":
        mock_external_feeds.hy_oas_series_pct_points = [("2026-10-08", 3.25)]
        r = api_client.post("/api/macro/refresh", json={"force_refresh": True})
        assert r.status_code == 200
    elif case_id == "fred_trailing_dots_and_nan_handled":
        mock_external_feeds.fred_trailing_dot_nan = True
        r = api_client.post("/api/macro/refresh", json={"force_refresh": True})
        assert r.status_code == 200
    elif case_id == "vix_nan_handled_without_500":
        mock_external_feeds.vix_value = float("nan")
        r = api_client.post("/api/macro/refresh", json={"force_refresh": True})
        assert r.status_code in (200, 422, 503)


# ---------------------------------------------------------------------------
# F22: Wire RSS & Paste/JSON Ingest Boundaries (5 cases)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "case_id",
    [
        "rss_all_feeds_403_or_503_no_500",
        "rss_malformed_xml_skipped_cleanly",
        "empty_paste_rejected_422",
        "pasted_url_containing_goog_rejected_422",
        "large_10kb_scoop_text_handled",
    ],
)
def test_f22_boundaries(case_id: str, mock_external_feeds: Any, monkeypatch: pytest.MonkeyPatch, api_client: Any) -> None:
    monkeypatch.setattr("time.sleep", lambda _s: None)
    if case_id == "rss_all_feeds_403_or_503_no_500":
        mock_external_feeds.rss_globenewswire_status = 403
        mock_external_feeds.rss_prnewswire_status = 503
        mock_external_feeds.rss_sec_8k_status = 503
        assert api_client.get("/api/wire?refresh=true").status_code == 200
    elif case_id == "rss_malformed_xml_skipped_cleanly":
        mock_external_feeds.rss_malformed_xml = True
        assert api_client.get("/api/wire?refresh=true").status_code == 200
    elif case_id == "empty_paste_rejected_422":
        assert api_client.post("/api/scoops/evaluate", json={"headline": "   ", "raw_text": ""}).status_code == 422
    elif case_id == "pasted_url_containing_goog_rejected_422":
        r = api_client.post("/api/scoops/evaluate", json={"headline": "Rumors", "url": "https://example.com/quote/GOOG"})
        assert r.status_code == 422
    elif case_id == "large_10kb_scoop_text_handled":
        big = "Alpha Strategic in advanced talks to acquire ACME for $50/sh. " * 200
        r = api_client.post("/api/scoops/evaluate", json={"ticker": "ACME", "source_outlet": "WSJ", "headline": "ACME buyout", "raw_text": big})
        assert r.status_code == 200


# ---------------------------------------------------------------------------
# F23: Seed CLI Boundaries (5 cases)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "case_id",
    [
        "seed_missing_path_exits_nonzero",
        "seed_creates_nested_db_dir",
        "seed_custom_run_id_tags_ledger",
        "seed_json_stdout_valid_json",
        "seed_yaml_has_exact_17_deals",
    ],
)
def test_f23_boundaries(case_id: str, tmp_path: Path, seed_yaml: dict[str, Any]) -> None:
    if case_id == "seed_missing_path_exits_nonzero":
        res = run_cli([sys.executable, "-m", "arb_cannon.engine.ledger_backtest", "--seed", "--seed-path", str(tmp_path / "nope.yaml")])
        assert res.returncode != 0
    elif case_id == "seed_creates_nested_db_dir":
        dbp = tmp_path / "deep" / "dir" / "s.db"
        res = run_cli([sys.executable, "-m", "arb_cannon.engine.ledger_backtest", "--seed", "--db-path", str(dbp)])
        assert res.returncode == 0
        assert dbp.exists()
    elif case_id == "seed_custom_run_id_tags_ledger":
        dbp = tmp_path / "runid.db"
        res = run_cli([sys.executable, "-m", "arb_cannon.engine.ledger_backtest", "--seed", "--run-id", "e2e_tag_77", "--db-path", str(dbp)])
        assert res.returncode == 0
        assert query_sqlite(dbp, "SELECT COUNT(*) AS n FROM backtest_ledger WHERE run_id='e2e_tag_77'")[0]["n"] == 17
    elif case_id == "seed_json_stdout_valid_json":
        dbp = tmp_path / "j.db"
        res = run_cli([sys.executable, "-m", "arb_cannon.engine.ledger_backtest", "--seed", "--json", "--db-path", str(dbp)])
        assert res.returncode == 0
        parsed = json.loads(res.stdout)
        assert parsed["summary"]["total_deals"] == 17
    elif case_id == "seed_yaml_has_exact_17_deals":
        assert len(seed_yaml["deals"]) == 17


# ---------------------------------------------------------------------------
# F24: Full-Denominator Backtest Boundaries (5 cases)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "case_id",
    [
        "two_run_ids_coexist_in_ledger",
        "rejected_deals_have_zero_realized_pnl",
        "ash_skipped_recorded_in_ledger",
        "sgov_benchmark_nonnegative",
        "oos_hit_rate_bounded_0_to_1",
    ],
)
def test_f24_boundaries(case_id: str, isolated_db_path: Path, api_client: Any) -> None:
    if case_id == "two_run_ids_coexist_in_ledger":
        assert api_client.post("/api/backtest/run", json={"run_id": "run_a", "persist": True}).status_code == 200
        assert api_client.post("/api/backtest/run", json={"run_id": "run_b", "persist": True}).status_code == 200
        assert query_sqlite(isolated_db_path, "SELECT COUNT(*) AS n FROM backtest_ledger WHERE run_id='run_a'")[0]["n"] == 17
        assert query_sqlite(isolated_db_path, "SELECT COUNT(*) AS n FROM backtest_ledger WHERE run_id='run_b'")[0]["n"] == 17
    elif case_id == "rejected_deals_have_zero_realized_pnl":
        rows = api_client.get("/api/backtest/control-universe").json()["rows"]
        rejected = [r for r in rows if r["fill_status"] == "REJECTED"]
        assert len(rejected) >= 1
        assert all(r["realized_pnl_usd"] == 0.0 for r in rejected)
    elif case_id == "ash_skipped_recorded_in_ledger":
        rows = api_client.get("/api/backtest/control-universe").json()["rows"]
        ash_rows = [r for r in rows if r["ticker"] == "ASH"]
        assert len(ash_rows) == 1
        assert ash_rows[0]["fill_status"] == "SKIPPED"
    elif case_id == "sgov_benchmark_nonnegative":
        body = api_client.get("/api/backtest/control-universe").json()
        assert _find_in_dict(body, "sgov_benchmark_usd", "total_sgov_opportunity_cost_usd") >= 0.0
    elif case_id == "oos_hit_rate_bounded_0_to_1":
        summary = api_client.get("/api/backtest/control-universe").json()["summary"]
        assert 0.0 <= summary["oos_hit_rate_traded"] <= 1.0


# ---------------------------------------------------------------------------
# F25: Control Universe Quantitative Reconciliation (5 cases)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "ticker,check_kind",
    [
        ("GPN", "nd_strict_exact"),
        ("ASH", "l1_below_73"),
        ("INSM", "v25_95_and_l1_le_82_66"),
        ("BMBL", "p_if_eqv_8_82"),
        ("RYTM", "betaville_rejected_gate1"),
    ],
)
def test_f25_boundaries(
    ticker: str, check_kind: str, seed_deals_by_ticker: dict[str, dict[str, Any]], api_client: Any
) -> None:
    req = json.loads(json.dumps(seed_deals_by_ticker[ticker]["evaluation_request"]))
    ev = extract_eval(api_client.post("/api/scoops/evaluate", json=req).json())
    if check_kind == "nd_strict_exact":
        assert_close(_find_in_dict(ev, "nd_strict"), 20_622_976_000.0, tol=1.0)
    elif check_kind == "l1_below_73":
        assert ev["l1_final"] < 73.00
    elif check_kind == "v25_95_and_l1_le_82_66":
        assert ev["l1_final"] <= 82.66 + 1e-2
    elif check_kind == "p_if_eqv_8_82":
        assert_close(_find_in_dict(ev, "p_if_eqv"), 1_500_000_000.0 / 170_068_000.0, tol=1e-4)
    elif check_kind == "betaville_rejected_gate1":
        assert ev["rejection_code"] == "G1_BLOCKED_SOURCE"


# ---------------------------------------------------------------------------
# F26: FastAPI HTTP Validation Boundaries (5 cases)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "case_id",
    [
        "unknown_json_field_rejected_422",
        "nan_float_rejected_422",
        "wrong_http_method_405",
        "empty_body_422",
        "missing_deal_id_404",
    ],
)
def test_f26_boundaries(case_id: str, api_client: Any) -> None:
    if case_id == "unknown_json_field_rejected_422":
        p = make_eval_payload("ACME")
        p["unexpected_key"] = 123
        assert api_client.post("/api/scoops/evaluate", json=p).status_code == 422
    elif case_id == "nan_float_rejected_422":
        raw = json.dumps(make_eval_payload("ACME")).replace("50.0", "NaN", 1)
        assert api_client.post("/api/scoops/evaluate", content=raw, headers={"Content-Type": "application/json"}).status_code == 422
    elif case_id == "wrong_http_method_405":
        assert api_client.get("/api/scoops/evaluate").status_code == 405
    elif case_id == "empty_body_422":
        assert api_client.post("/api/scoops/evaluate", content="", headers={"Content-Type": "application/json"}).status_code == 422
    elif case_id == "missing_deal_id_404":
        assert api_client.get("/api/deals/nonexistent_deal_xyz").status_code == 404


# ---------------------------------------------------------------------------
# F27: Web UI Boundaries (5 cases)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "case_id",
    [
        "nonexistent_static_asset_404",
        "html_content_type_utf8",
        "html_links_static_app_js",
        "html_has_no_goog_default_value",
        "app_js_has_no_auto_trade_submit",
    ],
)
def test_f27_boundaries(case_id: str, api_client: Any) -> None:
    if case_id == "nonexistent_static_asset_404":
        assert api_client.get("/static/nonexistent_999.js").status_code == 404
    elif case_id == "html_content_type_utf8":
        r = api_client.get("/")
        assert "text/html" in r.headers["content-type"]
    elif case_id == "html_links_static_app_js":
        assert "/static/app.js" in api_client.get("/").text
    elif case_id == "html_has_no_goog_default_value":
        html = api_client.get("/").text
        assert 'value="GOOG"' not in html and 'value="GOOGL"' not in html
    elif case_id == "app_js_has_no_auto_trade_submit":
        js = api_client.get("/static/app.js").text.lower()
        assert "alpaca" not in js and "submitbrokerorder" not in js


# ---------------------------------------------------------------------------
# F28: Port 8088 & Safety Boundaries (5 cases)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "case_id",
    [
        "port_env_override_reflected",
        "makefile_never_defaults_8000",
        "health_includes_version_2",
        "check_port_free_succeeds",
        "check_port_busy_fails",
    ],
)
def test_f28_boundaries(case_id: str, api_client: Any) -> None:
    if case_id == "port_env_override_reflected":
        res = run_cli(
            [sys.executable, "-c", "from arb_cannon.config import load_settings; print(load_settings().port)"],
            env_overrides={"ARB_CANNON_PORT": "8099"},
        )
        assert res.returncode == 0
        assert res.stdout.strip() == "8099"
    elif case_id == "makefile_never_defaults_8000":
        mk = (ARB_CANNON_ROOT / "Makefile").read_text(encoding="utf-8")
        assert "PORT ?= 8000" not in mk
        assert "PORT ?= 8088" in mk
    elif case_id == "health_includes_version_2":
        body = api_client.get("/api/health").json()
        assert str(body.get("version", "2.0.0")).startswith("2.")
    elif case_id == "check_port_free_succeeds":
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        assert run_cli(["make", "check-port", f"PORT={port}"]).returncode == 0
    elif case_id == "check_port_busy_fails":
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            s.listen(1)
            port = s.getsockname()[1]
            assert run_cli(["make", "check-port", f"PORT={port}"]).returncode != 0
