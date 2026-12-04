"""Deterministic offline compliance (3-layer GOOG/GOOGL block), API, lifecycle, and zero-auto-trade tests (M4)."""

from __future__ import annotations

import ast
import copy
import json
import sqlite3
from collections.abc import Iterator, Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from arb_cannon.collectors import HttpResponse
from arb_cannon.collectors.macro_market import MacroMarketCollector
from arb_cannon.collectors.sec_forensics import SecEdgarClient
from arb_cannon.collectors.wire_ingest import WireIngestCollector
from arb_cannon.config import (
    ComplianceBlockError,
    clear_config_caches,
    get_rules,
    scan_text_for_blocked_tickers,
    validate_ticker_allowed,
)
from arb_cannon.db import (
    ActivePosition,
    BacktestLedger,
    Deal,
    ExecutionEvent,
    MacroSnapshot,
    SecForensics,
    dispose_engines,
    get_raw_connection,
    init_db,
    session_scope,
)
from arb_cannon.engine.gates import (
    DealEvaluationRequest,
    GateStatus,
    MisreadFlag,
    MisreadType,
    OutcomeStatus,
    SecForensicsInput,
)
from arb_cannon.engine.ledger_backtest import load_control_deals_yaml
from arb_cannon.engine.sizing_and_exits import OpenPositionSummary
from arb_cannon.web.app import create_app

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

_CONTROL_SEED = load_control_deals_yaml()
_CONTROL_BY_TICKER = {
    e.control_meta.ticker: e.evaluation_request.model_dump(mode="json")
    for e in _CONTROL_SEED.deals
}


def _seed_control_request(ticker: str) -> dict[str, Any]:
    return copy.deepcopy(_CONTROL_BY_TICKER[ticker])


class _StubTransport:
    """Offline deterministic HTTP transport stub for FRED, RSS, and SEC EDGAR."""

    def __init__(self) -> None:
        self.stressed_hy_oas = False
        self.calls: list[dict[str, Any]] = []

    def get(
        self,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        params: Mapping[str, Any] | None = None,
        timeout: float = 15.0,
    ) -> HttpResponse:
        self.calls.append({"url": url, "params": dict(params or {})})
        p = dict(params or {})
        sid = str(p.get("id", "")).upper()

        if "fredgraph.csv" in url:
            if sid == "BAMLH0A0HYM2":
                if self.stressed_hy_oas:
                    csv_text = (
                        "DATE,BAMLH0A0HYM2\n"
                        "2026-12-01,3.20\n"
                        "2026-12-02,3.30\n"
                        "2026-12-03,3.45\n"
                        "2026-12-04,3.60\n"
                        "2026-12-05,3.80\n"
                        "2026-12-06,3.95\n"
                    )
                else:
                    csv_text = (
                        "DATE,BAMLH0A0HYM2\n"
                        "2026-12-01,3.20\n"
                        "2026-12-02,3.21\n"
                        "2026-12-03,3.22\n"
                        "2026-12-04,3.23\n"
                        "2026-12-05,3.24\n"
                        "2026-12-06,3.25\n"
                    )
                return HttpResponse(status_code=200, text=csv_text, url=url)
            if sid in {"DTB3", "DFF"}:
                return HttpResponse(
                    status_code=200,
                    text=f"DATE,{sid}\n2026-12-05,4.50\n2026-12-06,4.50\n",
                    url=url,
                )

        if "globenewswire" in url.lower():
            return HttpResponse(status_code=403, text="Forbidden", url=url)

        if "prnewswire" in url.lower():
            rss = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>PRNewswire</title>
  <item>
    <title>Autodesk in advanced talks to acquire PTC ($PTC) for $205/sh</title>
    <link>https://www.prnewswire.com/news/ptc-autodesk</link>
    <pubDate>Mon, 07 Dec 2026 12:00:00 GMT</pubDate>
    <description>Cash acquisition talks confirmed.</description>
  </item>
  <item>
    <title>Google Cloud expands AI partnership with PTC</title>
    <link>https://www.prnewswire.com/news/google-cloud-ptc</link>
    <pubDate>Mon, 07 Dec 2026 11:30:00 GMT</pubDate>
    <description>Commercial cloud partnership only.</description>
  </item>
  <item>
    <title>Alphabet ($GOOG) / GOOGL rumored strategic investment</title>
    <link>https://www.prnewswire.com/news/blocked-goog</link>
    <pubDate>Mon, 07 Dec 2026 11:00:00 GMT</pubDate>
    <description>Blocked compliance ticker $GOOG.</description>
  </item>
</channel></rss>"""
            return HttpResponse(status_code=200, text=rss, url=url)

        if "sec.gov/cgi-bin/browse-edgar" in url.lower():
            atom = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title>Latest 8-K Filings</title>
  <entry>
    <title>8-K - PTC Inc. (0000857005)</title>
    <link href="https://www.sec.gov/Archives/edgar/data/857005/ptc8k.htm"/>
    <updated>2026-12-07T13:30:00Z</updated>
    <summary>Form 8-K Item 1.01 Merger Agreement</summary>
  </entry>
</feed>"""
            return HttpResponse(status_code=200, text=atom, url=url)

        if "company_tickers.json" in url:
            return HttpResponse(
                status_code=200,
                text=json.dumps(
                    {
                        "0": {"cik_str": 1537028, "ticker": "GOGO", "title": "Gogo Inc."},
                        "1": {"cik_str": 9999999, "ticker": "GOOGOL", "title": "Googol Corp."},
                    }
                ),
                url=url,
            )

        if "submissions/CIK0000857005.json" in url:
            today_str = datetime.now(timezone.utc).date().isoformat()
            return HttpResponse(
                status_code=200,
                text=json.dumps(
                    {
                        "cik": "0000857005",
                        "name": "PTC Inc.",
                        "filings": {
                            "recent": {
                                "form": ["8-K", "10-Q"],
                                "filingDate": [today_str, "2026-11-01"],
                                "acceptanceDateTime": [f"{today_str}T13:30:00Z", "2026-11-01T20:00:00Z"],
                                "items": [["1.01", "9.01"], []],
                                "accessionNumber": ["0000857005-26-000101", "0000857005-26-000088"],
                                "primaryDocument": ["ptc8k.htm", "ptc10q.htm"],
                            }
                        },
                    }
                ),
                url=url,
            )

        if "submissions/CIK0001104506.json" in url:
            return HttpResponse(
                status_code=200,
                text=json.dumps(
                    {
                        "cik": "0001104506",
                        "name": "Insmed Inc.",
                        "filings": {
                            "recent": {
                                "form": ["8-K"],
                                "filingDate": ["2026-12-06"],
                                "acceptanceDateTime": ["2026-12-06T21:00:00Z"],
                                "items": [["8.01", "9.01"]],
                                "accessionNumber": ["0001104506-26-000044"],
                                "primaryDocument": ["insm8k.htm"],
                            }
                        },
                    }
                ),
                url=url,
            )

        if "companyfacts/CIK0001537028.json" in url or "companyfacts/CIK0009999999.json" in url:
            tkr = "GOGO" if "0001537028" in url else "GOOGOL"
            return HttpResponse(
                status_code=200,
                text=json.dumps(
                    {
                        "entityName": f"{tkr} Holdings Inc.",
                        "facts": {
                            "dei": {
                                "EntityCommonStockSharesOutstanding": {
                                    "units": {
                                        "shares": [
                                            {"form": "10-Q", "end": "2026-09-30", "filed": "2026-11-01", "val": 130_000_000.0}
                                        ]
                                    }
                                }
                            },
                            "us-gaap": {
                                "LongTermDebtNoncurrent": {
                                    "units": {
                                        "USD": [
                                            {"form": "10-Q", "end": "2026-09-30", "filed": "2026-11-01", "val": 500_000_000.0}
                                        ]
                                    }
                                },
                                "CashAndCashEquivalentsAtCarryingValue": {
                                    "units": {
                                        "USD": [
                                            {"form": "10-Q", "end": "2026-09-30", "filed": "2026-11-01", "val": 150_000_000.0}
                                        ]
                                    }
                                },
                            },
                        },
                    }
                ),
                url=url,
            )

        return HttpResponse(status_code=404, text="Not found", url=url)


class _StubYFinanceProvider:
    """Offline deterministic yfinance provider stub."""

    def __init__(self) -> None:
        self.vix_value = 18.5

    def get_ticker_info(self, symbol: str) -> dict[str, Any]:
        if symbol == "^VIX":
            return {"regularMarketPrice": self.vix_value}
        if symbol == "EURUSD=X":
            return {"regularMarketPrice": 1.0850}
        if symbol in {"GOGO", "GOOGOL"}:
            return {
                "shortName": f"{symbol} Corp.",
                "country": "United States",
                "exchange": "NMS",
                "quoteType": "EQUITY",
                "sector": "Communication Services",
                "sharesOutstanding": 130_000_000.0,
                "regularMarketPrice": 10.50,
                "previousClose": 9.50,
                "regularMarketPreviousClose": 9.50,
                "bid": 10.49,
                "ask": 10.51,
                "bidSize": 5000,
                "askSize": 5000,
                "dayLow": 10.40,
            }
        curated_map = {
            "INSM": ("Insmed Inc.", "Health Care", 160_000_000.0, 169.00, 165.00, 168.00),
            "ASH": ("Ashland Inc.", "Materials", 50_000_000.0, 74.50, 66.00, 73.20),
            "BWIN": ("Baldwin Insurance", "Financials", 110_000_000.0, 41.00, 34.00, 40.50),
            "RYTM": ("Rhythm Pharma", "Health Care", 69_046_050.0, 120.23, 92.00, 118.00),
        }
        if symbol in curated_map:
            name, sec, sh, plive, punaf, plow = curated_map[symbol]
            return {
                "shortName": name,
                "country": "United States",
                "exchange": "NMS",
                "quoteType": "EQUITY",
                "sector": sec,
                "sharesOutstanding": sh,
                "regularMarketPrice": plive,
                "previousClose": punaf,
                "regularMarketPreviousClose": punaf,
                "bid": round(plive - 0.02, 2),
                "ask": round(plive + 0.02, 2),
                "bidSize": 5000,
                "askSize": 5000,
                "dayLow": plow,
            }
        return {}

    def get_history(
        self,
        symbol: str,
        *,
        period: str = "1mo",
        interval: str = "1d",
        prepost: bool = False,
    ) -> list[dict[str, Any]]:
        if symbol in {"XLK", "XLV", "XLF", "XLB", "XLC", "SPY"}:
            return [
                {"date": "2026-12-05", "close": 100.0, "volume": 1_000_000},
                {"date": "2026-12-06", "close": 100.0, "volume": 1_000_000},
            ]
        hist_map = {
            "ASH": (66.0, 74.50, 73.20, 1_500_000),
            "INSM": (165.0, 169.00, 168.00, 2_000_000),
            "BWIN": (34.0, 41.00, 40.50, 1_500_000),
            "RYTM": (92.0, 120.23, 118.00, 1_000_000),
        }
        if symbol in hist_map:
            prev_c, live_c, low_c, vol = hist_map[symbol]
            return [
                {"date": "2026-12-05", "close": prev_c, "low": prev_c * 0.99, "volume": vol},
                {"date": "2026-12-06", "close": live_c, "low": low_c, "volume": vol},
            ]
        return [
            {"date": "2026-12-05", "close": 9.5, "low": 9.4, "volume": 5_000_000},
            {"date": "2026-12-06", "close": 10.5, "low": 10.2, "volume": 5_000_000},
        ]


@pytest.fixture(autouse=True)
def _isolated_api_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    clear_config_caches()
    db_file = tmp_path / "m4_api_test.db"
    monkeypatch.setenv("ARB_CANNON_DB_PATH", str(db_file))
    monkeypatch.setenv("SEC_USER_AGENT", "ArbCannonTestSuite test@example.com")
    dispose_engines()
    init_db(db_file)
    yield db_file
    dispose_engines()
    clear_config_caches()


@pytest.fixture()
def stub_transport() -> _StubTransport:
    return _StubTransport()


@pytest.fixture()
def stub_yf() -> _StubYFinanceProvider:
    return _StubYFinanceProvider()


@pytest.fixture()
def client(
    _isolated_api_env: Path,
    stub_transport: _StubTransport,
    stub_yf: _StubYFinanceProvider,
) -> Iterator[TestClient]:
    sec_client = SecEdgarClient(
        transport=stub_transport,
        db_path=_isolated_api_env,
        offline_only=False,
    )
    macro_collector = MacroMarketCollector(
        transport=stub_transport,
        yf_provider=stub_yf,
        db_path=_isolated_api_env,
        offline_only=False,
    )
    wire_collector = WireIngestCollector(
        transport=stub_transport,
        fx_collector=macro_collector,
        db_path=_isolated_api_env,
        offline_only=False,
    )
    app = create_app(
        db_path=_isolated_api_env,
        sec_client=sec_client,
        macro_collector=macro_collector,
        wire_collector=wire_collector,
        offline_only=False,
    )
    with TestClient(app) as tc:
        yield tc


# ---------------------------------------------------------------------------
# Group A — 3-Layer GOOG / GOOGL Hard Compliance Block
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_ticker",
    [
        "GOOG",
        "GOOGL",
        "goog",
        " googl ",
        "GOOG\n",
        "$GOOG",
        "$googl",
        "NASDAQ:GOOG",
        "NYSE:GOOGL",
        "GOOGL.US",
        "GOOG-US",
        "GOOG/A",
        "GOOG^A",
        "GOOG\u200b",
    ],
)
def test_http_422_goog_googl_blocked_on_all_post_and_query_endpoints(
    client: TestClient,
    _isolated_api_env: Path,
    bad_ticker: str,
) -> None:
    r1 = client.post(
        "/api/forensics/calculate",
        json={"ticker": bad_ticker, "headline_amount_usd": 1e9, "quote_basis": "EQV_USD"},
    )
    assert r1.status_code == 422

    ptc = _seed_control_request("PTC")
    ptc["ticker"] = bad_ticker
    ptc["forensics"]["ticker"] = bad_ticker
    r2 = client.post("/api/scoops/evaluate", json=ptc)
    assert r2.status_code == 422

    r3 = client.post(
        "/api/positions/open",
        json={
            "ticker": bad_ticker,
            "track": "TRACK_2A",
            "l1_price": 100.0,
            "l2_price": 98.7,
            "l3_price": 97.1,
            "c_max_usd": 190_000.0,
        },
    )
    assert r3.status_code == 422

    r4 = client.post("/api/wire/poll", json={"ticker_filter": bad_ticker})
    assert r4.status_code == 422

    r5 = client.get("/api/deals", params={"ticker": bad_ticker})
    assert r5.status_code == 422

    with session_scope(_isolated_api_env) as session:
        assert session.query(Deal).count() == 0
        assert session.query(SecForensics).count() == 0
        assert session.query(ActivePosition).count() == 0
        assert session.query(ExecutionEvent).count() == 0
        assert session.query(BacktestLedger).count() == 0


def test_http_422_goog_googl_text_field_smuggling_and_nonfinite_rejection(
    client: TestClient,
) -> None:
    ptc = _seed_control_request("PTC")
    for field_path, val in (
        ("headline", "Alphabet ($GOOG) eyeing PTC"),
        ("acquirer_name", "Alphabet GOOG"),
        ("target_name", "PTC / GOOGL"),
        ("gics_sector", "Tech GOOG"),
        ("user_adverse_selection_rationale", "Checked GOOGL ask"),
    ):
        tampered = copy.deepcopy(ptc)
        if field_path == "headline":
            tampered["wire"]["headline"] = val
        elif field_path == "user_adverse_selection_rationale":
            tampered["track_input"]["user_adverse_selection_rationale"] = val
        else:
            tampered[field_path] = val
        assert client.post("/api/scoops/evaluate", json=tampered).status_code == 422

    assert (
        client.post(
            "/api/scoops/evaluate",
            json={"ticker": "PTC", "headline": "PTC buyout talks", "raw_text": "NYSE:GOOGL rumor"},
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/api/positions/open",
            json={"ticker": "PTC", "acquirer_name": "Alphabet ($GOOG)", "gics_sector": "IT"},
        ).status_code
        == 422
    )
    assert client.post("/api/wire/poll", json={"query": "GOOGL acquisition"}).status_code == 422
    assert client.post("/api/backtest/run", json={"run_id": "run_GOOG_test"}).status_code == 422
    assert client.get("/api/deals/GOOG").status_code == 422

    # Open clean PTC position then test smuggling via fill/exclusivity/close notes
    opened = client.post(
        "/api/positions/open",
        json={"ticker": "PTC", "track": "TRACK_2A", "gics_sector": "IT", "acquirer_name": "Autodesk"},
    )
    assert opened.status_code == 200
    pos_id = opened.json()["position_id"]

    assert (
        client.post(
            f"/api/positions/{pos_id}/fill",
            json={"tranche": "L1", "price": 170.0, "shares": 100, "notes": "Hedge via $GOOG"},
        ).status_code
        == 422
    )
    assert (
        client.post(
            f"/api/positions/{pos_id}/exclusivity",
            json={"exclusivity_pr_confirmed": True, "notes": "Compare GOOGL"},
        ).status_code
        == 422
    )
    assert (
        client.post(
            f"/api/positions/{pos_id}/close",
            json={"status": "CLOSED", "notes": "Closed after GOOG rumor"},
        ).status_code
        == 422
    )

    # Non-finite NaN / Infinity string rejection
    assert (
        client.post(
            "/api/forensics/calculate",
            json={"ticker": "PTC", "p_raw_per_share": "NaN"},
        ).status_code
        == 422
    )


def test_sqlite_check_and_pydantic_alignment(_isolated_api_env: Path) -> None:
    rules = get_rules()
    assert set(rules.compliance.blocked_tickers) >= {"GOOG", "GOOGL"}
    assert rules.compliance.zero_auto_trade is True
    assert rules.compliance.hitl_only is True

    for bad in ("GOOG", "GOOGL", " googl ", "$GOOG", "NASDAQ:GOOG"):
        with pytest.raises(ComplianceBlockError):
            validate_ticker_allowed(bad)
        with pytest.raises(ValidationError):
            SecForensicsInput(ticker=bad, n_basic=1_000_000.0)
        with pytest.raises(ValidationError):
            OpenPositionSummary(position_id="p1", ticker=bad, allocated_usd=1000.0)

    ptc = _seed_control_request("PTC")
    ptc["ticker"] = "GOOG"
    with pytest.raises(ValidationError):
        DealEvaluationRequest.model_validate(ptc)

    conn = get_raw_connection(_isolated_api_env)
    try:
        evasion_variants = ("GOOG", "googl", "$GOOG", "NYSE:GOOGL", "GOOG\u200b", "GOOG\x00")
        for idx, bad in enumerate(evasion_variants):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO deals (deal_id, ticker) VALUES (?, ?)",
                    (f"bad_d_{idx}", bad),
                )
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO sec_forensics (ticker) VALUES (?)",
                    (bad,),
                )
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO active_positions (position_id, ticker) VALUES (?, ?)",
                    (f"bad_p_{idx}", bad),
                )
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO execution_events (ticker) VALUES (?)",
                    (bad,),
                )
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO backtest_ledger (ticker) VALUES (?)",
                    (bad,),
                )
        # UPDATE constraint check
        conn.execute("INSERT INTO deals (deal_id, ticker) VALUES ('ok_d', 'PTC')")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE deals SET ticker = 'GOOGL' WHERE deal_id = 'ok_d'")
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Group B — Non-False-Positive Guarantees ("Google", "GOGO", "GOOGOL")
# ---------------------------------------------------------------------------


def test_non_false_positive_google_and_gogo_allowed_across_api_and_db(
    client: TestClient,
    _isolated_api_env: Path,
) -> None:
    r_gogo = client.post("/api/forensics/calculate", json={"ticker": "GOGO", "p_raw_per_share": 12.0})
    assert r_gogo.status_code == 200
    assert r_gogo.json()["ticker"] == "GOGO"

    r_googol = client.post("/api/forensics/calculate", json={"ticker": "GOOGOL", "p_raw_per_share": 15.0})
    assert r_googol.status_code == 200
    assert r_googol.json()["ticker"] == "GOOGOL"

    ptc = _seed_control_request("PTC")
    ptc["deal_id"] = "live_ptc_google_comp"
    ptc["wire"]["headline"] = "Autodesk in advanced talks to acquire PTC after Google Cloud deal"
    ptc["wire"]["scoop_text"] = "GOGO and GOOGLE mentioned as enterprise cloud comps."
    r_eval = client.post("/api/scoops/evaluate", json=ptc)
    assert r_eval.status_code == 200
    assert r_eval.json()["gate_status"] == "PASS"

    r_open = client.post(
        "/api/positions/open",
        json={
            "ticker": "GOGO",
            "track": "TRACK_2A",
            "gics_sector": "Communication Services",
            "acquirer_name": "Google Cloud Ventures",
            "l1_price": 11.2,
        },
    )
    assert r_open.status_code == 200
    assert r_open.json()["ticker"] == "GOGO"

    conn = get_raw_connection(_isolated_api_env)
    try:
        conn.execute("INSERT INTO deals (deal_id, ticker) VALUES ('ok_gogo', 'GOGO')")
        conn.execute("INSERT INTO deals (deal_id, ticker) VALUES ('ok_googol', 'GOOGOL')")
        conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Group C — UI, Health, Macro, Wire, & Forensics Endpoints
# ---------------------------------------------------------------------------


def test_ui_static_and_health_endpoints(client: TestClient) -> None:
    html_res = client.get("/")
    assert html_res.status_code == 200
    assert "text/html" in html_res.headers["content-type"]
    html = html_res.text
    assert "https://" not in html
    assert "$380,000" in html
    assert "SGOV" in html
    assert "ZERO AUTO-TRADE" in html
    assert "GOOG/GOOGL" in html
    assert "/static/app.js" in html
    assert "Tab 1" in html and "Tab 2" in html and "Tab 3" in html

    js_res = client.get("/static/app.js")
    assert js_res.status_code == 200
    assert len(js_res.text) > 1000

    h_res = client.get("/api/health")
    assert h_res.status_code == 200
    h = h_res.json()
    assert h["zero_auto_trade"] is True
    assert h["hitl_only"] is True
    assert h["port"] == 8088
    assert h["db_journal_mode"] == "wal"
    assert set(h["blocked_tickers"]) >= {"GOOG", "GOOGL"}


def test_macro_get_and_refresh_normal_and_stress_breaker(
    client: TestClient,
    stub_yf: _StubYFinanceProvider,
    stub_transport: _StubTransport,
    _isolated_api_env: Path,
) -> None:
    r_norm = client.get("/api/macro")
    assert r_norm.status_code == 200
    m0 = r_norm.json()
    assert m0["stress_active"] is False
    assert m0["c_max_usd"] == pytest.approx(190_000.0)
    assert m0["delta_d_stress"] == pytest.approx(0.0)
    assert m0["zero_auto_trade"] is True

    stub_yf.vix_value = 31.0
    stub_transport.stressed_hy_oas = True
    r_stress = client.post("/api/macro/refresh", json={"force_refresh": True})
    assert r_stress.status_code == 200
    m1 = r_stress.json()
    assert m1["stress_active"] is True
    assert m1["vix"] == pytest.approx(31.0)
    assert m1["hy_oas_5d_chg_bps"] == pytest.approx(75.0)
    assert m1["c_max_usd"] == pytest.approx(95_000.0)
    assert m1["max_concurrent_positions"] == 1
    assert m1["delta_d_stress"] == pytest.approx(0.0150)

    with session_scope(_isolated_api_env) as session:
        latest = session.query(MacroSnapshot).order_by(MacroSnapshot.snapshot_id.desc()).first()
        assert latest is not None
        assert latest.stress_active is True
        assert latest.c_max_usd == pytest.approx(95_000.0)


def test_wire_poll_filters_goog_handles_403_and_serves_get_wire(client: TestClient) -> None:
    r_poll = client.post("/api/wire/poll", json={"ma_only": False, "force_refresh": True})
    assert r_poll.status_code == 200
    data = r_poll.json()
    statuses = {s["feed_name"]: s for s in data["feed_statuses"]}
    assert statuses["prnewswire"]["status"] == "OK"
    assert statuses["prnewswire"]["filtered_blocked_count"] >= 1
    assert statuses["globenewswire"]["status"] == "BLOCKED_403"

    titles = [it["title"] for it in data["items"]]
    assert any("Autodesk in advanced talks to acquire PTC" in t for t in titles)
    assert any("Google Cloud expands AI partnership" in t for t in titles)
    assert not any("Alphabet ($GOOG)" in t for t in titles)

    r_get = client.get("/api/wire")
    assert r_get.status_code == 200
    serialized = json.dumps(r_get.json())
    assert scan_text_for_blocked_tickers(serialized) == []
    assert not any("Alphabet" in it["title"] for it in r_get.json()["items"])


def test_forensics_calculate_float_strip_makewhole_and_dual_matrix(client: TestClient) -> None:
    r_gpn = client.post(
        "/api/forensics/calculate",
        json={"ticker": "GPN", "quote_basis": "PER_SHARE", "p_raw_per_share": 115.0},
    )
    assert r_gpn.status_code == 200
    gpn_f = r_gpn.json()["forensics_result"]
    assert gpn_f["c_settlement_float"] == pytest.approx(4_280_900_000.0, abs=1.0)
    assert gpn_f["c_unrestricted_corp"] == pytest.approx(1_289_361_000.0, abs=1.0)
    assert gpn_f["nd_strict"] == pytest.approx(20_622_976_000.0, rel=1e-6)

    r_bwin = client.post(
        "/api/forensics/calculate",
        json={"ticker": "BWIN", "quote_basis": "PER_SHARE", "p_raw_per_share": 46.50},
    )
    assert r_bwin.status_code == 200
    bwin_f = r_bwin.json()["forensics_result"]
    assert bwin_f["makewhole_guard_applied"] is True
    assert bwin_f["n_makewhole_buf"] > 0.0

    r_bmbl = client.post(
        "/api/forensics/calculate",
        json={
            "ticker": "BMBL",
            "quote_basis": "EQV_USD",
            "headline_amount_usd": 1_500_000_000.0,
            "misread_type": "EV_VS_EQV",
        },
    )
    assert r_bmbl.status_code == 200
    bmbl_f = r_bmbl.json()["forensics_result"]
    assert bmbl_f["p_if_eqv"] > bmbl_f["p_if_ev"]
    assert bmbl_f["misread_flag"] == MisreadFlag.ACCOUNTING_MISREAD_OPPORTUNITY.value

    r_ash = client.post(
        "/api/forensics/calculate",
        json={"ticker": "ASH", "quote_basis": "AMBIGUOUS_USD", "headline_amount_usd": 4_000_000_000.0},
    )
    assert r_ash.status_code == 200
    ash_f = r_ash.json()["forensics_result"]
    assert ash_f["p_if_ev"] < ash_f["m0_per_dil_share"]
    assert ash_f["selected_anchor_basis"] == "EQV"
    assert ash_f["misread_flag"] == MisreadFlag.ACCOUNTING_MISREAD_OPPORTUNITY.value


# ---------------------------------------------------------------------------
# Group D — Scoop Evaluation, Deals Ledger, Lifecycle & 17-Deal Backtest
# ---------------------------------------------------------------------------


def test_scoops_evaluate_seven_control_archetypes_and_dec6_confirmation(
    client: TestClient,
) -> None:
    ptc = _seed_control_request("PTC")
    r_ptc = client.post("/api/scoops/evaluate", json=ptc)
    assert r_ptc.status_code == 200
    d_ptc = r_ptc.json()
    assert d_ptc["gate_status"] == GateStatus.PASS.value
    assert d_ptc["track"] == "TRACK_2C"
    assert d_ptc["p_star_l1"] == pytest.approx(0.58, abs=1e-6)
    assert d_ptc["dec6_guard"]["warning_triggered"] is False
    assert "ZERO AUTO-TRADE" in d_ptc["hitl_ticket_text"]

    # SGRY unconfirmed in post-Dec 6 21:00-04:00 ET SIP window -> WARNING_ACK_REQUIRED
    sgry_unconf = _seed_control_request("SGRY")
    sgry_unconf["deal_id"] = "live_sgry_unconf"
    sgry_unconf["track_input"]["user_adverse_selection_confirmed"] = False
    sgry_unconf["track_input"]["user_adverse_selection_rationale"] = None
    r_sgry1 = client.post("/api/scoops/evaluate", json=sgry_unconf)
    assert r_sgry1.status_code == 200
    d_s1 = r_sgry1.json()
    assert d_s1["dec6_guard"]["warning_triggered"] is True
    assert d_s1["dec6_guard"]["warning_code"] == "HIGH_HFT_ADVERSE_SELECTION_WARNING"
    assert d_s1["dec6_guard"]["blocks_ticket_finalization"] is True
    assert d_s1["gate_status"] == GateStatus.WARNING_ACK_REQUIRED.value
    assert d_s1["outcome_status"] == OutcomeStatus.WARNING_UNCONFIRMED.value

    # SGRY confirmed with >=10 char rationale -> PASS
    sgry_conf = _seed_control_request("SGRY")
    sgry_conf["deal_id"] = "live_sgry_conf"
    r_sgry2 = client.post("/api/scoops/evaluate", json=sgry_conf)
    assert r_sgry2.status_code == 200
    d_s2 = r_sgry2.json()
    assert d_s2["gate_status"] == GateStatus.PASS.value
    assert d_s2["outcome_status"] == OutcomeStatus.ACTIONABLE.value
    assert d_s2["dec6_guard"]["blocks_ticket_finalization"] is False

    r_bmbl = client.post("/api/scoops/evaluate", json=_seed_control_request("BMBL"))
    assert r_bmbl.status_code == 200
    assert r_bmbl.json()["gate_status"] == GateStatus.PASS.value
    assert r_bmbl.json()["misread_type"] == MisreadType.EV_VS_EQV.value
    assert r_bmbl.json()["forensics_result"]["misread_flag"] == MisreadFlag.ACCOUNTING_MISREAD_OPPORTUNITY.value

    r_gpn = client.post("/api/scoops/evaluate", json=_seed_control_request("GPN"))
    assert r_gpn.status_code == 200
    assert r_gpn.json()["gate_status"] == GateStatus.REJECTED.value
    assert r_gpn.json()["rejection_code"] == "G2A_UNCOMMITTED_LBO_DEBT"
    assert r_gpn.json()["forensics_result"]["c_settlement_float"] == pytest.approx(4_280_900_000.0, abs=1.0)

    r_ash = client.post("/api/scoops/evaluate", json=_seed_control_request("ASH"))
    assert r_ash.status_code == 200
    assert r_ash.json()["gate_status"] == GateStatus.SKIPPED_MARKET_LOW.value
    assert r_ash.json()["outcome_status"] == OutcomeStatus.SKIPPED.value
    assert r_ash.json()["rejection_code"] == "G5C_L1_BELOW_MARKET_LOW"

    r_insm = client.post("/api/scoops/evaluate", json=_seed_control_request("INSM"))
    assert r_insm.status_code == 200
    assert r_insm.json()["gate_status"] == GateStatus.PASS.value
    assert r_insm.json()["track"] == "TRACK_2B"
    assert r_insm.json()["clock_td"] == 8
    assert r_insm.json()["d_pin"] <= 0.0300 + 1e-9

    r_rytm = client.post("/api/scoops/evaluate", json=_seed_control_request("RYTM"))
    assert r_rytm.status_code == 200
    assert r_rytm.json()["gate_status"] == GateStatus.REJECTED.value
    assert r_rytm.json()["rejection_code"] == "G1_BLOCKED_SOURCE"

    r_deals = client.get("/api/deals")
    assert r_deals.status_code == 200
    deals_data = r_deals.json()
    assert deals_data["total_count"] == 8

    r_detail = client.get(f"/api/deals/{d_ptc['deal_id']}")
    assert r_detail.status_code == 200
    assert r_detail.json()["deal"]["ticker"] == "PTC"

    assert client.get("/api/deals/nonexistent_deal_id").status_code == 404


def test_positions_lifecycle_concurrency_velocity_breaker_exclusivity_8k_exit(
    client: TestClient,
    _isolated_api_env: Path,
) -> None:
    # Seed actionable PTC & BWIN & BMBL deals first
    for tkr in ("PTC", "BWIN", "BMBL"):
        res = client.post("/api/scoops/evaluate", json=_seed_control_request(tkr))
        assert res.status_code == 200 and res.json()["gate_status"] == "PASS"

    # Open PTC (TRACK_2C -> clock_days=2)
    r_open_ptc = client.post("/api/positions/open", json={"deal_id": "ctrl_2026_ptc"})
    assert r_open_ptc.status_code == 200
    ptc_pos = r_open_ptc.json()
    ptc_id = ptc_pos["position_id"]
    assert ptc_pos["clock_days"] == 2
    assert ptc_pos["status"] == "OPEN"

    # Concurrency conflicts
    assert client.post("/api/positions/open", json={"ticker": "PTC", "gics_sector": "Energy", "acquirer_name": "Other"}).status_code == 409
    assert client.post("/api/positions/open", json={"ticker": "BILL", "gics_sector": "Information Technology", "acquirer_name": "H&F"}).status_code == 409
    assert client.post("/api/positions/open", json={"ticker": "ZS", "gics_sector": "Energy", "acquirer_name": "Autodesk"}).status_code == 409

    # Open 2nd position BWIN (TRACK_2A, Financials, WTW -> $380k total)
    r_open_bwin = client.post("/api/positions/open", json={"deal_id": "ctrl_2026_bwin"})
    assert r_open_bwin.status_code == 200
    bwin_pos = r_open_bwin.json()
    bwin_id = bwin_pos["position_id"]
    assert bwin_pos["clock_days"] == 5

    # 3rd position BMBL blocked by concurrency cap / sleeve capacity
    assert client.post("/api/positions/open", json={"deal_id": "ctrl_2026_bmbl"}).status_code == 409

    # Exclusivity T_5 -> T_8 on BWIN; reject repeat & Track 2C PTC
    r_ext = client.post(f"/api/positions/{bwin_id}/exclusivity", json={"exclusivity_pr_confirmed": True})
    assert r_ext.status_code == 200
    assert r_ext.json()["clock_days"] == 8
    assert r_ext.json()["exclusivity_extended"] is True
    assert client.post(f"/api/positions/{bwin_id}/exclusivity", json={"exclusivity_pr_confirmed": True}).status_code == 409
    assert client.post(f"/api/positions/{ptc_id}/exclusivity", json={"exclusivity_pr_confirmed": True}).status_code == 409

    # Velocity breaker < 120s on PTC pauses L3
    r_l1 = client.post(
        f"/api/positions/{ptc_id}/fill",
        json={"tranche": "L1", "price": 180.0, "shares": 527, "filled_at_utc": "2026-12-07T14:00:00Z"},
    )
    assert r_l1.status_code == 200
    assert r_l1.json()["velocity_breaker_paused"] is False

    r_l2 = client.post(
        f"/api/positions/{ptc_id}/fill",
        json={"tranche": "L2", "price": 177.5, "shares": 321, "filled_at_utc": "2026-12-07T14:00:45Z"},
    )
    assert r_l2.status_code == 200
    assert r_l2.json()["velocity_breaker_paused"] is True
    assert any(ev["event_type"] == "VELOCITY_BREAKER_TRIGGERED" for ev in r_l2.json()["execution_events"])

    # L3 blocked without override
    assert (
        client.post(
            f"/api/positions/{ptc_id}/fill",
            json={"tranche": "L3", "price": 174.5, "shares": 217, "filled_at_utc": "2026-12-07T14:01:30Z"},
        ).status_code
        == 409
    )

    # >= 120s separation on BWIN keeps L3 open
    assert (
        client.post(
            f"/api/positions/{bwin_id}/fill",
            json={"tranche": "L1", "price": 40.0, "shares": 2375, "filled_at_utc": "2026-12-07T14:00:00Z"},
        ).status_code
        == 200
    )
    r_bwin_l2 = client.post(
        f"/api/positions/{bwin_id}/fill",
        json={"tranche": "L2", "price": 39.5, "shares": 1443, "filled_at_utc": "2026-12-07T14:03:00Z"},
    )
    assert r_bwin_l2.status_code == 200
    assert r_bwin_l2.json()["velocity_breaker_paused"] is False
    assert (
        client.post(
            f"/api/positions/{bwin_id}/fill",
            json={"tranche": "L3", "price": 38.8, "shares": 979, "filled_at_utc": "2026-12-07T14:05:00Z"},
        ).status_code
        == 200
    )

    # Poll 8-K Item 1.01 on PTC -> detects 8-K from StubTransport & emits Post-8-K 48h Exit Ticket
    r_8k = client.post(
        f"/api/positions/{ptc_id}/poll-8k",
        json={"force_refresh": True, "p_8k_override": 205.00, "d_pin_actual_override": 0.0447},
    )
    assert r_8k.status_code == 200
    d_8k = r_8k.json()
    assert d_8k["status_8k"]["has_item_1_01"] is True
    ticket = d_8k["exit_ticket"]
    assert ticket is not None
    assert ticket["half_1_price"] == pytest.approx(205.00 * (1.0 - 0.0447), rel=1e-6)
    assert ticket["half_2_price"] == pytest.approx(min(205.00, 205.00 * (1.0 - 0.0447 + 0.0035)), rel=1e-6)
    assert "15:50" in ticket["mandatory_walkdown_et_label"]
    assert "T_8K+1" in ticket["mandatory_walkdown_et_label"]
    assert "ZERO AUTO-TRADE" in ticket["hitl_ticket_text"]

    # GET /api/positions reflects persisted state
    r_pos_list = client.get("/api/positions")
    assert r_pos_list.status_code == 200
    assert r_pos_list.json()["sleeve_summary"]["open_count"] == 2

    # Close PTC frees slot for BMBL
    r_close = client.post(f"/api/positions/{ptc_id}/close", json={"exit_price": 196.20, "status": "CLOSED"})
    assert r_close.status_code == 200
    assert r_close.json()["status"] == "CLOSED"

    r_open_bmbl = client.post("/api/positions/open", json={"deal_id": "ctrl_2026_bmbl"})
    assert r_open_bmbl.status_code == 200


def test_backtest_endpoints_return_full_17_deal_scorecard(
    client: TestClient,
    _isolated_api_env: Path,
) -> None:
    r_get = client.get("/api/backtest/control-universe")
    assert r_get.status_code == 200
    sc = r_get.json()
    assert sc["summary"]["total_deals"] == 17
    assert sc["summary"]["actionable_count"] == 6
    assert sc["summary"]["filled_count"] == 6
    assert sc["summary"]["skipped_count"] == 1
    assert sc["summary"]["rejected_count"] == 10
    assert sc["summary"]["oos_hit_rate_traded"] == pytest.approx(5.0 / 6.0, abs=1e-6)
    assert sc["summary"]["zero_auto_trade"] is True
    assert {r["ticker"] for r in sc["rows"]} == EXPECTED_17_TICKERS

    r_post = client.post(
        "/api/backtest/run",
        json={"run_id": "api_e2e_run", "persist": True, "include_live_deals": False},
    )
    assert r_post.status_code == 200
    assert r_post.json()["summary"]["persisted_to_db"] is True

    with session_scope(_isolated_api_env) as session:
        count = session.query(BacktestLedger).filter(BacktestLedger.run_id == "api_e2e_run").count()
        assert count == 17


# ---------------------------------------------------------------------------
# Group E — Zero Brokerage / Zero Auto-Trade Architecture Verification
# ---------------------------------------------------------------------------


def test_zero_auto_trade_routes_and_static_ast_scan(client: TestClient) -> None:
    forbidden_route_tokens = (
        "broker",
        "alpaca",
        "ibkr",
        "schwab",
        "etrade",
        "fidelity",
        "robinhood",
        "tradier",
        "submit_order",
        "place_order",
        "execute_order",
        "auto_trade",
        "send_order",
        "cancel_order",
        "order/submit",
    )
    openapi = client.app.openapi()
    for path, methods in openapi.get("paths", {}).items():
        lower_path = path.lower()
        for tok in forbidden_route_tokens:
            assert tok not in lower_path, f"Forbidden brokerage/auto-trade path token {tok!r} in {path}"
        for spec in methods.values():
            op_id = str(spec.get("operationId", "")).lower()
            for tok in forbidden_route_tokens:
                assert tok not in op_id, f"Forbidden operationId token {tok!r} in {op_id}"

    forbidden_imports = {
        "alpaca",
        "alpaca_trade_api",
        "ib_insync",
        "ibapi",
        "schwab",
        "tda",
        "robin_stocks",
        "tradier",
        "ccxt",
        "webull",
        "pyetrade",
    }
    src_root = Path(__file__).resolve().parents[1] / "src" / "arb_cannon"
    py_files = list(src_root.rglob("*.py"))
    assert len(py_files) >= 8
    for py_file in py_files:
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0].lower()
                    assert top not in forbidden_imports, f"Forbidden import {alias.name} in {py_file}"
            elif isinstance(node, ast.ImportFrom) and node.module:
                top = node.module.split(".")[0].lower()
                assert top not in forbidden_imports, f"Forbidden import {node.module} in {py_file}"


# ---------------------------------------------------------------------------
# Group F — M4 R2 Regression Tests (All 7 Gate Findings & UI Contract)
# ---------------------------------------------------------------------------


def test_open_position_enforces_effective_cmax_normal_stress_and_clean_nw(
    client: TestClient,
    stub_yf: _StubYFinanceProvider,
    stub_transport: _StubTransport,
) -> None:
    # Normal mode: effective C_max = $190,000
    r_over_350 = client.post(
        "/api/positions/open",
        json={
            "ticker": "PTC",
            "track": "TRACK_2A",
            "gics_sector": "Information Technology",
            "acquirer_name": "Autodesk",
            "c_max_usd": 350_000.0,
        },
    )
    assert r_over_350.status_code == 409
    assert "C_MAX_EXCEEDS_EFFECTIVE_CAP" in r_over_350.json()["detail"]["rejection_codes"]

    r_over_190k = client.post(
        "/api/positions/open",
        json={
            "ticker": "PTC",
            "track": "TRACK_2A",
            "gics_sector": "Information Technology",
            "acquirer_name": "Autodesk",
            "c_max_usd": 190_001.0,
        },
    )
    assert r_over_190k.status_code == 409
    assert client.get("/api/positions").json()["sleeve_summary"]["open_count"] == 0

    # Macro stress mode: VIX > 28 and HY OAS widening > +50 bps halves C_max to $95,000
    stub_yf.vix_value = 31.0
    stub_transport.stressed_hy_oas = True
    r_macro = client.post("/api/macro/refresh", json={"force_refresh": True})
    assert r_macro.status_code == 200
    assert r_macro.json()["c_max_usd"] == pytest.approx(95_000.0)

    for bad_cap in (150_000.0, 190_000.0):
        r_stress_over = client.post(
            "/api/positions/open",
            json={
                "ticker": "PTC",
                "track": "TRACK_2A",
                "gics_sector": "Information Technology",
                "acquirer_name": "Autodesk",
                "c_max_usd": bad_cap,
            },
        )
        assert r_stress_over.status_code == 409
        assert "C_MAX_EXCEEDS_EFFECTIVE_CAP" in r_stress_over.json()["detail"]["rejection_codes"]

    r_stress_ok = client.post(
        "/api/positions/open",
        json={
            "ticker": "PTC",
            "track": "TRACK_2A",
            "gics_sector": "Information Technology",
            "acquirer_name": "Autodesk",
            "c_max_usd": 95_000.0,
        },
    )
    assert r_stress_ok.status_code == 200
    assert r_stress_ok.json()["c_max_usd"] == pytest.approx(95_000.0)
    assert client.post(
        f"/api/positions/{r_stress_ok.json()['position_id']}/close",
        json={"status": "CLOSED"},
    ).status_code == 200

    # Reset macro stress back to normal
    stub_yf.vix_value = 18.5
    stub_transport.stressed_hy_oas = False
    assert client.post("/api/macro/refresh", json={"force_refresh": True}).status_code == 200

    # Clean NW 5% cap ($2,000,000 * 5% = $100,000)
    r_nw_over = client.post(
        "/api/positions/open",
        json={
            "ticker": "PTC",
            "track": "TRACK_2A",
            "gics_sector": "Information Technology",
            "acquirer_name": "Autodesk",
            "clean_nw_usd": 2_000_000.0,
            "c_max_usd": 150_000.0,
        },
    )
    assert r_nw_over.status_code == 409
    assert "C_MAX_EXCEEDS_EFFECTIVE_CAP" in r_nw_over.json()["detail"]["rejection_codes"]

    r_nw_ok = client.post(
        "/api/positions/open",
        json={
            "ticker": "PTC",
            "track": "TRACK_2A",
            "gics_sector": "Information Technology",
            "acquirer_name": "Autodesk",
            "clean_nw_usd": 2_000_000.0,
        },
    )
    assert r_nw_ok.status_code == 200
    assert r_nw_ok.json()["c_max_usd"] == pytest.approx(100_000.0)


def test_poll_8k_repeated_unchanged_filing_is_idempotent(
    client: TestClient,
    _isolated_api_env: Path,
) -> None:
    r_open = client.post(
        "/api/positions/open",
        json={
            "ticker": "PTC",
            "track": "TRACK_2C",
            "gics_sector": "Information Technology",
            "acquirer_name": "Autodesk",
            "l1_price": 172.0,
        },
    )
    assert r_open.status_code == 200
    pos_id = r_open.json()["position_id"]

    payload = {
        "force_refresh": True,
        "p_8k_override": 205.00,
        "d_pin_actual_override": 0.0447,
        "da_detected_at_utc": "2026-12-07T13:30:00Z",
    }
    r1 = client.post(f"/api/positions/{pos_id}/poll-8k", json=payload)
    r2 = client.post(f"/api/positions/{pos_id}/poll-8k", json=payload)
    # Follow-up 60s UI auto-poll with {force_refresh: true} and no overrides
    r3 = client.post(f"/api/positions/{pos_id}/poll-8k", json={"force_refresh": True})

    for resp in (r1, r2, r3):
        assert resp.status_code == 200
        data = resp.json()
        assert data["status_8k"]["has_item_1_01"] is True
        assert data["exit_ticket"] is not None
        assert data["position"]["p_8k"] == pytest.approx(205.00, abs=1e-6)
        assert data["position"]["d_pin_actual"] == pytest.approx(0.0447, abs=1e-6)

    da_events = [
        ev
        for ev in r3.json()["position"]["execution_events"]
        if ev["event_type"] == "DA_8K_ITEM_1_01_DETECTED"
    ]
    assert len(da_events) == 1

    with session_scope(_isolated_api_env) as session:
        count = (
            session.query(ExecutionEvent)
            .filter(
                ExecutionEvent.position_id == pos_id,
                ExecutionEvent.event_type == "DA_8K_ITEM_1_01_DETECTED",
            )
            .count()
        )
        assert count == 1


def test_sec_forensics_override_and_path_params_reject_goog_googl_422(
    client: TestClient,
) -> None:
    for ov in (
        {"cik": "0001-GOOG-01"},
        {"filing_form": "10-Q $GOOG"},
        {"filing_date": "2026-09-30 GOOGL"},
    ):
        r_ov = client.post(
            "/api/forensics/calculate",
            json={
                "ticker": "PTC",
                "p_raw_per_share": 205.0,
                "forensics_override": ov,
            },
        )
        assert r_ov.status_code == 422

    r_scoop_for = client.post(
        "/api/scoops/evaluate",
        json={
            "ticker": "PTC",
            "headline": "WSJ: Autodesk in advanced talks to acquire PTC for $205/sh",
            "forensics": {
                "ticker": "PTC",
                "n_basic": 100_000_000.0,
                "filing_form": "10-Q GOOGL",
            },
            "persist": False,
        },
    )
    assert r_scoop_for.status_code == 422

    for bad_deal_id in ("GOOG", "GOOGL", "live_GOOG_test"):
        assert client.get(f"/api/deals/{bad_deal_id}").status_code == 422

    assert (
        client.post(
            "/api/positions/GOOG/fill",
            json={"tranche": "L1", "price": 100.0, "shares": 10},
        ).status_code
        == 422
    )
    assert client.post("/api/positions/GOOGL/poll-8k", json={"force_refresh": False}).status_code == 422
    assert (
        client.post(
            "/api/positions/pos_GOOG_1/exclusivity",
            json={"exclusivity_pr_confirmed": True},
        ).status_code
        == 422
    )
    assert client.post("/api/positions/GOOGL/close", json={"status": "CLOSED"}).status_code == 422


def test_scoops_evaluate_whitespace_raw_text_fallback_and_empty_headline_422(
    client: TestClient,
) -> None:
    for ws in ("   ", "\n\n"):
        r_ok = client.post(
            "/api/scoops/evaluate",
            json={
                "ticker": "PTC",
                "raw_text": ws,
                "scoop_text": "WSJ: Autodesk in advanced talks to acquire PTC ($PTC) for $205/sh",
                "eval_timestamp_utc": "2026-10-05T15:00:00Z",
                "persist": False,
            },
        )
        assert r_ok.status_code == 200
        data = r_ok.json()
        assert data["ticker"] == "PTC"
        assert data["parsed_scoop"]["headline"].startswith("WSJ: Autodesk")

    for bad_payload in (
        {"ticker": "PTC", "headline": "   ", "raw_text": "   ", "scoop_text": "   "},
        {"ticker": "PTC", "headline": "", "raw_text": ""},
        {"ticker": "PTC", "headline": ""},
    ):
        assert client.post("/api/scoops/evaluate", json=bad_payload).status_code == 422


def test_bwin_headline_paste_solvency_and_offline_only_price_overrides(
    client: TestClient,
    tmp_path: Path,
) -> None:
    # BWIN headline paste ($48/sh + $1.41B ND_strict) passes Gate 3 & evaluates PASS
    r_bwin = client.post(
        "/api/scoops/evaluate",
        json={
            "headline": "WSJ: Merck in advanced talks to buy Biotech ($BWIN) for $48/sh",
            "eval_timestamp_utc": "2026-12-07T15:00:00Z",
            "persist": False,
        },
    )
    assert r_bwin.status_code == 200
    d_bwin = r_bwin.json()
    assert d_bwin["ticker"] == "BWIN"
    assert d_bwin["solvency_assumed_from_headline"] is True
    assert d_bwin["rejection_code"] != "G3_INSUFFICIENT_SOLVENCY"
    assert d_bwin["gate_status"] == GateStatus.PASS.value

    # SGRY ($25/sh) & ASH ($4.0B AMBIGUOUS_USD) also pass Gate 3 solvency check
    r_sgry = client.post(
        "/api/scoops/evaluate",
        json={
            "ticker": "SGRY",
            "headline": "Bloomberg: Bain Capital in buyout talks for Surgery Partners at $25/sh",
            "eval_timestamp_utc": "2026-12-07T02:15:00Z",
            "at_rule_6190_collar": True,
            "active_human_monitoring": True,
            "bid_ask_spread_pct_override": 0.003,
            "depth_within_50bps_usd_override": 55_000.0,
            "persist": False,
        },
    )
    assert r_sgry.status_code == 200
    assert r_sgry.json()["rejection_code"] != "G3_INSUFFICIENT_SOLVENCY"

    r_ash = client.post(
        "/api/scoops/evaluate",
        json={
            "ticker": "ASH",
            "headline": "Reuters: Arkema in advanced talks to acquire Ashland for $4.0 billion",
            "quote_basis_override": "AMBIGUOUS_USD",
            "headline_amount_usd_override": 4_000_000_000.0,
            "p_live_override": 74.50,
            "p_unaffected_override": 66.00,
            "p_session_low_override": 73.20,
            "duration_tier": "C",
            "eval_timestamp_utc": "2026-11-05T16:00:00Z",
            "persist": False,
        },
    )
    assert r_ash.status_code == 200
    assert r_ash.json()["gate_status"] == GateStatus.SKIPPED_MARKET_LOW.value
    assert r_ash.json()["rejection_code"] == "G5C_L1_BELOW_MARKET_LOW"

    # Explicit insufficient-cash solvency still rejects at Gate 3
    r_insuff = client.post(
        "/api/scoops/evaluate",
        json={
            "headline": "WSJ: SmallCo in advanced talks to buy Biotech ($BWIN) for $48/sh",
            "eval_timestamp_utc": "2026-12-07T15:00:00Z",
            "buyer_unrestricted_cash_usd": 500_000_000.0,
            "persist": False,
        },
    )
    assert r_insuff.status_code == 200
    assert r_insuff.json()["gate_status"] == GateStatus.REJECTED.value
    assert r_insuff.json()["rejection_code"] == "G3_INSUFFICIENT_SOLVENCY"

    # offline_only=True with BWIN (absent from CURATED_MARKET_TELEMETRY):
    # 503 without overrides, 200 PASS when p_live_override + p_unaffected_override supplied
    off_app = create_app(db_path=tmp_path / "offline_bwin.db", offline_only=True)
    with TestClient(off_app) as off_tc:
        r_503 = off_tc.post(
            "/api/scoops/evaluate",
            json={
                "headline": "WSJ: Merck in advanced talks to buy Biotech ($BWIN) for $48/sh",
                "eval_timestamp_utc": "2026-12-07T15:00:00Z",
                "persist": False,
            },
        )
        assert r_503.status_code == 503

        r_200 = off_tc.post(
            "/api/scoops/evaluate",
            json={
                "headline": "WSJ: Merck in advanced talks to buy Biotech ($BWIN) for $48/sh",
                "eval_timestamp_utc": "2026-12-07T15:00:00Z",
                "p_live_override": 41.0,
                "p_unaffected_override": 34.0,
                "p_session_low_override": 40.5,
                "bid_ask_spread_pct_override": 0.0022,
                "depth_within_50bps_usd_override": 95_000.0,
                "persist": False,
            },
        )
        assert r_200.status_code == 200
        d_200 = r_200.json()
        assert d_200["gate_status"] == GateStatus.PASS.value
        assert d_200["rejection_code"] is None


def test_scoops_evaluate_honors_spread_override_over_stale_or_inverted_yf_quotes(
    client: TestClient,
    stub_yf: _StubYFinanceProvider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    orig_get_info = stub_yf.get_ticker_info

    def _stale_get_info(symbol: str) -> dict[str, Any]:
        if symbol == "PTC":
            return {
                "shortName": "PTC Inc.",
                "country": "United States",
                "exchange": "NMS",
                "quoteType": "EQUITY",
                "sector": "Information Technology",
                "sharesOutstanding": 120_000_000.0,
                "regularMarketPrice": 172.80,
                "previousClose": 144.00,
                "regularMarketPreviousClose": 144.00,
                "bid": 159.0,
                "ask": 186.8,
                "bidSize": 5000,
                "askSize": 5000,
                "dayLow": 171.50,
            }
        if symbol == "QGEN":
            return {
                "shortName": "QIAGEN N.V.",
                "country": "United States",
                "exchange": "NYQ",
                "quoteType": "EQUITY",
                "sector": "Health Care",
                "sharesOutstanding": 225_000_000.0,
                "regularMarketPrice": 43.00,
                "previousClose": 39.00,
                "regularMarketPreviousClose": 39.00,
                "bid": 45.0,
                "ask": 42.0,
                "bidSize": 5000,
                "askSize": 5000,
                "dayLow": 42.80,
            }
        return orig_get_info(symbol)

    monkeypatch.setattr(stub_yf, "get_ticker_info", _stale_get_info)

    r_ptc = client.post(
        "/api/scoops/evaluate",
        json={
            "ticker": "PTC",
            "source_outlet": "FT",
            "headline": "FT: Autodesk in buyout talks for PTC at $205/sh as shares hit +20% overnight collar",
            "p_live_override": 172.80,
            "p_unaffected_override": 144.00,
            "p_session_low_override": 171.50,
            "bid_ask_spread_pct_override": 0.0025,
            "depth_within_50bps_usd_override": 120_000.0,
            "eval_timestamp_utc": "2026-10-05T00:15:00Z",
            "at_rule_6190_collar": True,
            "active_human_monitoring": True,
            "force_refresh": True,
            "persist": False,
        },
    )
    assert r_ptc.status_code == 200
    d_ptc = r_ptc.json()
    assert d_ptc["gate_status"] == GateStatus.PASS.value
    assert d_ptc["track"] == "TRACK_2C"
    g0_ptc = next(s for s in d_ptc["gate_steps"] if s["gate"] == "GATE_0")
    assert g0_ptc["passed"] is True
    assert g0_ptc["metrics"]["spread_pct"] == pytest.approx(0.0025, abs=1e-6)

    r_qgen = client.post(
        "/api/scoops/evaluate",
        json={
            "ticker": "QGEN",
            "source_outlet": "SIX_AD_HOC",
            "headline": "EQT in advanced buyout talks for QIAGEN at EUR 46.50/sh ($50.45/sh USD)",
            "p_raw_per_share_override": 50.45,
            "p_live_override": 43.00,
            "p_unaffected_override": 39.00,
            "p_session_low_override": 42.80,
            "bid_ask_spread_pct_override": 0.0025,
            "depth_within_50bps_usd_override": 110_000.0,
            "misread_type": "FX_LAG",
            "eur_usd_fx_rate": 1.085,
            "duration_tier": "B",
            "eval_timestamp_utc": "2026-11-04T02:00:00Z",
            "active_human_monitoring": True,
            "force_refresh": True,
            "persist": False,
        },
    )
    assert r_qgen.status_code == 200
    d_qgen = r_qgen.json()
    assert d_qgen["gate_status"] == GateStatus.PASS.value
    assert d_qgen["track"] == "TRACK_2C"
    g0_qgen = next(s for s in d_qgen["gate_steps"] if s["gate"] == "GATE_0")
    assert g0_qgen["metrics"]["spread_pct"] == pytest.approx(0.0025, abs=1e-6)

    # Negative control: omitting bid_ask_spread_pct_override exposes wide yfinance quote
    r_ptc_bad = client.post(
        "/api/scoops/evaluate",
        json={
            "ticker": "PTC",
            "source_outlet": "FT",
            "headline": "FT: Autodesk in buyout talks for PTC at $205/sh",
            "depth_within_50bps_usd_override": 120_000.0,
            "eval_timestamp_utc": "2026-10-05T00:15:00Z",
            "at_rule_6190_collar": True,
            "active_human_monitoring": True,
            "force_refresh": True,
            "persist": False,
        },
    )
    assert r_ptc_bad.status_code == 200
    assert r_ptc_bad.json()["gate_status"] == GateStatus.REJECTED.value
    assert r_ptc_bad.json()["rejection_code"] == "G0_SPREAD_EXCEEDS_MAX"


def test_app_js_contract_gate4_nulls_macro_delta_qgen_and_preset_depths(
    client: TestClient,
) -> None:
    import re

    assert client.get("/static/app.js").status_code == 200
    app_js_path = Path(__file__).resolve().parents[1] / "src" / "arb_cannon" / "web" / "static" / "app.js"
    js_text = app_js_path.read_text(encoding="utf-8")

    eval_section = js_text.split("async function evaluateScoop")[1].split("function updateDec6CharCount")[0]
    for field in (
        "is_number_1_vs_number_2_horizontal_overlap",
        "has_active_ftc_doj_litigation",
        "has_cfius_risk",
    ):
        m = re.search(rf"{field}:.*", eval_section)
        assert m is not None and ".checked ? true : null" in m.group(0)

    assert "deltaDStress: 0," not in js_text
    forensics_section = js_text.split("async function fetchForensicsForTicker")[1].split("async function evaluateScoop")[0]
    assert "STATE.macro" in forensics_section
    assert "delta_d_stress" in forensics_section

    presets_block = js_text.split("const PRESETS = {")[1].split("};\n\nfunction escapeHtml")[0]
    qgen_block = presets_block.split("QGEN: {")[1].split("INSM: {")[0]
    assert "duration_tier: 'B'" in qgen_block
    assert "deal_value: '50.45'" in qgen_block
    assert "duration_tier: 'C'" not in qgen_block

    preset_keys = ("PTC", "BMBL", "GPN", "QGEN", "INSM", "SGRY", "ASH", "RYTM")
    for idx, key in enumerate(preset_keys):
        start_marker = f"{key}: {{"
        after = presets_block.split(start_marker, 1)[1]
        block = after.split(f"{preset_keys[idx + 1]}: {{", 1)[0] if idx + 1 < len(preset_keys) else after
        m_depth = re.search(r"depth_usd:\s*'(\d+)'", block)
        assert m_depth is not None, f"Missing depth_usd in PRESETS.{key}"
        if key != "RYTM":
            assert int(m_depth.group(1)) >= 25_000

    apply_preset_section = js_text.split("function applyPreset")[1].split("function parseNumberOrNull")[0]
    assert "inp-depth-usd" in apply_preset_section
    assert "p.depth_usd" in apply_preset_section

