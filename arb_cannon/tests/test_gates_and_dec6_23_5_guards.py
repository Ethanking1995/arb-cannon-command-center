"""Deterministic gate-by-gate, Dec 6 23/5, Gate 5A forensic, and compliance tests (M2)."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from arb_cannon.config import ComplianceBlockError, clear_config_caches
from arb_cannon.db import Deal, SecForensics, dispose_engines, init_db, session_scope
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
    SessionWindowET,
    classify_et_session,
    evaluate_deal,
    evaluate_dec6_guard,
    evaluate_gate0,
    evaluate_gate1,
    evaluate_gate3,
    evaluate_gate4,
    evaluate_gate5a_forensics,
    persist_gate_evaluation,
)


@pytest.fixture(autouse=True)
def _reset_caches() -> None:
    clear_config_caches()


def _make_base_request(**overrides: Any) -> DealEvaluationRequest:
    defaults: dict[str, Any] = {
        "deal_id": "deal_test_01",
        "ticker": "PTC",
        "target_name": "PTC Inc.",
        "acquirer_name": "Autodesk",
        "gics_sector": "Information Technology",
        "scoop_timestamp_utc": datetime(2026, 12, 4, 15, 0, 0, tzinfo=timezone.utc),
        "eval_timestamp_utc": datetime(2026, 12, 4, 15, 5, 0, tzinfo=timezone.utc),  # 10:05 EST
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
            sector_etf_now=100.0,
            sector_etf_unaffected=100.0,
            y_div_current=0.0,
        ),
        "wire": Gate1WireInput(
            source_outlet="BLOOMBERG",
            headline="Autodesk in advanced talks to acquire PTC for $200/sh",
            confirms_two_way_talks=True,
        ),
        "track_input": Gate2TrackInput(),
        "solvency": Gate3SolvencyInput(
            consideration_type=ConsiderationType.ALL_CASH,
            buyer_unrestricted_cash_usd=15_000_000_000.0,
            buyer_revolver_avail_usd=10_000_000_000.0,
            buyer_debt_capacity_at_275x_usd=10_000_000_000.0,
            buyer_pf_net_debt_to_ebitda=2.1,
        ),
        "antitrust": Gate4AntitrustInput(
            duration_tier=DurationTier.B,
            buyer_vote_required=0,
        ),
        "valuation": DealValuationInput(
            quote_basis=QuoteBasis.PER_SHARE,
            p_raw_per_share=200.0,
        ),
        "forensics": None,
        "macro": MacroContextInput(
            vix=18.0,
            hy_oas_pct=0.032,
            hy_oas_5d_chg_bps=5.0,
            r_f_pct=0.045,
        ),
    }
    defaults.update(overrides)
    return DealEvaluationRequest(**defaults)


@pytest.mark.parametrize(
    "bad_ticker",
    ["GOOG", "GOOGL", " goog ", "$GOOG", "NASDAQ:GOOG", "NYSE:GOOGL", "GOOGL.US", "GOOG/A"],
)
def test_engine_models_reject_goog_googl_and_text_evasion(bad_ticker: str) -> None:
    with pytest.raises((ValidationError, ComplianceBlockError)):
        _make_base_request(ticker=bad_ticker)

    with pytest.raises((ValidationError, ComplianceBlockError)):
        SecForensicsInput(ticker=bad_ticker, n_basic=100.0)


def test_engine_text_compliance_and_google_non_false_positive() -> None:
    with pytest.raises((ValidationError, ComplianceBlockError)):
        Gate1WireInput(source_outlet="WSJ", headline="Alphabet $GOOG weighing bid")

    with pytest.raises((ValidationError, ComplianceBlockError)):
        Gate1WireInput(source_outlet="WSJ", headline="Deal leak", scoop_text="Watch NASDAQ:GOOGL")

    with pytest.raises((ValidationError, ComplianceBlockError)):
        Gate2TrackInput(
            user_adverse_selection_confirmed=True,
            user_adverse_selection_rationale="Checked NASDAQ:GOOG peer multiple",
        )

    ok_wire = Gate1WireInput(
        source_outlet="WSJ", headline="Google Cloud partner PTC in advanced talks"
    )
    assert "Google" in ok_wire.headline
    req_gogo = _make_base_request(ticker="GOGO")
    assert req_gogo.ticker == "GOGO"


def test_gate0_domicile_exchange_and_rejected_structures() -> None:
    ts = datetime(2026, 12, 4, 15, 0, 0, tzinfo=timezone.utc)
    base_mkt = _make_base_request().market

    step_nyse, _, _, _ = evaluate_gate0(base_mkt.model_copy(update={"exchange": "nyse"}), ts)
    assert step_nyse.passed is True

    step_nasdaq, _, _, _ = evaluate_gate0(base_mkt.model_copy(update={"exchange": "nasdaq"}), ts)
    assert step_nasdaq.passed is True

    for dom in ("UK", "CH", "DE"):
        st, _, _, _ = evaluate_gate0(base_mkt.model_copy(update={"domicile": dom}), ts)
        assert st.passed is False
        assert st.code == "G0_DOMICILE_REJECTED"

    for struct in ("OTC", "SPAC", "CHINA_VIE", "UK_TAKEOVER_PANEL", "ASX", "EURONEXT"):
        st, _, _, _ = evaluate_gate0(base_mkt.model_copy(update={"entity_structure": struct}), ts)
        assert st.passed is False
        assert st.code == "G0_STRUCTURE_REJECTED"


def test_gate0_liquidity_and_quote_boundaries() -> None:
    day_ts = datetime(2026, 12, 4, 15, 0, 0, tzinfo=timezone.utc)
    night_ts = datetime(2026, 12, 7, 1, 30, 0, tzinfo=timezone.utc)  # 20:30 EST
    base = _make_base_request().market

    assert evaluate_gate0(base.model_copy(update={"unaffected_mcap_usd": 999_999_999.99}), day_ts)[0].code == "G0_MCAP_BELOW_MIN"
    assert evaluate_gate0(base.model_copy(update={"unaffected_mcap_usd": 1_000_000_000.0}), day_ts)[0].passed is True

    assert evaluate_gate0(base.model_copy(update={"addv_20d_usd": 24_999_999.99}), day_ts)[0].code == "G0_ADDV_BELOW_MIN"
    assert evaluate_gate0(base.model_copy(update={"addv_20d_usd": 25_000_000.0}), day_ts)[0].passed is True

    assert evaluate_gate0(base.model_copy(update={"bid_ask_spread_pct": 0.0060}), day_ts)[0].passed is True
    assert evaluate_gate0(base.model_copy(update={"bid_ask_spread_pct": 0.006001}), day_ts)[0].code == "G0_SPREAD_EXCEEDS_MAX"

    assert evaluate_gate0(base.model_copy(update={"depth_within_50bps_usd": 24_999.99}), day_ts)[0].code == "G0_DEPTH_BELOW_MIN"
    assert evaluate_gate0(base.model_copy(update={"depth_within_50bps_usd": 25_000.0}), day_ts)[0].passed is True

    # +20% Rule 6190 collar chase check overnight
    collar_ok = base.model_copy(update={"p_reference_close": 100.0, "p_live": 120.0})
    assert evaluate_gate0(collar_ok, night_ts)[0].passed is True
    collar_breach = base.model_copy(update={"p_reference_close": 100.0, "p_live": 120.01})
    assert evaluate_gate0(collar_breach, night_ts)[0].code == "G0_COLLAR_CHASE_BREACH"


def test_gate0_et_session_windows_and_midnight_wrap() -> None:
    base = _make_base_request().market

    # EST (UTC-5) in December 2026
    for ts_str in ("2026-12-07T09:00:00Z", "2026-12-07T11:59:59Z"):
        ts = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
        st, win, _, _ = evaluate_gate0(base, ts)
        assert win == SessionWindowET.EXITS_ONLY
        assert st.passed is False
        assert st.code == "G0_EXITS_ONLY_WINDOW"

    for ts_str in ("2026-12-07T12:00:00Z", "2026-12-07T00:59:59Z"):
        ts = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
        st, win, _, _ = evaluate_gate0(base, ts)
        assert win == SessionWindowET.DAY_2A_2B
        assert st.passed is True

    for ts_str in ("2026-12-07T01:00:00Z", "2026-12-07T01:59:59Z"):
        ts = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
        st_ok, win, _, _ = evaluate_gate0(base, ts, unattended_resting_bid=False)
        assert win == SessionWindowET.OVERNIGHT_PRE_SIP_2C
        assert st_ok.passed is True
        st_bad, _, _, _ = evaluate_gate0(base, ts, unattended_resting_bid=True)
        assert st_bad.passed is False
        assert st_bad.code == "G0_ZERO_RESTING_BIDS_WINDOW"

    for ts_str in (
        "2026-12-07T02:00:00Z",
        "2026-12-07T04:59:59Z",
        "2026-12-07T05:00:00Z",
        "2026-12-07T08:59:59Z",
    ):
        ts = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
        st_ok, win, _, _ = evaluate_gate0(base, ts, unattended_resting_bid=False)
        assert win == SessionWindowET.OVERNIGHT_SIP_2C
        assert st_ok.passed is True

    # EDT (UTC-4) in October 2026 -> 21:00 EDT = 01:00 UTC next day
    win_oct, dt_oct = classify_et_session(datetime(2026, 10, 16, 1, 0, 0, tzinfo=timezone.utc))
    assert win_oct == SessionWindowET.OVERNIGHT_SIP_2C
    assert dt_oct.hour == 21


def test_gate1_tier1_outlets_vs_blocked_outlets_and_hard_rejects() -> None:
    for outlet in ("WSJ", "BLOOMBERG", "REUTERS", "FT", "CNBC", "SIX_AD_HOC", "SEC_8K", "SEC_13D"):
        st, tier, _ = evaluate_gate1(
            Gate1WireInput(source_outlet=outlet, headline="Target in advanced talks for $50/sh")
        )
        assert st.passed is True
        assert tier == "TIER_1"

    for bad_outlet in ("BETAVILLE", "BENZINGA", "SOCIAL", "OPTIONS_FLOW", "PLAINTIFF_PR"):
        st, tier, _ = evaluate_gate1(
            Gate1WireInput(source_outlet=bad_outlet, headline="RYTM rumored $150 bid")
        )
        assert st.passed is False
        assert tier == "BLOCKED"
        assert st.code == "G1_BLOCKED_SOURCE"

    st_unk, tier_unk, _ = evaluate_gate1(
        Gate1WireInput(source_outlet="SEEKING_ALPHA", headline="Blog rumor")
    )
    assert st_unk.passed is False
    assert tier_unk == "NON_TIER_1"
    assert st_unk.code == "G1_NON_TIER1_SOURCE"

    assert evaluate_gate1(
        Gate1WireInput(source_outlet="SEC_8K", headline="BILL signed 8-K", is_signed_8k=True)
    )[0].code == "G1_ALREADY_SIGNED_8K"

    assert evaluate_gate1(
        Gate1WireInput(source_outlet="REUTERS", headline="TSQ rejects offer", is_hostile_or_board_rejected=True)
    )[0].code == "G1_HOSTILE_OR_BOARD_REJECTED"

    assert evaluate_gate1(
        Gate1WireInput(source_outlet="SEC_13D", headline="SOLV activist letter", is_unilateral_activist=True)
    )[0].code == "G1_UNILATERAL_ACTIVIST"

    assert evaluate_gate1(
        Gate1WireInput(source_outlet="BLOOMBERG", headline="KNTK exploring options", is_unanchored=True)
    )[0].code == "G1_UNANCHORED_LEAK"


def test_gate2a_near_term_phrases_and_lbo_debt_disqualification() -> None:
    phrases = (
        "advanced talks",
        "nearing a deal",
        "finalizing terms",
        "within days",
        "as soon as tomorrow",
        "as soon as monday",
        "as soon as this week",
    )
    for phrase in phrases:
        req = _make_base_request(
            wire=Gate1WireInput(source_outlet="WSJ", headline=f"Target {phrase} for $200/sh")
        )
        res = evaluate_deal(req)
        assert res.gate_status == GateStatus.PASS
        assert res.track == DealTrack.TRACK_2A
        assert res.p_max_star == pytest.approx(0.72, abs=1e-9)
        assert res.clock_td == 5

    # GPN-style complex/uncommitted LBO debt blocks Track 2A & 2B even with near-term phrasing,
    # while Gate 5A still runs and strips $4,280.9M merchant settlement float!
    gpn_req = _make_base_request(
        deal_id="deal_gpn_01",
        ticker="GPN",
        acquirer_name="PE Sponsor",
        wire=Gate1WireInput(
            source_outlet="BLOOMBERG",
            headline="GPN in advanced talks on complex LBO with uncommitted debt",
        ),
        track_input=Gate2TrackInput(buyer_type="PE_SPONSOR"),
        forensics=SecForensicsInput(
            ticker="GPN",
            n_basic=250_000_000.0,
            d_par=15_000_000_000.0,
            c_unrestricted_corp=2_500_000_000.0,
            c_settlement_float=4_280_900_000.0,
        ),
    )
    gpn_res = evaluate_deal(gpn_req)
    assert gpn_res.gate_status == GateStatus.REJECTED
    assert gpn_res.rejection_code == "G2A_UNCOMMITTED_LBO_DEBT"
    assert gpn_res.forensics_result is not None
    assert gpn_res.forensics_result.c_settlement_float == pytest.approx(4_280_900_000.0, abs=1e-6)
    assert gpn_res.forensics_result.nd_strict == pytest.approx(12_500_000_000.0, abs=1e-6)


def test_gate2b_four_part_override_all_pass_and_each_boundary_fail() -> None:
    def _insm_req(**overrides: Any) -> DealEvaluationRequest:
        base_kwargs: dict[str, Any] = {
            "deal_id": "deal_insm_01",
            "ticker": "INSM",
            "gics_sector": "Health Care",
            "acquirer_name": "Merck",
            "market": Gate0MarketInput(
                domicile="US",
                exchange="NASDAQ",
                unaffected_mcap_usd=10_000_000_000.0,
                addv_20d_usd=150_000_000.0,
                p_unaffected=70.0,
                p_live=78.0,
                p_session_low=77.5,
                bid_ask_spread_pct=0.0020,
                depth_within_50bps_usd=100_000.0,
            ),
            "wire": Gate1WireInput(
                source_outlet="WSJ",
                headline="Merck evaluating INSM bolt-on at $90-$110/sh, potentially weeks away",
            ),
            "track_input": Gate2TrackInput(
                buyer_type="STRATEGIC",
                single_buyer=True,
                buyer_sp_rating="A-",
                has_lbo_or_preferred_syndication=False,
            ),
            "antitrust": Gate4AntitrustInput(
                duration_tier=DurationTier.A,  # 0.25 yr -> d_pin <= 3%
                buyer_vote_required=0,
            ),
            "valuation": DealValuationInput(
                quote_basis=QuoteBasis.RANGE_PER_SHARE,
                v_low=90.0,
                v_high=110.0,  # width = 20 / 100 = 0.20 <= 0.25; V_25 = 95.0
            ),
            "macro": MacroContextInput(
                vix=18.0,
                hy_oas_pct=0.030,
                hy_oas_5d_chg_bps=0.0,
                r_f_pct=0.04,
            ),
        }
        base_kwargs.update(overrides)
        return _make_base_request(**base_kwargs)

    pass_res = evaluate_deal(_insm_req())
    assert pass_res.gate_status == GateStatus.PASS
    assert pass_res.track == DealTrack.TRACK_2B
    assert pass_res.p_max_star == pytest.approx(0.58, abs=1e-9)
    assert pass_res.clock_td == 8
    assert pass_res.d_pin is not None and pass_res.d_pin <= 0.0300
    assert pass_res.l1_final is not None and pass_res.p_live <= pass_res.l1_final

    # 1. Rating below A-/A3
    fail_rating = evaluate_deal(
        _insm_req(
            track_input=Gate2TrackInput(
                buyer_type="STRATEGIC", single_buyer=True, buyer_sp_rating="BBB+"
            )
        )
    )
    assert fail_rating.gate_status == GateStatus.REJECTED
    assert fail_rating.rejection_code == "G2B_RATING_BELOW_A_MINUS"

    # 2. T_exp > 0.45 (Tier C 0.85) and buyer_vote = 1
    fail_texp = evaluate_deal(
        _insm_req(antitrust=Gate4AntitrustInput(duration_tier=DurationTier.C, buyer_vote_required=0))
    )
    assert fail_texp.rejection_code == "G2B_TEXP_OR_VOTE_DISQUALIFIED"

    fail_vote = evaluate_deal(
        _insm_req(antitrust=Gate4AntitrustInput(duration_tier=DurationTier.A, buyer_vote_required=1))
    )
    assert fail_vote.rejection_code == "G2B_TEXP_OR_VOTE_DISQUALIFIED"

    # 2b. d_pin > 3.00% under Tier B + elevated HY OAS
    fail_dpin = evaluate_deal(
        _insm_req(
            antitrust=Gate4AntitrustInput(duration_tier=DurationTier.B, buyer_vote_required=0),
            macro=MacroContextInput(vix=30.0, hy_oas_pct=0.06, hy_oas_5d_chg_bps=60.0, r_f_pct=0.05),
        )
    )
    assert fail_dpin.rejection_code == "G2B_DPIN_EXCEEDS_3PCT"

    # 3. Range width > 25.0%
    fail_width = evaluate_deal(
        _insm_req(
            valuation=DealValuationInput(
                quote_basis=QuoteBasis.RANGE_PER_SHARE, v_low=87.49, v_high=112.51
            )
        )
    )
    assert fail_width.rejection_code == "G2B_RANGE_WIDTH_EXCEEDS_25PCT"

    # 4. P_live > L_1_final (washout guard fails)
    assert pass_res.l1_final is not None
    fail_washout = evaluate_deal(
        _insm_req(
            market=_insm_req().market.model_copy(update={"p_live": pass_res.l1_final + 0.01})
        )
    )
    assert fail_washout.rejection_code == "G2B_LIVE_PRICE_ABOVE_L1"


def test_gate2c_collar_and_misread_triggers_with_10pct_net_spread_boundary() -> None:
    # Rule 6190 +20% collar in 20:00-21:00 ET pre-SIP with >= 10% spread to P_pin
    ptc_req = _make_base_request(
        deal_id="deal_ptc_collar",
        ticker="PTC",
        eval_timestamp_utc=datetime(2026, 12, 7, 1, 30, 0, tzinfo=timezone.utc),  # 20:30 EST
        market=Gate0MarketInput(
            unaffected_mcap_usd=18e9,
            addv_20d_usd=120e6,
            p_unaffected=100.0,
            p_reference_close=100.0,
            p_live=120.0,  # +20% collar
            bid_ask_spread_pct=0.0020,
            depth_within_50bps_usd=100_000.0,
        ),
        wire=Gate1WireInput(source_outlet="WSJ", headline="PTC talks at $145/sh"),
        valuation=DealValuationInput(quote_basis=QuoteBasis.PER_SHARE, p_raw_per_share=145.0),
    )
    res_ptc = evaluate_deal(ptc_req)
    assert res_ptc.gate_status == GateStatus.PASS
    assert res_ptc.track == DealTrack.TRACK_2C
    assert res_ptc.p_max_star == pytest.approx(0.58, abs=1e-9)
    assert res_ptc.clock_td == 2
    assert res_ptc.dec6_guard.warning_triggered is False

    # BMBL EV_VS_EQV misread
    bmbl_req = _make_base_request(
        deal_id="deal_bmbl_2c",
        ticker="BMBL",
        track_input=Gate2TrackInput(misread_type=MisreadType.EV_VS_EQV),
        wire=Gate1WireInput(source_outlet="REUTERS", headline="Bumble talks at $18/sh EqV"),
        market=Gate0MarketInput(
            unaffected_mcap_usd=1.2e9,
            addv_20d_usd=30e6,
            p_unaffected=10.0,
            p_live=14.0,
            bid_ask_spread_pct=0.0020,
            depth_within_50bps_usd=60_000.0,
        ),
        valuation=DealValuationInput(quote_basis=QuoteBasis.PER_SHARE, p_raw_per_share=18.0),
    )
    res_bmbl = evaluate_deal(bmbl_req)
    assert res_bmbl.gate_status == GateStatus.PASS
    assert res_bmbl.track == DealTrack.TRACK_2C

    # QGEN FX_LAG misread
    qgen_req = bmbl_req.model_copy(
        update={
            "deal_id": "deal_qgen_2c",
            "ticker": "QGEN",
            "track_input": Gate2TrackInput(misread_type=MisreadType.FX_LAG),
        }
    )
    assert evaluate_deal(qgen_req).track == DealTrack.TRACK_2C

    # 9.99% net spread boundary fail: set P_live so (P_pin - P_live)/P_live == 0.0999
    assert res_ptc.p_pin is not None
    p_live_tight = res_ptc.p_pin / 1.0999
    fail_spread = evaluate_deal(
        ptc_req.model_copy(
            update={
                "market": ptc_req.market.model_copy(
                    update={"p_live": p_live_tight, "p_reference_close": p_live_tight / 1.20}
                )
            }
        )
    )
    assert fail_spread.gate_status == GateStatus.REJECTED
    assert fail_spread.rejection_code == "G2C_NET_SPREAD_BELOW_10PCT"


@pytest.mark.parametrize(
    ("utc_iso", "misread", "expected_warning"),
    [
        ("2026-12-06T02:00:00Z", MisreadType.NONE, False),  # Dec 5 21:00 EST (pre-cutoff)
        ("2026-12-06T20:59:59Z", MisreadType.NONE, False),  # 1s before UTC cutoff
        ("2026-12-06T21:00:00Z", MisreadType.NONE, False),  # 16:00 EST daytime
        ("2026-12-07T01:59:59Z", MisreadType.NONE, False),  # 20:59:59 EST pre-SIP
        ("2026-12-07T02:00:00Z", MisreadType.NONE, True),   # 21:00:00 EST SIP -> FIRE
        ("2026-12-07T05:00:00Z", MisreadType.NONE, True),   # 00:00:00 EST midnight wrap -> FIRE
        ("2026-12-07T08:59:59Z", MisreadType.NONE, True),   # 03:59:59 EST 1s before 04:00 -> FIRE
        ("2026-12-07T09:00:00Z", MisreadType.NONE, False),  # 04:00:00 EST EXITS_ONLY
        ("2026-12-07T02:00:00Z", MisreadType.EV_VS_EQV, False),  # Exempt
        ("2026-12-07T02:00:00Z", MisreadType.FX_LAG, False),     # Exempt
    ],
)
def test_dec6_23_5_adverse_selection_exact_timestamps_sessions_and_misread_types(
    utc_iso: str,
    misread: MisreadType,
    expected_warning: bool,
) -> None:
    ts = datetime.fromisoformat(utc_iso.replace("Z", "+00:00"))
    win, _ = classify_et_session(ts)
    guard, _ = evaluate_dec6_guard(
        ts, win, DealTrack.TRACK_2C, misread, Gate2TrackInput()
    )
    assert guard.warning_triggered is expected_warning
    if expected_warning:
        assert guard.warning_code == "HIGH_HFT_ADVERSE_SELECTION_WARNING"
        assert guard.blocks_ticket_finalization is True
    else:
        assert guard.warning_code is None
        assert guard.blocks_ticket_finalization is False


def test_dec6_23_5_confirmation_workflow_in_full_evaluation() -> None:
    sip_ts = datetime(2026, 12, 7, 2, 0, 0, tzinfo=timezone.utc)  # Dec 6 21:00 EST
    unconfirmed_req = _make_base_request(
        deal_id="deal_sgry_dec6",
        ticker="SGRY",
        eval_timestamp_utc=sip_ts,
        market=Gate0MarketInput(
            unaffected_mcap_usd=3e9,
            addv_20d_usd=40e6,
            p_unaffected=20.0,
            p_reference_close=20.0,
            p_live=24.0,  # +20% collar
            bid_ask_spread_pct=0.0020,
            depth_within_50bps_usd=50_000.0,
        ),
        wire=Gate1WireInput(source_outlet="BLOOMBERG", headline="SGRY collar talks at $32/sh"),
        valuation=DealValuationInput(quote_basis=QuoteBasis.PER_SHARE, p_raw_per_share=32.0),
        track_input=Gate2TrackInput(
            user_adverse_selection_confirmed=False,
            user_adverse_selection_rationale="   ",
        ),
    )
    res_unconf = evaluate_deal(unconfirmed_req)
    assert res_unconf.dec6_guard.warning_triggered is True
    assert res_unconf.dec6_guard.warning_code == "HIGH_HFT_ADVERSE_SELECTION_WARNING"
    assert res_unconf.gate_status == GateStatus.WARNING_ACK_REQUIRED
    assert res_unconf.outcome_status == OutcomeStatus.WARNING_UNCONFIRMED
    assert res_unconf.is_actionable is False

    confirmed_req = unconfirmed_req.model_copy(
        update={
            "track_input": Gate2TrackInput(
                user_adverse_selection_confirmed=True,
                user_adverse_selection_rationale="Post-collar Blue Ocean fill verified manually on Level-2 book",
            )
        }
    )
    res_conf = evaluate_deal(confirmed_req)
    assert res_conf.dec6_guard.warning_triggered is True
    assert res_conf.dec6_guard.user_confirmed is True
    assert res_conf.gate_status == GateStatus.PASS
    assert res_conf.outcome_status == OutcomeStatus.ACTIONABLE
    assert res_conf.is_actionable is True


def test_gate3_consideration_biopharma_cvr_zero_value_and_solvency_boundaries() -> None:
    # Stock rejected (ZS)
    assert evaluate_gate3(
        Gate3SolvencyInput(consideration_type=ConsiderationType.STOCK, buyer_unrestricted_cash_usd=20e9),
        10e9,
    ).code == "G3_NON_CASH_CONSIDERATION"

    # Unapproved CVR rejected
    assert evaluate_gate3(
        Gate3SolvencyInput(
            consideration_type=ConsiderationType.ALL_CASH_PLUS_CVR,
            is_fda_approved_commercial_biopharma_bolton=False,
            buyer_unrestricted_cash_usd=20e9,
        ),
        10e9,
    ).code == "G3_INVALID_CVR_STRUCTURE"

    # Approved commercial biopharma CVR passes and is valued at $0.00
    cvr_ok = evaluate_gate3(
        Gate3SolvencyInput(
            consideration_type=ConsiderationType.ALL_CASH_PLUS_CVR,
            is_fda_approved_commercial_biopharma_bolton=True,
            nominal_cvr_usd=3.00,
            buyer_unrestricted_cash_usd=12.5e9,
        ),
        10e9,
    )
    assert cvr_ok.passed is True
    assert cvr_ok.metrics["cvr_valued_usd"] == 0.0

    # Solvency boundary 1.25 * 10B = 12.5B
    assert evaluate_gate3(
        Gate3SolvencyInput(
            buyer_unrestricted_cash_usd=5e9,
            buyer_revolver_avail_usd=5e9,
            buyer_debt_capacity_at_275x_usd=2.5e9,
            buyer_pf_net_debt_to_ebitda=2.75,
        ),
        10e9,
    ).passed is True

    assert evaluate_gate3(
        Gate3SolvencyInput(
            buyer_unrestricted_cash_usd=5e9,
            buyer_revolver_avail_usd=5e9,
            buyer_debt_capacity_at_275x_usd=2_499_999_999.99,
            buyer_pf_net_debt_to_ebitda=2.75,
        ),
        10e9,
    ).code == "G3_INSUFFICIENT_SOLVENCY"

    # PF Net Debt / EBITDA = 2.76 > 2.75 excludes debt capacity
    assert evaluate_gate3(
        Gate3SolvencyInput(
            buyer_unrestricted_cash_usd=5e9,
            buyer_revolver_avail_usd=5e9,
            buyer_debt_capacity_at_275x_usd=5e9,
            buyer_pf_net_debt_to_ebitda=2.76,
        ),
        10e9,
    ).code == "G3_EXCESS_PF_LEVERAGE"


def test_gate4_antitrust_cfius_duration_tiers_and_buyer_vote() -> None:
    assert evaluate_gate4(
        Gate4AntitrustInput(is_number_1_vs_number_2_horizontal_overlap=True)
    )[0].code == "G4_ANTITRUST_1_VS_2"

    assert evaluate_gate4(Gate4AntitrustInput(horizontal_us_share=0.30))[0].passed is True
    assert evaluate_gate4(Gate4AntitrustInput(horizontal_us_share=0.3001))[0].code == "G4_ANTITRUST_SHARE_EXCEEDED"
    assert evaluate_gate4(Gate4AntitrustInput(has_active_ftc_doj_litigation=True))[0].code == "G4_ACTIVE_FTC_DOJ_LITIGATION"
    assert evaluate_gate4(Gate4AntitrustInput(has_cfius_risk=True))[0].code == "G4_CFIUS_RISK"

    _, t_a, v_a = evaluate_gate4(Gate4AntitrustInput(duration_tier=DurationTier.A, buyer_vote_required=0))
    _, t_b, v_b = evaluate_gate4(Gate4AntitrustInput(duration_tier=DurationTier.B, buyer_vote_required=1))
    _, t_c, _ = evaluate_gate4(Gate4AntitrustInput(duration_tier=DurationTier.C, buyer_vote_required=0))
    assert (t_a, t_b, t_c) == (0.25, 0.45, 0.85)
    assert (v_a, v_b) == (0, 1)


def test_gate5a_n_dil_tsm_and_1_5pct_convertible_makewhole_guard_boundary() -> None:
    mkt = Gate0MarketInput(
        unaffected_mcap_usd=5_000.0,
        addv_20d_usd=30e6,
        p_unaffected=40.0,
        p_live=48.0,
        bid_ask_spread_pct=0.0020,
        depth_within_50bps_usd=50_000.0,
    )
    val = DealValuationInput(quote_basis=QuoteBasis.PER_SHARE, p_raw_per_share=50.0)
    ti = Gate2TrackInput()

    base_forensics = SecForensicsInput(
        ticker="BWIN",
        n_basic=100.0,
        n_rsu_psu=4.0,
        option_tranches=(
            OptionTranche(shares=10.0, strike_price=40.0),  # ITM -> 2.0 TSM
            OptionTranche(shares=5.0, strike_price=55.0),   # OTM -> 0.0
        ),
        n_converts=6.0,
        convertible_debt_usd=250.0,  # exactly 5.00% of M_0
        fundamental_change_grid_parsed=False,
    )

    f_500, _ = evaluate_gate5a_forensics(base_forensics, val, mkt, ti)
    assert f_500.n_options_tsm == pytest.approx(2.0, abs=1e-6)
    assert f_500.makewhole_guard_applied is False
    assert f_500.n_makewhole_buf == pytest.approx(0.0, abs=1e-6)
    assert f_500.n_dil == pytest.approx(112.0, abs=1e-6)

    f_501, _ = evaluate_gate5a_forensics(
        base_forensics.model_copy(update={"convertible_debt_usd": 250.5}), val, mkt, ti
    )
    assert f_501.makewhole_guard_applied is True
    assert f_501.n_makewhole_buf == pytest.approx(1.68, abs=1e-6)
    assert f_501.n_dil == pytest.approx(113.68, abs=1e-6)

    f_parsed, _ = evaluate_gate5a_forensics(
        base_forensics.model_copy(
            update={
                "convertible_debt_usd": 400.0,
                "fundamental_change_grid_parsed": True,
                "n_makewhole_buf_parsed": 1.10,
            }
        ),
        val,
        mkt,
        ti,
    )
    assert f_parsed.makewhole_guard_applied is False
    assert f_parsed.n_makewhole_buf == pytest.approx(1.10, abs=1e-6)
    assert f_parsed.n_dil == pytest.approx(113.10, abs=1e-6)


def test_gate5a_nd_strict_float_stripping_and_dual_ev_eqv_matrix() -> None:
    # GPN float stripping: $4,280.9M settlement float + restricted + custodial excluded
    gpn_mkt = Gate0MarketInput(
        unaffected_mcap_usd=20_000.0,
        addv_20d_usd=200e6,
        p_unaffected=80.0,
        p_live=95.0,
        bid_ask_spread_pct=0.0020,
        depth_within_50bps_usd=100_000.0,
    )
    gpn_f = SecForensicsInput(
        ticker="GPN",
        n_basic=250.0,
        d_par=15_000.0,
        pref_coc=0.0,
        nci_redeemable=200.0,
        l_env_lit=100.0,
        c_unrestricted_corp=2_500.0,
        c_restricted=300.0,
        c_settlement_float=4_280.9,
        c_custodial_funds=500.0,
    )
    gpn_res, _ = evaluate_gate5a_forensics(
        gpn_f,
        DealValuationInput(quote_basis=QuoteBasis.EV_USD, headline_amount_usd=35_000.0),
        gpn_mkt,
        Gate2TrackInput(),
    )
    assert gpn_res.nd_strict == pytest.approx(12_779.00, abs=1e-6)
    assert gpn_res.total_stripped_cash == pytest.approx(5_080.9, abs=1e-6)

    # BMBL EqV vs EV dual matrix
    bmbl_res, _ = evaluate_gate5a_forensics(
        SecForensicsInput(ticker="BMBL", n_basic=100.0, d_par=500.0),
        DealValuationInput(quote_basis=QuoteBasis.EQV_USD, headline_amount_usd=1_500.0),
        Gate0MarketInput(
            unaffected_mcap_usd=800.0,
            addv_20d_usd=30e6,
            p_unaffected=8.0,
            p_live=11.0,
            bid_ask_spread_pct=0.0020,
            depth_within_50bps_usd=50_000.0,
        ),
        Gate2TrackInput(),
    )
    assert bmbl_res.p_if_eqv == pytest.approx(15.0, abs=1e-6)
    assert bmbl_res.p_if_ev == pytest.approx(10.0, abs=1e-6)
    assert bmbl_res.misread_flag == MisreadFlag.ACCOUNTING_MISREAD_OPPORTUNITY
    assert bmbl_res.effective_misread_type == MisreadType.EV_VS_EQV

    # ASH take-under EV interpretation: P_if_EV (50.0) < P_unaffected (60.0) invalidates EV
    ash_res, _ = evaluate_gate5a_forensics(
        SecForensicsInput(ticker="ASH", n_basic=50.0, d_par=1_500.0),
        DealValuationInput(quote_basis=QuoteBasis.AMBIGUOUS_USD, headline_amount_usd=4_000.0),
        Gate0MarketInput(
            unaffected_mcap_usd=3_000.0,
            addv_20d_usd=40e6,
            p_unaffected=60.0,
            p_live=70.0,
            bid_ask_spread_pct=0.0020,
            depth_within_50bps_usd=50_000.0,
        ),
        Gate2TrackInput(),
    )
    assert ash_res.p_if_eqv == pytest.approx(80.0, abs=1e-6)
    assert ash_res.p_if_ev == pytest.approx(50.0, abs=1e-6)
    assert ash_res.misread_flag == MisreadFlag.ACCOUNTING_MISREAD_OPPORTUNITY
    assert ash_res.selected_anchor_basis == "EQV"


def test_gate5c_live_price_vs_l1_final_and_ash_skip_outcome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_file = tmp_path / "m2_ash_skip.db"
    monkeypatch.setenv("ARB_CANNON_DB_PATH", str(db_file))
    dispose_engines()
    init_db()

    # ASH Tier C (0.85 yr) pulls L_1_final below session low -> SKIPPED_MARKET_LOW
    ash_req = _make_base_request(
        deal_id="deal_ash_skip",
        ticker="ASH",
        gics_sector="Materials",
        acquirer_name="StrategicChem",
        market=Gate0MarketInput(
            domicile="US",
            exchange="NYSE",
            unaffected_mcap_usd=3_000_000_000.0,
            addv_20d_usd=40_000_000.0,
            p_unaffected=60.0,
            p_live=73.5,
            p_session_low=73.0,
            bid_ask_spread_pct=0.0020,
            depth_within_50bps_usd=60_000.0,
        ),
        wire=Gate1WireInput(
            source_outlet="REUTERS",
            headline="StrategicChem in advanced talks to acquire Ashland for $80/sh",
        ),
        antitrust=Gate4AntitrustInput(duration_tier=DurationTier.C, buyer_vote_required=0),
        valuation=DealValuationInput(quote_basis=QuoteBasis.PER_SHARE, p_raw_per_share=80.0),
        forensics=SecForensicsInput(ticker="ASH", n_basic=50_000_000.0, d_par=1_200_000_000.0),
        macro=MacroContextInput(vix=22.0, hy_oas_pct=0.040, hy_oas_5d_chg_bps=15.0, r_f_pct=0.045),
    )

    ash_res = evaluate_deal(ash_req)
    assert ash_res.l1_final is not None
    assert ash_res.l1_final < 73.0
    assert ash_res.gate_status == GateStatus.SKIPPED_MARKET_LOW
    assert ash_res.outcome_status == OutcomeStatus.SKIPPED
    assert ash_res.rejection_code == "G5C_L1_BELOW_MARKET_LOW"
    assert ash_res.p_star_l1 is not None

    with session_scope() as session:
        persist_gate_evaluation(ash_res, session)

    with session_scope() as session:
        deal_row = session.get(Deal, "deal_ash_skip")
        assert deal_row is not None
        assert deal_row.gate_status == "SKIPPED_MARKET_LOW"
        assert deal_row.outcome_status == "SKIPPED"
        assert deal_row.l1_final == pytest.approx(ash_res.l1_final, abs=1e-9)
        forensics_rows = session.query(SecForensics).filter_by(deal_id="deal_ash_skip").all()
        assert len(forensics_rows) == 1

    dispose_engines()
