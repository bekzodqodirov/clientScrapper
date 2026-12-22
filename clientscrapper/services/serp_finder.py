"""E5's search finder (04 §3): a firm we know by name and have no phone for is
looked up on the web, and its own site is read for the number.

It returns pages; ``step_e5`` keeps only what agrees with the company.
"""

from __future__ import annotations

import logging
from decimal import Decimal
from typing import Final

from clientscrapper.collectors import company_site
from clientscrapper.services.enrich import CompanyQuery, Page
from clientscrapper.services.http import BudgetExhausted, Fetcher, PageBudget
from clientscrapper.services.keys import domain_key
from clientscrapper.services.serp import (
    BRAVE,
    SEARXNG,
    Engine,
    SerpClient,
    SerpQuery,
    brave_cost,
    classify_hit,
    configured_engines,
)

log = logging.getLogger(__name__)

# The firm's site is among the first results or it is not there.
SITES: Final = 3


class SerpFinder:
    """One search per firm and up to three sites. With only the free engine,
    or for a cold firm, it costs nothing."""

    key: str = "serp"
    source_key: str = "serp_layer"

    def estimate(self, query: CompanyQuery) -> Decimal:
        return brave_cost() if BRAVE in self._engines(query) else Decimal(0)

    def _engines(self, query: CompanyQuery) -> tuple[Engine, ...]:
        have = configured_engines()
        if query.free_only and SEARXNG in have:
            return (SEARXNG,)
        return have

    async def find(
        self, query: CompanyQuery, *, fetcher: Fetcher, budget: PageBudget
    ) -> list[Page]:
        client = SerpClient(fetcher)
        answer = await client.search(
            SerpQuery(
                " ".join((f'"{query.name}"', query.city or "Oʻzbekiston", "telefon")),
                "uz",
            ),
            budget=budget,
            engines=self._engines(query),
        )
        if not answer.answered and client.refused is not None:
            raise client.refused  # E5 tries again tomorrow
        domains: list[str] = []
        for hit in answer.hits:
            domain = domain_key(hit.host)
            if (
                classify_hit(hit.url)[0] == "company_site"
                and domain
                and domain not in domains
                and not company_site.is_link_hub(hit.url)
            ):
                domains.append(domain)
        pages: list[Page] = []
        for domain in domains[:SITES]:
            try:
                got = await fetcher.get(
                    f"https://{domain}/", source=company_site.SITE_SOURCE, budget=budget
                )
            except BudgetExhausted:
                if pages:
                    break  # what was read is kept
                raise
            except Exception as exc:  # one site's failure costs that site
                log.info("serp_finder_site", extra={"error": type(exc).__name__})
                continue
            if got.status != 200:
                continue
            seen = company_site.parse_company_site(
                got.body,
                url=got.final_url,
                fetched_at=got.fetched_at,
                raw_sha256=got.sha256,
                content_type=got.headers.get("content-type", "text/html"),
            )
            pages.append(
                Page(
                    url=got.final_url,
                    body=got.body,
                    content_type=got.content_type or "text/html",
                    fetched_at=got.fetched_at,
                    observations=tuple(seen),
                )
            )
        return pages


def finders() -> tuple[SerpFinder, ...]:
    """What E5 asks in this deployment: nothing without an engine."""
    return (SerpFinder(),) if configured_engines() else ()
