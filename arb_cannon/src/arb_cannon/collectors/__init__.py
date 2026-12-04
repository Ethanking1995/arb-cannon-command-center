"""Shared HTTP transport (IPv4), <=8 req/sec rate limiter, backoff/cache helpers, and collector exports."""

from __future__ import annotations

import threading
import time
from collections import deque
from collections.abc import Callable, Mapping
from importlib import import_module
from pathlib import Path
from enum import StrEnum
from typing import Any, Protocol, TypeVar

import httpx
from pydantic import BaseModel, ConfigDict, Field

from arb_cannon.config import RulesConfig, get_rules, get_settings
from arb_cannon.db import cache_get, cache_set

T = TypeVar("T")

_TRANSIENT_HTTP_STATUSES: frozenset[int] = frozenset({429, 500, 502, 503, 504})
_FAIL_FAST_HTTP_STATUSES: frozenset[int] = frozenset({400, 401, 403, 404})


class FetchSourceMode(StrEnum):
    LIVE = "LIVE"
    CACHE_FRESH = "CACHE_FRESH"
    CACHE_STALE_FALLBACK = "CACHE_STALE_FALLBACK"
    CURATED_OFFLINE = "CURATED_OFFLINE"
    FIXTURE = "FIXTURE"


class CollectorError(RuntimeError):
    """Base error for unauthenticated public data collectors."""


class CollectorUnavailableError(CollectorError):
    """Raised when live, cached, and offline fallback data are all unavailable."""


class HttpStatusError(CollectorError):
    """Raised on non-2xx HTTP status codes during collector fetches."""

    def __init__(
        self,
        status_code: int,
        url: str,
        message: str = "",
        headers: Mapping[str, str] | None = None,
    ) -> None:
        self.status_code = status_code
        self.url = url
        self.headers = dict(headers) if headers is not None else {}
        super().__init__(message or f"HTTP {status_code} fetching {url}")


class HttpResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    status_code: int
    text: str
    headers: dict[str, str] = Field(default_factory=dict)
    url: str = ""


class HttpTransport(Protocol):
    """Minimal synchronous HTTP GET transport protocol for dependency injection."""

    def get(
        self,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        params: Mapping[str, Any] | None = None,
        timeout: float = 15.0,
    ) -> HttpResponse: ...


class IPv4HttpxTransport:
    """Thread-safe httpx transport with optional IPv4 local_address='0.0.0.0' binding."""

    def __init__(self, *, force_ipv4: bool | None = None, timeout: float | None = None) -> None:
        cfg = get_rules().collectors
        self.force_ipv4 = cfg.force_ipv4 if force_ipv4 is None else force_ipv4
        self.default_timeout = cfg.http_timeout_seconds if timeout is None else timeout
        self._lock = threading.Lock()
        self._client: httpx.Client | None = None

    def _get_client(self) -> httpx.Client:
        with self._lock:
            if self._client is None or self._client.is_closed:
                transport = (
                    httpx.HTTPTransport(local_address="0.0.0.0")
                    if self.force_ipv4
                    else httpx.HTTPTransport()
                )
                self._client = httpx.Client(
                    transport=transport,
                    follow_redirects=True,
                    http2=False,
                    timeout=self.default_timeout,
                )
            return self._client

    def get(
        self,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        params: Mapping[str, Any] | None = None,
        timeout: float = 15.0,
    ) -> HttpResponse:
        client = self._get_client()
        resp = client.get(
            url,
            headers=dict(headers) if headers is not None else None,
            params=dict(params) if params is not None else None,
            timeout=timeout,
        )
        return HttpResponse(
            status_code=resp.status_code,
            text=resp.text,
            headers={k.lower(): v for k, v in resp.headers.items()},
            url=str(resp.url),
        )

    def close(self) -> None:
        with self._lock:
            if self._client is not None and not self._client.is_closed:
                self._client.close()
            self._client = None


_DEFAULT_TRANSPORT_LOCK = threading.Lock()
_DEFAULT_TRANSPORT: IPv4HttpxTransport | None = None


def get_default_transport() -> IPv4HttpxTransport:
    """Return shared IPv4HttpxTransport singleton."""
    global _DEFAULT_TRANSPORT
    with _DEFAULT_TRANSPORT_LOCK:
        if _DEFAULT_TRANSPORT is None:
            _DEFAULT_TRANSPORT = IPv4HttpxTransport()
        return _DEFAULT_TRANSPORT


def close_default_transport() -> None:
    """Close and clear the shared IPv4HttpxTransport singleton."""
    global _DEFAULT_TRANSPORT
    with _DEFAULT_TRANSPORT_LOCK:
        if _DEFAULT_TRANSPORT is not None:
            _DEFAULT_TRANSPORT.close()
            _DEFAULT_TRANSPORT = None


class SlidingWindowRateLimiter:
    """Thread-safe sliding-window + min-spacing rate limiter (e.g. <= 8.0 req/sec for SEC EDGAR)."""

    def __init__(
        self,
        max_per_second: float = 8.0,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        if max_per_second <= 0.0:
            raise ValueError(f"max_per_second must be > 0, got {max_per_second}")
        self.max_per_second = float(max_per_second)
        self.min_interval = 1.0 / self.max_per_second
        self.max_in_window = max(1, int(self.max_per_second))
        self._clock = clock
        self._sleep = sleep_fn
        self._lock = threading.Lock()
        self._timestamps: deque[float] = deque()
        self._last_ts: float | None = None

    def acquire(self) -> float:
        """Block until a request slot is permitted and return the acquired monotonic timestamp."""
        while True:
            wait_seconds = 0.0
            with self._lock:
                now = self._clock()
                cutoff = now - 1.0
                while self._timestamps and self._timestamps[0] <= cutoff:
                    self._timestamps.popleft()

                if self._last_ts is not None:
                    since_last = now - self._last_ts
                    if since_last < self.min_interval:
                        wait_seconds = max(wait_seconds, self.min_interval - since_last)

                if len(self._timestamps) >= self.max_in_window:
                    oldest_expiry = self._timestamps[0] + 1.0 - now
                    if oldest_expiry > 0.0:
                        wait_seconds = max(wait_seconds, oldest_expiry)

                if wait_seconds <= 1e-9:
                    self._timestamps.append(now)
                    self._last_ts = now
                    return now

            self._sleep(wait_seconds)

    def reset(self) -> None:
        with self._lock:
            self._timestamps.clear()
            self._last_ts = None


_SEC_LIMITER_LOCK = threading.Lock()
_SEC_RATE_LIMITER: SlidingWindowRateLimiter | None = None


def get_shared_sec_rate_limiter(rules: RulesConfig | None = None) -> SlidingWindowRateLimiter:
    """Return the shared <= 8.0 req/sec SEC EDGAR rate limiter across all collectors."""
    global _SEC_RATE_LIMITER
    cfg = rules or get_rules()
    with _SEC_LIMITER_LOCK:
        if _SEC_RATE_LIMITER is None or _SEC_RATE_LIMITER.max_per_second != cfg.collectors.sec_max_req_per_sec:
            _SEC_RATE_LIMITER = SlidingWindowRateLimiter(
                max_per_second=cfg.collectors.sec_max_req_per_sec
            )
        return _SEC_RATE_LIMITER


SEC_RATE_LIMITER = get_shared_sec_rate_limiter()


def resolve_sec_user_agent(
    user_agent: str | None = None,
    rules: RulesConfig | None = None,
) -> str:
    """Resolve and validate a compliant SEC EDGAR User-Agent string."""
    cfg = rules or get_rules()
    settings = get_settings()
    raw = (user_agent or settings.sec_user_agent or cfg.collectors.sec_default_user_agent).strip()
    lower = raw.lower()
    if len(raw) < 3 or any(bad in lower for bad in ("python-requests", "python-httpx", "curl/")):
        raise ValueError(
            f"SEC User-Agent must identify the application/contact (not generic client), got {raw!r}"
        )
    return raw


def _parse_retry_after(headers: Mapping[str, str]) -> float | None:
    raw = headers.get("retry-after") or headers.get("Retry-After")
    if raw is None:
        return None
    try:
        return min(10.0, max(0.0, float(str(raw).strip())))
    except ValueError:
        return None


def retry_with_backoff(
    fetch_fn: Callable[[], T],
    *,
    max_retries: int | None = None,
    backoff_base: float | None = None,
    rate_limiter: SlidingWindowRateLimiter | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> T:
    """Execute fetch_fn with exponential backoff on transient errors and fail-fast on 400/401/403/404."""
    cfg = get_rules().collectors
    retries = cfg.max_retries if max_retries is None else max_retries
    base = cfg.backoff_base_seconds if backoff_base is None else backoff_base

    last_exc: Exception | None = None
    for attempt in range(retries + 1):
        if rate_limiter is not None:
            rate_limiter.acquire()
        try:
            return fetch_fn()
        except HttpStatusError as exc:
            last_exc = exc
            if exc.status_code in _FAIL_FAST_HTTP_STATUSES or exc.status_code not in _TRANSIENT_HTTP_STATUSES:
                raise
            if attempt >= retries:
                raise
            retry_after = _parse_retry_after(exc.headers)
            delay = retry_after if retry_after is not None else min(10.0, base * (2 ** attempt))
            sleep_fn(delay)
        except (httpx.TimeoutException, httpx.ConnectError, httpx.RemoteProtocolError, OSError, TimeoutError) as exc:
            last_exc = exc
            if attempt >= retries:
                raise
            delay = min(10.0, base * (2 ** attempt))
            sleep_fn(delay)

    assert last_exc is not None
    raise last_exc


def fetch_with_cache_and_backoff(
    *,
    cache_key: str,
    source_name: str,
    fetch_fn: Callable[[], T],
    serialize_fn: Callable[[T], Any],
    deserialize_fn: Callable[[Any], T],
    ttl_seconds: int,
    db_path: Path | str | None = None,
    force_refresh: bool = False,
    offline_only: bool = False,
    max_retries: int | None = None,
    backoff_base: float | None = None,
    rate_limiter: SlidingWindowRateLimiter | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[T | None, FetchSourceMode | None, Exception | None]:
    """3-tier collector fetch: fresh SQLite cache -> live HTTP w/ backoff -> stale SQLite cache."""
    if not force_refresh:
        try:
            fresh = cache_get(cache_key, allow_expired=False, db_path=db_path)
            if fresh is not None:
                return deserialize_fn(fresh), FetchSourceMode.CACHE_FRESH, None
        except Exception:
            pass

    last_error: Exception | None = None
    if not offline_only:
        try:
            live_val = retry_with_backoff(
                fetch_fn,
                max_retries=max_retries,
                backoff_base=backoff_base,
                rate_limiter=rate_limiter,
                sleep_fn=sleep_fn,
            )
            try:
                cache_set(
                    cache_key,
                    source_name,
                    serialize_fn(live_val),
                    ttl_seconds=ttl_seconds,
                    db_path=db_path,
                )
            except Exception:
                pass
            return live_val, FetchSourceMode.LIVE, None
        except Exception as exc:
            last_error = exc

    try:
        stale = cache_get(cache_key, allow_expired=True, db_path=db_path)
        if stale is not None:
            return deserialize_fn(stale), FetchSourceMode.CACHE_STALE_FALLBACK, last_error
    except Exception:
        pass

    return None, None, last_error


_SUBMODULE_EXPORTS: dict[str, tuple[str, ...]] = {
    "arb_cannon.collectors.sec_forensics": (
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
    ),
    "arb_cannon.collectors.macro_market": (
        "GICS_SECTOR_TO_ETF",
        "US_PRIMARY_NYSE_NASDAQ_SEC_FILER_ALLOWLIST",
        "FredObservation",
        "FredSeriesResult",
        "FxRateSnapshot",
        "MacroMarketCollector",
        "MacroSnapshotResult",
        "MarketTelemetry",
        "YFinanceProvider",
        "fetch_fx_rate",
        "fetch_macro_snapshot",
        "fetch_market_telemetry",
    ),
    "arb_cannon.collectors.wire_ingest": (
        "FeedFetchStatus",
        "ParsedScoop",
        "ScoopJsonRequest",
        "ScoopPasteRequest",
        "WireIngestCollector",
        "WireItem",
        "WirePollResult",
        "parse_scoop",
        "poll_rss_feeds",
    ),
}

_ATTR_TO_MODULE: dict[str, str] = {
    attr: mod_name
    for mod_name, attrs in _SUBMODULE_EXPORTS.items()
    for attr in attrs
}
_SUBMODULE_SHORT_NAMES = frozenset({"sec_forensics", "macro_market", "wire_ingest"})


def __getattr__(name: str) -> Any:
    if name in _SUBMODULE_SHORT_NAMES:
        return import_module(f"arb_cannon.collectors.{name}")
    mod_name = _ATTR_TO_MODULE.get(name)
    if mod_name is not None:
        mod = import_module(mod_name)
        return getattr(mod, name)
    raise AttributeError(f"module 'arb_cannon.collectors' has no attribute {name!r}")


__all__ = [
    "CollectorError",
    "CollectorUnavailableError",
    "FetchSourceMode",
    "HttpResponse",
    "HttpStatusError",
    "HttpTransport",
    "IPv4HttpxTransport",
    "SEC_RATE_LIMITER",
    "SlidingWindowRateLimiter",
    "close_default_transport",
    "fetch_with_cache_and_backoff",
    "get_default_transport",
    "get_shared_sec_rate_limiter",
    "resolve_sec_user_agent",
    "retry_with_backoff",
    *_ATTR_TO_MODULE.keys(),
]
