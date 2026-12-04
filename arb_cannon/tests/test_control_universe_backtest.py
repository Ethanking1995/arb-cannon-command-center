"""Deterministic full-denominator 17-ticker control universe backtest & SQLite WAL seed tests (M3)."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from arb_cannon.config import ComplianceBlockError, clear_config_caches
from arb_cannon.db import (
    BacktestLedger,
    Deal,
    MacroSnapshot,
    SecForensics,
    dispose_engines,
    get_raw_connection,
    session_scope,
)
from arb_cannon.engine import (
    BacktestSummary,
    ControlUniverseScorecard,
    run_control_universe_backtest,
    seed_control_universe,
)
from arb_cannon.engine.gates import (
    DealTrack,
    GateStatus,
    MisreadFlag,
    MisreadType,
    OutcomeStatus,
    evaluate_deal,
)
from arb_cannon.engine.ledger_backtest import (
    ControlDealYamlEntry,
    load_control_deals_yaml,
    main,
    record_live_evaluation_to_ledger,
)

EXPECTED_17_TICKERS: frozenset[str] = frozenset(
    {
        "PTC",
        "BMBL",
        "SGRY",
        "BWIN",
        "QGEN",
        "ASH",
        "BILL",
        "INSM",
        "GPN",
        "ZS",
        "KNTK",
        "CART",
        "LIND",
        "RYTM",
        "TSLA",
        "RSSS",
        "TSQ",
    }
)


@pytest.fixture(autouse=True)
def _reset_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    clear_config_caches()
    db_file = tmp_path / "m3_backtest.db"
    monkeypatch.setenv("ARB_CANNON_DB_PATH", str(db_file))
    dispose_engines()
    yield
    dispose_engines()


def test_seed_yaml_validates_all_17_tickers_and_blocks_goog() -> None:
    seed = load_control_deals_yaml()
    assert len(seed.deals) == 17
    tickers = {entry.control_meta.ticker for entry in seed.deals}
    assert tickers == EXPECTED_17_TICKERS
    assert "GOOG" not in tickers
    assert "GOOGL" not in tickers

    first_raw = seed.deals[0].model_dump()
    for bad in ("GOOG", "GOOGL", " goog "):
        tampered = {
            "control_meta": {**first_raw["control_meta"], "ticker": bad},
            "evaluation_request": {**first_raw["evaluation_request"], "ticker": bad},
            "historical_outcome": first_raw["historical_outcome"],
        }
        with pytest.raises((ValidationError, ComplianceBlockError)):
            ControlDealYamlEntry.model_validate(tampered)


def test_control_universe_backtest_reproduces_all_17_deal_outcomes() -> None:
    scorecard = run_control_universe_backtest(persist=False)
    assert isinstance(scorecard, ControlUniverseScorecard)
    assert isinstance(scorecard.summary, BacktestSummary)
    assert scorecard.summary.total_deals == 17
    assert len(scorecard.rows) == 17
    assert len(scorecard.entries) == 17
    assert {r.ticker for r in scorecard.rows} == EXPECTED_17_TICKERS

    ptc = scorecard.get_row("PTC")
    assert ptc.gate_status == GateStatus.PASS
    assert ptc.track == DealTrack.TRACK_2C
    assert ptc.p_star_l1 == pytest.approx(0.58, abs=1e-6)
    assert ptc.dec6_adverse_selection_warning is False
    assert ptc.fill_status == "FILLED"
    assert ptc.realized_pnl_usd > 0.0

    bmbl = scorecard.get_row("BMBL")
    assert bmbl.gate_status == GateStatus.PASS
    assert bmbl.track == DealTrack.TRACK_2C
    assert bmbl.misread_flag == MisreadFlag.ACCOUNTING_MISREAD_OPPORTUNITY
    assert bmbl.misread_type == MisreadType.EV_VS_EQV
    assert bmbl.dec6_adverse_selection_warning is False
    assert bmbl.fill_status == "FILLED"
    assert bmbl.realized_pnl_usd > 0.0

    sgry = scorecard.get_row("SGRY")
    assert sgry.track == DealTrack.TRACK_2C
    assert sgry.dec6_adverse_selection_warning is True
    assert sgry.gate_status == GateStatus.PASS
    assert sgry.fill_status == "FILLED"

    bwin = scorecard.get_row("BWIN")
    assert bwin.gate_status == GateStatus.PASS
    assert bwin.track == DealTrack.TRACK_2A
    assert bwin.d_pin is not None and bwin.l1_final is not None and bwin.p_star_l1 is not None
    assert bwin.p_star_l1 == pytest.approx(0.72, abs=1e-6)
    assert bwin.fill_status == "FILLED"
    assert bwin.expected_ev_usd > 0.0

    qgen = scorecard.get_row("QGEN")
    assert qgen.gate_status == GateStatus.PASS
    assert qgen.track == DealTrack.TRACK_2C
    assert qgen.misread_type == MisreadType.FX_LAG
    assert qgen.dec6_adverse_selection_warning is False
    assert qgen.fill_status == "FILLED"
    assert qgen.realized_pnl_usd > 0.0

    ash = scorecard.get_row("ASH")
    assert ash.gate_status == GateStatus.SKIPPED_MARKET_LOW
    assert ash.outcome_status == OutcomeStatus.SKIPPED
    assert ash.rejection_code == "G5C_L1_BELOW_MARKET_LOW"
    assert ash.misread_flag == MisreadFlag.ACCOUNTING_MISREAD_OPPORTUNITY
    assert ash.fill_status == "SKIPPED"
    assert ash.filled_shares == 0
    assert ash.realized_pnl_usd == 0.0
    assert ash.l1_final is not None
    assert ash.counterfactual_pnl_usd < 0.0

    bill = scorecard.get_row("BILL")
    assert bill.gate_status == GateStatus.REJECTED
    assert bill.rejection_code == "G1_ALREADY_SIGNED_8K"
    assert bill.fill_status == "REJECTED"
    assert bill.realized_pnl_usd == 0.0
    assert bill.counterfactual_pnl_usd < 0.0

    insm = scorecard.get_row("INSM")
    assert insm.gate_status == GateStatus.PASS
    assert insm.track == DealTrack.TRACK_2B
    assert insm.d_pin is not None and insm.d_pin <= 0.0300
    assert insm.l1_final is not None and insm.p_live is not None and insm.p_live <= insm.l1_final
    assert insm.fill_status == "FILLED"
    assert insm.realized_pnl_usd < 0.0  # T_8 time-stop loss

    gpn = scorecard.get_row("GPN")
    assert gpn.gate_status == GateStatus.REJECTED
    assert gpn.rejection_code == "G2A_UNCOMMITTED_LBO_DEBT"
    assert gpn.c_settlement_float_stripped_usd == pytest.approx(4_280_900_000.0, abs=1e-6)
    assert gpn.fill_status == "REJECTED"

    zs = scorecard.get_row("ZS")
    assert zs.gate_status == GateStatus.REJECTED
    assert zs.rejection_code == "G3_NON_CASH_CONSIDERATION"
    assert zs.fill_status == "REJECTED"

    kntk = scorecard.get_row("KNTK")
    assert kntk.gate_status == GateStatus.REJECTED
    assert kntk.rejection_code == "G1_UNANCHORED_LEAK"
    assert kntk.fill_status == "REJECTED"

    cart = scorecard.get_row("CART")
    assert cart.gate_status == GateStatus.REJECTED
    assert cart.rejection_code == "G4_ANTITRUST_1_VS_2"
    assert cart.fill_status == "REJECTED"

    lind = scorecard.get_row("LIND")
    assert lind.gate_status == GateStatus.REJECTED
    assert lind.rejection_code == "G1_ALREADY_SIGNED_8K"
    assert lind.fill_status == "REJECTED"

    rytm = scorecard.get_row("RYTM")
    assert rytm.gate_status == GateStatus.REJECTED
    assert rytm.rejection_code == "G1_BLOCKED_SOURCE"
    assert rytm.fill_status == "REJECTED"

    tsla = scorecard.get_row("TSLA")
    assert tsla.gate_status == GateStatus.REJECTED
    assert tsla.rejection_code == "G1_BLOCKED_SOURCE"
    assert tsla.fill_status == "REJECTED"
    assert tsla.realized_pnl_usd == 0.0

    rsss = scorecard.get_row("RSSS")
    assert rsss.gate_status == GateStatus.REJECTED
    assert rsss.rejection_code == "G0_MCAP_BELOW_MIN"
    assert rsss.fill_status == "REJECTED"

    tsq = scorecard.get_row("TSQ")
    assert tsq.gate_status == GateStatus.REJECTED
    assert tsq.rejection_code == "G0_MCAP_BELOW_MIN"
    assert tsq.fill_status == "REJECTED"


def test_full_denominator_accounting_break_even_hit_rate_and_sgov_ev() -> None:
    scorecard = run_control_universe_backtest(persist=False)
    s = scorecard.summary

    assert s.actionable_count == 6
    assert s.filled_count == 6
    assert s.skipped_count == 1
    assert s.rejected_count == 10
    assert s.actionable_count + s.skipped_count + s.rejected_count + s.warning_unconfirmed_count == 17

    assert s.win_count == 5
    assert s.loss_count == 1
    assert s.oos_hit_rate_traded == pytest.approx(5.0 / 6.0, abs=1e-6)
    assert s.oos_hit_rate_denominator == pytest.approx(5.0 / 17.0, abs=1e-6)

    assert s.total_realized_pnl_usd == pytest.approx(
        sum(r.realized_pnl_usd for r in scorecard.rows), abs=1e-6
    )
    assert s.total_expected_ev_usd == pytest.approx(
        sum(r.expected_ev_usd for r in scorecard.rows), abs=1e-6
    )
    assert s.total_sgov_opportunity_cost_usd == pytest.approx(
        sum(r.sgov_benchmark_usd for r in scorecard.rows), abs=1e-6
    )
    assert 0.0 < s.break_even_hit_rate < 1.0
    assert s.oos_hit_rate_traded >= s.break_even_hit_rate
    assert s.total_realized_pnl_usd > 0.0
    assert s.total_counterfactual_pnl_usd < 0.0
    assert s.avoided_loss_vs_unfiltered_usd > 0.0
    assert s.portfolio_ev_vs_sgov_usd > 0.0
    assert s.zero_auto_trade is True


def test_seed_control_universe_sqlite_wal_persistence_idempotency_and_cli(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_file = tmp_path / "seed_idempotent.db"
    monkeypatch.setenv("ARB_CANNON_DB_PATH", str(db_file))
    dispose_engines()

    sc1 = seed_control_universe()
    sc2 = seed_control_universe()
    assert sc1.summary.persisted_to_db is True
    assert sc2.summary.total_deals == 17

    with session_scope(db_file) as session:
        assert session.query(Deal).count() == 17
        assert (
            session.query(BacktestLedger)
            .filter(BacktestLedger.run_id == "control_2026_seed")
            .count()
            == 17
        )
        assert (
            session.query(MacroSnapshot)
            .filter(MacroSnapshot.source == "CONTROL_UNIVERSE_SEED_2026")
            .count()
            == 1
        )
        assert session.query(Deal).filter(Deal.ticker.in_(("GOOG", "GOOGL"))).count() == 0

        gpn_sec = session.query(SecForensics).filter(SecForensics.ticker == "GPN").one()
        assert gpn_sec.c_settlement_float == pytest.approx(4_280_900_000.0, abs=1e-6)

        bwin_sec = session.query(SecForensics).filter(SecForensics.ticker == "BWIN").one()
        assert bwin_sec.makewhole_guard_applied is True

        ash_deal = session.query(Deal).filter(Deal.ticker == "ASH").one()
        assert ash_deal.gate_status == "SKIPPED_MARKET_LOW"
        assert ash_deal.outcome_status == "SKIPPED"

    conn = get_raw_connection(db_file)
    try:
        mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
        assert str(mode).lower() == "wal"
    finally:
        conn.close()

    # Live terminal evaluation helper appends to separate run_id without polluting seed
    seed = load_control_deals_yaml()
    ptc_live_req = seed.deals[0].evaluation_request.model_copy(update={"deal_id": "live_ptc_01"})
    ptc_live_res = evaluate_deal(ptc_live_req)
    record_live_evaluation_to_ledger(ptc_live_res, db_path=db_file)
    with session_scope(db_file) as session:
        assert session.query(BacktestLedger).filter(BacktestLedger.run_id == "live_terminal").count() == 1
        assert (
            session.query(BacktestLedger)
            .filter(BacktestLedger.run_id == "control_2026_seed")
            .count()
            == 17
        )

    # CLI entrypoint --seed on fresh DB
    cli_db = tmp_path / "cli_seed.db"
    rc = main(["--seed", "--db-path", str(cli_db)])
    assert rc == 0
    with session_scope(cli_db) as session:
        assert session.query(Deal).count() == 17
        assert (
            session.query(BacktestLedger)
            .filter(BacktestLedger.run_id == "control_2026_seed")
            .count()
            == 17
        )
