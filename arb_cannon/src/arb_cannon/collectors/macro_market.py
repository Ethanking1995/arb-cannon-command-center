"""FRED CSV macro collector (BAMLH0A0HYM2, DTB3, DFF), yfinance market telemetry, FX, & MacroSnapshot persistence."""

from __future__ import annotations

import csv
import io
import math
from collections.abc import Mapping
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Literal, Protocol
from urllib.parse import quote

from pydantic import BaseModel, ConfigDict, Field

from arb_cannon.collectors import (
    CollectorUnavailableError,
    FetchSourceMode,
    HttpStatusError,
    HttpTransport,
    fetch_with_cache_and_backoff,
    get_default_transport,
)
from arb_cannon.config import RulesConfig, TickerStr, get_rules, validate_ticker_allowed
from arb_cannon.db import MacroSnapshot, session_scope
from arb_cannon.engine.gates import Gate0MarketInput, MacroContextInput
from arb_cannon.engine.sizing_and_exits import MacroStressState, evaluate_macro_stress

GICS_SECTOR_TO_ETF: dict[str, str] = {
    "INFORMATION TECHNOLOGY": "XLK",
    "TECHNOLOGY": "XLK",
    "HEALTH CARE": "XLV",
    "HEALTHCARE": "XLV",
    "FINANCIALS": "XLF",
    "FINANCIAL SERVICES": "XLF",
    "INDUSTRIALS": "XLI",
    "MATERIALS": "XLB",
    "BASIC MATERIALS": "XLB",
    "CONSUMER DISCRETIONARY": "XLY",
    "CONSUMER CYCLICAL": "XLY",
    "CONSUMER STAPLES": "XLP",
    "CONSUMER DEFENSIVE": "XLP",
    "ENERGY": "XLE",
    "COMMUNICATION SERVICES": "XLC",
    "TELECOMMUNICATIONS": "XLC",
    "UTILITIES": "XLU",
    "REAL ESTATE": "XLRE",
}

# Narrow allowlist for NYSE/Nasdaq primary USD SEC-reporting issuers incorporated in NL (e.g. QGEN).
# Non-allowlisted foreign issuers (UK/CH/DE/un-exempted NL/AU/CN/KY VIEs) retain foreign domicile
# so Gate 0 rejects them with G0_DOMICILE_REJECTED.
US_PRIMARY_NYSE_NASDAQ_SEC_FILER_ALLOWLIST: frozenset[str] = frozenset({"QGEN"})

_COUNTRY_TO_CODE: dict[str, str] = {
    "UNITED STATES": "US",
    "UNITED STATES OF AMERICA": "US",
    "USA": "US",
    "US": "US",
    "NETHERLANDS": "NL",
    "THE NETHERLANDS": "NL",
    "NL": "NL",
    "UNITED KINGDOM": "UK",
    "GREAT BRITAIN": "UK",
    "UK": "UK",
    "SWITZERLAND": "CH",
    "CH": "CH",
    "GERMANY": "DE",
    "DE": "DE",
    "AUSTRALIA": "AU",
    "AU": "AU",
    "CHINA": "CN",
    "CN": "CN",
    "CAYMAN ISLANDS": "KY",
    "KY": "KY",
    "CANADA": "CA",
    "CA": "CA",
}

_EXCHANGE_MAP: dict[str, str] = {
    "NMS": "NASDAQ",
    "NGM": "NASDAQ",
    "NCM": "NASDAQ",
    "NAS": "NASDAQ",
    "NASDAQ": "NASDAQ",
    "NYQ": "NYSE",
    "NYS": "NYSE",
    "NYSE": "NYSE",
    "ASE": "NYSE_AMERICAN",
    "PNK": "OTC",
    "OTC": "OTC",
    "OTCMKTS": "OTC",
    "LSE": "LSE",
    "ASX": "ASX",
    "EPA": "EURONEXT",
    "AMS": "EURONEXT",
}

_CURATED_FX_DEFAULTS: dict[str, float] = {
    "EURUSD": 1.0850,
    "GBPUSD": 1.2700,
    "CHFUSD": 1.1350,
}

_CURATED_MACRO_DEFAULT: dict[str, float] = {
    "vix": 18.5,
    "hy_oas_pct": 0.0320,
    "hy_oas_5d_chg_bps": 5.0,
    "dtb3_pct": 0.0450,
    "dff_pct": 0.0450,
}

CURATED_MARKET_TELEMETRY: dict[str, dict[str, Any]] = {
    "PTC": {
        "company_name": "PTC Inc.",
        "domicile": "US",
        "exchange": "NASDAQ",
        "gics_sector": "Information Technology",
        "unaffected_mcap_usd": 17_280_000_000.0,
        "addv_20d_usd": 145_000_000.0,
        "p_unaffected": 144.00,
        "p_reference_close": 144.00,
        "p_live": 172.80,
        "p_session_low": 171.50,
        "bid_ask_spread_pct": 0.0025,
        "depth_within_50bps_usd": 120_000.0,
        "sector_etf_symbol": "XLK",
        "sector_etf_now": 235.0,
        "sector_etf_unaffected": 235.0,
        "y_div_current": 0.0,
    },
    "BMBL": {
        "company_name": "Bumble Inc.",
        "domicile": "US",
        "exchange": "NASDAQ",
        "gics_sector": "Communication Services",
        "unaffected_mcap_usd": 1_020_408_000.0,
        "addv_20d_usd": 32_000_000.0,
        "p_unaffected": 6.00,
        "p_reference_close": 6.50,
        "p_live": 7.10,
        "p_session_low": 7.00,
        "bid_ask_spread_pct": 0.0030,
        "depth_within_50bps_usd": 65_000.0,
        "sector_etf_symbol": "XLC",
        "sector_etf_now": 95.0,
        "sector_etf_unaffected": 95.0,
        "y_div_current": 0.0,
    },
    "SGRY": {
        "company_name": "Surgery Partners Inc.",
        "domicile": "US",
        "exchange": "NASDAQ",
        "gics_sector": "Health Care",
        "unaffected_mcap_usd": 2_016_000_000.0,
        "addv_20d_usd": 42_000_000.0,
        "p_unaffected": 15.75,
        "p_reference_close": 15.75,
        "p_live": 18.90,
        "p_session_low": 18.75,
        "bid_ask_spread_pct": 0.0030,
        "depth_within_50bps_usd": 55_000.0,
        "sector_etf_symbol": "XLV",
        "sector_etf_now": 148.0,
        "sector_etf_unaffected": 148.0,
        "y_div_current": 0.0,
    },
    "QGEN": {
        "company_name": "QIAGEN N.V.",
        "domicile": "US",
        "raw_incorporation_country": "NL",
        "domicile_override_reason": "NYSE_PRIMARY_USD_SEC_FILER",
        "exchange": "NYSE",
        "gics_sector": "Health Care",
        "unaffected_mcap_usd": 8_775_000_000.0,
        "addv_20d_usd": 95_000_000.0,
        "p_unaffected": 39.00,
        "p_reference_close": 40.00,
        "p_live": 43.00,
        "p_session_low": 42.80,
        "bid_ask_spread_pct": 0.0020,
        "depth_within_50bps_usd": 110_000.0,
        "sector_etf_symbol": "XLV",
        "sector_etf_now": 148.0,
        "sector_etf_unaffected": 148.0,
        "y_div_current": 0.0,
    },
    "GPN": {
        "company_name": "Global Payments Inc.",
        "domicile": "US",
        "exchange": "NYSE",
        "gics_sector": "Financials",
        "unaffected_mcap_usd": 22_730_000_000.0,
        "addv_20d_usd": 245_000_000.0,
        "p_unaffected": 85.72,
        "p_reference_close": 85.72,
        "p_live": 96.84,
        "p_session_low": 96.50,
        "bid_ask_spread_pct": 0.0020,
        "depth_within_50bps_usd": 200_000.0,
        "sector_etf_symbol": "XLF",
        "sector_etf_now": 48.0,
        "sector_etf_unaffected": 48.0,
        "y_div_current": 0.0102,
    },
}


class FredObservation(BaseModel):
    model_config = ConfigDict(frozen=True)

    obs_date: date
    value: float


class FredSeriesResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    series_id: str
    latest_date: date
    latest_value_pct_points: float
    latest_decimal: float
    lookback_5d_chg_bps: float | None = None
    observations: tuple[FredObservation, ...]
    source_mode: FetchSourceMode


class MacroSnapshotResult(BaseModel):
    model_config = ConfigDict(frozen=True)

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
    source_mode: FetchSourceMode
    fetched_at_utc: str
    snapshot_id: int | None = None

    def to_macro_context_input(self) -> MacroContextInput:
        return MacroContextInput(
            vix=self.vix,
            hy_oas_pct=self.hy_oas_pct,
            hy_oas_5d_chg_bps=self.hy_oas_5d_chg_bps,
            r_f_pct=self.dtb3_pct,
        )

    def to_orm_kwargs(self) -> dict[str, Any]:
        return {
            "vix": self.vix,
            "hy_oas_pct": self.hy_oas_pct,
            "hy_oas_5d_chg_bps": self.hy_oas_5d_chg_bps,
            "dtb3_pct": self.dtb3_pct,
            "dff_pct": self.dff_pct,
            "stress_active": self.stress_active,
            "c_max_usd": self.c_max_usd,
            "delta_d_stress": self.delta_d_stress,
            "source": self.source,
            "fetched_at": self.fetched_at_utc,
        }


class MarketTelemetry(BaseModel):
    model_config = ConfigDict(frozen=True)

    ticker: TickerStr
    company_name: str
    domicile: str
    raw_incorporation_country: str | None = None
    domicile_override_reason: str | None = None
    exchange: str
    entity_structure: str = "CORP"
    gics_sector: str | None = None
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
    depth_source: Literal["ORDER_BOOK", "YFINANCE_TOP_OF_BOOK_ESTIMATE", "CURATED_FALLBACK"]
    sector_etf_symbol: str
    sector_etf_now: float = Field(gt=0.0)
    sector_etf_unaffected: float = Field(gt=0.0)
    y_div_current: float = Field(default=0.0, ge=0.0, lt=1.0)
    source_mode: FetchSourceMode
    fetched_at_utc: str
    raw_metadata: dict[str, Any] = Field(default_factory=dict)

    def to_gate0_market_input(self) -> Gate0MarketInput:
        return Gate0MarketInput(
            domicile=self.domicile,
            exchange=self.exchange,
            entity_structure=self.entity_structure,
            unaffected_mcap_usd=self.unaffected_mcap_usd,
            addv_20d_usd=self.addv_20d_usd,
            p_unaffected=self.p_unaffected,
            p_reference_close=self.p_reference_close,
            p_live=self.p_live,
            p_session_low=self.p_session_low,
            bid_price=self.bid_price,
            ask_price=self.ask_price,
            bid_ask_spread_pct=self.bid_ask_spread_pct,
            depth_within_50bps_usd=self.depth_within_50bps_usd,
            sector_etf_now=self.sector_etf_now,
            sector_etf_unaffected=self.sector_etf_unaffected,
            y_div_current=self.y_div_current,
        )


class FxRateSnapshot(BaseModel):
    model_config = ConfigDict(frozen=True)

    pair: str
    rate: float = Field(gt=0.0)
    as_of_utc: str
    source_mode: FetchSourceMode


class YFinanceProvider(Protocol):
    """Protocol wrapping yfinance.Ticker for live or mocked market telemetry."""

    def get_ticker_info(self, symbol: str) -> dict[str, Any]: ...

    def get_history(
        self,
        symbol: str,
        *,
        period: str = "1mo",
        interval: str = "1d",
        prepost: bool = False,
    ) -> list[dict[str, Any]]: ...


class DefaultYFinanceProvider:
    """Production yfinance provider with graceful import and DataFrame normalization."""

    def get_ticker_info(self, symbol: str) -> dict[str, Any]:
        import yfinance as yf  # local import keeps startup lightweight

        info = yf.Ticker(symbol).info
        return dict(info) if isinstance(info, Mapping) else {}

    def get_history(
        self,
        symbol: str,
        *,
        period: str = "1mo",
        interval: str = "1d",
        prepost: bool = False,
    ) -> list[dict[str, Any]]:
        import yfinance as yf

        df = yf.Ticker(symbol).history(period=period, interval=interval, prepost=prepost)
        if df is None or getattr(df, "empty", True):
            return []
        rows: list[dict[str, Any]] = []
        for idx, row in df.iterrows():
            vol_val = _safe_finite_float(row["Volume"], non_negative=True) if "Volume" in row else None
            rows.append(
                {
                    "date": str(idx.date()) if hasattr(idx, "date") else str(idx)[:10],
                    "open": _safe_finite_float(row["Open"]) if "Open" in row else None,
                    "high": _safe_finite_float(row["High"]) if "High" in row else None,
                    "low": _safe_finite_float(row["Low"]) if "Low" in row else None,
                    "close": _safe_finite_float(row["Close"]) if "Close" in row else None,
                    "volume": vol_val if vol_val is not None else 0.0,
                }
            )
        return rows


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _safe_finite_float(
    val: Any,
    *,
    positive_only: bool = False,
    non_negative: bool = False,
) -> float | None:
    if val is None or isinstance(val, bool) or type(val).__name__ == "bool_":
        return None
    try:
        num = float(val)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(num):
        return None
    if positive_only and num <= 0.0:
        return None
    if non_negative and num < 0.0:
        return None
    return 0.0 if num == 0.0 else num


def _first_finite_float(
    *values: Any,
    positive_only: bool = False,
    non_negative: bool = False,
) -> float | None:
    for val in values:
        num = _safe_finite_float(val, positive_only=positive_only, non_negative=non_negative)
        if num is not None:
            return num
    return None


def _normalize_country_code(raw: Any) -> str:
    if not raw:
        return "US"
    s = str(raw).strip().upper()
    return _COUNTRY_TO_CODE.get(s, s[:8])


def _normalize_exchange(raw: Any) -> str:
    if not raw:
        return "NASDAQ"
    s = str(raw).strip().upper()
    return _EXCHANGE_MAP.get(s, s)


def _normalize_dividend_yield(info: Mapping[str, Any], price: float) -> float:
    safe_price = _safe_finite_float(price, positive_only=True)
    div_rate = _safe_finite_float(info.get("dividendRate"), positive_only=True)
    if div_rate is not None and safe_price is not None:
        val = div_rate / safe_price
        if 0.0 <= val < 1.0:
            return val
    for key in ("trailingAnnualDividendYield", "dividendYield"):
        val = _safe_finite_float(info.get(key), non_negative=True)
        if val is not None:
            if val > 0.25:
                val /= 100.0
            if 0.0 <= val < 1.0:
                return val
    return 0.0


def _parse_fred_csv(series_id: str, csv_text: str) -> list[FredObservation]:
    lower = csv_text.lstrip()[:200].lower()
    if "<html" in lower or "<!doctype" in lower:
        raise ValueError(f"FRED returned HTML instead of CSV for series {series_id}")
    reader = csv.DictReader(io.StringIO(csv_text))
    if not reader.fieldnames:
        raise ValueError(f"Empty CSV header for FRED series {series_id}")
    date_col = reader.fieldnames[0]
    val_col = series_id if series_id in reader.fieldnames else reader.fieldnames[-1]
    observations: list[FredObservation] = []
    for row in reader:
        raw_d = (row.get(date_col) or "").strip()
        raw_v = (row.get(val_col) or "").strip()
        if not raw_d or not raw_v or raw_v == ".":
            continue
        try:
            obs_d = date.fromisoformat(raw_d[:10])
            val = float(raw_v)
        except ValueError:
            continue
        if math.isfinite(val):
            observations.append(FredObservation(obs_date=obs_d, value=val))
    if not observations:
        raise ValueError(f"No valid numeric observations in FRED CSV for {series_id}")
    observations.sort(key=lambda o: o.obs_date)
    return observations


def _resolve_sector_etf(gics_sector: str | None) -> str:
    if not gics_sector:
        return "SPY"
    return GICS_SECTOR_TO_ETF.get(gics_sector.strip().upper(), "SPY")


class MacroMarketCollector:
    """Zero-paid-API collector for FRED macro CSVs and yfinance market/FX telemetry."""

    def __init__(
        self,
        *,
        transport: HttpTransport | None = None,
        yf_provider: YFinanceProvider | None = None,
        db_path: Path | str | None = None,
        rules: RulesConfig | None = None,
        offline_only: bool = False,
    ) -> None:
        self.rules = rules or get_rules()
        self.transport = transport or get_default_transport()
        self.yf_provider = yf_provider or DefaultYFinanceProvider()
        self.db_path = db_path
        self.offline_only = offline_only

    def fetch_fred_series(
        self,
        series_id: str,
        *,
        force_refresh: bool = False,
    ) -> FredSeriesResult:
        sid = series_id.strip().upper()
        if not sid:
            raise ValueError("series_id cannot be empty")

        def _fetch_live() -> dict[str, Any]:
            resp = self.transport.get(
                self.rules.collectors.fred_csv_url,
                params={"id": sid},
                timeout=self.rules.collectors.http_timeout_seconds,
            )
            if resp.status_code != 200:
                raise HttpStatusError(resp.status_code, resp.url or self.rules.collectors.fred_csv_url, headers=resp.headers)
            obs = _parse_fred_csv(sid, resp.text)
            return {
                "series_id": sid,
                "observations": [{"obs_date": o.obs_date.isoformat(), "value": o.value} for o in obs],
            }

        def _validate_fred_payload(d: Any) -> Mapping[str, Any]:
            if not isinstance(d, Mapping):
                raise ValueError(f"FRED cache payload for {sid} is not a mapping")
            raw_obs = d.get("observations")
            if not isinstance(raw_obs, list) or not raw_obs:
                raise ValueError(f"FRED cache payload for {sid} has empty observations")
            return d

        payload, mode, err = fetch_with_cache_and_backoff(
            cache_key=f"macro:fred:{sid}",
            source_name="FRED_CSV",
            fetch_fn=_fetch_live,
            serialize_fn=lambda d: d,
            deserialize_fn=_validate_fred_payload,
            ttl_seconds=self.rules.collectors.cache_ttl_macro_seconds,
            db_path=self.db_path,
            force_refresh=force_refresh,
            offline_only=self.offline_only,
            max_retries=self.rules.collectors.max_retries,
            backoff_base=self.rules.collectors.backoff_base_seconds,
        )
        if not isinstance(payload, Mapping) or mode is None:
            raise CollectorUnavailableError(
                f"FRED series {sid} unavailable" + (f": {err}" if err else "")
            )

        raw_obs = payload.get("observations")
        if not isinstance(raw_obs, list) or not raw_obs:
            raise CollectorUnavailableError(
                f"FRED series {sid} payload has empty or invalid observations"
            )

        obs = tuple(
            FredObservation(obs_date=date.fromisoformat(o["obs_date"]), value=float(o["value"]))
            for o in raw_obs
        )
        latest = obs[-1]
        lookback_td = self.rules.macro_stress.hy_oas_lookback_trading_days
        if len(obs) > lookback_td:
            prior = obs[-(lookback_td + 1)]
            chg_bps = round((latest.value - prior.value) * 100.0, 6)
        else:
            chg_bps = 0.0

        return FredSeriesResult(
            series_id=sid,
            latest_date=latest.obs_date,
            latest_value_pct_points=latest.value,
            latest_decimal=latest.value / 100.0,
            lookback_5d_chg_bps=chg_bps,
            observations=obs,
            source_mode=mode,
        )

    def fetch_vix(self, *, force_refresh: bool = False) -> tuple[float, FetchSourceMode]:
        vix_sym = self.rules.collectors.yfinance_vix_symbol

        def _fetch_live() -> dict[str, Any]:
            info = self.yf_provider.get_ticker_info(vix_sym) or {}
            vix_val = _first_finite_float(
                info.get("regularMarketPrice"),
                info.get("previousClose"),
                info.get("currentPrice"),
                positive_only=True,
            )
            if vix_val is None:
                hist = self.yf_provider.get_history(vix_sym, period="5d", interval="1d", prepost=False)
                for bar in reversed(hist):
                    c = _safe_finite_float(bar.get("close"), positive_only=True)
                    if c is not None:
                        vix_val = c
                        break
            if vix_val is None:
                raise ValueError(f"Invalid ^VIX quote: {vix_val!r}")
            return {"vix": vix_val}

        payload, mode, err = fetch_with_cache_and_backoff(
            cache_key="macro:yf_vix",
            source_name="YFINANCE_VIX",
            fetch_fn=_fetch_live,
            serialize_fn=lambda d: d,
            deserialize_fn=lambda d: d,
            ttl_seconds=self.rules.collectors.cache_ttl_macro_seconds,
            db_path=self.db_path,
            force_refresh=force_refresh,
            offline_only=self.offline_only,
            max_retries=self.rules.collectors.max_retries,
            backoff_base=self.rules.collectors.backoff_base_seconds,
        )
        if isinstance(payload, Mapping) and mode is not None:
            cached_vix = _safe_finite_float(payload.get("vix"), positive_only=True)
            if cached_vix is not None:
                return cached_vix, mode
        raise CollectorUnavailableError(f"VIX telemetry unavailable" + (f": {err}" if err else ""))

    def load_latest_macro_snapshot(self) -> MacroSnapshotResult | None:
        with session_scope(self.db_path) as session:
            row = (
                session.query(MacroSnapshot)
                .order_by(MacroSnapshot.snapshot_id.desc())
                .first()
            )
            if row is None:
                return None
            stress = evaluate_macro_stress(
                vix=row.vix,
                hy_oas_5d_chg_bps=row.hy_oas_5d_chg_bps,
                hy_oas_pct=row.hy_oas_pct,
                dtb3_pct=row.dtb3_pct,
                dff_pct=row.dff_pct,
                rules=self.rules,
            )
            return MacroSnapshotResult(
                vix=row.vix,
                hy_oas_pct=row.hy_oas_pct,
                hy_oas_5d_chg_bps=row.hy_oas_5d_chg_bps,
                dtb3_pct=row.dtb3_pct if row.dtb3_pct is not None else _CURATED_MACRO_DEFAULT["dtb3_pct"],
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

    def fetch_macro_snapshot(
        self,
        *,
        persist: bool = True,
        allow_offline_default: bool = True,
        force_refresh: bool = False,
    ) -> MacroSnapshotResult:
        modes: list[FetchSourceMode] = []
        vix_val: float | None = None
        hy_oas_pct: float | None = None
        hy_oas_5d_chg_bps: float | None = None
        dtb3_pct: float | None = None
        dff_pct: float | None = None

        try:
            oas = self.fetch_fred_series(self.rules.collectors.fred_hy_oas_series, force_refresh=force_refresh)
            hy_oas_pct = oas.latest_decimal
            hy_oas_5d_chg_bps = float(oas.lookback_5d_chg_bps or 0.0)
            modes.append(oas.source_mode)
        except CollectorUnavailableError:
            pass

        try:
            dtb3 = self.fetch_fred_series(self.rules.collectors.fred_dtb3_series, force_refresh=force_refresh)
            dtb3_pct = dtb3.latest_decimal
            modes.append(dtb3.source_mode)
        except CollectorUnavailableError:
            pass

        try:
            dff = self.fetch_fred_series(self.rules.collectors.fred_dff_series, force_refresh=force_refresh)
            dff_pct = dff.latest_decimal
            modes.append(dff.source_mode)
        except CollectorUnavailableError:
            pass

        try:
            vix_val, vix_mode = self.fetch_vix(force_refresh=force_refresh)
            modes.append(vix_mode)
        except CollectorUnavailableError:
            pass

        if vix_val is None or hy_oas_pct is None or dtb3_pct is None:
            latest_db = self.load_latest_macro_snapshot()
            if latest_db is not None:
                vix_val = vix_val if vix_val is not None else latest_db.vix
                hy_oas_pct = hy_oas_pct if hy_oas_pct is not None else latest_db.hy_oas_pct
                hy_oas_5d_chg_bps = (
                    hy_oas_5d_chg_bps
                    if hy_oas_5d_chg_bps is not None
                    else latest_db.hy_oas_5d_chg_bps
                )
                dtb3_pct = dtb3_pct if dtb3_pct is not None else latest_db.dtb3_pct
                dff_pct = dff_pct if dff_pct is not None else latest_db.dff_pct
                modes.append(FetchSourceMode.CACHE_STALE_FALLBACK)
            elif allow_offline_default:
                vix_val = vix_val if vix_val is not None else _CURATED_MACRO_DEFAULT["vix"]
                hy_oas_pct = hy_oas_pct if hy_oas_pct is not None else _CURATED_MACRO_DEFAULT["hy_oas_pct"]
                hy_oas_5d_chg_bps = (
                    hy_oas_5d_chg_bps
                    if hy_oas_5d_chg_bps is not None
                    else _CURATED_MACRO_DEFAULT["hy_oas_5d_chg_bps"]
                )
                dtb3_pct = dtb3_pct if dtb3_pct is not None else _CURATED_MACRO_DEFAULT["dtb3_pct"]
                dff_pct = dff_pct if dff_pct is not None else _CURATED_MACRO_DEFAULT["dff_pct"]
                modes.append(FetchSourceMode.CURATED_OFFLINE)
            else:
                raise CollectorUnavailableError("Macro telemetry (FRED + VIX) unavailable")

        chg_bps = float(hy_oas_5d_chg_bps or 0.0)
        stress = evaluate_macro_stress(
            vix=vix_val,
            hy_oas_5d_chg_bps=chg_bps,
            hy_oas_pct=hy_oas_pct,
            dtb3_pct=dtb3_pct,
            dff_pct=dff_pct,
            rules=self.rules,
        )

        if FetchSourceMode.CURATED_OFFLINE in modes and FetchSourceMode.LIVE not in modes:
            agg_mode = FetchSourceMode.CURATED_OFFLINE
            source_label = "CURATED_OFFLINE"
        elif FetchSourceMode.CACHE_STALE_FALLBACK in modes and FetchSourceMode.LIVE not in modes:
            agg_mode = FetchSourceMode.CACHE_STALE_FALLBACK
            source_label = "CACHE_FALLBACK"
        elif FetchSourceMode.LIVE in modes:
            agg_mode = FetchSourceMode.LIVE
            source_label = "FRED+YFINANCE"
        else:
            agg_mode = FetchSourceMode.CACHE_FRESH
            source_label = "FRED+YFINANCE_CACHE"

        now_iso = _utc_now_iso()
        result = MacroSnapshotResult(
            vix=vix_val,
            hy_oas_pct=hy_oas_pct,
            hy_oas_5d_chg_bps=chg_bps,
            dtb3_pct=dtb3_pct,
            dff_pct=dff_pct,
            stress_active=stress.stress_active,
            c_max_usd=stress.c_max_usd,
            max_concurrent_positions=stress.max_concurrent_positions,
            delta_d_stress=stress.delta_d_stress,
            stress_state=stress,
            source=source_label,
            source_mode=agg_mode,
            fetched_at_utc=now_iso,
            snapshot_id=None,
        )

        if persist:
            with session_scope(self.db_path) as session:
                orm_row = MacroSnapshot(**result.to_orm_kwargs())
                session.add(orm_row)
                session.flush()
                result = result.model_copy(update={"snapshot_id": orm_row.snapshot_id})

        return result

    def fetch_fx_rate(
        self,
        base_ccy: str = "EUR",
        quote_ccy: str = "USD",
        *,
        allow_curated_fallback: bool = True,
        force_refresh: bool = False,
    ) -> FxRateSnapshot:
        pair = f"{base_ccy.strip().upper()}{quote_ccy.strip().upper()}"
        if pair == "USDUSD":
            return FxRateSnapshot(
                pair="USDUSD",
                rate=1.0,
                as_of_utc=_utc_now_iso(),
                source_mode=FetchSourceMode.FIXTURE,
            )

        symbol = f"{pair}=X"

        def _fetch_live() -> dict[str, Any]:
            info = self.yf_provider.get_ticker_info(symbol) or {}
            px = _first_finite_float(
                info.get("regularMarketPrice"),
                info.get("previousClose"),
                info.get("bid"),
                positive_only=True,
            )
            if px is None:
                hist = self.yf_provider.get_history(symbol, period="5d", interval="1d", prepost=False)
                for bar in reversed(hist):
                    c = _safe_finite_float(bar.get("close"), positive_only=True)
                    if c is not None:
                        px = c
                        break
            if px is None:
                raise ValueError(f"Invalid FX rate for {symbol}: {px!r}")
            return {"pair": pair, "rate": px, "as_of_utc": _utc_now_iso()}

        payload, mode, err = fetch_with_cache_and_backoff(
            cache_key=f"macro:fx:{pair}",
            source_name="YFINANCE_FX",
            fetch_fn=_fetch_live,
            serialize_fn=lambda d: d,
            deserialize_fn=lambda d: d,
            ttl_seconds=self.rules.collectors.cache_ttl_macro_seconds,
            db_path=self.db_path,
            force_refresh=force_refresh,
            offline_only=self.offline_only,
            max_retries=self.rules.collectors.max_retries,
            backoff_base=self.rules.collectors.backoff_base_seconds,
        )
        if isinstance(payload, Mapping) and mode is not None:
            cached_rate = _safe_finite_float(payload.get("rate"), positive_only=True)
            if cached_rate is not None:
                return FxRateSnapshot(
                    pair=pair,
                    rate=cached_rate,
                    as_of_utc=str(payload.get("as_of_utc") or _utc_now_iso()),
                    source_mode=mode,
                )
        if allow_curated_fallback and pair in _CURATED_FX_DEFAULTS:
            return FxRateSnapshot(
                pair=pair,
                rate=_CURATED_FX_DEFAULTS[pair],
                as_of_utc=_utc_now_iso(),
                source_mode=FetchSourceMode.CURATED_OFFLINE,
            )
        raise CollectorUnavailableError(f"FX rate {pair} unavailable" + (f": {err}" if err else ""))

    def fetch_market_telemetry(
        self,
        ticker: str,
        *,
        unaffected_date: str | None = None,
        sector_etf: str | None = None,
        gics_sector: str | None = None,
        depth_override_usd: float | None = None,
        allow_curated_fallback: bool = True,
        force_refresh: bool = False,
    ) -> MarketTelemetry:
        norm = validate_ticker_allowed(ticker)
        override_depth: float | None = None
        if depth_override_usd is not None:
            override_depth = _safe_finite_float(depth_override_usd, non_negative=True)
            if override_depth is None:
                raise ValueError(f"Invalid depth_override_usd: {depth_override_usd!r}")

        unaff_norm = unaffected_date.strip() if unaffected_date else ""
        etf_norm = sector_etf.strip().upper() if sector_etf else ""
        sector_norm = gics_sector.strip().upper() if gics_sector else ""
        cache_key = (
            f"macro:yf_market:{norm}"
            f":u={quote(unaff_norm, safe='-_.')}"
            f":etf={quote(etf_norm, safe='-_.')}"
            f":sec={quote(sector_norm, safe='-_.')}"
        )

        def _fetch_live() -> dict[str, Any]:
            info = self.yf_provider.get_ticker_info(norm) or {}
            hist_daily = self.yf_provider.get_history(norm, period="3mo", interval="1d", prepost=False)
            hist_1m = self.yf_provider.get_history(norm, period="5d", interval="1m", prepost=True)

            if not info and not hist_daily:
                raise ValueError(f"Empty yfinance response for {norm}")

            reg_px = _first_finite_float(
                info.get("regularMarketPrice"),
                info.get("currentPrice"),
                info.get("previousClose"),
                positive_only=True,
            )
            if reg_px is None and hist_daily:
                for bar in reversed(hist_daily):
                    c = _safe_finite_float(bar.get("close"), positive_only=True)
                    if c is not None:
                        reg_px = c
                        break
            post_px = _safe_finite_float(info.get("postMarketPrice"), positive_only=True)
            pre_px = _safe_finite_float(info.get("preMarketPrice"), positive_only=True)
            live_px = post_px if post_px is not None else (pre_px if pre_px is not None else reg_px)
            if hist_1m and post_px is None and pre_px is None:
                for bar in reversed(hist_1m):
                    last_1m = _safe_finite_float(bar.get("close"), positive_only=True)
                    if last_1m is not None:
                        live_px = last_1m
                        break
            if live_px is None:
                raise ValueError(f"Missing valid live price for {norm}")
            p_live = live_px

            p_reference_close = _first_finite_float(
                info.get("regularMarketPreviousClose"),
                info.get("previousClose"),
                reg_px,
                p_live,
                positive_only=True,
            )
            assert p_reference_close is not None

            p_unaffected = p_reference_close
            if unaff_norm and hist_daily:
                matched_closes = [
                    c
                    for r in hist_daily
                    if str(r.get("date", "")) <= unaff_norm
                    and (c := _safe_finite_float(r.get("close"), positive_only=True)) is not None
                ]
                if matched_closes:
                    p_unaffected = matched_closes[-1]
            elif hist_daily and len(hist_daily) >= 2:
                # Default unaffected reference is prior daily close before latest bar
                prior_close = _safe_finite_float(hist_daily[-2].get("close"), positive_only=True)
                if prior_close is not None:
                    p_unaffected = prior_close

            p_session_low: float | None = None
            if hist_1m:
                lows = [
                    low_val
                    for r in hist_1m[-90:]
                    if (low_val := _safe_finite_float(r.get("low"), positive_only=True)) is not None
                ]
                if lows:
                    p_session_low = min(lows)
            if p_session_low is None:
                day_low = _first_finite_float(
                    info.get("dayLow"),
                    info.get("regularMarketDayLow"),
                    positive_only=True,
                )
                p_session_low = day_low if day_low is not None else p_live

            # 20-day ADDV
            addv_days = self.rules.collectors.yfinance_addv_days
            bar_dollar_vols: list[float] = []
            for r in hist_daily[-addv_days:]:
                bar_close = _safe_finite_float(r.get("close"), positive_only=True)
                bar_vol = _safe_finite_float(r.get("volume"), non_negative=True)
                if bar_close is not None and bar_vol is not None:
                    dv = bar_close * bar_vol
                    if math.isfinite(dv):
                        bar_dollar_vols.append(dv)
            if bar_dollar_vols:
                addv_20d = sum(bar_dollar_vols) / len(bar_dollar_vols)
            else:
                avg_vol = _first_finite_float(
                    info.get("averageVolume"),
                    info.get("averageDailyVolume10Day"),
                    non_negative=True,
                )
                addv_20d = (avg_vol or 0.0) * p_unaffected
            if not math.isfinite(addv_20d) or addv_20d < 0.0:
                addv_20d = 0.0

            # Unaffected market cap
            shares_out = _first_finite_float(
                info.get("sharesOutstanding"),
                info.get("impliedSharesOutstanding"),
                positive_only=True,
            )
            raw_mcap = _safe_finite_float(info.get("marketCap"), positive_only=True)
            if shares_out is not None:
                unaffected_mcap = shares_out * p_unaffected
            elif raw_mcap is not None and p_live > 0.0:
                unaffected_mcap = raw_mcap * (p_unaffected / p_live)
            else:
                unaffected_mcap = 0.0
            if not math.isfinite(unaffected_mcap) or unaffected_mcap < 0.0:
                unaffected_mcap = 0.0

            bid_px = _safe_finite_float(info.get("bid"), positive_only=True)
            ask_px = _safe_finite_float(info.get("ask"), positive_only=True)
            if bid_px is not None and ask_px is not None and ask_px >= bid_px:
                mid_px = 0.5 * (bid_px + ask_px)
                spread_pct: float | None = (
                    (ask_px - bid_px) / mid_px if mid_px > 0.0 and math.isfinite(mid_px) else None
                )
            else:
                spread_pct = None

            bid_sz = _safe_finite_float(info.get("bidSize"), positive_only=True) or 0.0
            ask_sz = _safe_finite_float(info.get("askSize"), positive_only=True) or 0.0
            depth_source: Literal["ORDER_BOOK", "YFINANCE_TOP_OF_BOOK_ESTIMATE", "CURATED_FALLBACK"] = (
                "YFINANCE_TOP_OF_BOOK_ESTIMATE"
            )
            if bid_sz > 0.0 or ask_sz > 0.0:
                # yfinance bidSize/askSize are typically round lots (x100) or shares; guard conservatively
                top_shares = min(bid_sz, ask_sz) if (bid_sz > 0.0 and ask_sz > 0.0) else max(bid_sz, ask_sz)
                est_depth = top_shares * p_live
                depth_usd = est_depth if math.isfinite(est_depth) and est_depth >= 0.0 else max(0.0005 * addv_20d, 0.0)
            else:
                depth_usd = max(0.0005 * addv_20d, 0.0)

            resolved_sector = gics_sector or info.get("sector")
            etf_sym = (sector_etf or _resolve_sector_etf(resolved_sector)).strip().upper()
            etf_now = 1.0
            etf_unaff = 1.0
            try:
                etf_hist = self.yf_provider.get_history(etf_sym, period="3mo", interval="1d", prepost=False)
                etf_closes: list[tuple[str, float]] = []
                for r in etf_hist:
                    c = _safe_finite_float(r.get("close"), positive_only=True)
                    if c is not None:
                        etf_closes.append((str(r.get("date", "")), c))
                if etf_closes:
                    etf_now = etf_closes[-1][1]
                    if unaff_norm:
                        etf_match = [c for d, c in etf_closes if d <= unaff_norm]
                        etf_unaff = etf_match[-1] if etf_match else etf_now
                    elif len(etf_closes) >= 2:
                        etf_unaff = etf_closes[-2][1]
                    else:
                        etf_unaff = etf_now
            except Exception:
                etf_now = 1.0
                etf_unaff = 1.0

            raw_country = info.get("country")
            raw_domicile = _normalize_country_code(raw_country)
            norm_exch = _normalize_exchange(info.get("exchange"))
            quote_type = str(info.get("quoteType") or "EQUITY").strip().upper()
            entity_struct = "CORP" if quote_type == "EQUITY" else quote_type

            domicile = raw_domicile
            override_reason: str | None = None
            if (
                norm in US_PRIMARY_NYSE_NASDAQ_SEC_FILER_ALLOWLIST
                and norm_exch in set(self.rules.gate0.allowed_exchanges)
                and entity_struct == "CORP"
            ):
                domicile = "US"
                override_reason = "NYSE_PRIMARY_USD_SEC_FILER"

            return {
                "ticker": norm,
                "company_name": str(info.get("shortName") or info.get("longName") or f"{norm} Corp."),
                "domicile": domicile,
                "raw_incorporation_country": raw_domicile,
                "domicile_override_reason": override_reason,
                "exchange": norm_exch,
                "entity_structure": entity_struct,
                "gics_sector": resolved_sector,
                "unaffected_mcap_usd": unaffected_mcap,
                "addv_20d_usd": addv_20d,
                "p_unaffected": p_unaffected,
                "p_reference_close": p_reference_close,
                "p_live": p_live,
                "p_session_low": p_session_low,
                "bid_price": bid_px,
                "ask_price": ask_px,
                "bid_ask_spread_pct": spread_pct,
                "depth_within_50bps_usd": depth_usd,
                "depth_source": depth_source,
                "sector_etf_symbol": etf_sym,
                "sector_etf_now": etf_now,
                "sector_etf_unaffected": etf_unaff,
                "y_div_current": _normalize_dividend_yield(info, p_unaffected),
                "fetched_at_utc": _utc_now_iso(),
                "raw_metadata": {"quoteType": quote_type, "raw_exchange": info.get("exchange")},
            }

        payload, mode, err = fetch_with_cache_and_backoff(
            cache_key=cache_key,
            source_name="YFINANCE_MARKET",
            fetch_fn=_fetch_live,
            serialize_fn=lambda d: d,
            deserialize_fn=lambda d: d,
            ttl_seconds=self.rules.collectors.cache_ttl_8k_seconds,
            db_path=self.db_path,
            force_refresh=force_refresh,
            offline_only=self.offline_only,
            max_retries=self.rules.collectors.max_retries,
            backoff_base=self.rules.collectors.backoff_base_seconds,
        )
        if isinstance(payload, Mapping) and mode is not None:
            out_payload = dict(payload)
            if override_depth is not None:
                out_payload["depth_within_50bps_usd"] = override_depth
                out_payload["depth_source"] = "ORDER_BOOK"
            return MarketTelemetry(**out_payload, source_mode=mode)

        if allow_curated_fallback and norm in CURATED_MARKET_TELEMETRY:
            cur = dict(CURATED_MARKET_TELEMETRY[norm])
            return MarketTelemetry(
                ticker=norm,
                company_name=cur["company_name"],
                domicile=cur["domicile"],
                raw_incorporation_country=cur.get("raw_incorporation_country", cur["domicile"]),
                domicile_override_reason=cur.get("domicile_override_reason"),
                exchange=cur["exchange"],
                entity_structure=cur.get("entity_structure", "CORP"),
                gics_sector=gics_sector or cur.get("gics_sector"),
                unaffected_mcap_usd=cur["unaffected_mcap_usd"],
                addv_20d_usd=cur["addv_20d_usd"],
                p_unaffected=cur["p_unaffected"],
                p_reference_close=cur.get("p_reference_close"),
                p_live=cur["p_live"],
                p_session_low=cur.get("p_session_low"),
                bid_price=cur.get("bid_price"),
                ask_price=cur.get("ask_price"),
                bid_ask_spread_pct=cur.get("bid_ask_spread_pct"),
                depth_within_50bps_usd=(
                    override_depth
                    if override_depth is not None
                    else cur["depth_within_50bps_usd"]
                ),
                depth_source="ORDER_BOOK" if override_depth is not None else "CURATED_FALLBACK",
                sector_etf_symbol=sector_etf or cur.get("sector_etf_symbol", "SPY"),
                sector_etf_now=cur.get("sector_etf_now", 1.0),
                sector_etf_unaffected=cur.get("sector_etf_unaffected", 1.0),
                y_div_current=cur.get("y_div_current", 0.0),
                source_mode=FetchSourceMode.CURATED_OFFLINE,
                fetched_at_utc=_utc_now_iso(),
                raw_metadata={"source": "CURATED_MARKET_TELEMETRY"},
            )

        raise CollectorUnavailableError(
            f"Market telemetry unavailable for {norm}" + (f": {err}" if err else "")
        )


def fetch_macro_snapshot(
    *,
    collector: MacroMarketCollector | None = None,
    persist: bool = True,
    allow_offline_default: bool = True,
    force_refresh: bool = False,
) -> MacroSnapshotResult:
    """Fetch FRED + VIX macro snapshot and evaluate stress circuit breaker."""
    return (collector or MacroMarketCollector()).fetch_macro_snapshot(
        persist=persist,
        allow_offline_default=allow_offline_default,
        force_refresh=force_refresh,
    )


def fetch_market_telemetry(
    ticker: str,
    *,
    collector: MacroMarketCollector | None = None,
    unaffected_date: str | None = None,
    sector_etf: str | None = None,
    gics_sector: str | None = None,
    depth_override_usd: float | None = None,
    allow_curated_fallback: bool = True,
    force_refresh: bool = False,
) -> MarketTelemetry:
    """Fetch 20d ADDV, unaffected MCap, Sector ETF ratio, spread/depth, and QGEN-aware domicile."""
    return (collector or MacroMarketCollector()).fetch_market_telemetry(
        ticker,
        unaffected_date=unaffected_date,
        sector_etf=sector_etf,
        gics_sector=gics_sector,
        depth_override_usd=depth_override_usd,
        allow_curated_fallback=allow_curated_fallback,
        force_refresh=force_refresh,
    )


def fetch_fx_rate(
    base_ccy: str = "EUR",
    quote_ccy: str = "USD",
    *,
    collector: MacroMarketCollector | None = None,
    allow_curated_fallback: bool = True,
    force_refresh: bool = False,
) -> FxRateSnapshot:
    """Fetch spot FX rate (e.g., EURUSD=X) with cache and offline fallback."""
    return (collector or MacroMarketCollector()).fetch_fx_rate(
        base_ccy=base_ccy,
        quote_ccy=quote_ccy,
        allow_curated_fallback=allow_curated_fallback,
        force_refresh=force_refresh,
    )


__all__ = [
    "CURATED_MARKET_TELEMETRY",
    "DefaultYFinanceProvider",
    "FredObservation",
    "FredSeriesResult",
    "FxRateSnapshot",
    "GICS_SECTOR_TO_ETF",
    "MacroMarketCollector",
    "MacroSnapshotResult",
    "MarketTelemetry",
    "US_PRIMARY_NYSE_NASDAQ_SEC_FILER_ALLOWLIST",
    "YFinanceProvider",
    "fetch_fx_rate",
    "fetch_macro_snapshot",
    "fetch_market_telemetry",
]
