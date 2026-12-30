"""T-25 — the search layer (03 §2.1): firms no directory lists.

A run asks a bounded slice of the week's queries (``serp_templates``), sorts
the addresses with ``classify_hit`` and follows two kinds:

* a company's own site: its landing page and one about page are read with
  ``company_site``'s parser, and kept when the page is an Uzbek one (a ``.uz``
  address or a +998 number);
* a public Telegram channel: its username is queued for the reader, which
  reads and never writes.

Every other kind is counted in ``run_meta["hits"]`` and not opened. A query an
engine answered is not asked again for a week, on any engine; a site read is
not read again for a month.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from datetime import datetime, timedelta
from decimal import Decimal
from typing import ClassVar, Final
from urllib.parse import urlsplit

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from clientscrapper.collectors import company_site
from clientscrapper.collectors.base import Budget, Collector, Observation, Placed
from clientscrapper.collectors.serp_templates import queries
from clientscrapper.config import settings
from clientscrapper.db.models import CollectorRun, Company
from clientscrapper.services import chats
from clientscrapper.services.http import (
    BudgetExhausted,
    Fetcher,
    FetchResult,
    HostPaused,
    RobotsDisallowed,
)
from clientscrapper.services.keys import domain_key
from clientscrapper.services.normalise import parse_phones
from clientscrapper.services.serp import (
    Engine,
    SerpClient,
    SerpHit,
    classify_hit,
    configured_engines,
)

SOURCE: Final = "serp_layer"
QUERIES_PER_RUN: Final = 33
# Two runs a day take 20 of the 33 Brave requests a day's cap buys; the rest are
# E5's, which looks for the phones of firms we already know.
CAPS: Final[dict[Engine, int]] = {"search_brave": 10, "search_searxng": 33}
SITES_PER_RUN: Final = 60  # page fetches, landing and about alike
SITES_PER_DAY: Final = 120
QUERY_REST: Final = timedelta(days=7)
SITE_REST: Final = timedelta(days=30)
NOT_CONFIGURED: Final = "neither BRAVE_API_KEY nor SEARXNG_URL is set"


def is_uzbek(page_url: str, observations: Sequence[Observation]) -> bool:
    """The page is a firm of ours to look at: a ``.uz`` address, or a +998
    number on it. A Moscow wholesaler answers the same Russian words."""
    if (urlsplit(page_url).hostname or "").endswith(".uz"):
        return True
    return any(
        phone.e164.startswith("+998")
        for seen in observations
        for raw in seen.phones
        for phone in parse_phones(raw)
    )


class SerpLayer(Collector):
    key: ClassVar[str] = SOURCE
    family: ClassVar[str] = "search"
    phase: ClassVar[int] = 1
    default_cron: ClassVar[str] = "0 10,14 * * *"
    default_rps: ClassVar[float] = 0.3
    default_page_budget: ClassVar[int] = 300
    default_usd_cap: ClassVar[Decimal] = Decimal("1.00")

    def __init__(self, fetcher: Fetcher, serp: object | None = None) -> None:
        super().__init__(fetcher, serp)
        self.channels: dict[str, str] = {}  # username → the query that found it

    @classmethod
    def unavailable(cls) -> str | None:
        return None if configured_engines() else NOT_CONFIGURED

    async def collect(self, session: AsyncSession, budget: Budget) -> list[Observation]:
        now = self.started_at or datetime.now(settings.tz)
        client = SerpClient(self.fetcher, clock=lambda: now, caps=CAPS)
        asked = await recent(session, "queries", since=now - QUERY_REST)
        sites = await recent(session, "sites", since=now - SITE_REST)
        known = {
            d
            for d in await session.scalars(
                sa.select(Company.website_domain).where(
                    Company.website_domain.is_not(None)
                )
            )
            if d
        }
        midnight = now.astimezone(settings.tz).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        today = await _fetched_since(session, midnight)
        kinds: Counter[str] = Counter()
        found: dict[str, SerpHit] = {}  # domain → its first hit
        # Lists the next runs read back, written as the run goes: a run cut
        # short keeps what it already asked.
        done: list[str] = []
        read: list[str] = []
        self.run_meta.update(queries=done, sites=read, site_fetches=0)
        for query in queries(now.astimezone(settings.tz).date()):
            if len(done) >= QUERIES_PER_RUN:
                break
            if query.q in asked or not client.available(query):
                continue
            answer = await client.search(query, budget=budget)
            self.site_blocks.update(client.blocks)
            if not answer.answered:
                continue
            done.append(query.q)
            for hit in answer.hits:
                kind, ids = classify_hit(hit.url)
                kinds[kind] += 1
                if kind in ("telegram_channel", "telegram_post"):
                    self.channels.setdefault(ids["username"], query.q)
                elif kind == "company_site":
                    domain = domain_key(hit.host)
                    if domain and not company_site.is_link_hub(hit.url):
                        found.setdefault(domain, hit)
        self.run_meta.update(
            hits=dict(kinds), calls=dict(client.calls), engines_out=dict(client.out)
        )
        left = min(SITES_PER_RUN, SITES_PER_DAY - today)
        fetched = 0
        for domain, hit in found.items():
            if domain in known or domain in sites:
                continue
            if fetched >= left:
                break
            read.append(domain)
            fetched += await self._read_site(domain, hit, budget, room=left - fetched)
            self.run_meta["site_fetches"] = fetched
        return self.found

    async def _read_site(
        self, domain: str, hit: SerpHit, budget: Budget, *, room: int
    ) -> int:
        """The landing page and one about page; how many were fetched."""
        got = await self._page(f"https://{domain}/", hit.engine, budget)
        if got is None:
            return 1
        seen = _parse(got, hit.engine)
        pages = 1
        about = company_site.about_link(got.body, url=got.final_url)
        if about is not None and pages < room:
            more = await self._page(about, hit.engine, budget)
            pages += 1
            if more is not None:
                seen += _parse(more, hit.engine)
        if is_uzbek(got.final_url, seen):
            self.found.extend(seen)
        return pages

    async def _page(self, url: str, engine: Engine, budget: Budget) -> FetchResult | None:
        return await open_page(
            self.fetcher, url, source=engine, budget=budget, blocks=self.site_blocks
        )

    async def after_write(self, session: AsyncSession, placed: list[Placed]) -> None:
        now = self.started_at or datetime.now(settings.tz)
        queued = 0
        for username in self.channels:
            queued += await chats.enqueue_username(
                session,
                username,
                priority=chats.PRIORITY_RESOLVED,
                now=now,
                by=SOURCE,
            )
        self.run_meta["channels_queued"] = queued


def _parse(got: FetchResult, engine: Engine) -> list[Observation]:
    return company_site.parse_company_site(
        got.body,
        url=got.final_url,
        fetched_at=got.fetched_at,
        raw_sha256=got.sha256,
        content_type=got.headers.get("content-type", "text/html"),
        source=engine,
    )


async def open_page(
    fetcher: Fetcher,
    url: str,
    *,
    source: str,
    budget: Budget,
    blocks: dict[str, HostPaused],
) -> FetchResult | None:
    """A stranger's page, or None. One site's failure costs that site; the
    budget stops the run. ``blocks`` keeps a host's breaker: contained, so it
    is not the run's failure (the runner fails a run on a host nobody
    contained)."""
    try:
        got = await fetcher.get(url, source=source, budget=budget)
    except BudgetExhausted:
        raise
    except HostPaused as exc:
        blocks[exc.host] = exc
        return None
    except RobotsDisallowed:
        return None
    except Exception:
        return None
    return got if got.status == 200 else None


def _runs(since: datetime, source: str = SOURCE) -> tuple[sa.ColumnElement[bool], ...]:
    # A failed run's list counts too: what it asked was answered and paid for.
    return (CollectorRun.source_key == source, CollectorRun.started_at >= since)


async def recent(
    session: AsyncSession, name: str, *, since: datetime, source: str = SOURCE
) -> set[str]:
    """What the source's runs since ``since`` listed under ``name``."""
    rows = await session.scalars(
        sa.select(CollectorRun.meta[name]).where(*_runs(since, source))
    )
    return {str(v) for row in rows if isinstance(row, list) for v in row}


async def _fetched_since(session: AsyncSession, since: datetime) -> int:
    rows = await session.scalars(
        sa.select(CollectorRun.meta["site_fetches"]).where(*_runs(since))
    )
    return sum(int(v) for v in rows if isinstance(v, int))
