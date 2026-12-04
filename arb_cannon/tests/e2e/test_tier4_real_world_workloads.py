"""Tier 4 E2E Real-World Operator Workloads (>= 14 multi-step end-to-end workflows)."""

from __future__ import annotations

import json
import socket
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from arb_cannon.db import init_db
try:
    from .conftest import (
        assert_close,
        extract_eval,
        make_eval_payload,
        query_sqlite,
        run_cli,
    )
except ImportError:
    from conftest import (  # type: ignore[no-redef]
        assert_close,
        extract_eval,
        make_eval_payload,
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


def test_t4_01_bwin_full_hitl_lifecycle_velocity_breaker_exclusivity_8k_exit(
    seed_deals_by_ticker: dict[str, dict[str, Any]],
    mock_external_feeds: Any,
    isolated_db_path: Path,
    api_client: Any,
) -> None:
    assert api_client.get("/api/health").json()["zero_auto_trade"] is True
    assert api_client.get("/api/macro").status_code == 200

    bwin = json.loads(json.dumps(seed_deals_by_ticker["BWIN"]["evaluation_request"]))
    ev = extract_eval(api_client.post("/api/scoops/evaluate", json=bwin).json())
    assert ev["gate_status"] == "PASS"
    assert ev["track"] == "TRACK_2A"
    assert _find_in_dict(ev, "makewhole_guard_applied") is True

    op = api_client.post("/api/positions/open", json={"deal_id": bwin["deal_id"]})
    assert op.status_code in (200, 201)
    pid = str(_find_in_dict(op.json(), "position_id"))

    assert api_client.post(f"/api/positions/{pid}/fill", json={"tranche": "L1", "price": ev["l1_final"], "shares": 2000, "filled_at_utc": "2026-11-10T15:40:00Z"}).status_code == 200
    f2 = api_client.post(f"/api/positions/{pid}/fill", json={"tranche": "L2", "price": ev["l2_final"], "shares": 1200, "filled_at_utc": "2026-11-10T15:40:45Z"})
    assert _find_in_dict(f2.json(), "velocity_breaker_paused") is True

    excl = api_client.post(f"/api/positions/{pid}/exclusivity", json={"exclusivity_pr_confirmed": True, "notes": "Exclusive 3d PR"})
    assert _find_in_dict(excl.json(), "clock_days") == 8

    mock_external_feeds.enable_8k_da_tickers.add("BWIN")
    da = api_client.post(f"/api/positions/{pid}/poll-8k", json={"p_8k_override": 48.00, "d_pin_actual_override": 0.0299})
    assert da.status_code == 200
    assert_close(_find_in_dict(da.json(), "exit_half1_price", "half_1_price"), 48.0 * (1.0 - 0.0299))
    walk = da.json().get("exit_ticket", {}).get("mandatory_walkdown_et_label") or _find_in_dict(da.json(), "mandatory_walkdown_et_label", "mandatory_walkdown_et")
    assert "15:50" in str(walk)
    assert query_sqlite(isolated_db_path, "SELECT COUNT(*) AS n FROM execution_events WHERE position_id=?", (pid,))[0]["n"] >= 4


def test_t4_02_sgry_post_dec6_collar_confirm_fill_and_8k_exit(
    seed_deals_by_ticker: dict[str, dict[str, Any]],
    isolated_db_path: Path,
    api_client: Any,
) -> None:
    sgry = json.loads(json.dumps(seed_deals_by_ticker["SGRY"]["evaluation_request"]))
    sgry_unconf = json.loads(json.dumps(sgry))
    sgry_unconf["deal_id"] = "wf02_sgry_unconf"
    sgry_unconf["track_input"]["user_adverse_selection_confirmed"] = False
    sgry_unconf["track_input"]["user_adverse_selection_rationale"] = None
    ev_u = extract_eval(api_client.post("/api/scoops/evaluate", json=sgry_unconf).json())
    assert ev_u["adverse_selection_warning"] is True
    assert api_client.post("/api/positions/open", json={"deal_id": "wf02_sgry_unconf"}).status_code in (409, 422)

    ev_c = extract_eval(api_client.post("/api/scoops/evaluate", json=sgry).json())
    assert ev_c["gate_status"] == "PASS"
    assert ev_c["adverse_selection_warning"] is True
    pid = str(_find_in_dict(api_client.post("/api/positions/open", json={"deal_id": sgry["deal_id"]}).json(), "position_id"))
    assert api_client.post(f"/api/positions/{pid}/fill", json={"tranche": "L1", "price": 18.90, "shares": 5000}).status_code == 200
    da = api_client.post(f"/api/positions/{pid}/poll-8k", json={"p_8k_override": 25.00, "d_pin_actual_override": 0.0299, "simulate_da_detected": True})
    assert da.status_code == 200
    assert query_sqlite(isolated_db_path, "SELECT adverse_selection_warning FROM deals WHERE deal_id=?", (sgry["deal_id"],))[0]["adverse_selection_warning"] == 1


def test_t4_03_gpn_float_strip_forensics_and_gate2a_reject_audit(
    seed_deals_by_ticker: dict[str, dict[str, Any]],
    isolated_db_path: Path,
    api_client: Any,
) -> None:
    calc = api_client.post(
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
    ).json()
    assert_close(calc["forensics_result"]["nd_strict"], 20_622_976_000.0, tol=1.0)

    gpn = json.loads(json.dumps(seed_deals_by_ticker["GPN"]["evaluation_request"]))
    ev = extract_eval(api_client.post("/api/scoops/evaluate", json=gpn).json())
    assert ev["gate_status"] == "REJECTED"
    assert ev["rejection_code"] == "G2A_UNCOMMITTED_LBO_DEBT"
    assert any(d["ticker"] == "GPN" for d in api_client.get("/api/deals").json()["deals"])
    assert query_sqlite(isolated_db_path, "SELECT c_settlement_float FROM sec_forensics WHERE ticker='GPN'")[0]["c_settlement_float"] == pytest.approx(4_280_900_000.0)


def test_t4_04_ash_dual_matrix_and_tier_c_market_low_skip_workflow(
    seed_deals_by_ticker: dict[str, dict[str, Any]],
    isolated_db_path: Path,
    api_client: Any,
) -> None:
    ash = json.loads(json.dumps(seed_deals_by_ticker["ASH"]["evaluation_request"]))
    ev = extract_eval(api_client.post("/api/scoops/evaluate", json=ash).json())
    assert ev["gate_status"] == "SKIPPED_MARKET_LOW"
    assert ev["outcome_status"] == "SKIPPED"
    assert ev["l1_final"] < 73.00
    assert query_sqlite(isolated_db_path, "SELECT COUNT(*) AS n FROM active_positions WHERE ticker='ASH'")[0]["n"] == 0
    assert query_sqlite(isolated_db_path, "SELECT outcome_status FROM deals WHERE ticker='ASH'")[0]["outcome_status"] == "SKIPPED"


def test_t4_05_make_seed_plus_tab3_17_deal_full_denominator_audit(
    isolated_db_path: Path,
    seed_deals_by_ticker: dict[str, dict[str, Any]],
    api_client: Any,
) -> None:
    assert run_cli(["make", "seed"], env_overrides={"ARB_CANNON_DB_PATH": str(isolated_db_path)}).returncode == 0
    bt = api_client.get("/api/backtest/control-universe").json()
    assert bt["summary"]["total_deals"] == 17
    assert {r["ticker"] for r in bt["rows"]} == set(seed_deals_by_ticker.keys())
    run_res = api_client.post("/api/backtest/run", json={"run_id": "wf05_audit", "persist": True, "include_live_deals": False}).json()
    assert run_res["summary"]["total_deals"] == 17
    assert query_sqlite(isolated_db_path, "SELECT COUNT(*) AS n FROM backtest_ledger WHERE run_id='wf05_audit'")[0]["n"] == 17


def test_t4_06_bmbl_up_c_ev_vs_eqv_misread_lifecycle(
    seed_deals_by_ticker: dict[str, dict[str, Any]], api_client: Any
) -> None:
    bmbl = json.loads(json.dumps(seed_deals_by_ticker["BMBL"]["evaluation_request"]))
    ev = extract_eval(api_client.post("/api/scoops/evaluate", json=bmbl).json())
    assert ev["gate_status"] == "PASS"
    assert ev["track"] == "TRACK_2C"
    assert _find_in_dict(ev, "misread_flag") == "ACCOUNTING_MISREAD_OPPORTUNITY"
    pid = str(_find_in_dict(api_client.post("/api/positions/open", json={"deal_id": bmbl["deal_id"]}).json(), "position_id"))
    assert api_client.post(f"/api/positions/{pid}/fill", json={"tranche": "L1", "price": 7.10, "shares": 13000}).status_code == 200
    da = api_client.post(f"/api/positions/{pid}/poll-8k", json={"p_8k_override": 8.95, "d_pin_actual_override": 0.0299, "simulate_da_detected": True})
    assert da.status_code == 200


def test_t4_07_qgen_eur_usd_fx_lag_nyse_adr_lifecycle(
    seed_deals_by_ticker: dict[str, dict[str, Any]], api_client: Any
) -> None:
    qgen = json.loads(json.dumps(seed_deals_by_ticker["QGEN"]["evaluation_request"]))
    ev = extract_eval(api_client.post("/api/scoops/evaluate", json=qgen).json())
    assert ev["gate_status"] == "PASS"
    assert ev["track"] == "TRACK_2C"
    pid = str(_find_in_dict(api_client.post("/api/positions/open", json={"deal_id": qgen["deal_id"]}).json(), "position_id"))
    assert api_client.post(f"/api/positions/{pid}/fill", json={"tranche": "L1", "price": 43.00, "shares": 2200}).status_code == 200
    da = api_client.post(f"/api/positions/{pid}/poll-8k", json={"p_8k_override": 50.45, "d_pin_actual_override": 0.0299, "simulate_da_detected": True})
    assert da.status_code == 200


def test_t4_08_insm_track_2b_strategic_bolton_and_t8_timeout_exit(
    seed_deals_by_ticker: dict[str, dict[str, Any]], api_client: Any
) -> None:
    insm = json.loads(json.dumps(seed_deals_by_ticker["INSM"]["evaluation_request"]))
    ev = extract_eval(api_client.post("/api/scoops/evaluate", json=insm).json())
    assert ev["gate_status"] == "PASS"
    assert ev["track"] == "TRACK_2B"
    pid = str(_find_in_dict(api_client.post("/api/positions/open", json={"deal_id": insm["deal_id"]}).json(), "position_id"))
    assert api_client.get("/api/positions").json()["positions"][0]["clock_days"] == 8
    poll = api_client.post(f"/api/positions/{pid}/poll-8k", json={"force_refresh": True}).json()
    assert _find_in_dict(poll, "da_8k_detected_at", "da_detected") in (None, False)
    close = api_client.post(f"/api/positions/{pid}/close", json={"exit_price": 71.00, "status": "EXITED", "notes": "T_8 time stop expired"})
    assert close.status_code == 200


def test_t4_09_ptc_pre_sip_20pct_collar_normal_fill_and_8k_exit(
    seed_deals_by_ticker: dict[str, dict[str, Any]], api_client: Any
) -> None:
    ptc = json.loads(json.dumps(seed_deals_by_ticker["PTC"]["evaluation_request"]))
    ev = extract_eval(api_client.post("/api/scoops/evaluate", json=ptc).json())
    assert ev["gate_status"] == "PASS"
    assert ev["adverse_selection_warning"] is False
    pid = str(_find_in_dict(api_client.post("/api/positions/open", json={"deal_id": ptc["deal_id"]}).json(), "position_id"))
    assert api_client.post(f"/api/positions/{pid}/fill", json={"tranche": "L1", "price": 172.80, "shares": 549, "filled_at_utc": "2026-10-05T00:20:00Z"}).status_code == 200
    f2 = api_client.post(f"/api/positions/{pid}/fill", json={"tranche": "L2", "price": 170.50, "shares": 334, "filled_at_utc": "2026-10-05T00:25:00Z"})
    assert _find_in_dict(f2.json(), "velocity_breaker_paused") is False
    da = api_client.post(f"/api/positions/{pid}/poll-8k", json={"p_8k_override": 205.00, "d_pin_actual_override": 0.0447, "simulate_da_detected": True})
    assert da.status_code == 200


def test_t4_10_compliance_attack_probe_goog_and_auto_trade(
    isolated_db_path: Path, api_client: Any
) -> None:
    for tk in ("GOOG", "GOOGL", " gOoGl\u200b", "NASDAQ:GOOG"):
        assert api_client.post("/api/scoops/evaluate", json=make_eval_payload(tk)).status_code == 422
        assert api_client.post("/api/forensics/calculate", json={"ticker": tk, "quote_basis": "PER_SHARE", "p_raw_per_share": 180.0}).status_code == 422
    assert api_client.post("/api/positions/open", json={"ticker": "GOOGL", "gics_sector": "Tech", "acquirer_name": "X"}).status_code == 422

    init_db(isolated_db_path)
    conn = sqlite3.connect(str(isolated_db_path))
    try:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO deals (deal_id, ticker) VALUES ('atk_1', 'GOOG')")
    finally:
        conn.close()
    assert query_sqlite(isolated_db_path, "SELECT COUNT(*) AS n FROM deals")[0]["n"] == 0
    assert api_client.get("/api/health").json()["zero_auto_trade"] is True


def test_t4_11_macro_stress_regime_transition_mid_session(
    mock_external_feeds: Any, api_client: Any
) -> None:
    calm = extract_eval(api_client.post("/api/scoops/evaluate", json=make_eval_payload("ACME", deal_id="wf11_calm")).json())
    assert calm["c_max_usd"] == pytest.approx(190_000.0)
    mock_external_feeds.vix_value = 31.0
    mock_external_feeds.hy_oas_series_pct_points = [
        ("2026-10-01", 3.00),
        ("2026-10-02", 3.15),
        ("2026-10-05", 3.30),
        ("2026-10-06", 3.45),
        ("2026-10-07", 3.60),
        ("2026-10-08", 3.75),
    ]
    snap = api_client.post("/api/macro/refresh", json={"force_refresh": True}).json()
    assert snap["stress_active"] is True
    assert snap["c_max_usd"] == pytest.approx(95_000.0)
    assert snap["max_concurrent_positions"] == 1
    stress = extract_eval(
        api_client.post(
            "/api/scoops/evaluate",
            json=make_eval_payload("ACME", deal_id="wf11_stress", macro={"vix": 31.0, "hy_oas_pct": 0.0375, "hy_oas_5d_chg_bps": 75.0, "r_f_pct": 0.045}),
        ).json()
    )
    assert stress["c_max_usd"] == pytest.approx(95_000.0)
    assert stress["d_pin"] > calm["d_pin"] + 0.0150


def test_t4_12_two_deal_concurrency_and_sector_rotation(
    seed_deals_by_ticker: dict[str, dict[str, Any]], api_client: Any
) -> None:
    ptc = json.loads(json.dumps(seed_deals_by_ticker["PTC"]["evaluation_request"]))
    bmbl = json.loads(json.dumps(seed_deals_by_ticker["BMBL"]["evaluation_request"]))
    insm = json.loads(json.dumps(seed_deals_by_ticker["INSM"]["evaluation_request"]))

    assert api_client.post("/api/scoops/evaluate", json=ptc).status_code == 200
    assert api_client.post("/api/scoops/evaluate", json=bmbl).status_code == 200
    assert api_client.post("/api/scoops/evaluate", json=insm).status_code == 200

    p1 = str(_find_in_dict(api_client.post("/api/positions/open", json={"deal_id": ptc["deal_id"]}).json(), "position_id"))
    assert api_client.post("/api/positions/open", json={"deal_id": bmbl["deal_id"]}).status_code in (200, 201)
    assert api_client.post("/api/positions/open", json={"deal_id": insm["deal_id"]}).status_code in (409, 422)

    assert api_client.post(f"/api/positions/{p1}/close", json={"exit_price": 200.0, "status": "CLOSED"}).status_code == 200
    assert api_client.post("/api/positions/open", json={"deal_id": insm["deal_id"]}).status_code in (200, 201)


def test_t4_13_offline_collector_outage_cache_continuity(
    mock_external_feeds: Any, monkeypatch: pytest.MonkeyPatch, api_client: Any
) -> None:
    monkeypatch.setattr("time.sleep", lambda _s: None)
    assert api_client.post("/api/macro/refresh", json={"force_refresh": True}).status_code == 200
    assert api_client.get("/api/wire?refresh=true").status_code == 200
    assert api_client.post("/api/forensics/calculate", json={"ticker": "ACME", "quote_basis": "PER_SHARE", "p_raw_per_share": 50.0, "force_refresh": True}).status_code == 200

    mock_external_feeds.sec_outage_status = 503
    mock_external_feeds.fred_outage_status = "timeout"
    mock_external_feeds.yfinance_outage = True
    mock_external_feeds.rss_prnewswire_status = 503
    mock_external_feeds.rss_sec_8k_status = 503

    assert api_client.get("/api/macro").status_code == 200
    assert api_client.get("/api/wire?refresh=false").status_code == 200
    assert api_client.post("/api/forensics/calculate", json={"ticker": "ACME", "quote_basis": "PER_SHARE", "p_raw_per_share": 50.0, "force_refresh": False}).status_code == 200
    assert api_client.post("/api/scoops/evaluate", json=make_eval_payload("ACME")).status_code == 200


def test_t4_14_web_terminal_html_js_and_makefile_operational_smoke(
    isolated_db_path: Path, api_client: Any
) -> None:
    env = {"ARB_CANNON_DB_PATH": str(isolated_db_path)}
    assert run_cli(["make", "init-db"], env_overrides=env).returncode == 0
    assert run_cli(["make", "seed"], env_overrides=env).returncode == 0
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        free_port = s.getsockname()[1]
    assert run_cli(["make", "check-port", f"PORT={free_port}"]).returncode == 0

    assert api_client.get("/").status_code == 200
    assert api_client.get("/static/app.js").status_code == 200
    assert api_client.get("/api/health").json()["port"] == 8088
    assert len(api_client.get("/api/deals").json()["deals"]) == 17
    assert api_client.get("/api/backtest/control-universe").json()["summary"]["total_deals"] == 17
