"""Web search behind one interface (03 §2.1): Brave's documented API and the
operator's own SearXNG container.

Two engines, each only when it is configured: ``search_brave`` needs
``BRAVE_API_KEY`` and is metered (``serp_brave``); ``search_searxng`` needs
``SEARXNG_URL`` and costs nothing (``serp_searxng`` only counts the calls).
The night Yandex tier and the direct DuckDuckGo page of 03 §2.1 are not
built: SearXNG already asks DuckDuckGo.

The parsers and ``classify_hit`` are pure. ``SerpClient`` is the only module
that asks a search host, and the only one that may skip robots.txt for it.
"""

from __future__ import annotations

import json
import logging
import re
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from html import unescape
from typing import Any, Final, Literal
from urllib.parse import urlsplit

from clientscrapper.config import settings
from clientscrapper.services import usage
from clientscrapper.services.http import (
    BudgetExhausted,
    Fetcher,
    FetchResult,
    HostPaused,
    PageBudget,
    PaidCall,
    host_of,
)

log = logging.getLogger(__name__)

Engine = Literal["search_brave", "search_searxng"]
QueryLang = Literal["ru", "uz", "en"]
HitKind = Literal[
    "instagram_profile",
    "instagram_post",
    "telegram_channel",
    "telegram_post",
    "olx_listing",
    "olx_seller",
    "facebook_page",
    "directory_card",
    "company_site",
    "news",
    "noise",
]

BRAVE: Final[Engine] = "search_brave"
SEARXNG: Final[Engine] = "search_searxng"
BRAVE_URL: Final = "https://api.search.brave.com/res/v1/web/search"
# What the container asks (searxng/settings.yml). Not Startpage and Mojeek,
# which 03 §2.1 also names: SearXNG reaches them by solving a CAPTCHA.
SEARXNG_ENGINES: Final = "duckduckgo,brave"
HITS_PER_QUERY: Final = 20
# Fewer hits than this and the next engine is asked (03 §2.1 routing).
ENOUGH_HITS: Final = 3
# A key the API refuses, or a month's credit used up, does not heal in an
# hour: the engine rests until the next day's runs.
ENGINE_REST: Final = timedelta(hours=20)


@dataclass(frozen=True, slots=True)
class SerpQuery:
    text: str
    lang: QueryLang
    site: str | None = None  # "t.me", ".uz": every hit is on it, or dropped
    freshness: str | None = None  # Brave's pd|pw|pm|py

    @property
    def q(self) -> str:
        return f"site:{self.site} {self.text}" if self.site else self.text


@dataclass(frozen=True, slots=True)
class SerpHit:
    engine: Engine
    rank: int
    url: str
    host: str
    title: str
    snippet: str
    fetched_at: datetime


# --- what a hit is -----------------------------------------------------------

DIRECTORY_HOSTS: Final = frozenset(
    {
        "goldenpages.uz",
        "yellowpages.uz",
        "top.uz",
        "glotr.uz",
        "prom.uz",
        "flagma.uz",
        "orginfo.uz",
        "2gis.uz",
        "uztender.com",
        "hh.uz",
        "hh.ru",
        "enfsolar.com",
        "all.biz",
        "optlist.ru",
    }
)
NEWS_HOSTS: Final = frozenset(
    {
        "spot.uz",
        "kun.uz",
        "gazeta.uz",
        "daryo.uz",
        "uznews.uz",
        "podrobno.uz",
        "review.uz",
        "afisha.uz",
    }
)
# Nobody's own site: encyclopaedias, video, social networks without a page we
# read, marketplaces, app stores and the state.
NOISE_HOSTS: Final = frozenset(
    {
        "wikipedia.org",
        "youtube.com",
        "youtu.be",
        "tiktok.com",
        "pinterest.com",
        "linkedin.com",
        "x.com",
        "twitter.com",
        "vk.com",
        "ok.ru",
        "reddit.com",
        "wildberries.ru",
        "wildberries.uz",
        "ozon.ru",
        "avito.ru",
        "market.yandex.ru",
        "uzum.uz",
        "aliexpress.com",
        "aliexpress.ru",
        "alibaba.com",
        "1688.com",
        "made-in-china.com",
        "play.google.com",
        "apps.apple.com",
        "gov.uz",
        "lex.uz",
    }
)
_NOT_A_PAGE = re.compile(r"\.(?:pdf|docx?|xlsx?|pptx?|zip|rar|jpe?g|png|mp4)$", re.I)
_INSTAGRAM_POST = re.compile(r"^/(?:[\w.]+/)?(?:p|reel|reels|tv)/([\w-]+)")
_INSTAGRAM_PROFILE = re.compile(r"^/([A-Za-z0-9._]{1,30})/?$")
_INSTAGRAM_RESERVED = frozenset(
    {"explore", "accounts", "about", "directory", "stories", "p", "reel", "reels", "tv"}
)
_TG_NAME = r"([A-Za-z][A-Za-z0-9_]{3,31})"
_TG_POST = re.compile(rf"^/(?:s/)?{_TG_NAME}/(\d+)/?$")
_TG_CHANNEL = re.compile(rf"^/(?:s/)?{_TG_NAME}/?$")
_TG_RESERVED = frozenset(
    {"joinchat", "share", "addstickers", "proxy", "socks", "login", "iv", "contact"}
)
_OLX_LISTING = re.compile(r"/d/.*-ID(\w+)\.html$")
_OLX_SELLER = re.compile(r"/list/user/(\w+)")


def _on(host: str, hosts: frozenset[str]) -> bool:
    """The host itself or a subdomain of one of ``hosts``."""
    labels = host.split(".")
    return any(".".join(labels[i:]) in hosts for i in range(len(labels) - 1))


def classify_hit(url: str) -> tuple[HitKind, dict[str, str]]:
    """What one result address is, with the ids its address already carries.
    Only the address is read, never the title."""
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
    except ValueError:
        return "noise", {}
    if parts.scheme not in ("http", "https") or "." not in host:
        return "noise", {}
    path = parts.path or "/"
    if _on(host, frozenset({"instagram.com"})):
        if post := _INSTAGRAM_POST.match(path):
            return "instagram_post", {"shortcode": post[1]}
        name = _INSTAGRAM_PROFILE.match(path)
        if name and name[1].lower() not in _INSTAGRAM_RESERVED:
            return "instagram_profile", {"username": name[1].lower()}
        return "noise", {}
    if host in ("t.me", "telegram.me"):
        if (hit := _TG_POST.match(path)) and hit[1].lower() not in _TG_RESERVED:
            return "telegram_post", {"username": hit[1].lower(), "post": hit[2]}
        if (hit := _TG_CHANNEL.match(path)) and hit[1].lower() not in _TG_RESERVED:
            return "telegram_channel", {"username": hit[1].lower()}
        return "noise", {}
    if _on(host, frozenset({"olx.uz"})):
        if hit := _OLX_LISTING.search(path):
            return "olx_listing", {"listing": hit[1]}
        if hit := _OLX_SELLER.search(path):
            return "olx_seller", {"seller": hit[1]}
        return "noise", {}
    if _on(host, frozenset({"facebook.com"})):
        return "facebook_page", {}
    if _on(host, DIRECTORY_HOSTS):
        return "directory_card", {}
    if _on(host, NEWS_HOSTS):
        return "news", {}
    if _on(host, NOISE_HOSTS) or _NOT_A_PAGE.search(path):
        return "noise", {}
    return "company_site", {"domain": host.removeprefix("www.")}


# --- the two answers ---------------------------------------------------------

_TAG = re.compile(r"<[^>]+>")


def _text(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(unescape(_TAG.sub("", value)).split())


def _hits(
    rows: Any, *, engine: Engine, snippet: str, fetched_at: datetime
) -> list[SerpHit]:
    found: list[SerpHit] = []
    seen: set[str] = set()
    for row in rows if isinstance(rows, list) else []:
        url = row.get("url") if isinstance(row, dict) else None
        if not isinstance(url, str) or url in seen:
            continue
        try:
            host = urlsplit(url).hostname
        except ValueError:
            continue
        if not host:
            continue
        seen.add(url)
        found.append(
            SerpHit(
                engine=engine,
                rank=len(found) + 1,
                url=url,
                host=host.lower(),
                title=_text(row.get("title")),
                snippet=_text(row.get(snippet)),
                fetched_at=fetched_at,
            )
        )
    return found


def _json(body: bytes) -> Mapping[str, Any]:
    """The answer's object; ``ValueError`` for anything else."""
    data = json.loads(body)
    if not isinstance(data, dict):
        raise ValueError("a search answer is a JSON object")
    return data


def parse_brave(body: bytes, *, fetched_at: datetime) -> list[SerpHit]:
    """``web.results[].{url,title,description}``; no ``web`` = no results."""
    web = _json(body).get("web")
    rows = web.get("results") if isinstance(web, dict) else None
    return _hits(rows, engine=BRAVE, snippet="description", fetched_at=fetched_at)


def parse_searxng(
    body: bytes, *, fetched_at: datetime
) -> tuple[list[SerpHit], list[str]]:
    """``results[].{url,title,content}`` and the names of the engines that did
    not answer: no hits with one of those is a failure, not «nothing found»."""
    data = _json(body)
    rows = data.get("results")
    silent = data.get("unresponsive_engines")
    names = [
        str(e[0]) if isinstance(e, list) and e else str(e)
        for e in (silent if isinstance(silent, list) else [])
    ]
    hits = _hits(rows, engine=SEARXNG, snippet="content", fetched_at=fetched_at)
    return hits, names


def on_site(hit: SerpHit, site: str | None) -> bool:
    """Engines treat ``site:`` as advice: a hit elsewhere is dropped."""
    if site is None:
        return True
    if site.startswith("."):
        return hit.host.endswith(site)
    return hit.host == site or hit.host.endswith(f".{site}")


# --- the client --------------------------------------------------------------


def brave_cost() -> Decimal:
    """One Brave request's price."""
    cost = usage.unit_cost("serp_brave", 1)
    if cost is None:
        raise ValueError("serp_brave has no price")
    return cost


def configured_engines() -> tuple[Engine, ...]:
    """The engines this deployment has: a blank key or URL is an engine off."""
    found: list[Engine] = []
    if settings.brave_api_key.strip():
        found.append(BRAVE)
    if settings.searxng_url.strip():
        found.append(SEARXNG)
    return tuple(found)


def engines_for(query: SerpQuery) -> tuple[Engine, ...]:
    """Who is asked, in order: Brave honours ``site:`` and knows English;
    Russian and Uzbek text goes to the free engine first."""
    first: tuple[Engine, ...] = (
        (BRAVE, SEARXNG) if query.site or query.lang == "en" else (SEARXNG, BRAVE)
    )
    have = configured_engines()
    return tuple(e for e in first if e in have)


@dataclass(slots=True)
class SerpAnswer:
    """``answered`` False: no engine could be asked or none replied — the
    query is owed, not empty."""

    hits: list[SerpHit] = field(default_factory=list)
    answered: bool = False


class SerpClient:
    """One run's searches. ``caps`` bounds the calls per engine; an engine
    that refuses (a key, a cap, a breaker) is out for the rest of the run and
    the other one goes on. The page budget and the run's deadline propagate:
    they stop the run, not an engine."""

    def __init__(
        self,
        fetcher: Fetcher,
        *,
        clock: Callable[[], datetime] | None = None,
        caps: Mapping[Engine, int] | None = None,
    ) -> None:
        self._fetcher = fetcher
        self._clock = clock or (lambda: datetime.now(settings.tz))
        self._caps = dict(caps or {})
        self.calls: Counter[str] = Counter()
        self.out: dict[Engine, str] = {}
        # For the runner: the engine's own source row is paused, not the run's.
        self.blocks: dict[str, HostPaused] = {}
        # The last money refusal, for a caller that defers on a day's cap.
        self.refused: BudgetExhausted | None = None

    def available(self, query: SerpQuery) -> tuple[Engine, ...]:
        return tuple(
            e
            for e in engines_for(query)
            if e not in self.out and self.calls[e] < self._caps.get(e, 1_000_000)
        )

    async def search(
        self,
        query: SerpQuery,
        *,
        budget: PageBudget,
        engines: Sequence[Engine] | None = None,
    ) -> SerpAnswer:
        best = SerpAnswer()
        for engine in self.available(query):
            if engines is not None and engine not in engines:
                continue
            hits = await self._ask(engine, query, budget)
            if hits is None:
                continue
            best.answered = True
            kept = [h for h in hits if on_site(h, query.site)]
            if len(kept) > len(best.hits):
                best.hits = kept
            if len(best.hits) >= ENOUGH_HITS:
                break
        return best

    async def _ask(
        self, engine: Engine, query: SerpQuery, budget: PageBudget
    ) -> list[SerpHit] | None:
        """The engine's hits, or None when it gave no answer."""
        self.calls[engine] += 1
        try:
            got = await (self._brave if engine == BRAVE else self._searxng)(query, budget)
        except BudgetExhausted as exc:
            if exc.reason in ("pages", "deadline"):
                raise
            self.out[engine] = exc.detail or exc.reason
            self.refused = exc
            return None
        except HostPaused as exc:
            self.out[engine] = "blocked"
            self.blocks[engine] = exc
            return None
        except Exception as exc:  # a transport failure costs this query only
            log.warning("serp_failed", extra={"engine": engine, "error": str(exc)[:200]})
            return None
        if got.status in (401, 402, 403):
            # A refused key or no credit left: asking again changes nothing.
            self.out[engine] = f"http_{got.status}"
            self.blocks[engine] = HostPaused(
                host_of(got.url) or engine, self._clock() + ENGINE_REST
            )
            return None
        if got.status != 200:
            return None
        try:
            if engine == BRAVE:
                return parse_brave(got.body, fetched_at=got.fetched_at)
            hits, silent = parse_searxng(got.body, fetched_at=got.fetched_at)
        except ValueError:
            log.warning("serp_unreadable", extra={"engine": engine})
            return None
        return None if not hits and silent else hits

    async def _brave(self, query: SerpQuery, budget: PageBudget) -> FetchResult:
        cost = brave_cost()
        params: dict[str, str] = {
            "q": query.q,
            "count": str(HITS_PER_QUERY),
            "country": "ALL",
        }
        if query.lang != "uz":  # Brave has no Uzbek; it guesses better unhinted
            params["search_lang"] = query.lang
        if query.freshness:
            params["freshness"] = query.freshness
        return await self._fetcher.get(
            BRAVE_URL,
            source=BRAVE,
            budget=budget,
            params=params,
            headers={
                "X-Subscription-Token": settings.brave_api_key.strip(),
                "Accept": "application/json",
            },
            cache=False,
            obey_robots=False,
            paid=PaidCall(
                operation="serp_brave",
                est_usd=cost,
                price=lambda _: usage.Priced(cost_usd=cost, units=Decimal(1)),
            ),
        )

    async def _searxng(self, query: SerpQuery, budget: PageBudget) -> FetchResult:
        return await self._fetcher.get(
            f"{settings.searxng_url.strip().rstrip('/')}/search",
            source=SEARXNG,
            budget=budget,
            params={
                "q": query.q,
                "format": "json",
                "language": query.lang,
                "categories": "general",
                "engines": SEARXNG_ENGINES,
            },
            cache=False,
            obey_robots=False,
            paid=PaidCall(
                operation="serp_searxng",
                est_usd=Decimal(0),
                price=lambda _: usage.Priced(cost_usd=Decimal(0), units=Decimal(1)),
            ),
        )
