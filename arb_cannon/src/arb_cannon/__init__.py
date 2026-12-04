"""Arb Cannon v2.0 — Zero-auto-trade HITL merger-arbitrage decision terminal."""

from __future__ import annotations

from importlib import import_module
from typing import Any

from arb_cannon.config import (
    BLOCKED_TICKERS,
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

__version__ = "2.0.0"

_DB_EXPORTS = frozenset(
    {
        "ActivePosition",
        "BacktestLedger",
        "Base",
        "CollectorCache",
        "Deal",
        "ExecutionEvent",
        "MacroSnapshot",
        "SecForensics",
        "dispose_engines",
        "get_db",
        "get_engine",
        "get_raw_connection",
        "get_session_factory",
        "init_db",
        "resolve_db_path",
        "session_scope",
    }
)


def __getattr__(name: str) -> Any:
    if name in _DB_EXPORTS:
        db_mod = import_module("arb_cannon.db")
        return getattr(db_mod, name)
    raise AttributeError(f"module 'arb_cannon' has no attribute {name!r}")


__all__ = [
    "__version__",
    "BLOCKED_TICKERS",
    "AppSettings",
    "ComplianceBlockError",
    "RulesConfig",
    "TickerStr",
    "clear_config_caches",
    "ensure_no_blocked_tickers_in_text",
    "get_rules",
    "get_settings",
    "load_rules",
    "load_settings",
    "scan_text_for_blocked_tickers",
    "validate_ticker_allowed",
    *_DB_EXPORTS,
]
