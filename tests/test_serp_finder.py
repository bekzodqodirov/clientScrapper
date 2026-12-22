"""E5's search finder (04 §3): one search, the firm's own site, nothing else."""

from __future__ import annotations

import json
import uuid
from decimal import Decimal

import httpx
import pytest

from clientscrapper.config import settings
from clientscrapper.services.enrich import CompanyQuery
from clientscrapper.services.http import BudgetExhausted
from clientscrapper.services.serp import BRAVE_URL, brave_cost
from clientscrapper.services.serp_finder import SITES, SerpFinder, finders
from tests.fakes import FakeClock, Site, budget, fetcher_for

OWN = "http://searxng:8080"
FIRM = CompanyQuery(
    company_id=uuid.UUID(int=1),
    name="Namuna Tekstil",
    name_key="namuna tekstil",
    city="Toshkent",
)
COLD = CompanyQuery(
    company_id=uuid.UUID(int=1),
    name="Namuna Tekstil",
    name_key="namuna tekstil",
    city=None,
    free_only=True,
)
LANDING = "<title>Namuna Tekstil</title><a href='tel:+998901234567'>+998 90 123-45-67</a>"


def found(*urls: str) -> httpx.Response:
    results = [{"title": "x", "url": u, "description": "y"} for u in urls]
    return httpx.Response(200, content=json.dumps({"web": {"results": results}}))


async def allow(*, call, price, **_):
    result = await call()
    price(result)
    return result


@pytest.fixture
def brave(monkeypatch):
    monkeypatch.setattr(settings, "brave_api_key", "test-key")
    monkeypatch.setattr(settings, "searxng_url", "")


def test_nothing_is_asked_without_an_engine(monkeypatch):
    monkeypatch.setattr(settings, "brave_api_key", "")
    monkeypatch.setattr(settings, "searxng_url", "")
    assert finders() == ()


def test_a_cold_firm_costs_nothing_when_the_free_engine_is_there(brave, monkeypatch):
    # Brave alone: a price above zero, so E5 does not ask it for a cold firm.
    assert SerpFinder().estimate(COLD) == brave_cost() > 0
    monkeypatch.setattr(settings, "searxng_url", OWN)
    assert SerpFinder().estimate(COLD) == Decimal(0)
    assert SerpFinder().estimate(FIRM) == brave_cost()


async def test_the_firms_own_site_is_read_and_listings_are_not(brave):
    clock = FakeClock()
    site = Site(
        clock,
        {
            BRAVE_URL: found(
                "https://www.instagram.com/namuna/",
                "https://broken.example.uz/",
                "https://namuna.example.uz/contacts",
                "https://namuna.example.uz/about",
                "https://third.example.uz/",
                "https://fourth.example.uz/",
            ),
            "https://broken.example.uz/": httpx.Response(500),
            "https://namuna.example.uz/": httpx.Response(200, html=LANDING),
        },
    )
    pages = await SerpFinder().find(
        FIRM, fetcher=fetcher_for(site, cost_gate=allow), budget=budget(usd="1")
    )
    assert [p.url for p in pages] == ["https://namuna.example.uz/"]
    assert pages[0].observations
    asked = site.seen[0].request
    assert asked.url.params["q"] == '"Namuna Tekstil" Toshkent telefon'
    hosts = {s.request.url.host for s in site.seen[1:]}
    assert len(hosts) == SITES and "fourth.example.uz" not in hosts


async def test_a_spent_budget_is_told_to_e5_not_hidden(brave):
    site = Site(FakeClock(), {BRAVE_URL: found()})
    with pytest.raises(BudgetExhausted):
        await SerpFinder().find(
            FIRM, fetcher=fetcher_for(site, cost_gate=allow), budget=budget(0)
        )
    assert site.seen == []
