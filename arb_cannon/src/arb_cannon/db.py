"""SQLite WAL persistence engine, 7-table schema, and SQL-level GOOG/GOOGL CHECK constraints."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    create_engine,
    event,
    text,
)
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, relationship, sessionmaker
from sqlalchemy.pool import StaticPool

DEFAULT_DB_PATH: Path = Path(__file__).resolve().parents[2] / "data" / "arb_cannon.db"

_ENGINE_CACHE: dict[str, Engine] = {}
_INITIALIZED_KEYS: set[str] = set()
_ENGINE_LOCK = threading.RLock()


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 Z format."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def resolve_db_path(db_path: str | Path | None = None) -> Path | str:
    """Resolve DB path dynamically from argument or ARB_CANNON_DB_PATH env var."""
    raw = db_path if db_path is not None else os.environ.get("ARB_CANNON_DB_PATH")
    if raw is None or str(raw).strip() == "":
        return DEFAULT_DB_PATH
    if str(raw).strip() == ":memory:":
        return ":memory:"
    return Path(str(raw).strip()).expanduser().resolve()


def _apply_sqlite_pragmas(dbapi_connection: Any) -> None:
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA busy_timeout=5000;")
        cursor.execute("PRAGMA journal_mode=WAL;")
        cursor.execute("PRAGMA foreign_keys=ON;")
        cursor.execute("PRAGMA synchronous=NORMAL;")
    finally:
        cursor.close()


_TICKER_WS_CHARS_SQL = (
    "' ' || CHAR(9) || CHAR(10) || CHAR(11) || CHAR(12) || CHAR(13) || "
    "CHAR(28) || CHAR(29) || CHAR(30) || CHAR(31) || CHAR(133) || CHAR(160) || "
    "CHAR(173) || CHAR(8203) || CHAR(8204) || CHAR(8205) || CHAR(8288) || "
    "CHAR(12288) || CHAR(65279)"
)

_TICKER_NORM_SQL = (
    "TRIM("
    "REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE("
    "UPPER(ticker), "
    "CHAR(8203), ''), CHAR(8204), ''), CHAR(8205), ''), CHAR(8288), ''), "
    "CHAR(65279), ''), CHAR(173), ''), CHAR(160), ''), CHAR(12288), ''), "
    f"{_TICKER_WS_CHARS_SQL})"
)


def _ticker_check_constraints(table_name: str) -> tuple[CheckConstraint, ...]:
    return (
        CheckConstraint(
            "UPPER(TRIM(ticker)) NOT IN ('GOOG', 'GOOGL')",
            name=f"ck_{table_name}_ticker_no_goog",
        ),
        CheckConstraint(
            f"{_TICKER_NORM_SQL} NOT IN ('GOOG', 'GOOGL')",
            name=f"ck_{table_name}_ticker_no_goog_ws",
        ),
        CheckConstraint(
            "INSTR(ticker, CHAR(0)) = 0 "
            f"AND (':' || {_TICKER_NORM_SQL} || ':') NOT GLOB '*[^A-Z0-9]GOOG[^A-Z0-9]*' "
            f"AND (':' || {_TICKER_NORM_SQL} || ':') NOT GLOB '*[^A-Z0-9]GOOGL[^A-Z0-9]*'",
            name=f"ck_{table_name}_ticker_no_goog_evasion",
        ),
        CheckConstraint(
            f"LENGTH({_TICKER_NORM_SQL}) > 0 "
            f"AND {_TICKER_NORM_SQL} GLOB '*[A-Z0-9]*' "
            f"AND {_TICKER_NORM_SQL} NOT GLOB '*[^A-Z0-9./^:-]*'",
            name=f"ck_{table_name}_ticker_nonempty",
        ),
    )


class Base(DeclarativeBase):
    """Declarative base for all Arb Cannon v2.0 SQLite tables."""


class Deal(Base):
    __tablename__ = "deals"
    __table_args__ = (*_ticker_check_constraints("deals"),)

    deal_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    ticker: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    target_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    acquirer_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    gics_sector: Mapped[str | None] = mapped_column(String(128), nullable=True)
    source_outlet: Mapped[str | None] = mapped_column(String(128), nullable=True)
    source_tier: Mapped[str | None] = mapped_column(String(32), nullable=True)
    headline: Mapped[str | None] = mapped_column(Text, nullable=True)
    scoop_timestamp_utc: Mapped[str | None] = mapped_column(String(64), nullable=True)
    eval_timestamp_utc: Mapped[str | None] = mapped_column(String(64), nullable=True)
    track: Mapped[str | None] = mapped_column(String(32), nullable=True)
    gate_status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="EVALUATED", server_default=text("'EVALUATED'")
    )
    rejection_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    rejection_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    outcome_status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="EVALUATED", server_default=text("'EVALUATED'"), index=True
    )
    misread_type: Mapped[str] = mapped_column(
        String(64), nullable=False, default="NONE", server_default=text("'NONE'")
    )
    adverse_selection_warning: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("0")
    )
    p_unaffected: Mapped[float | None] = mapped_column(Float, nullable=True)
    p_live: Mapped[float | None] = mapped_column(Float, nullable=True)
    p_adj: Mapped[float | None] = mapped_column(Float, nullable=True)
    p_pin: Mapped[float | None] = mapped_column(Float, nullable=True)
    p_break: Mapped[float | None] = mapped_column(Float, nullable=True)
    d_pin: Mapped[float | None] = mapped_column(Float, nullable=True)
    l1_final: Mapped[float | None] = mapped_column(Float, nullable=True)
    l2_final: Mapped[float | None] = mapped_column(Float, nullable=True)
    l3_final: Mapped[float | None] = mapped_column(Float, nullable=True)
    p_star_spot: Mapped[float | None] = mapped_column(Float, nullable=True)
    p_star_l1: Mapped[float | None] = mapped_column(Float, nullable=True)
    c_max_usd: Mapped[float | None] = mapped_column(Float, nullable=True)
    payload_json: Mapped[str] = mapped_column(
        Text, nullable=False, default="{}", server_default=text("'{}'")
    )
    created_at: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        default=utc_now_iso,
        server_default=text("(strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))"),
        index=True,
    )

    forensics: Mapped[list[SecForensics]] = relationship(
        back_populates="deal", cascade="all, delete-orphan"
    )
    positions: Mapped[list[ActivePosition]] = relationship(
        back_populates="deal", cascade="all, delete-orphan"
    )
    execution_events: Mapped[list[ExecutionEvent]] = relationship(
        back_populates="deal", cascade="all, delete-orphan"
    )
    backtest_entries: Mapped[list[BacktestLedger]] = relationship(
        back_populates="deal", cascade="all, delete-orphan"
    )


class SecForensics(Base):
    __tablename__ = "sec_forensics"
    __table_args__ = (*_ticker_check_constraints("sec_forensics"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    deal_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("deals.deal_id", ondelete="CASCADE"), nullable=True, index=True
    )
    ticker: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    cik: Mapped[str | None] = mapped_column(String(16), nullable=True)
    filing_form: Mapped[str | None] = mapped_column(String(32), nullable=True)
    filing_date: Mapped[str | None] = mapped_column(String(32), nullable=True)
    n_basic: Mapped[float | None] = mapped_column(Float, nullable=True)
    n_rsu_psu: Mapped[float | None] = mapped_column(Float, nullable=True)
    n_options_tsm: Mapped[float | None] = mapped_column(Float, nullable=True)
    n_converts: Mapped[float | None] = mapped_column(Float, nullable=True)
    n_makewhole_buf: Mapped[float | None] = mapped_column(Float, nullable=True)
    n_dil: Mapped[float | None] = mapped_column(Float, nullable=True)
    makewhole_guard_applied: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("0")
    )
    d_par: Mapped[float | None] = mapped_column(Float, nullable=True)
    pref_coc: Mapped[float | None] = mapped_column(Float, nullable=True)
    nci_redeemable: Mapped[float | None] = mapped_column(Float, nullable=True)
    l_env_lit: Mapped[float | None] = mapped_column(Float, nullable=True)
    c_unrestricted_corp: Mapped[float | None] = mapped_column(Float, nullable=True)
    c_restricted: Mapped[float | None] = mapped_column(Float, nullable=True)
    c_settlement_float: Mapped[float | None] = mapped_column(Float, nullable=True)
    c_custodial_funds: Mapped[float | None] = mapped_column(Float, nullable=True)
    nd_strict: Mapped[float | None] = mapped_column(Float, nullable=True)
    p_if_eqv: Mapped[float | None] = mapped_column(Float, nullable=True)
    p_if_ev: Mapped[float | None] = mapped_column(Float, nullable=True)
    misread_flag: Mapped[str] = mapped_column(
        String(64), nullable=False, default="NONE", server_default=text("'NONE'")
    )
    raw_json: Mapped[str] = mapped_column(
        Text, nullable=False, default="{}", server_default=text("'{}'")
    )
    fetched_at: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        default=utc_now_iso,
        server_default=text("(strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))"),
    )

    deal: Mapped[Deal | None] = relationship(back_populates="forensics")


class ActivePosition(Base):
    __tablename__ = "active_positions"
    __table_args__ = (*_ticker_check_constraints("active_positions"),)

    position_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    deal_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("deals.deal_id", ondelete="CASCADE"), nullable=True, index=True
    )
    ticker: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    gics_sector: Mapped[str | None] = mapped_column(String(128), nullable=True)
    acquirer_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    track: Mapped[str] = mapped_column(
        String(32), nullable=False, default="TRACK_2A", server_default=text("'TRACK_2A'")
    )
    c_max_usd: Mapped[float] = mapped_column(
        Float, nullable=False, default=190000.0, server_default=text("190000.0")
    )
    l1_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    l2_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    l3_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    l1_shares: Mapped[float] = mapped_column(
        Float, nullable=False, default=0.0, server_default=text("0.0")
    )
    l2_shares: Mapped[float] = mapped_column(
        Float, nullable=False, default=0.0, server_default=text("0.0")
    )
    l3_shares: Mapped[float] = mapped_column(
        Float, nullable=False, default=0.0, server_default=text("0.0")
    )
    l1_filled_at: Mapped[str | None] = mapped_column(String(64), nullable=True)
    l2_filled_at: Mapped[str | None] = mapped_column(String(64), nullable=True)
    l3_filled_at: Mapped[str | None] = mapped_column(String(64), nullable=True)
    velocity_breaker_paused: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("0")
    )
    clock_days: Mapped[int] = mapped_column(
        Integer, nullable=False, default=5, server_default=text("5")
    )
    clock_started_at: Mapped[str | None] = mapped_column(String(64), nullable=True)
    exclusivity_extended: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("0")
    )
    clock_expires_at: Mapped[str | None] = mapped_column(String(64), nullable=True)
    da_8k_detected_at: Mapped[str | None] = mapped_column(String(64), nullable=True)
    p_8k: Mapped[float | None] = mapped_column(Float, nullable=True)
    d_pin_actual: Mapped[float | None] = mapped_column(Float, nullable=True)
    exit_half1_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    exit_half2_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    exit_walkdown_at: Mapped[str | None] = mapped_column(String(64), nullable=True)
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="OPEN", server_default=text("'OPEN'"), index=True
    )
    created_at: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        default=utc_now_iso,
        server_default=text("(strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))"),
    )

    deal: Mapped[Deal | None] = relationship(back_populates="positions")
    execution_events: Mapped[list[ExecutionEvent]] = relationship(
        back_populates="position", cascade="all, delete-orphan"
    )


class ExecutionEvent(Base):
    __tablename__ = "execution_events"
    __table_args__ = (*_ticker_check_constraints("execution_events"),)

    event_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    position_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("active_positions.position_id", ondelete="CASCADE"), nullable=True, index=True
    )
    deal_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("deals.deal_id", ondelete="CASCADE"), nullable=True, index=True
    )
    ticker: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    event_type: Mapped[str] = mapped_column(
        String(64), nullable=False, default="NOTE", server_default=text("'NOTE'")
    )
    tranche: Mapped[str | None] = mapped_column(String(16), nullable=True)
    price: Mapped[float | None] = mapped_column(Float, nullable=True)
    shares: Mapped[float | None] = mapped_column(Float, nullable=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    event_timestamp_utc: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        default=utc_now_iso,
        server_default=text("(strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))"),
    )

    position: Mapped[ActivePosition | None] = relationship(back_populates="execution_events")
    deal: Mapped[Deal | None] = relationship(back_populates="execution_events")


class MacroSnapshot(Base):
    __tablename__ = "macro_snapshots"

    snapshot_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    vix: Mapped[float] = mapped_column(Float, nullable=False)
    hy_oas_pct: Mapped[float] = mapped_column(Float, nullable=False)
    hy_oas_5d_chg_bps: Mapped[float] = mapped_column(Float, nullable=False)
    dtb3_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    dff_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    stress_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("0")
    )
    c_max_usd: Mapped[float] = mapped_column(Float, nullable=False)
    delta_d_stress: Mapped[float] = mapped_column(
        Float, nullable=False, default=0.0, server_default=text("0.0")
    )
    source: Mapped[str] = mapped_column(
        String(64), nullable=False, default="MANUAL", server_default=text("'MANUAL'")
    )
    fetched_at: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        default=utc_now_iso,
        server_default=text("(strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))"),
        index=True,
    )


class BacktestLedger(Base):
    __tablename__ = "backtest_ledger"
    __table_args__ = (*_ticker_check_constraints("backtest_ledger"),)

    ledger_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[str] = mapped_column(
        String(64), nullable=False, default="default", server_default=text("'default'"), index=True
    )
    ticker: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    deal_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("deals.deal_id", ondelete="CASCADE"), nullable=True, index=True
    )
    control_group: Mapped[str] = mapped_column(
        String(64), nullable=False, default="CONTROL_2026", server_default=text("'CONTROL_2026'")
    )
    track: Mapped[str | None] = mapped_column(String(32), nullable=True)
    gate_status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="EVALUATED", server_default=text("'EVALUATED'")
    )
    rejection_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    fill_status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="SKIPPED", server_default=text("'SKIPPED'")
    )
    l1_final: Mapped[float | None] = mapped_column(Float, nullable=True)
    d_pin: Mapped[float | None] = mapped_column(Float, nullable=True)
    p_star_l1: Mapped[float | None] = mapped_column(Float, nullable=True)
    realized_pnl_usd: Mapped[float] = mapped_column(
        Float, nullable=False, default=0.0, server_default=text("0.0")
    )
    expected_ev_usd: Mapped[float] = mapped_column(
        Float, nullable=False, default=0.0, server_default=text("0.0")
    )
    sgov_benchmark_usd: Mapped[float] = mapped_column(
        Float, nullable=False, default=0.0, server_default=text("0.0")
    )
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    recorded_at: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        default=utc_now_iso,
        server_default=text("(strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))"),
    )

    deal: Mapped[Deal | None] = relationship(back_populates="backtest_entries")


class CollectorCache(Base):
    __tablename__ = "collector_cache"

    cache_key: Mapped[str] = mapped_column(String(255), primary_key=True)
    source: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    payload_json: Mapped[str] = mapped_column(
        Text, nullable=False, default="{}", server_default=text("'{}'")
    )
    fetched_at: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        default=utc_now_iso,
        server_default=text("(strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))"),
    )
    expires_at: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)


def _is_db_missing_or_empty(resolved: Path | str) -> bool:
    if resolved == ":memory:":
        return False
    try:
        return Path(resolved).stat().st_size == 0
    except FileNotFoundError:
        return True


def _get_engine_unlocked(resolved: Path | str) -> Engine:
    key = str(resolved)
    engine = _ENGINE_CACHE.get(key)
    if engine is not None and resolved != ":memory:" and not Path(resolved).exists():
        engine.dispose()
        _ENGINE_CACHE.pop(key, None)
        _INITIALIZED_KEYS.discard(key)
        engine = None

    if engine is None:
        _INITIALIZED_KEYS.discard(key)
        if resolved == ":memory:":
            engine = create_engine(
                "sqlite:///:memory:",
                connect_args={"check_same_thread": False},
                poolclass=StaticPool,
                future=True,
            )
        else:
            Path(resolved).parent.mkdir(parents=True, exist_ok=True)
            engine = create_engine(
                f"sqlite:///{resolved}",
                connect_args={"check_same_thread": False, "timeout": 5.0},
                pool_pre_ping=True,
                future=True,
            )

        @event.listens_for(engine, "connect")
        def _on_connect(dbapi_connection: Any, _connection_record: Any) -> None:
            _apply_sqlite_pragmas(dbapi_connection)

        _ENGINE_CACHE[key] = engine
    return engine


def get_engine(db_path: str | Path | None = None) -> Engine:
    """Get or create a cached SQLAlchemy Engine configured with SQLite WAL PRAGMAs.

    Note: ``db_path=":memory:"`` uses ``StaticPool`` (a single shared
    ``sqlite3.Connection``) and is intended for single-threaded/sequential test
    usage only; use a file-backed WAL database for multi-threaded access.
    """
    resolved = resolve_db_path(db_path)
    with _ENGINE_LOCK:
        return _get_engine_unlocked(resolved)


def dispose_engines(db_path: str | Path | None = None) -> None:
    """Dispose cached SQLAlchemy Engine(s) and clear initialization state."""
    with _ENGINE_LOCK:
        if db_path is not None:
            key = str(resolve_db_path(db_path))
            engine = _ENGINE_CACHE.pop(key, None)
            _INITIALIZED_KEYS.discard(key)
            if engine is not None:
                engine.dispose()
        else:
            for engine in _ENGINE_CACHE.values():
                engine.dispose()
            _ENGINE_CACHE.clear()
            _INITIALIZED_KEYS.clear()


def init_db(db_path: str | Path | None = None) -> Engine:
    """Initialize SQLite WAL database and create all 7 tables if absent.

    Initialization is thread-safe for file-backed SQLite WAL databases.
    ``db_path=":memory:"`` uses ``StaticPool`` (single shared connection) and is
    for single-threaded/sequential test usage only.
    """
    resolved = resolve_db_path(db_path)
    key = str(resolved)
    with _ENGINE_LOCK:
        if resolved != ":memory:":
            Path(resolved).parent.mkdir(parents=True, exist_ok=True)
            if _is_db_missing_or_empty(resolved):
                stale = _ENGINE_CACHE.pop(key, None)
                if stale is not None:
                    stale.dispose()
                _INITIALIZED_KEYS.discard(key)

        engine = _get_engine_unlocked(resolved)
        if key not in _INITIALIZED_KEYS:
            Base.metadata.create_all(bind=engine)
            _INITIALIZED_KEYS.add(key)
        return engine


def get_session_factory(db_path: str | Path | None = None) -> sessionmaker[Session]:
    """Return a SQLAlchemy sessionmaker bound to the resolved database."""
    engine = init_db(db_path)
    return sessionmaker(bind=engine, expire_on_commit=False, autoflush=False, future=True)


@contextmanager
def session_scope(db_path: str | Path | None = None) -> Iterator[Session]:
    """Provide a transactional SQLAlchemy Session scope.

    Concurrent multi-threaded access is supported for file-backed SQLite WAL
    databases; ``db_path=":memory:"`` shares a single ``StaticPool`` connection
    and must only be used sequentially on a single thread.
    """
    factory = get_session_factory(db_path)
    session = factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def get_db() -> Iterator[Session]:
    """FastAPI dependency yielding a SQLAlchemy Session bound to ARB_CANNON_DB_PATH."""
    factory = get_session_factory()
    session = factory()
    try:
        yield session
    finally:
        session.close()


def get_raw_connection(db_path: str | Path | None = None) -> sqlite3.Connection:
    """Return a raw sqlite3.Connection with WAL/FK/timeout PRAGMAs applied."""
    resolved = resolve_db_path(db_path)
    if resolved != ":memory:":
        Path(resolved).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(resolved), timeout=5.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    _apply_sqlite_pragmas(conn)
    return conn


def cache_set(
    cache_key: str,
    source: str,
    payload: Any,
    ttl_seconds: int | None = None,
    db_path: str | Path | None = None,
) -> None:
    """Persist a JSON-serializable payload in collector_cache."""
    now = datetime.now(timezone.utc)
    fetched_at = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    expires_at = (
        (now + timedelta(seconds=ttl_seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")
        if ttl_seconds is not None and ttl_seconds >= 0
        else None
    )
    payload_str = json.dumps(payload, sort_keys=True, allow_nan=False)

    stmt = sqlite_insert(CollectorCache).values(
        cache_key=cache_key,
        source=source,
        payload_json=payload_str,
        fetched_at=fetched_at,
        expires_at=expires_at,
    )
    stmt = stmt.on_conflict_do_update(
        index_elements=[CollectorCache.cache_key],
        set_={
            "source": stmt.excluded.source,
            "payload_json": stmt.excluded.payload_json,
            "fetched_at": stmt.excluded.fetched_at,
            "expires_at": stmt.excluded.expires_at,
        },
    )

    with session_scope(db_path) as session:
        session.execute(stmt)


def cache_get(
    cache_key: str,
    allow_expired: bool = False,
    db_path: str | Path | None = None,
) -> Any | None:
    """Fetch and deserialize a cached payload from collector_cache."""
    with session_scope(db_path) as session:
        row = session.get(CollectorCache, cache_key)
        if row is None:
            return None
        if not allow_expired and row.expires_at is not None:
            exp_dt = datetime.fromisoformat(row.expires_at.replace("Z", "+00:00"))
            if datetime.now(timezone.utc) > exp_dt:
                return None
        return json.loads(row.payload_json)


if __name__ == "__main__":
    eng = init_db()
    print(f"Initialized SQLite WAL database at: {eng.url}")
