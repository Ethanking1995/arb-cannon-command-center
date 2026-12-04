"""Deterministic closed-form p*, ladder, macro stress, concurrency, and lifecycle tests (M2)."""

from __future__ import annotations

from datetime import date, datetime, timezone

import pytest

from arb_cannon.config import ComplianceBlockError, clear_config_caches, get_rules
from arb_cannon.engine.sizing_and_exits import (
    OpenPositionSummary,
    QuoteType,
    TrackType,
    TypeIVQuoteBasis,
    add_trading_days,
    build_post_8k_exit_ticket,
    check_portfolio_concurrency,
    compute_closed_form_ladders,
    compute_d_pin,
    compute_p_adj,
    compute_pin_and_break,
    compute_s_arb,
    compute_spot_implied_p_star,
    compute_y_div_perm,
    evaluate_clock_status,
    evaluate_macro_stress,
    evaluate_velocity_breaker,
    extend_clock_for_exclusivity,
    init_position_clock,
    is_nyse_trading_day,
)


@pytest.fixture(autouse=True)
def _reset_rules_cache() -> None:
    clear_config_caches()


@pytest.mark.parametrize(
    (
        "vix",
        "hy_oas_5d_chg_bps",
        "expected_stress",
        "expected_c_max",
        "expected_max_conc",
        "expected_delta_d_stress",
        "expected_tranches",
    ),
    [
        (28.0, 50.0, False, 190_000.0, 2, 0.0, (95_000.0, 57_000.0, 38_000.0)),
        (28.0001, 0.0, True, 95_000.0, 1, 0.0150, (47_500.0, 28_500.0, 19_000.0)),
        (18.0, 50.0001, True, 95_000.0, 1, 0.0150, (47_500.0, 28_500.0, 19_000.0)),
        (32.5, 85.0, True, 95_000.0, 1, 0.0150, (47_500.0, 28_500.0, 19_000.0)),
    ],
)
def test_macro_stress_breaker_exact_boundaries(
    vix: float,
    hy_oas_5d_chg_bps: float,
    expected_stress: bool,
    expected_c_max: float,
    expected_max_conc: int,
    expected_delta_d_stress: float,
    expected_tranches: tuple[float, float, float],
) -> None:
    state = evaluate_macro_stress(vix=vix, hy_oas_5d_chg_bps=hy_oas_5d_chg_bps)
    assert state.stress_active is expected_stress
    assert state.c_max_usd == pytest.approx(expected_c_max, abs=1e-6)
    assert state.max_concurrent_positions == expected_max_conc
    assert state.delta_d_stress == pytest.approx(expected_delta_d_stress, abs=1e-6)
    assert state.tranche_budgets_usd == pytest.approx(expected_tranches, abs=1e-6)
    assert sum(state.tranche_budgets_usd) == pytest.approx(expected_c_max, abs=1e-6)


def test_sleeve_concurrency_distinct_gics_and_buyer_guards() -> None:
    normal_macro = evaluate_macro_stress(vix=18.0, hy_oas_5d_chg_bps=10.0)
    stress_macro = evaluate_macro_stress(vix=29.0, hy_oas_5d_chg_bps=10.0)

    pos_1 = OpenPositionSummary(
        position_id="pos_1",
        ticker="INSM",
        gics_sector="Health Care",
        acquirer_name="BuyerA",
        financing_group="FinGroupA",
        allocated_usd=190_000.0,
        status="OPEN",
    )
    pos_closed = OpenPositionSummary(
        position_id="pos_closed",
        ticker="PTC",
        gics_sector="Information Technology",
        acquirer_name="BuyerClosed",
        allocated_usd=190_000.0,
        status="CLOSED",
    )

    res_empty = check_portfolio_concurrency("PTC", "Health Care", "BuyerA", [], normal_macro)
    assert res_empty.allowed is True
    assert res_empty.effective_c_max_usd == pytest.approx(190_000.0, abs=1e-6)

    res_second = check_portfolio_concurrency(
        "PTC", "Information Technology", "BuyerB", [pos_1, pos_closed], normal_macro
    )
    assert res_second.allowed is True
    assert res_second.active_count == 1
    assert res_second.remaining_sleeve_usd == pytest.approx(190_000.0, abs=1e-6)

    res_same_sector = check_portfolio_concurrency(
        "SGRY", " health care ", "BuyerB", [pos_1], normal_macro
    )
    assert res_same_sector.allowed is False
    assert "DUPLICATE_GICS_SECTOR" in res_same_sector.rejection_codes

    res_same_buyer = check_portfolio_concurrency(
        "BMBL", "Communication Services", " buyera ", [pos_1], normal_macro
    )
    assert res_same_buyer.allowed is False
    assert "DUPLICATE_BUYER_OR_FINANCING" in res_same_buyer.rejection_codes

    res_same_fin = check_portfolio_concurrency(
        "BMBL",
        "Communication Services",
        "BuyerOther",
        [pos_1],
        normal_macro,
        candidate_financing_group=" fingroupa ",
    )
    assert res_same_fin.allowed is False
    assert "DUPLICATE_BUYER_OR_FINANCING" in res_same_fin.rejection_codes

    pos_2 = OpenPositionSummary(
        position_id="pos_2",
        ticker="PTC",
        gics_sector="Information Technology",
        acquirer_name="BuyerB",
        allocated_usd=190_000.0,
    )
    res_cap = check_portfolio_concurrency(
        "BWIN", "Financials", "BuyerC", [pos_1, pos_2], normal_macro
    )
    assert res_cap.allowed is False
    assert "CONCURRENCY_CAP_REACHED" in res_cap.rejection_codes
    assert "SLEEVE_CAPACITY_EXCEEDED" in res_cap.rejection_codes

    pos_stress = OpenPositionSummary(
        position_id="pos_s",
        ticker="INSM",
        gics_sector="Health Care",
        acquirer_name="BuyerA",
        allocated_usd=95_000.0,
    )
    res_stress = check_portfolio_concurrency(
        "PTC", "Information Technology", "BuyerB", [pos_stress], stress_macro
    )
    assert res_stress.allowed is False
    assert "CONCURRENCY_CAP_REACHED" in res_stress.rejection_codes

    # Clean NW 5% cap test ($2,000,000 * 5% = $100,000 < $190,000)
    res_nw = check_portfolio_concurrency(
        "PTC", "Information Technology", "BuyerB", [], normal_macro, clean_nw_usd=2_000_000.0
    )
    assert res_nw.allowed is True
    assert res_nw.effective_c_max_usd == pytest.approx(100_000.0, abs=1e-6)


def test_p_adj_type_1_per_share_leak() -> None:
    r1 = compute_p_adj(QuoteType.TYPE_I, p_raw=100.0)
    assert r1.is_valid is True
    assert r1.p_adj == pytest.approx(99.50, abs=1e-6)

    r2 = compute_p_adj(QuoteType.TYPE_I, p_raw=42.37)
    assert r2.is_valid is True
    assert r2.p_adj == pytest.approx(42.15815, abs=1e-6)

    with pytest.raises(ValueError):
        compute_p_adj(QuoteType.TYPE_I, p_raw=0.0)


def test_p_adj_type_2_eqv_headline() -> None:
    res = compute_p_adj(QuoteType.TYPE_II, eqv_usd=12_000_000_000.0, n_dil=100_000_000.0)
    assert res.is_valid is True
    assert res.p_adj == pytest.approx(118.20, abs=1e-6)

    with pytest.raises(ValueError):
        compute_p_adj(QuoteType.TYPE_II, eqv_usd=12_000_000_000.0, n_dil=0.0)


def test_p_adj_type_3_ev_with_nd_strict_and_take_under_guard() -> None:
    r_pos = compute_p_adj(
        QuoteType.TYPE_III, ev_usd=10e9, nd_strict_usd=2e9, n_dil=80e6
    )
    assert r_pos.is_valid is True
    assert r_pos.p_adj == pytest.approx(94.125000, abs=1e-6)

    r_zero = compute_p_adj(
        QuoteType.TYPE_III, ev_usd=10e9, nd_strict_usd=0.0, n_dil=100e6
    )
    assert r_zero.is_valid is True
    assert r_zero.p_adj == pytest.approx(95.000000, abs=1e-6)

    r_cash = compute_p_adj(
        QuoteType.TYPE_III, ev_usd=10e9, nd_strict_usd=-2e9, n_dil=100e6
    )
    assert r_cash.is_valid is True
    assert r_cash.p_adj == pytest.approx(114.700000, abs=1e-6)

    r_eq = compute_p_adj(QuoteType.TYPE_III, ev_usd=5e9, nd_strict_usd=5e9, n_dil=100e6)
    assert r_eq.is_valid is False
    assert r_eq.rejection_code == "EV_LE_ND_STRICT"

    r_under = compute_p_adj(QuoteType.TYPE_III, ev_usd=5e9, nd_strict_usd=6e9, n_dil=100e6)
    assert r_under.is_valid is False
    assert r_under.rejection_code == "EV_LE_ND_STRICT"

    r_extreme = compute_p_adj(
        QuoteType.TYPE_III, ev_usd=30e9, nd_strict_usd=29e9, n_dil=100e6
    )
    assert r_extreme.is_valid is False
    assert r_extreme.rejection_code == "LEVERAGE_HAIRCUT_EXCEEDS_100PCT"


def test_p_adj_type_4_range_v25_modes() -> None:
    # Mode A: EV-quoted range with ND_strict > 0
    r_ev = compute_p_adj(
        QuoteType.TYPE_IV,
        v_low=8e9,
        v_high=10e9,
        nd_strict_usd=1.5e9,
        n_dil=100e6,
        type_iv_basis=TypeIVQuoteBasis.EV,
    )
    assert r_ev.is_valid is True
    assert r_ev.v_25 == pytest.approx(8.5e9, abs=1e-6)
    assert r_ev.p_adj == pytest.approx(65.975000, abs=1e-6)

    # Mode B: Per-share range with ND_strict == 0
    r_ps = compute_p_adj(
        QuoteType.TYPE_IV,
        v_low=60.0,
        v_high=72.0,
        nd_strict_usd=0.0,
        type_iv_basis=TypeIVQuoteBasis.PER_SHARE,
    )
    assert r_ps.is_valid is True
    assert r_ps.v_25 == pytest.approx(63.0, abs=1e-6)
    assert r_ps.p_adj == pytest.approx(62.055000, abs=1e-6)

    # Mode C: EqV-quoted range with ND_strict > 0 leverage-scaled rounding haircut
    r_eqv = compute_p_adj(
        QuoteType.TYPE_IV,
        v_low=6e9,
        v_high=7.2e9,
        nd_strict_usd=1.26e9,
        n_dil=100e6,
        type_iv_basis=TypeIVQuoteBasis.EQV,
    )
    assert r_eqv.is_valid is True
    assert r_eqv.p_adj == pytest.approx(59.409000, abs=1e-6)

    # Mode D: Per-share range with ND_strict > 0 produces same leverage-scaled haircut
    r_ps_lev = compute_p_adj(
        QuoteType.TYPE_IV,
        v_low=60.0,
        v_high=72.0,
        nd_strict_usd=1.26e9,
        n_dil=100e6,
        type_iv_basis=TypeIVQuoteBasis.PER_SHARE,
    )
    assert r_ps_lev.is_valid is True
    assert r_ps_lev.p_adj == pytest.approx(59.409000, abs=1e-6)

    with pytest.raises(ValueError):
        compute_p_adj(QuoteType.TYPE_IV, v_low=100.0, v_high=90.0)

    r_ev_bad = compute_p_adj(
        QuoteType.TYPE_IV,
        v_low=5e9,
        v_high=7e9,
        nd_strict_usd=6e9,
        n_dil=100e6,
        type_iv_basis=TypeIVQuoteBasis.EV,
    )
    assert r_ev_bad.is_valid is False
    assert r_ev_bad.rejection_code == "EV_LE_ND_STRICT"


def test_s_arb_thresholds_and_scaling() -> None:
    assert compute_s_arb(0.025, 15.0) == pytest.approx(0.010000, abs=1e-6)
    assert compute_s_arb(0.0300, 20.0) == pytest.approx(0.010000, abs=1e-6)
    assert compute_s_arb(0.0380, 20.0) == pytest.approx(0.011200, abs=1e-6)
    assert compute_s_arb(0.0300, 24.0) == pytest.approx(0.012000, abs=1e-6)
    assert compute_s_arb(0.0380, 24.0) == pytest.approx(0.013200, abs=1e-6)
    assert compute_s_arb(0.0450, 29.0) == pytest.approx(0.016750, abs=1e-6)


def test_y_div_perm_and_d_pin_floor_normal_vote_and_stress() -> None:
    assert compute_y_div_perm(0.0200) == pytest.approx(0.005000, abs=1e-6)
    assert compute_y_div_perm(0.0200, multiplier_override=0.0) == pytest.approx(0.0, abs=1e-6)

    # 1.25% floor test
    assert compute_d_pin(0.04, 0.01, 0.03, 0.25, i_buyer_vote=0, delta_d_stress=0.0) == pytest.approx(
        0.012500, abs=1e-6
    )

    # Normal Tier B
    assert compute_d_pin(0.045, 0.0132, 0.0050, 0.45, i_buyer_vote=0, delta_d_stress=0.0) == pytest.approx(
        0.028940, abs=1e-6
    )

    # Buyer vote adds +0.0050
    assert compute_d_pin(0.045, 0.0132, 0.0050, 0.45, i_buyer_vote=1, delta_d_stress=0.0) == pytest.approx(
        0.033940, abs=1e-6
    )

    # Stress penalty adds +0.0150
    assert compute_d_pin(0.042, 0.01675, 0.0, 0.25, i_buyer_vote=1, delta_d_stress=0.0150) == pytest.approx(
        0.0396875, abs=1e-6
    )


def test_p_pin_and_p_break_sector_etf_scaling() -> None:
    res_up = compute_pin_and_break(99.50, 0.028940, 70.0, 102.0, 100.0)
    assert res_up.p_pin == pytest.approx(96.620470, abs=1e-6)
    assert res_up.p_break == pytest.approx(71.400000, abs=1e-6)
    assert res_up.has_positive_deal_spread is True

    res_dn = compute_pin_and_break(114.70, 0.0125, 85.0, 98.0, 100.0)
    assert res_dn.p_break == pytest.approx(83.300000, abs=1e-6)

    with pytest.raises(ValueError):
        compute_pin_and_break(99.50, 0.02, 70.0, 100.0, 0.0)


def test_closed_form_unclamped_l1_yields_exact_p_max_star() -> None:
    # Track 2A (p_max* = 0.72)
    lad_2a = compute_closed_form_ladders(
        "PTC",
        TrackType.TRACK_2A,
        p_pin=96.620470,
        p_break=71.40,
        r_f=0.045,
        p_live=91.0,
    )
    assert lad_2a.is_valid is True
    assert lad_2a.clamped_by_pin_cap is False
    assert lad_2a.l1_final == pytest.approx(89.48151463, abs=1e-6)
    assert lad_2a.l2_final == pytest.approx(88.30101971, abs=1e-6)
    assert lad_2a.l3_final == pytest.approx(86.88442581, abs=1e-6)
    assert lad_2a.l1_final > lad_2a.l2_final > lad_2a.l3_final
    assert lad_2a.p_star_l1 == pytest.approx(0.720000, abs=1e-12)
    assert compute_spot_implied_p_star(lad_2a.l2_final, 96.620470, 71.40, 0.045) < 0.72
    assert compute_spot_implied_p_star(lad_2a.l3_final, 96.620470, 71.40, 0.045) < compute_spot_implied_p_star(
        lad_2a.l2_final, 96.620470, 71.40, 0.045
    )

    # Track 2B/2C Stress (p_max* = 0.58)
    stress_macro = evaluate_macro_stress(vix=30.0, hy_oas_5d_chg_bps=10.0)
    lad_2b = compute_closed_form_ladders(
        "INSM",
        TrackType.TRACK_2B,
        p_pin=113.50893750,
        p_break=83.30,
        r_f=0.042,
        macro_state=stress_macro,
    )
    assert lad_2b.is_valid is True
    assert lad_2b.clamped_by_pin_cap is False
    assert lad_2b.l1_final == pytest.approx(100.74003972, abs=1e-6)
    assert lad_2b.l2_final == pytest.approx(99.41101545, abs=1e-6)
    assert lad_2b.l3_final == pytest.approx(97.81618632, abs=1e-6)
    assert lad_2b.p_star_l1 == pytest.approx(0.580000, abs=1e-12)


def test_closed_form_clamped_at_09475_p_pin_and_exact_tie() -> None:
    p_pin = 94.125 * (1.0 - 0.0125)
    lad_clamped = compute_closed_form_ladders(
        "BMBL",
        TrackType.TRACK_2A,
        p_pin=p_pin,
        p_break=88.0,
        r_f=0.04,
    )
    assert lad_clamped.is_valid is True
    assert lad_clamped.clamped_by_pin_cap is True
    assert lad_clamped.l1_final == pytest.approx(0.9475 * p_pin, abs=1e-6)
    assert lad_clamped.l2_final == pytest.approx(0.9350 * p_pin, abs=1e-6)
    assert lad_clamped.l3_final == pytest.approx(0.9200 * p_pin, abs=1e-6)
    assert lad_clamped.p_star_l1 == pytest.approx(0.02752466, abs=1e-6)
    assert lad_clamped.p_star_l1 is not None and lad_clamped.p_star_l1 < 0.72

    # Exact tie boundary
    lad_tie = compute_closed_form_ladders(
        "SGRY",
        TrackType.TRACK_2A,
        p_pin=100.0,
        p_break=81.509589041096,
        r_f=0.04,
    )
    assert lad_tie.is_valid is True
    assert lad_tie.l1_final == pytest.approx(94.750000, abs=1e-6)
    assert lad_tie.p_star_l1 == pytest.approx(0.720000, abs=1e-6)


def test_spot_implied_p_star_monotonicity_and_degenerate_guard() -> None:
    r_f = 0.04
    r_f_5d = r_f * 7.0 / 365.0
    p_pin = 100.0
    p_break = 80.0

    assert compute_spot_implied_p_star(p_break / (1.0 + r_f_5d), p_pin, p_break, r_f) == pytest.approx(
        0.0, abs=1e-6
    )
    assert compute_spot_implied_p_star(p_pin / (1.0 + r_f_5d), p_pin, p_break, r_f) == pytest.approx(
        1.0, abs=1e-6
    )

    lad = compute_closed_form_ladders("PTC", TrackType.TRACK_2A, p_pin, p_break, r_f, p_live=95.0)
    assert lad.p_star_spot is not None and lad.p_star_l1 is not None
    assert lad.p_star_spot > lad.p_star_l1

    with pytest.raises(ValueError):
        compute_spot_implied_p_star(80.0, p_pin=80.0, p_break=80.0, r_f=r_f)


def test_ladder_dollar_and_share_ticket_generation_hitl_only() -> None:
    normal_macro = evaluate_macro_stress(vix=19.0, hy_oas_5d_chg_bps=5.0)
    res_norm = compute_closed_form_ladders(
        "PTC", TrackType.TRACK_2A, p_pin=100.0, p_break=80.0, r_f=0.04, macro_state=normal_macro
    )
    assert res_norm.hitl_only is True
    assert res_norm.zero_auto_trade is True
    assert [t.budget_usd for t in res_norm.tranches] == pytest.approx([95_000.0, 57_000.0, 38_000.0], abs=1e-6)
    for t in res_norm.tranches:
        assert t.shares * t.limit_price <= t.budget_usd + 1e-9
    assert "HITL LIMIT TICKET" in res_norm.hitl_ticket_text
    assert "ZERO AUTO-TRADE" in res_norm.hitl_ticket_text

    stress_macro = evaluate_macro_stress(vix=30.0, hy_oas_5d_chg_bps=5.0)
    res_stress = compute_closed_form_ladders(
        "PTC", TrackType.TRACK_2C, p_pin=100.0, p_break=80.0, r_f=0.04, macro_state=stress_macro
    )
    assert [t.budget_usd for t in res_stress.tranches] == pytest.approx([47_500.0, 28_500.0, 19_000.0], abs=1e-6)
    assert not hasattr(res_norm, "submit_order")


def test_velocity_breaker_120s_boundary() -> None:
    t1 = datetime(2026, 12, 4, 14, 0, 0, tzinfo=timezone.utc)

    for delta_sec in (0.0, 60.0, 119.0, 119.999):
        from datetime import timedelta

        res = evaluate_velocity_breaker(t1, t1 + timedelta(seconds=delta_sec))
        assert res.triggered is True
        assert res.l3_paused is True
        assert res.velocity_breaker_paused is True
        assert res.execution_event_type == "VELOCITY_BREAKER_TRIGGERED"

    for delta_sec in (120.0, 121.0, 600.0):
        from datetime import timedelta

        res = evaluate_velocity_breaker(t1, t1 + timedelta(seconds=delta_sec))
        assert res.triggered is False
        assert res.l3_paused is False
        assert res.velocity_breaker_paused is False
        assert res.execution_event_type == "TRANCHE_FILL"

    res_none = evaluate_velocity_breaker(t1, None)
    assert res_none.velocity_breaker_paused is False

    with pytest.raises(ValueError):
        from datetime import timedelta

        evaluate_velocity_breaker(t1, t1 - timedelta(seconds=1))


def test_trading_day_clocks_t5_t8_t2_and_exclusivity_extension() -> None:
    fri_start = datetime(2026, 12, 4, 15, 0, 0, tzinfo=timezone.utc)  # Fri 10:00 EST

    # Weekend skip verification
    assert is_nyse_trading_day(date(2026, 12, 5)) is False
    assert is_nyse_trading_day(date(2026, 12, 6)) is False
    assert is_nyse_trading_day(date(2026, 12, 25)) is False  # Christmas
    assert add_trading_days(fri_start, 2).date() == date(2026, 12, 8)
    assert add_trading_days(fri_start, 5).date() == date(2026, 12, 11)
    assert add_trading_days(fri_start, 8).date() == date(2026, 12, 16)

    c_2a = init_position_clock(TrackType.TRACK_2A, fri_start)
    assert c_2a.clock_days == 5
    assert c_2a.clock_expires_at_utc == datetime(2026, 12, 11, 15, 0, 0, tzinfo=timezone.utc)

    c_2a_ext = extend_clock_for_exclusivity(c_2a, exclusivity_pr_confirmed=True)
    assert c_2a_ext.clock_days == 8
    assert c_2a_ext.exclusivity_extended is True
    assert c_2a_ext.clock_expires_at_utc == datetime(2026, 12, 16, 15, 0, 0, tzinfo=timezone.utc)

    c_2b = init_position_clock(TrackType.TRACK_2B, fri_start)
    assert c_2b.clock_days == 8

    c_2c = init_position_clock(TrackType.TRACK_2C, fri_start)
    assert c_2c.clock_days == 2
    with pytest.raises(ValueError):
        extend_clock_for_exclusivity(c_2c, exclusivity_pr_confirmed=True)

    active = evaluate_clock_status(c_2a, datetime(2026, 12, 11, 14, 59, 59, tzinfo=timezone.utc))
    assert active.is_expired is False
    expired = evaluate_clock_status(c_2a, datetime(2026, 12, 11, 15, 0, 0, tzinfo=timezone.utc))
    assert expired.is_expired is True


def test_post_8k_48h_exit_ticket_pricing_clamp_and_walkdown() -> None:
    da_ts = datetime(2026, 12, 4, 13, 30, 0, tzinfo=timezone.utc)  # Fri 08:30 EST
    tkt = build_post_8k_exit_ticket(
        "PTC",
        da_8k_detected_at=da_ts,
        p_8k=100.0,
        total_shares=1000,
        d_pin_actual=0.0250,
        avg_entry_price=92.0,
    )
    assert tkt.half_1_price == pytest.approx(97.500000, abs=1e-6)
    assert tkt.half_2_price == pytest.approx(97.850000, abs=1e-6)
    assert tkt.half_1_shares == 500
    assert tkt.half_2_shares == 500
    assert tkt.exit_window_expires_at_utc == datetime(2026, 12, 6, 13, 30, 0, tzinfo=timezone.utc)
    # T_8K+1 = Monday Dec 7 15:50 EST = 20:50 UTC
    assert tkt.mandatory_walkdown_at_utc == datetime(2026, 12, 7, 20, 50, 0, tzinfo=timezone.utc)
    assert "15:50" in tkt.mandatory_walkdown_et_label
    assert "HITL" in tkt.hitl_ticket_text
    assert "ZERO AUTO-TRADE" in tkt.hitl_ticket_text
    assert tkt.hitl_only is True
    assert tkt.zero_auto_trade is True

    # Tight-pin clamp & odd share count
    tkt_tight = build_post_8k_exit_ticket(
        "INSM",
        da_8k_detected_at=da_ts,
        p_8k=100.0,
        total_shares=1001,
        d_pin_actual=0.0020,
    )
    assert tkt_tight.half_1_price == pytest.approx(99.800000, abs=1e-6)
    assert tkt_tight.half_2_price == pytest.approx(100.000000, abs=1e-6)
    assert tkt_tight.half_1_shares + tkt_tight.half_2_shares == 1001

    with pytest.raises(ComplianceBlockError):
        build_post_8k_exit_ticket("GOOG", da_ts, 100.0, 100, 0.02)
