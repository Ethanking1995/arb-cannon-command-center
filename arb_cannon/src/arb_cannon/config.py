"""Configuration loader, locked quantitative rules, and hard GOOG/GOOGL compliance guards."""

from __future__ import annotations

import math
import os
import re
import unicodedata
from collections.abc import Mapping
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from types import MappingProxyType
from typing import Annotated, Any, Final, Literal

import yaml
from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

BLOCKED_TICKERS: Final[frozenset[str]] = frozenset({"GOOG", "GOOGL"})
PACKAGE_ROOT: Final[Path] = Path(__file__).resolve().parents[2]
DEFAULT_RULES_PATH: Final[Path] = PACKAGE_ROOT / "config" / "rules.yaml"
DEFAULT_SEED_DEALS_PATH: Final[Path] = PACKAGE_ROOT / "config" / "seed_control_deals_2026.yaml"
DEFAULT_DB_PATH: Final[Path] = PACKAGE_ROOT / "data" / "arb_cannon.db"

_HHMM_RE: Final[re.Pattern[str]] = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")
_TICKER_FORMAT_RE: Final[re.Pattern[str]] = re.compile(r"(?=.{1,16}$)[A-Z0-9]+(?:[./\-^][A-Z0-9]+)*")
BLOCKED_TICKER_TEXT_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"(?<![A-Z0-9])\$?(?:NASDAQ:|NYSE:)?GOOGL?(?![A-Z0-9])"
)
_INVISIBLE_COMPLIANCE_CHARS: Final[frozenset[str]] = frozenset(
    {"\u200b", "\u200c", "\u200d", "\ufeff", "\u00ad", "\u2060"}
)


class ComplianceBlockError(ValueError):
    """Raised when a prohibited ticker (GOOG/GOOGL) or empty ticker is supplied."""


def _normalize_compliance_text(value: str) -> str:
    """Apply NFKC normalization, strip invisible/Cf chars, and uppercase without false-positiving on Google/GOGO/GOOGOL."""
    nfkc = unicodedata.normalize("NFKC", value)
    stripped = "".join(
        ch
        for ch in nfkc
        if ch not in _INVISIBLE_COMPLIANCE_CHARS and unicodedata.category(ch) != "Cf"
    )
    return stripped.upper()


def validate_ticker_allowed(ticker: str) -> str:
    """Normalize ticker and hard-reject GOOG/GOOGL (including evasion variants) or empty values."""
    if not isinstance(ticker, str):
        raise ValueError("Ticker must be a string")

    if not ticker.strip():
        raise ComplianceBlockError("Ticker cannot be empty")

    normalized = _normalize_compliance_text(ticker).strip()

    tokens = [tok for tok in re.split(r"[^A-Z0-9]+", normalized) if tok]
    if normalized in BLOCKED_TICKERS or any(tok in BLOCKED_TICKERS for tok in tokens):
        raise ComplianceBlockError(
            f"Compliance block: ticker '{normalized}' (GOOG/GOOGL) is strictly prohibited."
        )

    if not _TICKER_FORMAT_RE.fullmatch(normalized):
        raise ValueError(f"Invalid ticker format: {ticker!r}")

    return normalized


TickerStr = Annotated[str, AfterValidator(validate_ticker_allowed)]


def scan_text_for_blocked_tickers(text: str) -> list[str]:
    """Return deduplicated GOOG/GOOGL ticker tokens in free text without false-positiving on 'Google'."""
    if not text:
        return []
    matches = [
        m.group(0)
        for m in BLOCKED_TICKER_TEXT_PATTERN.finditer(_normalize_compliance_text(text))
    ]
    return list(dict.fromkeys(matches))


def ensure_no_blocked_tickers_in_text(text: str) -> None:
    """Raise ComplianceBlockError if free text contains any GOOG/GOOGL ticker reference."""
    found = scan_text_for_blocked_tickers(text)
    if found:
        raise ComplianceBlockError(
            f"Compliance block: prohibited ticker token(s) {found} found in input text."
        )


def ensure_no_blocked_tickers_in_value(value: Any) -> None:
    """Recursively validate strings, mappings (keys & values), and sequences against GOOG/GOOGL."""
    if value is None:
        return
    if isinstance(value, str):
        ensure_no_blocked_tickers_in_text(value)
    elif isinstance(value, Mapping):
        for k, v in value.items():
            ensure_no_blocked_tickers_in_value(k)
            ensure_no_blocked_tickers_in_value(v)
    elif isinstance(value, (list, tuple, set, frozenset)):
        for item in value:
            ensure_no_blocked_tickers_in_value(item)


def _validate_hhmm(value: str) -> str:
    if not _HHMM_RE.fullmatch(value):
        raise ValueError(f"Expected HH:MM 24h time string, got {value!r}")
    return value


class ComplianceRules(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    zero_auto_trade: Literal[True]
    hitl_only: Literal[True]
    blocked_tickers: tuple[str, ...]

    @field_validator("blocked_tickers")
    @classmethod
    def _validate_blocked_tickers(cls, v: tuple[str, ...]) -> tuple[str, ...]:
        normalized = tuple(item.strip().upper() for item in v)
        if not BLOCKED_TICKERS.issubset(set(normalized)):
            raise ValueError("compliance.blocked_tickers must include GOOG and GOOGL")
        return normalized


class CapitalSleeveRules(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    ira_sleeve_usd: float = Field(gt=0.0)
    idle_carry_ticker: str = Field(min_length=1)
    tlh_rate: float = Field(ge=0.0, le=1.0)
    c_max_normal_usd: float = Field(gt=0.0)
    c_max_pct_of_sleeve: float = Field(gt=0.0, le=1.0)
    c_max_max_pct_clean_nw: float = Field(gt=0.0, le=1.0)
    tranche_weights: tuple[float, float, float]
    max_concurrent_normal: int = Field(ge=1)
    require_distinct_gics_sector: bool
    require_distinct_buyer_financing: bool

    @model_validator(mode="after")
    def _check_sleeve_invariants(self) -> CapitalSleeveRules:
        if any(w <= 0.0 for w in self.tranche_weights):
            raise ValueError("All tranche_weights must be positive")
        if not math.isclose(sum(self.tranche_weights), 1.0, abs_tol=1e-9):
            raise ValueError("tranche_weights must sum to 1.0")
        expected_c_max = self.ira_sleeve_usd * self.c_max_pct_of_sleeve
        if not math.isclose(self.c_max_normal_usd, expected_c_max, rel_tol=1e-9, abs_tol=1e-6):
            raise ValueError("c_max_normal_usd must equal ira_sleeve_usd * c_max_pct_of_sleeve")
        return self


class MacroStressRules(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    vix_stress_threshold: float = Field(gt=0.0)
    hy_oas_5d_widening_bps_threshold: float = Field(gt=0.0)
    hy_oas_lookback_trading_days: int = Field(ge=1)
    c_max_stress_usd: float = Field(gt=0.0)
    max_concurrent_stress: int = Field(ge=1)
    delta_d_stress: float = Field(ge=0.0, lt=1.0)


class SessionWindowsET(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    exits_only_start: str
    exits_only_end: str
    track_2a_2b_buy_start: str
    track_2a_2b_buy_end: str
    zero_resting_bids_start: str
    zero_resting_bids_end: str
    track_2c_pre_sip_start: str
    track_2c_pre_sip_end: str
    track_2c_sip_start: str
    track_2c_sip_end: str

    @field_validator(
        "exits_only_start",
        "exits_only_end",
        "track_2a_2b_buy_start",
        "track_2a_2b_buy_end",
        "zero_resting_bids_start",
        "zero_resting_bids_end",
        "track_2c_pre_sip_start",
        "track_2c_pre_sip_end",
        "track_2c_sip_start",
        "track_2c_sip_end",
    )
    @classmethod
    def _check_hhmm(cls, v: str) -> str:
        return _validate_hhmm(v)


class Gate0Rules(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    allowed_domiciles: tuple[str, ...]
    allowed_exchanges: tuple[str, ...]
    rejected_structures: tuple[str, ...]
    min_mcap_usd: float = Field(gt=0.0)
    min_addv_usd: float = Field(gt=0.0)
    max_spread_pct: float = Field(gt=0.0, lt=1.0)
    min_depth_usd: float = Field(gt=0.0)
    depth_band_bps: float = Field(gt=0.0)
    max_collar_chase_pct: float = Field(gt=0.0, lt=1.0)
    timezone: str = Field(min_length=1)
    session_windows_et: SessionWindowsET


class Gate1Rules(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    tier1_outlets: tuple[str, ...]
    blocked_outlets: tuple[str, ...]
    hard_reject_conditions: tuple[str, ...]


class Track2ARules(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    p_max_star: float = Field(gt=0.0, lt=1.0)
    clock_td: int = Field(ge=1)
    extended_clock_td: int = Field(ge=1)
    near_term_phrases: tuple[str, ...]
    disqualifying_financing_phrases: tuple[str, ...]


class Track2BRules(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    p_max_star: float = Field(gt=0.0, lt=1.0)
    clock_td: int = Field(ge=1)
    override_boilerplate_phrases: tuple[str, ...]
    allowed_strategic_ratings_sp: tuple[str, ...]
    allowed_strategic_ratings_moodys: tuple[str, ...]
    max_d_pin: float = Field(gt=0.0, lt=1.0)
    max_t_exp_yr: float = Field(gt=0.0)
    required_buyer_vote: int = Field(ge=0, le=1)
    max_range_width_pct: float = Field(gt=0.0, lt=1.0)
    anchor_v_low_weight: float = Field(gt=0.0, lt=1.0)
    anchor_v_high_weight: float = Field(gt=0.0, lt=1.0)

    @model_validator(mode="after")
    def _check_anchor_weights(self) -> Track2BRules:
        if not math.isclose(
            self.anchor_v_low_weight + self.anchor_v_high_weight, 1.0, abs_tol=1e-9
        ):
            raise ValueError("anchor_v_low_weight + anchor_v_high_weight must equal 1.0")
        return self


class Track2CRules(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    p_max_star: float = Field(gt=0.0, lt=1.0)
    clock_td: int = Field(ge=1)
    rule_6190_collar_pct: float = Field(gt=0.0, lt=1.0)
    min_net_spread_to_p_pin: float = Field(gt=0.0, lt=1.0)
    valid_misread_types: tuple[str, ...]


class TracksRules(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    clocks_td: dict[str, int]
    track_2a: Track2ARules
    track_2b: Track2BRules
    track_2c: Track2CRules


class Dec6AdverseSelectionRules(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    sip_cutoff_utc: datetime
    et_session_start: str
    et_session_end: str
    warning_code: str = Field(min_length=1)
    exempt_misread_types: tuple[str, ...]

    @field_validator("sip_cutoff_utc", mode="after")
    @classmethod
    def _ensure_utc(cls, v: datetime) -> datetime:
        if v.tzinfo is None:
            return v.replace(tzinfo=timezone.utc)
        return v.astimezone(timezone.utc)

    @field_validator("et_session_start", "et_session_end")
    @classmethod
    def _check_hhmm(cls, v: str) -> str:
        return _validate_hhmm(v)


class Gate3Rules(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    require_all_cash_upfront: bool
    allow_cvr_only_biopharma_approved: bool
    cvr_valuation_usd: float = Field(ge=0.0)
    solvency_ratio: float = Field(gt=0.0)
    max_pf_net_debt_ebitda: float = Field(gt=0.0)


class Gate4Rules(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    max_horizontal_share: float = Field(gt=0.0, lt=1.0)
    reject_hash1_vs_hash2_overlap: bool
    reject_active_ftc_doj_litigation: bool
    reject_cfius_risk: bool
    duration_tiers: dict[str, float]


class Gate5ARules(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    convert_makewhole_buffer_pct: float = Field(ge=0.0, lt=1.0)
    convert_debt_mcap_threshold_pct: float = Field(gt=0.0, lt=1.0)
    env_lit_after_tax_weight: float = Field(gt=0.0, le=1.0)
    excluded_cash_categories: tuple[str, ...]
    misread_flag_code: str = Field(min_length=1)


class Gate5BRules(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    type_1_haircut: float = Field(ge=0.0, lt=1.0)
    type_2_haircut: float = Field(ge=0.0, lt=1.0)
    type_3_base_haircut: float = Field(ge=0.0, lt=1.0)
    type_3_leverage_haircut_coeff: float = Field(ge=0.0, lt=1.0)
    type_4_v_low_weight: float = Field(gt=0.0, lt=1.0)
    type_4_v_high_weight: float = Field(gt=0.0, lt=1.0)
    type_4_leakage_haircut: float = Field(ge=0.0, lt=1.0)
    type_4_leverage_haircut_coeff: float = Field(ge=0.0, lt=1.0)
    s_arb_base: float = Field(ge=0.0, lt=1.0)
    s_arb_hy_oas_slope: float = Field(ge=0.0)
    s_arb_hy_oas_baseline_pct: float = Field(ge=0.0, lt=1.0)
    s_arb_vix_slope_per_point: float = Field(ge=0.0)
    s_arb_vix_baseline: float = Field(ge=0.0)
    y_div_perm_multiplier: float = Field(ge=0.0, le=1.0)
    d_pin_floor: float = Field(gt=0.0, lt=1.0)
    d_pin_base_spread: float = Field(ge=0.0, lt=1.0)
    d_pin_buyer_vote_penalty: float = Field(ge=0.0, lt=1.0)

    @model_validator(mode="after")
    def _check_type4_weights(self) -> Gate5BRules:
        if not math.isclose(self.type_4_v_low_weight + self.type_4_v_high_weight, 1.0, abs_tol=1e-9):
            raise ValueError("type_4_v_low_weight + type_4_v_high_weight must equal 1.0")
        return self


class Gate5CRules(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    r_f_days_numerator: int = Field(ge=1)
    r_f_days_denominator: int = Field(ge=1)
    l1_pin_cap_multiplier: float = Field(gt=0.0, lt=1.0)
    l2_pin_multiplier: float = Field(gt=0.0, lt=1.0)
    l3_pin_multiplier: float = Field(gt=0.0, lt=1.0)

    @model_validator(mode="after")
    def _check_ladder_ordering(self) -> Gate5CRules:
        if not (1.0 > self.l1_pin_cap_multiplier > self.l2_pin_multiplier > self.l3_pin_multiplier > 0.0):
            raise ValueError("Ladder pin multipliers must strictly descend: 1 > L1 > L2 > L3 > 0")
        return self


class OrderLifecycleRules(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    velocity_breaker_seconds: int = Field(ge=1)
    post_8k_exit_hours: int = Field(ge=1)
    post_8k_half1_weight: float = Field(gt=0.0, lt=1.0)
    post_8k_half2_weight: float = Field(gt=0.0, lt=1.0)
    post_8k_half2_tighten_bps: float = Field(ge=0.0)
    mandatory_walkdown_time_et: str
    mandatory_walkdown_td_offset: int = Field(ge=0)

    @field_validator("mandatory_walkdown_time_et")
    @classmethod
    def _check_walkdown_hhmm(cls, v: str) -> str:
        return _validate_hhmm(v)

    @model_validator(mode="after")
    def _check_half_weights(self) -> OrderLifecycleRules:
        if not math.isclose(self.post_8k_half1_weight + self.post_8k_half2_weight, 1.0, abs_tol=1e-9):
            raise ValueError("post_8k_half1_weight + post_8k_half2_weight must equal 1.0")
        return self


class CollectorsRules(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    zero_paid_api_keys: Literal[True]
    sec_max_req_per_sec: float = Field(gt=0.0, le=8.0)
    sec_default_user_agent: str = Field(min_length=3)
    sec_submissions_url: str = Field(min_length=1)
    sec_companyfacts_url: str = Field(min_length=1)
    sec_efts_search_url: str = Field(min_length=1)
    sec_company_tickers_url: str = Field(min_length=1)
    fred_csv_url: str = Field(min_length=1)
    fred_hy_oas_series: str = Field(min_length=1)
    fred_dtb3_series: str = Field(min_length=1)
    fred_dff_series: str = Field(min_length=1)
    yfinance_addv_days: int = Field(ge=1)
    yfinance_vix_symbol: str = Field(min_length=1)
    rss_feeds: dict[str, str]
    http_timeout_seconds: float = Field(gt=0.0)
    max_retries: int = Field(ge=0)
    backoff_base_seconds: float = Field(ge=0.0)
    force_ipv4: bool
    cache_ttl_sec_seconds: int = Field(ge=0)
    cache_ttl_macro_seconds: int = Field(ge=0)
    cache_ttl_8k_seconds: int = Field(ge=0)


class RulesConfig(BaseModel):
    """Frozen, validated Arb Cannon v2.0 rules loaded from config/rules.yaml."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    version: str = Field(min_length=1)
    compliance: ComplianceRules
    sleeve: CapitalSleeveRules
    macro_stress: MacroStressRules
    gate0: Gate0Rules
    gate1: Gate1Rules
    tracks: TracksRules
    dec6_23_5: Dec6AdverseSelectionRules
    gate3: Gate3Rules
    gate4: Gate4Rules
    gate5a: Gate5ARules
    gate5b: Gate5BRules
    gate5c: Gate5CRules
    lifecycle: OrderLifecycleRules
    collectors: CollectorsRules

    @model_validator(mode="after")
    def _validate_cross_section_invariants(self) -> RulesConfig:
        expected_stress = 0.5 * self.sleeve.c_max_normal_usd
        if not math.isclose(
            self.macro_stress.c_max_stress_usd, expected_stress, rel_tol=1e-9, abs_tol=1e-6
        ):
            raise ValueError("macro_stress.c_max_stress_usd must equal 0.5 * sleeve.c_max_normal_usd")

        tiers = self.gate4.duration_tiers
        if not {"A", "B", "C"}.issubset(tiers.keys()):
            raise ValueError("gate4.duration_tiers must contain keys 'A', 'B', and 'C'")
        if not (0.0 < tiers["A"] < tiers["B"] < tiers["C"]):
            raise ValueError("gate4.duration_tiers must be strictly ascending: 0 < A < B < C")

        return self

    # Flat @property aliases matching PROJECT.md §1 Interface Contracts
    @property
    def ira_sleeve_usd(self) -> float:
        return self.sleeve.ira_sleeve_usd

    @property
    def c_max_normal_usd(self) -> float:
        return self.sleeve.c_max_normal_usd

    @property
    def c_max_stress_usd(self) -> float:
        return self.macro_stress.c_max_stress_usd

    @property
    def tranche_weights(self) -> tuple[float, float, float]:
        return self.sleeve.tranche_weights

    @property
    def max_concurrent_normal(self) -> int:
        return self.sleeve.max_concurrent_normal

    @property
    def max_concurrent_stress(self) -> int:
        return self.macro_stress.max_concurrent_stress

    @property
    def vix_stress_threshold(self) -> float:
        return self.macro_stress.vix_stress_threshold

    @property
    def hy_oas_5d_widening_bps_threshold(self) -> float:
        return self.macro_stress.hy_oas_5d_widening_bps_threshold

    @property
    def delta_d_stress(self) -> float:
        return self.macro_stress.delta_d_stress

    @property
    def dec6_sip_cutoff_utc(self) -> str:
        return self.dec6_23_5.sip_cutoff_utc.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    @property
    def dec6_sip_cutoff_dt(self) -> datetime:
        return self.dec6_23_5.sip_cutoff_utc

    @property
    def p_max_2a(self) -> float:
        return self.tracks.track_2a.p_max_star

    @property
    def p_max_2b(self) -> float:
        return self.tracks.track_2b.p_max_star

    @property
    def p_max_2c(self) -> float:
        return self.tracks.track_2c.p_max_star

    @property
    def clocks_td(self) -> Mapping[str, int]:
        return MappingProxyType(self.tracks.clocks_td)

    @property
    def min_mcap_usd(self) -> float:
        return self.gate0.min_mcap_usd

    @property
    def min_addv_usd(self) -> float:
        return self.gate0.min_addv_usd

    @property
    def max_spread_pct(self) -> float:
        return self.gate0.max_spread_pct

    @property
    def min_depth_usd(self) -> float:
        return self.gate0.min_depth_usd

    @property
    def solvency_ratio(self) -> float:
        return self.gate3.solvency_ratio

    @property
    def max_pf_net_debt_ebitda(self) -> float:
        return self.gate3.max_pf_net_debt_ebitda

    @property
    def track_2c_min_net_spread(self) -> float:
        return self.tracks.track_2c.min_net_spread_to_p_pin

    @property
    def velocity_breaker_seconds(self) -> int:
        return self.lifecycle.velocity_breaker_seconds

    @property
    def duration_tiers(self) -> Mapping[str, float]:
        return MappingProxyType(self.gate4.duration_tiers)


class AppSettings(BaseModel):
    """Runtime settings populated from environment variables with port 8088 default."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    db_path: Path = Field(default=DEFAULT_DB_PATH)
    rules_path: Path = Field(default=DEFAULT_RULES_PATH)
    seed_deals_path: Path = Field(default=DEFAULT_SEED_DEALS_PATH)
    sec_user_agent: str = Field(default="ArbCannonMonitor arb_research@example.com", min_length=3)
    host: str = Field(default="127.0.0.1", min_length=1)
    port: int = Field(default=8088, ge=1, le=65535)
    zero_auto_trade: Literal[True] = True

    @field_validator("sec_user_agent")
    @classmethod
    def _validate_user_agent(cls, v: str) -> str:
        stripped = v.strip()
        if len(stripped) < 3:
            raise ValueError("SEC_USER_AGENT must be a non-empty compliant User-Agent string")
        return stripped


def load_rules(rules_path: str | Path | None = None) -> RulesConfig:
    """Load and validate RulesConfig from YAML."""
    target = Path(rules_path).expanduser().resolve() if rules_path is not None else DEFAULT_RULES_PATH
    if not target.exists():
        raise FileNotFoundError(f"Rules YAML not found: {target}")
    raw_data = yaml.safe_load(target.read_text(encoding="utf-8"))
    return RulesConfig.model_validate(raw_data)


def load_settings() -> AppSettings:
    """Load AppSettings from environment variables (default port 8088)."""
    raw_db = os.getenv("ARB_CANNON_DB_PATH")
    raw_rules = os.getenv("ARB_CANNON_RULES_PATH")
    raw_seed = os.getenv("ARB_CANNON_SEED_DEALS_PATH")
    raw_ua = os.getenv("SEC_USER_AGENT")
    raw_host = os.getenv("ARB_CANNON_HOST")
    raw_port = os.getenv("ARB_CANNON_PORT")

    return AppSettings(
        db_path=Path(raw_db.strip()).expanduser() if raw_db and raw_db.strip() else DEFAULT_DB_PATH,
        rules_path=Path(raw_rules.strip()).expanduser() if raw_rules and raw_rules.strip() else DEFAULT_RULES_PATH,
        seed_deals_path=Path(raw_seed.strip()).expanduser() if raw_seed and raw_seed.strip() else DEFAULT_SEED_DEALS_PATH,
        sec_user_agent=raw_ua.strip() if raw_ua and raw_ua.strip() else "ArbCannonMonitor arb_research@example.com",
        host=raw_host.strip() if raw_host and raw_host.strip() else "127.0.0.1",
        port=int(raw_port.strip()) if raw_port and raw_port.strip() else 8088,
        zero_auto_trade=True,
    )


@lru_cache(maxsize=1)
def get_settings() -> AppSettings:
    """Return cached AppSettings."""
    return load_settings()


@lru_cache(maxsize=1)
def get_rules() -> RulesConfig:
    """Return cached RulesConfig loaded from get_settings().rules_path."""
    return load_rules(get_settings().rules_path)


def clear_config_caches() -> None:
    """Clear cached settings and rules (useful in tests after monkeypatching env vars)."""
    get_rules.cache_clear()
    get_settings.cache_clear()
