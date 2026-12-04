"""M1 verification tests for config.py, rules.yaml, and db.py (SQLite WAL + GOOG/GOOGL block)."""

from __future__ import annotations

import os
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import pytest
from pydantic import BaseModel, ValidationError
from sqlalchemy import inspect
from sqlalchemy.exc import IntegrityError as SAIntegrityError

from arb_cannon.config import (
    DEFAULT_DB_PATH,
    DEFAULT_RULES_PATH,
    DEFAULT_SEED_DEALS_PATH,
    PACKAGE_ROOT,
    AppSettings,
    ComplianceBlockError,
    RulesConfig,
    TickerStr,
    clear_config_caches,
    ensure_no_blocked_tickers_in_text,
    get_rules,
    get_settings,
    load_rules,
    load_settings,
    scan_text_for_blocked_tickers,
    validate_ticker_allowed,
)
from arb_cannon.db import (
    ActivePosition,
    BacktestLedger,
    CollectorCache,
    Deal,
    ExecutionEvent,
    MacroSnapshot,
    SecForensics,
    cache_get,
    cache_set,
    dispose_engines,
    get_raw_connection,
    init_db,
    session_scope,
)


class _DummyTickerPayload(BaseModel):
    ticker: TickerStr


def test_rules_config_locked_values_and_immutability() -> None:
    clear_config_caches()
    rules = get_rules()

    assert rules.compliance.zero_auto_trade is True
    assert rules.compliance.hitl_only is True
    assert set(rules.compliance.blocked_tickers) >= {"GOOG", "GOOGL"}

    assert rules.ira_sleeve_usd == 380_000.0
    assert rules.c_max_normal_usd == 190_000.0
    assert rules.c_max_stress_usd == 95_000.0
    assert rules.tranche_weights == (0.50, 0.30, 0.20)
    assert rules.max_concurrent_normal == 2
    assert rules.max_concurrent_stress == 1

    assert rules.vix_stress_threshold == 28.0
    assert rules.hy_oas_5d_widening_bps_threshold == 50.0
    assert rules.delta_d_stress == 0.0150

    assert rules.dec6_sip_cutoff_utc == "2026-12-06T21:00:00Z"
    assert rules.dec6_sip_cutoff_dt == datetime(2026, 12, 6, 21, 0, 0, tzinfo=timezone.utc)

    assert (rules.p_max_2a, rules.p_max_2b, rules.p_max_2c) == (0.72, 0.58, 0.58)
    assert dict(rules.clocks_td) == {"2A": 5, "2A_EXTENDED": 8, "2B": 8, "2C": 2}
    assert dict(rules.duration_tiers) == {"A": 0.25, "B": 0.45, "C": 0.85}

    assert rules.min_mcap_usd == 1_000_000_000.0
    assert rules.min_addv_usd == 25_000_000.0
    assert rules.max_spread_pct == 0.0060
    assert rules.min_depth_usd == 25_000.0
    assert rules.solvency_ratio == 1.25
    assert rules.max_pf_net_debt_ebitda == 2.75
    assert rules.track_2c_min_net_spread == 0.10
    assert rules.velocity_breaker_seconds == 120
    assert rules.collectors.zero_paid_api_keys is True
    assert rules.collectors.sec_max_req_per_sec <= 8.0

    with pytest.raises(ValidationError):
        rules.sleeve.ira_sleeve_usd = 1.0  # type: ignore[misc]


def test_rules_config_rejects_invalid_overrides() -> None:
    base_raw = load_rules().model_dump()

    bad_sec = load_rules().model_dump()
    bad_sec["collectors"]["sec_max_req_per_sec"] = 9.0
    with pytest.raises(ValidationError):
        RulesConfig.model_validate(bad_sec)

    bad_auto = load_rules().model_dump()
    bad_auto["compliance"]["zero_auto_trade"] = False
    with pytest.raises(ValidationError):
        RulesConfig.model_validate(bad_auto)

    bad_extra = dict(base_raw)
    bad_extra["unexpected_key"] = 123
    with pytest.raises(ValidationError):
        RulesConfig.model_validate(bad_extra)

    bad_stress = load_rules().model_dump()
    bad_stress["macro_stress"]["c_max_stress_usd"] = 100_000.0
    with pytest.raises(ValidationError):
        RulesConfig.model_validate(bad_stress)


def test_app_settings_defaults_to_port_8088_and_env_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ARB_CANNON_PORT", raising=False)
    monkeypatch.delenv("ARB_CANNON_DB_PATH", raising=False)
    clear_config_caches()

    settings = get_settings()
    assert isinstance(settings, AppSettings)
    assert settings.port == 8088
    assert settings.host == "127.0.0.1"
    assert settings.zero_auto_trade is True

    monkeypatch.setenv("ARB_CANNON_PORT", "8099")
    overridden = load_settings()
    assert overridden.port == 8099
    clear_config_caches()

    makefile_text = (PACKAGE_ROOT / "Makefile").read_text(encoding="utf-8")
    assert "PORT ?= 8088" in makefile_text


@pytest.mark.parametrize(
    "bad_ticker",
    [
        "GOOG",
        "GOOGL",
        "goog",
        " googl ",
        "GOOG\n",
        "GOOGL\t",
        "$GOOG",
        "$googl",
        "NASDAQ:GOOG",
        "NYSE:GOOGL",
        "GOOGL.US",
        "GOOG-US",
        "GOOG^A",
        "GOOGL^A",
        "GOOGL^B",
        "GOOG^",
        "GOOG:US",
        "GOOGL:US",
        "GOOG:NASDAQ",
        "NASDAQ:$GOOG",
        "NYSE: $GOOGL",
        "NASDAQ:GOOG.US",
        "$$GOOG",
        "GOOG/A",
        "GOOGL/B",
        "GOOG\x0b",
        "GOOG\x0c",
        "GOOG\xa0",
        "GOOG\u200b",
        "\t\n",
        "",
        "   ",
    ],
)
def test_goog_and_googl_blocked_at_validator_and_pydantic_layers(bad_ticker: str) -> None:
    with pytest.raises(ComplianceBlockError):
        validate_ticker_allowed(bad_ticker)

    with pytest.raises(ValidationError):
        _DummyTickerPayload(ticker=bad_ticker)


def test_valid_tickers_and_text_scanner_without_google_false_positive() -> None:
    assert validate_ticker_allowed(" ptc ") == "PTC"
    assert validate_ticker_allowed("brk.b") == "BRK.B"
    assert _DummyTickerPayload(ticker=" inSm ").ticker == "INSM"

    assert scan_text_for_blocked_tickers("Google Cloud partners with PTC on AI") == []
    ensure_no_blocked_tickers_in_text("Google Cloud partners with PTC on AI")

    found = scan_text_for_blocked_tickers("Alphabet ($GOOG) or NASDAQ:GOOG or GOOGL")
    assert found == ["$GOOG", "NASDAQ:GOOG", "GOOGL"]
    with pytest.raises(ComplianceBlockError):
        ensure_no_blocked_tickers_in_text("Rumor mentions GOOGL buyout")


def test_valid_slash_caret_and_google_non_false_positive() -> None:
    assert validate_ticker_allowed("BRK/B") == "BRK/B"
    assert validate_ticker_allowed(" brk/b ") == "BRK/B"
    assert _DummyTickerPayload(ticker="brk/b").ticker == "BRK/B"
    assert validate_ticker_allowed("BAC^K") == "BAC^K"
    assert validate_ticker_allowed("BF-B") == "BF-B"
    assert validate_ticker_allowed("GOGO") == "GOGO"

    # Non-false-positive guarantees on "Google" / "GOOGLE"
    assert validate_ticker_allowed("Google") == "GOOGLE"
    assert validate_ticker_allowed("GOOGLE") == "GOOGLE"
    assert scan_text_for_blocked_tickers("GOOGLE and Google Cloud vs GOGO") == []
    ensure_no_blocked_tickers_in_text("GOOGLE and Google Cloud vs GOGO")


@pytest.mark.parametrize(
    "malformed_ticker",
    [
        "/",
        ".",
        "-",
        "^",
        "BRK/",
        "/BRK",
        "BRK//B",
        "A..B",
        "A--B",
        "A^^B",
        "PTC:US",
        "NASDAQ:PTC",
        "A" * 17,
        "\u200b",
    ],
)
def test_malformed_non_goog_tickers_raise_value_error_not_compliance_block(
    malformed_ticker: str,
) -> None:
    with pytest.raises(ValueError) as exc_info:
        validate_ticker_allowed(malformed_ticker)
    assert not isinstance(exc_info.value, ComplianceBlockError)

    with pytest.raises(ValidationError):
        _DummyTickerPayload(ticker=malformed_ticker)


def test_load_settings_strips_whitespace_env_vars(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("ARB_CANNON_DB_PATH", "   ")
    monkeypatch.setenv("ARB_CANNON_RULES_PATH", "\t\n ")
    monkeypatch.setenv("ARB_CANNON_SEED_DEALS_PATH", " \r\n")
    monkeypatch.setenv("ARB_CANNON_PORT", "   ")
    clear_config_caches()

    fallback = load_settings()
    assert fallback.db_path == DEFAULT_DB_PATH
    assert fallback.rules_path == DEFAULT_RULES_PATH
    assert fallback.seed_deals_path == DEFAULT_SEED_DEALS_PATH
    assert fallback.port == 8088

    spaced_db = tmp_path / "space dir" / "custom.db"
    custom_rules = tmp_path / "rules.yaml"
    custom_seed = tmp_path / "seed.yaml"
    monkeypatch.setenv("ARB_CANNON_DB_PATH", f"  {spaced_db}  ")
    monkeypatch.setenv("ARB_CANNON_RULES_PATH", f"\t{custom_rules}\n")
    monkeypatch.setenv("ARB_CANNON_SEED_DEALS_PATH", f" {custom_seed} ")
    monkeypatch.setenv("ARB_CANNON_PORT", " 8091 ")

    overridden = load_settings()
    assert overridden.db_path == spaced_db
    assert overridden.rules_path == custom_rules
    assert overridden.seed_deals_path == custom_seed
    assert overridden.port == 8091
    clear_config_caches()


def test_db_wal_schema_and_all_7_tables(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_file = tmp_path / "m1_test.db"
    monkeypatch.setenv("ARB_CANNON_DB_PATH", str(db_file))
    dispose_engines()

    engine = init_db()
    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    expected_tables = {
        "deals",
        "sec_forensics",
        "active_positions",
        "execution_events",
        "macro_snapshots",
        "backtest_ledger",
        "collector_cache",
    }
    assert expected_tables <= tables

    conn = get_raw_connection()
    try:
        assert conn.execute("PRAGMA journal_mode;").fetchone()[0].lower() == "wal"
        assert conn.execute("PRAGMA foreign_keys;").fetchone()[0] == 1
        assert conn.execute("PRAGMA busy_timeout;").fetchone()[0] == 5000
    finally:
        conn.close()
        dispose_engines()


@pytest.mark.parametrize(
    "bad_ticker",
    [
        "GOOG",
        "googl",
        " GOOG ",
        "GOOG\n",
        "GOOGL\t",
        "",
        "\t",
        "\t\n ",
        "\x0b",
        "\x0c",
        "\xa0",
        "\u200b",
        "$",
        "$GOOG",
        "$$GOOG",
        "NASDAQ:GOOG",
        "NASDAQ:$GOOG",
        "GOOGL.US",
        "GOOG-US",
        "GOOG/A",
        "GOOG^A",
        "GOOGL^B",
        "GOOG^",
        "GOOG:US",
        "GOOG\x0b",
        "GOOG\xa0",
        "GOOG\u200b",
        "GOOG\x00",
        "GOOGL\x00",
    ],
)
def test_raw_sqlite_check_constraints_reject_goog_on_insert_and_update(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_ticker: str
) -> None:
    db_file = tmp_path / "m1_check.db"
    monkeypatch.setenv("ARB_CANNON_DB_PATH", str(db_file))
    dispose_engines()
    init_db()

    conn = get_raw_connection()
    try:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO deals (deal_id, ticker) VALUES (?, ?)",
                (f"d_{repr(bad_ticker)}", bad_ticker),
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO sec_forensics (ticker) VALUES (?)", (bad_ticker,))
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO active_positions (position_id, ticker) VALUES (?, ?)",
                (f"p_{repr(bad_ticker)}", bad_ticker),
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO execution_events (ticker) VALUES (?)", (bad_ticker,))
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO backtest_ledger (ticker) VALUES (?)", (bad_ticker,))

        # Seed valid rows then verify UPDATE is also blocked by CHECK constraints
        conn.execute("INSERT INTO deals (deal_id, ticker) VALUES ('d_ok', 'PTC')")
        conn.execute("INSERT INTO sec_forensics (id, ticker) VALUES (1, 'PTC')")
        conn.execute("INSERT INTO active_positions (position_id, ticker) VALUES ('p_ok', 'PTC')")
        conn.execute("INSERT INTO execution_events (event_id, ticker) VALUES (1, 'PTC')")
        conn.execute("INSERT INTO backtest_ledger (ledger_id, ticker) VALUES (1, 'PTC')")

        for table in ("deals", "sec_forensics", "active_positions", "execution_events", "backtest_ledger"):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(f"UPDATE {table} SET ticker = ?", (bad_ticker,))
    finally:
        conn.close()
        dispose_engines()


@pytest.mark.parametrize(
    "good_ticker",
    ["PTC", "BMBL", "GPN", "GOGO", "GOOGOL", "GOOGLE", "BRK.B", "BF-B", "BRK/B", "BAC^K", "SGOV"],
)
def test_raw_sqlite_check_constraints_allow_legitimate_tickers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, good_ticker: str
) -> None:
    db_file = tmp_path / "m1_check_allow.db"
    monkeypatch.setenv("ARB_CANNON_DB_PATH", str(db_file))
    dispose_engines()
    init_db()

    conn = get_raw_connection()
    try:
        conn.execute("INSERT INTO deals (deal_id, ticker) VALUES ('d_good', ?)", (good_ticker,))
        conn.execute("INSERT INTO sec_forensics (id, ticker) VALUES (1, ?)", (good_ticker,))
        conn.execute(
            "INSERT INTO active_positions (position_id, ticker) VALUES ('p_good', ?)", (good_ticker,)
        )
        conn.execute("INSERT INTO execution_events (event_id, ticker) VALUES (1, ?)", (good_ticker,))
        conn.execute("INSERT INTO backtest_ledger (ledger_id, ticker) VALUES (1, ?)", (good_ticker,))

        for table in ("deals", "sec_forensics", "active_positions", "execution_events", "backtest_ledger"):
            conn.execute(f"UPDATE {table} SET ticker = ?", (good_ticker,))
        conn.commit()
    finally:
        conn.close()
        dispose_engines()


def test_orm_crud_cascade_and_collector_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_file = tmp_path / "m1_crud.db"
    monkeypatch.setenv("ARB_CANNON_DB_PATH", str(db_file))
    dispose_engines()
    init_db()

    with session_scope() as session:
        deal = Deal(
            deal_id="deal_ptc_01",
            ticker="PTC",
            target_name="PTC Inc.",
            acquirer_name="Autodesk",
            gics_sector="Information Technology",
            track="TRACK_2C",
            gate_status="PASS",
            l1_final=185.0,
        )
        session.add(deal)
        session.add(SecForensics(deal_id="deal_ptc_01", ticker="PTC", cik="0000857005", n_dil=120.5))
        session.add(
            ActivePosition(
                position_id="pos_ptc_01",
                deal_id="deal_ptc_01",
                ticker="PTC",
                track="TRACK_2C",
                c_max_usd=190_000.0,
            )
        )
        session.add(
            ExecutionEvent(
                position_id="pos_ptc_01",
                deal_id="deal_ptc_01",
                ticker="PTC",
                event_type="LIMIT_TICKET_GENERATED",
                tranche="L1",
                price=185.0,
                shares=513.0,
            )
        )
        session.add(
            MacroSnapshot(
                vix=18.5,
                hy_oas_pct=0.032,
                hy_oas_5d_chg_bps=12.0,
                stress_active=False,
                c_max_usd=190_000.0,
                delta_d_stress=0.0,
            )
        )
        session.add(
            BacktestLedger(
                run_id="r1",
                deal_id="deal_ptc_01",
                ticker="PTC",
                track="TRACK_2C",
                gate_status="PASS",
                fill_status="FILLED",
            )
        )

    with pytest.raises(SAIntegrityError):
        with session_scope() as session:
            session.add(Deal(deal_id="bad_deal", ticker="GOOG"))

    cache_set("sec:cik:0000857005", "sec_edgar", {"ticker": "PTC", "ok": True}, ttl_seconds=60)
    assert cache_get("sec:cik:0000857005") == {"ticker": "PTC", "ok": True}

    cache_set("sec:expired", "sec_edgar", {"stale": True}, ttl_seconds=0)
    # Expired only once current UTC exceeds expires_at; allow_expired=True always returns it
    assert cache_get("sec:expired", allow_expired=True) == {"stale": True}

    dispose_engines()


def test_concurrent_cold_start_init_db_and_session_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_file = tmp_path / "m1_concurrent_cold_start.db"
    monkeypatch.setenv("ARB_CANNON_DB_PATH", str(db_file))
    dispose_engines()

    num_threads = 16

    def _run_wave(wave_name: str, explicit_init: bool) -> list[int]:
        barrier = threading.Barrier(num_threads)

        def _worker(idx: int) -> int:
            barrier.wait(timeout=10.0)
            if explicit_init:
                init_db()
            with session_scope() as session:
                session.add(
                    Deal(
                        deal_id=f"{wave_name}_{idx}",
                        ticker=f"T{idx:02d}",
                        gate_status="EVALUATED",
                    )
                )
            return idx

        with ThreadPoolExecutor(max_workers=num_threads) as pool:
            return list(pool.map(_worker, range(num_threads)))

    try:
        # Wave 1: 16 threads collide on cold-start init_db() + session_scope()
        assert len(_run_wave("cold", explicit_init=True)) == num_threads
        with session_scope() as session:
            assert session.query(Deal).count() == num_threads

        # Wave 2: delete DB file without dispose_engines(), then 16 threads collide on session_scope()
        db_file.unlink()
        assert len(_run_wave("reinit", explicit_init=False)) == num_threads
        with session_scope() as session:
            assert session.query(Deal).count() == num_threads

        # Verify :memory: dispose + re-init clears _INITIALIZED_KEYS properly
        init_db(":memory:")
        with session_scope(":memory:") as session:
            session.add(Deal(deal_id="mem_1", ticker="PTC"))
        dispose_engines(":memory:")
        init_db(":memory:")
        with session_scope(":memory:") as session:
            assert session.query(Deal).count() == 0
    finally:
        dispose_engines()


def test_cache_set_string_and_scalar_roundtrip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_file = tmp_path / "m1_cache_strings.db"
    monkeypatch.setenv("ARB_CANNON_DB_PATH", str(db_file))
    dispose_engines()
    init_db()

    try:
        samples = {
            "plain_csv": "DATE,BAMLH0A0HYM2\n2026-12-01,3.25\n",
            "empty_str": "",
            "numeric_str": "123",
            "bool_str": "true",
            "json_like_str": '{"already": "json"}',
            "dict_val": {"a": 1, "b": ["x", None]},
            "int_val": 42,
            "none_val": None,
        }
        for key, value in samples.items():
            cache_set(f"test:{key}", "unit_test", value, ttl_seconds=60)
            loaded = cache_get(f"test:{key}")
            assert loaded == value
            assert type(loaded) is type(value)
    finally:
        dispose_engines()


def test_concurrent_cache_set_and_get_cold_key_barrier(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_file = tmp_path / "m1_concurrent_cache.db"
    monkeypatch.setenv("ARB_CANNON_DB_PATH", str(db_file))
    dispose_engines()
    init_db()

    num_threads = 16
    num_rounds = 20

    try:
        with ThreadPoolExecutor(max_workers=num_threads) as pool:
            # Phase 1: 20 rounds of 16-thread Barrier(16) cold-key concurrent cache_set + cache_get
            for rnd in range(num_rounds):
                key = f"concurrent:cold:{rnd}"
                barrier = threading.Barrier(num_threads, timeout=10.0)

                def _cold_worker(
                    idx: int, k: str = key, r: int = rnd, b: threading.Barrier = barrier
                ) -> dict[str, int]:
                    b.wait(timeout=10.0)
                    cache_set(k, "sec_edgar", {"worker": idx, "round": r}, ttl_seconds=60)
                    observed = cache_get(k)
                    assert isinstance(observed, dict)
                    return observed

                futures = [pool.submit(_cold_worker, i) for i in range(num_threads)]
                observations = [fut.result(timeout=15.0) for fut in futures]
                assert len(observations) == num_threads
                for obs in observations:
                    assert obs["round"] == rnd
                    assert 0 <= obs["worker"] < num_threads

                final = cache_get(key)
                assert isinstance(final, dict)
                assert final["round"] == rnd
                assert 0 <= final["worker"] < num_threads

                with session_scope() as session:
                    rows = session.query(CollectorCache).filter_by(cache_key=key).all()
                    assert len(rows) == 1
                    assert rows[0].source == "sec_edgar"
                    assert rows[0].expires_at is not None

            # Phase 2: Mixed 12-writer / 4-reader warm-key concurrent overwrite (TTL 60 -> None)
            hot_key = "concurrent:cold:0"
            warm_barrier = threading.Barrier(num_threads, timeout=10.0)

            def _mixed_worker(idx: int) -> dict[str, int | str]:
                warm_barrier.wait(timeout=10.0)
                if idx < 12:
                    cache_set(
                        hot_key,
                        "fred",
                        {"worker": idx, "round": 0, "phase": "warm_overwrite"},
                        ttl_seconds=None,
                    )
                observed = cache_get(hot_key)
                assert isinstance(observed, dict)
                return observed

            warm_futures = [pool.submit(_mixed_worker, i) for i in range(num_threads)]
            warm_obs = [fut.result(timeout=15.0) for fut in warm_futures]
            for obs in warm_obs:
                assert obs["round"] == 0
                assert isinstance(obs["worker"], int) and 0 <= obs["worker"] < num_threads

            after = cache_get(hot_key)
            assert isinstance(after, dict)
            assert after["phase"] == "warm_overwrite"
            with session_scope() as session:
                row = session.get(CollectorCache, hot_key)
                assert row is not None
                assert row.source == "fred"
                assert row.expires_at is None
    finally:
        dispose_engines()


def test_cache_set_ttl_and_overwrite_semantics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_file = tmp_path / "m1_cache_ttl.db"
    monkeypatch.setenv("ARB_CANNON_DB_PATH", str(db_file))
    dispose_engines()
    init_db()

    key = "ttl:overwrite:key"
    try:
        # 1. Positive TTL
        cache_set(key, "sec_edgar", {"step": 1}, ttl_seconds=60)
        assert cache_get(key) == {"step": 1}
        with session_scope() as session:
            row = session.get(CollectorCache, key)
            assert row is not None
            assert row.source == "sec_edgar"
            assert row.expires_at is not None

        # 2. Deterministic expiration check + allow_expired fallback (no sleep)
        with session_scope() as session:
            row = session.get(CollectorCache, key)
            assert row is not None
            row.expires_at = "2020-01-01T00:00:00Z"
        assert cache_get(key) is None
        assert cache_get(key, allow_expired=True) == {"step": 1}

        # 3. Overwriting expired entry with fresh TTL updates expires_at, source, and payload
        cache_set(key, "fred", {"step": 2}, ttl_seconds=120)
        assert cache_get(key) == {"step": 2}
        with session_scope() as session:
            row = session.get(CollectorCache, key)
            assert row is not None
            assert row.source == "fred"
            assert row.expires_at is not None
            assert row.expires_at > "2020-01-01T00:00:00Z"

        # 4. Overwriting positive TTL with ttl_seconds=None clears expires_at to NULL
        cache_set(key, "yfinance", {"step": 3}, ttl_seconds=None)
        assert cache_get(key) == {"step": 3}
        with session_scope() as session:
            row = session.get(CollectorCache, key)
            assert row is not None
            assert row.source == "yfinance"
            assert row.expires_at is None

        # 5. Overwriting positive TTL with negative ttl_seconds clears expires_at to NULL
        cache_set(key, "rss", {"step": 4}, ttl_seconds=60)
        cache_set(key, "rss", {"step": 5}, ttl_seconds=-1)
        assert cache_get(key) == {"step": 5}
        with session_scope() as session:
            row = session.get(CollectorCache, key)
            assert row is not None
            assert row.expires_at is None

        # 6. ttl_seconds=0 sets expires_at == fetched_at and remains readable via allow_expired=True
        cache_set(key, "sec_edgar", {"step": 6}, ttl_seconds=0)
        with session_scope() as session:
            row = session.get(CollectorCache, key)
            assert row is not None
            assert row.expires_at == row.fetched_at
        assert cache_get(key, allow_expired=True) == {"step": 6}
    finally:
        dispose_engines()
