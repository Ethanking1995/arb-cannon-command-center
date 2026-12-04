"""Shared opaque-box fixtures, transport-boundary offline mocks, and math oracles for E2E tests."""

from __future__ import annotations

import copy
import importlib
import importlib.util
import io
import json
import math
import os
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.parse
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pandas as pd
import pytest
import requests
import yaml
import yfinance

from arb_cannon.db import dispose_engines

ARB_CANNON_ROOT = Path(__file__).resolve().parents[2]
REPO_ROOT = ARB_CANNON_ROOT.parent
CONFIG_DIR = ARB_CANNON_ROOT / "config"
RULES_YAML_PATH = CONFIG_DIR / "rules.yaml"
SEED_YAML_PATH = CONFIG_DIR / "seed_control_deals_2026.yaml"
PROD_DB_PATH = ARB_CANNON_ROOT / "data" / "arb_cannon.db"


@dataclass
class MockFeedRegistry:
    """Configurable transport-boundary mock responses for SEC, FRED, yfinance, and RSS."""

    vix_value: float = 18.5
    hy_oas_series_pct_points: list[tuple[str, float]] = field(
        default_factory=lambda: [
            ("2026-10-01", 3.15),
            ("2026-10-02", 3.16),
            ("2026-10-05", 3.17),
            ("2026-10-06", 3.18),
            ("2026-10-07", 3.19),
            ("2026-10-08", 3.20),
        ]
    )
    dtb3_series_pct_points: list[tuple[str, float]] = field(
        default_factory=lambda: [("2026-10-07", 4.50), ("2026-10-08", 4.50)]
    )
    dff_series_pct_points: list[tuple[str, float]] = field(
        default_factory=lambda: [("2026-10-07", 4.50), ("2026-10-08", 4.50)]
    )
    fred_trailing_dot_nan: bool = False
    sec_outage_status: int | str | None = None
    sec_malformed_json: bool = False
    fred_outage_status: int | str | None = None
    rss_globenewswire_status: int = 403
    rss_prnewswire_status: int = 200
    rss_sec_8k_status: int = 200
    rss_malformed_xml: bool = False
    yfinance_outage: bool = False
    yfinance_empty_df: bool = False
    enable_8k_da_tickers: set[str] = field(default_factory=set)
    custom_companyfacts_by_cik: dict[str, dict[str, Any]] = field(default_factory=dict)
    custom_ticker_quotes: dict[str, dict[str, Any]] = field(default_factory=dict)
    http_log: list[dict[str, Any]] = field(default_factory=list)
    yf_log: list[dict[str, Any]] = field(default_factory=list)

    _TICKER_MAP: dict[str, tuple[str, str]] = field(
        default_factory=lambda: {
            "ACME": ("0001999001", "Acme Corp."),
            "TEST": ("0001999002", "Test Target Inc."),
            "PTC": ("0000857005", "PTC Inc."),
            "BMBL": ("0001830043", "Bumble Inc."),
            "SGRY": ("0001638833", "Surgery Partners Inc."),
            "BWIN": ("0001781755", "The Baldwin Insurance Group Inc."),
            "QGEN": ("0001157941", "QIAGEN N.V."),
            "ASH": ("0001674862", "Ashland Inc."),
            "INSM": ("0001104506", "Insmed Inc."),
            "GPN": ("0001123360", "Global Payments Inc."),
            "BILL": ("0001786352", "BILL Holdings Inc."),
            "LIND": ("0001512499", "Lindblad Expeditions Holdings"),
            "RYTM": ("0001649904", "Rhythm Pharmaceuticals Inc."),
            "ZS": ("0001713683", "Zscaler Inc."),
            "KNTK": ("0001760903", "Kinetik Holdings Inc."),
            "CART": ("0001579091", "Maplebear Inc."),
        }
    )

    def _cik_to_ticker(self, cik_digits: str) -> str | None:
        padded = cik_digits.zfill(10)
        for ticker, (cik, _name) in self._TICKER_MAP.items():
            if cik == padded:
                return ticker
        return None

    def _default_companyfacts(self, cik_digits: str) -> dict[str, Any]:
        padded = cik_digits.zfill(10)
        if padded in self.custom_companyfacts_by_cik:
            return self.custom_companyfacts_by_cik[padded]
        ticker = self._cik_to_ticker(padded) or "ACME"
        entity = self._TICKER_MAP.get(ticker, (padded, f"{ticker} Corp."))[1]
        if ticker == "GPN":
            cash_val = 5_570_261_000.0
            float_val = 4_280_900_000.0
            debt_val = 21_912_337_000.0
            shares_val = 263_000_000.0
            rsu_val = 2_163_000.0
        elif ticker == "BWIN":
            cash_val = 140_000_000.0
            float_val = 0.0
            debt_val = 1_550_000_000.0
            shares_val = 108_000_000.0
            rsu_val = 2_500_000.0
        else:
            cash_val = 250_000_000.0
            float_val = 0.0
            debt_val = 500_000_000.0
            shares_val = 100_000_000.0
            rsu_val = 2_000_000.0

        us_gaap: dict[str, Any] = {
            "CommonStockSharesOutstanding": {
                "units": {"shares": [{"val": shares_val, "end": "2026-09-30", "form": "10-Q"}]}
            },
            "CashAndCashEquivalentsAtCarryingValue": {
                "units": {"USD": [{"val": cash_val, "end": "2026-09-30", "form": "10-Q"}]}
            },
            "LongTermDebt": {
                "units": {"USD": [{"val": debt_val, "end": "2026-09-30", "form": "10-Q"}]}
            },
            "ShareBasedCompensationArrangementByShareBasedPaymentAwardEquityInstrumentsOtherThanOptionsNonvestedNumber": {
                "units": {"shares": [{"val": rsu_val, "end": "2026-09-30", "form": "10-Q"}]}
            },
        }
        if float_val > 0.0:
            us_gaap["SettlementAssets"] = {
                "units": {"USD": [{"val": float_val, "end": "2026-09-30", "form": "10-Q"}]}
            }
        return {
            "cik": int(padded),
            "entityName": entity,
            "facts": {"us-gaap": us_gaap},
        }

    def _default_submissions(self, cik_digits: str) -> dict[str, Any]:
        padded = cik_digits.zfill(10)
        ticker = self._cik_to_ticker(padded) or "ACME"
        entity = self._TICKER_MAP.get(ticker, (padded, f"{ticker} Corp."))[1]
        has_8k_da = ticker in self.enable_8k_da_tickers
        forms = ["8-K", "10-Q"] if has_8k_da else ["10-Q", "10-K"]
        dates = ["2026-11-16", "2026-09-30"]
        items = ["1.01,9.01", ""] if has_8k_da else ["", ""]
        accs = ["0001193125-26-001001", "0001193125-26-000500"]
        docs = ["da_8k.htm", "q3_10q.htm"]
        descs = (
            ["Entry into a Material Definitive Agreement", "Form 10-Q"]
            if has_8k_da
            else ["Form 10-Q", "Form 10-K"]
        )
        return {
            "cik": padded,
            "name": entity,
            "tickers": [ticker],
            "filings": {
                "recent": {
                    "accessionNumber": accs,
                    "filingDate": dates,
                    "form": forms,
                    "items": items,
                    "primaryDocument": docs,
                    "primaryDocDescription": descs,
                }
            },
        }

    def _company_tickers_json(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for idx, (ticker, (cik, name)) in enumerate(self._TICKER_MAP.items()):
            out[str(idx)] = {"cik_str": int(cik), "ticker": ticker, "title": name}
        return out

    def _fred_csv(self, series_id: str) -> str:
        sid = series_id.upper()
        if sid == "DTB3":
            rows = list(self.dtb3_series_pct_points)
        elif sid == "DFF":
            rows = list(self.dff_series_pct_points)
        else:
            rows = list(self.hy_oas_series_pct_points)
        lines = [f"observation_date,{sid}"]
        for d, val in rows:
            lines.append(f"{d},{val:.4f}")
        if self.fred_trailing_dot_nan:
            lines.append("2026-10-09,.")
            lines.append("2026-10-10,NaN")
        return "\n".join(lines) + "\n"

    def _rss_prnewswire(self) -> str:
        if self.rss_malformed_xml:
            return "<rss><channel><item><title>Broken XML"
        return (
            '<?xml version="1.0" encoding="UTF-8"?>'
            "<rss version='2.0'><channel><title>PRNewswire M&amp;A</title>"
            "<item><title>Acme Corp in advanced talks for $60/sh cash buyout</title>"
            "<link>https://www.prnewswire.com/news-releases/acme-buyout.html</link>"
            "<pubDate>Mon, 09 Nov 2026 14:00:00 GMT</pubDate>"
            "<description>Tier-1 merger talks confirmed.</description></item>"
            "</channel></rss>"
        )

    def _rss_sec_8k(self) -> str:
        if self.rss_malformed_xml:
            return "<feed><entry><title>Broken Atom"
        return (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<feed xmlns="http://www.w3.org/2005/Atom"><title>SEC 8-K</title>'
            "<entry><title>8-K - Acme Corp (0001999001)</title>"
            '<link href="https://www.sec.gov/Archives/edgar/data/1999001/000199900126000001/d8k.htm"/>'
            "<updated>2026-11-09T14:05:00Z</updated>"
            "<summary>Item 1.01 Entry into a Material Definitive Agreement</summary></entry>"
            "</feed>"
        )

    def resolve_http(self, method: str, url: str, headers: dict[str, str]) -> tuple[int, dict[str, str], bytes]:
        self.http_log.append(
            {
                "method": method.upper(),
                "url": url,
                "headers": {k.lower(): v for k, v in headers.items()},
                "ts": time.monotonic(),
            }
        )
        parsed = urllib.parse.urlparse(url)
        host = (parsed.hostname or "").lower()
        path = parsed.path or ""

        if "sec.gov" in host:
            if self.sec_outage_status == "timeout":
                raise httpx.ReadTimeout("Simulated SEC EDGAR timeout")
            if isinstance(self.sec_outage_status, int):
                return self.sec_outage_status, {"Content-Type": "application/json"}, b'{"error":"sec_outage"}'
            if self.sec_malformed_json:
                return 200, {"Content-Type": "application/json"}, b"{bad-json"
            if "company_tickers.json" in path:
                return 200, {"Content-Type": "application/json"}, json.dumps(self._company_tickers_json()).encode()
            if "/submissions/CIK" in path:
                cik = path.split("CIK")[-1].split(".")[0]
                return 200, {"Content-Type": "application/json"}, json.dumps(self._default_submissions(cik)).encode()
            if "/companyfacts/CIK" in path:
                cik = path.split("CIK")[-1].split(".")[0]
                return 200, {"Content-Type": "application/json"}, json.dumps(self._default_companyfacts(cik)).encode()
            if "search-index" in path:
                q_params = urllib.parse.parse_qs(parsed.query)
                q_val = " ".join(q_params.get("q", [""])).upper()
                hits = []
                for tk in self.enable_8k_da_tickers:
                    if tk in q_val or not q_val:
                        hits.append(
                            {
                                "_id": f"8k-{tk}-001",
                                "_source": {
                                    "form": "8-K",
                                    "file_date": "2026-11-16",
                                    "items": ["1.01", "9.01"],
                                    "display_names": [f"{tk} Corp"],
                                },
                            }
                        )
                return 200, {"Content-Type": "application/json"}, json.dumps({"hits": {"hits": hits}}).encode()
            if "browse-edgar" in path:
                if self.rss_sec_8k_status != 200:
                    return self.rss_sec_8k_status, {"Content-Type": "text/plain"}, b"SEC RSS error"
                return 200, {"Content-Type": "application/atom+xml"}, self._rss_sec_8k().encode()
            return 404, {"Content-Type": "application/json"}, b'{"error":"not_found"}'

        if "fred.stlouisfed.org" in host:
            if self.fred_outage_status == "timeout":
                raise httpx.ReadTimeout("Simulated FRED timeout")
            if isinstance(self.fred_outage_status, int):
                return self.fred_outage_status, {"Content-Type": "text/plain"}, b"FRED error"
            q_params = urllib.parse.parse_qs(parsed.query)
            series_id = (q_params.get("id") or ["BAMLH0A0HYM2"])[0]
            return 200, {"Content-Type": "text/csv"}, self._fred_csv(series_id).encode()

        if "globenewswire.com" in host:
            return self.rss_globenewswire_status, {"Content-Type": "text/html"}, b"Forbidden"

        if "prnewswire.com" in host:
            if self.rss_prnewswire_status != 200:
                return self.rss_prnewswire_status, {"Content-Type": "text/plain"}, b"PRN error"
            return 200, {"Content-Type": "application/rss+xml"}, self._rss_prnewswire().encode()

        # Any unexpected outbound host is blocked offline
        raise RuntimeError(f"Blocked unexpected outbound HTTP call in E2E offline mode: {url}")


class _MockFastInfo:
    def __init__(self, payload: dict[str, Any]) -> None:
        for k, v in payload.items():
            setattr(self, k, v)

    def get(self, key: str, default: Any = None) -> Any:
        return getattr(self, key, default)


class _MockYFinanceTicker:
    def __init__(self, symbol: str, registry: MockFeedRegistry) -> None:
        self.ticker = symbol
        self._registry = registry
        registry.yf_log.append({"symbol": symbol, "ts": time.monotonic()})

    @property
    def info(self) -> dict[str, Any]:
        if self._registry.yfinance_outage:
            raise RuntimeError("Simulated yfinance outage")
        sym = self.ticker.upper()
        if sym in self._registry.custom_ticker_quotes:
            return dict(self._registry.custom_ticker_quotes[sym])
        if sym == "^VIX":
            return {"regularMarketPrice": self._registry.vix_value, "previousClose": self._registry.vix_value}
        if sym == "EURUSD=X":
            return {"regularMarketPrice": 1.08495, "bid": 1.0848, "ask": 1.0851}
        return {
            "symbol": sym,
            "marketCap": 5_000_000_000.0,
            "regularMarketPrice": 50.0,
            "currentPrice": 50.0,
            "previousClose": 45.0,
            "bid": 49.95,
            "ask": 50.05,
            "bidSize": 1000,
            "askSize": 1000,
            "exchange": "NMS",
            "country": "United States",
            "sector": "Information Technology",
            "dividendYield": 0.0,
            "sharesOutstanding": 100_000_000.0,
        }

    @property
    def fast_info(self) -> _MockFastInfo:
        info = self.info
        return _MockFastInfo(
            {
                "last_price": info.get("regularMarketPrice", 50.0),
                "previous_close": info.get("previousClose", 45.0),
                "market_cap": info.get("marketCap", 5_000_000_000.0),
                "shares": info.get("sharesOutstanding", 100_000_000.0),
            }
        )

    def history(self, *args: Any, **kwargs: Any) -> pd.DataFrame:
        if self._registry.yfinance_outage:
            raise RuntimeError("Simulated yfinance outage")
        if self._registry.yfinance_empty_df:
            return pd.DataFrame()
        sym = self.ticker.upper()
        idx = pd.date_range("2026-10-01", periods=25, freq="B")
        if sym == "^VIX":
            vals = [self._registry.vix_value] * len(idx)
            return pd.DataFrame({"Open": vals, "High": vals, "Low": vals, "Close": vals, "Volume": [0] * len(idx)}, index=idx)
        price = float(self.info.get("regularMarketPrice", 50.0))
        return pd.DataFrame(
            {
                "Open": [price * 0.99] * len(idx),
                "High": [price * 1.01] * len(idx),
                "Low": [price * 0.98] * len(idx),
                "Close": [price] * len(idx),
                "Volume": [1_500_000] * len(idx),
            },
            index=idx,
        )


@pytest.fixture(autouse=True)
def isolated_db_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Isolate every E2E test to a fresh tmp_path SQLite WAL DB and port 8088."""
    db_file = tmp_path / "e2e_arb_cannon.db"
    monkeypatch.setenv("ARB_CANNON_DB_PATH", str(db_file))
    monkeypatch.setenv("ARB_CANNON_HOST", "127.0.0.1")
    monkeypatch.setenv("ARB_CANNON_PORT", "8088")
    monkeypatch.setenv("SEC_USER_AGENT", "ArbCannonE2ETest e2e@example.com")
    dispose_engines()
    yield db_file
    dispose_engines()


@pytest.fixture(autouse=True)
def mock_external_feeds(monkeypatch: pytest.MonkeyPatch) -> MockFeedRegistry:
    """Intercept all outbound network transports at the transport boundary."""
    registry = MockFeedRegistry()

    orig_httpx_send = httpx.Client.send
    orig_async_httpx_send = httpx.AsyncClient.send

    def _mock_httpx_send(self: httpx.Client, request: httpx.Request, **kwargs: Any) -> httpx.Response:
        if (request.url.host or "").lower() in {"testserver", "testclient"}:
            return orig_httpx_send(self, request, **kwargs)
        status, headers, content = registry.resolve_http(request.method, str(request.url), dict(request.headers))
        return httpx.Response(status_code=status, headers=headers, content=content, request=request)

    async def _mock_async_httpx_send(
        self: httpx.AsyncClient, request: httpx.Request, **kwargs: Any
    ) -> httpx.Response:
        if (request.url.host or "").lower() in {"testserver", "testclient"}:
            return await orig_async_httpx_send(self, request, **kwargs)
        status, headers, content = registry.resolve_http(request.method, str(request.url), dict(request.headers))
        return httpx.Response(status_code=status, headers=headers, content=content, request=request)

    def _mock_requests_send(
        self: requests.Session, request: requests.PreparedRequest, **kwargs: Any
    ) -> requests.Response:
        url = str(request.url or "")
        try:
            status, headers, content = registry.resolve_http(
                str(request.method or "GET"), url, dict(request.headers or {})
            )
        except httpx.ReadTimeout as exc:
            raise requests.ReadTimeout(str(exc)) from exc
        resp = requests.Response()
        resp.status_code = status
        resp.url = url
        resp.headers.update(headers)
        resp._content = content
        return resp

    class _MockUrllibResponse(io.BytesIO):
        def __init__(self, status: int, headers: dict[str, str], body: bytes, url: str) -> None:
            super().__init__(body)
            self.status = status
            self.headers = headers
            self._url = url

        def getcode(self) -> int:
            return self.status

        def geturl(self) -> str:
            return self._url

    def _mock_urlopen(url_or_req: Any, *args: Any, **kwargs: Any) -> Any:
        if hasattr(url_or_req, "full_url"):
            url = str(url_or_req.full_url)
            method = str(getattr(url_or_req, "method", None) or "GET")
            headers = dict(getattr(url_or_req, "headers", {}) or {})
        else:
            url = str(url_or_req)
            method = "GET"
            headers = {}
        try:
            status, resp_headers, body = registry.resolve_http(method, url, headers)
        except httpx.ReadTimeout as exc:
            raise TimeoutError(str(exc)) from exc
        if status >= 400:
            raise urllib.error.HTTPError(url, status, "Mock HTTP error", resp_headers, io.BytesIO(body))
        return _MockUrllibResponse(status, resp_headers, body, url)

    monkeypatch.setattr(httpx.Client, "send", _mock_httpx_send)
    monkeypatch.setattr(httpx.AsyncClient, "send", _mock_async_httpx_send)
    monkeypatch.setattr(requests.Session, "send", _mock_requests_send)
    monkeypatch.setattr("urllib.request.urlopen", _mock_urlopen)
    monkeypatch.setattr(yfinance, "Ticker", lambda sym, *a, **kw: _MockYFinanceTicker(sym, registry))

    return registry


@pytest.fixture
def api_client(isolated_db_path: Path, mock_external_feeds: MockFeedRegistry) -> Any:
    """Return FastAPI TestClient if M4 web.app exists; skip pre-M4 unless ARB_E2E_REQUIRE_ALL=1."""
    spec = importlib.util.find_spec("arb_cannon.web.app")
    if spec is None:
        if os.environ.get("ARB_E2E_REQUIRE_ALL") == "1":
            pytest.fail("ARB_E2E_REQUIRE_ALL=1 is set, but arb_cannon.web.app is missing.")
        pytest.skip("M4 arb_cannon.web.app not yet implemented")

    web_mod = importlib.import_module("arb_cannon.web.app")
    from fastapi.testclient import TestClient

    app_obj = web_mod.create_app() if hasattr(web_mod, "create_app") else web_mod.app
    with TestClient(app_obj) as client:
        yield client


@pytest.fixture(scope="session")
def rules_yaml() -> dict[str, Any]:
    return yaml.safe_load(RULES_YAML_PATH.read_text(encoding="utf-8"))


@pytest.fixture(scope="session")
def seed_yaml() -> dict[str, Any]:
    return yaml.safe_load(SEED_YAML_PATH.read_text(encoding="utf-8"))


@pytest.fixture(scope="session")
def seed_deals_by_ticker(seed_yaml: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {entry["control_meta"]["ticker"]: entry for entry in seed_yaml["deals"]}


def make_eval_payload(ticker: str = "ACME", **overrides: Any) -> dict[str, Any]:
    """Construct a valid baseline TRACK_2A ScoopEvaluateRequest payload."""
    base: dict[str, Any] = {
        "deal_id": f"e2e_{ticker.lower()}_{int(time.time() * 1000) % 1000000}",
        "ticker": ticker,
        "target_name": f"{ticker} Corp.",
        "acquirer_name": "Alpha Strategic Inc.",
        "gics_sector": "Information Technology",
        "financing_group": "Alpha_IG_Cash",
        "scoop_timestamp_utc": "2026-11-10T15:00:00Z",
        "eval_timestamp_utc": "2026-11-10T15:10:00Z",
        "market": {
            "domicile": "US",
            "exchange": "NASDAQ",
            "entity_structure": "CORP",
            "unaffected_mcap_usd": 4_000_000_000.0,
            "addv_20d_usd": 60_000_000.0,
            "p_unaffected": 40.00,
            "p_reference_close": 40.00,
            "p_live": 43.00,
            "p_session_low": 42.50,
            "bid_ask_spread_pct": 0.0020,
            "depth_within_50bps_usd": 100_000.0,
            "sector_etf_now": 1.0,
            "sector_etf_unaffected": 1.0,
            "y_div_current": 0.0,
        },
        "wire": {
            "source_outlet": "WSJ",
            "headline": f"Alpha Strategic in advanced talks to acquire {ticker} for $50/sh",
            "scoop_text": "Tier-1 report confirms two-way buyout talks nearing a deal within days.",
            "confirms_two_way_talks": True,
            "is_signed_8k": False,
            "is_hostile_or_board_rejected": False,
            "is_unilateral_activist": False,
            "is_unanchored": False,
        },
        "track_input": {
            "buyer_type": "STRATEGIC",
            "single_buyer": True,
            "buyer_sp_rating": "A",
            "buyer_moodys_rating": "A2",
            "has_near_term_phrasing": True,
            "has_uncommitted_or_complex_lbo_debt": False,
            "has_lbo_or_preferred_syndication": False,
            "at_rule_6190_collar": False,
            "active_human_monitoring": True,
            "unattended_resting_bid": False,
            "misread_type": "NONE",
            "user_adverse_selection_confirmed": False,
        },
        "solvency": {
            "consideration_type": "ALL_CASH",
            "is_fda_approved_commercial_biopharma_bolton": False,
            "nominal_cvr_usd": 0.0,
            "buyer_unrestricted_cash_usd": 6_000_000_000.0,
            "buyer_revolver_avail_usd": 4_000_000_000.0,
            "buyer_debt_capacity_at_275x_usd": 5_000_000_000.0,
            "buyer_pf_net_debt_to_ebitda": 1.80,
        },
        "antitrust": {
            "is_number_1_vs_number_2_horizontal_overlap": False,
            "horizontal_us_share": 0.10,
            "has_active_ftc_doj_litigation": False,
            "has_cfius_risk": False,
            "duration_tier": "B",
            "buyer_vote_required": 0,
        },
        "valuation": {
            "quote_basis": "PER_SHARE",
            "p_raw_per_share": 50.00,
        },
        "forensics": {
            "ticker": ticker,
            "cik": "0001999001",
            "filing_form": "10-Q",
            "filing_date": "2026-09-30",
            "n_basic": 98_000_000.0,
            "n_rsu_psu": 2_000_000.0,
            "d_par": 500_000_000.0,
            "c_unrestricted_corp": 250_000_000.0,
        },
        "macro": {
            "vix": 18.5,
            "hy_oas_pct": 0.0320,
            "hy_oas_5d_chg_bps": 5.0,
            "r_f_pct": 0.0450,
        },
        "require_immediate_fill": False,
    }
    for key, val in overrides.items():
        if isinstance(val, dict) and isinstance(base.get(key), dict):
            merged = copy.deepcopy(base[key])
            merged.update(val)
            base[key] = merged
        else:
            base[key] = val
    return base


def extract_eval(resp_json: dict[str, Any]) -> dict[str, Any]:
    """Extract normalized GateEvaluationResult dict from ScoopEvaluateResponse."""
    ev = dict(resp_json["evaluation"]) if isinstance(resp_json.get("evaluation"), dict) else dict(resp_json)
    dec6 = ev.get("dec6_guard")
    if isinstance(dec6, dict) and "adverse_selection_warning" not in ev:
        ev["adverse_selection_warning"] = bool(dec6.get("warning_triggered", False))
        ev["requires_adverse_selection_confirmation"] = bool(dec6.get("blocks_ticket_finalization", False))
    return ev


def run_cli(
    cmd: list[str],
    env_overrides: dict[str, str] | None = None,
    cwd: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run a CLI or Make command in an isolated subprocess."""
    env = os.environ.copy()
    if env_overrides:
        env.update(env_overrides)
    return subprocess.run(
        cmd,
        cwd=str(cwd or ARB_CANNON_ROOT),
        env=env,
        text=True,
        capture_output=True,
        timeout=30,
        check=False,
    )


def query_sqlite(db_path: Path, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    """Run a black-box SQLite read query and return dict rows."""
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def oracle_s_arb(hy_oas_pct: float, vix: float) -> float:
    return 0.0100 + 0.15 * max(0.0, hy_oas_pct - 0.0300) + 0.0005 * max(0.0, vix - 20.0)


def oracle_d_pin(
    r_f_pct: float,
    hy_oas_pct: float,
    vix: float,
    t_exp: float,
    y_div_current: float = 0.0,
    y_div_perm_mult: float = 0.25,
    buyer_vote: int = 0,
    delta_d_stress: float = 0.0,
) -> float:
    s_arb = oracle_s_arb(hy_oas_pct, vix)
    y_div_perm = y_div_perm_mult * y_div_current
    raw = (r_f_pct + s_arb - y_div_perm) * t_exp + 0.0050 + 0.0050 * buyer_vote + delta_d_stress
    return max(0.0125, raw)


def oracle_ladders(
    p_pin: float,
    p_break: float,
    p_max_star: float,
    r_f_pct: float,
) -> tuple[float, float, float]:
    r_f_5d = r_f_pct * (7.0 / 365.0)
    prob_branch = (p_max_star * p_pin + (1.0 - p_max_star) * p_break) / (1.0 + r_f_5d)
    l1 = min(0.9475 * p_pin, prob_branch)
    l2 = l1 * (0.9350 / 0.9475)
    l3 = l1 * (0.9200 / 0.9475)
    return l1, l2, l3


def oracle_p_star(price: float, p_pin: float, p_break: float, r_f_pct: float) -> float:
    r_f_5d = r_f_pct * (7.0 / 365.0)
    return (price * (1.0 + r_f_5d) - p_break) / (p_pin - p_break)


def assert_close(actual: float, expected: float, tol: float = 1e-6) -> None:
    assert math.isclose(actual, expected, rel_tol=0.0, abs_tol=tol), (
        f"Expected {expected:.8f} ± {tol}, got {actual:.8f} (diff={abs(actual - expected):.3e})"
    )
