"""Tier 3 E2E Cross-Feature Pairwise Interactions (>= 28 pairwise interaction tests)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from arb_cannon.db import cache_set, init_db
try:
    from .conftest import (
        assert_close,
        extract_eval,
        make_eval_payload,
        oracle_d_pin,
        oracle_ladders,
        query_sqlite,
        run_cli,
    )
except ImportError:
    from conftest import (  # type: ignore[no-redef]
        assert_close,
        extract_eval,
        make_eval_payload,
        oracle_d_pin,
        oracle_ladders,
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


def _eval_and_open(api_client: Any, payload: dict[str, Any]) -> tuple[dict[str, Any], Any]:
    ev_r = api_client.post("/api/scoops/evaluate", json=payload)
    assert ev_r.status_code == 200
    ev = extract_eval(ev_r.json())
    open_r = api_client.post("/api/positions/open", json={"deal_id": payload["deal_id"]})
    return ev, open_r


def test_t3_01_macro_stress_plus_concurrency_cap_1(mock_external_feeds: Any, api_client: Any) -> None:
    mock_external_feeds.vix_value = 29.5
    assert api_client.post("/api/macro/refresh", json={"force_refresh": True}).status_code == 200
    stress_macro = {"vix": 29.5, "hy_oas_pct": 0.032, "hy_oas_5d_chg_bps": 5.0, "r_f_pct": 0.045}
    ev1, op1 = _eval_and_open(api_client, make_eval_payload("ACME", deal_id="pw01_1", gics_sector="Information Technology", acquirer_name="B1", financing_group="F1", macro=stress_macro))
    assert ev1["c_max_usd"] == pytest.approx(95_000.0)
    assert op1.status_code in (200, 201)
    _, op2 = _eval_and_open(api_client, make_eval_payload("TEST", deal_id="pw01_2", gics_sector="Health Care", acquirer_name="B2", financing_group="F2", macro=stress_macro))
    assert op2.status_code in (409, 422)


def test_t3_02_macro_stress_plus_d_pin_and_ladders_halving(api_client: Any) -> None:
    calm = extract_eval(api_client.post("/api/scoops/evaluate", json=make_eval_payload("ACME", deal_id="pw02_calm")).json())
    stress = extract_eval(
        api_client.post(
            "/api/scoops/evaluate",
            json=make_eval_payload("ACME", deal_id="pw02_stress", macro={"vix": 29.0, "hy_oas_pct": 0.038, "hy_oas_5d_chg_bps": 55.0, "r_f_pct": 0.045}),
        ).json()
    )
    assert stress["c_max_usd"] == pytest.approx(0.5 * calm["c_max_usd"])
    assert stress["d_pin"] > calm["d_pin"] + 0.0150 - 1e-6
    assert stress["l1_final"] < calm["l1_final"]


def test_t3_03_macro_stress_lift_reexpands_concurrency_to_2(mock_external_feeds: Any, api_client: Any) -> None:
    mock_external_feeds.vix_value = 30.0
    api_client.post("/api/macro/refresh", json={"force_refresh": True})
    _, op1 = _eval_and_open(api_client, make_eval_payload("ACME", deal_id="pw03_1", gics_sector="Information Technology", acquirer_name="B1", financing_group="F1", macro={"vix": 30.0, "hy_oas_pct": 0.032, "hy_oas_5d_chg_bps": 5.0, "r_f_pct": 0.045}))
    assert op1.status_code in (200, 201)
    mock_external_feeds.vix_value = 18.0
    api_client.post("/api/macro/refresh", json={"force_refresh": True})
    _, op2 = _eval_and_open(api_client, make_eval_payload("TEST", deal_id="pw03_2", gics_sector="Health Care", acquirer_name="B2", financing_group="F2", macro={"vix": 18.0, "hy_oas_pct": 0.032, "hy_oas_5d_chg_bps": 0.0, "r_f_pct": 0.045}))
    assert op2.status_code in (200, 201)


def test_t3_04_track_2c_ev_vs_eqv_dec6_exempt_to_8k_exit(
    seed_deals_by_ticker: dict[str, dict[str, Any]], api_client: Any
) -> None:
    bmbl = json.loads(json.dumps(seed_deals_by_ticker["BMBL"]["evaluation_request"]))
    bmbl["deal_id"] = "pw04_bmbl"
    bmbl["scoop_timestamp_utc"] = "2026-12-07T02:05:00Z"
    bmbl["eval_timestamp_utc"] = "2026-12-07T02:15:00Z"
    ev, op = _eval_and_open(api_client, bmbl)
    assert ev["adverse_selection_warning"] is False
    assert op.status_code in (200, 201)
    pid = str(_find_in_dict(op.json(), "position_id"))
    assert api_client.post(f"/api/positions/{pid}/fill", json={"tranche": "L1", "price": 7.10, "shares": 13000}).status_code == 200
    exit_r = api_client.post(f"/api/positions/{pid}/poll-8k", json={"p_8k_override": 8.95, "d_pin_actual_override": 0.0299, "simulate_da_detected": True})
    assert exit_r.status_code == 200
    assert_close(_find_in_dict(exit_r.json(), "exit_half1_price", "half_1_price"), 8.95 * (1.0 - 0.0299))


def test_t3_05_track_2c_fx_lag_nyse_us_domicile_dec6_exempt(
    seed_deals_by_ticker: dict[str, dict[str, Any]], api_client: Any
) -> None:
    qgen = json.loads(json.dumps(seed_deals_by_ticker["QGEN"]["evaluation_request"]))
    qgen["deal_id"] = "pw05_qgen"
    qgen["eval_timestamp_utc"] = "2026-12-07T02:30:00Z"
    ev = extract_eval(api_client.post("/api/scoops/evaluate", json=qgen).json())
    assert ev["gate_status"] == "PASS"
    assert ev["track"] == "TRACK_2C"
    assert ev["adverse_selection_warning"] is False


def test_t3_06_velocity_breaker_plus_exclusivity_plus_8k_exit(api_client: Any) -> None:
    _, op = _eval_and_open(api_client, make_eval_payload("ACME", deal_id="pw06_1"))
    pid = str(_find_in_dict(op.json(), "position_id"))
    assert api_client.post(f"/api/positions/{pid}/fill", json={"tranche": "L1", "price": 45.0, "shares": 2100, "filled_at_utc": "2026-11-10T15:00:00Z"}).status_code == 200
    r2 = api_client.post(f"/api/positions/{pid}/fill", json={"tranche": "L2", "price": 44.0, "shares": 1295, "filled_at_utc": "2026-11-10T15:01:00Z"})
    assert _find_in_dict(r2.json(), "velocity_breaker_paused") is True
    excl = api_client.post(f"/api/positions/{pid}/exclusivity", json={"exclusivity_pr_confirmed": True})
    assert _find_in_dict(excl.json(), "clock_days") == 8
    da = api_client.post(f"/api/positions/{pid}/poll-8k", json={"p_8k_override": 50.0, "d_pin_actual_override": 0.025, "simulate_da_detected": True})
    assert da.status_code == 200
    assert _find_in_dict(da.json(), "exit_half1_price", "half_1_price") is not None


def test_t3_07_sector_collision_cleared_after_position_close(api_client: Any) -> None:
    _, op1 = _eval_and_open(api_client, make_eval_payload("ACME", deal_id="pw07_1", gics_sector="Health Care", acquirer_name="B1", financing_group="F1"))
    pid1 = str(_find_in_dict(op1.json(), "position_id"))
    ev2_fail, op2_fail = _eval_and_open(api_client, make_eval_payload("TEST", deal_id="pw07_2", gics_sector="Health Care", acquirer_name="B2", financing_group="F2"))
    assert ev2_fail["gate_status"] == "REJECTED"
    assert op2_fail.status_code in (409, 422)
    assert api_client.post(f"/api/positions/{pid1}/close", json={"exit_price": 48.0, "status": "CLOSED"}).status_code == 200
    ev2_ok, op2_ok = _eval_and_open(api_client, make_eval_payload("TEST", deal_id="pw07_2_after", gics_sector="Health Care", acquirer_name="B2", financing_group="F2"))
    assert ev2_ok["gate_status"] == "PASS"
    assert op2_ok.status_code in (200, 201)


def test_t3_08_buyer_financing_collision_across_distinct_sectors(api_client: Any) -> None:
    _, op1 = _eval_and_open(api_client, make_eval_payload("ACME", deal_id="pw08_1", gics_sector="Information Technology", acquirer_name="Blackstone", financing_group="BX_PE"))
    assert op1.status_code in (200, 201)
    _, op2 = _eval_and_open(api_client, make_eval_payload("TEST", deal_id="pw08_2", gics_sector="Industrials", acquirer_name="Blackstone", financing_group="BX_PE"))
    assert op2.status_code in (409, 422)


def test_t3_09_float_strip_plus_type3_haircut_plus_gate3_leverage(
    seed_deals_by_ticker: dict[str, dict[str, Any]], api_client: Any
) -> None:
    gpn = json.loads(json.dumps(seed_deals_by_ticker["GPN"]["evaluation_request"]))
    gpn["deal_id"] = "pw09_gpn"
    ev = extract_eval(api_client.post("/api/scoops/evaluate", json=gpn).json())
    assert ev["gate_status"] == "REJECTED"
    assert_close(_find_in_dict(ev, "nd_strict"), 20_622_976_000.0, tol=1.0)


def test_t3_10_convert_makewhole_guard_lowers_p_adj_and_l1(api_client: Any) -> None:
    base = make_eval_payload(
        "ACME",
        deal_id="pw10_grid",
        valuation={"quote_basis": "EQV_USD", "headline_amount_usd": 5_000_000_000.0},
        forensics={"n_basic": 100_000_000.0, "n_rsu_psu": 0.0, "convertible_debt_usd": 300_000_000.0, "fundamental_change_grid_parsed": True, "n_makewhole_buf_parsed": 0.0},
    )
    guarded = make_eval_payload(
        "ACME",
        deal_id="pw10_guard",
        valuation={"quote_basis": "EQV_USD", "headline_amount_usd": 5_000_000_000.0},
        forensics={"n_basic": 100_000_000.0, "n_rsu_psu": 0.0, "convertible_debt_usd": 300_000_000.0, "fundamental_change_grid_parsed": False, "n_makewhole_buf_parsed": 0.0},
    )
    ev_grid = extract_eval(api_client.post("/api/scoops/evaluate", json=base).json())
    ev_guard = extract_eval(api_client.post("/api/scoops/evaluate", json=guarded).json())
    assert ev_guard["p_adj"] < ev_grid["p_adj"]
    assert ev_guard["l1_final"] < ev_grid["l1_final"]


def test_t3_11_ambiguous_usd_plus_tier_c_plus_market_low_skip(
    seed_deals_by_ticker: dict[str, dict[str, Any]], isolated_db_path: Path, api_client: Any
) -> None:
    ash = json.loads(json.dumps(seed_deals_by_ticker["ASH"]["evaluation_request"]))
    ash["deal_id"] = "pw11_ash"
    ev = extract_eval(api_client.post("/api/scoops/evaluate", json=ash).json())
    assert ev["gate_status"] == "SKIPPED_MARKET_LOW"
    assert ev["outcome_status"] == "SKIPPED"
    assert query_sqlite(isolated_db_path, "SELECT gate_status FROM deals WHERE deal_id='pw11_ash'")[0]["gate_status"] == "SKIPPED_MARKET_LOW"


def test_t3_12_track_2b_override_broken_by_macro_stress_d_pin(
    seed_deals_by_ticker: dict[str, dict[str, Any]], api_client: Any
) -> None:
    insm = json.loads(json.dumps(seed_deals_by_ticker["INSM"]["evaluation_request"]))
    insm["deal_id"] = "pw12_insm_stress"
    insm["macro"] = {"vix": 30.0, "hy_oas_pct": 0.040, "hy_oas_5d_chg_bps": 60.0, "r_f_pct": 0.045}
    ev = extract_eval(api_client.post("/api/scoops/evaluate", json=insm).json())
    assert ev["gate_status"] == "REJECTED"


def test_t3_13_track_2b_v25_plus_buyer_vote_1_penalty(
    seed_deals_by_ticker: dict[str, dict[str, Any]], api_client: Any
) -> None:
    insm = json.loads(json.dumps(seed_deals_by_ticker["INSM"]["evaluation_request"]))
    insm["deal_id"] = "pw13_insm_vote"
    insm["antitrust"]["buyer_vote_required"] = 1
    ev = extract_eval(api_client.post("/api/scoops/evaluate", json=insm).json())
    assert ev["gate_status"] == "REJECTED"


def test_t3_14_biopharma_cvr_zero_value_in_padj_and_gate3_pass(api_client: Any) -> None:
    p = make_eval_payload(
        "ACME",
        deal_id="pw14_cvr",
        solvency={"consideration_type": "ALL_CASH_PLUS_CVR", "is_fda_approved_commercial_biopharma_bolton": True, "nominal_cvr_usd": 8.00},
    )
    ev = extract_eval(api_client.post("/api/scoops/evaluate", json=p).json())
    assert ev["gate_status"] == "PASS"
    assert_close(ev["p_adj"], 50.0 * 0.995)


def test_t3_15_sector_etf_rally_raises_p_break_into_09475_cap(api_client: Any) -> None:
    p = make_eval_payload("ACME", deal_id="pw15_etf", market={"p_unaffected": 42.0, "sector_etf_now": 1.12, "sector_etf_unaffected": 1.00, "p_live": 43.0, "p_session_low": 42.0})
    ev = extract_eval(api_client.post("/api/scoops/evaluate", json=p).json())
    assert ev["gate_status"] == "PASS"
    assert_close(ev["p_break"], 42.0 * 1.12)
    assert_close(ev["l1_final"], 0.9475 * ev["p_pin"])
    assert ev["p_star_l1"] < 0.72


def test_t3_16_dividend_yield_and_duration_tier_d_pin_floor_interaction(api_client: Any) -> None:
    p = make_eval_payload(
        "ACME",
        deal_id="pw16_div",
        market={"y_div_current": 0.08},
        antitrust={"duration_tier": "A"},
        macro={"vix": 18.0, "hy_oas_pct": 0.030, "hy_oas_5d_chg_bps": 0.0, "r_f_pct": 0.030},
    )
    ev = extract_eval(api_client.post("/api/scoops/evaluate", json=p).json())
    assert_close(ev["d_pin"], oracle_d_pin(0.030, 0.030, 18.0, 0.25, y_div_current=0.08))


def test_t3_17_rule_6190_collar_pre_sip_vs_post_dec6_sip(
    seed_deals_by_ticker: dict[str, dict[str, Any]], api_client: Any
) -> None:
    sgry = json.loads(json.dumps(seed_deals_by_ticker["SGRY"]["evaluation_request"]))
    sgry["deal_id"] = "pw17_presip"
    sgry["eval_timestamp_utc"] = "2026-12-07T01:30:00Z"  # 20:30 EST
    ev_pre = extract_eval(api_client.post("/api/scoops/evaluate", json=sgry).json())
    sgry["deal_id"] = "pw17_sip"
    sgry["eval_timestamp_utc"] = "2026-12-07T02:30:00Z"  # 21:30 EST
    ev_sip = extract_eval(api_client.post("/api/scoops/evaluate", json=sgry).json())
    assert ev_pre["adverse_selection_warning"] is False
    assert ev_sip["adverse_selection_warning"] is True


def test_t3_18_unconfirmed_dec6_warning_blocks_position_open_until_confirmed(
    seed_deals_by_ticker: dict[str, dict[str, Any]], api_client: Any
) -> None:
    sgry = json.loads(json.dumps(seed_deals_by_ticker["SGRY"]["evaluation_request"]))
    sgry["deal_id"] = "pw18_unconf"
    sgry["track_input"]["user_adverse_selection_confirmed"] = False
    sgry["track_input"]["user_adverse_selection_rationale"] = None
    assert api_client.post("/api/scoops/evaluate", json=sgry).status_code == 200
    assert api_client.post("/api/positions/open", json={"deal_id": "pw18_unconf"}).status_code in (409, 422)
    sgry["deal_id"] = "pw18_conf"
    sgry["track_input"]["user_adverse_selection_confirmed"] = True
    sgry["track_input"]["user_adverse_selection_rationale"] = "Verified Rule 6190 ask liquidity"
    assert api_client.post("/api/scoops/evaluate", json=sgry).status_code == 200
    assert api_client.post("/api/positions/open", json={"deal_id": "pw18_conf"}).status_code in (200, 201)


def test_t3_19_rss_403_partial_degradation_to_paste_scoop_evaluate(
    mock_external_feeds: Any, api_client: Any
) -> None:
    mock_external_feeds.rss_globenewswire_status = 403
    wire = api_client.get("/api/wire?refresh=true").json()
    assert len(wire["items"]) >= 1
    item = wire["items"][0]
    ev_r = api_client.post(
        "/api/scoops/evaluate",
        json={"ticker": "ACME", "source_outlet": "WSJ", "headline": item["title"], "url": item.get("link"), "eval_timestamp_utc": "2026-11-10T15:00:00Z"},
    )
    assert ev_r.status_code == 200


def test_t3_20_sec_fred_outage_falls_back_to_prewarmed_cache(
    mock_external_feeds: Any, monkeypatch: pytest.MonkeyPatch, api_client: Any
) -> None:
    monkeypatch.setattr("time.sleep", lambda _s: None)
    assert api_client.post("/api/macro/refresh", json={"force_refresh": True}).status_code == 200
    assert api_client.post("/api/forensics/calculate", json={"ticker": "ACME", "quote_basis": "PER_SHARE", "p_raw_per_share": 50.0, "force_refresh": True}).status_code == 200
    mock_external_feeds.sec_outage_status = 503
    mock_external_feeds.fred_outage_status = 503
    assert api_client.post("/api/macro/refresh", json={"force_refresh": True}).status_code == 200
    assert api_client.post("/api/forensics/calculate", json={"ticker": "ACME", "quote_basis": "PER_SHARE", "p_raw_per_share": 50.0, "force_refresh": True}).status_code == 200


def test_t3_21_make_seed_cli_visible_in_http_deals_and_backtest(
    isolated_db_path: Path, api_client: Any
) -> None:
    assert run_cli(["make", "seed"], env_overrides={"ARB_CANNON_DB_PATH": str(isolated_db_path)}).returncode == 0
    deals = api_client.get("/api/deals").json()["deals"]
    assert len(deals) == 17
    bt = api_client.get("/api/backtest/control-universe").json()
    assert bt["summary"]["total_deals"] == 17


def test_t3_22_live_evaluated_deals_aggregate_with_seeded_denominator(
    isolated_db_path: Path, api_client: Any
) -> None:
    assert run_cli(["make", "seed"], env_overrides={"ARB_CANNON_DB_PATH": str(isolated_db_path)}).returncode == 0
    assert api_client.post("/api/scoops/evaluate", json=make_eval_payload("ACME", deal_id="pw22_ok")).status_code == 200
    assert api_client.post("/api/scoops/evaluate", json=make_eval_payload("TEST", deal_id="pw22_rej", wire={"source_outlet": "BETAVILLE", "confirms_two_way_talks": False})).status_code == 200
    assert len(api_client.get("/api/deals").json()["deals"]) == 19


def test_t3_23_goog_attack_across_endpoints_leaves_ledger_clean(
    isolated_db_path: Path, api_client: Any
) -> None:
    assert api_client.post("/api/scoops/evaluate", json=make_eval_payload("GOOG")).status_code == 422
    assert api_client.post("/api/forensics/calculate", json={"ticker": "GOOGL", "quote_basis": "PER_SHARE", "p_raw_per_share": 180.0}).status_code == 422
    assert api_client.post("/api/positions/open", json={"ticker": "GOOG", "gics_sector": "Communication Services", "acquirer_name": "X"}).status_code == 422
    for tbl in ("deals", "sec_forensics", "active_positions", "backtest_ledger"):
        assert query_sqlite(isolated_db_path, f"SELECT COUNT(*) AS n FROM {tbl}")[0]["n"] == 0


def test_t3_24_poll_8k_persists_exit_ticket_in_active_positions(
    mock_external_feeds: Any, isolated_db_path: Path, api_client: Any
) -> None:
    _, op = _eval_and_open(api_client, make_eval_payload("PTC", deal_id="pw24_ptc"))
    pid = str(_find_in_dict(op.json(), "position_id"))
    mock_external_feeds.enable_8k_da_tickers.add("PTC")
    r = api_client.post(f"/api/positions/{pid}/poll-8k", json={"p_8k_override": 205.0, "d_pin_actual_override": 0.0447})
    assert r.status_code == 200
    row = query_sqlite(isolated_db_path, "SELECT * FROM active_positions WHERE position_id=?", (pid,))[0]
    assert row["da_8k_detected_at"] is not None
    assert_close(row["exit_half1_price"], 205.0 * (1.0 - 0.0447))
    assert_close(row["exit_half2_price"], min(205.0, 205.0 * (1.0 - 0.0447 + 0.0035)))


def test_t3_25_pre_da_position_transitions_on_8k_while_new_signed_8k_rejected(
    seed_deals_by_ticker: dict[str, dict[str, Any]], mock_external_feeds: Any, api_client: Any
) -> None:
    _, op = _eval_and_open(api_client, make_eval_payload("ACME", deal_id="pw25_pre"))
    pid = str(_find_in_dict(op.json(), "position_id"))
    mock_external_feeds.enable_8k_da_tickers.add("ACME")
    assert api_client.post(f"/api/positions/{pid}/poll-8k", json={"p_8k_override": 50.0, "d_pin_actual_override": 0.02}).status_code == 200
    bill = json.loads(json.dumps(seed_deals_by_ticker["BILL"]["evaluation_request"]))
    ev_bill = extract_eval(api_client.post("/api/scoops/evaluate", json=bill).json())
    assert ev_bill["rejection_code"] == "G1_ALREADY_SIGNED_8K"


def test_t3_26_tsm_itm_options_plus_type2_eqv_reduces_l1(api_client: Any) -> None:
    no_opt = extract_eval(
        api_client.post(
            "/api/scoops/evaluate",
            json=make_eval_payload("ACME", deal_id="pw26_0", valuation={"quote_basis": "EQV_USD", "headline_amount_usd": 5_000_000_000.0}, forensics={"n_basic": 100_000_000.0, "n_rsu_psu": 0.0}),
        ).json()
    )
    with_opt = extract_eval(
        api_client.post(
            "/api/scoops/evaluate",
            json=make_eval_payload("ACME", deal_id="pw26_1", valuation={"quote_basis": "EQV_USD", "headline_amount_usd": 5_000_000_000.0}, forensics={"n_basic": 100_000_000.0, "n_rsu_psu": 0.0, "option_tranches": [{"shares": 20_000_000.0, "strike_price": 25.0}]}),
        ).json()
    )
    assert with_opt["p_adj"] < no_opt["p_adj"]
    assert with_opt["l1_final"] < no_opt["l1_final"]


def test_t3_27_unattended_resting_bid_blocks_even_large_ev_eqv_misread(
    seed_deals_by_ticker: dict[str, dict[str, Any]], api_client: Any
) -> None:
    bmbl = json.loads(json.dumps(seed_deals_by_ticker["BMBL"]["evaluation_request"]))
    bmbl["deal_id"] = "pw27_unattended"
    bmbl["track_input"]["unattended_resting_bid"] = True
    ev = extract_eval(api_client.post("/api/scoops/evaluate", json=bmbl).json())
    assert ev["gate_status"] == "REJECTED"


def test_t3_28_ui_health_openapi_and_open_position_consistency(api_client: Any) -> None:
    _, op = _eval_and_open(api_client, make_eval_payload("ACME", deal_id="pw28_1"))
    assert op.status_code in (200, 201)
    assert api_client.get("/").status_code == 200
    health = api_client.get("/api/health").json()
    assert health["zero_auto_trade"] is True
    assert _find_in_dict(health, "open_positions_count", "active_positions", "positions_count") == 1
    assert "broker" not in json.dumps(api_client.get("/openapi.json").json()).lower()
