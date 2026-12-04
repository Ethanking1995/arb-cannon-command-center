"""Pure deterministic sizing, closed-form p*/ladder math, macro stress, concurrency, and exit lifecycle."""

from __future__ import annotations

import math
from collections.abc import Iterable, Sequence
from datetime import date, datetime, time, timedelta, timezone
from enum import StrEnum
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, model_validator

from arb_cannon.config import (
    RulesConfig,
    TickerStr,
    ensure_no_blocked_tickers_in_text,
    get_rules,
    validate_ticker_allowed,
)

NY_TZ = ZoneInfo("America/New_York")


class TrackType(StrEnum):
    TRACK_2A = "TRACK_2A"
    TRACK_2B = "TRACK_2B"
    TRACK_2C = "TRACK_2C"


class QuoteType(StrEnum):
    TYPE_I = "TYPE_I"
    TYPE_II = "TYPE_II"
    TYPE_III = "TYPE_III"
    TYPE_IV = "TYPE_IV"


class TypeIVQuoteBasis(StrEnum):
    PER_SHARE = "PER_SHARE"
    EQV = "EQV"
    EV = "EV"


def _require_finite(value: float, name: str) -> float:
    if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value):
        raise ValueError(f"{name} must be a finite number, got {value!r}")
    return float(value)


def _ensure_utc(dt: datetime, name: str = "timestamp") -> datetime:
    if not isinstance(dt, datetime):
        raise ValueError(f"{name} must be a datetime instance")
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _floor_tick(price: float) -> float:
    return math.floor(price * 100.0 + 1e-9) / 100.0


def _gregorian_easter_sunday(year: int) -> date:
    """Anonymous Gregorian Easter algorithm (exact for modern NYSE Good Friday)."""
    a = year % 19
    b = year // 100
    c = year % 100
    d = b // 4
    e = b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i = c // 4
    k = c % 4
    el = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * el) // 451
    month = (h + el - 7 * m + 114) // 31
    day = ((h + el - 7 * m + 114) % 31) + 1
    return date(year, month, day)


def _nth_weekday_of_month(year: int, month: int, weekday: int, n: int) -> date:
    first = date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + timedelta(days=offset + 7 * (n - 1))


def _last_weekday_of_month(year: int, month: int, weekday: int) -> date:
    if month == 12:
        last = date(year, 12, 31)
    else:
        last = date(year, month + 1, 1) - timedelta(days=1)
    offset = (last.weekday() - weekday) % 7
    return last - timedelta(days=offset)


def _observed_nyse_fixed_holiday(d: date, *, allow_prior_year_friday: bool = True) -> date | None:
    if d.weekday() == 5:
        if not allow_prior_year_friday and d.month == 1 and d.day == 1:
            return None
        return d - timedelta(days=1)
    if d.weekday() == 6:
        return d + timedelta(days=1)
    return d


def nyse_holidays_for_year(year: int) -> frozenset[date]:
    """Return standard NYSE market-closed holiday dates for a given year."""
    holidays: set[date] = set()

    # New Year's Day (NYSE does not close Dec 31 of prior year if Jan 1 falls on Saturday)
    nyd_obs = _observed_nyse_fixed_holiday(date(year, 1, 1), allow_prior_year_friday=False)
    if nyd_obs is not None:
        holidays.add(nyd_obs)

    # MLK Day (3rd Monday in January, since 1998)
    if year >= 1998:
        holidays.add(_nth_weekday_of_month(year, 1, 0, 3))

    # Washington's Birthday (3rd Monday in February)
    holidays.add(_nth_weekday_of_month(year, 2, 0, 3))

    # Good Friday (Easter Sunday - 2 days)
    holidays.add(_gregorian_easter_sunday(year) - timedelta(days=2))

    # Memorial Day (Last Monday in May)
    holidays.add(_last_weekday_of_month(year, 5, 0))

    # Juneteenth (June 19, observed on NYSE starting 2022)
    if year >= 2022:
        juneteenth_obs = _observed_nyse_fixed_holiday(date(year, 6, 19))
        if juneteenth_obs is not None:
            holidays.add(juneteenth_obs)

    # Independence Day (July 4)
    july4_obs = _observed_nyse_fixed_holiday(date(year, 7, 4))
    if july4_obs is not None:
        holidays.add(july4_obs)

    # Labor Day (1st Monday in September)
    holidays.add(_nth_weekday_of_month(year, 9, 0, 1))

    # Thanksgiving Day (4th Thursday in November)
    holidays.add(_nth_weekday_of_month(year, 11, 3, 4))

    # Christmas Day (Dec 25)
    xmas_obs = _observed_nyse_fixed_holiday(date(year, 12, 25))
    if xmas_obs is not None:
        holidays.add(xmas_obs)

    return frozenset(holidays)


class MacroStressState(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    vix: float
    hy_oas_5d_chg_bps: float
    hy_oas_pct: float | None = None
    dtb3_pct: float | None = None
    dff_pct: float | None = None
    vix_triggered: bool
    hy_oas_triggered: bool
    stress_active: bool
    trigger_reasons: tuple[str, ...]
    c_max_usd: float
    max_concurrent_positions: int
    delta_d_stress: float
    tranche_budgets_usd: tuple[float, float, float]


class OpenPositionSummary(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    position_id: str = Field(min_length=1)
    ticker: TickerStr
    gics_sector: str = ""
    acquirer_name: str = ""
    financing_group: str | None = None
    allocated_usd: float = Field(ge=0.0)
    status: str = "OPEN"

    @model_validator(mode="after")
    def _validate_text_compliance(self) -> OpenPositionSummary:
        for text_val in (
            self.position_id,
            self.gics_sector,
            self.acquirer_name,
            self.financing_group,
            self.status,
        ):
            if text_val:
                ensure_no_blocked_tickers_in_text(text_val)
        return self


ActivePositionRef = OpenPositionSummary


class ConcurrencyCheckResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    candidate_ticker: TickerStr
    allowed: bool
    rejection_codes: tuple[str, ...]
    reasons: tuple[str, ...]
    active_count: int
    max_concurrent: int
    allocated_usd: float
    remaining_sleeve_usd: float
    effective_c_max_usd: float


class PAdjResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    quote_type: QuoteType
    type_iv_basis: TypeIVQuoteBasis | None = None
    is_valid: bool
    rejection_code: str | None = None
    rejection_reason: str | None = None
    p_adj: float
    p_unadjusted: float
    v_25: float | None = None
    haircut_total: float
    leverage_ratio_ev_eqv: float | None = None


class PinAndBreakResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    p_adj: float
    d_pin: float
    p_pin: float
    p_unaffected: float
    sector_etf_now: float
    sector_etf_unaffected: float
    etf_ratio: float
    p_break: float
    has_positive_deal_spread: bool


class TrancheOrderTicket(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    tranche: Literal["L1", "L2", "L3"]
    weight: float
    budget_usd: float
    limit_price: float
    limit_price_tick: float
    shares: int
    estimated_notional_usd: float


class SizingAndLadderResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    ticker: TickerStr
    track: TrackType
    is_valid: bool
    rejection_code: str | None = None
    rejection_reason: str | None = None
    p_max_star: float
    r_f: float
    r_f_5d: float
    p_pin: float
    p_break: float
    l1_pin_cap: float
    l1_ev_implied: float
    clamped_by_pin_cap: bool
    l1_final: float
    l2_final: float
    l3_final: float
    p_star_l1: float | None
    p_star_spot: float | None
    c_max_usd: float
    tranches: tuple[TrancheOrderTicket, ...]
    total_shares: int
    total_estimated_notional_usd: float
    hitl_ticket_text: str
    hitl_only: Literal[True] = True
    zero_auto_trade: Literal[True] = True


class VelocityBreakerResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    l1_filled_at_utc: datetime
    l2_filled_at_utc: datetime | None = None
    elapsed_seconds: float | None = None
    threshold_seconds: int
    triggered: bool
    l3_paused: bool
    velocity_breaker_paused: bool
    execution_event_type: Literal["VELOCITY_BREAKER_TRIGGERED", "TRANCHE_FILL"]
    action_message: str


class ClockState(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    track: TrackType
    clock_days: int
    clock_started_at_utc: datetime
    clock_expires_at_utc: datetime
    exclusivity_extended: bool
    as_of_utc: datetime | None = None
    is_expired: bool = False
    remaining_seconds: float | None = None


class Post8KExitTicket(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    ticker: TickerStr
    da_8k_detected_at_utc: datetime
    p_8k: float
    d_pin_actual: float
    total_shares: int
    half_1_shares: int
    half_2_shares: int
    half_1_price: float
    half_2_price: float
    half_1_limit_tick: float
    half_2_limit_tick: float
    exit_window_expires_at_utc: datetime
    mandatory_walkdown_at_utc: datetime
    mandatory_walkdown_et_label: str
    avg_entry_price: float | None = None
    expected_gross_spread_pct: float | None = None
    hitl_ticket_text: str
    hitl_only: Literal[True] = True
    zero_auto_trade: Literal[True] = True


def evaluate_macro_stress(
    vix: float,
    hy_oas_5d_chg_bps: float,
    *,
    hy_oas_pct: float | None = None,
    dtb3_pct: float | None = None,
    dff_pct: float | None = None,
    rules: RulesConfig | None = None,
) -> MacroStressState:
    """Evaluate macro stress circuit breaker (VIX > 28.0 or HY OAS 5d widening > +50 bps)."""
    cfg = rules or get_rules()
    vix_val = _require_finite(vix, "vix")
    if vix_val < 0.0:
        raise ValueError(f"vix must be >= 0.0, got {vix_val}")
    oas_chg = _require_finite(hy_oas_5d_chg_bps, "hy_oas_5d_chg_bps")
    if hy_oas_pct is not None:
        _require_finite(hy_oas_pct, "hy_oas_pct")
    if dtb3_pct is not None:
        _require_finite(dtb3_pct, "dtb3_pct")
    if dff_pct is not None:
        _require_finite(dff_pct, "dff_pct")

    vix_triggered = vix_val > cfg.vix_stress_threshold
    hy_oas_triggered = oas_chg > cfg.hy_oas_5d_widening_bps_threshold
    stress_active = vix_triggered or hy_oas_triggered

    reasons: list[str] = []
    if vix_triggered:
        reasons.append(f"VIX {vix_val:.2f} > {cfg.vix_stress_threshold:.1f}")
    if hy_oas_triggered:
        reasons.append(
            f"HY OAS 5d chg +{oas_chg:.2f} bps > +{cfg.hy_oas_5d_widening_bps_threshold:.1f} bps"
        )

    c_max = cfg.c_max_stress_usd if stress_active else cfg.c_max_normal_usd
    max_conc = cfg.max_concurrent_stress if stress_active else cfg.max_concurrent_normal
    delta_d_stress = cfg.delta_d_stress if stress_active else 0.0
    tranches = tuple(c_max * w for w in cfg.tranche_weights)

    return MacroStressState(
        vix=vix_val,
        hy_oas_5d_chg_bps=oas_chg,
        hy_oas_pct=hy_oas_pct,
        dtb3_pct=dtb3_pct,
        dff_pct=dff_pct,
        vix_triggered=vix_triggered,
        hy_oas_triggered=hy_oas_triggered,
        stress_active=stress_active,
        trigger_reasons=tuple(reasons),
        c_max_usd=c_max,
        max_concurrent_positions=max_conc,
        delta_d_stress=delta_d_stress,
        tranche_budgets_usd=(tranches[0], tranches[1], tranches[2]),
    )


def check_portfolio_concurrency(
    candidate_ticker: str,
    candidate_gics_sector: str,
    candidate_acquirer_name: str,
    open_positions: Sequence[OpenPositionSummary],
    macro_state: MacroStressState,
    *,
    candidate_financing_group: str | None = None,
    clean_nw_usd: float | None = None,
    rules: RulesConfig | None = None,
) -> ConcurrencyCheckResult:
    """Enforce concurrency cap, $380k sleeve capacity, distinct GICS sector, and distinct buyer/financing."""
    cfg = rules or get_rules()
    norm_ticker = validate_ticker_allowed(candidate_ticker)
    if candidate_gics_sector:
        ensure_no_blocked_tickers_in_text(candidate_gics_sector)
    if candidate_acquirer_name:
        ensure_no_blocked_tickers_in_text(candidate_acquirer_name)
    if candidate_financing_group:
        ensure_no_blocked_tickers_in_text(candidate_financing_group)

    effective_c_max = macro_state.c_max_usd
    if clean_nw_usd is not None:
        nw = _require_finite(clean_nw_usd, "clean_nw_usd")
        if nw <= 0.0:
            raise ValueError("clean_nw_usd must be > 0 when provided")
        effective_c_max = min(effective_c_max, nw * cfg.sleeve.c_max_max_pct_clean_nw)

    active = [
        pos
        for pos in open_positions
        if pos.status.strip().upper() not in {"CLOSED", "CANCELLED", "EXITED"}
    ]
    allocated_usd = sum(pos.allocated_usd for pos in active)
    remaining_sleeve = max(0.0, cfg.ira_sleeve_usd - allocated_usd)

    rejection_codes: list[str] = []
    reasons: list[str] = []

    if len(active) >= macro_state.max_concurrent_positions:
        rejection_codes.append("CONCURRENCY_CAP_REACHED")
        reasons.append(
            f"Active positions ({len(active)}) >= max concurrent ({macro_state.max_concurrent_positions})"
        )

    if any(pos.ticker == norm_ticker for pos in active):
        rejection_codes.append("DUPLICATE_ACTIVE_TICKER")
        reasons.append(f"Ticker {norm_ticker} is already open in active_positions")

    if allocated_usd + effective_c_max > cfg.ira_sleeve_usd + 1e-6:
        rejection_codes.append("SLEEVE_CAPACITY_EXCEEDED")
        reasons.append(
            f"Allocated (${allocated_usd:,.0f}) + candidate (${effective_c_max:,.0f}) "
            f"exceeds IRA sleeve (${cfg.ira_sleeve_usd:,.0f})"
        )

    cand_sector = candidate_gics_sector.strip().upper()
    if cfg.sleeve.require_distinct_gics_sector and cand_sector:
        if any(pos.gics_sector.strip().upper() == cand_sector for pos in active if pos.gics_sector.strip()):
            rejection_codes.append("DUPLICATE_GICS_SECTOR")
            reasons.append(f"GICS sector '{candidate_gics_sector.strip()}' already represented in active sleeve")

    cand_acq = candidate_acquirer_name.strip().upper()
    cand_fin = candidate_financing_group.strip().upper() if candidate_financing_group else ""
    if cfg.sleeve.require_distinct_buyer_financing:
        for pos in active:
            pos_acq = pos.acquirer_name.strip().upper()
            pos_fin = pos.financing_group.strip().upper() if pos.financing_group else ""
            same_acq = bool(cand_acq and pos_acq and cand_acq == pos_acq)
            same_fin = bool(cand_fin and pos_fin and cand_fin == pos_fin)
            if same_acq or same_fin:
                rejection_codes.append("DUPLICATE_BUYER_OR_FINANCING")
                reasons.append(
                    f"Acquirer/financing conflict with active position {pos.ticker} ({pos.acquirer_name})"
                )
                break

    return ConcurrencyCheckResult(
        candidate_ticker=norm_ticker,
        allowed=len(rejection_codes) == 0,
        rejection_codes=tuple(rejection_codes),
        reasons=tuple(reasons),
        active_count=len(active),
        max_concurrent=macro_state.max_concurrent_positions,
        allocated_usd=allocated_usd,
        remaining_sleeve_usd=remaining_sleeve,
        effective_c_max_usd=effective_c_max,
    )


def compute_p_adj(
    quote_type: QuoteType,
    *,
    p_raw: float | None = None,
    eqv_usd: float | None = None,
    ev_usd: float | None = None,
    n_dil: float | None = None,
    nd_strict_usd: float = 0.0,
    v_low: float | None = None,
    v_high: float | None = None,
    type_iv_basis: TypeIVQuoteBasis = TypeIVQuoteBasis.PER_SHARE,
    rules: RulesConfig | None = None,
) -> PAdjResult:
    """Compute Gate 5B adjusted deal price P_adj across Quote Types I, II, III, and IV."""
    cfg = rules or get_rules()
    g5b = cfg.gate5b
    nd_val = _require_finite(nd_strict_usd, "nd_strict_usd")

    if quote_type == QuoteType.TYPE_I:
        if p_raw is None:
            raise ValueError("p_raw is required for QuoteType.TYPE_I")
        p_raw_val = _require_finite(p_raw, "p_raw")
        if p_raw_val <= 0.0:
            raise ValueError(f"p_raw must be > 0, got {p_raw_val}")
        haircut = g5b.type_1_haircut
        p_adj = p_raw_val * (1.0 - haircut)
        return PAdjResult(
            quote_type=quote_type,
            is_valid=True,
            p_adj=p_adj,
            p_unadjusted=p_raw_val,
            haircut_total=haircut,
        )

    if quote_type == QuoteType.TYPE_II:
        if eqv_usd is None or n_dil is None:
            raise ValueError("eqv_usd and n_dil are required for QuoteType.TYPE_II")
        eqv_val = _require_finite(eqv_usd, "eqv_usd")
        n_dil_val = _require_finite(n_dil, "n_dil")
        if eqv_val <= 0.0 or n_dil_val <= 0.0:
            raise ValueError("eqv_usd and n_dil must both be > 0")
        p_unadj = eqv_val / n_dil_val
        haircut = g5b.type_2_haircut
        p_adj = p_unadj * (1.0 - haircut)
        return PAdjResult(
            quote_type=quote_type,
            is_valid=True,
            p_adj=p_adj,
            p_unadjusted=p_unadj,
            haircut_total=haircut,
        )

    if quote_type == QuoteType.TYPE_III:
        if ev_usd is None or n_dil is None:
            raise ValueError("ev_usd and n_dil are required for QuoteType.TYPE_III")
        ev_val = _require_finite(ev_usd, "ev_usd")
        n_dil_val = _require_finite(n_dil, "n_dil")
        if ev_val <= 0.0 or n_dil_val <= 0.0:
            raise ValueError("ev_usd and n_dil must both be > 0")

        implied_eqv = ev_val - nd_val
        if implied_eqv <= 0.0:
            return PAdjResult(
                quote_type=quote_type,
                is_valid=False,
                rejection_code="EV_LE_ND_STRICT",
                rejection_reason=(
                    f"Enterprise value (${ev_val:,.2f}) <= ND_strict (${nd_val:,.2f}); "
                    "zero/negative residual equity value."
                ),
                p_adj=0.0,
                p_unadjusted=implied_eqv / n_dil_val,
                haircut_total=0.0,
            )

        lev_ratio = ev_val / implied_eqv
        haircut = g5b.type_3_base_haircut + g5b.type_3_leverage_haircut_coeff * lev_ratio
        p_unadj = implied_eqv / n_dil_val
        if haircut >= 1.0:
            return PAdjResult(
                quote_type=quote_type,
                is_valid=False,
                rejection_code="LEVERAGE_HAIRCUT_EXCEEDS_100PCT",
                rejection_reason=(
                    f"Type III leverage-scaled haircut ({haircut:.4f}) >= 1.00 "
                    f"at EV/EqV={lev_ratio:.2f}x."
                ),
                p_adj=0.0,
                p_unadjusted=p_unadj,
                haircut_total=haircut,
                leverage_ratio_ev_eqv=lev_ratio,
            )

        p_adj = p_unadj * (1.0 - haircut)
        return PAdjResult(
            quote_type=quote_type,
            is_valid=True,
            p_adj=p_adj,
            p_unadjusted=p_unadj,
            haircut_total=haircut,
            leverage_ratio_ev_eqv=lev_ratio,
        )

    # QuoteType.TYPE_IV
    if v_low is None or v_high is None:
        raise ValueError("v_low and v_high are required for QuoteType.TYPE_IV")
    v_low_val = _require_finite(v_low, "v_low")
    v_high_val = _require_finite(v_high, "v_high")
    if v_low_val <= 0.0 or v_high_val < v_low_val:
        raise ValueError(f"Invalid Type IV range: v_low={v_low_val}, v_high={v_high_val}")

    v_25 = g5b.type_4_v_low_weight * v_low_val + g5b.type_4_v_high_weight * v_high_val

    if type_iv_basis == TypeIVQuoteBasis.EV:
        if n_dil is None:
            raise ValueError("n_dil is required for QuoteType.TYPE_IV with EV basis")
        n_dil_val = _require_finite(n_dil, "n_dil")
        if n_dil_val <= 0.0:
            raise ValueError("n_dil must be > 0")
        implied_eqv = v_25 - nd_val
        if implied_eqv <= 0.0:
            return PAdjResult(
                quote_type=quote_type,
                type_iv_basis=type_iv_basis,
                is_valid=False,
                rejection_code="EV_LE_ND_STRICT",
                rejection_reason=(
                    f"Type IV V_25 EV (${v_25:,.2f}) <= ND_strict (${nd_val:,.2f}); "
                    "zero/negative residual equity value."
                ),
                p_adj=0.0,
                p_unadjusted=implied_eqv / n_dil_val,
                v_25=v_25,
                haircut_total=0.0,
            )
        lev_ratio = v_25 / implied_eqv if nd_val > 0.0 else None
        haircut = g5b.type_4_leakage_haircut + (
            g5b.type_4_leverage_haircut_coeff * lev_ratio if lev_ratio is not None else 0.0
        )
        p_unadj = implied_eqv / n_dil_val
        if haircut >= 1.0:
            return PAdjResult(
                quote_type=quote_type,
                type_iv_basis=type_iv_basis,
                is_valid=False,
                rejection_code="LEVERAGE_HAIRCUT_EXCEEDS_100PCT",
                rejection_reason=f"Type IV leverage-scaled haircut ({haircut:.4f}) >= 1.00.",
                p_adj=0.0,
                p_unadjusted=p_unadj,
                v_25=v_25,
                haircut_total=haircut,
                leverage_ratio_ev_eqv=lev_ratio,
            )
        return PAdjResult(
            quote_type=quote_type,
            type_iv_basis=type_iv_basis,
            is_valid=True,
            p_adj=p_unadj * (1.0 - haircut),
            p_unadjusted=p_unadj,
            v_25=v_25,
            haircut_total=haircut,
            leverage_ratio_ev_eqv=lev_ratio,
        )

    if type_iv_basis == TypeIVQuoteBasis.EQV:
        if n_dil is None:
            raise ValueError("n_dil is required for QuoteType.TYPE_IV with EQV basis")
        n_dil_val = _require_finite(n_dil, "n_dil")
        if n_dil_val <= 0.0:
            raise ValueError("n_dil must be > 0")
        p_unadj = v_25 / n_dil_val
        lev_ratio = (v_25 + nd_val) / v_25 if nd_val > 0.0 else None
        haircut = g5b.type_4_leakage_haircut + (
            g5b.type_4_leverage_haircut_coeff * lev_ratio if lev_ratio is not None else 0.0
        )
        if haircut >= 1.0:
            return PAdjResult(
                quote_type=quote_type,
                type_iv_basis=type_iv_basis,
                is_valid=False,
                rejection_code="LEVERAGE_HAIRCUT_EXCEEDS_100PCT",
                rejection_reason=f"Type IV EqV leverage-scaled haircut ({haircut:.4f}) >= 1.00.",
                p_adj=0.0,
                p_unadjusted=p_unadj,
                v_25=v_25,
                haircut_total=haircut,
                leverage_ratio_ev_eqv=lev_ratio,
            )
        return PAdjResult(
            quote_type=quote_type,
            type_iv_basis=type_iv_basis,
            is_valid=True,
            p_adj=p_unadj * (1.0 - haircut),
            p_unadjusted=p_unadj,
            v_25=v_25,
            haircut_total=haircut,
            leverage_ratio_ev_eqv=lev_ratio,
        )

    # TypeIVQuoteBasis.PER_SHARE
    lev_ratio: float | None = None
    if nd_val > 0.0:
        if n_dil is None:
            raise ValueError("n_dil is required for Type IV PER_SHARE when nd_strict_usd > 0")
        n_dil_val = _require_finite(n_dil, "n_dil")
        if n_dil_val <= 0.0:
            raise ValueError("n_dil must be > 0")
        eqv_25 = v_25 * n_dil_val
        lev_ratio = (eqv_25 + nd_val) / eqv_25
    haircut = g5b.type_4_leakage_haircut + (
        g5b.type_4_leverage_haircut_coeff * lev_ratio if lev_ratio is not None else 0.0
    )
    if haircut >= 1.0:
        return PAdjResult(
            quote_type=quote_type,
            type_iv_basis=type_iv_basis,
            is_valid=False,
            rejection_code="LEVERAGE_HAIRCUT_EXCEEDS_100PCT",
            rejection_reason=f"Type IV per-share leverage-scaled haircut ({haircut:.4f}) >= 1.00.",
            p_adj=0.0,
            p_unadjusted=v_25,
            v_25=v_25,
            haircut_total=haircut,
            leverage_ratio_ev_eqv=lev_ratio,
        )
    return PAdjResult(
        quote_type=quote_type,
        type_iv_basis=type_iv_basis,
        is_valid=True,
        p_adj=v_25 * (1.0 - haircut),
        p_unadjusted=v_25,
        v_25=v_25,
        haircut_total=haircut,
        leverage_ratio_ev_eqv=lev_ratio,
    )


def compute_s_arb(
    hy_oas_pct: float,
    vix: float,
    *,
    rules: RulesConfig | None = None,
) -> float:
    """Compute credit- and VIX-scaled arbitrageur annualized spread s_arb (decimal)."""
    cfg = rules or get_rules()
    g5b = cfg.gate5b
    oas_val = _require_finite(hy_oas_pct, "hy_oas_pct")
    vix_val = _require_finite(vix, "vix")
    if oas_val < 0.0 or vix_val < 0.0:
        raise ValueError("hy_oas_pct and vix must be non-negative")

    return (
        g5b.s_arb_base
        + g5b.s_arb_hy_oas_slope * max(0.0, oas_val - g5b.s_arb_hy_oas_baseline_pct)
        + g5b.s_arb_vix_slope_per_point * max(0.0, vix_val - g5b.s_arb_vix_baseline)
    )


def compute_y_div_perm(
    y_div_current: float,
    *,
    multiplier_override: float | None = None,
    rules: RulesConfig | None = None,
) -> float:
    """Compute permitted permanent dividend yield y_div,perm (default 0.25 * current, configurable to 0.0)."""
    cfg = rules or get_rules()
    div_val = _require_finite(y_div_current, "y_div_current")
    if div_val < 0.0:
        raise ValueError("y_div_current must be >= 0.0")
    mult = cfg.gate5b.y_div_perm_multiplier if multiplier_override is None else _require_finite(
        multiplier_override, "multiplier_override"
    )
    if not (0.0 <= mult <= 1.0):
        raise ValueError(f"multiplier_override must be in [0.0, 1.0], got {mult}")
    return mult * div_val


def compute_d_pin(
    r_f: float,
    s_arb: float,
    y_div_perm: float,
    t_exp_yr: float,
    *,
    i_buyer_vote: int = 0,
    delta_d_stress: float = 0.0,
    rules: RulesConfig | None = None,
) -> float:
    """Compute predicted closing discount d_pin with 1.25% floor."""
    cfg = rules or get_rules()
    g5b = cfg.gate5b

    rf_val = _require_finite(r_f, "r_f")
    sarb_val = _require_finite(s_arb, "s_arb")
    ydiv_val = _require_finite(y_div_perm, "y_div_perm")
    texp_val = _require_finite(t_exp_yr, "t_exp_yr")
    dstress_val = _require_finite(delta_d_stress, "delta_d_stress")

    if rf_val < 0.0 or sarb_val < 0.0 or ydiv_val < 0.0 or dstress_val < 0.0:
        raise ValueError("r_f, s_arb, y_div_perm, and delta_d_stress must be >= 0.0")
    if texp_val <= 0.0:
        raise ValueError("t_exp_yr must be > 0.0")
    if i_buyer_vote not in (0, 1):
        raise ValueError(f"i_buyer_vote must be 0 or 1, got {i_buyer_vote!r}")

    raw_d_pin = (
        (rf_val + sarb_val - ydiv_val) * texp_val
        + g5b.d_pin_base_spread
        + g5b.d_pin_buyer_vote_penalty * float(i_buyer_vote)
        + dstress_val
    )
    return max(g5b.d_pin_floor, raw_d_pin)


def compute_pin_and_break(
    p_adj: float,
    d_pin: float,
    p_unaffected: float,
    sector_etf_now: float,
    sector_etf_unaffected: float,
) -> PinAndBreakResult:
    """Compute P_pin = P_adj * (1 - d_pin) and sector-ETF-beta-adjusted P_break."""
    padj_val = _require_finite(p_adj, "p_adj")
    dpin_val = _require_finite(d_pin, "d_pin")
    p0_val = _require_finite(p_unaffected, "p_unaffected")
    etf_now = _require_finite(sector_etf_now, "sector_etf_now")
    etf_0 = _require_finite(sector_etf_unaffected, "sector_etf_unaffected")

    if padj_val <= 0.0 or p0_val <= 0.0 or etf_now <= 0.0 or etf_0 <= 0.0:
        raise ValueError("p_adj, p_unaffected, sector_etf_now, and sector_etf_unaffected must be > 0")
    if not (0.0 <= dpin_val < 1.0):
        raise ValueError(f"d_pin must be in [0.0, 1.0), got {dpin_val}")

    p_pin = padj_val * (1.0 - dpin_val)
    etf_ratio = etf_now / etf_0
    p_break = p0_val * etf_ratio
    return PinAndBreakResult(
        p_adj=padj_val,
        d_pin=dpin_val,
        p_pin=p_pin,
        p_unaffected=p0_val,
        sector_etf_now=etf_now,
        sector_etf_unaffected=etf_0,
        etf_ratio=etf_ratio,
        p_break=p_break,
        has_positive_deal_spread=p_pin > p_break,
    )


def compute_spot_implied_p_star(
    price: float,
    p_pin: float,
    p_break: float,
    r_f: float,
    *,
    rules: RulesConfig | None = None,
) -> float:
    """Compute exact implied deal-break-neutral probability p* at a given share price."""
    cfg = rules or get_rules()
    g5c = cfg.gate5c
    px = _require_finite(price, "price")
    ppin = _require_finite(p_pin, "p_pin")
    pbrk = _require_finite(p_break, "p_break")
    rf_val = _require_finite(r_f, "r_f")
    if px <= 0.0:
        raise ValueError(f"price must be > 0, got {px}")
    if ppin <= 0.0:
        raise ValueError(f"p_pin must be > 0.0, got {ppin}")
    if pbrk <= 0.0:
        raise ValueError(f"p_break must be > 0.0, got {pbrk}")
    if rf_val < 0.0:
        raise ValueError(f"r_f must be >= 0, got {rf_val}")
    if ppin <= pbrk:
        raise ValueError(f"p_pin ({ppin}) must be > p_break ({pbrk}) to compute implied p*")

    r_f_5d = rf_val * (g5c.r_f_days_numerator / g5c.r_f_days_denominator)
    return (px * (1.0 + r_f_5d) - pbrk) / (ppin - pbrk)


def compute_closed_form_ladders(
    ticker: str,
    track: TrackType,
    p_pin: float,
    p_break: float,
    r_f: float,
    *,
    p_live: float | None = None,
    c_max_usd: float | None = None,
    macro_state: MacroStressState | None = None,
    clean_nw_usd: float | None = None,
    rules: RulesConfig | None = None,
) -> SizingAndLadderResult:
    """Compute exact unrounded L_1^final, L_2, L_3, spot/L1 p*, and 50/30/20 HITL limit tickets."""
    cfg = rules or get_rules()
    g5c = cfg.gate5c
    norm_ticker = validate_ticker_allowed(ticker)

    ppin = _require_finite(p_pin, "p_pin")
    pbrk = _require_finite(p_break, "p_break")
    rf_val = _require_finite(r_f, "r_f")
    if ppin <= 0.0:
        raise ValueError(f"p_pin must be > 0.0, got {ppin}")
    if pbrk <= 0.0:
        raise ValueError(f"p_break must be > 0.0, got {pbrk}")
    if rf_val < 0.0:
        raise ValueError(f"r_f must be >= 0.0, got {rf_val}")
    if p_live is not None:
        plive = _require_finite(p_live, "p_live")
        if plive <= 0.0:
            raise ValueError(f"p_live must be > 0.0, got {plive}")
    else:
        plive = None

    p_max_map = {
        TrackType.TRACK_2A: cfg.p_max_2a,
        TrackType.TRACK_2B: cfg.p_max_2b,
        TrackType.TRACK_2C: cfg.p_max_2c,
    }
    p_max_star = p_max_map[track]

    if c_max_usd is not None:
        resolved_c_max = _require_finite(c_max_usd, "c_max_usd")
        if resolved_c_max <= 0.0:
            raise ValueError("c_max_usd must be > 0")
    elif macro_state is not None:
        resolved_c_max = macro_state.c_max_usd
    else:
        resolved_c_max = cfg.c_max_normal_usd

    if clean_nw_usd is not None:
        nw = _require_finite(clean_nw_usd, "clean_nw_usd")
        if nw <= 0.0:
            raise ValueError("clean_nw_usd must be > 0")
        resolved_c_max = min(resolved_c_max, nw * cfg.sleeve.c_max_max_pct_clean_nw)

    r_f_5d = rf_val * (g5c.r_f_days_numerator / g5c.r_f_days_denominator)
    l1_pin_cap = g5c.l1_pin_cap_multiplier * ppin

    if ppin <= pbrk:
        return SizingAndLadderResult(
            ticker=norm_ticker,
            track=track,
            is_valid=False,
            rejection_code="NON_POSITIVE_UPSIDE_OVER_BREAK",
            rejection_reason=f"P_pin (${ppin:.4f}) <= P_break (${pbrk:.4f}); no positive deal spread.",
            p_max_star=p_max_star,
            r_f=rf_val,
            r_f_5d=r_f_5d,
            p_pin=ppin,
            p_break=pbrk,
            l1_pin_cap=l1_pin_cap,
            l1_ev_implied=0.0,
            clamped_by_pin_cap=False,
            l1_final=0.0,
            l2_final=0.0,
            l3_final=0.0,
            p_star_l1=None,
            p_star_spot=None,
            c_max_usd=resolved_c_max,
            tranches=(),
            total_shares=0,
            total_estimated_notional_usd=0.0,
            hitl_ticket_text=f"HITL REJECTED ({norm_ticker}): P_pin <= P_break — ZERO AUTO-TRADE",
        )

    l1_ev_implied = (p_max_star * ppin + (1.0 - p_max_star) * pbrk) / (1.0 + r_f_5d)
    clamped_by_pin_cap = l1_pin_cap < l1_ev_implied
    l1_final = min(l1_pin_cap, l1_ev_implied)
    if l1_final <= 0.0:
        return SizingAndLadderResult(
            ticker=norm_ticker,
            track=track,
            is_valid=False,
            rejection_code="NON_POSITIVE_L1",
            rejection_reason=f"Computed L_1_final (${l1_final:.4f}) <= 0.",
            p_max_star=p_max_star,
            r_f=rf_val,
            r_f_5d=r_f_5d,
            p_pin=ppin,
            p_break=pbrk,
            l1_pin_cap=l1_pin_cap,
            l1_ev_implied=l1_ev_implied,
            clamped_by_pin_cap=clamped_by_pin_cap,
            l1_final=l1_final,
            l2_final=0.0,
            l3_final=0.0,
            p_star_l1=None,
            p_star_spot=None,
            c_max_usd=resolved_c_max,
            tranches=(),
            total_shares=0,
            total_estimated_notional_usd=0.0,
            hitl_ticket_text=f"HITL REJECTED ({norm_ticker}): L_1_final <= 0 — ZERO AUTO-TRADE",
        )

    l2_final = l1_final * (g5c.l2_pin_multiplier / g5c.l1_pin_cap_multiplier)
    l3_final = l1_final * (g5c.l3_pin_multiplier / g5c.l1_pin_cap_multiplier)

    p_star_l1 = compute_spot_implied_p_star(l1_final, ppin, pbrk, rf_val, rules=cfg)
    p_star_spot = (
        compute_spot_implied_p_star(plive, ppin, pbrk, rf_val, rules=cfg)
        if plive is not None
        else None
    )

    tranche_names: tuple[Literal["L1", "L2", "L3"], ...] = ("L1", "L2", "L3")
    tranche_prices = (l1_final, l2_final, l3_final)
    tranches: list[TrancheOrderTicket] = []
    for name, weight, px in zip(tranche_names, cfg.tranche_weights, tranche_prices, strict=True):
        budget = resolved_c_max * weight
        tick_px = _floor_tick(px)
        shares = math.floor(budget / px)
        est_notional = round(shares * tick_px, 2)
        tranches.append(
            TrancheOrderTicket(
                tranche=name,
                weight=weight,
                budget_usd=budget,
                limit_price=px,
                limit_price_tick=tick_px,
                shares=shares,
                estimated_notional_usd=est_notional,
            )
        )

    total_shares = sum(t.shares for t in tranches)
    total_notional = round(sum(t.estimated_notional_usd for t in tranches), 2)
    ticket_lines = [
        f"HITL LIMIT TICKET — {norm_ticker} ({track.value}) — ZERO AUTO-TRADE",
        f"C_max=${resolved_c_max:,.0f} | P_pin=${ppin:.4f} | P_break=${pbrk:.4f} | p_max*={p_max_star:.2%}",
        f"p*(L1)={p_star_l1:.4%}" + (f" | p*(spot)={p_star_spot:.4%}" if p_star_spot is not None else ""),
    ]
    for t in tranches:
        ticket_lines.append(
            f"  {t.tranche} ({t.weight:.0%} / ${t.budget_usd:,.0f}): BUY {t.shares} shs @ ${t.limit_price_tick:.2f} "
            f"(exact=${t.limit_price:.6f}, est=${t.estimated_notional_usd:,.2f})"
        )

    return SizingAndLadderResult(
        ticker=norm_ticker,
        track=track,
        is_valid=True,
        p_max_star=p_max_star,
        r_f=rf_val,
        r_f_5d=r_f_5d,
        p_pin=ppin,
        p_break=pbrk,
        l1_pin_cap=l1_pin_cap,
        l1_ev_implied=l1_ev_implied,
        clamped_by_pin_cap=clamped_by_pin_cap,
        l1_final=l1_final,
        l2_final=l2_final,
        l3_final=l3_final,
        p_star_l1=p_star_l1,
        p_star_spot=p_star_spot,
        c_max_usd=resolved_c_max,
        tranches=(tranches[0], tranches[1], tranches[2]),
        total_shares=total_shares,
        total_estimated_notional_usd=total_notional,
        hitl_ticket_text="\n".join(ticket_lines),
    )


def evaluate_velocity_breaker(
    l1_filled_at: datetime,
    l2_filled_at: datetime | None,
    *,
    rules: RulesConfig | None = None,
) -> VelocityBreakerResult:
    """Evaluate <120s rapid L1+L2 fill velocity breaker (pauses L3 tranche)."""
    cfg = rules or get_rules()
    threshold = cfg.velocity_breaker_seconds
    t1_utc = _ensure_utc(l1_filled_at, "l1_filled_at")

    if l2_filled_at is None:
        return VelocityBreakerResult(
            l1_filled_at_utc=t1_utc,
            l2_filled_at_utc=None,
            elapsed_seconds=None,
            threshold_seconds=threshold,
            triggered=False,
            l3_paused=False,
            velocity_breaker_paused=False,
            execution_event_type="TRANCHE_FILL",
            action_message="L1 filled; awaiting L2 fill (velocity breaker inactive).",
        )

    t2_utc = _ensure_utc(l2_filled_at, "l2_filled_at")
    elapsed = (t2_utc - t1_utc).total_seconds()
    if elapsed < 0.0:
        raise ValueError(f"l2_filled_at ({t2_utc.isoformat()}) cannot precede l1_filled_at ({t1_utc.isoformat()})")

    triggered = elapsed < float(threshold)
    if triggered:
        return VelocityBreakerResult(
            l1_filled_at_utc=t1_utc,
            l2_filled_at_utc=t2_utc,
            elapsed_seconds=elapsed,
            threshold_seconds=threshold,
            triggered=True,
            l3_paused=True,
            velocity_breaker_paused=True,
            execution_event_type="VELOCITY_BREAKER_TRIGGERED",
            action_message=(
                f"ANTI-WATERFALL VELOCITY BREAKER: L1+L2 filled in {elapsed:.2f}s (< {threshold}s). "
                "L3 order PAUSED for human verification."
            ),
        )

    return VelocityBreakerResult(
        l1_filled_at_utc=t1_utc,
        l2_filled_at_utc=t2_utc,
        elapsed_seconds=elapsed,
        threshold_seconds=threshold,
        triggered=False,
        l3_paused=False,
        velocity_breaker_paused=False,
        execution_event_type="TRANCHE_FILL",
        action_message=f"L1+L2 fill separation {elapsed:.2f}s (>= {threshold}s); L3 remains eligible.",
    )


def is_nyse_trading_day(
    d: date,
    *,
    holidays: Iterable[date] | None = None,
) -> bool:
    """Return True if date d is a weekday and not an NYSE holiday."""
    if d.weekday() >= 5:
        return False
    holiday_set = frozenset(holidays) if holidays is not None else nyse_holidays_for_year(d.year)
    return d not in holiday_set


def add_trading_days(
    start_dt_utc: datetime,
    trading_days: int,
    *,
    timezone_name: str = "America/New_York",
    holidays: Iterable[date] | None = None,
) -> datetime:
    """Advance start_dt_utc by trading_days NYSE trading days preserving ET wall-clock time."""
    if trading_days < 0:
        raise ValueError(f"trading_days must be >= 0, got {trading_days}")
    tz = ZoneInfo(timezone_name)
    start_utc = _ensure_utc(start_dt_utc, "start_dt_utc")
    start_local = start_utc.astimezone(tz)
    wall_time = start_local.timetz().replace(tzinfo=None)

    cur_date = start_local.date()
    holiday_override = frozenset(holidays) if holidays is not None else None
    remaining = trading_days
    while remaining > 0:
        cur_date += timedelta(days=1)
        if is_nyse_trading_day(cur_date, holidays=holiday_override):
            remaining -= 1

    target_local = datetime.combine(cur_date, wall_time, tzinfo=tz)
    return target_local.astimezone(timezone.utc)


def init_position_clock(
    track: TrackType,
    started_at_utc: datetime,
    *,
    rules: RulesConfig | None = None,
) -> ClockState:
    """Initialize T_5 (2A), T_8 (2B), or T_2 (2C) NYSE trading-day position clock."""
    cfg = rules or get_rules()
    start_utc = _ensure_utc(started_at_utc, "started_at_utc")
    days_map = {
        TrackType.TRACK_2A: cfg.tracks.track_2a.clock_td,
        TrackType.TRACK_2B: cfg.tracks.track_2b.clock_td,
        TrackType.TRACK_2C: cfg.tracks.track_2c.clock_td,
    }
    clock_days = days_map[track]
    expires_utc = add_trading_days(start_utc, clock_days, timezone_name=cfg.gate0.timezone)
    return ClockState(
        track=track,
        clock_days=clock_days,
        clock_started_at_utc=start_utc,
        clock_expires_at_utc=expires_utc,
        exclusivity_extended=False,
    )


def extend_clock_for_exclusivity(
    clock: ClockState,
    exclusivity_pr_confirmed: bool,
    *,
    rules: RulesConfig | None = None,
) -> ClockState:
    """Extend Track 2A T_5 clock to T_8 ONLY on formal exclusivity PR confirmation."""
    cfg = rules or get_rules()
    if clock.track != TrackType.TRACK_2A:
        raise ValueError(
            f"Exclusivity clock extension applies only to TRACK_2A, got {clock.track.value}"
        )
    if not exclusivity_pr_confirmed:
        raise ValueError("Formal exclusivity PR confirmation is required to extend Track 2A clock to T_8")
    if clock.exclusivity_extended:
        raise ValueError("Track 2A clock has already been extended to T_8")

    extended_days = cfg.tracks.track_2a.extended_clock_td
    expires_utc = add_trading_days(
        clock.clock_started_at_utc, extended_days, timezone_name=cfg.gate0.timezone
    )
    return ClockState(
        track=clock.track,
        clock_days=extended_days,
        clock_started_at_utc=clock.clock_started_at_utc,
        clock_expires_at_utc=expires_utc,
        exclusivity_extended=True,
        as_of_utc=clock.as_of_utc,
        is_expired=(clock.as_of_utc >= expires_utc) if clock.as_of_utc is not None else False,
        remaining_seconds=(
            max(0.0, (expires_utc - clock.as_of_utc).total_seconds())
            if clock.as_of_utc is not None
            else None
        ),
    )


def evaluate_clock_status(clock: ClockState, as_of_utc: datetime) -> ClockState:
    """Return ClockState annotated with expiration status at as_of_utc."""
    eval_utc = _ensure_utc(as_of_utc, "as_of_utc")
    is_expired = eval_utc >= clock.clock_expires_at_utc
    remaining = max(0.0, (clock.clock_expires_at_utc - eval_utc).total_seconds())
    return ClockState(
        track=clock.track,
        clock_days=clock.clock_days,
        clock_started_at_utc=clock.clock_started_at_utc,
        clock_expires_at_utc=clock.clock_expires_at_utc,
        exclusivity_extended=clock.exclusivity_extended,
        as_of_utc=eval_utc,
        is_expired=is_expired,
        remaining_seconds=remaining,
    )


def build_post_8k_exit_ticket(
    ticker: str,
    da_8k_detected_at: datetime,
    p_8k: float,
    total_shares: int,
    d_pin_actual: float,
    *,
    avg_entry_price: float | None = None,
    rules: RulesConfig | None = None,
) -> Post8KExitTicket:
    """Build deterministic Post-8-K 48h HITL exit ticket (Half 1, Half 2 +35 bps, 15:50 ET T_8K+1 walk-down)."""
    cfg = rules or get_rules()
    lc = cfg.lifecycle
    norm_ticker = validate_ticker_allowed(ticker)

    da_utc = _ensure_utc(da_8k_detected_at, "da_8k_detected_at")
    p_8k_val = _require_finite(p_8k, "p_8k")
    d_pin_val = _require_finite(d_pin_actual, "d_pin_actual")
    if p_8k_val <= 0.0:
        raise ValueError(f"p_8k must be > 0.0, got {p_8k_val}")
    if total_shares < 0:
        raise ValueError(f"total_shares must be >= 0, got {total_shares}")
    if not (0.0 <= d_pin_val < 1.0):
        raise ValueError(f"d_pin_actual must be in [0.0, 1.0), got {d_pin_val}")

    if avg_entry_price is not None:
        entry_val = _require_finite(avg_entry_price, "avg_entry_price")
        if entry_val <= 0.0:
            raise ValueError("avg_entry_price must be > 0.0 when provided")
    else:
        entry_val = None

    half_1_shares = math.floor(total_shares * lc.post_8k_half1_weight)
    half_2_shares = total_shares - half_1_shares

    half_1_price = p_8k_val * (1.0 - d_pin_val)
    tighten_dec = lc.post_8k_half2_tighten_bps / 10_000.0
    half_2_price = min(p_8k_val, p_8k_val * (1.0 - d_pin_val + tighten_dec))

    half_1_tick = round(half_1_price, 2)
    half_2_tick = min(round(p_8k_val, 2), round(half_2_price, 2))
    if half_2_price >= half_1_price:
        half_2_tick = max(half_1_tick, half_2_tick)

    exit_expires_utc = da_utc + timedelta(hours=lc.post_8k_exit_hours)
    walkdown_target_utc = add_trading_days(
        da_utc, lc.mandatory_walkdown_td_offset, timezone_name=cfg.gate0.timezone
    )
    et_tz = ZoneInfo(cfg.gate0.timezone)
    walkdown_date_et = walkdown_target_utc.astimezone(et_tz).date()
    hh_str, mm_str = lc.mandatory_walkdown_time_et.split(":")
    walkdown_et = datetime.combine(
        walkdown_date_et, time(int(hh_str), int(mm_str)), tzinfo=et_tz
    )
    walkdown_utc = walkdown_et.astimezone(timezone.utc)
    walkdown_label = (
        f"{walkdown_date_et.isoformat()} {lc.mandatory_walkdown_time_et} ET "
        f"(T_8K+{lc.mandatory_walkdown_td_offset})"
    )

    blended_exit_px = (
        (half_1_shares * half_1_price + half_2_shares * half_2_price) / total_shares
        if total_shares > 0
        else half_1_price
    )
    expected_spread_pct = (
        (blended_exit_px - entry_val) / entry_val if entry_val is not None else None
    )

    ticket_lines = [
        f"HITL POST-8-K 48H EXIT TICKET — {norm_ticker} — ZERO AUTO-TRADE",
        f"DA 8-K Detected: {da_utc.isoformat()} | P_8K=${p_8k_val:.4f} | d_pin_actual={d_pin_val:.4%}",
        f"Half 1 ({lc.post_8k_half1_weight:.0%}): SELL {half_1_shares} shs @ ${half_1_tick:.2f} (exact=${half_1_price:.6f})",
        f"Half 2 ({lc.post_8k_half2_weight:.0%}, +{lc.post_8k_half2_tighten_bps:.0f} bps): SELL {half_2_shares} shs @ ${half_2_tick:.2f} (exact=${half_2_price:.6f})",
        f"Mandatory Walk-Down: {walkdown_label} (UTC: {walkdown_utc.strftime('%Y-%m-%dT%H:%M:%SZ')})",
        f"48h Exit Window Expires: {exit_expires_utc.strftime('%Y-%m-%dT%H:%M:%SZ')}",
    ]

    return Post8KExitTicket(
        ticker=norm_ticker,
        da_8k_detected_at_utc=da_utc,
        p_8k=p_8k_val,
        d_pin_actual=d_pin_val,
        total_shares=total_shares,
        half_1_shares=half_1_shares,
        half_2_shares=half_2_shares,
        half_1_price=half_1_price,
        half_2_price=half_2_price,
        half_1_limit_tick=half_1_tick,
        half_2_limit_tick=half_2_tick,
        exit_window_expires_at_utc=exit_expires_utc,
        mandatory_walkdown_at_utc=walkdown_utc,
        mandatory_walkdown_et_label=walkdown_label,
        avg_entry_price=entry_val,
        expected_gross_spread_pct=expected_spread_pct,
        hitl_ticket_text="\n".join(ticket_lines),
    )


__all__ = [
    "ActivePositionRef",
    "ClockState",
    "ConcurrencyCheckResult",
    "MacroStressState",
    "OpenPositionSummary",
    "PAdjResult",
    "PinAndBreakResult",
    "Post8KExitTicket",
    "QuoteType",
    "SizingAndLadderResult",
    "TrackType",
    "TrancheOrderTicket",
    "TypeIVQuoteBasis",
    "VelocityBreakerResult",
    "add_trading_days",
    "build_post_8k_exit_ticket",
    "check_portfolio_concurrency",
    "compute_closed_form_ladders",
    "compute_d_pin",
    "compute_p_adj",
    "compute_pin_and_break",
    "compute_s_arb",
    "compute_spot_implied_p_star",
    "compute_y_div_perm",
    "evaluate_clock_status",
    "evaluate_macro_stress",
    "evaluate_velocity_breaker",
    "extend_clock_for_exclusivity",
    "init_position_clock",
    "is_nyse_trading_day",
    "nyse_holidays_for_year",
]
