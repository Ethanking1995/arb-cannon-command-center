"""Deterministic 6-gate M&A decision engine, Track 2A/2B/2C classifier, Dec 6 23/5 guard, and Gate 5A forensics."""

from __future__ import annotations

import json
import math
from datetime import datetime, time, timezone
from enum import StrEnum
from typing import Any, Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.orm import Session

from arb_cannon.config import (
    RulesConfig,
    TickerStr,
    ensure_no_blocked_tickers_in_text,
    ensure_no_blocked_tickers_in_value,
    get_rules,
)
from arb_cannon.db import Deal, SecForensics
from arb_cannon.engine.sizing_and_exits import (
    ActivePositionRef,
    ConcurrencyCheckResult,
    MacroStressState,
    PAdjResult,
    PinAndBreakResult,
    QuoteType,
    SizingAndLadderResult,
    TrackType,
    TypeIVQuoteBasis,
    check_portfolio_concurrency,
    compute_closed_form_ladders,
    compute_d_pin,
    compute_p_adj,
    compute_pin_and_break,
    compute_s_arb,
    compute_y_div_perm,
    evaluate_macro_stress,
)


class SessionWindowET(StrEnum):
    EXITS_ONLY = "EXITS_ONLY"
    DAY_2A_2B = "DAY_2A_2B"
    OVERNIGHT_PRE_SIP_2C = "OVERNIGHT_PRE_SIP_2C"
    OVERNIGHT_SIP_2C = "OVERNIGHT_SIP_2C"


class DealTrack(StrEnum):
    TRACK_2A = "TRACK_2A"
    TRACK_2B = "TRACK_2B"
    TRACK_2C = "TRACK_2C"


class GateStatus(StrEnum):
    PASS = "PASS"
    REJECTED = "REJECTED"
    SKIPPED_MARKET_LOW = "SKIPPED_MARKET_LOW"
    WARNING_ACK_REQUIRED = "WARNING_ACK_REQUIRED"


class OutcomeStatus(StrEnum):
    ACTIONABLE = "ACTIONABLE"
    REJECTED = "REJECTED"
    SKIPPED = "SKIPPED"
    TAKE_UNDER = "TAKE_UNDER"
    WARNING_UNCONFIRMED = "WARNING_UNCONFIRMED"


class MisreadType(StrEnum):
    NONE = "NONE"
    EV_VS_EQV = "EV_VS_EQV"
    FX_LAG = "FX_LAG"


class MisreadFlag(StrEnum):
    NONE = "NONE"
    ACCOUNTING_MISREAD_OPPORTUNITY = "ACCOUNTING_MISREAD_OPPORTUNITY"
    TAKE_UNDER = "TAKE_UNDER"


class ConsiderationType(StrEnum):
    ALL_CASH = "ALL_CASH"
    ALL_CASH_PLUS_CVR = "ALL_CASH_PLUS_CVR"
    STOCK = "STOCK"
    MIXED_CASH_STOCK = "MIXED_CASH_STOCK"


class QuoteBasis(StrEnum):
    PER_SHARE = "PER_SHARE"
    EQV_USD = "EQV_USD"
    EV_USD = "EV_USD"
    AMBIGUOUS_USD = "AMBIGUOUS_USD"
    RANGE_PER_SHARE = "RANGE_PER_SHARE"
    RANGE_EQV_USD = "RANGE_EQV_USD"
    RANGE_EV_USD = "RANGE_EV_USD"


class DurationTier(StrEnum):
    A = "A"
    B = "B"
    C = "C"


_OUTLET_ALIASES: dict[str, str] = {
    "WALL STREET JOURNAL": "WSJ",
    "THE WALL STREET JOURNAL": "WSJ",
    "FINANCIAL TIMES": "FT",
    "SIX AD HOC": "SIX_AD_HOC",
    "SIX AD-HOC": "SIX_AD_HOC",
    "SEC 8-K": "SEC_8K",
    "SEC 8K": "SEC_8K",
    "8-K": "SEC_8K",
    "SEC 13D": "SEC_13D",
    "13D": "SEC_13D",
    "OPTIONS FLOW": "OPTIONS_FLOW",
    "PLAINTIFF PR": "PLAINTIFF_PR",
    "PLAINTIFFS PR": "PLAINTIFF_PR",
    "PLAINTIFF'S PR": "PLAINTIFF_PR",
}

_SIGNED_8K_PHRASES: tuple[str, ...] = (
    "signed 8-k",
    "signed an 8-k",
    "item 1.01 entry into a material definitive agreement",
    "has entered into a definitive",
    "entered into a definitive merger agreement",
    "signed a definitive agreement",
)


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _normalize_outlet(outlet: str) -> str:
    cleaned = " ".join(outlet.strip().upper().split())
    if cleaned in _OUTLET_ALIASES:
        return _OUTLET_ALIASES[cleaned]
    return cleaned.replace(" ", "_").replace("-", "_")


def _parse_hhmm(hhmm: str) -> time:
    hh, mm = hhmm.split(":")
    return time(int(hh), int(mm))


class OptionTranche(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    shares: float = Field(ge=0.0)
    strike_price: float = Field(gt=0.0)


class SecForensicsInput(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    ticker: TickerStr
    cik: str | None = None
    filing_form: str | None = None
    filing_date: str | None = None
    n_basic: float = Field(gt=0.0)
    n_rsu_psu: float = Field(default=0.0, ge=0.0)
    option_tranches: tuple[OptionTranche, ...] = ()
    n_options_tsm_override: float | None = Field(default=None, ge=0.0)
    n_converts: float = Field(default=0.0, ge=0.0)
    convertible_debt_usd: float = Field(default=0.0, ge=0.0)
    fundamental_change_grid_parsed: bool = False
    n_makewhole_buf_parsed: float = Field(default=0.0, ge=0.0)
    d_par: float = Field(default=0.0, ge=0.0)
    pref_coc: float = Field(default=0.0, ge=0.0)
    nci_redeemable: float = Field(default=0.0, ge=0.0)
    l_env_lit: float = Field(default=0.0, ge=0.0)
    c_unrestricted_corp: float | None = Field(default=None, ge=0.0)
    c_total_cash_and_equivalents: float | None = Field(default=None, ge=0.0)
    c_restricted: float = Field(default=0.0, ge=0.0)
    c_settlement_float: float = Field(default=0.0, ge=0.0)
    c_custodial_funds: float = Field(default=0.0, ge=0.0)
    raw_payload: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _validate_forensics_compliance(self) -> SecForensicsInput:
        for txt in (self.cik, self.filing_form, self.filing_date):
            if txt:
                ensure_no_blocked_tickers_in_text(txt)
        if self.raw_payload:
            ensure_no_blocked_tickers_in_value(self.raw_payload)
        return self


class Gate0MarketInput(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    domicile: str = "US"
    exchange: str = "NASDAQ"
    entity_structure: str = "CORP"
    unaffected_mcap_usd: float = Field(ge=0.0)
    addv_20d_usd: float = Field(ge=0.0)
    p_unaffected: float = Field(gt=0.0)
    p_reference_close: float | None = Field(default=None, gt=0.0)
    p_live: float = Field(gt=0.0)
    p_session_low: float | None = Field(default=None, gt=0.0)
    bid_price: float | None = Field(default=None, gt=0.0)
    ask_price: float | None = Field(default=None, gt=0.0)
    bid_ask_spread_pct: float | None = Field(default=None, ge=0.0)
    depth_within_50bps_usd: float = Field(ge=0.0)
    sector_etf_now: float = Field(default=1.0, gt=0.0)
    sector_etf_unaffected: float = Field(default=1.0, gt=0.0)
    y_div_current: float = Field(default=0.0, ge=0.0, lt=1.0)
    y_div_perm_multiplier: float | None = Field(default=None, ge=0.0, le=1.0)

    @model_validator(mode="after")
    def _validate_market_compliance(self) -> Gate0MarketInput:
        for txt in (self.domicile, self.exchange, self.entity_structure):
            if txt:
                ensure_no_blocked_tickers_in_text(txt)
        return self


class Gate1WireInput(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    source_outlet: str = Field(min_length=1)
    headline: str = Field(min_length=1)
    scoop_text: str = ""
    confirms_two_way_talks: bool = True
    is_signed_8k: bool = False
    is_hostile_or_board_rejected: bool = False
    is_unilateral_activist: bool = False
    is_unanchored: bool = False

    @model_validator(mode="after")
    def _validate_no_blocked_tickers(self) -> Gate1WireInput:
        ensure_no_blocked_tickers_in_text(self.source_outlet)
        ensure_no_blocked_tickers_in_text(self.headline)
        ensure_no_blocked_tickers_in_text(self.scoop_text)
        return self


class Gate2TrackInput(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    has_near_term_phrasing: bool | None = None
    has_uncommitted_or_complex_lbo_debt: bool | None = None
    has_formal_exclusivity_pr: bool = False
    buyer_type: Literal["STRATEGIC", "PE_SPONSOR", "CONSORTIUM", "UNKNOWN"] = "STRATEGIC"
    single_buyer: bool = True
    buyer_sp_rating: str | None = None
    buyer_moodys_rating: str | None = None
    has_lbo_or_preferred_syndication: bool = False
    at_rule_6190_collar: bool | None = None
    active_human_monitoring: bool = False
    unattended_resting_bid: bool = False
    misread_type: MisreadType = MisreadType.NONE
    user_adverse_selection_confirmed: bool = False
    user_adverse_selection_rationale: str | None = None

    @model_validator(mode="after")
    def _validate_rationale_compliance(self) -> Gate2TrackInput:
        for txt in (
            self.buyer_sp_rating,
            self.buyer_moodys_rating,
            self.user_adverse_selection_rationale,
        ):
            if txt:
                ensure_no_blocked_tickers_in_text(txt)
        return self


class Gate3SolvencyInput(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    consideration_type: ConsiderationType = ConsiderationType.ALL_CASH
    is_fda_approved_commercial_biopharma_bolton: bool = False
    nominal_cvr_usd: float = Field(default=0.0, ge=0.0)
    buyer_unrestricted_cash_usd: float = Field(default=0.0, ge=0.0)
    buyer_revolver_avail_usd: float = Field(default=0.0, ge=0.0)
    buyer_debt_capacity_at_275x_usd: float = Field(default=0.0, ge=0.0)
    buyer_pf_net_debt_to_ebitda: float | None = Field(default=None, ge=0.0)
    target_ev_usd: float | None = Field(default=None, gt=0.0)


class Gate4AntitrustInput(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    is_number_1_vs_number_2_horizontal_overlap: bool = False
    horizontal_us_share: float = Field(default=0.0, ge=0.0, le=1.0)
    has_active_ftc_doj_litigation: bool = False
    has_cfius_risk: bool = False
    duration_tier: DurationTier = DurationTier.B
    buyer_vote_required: Literal[0, 1] = 0


class DealValuationInput(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    quote_basis: QuoteBasis = QuoteBasis.PER_SHARE
    p_raw_per_share: float | None = Field(default=None, gt=0.0)
    headline_amount_usd: float | None = Field(default=None, gt=0.0)
    v_low: float | None = Field(default=None, gt=0.0)
    v_high: float | None = Field(default=None, gt=0.0)

    @model_validator(mode="after")
    def _validate_bounds(self) -> DealValuationInput:
        if self.v_low is not None and self.v_high is not None and self.v_high < self.v_low:
            raise ValueError(f"v_high ({self.v_high}) must be >= v_low ({self.v_low})")
        return self


class MacroContextInput(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    vix: float = Field(ge=0.0)
    hy_oas_pct: float = Field(ge=0.0, lt=1.0)
    hy_oas_5d_chg_bps: float = 0.0
    r_f_pct: float = Field(ge=0.0, lt=1.0)


class DealEvaluationRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    deal_id: str = Field(min_length=1, max_length=64)
    ticker: TickerStr
    target_name: str | None = None
    acquirer_name: str | None = None
    gics_sector: str | None = None
    financing_group: str | None = None
    scoop_timestamp_utc: datetime
    eval_timestamp_utc: datetime
    market: Gate0MarketInput
    wire: Gate1WireInput
    track_input: Gate2TrackInput
    solvency: Gate3SolvencyInput
    antitrust: Gate4AntitrustInput
    valuation: DealValuationInput
    forensics: SecForensicsInput | None = None
    macro: MacroContextInput
    active_positions: tuple[ActivePositionRef, ...] = ()
    clean_nw_usd: float | None = Field(default=None, gt=0.0)
    require_immediate_fill: bool = False

    @model_validator(mode="after")
    def _validate_cross_fields(self) -> DealEvaluationRequest:
        if self.forensics is not None and self.forensics.ticker != self.ticker:
            raise ValueError(
                f"forensics.ticker ({self.forensics.ticker}) must match deal ticker ({self.ticker})"
            )
        for txt in (self.target_name, self.acquirer_name, self.gics_sector, self.financing_group):
            if txt:
                ensure_no_blocked_tickers_in_text(txt)

        if not self.wire.is_unanchored:
            qb = self.valuation.quote_basis
            if qb == QuoteBasis.PER_SHARE and self.valuation.p_raw_per_share is None:
                raise ValueError("p_raw_per_share is required when quote_basis == PER_SHARE")
            if qb in {QuoteBasis.EQV_USD, QuoteBasis.EV_USD, QuoteBasis.AMBIGUOUS_USD}:
                if self.valuation.headline_amount_usd is None:
                    raise ValueError(f"headline_amount_usd is required when quote_basis == {qb.value}")
            if qb in {QuoteBasis.RANGE_PER_SHARE, QuoteBasis.RANGE_EQV_USD, QuoteBasis.RANGE_EV_USD}:
                if self.valuation.v_low is None or self.valuation.v_high is None:
                    raise ValueError(f"v_low and v_high are required when quote_basis == {qb.value}")
        return self


class GateStepResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    gate: Literal[
        "GATE_0",
        "GATE_1",
        "GATE_2",
        "DEC6_23_5",
        "GATE_3",
        "GATE_4",
        "GATE_5A",
        "GATE_5B",
        "GATE_5C",
    ]
    passed: bool
    code: str
    detail: str
    metrics: dict[str, Any] = Field(default_factory=dict)


class Gate5AForensicsResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    ticker: TickerStr
    cik: str | None
    filing_form: str | None
    filing_date: str | None
    n_basic: float
    n_rsu_psu: float
    n_options_tsm: float
    n_converts: float
    n_makewhole_buf: float
    n_dil: float
    makewhole_guard_applied: bool
    d_par: float
    pref_coc: float
    nci_redeemable: float
    l_env_lit: float
    c_unrestricted_corp: float
    c_restricted: float
    c_settlement_float: float
    c_custodial_funds: float
    total_stripped_cash: float
    nd_strict: float
    p_if_eqv: float | None
    p_if_ev: float | None
    m0_per_dil_share: float
    selected_valuation_type: Literal["TYPE_I", "TYPE_II", "TYPE_III", "TYPE_IV"] | None
    selected_anchor_basis: Literal[
        "PER_SHARE", "EQV", "EV", "V25_PER_SHARE", "V25_EQV", "V25_EV"
    ] | None
    misread_flag: MisreadFlag
    effective_misread_type: MisreadType
    raw_json: dict[str, Any]


class Dec6AdverseSelectionResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    warning_triggered: bool
    warning_code: str | None
    post_dec6_sip_cutoff: bool
    in_2100_0400_et_window: bool
    is_track_2c: bool
    misread_type: MisreadType
    user_confirmed: bool
    user_rationale: str | None
    blocks_ticket_finalization: bool


class GateEvaluationResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    deal_id: str
    ticker: TickerStr
    target_name: str | None
    acquirer_name: str | None
    gics_sector: str | None
    source_outlet: str
    source_tier: Literal["TIER_1", "BLOCKED", "NON_TIER_1"]
    headline: str
    scoop_timestamp_utc: str
    eval_timestamp_utc: str
    eval_time_et: str
    session_window_et: SessionWindowET
    zero_unattended_resting_bids: bool
    hitl_single_shot_only: Literal[True] = True
    zero_auto_trade: Literal[True] = True
    track: DealTrack | None
    clock_td: int | None
    p_max_star: float | None
    gate_status: GateStatus
    outcome_status: OutcomeStatus
    is_actionable: bool
    rejection_code: str | None
    rejection_reason: str | None
    misread_type: MisreadType
    dec6_guard: Dec6AdverseSelectionResult
    forensics_result: Gate5AForensicsResult | None
    macro_stress_active: bool
    c_max_usd: float
    delta_d_stress: float
    p_unaffected: float
    p_live: float
    p_adj: float | None
    d_pin: float | None
    p_pin: float | None
    p_break: float | None
    l1_final: float | None
    l2_final: float | None
    l3_final: float | None
    l1_usd: float | None
    l2_usd: float | None
    l3_usd: float | None
    l1_shares: float | None
    l2_shares: float | None
    l3_shares: float | None
    p_star_spot: float | None
    p_star_l1: float | None
    spot_above_l1: bool | None
    hitl_ticket_text: str | None = None
    gate_steps: tuple[GateStepResult, ...]

    def to_deal_orm_kwargs(self) -> dict[str, Any]:
        """Return exact column mapping for arb_cannon.db.Deal."""
        return {
            "deal_id": self.deal_id,
            "ticker": self.ticker,
            "target_name": self.target_name,
            "acquirer_name": self.acquirer_name,
            "gics_sector": self.gics_sector,
            "source_outlet": self.source_outlet,
            "source_tier": self.source_tier,
            "headline": self.headline,
            "scoop_timestamp_utc": self.scoop_timestamp_utc,
            "eval_timestamp_utc": self.eval_timestamp_utc,
            "track": self.track.value if self.track is not None else None,
            "gate_status": self.gate_status.value,
            "rejection_code": self.rejection_code,
            "rejection_reason": self.rejection_reason,
            "outcome_status": self.outcome_status.value,
            "misread_type": self.misread_type.value,
            "adverse_selection_warning": self.dec6_guard.warning_triggered,
            "p_unaffected": self.p_unaffected,
            "p_live": self.p_live,
            "p_adj": self.p_adj,
            "p_pin": self.p_pin,
            "p_break": self.p_break,
            "d_pin": self.d_pin,
            "l1_final": self.l1_final,
            "l2_final": self.l2_final,
            "l3_final": self.l3_final,
            "p_star_spot": self.p_star_spot,
            "p_star_l1": self.p_star_l1,
            "c_max_usd": self.c_max_usd,
            "payload_json": self.model_dump_json(),
        }

    def to_sec_forensics_orm_kwargs(self) -> dict[str, Any] | None:
        """Return exact column mapping for arb_cannon.db.SecForensics if forensics evaluated."""
        f = self.forensics_result
        if f is None:
            return None
        return {
            "deal_id": self.deal_id,
            "ticker": f.ticker,
            "cik": f.cik,
            "filing_form": f.filing_form,
            "filing_date": f.filing_date,
            "n_basic": f.n_basic,
            "n_rsu_psu": f.n_rsu_psu,
            "n_options_tsm": f.n_options_tsm,
            "n_converts": f.n_converts,
            "n_makewhole_buf": f.n_makewhole_buf,
            "n_dil": f.n_dil,
            "makewhole_guard_applied": f.makewhole_guard_applied,
            "d_par": f.d_par,
            "pref_coc": f.pref_coc,
            "nci_redeemable": f.nci_redeemable,
            "l_env_lit": f.l_env_lit,
            "c_unrestricted_corp": f.c_unrestricted_corp,
            "c_restricted": f.c_restricted,
            "c_settlement_float": f.c_settlement_float,
            "c_custodial_funds": f.c_custodial_funds,
            "nd_strict": f.nd_strict,
            "p_if_eqv": f.p_if_eqv,
            "p_if_ev": f.p_if_ev,
            "misread_flag": f.misread_flag.value,
            "raw_json": json.dumps(f.raw_json, sort_keys=True),
        }


def classify_et_session(
    eval_ts_utc: datetime,
    rules: RulesConfig | None = None,
) -> tuple[SessionWindowET, datetime]:
    """Classify UTC timestamp into one of 4 disjoint America/New_York trading windows."""
    cfg = rules or get_rules()
    utc_dt = _ensure_utc(eval_ts_utc)
    et_dt = utc_dt.astimezone(ZoneInfo(cfg.gate0.timezone))
    t = et_dt.time()

    sw = cfg.gate0.session_windows_et
    exits_start = _parse_hhmm(sw.exits_only_start)
    exits_end = _parse_hhmm(sw.exits_only_end)
    day_start = _parse_hhmm(sw.track_2a_2b_buy_start)
    day_end = _parse_hhmm(sw.track_2a_2b_buy_end)
    pre_sip_start = _parse_hhmm(sw.track_2c_pre_sip_start)
    pre_sip_end = _parse_hhmm(sw.track_2c_pre_sip_end)

    if exits_start <= t < exits_end:
        return SessionWindowET.EXITS_ONLY, et_dt
    if day_start <= t < day_end:
        return SessionWindowET.DAY_2A_2B, et_dt
    if pre_sip_start <= t < pre_sip_end:
        return SessionWindowET.OVERNIGHT_PRE_SIP_2C, et_dt
    return SessionWindowET.OVERNIGHT_SIP_2C, et_dt


def evaluate_gate0(
    market: Gate0MarketInput,
    eval_ts_utc: datetime,
    *,
    unattended_resting_bid: bool = False,
    rules: RulesConfig | None = None,
) -> tuple[GateStepResult, SessionWindowET, datetime, float]:
    """Evaluate Gate 0: domicile, exchange, structure, M_0, ADDV, spread, depth, session, collar."""
    cfg = rules or get_rules()
    g0 = cfg.gate0
    session_window, et_dt = classify_et_session(eval_ts_utc, cfg)

    p_ref = market.p_reference_close if market.p_reference_close is not None else market.p_unaffected
    collar_pct = (market.p_live - p_ref) / p_ref

    dom = market.domicile.strip().upper()
    exch = market.exchange.strip().upper()
    struct = market.entity_structure.strip().upper()

    if market.bid_price is not None and market.ask_price is not None:
        if market.ask_price < market.bid_price:
            spread_pct = float("inf")
        else:
            mid = 0.5 * (market.bid_price + market.ask_price)
            spread_pct = (market.ask_price - market.bid_price) / mid
    else:
        spread_pct = market.bid_ask_spread_pct if market.bid_ask_spread_pct is not None else float("inf")

    metrics: dict[str, Any] = {
        "domicile": dom,
        "exchange": exch,
        "entity_structure": struct,
        "unaffected_mcap_usd": market.unaffected_mcap_usd,
        "addv_20d_usd": market.addv_20d_usd,
        "spread_pct": spread_pct if math.isfinite(spread_pct) else None,
        "depth_within_50bps_usd": market.depth_within_50bps_usd,
        "session_window_et": session_window.value,
        "eval_time_et": et_dt.isoformat(),
        "collar_pct": collar_pct,
    }

    def _fail(code: str, detail: str) -> tuple[GateStepResult, SessionWindowET, datetime, float]:
        return (
            GateStepResult(gate="GATE_0", passed=False, code=code, detail=detail, metrics=metrics),
            session_window,
            et_dt,
            collar_pct,
        )

    if dom not in g0.allowed_domiciles:
        return _fail("G0_DOMICILE_REJECTED", f"Domicile '{dom}' is not in {g0.allowed_domiciles}.")
    if exch not in g0.allowed_exchanges:
        return _fail("G0_EXCHANGE_REJECTED", f"Exchange '{exch}' is not in {g0.allowed_exchanges}.")
    if struct in g0.rejected_structures:
        return _fail("G0_STRUCTURE_REJECTED", f"Entity structure '{struct}' is prohibited.")
    if market.unaffected_mcap_usd < g0.min_mcap_usd:
        return _fail(
            "G0_MCAP_BELOW_MIN",
            f"Unaffected MCap ${market.unaffected_mcap_usd:,.0f} < ${g0.min_mcap_usd:,.0f}.",
        )
    if market.addv_20d_usd < g0.min_addv_usd:
        return _fail(
            "G0_ADDV_BELOW_MIN",
            f"20d ADDV ${market.addv_20d_usd:,.0f} < ${g0.min_addv_usd:,.0f}.",
        )
    if not math.isfinite(spread_pct):
        return _fail("G0_INVALID_QUOTE", "Missing or inverted bid/ask quote.")
    if spread_pct > g0.max_spread_pct + 1e-12:
        return _fail(
            "G0_SPREAD_EXCEEDS_MAX",
            f"Bid-ask spread {spread_pct:.4%} > {g0.max_spread_pct:.4%}.",
        )
    if market.depth_within_50bps_usd < g0.min_depth_usd:
        return _fail(
            "G0_DEPTH_BELOW_MIN",
            f"Order book depth ${market.depth_within_50bps_usd:,.0f} < ${g0.min_depth_usd:,.0f}.",
        )
    if session_window == SessionWindowET.EXITS_ONLY:
        return _fail(
            "G0_EXITS_ONLY_WINDOW",
            "04:00-07:00 ET window is reserved for exits/liquidations ONLY; new buys rejected.",
        )
    if session_window in {SessionWindowET.OVERNIGHT_PRE_SIP_2C, SessionWindowET.OVERNIGHT_SIP_2C}:
        if unattended_resting_bid:
            return _fail(
                "G0_ZERO_RESTING_BIDS_WINDOW",
                "Zero unattended resting bids allowed during 20:00-04:00 ET; Track 2C HITL single-shot only.",
            )
        if collar_pct > g0.max_collar_chase_pct + 1e-9:
            return _fail(
                "G0_COLLAR_CHASE_BREACH",
                f"Overnight price +{collar_pct:.2%} chases past Rule 6190 +{g0.max_collar_chase_pct:.0%} collar.",
            )

    return (
        GateStepResult(
            gate="GATE_0",
            passed=True,
            code="G0_PASS",
            detail=f"Gate 0 passed in {session_window.value} ({et_dt.strftime('%H:%M:%S %Z')}).",
            metrics=metrics,
        ),
        session_window,
        et_dt,
        collar_pct,
    )


def evaluate_gate1(
    wire: Gate1WireInput,
    rules: RulesConfig | None = None,
) -> tuple[GateStepResult, Literal["TIER_1", "BLOCKED", "NON_TIER_1"], str]:
    """Evaluate Gate 1: Tier-1 outlet verification, two-way talk check, and hard-reject filters."""
    cfg = rules or get_rules()
    g1 = cfg.gate1
    norm_outlet = _normalize_outlet(wire.source_outlet)
    text_lower = f"{wire.headline} {wire.scoop_text}".lower()

    if norm_outlet in g1.blocked_outlets:
        tier: Literal["TIER_1", "BLOCKED", "NON_TIER_1"] = "BLOCKED"
    elif norm_outlet in g1.tier1_outlets:
        tier = "TIER_1"
    else:
        tier = "NON_TIER_1"

    metrics: dict[str, Any] = {
        "normalized_outlet": norm_outlet,
        "source_tier": tier,
        "confirms_two_way_talks": wire.confirms_two_way_talks,
    }

    if tier == "BLOCKED":
        return (
            GateStepResult(
                gate="GATE_1",
                passed=False,
                code="G1_BLOCKED_SOURCE",
                detail=f"Source outlet '{norm_outlet}' is explicitly blocked.",
                metrics=metrics,
            ),
            tier,
            norm_outlet,
        )
    if tier == "NON_TIER_1":
        return (
            GateStepResult(
                gate="GATE_1",
                passed=False,
                code="G1_NON_TIER1_SOURCE",
                detail=f"Source outlet '{norm_outlet}' is not a Tier-1 primary source.",
                metrics=metrics,
            ),
            tier,
            norm_outlet,
        )
    if not wire.confirms_two_way_talks:
        return (
            GateStepResult(
                gate="GATE_1",
                passed=False,
                code="G1_NO_TWO_WAY_CONFIRMATION",
                detail="Report does not confirm two-way buyout discussions.",
                metrics=metrics,
            ),
            tier,
            norm_outlet,
        )
    if wire.is_signed_8k or any(p in text_lower for p in _SIGNED_8K_PHRASES):
        return (
            GateStepResult(
                gate="GATE_1",
                passed=False,
                code="G1_ALREADY_SIGNED_8K",
                detail="Deal is already a signed 8-K / definitive agreement (post-announcement spread).",
                metrics=metrics,
            ),
            tier,
            norm_outlet,
        )
    if wire.is_hostile_or_board_rejected:
        return (
            GateStepResult(
                gate="GATE_1",
                passed=False,
                code="G1_HOSTILE_OR_BOARD_REJECTED",
                detail="Hostile / board-rejected approach is hard-rejected.",
                metrics=metrics,
            ),
            tier,
            norm_outlet,
        )
    if wire.is_unilateral_activist:
        return (
            GateStepResult(
                gate="GATE_1",
                passed=False,
                code="G1_UNILATERAL_ACTIVIST",
                detail="Unilateral activist agitation without confirmed two-way talks is hard-rejected.",
                metrics=metrics,
            ),
            tier,
            norm_outlet,
        )
    if wire.is_unanchored:
        return (
            GateStepResult(
                gate="GATE_1",
                passed=False,
                code="G1_UNANCHORED_LEAK",
                detail="Unanchored leak without a credible valuation range/price is hard-rejected.",
                metrics=metrics,
            ),
            tier,
            norm_outlet,
        )

    return (
        GateStepResult(
            gate="GATE_1",
            passed=True,
            code="G1_PASS",
            detail=f"Tier-1 source '{norm_outlet}' confirms anchored two-way buyout talks.",
            metrics=metrics,
        ),
        tier,
        norm_outlet,
    )


def evaluate_gate3(
    solvency: Gate3SolvencyInput,
    target_ev_usd: float,
    rules: RulesConfig | None = None,
) -> GateStepResult:
    """Evaluate Gate 3: 100% upfront cash (biopharma CVR at $0.00) & >= 1.25x Target EV solvency."""
    cfg = rules or get_rules()
    g3 = cfg.gate3

    raw_capacity = (
        solvency.buyer_unrestricted_cash_usd
        + solvency.buyer_revolver_avail_usd
        + solvency.buyer_debt_capacity_at_275x_usd
    )
    pf_lev_exceeded = (
        solvency.buyer_pf_net_debt_to_ebitda is not None
        and solvency.buyer_pf_net_debt_to_ebitda > g3.max_pf_net_debt_ebitda
    )
    eligible_debt_cap = 0.0 if pf_lev_exceeded else solvency.buyer_debt_capacity_at_275x_usd
    eligible_funding = (
        solvency.buyer_unrestricted_cash_usd
        + solvency.buyer_revolver_avail_usd
        + eligible_debt_cap
    )
    required_funding = g3.solvency_ratio * target_ev_usd

    metrics: dict[str, Any] = {
        "consideration_type": solvency.consideration_type.value,
        "cvr_valued_usd": g3.cvr_valuation_usd,
        "target_ev_usd": target_ev_usd,
        "required_funding_usd": required_funding,
        "eligible_funding_usd": eligible_funding,
        "raw_funding_usd": raw_capacity,
        "buyer_pf_net_debt_to_ebitda": solvency.buyer_pf_net_debt_to_ebitda,
    }

    if solvency.consideration_type in {ConsiderationType.STOCK, ConsiderationType.MIXED_CASH_STOCK}:
        return GateStepResult(
            gate="GATE_3",
            passed=False,
            code="G3_NON_CASH_CONSIDERATION",
            detail=f"Consideration '{solvency.consideration_type.value}' violates 100% cash requirement.",
            metrics=metrics,
        )
    if (
        solvency.consideration_type == ConsiderationType.ALL_CASH_PLUS_CVR
        and not solvency.is_fda_approved_commercial_biopharma_bolton
    ):
        return GateStepResult(
            gate="GATE_3",
            passed=False,
            code="G3_INVALID_CVR_STRUCTURE",
            detail="CVRs permitted ONLY on FDA-approved commercial biopharma bolt-ons (valued at $0.00).",
            metrics=metrics,
        )
    if eligible_funding + 1e-6 < required_funding:
        if pf_lev_exceeded and raw_capacity + 1e-6 >= required_funding:
            return GateStepResult(
                gate="GATE_3",
                passed=False,
                code="G3_EXCESS_PF_LEVERAGE",
                detail=(
                    f"Buyer PF Net Debt/EBITDA ({solvency.buyer_pf_net_debt_to_ebitda:.2f}x > "
                    f"{g3.max_pf_net_debt_ebitda:.2f}x) disqualifies incremental debt capacity."
                ),
                metrics=metrics,
            )
        return GateStepResult(
            gate="GATE_3",
            passed=False,
            code="G3_INSUFFICIENT_SOLVENCY",
            detail=(
                f"Buyer funding capacity ${eligible_funding:,.0f} < "
                f"{g3.solvency_ratio:.2f}x Target EV (${required_funding:,.0f})."
            ),
            metrics=metrics,
        )

    return GateStepResult(
        gate="GATE_3",
        passed=True,
        code="G3_PASS",
        detail=(
            f"All-cash consideration (CVR=${g3.cvr_valuation_usd:.2f}) and solvency "
            f"${eligible_funding:,.0f} >= ${required_funding:,.0f}."
        ),
        metrics=metrics,
    )


def evaluate_gate4(
    antitrust: Gate4AntitrustInput,
    rules: RulesConfig | None = None,
) -> tuple[GateStepResult, float, int]:
    """Evaluate Gate 4: antitrust overlap, FTC/DOJ litigation, CFIUS risk, duration tier, buyer vote."""
    cfg = rules or get_rules()
    g4 = cfg.gate4
    t_exp = g4.duration_tiers[antitrust.duration_tier.value]
    i_buyer_vote = int(antitrust.buyer_vote_required)

    metrics: dict[str, Any] = {
        "duration_tier": antitrust.duration_tier.value,
        "t_exp_yr": t_exp,
        "i_buyer_vote": i_buyer_vote,
        "horizontal_us_share": antitrust.horizontal_us_share,
    }

    if g4.reject_hash1_vs_hash2_overlap and antitrust.is_number_1_vs_number_2_horizontal_overlap:
        return (
            GateStepResult(
                gate="GATE_4",
                passed=False,
                code="G4_ANTITRUST_1_VS_2",
                detail="#1 vs #2 US horizontal antitrust overlap is hard-rejected.",
                metrics=metrics,
            ),
            t_exp,
            i_buyer_vote,
        )
    if antitrust.horizontal_us_share > g4.max_horizontal_share + 1e-12:
        return (
            GateStepResult(
                gate="GATE_4",
                passed=False,
                code="G4_ANTITRUST_SHARE_EXCEEDED",
                detail=(
                    f"Horizontal US share {antitrust.horizontal_us_share:.1%} > "
                    f"{g4.max_horizontal_share:.0%} threshold."
                ),
                metrics=metrics,
            ),
            t_exp,
            i_buyer_vote,
        )
    if g4.reject_active_ftc_doj_litigation and antitrust.has_active_ftc_doj_litigation:
        return (
            GateStepResult(
                gate="GATE_4",
                passed=False,
                code="G4_ACTIVE_FTC_DOJ_LITIGATION",
                detail="Active FTC/DOJ subsector litigation is hard-rejected.",
                metrics=metrics,
            ),
            t_exp,
            i_buyer_vote,
        )
    if g4.reject_cfius_risk and antitrust.has_cfius_risk:
        return (
            GateStepResult(
                gate="GATE_4",
                passed=False,
                code="G4_CFIUS_RISK",
                detail="Sensitive asset + non-allied foreign buyer CFIUS risk is hard-rejected.",
                metrics=metrics,
            ),
            t_exp,
            i_buyer_vote,
        )

    return (
        GateStepResult(
            gate="GATE_4",
            passed=True,
            code="G4_PASS",
            detail=f"Antitrust/CFIUS clear; Tier {antitrust.duration_tier.value} (T_exp={t_exp:.2f} yr, buyer_vote={i_buyer_vote}).",
            metrics=metrics,
        ),
        t_exp,
        i_buyer_vote,
    )


def evaluate_gate5a_forensics(
    forensics: SecForensicsInput,
    valuation: DealValuationInput,
    market: Gate0MarketInput,
    track_input: Gate2TrackInput,
    rules: RulesConfig | None = None,
) -> tuple[Gate5AForensicsResult, GateStepResult]:
    """Compute Gate 5A diluted shares (1.5% convert guard), ND_strict float strip, and Dual EV-vs-EqV matrix."""
    cfg = rules or get_rules()
    g5a = cfg.gate5a

    if valuation.p_raw_per_share is not None:
        p_tsm_ref = valuation.p_raw_per_share
    elif (
        valuation.quote_basis == QuoteBasis.RANGE_PER_SHARE
        and valuation.v_low is not None
        and valuation.v_high is not None
    ):
        p_tsm_ref = 0.5 * (valuation.v_low + valuation.v_high)
    else:
        p_tsm_ref = market.p_live

    if forensics.option_tranches:
        n_options_tsm = sum(
            tr.shares * max(0.0, (p_tsm_ref - tr.strike_price) / p_tsm_ref)
            for tr in forensics.option_tranches
        )
    else:
        n_options_tsm = forensics.n_options_tsm_override or 0.0

    n_dil_pre_buf = (
        forensics.n_basic + forensics.n_rsu_psu + n_options_tsm + forensics.n_converts
    )
    mcap_0 = market.unaffected_mcap_usd

    if forensics.fundamental_change_grid_parsed:
        makewhole_guard_applied = False
        n_makewhole_buf = forensics.n_makewhole_buf_parsed
    elif (
        mcap_0 > 0.0
        and (forensics.convertible_debt_usd / mcap_0) > g5a.convert_debt_mcap_threshold_pct + 1e-12
    ):
        makewhole_guard_applied = True
        n_makewhole_buf = g5a.convert_makewhole_buffer_pct * n_dil_pre_buf
    else:
        makewhole_guard_applied = False
        n_makewhole_buf = 0.0

    n_dil = n_dil_pre_buf + n_makewhole_buf

    if forensics.c_unrestricted_corp is not None:
        c_unrestricted_corp = forensics.c_unrestricted_corp
    else:
        c_unrestricted_corp = max(
            0.0,
            (forensics.c_total_cash_and_equivalents or 0.0)
            - forensics.c_restricted
            - forensics.c_settlement_float
            - forensics.c_custodial_funds,
        )
    total_stripped_cash = (
        forensics.c_restricted + forensics.c_settlement_float + forensics.c_custodial_funds
    )
    nd_strict = (
        forensics.d_par
        + forensics.pref_coc
        + forensics.nci_redeemable
        + g5a.env_lit_after_tax_weight * forensics.l_env_lit
        - c_unrestricted_corp
    )

    m0_per_dil_share = (mcap_0 / n_dil) if n_dil > 0.0 else 0.0
    p_if_eqv: float | None = None
    p_if_ev: float | None = None
    selected_val_type: Literal["TYPE_I", "TYPE_II", "TYPE_III", "TYPE_IV"] | None = None
    selected_anchor: Literal["PER_SHARE", "EQV", "EV", "V25_PER_SHARE", "V25_EQV", "V25_EV"] | None = None
    misread_flag = MisreadFlag.NONE
    effective_misread_type = track_input.misread_type
    g5a_passed = True
    g5a_code = "G5A_PASS"
    g5a_detail = "Forensic N_dil, float-stripped ND_strict, and Dual EV/EqV matrix reconciled."

    if n_dil <= 0.0:
        g5a_passed = False
        g5a_code = "G5A_INVALID_SHARE_COUNT"
        g5a_detail = "Diluted share count N_dil <= 0."
    else:
        qb = valuation.quote_basis
        if qb == QuoteBasis.PER_SHARE and valuation.p_raw_per_share is not None:
            p_raw = valuation.p_raw_per_share
            p_if_eqv = p_raw
            p_if_ev = (p_raw * n_dil - nd_strict) / n_dil
            selected_val_type = "TYPE_I"
            selected_anchor = "PER_SHARE"
            if m0_per_dil_share > 0.0 and p_if_eqv < m0_per_dil_share:
                misread_flag = MisreadFlag.TAKE_UNDER
                g5a_passed = False
                g5a_code = "G5A_TAKE_UNDER"
                g5a_detail = f"P_if_EqV (${p_if_eqv:.2f}) < unaffected M0/N_dil (${m0_per_dil_share:.2f})."
        elif qb == QuoteBasis.EQV_USD and valuation.headline_amount_usd is not None:
            amt = valuation.headline_amount_usd
            p_if_eqv = amt / n_dil
            p_if_ev = (amt - nd_strict) / n_dil
            selected_val_type = "TYPE_II"
            selected_anchor = "EQV"
            if p_if_eqv < m0_per_dil_share:
                misread_flag = MisreadFlag.TAKE_UNDER
                g5a_passed = False
                g5a_code = "G5A_TAKE_UNDER"
                g5a_detail = f"P_if_EqV (${p_if_eqv:.2f}) < unaffected M0/N_dil (${m0_per_dil_share:.2f})."
            elif (nd_strict > 0.0 and market.p_live < p_if_eqv * 0.90) or (
                track_input.misread_type == MisreadType.EV_VS_EQV
            ):
                misread_flag = MisreadFlag.ACCOUNTING_MISREAD_OPPORTUNITY
                if effective_misread_type == MisreadType.NONE:
                    effective_misread_type = MisreadType.EV_VS_EQV
        elif qb == QuoteBasis.EV_USD and valuation.headline_amount_usd is not None:
            amt = valuation.headline_amount_usd
            p_if_eqv = amt / n_dil
            p_if_ev = (amt - nd_strict) / n_dil
            selected_val_type = "TYPE_III"
            selected_anchor = "EV"
            if amt <= nd_strict:
                misread_flag = MisreadFlag.TAKE_UNDER
                g5a_passed = False
                g5a_code = "G5A_EV_BELOW_ND_STRICT"
                g5a_detail = f"Headline EV (${amt:,.0f}) <= ND_strict (${nd_strict:,.0f})."
            elif p_if_ev < m0_per_dil_share:
                misread_flag = MisreadFlag.TAKE_UNDER
                g5a_passed = False
                g5a_code = "G5A_TAKE_UNDER"
                g5a_detail = f"P_if_EV (${p_if_ev:.2f}) < unaffected M0/N_dil (${m0_per_dil_share:.2f})."
        elif qb == QuoteBasis.AMBIGUOUS_USD and valuation.headline_amount_usd is not None:
            amt = valuation.headline_amount_usd
            p_if_eqv = amt / n_dil
            p_if_ev = (amt - nd_strict) / n_dil
            if p_if_ev < m0_per_dil_share:
                if p_if_eqv < m0_per_dil_share:
                    misread_flag = MisreadFlag.TAKE_UNDER
                    selected_val_type = "TYPE_III"
                    selected_anchor = "EV"
                    g5a_passed = False
                    g5a_code = "G5A_TAKE_UNDER"
                    g5a_detail = "Both P_if_EV and P_if_EqV sit below M0/N_dil (take-under)."
                else:
                    # P_if_EV < M0/N_dil invalidates the EV interpretation; select EqV interpretation
                    misread_flag = MisreadFlag.ACCOUNTING_MISREAD_OPPORTUNITY
                    if effective_misread_type == MisreadType.NONE and market.p_live < p_if_eqv * 0.90:
                        effective_misread_type = MisreadType.EV_VS_EQV
                    selected_val_type = "TYPE_II"
                    selected_anchor = "EQV"
                    g5a_detail = (
                        f"P_if_EV (${p_if_ev:.2f}) < M0/N_dil (${m0_per_dil_share:.2f}); "
                        f"EV interpretation invalidated, anchored to P_if_EqV=${p_if_eqv:.2f}."
                    )
            else:
                if nd_strict >= 0.0:
                    selected_val_type = "TYPE_III"
                    selected_anchor = "EV"
                else:
                    selected_val_type = "TYPE_II"
                    selected_anchor = "EQV"
                if m0_per_dil_share > 0.0 and nd_strict > 0.0:
                    ev_prem = (p_if_ev - m0_per_dil_share) / m0_per_dil_share
                    eqv_prem = (p_if_eqv - m0_per_dil_share) / m0_per_dil_share
                    if ev_prem < 0.05 and eqv_prem >= 0.15:
                        misread_flag = MisreadFlag.ACCOUNTING_MISREAD_OPPORTUNITY
        elif (
            qb in {QuoteBasis.RANGE_PER_SHARE, QuoteBasis.RANGE_EQV_USD, QuoteBasis.RANGE_EV_USD}
            and valuation.v_low is not None
            and valuation.v_high is not None
        ):
            v_25 = (
                cfg.gate5b.type_4_v_low_weight * valuation.v_low
                + cfg.gate5b.type_4_v_high_weight * valuation.v_high
            )
            selected_val_type = "TYPE_IV"
            if qb == QuoteBasis.RANGE_PER_SHARE:
                p_if_eqv = v_25
                p_if_ev = (v_25 * n_dil - nd_strict) / n_dil
                selected_anchor = "V25_PER_SHARE"
                if m0_per_dil_share > 0.0 and p_if_eqv < m0_per_dil_share:
                    misread_flag = MisreadFlag.TAKE_UNDER
                    g5a_passed = False
                    g5a_code = "G5A_TAKE_UNDER"
                    g5a_detail = f"Range V_25 P_if_EqV (${p_if_eqv:.2f}) < unaffected M0/N_dil (${m0_per_dil_share:.2f})."
            elif qb == QuoteBasis.RANGE_EQV_USD:
                p_if_eqv = v_25 / n_dil
                p_if_ev = (v_25 - nd_strict) / n_dil
                selected_anchor = "V25_EQV"
                if m0_per_dil_share > 0.0 and p_if_eqv < m0_per_dil_share:
                    misread_flag = MisreadFlag.TAKE_UNDER
                    g5a_passed = False
                    g5a_code = "G5A_TAKE_UNDER"
                    g5a_detail = f"Range V_25 P_if_EqV (${p_if_eqv:.2f}) < unaffected M0/N_dil (${m0_per_dil_share:.2f})."
            else:
                p_if_eqv = v_25 / n_dil
                p_if_ev = (v_25 - nd_strict) / n_dil
                selected_anchor = "V25_EV"
                if v_25 <= nd_strict:
                    misread_flag = MisreadFlag.TAKE_UNDER
                    g5a_passed = False
                    g5a_code = "G5A_EV_BELOW_ND_STRICT"
                    g5a_detail = f"Range V_25 EV (${v_25:,.0f}) <= ND_strict (${nd_strict:,.0f})."
                elif p_if_ev < m0_per_dil_share:
                    misread_flag = MisreadFlag.TAKE_UNDER
                    g5a_passed = False
                    g5a_code = "G5A_TAKE_UNDER"
                    g5a_detail = f"Range V_25 P_if_EV (${p_if_ev:.2f}) < M0/N_dil (${m0_per_dil_share:.2f})."

    forensics_res = Gate5AForensicsResult(
        ticker=forensics.ticker,
        cik=forensics.cik,
        filing_form=forensics.filing_form,
        filing_date=forensics.filing_date,
        n_basic=forensics.n_basic,
        n_rsu_psu=forensics.n_rsu_psu,
        n_options_tsm=n_options_tsm,
        n_converts=forensics.n_converts,
        n_makewhole_buf=n_makewhole_buf,
        n_dil=n_dil,
        makewhole_guard_applied=makewhole_guard_applied,
        d_par=forensics.d_par,
        pref_coc=forensics.pref_coc,
        nci_redeemable=forensics.nci_redeemable,
        l_env_lit=forensics.l_env_lit,
        c_unrestricted_corp=c_unrestricted_corp,
        c_restricted=forensics.c_restricted,
        c_settlement_float=forensics.c_settlement_float,
        c_custodial_funds=forensics.c_custodial_funds,
        total_stripped_cash=total_stripped_cash,
        nd_strict=nd_strict,
        p_if_eqv=p_if_eqv,
        p_if_ev=p_if_ev,
        m0_per_dil_share=m0_per_dil_share,
        selected_valuation_type=selected_val_type,
        selected_anchor_basis=selected_anchor,
        misread_flag=misread_flag,
        effective_misread_type=effective_misread_type,
        raw_json=dict(forensics.raw_payload),
    )

    step = GateStepResult(
        gate="GATE_5A",
        passed=g5a_passed,
        code=g5a_code,
        detail=g5a_detail,
        metrics={
            "n_dil": n_dil,
            "makewhole_guard_applied": makewhole_guard_applied,
            "n_makewhole_buf": n_makewhole_buf,
            "nd_strict": nd_strict,
            "total_stripped_cash": total_stripped_cash,
            "c_settlement_float": forensics.c_settlement_float,
            "p_if_eqv": p_if_eqv,
            "p_if_ev": p_if_ev,
            "misread_flag": misread_flag.value,
        },
    )
    return forensics_res, step


def _compute_p_adj_from_valuation(
    valuation: DealValuationInput,
    forensics_res: Gate5AForensicsResult | None,
    rules: RulesConfig,
) -> PAdjResult | None:
    qb = valuation.quote_basis
    n_dil = forensics_res.n_dil if forensics_res is not None else None
    nd_strict = forensics_res.nd_strict if forensics_res is not None else 0.0

    if qb == QuoteBasis.PER_SHARE and valuation.p_raw_per_share is not None:
        return compute_p_adj(QuoteType.TYPE_I, p_raw=valuation.p_raw_per_share, rules=rules)

    if qb == QuoteBasis.EQV_USD and valuation.headline_amount_usd is not None and n_dil is not None:
        return compute_p_adj(
            QuoteType.TYPE_II,
            eqv_usd=valuation.headline_amount_usd,
            n_dil=n_dil,
            rules=rules,
        )

    if qb == QuoteBasis.EV_USD and valuation.headline_amount_usd is not None and n_dil is not None:
        return compute_p_adj(
            QuoteType.TYPE_III,
            ev_usd=valuation.headline_amount_usd,
            n_dil=n_dil,
            nd_strict_usd=nd_strict,
            rules=rules,
        )

    if qb == QuoteBasis.AMBIGUOUS_USD and valuation.headline_amount_usd is not None and n_dil is not None:
        anchor = forensics_res.selected_anchor_basis if forensics_res is not None else "EV"
        if anchor == "EQV":
            return compute_p_adj(
                QuoteType.TYPE_II,
                eqv_usd=valuation.headline_amount_usd,
                n_dil=n_dil,
                rules=rules,
            )
        return compute_p_adj(
            QuoteType.TYPE_III,
            ev_usd=valuation.headline_amount_usd,
            n_dil=n_dil,
            nd_strict_usd=nd_strict,
            rules=rules,
        )

    if (
        qb in {QuoteBasis.RANGE_PER_SHARE, QuoteBasis.RANGE_EQV_USD, QuoteBasis.RANGE_EV_USD}
        and valuation.v_low is not None
        and valuation.v_high is not None
    ):
        basis_map = {
            QuoteBasis.RANGE_PER_SHARE: TypeIVQuoteBasis.PER_SHARE,
            QuoteBasis.RANGE_EQV_USD: TypeIVQuoteBasis.EQV,
            QuoteBasis.RANGE_EV_USD: TypeIVQuoteBasis.EV,
        }
        basis = basis_map[qb]
        if basis != TypeIVQuoteBasis.PER_SHARE and n_dil is None:
            return None
        if basis == TypeIVQuoteBasis.PER_SHARE and nd_strict > 0.0 and n_dil is None:
            return None
        return compute_p_adj(
            QuoteType.TYPE_IV,
            v_low=valuation.v_low,
            v_high=valuation.v_high,
            n_dil=n_dil,
            nd_strict_usd=nd_strict,
            type_iv_basis=basis,
            rules=rules,
        )

    return None


def evaluate_dec6_guard(
    eval_ts_utc: datetime,
    session_window: SessionWindowET,
    track: DealTrack | None,
    effective_misread_type: MisreadType,
    track_input: Gate2TrackInput,
    rules: RulesConfig | None = None,
) -> tuple[Dec6AdverseSelectionResult, GateStepResult]:
    """Evaluate mandatory Post-Dec 6 23/5 HFT adverse-selection guard."""
    cfg = rules or get_rules()
    d6 = cfg.dec6_23_5

    eval_utc = _ensure_utc(eval_ts_utc)
    post_cutoff = eval_utc >= cfg.dec6_sip_cutoff_dt
    in_sip_window = session_window == SessionWindowET.OVERNIGHT_SIP_2C
    is_2c = track == DealTrack.TRACK_2C
    is_exempt = effective_misread_type.value in d6.exempt_misread_types

    warning_triggered = post_cutoff and in_sip_window and is_2c and not is_exempt
    rationale = (track_input.user_adverse_selection_rationale or "").strip() or None
    rationale_valid = rationale is not None and len(rationale) >= 10

    if warning_triggered:
        user_confirmed = bool(track_input.user_adverse_selection_confirmed and rationale_valid)
        blocks = not user_confirmed
        warning_code: str | None = d6.warning_code
    else:
        user_confirmed = bool(track_input.user_adverse_selection_confirmed)
        blocks = False
        warning_code = None

    guard_res = Dec6AdverseSelectionResult(
        warning_triggered=warning_triggered,
        warning_code=warning_code,
        post_dec6_sip_cutoff=post_cutoff,
        in_2100_0400_et_window=in_sip_window,
        is_track_2c=is_2c,
        misread_type=effective_misread_type,
        user_confirmed=user_confirmed,
        user_rationale=rationale,
        blocks_ticket_finalization=blocks,
    )

    if warning_triggered and blocks:
        step = GateStepResult(
            gate="DEC6_23_5",
            passed=False,
            code="G2_DEC6_ADVERSE_SELECTION_UNCONFIRMED",
            detail=(
                f"{d6.warning_code}: Post-Dec 6 21:00-04:00 ET Track 2C with misread=NONE "
                "requires explicit user confirmation (>=10 char rationale) of why algos haven't swept the ask."
            ),
            metrics={"warning_code": d6.warning_code, "user_confirmed": False},
        )
    elif warning_triggered:
        step = GateStepResult(
            gate="DEC6_23_5",
            passed=True,
            code=d6.warning_code,
            detail=f"{d6.warning_code} acknowledged by user with rationale.",
            metrics={"warning_code": d6.warning_code, "user_confirmed": True},
        )
    else:
        step = GateStepResult(
            gate="DEC6_23_5",
            passed=True,
            code="DEC6_23_5_CLEAR",
            detail="Dec 6 23/5 HFT adverse-selection guard not triggered.",
            metrics={
                "post_cutoff": post_cutoff,
                "in_2100_0400_et_window": in_sip_window,
                "is_track_2c": is_2c,
                "misread_type": effective_misread_type.value,
            },
        )

    return guard_res, step


def _evaluate_gate2_track(
    req: DealEvaluationRequest,
    session_window: SessionWindowET,
    collar_pct: float,
    t_exp: float,
    i_buyer_vote: int,
    effective_misread_type: MisreadType,
    cfg: RulesConfig,
) -> tuple[GateStepResult, DealTrack | None, float | None, int | None]:
    ti = req.track_input
    t2a = cfg.tracks.track_2a
    t2b = cfg.tracks.track_2b
    t2c = cfg.tracks.track_2c
    text = f"{req.wire.headline} {req.wire.scoop_text}".lower()

    has_near_term = (
        ti.has_near_term_phrasing
        if ti.has_near_term_phrasing is not None
        else any(p in text for p in t2a.near_term_phrases)
    )
    has_disq_phrase = any(p in text for p in t2a.disqualifying_financing_phrases)
    has_disq_debt = (
        ti.has_uncommitted_or_complex_lbo_debt
        if ti.has_uncommitted_or_complex_lbo_debt is not None
        else (has_disq_phrase or ti.has_lbo_or_preferred_syndication)
    )

    collar_triggered = (
        ti.at_rule_6190_collar is True
        or (
            ti.at_rule_6190_collar is None
            and (0.18 - 1e-9 <= collar_pct <= t2c.rule_6190_collar_pct + 1e-9)
        )
    )
    misread_triggered = effective_misread_type in {MisreadType.EV_VS_EQV, MisreadType.FX_LAG}

    metrics: dict[str, Any] = {
        "session_window_et": session_window.value,
        "has_near_term": has_near_term,
        "has_disq_debt": has_disq_debt,
        "collar_triggered": collar_triggered,
        "misread_triggered": misread_triggered,
        "effective_misread_type": effective_misread_type.value,
    }

    if session_window in {SessionWindowET.OVERNIGHT_PRE_SIP_2C, SessionWindowET.OVERNIGHT_SIP_2C}:
        if collar_triggered or misread_triggered:
            return (
                GateStepResult(
                    gate="GATE_2",
                    passed=True,
                    code="G2C_SELECTED",
                    detail="Track 2C selected for overnight HITL single-shot execution.",
                    metrics=metrics,
                ),
                DealTrack.TRACK_2C,
                t2c.p_max_star,
                t2c.clock_td,
            )
        fail_code = "G0_ZERO_RESTING_BIDS_WINDOW" if has_near_term else "G2C_NO_QUALIFYING_TRIGGER"
        return (
            GateStepResult(
                gate="GATE_2",
                passed=False,
                code=fail_code,
                detail="Overnight 20:00-04:00 ET permits Track 2C collar or EV/FX misread ONLY.",
                metrics=metrics,
            ),
            None,
            None,
            None,
        )

    # DAY_2A_2B (or EXITS_ONLY diagnostic)
    if has_near_term and not has_disq_debt:
        clock_td = t2a.extended_clock_td if ti.has_formal_exclusivity_pr else t2a.clock_td
        return (
            GateStepResult(
                gate="GATE_2",
                passed=True,
                code="G2A_SELECTED",
                detail=f"Track 2A fast-convergence selected (p_max*={t2a.p_max_star:.2f}, T_{clock_td}).",
                metrics=metrics,
            ),
            DealTrack.TRACK_2A,
            t2a.p_max_star,
            clock_td,
        )

    # Check Track 2B (4-part strategic A-/A3+ bolt-on override; d_pin & washout verified in Gate 5B/5C)
    sp_ok = (
        ti.buyer_sp_rating is not None
        and ti.buyer_sp_rating.strip().upper()
        in {r.upper() for r in t2b.allowed_strategic_ratings_sp}
    )
    moodys_ok = (
        ti.buyer_moodys_rating is not None
        and ti.buyer_moodys_rating.strip().upper()
        in {r.upper() for r in t2b.allowed_strategic_ratings_moodys}
    )
    rating_ok = sp_ok or moodys_ok

    if req.valuation.v_low is not None and req.valuation.v_high is not None:
        v_mid = 0.5 * (req.valuation.v_low + req.valuation.v_high)
        range_width = (req.valuation.v_high - req.valuation.v_low) / v_mid
    else:
        range_width = 0.0

    t2b_fail_code: str | None = None
    t2b_fail_detail: str | None = None
    if ti.buyer_type != "STRATEGIC" or not ti.single_buyer:
        t2b_fail_code = "G2B_BUYER_NOT_ELIGIBLE"
        t2b_fail_detail = "Track 2B requires a single strategic buyer."
    elif ti.has_lbo_or_preferred_syndication:
        t2b_fail_code = "G2B_LBO_OR_PREF_SYNDICATION"
        t2b_fail_detail = "Track 2B forbids LBO or preferred syndication."
    elif not rating_ok:
        t2b_fail_code = "G2B_RATING_BELOW_A_MINUS"
        t2b_fail_detail = "Track 2B requires buyer credit rating >= A- / A3."
    elif t_exp > t2b.max_t_exp_yr + 1e-12 or i_buyer_vote != t2b.required_buyer_vote:
        t2b_fail_code = "G2B_TEXP_OR_VOTE_DISQUALIFIED"
        t2b_fail_detail = (
            f"Track 2B requires T_exp <= {t2b.max_t_exp_yr:.2f} yr and 1_buyer_vote == {t2b.required_buyer_vote}."
        )
    elif range_width > t2b.max_range_width_pct + 1e-12:
        t2b_fail_code = "G2B_RANGE_WIDTH_EXCEEDS_25PCT"
        t2b_fail_detail = f"Track 2B range width {range_width:.2%} > {t2b.max_range_width_pct:.0%}."

    metrics["track_2b_range_width"] = range_width
    metrics["track_2b_rating_ok"] = rating_ok

    if t2b_fail_code is None and not has_disq_debt:
        return (
            GateStepResult(
                gate="GATE_2",
                passed=True,
                code="G2B_SELECTED",
                detail=f"Track 2B strategic bolt-on override selected (p_max*={t2b.p_max_star:.2f}, T_{t2b.clock_td}).",
                metrics=metrics,
            ),
            DealTrack.TRACK_2B,
            t2b.p_max_star,
            t2b.clock_td,
        )

    # Check Track 2C in DAY_2A_2B (EV/FX misread OR active human monitoring on AH collar)
    if misread_triggered or (ti.active_human_monitoring and collar_triggered):
        return (
            GateStepResult(
                gate="GATE_2",
                passed=True,
                code="G2C_SELECTED",
                detail=f"Track 2C misread/collar selected (p_max*={t2c.p_max_star:.2f}, T_{t2c.clock_td}).",
                metrics=metrics,
            ),
            DealTrack.TRACK_2C,
            t2c.p_max_star,
            t2c.clock_td,
        )

    if has_disq_debt:
        return (
            GateStepResult(
                gate="GATE_2",
                passed=False,
                code="G2A_UNCOMMITTED_LBO_DEBT",
                detail="Disqualifying uncommitted/complex LBO debt or early-stage financing phrasing.",
                metrics={**metrics, "track_2b_diagnostic": t2b_fail_code},
            ),
            None,
            None,
            None,
        )

    if t2b_fail_code is not None:
        return (
            GateStepResult(
                gate="GATE_2",
                passed=False,
                code=t2b_fail_code,
                detail=t2b_fail_detail or "Track 2B override criteria not met.",
                metrics=metrics,
            ),
            None,
            None,
            None,
        )

    return (
        GateStepResult(
            gate="GATE_2",
            passed=False,
            code="G2_NO_QUALIFYING_TRACK",
            detail="Neither Track 2A, 2B, nor 2C criteria satisfied.",
            metrics=metrics,
        ),
        None,
        None,
        None,
    )


def evaluate_deal(
    req: DealEvaluationRequest,
    *,
    rules: RulesConfig | None = None,
) -> GateEvaluationResult:
    """Run deterministic Gates 0-5C, Track 2A/2B/2C, Dec 6 23/5 guard, and closed-form sizing."""
    cfg = rules or get_rules()
    scoop_utc = _ensure_utc(req.scoop_timestamp_utc)
    eval_utc = _ensure_utc(req.eval_timestamp_utc)

    macro_state = evaluate_macro_stress(
        req.macro.vix,
        req.macro.hy_oas_5d_chg_bps,
        hy_oas_pct=req.macro.hy_oas_pct,
        dtb3_pct=req.macro.r_f_pct,
        rules=cfg,
    )
    effective_c_max = macro_state.c_max_usd
    if req.clean_nw_usd is not None:
        effective_c_max = min(effective_c_max, req.clean_nw_usd * cfg.sleeve.c_max_max_pct_clean_nw)

    # Always compute Gate 5A forensics when supplied (non-short-circuiting audit, e.g., GPN float strip)
    forensics_res: Gate5AForensicsResult | None = None
    g5a_step: GateStepResult | None = None
    if req.forensics is not None:
        forensics_res, g5a_step = evaluate_gate5a_forensics(
            req.forensics, req.valuation, req.market, req.track_input, rules=cfg
        )
        effective_misread_type = forensics_res.effective_misread_type
    else:
        effective_misread_type = req.track_input.misread_type

    # Gate 0
    g0_step, session_window, et_dt, collar_pct = evaluate_gate0(
        req.market,
        eval_utc,
        unattended_resting_bid=req.track_input.unattended_resting_bid,
        rules=cfg,
    )

    # Gate 1
    g1_step, source_tier, norm_outlet = evaluate_gate1(req.wire, rules=cfg)

    # Gate 4 duration tier & buyer vote needed by Track 2B and Gate 5B
    g4_step, t_exp, i_buyer_vote = evaluate_gate4(req.antitrust, rules=cfg)

    # Gate 2 Track selection
    g2_step, selected_track, p_max_star, clock_td = _evaluate_gate2_track(
        req, session_window, collar_pct, t_exp, i_buyer_vote, effective_misread_type, cfg
    )

    # Dec 6 23/5 Adverse-Selection Guard
    dec6_guard, dec6_step = evaluate_dec6_guard(
        eval_utc, session_window, selected_track, effective_misread_type, req.track_input, rules=cfg
    )

    # Gate 5B/5C Math (computed whenever valuation & forensics allow, even if earlier gate failed)
    p_adj_res: PAdjResult | None = None
    if not req.wire.is_unanchored:
        p_adj_res = _compute_p_adj_from_valuation(req.valuation, forensics_res, cfg)

    # Derive target EV for Gate 3 solvency check
    if req.solvency.target_ev_usd is not None:
        target_ev_usd = req.solvency.target_ev_usd
    elif forensics_res is not None and p_adj_res is not None and p_adj_res.p_unadjusted > 0.0:
        target_ev_usd = p_adj_res.p_unadjusted * forensics_res.n_dil + forensics_res.nd_strict
    elif req.valuation.headline_amount_usd is not None:
        nd_tmp = forensics_res.nd_strict if forensics_res is not None else 0.0
        target_ev_usd = req.valuation.headline_amount_usd + (
            nd_tmp if req.valuation.quote_basis == QuoteBasis.EQV_USD else 0.0
        )
    else:
        target_ev_usd = req.market.unaffected_mcap_usd

    g3_step = evaluate_gate3(req.solvency, target_ev_usd, rules=cfg)

    if g5a_step is None:
        g5a_step = GateStepResult(
            gate="GATE_5A",
            passed=True,
            code="G5A_NOT_SUPPLIED",
            detail="No SecForensicsInput supplied; Gate 5A balance-sheet strip skipped.",
            metrics={},
        )

    # Gate 5B & Gate 5C calculations
    p_adj_val: float | None = None
    d_pin_val: float | None = None
    p_pin_val: float | None = None
    p_break_val: float | None = None
    l1_final: float | None = None
    l2_final: float | None = None
    l3_final: float | None = None
    l1_usd: float | None = None
    l2_usd: float | None = None
    l3_usd: float | None = None
    l1_shares: float | None = None
    l2_shares: float | None = None
    l3_shares: float | None = None
    p_star_spot: float | None = None
    p_star_l1: float | None = None
    spot_above_l1: bool | None = None
    hitl_ticket_text: str | None = None

    g5b_step: GateStepResult
    g5c_step: GateStepResult
    track_post_math_fail: tuple[str, str] | None = None

    if p_adj_res is None or not p_adj_res.is_valid:
        reason = (
            p_adj_res.rejection_reason
            if p_adj_res is not None and p_adj_res.rejection_reason
            else "Valuation/forensic inputs incomplete for P_adj calculation."
        )
        code = (
            p_adj_res.rejection_code
            if p_adj_res is not None and p_adj_res.rejection_code
            else "G5A_MISSING_FORENSICS"
        )
        if code == "EV_LE_ND_STRICT":
            g5a_step = GateStepResult(
                gate="GATE_5A",
                passed=False,
                code="G5A_EV_BELOW_ND_STRICT",
                detail=reason,
                metrics=g5a_step.metrics,
            )
        g5b_step = GateStepResult(
            gate="GATE_5B",
            passed=False,
            code=code,
            detail=reason,
            metrics={},
        )
        g5c_step = GateStepResult(
            gate="GATE_5C",
            passed=False,
            code=code,
            detail="Ladder skipped due to invalid P_adj.",
            metrics={},
        )
    else:
        p_adj_val = p_adj_res.p_adj
        s_arb = compute_s_arb(req.macro.hy_oas_pct, req.macro.vix, rules=cfg)
        y_div_perm = compute_y_div_perm(
            req.market.y_div_current,
            multiplier_override=req.market.y_div_perm_multiplier,
            rules=cfg,
        )
        d_pin_val = compute_d_pin(
            req.macro.r_f_pct,
            s_arb,
            y_div_perm,
            t_exp,
            i_buyer_vote=i_buyer_vote,
            delta_d_stress=macro_state.delta_d_stress,
            rules=cfg,
        )
        pin_break: PinAndBreakResult = compute_pin_and_break(
            p_adj_val,
            d_pin_val,
            req.market.p_unaffected,
            req.market.sector_etf_now,
            req.market.sector_etf_unaffected,
        )
        p_pin_val = pin_break.p_pin
        p_break_val = pin_break.p_break

        if not pin_break.has_positive_deal_spread:
            g5b_step = GateStepResult(
                gate="GATE_5B",
                passed=False,
                code="G5B_NO_POSITIVE_UPSIDE_OVER_BREAK",
                detail=f"P_pin (${p_pin_val:.4f}) <= P_break (${p_break_val:.4f}).",
                metrics={"p_adj": p_adj_val, "d_pin": d_pin_val, "p_pin": p_pin_val, "p_break": p_break_val},
            )
            g5c_step = GateStepResult(
                gate="GATE_5C",
                passed=False,
                code="G5B_NO_POSITIVE_UPSIDE_OVER_BREAK",
                detail="Closed-form ladder skipped because P_pin <= P_break.",
                metrics={},
            )
        else:
            # Track 2B d_pin <= 3.00% and Track 2C net spread >= 10.0% checks
            if selected_track == DealTrack.TRACK_2B and d_pin_val > cfg.tracks.track_2b.max_d_pin + 1e-12:
                track_post_math_fail = (
                    "G2B_DPIN_EXCEEDS_3PCT",
                    f"Track 2B requires d_pin <= {cfg.tracks.track_2b.max_d_pin:.2%}, got {d_pin_val:.4%}.",
                )
            elif selected_track == DealTrack.TRACK_2C:
                net_spread = (p_pin_val - req.market.p_live) / req.market.p_live
                if net_spread < cfg.tracks.track_2c.min_net_spread_to_p_pin - 1e-12:
                    track_post_math_fail = (
                        "G2C_NET_SPREAD_BELOW_10PCT",
                        f"Track 2C requires net spread to P_pin >= {cfg.tracks.track_2c.min_net_spread_to_p_pin:.1%}, got {net_spread:.2%}.",
                    )

            g5b_step = GateStepResult(
                gate="GATE_5B",
                passed=True,
                code="G5B_PASS",
                detail=f"P_adj=${p_adj_val:.4f}, d_pin={d_pin_val:.4%}, P_pin=${p_pin_val:.4f}, P_break=${p_break_val:.4f}.",
                metrics={
                    "p_adj": p_adj_val,
                    "s_arb": s_arb,
                    "y_div_perm": y_div_perm,
                    "d_pin": d_pin_val,
                    "p_pin": p_pin_val,
                    "p_break": p_break_val,
                },
            )

            track_for_math = (
                TrackType(selected_track.value)
                if selected_track is not None
                else TrackType.TRACK_2A
            )
            ladder: SizingAndLadderResult = compute_closed_form_ladders(
                req.ticker,
                track_for_math,
                p_pin_val,
                p_break_val,
                req.macro.r_f_pct,
                p_live=req.market.p_live,
                c_max_usd=effective_c_max,
                macro_state=macro_state,
                clean_nw_usd=req.clean_nw_usd,
                rules=cfg,
            )

            if not ladder.is_valid:
                g5c_step = GateStepResult(
                    gate="GATE_5C",
                    passed=False,
                    code=ladder.rejection_code or "G5C_INVALID_LADDER",
                    detail=ladder.rejection_reason or "Invalid closed-form ladder.",
                    metrics={},
                )
            else:
                l1_final = ladder.l1_final
                l2_final = ladder.l2_final
                l3_final = ladder.l3_final
                l1_usd = ladder.tranches[0].budget_usd
                l2_usd = ladder.tranches[1].budget_usd
                l3_usd = ladder.tranches[2].budget_usd
                l1_shares = float(ladder.tranches[0].shares)
                l2_shares = float(ladder.tranches[1].shares)
                l3_shares = float(ladder.tranches[2].shares)
                p_star_spot = ladder.p_star_spot
                p_star_l1 = ladder.p_star_l1
                spot_above_l1 = req.market.p_live > l1_final
                hitl_ticket_text = ladder.hitl_ticket_text

                if selected_track == DealTrack.TRACK_2B and req.market.p_live > l1_final + 1e-12:
                    if track_post_math_fail is None:
                        track_post_math_fail = (
                            "G2B_LIVE_PRICE_ABOVE_L1",
                            f"Track 2B requires live price (${req.market.p_live:.4f}) <= L1(V_25) (${l1_final:.4f}).",
                        )

                conc: ConcurrencyCheckResult = check_portfolio_concurrency(
                    req.ticker,
                    req.gics_sector or "",
                    req.acquirer_name or "",
                    req.active_positions,
                    macro_state,
                    candidate_financing_group=req.financing_group,
                    clean_nw_usd=req.clean_nw_usd,
                    rules=cfg,
                )

                g5c_metrics = {
                    "l1_final": l1_final,
                    "l2_final": l2_final,
                    "l3_final": l3_final,
                    "p_star_l1": p_star_l1,
                    "p_star_spot": p_star_spot,
                    "clamped_by_pin_cap": ladder.clamped_by_pin_cap,
                    "c_max_usd": effective_c_max,
                }

                if not conc.allowed:
                    code_map = {
                        "CONCURRENCY_CAP_REACHED": "G5C_MAX_CONCURRENT_POSITIONS",
                        "DUPLICATE_ACTIVE_TICKER": "G5C_DUPLICATE_ACTIVE_TICKER",
                        "SLEEVE_CAPACITY_EXCEEDED": "G5C_SLEEVE_CAPACITY_EXCEEDED",
                        "DUPLICATE_GICS_SECTOR": "G5C_DUPLICATE_GICS_SECTOR",
                        "DUPLICATE_BUYER_OR_FINANCING": "G5C_DUPLICATE_BUYER_FINANCING",
                    }
                    first_conc = conc.rejection_codes[0]
                    g5c_step = GateStepResult(
                        gate="GATE_5C",
                        passed=False,
                        code=code_map.get(first_conc, first_conc),
                        detail="; ".join(conc.reasons),
                        metrics=g5c_metrics,
                    )
                elif req.market.p_session_low is not None and l1_final < req.market.p_session_low:
                    g5c_step = GateStepResult(
                        gate="GATE_5C",
                        passed=False,
                        code="G5C_L1_BELOW_MARKET_LOW",
                        detail=(
                            f"L_1_final (${l1_final:.4f}) < session low (${req.market.p_session_low:.4f}); "
                            "skipping setup without chasing."
                        ),
                        metrics=g5c_metrics,
                    )
                elif req.require_immediate_fill and req.market.p_live > l1_final + 1e-12:
                    g5c_step = GateStepResult(
                        gate="GATE_5C",
                        passed=False,
                        code="G5C_LIVE_PRICE_ABOVE_L1",
                        detail=f"Live price (${req.market.p_live:.4f}) > L_1_final (${l1_final:.4f}).",
                        metrics=g5c_metrics,
                    )
                else:
                    g5c_step = GateStepResult(
                        gate="GATE_5C",
                        passed=True,
                        code="G5C_PASS",
                        detail=f"Closed-form ladder ready: L1=${l1_final:.4f}, L2=${l2_final:.4f}, L3=${l3_final:.4f}.",
                        metrics=g5c_metrics,
                    )

    if track_post_math_fail is not None and g2_step.passed:
        g2_step = GateStepResult(
            gate="GATE_2",
            passed=False,
            code=track_post_math_fail[0],
            detail=track_post_math_fail[1],
            metrics=g2_step.metrics,
        )

    gate_steps = (g0_step, g1_step, g2_step, dec6_step, g3_step, g4_step, g5a_step, g5b_step, g5c_step)

    # Determine authoritative outcome in chronological gate order
    first_fail: GateStepResult | None = next(
        (step for step in (g0_step, g1_step, g2_step, g3_step, g4_step, g5a_step, g5b_step, g5c_step) if not step.passed),
        None,
    )

    if first_fail is not None:
        rejection_code: str | None = first_fail.code
        rejection_reason: str | None = first_fail.detail
        if first_fail.code == "G5C_L1_BELOW_MARKET_LOW":
            gate_status = GateStatus.SKIPPED_MARKET_LOW
            outcome_status = OutcomeStatus.SKIPPED
        elif first_fail.code in {"G5A_TAKE_UNDER", "G5A_EV_BELOW_ND_STRICT"}:
            gate_status = GateStatus.REJECTED
            outcome_status = OutcomeStatus.TAKE_UNDER
        else:
            gate_status = GateStatus.REJECTED
            outcome_status = OutcomeStatus.REJECTED
    elif dec6_guard.blocks_ticket_finalization:
        gate_status = GateStatus.WARNING_ACK_REQUIRED
        outcome_status = OutcomeStatus.WARNING_UNCONFIRMED
        rejection_code = dec6_step.code
        rejection_reason = dec6_step.detail
    else:
        gate_status = GateStatus.PASS
        outcome_status = OutcomeStatus.ACTIONABLE
        rejection_code = None
        rejection_reason = None

    return GateEvaluationResult(
        deal_id=req.deal_id,
        ticker=req.ticker,
        target_name=req.target_name,
        acquirer_name=req.acquirer_name,
        gics_sector=req.gics_sector,
        source_outlet=norm_outlet,
        source_tier=source_tier,
        headline=req.wire.headline,
        scoop_timestamp_utc=scoop_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        eval_timestamp_utc=eval_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        eval_time_et=et_dt.isoformat(),
        session_window_et=session_window,
        zero_unattended_resting_bids=(
            session_window in {SessionWindowET.OVERNIGHT_PRE_SIP_2C, SessionWindowET.OVERNIGHT_SIP_2C}
        ),
        track=selected_track,
        clock_td=clock_td,
        p_max_star=p_max_star,
        gate_status=gate_status,
        outcome_status=outcome_status,
        is_actionable=(gate_status == GateStatus.PASS),
        rejection_code=rejection_code,
        rejection_reason=rejection_reason,
        misread_type=effective_misread_type,
        dec6_guard=dec6_guard,
        forensics_result=forensics_res,
        macro_stress_active=macro_state.stress_active,
        c_max_usd=effective_c_max,
        delta_d_stress=macro_state.delta_d_stress,
        p_unaffected=req.market.p_unaffected,
        p_live=req.market.p_live,
        p_adj=p_adj_val,
        d_pin=d_pin_val,
        p_pin=p_pin_val,
        p_break=p_break_val,
        l1_final=l1_final,
        l2_final=l2_final,
        l3_final=l3_final,
        l1_usd=l1_usd,
        l2_usd=l2_usd,
        l3_usd=l3_usd,
        l1_shares=l1_shares,
        l2_shares=l2_shares,
        l3_shares=l3_shares,
        p_star_spot=p_star_spot,
        p_star_l1=p_star_l1,
        spot_above_l1=spot_above_l1,
        hitl_ticket_text=hitl_ticket_text,
        gate_steps=gate_steps,
    )


def persist_gate_evaluation(result: GateEvaluationResult, session: Session) -> Deal:
    """Persist Deal and optional SecForensics rows into caller's SQLite WAL session."""
    deal_kwargs = result.to_deal_orm_kwargs()
    existing = session.get(Deal, result.deal_id)
    if existing is None:
        deal_row = Deal(**deal_kwargs)
        session.add(deal_row)
    else:
        for key, val in deal_kwargs.items():
            setattr(existing, key, val)
        deal_row = existing

    forensics_kwargs = result.to_sec_forensics_orm_kwargs()
    if forensics_kwargs is not None:
        session.query(SecForensics).filter(SecForensics.deal_id == result.deal_id).delete()
        session.add(SecForensics(**forensics_kwargs))

    session.flush()
    return deal_row


__all__ = [
    "ConsiderationType",
    "DealEvaluationRequest",
    "DealTrack",
    "DealValuationInput",
    "Dec6AdverseSelectionResult",
    "DurationTier",
    "Gate0MarketInput",
    "Gate1WireInput",
    "Gate2TrackInput",
    "Gate3SolvencyInput",
    "Gate4AntitrustInput",
    "Gate5AForensicsResult",
    "GateEvaluationResult",
    "GateStatus",
    "GateStepResult",
    "MacroContextInput",
    "MisreadFlag",
    "MisreadType",
    "OptionTranche",
    "OutcomeStatus",
    "QuoteBasis",
    "SecForensicsInput",
    "SessionWindowET",
    "classify_et_session",
    "evaluate_deal",
    "evaluate_dec6_guard",
    "evaluate_gate0",
    "evaluate_gate1",
    "evaluate_gate3",
    "evaluate_gate4",
    "evaluate_gate5a_forensics",
    "persist_gate_evaluation",
]
