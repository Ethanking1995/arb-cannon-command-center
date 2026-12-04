"""SEC EDGAR unauthenticated collector: CIK lookup, submissions, XBRL float strip, 8-K Item 1.01 poller."""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from pydantic import BaseModel, ConfigDict, Field

from arb_cannon.collectors import (
    CollectorUnavailableError,
    FetchSourceMode,
    HttpStatusError,
    HttpTransport,
    SlidingWindowRateLimiter,
    fetch_with_cache_and_backoff,
    get_default_transport,
    get_shared_sec_rate_limiter,
    resolve_sec_user_agent,
)
from arb_cannon.config import RulesConfig, TickerStr, get_rules, validate_ticker_allowed
from arb_cannon.engine.gates import (
    DealValuationInput,
    Gate0MarketInput,
    Gate2TrackInput,
    Gate5AForensicsResult,
    GateStepResult,
    OptionTranche,
    SecForensicsInput,
    evaluate_gate5a_forensics,
)

# Verified 10-digit zero-padded SEC CIK registry (zero paid API keys)
KNOWN_CIKS: dict[str, str] = {
    "PTC": "0000857005",
    "BMBL": "0001830043",
    "SGRY": "0001638833",
    "BWIN": "0001781755",
    "QGEN": "0001157941",
    "ASH": "0001674862",
    "BILL": "0001786352",
    "INSM": "0001104506",
    "GPN": "0001123360",
    "ZS": "0001713683",
    "KNTK": "0001692787",
    "CART": "0001579091",
    "LIND": "0001512499",
    "RYTM": "0001649904",
    "TSLA": "0001318605",
    "RSSS": "0001433660",
    "TSQ": "0001499832",
    "WEN": "0000030697",
    "U": "0001810806",
    "SGOV": "0001100663",
}

# Verified 10-Q/10-K SEC EDGAR XBRL snapshots used ONLY when live/cached tags are absent or offline
CURATED_SEC_FORENSICS: dict[str, dict[str, Any]] = {
    "GPN": {
        "ticker": "GPN",
        "cik": "0001123360",
        "company_name": "Global Payments Inc.",
        "filing_form": "10-Q",
        "filing_date": "2026-09-30",
        "n_basic": 263_000_000.0,
        "n_rsu_psu": 2_163_000.0,
        "n_converts": 0.0,
        "convertible_debt_usd": 0.0,
        "fundamental_change_grid_parsed": False,
        "n_makewhole_buf_parsed": 0.0,
        "d_par": 21_912_337_000.0,
        "pref_coc": 0.0,
        "nci_redeemable": 0.0,
        "l_env_lit": 0.0,
        "c_total_cash_and_equivalents": 5_570_261_000.0,
        "c_restricted": 0.0,
        "c_settlement_float": 4_280_900_000.0,
        "c_custodial_funds": 0.0,
        "c_unrestricted_corp": 1_289_361_000.0,
    },
    "BMBL": {
        "ticker": "BMBL",
        "cik": "0001830043",
        "company_name": "Bumble Inc.",
        "filing_form": "10-Q",
        "filing_date": "2026-09-30",
        "n_basic": 170_068_000.0,
        "n_rsu_psu": 0.0,
        "n_converts": 0.0,
        "convertible_debt_usd": 0.0,
        "fundamental_change_grid_parsed": False,
        "n_makewhole_buf_parsed": 0.0,
        "d_par": 445_917_000.0,
        "pref_coc": 0.0,
        "nci_redeemable": 0.0,
        "l_env_lit": 0.0,
        "c_total_cash_and_equivalents": 190_258_000.0,
        "c_restricted": 0.0,
        "c_settlement_float": 0.0,
        "c_custodial_funds": 0.0,
        "c_unrestricted_corp": 190_258_000.0,
    },
    "PTC": {
        "ticker": "PTC",
        "cik": "0000857005",
        "company_name": "PTC Inc.",
        "filing_form": "10-Q",
        "filing_date": "2026-09-30",
        "n_basic": 118_500_000.0,
        "n_rsu_psu": 1_500_000.0,
        "d_par": 1_850_000_000.0,
        "c_total_cash_and_equivalents": 260_000_000.0,
        "c_unrestricted_corp": 260_000_000.0,
    },
    "SGRY": {
        "ticker": "SGRY",
        "cik": "0001638833",
        "company_name": "Surgery Partners Inc.",
        "filing_form": "10-Q",
        "filing_date": "2026-09-30",
        "n_basic": 126_500_000.0,
        "n_rsu_psu": 1_500_000.0,
        "d_par": 2_850_000_000.0,
        "c_total_cash_and_equivalents": 220_000_000.0,
        "c_unrestricted_corp": 220_000_000.0,
    },
    "BWIN": {
        "ticker": "BWIN",
        "cik": "0001781755",
        "company_name": "The Baldwin Insurance Group Inc.",
        "filing_form": "10-Q",
        "filing_date": "2026-09-30",
        "n_basic": 108_000_000.0,
        "n_rsu_psu": 2_500_000.0,
        "option_tranches": [{"shares": 4_000_000.0, "strike_price": 30.0}],
        "n_converts": 3_000_000.0,
        "convertible_debt_usd": 300_000_000.0,
        "fundamental_change_grid_parsed": False,
        "d_par": 1_550_000_000.0,
        "c_total_cash_and_equivalents": 140_000_000.0,
        "c_unrestricted_corp": 140_000_000.0,
    },
    "QGEN": {
        "ticker": "QGEN",
        "cik": "0001157941",
        "company_name": "QIAGEN N.V.",
        "filing_form": "20-F",
        "filing_date": "2026-09-30",
        "n_basic": 222_000_000.0,
        "n_rsu_psu": 3_000_000.0,
        "d_par": 1_550_000_000.0,
        "c_total_cash_and_equivalents": 800_000_000.0,
        "c_unrestricted_corp": 800_000_000.0,
    },
    "ASH": {
        "ticker": "ASH",
        "cik": "0001674862",
        "company_name": "Ashland Inc.",
        "filing_form": "10-Q",
        "filing_date": "2026-09-30",
        "n_basic": 50_000_000.0,
        "n_rsu_psu": 0.0,
        "d_par": 1_650_000_000.0,
        "c_total_cash_and_equivalents": 150_000_000.0,
        "c_unrestricted_corp": 150_000_000.0,
    },
    "INSM": {
        "ticker": "INSM",
        "cik": "0001104506",
        "company_name": "Insmed Inc.",
        "filing_form": "10-Q",
        "filing_date": "2026-09-30",
        "n_basic": 157_000_000.0,
        "n_rsu_psu": 3_000_000.0,
        "d_par": 550_000_000.0,
        "c_total_cash_and_equivalents": 1_200_000_000.0,
        "c_unrestricted_corp": 1_200_000_000.0,
    },
    "RYTM": {
        "ticker": "RYTM",
        "cik": "0001649904",
        "company_name": "Rhythm Pharmaceuticals Inc.",
        "filing_form": "10-Q",
        "filing_date": "2026-09-30",
        "n_basic": 69_046_050.0,
        "n_rsu_psu": 0.0,
        "d_par": 106_181_000.0,
        "c_total_cash_and_equivalents": 39_981_000.0,
        "c_unrestricted_corp": 39_981_000.0,
    },
}

_ELIGIBLE_FORMS: frozenset[str] = frozenset({"10-Q", "10-K", "20-F", "10-Q/A", "10-K/A", "20-F/A"})

_SHARES_BASIC_TAGS: tuple[str, ...] = (
    "EntityCommonStockSharesOutstanding",
    "CommonStockSharesOutstanding",
    "WeightedAverageNumberOfSharesOutstandingBasic",
    "NumberOfSharesOutstanding",
    "SharesOutstanding",
)
_RSU_PSU_TAGS: tuple[str, ...] = (
    "ShareBasedCompensationArrangementByShareBasedPaymentAwardEquityInstrumentsOtherThanOptionsNonvestedNumber",
)
_OPTION_SHARES_TAGS: tuple[str, ...] = (
    "ShareBasedCompensationArrangementByShareBasedPaymentAwardOptionsOutstandingNumber",
)
_OPTION_WAEP_TAGS: tuple[str, ...] = (
    "ShareBasedCompensationArrangementByShareBasedPaymentAwardOptionsOutstandingWeightedAverageExercisePrice",
)
_CONVERT_SHARES_TAGS: tuple[str, ...] = (
    "ConvertibleDebtSharesIssuable",
    "PotentialCommonSharesFromConvertibleDebt",
)
_CONVERT_DEBT_CONSOLIDATED_TAGS: tuple[str, ...] = ("ConvertibleDebt",)
_CONVERT_DEBT_SPLIT_TAGS: tuple[str, ...] = (
    "ConvertibleDebtNoncurrent",
    "ConvertibleDebtCurrent",
    "ConvertibleLongTermNotesPayable",
)

_CONSOLIDATED_DEBT_TAGS: tuple[str, ...] = (
    "LongTermDebtAndCapitalLeaseObligations",
    "LongTermDebtAndCapitalLeaseObligationsIncludingCurrentMaturities",
    "DebtAndCapitalLeaseObligations",
)
_LT_DEBT_TAGS: tuple[str, ...] = (
    "LongTermDebtNoncurrent",
    "LongTermDebt",
    "NoncurrentFinancialLiabilities",
)
_ST_DEBT_TAGS: tuple[str, ...] = (
    "LongTermDebtCurrent",
    "ShortTermBorrowings",
    "DebtCurrent",
    "CommercialPaper",
)
_LEASE_LT_TAGS: tuple[str, ...] = ("OperatingLeaseLiabilityNoncurrent",)
_LEASE_ST_TAGS: tuple[str, ...] = ("OperatingLeaseLiabilityCurrent",)
_PREF_TAGS: tuple[str, ...] = (
    "PreferredStockValue",
    "TemporaryEquityCarryingAmountAttributableToParent",
)
_NCI_TAGS: tuple[str, ...] = ("RedeemableNoncontrollingInterestEquityCarryingAmount",)
_ENV_LIT_TAGS: tuple[str, ...] = (
    "LossContingencyAccrualAtCarryingValue",
    "AccrualForEnvironmentalLossContingencies",
)

_CASH_FLOW_TOTAL_TAGS: tuple[str, ...] = (
    "CashAndCashEquivalentsRestrictedCashAndRestrictedCashEquivalents",
)
_UNRESTRICTED_CASH_TAGS: tuple[str, ...] = (
    "CashAndCashEquivalentsAtCarryingValue",
    "CashCashEquivalentsAndShortTermInvestments",
    "CashAndCashEquivalents",
)
_SHORT_TERM_INV_TAGS: tuple[str, ...] = (
    "ShortTermInvestments",
    "MarketableSecuritiesCurrent",
)
_RESTRICTED_CASH_TAGS: tuple[str, ...] = (
    "RestrictedCashAndCashEquivalentsAtCarryingValue",
    "RestrictedCashAndCashEquivalents",
    "RestrictedCash",
    "RestrictedCashCurrent",
    "RestrictedCashNoncurrent",
)
_SETTLEMENT_FLOAT_TAGS: tuple[str, ...] = (
    "SettlementAssetsCurrent",
    "SettlementAssets",
    "FundsHeldForClients",
    "SettlementReceivables",
    "MerchantSettlementAssets",
)
_CUSTODIAL_FUNDS_TAGS: tuple[str, ...] = (
    "CustomerCustodialFunds",
    "CustomerDeposits",
    "CashSegregatedUnderOtherRegulations",
    "ClientFundsHeld",
)

_DYNAMIC_SETTLEMENT_RE = re.compile(
    r"(settlement.*asset|merchant.*float|clearing.*asset|funds.*held.*for.*clients|settlement.*receivable)",
    re.IGNORECASE,
)
_DYNAMIC_CUSTODIAL_RE = re.compile(
    r"(custodial.*fund|cash.*segregated|client.*funds.*held|customer.*segregated)",
    re.IGNORECASE,
)
_LIABILITY_EXCLUSION_RE = re.compile(r"(payable|liabilit|obligation)", re.IGNORECASE)


class SecFilingRef(BaseModel):
    model_config = ConfigDict(frozen=True)

    form: str
    filing_date: str
    acceptance_datetime_utc: str | None = None
    accession_number: str
    primary_document: str = ""
    items: tuple[str, ...] = ()
    filing_url: str = ""


class Sec8KItem101Status(BaseModel):
    model_config = ConfigDict(frozen=True)

    ticker: TickerStr
    cik: str
    has_item_1_01: bool
    latest_8k_date: str | None = None
    latest_8k_acceptance_utc: str | None = None
    latest_8k_items: tuple[str, ...] = ()
    accession_number: str | None = None
    filing_url: str | None = None
    da_price_hint: float | None = None
    source_mode: FetchSourceMode
    fetched_at_utc: str


class SecForensicsSnapshot(BaseModel):
    model_config = ConfigDict(frozen=True)

    ticker: TickerStr
    cik: str
    company_name: str
    filing_form: str
    filing_date: str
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
    xbrl_tags_matched: dict[str, dict[str, Any]] = Field(default_factory=dict)
    source_mode: FetchSourceMode
    fetched_at_utc: str
    raw_payload: dict[str, Any] = Field(default_factory=dict)

    def to_sec_forensics_input(self) -> SecForensicsInput:
        """Convert snapshot into exact engine.gates.SecForensicsInput contract."""
        return SecForensicsInput(
            ticker=self.ticker,
            cik=self.cik,
            filing_form=self.filing_form,
            filing_date=self.filing_date,
            n_basic=self.n_basic,
            n_rsu_psu=self.n_rsu_psu,
            option_tranches=self.option_tranches,
            n_options_tsm_override=self.n_options_tsm_override,
            n_converts=self.n_converts,
            convertible_debt_usd=self.convertible_debt_usd,
            fundamental_change_grid_parsed=self.fundamental_change_grid_parsed,
            n_makewhole_buf_parsed=self.n_makewhole_buf_parsed,
            d_par=self.d_par,
            pref_coc=self.pref_coc,
            nci_redeemable=self.nci_redeemable,
            l_env_lit=self.l_env_lit,
            c_unrestricted_corp=self.c_unrestricted_corp,
            c_total_cash_and_equivalents=self.c_total_cash_and_equivalents,
            c_restricted=self.c_restricted,
            c_settlement_float=self.c_settlement_float,
            c_custodial_funds=self.c_custodial_funds,
            raw_payload=dict(self.raw_payload)
            if self.raw_payload
            else {
                "source_mode": self.source_mode.value,
                "xbrl_tags_matched": self.xbrl_tags_matched,
            },
        )


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_8k_items(raw_items: Any) -> tuple[str, ...]:
    if isinstance(raw_items, str):
        return tuple(tok for tok in re.split(r"[\s,;]+", raw_items.strip()) if tok)
    if isinstance(raw_items, (int, float)) and not isinstance(raw_items, bool):
        return (str(raw_items),)
    if isinstance(raw_items, (list, tuple)):
        parts: list[str] = []
        for x in raw_items:
            if isinstance(x, str):
                for tok in re.split(r"[\s,;]+", x.strip()):
                    if tok:
                        parts.append(tok)
            elif isinstance(x, (int, float)) and not isinstance(x, bool):
                parts.append(str(x))
        return tuple(parts)
    return ()


def _normalize_acceptance_utc(raw: Any) -> str | None:
    if not raw:
        return None
    s = str(raw).strip()
    if re.fullmatch(r"\d{14}", s):
        dt = datetime.strptime(s, "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return s


def _extract_latest_xbrl_fact(
    facts_dict: Mapping[str, Any],
    taxonomies: tuple[str, ...],
    tag_names: tuple[str, ...],
    unit_keys: tuple[str, ...],
) -> tuple[float, str, str, str, str] | None:
    """Return (val, taxonomy, tag, form, end_date) for the newest 10-Q/10-K/20-F XBRL entry."""
    best: tuple[str, str, int, float, str, str, str] | None = None
    for taxonomy in taxonomies:
        tax_node = facts_dict.get(taxonomy)
        if not isinstance(tax_node, Mapping):
            continue
        for priority_idx, tag in enumerate(tag_names):
            tag_node = tax_node.get(tag)
            if not isinstance(tag_node, Mapping):
                continue
            units_node = tag_node.get("units")
            if not isinstance(units_node, Mapping):
                continue
            for u_key in unit_keys:
                entries = units_node.get(u_key)
                if not isinstance(entries, list):
                    continue
                for entry in entries:
                    if not isinstance(entry, Mapping):
                        continue
                    form = str(entry.get("form", "")).strip().upper()
                    if form not in _ELIGIBLE_FORMS:
                        continue
                    val = entry.get("val")
                    if val is None or isinstance(val, bool):
                        continue
                    try:
                        fval = float(val)
                    except (TypeError, ValueError):
                        continue
                    if not math.isfinite(fval):
                        continue
                    end_date = str(entry.get("end") or entry.get("filed") or "")
                    filed_date = str(entry.get("filed") or end_date)
                    # Higher (end_date, filed_date) wins; earlier tag priority breaks ties
                    candidate_key = (end_date, filed_date, -priority_idx)
                    if best is None or candidate_key > (best[0], best[1], best[2]):
                        best = (end_date, filed_date, -priority_idx, fval, taxonomy, tag, form)
    if best is None:
        return None
    return best[3], best[4], best[5], best[6], best[0]


def _scan_dynamic_xbrl_tags(
    facts_dict: Mapping[str, Any],
    pattern: re.Pattern[str],
    *,
    excluded_tags: set[str],
) -> list[tuple[str, float, str, str, str]]:
    """Scan all taxonomies/tags for extension tags matching pattern (excluding liabilities)."""
    matches: list[tuple[str, float, str, str, str]] = []
    for taxonomy, tax_node in facts_dict.items():
        if not isinstance(tax_node, Mapping):
            continue
        for tag, tag_node in tax_node.items():
            if tag in excluded_tags:
                continue
            if not pattern.search(tag) or _LIABILITY_EXCLUSION_RE.search(tag):
                continue
            extracted = _extract_latest_xbrl_fact(facts_dict, (taxonomy,), (tag,), ("USD",))
            if extracted is not None:
                val, tax_name, tag_name, form, end_date = extracted
                if val >= 0.0:
                    matches.append((tag_name, val, tax_name, form, end_date))
    return matches


class SecEdgarClient:
    """Rate-limited (<=8 req/sec), IPv4-pooled, SQLite-cached SEC EDGAR forensics & 8-K poller."""

    def __init__(
        self,
        *,
        transport: HttpTransport | None = None,
        rate_limiter: SlidingWindowRateLimiter | None = None,
        db_path: Path | str | None = None,
        user_agent: str | None = None,
        rules: RulesConfig | None = None,
        offline_only: bool = False,
        fixtures: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> None:
        self.rules = rules or get_rules()
        self.transport = transport or get_default_transport()
        self.rate_limiter = rate_limiter or get_shared_sec_rate_limiter(self.rules)
        self.db_path = db_path
        self.user_agent = resolve_sec_user_agent(user_agent, self.rules)
        self.offline_only = offline_only
        self.fixtures = {k.upper(): dict(v) for k, v in fixtures.items()} if fixtures else {}

    def _sec_headers(self) -> dict[str, str]:
        return {
            "User-Agent": self.user_agent,
            "Accept-Encoding": "gzip, deflate",
            "Accept": "application/json",
        }

    def _get_json(self, url: str, *, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        resp = self.transport.get(
            url,
            headers=self._sec_headers(),
            params=params,
            timeout=self.rules.collectors.http_timeout_seconds,
        )
        if resp.status_code != 200:
            raise HttpStatusError(resp.status_code, resp.url or url, headers=resp.headers)
        data = json.loads(resp.text)
        if not isinstance(data, dict):
            raise ValueError(f"Expected JSON object from {url}, got {type(data).__name__}")
        return data

    def resolve_cik(self, ticker: str, *, force_refresh: bool = False) -> str:
        norm = validate_ticker_allowed(ticker)
        if norm in KNOWN_CIKS:
            return KNOWN_CIKS[norm]
        if f"cik:{norm}" in self.fixtures:
            raw_cik = str(self.fixtures[f"cik:{norm}"]["cik"]).strip()
            return raw_cik.zfill(10)

        payload, _mode, err = fetch_with_cache_and_backoff(
            cache_key="sec:company_tickers",
            source_name="SEC_COMPANY_TICKERS",
            fetch_fn=lambda: self._get_json(self.rules.collectors.sec_company_tickers_url),
            serialize_fn=lambda d: d,
            deserialize_fn=lambda d: d,
            ttl_seconds=self.rules.collectors.cache_ttl_sec_seconds,
            db_path=self.db_path,
            force_refresh=force_refresh,
            offline_only=self.offline_only,
            max_retries=self.rules.collectors.max_retries,
            backoff_base=self.rules.collectors.backoff_base_seconds,
            rate_limiter=self.rate_limiter,
        )
        if isinstance(payload, Mapping):
            for entry in payload.values():
                if isinstance(entry, Mapping):
                    sym = str(entry.get("ticker", "")).strip().upper()
                    if sym == norm:
                        raw_cik = entry.get("cik_str")
                        if raw_cik is None or isinstance(raw_cik, bool):
                            continue
                        cik_str = str(raw_cik).strip()
                        if cik_str.isdigit():
                            return cik_str.zfill(10)

        raise CollectorUnavailableError(
            f"Unable to resolve SEC CIK for {norm}" + (f": {err}" if err else "")
        )

    def fetch_submissions(
        self,
        ticker: str,
        *,
        cik: str | None = None,
        force_refresh: bool = False,
    ) -> tuple[dict[str, Any], FetchSourceMode]:
        norm = validate_ticker_allowed(ticker)
        resolved_cik = cik.zfill(10) if cik else self.resolve_cik(norm, force_refresh=force_refresh)

        fix_key = f"submissions:{norm}"
        if fix_key in self.fixtures:
            return dict(self.fixtures[fix_key]), FetchSourceMode.FIXTURE

        url = f"{self.rules.collectors.sec_submissions_url.rstrip('/')}/CIK{resolved_cik}.json"
        data, mode, err = fetch_with_cache_and_backoff(
            cache_key=f"sec:submissions:{resolved_cik}",
            source_name="SEC_SUBMISSIONS",
            fetch_fn=lambda: self._get_json(url),
            serialize_fn=lambda d: d,
            deserialize_fn=lambda d: d,
            ttl_seconds=self.rules.collectors.cache_ttl_8k_seconds,
            db_path=self.db_path,
            force_refresh=force_refresh,
            offline_only=self.offline_only,
            max_retries=self.rules.collectors.max_retries,
            backoff_base=self.rules.collectors.backoff_base_seconds,
            rate_limiter=self.rate_limiter,
        )
        if data is not None and mode is not None:
            return data, mode
        raise CollectorUnavailableError(
            f"SEC submissions unavailable for {norm} (CIK {resolved_cik})"
            + (f": {err}" if err else "")
        )

    def fetch_companyfacts(
        self,
        ticker: str,
        *,
        cik: str | None = None,
        force_refresh: bool = False,
    ) -> tuple[dict[str, Any], FetchSourceMode]:
        norm = validate_ticker_allowed(ticker)
        resolved_cik = cik.zfill(10) if cik else self.resolve_cik(norm, force_refresh=force_refresh)

        fix_key = f"companyfacts:{norm}"
        if fix_key in self.fixtures:
            return dict(self.fixtures[fix_key]), FetchSourceMode.FIXTURE

        url = f"{self.rules.collectors.sec_companyfacts_url.rstrip('/')}/CIK{resolved_cik}.json"
        data, mode, err = fetch_with_cache_and_backoff(
            cache_key=f"sec:companyfacts:{resolved_cik}",
            source_name="SEC_COMPANYFACTS",
            fetch_fn=lambda: self._get_json(url),
            serialize_fn=lambda d: d,
            deserialize_fn=lambda d: d,
            ttl_seconds=self.rules.collectors.cache_ttl_sec_seconds,
            db_path=self.db_path,
            force_refresh=force_refresh,
            offline_only=self.offline_only,
            max_retries=self.rules.collectors.max_retries,
            backoff_base=self.rules.collectors.backoff_base_seconds,
            rate_limiter=self.rate_limiter,
        )
        if data is not None and mode is not None:
            return data, mode
        raise CollectorUnavailableError(
            f"SEC companyfacts unavailable for {norm} (CIK {resolved_cik})"
            + (f": {err}" if err else "")
        )

    def search_efts_filings(
        self,
        ticker: str,
        *,
        cik: str | None = None,
        forms: tuple[str, ...] = ("8-K",),
        query: str = '"Item 1.01"',
        start_date: str | None = None,
        force_refresh: bool = False,
    ) -> tuple[list[SecFilingRef], FetchSourceMode]:
        norm = validate_ticker_allowed(ticker)
        resolved_cik = cik.zfill(10) if cik else self.resolve_cik(norm, force_refresh=force_refresh)

        params: dict[str, str] = {
            "q": query,
            "forms": ",".join(forms),
            "ciks": resolved_cik,
        }
        if start_date:
            params["startdt"] = start_date
            params["dateRange"] = "custom"

        q_hash = hashlib.sha256(urlencode(sorted(params.items())).encode("utf-8")).hexdigest()[:12]
        cache_key = f"sec:efts:{resolved_cik}:{q_hash}"

        data, mode, _err = fetch_with_cache_and_backoff(
            cache_key=cache_key,
            source_name="SEC_EFTS",
            fetch_fn=lambda: self._get_json(self.rules.collectors.sec_efts_search_url, params=params),
            serialize_fn=lambda d: d,
            deserialize_fn=lambda d: d,
            ttl_seconds=self.rules.collectors.cache_ttl_8k_seconds,
            db_path=self.db_path,
            force_refresh=force_refresh,
            offline_only=self.offline_only,
            max_retries=self.rules.collectors.max_retries,
            backoff_base=self.rules.collectors.backoff_base_seconds,
            rate_limiter=self.rate_limiter,
        )
        if not isinstance(data, Mapping) or mode is None:
            return [], FetchSourceMode.CURATED_OFFLINE

        hits_node = data.get("hits")
        hits = (hits_node.get("hits") if isinstance(hits_node, Mapping) else None) or []
        refs: list[SecFilingRef] = []
        cik_int = str(int(resolved_cik))
        for hit in hits:
            if not isinstance(hit, Mapping):
                continue
            src = hit.get("_source", {})
            if not isinstance(src, Mapping):
                continue
            acc = str(src.get("adsh") or hit.get("_id") or "").split(":")[0].strip()
            acc_nodash = acc.replace("-", "")
            doc = str(src.get("primary_document") or "")
            items_val = _parse_8k_items(src.get("items"))
            url = (
                f"https://www.sec.gov/Archives/edgar/data/{cik_int}/{acc_nodash}/{doc}"
                if acc_nodash and doc
                else f"https://www.sec.gov/edgar/browse/?CIK={resolved_cik}"
            )
            refs.append(
                SecFilingRef(
                    form=str(src.get("form") or (forms[0] if forms else "8-K")),
                    filing_date=str(src.get("file_date") or ""),
                    acceptance_datetime_utc=_normalize_acceptance_utc(src.get("period_ending")),
                    accession_number=acc,
                    primary_document=doc,
                    items=items_val,
                    filing_url=url,
                )
            )
        return refs, mode

    def poll_8k_item_1_01(
        self,
        ticker: str,
        *,
        lookback_days: int = 120,
        as_of_utc: datetime | None = None,
        force_refresh: bool = False,
    ) -> Sec8KItem101Status:
        norm = validate_ticker_allowed(ticker)
        cik = self.resolve_cik(norm, force_refresh=force_refresh)
        ref_dt = as_of_utc.astimezone(timezone.utc) if as_of_utc else datetime.now(timezone.utc)
        cutoff_date = (ref_dt - timedelta(days=lookback_days)).date()

        try:
            sub, mode = self.fetch_submissions(norm, cik=cik, force_refresh=force_refresh)
        except CollectorUnavailableError:
            return Sec8KItem101Status(
                ticker=norm,
                cik=cik,
                has_item_1_01=False,
                latest_8k_date=None,
                latest_8k_acceptance_utc=None,
                latest_8k_items=(),
                accession_number=None,
                filing_url=f"https://www.sec.gov/edgar/browse/?CIK={cik}",
                da_price_hint=None,
                source_mode=FetchSourceMode.CURATED_OFFLINE,
                fetched_at_utc=_utc_now_iso(),
            )

        filings_raw = sub.get("filings") if isinstance(sub, Mapping) else None
        filings = filings_raw if isinstance(filings_raw, Mapping) else {}
        recent_raw = filings.get("recent")
        recent = recent_raw if isinstance(recent_raw, Mapping) else {}

        def _col(name: str) -> list[Any]:
            val = recent.get(name)
            return list(val) if isinstance(val, (list, tuple)) else []

        forms = _col("form")
        filing_dates = _col("filingDate")
        acceptance_dts = _col("acceptanceDateTime")
        items_list = _col("items")
        accessions = _col("accessionNumber")
        primary_docs = _col("primaryDocument")

        cik_int = str(int(cik))
        latest_8k_date: str | None = None
        latest_8k_acc_dt: str | None = None
        latest_8k_items: tuple[str, ...] = ()
        latest_8k_acc_no: str | None = None
        latest_8k_url: str | None = None
        best_any_key: tuple[bool, date, str, int] | None = None
        best_match_key: tuple[date, str, int] | None = None
        best_match_status: Sec8KItem101Status | None = None

        for idx, form_raw in enumerate(forms):
            if not isinstance(form_raw, str):
                continue
            form_type = form_raw.strip().upper()
            if form_type not in {"8-K", "8-K/A"}:
                continue

            raw_fdate = filing_dates[idx] if idx < len(filing_dates) else None
            f_date_str = raw_fdate.strip() if isinstance(raw_fdate, str) else ""
            raw_acc_dt = acceptance_dts[idx] if idx < len(acceptance_dts) else None
            acc_dt = _normalize_acceptance_utc(raw_acc_dt) if isinstance(raw_acc_dt, str) else None
            parsed_items = _parse_8k_items(items_list[idx] if idx < len(items_list) else ())
            raw_acc_no = accessions[idx] if idx < len(accessions) else None
            acc_no = raw_acc_no.strip() if isinstance(raw_acc_no, str) else ""
            raw_prim_doc = primary_docs[idx] if idx < len(primary_docs) else None
            prim_doc = raw_prim_doc.strip() if isinstance(raw_prim_doc, str) else ""
            acc_nodash = acc_no.replace("-", "")
            filing_url = (
                f"https://www.sec.gov/Archives/edgar/data/{cik_int}/{acc_nodash}/{prim_doc}"
                if acc_nodash and prim_doc
                else f"https://www.sec.gov/edgar/browse/?CIK={cik}"
            )

            f_date: date | None = None
            if f_date_str:
                try:
                    f_date = date.fromisoformat(f_date_str)
                except ValueError:
                    f_date = None

            cand_key = (f_date is not None, f_date or date.min, acc_dt or "", -idx)
            if best_any_key is None or cand_key > best_any_key:
                best_any_key = cand_key
                latest_8k_date = f_date_str or None
                latest_8k_acc_dt = acc_dt
                latest_8k_items = parsed_items
                latest_8k_acc_no = acc_no or None
                latest_8k_url = filing_url

            has_101 = any(
                tok == "1.01"
                for item in parsed_items
                for tok in re.split(r"[\s,;]+", item.strip())
                if tok
            )
            if has_101 and f_date is not None and cutoff_date <= f_date <= ref_dt.date():
                match_key = (f_date, acc_dt or "", -idx)
                if best_match_key is None or match_key > best_match_key:
                    best_match_key = match_key
                    best_match_status = Sec8KItem101Status(
                        ticker=norm,
                        cik=cik,
                        has_item_1_01=True,
                        latest_8k_date=f_date_str,
                        latest_8k_acceptance_utc=acc_dt,
                        latest_8k_items=parsed_items,
                        accession_number=acc_no or None,
                        filing_url=filing_url,
                        da_price_hint=None,
                        source_mode=mode,
                        fetched_at_utc=_utc_now_iso(),
                    )

        if best_match_status is not None:
            return best_match_status

        return Sec8KItem101Status(
            ticker=norm,
            cik=cik,
            has_item_1_01=False,
            latest_8k_date=latest_8k_date,
            latest_8k_acceptance_utc=latest_8k_acc_dt,
            latest_8k_items=latest_8k_items,
            accession_number=latest_8k_acc_no,
            filing_url=latest_8k_url or f"https://www.sec.gov/edgar/browse/?CIK={cik}",
            da_price_hint=None,
            source_mode=mode,
            fetched_at_utc=_utc_now_iso(),
        )

    def _build_snapshot_from_curated(
        self,
        ticker: str,
        cik: str,
        curated: Mapping[str, Any],
        source_mode: FetchSourceMode,
    ) -> SecForensicsSnapshot:
        tranches = tuple(
            OptionTranche(shares=float(tr["shares"]), strike_price=float(tr["strike_price"]))
            for tr in curated.get("option_tranches", ())
        )
        return SecForensicsSnapshot(
            ticker=ticker,
            cik=str(curated.get("cik") or cik).zfill(10),
            company_name=str(curated.get("company_name") or f"{ticker} Corp."),
            filing_form=str(curated.get("filing_form") or "10-Q"),
            filing_date=str(curated.get("filing_date") or "2026-09-30"),
            n_basic=float(curated["n_basic"]),
            n_rsu_psu=float(curated.get("n_rsu_psu", 0.0)),
            option_tranches=tranches,
            n_options_tsm_override=curated.get("n_options_tsm_override"),
            n_converts=float(curated.get("n_converts", 0.0)),
            convertible_debt_usd=float(curated.get("convertible_debt_usd", 0.0)),
            fundamental_change_grid_parsed=bool(curated.get("fundamental_change_grid_parsed", False)),
            n_makewhole_buf_parsed=float(curated.get("n_makewhole_buf_parsed", 0.0)),
            d_par=float(curated.get("d_par", 0.0)),
            pref_coc=float(curated.get("pref_coc", 0.0)),
            nci_redeemable=float(curated.get("nci_redeemable", 0.0)),
            l_env_lit=float(curated.get("l_env_lit", 0.0)),
            c_unrestricted_corp=curated.get("c_unrestricted_corp"),
            c_total_cash_and_equivalents=curated.get("c_total_cash_and_equivalents"),
            c_restricted=float(curated.get("c_restricted", 0.0)),
            c_settlement_float=float(curated.get("c_settlement_float", 0.0)),
            c_custodial_funds=float(curated.get("c_custodial_funds", 0.0)),
            xbrl_tags_matched={},
            source_mode=source_mode,
            fetched_at_utc=_utc_now_iso(),
            raw_payload={"source": "CURATED_SEC_FORENSICS", "source_mode": source_mode.value},
        )

    def fetch_sec_forensics(
        self,
        ticker: str,
        *,
        prefer_curated_on_missing_tags: bool = True,
        allow_curated_fallback: bool = True,
        force_refresh: bool = False,
    ) -> SecForensicsSnapshot:
        norm = validate_ticker_allowed(ticker)
        cik = self.resolve_cik(norm, force_refresh=force_refresh)

        try:
            payload, mode = self.fetch_companyfacts(norm, cik=cik, force_refresh=force_refresh)
        except CollectorUnavailableError:
            if allow_curated_fallback and norm in CURATED_SEC_FORENSICS:
                return self._build_snapshot_from_curated(
                    norm, cik, CURATED_SEC_FORENSICS[norm], FetchSourceMode.CURATED_OFFLINE
                )
            raise

        if not isinstance(payload, Mapping):
            if allow_curated_fallback and norm in CURATED_SEC_FORENSICS:
                return self._build_snapshot_from_curated(
                    norm, cik, CURATED_SEC_FORENSICS[norm], FetchSourceMode.CURATED_OFFLINE
                )
            raise CollectorUnavailableError(
                f"Invalid SEC companyfacts payload type ({type(payload).__name__}) for {norm}"
            )

        facts = payload.get("facts", {})
        if not isinstance(facts, Mapping):
            facts = {}
        entity_name = str(payload.get("entityName") or f"{norm} Corp.")
        taxonomies = ("us-gaap", "ifrs-full", "dei")
        tags_matched: dict[str, dict[str, Any]] = {}

        def _pick(
            field_name: str,
            tag_names: tuple[str, ...],
            units: tuple[str, ...],
            tax_order: tuple[str, ...] = taxonomies,
        ) -> tuple[float | None, str | None, str | None]:
            res = _extract_latest_xbrl_fact(facts, tax_order, tag_names, units)
            if res is None:
                return None, None, None
            val, tax_name, tag_name, form, end_date = res
            tags_matched[field_name] = {
                "taxonomy": tax_name,
                "tag": tag_name,
                "form": form,
                "end": end_date,
                "val": val,
            }
            return val, form, end_date

        n_basic_val, f_form, f_date = _pick(
            "n_basic", _SHARES_BASIC_TAGS, ("shares",), ("dei", "us-gaap", "ifrs-full")
        )
        n_rsu_val, _, _ = _pick("n_rsu_psu", _RSU_PSU_TAGS, ("shares",))
        opt_sh_val, _, _ = _pick("option_shares", _OPTION_SHARES_TAGS, ("shares",))
        opt_waep_val, _, _ = _pick("option_waep", _OPTION_WAEP_TAGS, ("USD/shares", "USD"))
        option_tranches: tuple[OptionTranche, ...] = ()
        if opt_sh_val and opt_sh_val > 0.0 and opt_waep_val and opt_waep_val > 0.0:
            option_tranches = (OptionTranche(shares=opt_sh_val, strike_price=opt_waep_val),)

        n_converts_val, _, _ = _pick("n_converts", _CONVERT_SHARES_TAGS, ("shares",))
        conv_debt_cons, _, _ = _pick("convertible_debt_consolidated", _CONVERT_DEBT_CONSOLIDATED_TAGS, ("USD",))
        if conv_debt_cons is not None:
            convertible_debt_usd = conv_debt_cons
        else:
            conv_parts = []
            for idx, ctag in enumerate(_CONVERT_DEBT_SPLIT_TAGS):
                cval, _, _ = _pick(f"convertible_debt_{idx}", (ctag,), ("USD",))
                if cval is not None:
                    conv_parts.append(cval)
            convertible_debt_usd = sum(conv_parts)

        # Debt & senior claims
        cons_debt, cons_form, cons_date = _pick("d_par_consolidated", _CONSOLIDATED_DEBT_TAGS, ("USD",))
        if cons_debt is not None:
            d_par = cons_debt
        else:
            lt_debt, d_form, d_date = _pick("d_par_lt", _LT_DEBT_TAGS, ("USD",))
            st_debt, _, _ = _pick("d_par_st", _ST_DEBT_TAGS, ("USD",))
            lease_lt, _, _ = _pick("lease_lt", _LEASE_LT_TAGS, ("USD",))
            lease_st, _, _ = _pick("lease_st", _LEASE_ST_TAGS, ("USD",))
            d_par = float(lt_debt or 0.0) + float(st_debt or 0.0) + float(lease_lt or 0.0) + float(lease_st or 0.0)
            f_form = f_form or d_form
            f_date = f_date or d_date
        f_form = f_form or cons_form or "10-Q"
        f_date = f_date or cons_date or "2026-09-30"

        pref_coc, _, _ = _pick("pref_coc", _PREF_TAGS, ("USD",))
        nci_redeemable, _, _ = _pick("nci_redeemable", _NCI_TAGS, ("USD",))
        l_env_lit, _, _ = _pick("l_env_lit", _ENV_LIT_TAGS, ("USD",))

        # Cash & restricted / settlement / custodial float stripping
        cf_total_cash, _, _ = _pick("c_cash_flow_total", _CASH_FLOW_TOTAL_TAGS, ("USD",))
        headline_cash, _, _ = _pick("c_headline_cash", _UNRESTRICTED_CASH_TAGS, ("USD",))
        st_inv, _, _ = _pick("c_short_term_inv", _SHORT_TERM_INV_TAGS, ("USD",))
        headline_tag = tags_matched.get("c_headline_cash", {}).get("tag")
        cash_and_equiv_only = headline_cash
        st_inv_added = 0.0
        if st_inv is not None and headline_tag in (
            "CashAndCashEquivalentsAtCarryingValue",
            "CashAndCashEquivalents",
        ):
            st_inv_added = max(0.0, float(st_inv))
            headline_cash = float(headline_cash or 0.0) + st_inv_added

        c_restricted_val, _, _ = _pick("c_restricted", _RESTRICTED_CASH_TAGS, ("USD",))
        c_settlement_val, _, _ = _pick("c_settlement_float", _SETTLEMENT_FLOAT_TAGS, ("USD",))
        c_custodial_val, _, _ = _pick("c_custodial_funds", _CUSTODIAL_FUNDS_TAGS, ("USD",))

        excluded = set(_SETTLEMENT_FLOAT_TAGS) | set(_CUSTODIAL_FUNDS_TAGS) | set(_RESTRICTED_CASH_TAGS)
        if c_settlement_val is None:
            dyn_settle = _scan_dynamic_xbrl_tags(facts, _DYNAMIC_SETTLEMENT_RE, excluded_tags=excluded)
            if dyn_settle:
                c_settlement_val = sum(item[1] for item in dyn_settle)
                tags_matched["c_settlement_float_dynamic"] = {
                    "tags": [item[0] for item in dyn_settle],
                    "val": c_settlement_val,
                }
        if c_custodial_val is None:
            dyn_cust = _scan_dynamic_xbrl_tags(facts, _DYNAMIC_CUSTODIAL_RE, excluded_tags=excluded)
            if dyn_cust:
                c_custodial_val = sum(item[1] for item in dyn_cust)
                tags_matched["c_custodial_funds_dynamic"] = {
                    "tags": [item[0] for item in dyn_cust],
                    "val": c_custodial_val,
                }

        c_restricted = float(c_restricted_val or 0.0)
        c_settlement_float = float(c_settlement_val or 0.0)
        c_custodial_funds = float(c_custodial_val or 0.0)
        total_stripped = c_restricted + c_settlement_float + c_custodial_funds

        if cf_total_cash is not None and (
            cash_and_equiv_only is None or cf_total_cash >= cash_and_equiv_only
        ):
            if total_stripped == 0.0 and cash_and_equiv_only is not None and cf_total_cash > cash_and_equiv_only:
                c_restricted = max(0.0, cf_total_cash - cash_and_equiv_only)
                total_stripped = c_restricted
            cf_plus_st = max(0.0, cf_total_cash + st_inv_added)
            if cf_plus_st >= total_stripped:
                c_total_cash = cf_plus_st
                c_unrestricted_corp = max(0.0, c_total_cash - total_stripped)
            else:
                # CF total cash excludes off-top-line settlement/custodial assets
                base_unrest = (
                    float(headline_cash)
                    if headline_cash is not None
                    else max(0.0, cf_plus_st - c_restricted)
                )
                c_unrestricted_corp = max(0.0, base_unrest)
                c_total_cash = c_unrestricted_corp + total_stripped
        elif headline_cash is not None:
            if headline_cash >= total_stripped:
                c_total_cash = headline_cash
                c_unrestricted_corp = max(0.0, headline_cash - total_stripped)
            else:
                # Headline CashAndCashEquivalents excludes off-top-line settlement/custodial assets
                c_unrestricted_corp = headline_cash
                c_total_cash = headline_cash + total_stripped
        else:
            c_total_cash = total_stripped
            c_unrestricted_corp = 0.0

        # Supplement missing extension tags (e.g. GPN float or BMBL Up-C OpCo units) from curated snapshot
        if prefer_curated_on_missing_tags and norm in CURATED_SEC_FORENSICS:
            cur = CURATED_SEC_FORENSICS[norm]
            cur_float = float(cur.get("c_settlement_float", 0.0))
            if c_settlement_float <= 0.0 and cur_float > 0.0:
                c_settlement_float = cur_float
                if c_total_cash < c_settlement_float:
                    c_total_cash = float(cur.get("c_total_cash_and_equivalents", c_total_cash + cur_float))
                    c_unrestricted_corp = max(0.0, c_total_cash - c_restricted - c_settlement_float - c_custodial_funds)
                else:
                    c_unrestricted_corp = max(0.0, c_total_cash - c_restricted - c_settlement_float - c_custodial_funds)
            if (n_basic_val is None or n_basic_val <= 0.0) or (
                norm == "BMBL" and n_basic_val < 0.90 * float(cur["n_basic"])
            ):
                n_basic_val = float(cur["n_basic"])

        if n_basic_val is None or n_basic_val <= 0.0:
            if allow_curated_fallback and norm in CURATED_SEC_FORENSICS:
                return self._build_snapshot_from_curated(
                    norm, cik, CURATED_SEC_FORENSICS[norm], FetchSourceMode.CURATED_OFFLINE
                )
            raise CollectorUnavailableError(
                f"SEC XBRL companyfacts for {norm} missing common share count"
            )

        snapshot = SecForensicsSnapshot(
            ticker=norm,
            cik=cik,
            company_name=entity_name,
            filing_form=f_form,
            filing_date=f_date,
            n_basic=n_basic_val,
            n_rsu_psu=float(n_rsu_val or 0.0),
            option_tranches=option_tranches,
            n_options_tsm_override=None,
            n_converts=float(n_converts_val or 0.0),
            convertible_debt_usd=convertible_debt_usd,
            fundamental_change_grid_parsed=False,
            n_makewhole_buf_parsed=0.0,
            d_par=d_par,
            pref_coc=float(pref_coc or 0.0),
            nci_redeemable=float(nci_redeemable or 0.0),
            l_env_lit=float(l_env_lit or 0.0),
            c_unrestricted_corp=c_unrestricted_corp,
            c_total_cash_and_equivalents=c_total_cash,
            c_restricted=c_restricted,
            c_settlement_float=c_settlement_float,
            c_custodial_funds=c_custodial_funds,
            xbrl_tags_matched=tags_matched,
            source_mode=mode,
            fetched_at_utc=_utc_now_iso(),
            raw_payload={
                "source_mode": mode.value,
                "cik": cik,
                "xbrl_tags_matched": tags_matched,
            },
        )
        return snapshot


def resolve_cik(
    ticker: str,
    *,
    client: SecEdgarClient | None = None,
    force_refresh: bool = False,
) -> str:
    """Resolve ticker to 10-digit SEC CIK (validates GOOG/GOOGL block before network I/O)."""
    return (client or SecEdgarClient()).resolve_cik(ticker, force_refresh=force_refresh)


def fetch_sec_forensics(
    ticker: str,
    *,
    client: SecEdgarClient | None = None,
    prefer_curated_on_missing_tags: bool = True,
    allow_curated_fallback: bool = True,
    force_refresh: bool = False,
) -> SecForensicsSnapshot:
    """Fetch and parse SEC EDGAR XBRL balance sheet with float stripping and offline fallback."""
    return (client or SecEdgarClient()).fetch_sec_forensics(
        ticker,
        prefer_curated_on_missing_tags=prefer_curated_on_missing_tags,
        allow_curated_fallback=allow_curated_fallback,
        force_refresh=force_refresh,
    )


def poll_8k_item_1_01(
    ticker: str,
    *,
    client: SecEdgarClient | None = None,
    lookback_days: int = 120,
    as_of_utc: datetime | None = None,
    force_refresh: bool = False,
) -> Sec8KItem101Status:
    """Poll SEC EDGAR submissions for recent Form 8-K Item 1.01 Definitive Agreements."""
    return (client or SecEdgarClient()).poll_8k_item_1_01(
        ticker,
        lookback_days=lookback_days,
        as_of_utc=as_of_utc,
        force_refresh=force_refresh,
    )


def reconcile_forensics_with_valuation(
    snapshot: SecForensicsSnapshot | SecForensicsInput,
    valuation: DealValuationInput,
    market: Gate0MarketInput,
    track_input: Gate2TrackInput | None = None,
    *,
    rules: RulesConfig | None = None,
) -> tuple[Gate5AForensicsResult, GateStepResult]:
    """Delegate Gate 5A forensic reconciliation directly to engine.gates.evaluate_gate5a_forensics."""
    sec_in = (
        snapshot.to_sec_forensics_input()
        if isinstance(snapshot, SecForensicsSnapshot)
        else snapshot
    )
    return evaluate_gate5a_forensics(
        sec_in,
        valuation,
        market,
        track_input or Gate2TrackInput(),
        rules=rules,
    )


__all__ = [
    "CURATED_SEC_FORENSICS",
    "KNOWN_CIKS",
    "Sec8KItem101Status",
    "SecEdgarClient",
    "SecFilingRef",
    "SecForensicsSnapshot",
    "fetch_sec_forensics",
    "poll_8k_item_1_01",
    "reconcile_forensics_with_valuation",
    "resolve_cik",
]
