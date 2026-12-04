"""Deterministic offline tests for SEC EDGAR float strip, Dual EV/EqV, FX, rate limiting, cache fallback, & GOOG/GOOGL blocks (M3)."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from arb_cannon.collectors import (
    FetchSourceMode,
    HttpResponse,
    SlidingWindowRateLimiter,
)
from arb_cannon.collectors.macro_market import MacroMarketCollector
from arb_cannon.collectors.sec_forensics import SecEdgarClient, reconcile_forensics_with_valuation
from arb_cannon.collectors.wire_ingest import WireIngestCollector, parse_scoop
from arb_cannon.config import ComplianceBlockError, RulesConfig, clear_config_caches, load_rules
from arb_cannon.db import MacroSnapshot, dispose_engines, init_db, session_scope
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
    evaluate_deal,
    evaluate_gate5a_forensics,
)


@pytest.fixture(autouse=True)
def _isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    clear_config_caches()
    db_file = tmp_path / "m3_collectors.db"
    monkeypatch.setenv("ARB_CANNON_DB_PATH", str(db_file))
    dispose_engines()
    init_db(db_file)
    yield
    dispose_engines()


class StubTransport:
    """Deterministic HTTP transport stub recording calls and serving scripted responses."""

    def __init__(self, routes: Mapping[str, Any] | None = None) -> None:
        self.routes = dict(routes or {})
        self.calls: list[dict[str, Any]] = []

    def get(
        self,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        params: Mapping[str, Any] | None = None,
        timeout: float = 15.0,
    ) -> HttpResponse:
        self.calls.append(
            {
                "url": url,
                "headers": dict(headers or {}),
                "params": dict(params or {}),
                "timeout": timeout,
            }
        )
        for key, target in self.routes.items():
            if key in url or (params and any(key in str(v) for v in params.values())):
                if isinstance(target, Exception):
                    raise target
                if callable(target):
                    return target(url, headers, params)
                return target
        return HttpResponse(status_code=404, text="Not Found", url=url)


class StubYFinanceProvider:
    """Deterministic yfinance provider stub."""

    def __init__(
        self,
        infos: Mapping[str, dict[str, Any]] | None = None,
        histories: Mapping[str, list[dict[str, Any]]] | None = None,
        fail_symbols: set[str] | None = None,
    ) -> None:
        self.infos = dict(infos or {})
        self.histories = dict(histories or {})
        self.fail_symbols = set(fail_symbols or set())
        self.calls: list[str] = []

    def get_ticker_info(self, symbol: str) -> dict[str, Any]:
        self.calls.append(f"info:{symbol}")
        if symbol in self.fail_symbols:
            raise ConnectionError(f"Simulated yfinance outage for {symbol}")
        return dict(self.infos.get(symbol, {}))

    def get_history(
        self,
        symbol: str,
        *,
        period: str = "1mo",
        interval: str = "1d",
        prepost: bool = False,
    ) -> list[dict[str, Any]]:
        self.calls.append(f"hist:{symbol}:{period}:{interval}:{prepost}")
        if symbol in self.fail_symbols:
            raise ConnectionError(f"Simulated yfinance history outage for {symbol}")
        return list(self.histories.get(f"{symbol}:{interval}", self.histories.get(symbol, [])))


def _us_gaap_fact(form: str, end: str, val: float) -> dict[str, Any]:
    return {"units": {"USD": [{"form": form, "end": end, "filed": end, "val": val}]}}


def _shares_fact(form: str, end: str, val: float) -> dict[str, Any]:
    return {"units": {"shares": [{"form": form, "end": end, "filed": end, "val": val}]}}


def test_sec_xbrl_gpn_settlement_float_strip_and_nd_strict() -> None:
    companyfacts_gpn = {
        "cik": 1123360,
        "entityName": "Global Payments Inc.",
        "facts": {
            "dei": {
                "EntityCommonStockSharesOutstanding": _shares_fact("10-Q", "2026-09-30", 263_000_000.0),
            },
            "us-gaap": {
                "ShareBasedCompensationArrangementByShareBasedPaymentAwardEquityInstrumentsOtherThanOptionsNonvestedNumber": _shares_fact(
                    "10-Q", "2026-09-30", 2_163_000.0
                ),
                "LongTermDebtNoncurrent": _us_gaap_fact("10-Q", "2026-09-30", 14_200_000_000.0),
                "LongTermDebtCurrent": _us_gaap_fact("10-Q", "2026-09-30", 800_000_000.0),
                "RedeemableNoncontrollingInterestEquityCarryingAmount": _us_gaap_fact(
                    "10-Q", "2026-09-30", 200_000_000.0
                ),
                "LossContingencyAccrualAtCarryingValue": _us_gaap_fact(
                    "10-Q", "2026-09-30", 100_000_000.0
                ),
                "CashAndCashEquivalentsAtCarryingValue": _us_gaap_fact(
                    "10-Q", "2026-09-30", 7_580_900_000.0
                ),
                "RestrictedCashAndCashEquivalentsAtCarryingValue": _us_gaap_fact(
                    "10-Q", "2026-09-30", 300_000_000.0
                ),
                "SettlementAssetsCurrent": _us_gaap_fact("10-Q", "2026-09-30", 4_280_900_000.0),
                "CustomerCustodialFunds": _us_gaap_fact("10-Q", "2026-09-30", 500_000_000.0),
            },
        },
    }
    transport = StubTransport(
        {
            "CIK0001123360.json": HttpResponse(
                status_code=200,
                text=json.dumps(companyfacts_gpn),
                url="https://data.sec.gov/api/xbrl/companyfacts/CIK0001123360.json",
            )
        }
    )
    client = SecEdgarClient(transport=transport)
    snap = client.fetch_sec_forensics("GPN")
    assert snap.source_mode == FetchSourceMode.LIVE
    assert snap.c_settlement_float == pytest.approx(4_280_900_000.0, abs=1e-6)
    assert snap.c_restricted == pytest.approx(300_000_000.0, abs=1e-6)
    assert snap.c_custodial_funds == pytest.approx(500_000_000.0, abs=1e-6)
    assert snap.c_unrestricted_corp == pytest.approx(2_500_000_000.0, abs=1e-6)

    gpn_market = Gate0MarketInput(
        domicile="US",
        exchange="NYSE",
        unaffected_mcap_usd=22_730_000_000.0,
        addv_20d_usd=245_000_000.0,
        p_unaffected=85.72,
        p_live=96.84,
        bid_ask_spread_pct=0.0020,
        depth_within_50bps_usd=200_000.0,
    )
    gpn_val = DealValuationInput(quote_basis=QuoteBasis.EV_USD, headline_amount_usd=47_500_000_000.0)
    g5a, _ = reconcile_forensics_with_valuation(snap, gpn_val, gpn_market)
    assert g5a.total_stripped_cash == pytest.approx(5_080_900_000.0, abs=1e-6)
    assert g5a.nd_strict == pytest.approx(12_779_000_000.0, abs=1e-6)

    req = DealEvaluationRequest(
        deal_id="test_gpn_float",
        ticker="GPN",
        scoop_timestamp_utc=datetime(2026, 10, 30, 15, 0, tzinfo=timezone.utc),
        eval_timestamp_utc=datetime(2026, 10, 30, 15, 10, tzinfo=timezone.utc),
        market=gpn_market,
        wire=Gate1WireInput(
            source_outlet="FT",
            headline="PE group in advanced talks on $47.5B EV complex LBO with uncommitted debt",
        ),
        track_input=Gate2TrackInput(buyer_type="CONSORTIUM", single_buyer=False),
        solvency=Gate3SolvencyInput(
            buyer_unrestricted_cash_usd=15_000_000_000.0,
            buyer_revolver_avail_usd=10_000_000_000.0,
            buyer_debt_capacity_at_275x_usd=40_000_000_000.0,
            buyer_pf_net_debt_to_ebitda=4.50,
        ),
        antitrust=Gate4AntitrustInput(duration_tier=DurationTier.B),
        valuation=gpn_val,
        forensics=snap.to_sec_forensics_input(),
        macro=MacroContextInput(vix=18.5, hy_oas_pct=0.032, hy_oas_5d_chg_bps=5.0, r_f_pct=0.045),
    )
    eval_res = evaluate_deal(req)
    assert eval_res.gate_status == GateStatus.REJECTED
    assert eval_res.rejection_code == "G2A_UNCOMMITTED_LBO_DEBT"
    assert eval_res.forensics_result is not None
    assert eval_res.forensics_result.c_settlement_float == pytest.approx(4_280_900_000.0, abs=1e-6)


def test_diluted_shares_tsm_and_1_5pct_convertible_makewhole_guard() -> None:
    companyfacts_bwin = {
        "cik": 1781755,
        "entityName": "Baldwin Insurance Group",
        "facts": {
            "dei": {
                "EntityCommonStockSharesOutstanding": _shares_fact("10-Q", "2026-09-30", 108_000_000.0),
            },
            "us-gaap": {
                "ShareBasedCompensationArrangementByShareBasedPaymentAwardEquityInstrumentsOtherThanOptionsNonvestedNumber": _shares_fact(
                    "10-Q", "2026-09-30", 2_500_000.0
                ),
                "ShareBasedCompensationArrangementByShareBasedPaymentAwardOptionsOutstandingNumber": _shares_fact(
                    "10-Q", "2026-09-30", 4_000_000.0
                ),
                "ShareBasedCompensationArrangementByShareBasedPaymentAwardOptionsOutstandingWeightedAverageExercisePrice": {
                    "units": {
                        "USD/shares": [
                            {"form": "10-Q", "end": "2026-09-30", "filed": "2026-09-30", "val": 30.0}
                        ]
                    }
                },
                "ConvertibleDebtSharesIssuable": _shares_fact("10-Q", "2026-09-30", 3_000_000.0),
                "ConvertibleDebtNoncurrent": _us_gaap_fact("10-Q", "2026-09-30", 300_000_000.0),
                "LongTermDebtNoncurrent": _us_gaap_fact("10-Q", "2026-09-30", 1_550_000_000.0),
                "CashAndCashEquivalentsAtCarryingValue": _us_gaap_fact("10-Q", "2026-09-30", 140_000_000.0),
            },
        },
    }
    transport = StubTransport(
        {
            "CIK0001781755.json": HttpResponse(
                status_code=200,
                text=json.dumps(companyfacts_bwin),
                url="https://data.sec.gov/api/xbrl/companyfacts/CIK0001781755.json",
            )
        }
    )
    snap = SecEdgarClient(transport=transport).fetch_sec_forensics("BWIN")
    assert snap.option_tranches == (OptionTranche(shares=4_000_000.0, strike_price=30.0),)
    assert snap.convertible_debt_usd == pytest.approx(300_000_000.0, abs=1e-6)

    mkt = Gate0MarketInput(
        unaffected_mcap_usd=4_140_000_000.0,
        addv_20d_usd=52_000_000.0,
        p_unaffected=36.0,
        p_live=41.5,
        bid_ask_spread_pct=0.0022,
        depth_within_50bps_usd=95_000.0,
    )
    val = DealValuationInput(quote_basis=QuoteBasis.PER_SHARE, p_raw_per_share=48.0)

    # 300M / 4,140M = 7.25% > 5% -> 1.5% Make-Whole Guard applies
    res_guard, _ = reconcile_forensics_with_valuation(snap, val, mkt)
    # TSM = 4M * (48 - 30) / 48 = 1.5M; pre_buf = 108 + 2.5 + 1.5 + 3 = 115M
    assert res_guard.n_options_tsm == pytest.approx(1_500_000.0, abs=1e-6)
    assert res_guard.makewhole_guard_applied is True
    assert res_guard.n_makewhole_buf == pytest.approx(0.015 * 115_000_000.0, abs=1e-6)
    assert res_guard.n_dil == pytest.approx(116_725_000.0, abs=1e-6)

    # <= 5.0% threshold disables guard
    low_conv = snap.to_sec_forensics_input().model_copy(
        update={"convertible_debt_usd": 0.05 * mkt.unaffected_mcap_usd}
    )
    res_no_guard, _ = evaluate_gate5a_forensics(low_conv, val, mkt, Gate2TrackInput())
    assert res_no_guard.makewhole_guard_applied is False
    assert res_no_guard.n_makewhole_buf == pytest.approx(0.0, abs=1e-6)

    # Parsed grid overrides fallback guard
    parsed_conv = snap.to_sec_forensics_input().model_copy(
        update={"fundamental_change_grid_parsed": True, "n_makewhole_buf_parsed": 900_000.0}
    )
    res_parsed, _ = evaluate_gate5a_forensics(parsed_conv, val, mkt, Gate2TrackInput())
    assert res_parsed.makewhole_guard_applied is False
    assert res_parsed.n_makewhole_buf == pytest.approx(900_000.0, abs=1e-6)


def test_dual_ev_eqv_matrix_bmbl_ash_and_ambiguous_usd() -> None:
    # 1. BMBL EQV_USD Up-C misread -> ACCOUNTING_MISREAD_OPPORTUNITY + TRACK_2C + Dec 6 exemption
    bmbl_mkt = Gate0MarketInput(
        unaffected_mcap_usd=1_020_408_000.0,
        addv_20d_usd=32_000_000.0,
        p_unaffected=6.00,
        p_reference_close=6.50,
        p_live=7.10,
        bid_ask_spread_pct=0.0030,
        depth_within_50bps_usd=65_000.0,
    )
    bmbl_sec = SecForensicsInput(
        ticker="BMBL",
        n_basic=170_068_000.0,
        d_par=445_917_000.0,
        c_unrestricted_corp=190_258_000.0,
    )
    bmbl_val = DealValuationInput(quote_basis=QuoteBasis.EQV_USD, headline_amount_usd=1_500_000_000.0)
    bmbl_g5a, _ = evaluate_gate5a_forensics(bmbl_sec, bmbl_val, bmbl_mkt, Gate2TrackInput())
    assert bmbl_g5a.p_if_eqv == pytest.approx(1_500_000_000.0 / 170_068_000.0, abs=1e-6)
    assert bmbl_g5a.p_if_ev == pytest.approx((1_500_000_000.0 - 255_659_000.0) / 170_068_000.0, abs=1e-6)
    assert bmbl_g5a.misread_flag == MisreadFlag.ACCOUNTING_MISREAD_OPPORTUNITY
    assert bmbl_g5a.effective_misread_type == MisreadType.EV_VS_EQV

    bmbl_req = DealEvaluationRequest(
        deal_id="bmbl_dec7_test",
        ticker="BMBL",
        scoop_timestamp_utc=datetime(2026, 12, 7, 2, 10, tzinfo=timezone.utc),
        eval_timestamp_utc=datetime(2026, 12, 7, 2, 15, tzinfo=timezone.utc),  # Post-Dec 6 21:15 EST
        market=bmbl_mkt,
        wire=Gate1WireInput(source_outlet="REUTERS", headline="Blackstone in talks for BMBL $1.50B EqV"),
        track_input=Gate2TrackInput(active_human_monitoring=True, misread_type=MisreadType.NONE),
        solvency=Gate3SolvencyInput(buyer_unrestricted_cash_usd=3_000_000_000.0),
        antitrust=Gate4AntitrustInput(duration_tier=DurationTier.B),
        valuation=bmbl_val,
        forensics=bmbl_sec,
        macro=MacroContextInput(vix=18.5, hy_oas_pct=0.032, hy_oas_5d_chg_bps=5.0, r_f_pct=0.045),
    )
    bmbl_eval = evaluate_deal(bmbl_req)
    assert bmbl_eval.track == DealTrack.TRACK_2C
    assert bmbl_eval.gate_status == GateStatus.PASS
    assert bmbl_eval.dec6_guard.warning_triggered is False

    # 2. ASH AMBIGUOUS_USD where P_if_EV < M0/N_dil invalidates EV and selects EQV
    ash_g5a, _ = evaluate_gate5a_forensics(
        SecForensicsInput(ticker="ASH", n_basic=50_000_000.0, d_par=1_650_000_000.0, c_unrestricted_corp=150_000_000.0),
        DealValuationInput(quote_basis=QuoteBasis.AMBIGUOUS_USD, headline_amount_usd=4_000_000_000.0),
        Gate0MarketInput(
            unaffected_mcap_usd=3_000_000_000.0,
            addv_20d_usd=40_000_000.0,
            p_unaffected=60.0,
            p_live=70.0,
            bid_ask_spread_pct=0.0020,
            depth_within_50bps_usd=60_000.0,
        ),
        Gate2TrackInput(),
    )
    assert ash_g5a.p_if_ev == pytest.approx(50.0, abs=1e-6)
    assert ash_g5a.p_if_eqv == pytest.approx(80.0, abs=1e-6)
    assert ash_g5a.selected_anchor_basis == "EQV"
    assert ash_g5a.misread_flag == MisreadFlag.ACCOUNTING_MISREAD_OPPORTUNITY

    # 3. AMBIGUOUS_USD where BOTH P_if_EV and P_if_EqV > M0/N_dil -> conservative lower EV selected
    both_valid, _ = evaluate_gate5a_forensics(
        SecForensicsInput(ticker="ASH", n_basic=50_000_000.0, d_par=500_000_000.0),
        DealValuationInput(quote_basis=QuoteBasis.AMBIGUOUS_USD, headline_amount_usd=4_000_000_000.0),
        Gate0MarketInput(
            unaffected_mcap_usd=3_000_000_000.0,
            addv_20d_usd=40_000_000.0,
            p_unaffected=60.0,
            p_live=65.0,
            bid_ask_spread_pct=0.0020,
            depth_within_50bps_usd=60_000.0,
        ),
        Gate2TrackInput(),
    )
    assert both_valid.p_if_ev == pytest.approx(70.0, abs=1e-6)
    assert both_valid.selected_anchor_basis == "EV"
    assert both_valid.selected_valuation_type == "TYPE_III"

    # 4. AMBIGUOUS_USD where BOTH < M0/N_dil -> TAKE_UNDER
    both_low, step_low = evaluate_gate5a_forensics(
        SecForensicsInput(ticker="ASH", n_basic=50_000_000.0, d_par=500_000_000.0),
        DealValuationInput(quote_basis=QuoteBasis.AMBIGUOUS_USD, headline_amount_usd=2_500_000_000.0),
        Gate0MarketInput(
            unaffected_mcap_usd=3_000_000_000.0,
            addv_20d_usd=40_000_000.0,
            p_unaffected=60.0,
            p_live=55.0,
            bid_ask_spread_pct=0.0020,
            depth_within_50bps_usd=60_000.0,
        ),
        Gate2TrackInput(),
    )
    assert both_low.misread_flag == MisreadFlag.TAKE_UNDER
    assert step_low.passed is False
    assert step_low.code == "G5A_TAKE_UNDER"


def test_qgen_eur_usd_fx_conversion_and_nyse_primary_domicile_normalization() -> None:
    yf_stub = StubYFinanceProvider(
        infos={
            "EURUSD=X": {"regularMarketPrice": 1.085},
            "QGEN": {
                "shortName": "QIAGEN N.V.",
                "country": "Netherlands",
                "exchange": "NYQ",
                "quoteType": "EQUITY",
                "sharesOutstanding": 225_000_000,
                "regularMarketPrice": 40.00,
                "postMarketPrice": 43.00,
                "regularMarketPreviousClose": 40.00,
                "bid": 42.96,
                "ask": 43.04,
                "bidSize": 3000,
                "askSize": 3000,
                "sector": "Health Care",
            },
            "ASML": {
                "shortName": "ASML Holding",
                "country": "Netherlands",
                "exchange": "NMS",
                "quoteType": "EQUITY",
                "sharesOutstanding": 400_000_000,
                "regularMarketPrice": 800.00,
                "bid": 799.5,
                "ask": 800.5,
                "sector": "Information Technology",
            },
        },
        histories={
            "QGEN:1d": [
                {"date": "2026-10-19", "close": 39.00, "volume": 2_400_000.0},
                {"date": "2026-10-20", "close": 40.00, "volume": 2_500_000.0},
            ],
            "XLV:1d": [
                {"date": "2026-10-19", "close": 148.0, "volume": 5_000_000.0},
                {"date": "2026-10-20", "close": 148.0, "volume": 5_000_000.0},
            ],
            "ASML:1d": [
                {"date": "2026-10-19", "close": 790.0, "volume": 1_000_000.0},
                {"date": "2026-10-20", "close": 800.0, "volume": 1_000_000.0},
            ],
            "XLK:1d": [
                {"date": "2026-10-19", "close": 230.0, "volume": 5_000_000.0},
                {"date": "2026-10-20", "close": 230.0, "volume": 5_000_000.0},
            ],
        },
    )
    macro_col = MacroMarketCollector(yf_provider=yf_stub)
    qgen_mkt = macro_col.fetch_market_telemetry("QGEN")
    assert qgen_mkt.domicile == "US"
    assert qgen_mkt.raw_incorporation_country == "NL"
    assert qgen_mkt.domicile_override_reason == "NYSE_PRIMARY_USD_SEC_FILER"
    assert qgen_mkt.exchange == "NYSE"

    # Non-allowlisted foreign issuer retains foreign domicile so Gate 0 rejects it
    asml_mkt = macro_col.fetch_market_telemetry("ASML")
    assert asml_mkt.domicile == "NL"
    assert asml_mkt.domicile_override_reason is None

    # Parse EUR scoop using live FX stub
    wire_col = WireIngestCollector(fx_collector=macro_col)
    scoop = wire_col.parse_scoop(
        {
            "source_outlet": "BLOOMBERG",
            "headline": "EQT binding offer EUR 46.50/sh for $QGEN",
            "active_human_monitoring": True,
        }
    )
    assert scoop.ticker == "QGEN"
    assert scoop.original_currency == "EUR"
    assert scoop.fx_rate_used == pytest.approx(1.085, abs=1e-9)
    assert scoop.p_raw_per_share == pytest.approx(46.50 * 1.085, abs=1e-6)
    assert scoop.suggested_misread_type == MisreadType.FX_LAG

    # Non-positive FX rate is rejected cleanly
    with pytest.raises(ValidationError):
        parse_scoop(
            {
                "source_outlet": "BLOOMBERG",
                "headline": "EQT offer EUR 46.50/sh for $QGEN",
                "eur_usd_fx_rate": 0.0,
            }
        )

    # Evaluate QGEN through engine in OVERNIGHT_SIP_2C
    val = scoop.to_valuation_input()
    assert val is not None
    req = DealEvaluationRequest(
        deal_id="qgen_fx_lag_live",
        ticker="QGEN",
        scoop_timestamp_utc=datetime(2026, 12, 7, 2, 5, tzinfo=timezone.utc),
        eval_timestamp_utc=datetime(2026, 12, 7, 2, 10, tzinfo=timezone.utc),
        market=qgen_mkt.to_gate0_market_input(),
        wire=scoop.to_gate1_wire_input(),
        track_input=scoop.to_track_input_defaults(),
        solvency=Gate3SolvencyInput(buyer_unrestricted_cash_usd=20_000_000_000.0),
        antitrust=Gate4AntitrustInput(duration_tier=DurationTier.B),
        valuation=val,
        macro=MacroContextInput(vix=18.5, hy_oas_pct=0.032, hy_oas_5d_chg_bps=5.0, r_f_pct=0.045),
    )
    res = evaluate_deal(req)
    assert res.gate_status == GateStatus.PASS
    assert res.track == DealTrack.TRACK_2C
    assert res.dec6_guard.warning_triggered is False


def test_sec_edgar_rate_limiter_max_8_req_per_sec_and_user_agent() -> None:
    now_t = [0.0]
    acquire_times: list[float] = []

    def _clock() -> float:
        return now_t[0]

    def _sleep(dt: float) -> None:
        now_t[0] += dt

    limiter = SlidingWindowRateLimiter(max_per_second=8.0, clock=_clock, sleep_fn=_sleep)
    transport = StubTransport(
        {
            "CIK0001830043.json": HttpResponse(
                status_code=200,
                text=json.dumps(
                    {
                        "filings": {
                            "recent": {
                                "form": ["8-K"],
                                "filingDate": ["2026-10-13"],
                                "acceptanceDateTime": ["2026-10-13T12:00:00Z"],
                                "items": [["2.02", "9.01"]],
                                "accessionNumber": ["0001830043-26-000101"],
                                "primaryDocument": ["bmbl8k.htm"],
                            }
                        }
                    }
                ),
            )
        }
    )
    client = SecEdgarClient(
        transport=transport,
        rate_limiter=limiter,
        user_agent="ArbCannonResearch ops@arbcannon.local",
    )

    for _ in range(16):
        ts = limiter.acquire()
        acquire_times.append(ts)

    # Verify sliding 1.0s window never exceeds 8 requests
    for i, t_start in enumerate(acquire_times):
        in_window = [t for t in acquire_times[i:] if t < t_start + 1.0 - 1e-9]
        assert len(in_window) <= 8

    # Verify User-Agent header sent on SEC requests and generic UA rejected
    client.fetch_submissions("BMBL", force_refresh=True)
    assert transport.calls[-1]["headers"]["User-Agent"] == "ArbCannonResearch ops@arbcannon.local"

    with pytest.raises(ValueError):
        SecEdgarClient(user_agent="python-requests/2.32")

    # RulesConfig itself rejects sec_max_req_per_sec > 8.0
    base_rules = load_rules().model_dump()
    base_rules["collectors"]["sec_max_req_per_sec"] = 8.1
    with pytest.raises(ValidationError):
        RulesConfig.model_validate(base_rules)


def test_sec_edgar_8k_item_101_poller() -> None:
    sub_with_101 = {
        "filings": {
            "recent": {
                "form": ["8-K"],
                "filingDate": ["2026-10-13"],
                "acceptanceDateTime": ["2026-10-13T12:05:00Z"],
                "items": [["1.01", "7.01", "9.01"]],
                "accessionNumber": ["0001830043-26-000201"],
                "primaryDocument": ["bmbl_da.htm"],
            }
        }
    }
    sub_no_101 = {
        "filings": {
            "recent": {
                "form": ["8-K"],
                "filingDate": ["2026-11-05"],
                "acceptanceDateTime": ["2026-11-05T16:10:00Z"],
                "items": ["2.02,9.01"],
                "accessionNumber": ["0001123360-26-000055"],
                "primaryDocument": ["gpn_q3.htm"],
            }
        }
    }
    client = SecEdgarClient(
        transport=StubTransport(
            {
                "CIK0001830043.json": HttpResponse(status_code=200, text=json.dumps(sub_with_101)),
                "CIK0001123360.json": HttpResponse(status_code=200, text=json.dumps(sub_no_101)),
            }
        )
    )
    as_of = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
    st_yes = client.poll_8k_item_1_01("BMBL", lookback_days=120, as_of_utc=as_of)
    assert st_yes.has_item_1_01 is True
    assert st_yes.latest_8k_date == "2026-10-13"
    assert "1.01" in st_yes.latest_8k_items
    assert st_yes.filing_url and "000183004326000201/bmbl_da.htm" in st_yes.filing_url

    st_no = client.poll_8k_item_1_01("GPN", lookback_days=120, as_of_utc=as_of)
    assert st_no.has_item_1_01 is False
    assert st_no.latest_8k_items == ("2.02", "9.01")


def test_collectors_offline_sqlite_cache_fallback_and_rss_403_resilience() -> None:
    fred_hy = "\n".join(
        [
            "observation_date,BAMLH0A0HYM2",
            "2026-11-24,3.10",
            "2026-11-25,3.12",
            "2026-11-26,.",
            "2026-11-27,3.18",
            "2026-11-30,3.25",
            "2026-12-01,3.50",
            "2026-12-02,3.70",
        ]
    )
    fred_dtb3 = "observation_date,DTB3\n2026-12-01,4.45\n2026-12-02,4.50\n"
    fred_dff = "observation_date,DFF\n2026-12-01,4.58\n2026-12-02,4.58\n"
    prn_rss = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel><title>PRNewswire M&amp;A</title>
    <item><title>Autodesk to acquire $PTC in $205/sh cash deal</title>
    <link>https://www.prnewswire.com/news/ptc</link>
    <pubDate>Mon, 05 Oct 2026 08:00:00 GMT</pubDate>
    <description>Cash merger agreement</description></item>
    </channel></rss>"""
    sec_atom = """<?xml version="1.0" encoding="UTF-8"?>
    <feed xmlns="http://www.w3.org/2005/Atom"><title>SEC 8-K</title>
    <entry><title>8-K - Bumble Inc. ($BMBL)</title>
    <link href="https://www.sec.gov/Archives/edgar/data/1830043/bmbl.htm"/>
    <updated>2026-10-13T12:00:00Z</updated>
    <summary>Current report Item 1.01</summary></entry>
    </feed>"""

    live_transport = StubTransport(
        {
            "BAMLH0A0HYM2": HttpResponse(status_code=200, text=fred_hy),
            "DTB3": HttpResponse(status_code=200, text=fred_dtb3),
            "DFF": HttpResponse(status_code=200, text=fred_dff),
            "prnewswire": HttpResponse(status_code=200, text=prn_rss),
            "browse-edgar": HttpResponse(status_code=200, text=sec_atom),
            "globenewswire": HttpResponse(status_code=403, text="Forbidden"),
        }
    )
    live_yf = StubYFinanceProvider(infos={"^VIX": {"regularMarketPrice": 29.0}})
    macro_col = MacroMarketCollector(transport=live_transport, yf_provider=live_yf)
    snap = macro_col.fetch_macro_snapshot(persist=True)
    assert snap.vix == pytest.approx(29.0, abs=1e-6)
    assert snap.hy_oas_pct == pytest.approx(0.0370, abs=1e-6)
    assert snap.hy_oas_5d_chg_bps == pytest.approx(60.0, abs=1e-6)  # (3.70 - 3.10) * 100
    assert snap.stress_active is True
    assert snap.c_max_usd == pytest.approx(95_000.0, abs=1e-6)
    assert snap.delta_d_stress == pytest.approx(0.0150, abs=1e-6)
    assert snap.snapshot_id is not None

    with session_scope() as session:
        assert session.query(MacroSnapshot).count() == 1

    # GlobeNewswire 403 does not crash poll_rss_feeds and fails fast (1 attempt, zero retries)
    wire_col = WireIngestCollector(transport=live_transport, fx_collector=macro_col)
    poll_res = wire_col.poll_rss_feeds()
    status_by_feed = {st.feed_name: st for st in poll_res.feed_statuses}
    assert status_by_feed["globenewswire"].status == "BLOCKED_403"
    assert status_by_feed["prnewswire"].status == "OK"
    assert status_by_feed["sec_8k"].status == "OK"
    assert len(poll_res.items) == 2
    gnw_calls = [c for c in live_transport.calls if "globenewswire" in c["url"]]
    assert len(gnw_calls) == 1

    # Now force complete network outage + force_refresh=True -> stale cache fallback succeeds
    failing_transport = StubTransport(
        {
            "BAMLH0A0HYM2": httpx.ConnectError("offline"),
            "DTB3": httpx.ConnectError("offline"),
            "DFF": httpx.ConnectError("offline"),
            "prnewswire": httpx.TimeoutException("timeout"),
            "browse-edgar": httpx.ConnectError("offline"),
            "globenewswire": HttpResponse(status_code=403, text="Forbidden"),
        }
    )
    failing_yf = StubYFinanceProvider(fail_symbols={"^VIX"})
    offline_macro = MacroMarketCollector(transport=failing_transport, yf_provider=failing_yf)
    snap_fallback = offline_macro.fetch_macro_snapshot(persist=False, force_refresh=True)
    assert snap_fallback.vix == pytest.approx(29.0, abs=1e-6)
    assert snap_fallback.hy_oas_pct == pytest.approx(0.0370, abs=1e-6)
    assert snap_fallback.source_mode == FetchSourceMode.CACHE_STALE_FALLBACK

    offline_wire = WireIngestCollector(transport=failing_transport, fx_collector=offline_macro)
    poll_fallback = offline_wire.poll_rss_feeds(force_refresh=True)
    assert len(poll_fallback.items) == 2
    assert poll_fallback.source_mode == FetchSourceMode.CACHE_STALE_FALLBACK


def test_collectors_block_goog_googl_before_network_io() -> None:
    def _boom(*_args: Any, **_kwargs: Any) -> HttpResponse:
        raise AssertionError("Network I/O MUST NOT occur for blocked GOOG/GOOGL ticker!")

    bomb_transport = StubTransport({"http": _boom})
    bomb_yf = StubYFinanceProvider(fail_symbols=set())

    sec_client = SecEdgarClient(transport=bomb_transport)
    macro_col = MacroMarketCollector(transport=bomb_transport, yf_provider=bomb_yf)
    wire_col = WireIngestCollector(transport=bomb_transport, fx_collector=macro_col)

    for bad in ("GOOG", "GOOGL", " nasdaq:googl ", "$GOOG"):
        with pytest.raises(ComplianceBlockError):
            sec_client.resolve_cik(bad)
        with pytest.raises(ComplianceBlockError):
            sec_client.fetch_sec_forensics(bad)
        with pytest.raises(ComplianceBlockError):
            sec_client.poll_8k_item_1_01(bad)
        with pytest.raises(ComplianceBlockError):
            macro_col.fetch_market_telemetry(bad)

    with pytest.raises((ComplianceBlockError, ValidationError)):
        wire_col.parse_scoop("Alphabet $GOOG rumored bid for target")
    with pytest.raises((ComplianceBlockError, ValidationError)):
        wire_col.parse_scoop({"headline": "Deal leak", "raw_text": "See NASDAQ:GOOGL peer"})

    assert len(bomb_transport.calls) == 0
    assert len(bomb_yf.calls) == 0

    # RSS items containing $GOOG / GOOGL are dropped before admission; Google / GOGO allowed
    rss_mixed = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel>
    <item><title>Alphabet $GOOG rumored deal</title><link>https://example.com/1</link></item>
    <item><title>Google Cloud partner $PTC in advanced talks for $205/sh</title><link>https://example.com/2</link></item>
    <item><title>$GOGO considers strategic options</title><link>https://example.com/3</link></item>
    </channel></rss>"""
    rss_transport = StubTransport({"prnewswire": HttpResponse(status_code=200, text=rss_mixed)})
    rss_wire = WireIngestCollector(transport=rss_transport, fx_collector=macro_col)
    res = rss_wire.poll_rss_feeds(feeds={"prnewswire": "https://www.prnewswire.com/feed.rss"}, force_refresh=True)
    assert len(res.items) == 2
    assert all(it.detected_ticker not in {"GOOG", "GOOGL"} for it in res.items)
    assert res.feed_statuses[0].filtered_blocked_count == 1


def test_sec_edgar_8k_item_101_null_json_and_malformed_arrays() -> None:
    payloads = [
        {"filings": None},
        {"filings": {"recent": None}},
        {
            "filings": {
                "recent": {
                    "form": None,
                    "filingDate": None,
                    "acceptanceDateTime": None,
                    "items": None,
                    "accessionNumber": None,
                    "primaryDocument": None,
                }
            }
        },
        {
            "filings": {
                "recent": {
                    "form": ["8-K", None],
                    "filingDate": ["2026-11-05"],
                    "acceptanceDateTime": [None],
                    "items": [None],
                    "accessionNumber": [],
                    "primaryDocument": None,
                }
            }
        },
    ]
    current = {"body": payloads[0]}
    transport = StubTransport(
        {
            "CIK0001830043.json": lambda u, _h, _p: HttpResponse(
                status_code=200, text=json.dumps(current["body"]), url=u
            )
        }
    )
    client = SecEdgarClient(transport=transport)
    as_of = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)

    for payload in payloads:
        current["body"] = payload
        st = client.poll_8k_item_1_01("BMBL", lookback_days=120, as_of_utc=as_of, force_refresh=True)
        assert st.has_item_1_01 is False
        assert st.latest_8k_items == ()


def test_sec_edgar_8k_item_101_exact_token_and_unsorted_recent() -> None:
    sub_false_positive = {
        "filings": {
            "recent": {
                "form": ["8-K", "8-K/A"],
                "filingDate": ["2026-11-10", "2026-11-05"],
                "acceptanceDateTime": ["2026-11-10T16:00:00Z", "2026-11-05T16:00:00Z"],
                "items": ["11.01,9.01", ["2.02", "1.010"]],
                "accessionNumber": ["0001830043-26-000301", "0001830043-26-000300"],
                "primaryDocument": ["bmbl_1101.htm", "bmbl_1010.htm"],
            }
        }
    }
    sub_unsorted = {
        "filings": {
            "recent": {
                "form": ["8-K", "8-K/A"],
                "filingDate": ["2026-10-05", "2026-11-10"],
                "acceptanceDateTime": ["2026-10-05T16:00:00Z", "2026-11-10T16:05:00Z"],
                "items": ["1.01,9.01", "1.01; 7.01"],
                "accessionNumber": ["0001123360-26-000100", "0001123360-26-000200"],
                "primaryDocument": ["gpn_old.htm", "gpn_newer.htm"],
            }
        }
    }
    client = SecEdgarClient(
        transport=StubTransport(
            {
                "CIK0001830043.json": HttpResponse(status_code=200, text=json.dumps(sub_false_positive)),
                "CIK0001123360.json": HttpResponse(status_code=200, text=json.dumps(sub_unsorted)),
            }
        )
    )
    as_of = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)

    st_fp = client.poll_8k_item_1_01("BMBL", lookback_days=120, as_of_utc=as_of, force_refresh=True)
    assert st_fp.has_item_1_01 is False

    st_unsorted = client.poll_8k_item_1_01("GPN", lookback_days=120, as_of_utc=as_of, force_refresh=True)
    assert st_unsorted.has_item_1_01 is True
    assert st_unsorted.latest_8k_date == "2026-11-10"
    assert st_unsorted.accession_number == "0001123360-26-000200"


def test_sec_xbrl_short_term_investments_cf_restricted_delta() -> None:
    companyfacts_ptc = {
        "cik": 857005,
        "entityName": "PTC Inc.",
        "facts": {
            "dei": {
                "EntityCommonStockSharesOutstanding": _shares_fact("10-Q", "2026-09-30", 100_000_000.0),
            },
            "us-gaap": {
                "LongTermDebtNoncurrent": _us_gaap_fact("10-Q", "2026-09-30", 500_000_000.0),
                "CashAndCashEquivalentsAtCarryingValue": _us_gaap_fact("10-Q", "2026-09-30", 100_000_000.0),
                "ShortTermInvestments": _us_gaap_fact("10-Q", "2026-09-30", 50_000_000.0),
                "CashAndCashEquivalentsRestrictedCashAndRestrictedCashEquivalents": _us_gaap_fact(
                    "10-Q", "2026-09-30", 120_000_000.0
                ),
            },
        },
    }
    client = SecEdgarClient(
        transport=StubTransport(
            {
                "CIK0000857005.json": HttpResponse(
                    status_code=200,
                    text=json.dumps(companyfacts_ptc),
                    url="https://data.sec.gov/api/xbrl/companyfacts/CIK0000857005.json",
                )
            }
        )
    )
    snap = client.fetch_sec_forensics("PTC", force_refresh=True, prefer_curated_on_missing_tags=False)
    assert snap.c_restricted == pytest.approx(20_000_000.0, abs=1e-6)
    assert snap.c_unrestricted_corp == pytest.approx(150_000_000.0, abs=1e-6)
    assert snap.c_total_cash_and_equivalents == pytest.approx(170_000_000.0, abs=1e-6)

    ptc_market = Gate0MarketInput(
        domicile="US",
        exchange="NASDAQ",
        unaffected_mcap_usd=18_000_000_000.0,
        addv_20d_usd=180_000_000.0,
        p_unaffected=160.0,
        p_live=180.0,
        bid_ask_spread_pct=0.0020,
        depth_within_50bps_usd=100_000.0,
    )
    g5a, _ = reconcile_forensics_with_valuation(
        snap,
        DealValuationInput(quote_basis=QuoteBasis.PER_SHARE, p_raw_per_share=200.0),
        ptc_market,
    )
    assert g5a.total_stripped_cash == pytest.approx(20_000_000.0, abs=1e-6)
    assert g5a.nd_strict == pytest.approx(350_000_000.0, abs=1e-6)


def test_macro_market_telemetry_nan_and_inf_resilience() -> None:
    daily_hist = [
        {"date": "2026-10-19", "close": 44.0, "volume": 2_500_000.0},
        {"date": "2026-10-20", "close": 45.0, "volume": 2_500_000.0},
    ]
    yf_stub = StubYFinanceProvider(
        infos={
            "PTC": {
                "shortName": "PTC Inc.",
                "country": "United States",
                "exchange": "NMS",
                "sharesOutstanding": 100_000_000,
                "regularMarketPrice": 50.0,
                "previousClose": 45.0,
                "bidSize": float("nan"),
                "askSize": 1000,
                "bid": float("nan"),
                "ask": float("inf"),
            },
            "INSM": {
                "shortName": "Insmed Inc.",
                "country": "United States",
                "exchange": "NMS",
                "sharesOutstanding": 100_000_000,
                "regularMarketPrice": float("nan"),
                "postMarketPrice": float("inf"),
                "previousClose": 45.0,
                "dayLow": float("nan"),
                "bidSize": float("nan"),
                "askSize": float("nan"),
            },
        },
        histories={
            "PTC:1d": daily_hist,
            "INSM:1d": daily_hist,
            "INSM:1m": [],
            "XLK:1d": [{"date": "2026-10-19", "close": 230.0}, {"date": "2026-10-20", "close": 230.0}],
            "XLV:1d": [{"date": "2026-10-19", "close": 148.0}, {"date": "2026-10-20", "close": 148.0}],
        },
    )
    macro_col = MacroMarketCollector(yf_provider=yf_stub)

    ptc_mkt = macro_col.fetch_market_telemetry("PTC", allow_curated_fallback=False, force_refresh=True)
    assert math.isfinite(ptc_mkt.depth_within_50bps_usd)
    assert ptc_mkt.depth_within_50bps_usd == pytest.approx(50_000.0, abs=1e-6)
    assert ptc_mkt.bid_price is None
    assert ptc_mkt.ask_price is None
    assert ptc_mkt.bid_ask_spread_pct is None

    insm_mkt = macro_col.fetch_market_telemetry("INSM", allow_curated_fallback=False, force_refresh=True)
    assert math.isfinite(insm_mkt.p_live)
    assert math.isfinite(insm_mkt.p_session_low)
    assert math.isfinite(insm_mkt.depth_within_50bps_usd)
    assert insm_mkt.p_live == pytest.approx(45.0, abs=1e-6)
    assert insm_mkt.p_session_low == pytest.approx(45.0, abs=1e-6)
    assert insm_mkt.depth_within_50bps_usd == pytest.approx(0.0005 * insm_mkt.addv_20d_usd, abs=1e-6)


def test_wire_ingest_eur_usd_range_billion_and_qualifiers() -> None:
    macro_col = MacroMarketCollector(
        yf_provider=StubYFinanceProvider(infos={"EURUSD=X": {"regularMarketPrice": 1.10}})
    )
    wire_col = WireIngestCollector(fx_collector=macro_col)

    eur_range_ev = wire_col.parse_scoop("FT: Target ($PTC) range EUR 4.5 billion - 5.0 billion EV")
    assert eur_range_ev.quote_basis == QuoteBasis.RANGE_EV_USD
    assert eur_range_ev.original_currency == "EUR"
    assert eur_range_ev.suggested_misread_type == MisreadType.FX_LAG
    assert eur_range_ev.v_low == pytest.approx(4.5e9 * 1.10, abs=1e-3)
    assert eur_range_ev.v_high == pytest.approx(5.0e9 * 1.10, abs=1e-3)
    assert eur_range_ev.headline_amount_usd is None

    eur_range_eqv = wire_col.parse_scoop("Bloomberg: Bidder weighs €4.5B-5.0B EqV for $PTC")
    assert eur_range_eqv.quote_basis == QuoteBasis.RANGE_EQV_USD
    assert eur_range_eqv.v_low == pytest.approx(4.5e9 * 1.10, abs=1e-3)
    assert eur_range_eqv.v_high == pytest.approx(5.0e9 * 1.10, abs=1e-3)

    eur_single_ev = wire_col.parse_scoop("Reuters: Buyer weighs €5.0 billion EV for $PTC")
    assert eur_single_ev.quote_basis == QuoteBasis.EV_USD
    assert eur_single_ev.headline_amount_usd == pytest.approx(5.0e9 * 1.10, abs=1e-3)

    usd_single_eqv = wire_col.parse_scoop("WSJ: Blackstone in talks for $BMBL at $1.50 billion equity value")
    assert usd_single_eqv.quote_basis == QuoteBasis.EQV_USD
    assert usd_single_eqv.suggested_misread_type == MisreadType.EV_VS_EQV
    assert usd_single_eqv.headline_amount_usd == pytest.approx(1.50e9, abs=1e-3)

    usd_range_eqv = wire_col.parse_scoop("FT: Consortium offers $4.5 billion - 5.0 billion EqV for $PTC")
    assert usd_range_eqv.quote_basis == QuoteBasis.RANGE_EQV_USD
    assert usd_range_eqv.v_low == pytest.approx(4.5e9, abs=1e-3)
    assert usd_range_eqv.v_high == pytest.approx(5.0e9, abs=1e-3)
