"""Tier 5 white-box adversarial hardening tests across config, DB, engine, collectors, and web API."""

from __future__ import annotations

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from arb_cannon.collectors import (
    HttpResponse,
    HttpTransport,
)
from arb_cannon.collectors.macro_market import (
    MacroMarketCollector,
    _normalize_dividend_yield,
    _parse_fred_csv,
)
from arb_cannon.collectors.sec_forensics import (
    SecEdgarClient,
    _extract_latest_xbrl_fact,
    _parse_8k_items,
)
from arb_cannon.collectors.wire_ingest import (
    ScoopJsonRequest,
    ScoopPasteRequest,
    WireIngestCollector,
)
from arb_cannon.config import (
    AppSettings,
    ComplianceBlockError,
    Dec6AdverseSelectionRules,
    RulesConfig,
    _validate_hhmm,
    clear_config_caches,
    ensure_no_blocked_tickers_in_text,
    ensure_no_blocked_tickers_in_value,
    get_rules,
    load_rules,
    scan_text_for_blocked_tickers,
    validate_ticker_allowed,
)
from arb_cannon.db import (
    ActivePosition,
    BacktestLedger,
    CollectorCache,
    Deal,
    ExecutionEvent,
    SecForensics,
    cache_get,
    cache_set,
    dispose_engines,
    get_db,
    get_engine,
    get_raw_connection,
    init_db,
    session_scope,
)
from arb_cannon.engine.gates import (
    ConsiderationType,
    DealEvaluationRequest,
    DealTrack,
    DealValuationInput,
    DurationTier,
    Gate0MarketInput,
    Gate1WireInput,
    Gate2TrackInput,
    Gate3SolvencyInput,
    Gate4AntitrustInput,
    GateStatus,
    MacroContextInput,
    MisreadFlag,
    MisreadType,
    OptionTranche,
    OutcomeStatus,
    QuoteBasis,
    SecForensicsInput,
    evaluate_deal,
    evaluate_gate0,
    evaluate_gate1,
    evaluate_gate5a_forensics,
)
from arb_cannon.engine.ledger_backtest import (
    HistoricalOutcomeSpec,
    MacroBaselineSpec,
    ScorecardRow,
    _compute_summary,
    main as backtest_main,
    record_live_evaluation_to_ledger,
    run_control_universe_backtest,
    seed_control_universe,
)
from arb_cannon.engine.sizing_and_exits import (
    OpenPositionSummary,
    QuoteType,
    TrackType,
    TypeIVQuoteBasis,
    add_trading_days,
    build_post_8k_exit_ticket,
    compute_closed_form_ladders,
    compute_p_adj,
    compute_spot_implied_p_star,
    evaluate_clock_status,
    evaluate_velocity_breaker,
    extend_clock_for_exclusivity,
    init_position_clock,
    nyse_holidays_for_year,
)
from arb_cannon.web.app import create_app


@pytest.fixture(autouse=True)
def _isolated_t5(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    clear_config_caches()
    db_file = tmp_path / "tier5_hardening.db"
    monkeypatch.setenv("ARB_CANNON_DB_PATH", str(db_file))
    monkeypatch.setenv("SEC_USER_AGENT", "ArbCannonTier5Test t5@example.com")
    dispose_engines()
    init_db(db_file)
    yield db_file
    dispose_engines()
    clear_config_caches()


def _base_eval_req(**overrides: object) -> DealEvaluationRequest:
    defaults: dict[str, object] = {
        "deal_id": "t5_base_01",
        "ticker": "PTC",
        "target_name": "PTC Inc.",
        "acquirer_name": "Autodesk",
        "gics_sector": "Information Technology",
        "scoop_timestamp_utc": datetime(2026, 12, 4, 15, 0, tzinfo=timezone.utc),
        "eval_timestamp_utc": datetime(2026, 12, 4, 15, 5, tzinfo=timezone.utc),
        "market": Gate0MarketInput(
            domicile="US",
            exchange="NASDAQ",
            entity_structure="CORP",
            unaffected_mcap_usd=18_000_000_000.0,
            addv_20d_usd=120_000_000.0,
            p_unaffected=150.0,
            p_reference_close=150.0,
            p_live=170.0,
            p_session_low=168.0,
            bid_ask_spread_pct=0.0020,
            depth_within_50bps_usd=150_000.0,
        ),
        "wire": Gate1WireInput(
            source_outlet="BLOOMBERG",
            headline="Autodesk in advanced talks to acquire PTC for $200/sh",
        ),
        "track_input": Gate2TrackInput(),
        "solvency": Gate3SolvencyInput(
            buyer_unrestricted_cash_usd=25_000_000_000.0,
            buyer_revolver_avail_usd=10_000_000_000.0,
        ),
        "antitrust": Gate4AntitrustInput(duration_tier=DurationTier.B, buyer_vote_required=0),
        "valuation": DealValuationInput(quote_basis=QuoteBasis.PER_SHARE, p_raw_per_share=200.0),
        "forensics": None,
        "macro": MacroContextInput(vix=18.0, hy_oas_pct=0.032, hy_oas_5d_chg_bps=5.0, r_f_pct=0.045),
    }
    defaults.update(overrides)
    return DealEvaluationRequest(**defaults)  # type: ignore[arg-type]


# ===========================================================================
# 1. config.py — Compliance Unicode Evasion & RulesConfig Validator Branches
# ===========================================================================


@pytest.mark.parametrize(
    "evasion",
    [
        "GO\u200bOG",
        "G\ufeffOOGL",
        "GO\u00adOG",
        "G\u200dOOG",
        "\uff27\uff2f\uff2f\uff27",
        "\uff27\uff2f\uff2f\uff27\uff2c",
        "NASDAQ:GO\u200bOG",
    ],
)
def test_t5_config_blocks_unicode_zero_width_and_fullwidth_goog_preserving_legit(evasion: str) -> None:
    with pytest.raises(ComplianceBlockError):
        validate_ticker_allowed(evasion)
    with pytest.raises(ComplianceBlockError):
        ensure_no_blocked_tickers_in_text(f"Rumor about {evasion} buyout")
    with pytest.raises(ComplianceBlockError):
        ensure_no_blocked_tickers_in_value({"nested": [{"k": evasion}]})
    assert len(scan_text_for_blocked_tickers(f"Buy {evasion} now")) >= 1

    # Legitimate words & tickers must NEVER false-positive even with zero-width padding
    for legit in ("GOGO", "GOOGOL", "Google", "GOOGLE", "Google\u200b Cloud", "Googolplex"):
        assert scan_text_for_blocked_tickers(legit) == []
        ensure_no_blocked_tickers_in_text(legit)
        ensure_no_blocked_tickers_in_value({"company": legit})


def test_t5_config_validator_error_branches() -> None:
    with pytest.raises(ValueError):
        validate_ticker_allowed(123)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        _validate_hhmm("24:00")
    with pytest.raises(ValidationError):
        AppSettings(sec_user_agent="  ab  ")

    raw = load_rules().model_dump()
    bad_comp = load_rules().model_dump()
    bad_comp["compliance"]["blocked_tickers"] = ["GOOG"]
    with pytest.raises(ValidationError):
        RulesConfig.model_validate(bad_comp)

    bad_tranche_neg = load_rules().model_dump()
    bad_tranche_neg["sleeve"]["tranche_weights"] = [0.0, 0.5, 0.5]
    with pytest.raises(ValidationError):
        RulesConfig.model_validate(bad_tranche_neg)

    bad_tranche_sum = load_rules().model_dump()
    bad_tranche_sum["sleeve"]["tranche_weights"] = [0.5, 0.3, 0.1]
    with pytest.raises(ValidationError):
        RulesConfig.model_validate(bad_tranche_sum)

    bad_cmax = load_rules().model_dump()
    bad_cmax["sleeve"]["c_max_normal_usd"] = 180_000.0
    with pytest.raises(ValidationError):
        RulesConfig.model_validate(bad_cmax)

    bad_t2b = load_rules().model_dump()
    bad_t2b["tracks"]["track_2b"]["anchor_v_low_weight"] = 0.6
    with pytest.raises(ValidationError):
        RulesConfig.model_validate(bad_t2b)

    bad_t4 = load_rules().model_dump()
    bad_t4["gate5b"]["type_4_v_low_weight"] = 0.5
    with pytest.raises(ValidationError):
        RulesConfig.model_validate(bad_t4)

    bad_ladder = load_rules().model_dump()
    bad_ladder["gate5c"]["l2_pin_multiplier"] = 0.95
    with pytest.raises(ValidationError):
        RulesConfig.model_validate(bad_ladder)

    bad_half = load_rules().model_dump()
    bad_half["lifecycle"]["post_8k_half1_weight"] = 0.6
    with pytest.raises(ValidationError):
        RulesConfig.model_validate(bad_half)

    bad_tiers_key = load_rules().model_dump()
    del bad_tiers_key["gate4"]["duration_tiers"]["C"]
    with pytest.raises(ValidationError):
        RulesConfig.model_validate(bad_tiers_key)

    bad_tiers_ord = load_rules().model_dump()
    bad_tiers_ord["gate4"]["duration_tiers"]["B"] = 0.90
    with pytest.raises(ValidationError):
        RulesConfig.model_validate(bad_tiers_ord)

    d6 = Dec6AdverseSelectionRules(
        sip_cutoff_utc=datetime(2026, 12, 6, 21, 0, 0),
        et_session_start="21:00",
        et_session_end="04:00",
        warning_code="HIGH_HFT_ADVERSE_SELECTION_WARNING",
        exempt_misread_types=("EV_VS_EQV", "FX_LAG"),
    )
    assert d6.sip_cutoff_utc.tzinfo == timezone.utc
    assert raw["version"] == "2.0.0"


# ===========================================================================
# 2. db.py — Interior ZWSP CHECK, get_db(), FK Cascade, External Unlink, Cache
# ===========================================================================


@pytest.mark.parametrize("bad_tk", ["GO\u200bOG", "GO\ufeffOGL", "G\u200dOOG", "GO\u00adOG"])
def test_t5_db_check_constraints_block_interior_invisible_chars_across_all_5_tables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_tk: str
) -> None:
    db_file = tmp_path / "t5_zwsp.db"
    monkeypatch.setenv("ARB_CANNON_DB_PATH", str(db_file))
    dispose_engines()
    init_db(db_file)
    conn = get_raw_connection(db_file)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO deals (deal_id, ticker) VALUES ('d1', ?)", (bad_tk,))
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO sec_forensics (ticker) VALUES (?)", (bad_tk,))
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO active_positions (position_id, ticker) VALUES ('p1', ?)", (bad_tk,))
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO execution_events (ticker) VALUES (?)", (bad_tk,))
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO backtest_ledger (ticker) VALUES (?)", (bad_tk,))
    finally:
        conn.close()
        dispose_engines()


def test_t5_db_get_db_fk_cascade_unlink_recovery_and_cache_nan_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_file = tmp_path / "t5_db.db"
    monkeypatch.setenv("ARB_CANNON_DB_PATH", str(db_file))
    dispose_engines()
    init_db(db_file)

    try:
        gen = get_db()
        sess = next(gen)
        assert sess.query(Deal).count() == 0
        with pytest.raises(StopIteration):
            next(gen)

        with session_scope(db_file) as s:
            s.add(Deal(deal_id="d_cas", ticker="PTC"))
            s.add(SecForensics(deal_id="d_cas", ticker="PTC"))
            s.add(ActivePosition(position_id="p_cas", deal_id="d_cas", ticker="PTC"))
            s.add(ExecutionEvent(position_id="p_cas", deal_id="d_cas", ticker="PTC", event_type="NOTE"))
            s.add(BacktestLedger(run_id="r_cas", deal_id="d_cas", ticker="PTC"))

        conn = get_raw_connection(db_file)
        try:
            conn.execute("DELETE FROM deals WHERE deal_id = 'd_cas'")
            conn.commit()
            for tbl in ("sec_forensics", "active_positions", "execution_events", "backtest_ledger"):
                assert conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0] == 0
        finally:
            conn.close()

        with pytest.raises(ValueError):
            cache_set("bad_nan", "test", {"x": float("nan")}, db_path=db_file)

        cache_set("exp_k", "test", {"v": 1}, ttl_seconds=60, db_path=db_file)
        now = datetime.now(timezone.utc)
        with session_scope(db_file) as s:
            row = s.get(CollectorCache, "exp_k")
            assert row is not None
            row.expires_at = (now + timedelta(seconds=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        assert cache_get("exp_k", db_path=db_file) == {"v": 1}
        with session_scope(db_file) as s:
            row = s.get(CollectorCache, "exp_k")
            assert row is not None
            row.expires_at = (now - timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        assert cache_get("exp_k", db_path=db_file) is None
        assert cache_get("exp_k", allow_expired=True, db_path=db_file) == {"v": 1}

        eng1 = get_engine(db_file)
        db_file.unlink()
        eng2 = get_engine(db_file)
        assert eng2 is not eng1
    finally:
        dispose_engines()


# ===========================================================================
# 3. engine/gates.py — allow_inf_nan=False, Rating Case, Untested Branches
# ===========================================================================


@pytest.mark.parametrize("bad_val", [float("inf"), float("-inf"), float("nan")])
def test_t5_gates_models_reject_inf_and_nan(bad_val: float) -> None:
    with pytest.raises(ValidationError):
        Gate0MarketInput(
            unaffected_mcap_usd=bad_val,
            addv_20d_usd=50e6,
            p_unaffected=100.0,
            p_live=110.0,
            depth_within_50bps_usd=50_000.0,
        )
    with pytest.raises(ValidationError):
        MacroContextInput(vix=18.0, hy_oas_pct=0.03, hy_oas_5d_chg_bps=bad_val, r_f_pct=0.04)
    with pytest.raises(ValidationError):
        OptionTranche(shares=bad_val, strike_price=10.0)
    with pytest.raises(ValidationError):
        Gate3SolvencyInput(buyer_unrestricted_cash_usd=bad_val)
    with pytest.raises(ValidationError):
        Gate4AntitrustInput(horizontal_us_share=bad_val)
    with pytest.raises(ValidationError):
        DealValuationInput(p_raw_per_share=bad_val)
    with pytest.raises(ValidationError):
        SecForensicsInput(ticker="PTC", n_basic=bad_val)
    with pytest.raises(ValidationError):
        OpenPositionSummary(position_id="p1", ticker="PTC", allocated_usd=bad_val)
    with pytest.raises(ValidationError):
        MacroBaselineSpec(vix=bad_val, hy_oas_pct=0.03, dtb3_pct=0.04)
    with pytest.raises(ValidationError):
        HistoricalOutcomeSpec(exit_5d_8d_price=bad_val)


def test_t5_gates_track2b_rating_case_normalization() -> None:
    for sp_r, moodys_r in (("a-", None), ("aa+", None), (None, "aa3"), (None, "A3")):
        req = _base_eval_req(
            deal_id=f"t5_rating_{sp_r}_{moodys_r}",
            ticker="INSM",
            market=Gate0MarketInput(
                unaffected_mcap_usd=10e9,
                addv_20d_usd=100e6,
                p_unaffected=70.0,
                p_live=78.0,
                bid_ask_spread_pct=0.002,
                depth_within_50bps_usd=100_000.0,
            ),
            wire=Gate1WireInput(
                source_outlet="The Wall Street Journal",
                headline="Merck evaluating INSM bolt-on at $90-$110/sh, potentially weeks away",
            ),
            track_input=Gate2TrackInput(
                buyer_type="STRATEGIC",
                single_buyer=True,
                buyer_sp_rating=sp_r,
                buyer_moodys_rating=moodys_r,
            ),
            antitrust=Gate4AntitrustInput(duration_tier=DurationTier.A, buyer_vote_required=0),
            valuation=DealValuationInput(quote_basis=QuoteBasis.RANGE_PER_SHARE, v_low=90.0, v_high=110.0),
        )
        res = evaluate_deal(req)
        assert res.gate_status == GateStatus.PASS
        assert res.track == DealTrack.TRACK_2B
        assert res.source_outlet == "WSJ"


def test_t5_gates_untested_gate0_gate2b_gate5a_and_gate5c_branches() -> None:
    day_ts = datetime(2026, 12, 4, 15, 0, 0)
    base_mkt = _base_eval_req().market

    inv_mkt = base_mkt.model_copy(update={"bid_price": 170.05, "ask_price": 170.00})
    assert evaluate_gate0(inv_mkt, day_ts)[0].code == "G0_INVALID_QUOTE"

    no_quote_mkt = base_mkt.model_copy(update={"bid_ask_spread_pct": None})
    assert evaluate_gate0(no_quote_mkt, day_ts)[0].code == "G0_INVALID_QUOTE"

    lse_mkt = base_mkt.model_copy(update={"exchange": "LSE"})
    assert evaluate_gate0(lse_mkt, day_ts)[0].code == "G0_EXCHANGE_REJECTED"

    assert evaluate_gate1(Gate1WireInput(source_outlet="Financial Times", headline="Talks at $50/sh"))[2] == "FT"
    assert evaluate_gate1(Gate1WireInput(source_outlet="SIX Ad-Hoc", headline="Talks at $50/sh"))[2] == "SIX_AD_HOC"
    assert evaluate_gate1(Gate1WireInput(source_outlet="Plaintiff's PR", headline="Suit"))[2] == "PLAINTIFF_PR"

    req_synd = _base_eval_req(
        wire=Gate1WireInput(source_outlet="WSJ", headline="Target evaluating offer"),
        track_input=Gate2TrackInput(
            buyer_type="STRATEGIC",
            single_buyer=True,
            buyer_sp_rating="AA",
            has_uncommitted_or_complex_lbo_debt=False,
            has_lbo_or_preferred_syndication=True,
        ),
    )
    assert evaluate_deal(req_synd).rejection_code == "G2B_LBO_OR_PREF_SYNDICATION"

    mkt_10 = Gate0MarketInput(
        unaffected_mcap_usd=1_000.0,
        addv_20d_usd=50e6,
        p_unaffected=10.0,
        p_live=10.8,
        bid_ask_spread_pct=0.002,
        depth_within_50bps_usd=50_000.0,
    )
    f_eqv_tu, st_eqv_tu = evaluate_gate5a_forensics(
        SecForensicsInput(ticker="PTC", n_basic=100.0),
        DealValuationInput(quote_basis=QuoteBasis.EQV_USD, headline_amount_usd=900.0),
        mkt_10,
        Gate2TrackInput(),
    )
    assert st_eqv_tu.code == "G5A_TAKE_UNDER" and f_eqv_tu.misread_flag == MisreadFlag.TAKE_UNDER

    f_ev_tu, st_ev_tu = evaluate_gate5a_forensics(
        SecForensicsInput(ticker="PTC", n_basic=100.0, d_par=500.0),
        DealValuationInput(quote_basis=QuoteBasis.EV_USD, headline_amount_usd=1_400.0),
        mkt_10,
        Gate2TrackInput(),
    )
    assert st_ev_tu.code == "G5A_TAKE_UNDER" and f_ev_tu.misread_flag == MisreadFlag.TAKE_UNDER

    f_netcash, _ = evaluate_gate5a_forensics(
        SecForensicsInput(ticker="PTC", n_basic=100.0, d_par=100.0, c_unrestricted_corp=600.0),
        DealValuationInput(quote_basis=QuoteBasis.AMBIGUOUS_USD, headline_amount_usd=1_500.0),
        mkt_10,
        Gate2TrackInput(),
    )
    assert f_netcash.selected_anchor_basis == "EQV"

    f_amb_misread, _ = evaluate_gate5a_forensics(
        SecForensicsInput(ticker="PTC", n_basic=100.0, d_par=200.0),
        DealValuationInput(quote_basis=QuoteBasis.AMBIGUOUS_USD, headline_amount_usd=1_220.0),
        mkt_10,
        Gate2TrackInput(),
    )
    assert f_amb_misread.selected_anchor_basis == "EV"
    assert f_amb_misread.misread_flag == MisreadFlag.ACCOUNTING_MISREAD_OPPORTUNITY

    f_reqv, _ = evaluate_gate5a_forensics(
        SecForensicsInput(ticker="PTC", n_basic=100.0, d_par=100.0),
        DealValuationInput(quote_basis=QuoteBasis.RANGE_EQV_USD, v_low=1_200.0, v_high=1_400.0),
        mkt_10,
        Gate2TrackInput(),
    )
    assert f_reqv.selected_anchor_basis == "V25_EQV"

    _, st_rev_tu = evaluate_gate5a_forensics(
        SecForensicsInput(ticker="PTC", n_basic=100.0, d_par=1_500.0),
        DealValuationInput(quote_basis=QuoteBasis.RANGE_EV_USD, v_low=1_200.0, v_high=1_400.0),
        mkt_10,
        Gate2TrackInput(),
    )
    assert st_rev_tu.code == "G5A_EV_BELOW_ND_STRICT"

    _, st_rev_tu2 = evaluate_gate5a_forensics(
        SecForensicsInput(ticker="PTC", n_basic=100.0, d_par=500.0),
        DealValuationInput(quote_basis=QuoteBasis.RANGE_EV_USD, v_low=1_200.0, v_high=1_400.0),
        mkt_10,
        Gate2TrackInput(),
    )
    assert st_rev_tu2.code == "G5A_TAKE_UNDER"

    req_nw = _base_eval_req(clean_nw_usd=2_000_000.0)
    res_nw = evaluate_deal(req_nw)
    assert res_nw.c_max_usd == pytest.approx(100_000.0)

    assert res_nw.l1_final is not None
    req_imm = _base_eval_req(
        market=_base_eval_req().market.model_copy(update={"p_live": res_nw.l1_final + 1.0, "p_session_low": res_nw.l1_final - 1.0}),
        require_immediate_fill=True,
    )
    assert evaluate_deal(req_imm).rejection_code == "G5C_LIVE_PRICE_ABOVE_L1"


# ===========================================================================
# 4. engine/sizing_and_exits.py — Rounding, Calendar/DST, Velocity, Exits
# ===========================================================================


def test_t5_sizing_type4_leverage_haircut_tiny_cmax_and_negative_clamped_pstar() -> None:
    for basis in (TypeIVQuoteBasis.EV, TypeIVQuoteBasis.EQV, TypeIVQuoteBasis.PER_SHARE):
        r = compute_p_adj(
            QuoteType.TYPE_IV,
            v_low=100e6 if basis != TypeIVQuoteBasis.PER_SHARE else 1.0,
            v_high=120e6 if basis != TypeIVQuoteBasis.PER_SHARE else 1.2,
            nd_strict_usd=103e6 if basis == TypeIVQuoteBasis.EV else 100e9,
            n_dil=100e6,
            type_iv_basis=basis,
        )
        assert r.is_valid is False
        assert r.rejection_code == "LEVERAGE_HAIRCUT_EXCEEDS_100PCT"

    lad_clamp = compute_closed_form_ladders(
        "PTC", TrackType.TRACK_2A, p_pin=100.0, p_break=98.0, r_f=0.04, clean_nw_usd=2_000_000.0
    )
    assert lad_clamp.is_valid is True
    assert lad_clamp.c_max_usd == pytest.approx(100_000.0)
    assert lad_clamp.clamped_by_pin_cap is True
    assert lad_clamp.p_star_l1 is not None and lad_clamp.p_star_l1 < 0.0

    lad_tiny = compute_closed_form_ladders(
        "PTC", TrackType.TRACK_2A, p_pin=100.0, p_break=80.0, r_f=0.04, c_max_usd=10.0
    )
    assert lad_tiny.total_shares == 0
    assert lad_tiny.total_estimated_notional_usd == 0.0

    with pytest.raises(ValueError):
        compute_closed_form_ladders("PTC", TrackType.TRACK_2A, p_pin=10.0, p_break=-5.0, r_f=0.04)
    with pytest.raises(ValueError):
        compute_closed_form_ladders("PTC", TrackType.TRACK_2A, p_pin=0.0, p_break=5.0, r_f=0.04)


def test_t5_nyse_calendar_dst_year_boundary_velocity_and_post8k_edges() -> None:
    h2027 = nyse_holidays_for_year(2027)
    h2028 = nyse_holidays_for_year(2028)
    assert date(2027, 7, 5) in h2027
    assert date(2027, 12, 24) in h2027
    assert date(2027, 12, 31) not in h2027
    assert date(2028, 1, 1) not in h2028

    ny_t1 = add_trading_days(datetime(2026, 12, 31, 15, 0, tzinfo=timezone.utc), 1)
    assert ny_t1.astimezone(ZoneInfo("America/New_York")).date() == date(2027, 1, 4)

    sf_t5 = add_trading_days(datetime(2026, 3, 6, 15, 0, tzinfo=timezone.utc), 5)
    assert sf_t5 == datetime(2026, 3, 13, 14, 0, tzinfo=timezone.utc)

    fb_t2 = add_trading_days(datetime(2026, 10, 30, 14, 0, tzinfo=timezone.utc), 2)
    assert fb_t2 == datetime(2026, 11, 3, 15, 0, tzinfo=timezone.utc)

    with pytest.raises(ValueError):
        add_trading_days(datetime(2026, 12, 4, 15, 0, tzinfo=timezone.utc), -1)

    est_tz = ZoneInfo("America/New_York")
    t1_est = datetime(2026, 12, 4, 10, 0, 0, tzinfo=est_tz)
    t2_utc = datetime(2026, 12, 4, 15, 1, 59, tzinfo=timezone.utc)
    vb = evaluate_velocity_breaker(t1_est, t2_utc)
    assert vb.triggered is True and vb.elapsed_seconds == pytest.approx(119.0)

    c2a = init_position_clock(TrackType.TRACK_2A, datetime(2026, 12, 4, 15, 0, tzinfo=timezone.utc))
    with pytest.raises(ValueError):
        extend_clock_for_exclusivity(c2a, exclusivity_pr_confirmed=False)
    c2a_eval = evaluate_clock_status(c2a, datetime(2026, 12, 8, 15, 0, tzinfo=timezone.utc))
    c2a_ext = extend_clock_for_exclusivity(c2a_eval, exclusivity_pr_confirmed=True)
    assert c2a_ext.remaining_seconds is not None and c2a_ext.is_expired is False

    xmas_tkt = build_post_8k_exit_ticket("PTC", datetime(2026, 12, 24, 15, 0, tzinfo=timezone.utc), 100.0, 0, 0.02)
    assert "2026-12-28 15:50 ET" in xmas_tkt.mandatory_walkdown_et_label
    assert xmas_tkt.half_1_shares == 0 and xmas_tkt.half_2_shares == 0

    with pytest.raises(ValueError):
        build_post_8k_exit_ticket("PTC", datetime(2026, 12, 4, 15, 0, tzinfo=timezone.utc), 0.0, 100, 0.02)
    with pytest.raises(ValueError):
        build_post_8k_exit_ticket("PTC", datetime(2026, 12, 4, 15, 0, tzinfo=timezone.utc), 100.0, -1, 0.02)
    with pytest.raises(ValueError):
        build_post_8k_exit_ticket("PTC", datetime(2026, 12, 4, 15, 0, tzinfo=timezone.utc), 100.0, 100, 1.0)
    with pytest.raises(ValueError):
        build_post_8k_exit_ticket("PTC", datetime(2026, 12, 4, 15, 0, tzinfo=timezone.utc), 100.0, 100, 0.02, avg_entry_price=0.0)


# ===========================================================================
# 5. engine/ledger_backtest.py — Zero/All-Loss Math, TAKE_UNDER, Live Persist
# ===========================================================================


def test_t5_ledger_backtest_edge_cases_and_take_under_fill_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = get_rules()
    s0 = _compute_summary(run_id="r0", universe_name="U", rows=(), sgov_yield=0.04, period_td=63, persisted=False, cfg=cfg)
    assert (s0.oos_hit_rate_traded, s0.break_even_hit_rate, s0.break_even_hit_rate_sgov) == (0.0, 0.0, 0.0)

    loss_row = ScorecardRow(
        deal_id="d_loss",
        ticker="PTC",
        control_group="TEST",
        source_outlet="WSJ",
        source_tier="TIER_1",
        gate_status=GateStatus.PASS,
        outcome_status=OutcomeStatus.ACTIONABLE,
        c_max_usd=190_000.0,
        fill_status="FILLED",
        filled_shares=100,
        avg_entry_price=50.0,
        exit_price=40.0,
        p_pin=55.0,
        p_break=40.0,
        realized_pnl_usd=-1_000.0,
        sgov_benchmark_usd=50.0,
    )
    s_loss = _compute_summary(run_id="rl", universe_name="U", rows=(loss_row,), sgov_yield=0.04, period_td=63, persisted=False, cfg=cfg)
    assert s_loss.oos_hit_rate_traded == 0.0
    assert s_loss.break_even_hit_rate == pytest.approx(2.0 / 3.0, abs=1e-6)

    db_file = tmp_path / "t5_bt.db"
    monkeypatch.setenv("ARB_CANNON_DB_PATH", str(db_file))
    dispose_engines()
    try:
        sc1 = seed_control_universe(db_path=db_file)
        ptc_deal_id = sc1.get_row("PTC").deal_id
        with session_scope(db_file) as s:
            s.add(ActivePosition(position_id="pos_keep_t5", deal_id=ptc_deal_id, ticker="PTC"))

        seed_control_universe(db_path=db_file)
        with session_scope(db_file) as s:
            assert s.get(ActivePosition, "pos_keep_t5") is not None

        tu_req = _base_eval_req(
            deal_id="live_take_under_01",
            market=Gate0MarketInput(
                unaffected_mcap_usd=10e9,
                addv_20d_usd=100e6,
                p_unaffected=100.0,
                p_live=90.0,
                bid_ask_spread_pct=0.002,
                depth_within_50bps_usd=50_000.0,
            ),
            valuation=DealValuationInput(quote_basis=QuoteBasis.EQV_USD, headline_amount_usd=8e9),
            forensics=SecForensicsInput(ticker="PTC", n_basic=100_000_000.0),
        )
        tu_res = evaluate_deal(tu_req)
        assert tu_res.outcome_status == OutcomeStatus.TAKE_UNDER
        bl = record_live_evaluation_to_ledger(tu_res, db_path=db_file)
        assert bl.fill_status == "TAKE_UNDER"

        no_f_res = evaluate_deal(_base_eval_req(deal_id="live_take_under_01"))
        bl2 = record_live_evaluation_to_ledger(no_f_res, db_path=db_file)
        assert bl2.deal_id == "live_take_under_01"

        record_live_evaluation_to_ledger(tu_res, db_path=db_file)
        sc_merged = run_control_universe_backtest(
            db_path=db_file, run_id="t5_merged_persist", persist=True, include_live_deals=True
        )
        assert sc_merged.summary.total_deals == 18
        live_row = [r for r in sc_merged.rows if r.deal_id == "live_take_under_01"][0]
        assert live_row.fill_status == "TAKE_UNDER"
        with session_scope(db_file) as s:
            persisted_cnt = (
                s.query(BacktestLedger)
                .filter(BacktestLedger.run_id == "t5_merged_persist")
                .count()
            )
            assert persisted_cnt == 18

        assert backtest_main(["--json"]) == 0
        with pytest.raises(KeyError):
            sc_merged.get_row("ZZZZ")
    finally:
        dispose_engines()


# ===========================================================================
# 6. collectors/wire_ingest.py, sec_forensics.py, macro_market.py, web/app.py
# ===========================================================================


def test_t5_wire_ingest_cfius_duopoly_antitrust_hints_and_gate4_wiring(_isolated_t5: Path) -> None:
    app = create_app(db_path=_isolated_t5, offline_only=True)
    with TestClient(app) as tc:
        for kw, expected_code in (
            ("CFIUS national security review", "G4_CFIUS_RISK"),
            ("duopoly market structure", "G4_ANTITRUST_1_VS_2"),
            ("#1 vs. #2 horizontal merger", "G4_ANTITRUST_1_VS_2"),
            ("horizontal overlap concern", "G4_ANTITRUST_1_VS_2"),
        ):
            r = tc.post(
                "/api/scoops/evaluate",
                json={
                    "ticker": "PTC",
                    "source_outlet": "WSJ",
                    "headline": f"WSJ: Buyer in advanced talks for $PTC faces {kw} at $205/sh",
                    "eval_timestamp_utc": "2026-10-05T15:00:00Z",
                    "p_live_override": 172.80,
                    "p_unaffected_override": 144.00,
                    "p_session_low_override": 171.50,
                    "bid_ask_spread_pct_override": 0.0025,
                    "depth_within_50bps_usd_override": 120_000.0,
                    "persist": False,
                },
            )
            assert r.status_code == 200
            data = r.json()
            assert data["gate_status"] == GateStatus.REJECTED.value
            assert data["rejection_code"] == expected_code


def test_t5_wire_ingest_whitespace_json_headline_and_schemeless_url(_isolated_t5: Path) -> None:
    with pytest.raises(ValidationError):
        ScoopPasteRequest(headline="   \t\n  ")
    with pytest.raises(ValidationError):
        ScoopJsonRequest.model_validate({"headline": "   ", "ticker": "PTC"})

    app = create_app(db_path=_isolated_t5, offline_only=True)
    with TestClient(app) as tc:
        r_bad = tc.post(
            "/api/scoops/evaluate",
            json={"ticker": "PTC", "raw_text": '{"headline": "   ", "ticker": "PTC"}', "persist": False},
        )
        assert r_bad.status_code == 422

    wire = WireIngestCollector(db_path=_isolated_t5, offline_only=True)
    for url, expected_outlet in (
        ("www.ft.com/content/12345", "FT"),
        ("www.six-group.com/ad-hoc/999", "SIX_AD_HOC"),
    ):
        scoop = wire.parse_scoop({"headline": "Advanced talks to acquire $PTC for $205/sh", "url": url})
        assert scoop.source_outlet == expected_outlet
        assert scoop.source_tier == "TIER_1"


def test_t5_nested_goog_googl_smuggling_rejected_422_without_google_false_positive(_isolated_t5: Path) -> None:
    with pytest.raises((ValidationError, ComplianceBlockError)):
        Gate0MarketInput(
            domicile="GOOG",
            unaffected_mcap_usd=2e9,
            addv_20d_usd=5e7,
            p_unaffected=100.0,
            p_live=110.0,
            depth_within_50bps_usd=50_000.0,
        )
    with pytest.raises((ValidationError, ComplianceBlockError)):
        Gate2TrackInput(buyer_sp_rating="GOOG")
    with pytest.raises((ValidationError, ComplianceBlockError)):
        SecForensicsInput(ticker="PTC", n_basic=1e8, raw_payload={"nested": ["NASDAQ:GOOGL"]})

    app = create_app(db_path=_isolated_t5, offline_only=True)
    base = {
        "ticker": "PTC",
        "source_outlet": "WSJ",
        "headline": "WSJ: Autodesk in advanced talks to acquire PTC at $205/sh",
        "eval_timestamp_utc": "2026-10-05T15:00:00Z",
        "persist": False,
    }
    tamper_cases = [
        {"track_input": {"buyer_sp_rating": "GOOG"}},
        {"track_input": {"buyer_moodys_rating": "GOOGL"}},
        {"forensics": {"ticker": "PTC", "n_basic": 1e8, "raw_payload": {"comp": "NASDAQ:GOOG"}}},
        {
            "market": {
                "domicile": "GOOG",
                "unaffected_mcap_usd": 2e9,
                "addv_20d_usd": 5e7,
                "p_unaffected": 100.0,
                "p_live": 110.0,
                "depth_within_50bps_usd": 50_000.0,
            }
        },
        {"active_positions": [{"position_id": "pos_GOOG_1", "ticker": "BMBL", "allocated_usd": 1000.0}]},
    ]
    with TestClient(app) as tc:
        for patch in tamper_cases:
            r = tc.post("/api/scoops/evaluate", json={**base, **patch})
            assert r.status_code == 422, f"Expected 422 for nested GOOG smuggling: {patch}"

        r_ok = tc.post(
            "/api/scoops/evaluate",
            json={
                **base,
                "forensics": {"ticker": "PTC", "n_basic": 1e8, "raw_payload": {"cloud": "Google Cloud"}},
                "p_live_override": 172.80,
                "p_unaffected_override": 144.00,
                "p_session_low_override": 171.50,
                "bid_ask_spread_pct_override": 0.0025,
                "depth_within_50bps_usd_override": 120_000.0,
            },
        )
        assert r_ok.status_code == 200

    with pytest.raises((ValidationError, ComplianceBlockError)):
        ScoopPasteRequest(headline="PTC buyout", buyer_sp_rating="GOOG")


def test_t5_sec_forensics_efts_xbrl_dynamic_tags_corrupt_cache_and_compact_8k(_isolated_t5: Path) -> None:
    assert _parse_8k_items([1.01, None, "9.01"]) == ("1.01", "9.01")
    assert _parse_8k_items(1.01) == ("1.01",)

    inf_facts = {
        "us-gaap": {
            "LongTermDebt": {
                "units": {"USD": [{"form": "10-Q", "end": "2026-09-30", "filed": "2026-09-30", "val": "Infinity"}]}
            }
        }
    }
    assert _extract_latest_xbrl_fact(inf_facts, ("us-gaap",), ("LongTermDebt",), ("USD",)) is None

    with session_scope(_isolated_t5) as s:
        s.add(CollectorCache(cache_key="sec:companyfacts:0000857005", source="TEST", payload_json="{corrupt"))
    cache_set("sec:companyfacts:0001830043", "TEST", ["bad_list"], ttl_seconds=3600, db_path=_isolated_t5)

    class _StubSecTransport:
        def get(self, url: str, *, headers: Any = None, params: Any = None, timeout: float = 15.0) -> HttpResponse:
            if "company_tickers.json" in url:
                return HttpResponse(status_code=200, text=json.dumps({"0": {"ticker": "FOOBAR", "cik_str": None}}), url=url)
            if "search-index" in url:
                return HttpResponse(status_code=200, text=json.dumps({"hits": None}), url=url)
            if "submissions/CIK0000857005.json" in url:
                return HttpResponse(
                    status_code=200,
                    text=json.dumps(
                        {
                            "filings": {
                                "recent": {
                                    "form": ["8-K"],
                                    "filingDate": ["2026-12-01"],
                                    "acceptanceDateTime": ["20261201160500"],
                                    "items": [[1.01, "9.01"]],
                                    "accessionNumber": [None],
                                    "primaryDocument": ["da.htm"],
                                }
                            }
                        }
                    ),
                    url=url,
                )
            return HttpResponse(status_code=404, text="Not Found", url=url)

    cli = SecEdgarClient(transport=_StubSecTransport(), db_path=_isolated_t5)
    with pytest.raises(Exception):
        cli.resolve_cik("FOOBAR")

    refs, _ = cli.search_efts_filings("PTC", force_refresh=True)
    assert refs == []

    st = cli.poll_8k_item_1_01("PTC", as_of_utc=datetime(2026, 12, 2, tzinfo=timezone.utc), force_refresh=True)
    assert st.has_item_1_01 is True
    assert st.latest_8k_acceptance_utc == "2026-12-01T16:05:00Z"

    # Verify /api/positions/{id}/poll-8k parses compact 14-digit acceptanceDateTime cleanly (HTTP 200, not 422)
    app = create_app(db_path=_isolated_t5, sec_client=cli, offline_only=True)
    with TestClient(app) as tc:
        r_open = tc.post(
            "/api/positions/open",
            json={
                "position_id": "pos_8k_compact",
                "ticker": "PTC",
                "gics_sector": "Information Technology",
                "acquirer_name": "Autodesk",
                "l1_price": 170.0,
            },
        )
        assert r_open.status_code == 200
        r_poll = tc.post(
            "/api/positions/pos_8k_compact/poll-8k",
            json={"force_refresh": False, "p_8k_override": 200.0},
        )
        assert r_poll.status_code == 200
        assert r_poll.json()["exit_ticket"]["da_8k_detected_at_utc"] == "2026-12-01T16:05:00Z"

    bmbl_snap = SecEdgarClient(db_path=_isolated_t5, offline_only=True).fetch_sec_forensics(
        "BMBL", allow_curated_fallback=True
    )
    assert bmbl_snap.n_basic == pytest.approx(170_068_000.0)


def test_t5_macro_fred_empty_cache_div_yield_and_wire_null_blocked_count(_isolated_t5: Path) -> None:
    cache_set(
        "macro:fred:BAMLH0A0HYM2",
        "TEST",
        {"series_id": "BAMLH0A0HYM2", "observations": []},
        ttl_seconds=3600,
        db_path=_isolated_t5,
    )
    mc = MacroMarketCollector(db_path=_isolated_t5, offline_only=True)
    with pytest.raises(Exception):
        mc.fetch_fred_series("BAMLH0A0HYM2")

    assert _normalize_dividend_yield({"dividendRate": 200.0}, 100.0) == 0.0
    assert _normalize_dividend_yield({"trailingAnnualDividendYield": 3.5}, 100.0) == pytest.approx(0.035)
    obs = _parse_fred_csv("BAMLH0A0HYM2", "\ufeffDATE,BAMLH0A0HYM2\n2026-12-02,3.5\n2026-12-01,3.2\n")
    assert [o.value for o in obs] == [3.2, 3.5]

    cache_set(
        "wire:rss:prnewswire",
        "RSS_PRNEWSWIRE",
        {
            "items": [
                {
                    "item_id": "bad_link_item",
                    "feed_name": "prnewswire",
                    "title": "Clean headline",
                    "source_outlet": "PRNEWSWIRE",
                    "link": "https://example.com/quote/GOOG",
                    "published_at_utc": "2026-12-04T15:00:00Z",
                    "summary": "",
                    "detected_ticker": None,
                    "is_ma_relevant": True,
                }
            ],
            "blocked_count": None,
        },
        ttl_seconds=3600,
        db_path=_isolated_t5,
    )
    wire = WireIngestCollector(db_path=_isolated_t5, offline_only=True)
    res = wire.poll_rss_feeds(feeds={"prnewswire": "https://www.prnewswire.com/feed.rss"})
    assert res.feed_statuses[0].filtered_blocked_count == 1
    assert res.feed_statuses[0].item_count == 0


def test_t5_concurrent_open_position_enforces_cap_and_no_500(_isolated_t5: Path) -> None:
    app = create_app(db_path=_isolated_t5, offline_only=True)
    payloads = [
        {"ticker": "PTC", "gics_sector": "Information Technology", "acquirer_name": "BuyerA", "l1_price": 100.0},
        {"ticker": "BMBL", "gics_sector": "Communication Services", "acquirer_name": "BuyerB", "l1_price": 10.0},
        {"ticker": "SGRY", "gics_sector": "Health Care", "acquirer_name": "BuyerC", "l1_price": 20.0},
        {"ticker": "ASH", "gics_sector": "Materials", "acquirer_name": "BuyerD", "l1_price": 70.0},
    ]
    with TestClient(app) as tc:
        with ThreadPoolExecutor(max_workers=4) as ex:
            codes = list(ex.map(lambda p: tc.post("/api/positions/open", json=p).status_code, payloads))
        assert codes.count(200) == 2
        assert codes.count(409) == 2
        positions_data = tc.get("/api/positions").json()
        assert positions_data["sleeve_summary"]["open_count"] == 2

        # Concurrent L1/L2 rapid fills (<120s) on first open position atomically trigger velocity breaker
        pos_id = positions_data["positions"][0]["position_id"]
        fill_payloads = [
            {"tranche": "L1", "price": 95.0, "shares": 500, "filled_at_utc": "2026-12-04T15:00:00Z"},
            {"tranche": "L2", "price": 93.0, "shares": 300, "filled_at_utc": "2026-12-04T15:01:00Z"},
        ]
        with ThreadPoolExecutor(max_workers=2) as ex:
            fill_codes = list(ex.map(lambda fp: tc.post(f"/api/positions/{pos_id}/fill", json=fp).status_code, fill_payloads))
        assert fill_codes == [200, 200]
        r_l3 = tc.post(
            f"/api/positions/{pos_id}/fill",
            json={"tranche": "L3", "price": 91.0, "shares": 200, "filled_at_utc": "2026-12-04T15:02:00Z"},
        )
        assert r_l3.status_code == 409

        # Duplicate position_id race must return 200 + 409, never 500
        r1 = tc.post(
            "/api/positions/open",
            json={"position_id": "pos_dup_race", "ticker": "WEN", "gics_sector": "Consumer Discretionary", "acquirer_name": "BuyerE"},
        )
        r_dup = tc.post(
            "/api/positions/open",
            json={"position_id": "pos_dup_race", "ticker": "WEN", "gics_sector": "Consumer Discretionary", "acquirer_name": "BuyerE"},
        )
        assert r1.status_code == 409  # already 2 open positions
        assert r_dup.status_code == 409

    # Test duplicate position_id race on a fresh 0-open-position DB
    db2 = _isolated_t5.parent / "dup_race.db"
    init_db(db2)
    app2 = create_app(db_path=db2, offline_only=True)
    dup_payload = {"position_id": "pos_dup_race", "ticker": "WEN", "gics_sector": "Consumer Discretionary", "acquirer_name": "BuyerE"}
    with TestClient(app2) as tc2:
        with ThreadPoolExecutor(max_workers=2) as ex:
            dup_codes = list(ex.map(lambda _: tc2.post("/api/positions/open", json=dup_payload).status_code, range(2)))
        assert sorted(dup_codes) == [200, 409]


# ===========================================================================
# 7. M5 Iteration 2 White-Box Regression Guards (W1-W4)
# ===========================================================================


def test_t5_w1_backtest_include_live_deals_handles_db_default_evaluated_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_file = tmp_path / "t5_w1_eval_default.db"
    monkeypatch.setenv("ARB_CANNON_DB_PATH", str(db_file))
    dispose_engines()
    try:
        seed_control_universe(db_path=db_file)
        conn = get_raw_connection(db_file)
        try:
            # Uses DB schema defaults: gate_status='EVALUATED', outcome_status='EVALUATED', track=NULL
            conn.execute("INSERT INTO deals (deal_id, ticker) VALUES ('live_eval_default_01', 'PTC')")
            conn.commit()
        finally:
            conn.close()

        # Un-evaluated DB-default stub row must be skipped cleanly without ValueError
        sc_stub = run_control_universe_backtest(
            db_path=db_file, run_id="t5_w1_stub_only", persist=False, include_live_deals=True
        )
        assert sc_stub.summary.total_deals == 17
        assert [r for r in sc_stub.rows if r.deal_id == "live_eval_default_01"] == []

        # Partial evaluated row (gate_status='PASS', outcome_status omitted='EVALUATED', bogus track/misread_type)
        with session_scope(db_file) as s:
            s.add(
                Deal(
                    deal_id="live_partial_pass_01",
                    ticker="PTC",
                    gate_status="PASS",
                    track="BOGUS",
                    misread_type="BOGUS",
                )
            )

        sc_no_persist = run_control_universe_backtest(
            db_path=db_file, run_id="t5_w1_nopersist", persist=False, include_live_deals=True
        )
        assert sc_no_persist.summary.total_deals == 18
        partial_rows = [r for r in sc_no_persist.rows if r.deal_id == "live_partial_pass_01"]
        assert len(partial_rows) == 1
        assert partial_rows[0].gate_status == GateStatus.PASS
        assert partial_rows[0].outcome_status == OutcomeStatus.ACTIONABLE
        assert partial_rows[0].track is None
        assert partial_rows[0].misread_type == MisreadType.NONE
        assert partial_rows[0].fill_status == "UNFILLED_ABOVE_L1"

        sc_persist = run_control_universe_backtest(
            db_path=db_file, run_id="t5_w1_persist", persist=True, include_live_deals=True
        )
        assert sc_persist.summary.total_deals == 18
        partial_persisted = [r for r in sc_persist.rows if r.deal_id == "live_partial_pass_01"]
        assert len(partial_persisted) == 1
        assert partial_persisted[0].gate_status == GateStatus.PASS
        assert partial_persisted[0].outcome_status == OutcomeStatus.ACTIONABLE
        assert partial_persisted[0].track is None
        assert partial_persisted[0].misread_type == MisreadType.NONE
        assert partial_persisted[0].fill_status == "UNFILLED_ABOVE_L1"
        with session_scope(db_file) as s:
            assert (
                s.query(BacktestLedger)
                .filter(BacktestLedger.run_id == "t5_w1_persist")
                .count()
                == 18
            )

        # Legacy unknown gate_status / outcome_status values safely fall back to REJECTED
        with session_scope(db_file) as s:
            s.add(
                Deal(
                    deal_id="live_legacy_fail_01",
                    ticker="PTC",
                    gate_status="LEGACY_FAIL",
                    outcome_status="LEGACY_FAIL",
                )
            )

        sc_legacy = run_control_universe_backtest(
            db_path=db_file, run_id="t5_w1_legacy", persist=False, include_live_deals=True
        )
        assert sc_legacy.summary.total_deals == 19
        legacy_rows = [r for r in sc_legacy.rows if r.deal_id == "live_legacy_fail_01"]
        assert len(legacy_rows) == 1
        assert legacy_rows[0].gate_status == GateStatus.REJECTED
        assert legacy_rows[0].outcome_status == OutcomeStatus.REJECTED
        assert legacy_rows[0].fill_status == "REJECTED"
    finally:
        dispose_engines()


def test_t5_w2_gate5a_take_under_caught_for_per_share_and_ranges_on_etf_drawdown() -> None:
    mkt_drawdown = Gate0MarketInput(
        unaffected_mcap_usd=1_000_000_000.0,
        addv_20d_usd=50_000_000.0,
        p_unaffected=10.0,
        p_reference_close=10.0,
        p_live=7.0,
        p_session_low=6.9,
        bid_ask_spread_pct=0.002,
        depth_within_50bps_usd=50_000.0,
        sector_etf_now=0.5,
        sector_etf_unaffected=1.0,
    )
    forensics = SecForensicsInput(ticker="PTC", n_basic=100_000_000.0)

    take_under_valuations = (
        ("per_share", DealValuationInput(quote_basis=QuoteBasis.PER_SHARE, p_raw_per_share=8.0)),
        ("range_per_share", DealValuationInput(quote_basis=QuoteBasis.RANGE_PER_SHARE, v_low=7.0, v_high=9.0)),
        (
            "range_eqv_usd",
            DealValuationInput(quote_basis=QuoteBasis.RANGE_EQV_USD, v_low=700_000_000.0, v_high=900_000_000.0),
        ),
    )

    for label, val in take_under_valuations:
        f_res, g5a_step = evaluate_gate5a_forensics(forensics, val, mkt_drawdown, Gate2TrackInput())
        assert f_res.misread_flag == MisreadFlag.TAKE_UNDER, label
        assert g5a_step.passed is False, label
        assert g5a_step.code == "G5A_TAKE_UNDER", label

        res = evaluate_deal(
            _base_eval_req(
                deal_id=f"t5_w2_{label}",
                market=mkt_drawdown,
                valuation=val,
                forensics=forensics,
            )
        )
        assert res.gate_status == GateStatus.REJECTED, label
        assert res.outcome_status == OutcomeStatus.TAKE_UNDER, label
        assert res.rejection_code == "G5A_TAKE_UNDER", label
        assert res.is_actionable is False, label

    # Flat sector ETF (1.0) on RANGE_EQV_USD take-under must report G5A_TAKE_UNDER / TAKE_UNDER (not G5B)
    mkt_flat = mkt_drawdown.model_copy(update={"sector_etf_now": 1.0})
    res_flat = evaluate_deal(
        _base_eval_req(
            deal_id="t5_w2_range_eqv_flat",
            market=mkt_flat,
            valuation=DealValuationInput(
                quote_basis=QuoteBasis.RANGE_EQV_USD, v_low=700_000_000.0, v_high=900_000_000.0
            ),
            forensics=forensics,
        )
    )
    assert res_flat.gate_status == GateStatus.REJECTED
    assert res_flat.outcome_status == OutcomeStatus.TAKE_UNDER
    assert res_flat.rejection_code == "G5A_TAKE_UNDER"

    # Chronological gate precedence: earlier Gate 3 (STOCK) or Gate 4 (1_vs_2) rejection
    # must stay OutcomeStatus.REJECTED even if forensics sees p_if_eqv < m0_per_dil_share
    per_share_tu = DealValuationInput(quote_basis=QuoteBasis.PER_SHARE, p_raw_per_share=8.0)
    res_g3 = evaluate_deal(
        _base_eval_req(
            deal_id="t5_w2_precedence_stock",
            market=mkt_drawdown,
            valuation=per_share_tu,
            forensics=forensics,
            solvency=Gate3SolvencyInput(
                consideration_type=ConsiderationType.STOCK,
                buyer_unrestricted_cash_usd=25_000_000_000.0,
                buyer_revolver_avail_usd=10_000_000_000.0,
            ),
        )
    )
    assert res_g3.gate_status == GateStatus.REJECTED
    assert res_g3.outcome_status == OutcomeStatus.REJECTED
    assert res_g3.rejection_code == "G3_NON_CASH_CONSIDERATION"

    res_g4 = evaluate_deal(
        _base_eval_req(
            deal_id="t5_w2_precedence_1vs2",
            market=mkt_drawdown,
            valuation=per_share_tu,
            forensics=forensics,
            antitrust=Gate4AntitrustInput(is_number_1_vs_number_2_horizontal_overlap=True),
        )
    )
    assert res_g4.gate_status == GateStatus.REJECTED
    assert res_g4.outcome_status == OutcomeStatus.REJECTED
    assert res_g4.rejection_code == "G4_ANTITRUST_1_VS_2"

    # Non-take-under above M0/N_dil ($12 > $10) must still pass on the same drawdown market
    res_ok = evaluate_deal(
        _base_eval_req(
            deal_id="t5_w2_above_m0",
            market=mkt_drawdown.model_copy(update={"p_live": 10.5}),
            valuation=DealValuationInput(quote_basis=QuoteBasis.PER_SHARE, p_raw_per_share=12.0),
            forensics=forensics,
        )
    )
    assert res_ok.gate_status == GateStatus.PASS
    assert res_ok.outcome_status == OutcomeStatus.ACTIONABLE


def test_t5_w3_db_check_constraints_block_prefixed_fullwidth_goog_and_allow_valid_tickers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_file = tmp_path / "t5_w3_fw_prefix.db"
    monkeypatch.setenv("ARB_CANNON_DB_PATH", str(db_file))
    dispose_engines()
    init_db(db_file)
    conn = get_raw_connection(db_file)
    try:
        # Seed one valid parent/standalone row per table for UPDATE checks
        conn.execute("INSERT INTO deals (deal_id, ticker) VALUES ('d_upd', 'PTC')")
        conn.execute("INSERT INTO sec_forensics (ticker) VALUES ('PTC')")
        conn.execute("INSERT INTO active_positions (position_id, ticker) VALUES ('p_upd', 'PTC')")
        conn.execute("INSERT INTO execution_events (ticker) VALUES ('PTC')")
        conn.execute("INSERT INTO backtest_ledger (ticker) VALUES ('PTC')")
        conn.commit()

        for bad_tk in (
            "NASDAQ:\uff27\uff2f\uff2f\uff27",
            "NASDAQ:\uff27\uff2f\uff2f\uff27\uff2c",
            "nasdaq:\uff27\uff2f\uff2f\uff27",
        ):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute("INSERT INTO deals (deal_id, ticker) VALUES ('d_bad', ?)", (bad_tk,))
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute("INSERT INTO sec_forensics (ticker) VALUES (?)", (bad_tk,))
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute("INSERT INTO active_positions (position_id, ticker) VALUES ('p_bad', ?)", (bad_tk,))
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute("INSERT INTO execution_events (ticker) VALUES (?)", (bad_tk,))
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute("INSERT INTO backtest_ledger (ticker) VALUES (?)", (bad_tk,))

        # UPDATE evasion attempts must also be blocked across all 5 tables
        fw_goog = "NASDAQ:\uff27\uff2f\uff2f\uff27"
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE deals SET ticker = ? WHERE deal_id = 'd_upd'", (fw_goog,))
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE sec_forensics SET ticker = ?", (fw_goog,))
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE active_positions SET ticker = ? WHERE position_id = 'p_upd'", (fw_goog,))
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE execution_events SET ticker = ?", (fw_goog,))
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE backtest_ledger SET ticker = ?", (fw_goog,))

        # Legitimate formatted tickers must remain permitted across all 5 tables
        for idx, good_tk in enumerate(("BRK.B", "BF-B", "^VIX", "NASDAQ:PTC")):
            conn.execute("INSERT INTO deals (deal_id, ticker) VALUES (?, ?)", (f"d_ok_{idx}", good_tk))
            conn.execute("INSERT INTO sec_forensics (ticker) VALUES (?)", (good_tk,))
            conn.execute(
                "INSERT INTO active_positions (position_id, ticker) VALUES (?, ?)",
                (f"p_ok_{idx}", good_tk),
            )
            conn.execute("INSERT INTO execution_events (ticker) VALUES (?)", (good_tk,))
            conn.execute("INSERT INTO backtest_ledger (ticker) VALUES (?)", (good_tk,))
        conn.commit()
    finally:
        conn.close()
        dispose_engines()


def test_t5_w4_compute_spot_implied_p_star_rejects_nonpositive_p_pin_and_p_break() -> None:
    for bad_pin, bad_break in (
        (20.0, 0.0),
        (20.0, -5.0),
        (0.0, 5.0),
        (0.0, -1.0),
        (-2.0, -5.0),
        (float("nan"), 10.0),
        (20.0, float("inf")),
        (20.0, float("-inf")),
    ):
        with pytest.raises(ValueError):
            compute_spot_implied_p_star(price=10.0, p_pin=bad_pin, p_break=bad_break, r_f=0.04)

    p_star = compute_spot_implied_p_star(price=90.0, p_pin=100.0, p_break=80.0, r_f=0.04)
    assert 0.0 < p_star < 1.0
