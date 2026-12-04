"""FastAPI HITL M&A decision terminal backend (127.0.0.1:8088, zero auto-trading)."""

from __future__ import annotations

import json
import math
import threading
import uuid
from collections.abc import Iterator, Mapping
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

import uvicorn
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from arb_cannon.collectors import CollectorUnavailableError, FetchSourceMode, close_default_transport
from arb_cannon.collectors.macro_market import (
    MacroMarketCollector,
    MacroSnapshotResult,
    MarketTelemetry,
)
from arb_cannon.collectors.sec_forensics import (
    Sec8KItem101Status,
    SecEdgarClient,
    SecForensicsSnapshot,
)
from arb_cannon.collectors.wire_ingest import (
    FeedFetchStatus,
    ParsedScoop,
    ScoopJsonRequest,
    ScoopPasteRequest,
    WireIngestCollector,
    WireItem,
)
from arb_cannon.config import (
    BLOCKED_TICKERS,
    AppSettings,
    ComplianceBlockError,
    RulesConfig,
    TickerStr,
    ensure_no_blocked_tickers_in_text,
    ensure_no_blocked_tickers_in_value,
    get_rules,
    get_settings,
    validate_ticker_allowed,
)
from arb_cannon.db import (
    ActivePosition,
    BacktestLedger,
    Deal,
    ExecutionEvent,
    MacroSnapshot,
    SecForensics,
    get_session_factory,
    init_db,
    resolve_db_path,
    utc_now_iso,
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
    Gate5AForensicsResult,
    GateEvaluationResult,
    GateStatus,
    GateStepResult,
    MacroContextInput,
    MisreadType,
    OptionTranche,
    OutcomeStatus,
    QuoteBasis,
    SecForensicsInput,
    _compute_p_adj_from_valuation,
    evaluate_deal,
    evaluate_gate5a_forensics,
)
from arb_cannon.engine.ledger_backtest import (
    ControlUniverseScorecard,
    record_live_evaluation_to_ledger,
    run_control_universe_backtest,
)
from arb_cannon.engine.sizing_and_exits import (
    ActivePositionRef,
    ClockState,
    MacroStressState,
    PAdjResult,
    Post8KExitTicket,
    SizingAndLadderResult,
    TrackType,
    VelocityBreakerResult,
    build_post_8k_exit_ticket,
    check_portfolio_concurrency,
    compute_closed_form_ladders,
    compute_d_pin,
    compute_pin_and_break,
    compute_s_arb,
    compute_y_div_perm,
    evaluate_clock_status,
    evaluate_macro_stress,
    evaluate_velocity_breaker,
    extend_clock_for_exclusivity,
    init_position_clock,
)

WEB_DIR: Path = Path(__file__).resolve().parent
TEMPLATES_DIR: Path = WEB_DIR / "templates"
STATIC_DIR: Path = WEB_DIR / "static"

_POSITION_LOCKS_GUARD = threading.Lock()
_POSITION_LOCKS: dict[str, threading.RLock] = {}


def _get_position_lock(db_path: Path | str) -> threading.RLock:
    key = str(resolve_db_path(db_path))
    with _POSITION_LOCKS_GUARD:
        lock = _POSITION_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _POSITION_LOCKS[key] = lock
        return lock


_NONFINITE_STRINGS: frozenset[str] = frozenset(
    {"nan", "inf", "+inf", "-inf", "infinity", "+infinity", "-infinity"}
)


def _assert_no_nonfinite(value: Any, path: str = "body") -> Any:
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"Non-finite float not allowed at {path}: {value!r}")
    elif isinstance(value, str):
        if value.strip().lower() in _NONFINITE_STRINGS:
            raise ValueError(f"Non-finite numeric literal not allowed at {path}: {value!r}")
    elif isinstance(value, Mapping):
        for k, v in value.items():
            _assert_no_nonfinite(v, f"{path}.{k}")
    elif isinstance(value, (list, tuple)):
        for i, v in enumerate(value):
            _assert_no_nonfinite(v, f"{path}[{i}]")
    return value


def _parse_iso_utc(raw: str | datetime) -> datetime:
    if isinstance(raw, datetime):
        dt = raw
    else:
        dt = datetime.fromisoformat(str(raw).strip().replace("Z", "+00:00"))
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _format_iso_utc(dt: datetime) -> str:
    return _parse_iso_utc(dt).strftime("%Y-%m-%dT%H:%M:%SZ")


class WebRequestModel(BaseModel):
    """Strict request schema: rejects extra fields and non-finite floats recursively."""

    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    @model_validator(mode="before")
    @classmethod
    def _reject_nonfinite_nested(cls, data: Any) -> Any:
        return _assert_no_nonfinite(data)


class WebResponseModel(BaseModel):
    """Response schema disallowing NaN/Inf serialization."""

    model_config = ConfigDict(frozen=True, allow_inf_nan=False)


class MacroRefreshRequest(WebRequestModel):
    force_refresh: bool = True


class MacroApiResponse(WebResponseModel):
    vix: float
    hy_oas_pct: float
    hy_oas_5d_chg_bps: float
    dtb3_pct: float
    dff_pct: float | None = None
    stress_active: bool
    c_max_usd: float
    max_concurrent_positions: int
    delta_d_stress: float
    stress_state: MacroStressState
    source: str
    source_mode: str
    fetched_at_utc: str
    snapshot_id: int | None = None
    snapshot: MacroSnapshotResult | None = None
    zero_auto_trade: Literal[True] = True
    hitl_only: Literal[True] = True


class WirePollRequest(WebRequestModel):
    ma_only: bool = False
    force_refresh: bool = True
    ticker_filter: TickerStr | None = None
    query: str | None = None

    @model_validator(mode="after")
    def _check_query_compliance(self) -> WirePollRequest:
        if self.query:
            ensure_no_blocked_tickers_in_text(self.query)
        return self


class WirePollApiResponse(WebResponseModel):
    items: tuple[WireItem, ...]
    feed_statuses: tuple[FeedFetchStatus, ...]
    source_mode: str
    fetched_at_utc: str
    zero_auto_trade: Literal[True] = True
    hitl_only: Literal[True] = True


class OptionTrancheWeb(WebRequestModel):
    shares: float = Field(ge=0.0)
    strike_price: float = Field(gt=0.0)


class SecForensicsOverride(WebRequestModel):
    cik: str | None = None
    filing_form: str | None = None
    filing_date: str | None = None
    n_basic: float | None = Field(default=None, gt=0.0)
    n_rsu_psu: float | None = Field(default=None, ge=0.0)
    option_tranches: tuple[OptionTrancheWeb, ...] | None = None
    n_options_tsm_override: float | None = Field(default=None, ge=0.0)
    n_converts: float | None = Field(default=None, ge=0.0)
    convertible_debt_usd: float | None = Field(default=None, ge=0.0)
    fundamental_change_grid_parsed: bool | None = None
    n_makewhole_buf_parsed: float | None = Field(default=None, ge=0.0)
    d_par: float | None = Field(default=None, ge=0.0)
    pref_coc: float | None = Field(default=None, ge=0.0)
    nci_redeemable: float | None = Field(default=None, ge=0.0)
    l_env_lit: float | None = Field(default=None, ge=0.0)
    c_unrestricted_corp: float | None = Field(default=None, ge=0.0)
    c_total_cash_and_equivalents: float | None = Field(default=None, ge=0.0)
    c_restricted: float | None = Field(default=None, ge=0.0)
    c_settlement_float: float | None = Field(default=None, ge=0.0)
    c_custodial_funds: float | None = Field(default=None, ge=0.0)

    @model_validator(mode="after")
    def _validate_override_compliance(self) -> SecForensicsOverride:
        for txt in (self.cik, self.filing_form, self.filing_date):
            if txt:
                ensure_no_blocked_tickers_in_text(txt)
        return self


class ForensicsCalculateRequest(WebRequestModel):
    ticker: TickerStr
    quote_basis: QuoteBasis | None = None
    p_raw_per_share: float | None = Field(default=None, gt=0.0)
    headline_amount_usd: float | None = Field(default=None, gt=0.0)
    v_low: float | None = Field(default=None, gt=0.0)
    v_high: float | None = Field(default=None, gt=0.0)
    p_unaffected: float | None = Field(default=None, gt=0.0)
    p_live: float | None = Field(default=None, gt=0.0)
    unaffected_mcap_usd: float | None = Field(default=None, gt=0.0)
    unaffected_date: str | None = None
    gics_sector: str | None = None
    sector_etf_now: float | None = Field(default=None, gt=0.0)
    sector_etf_unaffected: float | None = Field(default=None, gt=0.0)
    y_div_current: float | None = Field(default=None, ge=0.0, lt=1.0)
    y_div_perm_multiplier: float | None = Field(default=None, ge=0.0, le=1.0)
    duration_tier: DurationTier = DurationTier.B
    buyer_vote_required: Literal[0, 1] = 0
    track: DealTrack = DealTrack.TRACK_2A
    misread_type: MisreadType = MisreadType.NONE
    force_refresh: bool = False
    forensics_override: SecForensicsOverride | None = None

    @model_validator(mode="after")
    def _validate_inputs(self) -> ForensicsCalculateRequest:
        for txt in (self.unaffected_date, self.gics_sector):
            if txt:
                ensure_no_blocked_tickers_in_text(txt)
        if self.v_low is not None and self.v_high is not None and self.v_high < self.v_low:
            raise ValueError(f"v_high ({self.v_high}) must be >= v_low ({self.v_low})")
        if self.quote_basis in {QuoteBasis.EQV_USD, QuoteBasis.EV_USD, QuoteBasis.AMBIGUOUS_USD}:
            if self.headline_amount_usd is None:
                raise ValueError(f"headline_amount_usd is required for quote_basis={self.quote_basis.value}")
        if self.quote_basis in {
            QuoteBasis.RANGE_PER_SHARE,
            QuoteBasis.RANGE_EQV_USD,
            QuoteBasis.RANGE_EV_USD,
        }:
            if self.v_low is None or self.v_high is None:
                raise ValueError(f"v_low and v_high are required for quote_basis={self.quote_basis.value}")
        return self


class ForensicsCalculateResponse(WebResponseModel):
    ticker: TickerStr
    company_name: str
    forensics_input: SecForensicsInput
    forensics: Gate5AForensicsResult
    forensics_result: Gate5AForensicsResult
    forensics_step: GateStepResult
    market_telemetry: MarketTelemetry
    p_adj_result: PAdjResult | None = None
    s_arb: float | None = None
    y_div_perm: float | None = None
    d_pin: float | None = None
    p_pin: float | None = None
    p_break: float | None = None
    ladders: SizingAndLadderResult | None = None
    macro_stress_active: bool
    c_max_usd: float
    p_unaffected: float
    p_live: float
    forensics_source_mode: str
    market_source_mode: str
    zero_auto_trade: Literal[True] = True
    hitl_only: Literal[True] = True


class ScoopEvaluateRequest(WebRequestModel):
    deal_id: str | None = Field(default=None, min_length=1, max_length=64)
    ticker: TickerStr | None = None
    headline: str | None = None
    raw_text: str = ""
    scoop_text: str | None = None
    url: str | None = None
    source_outlet: str | None = None
    target_name: str | None = None
    acquirer_name: str | None = None
    gics_sector: str | None = None
    financing_group: str | None = None
    published_at_utc: datetime | None = None
    scoop_timestamp_utc: datetime | None = None
    eval_timestamp_utc: datetime | None = None
    eur_usd_fx_rate: float | None = Field(default=None, gt=0.0)
    buyer_type: Literal["STRATEGIC", "PE_SPONSOR", "CONSORTIUM", "UNKNOWN"] = "STRATEGIC"
    single_buyer: bool | None = None
    buyer_sp_rating: str | None = None
    buyer_moodys_rating: str | None = None
    at_rule_6190_collar: bool | None = None
    active_human_monitoring: bool = False
    unattended_resting_bid: bool = False
    misread_type: MisreadType | None = None
    user_adverse_selection_confirmed: bool = False
    user_adverse_selection_rationale: str | None = None
    unaffected_date: str | None = None
    p_live_override: float | None = Field(default=None, gt=0.0)
    p_unaffected_override: float | None = Field(default=None, gt=0.0)
    p_session_low_override: float | None = Field(default=None, gt=0.0)
    bid_ask_spread_pct_override: float | None = Field(default=None, ge=0.0)
    depth_within_50bps_usd_override: float | None = Field(default=None, ge=0.0)
    y_div_current_override: float | None = Field(default=None, ge=0.0, lt=1.0)
    y_div_perm_multiplier_override: float | None = Field(default=None, ge=0.0, le=1.0)
    quote_basis_override: QuoteBasis | None = None
    p_raw_per_share_override: float | None = Field(default=None, gt=0.0)
    headline_amount_usd_override: float | None = Field(default=None, gt=0.0)
    v_low_override: float | None = Field(default=None, gt=0.0)
    v_high_override: float | None = Field(default=None, gt=0.0)
    consideration_type: ConsiderationType | None = None
    is_fda_approved_commercial_biopharma_bolton: bool = False
    buyer_unrestricted_cash_usd: float | None = Field(default=None, ge=0.0)
    buyer_revolver_avail_usd: float | None = Field(default=None, ge=0.0)
    buyer_debt_capacity_at_275x_usd: float | None = Field(default=None, ge=0.0)
    buyer_pf_net_debt_to_ebitda: float | None = Field(default=None, ge=0.0)
    duration_tier: DurationTier | None = None
    buyer_vote_required: Literal[0, 1] | None = None
    is_number_1_vs_number_2_horizontal_overlap: bool | None = None
    horizontal_us_share: float | None = Field(default=None, ge=0.0, le=1.0)
    has_active_ftc_doj_litigation: bool | None = None
    has_cfius_risk: bool | None = None
    clean_nw_usd: float | None = Field(default=None, gt=0.0)
    require_immediate_fill: bool = False
    persist: bool = True
    force_refresh: bool = False
    market: Gate0MarketInput | None = None
    wire: Gate1WireInput | None = None
    track_input: Gate2TrackInput | None = None
    solvency: Gate3SolvencyInput | None = None
    antitrust: Gate4AntitrustInput | None = None
    valuation: DealValuationInput | None = None
    forensics: SecForensicsInput | None = None
    macro: MacroContextInput | None = None
    active_positions: tuple[ActivePositionRef, ...] | None = None

    @model_validator(mode="after")
    def _validate_scoop_request(self) -> ScoopEvaluateRequest:
        for txt in (
            self.deal_id,
            self.headline,
            self.raw_text,
            self.scoop_text,
            self.url,
            self.source_outlet,
            self.target_name,
            self.acquirer_name,
            self.gics_sector,
            self.financing_group,
            self.buyer_sp_rating,
            self.buyer_moodys_rating,
            self.user_adverse_selection_rationale,
            self.unaffected_date,
        ):
            if txt:
                ensure_no_blocked_tickers_in_text(txt)

        if self.forensics is not None:
            for txt in (
                self.forensics.cik,
                self.forensics.filing_form,
                self.forensics.filing_date,
            ):
                if txt:
                    ensure_no_blocked_tickers_in_text(txt)
            if self.forensics.raw_payload:
                ensure_no_blocked_tickers_in_value(self.forensics.raw_payload)

        if self.v_low_override is not None and self.v_high_override is not None:
            if self.v_high_override < self.v_low_override:
                raise ValueError("v_high_override must be >= v_low_override")

        has_text = bool(
            (self.headline and self.headline.strip())
            or self.raw_text.strip()
            or (self.scoop_text and self.scoop_text.strip())
        )
        if self.wire is None and not has_text:
            raise ValueError("Provide either 'wire' or non-empty 'headline' / 'raw_text'.")
        return self


class ScoopEvaluateResponse(GateEvaluationResult):
    model_config = ConfigDict(frozen=True, allow_inf_nan=False)

    parsed_scoop: ParsedScoop | None = None
    market_telemetry: MarketTelemetry | None = None
    market_source_mode: str
    forensics_source_mode: str
    macro_source_mode: str
    solvency_assumed_from_headline: bool
    persisted: bool
    hitl_only: Literal[True] = True


class OpenPositionRequest(WebRequestModel):
    position_id: str | None = Field(default=None, min_length=1, max_length=64)
    deal_id: str | None = Field(default=None, min_length=1, max_length=64)
    ticker: TickerStr | None = None
    gics_sector: str = ""
    acquirer_name: str = ""
    financing_group: str | None = None
    track: TrackType | None = None
    c_max_usd: float | None = Field(default=None, gt=0.0)
    l1_price: float | None = Field(default=None, gt=0.0)
    l2_price: float | None = Field(default=None, gt=0.0)
    l3_price: float | None = Field(default=None, gt=0.0)
    l1_final: float | None = Field(default=None, gt=0.0)
    l2_final: float | None = Field(default=None, gt=0.0)
    l3_final: float | None = Field(default=None, gt=0.0)
    l1_shares: float | None = Field(default=None, ge=0.0)
    l2_shares: float | None = Field(default=None, ge=0.0)
    l3_shares: float | None = Field(default=None, ge=0.0)
    clock_started_at_utc: datetime | None = None
    clean_nw_usd: float | None = Field(default=None, gt=0.0)

    @model_validator(mode="after")
    def _validate_open(self) -> OpenPositionRequest:
        for txt in (self.position_id, self.deal_id, self.gics_sector, self.acquirer_name, self.financing_group):
            if txt:
                ensure_no_blocked_tickers_in_text(txt)
        if self.deal_id is None and self.ticker is None:
            raise ValueError("Either deal_id or ticker is required to open an active position.")
        return self


class RecordFillRequest(WebRequestModel):
    tranche: Literal["L1", "L2", "L3"]
    price: float = Field(gt=0.0)
    shares: float = Field(gt=0.0)
    filled_at_utc: datetime | None = None
    override_velocity_pause: bool = False
    notes: str | None = None

    @model_validator(mode="after")
    def _validate_notes(self) -> RecordFillRequest:
        if self.notes:
            ensure_no_blocked_tickers_in_text(self.notes)
        return self


class Poll8KRequest(WebRequestModel):
    force_refresh: bool = True
    p_8k_override: float | None = Field(default=None, gt=0.0)
    d_pin_actual_override: float | None = Field(default=None, ge=0.0, lt=1.0)
    da_detected_at_utc: datetime | None = None
    simulate_da_detected: bool = False


class ExclusivityExtensionRequest(WebRequestModel):
    exclusivity_pr_confirmed: bool = True
    notes: str | None = None

    @model_validator(mode="after")
    def _validate_notes(self) -> ExclusivityExtensionRequest:
        if self.notes:
            ensure_no_blocked_tickers_in_text(self.notes)
        return self


class ClosePositionRequest(WebRequestModel):
    exit_price: float | None = Field(default=None, gt=0.0)
    status: Literal["CLOSED", "EXITED", "CANCELLED"] = "CLOSED"
    notes: str | None = None

    @model_validator(mode="after")
    def _validate_notes(self) -> ClosePositionRequest:
        if self.notes:
            ensure_no_blocked_tickers_in_text(self.notes)
        return self


class BacktestRunRequest(WebRequestModel):
    run_id: str = Field(default="control_2026_run", min_length=1, max_length=64)
    persist: bool = True
    include_live_deals: bool = False

    @model_validator(mode="after")
    def _validate_run_id(self) -> BacktestRunRequest:
        ensure_no_blocked_tickers_in_text(self.run_id)
        return self


class ExecutionEventResponse(WebResponseModel):
    event_id: int
    position_id: str | None
    deal_id: str | None
    ticker: TickerStr
    event_type: str
    tranche: str | None = None
    price: float | None = None
    shares: float | None = None
    notes: str | None = None
    event_timestamp_utc: str


class PositionResponse(WebResponseModel):
    position_id: str
    deal_id: str | None
    ticker: TickerStr
    gics_sector: str | None
    acquirer_name: str | None
    track: str
    c_max_usd: float
    l1_price: float | None
    l2_price: float | None
    l3_price: float | None
    l1_shares: float
    l2_shares: float
    l3_shares: float
    l1_filled_at: str | None
    l2_filled_at: str | None
    l3_filled_at: str | None
    velocity_breaker_paused: bool
    clock_days: int
    clock_started_at: str | None
    exclusivity_extended: bool
    clock_expires_at: str | None
    da_8k_detected_at: str | None
    p_8k: float | None
    d_pin_actual: float | None
    exit_half1_price: float | None
    exit_half2_price: float | None
    exit_walkdown_at: str | None
    status: str
    created_at: str
    clock_state: ClockState | None = None
    velocity_breaker: VelocityBreakerResult | None = None
    exit_ticket: Post8KExitTicket | None = None
    execution_events: tuple[ExecutionEventResponse, ...] = ()
    zero_auto_trade: Literal[True] = True
    hitl_only: Literal[True] = True


def get_settings_dep(request: Request) -> AppSettings:
    return getattr(request.app.state, "settings", None) or get_settings()


def get_rules_dep(request: Request) -> RulesConfig:
    return getattr(request.app.state, "rules", None) or get_rules()


def get_db_path_dep(request: Request) -> Path | str:
    return resolve_db_path(getattr(request.app.state, "db_path", None))


def get_db_session(db_path: Path | str = Depends(get_db_path_dep)) -> Iterator[Session]:
    factory = get_session_factory(db_path)
    session = factory()
    try:
        yield session
    finally:
        session.close()


def get_sec_client(
    request: Request,
    db_path: Path | str = Depends(get_db_path_dep),
    rules: RulesConfig = Depends(get_rules_dep),
    settings: AppSettings = Depends(get_settings_dep),
) -> SecEdgarClient:
    custom = getattr(request.app.state, "sec_client", None)
    if custom is not None:
        return custom
    return SecEdgarClient(
        db_path=db_path,
        rules=rules,
        user_agent=settings.sec_user_agent,
        offline_only=bool(getattr(request.app.state, "offline_only", False)),
    )


def get_macro_collector(
    request: Request,
    db_path: Path | str = Depends(get_db_path_dep),
    rules: RulesConfig = Depends(get_rules_dep),
) -> MacroMarketCollector:
    custom = getattr(request.app.state, "macro_collector", None)
    if custom is not None:
        return custom
    return MacroMarketCollector(
        db_path=db_path,
        rules=rules,
        offline_only=bool(getattr(request.app.state, "offline_only", False)),
    )


def get_wire_collector(
    request: Request,
    db_path: Path | str = Depends(get_db_path_dep),
    rules: RulesConfig = Depends(get_rules_dep),
    settings: AppSettings = Depends(get_settings_dep),
    macro_collector: MacroMarketCollector = Depends(get_macro_collector),
) -> WireIngestCollector:
    custom = getattr(request.app.state, "wire_collector", None)
    if custom is not None:
        return custom
    return WireIngestCollector(
        db_path=db_path,
        rules=rules,
        user_agent=settings.sec_user_agent,
        fx_collector=macro_collector,
        offline_only=bool(getattr(request.app.state, "offline_only", False)),
    )


def _latest_macro_from_db(session: Session, rules: RulesConfig) -> MacroSnapshotResult:
    row = session.query(MacroSnapshot).order_by(MacroSnapshot.snapshot_id.desc()).first()
    if row is None:
        stress = evaluate_macro_stress(18.5, 5.0, hy_oas_pct=0.0320, dtb3_pct=0.0450, dff_pct=0.0450, rules=rules)
        return MacroSnapshotResult(
            vix=18.5,
            hy_oas_pct=0.0320,
            hy_oas_5d_chg_bps=5.0,
            dtb3_pct=0.0450,
            dff_pct=0.0450,
            stress_active=stress.stress_active,
            c_max_usd=stress.c_max_usd,
            max_concurrent_positions=stress.max_concurrent_positions,
            delta_d_stress=stress.delta_d_stress,
            stress_state=stress,
            source="DEFAULT_BASELINE",
            source_mode=FetchSourceMode.CURATED_OFFLINE,
            fetched_at_utc=utc_now_iso(),
            snapshot_id=None,
        )
    stress = evaluate_macro_stress(
        vix=row.vix,
        hy_oas_5d_chg_bps=row.hy_oas_5d_chg_bps,
        hy_oas_pct=row.hy_oas_pct,
        dtb3_pct=row.dtb3_pct,
        dff_pct=row.dff_pct,
        rules=rules,
    )
    return MacroSnapshotResult(
        vix=row.vix,
        hy_oas_pct=row.hy_oas_pct,
        hy_oas_5d_chg_bps=row.hy_oas_5d_chg_bps,
        dtb3_pct=row.dtb3_pct if row.dtb3_pct is not None else 0.0450,
        dff_pct=row.dff_pct,
        stress_active=stress.stress_active,
        c_max_usd=stress.c_max_usd,
        max_concurrent_positions=stress.max_concurrent_positions,
        delta_d_stress=stress.delta_d_stress,
        stress_state=stress,
        source=row.source,
        source_mode=FetchSourceMode.CACHE_STALE_FALLBACK,
        fetched_at_utc=row.fetched_at,
        snapshot_id=row.snapshot_id,
    )


def _build_position_response(
    pos: ActivePosition,
    session: Session,
    rules: RulesConfig,
    *,
    now_utc: datetime | None = None,
) -> PositionResponse:
    eval_dt = now_utc or datetime.now(timezone.utc)
    track_enum = TrackType(pos.track)

    clock_state: ClockState | None = None
    if pos.clock_started_at and pos.clock_expires_at:
        clock_state = evaluate_clock_status(
            ClockState(
                track=track_enum,
                clock_days=pos.clock_days,
                clock_started_at_utc=_parse_iso_utc(pos.clock_started_at),
                clock_expires_at_utc=_parse_iso_utc(pos.clock_expires_at),
                exclusivity_extended=bool(pos.exclusivity_extended),
            ),
            eval_dt,
        )

    vb_result: VelocityBreakerResult | None = None
    if pos.l1_filled_at:
        vb_result = evaluate_velocity_breaker(
            _parse_iso_utc(pos.l1_filled_at),
            _parse_iso_utc(pos.l2_filled_at) if pos.l2_filled_at else None,
            rules=rules,
        )

    filled_shares = 0
    weighted_cost = 0.0
    for filled_at, sh, px in (
        (pos.l1_filled_at, pos.l1_shares, pos.l1_price),
        (pos.l2_filled_at, pos.l2_shares, pos.l2_price),
        (pos.l3_filled_at, pos.l3_shares, pos.l3_price),
    ):
        if filled_at is not None and sh > 0:
            int_sh = int(round(sh))
            filled_shares += int_sh
            if px is not None and px > 0:
                weighted_cost += int_sh * px

    total_shares_for_exit = (
        filled_shares
        if filled_shares > 0
        else int(round((pos.l1_shares or 0.0) + (pos.l2_shares or 0.0) + (pos.l3_shares or 0.0)))
    )
    avg_entry = (weighted_cost / filled_shares) if (filled_shares > 0 and weighted_cost > 0.0) else None

    exit_ticket: Post8KExitTicket | None = None
    if pos.da_8k_detected_at and pos.p_8k is not None:
        exit_ticket = build_post_8k_exit_ticket(
            pos.ticker,
            _parse_iso_utc(pos.da_8k_detected_at),
            pos.p_8k,
            total_shares_for_exit,
            pos.d_pin_actual if pos.d_pin_actual is not None else 0.025,
            avg_entry_price=avg_entry,
            rules=rules,
        )

    events = (
        session.query(ExecutionEvent)
        .filter(ExecutionEvent.position_id == pos.position_id)
        .order_by(ExecutionEvent.event_id.asc())
        .all()
    )
    event_models = tuple(
        ExecutionEventResponse(
            event_id=ev.event_id,
            position_id=ev.position_id,
            deal_id=ev.deal_id,
            ticker=ev.ticker,
            event_type=ev.event_type,
            tranche=ev.tranche,
            price=ev.price,
            shares=ev.shares,
            notes=ev.notes,
            event_timestamp_utc=ev.event_timestamp_utc,
        )
        for ev in events
    )

    return PositionResponse(
        position_id=pos.position_id,
        deal_id=pos.deal_id,
        ticker=pos.ticker,
        gics_sector=pos.gics_sector,
        acquirer_name=pos.acquirer_name,
        track=pos.track,
        c_max_usd=pos.c_max_usd,
        l1_price=pos.l1_price,
        l2_price=pos.l2_price,
        l3_price=pos.l3_price,
        l1_shares=pos.l1_shares,
        l2_shares=pos.l2_shares,
        l3_shares=pos.l3_shares,
        l1_filled_at=pos.l1_filled_at,
        l2_filled_at=pos.l2_filled_at,
        l3_filled_at=pos.l3_filled_at,
        velocity_breaker_paused=bool(pos.velocity_breaker_paused),
        clock_days=pos.clock_days,
        clock_started_at=pos.clock_started_at,
        exclusivity_extended=bool(pos.exclusivity_extended),
        clock_expires_at=pos.clock_expires_at,
        da_8k_detected_at=pos.da_8k_detected_at,
        p_8k=pos.p_8k,
        d_pin_actual=pos.d_pin_actual,
        exit_half1_price=pos.exit_half1_price,
        exit_half2_price=pos.exit_half2_price,
        exit_walkdown_at=pos.exit_walkdown_at,
        status=pos.status,
        created_at=pos.created_at,
        clock_state=clock_state,
        velocity_breaker=vb_result,
        exit_ticket=exit_ticket,
        execution_events=event_models,
    )


def _merge_forensics_override(
    ticker: str,
    base: SecForensicsSnapshot | None,
    override: SecForensicsOverride | None,
) -> tuple[SecForensicsInput, str, str]:
    if base is None and (override is None or override.n_basic is None):
        raise CollectorUnavailableError(f"SEC forensics unavailable for {ticker} and no override supplied.")

    if base is not None:
        data = base.to_sec_forensics_input().model_dump()
        company_name = base.company_name
        source_mode = base.source_mode.value
    else:
        assert override is not None and override.n_basic is not None
        data = {
            "ticker": ticker,
            "cik": override.cik,
            "filing_form": override.filing_form or "10-Q",
            "filing_date": override.filing_date or utc_now_iso()[:10],
            "n_basic": override.n_basic,
            "n_rsu_psu": 0.0,
            "option_tranches": (),
            "n_options_tsm_override": None,
            "n_converts": 0.0,
            "convertible_debt_usd": 0.0,
            "fundamental_change_grid_parsed": False,
            "n_makewhole_buf_parsed": 0.0,
            "d_par": 0.0,
            "pref_coc": 0.0,
            "nci_redeemable": 0.0,
            "l_env_lit": 0.0,
            "c_unrestricted_corp": None,
            "c_total_cash_and_equivalents": None,
            "c_restricted": 0.0,
            "c_settlement_float": 0.0,
            "c_custodial_funds": 0.0,
            "raw_payload": {"source": "MANUAL_OVERRIDE"},
        }
        company_name = f"{ticker} Corp."
        source_mode = "MANUAL_OVERRIDE"

    if override is not None:
        ov_dict = override.model_dump(exclude_none=True)
        if "option_tranches" in ov_dict:
            ov_dict["option_tranches"] = tuple(
                OptionTranche(shares=tr["shares"], strike_price=tr["strike_price"])
                for tr in ov_dict["option_tranches"]
            )
        data.update(ov_dict)

    return SecForensicsInput.model_validate(data), company_name, source_mode


def create_app(
    *,
    db_path: str | Path | None = None,
    rules: RulesConfig | None = None,
    settings: AppSettings | None = None,
    sec_client: SecEdgarClient | None = None,
    macro_collector: MacroMarketCollector | None = None,
    wire_collector: WireIngestCollector | None = None,
    offline_only: bool = False,
) -> FastAPI:
    """Create and configure the Arb Cannon v2.0 FastAPI HITL application."""

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> Iterator[None]:
        init_db(resolve_db_path(getattr(application.state, "db_path", None)))
        try:
            yield
        finally:
            if not getattr(application.state, "owns_custom_collectors", False):
                close_default_transport()

    application = FastAPI(
        title="Arb Cannon v2.0 — HITL Merger-Arbitrage Decision Terminal",
        version=(rules or get_rules()).version,
        description=(
            "Personal production, zero-auto-trade, human-in-the-loop merger-arbitrage "
            "decision terminal, live SEC EDGAR forensic calculator, and denominator-complete event tracker."
        ),
        lifespan=lifespan,
    )

    application.state.db_path = db_path
    application.state.rules = rules
    application.state.settings = settings
    application.state.sec_client = sec_client
    application.state.macro_collector = macro_collector
    application.state.wire_collector = wire_collector
    application.state.offline_only = offline_only
    application.state.owns_custom_collectors = any(
        x is not None for x in (sec_client, macro_collector, wire_collector)
    )

    if STATIC_DIR.is_dir():
        application.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
    application.state.templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

    @application.exception_handler(ComplianceBlockError)
    async def _compliance_block_handler(_request: Request, exc: ComplianceBlockError) -> JSONResponse:
        return JSONResponse(
            status_code=422,
            content={
                "detail": [{"type": "compliance_block", "msg": str(exc)}],
                "error": "COMPLIANCE_BLOCK_GOOG_GOOGL",
            },
        )

    @application.exception_handler(CollectorUnavailableError)
    async def _collector_unavailable_handler(
        _request: Request, exc: CollectorUnavailableError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=503,
            content={"detail": str(exc), "error": "COLLECTOR_UNAVAILABLE"},
        )

    @application.exception_handler(ValueError)
    async def _value_error_handler(_request: Request, exc: ValueError) -> JSONResponse:
        return JSONResponse(
            status_code=422,
            content={"detail": str(exc), "error": "VALIDATION_ERROR"},
        )

    @application.get("/", response_class=HTMLResponse)
    def index(
        request: Request,
        cfg: RulesConfig = Depends(get_rules_dep),
        rt_settings: AppSettings = Depends(get_settings_dep),
    ) -> HTMLResponse:
        return application.state.templates.TemplateResponse(
            request=request,
            name="index.html",
            context={
                "rules": cfg,
                "settings": rt_settings,
                "zero_auto_trade": True,
                "hitl_only": True,
                "blocked_tickers": sorted(BLOCKED_TICKERS),
            },
        )

    @application.get("/api/health")
    def api_health(
        session: Session = Depends(get_db_session),
        cfg: RulesConfig = Depends(get_rules_dep),
        rt_settings: AppSettings = Depends(get_settings_dep),
    ) -> dict[str, Any]:
        journal_mode = str(session.execute(text("PRAGMA journal_mode;")).scalar() or "unknown").lower()
        deals_count = session.query(Deal).count()
        open_positions_count = (
            session.query(ActivePosition).filter(ActivePosition.status == "OPEN").count()
        )
        sec_forensics_count = session.query(SecForensics).count()
        backtest_rows_count = session.query(BacktestLedger).count()
        macro = _latest_macro_from_db(session, cfg)
        return {
            "status": "ok",
            "service": "arb_cannon_v2",
            "version": cfg.version,
            "host": rt_settings.host,
            "port": rt_settings.port,
            "db_journal_mode": journal_mode,
            "deals_count": deals_count,
            "open_positions_count": open_positions_count,
            "sec_forensics_count": sec_forensics_count,
            "backtest_rows_count": backtest_rows_count,
            "macro_stress_active": macro.stress_active,
            "c_max_usd": macro.c_max_usd,
            "max_concurrent_positions": macro.max_concurrent_positions,
            "delta_d_stress": macro.delta_d_stress,
            "blocked_tickers": sorted(BLOCKED_TICKERS),
            "zero_auto_trade": True,
            "hitl_only": True,
            "timestamp_utc": utc_now_iso(),
        }

    @application.get("/api/macro", response_model=MacroApiResponse)
    def api_get_macro(
        macro_collector: MacroMarketCollector = Depends(get_macro_collector),
    ) -> MacroApiResponse:
        snap = macro_collector.load_latest_macro_snapshot()
        if snap is None:
            snap = macro_collector.fetch_macro_snapshot(
                persist=True, allow_offline_default=True, force_refresh=False
            )
        return MacroApiResponse(**snap.model_dump(mode="json"), snapshot=snap)

    @application.post("/api/macro/refresh", response_model=MacroApiResponse)
    def api_refresh_macro(
        req: MacroRefreshRequest,
        macro_collector: MacroMarketCollector = Depends(get_macro_collector),
    ) -> MacroApiResponse:
        snap = macro_collector.fetch_macro_snapshot(
            persist=True, allow_offline_default=True, force_refresh=req.force_refresh
        )
        return MacroApiResponse(**snap.model_dump(mode="json"), snapshot=snap)

    @application.get("/api/wire", response_model=WirePollApiResponse)
    def api_get_wire(
        ma_only: bool = Query(default=False),
        refresh: bool = Query(default=False),
        wire_collector: WireIngestCollector = Depends(get_wire_collector),
    ) -> WirePollApiResponse:
        res = wire_collector.poll_rss_feeds(ma_only=ma_only, force_refresh=refresh)
        return WirePollApiResponse(**res.model_dump(mode="json"))

    @application.post("/api/wire/poll", response_model=WirePollApiResponse)
    def api_poll_wire(
        req: WirePollRequest,
        wire_collector: WireIngestCollector = Depends(get_wire_collector),
    ) -> WirePollApiResponse:
        res = wire_collector.poll_rss_feeds(ma_only=req.ma_only, force_refresh=req.force_refresh)
        items = res.items
        if req.ticker_filter is not None:
            items = tuple(it for it in items if it.detected_ticker == req.ticker_filter)
        if req.query and req.query.strip():
            q = req.query.strip().lower()
            items = tuple(
                it for it in items if q in it.title.lower() or q in it.summary.lower()
            )
        return WirePollApiResponse(
            items=items,
            feed_statuses=res.feed_statuses,
            source_mode=res.source_mode.value,
            fetched_at_utc=res.fetched_at_utc,
        )

    @application.post("/api/forensics/calculate", response_model=ForensicsCalculateResponse)
    def api_forensics_calculate(
        req: ForensicsCalculateRequest,
        session: Session = Depends(get_db_session),
        cfg: RulesConfig = Depends(get_rules_dep),
        sec_client: SecEdgarClient = Depends(get_sec_client),
        macro_collector: MacroMarketCollector = Depends(get_macro_collector),
    ) -> ForensicsCalculateResponse:
        sec_snap: SecForensicsSnapshot | None = None
        try:
            sec_snap = sec_client.fetch_sec_forensics(
                req.ticker, allow_curated_fallback=True, force_refresh=req.force_refresh
            )
        except CollectorUnavailableError:
            if req.forensics_override is None or req.forensics_override.n_basic is None:
                raise

        forensics_input, sec_company_name, forensics_mode = _merge_forensics_override(
            req.ticker, sec_snap, req.forensics_override
        )

        try:
            mkt = macro_collector.fetch_market_telemetry(
                req.ticker,
                unaffected_date=req.unaffected_date,
                gics_sector=req.gics_sector,
                allow_curated_fallback=True,
                force_refresh=req.force_refresh,
            )
        except CollectorUnavailableError:
            if req.p_live is None and req.p_unaffected is None:
                raise
            p_unaff_fb = req.p_unaffected or req.p_live
            p_live_fb = req.p_live or req.p_unaffected
            assert p_unaff_fb is not None and p_live_fb is not None
            mcap_fb = req.unaffected_mcap_usd or (p_unaff_fb * forensics_input.n_basic)
            mkt = MarketTelemetry(
                ticker=req.ticker,
                company_name=sec_company_name,
                domicile="US",
                exchange="NASDAQ",
                gics_sector=req.gics_sector,
                unaffected_mcap_usd=mcap_fb,
                addv_20d_usd=max(cfg.min_addv_usd, 30_000_000.0),
                p_unaffected=p_unaff_fb,
                p_reference_close=p_unaff_fb,
                p_live=p_live_fb,
                p_session_low=p_live_fb,
                bid_ask_spread_pct=0.002,
                depth_within_50bps_usd=50_000.0,
                sector_etf_symbol="SPY",
                sector_etf_now=req.sector_etf_now or 1.0,
                sector_etf_unaffected=req.sector_etf_unaffected or 1.0,
                y_div_current=req.y_div_current or 0.0,
                source_mode=FetchSourceMode.CURATED_OFFLINE,
                fetched_at_utc=utc_now_iso(),
            )

        p_unaff = req.p_unaffected or mkt.p_unaffected
        p_live = req.p_live or mkt.p_live
        unaff_mcap = req.unaffected_mcap_usd or mkt.unaffected_mcap_usd
        etf_now = req.sector_etf_now or mkt.sector_etf_now
        etf_unaff = req.sector_etf_unaffected or mkt.sector_etf_unaffected
        y_div = req.y_div_current if req.y_div_current is not None else mkt.y_div_current

        resolved_qb = req.quote_basis
        p_raw = req.p_raw_per_share
        headline_amt = req.headline_amount_usd
        if resolved_qb is None:
            if req.v_low is not None and req.v_high is not None:
                resolved_qb = QuoteBasis.RANGE_PER_SHARE
            elif headline_amt is not None:
                resolved_qb = QuoteBasis.EQV_USD
            else:
                resolved_qb = QuoteBasis.PER_SHARE
                if p_raw is None:
                    p_raw = p_live

        if resolved_qb == QuoteBasis.PER_SHARE and p_raw is None:
            p_raw = p_live

        gate0_mkt = Gate0MarketInput(
            domicile=mkt.domicile,
            exchange=mkt.exchange,
            entity_structure=mkt.entity_structure,
            unaffected_mcap_usd=unaff_mcap,
            addv_20d_usd=mkt.addv_20d_usd,
            p_unaffected=p_unaff,
            p_reference_close=mkt.p_reference_close,
            p_live=p_live,
            p_session_low=mkt.p_session_low,
            bid_price=mkt.bid_price,
            ask_price=mkt.ask_price,
            bid_ask_spread_pct=mkt.bid_ask_spread_pct,
            depth_within_50bps_usd=mkt.depth_within_50bps_usd,
            sector_etf_now=etf_now,
            sector_etf_unaffected=etf_unaff,
            y_div_current=y_div,
            y_div_perm_multiplier=req.y_div_perm_multiplier,
        )
        valuation = DealValuationInput(
            quote_basis=resolved_qb,
            p_raw_per_share=p_raw,
            headline_amount_usd=headline_amt,
            v_low=req.v_low,
            v_high=req.v_high,
        )
        track_in = Gate2TrackInput(misread_type=req.misread_type)

        forensics_res, forensics_step = evaluate_gate5a_forensics(
            forensics_input, valuation, gate0_mkt, track_in, rules=cfg
        )
        p_adj_res = _compute_p_adj_from_valuation(valuation, forensics_res, cfg)

        macro_snap = _latest_macro_from_db(session, cfg)
        s_arb_val: float | None = None
        y_div_perm_val: float | None = None
        d_pin_val: float | None = None
        p_pin_val: float | None = None
        p_break_val: float | None = None
        ladders: SizingAndLadderResult | None = None

        if p_adj_res is not None and p_adj_res.is_valid:
            s_arb_val = compute_s_arb(macro_snap.hy_oas_pct, macro_snap.vix, rules=cfg)
            y_div_perm_val = compute_y_div_perm(
                y_div, multiplier_override=req.y_div_perm_multiplier, rules=cfg
            )
            t_exp = cfg.duration_tiers[req.duration_tier.value]
            d_pin_val = compute_d_pin(
                macro_snap.dtb3_pct,
                s_arb_val,
                y_div_perm_val,
                t_exp,
                i_buyer_vote=req.buyer_vote_required,
                delta_d_stress=macro_snap.delta_d_stress,
                rules=cfg,
            )
            pin_break = compute_pin_and_break(
                p_adj_res.p_adj, d_pin_val, p_unaff, etf_now, etf_unaff
            )
            p_pin_val = pin_break.p_pin
            p_break_val = pin_break.p_break
            ladders = compute_closed_form_ladders(
                req.ticker,
                TrackType(req.track.value),
                p_pin_val,
                p_break_val,
                macro_snap.dtb3_pct,
                p_live=p_live,
                c_max_usd=macro_snap.c_max_usd,
                macro_state=macro_snap.stress_state,
                rules=cfg,
            )

        return ForensicsCalculateResponse(
            ticker=req.ticker,
            company_name=mkt.company_name or sec_company_name,
            forensics_input=forensics_input,
            forensics=forensics_res,
            forensics_result=forensics_res,
            forensics_step=forensics_step,
            market_telemetry=mkt,
            p_adj_result=p_adj_res,
            s_arb=s_arb_val,
            y_div_perm=y_div_perm_val,
            d_pin=d_pin_val,
            p_pin=p_pin_val,
            p_break=p_break_val,
            ladders=ladders,
            macro_stress_active=macro_snap.stress_active,
            c_max_usd=macro_snap.c_max_usd,
            p_unaffected=p_unaff,
            p_live=p_live,
            forensics_source_mode=forensics_mode,
            market_source_mode=mkt.source_mode.value,
        )

    @application.post("/api/scoops/evaluate", response_model=ScoopEvaluateResponse)
    def api_scoops_evaluate(
        req: ScoopEvaluateRequest,
        session: Session = Depends(get_db_session),
        db_path: Path | str = Depends(get_db_path_dep),
        cfg: RulesConfig = Depends(get_rules_dep),
        sec_client: SecEdgarClient = Depends(get_sec_client),
        macro_collector: MacroMarketCollector = Depends(get_macro_collector),
        wire_collector: WireIngestCollector = Depends(get_wire_collector),
    ) -> ScoopEvaluateResponse:
        parsed_scoop: ParsedScoop | None = None
        raw_body = req.raw_text.strip() or (req.scoop_text or "").strip()

        if req.wire is None:
            if raw_body.startswith("{"):
                parsed_scoop = wire_collector.parse_scoop(raw_body)
            else:
                resolved_headline = (req.headline or "").strip() or (
                    raw_body.splitlines()[0].strip() if raw_body else ""
                )
                if not resolved_headline:
                    raise ValueError("Provide non-empty 'headline' or 'raw_text' / 'scoop_text'.")
                paste_req = ScoopPasteRequest(
                    headline=resolved_headline,
                    raw_text=raw_body,
                    url=req.url,
                    source_outlet=req.source_outlet,
                    ticker=req.ticker,
                    published_at_utc=req.published_at_utc or req.scoop_timestamp_utc,
                    eur_usd_fx_rate=req.eur_usd_fx_rate,
                    acquirer_name=req.acquirer_name,
                    target_name=req.target_name,
                    buyer_type=req.buyer_type,
                    buyer_sp_rating=req.buyer_sp_rating,
                    buyer_moodys_rating=req.buyer_moodys_rating,
                    active_human_monitoring=req.active_human_monitoring,
                    unattended_resting_bid=req.unattended_resting_bid,
                    user_adverse_selection_confirmed=req.user_adverse_selection_confirmed,
                    user_adverse_selection_rationale=req.user_adverse_selection_rationale,
                )
                parsed_scoop = wire_collector.parse_scoop(paste_req)

        resolved_ticker = (
            req.ticker
            or (parsed_scoop.ticker if parsed_scoop is not None else None)
            or (req.forensics.ticker if req.forensics is not None else None)
        )
        if not resolved_ticker:
            raise ValueError("Unable to identify target ticker from scoop; supply 'ticker'.")
        resolved_ticker = validate_ticker_allowed(resolved_ticker)

        # Hydrate SEC forensics first so n_basic / company_name are available for offline market fallback
        forensics_source_mode = "REQUEST_OVERRIDE"
        sec_company_name = req.target_name or f"{resolved_ticker} Corp."
        if req.forensics is not None:
            forensics_in: SecForensicsInput | None = req.forensics
        else:
            try:
                sec_snap = sec_client.fetch_sec_forensics(
                    resolved_ticker, allow_curated_fallback=True, force_refresh=req.force_refresh
                )
                forensics_in = sec_snap.to_sec_forensics_input()
                forensics_source_mode = sec_snap.source_mode.value
                sec_company_name = sec_snap.company_name
            except CollectorUnavailableError:
                forensics_in = None
                forensics_source_mode = "UNAVAILABLE"

        # Hydrate market telemetry
        mkt_telemetry: MarketTelemetry | None = None
        market_source_mode = "REQUEST_OVERRIDE"
        if req.market is not None:
            market_in = req.market
        else:
            try:
                mkt_telemetry = macro_collector.fetch_market_telemetry(
                    resolved_ticker,
                    unaffected_date=req.unaffected_date,
                    gics_sector=req.gics_sector,
                    depth_override_usd=req.depth_within_50bps_usd_override,
                    allow_curated_fallback=True,
                    force_refresh=req.force_refresh,
                )
                market_source_mode = mkt_telemetry.source_mode.value
            except CollectorUnavailableError:
                if req.p_live_override is None and req.p_unaffected_override is None:
                    raise
                p_unaff_fb = req.p_unaffected_override or req.p_live_override
                p_live_fb = req.p_live_override or req.p_unaffected_override
                assert p_unaff_fb is not None and p_live_fb is not None
                mcap_fb = (p_unaff_fb * forensics_in.n_basic) if forensics_in is not None else 0.0
                mkt_telemetry = MarketTelemetry(
                    ticker=resolved_ticker,
                    company_name=sec_company_name,
                    domicile="US",
                    exchange="NASDAQ",
                    gics_sector=req.gics_sector,
                    unaffected_mcap_usd=mcap_fb,
                    addv_20d_usd=max(cfg.min_addv_usd, 30_000_000.0),
                    p_unaffected=p_unaff_fb,
                    p_reference_close=p_unaff_fb,
                    p_live=p_live_fb,
                    p_session_low=req.p_session_low_override or p_live_fb,
                    bid_price=None,
                    ask_price=None,
                    bid_ask_spread_pct=(
                        req.bid_ask_spread_pct_override
                        if req.bid_ask_spread_pct_override is not None
                        else 0.002
                    ),
                    depth_within_50bps_usd=(
                        req.depth_within_50bps_usd_override
                        if req.depth_within_50bps_usd_override is not None
                        else 50_000.0
                    ),
                    depth_source=(
                        "ORDER_BOOK"
                        if req.depth_within_50bps_usd_override is not None
                        else "CURATED_FALLBACK"
                    ),
                    sector_etf_symbol="SPY",
                    sector_etf_now=1.0,
                    sector_etf_unaffected=1.0,
                    y_div_current=(
                        req.y_div_current_override if req.y_div_current_override is not None else 0.0
                    ),
                    source_mode=FetchSourceMode.CURATED_OFFLINE,
                    fetched_at_utc=utc_now_iso(),
                )
                market_source_mode = "REQUEST_OVERRIDE"

            base_mkt = mkt_telemetry.to_gate0_market_input()
            clear_bid_ask = (
                req.bid_ask_spread_pct_override is not None
                or req.p_live_override is not None
            )
            p_unaff_resolved = req.p_unaffected_override or base_mkt.p_unaffected
            unaff_mcap_resolved = (
                base_mkt.unaffected_mcap_usd
                if base_mkt.unaffected_mcap_usd > 0.0
                else (p_unaff_resolved * forensics_in.n_basic if forensics_in is not None else 0.0)
            )
            market_in = Gate0MarketInput(
                domicile=base_mkt.domicile,
                exchange=base_mkt.exchange,
                entity_structure=base_mkt.entity_structure,
                unaffected_mcap_usd=unaff_mcap_resolved,
                addv_20d_usd=base_mkt.addv_20d_usd,
                p_unaffected=p_unaff_resolved,
                p_reference_close=(
                    req.p_unaffected_override
                    if req.p_unaffected_override is not None
                    else base_mkt.p_reference_close
                ),
                p_live=req.p_live_override or base_mkt.p_live,
                p_session_low=req.p_session_low_override or base_mkt.p_session_low,
                bid_price=None if clear_bid_ask else base_mkt.bid_price,
                ask_price=None if clear_bid_ask else base_mkt.ask_price,
                bid_ask_spread_pct=(
                    req.bid_ask_spread_pct_override
                    if req.bid_ask_spread_pct_override is not None
                    else base_mkt.bid_ask_spread_pct
                ),
                depth_within_50bps_usd=(
                    req.depth_within_50bps_usd_override
                    if req.depth_within_50bps_usd_override is not None
                    else base_mkt.depth_within_50bps_usd
                ),
                sector_etf_now=base_mkt.sector_etf_now,
                sector_etf_unaffected=base_mkt.sector_etf_unaffected,
                y_div_current=(
                    req.y_div_current_override
                    if req.y_div_current_override is not None
                    else base_mkt.y_div_current
                ),
                y_div_perm_multiplier=req.y_div_perm_multiplier_override,
            )

        # Hydrate macro context
        macro_source_mode = "REQUEST_OVERRIDE"
        if req.macro is not None:
            macro_in = req.macro
        else:
            macro_snap = macro_collector.load_latest_macro_snapshot()
            if macro_snap is None:
                macro_snap = macro_collector.fetch_macro_snapshot(
                    persist=False, allow_offline_default=True, force_refresh=False
                )
            macro_in = macro_snap.to_macro_context_input()
            macro_source_mode = macro_snap.source_mode.value

        # Hydrate Gate 1 wire input
        wire_in = req.wire or (
            parsed_scoop.to_gate1_wire_input()
            if parsed_scoop is not None
            else Gate1WireInput(
                source_outlet=req.source_outlet or "UNKNOWN",
                headline=req.headline or raw_body,
                scoop_text=req.scoop_text or req.raw_text,
            )
        )

        # Hydrate valuation
        if req.valuation is not None:
            val_in = req.valuation
        elif (
            req.quote_basis_override is not None
            or req.p_raw_per_share_override is not None
            or req.headline_amount_usd_override is not None
            or req.v_low_override is not None
        ):
            qb = req.quote_basis_override or (
                QuoteBasis.RANGE_PER_SHARE
                if (req.v_low_override is not None and req.v_high_override is not None)
                else (
                    QuoteBasis.EQV_USD
                    if req.headline_amount_usd_override is not None
                    else QuoteBasis.PER_SHARE
                )
            )
            val_in = DealValuationInput(
                quote_basis=qb,
                p_raw_per_share=req.p_raw_per_share_override,
                headline_amount_usd=req.headline_amount_usd_override,
                v_low=req.v_low_override,
                v_high=req.v_high_override,
            )
        elif parsed_scoop is not None and parsed_scoop.to_valuation_input() is not None:
            val_in = parsed_scoop.to_valuation_input()
            assert val_in is not None
        else:
            val_in = DealValuationInput(
                quote_basis=QuoteBasis.PER_SHARE,
                p_raw_per_share=market_in.p_live,
            )

        # Hydrate Gate 2 track input
        if req.track_input is not None:
            track_in = req.track_input
        else:
            base_ti = parsed_scoop.to_track_input_defaults() if parsed_scoop is not None else Gate2TrackInput()
            track_in = Gate2TrackInput(
                has_near_term_phrasing=base_ti.has_near_term_phrasing,
                has_uncommitted_or_complex_lbo_debt=base_ti.has_uncommitted_or_complex_lbo_debt,
                has_formal_exclusivity_pr=base_ti.has_formal_exclusivity_pr,
                buyer_type=req.buyer_type if req.buyer_type != "STRATEGIC" else base_ti.buyer_type,
                single_buyer=req.single_buyer if req.single_buyer is not None else base_ti.single_buyer,
                buyer_sp_rating=req.buyer_sp_rating or base_ti.buyer_sp_rating,
                buyer_moodys_rating=req.buyer_moodys_rating or base_ti.buyer_moodys_rating,
                has_lbo_or_preferred_syndication=base_ti.has_lbo_or_preferred_syndication,
                at_rule_6190_collar=(
                    req.at_rule_6190_collar
                    if req.at_rule_6190_collar is not None
                    else base_ti.at_rule_6190_collar
                ),
                active_human_monitoring=req.active_human_monitoring or base_ti.active_human_monitoring,
                unattended_resting_bid=req.unattended_resting_bid or base_ti.unattended_resting_bid,
                misread_type=req.misread_type if req.misread_type is not None else base_ti.misread_type,
                user_adverse_selection_confirmed=(
                    req.user_adverse_selection_confirmed or base_ti.user_adverse_selection_confirmed
                ),
                user_adverse_selection_rationale=(
                    req.user_adverse_selection_rationale or base_ti.user_adverse_selection_rationale
                ),
            )

        # Hydrate Gate 3 solvency
        solvency_assumed = False
        if req.solvency is not None:
            solvency_in = req.solvency
        else:
            cons_type = req.consideration_type or (
                parsed_scoop.consideration_hint
                if parsed_scoop is not None
                else ConsiderationType.ALL_CASH
            )
            has_explicit_solvency = any(
                x is not None
                for x in (
                    req.buyer_unrestricted_cash_usd,
                    req.buyer_revolver_avail_usd,
                    req.buyer_debt_capacity_at_275x_usd,
                    req.buyer_pf_net_debt_to_ebitda,
                )
            )
            if has_explicit_solvency:
                solvency_in = Gate3SolvencyInput(
                    consideration_type=cons_type,
                    is_fda_approved_commercial_biopharma_bolton=req.is_fda_approved_commercial_biopharma_bolton,
                    buyer_unrestricted_cash_usd=req.buyer_unrestricted_cash_usd or 0.0,
                    buyer_revolver_avail_usd=req.buyer_revolver_avail_usd or 0.0,
                    buyer_debt_capacity_at_275x_usd=req.buyer_debt_capacity_at_275x_usd or 0.0,
                    buyer_pf_net_debt_to_ebitda=req.buyer_pf_net_debt_to_ebitda,
                )
            else:
                solvency_assumed = True
                nd_floor = 0.0
                est_ev: float | None = None
                if forensics_in is not None:
                    forensics_preview, _ = evaluate_gate5a_forensics(
                        forensics_in, val_in, market_in, track_in, rules=cfg
                    )
                    nd_floor = max(0.0, forensics_preview.nd_strict)
                    p_adj_preview = _compute_p_adj_from_valuation(val_in, forensics_preview, cfg)
                    if p_adj_preview is not None and p_adj_preview.p_unadjusted > 0.0:
                        est_ev = p_adj_preview.p_unadjusted * forensics_preview.n_dil + nd_floor
                if est_ev is None:
                    if val_in.headline_amount_usd is not None:
                        est_ev = val_in.headline_amount_usd + nd_floor
                    elif val_in.p_raw_per_share is not None and market_in.p_unaffected > 0.0:
                        mult = max(1.35, val_in.p_raw_per_share / market_in.p_unaffected)
                        est_ev = market_in.unaffected_mcap_usd * mult + nd_floor
                    elif val_in.v_low is not None and val_in.v_high is not None:
                        v_25 = (
                            cfg.gate5b.type_4_v_low_weight * val_in.v_low
                            + cfg.gate5b.type_4_v_high_weight * val_in.v_high
                        )
                        if val_in.quote_basis in {QuoteBasis.RANGE_EQV_USD, QuoteBasis.RANGE_EV_USD}:
                            est_ev = v_25 + nd_floor
                        else:
                            mult = (
                                max(1.35, v_25 / market_in.p_unaffected)
                                if market_in.p_unaffected > 0.0
                                else 1.35
                            )
                            est_ev = market_in.unaffected_mcap_usd * mult + nd_floor
                    else:
                        est_ev = market_in.unaffected_mcap_usd * 1.35 + nd_floor
                est_ev = max(1.0, est_ev)
                solvency_in = Gate3SolvencyInput(
                    consideration_type=cons_type,
                    is_fda_approved_commercial_biopharma_bolton=req.is_fda_approved_commercial_biopharma_bolton,
                    buyer_unrestricted_cash_usd=est_ev * 1.50,
                    buyer_revolver_avail_usd=0.0,
                    buyer_debt_capacity_at_275x_usd=0.0,
                    buyer_pf_net_debt_to_ebitda=2.0,
                )

        # Hydrate Gate 4 antitrust
        if req.antitrust is not None:
            antitrust_in = req.antitrust
        else:
            hints = set(parsed_scoop.antitrust_risk_hints) if parsed_scoop is not None else set()
            antitrust_in = Gate4AntitrustInput(
                is_number_1_vs_number_2_horizontal_overlap=(
                    req.is_number_1_vs_number_2_horizontal_overlap
                    if req.is_number_1_vs_number_2_horizontal_overlap is not None
                    else bool({"#1 vs #2", "#1 vs. #2", "duopoly", "horizontal overlap"} & hints)
                ),
                horizontal_us_share=req.horizontal_us_share or 0.0,
                has_active_ftc_doj_litigation=(
                    req.has_active_ftc_doj_litigation
                    if req.has_active_ftc_doj_litigation is not None
                    else ("ftc" in hints or "doj" in hints or "antitrust" in hints)
                ),
                has_cfius_risk=(
                    req.has_cfius_risk
                    if req.has_cfius_risk is not None
                    else ("cfius" in hints)
                ),
                duration_tier=req.duration_tier or DurationTier.B,
                buyer_vote_required=req.buyer_vote_required if req.buyer_vote_required is not None else 0,
            )

        # Active open positions for concurrency check
        open_rows = (
            session.query(ActivePosition).filter(ActivePosition.status == "OPEN").all()
        )
        active_refs = tuple(
            ActivePositionRef(
                position_id=p.position_id,
                ticker=p.ticker,
                gics_sector=p.gics_sector or "",
                acquirer_name=p.acquirer_name or "",
                allocated_usd=p.c_max_usd,
                status=p.status,
            )
            for p in open_rows
        )

        now_dt = datetime.now(timezone.utc)
        scoop_ts = (
            req.scoop_timestamp_utc
            or (parsed_scoop.scoop_timestamp_utc if parsed_scoop is not None else None)
            or now_dt
        )
        eval_ts = req.eval_timestamp_utc or now_dt
        deal_id = req.deal_id or f"live_{resolved_ticker.lower()}_{uuid.uuid4().hex[:10]}"

        eval_req = DealEvaluationRequest(
            deal_id=deal_id,
            ticker=resolved_ticker,
            target_name=(
                req.target_name
                or (parsed_scoop.target_name if parsed_scoop is not None else None)
                or (mkt_telemetry.company_name if mkt_telemetry is not None else None)
            ),
            acquirer_name=(
                req.acquirer_name
                or (parsed_scoop.acquirer_name if parsed_scoop is not None else None)
            ),
            gics_sector=(
                req.gics_sector
                or (mkt_telemetry.gics_sector if mkt_telemetry is not None else None)
            ),
            financing_group=req.financing_group,
            scoop_timestamp_utc=scoop_ts,
            eval_timestamp_utc=eval_ts,
            market=market_in,
            wire=wire_in,
            track_input=track_in,
            solvency=solvency_in,
            antitrust=antitrust_in,
            valuation=val_in,
            forensics=forensics_in,
            macro=macro_in,
            active_positions=req.active_positions if req.active_positions is not None else active_refs,
            clean_nw_usd=req.clean_nw_usd,
            require_immediate_fill=req.require_immediate_fill,
        )

        eval_res = evaluate_deal(eval_req, rules=cfg)
        if req.persist:
            record_live_evaluation_to_ledger(
                eval_res,
                db_path=db_path,
            )

        return ScoopEvaluateResponse(
            **eval_res.model_dump(mode="python"),
            parsed_scoop=parsed_scoop,
            market_telemetry=mkt_telemetry,
            market_source_mode=market_source_mode,
            forensics_source_mode=forensics_source_mode,
            macro_source_mode=macro_source_mode,
            solvency_assumed_from_headline=solvency_assumed,
            persisted=req.persist,
        )

    @application.get("/api/deals")
    def api_list_deals(
        outcome_status: str | None = Query(default=None),
        gate_status: str | None = Query(default=None),
        ticker: TickerStr | None = Query(default=None),
        limit: int = Query(default=200, ge=1, le=500),
        session: Session = Depends(get_db_session),
    ) -> dict[str, Any]:
        q = session.query(Deal)
        if outcome_status:
            q = q.filter(Deal.outcome_status == outcome_status.strip().upper())
        if gate_status:
            q = q.filter(Deal.gate_status == gate_status.strip().upper())
        if ticker:
            q = q.filter(Deal.ticker == ticker)
        rows = q.order_by(Deal.created_at.desc(), Deal.deal_id.asc()).limit(limit).all()

        all_deals = session.query(Deal).all()
        counts_by_outcome: dict[str, int] = {}
        for d in all_deals:
            counts_by_outcome[d.outcome_status] = counts_by_outcome.get(d.outcome_status, 0) + 1

        return {
            "deals": [
                {
                    "deal_id": d.deal_id,
                    "ticker": d.ticker,
                    "target_name": d.target_name,
                    "acquirer_name": d.acquirer_name,
                    "gics_sector": d.gics_sector,
                    "source_outlet": d.source_outlet,
                    "source_tier": d.source_tier,
                    "headline": d.headline,
                    "scoop_timestamp_utc": d.scoop_timestamp_utc,
                    "eval_timestamp_utc": d.eval_timestamp_utc,
                    "track": d.track,
                    "gate_status": d.gate_status,
                    "rejection_code": d.rejection_code,
                    "rejection_reason": d.rejection_reason,
                    "outcome_status": d.outcome_status,
                    "misread_type": d.misread_type,
                    "adverse_selection_warning": bool(d.adverse_selection_warning),
                    "p_unaffected": d.p_unaffected,
                    "p_live": d.p_live,
                    "p_adj": d.p_adj,
                    "p_pin": d.p_pin,
                    "p_break": d.p_break,
                    "d_pin": d.d_pin,
                    "l1_final": d.l1_final,
                    "l2_final": d.l2_final,
                    "l3_final": d.l3_final,
                    "p_star_spot": d.p_star_spot,
                    "p_star_l1": d.p_star_l1,
                    "c_max_usd": d.c_max_usd,
                    "created_at": d.created_at,
                }
                for d in rows
            ],
            "total_count": len(all_deals),
            "counts_by_outcome": counts_by_outcome,
            "zero_auto_trade": True,
            "hitl_only": True,
        }

    @application.get("/api/deals/{deal_id}")
    def api_get_deal(
        deal_id: str,
        session: Session = Depends(get_db_session),
    ) -> dict[str, Any]:
        ensure_no_blocked_tickers_in_text(deal_id)
        deal = session.get(Deal, deal_id)
        if deal is None:
            raise HTTPException(status_code=404, detail=f"Deal {deal_id!r} not found")
        sec_row = (
            session.query(SecForensics)
            .filter(SecForensics.deal_id == deal_id)
            .order_by(SecForensics.id.desc())
            .first()
        )
        try:
            evaluation = json.loads(deal.payload_json) if deal.payload_json else {}
        except json.JSONDecodeError:
            evaluation = {}

        return {
            "deal": {
                "deal_id": deal.deal_id,
                "ticker": deal.ticker,
                "target_name": deal.target_name,
                "acquirer_name": deal.acquirer_name,
                "gics_sector": deal.gics_sector,
                "source_outlet": deal.source_outlet,
                "source_tier": deal.source_tier,
                "headline": deal.headline,
                "scoop_timestamp_utc": deal.scoop_timestamp_utc,
                "eval_timestamp_utc": deal.eval_timestamp_utc,
                "track": deal.track,
                "gate_status": deal.gate_status,
                "rejection_code": deal.rejection_code,
                "rejection_reason": deal.rejection_reason,
                "outcome_status": deal.outcome_status,
                "misread_type": deal.misread_type,
                "adverse_selection_warning": bool(deal.adverse_selection_warning),
                "p_unaffected": deal.p_unaffected,
                "p_live": deal.p_live,
                "p_adj": deal.p_adj,
                "p_pin": deal.p_pin,
                "p_break": deal.p_break,
                "d_pin": deal.d_pin,
                "l1_final": deal.l1_final,
                "l2_final": deal.l2_final,
                "l3_final": deal.l3_final,
                "p_star_spot": deal.p_star_spot,
                "p_star_l1": deal.p_star_l1,
                "c_max_usd": deal.c_max_usd,
                "created_at": deal.created_at,
            },
            "sec_forensics": (
                {
                    "ticker": sec_row.ticker,
                    "cik": sec_row.cik,
                    "filing_form": sec_row.filing_form,
                    "filing_date": sec_row.filing_date,
                    "n_basic": sec_row.n_basic,
                    "n_rsu_psu": sec_row.n_rsu_psu,
                    "n_options_tsm": sec_row.n_options_tsm,
                    "n_converts": sec_row.n_converts,
                    "n_makewhole_buf": sec_row.n_makewhole_buf,
                    "n_dil": sec_row.n_dil,
                    "makewhole_guard_applied": bool(sec_row.makewhole_guard_applied),
                    "d_par": sec_row.d_par,
                    "pref_coc": sec_row.pref_coc,
                    "nci_redeemable": sec_row.nci_redeemable,
                    "l_env_lit": sec_row.l_env_lit,
                    "c_unrestricted_corp": sec_row.c_unrestricted_corp,
                    "c_restricted": sec_row.c_restricted,
                    "c_settlement_float": sec_row.c_settlement_float,
                    "c_custodial_funds": sec_row.c_custodial_funds,
                    "nd_strict": sec_row.nd_strict,
                    "p_if_eqv": sec_row.p_if_eqv,
                    "p_if_ev": sec_row.p_if_ev,
                    "misread_flag": sec_row.misread_flag,
                }
                if sec_row is not None
                else None
            ),
            "evaluation": evaluation,
            "zero_auto_trade": True,
            "hitl_only": True,
        }

    @application.get("/api/positions")
    def api_list_positions(
        include_closed: bool = Query(default=False),
        session: Session = Depends(get_db_session),
        cfg: RulesConfig = Depends(get_rules_dep),
    ) -> dict[str, Any]:
        q = session.query(ActivePosition)
        if not include_closed:
            q = q.filter(ActivePosition.status == "OPEN")
        rows = q.order_by(ActivePosition.created_at.desc(), ActivePosition.position_id.asc()).all()

        open_rows = (
            session.query(ActivePosition).filter(ActivePosition.status == "OPEN").all()
        )
        macro = _latest_macro_from_db(session, cfg)
        allocated = sum(p.c_max_usd for p in open_rows)
        now_utc = datetime.now(timezone.utc)
        positions = [_build_position_response(p, session, cfg, now_utc=now_utc).model_dump(mode="json") for p in rows]

        return {
            "positions": positions,
            "sleeve_summary": {
                "ira_sleeve_usd": cfg.ira_sleeve_usd,
                "allocated_usd": allocated,
                "idle_sgov_usd": max(0.0, cfg.ira_sleeve_usd - allocated),
                "open_count": len(open_rows),
                "max_concurrent_positions": macro.max_concurrent_positions,
                "macro_stress_active": macro.stress_active,
                "c_max_usd": macro.c_max_usd,
                "active_gics_sectors": sorted({p.gics_sector for p in open_rows if p.gics_sector}),
                "active_acquirers": sorted({p.acquirer_name for p in open_rows if p.acquirer_name}),
            },
            "zero_auto_trade": True,
            "hitl_only": True,
        }

    @application.post("/api/positions/open", response_model=PositionResponse)
    def api_open_position(
        req: OpenPositionRequest,
        session: Session = Depends(get_db_session),
        db_path: Path | str = Depends(get_db_path_dep),
        cfg: RulesConfig = Depends(get_rules_dep),
    ) -> PositionResponse:
        with _get_position_lock(db_path):
            try:
                session.execute(text("BEGIN IMMEDIATE"))
                deal: Deal | None = None
                if req.deal_id is not None:
                    deal = session.get(Deal, req.deal_id)
                    if deal is None:
                        raise HTTPException(status_code=404, detail=f"Deal {req.deal_id!r} not found")
                    if deal.gate_status != GateStatus.PASS.value:
                        raise HTTPException(
                            status_code=409,
                            detail=f"Deal {req.deal_id!r} is not actionable (gate_status={deal.gate_status})",
                        )

                ticker = validate_ticker_allowed(req.ticker or (deal.ticker if deal is not None else ""))
                gics_sector = req.gics_sector or (deal.gics_sector if deal and deal.gics_sector else "")
                acquirer_name = req.acquirer_name or (deal.acquirer_name if deal and deal.acquirer_name else "")
                raw_track = (
                    req.track.value
                    if req.track is not None
                    else (deal.track if deal and deal.track else TrackType.TRACK_2A.value)
                )
                track_enum = TrackType(raw_track)

                macro = _latest_macro_from_db(session, cfg)
                open_rows = (
                    session.query(ActivePosition).filter(ActivePosition.status == "OPEN").all()
                )
                open_refs = tuple(
                    ActivePositionRef(
                        position_id=p.position_id,
                        ticker=p.ticker,
                        gics_sector=p.gics_sector or "",
                        acquirer_name=p.acquirer_name or "",
                        allocated_usd=p.c_max_usd,
                        status=p.status,
                    )
                    for p in open_rows
                )
                conc = check_portfolio_concurrency(
                    ticker,
                    gics_sector,
                    acquirer_name,
                    open_refs,
                    macro.stress_state,
                    candidate_financing_group=req.financing_group,
                    clean_nw_usd=req.clean_nw_usd,
                    rules=cfg,
                )
                if not conc.allowed:
                    raise HTTPException(
                        status_code=409,
                        detail={
                            "rejection_codes": list(conc.rejection_codes),
                            "reasons": list(conc.reasons),
                            "msg": "; ".join(conc.reasons),
                        },
                    )

                c_max = req.c_max_usd if req.c_max_usd is not None else conc.effective_c_max_usd
                if c_max > conc.effective_c_max_usd + 1e-6:
                    raise HTTPException(
                        status_code=409,
                        detail={
                            "rejection_codes": ["C_MAX_EXCEEDS_EFFECTIVE_CAP"],
                            "reasons": [
                                f"Requested C_max (${c_max:,.0f}) exceeds effective C_max cap (${conc.effective_c_max_usd:,.0f})"
                            ],
                            "msg": f"Requested C_max (${c_max:,.0f}) exceeds effective C_max cap (${conc.effective_c_max_usd:,.0f})",
                        },
                    )
                if c_max > conc.remaining_sleeve_usd + 1e-6:
                    raise HTTPException(
                        status_code=409,
                        detail={
                            "rejection_codes": ["SLEEVE_CAPACITY_EXCEEDED"],
                            "reasons": [
                                f"Requested C_max (${c_max:,.0f}) exceeds remaining sleeve (${conc.remaining_sleeve_usd:,.0f})"
                            ],
                            "msg": f"Requested C_max (${c_max:,.0f}) exceeds remaining sleeve (${conc.remaining_sleeve_usd:,.0f})",
                        },
                    )

                l1_px = req.l1_price or req.l1_final or (deal.l1_final if deal is not None else None)
                l2_px = req.l2_price or req.l2_final or (deal.l2_final if deal is not None else None)
                l3_px = req.l3_price or req.l3_final or (deal.l3_final if deal is not None else None)

                w1, w2, w3 = cfg.tranche_weights
                l1_sh = req.l1_shares if req.l1_shares is not None else (
                    float(math.floor((c_max * w1) / l1_px)) if l1_px else 0.0
                )
                l2_sh = req.l2_shares if req.l2_shares is not None else (
                    float(math.floor((c_max * w2) / l2_px)) if l2_px else 0.0
                )
                l3_sh = req.l3_shares if req.l3_shares is not None else (
                    float(math.floor((c_max * w3) / l3_px)) if l3_px else 0.0
                )

                start_dt = _parse_iso_utc(req.clock_started_at_utc) if req.clock_started_at_utc else datetime.now(timezone.utc)
                clock = init_position_clock(track_enum, start_dt, rules=cfg)
                pos_id = req.position_id or f"pos_{ticker.lower()}_{uuid.uuid4().hex[:8]}"
                if session.get(ActivePosition, pos_id) is not None:
                    raise HTTPException(status_code=409, detail=f"Position {pos_id!r} already exists")

                pos = ActivePosition(
                    position_id=pos_id,
                    deal_id=deal.deal_id if deal is not None else None,
                    ticker=ticker,
                    gics_sector=gics_sector or None,
                    acquirer_name=acquirer_name or None,
                    track=track_enum.value,
                    c_max_usd=c_max,
                    l1_price=l1_px,
                    l2_price=l2_px,
                    l3_price=l3_px,
                    l1_shares=l1_sh,
                    l2_shares=l2_sh,
                    l3_shares=l3_sh,
                    velocity_breaker_paused=False,
                    clock_days=clock.clock_days,
                    clock_started_at=_format_iso_utc(clock.clock_started_at_utc),
                    exclusivity_extended=False,
                    clock_expires_at=_format_iso_utc(clock.clock_expires_at_utc),
                    status="OPEN",
                    created_at=utc_now_iso(),
                )
                session.add(pos)
                session.flush()
                session.add(
                    ExecutionEvent(
                        position_id=pos_id,
                        deal_id=pos.deal_id,
                        ticker=ticker,
                        event_type="POSITION_OPENED",
                        notes=f"Opened HITL tracking ({track_enum.value}, T_{clock.clock_days}, C_max=${c_max:,.0f})",
                        event_timestamp_utc=utc_now_iso(),
                    )
                )
                session.commit()
            except IntegrityError as exc:
                session.rollback()
                raise HTTPException(status_code=409, detail=f"Position conflict: {exc}") from exc
            except Exception:
                session.rollback()
                raise
            return _build_position_response(pos, session, cfg)

    @application.post("/api/positions/{position_id}/fill", response_model=PositionResponse)
    def api_record_fill(
        position_id: str,
        req: RecordFillRequest,
        session: Session = Depends(get_db_session),
        db_path: Path | str = Depends(get_db_path_dep),
        cfg: RulesConfig = Depends(get_rules_dep),
    ) -> PositionResponse:
        ensure_no_blocked_tickers_in_text(position_id)
        with _get_position_lock(db_path):
            try:
                session.execute(text("BEGIN IMMEDIATE"))
                pos = session.get(ActivePosition, position_id)
                if pos is None:
                    raise HTTPException(status_code=404, detail=f"Position {position_id!r} not found")
                if pos.status != "OPEN":
                    raise HTTPException(status_code=409, detail=f"Position {position_id!r} is {pos.status}")

                if req.tranche == "L3" and pos.velocity_breaker_paused and not req.override_velocity_pause:
                    raise HTTPException(
                        status_code=409,
                        detail={
                            "error": "VELOCITY_BREAKER_PAUSED",
                            "msg": (
                                "L3 tranche is PAUSED by <120s anti-waterfall velocity breaker; "
                                "explicit human override_velocity_pause=true required."
                            ),
                        },
                    )

                fill_dt = _parse_iso_utc(req.filled_at_utc) if req.filled_at_utc else datetime.now(timezone.utc)
                fill_iso = _format_iso_utc(fill_dt)

                if req.tranche == "L1":
                    pos.l1_filled_at = fill_iso
                    pos.l1_price = req.price
                    pos.l1_shares = req.shares
                elif req.tranche == "L2":
                    pos.l2_filled_at = fill_iso
                    pos.l2_price = req.price
                    pos.l2_shares = req.shares
                else:
                    pos.l3_filled_at = fill_iso
                    pos.l3_price = req.price
                    pos.l3_shares = req.shares

                event_type = "TRANCHE_FILL"
                event_notes = req.notes or f"Manual HITL {req.tranche} fill @ ${req.price:.4f} ({req.shares:g} shs)"

                if pos.l1_filled_at and pos.l2_filled_at and req.tranche in {"L1", "L2"}:
                    vb = evaluate_velocity_breaker(
                        _parse_iso_utc(pos.l1_filled_at),
                        _parse_iso_utc(pos.l2_filled_at),
                        rules=cfg,
                    )
                    pos.velocity_breaker_paused = vb.velocity_breaker_paused
                    event_type = vb.execution_event_type
                    if vb.triggered:
                        event_notes = f"{vb.action_message}" + (f" | {req.notes}" if req.notes else "")

                session.add(
                    ExecutionEvent(
                        position_id=pos.position_id,
                        deal_id=pos.deal_id,
                        ticker=pos.ticker,
                        event_type=event_type,
                        tranche=req.tranche,
                        price=req.price,
                        shares=req.shares,
                        notes=event_notes,
                        event_timestamp_utc=fill_iso,
                    )
                )
                session.commit()
            except IntegrityError as exc:
                session.rollback()
                raise HTTPException(status_code=409, detail=f"Position fill conflict: {exc}") from exc
            except Exception:
                session.rollback()
                raise
            return _build_position_response(pos, session, cfg)

    @application.post("/api/positions/{position_id}/poll-8k")
    def api_poll_8k(
        position_id: str,
        req: Poll8KRequest,
        session: Session = Depends(get_db_session),
        db_path: Path | str = Depends(get_db_path_dep),
        cfg: RulesConfig = Depends(get_rules_dep),
        sec_client: SecEdgarClient = Depends(get_sec_client),
    ) -> dict[str, Any]:
        ensure_no_blocked_tickers_in_text(position_id)
        with _get_position_lock(db_path):
            pos = session.get(ActivePosition, position_id)
            if pos is None:
                raise HTTPException(status_code=404, detail=f"Position {position_id!r} not found")
            pos_ticker = pos.ticker
            session.rollback()

            status_8k: Sec8KItem101Status = sec_client.poll_8k_item_1_01(
                pos_ticker, force_refresh=req.force_refresh
            )
            detected = status_8k.has_item_1_01 or req.simulate_da_detected or (req.p_8k_override is not None)

            exit_ticket: Post8KExitTicket | None = None
            try:
                if detected:
                    session.execute(text("BEGIN IMMEDIATE"))
                    pos = session.get(ActivePosition, position_id)
                    if pos is None:
                        raise HTTPException(status_code=404, detail=f"Position {position_id!r} not found")
                    prev_da_at = pos.da_8k_detected_at
                    prev_p_8k = pos.p_8k
                    prev_d_pin_actual = pos.d_pin_actual

                    filing_ref = (
                        status_8k.accession_number or status_8k.latest_8k_date or ""
                        if status_8k.has_item_1_01
                        else "SIMULATED"
                    )
                    filing_tag = f"[ref={filing_ref}]" if filing_ref else ""

                    last_da_ev = (
                        session.query(ExecutionEvent)
                        .filter(
                            ExecutionEvent.position_id == pos.position_id,
                            ExecutionEvent.event_type == "DA_8K_ITEM_1_01_DETECTED",
                        )
                        .order_by(ExecutionEvent.event_id.desc())
                        .first()
                    )
                    same_filing_ref = bool(
                        last_da_ev is not None
                        and (not filing_tag or (last_da_ev.notes or "").endswith(filing_tag))
                    )

                    if req.da_detected_at_utc is not None:
                        da_dt = _parse_iso_utc(req.da_detected_at_utc)
                    elif prev_da_at is not None and same_filing_ref:
                        da_dt = _parse_iso_utc(prev_da_at)
                    elif status_8k.has_item_1_01 and status_8k.latest_8k_acceptance_utc:
                        da_dt = _parse_iso_utc(status_8k.latest_8k_acceptance_utc)
                    elif prev_da_at is not None:
                        da_dt = _parse_iso_utc(prev_da_at)
                    elif status_8k.latest_8k_acceptance_utc:
                        da_dt = _parse_iso_utc(status_8k.latest_8k_acceptance_utc)
                    else:
                        da_dt = datetime.now(timezone.utc)

                    deal = session.get(Deal, pos.deal_id) if pos.deal_id else None
                    p_8k = req.p_8k_override or status_8k.da_price_hint
                    if p_8k is None and prev_p_8k is not None:
                        p_8k = prev_p_8k
                    if p_8k is None and deal is not None and deal.p_adj is not None:
                        p_8k = deal.p_adj
                    if p_8k is None and pos.l1_price is not None:
                        p_8k = pos.l1_price / cfg.gate5c.l1_pin_cap_multiplier
                    if p_8k is None:
                        raise ValueError(
                            "SEC 8-K Item 1.01 detected without explicit deal price; provide p_8k_override."
                        )

                    d_pin_actual = (
                        req.d_pin_actual_override
                        if req.d_pin_actual_override is not None
                        else (
                            prev_d_pin_actual
                            if prev_d_pin_actual is not None
                            else (deal.d_pin if deal is not None and deal.d_pin is not None else 0.025)
                        )
                    )

                    filled_sh = 0
                    weighted_cost = 0.0
                    for f_at, sh, px in (
                        (pos.l1_filled_at, pos.l1_shares, pos.l1_price),
                        (pos.l2_filled_at, pos.l2_shares, pos.l2_price),
                        (pos.l3_filled_at, pos.l3_shares, pos.l3_price),
                    ):
                        if f_at is not None and sh > 0:
                            ish = int(round(sh))
                            filled_sh += ish
                            if px is not None and px > 0:
                                weighted_cost += ish * px
                    total_sh = (
                        filled_sh
                        if filled_sh > 0
                        else int(round((pos.l1_shares or 0.0) + (pos.l2_shares or 0.0) + (pos.l3_shares or 0.0)))
                    )
                    avg_entry = (weighted_cost / filled_sh) if (filled_sh > 0 and weighted_cost > 0.0) else None

                    exit_ticket = build_post_8k_exit_ticket(
                        pos.ticker,
                        da_dt,
                        p_8k,
                        total_sh,
                        d_pin_actual,
                        avg_entry_price=avg_entry,
                        rules=cfg,
                    )

                    new_da_at = _format_iso_utc(exit_ticket.da_8k_detected_at_utc)
                    unchanged_detection = (
                        prev_da_at == new_da_at
                        and prev_p_8k is not None
                        and math.isclose(exit_ticket.p_8k, prev_p_8k, rel_tol=0.0, abs_tol=1e-6)
                        and prev_d_pin_actual is not None
                        and math.isclose(exit_ticket.d_pin_actual, prev_d_pin_actual, rel_tol=0.0, abs_tol=1e-6)
                        and same_filing_ref
                    )

                    pos.da_8k_detected_at = new_da_at
                    pos.p_8k = exit_ticket.p_8k
                    pos.d_pin_actual = exit_ticket.d_pin_actual
                    pos.exit_half1_price = exit_ticket.half_1_price
                    pos.exit_half2_price = exit_ticket.half_2_price
                    pos.exit_walkdown_at = _format_iso_utc(exit_ticket.mandatory_walkdown_at_utc)

                    if not unchanged_detection:
                        session.add(
                            ExecutionEvent(
                                position_id=pos.position_id,
                                deal_id=pos.deal_id,
                                ticker=pos.ticker,
                                event_type="DA_8K_ITEM_1_01_DETECTED",
                                price=exit_ticket.p_8k,
                                shares=float(total_sh),
                                notes=(
                                    f"8-K Item 1.01 DA @ ${exit_ticket.p_8k:.2f}; "
                                    f"Half1=${exit_ticket.half_1_limit_tick:.2f}, "
                                    f"Half2=${exit_ticket.half_2_limit_tick:.2f}"
                                    + (f" {filing_tag}" if filing_tag else "")
                                ),
                                event_timestamp_utc=utc_now_iso(),
                            )
                        )
                    session.commit()
            except IntegrityError as exc:
                session.rollback()
                raise HTTPException(status_code=409, detail=f"Position 8-K update conflict: {exc}") from exc
            except Exception:
                session.rollback()
                raise

            pos_resp = _build_position_response(pos, session, cfg)
            return {
                "position": pos_resp.model_dump(mode="json"),
                "status_8k": status_8k.model_dump(mode="json"),
                "exit_ticket": (
                    exit_ticket.model_dump(mode="json")
                    if exit_ticket is not None
                    else (pos_resp.exit_ticket.model_dump(mode="json") if pos_resp.exit_ticket else None)
                ),
                "zero_auto_trade": True,
                "hitl_only": True,
            }

    @application.post("/api/positions/{position_id}/exclusivity", response_model=PositionResponse)
    def api_extend_exclusivity(
        position_id: str,
        req: ExclusivityExtensionRequest,
        session: Session = Depends(get_db_session),
        db_path: Path | str = Depends(get_db_path_dep),
        cfg: RulesConfig = Depends(get_rules_dep),
    ) -> PositionResponse:
        ensure_no_blocked_tickers_in_text(position_id)
        with _get_position_lock(db_path):
            try:
                session.execute(text("BEGIN IMMEDIATE"))
                pos = session.get(ActivePosition, position_id)
                if pos is None:
                    raise HTTPException(status_code=404, detail=f"Position {position_id!r} not found")
                if pos.status != "OPEN":
                    raise HTTPException(status_code=409, detail=f"Position {position_id!r} is {pos.status}")
                if not pos.clock_started_at or not pos.clock_expires_at:
                    raise HTTPException(status_code=409, detail="Position has no initialized clock state")

                clock = ClockState(
                    track=TrackType(pos.track),
                    clock_days=pos.clock_days,
                    clock_started_at_utc=_parse_iso_utc(pos.clock_started_at),
                    clock_expires_at_utc=_parse_iso_utc(pos.clock_expires_at),
                    exclusivity_extended=bool(pos.exclusivity_extended),
                )
                try:
                    extended = extend_clock_for_exclusivity(
                        clock, req.exclusivity_pr_confirmed, rules=cfg
                    )
                except ValueError as exc:
                    raise HTTPException(status_code=409, detail=str(exc)) from exc

                pos.clock_days = extended.clock_days
                pos.clock_expires_at = _format_iso_utc(extended.clock_expires_at_utc)
                pos.exclusivity_extended = True
                session.add(
                    ExecutionEvent(
                        position_id=pos.position_id,
                        deal_id=pos.deal_id,
                        ticker=pos.ticker,
                        event_type="CLOCK_EXTENDED_T8",
                        notes=req.notes or "Formal exclusivity PR confirmed; Track 2A clock extended T_5 -> T_8",
                        event_timestamp_utc=utc_now_iso(),
                    )
                )
                session.commit()
            except IntegrityError as exc:
                session.rollback()
                raise HTTPException(status_code=409, detail=f"Exclusivity update conflict: {exc}") from exc
            except Exception:
                session.rollback()
                raise
            return _build_position_response(pos, session, cfg)

    @application.post("/api/positions/{position_id}/close", response_model=PositionResponse)
    def api_close_position(
        position_id: str,
        req: ClosePositionRequest,
        session: Session = Depends(get_db_session),
        db_path: Path | str = Depends(get_db_path_dep),
        cfg: RulesConfig = Depends(get_rules_dep),
    ) -> PositionResponse:
        ensure_no_blocked_tickers_in_text(position_id)
        with _get_position_lock(db_path):
            try:
                session.execute(text("BEGIN IMMEDIATE"))
                pos = session.get(ActivePosition, position_id)
                if pos is None:
                    raise HTTPException(status_code=404, detail=f"Position {position_id!r} not found")
                if pos.status != "OPEN":
                    raise HTTPException(
                        status_code=409, detail=f"Position {position_id!r} is already {pos.status}"
                    )

                pos.status = req.status
                filled_sh = sum(
                    sh
                    for f_at, sh in (
                        (pos.l1_filled_at, pos.l1_shares),
                        (pos.l2_filled_at, pos.l2_shares),
                        (pos.l3_filled_at, pos.l3_shares),
                    )
                    if f_at is not None and sh > 0
                )
                session.add(
                    ExecutionEvent(
                        position_id=pos.position_id,
                        deal_id=pos.deal_id,
                        ticker=pos.ticker,
                        event_type="POSITION_CLOSED",
                        price=req.exit_price,
                        shares=filled_sh if filled_sh > 0 else None,
                        notes=req.notes or f"Position marked {req.status}",
                        event_timestamp_utc=utc_now_iso(),
                    )
                )
                session.commit()
            except IntegrityError as exc:
                session.rollback()
                raise HTTPException(status_code=409, detail=f"Position close conflict: {exc}") from exc
            except Exception:
                session.rollback()
                raise
            return _build_position_response(pos, session, cfg)

    @application.get("/api/backtest/control-universe")
    def api_get_control_universe_backtest(
        include_live_deals: bool = Query(default=False),
        persist: bool = Query(default=False),
        db_path: Path | str = Depends(get_db_path_dep),
        cfg: RulesConfig = Depends(get_rules_dep),
    ) -> dict[str, Any]:
        scorecard: ControlUniverseScorecard = run_control_universe_backtest(
            db_path=db_path,
            persist=persist,
            include_live_deals=include_live_deals,
            rules=cfg,
        )
        payload = scorecard.model_dump(mode="json")
        return {**payload["summary"], **payload, "hitl_only": True}

    @application.post("/api/backtest/run")
    def api_run_control_universe_backtest(
        req: BacktestRunRequest,
        db_path: Path | str = Depends(get_db_path_dep),
        cfg: RulesConfig = Depends(get_rules_dep),
    ) -> dict[str, Any]:
        scorecard = run_control_universe_backtest(
            db_path=db_path,
            run_id=req.run_id,
            persist=req.persist,
            include_live_deals=req.include_live_deals,
            rules=cfg,
        )
        payload = scorecard.model_dump(mode="json")
        return {**payload["summary"], **payload, "hitl_only": True}

    return application


app = create_app()


def main() -> None:
    s = get_settings()
    uvicorn.run("arb_cannon.web.app:app", host=s.host, port=s.port, reload=False)


if __name__ == "__main__":
    main()
