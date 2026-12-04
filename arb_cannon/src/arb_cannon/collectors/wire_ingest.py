"""Free RSS wire poller (PRNewswire, SEC 8-K, GlobeNewswire 403-safe) & paste/JSON scoop parser."""

from __future__ import annotations

import hashlib
import json
import re
import xml.etree.ElementTree as ET
from collections.abc import Mapping
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from arb_cannon.collectors import (
    FetchSourceMode,
    HttpStatusError,
    HttpTransport,
    SlidingWindowRateLimiter,
    fetch_with_cache_and_backoff,
    get_default_transport,
    get_shared_sec_rate_limiter,
    resolve_sec_user_agent,
)
from arb_cannon.collectors.macro_market import MacroMarketCollector
from arb_cannon.config import (
    RulesConfig,
    TickerStr,
    ensure_no_blocked_tickers_in_text,
    get_rules,
    scan_text_for_blocked_tickers,
    validate_ticker_allowed,
)
from arb_cannon.engine.gates import (
    ConsiderationType,
    DealValuationInput,
    Gate1WireInput,
    Gate2TrackInput,
    MisreadType,
    QuoteBasis,
)

_DOMAIN_TO_OUTLET: dict[str, str] = {
    "wsj.com": "WSJ",
    "bloomberg.com": "BLOOMBERG",
    "reuters.com": "REUTERS",
    "ft.com": "FT",
    "cnbc.com": "CNBC",
    "sec.gov": "SEC_8K",
    "six-group.com": "SIX_AD_HOC",
    "betaville.co.uk": "BETAVILLE",
    "benzinga.com": "BENZINGA",
    "seekingalpha.com": "SEEKING_ALPHA",
    "thefly.com": "THE_FLY",
    "x.com": "SOCIAL",
    "twitter.com": "SOCIAL",
    "reddit.com": "SOCIAL",
}

_BYLINE_TO_OUTLET: dict[str, str] = {
    "lauren thomas": "WSJ",
    "laura cooper": "WSJ",
    "dana mattioli": "WSJ",
    "cara lombardo": "WSJ",
    "michelle davis": "BLOOMBERG",
    "ryan gould": "BLOOMBERG",
    "milana vinn": "REUTERS",
    "anirban sen": "REUTERS",
    "david faber": "CNBC",
}

_OUTLET_TEXT_PATTERNS: tuple[tuple[str, str], ...] = (
    ("wall street journal", "WSJ"),
    ("wsj", "WSJ"),
    ("bloomberg", "BLOOMBERG"),
    ("reuters", "REUTERS"),
    ("financial times", "FT"),
    ("cnbc", "CNBC"),
    ("six ad hoc", "SIX_AD_HOC"),
    ("six ad-hoc", "SIX_AD_HOC"),
    ("schedule 13d", "SEC_13D"),
    ("13d", "SEC_13D"),
    ("form 8-k", "SEC_8K"),
    ("8-k", "SEC_8K"),
    ("betaville", "BETAVILLE"),
    ("benzinga", "BENZINGA"),
    ("options flow", "OPTIONS_FLOW"),
    ("unusual whales", "OPTIONS_FLOW"),
    ("plaintiff", "PLAINTIFF_PR"),
    ("seeking alpha", "SEEKING_ALPHA"),
    ("the fly", "THE_FLY"),
    ("prnewswire", "PRNEWSWIRE"),
    ("globenewswire", "GLOBENEWSWIRE"),
)

_MA_KEYWORDS: tuple[str, ...] = (
    "acquire",
    "acquisition",
    "buyout",
    "takeover",
    "merger",
    "advanced talks",
    "nearing a deal",
    "finalizing terms",
    "definitive agreement",
    "item 1.01",
    "take-private",
    "going private",
    "tender offer",
    "strategic alternatives",
)

_SIGNED_8K_HINTS: tuple[str, ...] = (
    "signed 8-k",
    "signed an 8-k",
    "item 1.01",
    "entered into a definitive",
    "signed a definitive agreement",
    "definitive merger agreement",
)

_HOSTILE_HINTS: tuple[str, ...] = (
    "rejects",
    "rejected",
    "board rejected",
    "hostile",
    "unsolicited",
    "turned down",
    "rebuffed",
)

_ACTIVIST_HINTS: tuple[str, ...] = (
    "activist",
    "urges sale",
    "urges board to sell",
    "pushes for sale",
    "open letter",
)

_EXCLUSIVITY_HINTS: tuple[str, ...] = (
    "exclusivity",
    "exclusive talks",
    "entered into exclusivity",
)

_STOCK_HINTS: tuple[str, ...] = (
    "all-stock",
    "all stock",
    "stock-for-stock",
    "stock deal",
    "share exchange",
)

_MIXED_HINTS: tuple[str, ...] = (
    "cash and stock",
    "cash-and-stock",
    "cash plus stock",
)

_ANTITRUST_HINTS: tuple[str, ...] = (
    "#1 vs #2",
    "#1 vs. #2",
    "duopoly",
    "ftc",
    "doj",
    "antitrust",
    "horizontal overlap",
    "cfius",
)

_TICKER_TOKEN_RE = re.compile(
    r"(?:\$([A-Z]{1,5})|\((?:NASDAQ|NYSE|AMEX)\s*:\s*([A-Z]{1,5})\)|\b(?:NASDAQ|NYSE)\s*:\s*([A-Z]{1,5})\b)"
)
_EUR_RANGE_SH_RE = re.compile(
    r"(?:EUR|€)\s*(\d+(?:\.\d+)?)\s*(?:-|to)\s*(?:EUR|€)?\s*(\d+(?:\.\d+)?)\s*(?:/share|/sh|per\s+share|a\s+share)\b",
    re.IGNORECASE,
)
_USD_RANGE_SH_RE = re.compile(
    r"\$\s*(\d+(?:\.\d+)?)\s*(?:-|to)\s*\$?\s*(\d+(?:\.\d+)?)\s*(?:/share|/sh|per\s+share|a\s+share)\b",
    re.IGNORECASE,
)
_EUR_RANGE_USD_RE = re.compile(
    r"(?:EUR|€)\s*(\d+(?:\.\d+)?)\s*(?:(billion|million|B|M)\b)?\s*(?:-|to)\s*(?:EUR|€)?\s*(\d+(?:\.\d+)?)\s*(billion|million|B|M)\b(?:\s*(enterprise\s+value|equity\s+value|EV|EqV)\b)?",
    re.IGNORECASE,
)
_USD_RANGE_AMT_RE = re.compile(
    r"\$\s*(\d+(?:\.\d+)?)\s*(?:(billion|million|B|M)\b)?\s*(?:-|to)\s*\$?\s*(\d+(?:\.\d+)?)\s*(billion|million|B|M)\b(?:\s*(enterprise\s+value|equity\s+value|EV|EqV)\b)?",
    re.IGNORECASE,
)
_EUR_PER_SHARE_RE = re.compile(
    r"(?:EUR|€)\s*(\d+(?:\.\d+)?)\s*(?:/share|/sh|per\s+share|a\s+share)\b",
    re.IGNORECASE,
)
_USD_PER_SHARE_RE = re.compile(
    r"\$\s*(\d+(?:\.\d+)?)\s*(?:/share|/sh|per\s+share|a\s+share)\b",
    re.IGNORECASE,
)
_EUR_AMT_RE = re.compile(
    r"(?:EUR|€)\s*(\d+(?:\.\d+)?)\s*(billion|million|B|M)\b(?:\s*(enterprise\s+value|equity\s+value|EV|EqV)\b)?",
    re.IGNORECASE,
)
_USD_AMT_RE = re.compile(
    r"\$\s*(\d+(?:\.\d+)?)\s*(billion|million|B|M)\b(?:\s*(enterprise\s+value|equity\s+value|EV|EqV)\b)?",
    re.IGNORECASE,
)


class WireItem(BaseModel):
    model_config = ConfigDict(frozen=True)

    item_id: str
    feed_name: str
    title: str
    source_outlet: str
    link: str = ""
    published_at_utc: str
    summary: str = ""
    detected_ticker: TickerStr | None = None
    is_ma_relevant: bool = False
    blocked_compliance_hit: bool = False

    @model_validator(mode="after")
    def _validate_no_blocked_tickers(self) -> WireItem:
        ensure_no_blocked_tickers_in_text(self.title)
        ensure_no_blocked_tickers_in_text(self.summary)
        ensure_no_blocked_tickers_in_text(self.source_outlet)
        ensure_no_blocked_tickers_in_text(self.link)
        return self


class FeedFetchStatus(BaseModel):
    model_config = ConfigDict(frozen=True)

    feed_name: str
    url: str
    status: Literal["OK", "CACHE_FRESH", "CACHE_STALE_FALLBACK", "BLOCKED_403", "ERROR", "OFFLINE_SKIPPED"]
    http_status: int | None = None
    item_count: int = 0
    filtered_blocked_count: int = 0
    error_message: str | None = None


class WirePollResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    items: tuple[WireItem, ...]
    feed_statuses: tuple[FeedFetchStatus, ...]
    source_mode: FetchSourceMode
    fetched_at_utc: str


class ScoopPasteRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    headline: str = Field(min_length=1)
    raw_text: str = ""
    url: str | None = None
    source_outlet: str | None = None
    ticker: TickerStr | None = None
    published_at_utc: datetime | None = None
    eur_usd_fx_rate: float | None = Field(default=None, gt=0.0)
    acquirer_name: str | None = None
    target_name: str | None = None
    buyer_type: Literal["STRATEGIC", "PE_SPONSOR", "CONSORTIUM", "UNKNOWN"] = "STRATEGIC"
    buyer_sp_rating: str | None = None
    buyer_moodys_rating: str | None = None
    active_human_monitoring: bool = False
    unattended_resting_bid: bool = False
    user_adverse_selection_confirmed: bool = False
    user_adverse_selection_rationale: str | None = None

    @field_validator("headline")
    @classmethod
    def _validate_headline_nonempty(cls, v: str) -> str:
        stripped = v.strip()
        if not stripped:
            raise ValueError("headline cannot be empty or whitespace")
        return stripped

    @model_validator(mode="after")
    def _validate_text_compliance(self) -> ScoopPasteRequest:
        for txt in (
            self.headline,
            self.raw_text,
            self.url,
            self.source_outlet,
            self.acquirer_name,
            self.target_name,
            self.buyer_sp_rating,
            self.buyer_moodys_rating,
            self.user_adverse_selection_rationale,
        ):
            if txt:
                ensure_no_blocked_tickers_in_text(txt)
        return self


class ScoopJsonRequest(ScoopPasteRequest):
    """Structured JSON scoop ingestion payload (inherits hard GOOG/GOOGL validation)."""


class ParsedScoop(BaseModel):
    model_config = ConfigDict(frozen=True)

    ticker: TickerStr | None = None
    target_name: str | None = None
    acquirer_name: str | None = None
    source_outlet: str
    source_tier: Literal["TIER_1", "BLOCKED", "NON_TIER_1"]
    headline: str
    scoop_text: str
    url: str | None = None
    scoop_timestamp_utc: datetime
    confirms_two_way_talks: bool
    is_signed_8k: bool
    is_hostile_or_board_rejected: bool
    is_unilateral_activist: bool
    is_unanchored: bool
    has_near_term_phrasing: bool
    has_uncommitted_or_complex_lbo_debt: bool
    has_formal_exclusivity_pr: bool
    quote_basis: QuoteBasis
    p_raw_per_share: float | None = None
    headline_amount_usd: float | None = None
    v_low: float | None = None
    v_high: float | None = None
    original_currency: Literal["USD", "EUR"] = "USD"
    original_amount: float | None = None
    fx_rate_used: float | None = None
    suggested_misread_type: MisreadType = MisreadType.NONE
    consideration_hint: ConsiderationType = ConsiderationType.ALL_CASH
    antitrust_risk_hints: tuple[str, ...] = ()
    buyer_type: Literal["STRATEGIC", "PE_SPONSOR", "CONSORTIUM", "UNKNOWN"] = "STRATEGIC"
    buyer_sp_rating: str | None = None
    buyer_moodys_rating: str | None = None
    active_human_monitoring: bool = False
    unattended_resting_bid: bool = False
    user_adverse_selection_confirmed: bool = False
    user_adverse_selection_rationale: str | None = None

    def to_gate1_wire_input(self) -> Gate1WireInput:
        return Gate1WireInput(
            source_outlet=self.source_outlet,
            headline=self.headline,
            scoop_text=self.scoop_text,
            confirms_two_way_talks=self.confirms_two_way_talks,
            is_signed_8k=self.is_signed_8k,
            is_hostile_or_board_rejected=self.is_hostile_or_board_rejected,
            is_unilateral_activist=self.is_unilateral_activist,
            is_unanchored=self.is_unanchored,
        )

    def to_valuation_input(self) -> DealValuationInput | None:
        if self.is_unanchored:
            return None
        return DealValuationInput(
            quote_basis=self.quote_basis,
            p_raw_per_share=self.p_raw_per_share,
            headline_amount_usd=self.headline_amount_usd,
            v_low=self.v_low,
            v_high=self.v_high,
        )

    def to_track_input_defaults(self) -> Gate2TrackInput:
        return Gate2TrackInput(
            has_near_term_phrasing=self.has_near_term_phrasing,
            has_uncommitted_or_complex_lbo_debt=self.has_uncommitted_or_complex_lbo_debt,
            has_formal_exclusivity_pr=self.has_formal_exclusivity_pr,
            buyer_type=self.buyer_type,
            single_buyer=self.buyer_type != "CONSORTIUM",
            buyer_sp_rating=self.buyer_sp_rating,
            buyer_moodys_rating=self.buyer_moodys_rating,
            has_lbo_or_preferred_syndication=self.has_uncommitted_or_complex_lbo_debt,
            active_human_monitoring=self.active_human_monitoring,
            unattended_resting_bid=self.unattended_resting_bid,
            misread_type=self.suggested_misread_type,
            user_adverse_selection_confirmed=self.user_adverse_selection_confirmed,
            user_adverse_selection_rationale=self.user_adverse_selection_rationale,
        )


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _utc_now_iso() -> str:
    return _utc_now().strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_pub_date(raw: str | None) -> str:
    if not raw:
        return _utc_now_iso()
    s = raw.strip()
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError):
        return _utc_now_iso()


def _extract_ticker_from_text(text: str) -> str | None:
    for m in _TICKER_TOKEN_RE.finditer(text):
        cand = next((g for g in m.groups() if g), None)
        if cand:
            return validate_ticker_allowed(cand)
    return None


def _scale_unit_to_usd(amount: float, unit_str: str) -> float:
    u = unit_str.strip().lower()
    if u in {"b", "billion"}:
        return amount * 1_000_000_000.0
    return amount * 1_000_000.0


def _detect_outlet(explicit: str | None, url: str | None, text: str, rules: RulesConfig) -> tuple[str, Literal["TIER_1", "BLOCKED", "NON_TIER_1"]]:
    outlet: str | None = None
    if explicit and explicit.strip():
        outlet = " ".join(explicit.strip().upper().split()).replace(" ", "_").replace("-", "_")
        aliases = {
            "WALL_STREET_JOURNAL": "WSJ",
            "THE_WALL_STREET_JOURNAL": "WSJ",
            "FINANCIAL_TIMES": "FT",
            "8_K": "SEC_8K",
            "8K": "SEC_8K",
            "13D": "SEC_13D",
            "SIX_AD_HOC": "SIX_AD_HOC",
        }
        outlet = aliases.get(outlet, outlet)

    if outlet is None and url:
        cleaned_url = url.strip()
        parsed = urlparse(cleaned_url if "://" in cleaned_url else f"https://{cleaned_url.lstrip('/')}")
        host = parsed.netloc.lower()
        for domain, mapped in _DOMAIN_TO_OUTLET.items():
            if host == domain or host.endswith(f".{domain}"):
                outlet = mapped
                break

    lower = text.lower()
    if outlet is None:
        for byline, mapped in _BYLINE_TO_OUTLET.items():
            if byline in lower:
                outlet = mapped
                break

    if outlet is None:
        for pat, mapped in _OUTLET_TEXT_PATTERNS:
            if pat in lower:
                outlet = mapped
                break

    if outlet is None:
        outlet = "UNKNOWN"

    if outlet in rules.gate1.blocked_outlets:
        tier: Literal["TIER_1", "BLOCKED", "NON_TIER_1"] = "BLOCKED"
    elif outlet in rules.gate1.tier1_outlets:
        tier = "TIER_1"
    else:
        tier = "NON_TIER_1"
    return outlet, tier


def _parse_feed_xml(feed_name: str, xml_text: str) -> tuple[list[WireItem], int]:
    root = ET.fromstring(xml_text)
    items: list[WireItem] = []
    blocked_hits = 0

    default_outlet = {
        "prnewswire": "PRNEWSWIRE",
        "globenewswire": "GLOBENEWSWIRE",
        "sec_8k": "SEC_8K",
    }.get(feed_name.lower(), feed_name.upper())

    def _strip_ns(tag: str) -> str:
        return tag.split("}", 1)[-1].lower()

    # Support both RSS 2.0 (<item>) and Atom (<entry>)
    entries: list[ET.Element] = []
    for elem in root.iter():
        local = _strip_ns(elem.tag)
        if local in {"item", "entry"}:
            entries.append(elem)

    for entry in entries:
        title = ""
        link = ""
        pub = ""
        summary = ""
        for child in entry:
            ctag = _strip_ns(child.tag)
            ctext = (child.text or "").strip()
            if ctag == "title" and not title:
                title = ctext
            elif ctag == "link":
                href = (child.attrib.get("href") or "").strip()
                link = href or ctext or link
            elif ctag in {"pubdate", "updated", "published"} and not pub:
                pub = ctext
            elif ctag in {"description", "summary", "content"} and not summary:
                summary = ctext

        if not title:
            continue

        combined = f"{title} {summary} {link}"
        if scan_text_for_blocked_tickers(combined):
            blocked_hits += 1
            continue

        try:
            detected = _extract_ticker_from_text(f"{title} {summary}")
        except ValueError:
            blocked_hits += 1
            continue

        lower = f"{title} {summary}".lower()
        is_ma = any(kw in lower for kw in _MA_KEYWORDS)
        item_id = hashlib.sha256(f"{feed_name}|{link}|{title}".encode("utf-8")).hexdigest()[:16]
        items.append(
            WireItem(
                item_id=item_id,
                feed_name=feed_name,
                title=title,
                source_outlet=default_outlet,
                link=link,
                published_at_utc=_parse_pub_date(pub),
                summary=summary[:500],
                detected_ticker=detected,
                is_ma_relevant=is_ma,
                blocked_compliance_hit=False,
            )
        )

    return items, blocked_hits


class WireIngestCollector:
    """Zero-paid-API RSS wire poller and deterministic scoop parser."""

    def __init__(
        self,
        *,
        transport: HttpTransport | None = None,
        sec_rate_limiter: SlidingWindowRateLimiter | None = None,
        fx_collector: MacroMarketCollector | None = None,
        db_path: Path | str | None = None,
        user_agent: str | None = None,
        rules: RulesConfig | None = None,
        offline_only: bool = False,
    ) -> None:
        self.rules = rules or get_rules()
        self.transport = transport or get_default_transport()
        self.sec_rate_limiter = sec_rate_limiter or get_shared_sec_rate_limiter(self.rules)
        self.db_path = db_path
        self.user_agent = resolve_sec_user_agent(user_agent, self.rules)
        self.offline_only = offline_only
        self.fx_collector = fx_collector or MacroMarketCollector(
            transport=self.transport,
            db_path=db_path,
            rules=self.rules,
            offline_only=offline_only,
        )

    def poll_rss_feeds(
        self,
        *,
        feeds: Mapping[str, str] | None = None,
        ma_only: bool = False,
        force_refresh: bool = False,
    ) -> WirePollResult:
        feed_map = dict(feeds or self.rules.collectors.rss_feeds)
        all_items: list[WireItem] = []
        statuses: list[FeedFetchStatus] = []
        seen_ids: set[str] = set()
        modes: list[FetchSourceMode] = []

        for feed_name, url in feed_map.items():
            is_sec = "sec.gov" in url.lower() or feed_name.lower() == "sec_8k"
            headers = {
                "User-Agent": self.user_agent if is_sec else "Mozilla/5.0 (compatible; ArbCannonMonitor/2.0)",
                "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml;q=0.9",
            }
            limiter = self.sec_rate_limiter if is_sec else None

            def _fetch_feed(target_url: str = url, req_headers: dict[str, str] = headers) -> dict[str, Any]:
                resp = self.transport.get(
                    target_url,
                    headers=req_headers,
                    timeout=self.rules.collectors.http_timeout_seconds,
                )
                if resp.status_code != 200:
                    raise HttpStatusError(resp.status_code, resp.url or target_url, headers=resp.headers)
                parsed_items, blocked_cnt = _parse_feed_xml(feed_name, resp.text)
                return {
                    "items": [it.model_dump(mode="json") for it in parsed_items],
                    "blocked_count": blocked_cnt,
                }

            payload, mode, err = fetch_with_cache_and_backoff(
                cache_key=f"wire:rss:{feed_name}",
                source_name=f"RSS_{feed_name.upper()}",
                fetch_fn=_fetch_feed,
                serialize_fn=lambda d: d,
                deserialize_fn=lambda d: d,
                ttl_seconds=self.rules.collectors.cache_ttl_8k_seconds,
                db_path=self.db_path,
                force_refresh=force_refresh,
                offline_only=self.offline_only,
                max_retries=self.rules.collectors.max_retries,
                backoff_base=self.rules.collectors.backoff_base_seconds,
                rate_limiter=limiter,
            )

            if isinstance(payload, Mapping) and mode is not None:
                modes.append(mode)
                raw_items = payload.get("items") or []
                filtered_cnt = int(payload.get("blocked_count") or 0)
                kept_for_feed: list[WireItem] = []
                for raw in raw_items:
                    if not isinstance(raw, Mapping):
                        continue
                    # Re-check compliance even on cached payloads
                    combined = (
                        f"{raw.get('title', '')} {raw.get('summary', '')} "
                        f"{raw.get('detected_ticker', '')} {raw.get('link', '')} "
                        f"{raw.get('source_outlet', '')}"
                    )
                    if scan_text_for_blocked_tickers(combined):
                        filtered_cnt += 1
                        continue
                    item = WireItem.model_validate(raw)
                    if ma_only and not item.is_ma_relevant:
                        continue
                    kept_for_feed.append(item)
                    if item.item_id not in seen_ids:
                        seen_ids.add(item.item_id)
                        all_items.append(item)

                st_label: Literal["OK", "CACHE_FRESH", "CACHE_STALE_FALLBACK"] = (
                    "OK"
                    if mode == FetchSourceMode.LIVE
                    else ("CACHE_FRESH" if mode == FetchSourceMode.CACHE_FRESH else "CACHE_STALE_FALLBACK")
                )
                statuses.append(
                    FeedFetchStatus(
                        feed_name=feed_name,
                        url=url,
                        status=st_label,
                        http_status=200 if mode == FetchSourceMode.LIVE else None,
                        item_count=len(kept_for_feed),
                        filtered_blocked_count=filtered_cnt,
                        error_message=str(err) if err else None,
                    )
                )
            else:
                http_code = err.status_code if isinstance(err, HttpStatusError) else None
                if http_code == 403:
                    st_err: Literal["BLOCKED_403", "ERROR", "OFFLINE_SKIPPED"] = "BLOCKED_403"
                elif self.offline_only:
                    st_err = "OFFLINE_SKIPPED"
                else:
                    st_err = "ERROR"
                statuses.append(
                    FeedFetchStatus(
                        feed_name=feed_name,
                        url=url,
                        status=st_err,
                        http_status=http_code,
                        item_count=0,
                        filtered_blocked_count=0,
                        error_message=str(err) if err else "Offline with no cached RSS items",
                    )
                )

        if FetchSourceMode.LIVE in modes:
            agg_mode = FetchSourceMode.LIVE
        elif FetchSourceMode.CACHE_FRESH in modes:
            agg_mode = FetchSourceMode.CACHE_FRESH
        elif FetchSourceMode.CACHE_STALE_FALLBACK in modes:
            agg_mode = FetchSourceMode.CACHE_STALE_FALLBACK
        else:
            agg_mode = FetchSourceMode.CURATED_OFFLINE

        return WirePollResult(
            items=tuple(all_items),
            feed_statuses=tuple(statuses),
            source_mode=agg_mode,
            fetched_at_utc=_utc_now_iso(),
        )

    def parse_scoop(
        self,
        payload: str | Mapping[str, Any] | ScoopPasteRequest | ScoopJsonRequest,
        *,
        allow_fx_fallback: bool = True,
    ) -> ParsedScoop:
        if isinstance(payload, str):
            raw_str = payload.strip()
            if not raw_str:
                raise ValueError("Scoop text cannot be empty")
            ensure_no_blocked_tickers_in_text(raw_str)
            if raw_str.startswith("{"):
                data = json.loads(raw_str)
                req = ScoopJsonRequest.model_validate(data)
            else:
                lines = [ln.strip() for ln in raw_str.splitlines() if ln.strip()]
                req = ScoopPasteRequest(headline=lines[0], raw_text="\n".join(lines[1:]))
        elif isinstance(payload, Mapping):
            req = ScoopJsonRequest.model_validate(payload)
        else:
            req = payload

        combined_text = " ".join(
            part for part in (req.headline, req.raw_text, req.url or "", req.source_outlet or "") if part
        )
        ensure_no_blocked_tickers_in_text(combined_text)

        detected_ticker = req.ticker or _extract_ticker_from_text(f"{req.headline} {req.raw_text}")
        outlet, tier = _detect_outlet(req.source_outlet, req.url, combined_text, self.rules)

        lower = f"{req.headline} {req.raw_text}".lower()
        is_signed_8k = any(p in lower for p in _SIGNED_8K_HINTS)
        is_hostile = any(p in lower for p in _HOSTILE_HINTS)
        is_activist = any(p in lower for p in _ACTIVIST_HINTS)
        confirms_two_way = not is_activist and not any(
            p in lower for p in ("unconfirmed social", "reddit chatter", "options sweep")
        )

        has_near_term = any(p in lower for p in self.rules.tracks.track_2a.near_term_phrases)
        has_bad_lbo = any(p in lower for p in self.rules.tracks.track_2a.disqualifying_financing_phrases)
        has_exclusivity = any(p in lower for p in _EXCLUSIVITY_HINTS)

        if any(p in lower for p in _MIXED_HINTS):
            consideration = ConsiderationType.MIXED_CASH_STOCK
        elif any(p in lower for p in _STOCK_HINTS):
            consideration = ConsiderationType.STOCK
        elif "cvr" in lower or "contingent value right" in lower:
            consideration = ConsiderationType.ALL_CASH_PLUS_CVR
        else:
            consideration = ConsiderationType.ALL_CASH

        antitrust_hints = tuple(h for h in _ANTITRUST_HINTS if h in lower)

        # Valuation & FX extraction
        quote_basis = QuoteBasis.PER_SHARE
        p_raw: float | None = None
        headline_amt: float | None = None
        v_low: float | None = None
        v_high: float | None = None
        orig_ccy: Literal["USD", "EUR"] = "USD"
        orig_amt: float | None = None
        fx_used: float | None = None
        suggested_misread = MisreadType.NONE
        is_unanchored = False

        def _resolve_eur_usd() -> float:
            if req.eur_usd_fx_rate is not None:
                if req.eur_usd_fx_rate <= 0.0:
                    raise ValueError(f"eur_usd_fx_rate must be > 0, got {req.eur_usd_fx_rate}")
                return float(req.eur_usd_fx_rate)
            fx_snap = self.fx_collector.fetch_fx_rate(
                "EUR", "USD", allow_curated_fallback=allow_fx_fallback
            )
            if fx_snap.rate <= 0.0:
                raise ValueError(f"Invalid EUR/USD FX rate: {fx_snap.rate}")
            return fx_snap.rate

        if m := _EUR_RANGE_SH_RE.search(combined_text):
            orig_ccy = "EUR"
            fx_used = _resolve_eur_usd()
            suggested_misread = MisreadType.FX_LAG
            lo, hi = float(m.group(1)), float(m.group(2))
            orig_amt = 0.5 * (lo + hi)
            quote_basis = QuoteBasis.RANGE_PER_SHARE
            v_low, v_high = min(lo, hi) * fx_used, max(lo, hi) * fx_used
        elif m := _USD_RANGE_SH_RE.search(combined_text):
            lo, hi = float(m.group(1)), float(m.group(2))
            quote_basis = QuoteBasis.RANGE_PER_SHARE
            v_low, v_high = min(lo, hi), max(lo, hi)
        elif m := _EUR_RANGE_USD_RE.search(combined_text):
            orig_ccy = "EUR"
            fx_used = _resolve_eur_usd()
            suggested_misread = MisreadType.FX_LAG
            lo = _scale_unit_to_usd(float(m.group(1)), m.group(2) or m.group(4))
            hi = _scale_unit_to_usd(float(m.group(3)), m.group(4))
            qual = (m.group(5) or "").lower()
            orig_amt = 0.5 * (lo + hi)
            quote_basis = QuoteBasis.RANGE_EQV_USD if ("eqv" in qual or "equity" in qual) else QuoteBasis.RANGE_EV_USD
            v_low, v_high = min(lo, hi) * fx_used, max(lo, hi) * fx_used
        elif m := _USD_RANGE_AMT_RE.search(combined_text):
            lo = _scale_unit_to_usd(float(m.group(1)), m.group(2) or m.group(4))
            hi = _scale_unit_to_usd(float(m.group(3)), m.group(4))
            qual = (m.group(5) or "").lower()
            quote_basis = QuoteBasis.RANGE_EQV_USD if ("eqv" in qual or "equity" in qual) else QuoteBasis.RANGE_EV_USD
            v_low, v_high = min(lo, hi), max(lo, hi)
        elif m := _EUR_PER_SHARE_RE.search(combined_text):
            orig_ccy = "EUR"
            fx_used = _resolve_eur_usd()
            suggested_misread = MisreadType.FX_LAG
            orig_amt = float(m.group(1))
            quote_basis = QuoteBasis.PER_SHARE
            p_raw = orig_amt * fx_used
        elif m := _USD_PER_SHARE_RE.search(combined_text):
            quote_basis = QuoteBasis.PER_SHARE
            p_raw = float(m.group(1))
        elif m := _EUR_AMT_RE.search(combined_text):
            orig_ccy = "EUR"
            fx_used = _resolve_eur_usd()
            suggested_misread = MisreadType.FX_LAG
            orig_amt = _scale_unit_to_usd(float(m.group(1)), m.group(2))
            qual = (m.group(3) or "").lower()
            if "ev" in qual or "enterprise" in qual:
                quote_basis = QuoteBasis.EV_USD
            elif "eqv" in qual or "equity" in qual:
                quote_basis = QuoteBasis.EQV_USD
            else:
                quote_basis = QuoteBasis.AMBIGUOUS_USD
            headline_amt = orig_amt * fx_used
        elif m := _USD_AMT_RE.search(combined_text):
            amt = _scale_unit_to_usd(float(m.group(1)), m.group(2))
            qual = (m.group(3) or "").lower()
            if "ev" in qual or "enterprise" in qual:
                quote_basis = QuoteBasis.EV_USD
            elif "eqv" in qual or "equity" in qual:
                quote_basis = QuoteBasis.EQV_USD
                suggested_misread = MisreadType.EV_VS_EQV
            else:
                quote_basis = QuoteBasis.AMBIGUOUS_USD
            headline_amt = amt
        else:
            is_unanchored = True

        scoop_ts = req.published_at_utc or _utc_now()
        if scoop_ts.tzinfo is None:
            scoop_ts = scoop_ts.replace(tzinfo=timezone.utc)
        else:
            scoop_ts = scoop_ts.astimezone(timezone.utc)

        return ParsedScoop(
            ticker=detected_ticker,
            target_name=req.target_name,
            acquirer_name=req.acquirer_name,
            source_outlet=outlet,
            source_tier=tier,
            headline=req.headline,
            scoop_text=req.raw_text,
            url=req.url,
            scoop_timestamp_utc=scoop_ts,
            confirms_two_way_talks=confirms_two_way,
            is_signed_8k=is_signed_8k,
            is_hostile_or_board_rejected=is_hostile,
            is_unilateral_activist=is_activist,
            is_unanchored=is_unanchored,
            has_near_term_phrasing=has_near_term,
            has_uncommitted_or_complex_lbo_debt=has_bad_lbo,
            has_formal_exclusivity_pr=has_exclusivity,
            quote_basis=quote_basis,
            p_raw_per_share=p_raw,
            headline_amount_usd=headline_amt,
            v_low=v_low,
            v_high=v_high,
            original_currency=orig_ccy,
            original_amount=orig_amt,
            fx_rate_used=fx_used,
            suggested_misread_type=suggested_misread,
            consideration_hint=consideration,
            antitrust_risk_hints=antitrust_hints,
            buyer_type=req.buyer_type,
            buyer_sp_rating=req.buyer_sp_rating,
            buyer_moodys_rating=req.buyer_moodys_rating,
            active_human_monitoring=req.active_human_monitoring,
            unattended_resting_bid=req.unattended_resting_bid,
            user_adverse_selection_confirmed=req.user_adverse_selection_confirmed,
            user_adverse_selection_rationale=req.user_adverse_selection_rationale,
        )


def poll_rss_feeds(
    *,
    collector: WireIngestCollector | None = None,
    feeds: Mapping[str, str] | None = None,
    ma_only: bool = False,
    force_refresh: bool = False,
) -> WirePollResult:
    """Poll free RSS feeds (PRNewswire, SEC 8-K, GlobeNewswire) with 403-safe cache fallback."""
    return (collector or WireIngestCollector()).poll_rss_feeds(
        feeds=feeds,
        ma_only=ma_only,
        force_refresh=force_refresh,
    )


def parse_scoop(
    payload: str | Mapping[str, Any] | ScoopPasteRequest | ScoopJsonRequest,
    *,
    collector: WireIngestCollector | None = None,
    fx_collector: MacroMarketCollector | None = None,
    allow_fx_fallback: bool = True,
) -> ParsedScoop:
    """Parse pasted headline/text or JSON scoop into Gate 1/2/5A engine inputs."""
    if collector is None:
        collector = WireIngestCollector(fx_collector=fx_collector)
    return collector.parse_scoop(payload, allow_fx_fallback=allow_fx_fallback)


__all__ = [
    "FeedFetchStatus",
    "ParsedScoop",
    "ScoopJsonRequest",
    "ScoopPasteRequest",
    "WireIngestCollector",
    "WireItem",
    "WirePollResult",
    "parse_scoop",
    "poll_rss_feeds",
]
