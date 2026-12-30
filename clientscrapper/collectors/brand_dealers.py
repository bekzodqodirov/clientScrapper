"""T-34 — the Uzbek dealers of Chinese brands (03 §2.10).

A firm that sells XCMG loaders, Jinko panels or Midea air conditioners brings
them from China by the container, and prints its phone. A run asks a slice of
the month's searches — each brand of ``brands.BRANDS``, three wordings — on
our own SearXNG (free: no key, no paid engine), and follows two kinds of hit:

* a firm's own site: its landing page, then the page the search found (or one
  about page), read by ``company_site``'s parser and judged here;
* a card of a directory we read (goldenpages, yellowpages, glotr), by that
  directory's own parser, while its ``/manbalar`` row is on.

``judge_site`` keeps a site that names a brand of the list: ``official`` when
the page calls itself the brand's official, exclusive or authorised dealer
within ``brands.OFFICIAL_NEAR`` characters of the brand (→ ``vol_container``),
a plain dealer otherwise (→ ``vol_wholesale_bulky``). Turned away: the brand's
own office (the supply side), a repair shop, and a shop of many brands that is
official for none (a retailer). The quote — the line naming the brand — opens
the evidence excerpt, so the card can cite it.

What a snippet alone says («X стала официальным дилером», a news hit) is
counted and not kept: there is no firm's page behind it to cite.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import ClassVar, Final
from urllib.parse import urlsplit

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from clientscrapper.collectors import brands, company_site
from clientscrapper.collectors.base import Budget, Collector, Observation
from clientscrapper.collectors.directories import glotr, goldenpages, yellowpages
from clientscrapper.collectors.serp_layer import is_uzbek, open_page, recent
from clientscrapper.config import settings
from clientscrapper.db.models import Source
from clientscrapper.services import markup
from clientscrapper.services.http import FetchResult
from clientscrapper.services.keys import domain_key
from clientscrapper.services.serp import (
    SEARXNG,
    SerpClient,
    SerpHit,
    SerpQuery,
    classify_hit,
)

SOURCE: Final = "brand_dealers"
QUERIES_PER_RUN: Final = 22
SITES_PER_RUN: Final = 32  # two pages each
CARDS_PER_RUN: Final = 20
QUERY_REST: Final = timedelta(days=25)
SITE_REST: Final = timedelta(days=80)  # 03 §2.10: re-read quarterly
NOT_CONFIGURED: Final = "SEARXNG_URL is not set"
# A site naming this many brands and official for none is a shop.
SHOP_BRANDS: Final = 6

# The big shops: retailers, never a dealer of one brand (03 §2.10).
RETAILERS: Final = frozenset(
    {
        "olcha.uz",
        "asaxiy.uz",
        "texnomart.uz",
        "mediapark.uz",
        "elmakon.uz",
        "idea.uz",
        "alifshop.uz",
        "goodzone.uz",
        "openshop.uz",
        "ishonch.uz",
        "zoodmall.uz",
        "sello.uz",
    }
)
REPAIR_RE: Final = re.compile(
    r"(?<!\w)(?:ремонт\w*|сервисн\w+\s+центр\w*|ta['ʻʼ’`]?mir\w*|таъмир\w*|"
    r"service\s+cent(?:er|re)|repairs?)(?!\w)",
    re.I,
)
# Container-scale goods first: a month cut short still asked them.
GROUP_ORDER: Final[tuple[brands.BrandGroup, ...]] = (
    "machinery",
    "vehicles",
    "solar_power",
    "tyres",
    "hvac_appliances",
    "plumbing_lighting",
    "electronics",
)
# What a brand whose name is an ordinary word is asked with.
GOODS: Final[dict[brands.BrandGroup, str]] = {
    "machinery": "оборудование",
    "vehicles": "автомобили",
    "solar_power": "солнечные панели",
    "tyres": "шины",
    "hvac_appliances": "кондиционеры",
    "plumbing_lighting": "сантехника",
    "electronics": "смартфоны",
}


@dataclass(frozen=True, slots=True)
class BrandQuery:
    brand: brands.Brand
    query: SerpQuery


def dealer_queries(today: date) -> Iterator[BrandQuery]:
    """The month's searches, best first: every brand in one wording, then
    every brand in the next, so any slice covers many brands."""
    ordered = sorted(brands.BRANDS, key=lambda b: GROUP_ORDER.index(b.group))
    for wording in (
        "официальный дистрибьютор Узбекистан",
        "официальный дилер Ташкент",
        "rasmiy diler Oʻzbekiston",
    ):
        for brand in ordered:
            goods = f" {GOODS[brand.group]}" if brand.common else ""
            yield BrandQuery(
                brand,
                SerpQuery(
                    f'"{brand.name}"{goods} {wording}',
                    "uz" if wording.startswith("rasmiy") else "ru",
                ),
            )


# --- one hit -----------------------------------------------------------------


def names_brand(hit: SerpHit, brand: brands.Brand) -> bool:
    """The engine ignores quotes: the brand must stand in the hit's words."""
    said = f"{hit.title} {hit.snippet}"
    return any(
        re.search(rf"(?<!\w){re.escape(name)}(?!\w)", said, re.I)
        for name in (brand.name, *brand.aliases)
    )


def brands_own_host(host: str) -> bool:
    """«sany.com», «haier-global.com»: the maker's site, not a dealer's. An
    Uzbek address is always looked at."""
    if host.endswith(".uz") or "uz" in re.split(r"[.\-]", host):
        return False
    label = host.split(".")[0]
    for brand in brands.BRANDS:
        name = re.sub(r"\W", "", brand.name).lower()
        # A short name starts other firms' names («jacservis»): alone only.
        if not brand.common and (
            name in label.split("-")
            or (len(name) > 3 and label.replace("-", "").startswith(name))
        ):
            return True
    return False


CardParser = Callable[..., list[Observation]]


def directory_card(url: str) -> tuple[str, str, CardParser] | None:
    """The directory card behind a hit: its source row, the address its
    collector reads it at, its parser. None for a rubric or another site."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower().removeprefix("www.")
    at: str | None
    if host == "goldenpages.uz" and parts.path.endswith("/company/"):
        # «/en/company/?Id=…» is the same card in English.
        at = goldenpages.card_url(f"/company/?{parts.query}")
        return ("directories_goldenpages", at, goldenpages.parse_company) if at else None
    if host == "yellowpages.uz":
        found = re.search(r"/kompaniya/([\w-]+)", parts.path)
        at = yellowpages.card_url(found.group(1)) if found else None
        row = "directories_yellowpages"
        return (row, at, yellowpages.parse_kompaniya) if at else None
    if host == "glotr.uz":
        found = re.search(r"/showcase/[\w-]+-\d+", parts.path)
        at = glotr.showcase_url(f"{found.group(0)}/") if found else None
        return ("directories_glotr", at, glotr.parse_showcase) if at else None
    return None


# --- one site ----------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Dealership:
    hit: brands.BrandHit
    official: bool
    quote: str
    names: tuple[str, ...]


def _line(text: str, start: int, end: int) -> str:
    """The line ``text[start:end]`` stands in, cut to a quote's length around
    it."""
    left = text.rfind("\n", 0, start) + 1
    right = text.find("\n", end)
    right = len(text) if right < 0 else right
    if right - left > 300:
        left, right = max(left, start - 140), min(right, end + 140)
    return text[left:right].strip()


def dealership(text: str, asked: brands.Brand | None = None) -> Dealership | None:
    """The Chinese brand a page's own words deal in, None for none. An
    official dealership anywhere on the page wins; then the brand asked for,
    then the first one named."""
    hits = brands.brand_hits(text)
    if not hits:
        return None
    names = tuple(h.brand.name for h in hits)
    for said in brands.OFFICIAL_RE.finditer(text):
        left = max(0, said.start() - brands.OFFICIAL_NEAR)
        near = brands.brand_hits(text[left : said.end() + brands.OFFICIAL_NEAR])
        if not near:
            continue
        at = said.start() - left
        hit = min(near, key=lambda h: abs(h.start - at))
        start, end = hit.start + left, hit.end + left
        one = _line(text, min(start, said.start()), max(end, said.end()))
        return Dealership(hit, True, " ".join(one.split()), names)
    hit = next((h for h in hits if h.brand == asked), hits[0])
    quote = " ".join(_line(text, hit.start, hit.end).split())
    return Dealership(hit, False, quote, names)


def _with_quote(quote: str, excerpt: str) -> str:
    """The quote, then as much of the excerpt's end as fits: the legal
    sentence closes it (``company_site._excerpt``)."""
    if quote in excerpt:
        return excerpt
    parts = excerpt.split(" · ") if excerpt else []
    room = company_site.EXCERPT_MAX - len(quote)
    while parts and sum(3 + len(p) for p in parts) > room:
        parts.pop(0)
    return " · ".join([quote, *parts])


def page_text(got: FetchResult) -> str:
    root = markup.parse(
        markup.decode(got.body, got.headers.get("content-type", "text/html"))
    )
    title = root.find("title")
    lines = (root.find("body") or root).lines()
    return "\n".join([title.text() if title is not None else "", *lines])


def judge_site(
    pages: Sequence[tuple[str, Observation]], asked: brands.Brand | None = None
) -> tuple[list[Observation], str]:
    """A firm's pages (their text and what the parser read) → the
    observations kept, and why: ``dealer``, ``official``, or the reason it was
    turned away."""
    if not pages:
        return [], "unreadable"
    seen = [obs for _, obs in pages]
    if not is_uzbek(seen[0].url, seen):
        return [], "not_uzbek"
    name = next((o.company_name_raw for o in seen if o.company_name_raw), None)
    if name and brands.own_office(name) is not None:
        return [], "own_office"
    if any("competitor" in o.signal_types for o in seen):
        return [], "competitor"
    found = [(obs, dealership(text, asked)) for text, obs in pages]
    deals = [(obs, deal) for obs, deal in found if deal is not None]
    if not deals:
        return [], "no_brand"
    obs, deal = next(((o, d) for o, d in deals if d.official), deals[0])
    if not deal.official:
        if REPAIR_RE.search(f"{name or ''} {seen[0].attrs.get('title') or ''}"):
            return [], "repair"
        if max(len(d.names) for _, d in deals) >= SHOP_BRANDS:
            return [], "shop"
    obs.signal_types = [*obs.signal_types, "brand_distributor"]
    obs.excerpt = _with_quote(deal.quote, obs.excerpt or "")
    obs.attrs.update(
        brand=deal.hit.written,
        brand_group=deal.hit.brand.group,
        official=deal.official,
        brands=list(deal.names),
    )
    # A product page's title is no firm's name: the landing page's is.
    for other in seen[1:]:
        other.company_name_raw = name
    return seen, "official" if deal.official else "dealer"


# --- the collector -------------------------------------------------------------


class BrandDealers(Collector):
    key: ClassVar[str] = SOURCE
    family: ClassVar[str] = "brand"
    phase: ClassVar[int] = 1
    default_cron: ClassVar[str] = "0 13 1-10 * *"
    default_rps: ClassVar[float] = 0.3
    default_page_budget: ClassVar[int] = 120
    default_usd_cap: ClassVar[Decimal] = Decimal("0")

    @classmethod
    def unavailable(cls) -> str | None:
        return None if settings.searxng_url.strip() else NOT_CONFIGURED

    async def collect(self, session: AsyncSession, budget: Budget) -> list[Observation]:
        now = self.started_at or datetime.now(settings.tz)
        client = SerpClient(self.fetcher, clock=lambda: now)
        asked = await recent(session, "queries", since=now - QUERY_REST, source=SOURCE)
        read = await recent(session, "sites", since=now - SITE_REST, source=SOURCE)
        open_rows = set(
            await session.scalars(
                sa.select(Source.key).where(
                    Source.key.like("directories\\_%"),
                    Source.enabled.is_(True),
                    sa.or_(Source.paused_until.is_(None), Source.paused_until <= now),
                )
            )
        )
        kinds: Counter[str] = Counter()
        verdicts: Counter[str] = Counter()
        sites: dict[str, tuple[SerpHit, brands.Brand]] = {}
        cards: dict[str, tuple[str, CardParser]] = {}
        # Written as the run goes: a run cut short keeps what it already did.
        done: list[str] = []
        opened: list[str] = []
        self.run_meta.update(queries=done, sites=opened)
        for ask in dealer_queries(now.astimezone(settings.tz).date()):
            if len(done) >= QUERIES_PER_RUN or SEARXNG in client.out:
                break
            if ask.query.q in asked:
                continue
            answer = await client.search(ask.query, budget=budget, engines=(SEARXNG,))
            self.site_blocks.update(client.blocks)
            if not answer.answered:
                continue
            done.append(ask.query.q)
            for hit in answer.hits:
                kind = classify_hit(hit.url)[0]
                if not names_brand(hit, ask.brand):
                    kind_counted = "no_brand"
                elif kind == "directory_card" and (card := directory_card(hit.url)):
                    source, at, parser = card
                    kind_counted = kind if source in open_rows else "directory_off"
                    if source in open_rows:
                        cards.setdefault(at, (source, parser))
                elif kind == "company_site":
                    kind_counted = self._site(hit, ask.brand, sites)
                else:
                    kind_counted = kind
                kinds[kind_counted] += 1
        self.run_meta.update(
            hits=dict(kinds), calls=dict(client.calls), engines_out=dict(client.out)
        )
        self.run_meta["verdicts"] = verdicts
        for domain, (hit, brand) in list(sites.items()):
            if len(opened) >= SITES_PER_RUN:
                break
            if domain in read:
                continue
            opened.append(domain)
            kept, why = judge_site(await self._read(domain, hit, budget), brand)
            verdicts[why] += 1
            self.found.extend(kept)
        fresh = [at for at in cards if at not in read][:CARDS_PER_RUN]
        for at in fresh:
            opened.append(at)
            parser = cards[at][1]
            got = await self._page(at, budget)
            rows = (
                parser(got.body, url=got.final_url, fetched_at=got.fetched_at)
                if got is not None
                else []
            )
            rows = [o for o in rows if o.attrs.get("brand")]
            verdicts["card" if rows else "card_no_brand"] += 1
            self.found.extend(rows)
        self.run_meta["verdicts"] = dict(verdicts)
        return self.found

    @staticmethod
    def _site(
        hit: SerpHit,
        brand: brands.Brand,
        sites: dict[str, tuple[SerpHit, brands.Brand]],
    ) -> str:
        domain = domain_key(hit.host)
        if not domain or company_site.is_link_hub(hit.url):
            return "noise"
        if domain in RETAILERS:
            return "retailer"
        if brands_own_host(domain):
            return "brands_own"
        sites.setdefault(domain, (hit, brand))
        return "company_site"

    async def _read(
        self, domain: str, hit: SerpHit, budget: Budget
    ) -> list[tuple[str, Observation]]:
        """The landing page, then the page the search found, or one about
        page when that was the landing page itself."""
        pages: list[tuple[str, Observation]] = []
        landing = await self._page(f"https://{domain}/", budget)
        if landing is not None:
            pages += _parse(landing)
        second: str | None = hit.url.split("#", 1)[0]
        if urlsplit(hit.url).path.rstrip("/") == "":
            second = (
                company_site.about_link(landing.body, url=landing.final_url)
                if landing is not None
                else None
            )
        if second is not None:
            more = await self._page(second, budget)
            if more is not None:
                pages += _parse(more)
        return pages

    async def _page(self, url: str, budget: Budget) -> FetchResult | None:
        return await open_page(
            self.fetcher, url, source=SOURCE, budget=budget, blocks=self.site_blocks
        )


def _parse(got: FetchResult) -> list[tuple[str, Observation]]:
    text = page_text(got)
    return [
        (text, obs)
        for obs in company_site.parse_company_site(
            got.body,
            url=got.final_url,
            fetched_at=got.fetched_at,
            raw_sha256=got.sha256,
            content_type=got.headers.get("content-type", "text/html"),
            source=SOURCE,
        )
    ]
