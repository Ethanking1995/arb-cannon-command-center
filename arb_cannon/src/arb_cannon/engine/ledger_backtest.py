"""Full-denominator backtest engine, 17-ticker control universe seeder, and realized vs. counterfactual ledger."""

from __future__ import annotations

import argparse
import json
import math
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from arb_cannon.config import (
    RulesConfig,
    TickerStr,
    ensure_no_blocked_tickers_in_text,
    get_rules,
    get_settings,
    validate_ticker_allowed,
)
from arb_cannon.db import BacktestLedger, Deal, MacroSnapshot, SecForensics, init_db, session_scope
from arb_cannon.engine.gates import (
    DealEvaluationRequest,
    DealTrack,
    GateEvaluationResult,
    GateStatus,
    MisreadFlag,
    MisreadType,
    OutcomeStatus,
    evaluate_deal,
    persist_gate_evaluation,
)
from arb_cannon.engine.sizing_and_exits import (
    build_post_8k_exit_ticket,
    evaluate_macro_stress,
)


class MacroBaselineSpec(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    vix: float = Field(ge=0.0)
    hy_oas_pct: float = Field(ge=0.0, lt=1.0)
    hy_oas_5d_chg_bps: float = 0.0
    dtb3_pct: float = Field(ge=0.0, lt=1.0)
    dff_pct: float | None = Field(default=None, ge=0.0, lt=1.0)
    source: str = "CONTROL_UNIVERSE_SEED_2026"


class ControlMetaSpec(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    ticker: TickerStr
    control_group: str = "CONTROL_2026"
    event_date: str = ""
    notes: str = ""
    expected_gate_status: str | None = None
    expected_outcome_status: str | None = None
    expected_track: str | None = None
    expected_rejection_code: str | None = None
    expected_dec6_warning: bool | None = None
    expected_misread_flag: str | None = None

    @model_validator(mode="after")
    def _check_compliance_text(self) -> ControlMetaSpec:
        if self.notes:
            ensure_no_blocked_tickers_in_text(self.notes)
        return self


class HistoricalOutcomeSpec(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    da_reached: bool = False
    da_date: str | None = None
    da_timestamp_utc: datetime | None = None
    p_8k_actual: float | None = Field(default=None, gt=0.0)
    da_open_price: float | None = Field(default=None, gt=0.0)
    d_pin_actual_at_8k: float | None = Field(default=None, ge=0.0, lt=1.0)
    hours_to_da: float | None = None
    holding_days_actual: int = Field(default=5, ge=1)
    exit_5d_8d_price: float = Field(gt=0.0)
    velocity_breaker_triggered: bool = False
    simulated_session_low: float | None = Field(default=None, gt=0.0)


class ControlDealYamlEntry(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    control_meta: ControlMetaSpec
    evaluation_request: DealEvaluationRequest
    historical_outcome: HistoricalOutcomeSpec

    @model_validator(mode="before")
    @classmethod
    def _accept_nested_or_flat(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        if "evaluation_request" in data:
            return data
        if "request" in data:
            copied = dict(data)
            copied["evaluation_request"] = copied.pop("request")
            return copied
        return data

    @model_validator(mode="after")
    def _validate_consistency(self) -> ControlDealYamlEntry:
        if self.control_meta.ticker != self.evaluation_request.ticker:
            raise ValueError(
                f"control_meta.ticker ({self.control_meta.ticker}) != "
                f"evaluation_request.ticker ({self.evaluation_request.ticker})"
            )
        return self


class ControlUniverseSeedFile(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    version: str
    universe_name: str = "OCT_DEC_2026_CONTROL_UNIVERSE"
    description: str = ""
    macro_baseline: MacroBaselineSpec
    deals: tuple[ControlDealYamlEntry, ...]

    @model_validator(mode="after")
    def _validate_unique_deals(self) -> ControlUniverseSeedFile:
        seen_ids: set[str] = set()
        seen_tickers: set[str] = set()
        for entry in self.deals:
            did = entry.evaluation_request.deal_id
            tkr = entry.evaluation_request.ticker
            if did in seen_ids:
                raise ValueError(f"Duplicate deal_id in seed YAML: {did}")
            if tkr in seen_tickers:
                raise ValueError(f"Duplicate ticker in seed YAML: {tkr}")
            seen_ids.add(did)
            seen_tickers.add(tkr)
        return self


class ScorecardRow(BaseModel):
    model_config = ConfigDict(frozen=True)

    deal_id: str
    ticker: TickerStr
    target_name: str | None = None
    acquirer_name: str | None = None
    gics_sector: str | None = None
    control_group: str
    source_outlet: str
    source_tier: Literal["TIER_1", "BLOCKED", "NON_TIER_1"]
    track: DealTrack | None = None
    gate_status: GateStatus
    outcome_status: OutcomeStatus
    rejection_code: str | None = None
    rejection_reason: str | None = None
    misread_type: MisreadType = MisreadType.NONE
    misread_flag: MisreadFlag = MisreadFlag.NONE
    dec6_adverse_selection_warning: bool = False
    c_settlement_float_stripped_usd: float = 0.0
    nd_strict_usd: float | None = None
    n_dil: float | None = None
    p_if_eqv: float | None = None
    p_if_ev: float | None = None
    p_unaffected: float | None = None
    p_live: float | None = None
    p_adj: float | None = None
    d_pin: float | None = None
    p_pin: float | None = None
    p_break: float | None = None
    l1_final: float | None = None
    l2_final: float | None = None
    l3_final: float | None = None
    p_star_spot: float | None = None
    p_star_l1: float | None = None
    c_max_usd: float
    fill_status: Literal[
        "FILLED",
        "UNFILLED_ABOVE_L1",
        "SKIPPED",
        "REJECTED",
        "TAKE_UNDER",
        "WARNING_UNCONFIRMED",
    ]
    filled_tranches: tuple[str, ...] = ()
    avg_entry_price: float | None = None
    exit_price: float | None = None
    filled_shares: int = 0
    deployed_capital_usd: float = 0.0
    hold_trading_days: float = 0.0
    realized_pnl_usd: float = 0.0
    realized_return_pct: float | None = None
    expected_ev_usd: float = 0.0
    counterfactual_pnl_usd: float = 0.0
    sgov_benchmark_usd: float = 0.0
    ev_vs_sgov_usd: float = 0.0
    notes: str = ""


class BacktestSummary(BaseModel):
    model_config = ConfigDict(frozen=True)

    run_id: str
    universe_name: str
    evaluated_at_utc: str
    total_deals: int
    actionable_count: int
    filled_count: int
    unfilled_count: int
    skipped_count: int
    rejected_count: int
    take_under_count: int
    warning_unconfirmed_count: int
    win_count: int
    loss_count: int
    oos_hit_rate_traded: float
    oos_hit_rate_denominator: float
    actionable_rate_denominator: float
    break_even_hit_rate: float
    break_even_hit_rate_sgov: float
    implied_break_even_p_star: float
    total_deployed_capital_usd: float
    total_realized_pnl_usd: float
    total_expected_ev_usd: float
    total_counterfactual_pnl_usd: float
    avoided_loss_vs_unfiltered_usd: float
    sgov_annual_yield_pct: float
    total_sgov_opportunity_cost_usd: float
    deployed_sgov_opportunity_cost_usd: float
    idle_sgov_carry_usd: float
    sleeve_sgov_period_carry_usd: float
    portfolio_ev_vs_sgov_usd: float
    portfolio_realized_vs_sgov_usd: float
    persisted_to_db: bool
    zero_auto_trade: Literal[True] = True


class ControlUniverseScorecard(BaseModel):
    model_config = ConfigDict(frozen=True)

    summary: BacktestSummary
    rows: tuple[ScorecardRow, ...]

    @property
    def entries(self) -> tuple[ScorecardRow, ...]:
        """Alias for rows."""
        return self.rows

    def get_row(self, ticker: str) -> ScorecardRow:
        norm = validate_ticker_allowed(ticker)
        for row in self.rows:
            if row.ticker == norm:
                return row
        raise KeyError(f"Ticker {norm!r} not found in ControlUniverseScorecard")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_control_deals_yaml(seed_path: str | Path | None = None) -> ControlUniverseSeedFile:
    """Load and strictly validate config/seed_control_deals_2026.yaml (blocking GOOG/GOOGL)."""
    target = (
        Path(seed_path).expanduser().resolve()
        if seed_path is not None
        else get_settings().seed_deals_path
    )
    if not target.exists():
        raise FileNotFoundError(f"Control universe seed YAML not found: {target}")
    raw = yaml.safe_load(target.read_text(encoding="utf-8"))
    return ControlUniverseSeedFile.model_validate(raw)


def _simulate_entry_and_pnl(
    entry: ControlDealYamlEntry,
    eval_res: GateEvaluationResult,
    cfg: RulesConfig,
) -> ScorecardRow:
    req = entry.evaluation_request
    hist = entry.historical_outcome
    meta = entry.control_meta

    f_res = eval_res.forensics_result
    c_float = f_res.c_settlement_float if f_res is not None else 0.0
    nd_strict = f_res.nd_strict if f_res is not None else None
    n_dil = f_res.n_dil if f_res is not None else None
    p_if_eqv = f_res.p_if_eqv if f_res is not None else None
    p_if_ev = f_res.p_if_ev if f_res is not None else None
    misread_flag = f_res.misread_flag if f_res is not None else MisreadFlag.NONE

    hold_td = float(hist.holding_days_actual)
    cal_days = max(1, round(hold_td * 7.0 / 5.0))
    r_f = req.macro.r_f_pct

    filled_tranches: list[str] = []
    filled_shares = 0
    deployed_capital = 0.0
    avg_entry: float | None = None
    exit_px: float | None = None
    realized_pnl = 0.0
    realized_ret_pct: float | None = None
    expected_ev = 0.0

    if eval_res.is_actionable:
        sim_low = (
            hist.simulated_session_low
            if hist.simulated_session_low is not None
            else (req.market.p_session_low if req.market.p_session_low is not None else req.market.p_live)
        )
        tranche_specs = (
            ("L1", eval_res.l1_final, eval_res.l1_shares, True),
            ("L2", eval_res.l2_final, eval_res.l2_shares, True),
            ("L3", eval_res.l3_final, eval_res.l3_shares, not hist.velocity_breaker_triggered),
        )
        total_cost = 0.0
        for name, l_px, l_sh, enabled in tranche_specs:
            if not enabled or l_px is None or l_sh is None:
                continue
            sh = int(round(l_sh))
            if sh <= 0:
                continue
            if l_px + 1e-12 >= sim_low:
                fill_px = min(req.market.p_live, l_px)
                filled_tranches.append(name)
                filled_shares += sh
                total_cost += sh * fill_px

        if filled_shares > 0:
            fill_status: Literal[
                "FILLED",
                "UNFILLED_ABOVE_L1",
                "SKIPPED",
                "REJECTED",
                "TAKE_UNDER",
                "WARNING_UNCONFIRMED",
            ] = "FILLED"
            deployed_capital = round(total_cost, 2)
            avg_entry = total_cost / filled_shares

            if hist.da_reached and hist.p_8k_actual is not None:
                da_ts = hist.da_timestamp_utc or req.eval_timestamp_utc
                d_pin_actual = (
                    hist.d_pin_actual_at_8k
                    if hist.d_pin_actual_at_8k is not None
                    else (eval_res.d_pin or 0.025)
                )
                exit_ticket = build_post_8k_exit_ticket(
                    req.ticker,
                    da_ts,
                    hist.p_8k_actual,
                    filled_shares,
                    d_pin_actual,
                    avg_entry_price=avg_entry,
                    rules=cfg,
                )
                exit_px = (
                    exit_ticket.half_1_shares * exit_ticket.half_1_price
                    + exit_ticket.half_2_shares * exit_ticket.half_2_price
                ) / filled_shares
            else:
                exit_px = hist.exit_5d_8d_price

            realized_pnl = round(filled_shares * (exit_px - avg_entry), 2)
            realized_ret_pct = round((realized_pnl / deployed_capital) * 100.0, 4)
            assert eval_res.p_max_star is not None
            assert eval_res.p_pin is not None
            assert eval_res.p_break is not None
            expected_exit = (
                eval_res.p_max_star * eval_res.p_pin
                + (1.0 - eval_res.p_max_star) * eval_res.p_break
            )
            expected_ev = round(filled_shares * (expected_exit - avg_entry), 2)
            sgov_bench = round(deployed_capital * r_f * (cal_days / 365.0), 2)
            counterfactual_pnl = realized_pnl
        else:
            fill_status = "UNFILLED_ABOVE_L1"
            sgov_bench = round(eval_res.c_max_usd * r_f * (cal_days / 365.0), 2)
            cf_shares = math.floor(eval_res.c_max_usd / req.market.p_live)
            counterfactual_pnl = round(cf_shares * (hist.exit_5d_8d_price - req.market.p_live), 2)
    else:
        if eval_res.gate_status == GateStatus.SKIPPED_MARKET_LOW:
            fill_status = "SKIPPED"
        elif eval_res.gate_status == GateStatus.WARNING_ACK_REQUIRED:
            fill_status = "WARNING_UNCONFIRMED"
        elif eval_res.outcome_status == OutcomeStatus.TAKE_UNDER:
            fill_status = "TAKE_UNDER"
        else:
            fill_status = "REJECTED"

        sgov_bench = round(eval_res.c_max_usd * r_f * (cal_days / 365.0), 2)
        cf_shares = math.floor(eval_res.c_max_usd / req.market.p_live)
        counterfactual_pnl = round(cf_shares * (hist.exit_5d_8d_price - req.market.p_live), 2)

    ev_vs_sgov = round(expected_ev - sgov_bench, 2) if fill_status == "FILLED" else 0.0

    return ScorecardRow(
        deal_id=eval_res.deal_id,
        ticker=eval_res.ticker,
        target_name=eval_res.target_name,
        acquirer_name=eval_res.acquirer_name,
        gics_sector=eval_res.gics_sector,
        control_group=meta.control_group,
        source_outlet=eval_res.source_outlet,
        source_tier=eval_res.source_tier,
        track=eval_res.track,
        gate_status=eval_res.gate_status,
        outcome_status=eval_res.outcome_status,
        rejection_code=eval_res.rejection_code,
        rejection_reason=eval_res.rejection_reason,
        misread_type=eval_res.misread_type,
        misread_flag=misread_flag,
        dec6_adverse_selection_warning=eval_res.dec6_guard.warning_triggered,
        c_settlement_float_stripped_usd=c_float,
        nd_strict_usd=nd_strict,
        n_dil=n_dil,
        p_if_eqv=p_if_eqv,
        p_if_ev=p_if_ev,
        p_unaffected=eval_res.p_unaffected,
        p_live=eval_res.p_live,
        p_adj=eval_res.p_adj,
        d_pin=eval_res.d_pin,
        p_pin=eval_res.p_pin,
        p_break=eval_res.p_break,
        l1_final=eval_res.l1_final,
        l2_final=eval_res.l2_final,
        l3_final=eval_res.l3_final,
        p_star_spot=eval_res.p_star_spot,
        p_star_l1=eval_res.p_star_l1,
        c_max_usd=eval_res.c_max_usd,
        fill_status=fill_status,
        filled_tranches=tuple(filled_tranches),
        avg_entry_price=round(avg_entry, 6) if avg_entry is not None else None,
        exit_price=round(exit_px, 6) if exit_px is not None else None,
        filled_shares=filled_shares,
        deployed_capital_usd=deployed_capital,
        hold_trading_days=hold_td,
        realized_pnl_usd=realized_pnl,
        realized_return_pct=realized_ret_pct,
        expected_ev_usd=expected_ev,
        counterfactual_pnl_usd=counterfactual_pnl,
        sgov_benchmark_usd=sgov_bench,
        ev_vs_sgov_usd=ev_vs_sgov,
        notes=meta.notes,
    )


def _compute_summary(
    *,
    run_id: str,
    universe_name: str,
    rows: tuple[ScorecardRow, ...],
    sgov_yield: float,
    period_td: int,
    persisted: bool,
    cfg: RulesConfig,
) -> BacktestSummary:
    total = len(rows)
    actionable = sum(1 for r in rows if r.gate_status == GateStatus.PASS)
    filled_rows = [r for r in rows if r.fill_status == "FILLED"]
    filled_count = len(filled_rows)
    unfilled_count = sum(1 for r in rows if r.fill_status == "UNFILLED_ABOVE_L1")
    skipped_count = sum(1 for r in rows if r.gate_status == GateStatus.SKIPPED_MARKET_LOW)
    warning_count = sum(1 for r in rows if r.gate_status == GateStatus.WARNING_ACK_REQUIRED)
    take_under_count = sum(1 for r in rows if r.outcome_status == OutcomeStatus.TAKE_UNDER)
    rejected_count = sum(1 for r in rows if r.gate_status == GateStatus.REJECTED)

    wins = [r for r in filled_rows if r.realized_pnl_usd > 0.0]
    losses = [r for r in filled_rows if r.realized_pnl_usd <= 0.0]
    win_count = len(wins)
    loss_count = len(losses)

    oos_hit_traded = (win_count / filled_count) if filled_count > 0 else 0.0
    oos_hit_denom = (win_count / total) if total > 0 else 0.0
    actionable_denom = (actionable / total) if total > 0 else 0.0

    # Closed-form weighted implied p* at entry across filled trades
    num_pstar = 0.0
    den_pstar = 0.0
    for r in filled_rows:
        if r.avg_entry_price is not None and r.p_pin is not None and r.p_break is not None and r.p_pin > r.p_break:
            num_pstar += r.filled_shares * (r.avg_entry_price - r.p_break)
            den_pstar += r.filled_shares * (r.p_pin - r.p_break)
    implied_be_pstar = (num_pstar / den_pstar) if den_pstar > 0.0 else 0.0

    if win_count > 0 and loss_count > 0:
        avg_win = sum(r.realized_pnl_usd for r in wins) / win_count
        avg_loss_abs = sum(abs(r.realized_pnl_usd) for r in losses) / loss_count
        be_hit = avg_loss_abs / (avg_win + avg_loss_abs)
        avg_sgov_opp = sum(r.sgov_benchmark_usd for r in filled_rows) / filled_count
        be_hit_sgov = (avg_loss_abs + avg_sgov_opp) / (avg_win + avg_loss_abs)
    else:
        be_hit = implied_be_pstar
        be_hit_sgov = implied_be_pstar

    total_deployed = round(sum(r.deployed_capital_usd for r in rows), 2)
    total_realized = round(sum(r.realized_pnl_usd for r in rows), 2)
    total_ev = round(sum(r.expected_ev_usd for r in rows), 2)
    total_cf = round(sum(r.counterfactual_pnl_usd for r in rows), 2)
    avoided_loss = round(total_realized - total_cf, 2)

    deployed_sgov = round(sum(r.sgov_benchmark_usd for r in filled_rows), 2)
    idle_sgov = round(sum(r.sgov_benchmark_usd for r in rows if r.fill_status != "FILLED"), 2)
    total_sgov = round(deployed_sgov + idle_sgov, 2)
    sleeve_carry = round(cfg.ira_sleeve_usd * sgov_yield * (period_td / 252.0), 2)

    return BacktestSummary(
        run_id=run_id,
        universe_name=universe_name,
        evaluated_at_utc=_utc_now_iso(),
        total_deals=total,
        actionable_count=actionable,
        filled_count=filled_count,
        unfilled_count=unfilled_count,
        skipped_count=skipped_count,
        rejected_count=rejected_count,
        take_under_count=take_under_count,
        warning_unconfirmed_count=warning_count,
        win_count=win_count,
        loss_count=loss_count,
        oos_hit_rate_traded=round(oos_hit_traded, 6),
        oos_hit_rate_denominator=round(oos_hit_denom, 6),
        actionable_rate_denominator=round(actionable_denom, 6),
        break_even_hit_rate=round(be_hit, 6),
        break_even_hit_rate_sgov=round(be_hit_sgov, 6),
        implied_break_even_p_star=round(implied_be_pstar, 6),
        total_deployed_capital_usd=total_deployed,
        total_realized_pnl_usd=total_realized,
        total_expected_ev_usd=total_ev,
        total_counterfactual_pnl_usd=total_cf,
        avoided_loss_vs_unfiltered_usd=avoided_loss,
        sgov_annual_yield_pct=sgov_yield,
        total_sgov_opportunity_cost_usd=total_sgov,
        deployed_sgov_opportunity_cost_usd=deployed_sgov,
        idle_sgov_carry_usd=idle_sgov,
        sleeve_sgov_period_carry_usd=sleeve_carry,
        portfolio_ev_vs_sgov_usd=round(total_ev - deployed_sgov, 2),
        portfolio_realized_vs_sgov_usd=round(total_realized - deployed_sgov, 2),
        persisted_to_db=persisted,
        zero_auto_trade=True,
    )


def _persist_backtest_rows(
    *,
    run_id: str,
    seed: ControlUniverseSeedFile,
    eval_results: list[GateEvaluationResult],
    rows: list[ScorecardRow],
    db_path: str | Path | None,
    cfg: RulesConfig,
) -> None:
    init_db(db_path)
    with session_scope(db_path) as session:
        for eval_res in eval_results:
            persist_gate_evaluation(eval_res, session)
            if eval_res.forensics_result is None:
                session.query(SecForensics).filter(SecForensics.deal_id == eval_res.deal_id).delete()

        # Idempotent replace of BacktestLedger rows for run_id
        session.query(BacktestLedger).filter(BacktestLedger.run_id == run_id).delete()
        now_iso = _utc_now_iso()
        for row in rows:
            note_payload = json.dumps(
                {
                    "notes": row.notes,
                    "fill_status": row.fill_status,
                    "filled_tranches": list(row.filled_tranches),
                    "filled_shares": row.filled_shares,
                    "avg_entry_price": row.avg_entry_price,
                    "exit_price": row.exit_price,
                    "counterfactual_pnl_usd": row.counterfactual_pnl_usd,
                    "c_settlement_float_stripped_usd": row.c_settlement_float_stripped_usd,
                    "dec6_adverse_selection_warning": row.dec6_adverse_selection_warning,
                    "misread_flag": row.misread_flag.value,
                },
                sort_keys=True,
            )
            session.add(
                BacktestLedger(
                    run_id=run_id,
                    ticker=row.ticker,
                    deal_id=row.deal_id,
                    control_group=row.control_group,
                    track=row.track.value if row.track is not None else None,
                    gate_status=row.gate_status.value,
                    rejection_reason=row.rejection_code or row.rejection_reason,
                    fill_status=row.fill_status,
                    l1_final=row.l1_final,
                    d_pin=row.d_pin,
                    p_star_l1=row.p_star_l1,
                    realized_pnl_usd=row.realized_pnl_usd,
                    expected_ev_usd=row.expected_ev_usd,
                    sgov_benchmark_usd=row.sgov_benchmark_usd,
                    notes=note_payload,
                    recorded_at=now_iso,
                )
            )

        # Upsert 1 baseline MacroSnapshot row so repeated seeds never bloat macro_snapshots
        mb = seed.macro_baseline
        stress = evaluate_macro_stress(
            vix=mb.vix,
            hy_oas_5d_chg_bps=mb.hy_oas_5d_chg_bps,
            hy_oas_pct=mb.hy_oas_pct,
            dtb3_pct=mb.dtb3_pct,
            dff_pct=mb.dff_pct,
            rules=cfg,
        )
        existing_macro = (
            session.query(MacroSnapshot)
            .filter(MacroSnapshot.source == mb.source)
            .order_by(MacroSnapshot.snapshot_id.desc())
            .first()
        )
        if existing_macro is None:
            session.add(
                MacroSnapshot(
                    vix=mb.vix,
                    hy_oas_pct=mb.hy_oas_pct,
                    hy_oas_5d_chg_bps=mb.hy_oas_5d_chg_bps,
                    dtb3_pct=mb.dtb3_pct,
                    dff_pct=mb.dff_pct,
                    stress_active=stress.stress_active,
                    c_max_usd=stress.c_max_usd,
                    delta_d_stress=stress.delta_d_stress,
                    source=mb.source,
                    fetched_at=now_iso,
                )
            )
        else:
            existing_macro.vix = mb.vix
            existing_macro.hy_oas_pct = mb.hy_oas_pct
            existing_macro.hy_oas_5d_chg_bps = mb.hy_oas_5d_chg_bps
            existing_macro.dtb3_pct = mb.dtb3_pct
            existing_macro.dff_pct = mb.dff_pct
            existing_macro.stress_active = stress.stress_active
            existing_macro.c_max_usd = stress.c_max_usd
            existing_macro.delta_d_stress = stress.delta_d_stress
            existing_macro.fetched_at = now_iso


def _parse_enum_or_default(enum_cls: type[Any], raw: str | None, default: Any) -> Any:
    if raw is None:
        return default
    try:
        return enum_cls(raw)
    except (ValueError, TypeError):
        return default


_GATE_TO_DEFAULT_OUTCOME: dict[GateStatus, OutcomeStatus] = {
    GateStatus.PASS: OutcomeStatus.ACTIONABLE,
    GateStatus.SKIPPED_MARKET_LOW: OutcomeStatus.SKIPPED,
    GateStatus.WARNING_ACK_REQUIRED: OutcomeStatus.WARNING_UNCONFIRMED,
    GateStatus.REJECTED: OutcomeStatus.REJECTED,
}


def run_control_universe_backtest(
    *,
    seed_path: str | Path | None = None,
    db_path: str | Path | None = None,
    run_id: str = "control_2026_run",
    persist: bool = True,
    include_live_deals: bool = False,
    rules: RulesConfig | None = None,
) -> ControlUniverseScorecard:
    """Evaluate all 17 Oct–Dec 2026 control setups deterministically (zero ticker special-casing)."""
    cfg = rules or get_rules()
    seed = load_control_deals_yaml(seed_path)

    eval_results: list[GateEvaluationResult] = []
    rows: list[ScorecardRow] = []

    for entry in seed.deals:
        eval_res = evaluate_deal(entry.evaluation_request, rules=cfg)
        eval_results.append(eval_res)
        rows.append(_simulate_entry_and_pnl(entry, eval_res, cfg))

    if include_live_deals:
        # Optional read-only merge of persisted live terminal deals not in control seed
        control_ids = {r.deal_id for r in rows}
        init_db(db_path)
        with session_scope(db_path) as session:
            live_deals = session.query(Deal).filter(~Deal.deal_id.in_(control_ids)).all()
            for d in live_deals:
                if d.gate_status == "EVALUATED":
                    # Skip un-evaluated schema-default Deal stub rows so they do not pollute denominator counts.
                    continue
                parsed_track = _parse_enum_or_default(DealTrack, d.track, None)
                parsed_gate_status = _parse_enum_or_default(
                    GateStatus, d.gate_status, GateStatus.REJECTED
                )
                parsed_outcome_status = _parse_enum_or_default(
                    OutcomeStatus,
                    d.outcome_status,
                    _GATE_TO_DEFAULT_OUTCOME[parsed_gate_status],
                )
                parsed_misread_type = _parse_enum_or_default(
                    MisreadType, d.misread_type, MisreadType.NONE
                )
                rows.append(
                    ScorecardRow(
                        deal_id=d.deal_id,
                        ticker=d.ticker,
                        target_name=d.target_name,
                        acquirer_name=d.acquirer_name,
                        gics_sector=d.gics_sector,
                        control_group="LIVE_TERMINAL",
                        source_outlet=d.source_outlet or "UNKNOWN",
                        source_tier=(
                            d.source_tier
                            if d.source_tier in {"TIER_1", "BLOCKED", "NON_TIER_1"}
                            else "NON_TIER_1"
                        ),
                        track=parsed_track,
                        gate_status=parsed_gate_status,
                        outcome_status=parsed_outcome_status,
                        rejection_code=d.rejection_code,
                        rejection_reason=d.rejection_reason,
                        misread_type=parsed_misread_type,
                        dec6_adverse_selection_warning=bool(d.adverse_selection_warning),
                        p_unaffected=d.p_unaffected,
                        p_live=d.p_live,
                        p_adj=d.p_adj,
                        d_pin=d.d_pin,
                        p_pin=d.p_pin,
                        p_break=d.p_break,
                        l1_final=d.l1_final,
                        l2_final=d.l2_final,
                        l3_final=d.l3_final,
                        p_star_spot=d.p_star_spot,
                        p_star_l1=d.p_star_l1,
                        c_max_usd=d.c_max_usd or cfg.c_max_normal_usd,
                        fill_status=(
                            "SKIPPED"
                            if parsed_gate_status == GateStatus.SKIPPED_MARKET_LOW
                            else (
                                "WARNING_UNCONFIRMED"
                                if parsed_gate_status == GateStatus.WARNING_ACK_REQUIRED
                                else (
                                    "TAKE_UNDER"
                                    if parsed_outcome_status == OutcomeStatus.TAKE_UNDER
                                    else (
                                        "UNFILLED_ABOVE_L1"
                                        if parsed_gate_status == GateStatus.PASS
                                        else "REJECTED"
                                    )
                                )
                            )
                        ),
                        notes="Live terminal evaluation",
                    )
                )

    if persist:
        _persist_backtest_rows(
            run_id=run_id,
            seed=seed,
            eval_results=eval_results,
            rows=rows,
            db_path=db_path,
            cfg=cfg,
        )

    summary = _compute_summary(
        run_id=run_id,
        universe_name=seed.universe_name,
        rows=tuple(rows),
        sgov_yield=seed.macro_baseline.dtb3_pct,
        period_td=63,
        persisted=persist,
        cfg=cfg,
    )
    return ControlUniverseScorecard(summary=summary, rows=tuple(rows))


def seed_control_universe(
    *,
    db_path: str | Path | None = None,
    seed_path: str | Path | None = None,
    run_id: str = "control_2026_seed",
    rules: RulesConfig | None = None,
) -> ControlUniverseScorecard:
    """Idempotently seed SQLite WAL with all 17 control deals, forensics, macro baseline, and ledger."""
    return run_control_universe_backtest(
        seed_path=seed_path,
        db_path=db_path,
        run_id=run_id,
        persist=True,
        include_live_deals=False,
        rules=rules,
    )


def record_live_evaluation_to_ledger(
    eval_res: GateEvaluationResult,
    *,
    db_path: str | Path | None = None,
    run_id: str = "live_terminal",
    control_group: str = "LIVE_TERMINAL",
    fill_status: str | None = None,
    realized_pnl_usd: float = 0.0,
    expected_ev_usd: float = 0.0,
    sgov_benchmark_usd: float = 0.0,
    notes: str | None = None,
) -> BacktestLedger:
    """Persist a live scoop evaluation to deals + sec_forensics + backtest_ledger for full-denominator tracking."""
    init_db(db_path)
    resolved_fill = fill_status or (
        "SKIPPED"
        if eval_res.gate_status == GateStatus.SKIPPED_MARKET_LOW
        else (
            "WARNING_UNCONFIRMED"
            if eval_res.gate_status == GateStatus.WARNING_ACK_REQUIRED
            else (
                "TAKE_UNDER"
                if eval_res.outcome_status == OutcomeStatus.TAKE_UNDER
                else ("UNFILLED_ABOVE_L1" if eval_res.is_actionable else "REJECTED")
            )
        )
    )
    with session_scope(db_path) as session:
        persist_gate_evaluation(eval_res, session)
        if eval_res.forensics_result is None:
            session.query(SecForensics).filter(SecForensics.deal_id == eval_res.deal_id).delete()

        existing = (
            session.query(BacktestLedger)
            .filter(BacktestLedger.run_id == run_id, BacktestLedger.deal_id == eval_res.deal_id)
            .first()
        )
        now_iso = _utc_now_iso()
        if existing is None:
            row = BacktestLedger(
                run_id=run_id,
                ticker=eval_res.ticker,
                deal_id=eval_res.deal_id,
                control_group=control_group,
                track=eval_res.track.value if eval_res.track is not None else None,
                gate_status=eval_res.gate_status.value,
                rejection_reason=eval_res.rejection_code or eval_res.rejection_reason,
                fill_status=resolved_fill,
                l1_final=eval_res.l1_final,
                d_pin=eval_res.d_pin,
                p_star_l1=eval_res.p_star_l1,
                realized_pnl_usd=realized_pnl_usd,
                expected_ev_usd=expected_ev_usd,
                sgov_benchmark_usd=sgov_benchmark_usd,
                notes=notes or eval_res.headline,
                recorded_at=now_iso,
            )
            session.add(row)
        else:
            existing.ticker = eval_res.ticker
            existing.control_group = control_group
            existing.track = eval_res.track.value if eval_res.track is not None else None
            existing.gate_status = eval_res.gate_status.value
            existing.rejection_reason = eval_res.rejection_code or eval_res.rejection_reason
            existing.fill_status = resolved_fill
            existing.l1_final = eval_res.l1_final
            existing.d_pin = eval_res.d_pin
            existing.p_star_l1 = eval_res.p_star_l1
            existing.realized_pnl_usd = realized_pnl_usd
            existing.expected_ev_usd = expected_ev_usd
            existing.sgov_benchmark_usd = sgov_benchmark_usd
            existing.notes = notes or eval_res.headline
            existing.recorded_at = now_iso
            row = existing
        session.flush()
        return row


def _format_scorecard_table(scorecard: ControlUniverseScorecard) -> str:
    s = scorecard.summary
    lines = [
        f"Arb Cannon v2.0 — {s.universe_name} (run_id={s.run_id}, total={s.total_deals})",
        f"{'Ticker':<6} {'Group':<26} {'Status':<18} {'Track':<9} {'d_pin':>8} {'L1':>9} {'Fill':<12} {'Realized':>12}",
        "-" * 106,
    ]
    for r in scorecard.rows:
        dpin_s = f"{r.d_pin:.2%}" if r.d_pin is not None else "-"
        l1_s = f"${r.l1_final:.2f}" if r.l1_final is not None else "-"
        trk_s = r.track.value if r.track is not None else "-"
        lines.append(
            f"{r.ticker:<6} {r.control_group:<26} {r.gate_status.value:<18} {trk_s:<9} "
            f"{dpin_s:>8} {l1_s:>9} {r.fill_status:<12} ${r.realized_pnl_usd:>10,.2f}"
        )
    lines.append("-" * 106)
    lines.append(
        f"Filled={s.filled_count} | Skipped={s.skipped_count} | Rejected={s.rejected_count} | "
        f"OOS Hit={s.oos_hit_rate_traded:.2%} ({s.win_count}W/{s.loss_count}L) | "
        f"BE Hit={s.break_even_hit_rate:.2%} | Realized=${s.total_realized_pnl_usd:,.2f} | "
        f"EV=${s.total_expected_ev_usd:,.2f} | Counterfactual=${s.total_counterfactual_pnl_usd:,.2f}"
    )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Arb Cannon v2.0 Control Universe Backtest & SQLite WAL Seeder"
    )
    parser.add_argument("--seed", action="store_true", help="Seed SQLite WAL with control universe")
    parser.add_argument("--run-id", default="control_2026_seed", help="Backtest run_id")
    parser.add_argument("--db-path", default=None, help="Override SQLite DB path")
    parser.add_argument("--seed-path", default=None, help="Override control YAML path")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Output JSON scorecard")
    args = parser.parse_args(argv)

    if args.seed:
        scorecard = seed_control_universe(
            db_path=args.db_path,
            seed_path=args.seed_path,
            run_id=args.run_id,
        )
    else:
        scorecard = run_control_universe_backtest(
            seed_path=args.seed_path,
            db_path=args.db_path,
            run_id=args.run_id,
            persist=False,
        )

    if args.as_json:
        print(scorecard.model_dump_json(indent=2))
    else:
        print(_format_scorecard_table(scorecard))
    return 0


__all__ = [
    "BacktestSummary",
    "ControlDealYamlEntry",
    "ControlMetaSpec",
    "ControlUniverseScorecard",
    "ControlUniverseSeedFile",
    "HistoricalOutcomeSpec",
    "MacroBaselineSpec",
    "ScorecardRow",
    "load_control_deals_yaml",
    "main",
    "record_live_evaluation_to_ledger",
    "run_control_universe_backtest",
    "seed_control_universe",
]

if __name__ == "__main__":
    sys.exit(main())
