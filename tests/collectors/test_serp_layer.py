"""T-25: the search layer (03 §2.1), over the fixtures of
``tests/fixtures/serp_layer`` (which are synthetic, its README says)."""

from __future__ import annotations

from collections import Counter
from datetime import date, timedelta
from pathlib import Path

import httpx
import pytest
import sqlalchemy as sa

from clientscrapper.collectors import serp_layer
from clientscrapper.collectors.keywords import BULKY_CATEGORIES
from clientscrapper.collectors.runner import run_collector
from clientscrapper.collectors.serp_layer import SerpLayer
from clientscrapper.collectors.serp_templates import CATEGORY_NAMES, queries
from clientscrapper.config import settings
from clientscrapper.db.models import CollectorRun, Observation, Source, UsageLog
from clientscrapper.db.session import SessionLocal
from clientscrapper.services import serp
from clientscrapper.services.http import BudgetExhausted, UnmeteredCall
from clientscrapper.services.serp import (
    BRAVE,
    BRAVE_URL,
    SEARXNG,
    SerpClient,
    SerpQuery,
    classify_hit,
)
from tests.fakes import T0, FakeClock, Site, budget, fetcher_for

FIXTURES = Path(__file__).parents[1] / "fixtures" / "serp_layer"
SEARX_URL = "http://searxng:8080/search"
LANDING = """<html><head><title>Namuna Tekstil</title></head><body>
<h1>Namuna Tekstil MChJ</h1><p>Ткани оптом, импорт из Китая</p>
<a href="tel:+998901234567">+998 90 123-45-67</a>
<a href="/about">О компании</a></body></html>"""


def body(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def answer(*urls: str) -> httpx.Response:
    return httpx.Response(
        200, json={"web": {"results": [{"url": u, "title": "t"} for u in urls]}}
    )


@pytest.fixture
def brave_key(monkeypatch):
    monkeypatch.setattr(settings, "brave_api_key", "test-key")
    monkeypatch.setattr(settings, "searxng_url", "")


@pytest.fixture
def both(brave_key, monkeypatch):
    monkeypatch.setattr(settings, "searxng_url", "http://searxng:8080")


# --- the pure half ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "kind", "ids"),
    [
        (
            "https://www.instagram.com/Namuna.Opt/",
            "instagram_profile",
            {"username": "namuna.opt"},
        ),
        (
            "https://instagram.com/p/C1a-b_2/",
            "instagram_post",
            {"shortcode": "C1a-b_2"},
        ),
        (
            "https://www.instagram.com/namuna/reel/Xy9/",
            "instagram_post",
            {"shortcode": "Xy9"},
        ),
        ("https://www.instagram.com/explore/tags/optom/", "noise", {}),
        ("https://t.me/Namuna_Opt", "telegram_channel", {"username": "namuna_opt"}),
        ("https://t.me/s/namuna_opt", "telegram_channel", {"username": "namuna_opt"}),
        (
            "https://t.me/namuna_opt/152?single",
            "telegram_post",
            {"username": "namuna_opt", "post": "152"},
        ),
        ("https://t.me/joinchat/AAAA", "noise", {}),
        ("https://t.me/+AbCdEf", "noise", {}),
        (
            "https://www.olx.uz/d/obyavlenie/tkani-optom-ID3abC1.html",
            "olx_listing",
            {"listing": "3abC1"},
        ),
        ("https://www.olx.uz/list/user/9xYz/", "olx_seller", {"seller": "9xYz"}),
        ("https://www.olx.uz/moda-i-stil/", "noise", {}),
        ("https://www.facebook.com/namuna", "facebook_page", {}),
        ("https://www.goldenpages.uz/company/?Id=1", "directory_card", {}),
        ("https://tashkent.flagma.uz/tkani-o1.html", "directory_card", {}),
        ("https://www.spot.uz/ru/2026/10/01/import/", "news", {}),
        ("https://uz.wikipedia.org/wiki/Mato", "noise", {}),
        ("https://soliq.gov.uz/", "noise", {}),
        ("https://namuna.example.uz/price.PDF", "noise", {}),
        ("ftp://namuna.example.uz/", "noise", {}),
        ("https://[bad", "noise", {}),
        (
            "https://www.namuna.example.uz/katalog?p=2",
            "company_site",
            {"domain": "namuna.example.uz"},
        ),
        # A name that only ends like a listed host is its own site.
        ("https://mygov.uz/", "company_site", {"domain": "mygov.uz"}),
    ],
)
def test_classify_hit(url, kind, ids):
    assert classify_hit(url) == (kind, ids)


def test_both_answers_read_into_the_same_hits():
    brave = serp.parse_brave(body("brave_web.json"), fetched_at=T0)
    searx, silent = serp.parse_searxng(body("searxng_results.json"), fetched_at=T0)
    assert silent == ["brave"]
    assert [(h.rank, h.url, h.title) for h in brave] == [
        (h.rank, h.url, h.title) for h in searx
    ]
    assert brave[0].title == "Ткани оптом & фурнитура"
    assert (brave[0].host, brave[0].snippet) == (
        "namuna-tekstil.example.uz",
        "Импорт из Китая",
    )
    assert len(brave) == 5  # the row without an address is no hit


def test_no_results_and_no_engines_are_told_apart():
    assert serp.parse_brave(b'{"type": "search"}', fetched_at=T0) == []
    hits, silent = serp.parse_searxng(body("searxng_unresponsive.json"), fetched_at=T0)
    assert (hits, silent) == ([], ["brave", "duckduckgo"])
    with pytest.raises(ValueError):
        serp.parse_brave(b"<html>", fetched_at=T0)
    with pytest.raises(ValueError):
        serp.parse_brave(b"[]", fetched_at=T0)


def test_the_weeks_queries_cover_every_trade_and_repeat_none():
    assert set(CATEGORY_NAMES) == set(BULKY_CATEGORIES)
    week = list(queries(date(2026, 12, 22)))
    texts = [q.q for q in week]
    assert len(texts) == len(set(texts)) == 510
    # Any 17 in a row are the 17 trades: a short run never asks one trade only.
    for names, chunk in ((CATEGORY_NAMES, texts[i : i + 17]) for i in range(0, 510, 17)):
        assert all(
            any(f'"{w}"' in q for w in names[key])
            for key, q in zip(names, chunk, strict=False)
        )


def test_a_query_is_written_in_one_script():
    second = {q.text for n in range(3) for q in queries(date(2026, 12, 1 + 7 * n))}
    cities = Counter(t.rsplit(" ", 1)[1] for t in second)
    assert {'"Фарғона"', '"Фергана"', '"Самарқанд"', '"Самарканд"'} <= set(cities)
    # Uzbek Cyrillic words never stand beside the Russian spelling of a city.
    for text in second:
        if "улгуржи" in text or "Хитойдан" in text:
            assert not any(c in text for c in ("Ташкент", "Фергана", "Андижан"))


# --- the client ------------------------------------------------------------------


async def test_the_free_engine_first_and_brave_when_it_finds_too_little(both):
    clock = FakeClock()
    site = Site(
        clock,
        {
            SEARX_URL: httpx.Response(200, content=body("searxng_unresponsive.json")),
            BRAVE_URL: httpx.Response(200, content=body("brave_web.json")),
        },
    )
    fetcher = fetcher_for(site, cost_gate=_allow)
    client = SerpClient(fetcher, clock=clock.now)
    got = await client.search(SerpQuery("ткани оптом", "ru"), budget=budget(usd="1"))
    assert got.answered and {h.engine for h in got.hits} == {BRAVE}
    assert client.calls == {SEARXNG: 1, BRAVE: 1}
    searx, brave = (s.request for s in site.seen)
    # Neither robots.txt was asked for: a documented API and our own container.
    assert searx.url.host == "searxng" and searx.url.params["format"] == "json"
    assert brave.headers["X-Subscription-Token"] == "test-key"
    # site: goes to the engine that honours it, and hits elsewhere are dropped.
    got = await client.search(
        SerpQuery("ткани", "ru", site=".uz"), budget=budget(usd="1")
    )
    # Brave is asked first; one .uz hit is too few, so the free engine is too.
    assert client.calls == {SEARXNG: 2, BRAVE: 2}
    assert got.hits and all(h.host.endswith(".uz") for h in got.hits)


async def _allow(*, call, price, **_):
    result = await call()
    price(result)
    return result


@pytest.mark.parametrize("status", [401, 402, 403])
async def test_a_refused_key_rests_the_engine_and_the_other_goes_on(both, status):
    clock = FakeClock()
    site = Site(
        clock,
        {
            BRAVE_URL: httpx.Response(status),
            SEARX_URL: lambda _: httpx.Response(
                200, content=body("searxng_results.json")
            ),
        },
    )
    client = SerpClient(fetcher_for(site, cost_gate=_allow), clock=clock.now)
    query = SerpQuery("ткани", "ru", site=".uz")
    for _ in range(2):
        assert (await client.search(query, budget=budget(usd="1"))).answered
    assert client.calls == {BRAVE: 1, SEARXNG: 2}  # not asked twice
    assert client.blocks[BRAVE].until - clock.now() <= serp.ENGINE_REST


async def test_a_days_cap_closes_the_engine_and_the_page_budget_stops_the_run(both):
    clock = FakeClock()
    site = Site(clock, {SEARX_URL: httpx.Response(200, json={"results": []})})

    async def capped(**kw):
        if kw["operation"] == "serp_brave":
            raise BudgetExhausted("gate", "operation_cap")
        return await _allow(**kw)

    client = SerpClient(fetcher_for(site, cost_gate=capped), clock=clock.now)
    got = await client.search(SerpQuery("ткани", "ru"), budget=budget(usd="1"))
    assert got.answered and got.hits == []  # searxng said «nothing»
    assert BRAVE in client.out and client.refused is not None
    assert client.calls[BRAVE] == 1
    with pytest.raises(BudgetExhausted):
        await client.search(SerpQuery("обувь", "ru"), budget=budget(0))


async def test_a_search_without_a_gate_is_never_sent(brave_key):
    site = Site(FakeClock(), {})
    with pytest.raises(UnmeteredCall):
        await SerpClient(fetcher_for(site))._brave(SerpQuery("x", "ru"), budget())
    assert site.seen == []


# --- the collector ---------------------------------------------------------------


KEYS = ("serp_layer", BRAVE, SEARXNG)


@pytest.fixture
async def on(session, brave_key):
    columns = [
        c.name for c in Source.__table__.columns if c.name not in ("key", "updated_at")
    ]
    async with SessionLocal() as s:
        rows = await s.scalars(sa.select(Source).where(Source.key.in_(KEYS)))
        kept = {r.key: {c: getattr(r, c) for c in columns} for r in rows}
        await s.execute(
            sa.update(Source).where(Source.key == "serp_layer").values(enabled=True)
        )
        await s.commit()
    yield
    async with SessionLocal() as s:
        for key, values in kept.items():
            await s.execute(sa.update(Source).where(Source.key == key).values(**values))
        await s.commit()


async def crawl(site: Site, clock: FakeClock, tmp_path):
    return await run_collector(
        SerpLayer,
        fetcher=fetcher_for(site),
        now=clock.now(),
        clock=clock.now,
        evidence_root=tmp_path,
    )


async def last_run(session) -> CollectorRun:
    return await session.scalar(
        sa.select(CollectorRun)
        .where(CollectorRun.source_key == "serp_layer")
        .order_by(CollectorRun.id.desc())
        .limit(1)
    )


async def test_a_run_reads_new_uzbek_sites_and_queues_channels(
    on, session, tmp_path, monkeypatch
):
    # Unsited queries: every hit of the fixture reaches the run.
    monkeypatch.setattr(
        serp_layer,
        "queries",
        lambda today: iter([SerpQuery(f"ткани {n}", "ru") for n in range(20)]),
    )
    clock = FakeClock()
    site = Site(
        clock,
        {
            BRAVE_URL: lambda _: httpx.Response(200, content=body("brave_web.json")),
            "https://namuna-tekstil.example.uz/": httpx.Response(200, html=LANDING),
            "https://boshqa.example.com/": httpx.Response(
                200, html="<title>Опт</title><a href='tel:+74951234567'>+7 495</a>"
            ),
        },
    )
    report = await crawl(site, clock, tmp_path)
    assert (report.status, report.error) == ("ok", None)
    run = await last_run(session)
    assert run.meta["calls"] == {BRAVE: 10}
    assert len(run.meta["queries"]) == 10
    assert run.meta["hits"] == {
        "company_site": 20,
        "telegram_post": 10,
        "instagram_profile": 10,
        "directory_card": 10,
    }
    assert run.meta["channels_queued"] == 1
    # Read once however many queries found them; a listed kind is not opened.
    assert set(run.meta["sites"]) == {
        "namuna-tekstil.example.uz",
        "boshqa.example.com",
    }
    hosts = {s.request.url.host for s in site.seen}
    assert not hosts & {"www.instagram.com", "t.me", "goldenpages.uz"}
    seen = list(
        await session.scalars(
            sa.select(Observation).where(Observation.source_key == BRAVE)
        )
    )
    # The Moscow firm answered the same words and is not ours.
    assert seen and all("namuna-tekstil" in str(o.parsed) for o in seen)
    paid = await session.scalar(
        sa.select(sa.func.count())
        .select_from(UsageLog)
        .where(UsageLog.collector_run_id == run.id, UsageLog.operation == "serp_brave")
    )
    assert paid == 10

    # The afternoon run asks other queries and reads neither site again.
    clock.advance(4 * 3600)
    n = len(site.seen)
    await crawl(site, clock, tmp_path)
    again = await last_run(session)
    assert again.id != run.id
    assert not set(again.meta["queries"]) & set(run.meta["queries"])
    assert {s.request.url.host for s in site.seen[n:]} == {"api.search.brave.com"}


async def test_a_site_that_blocks_us_costs_itself_and_the_day_has_a_cap(
    on, session, tmp_path, monkeypatch
):
    monkeypatch.setattr(serp_layer, "SITES_PER_DAY", 3)
    clock = FakeClock(T0 + timedelta(days=60))  # past the other test's rests
    urls = [f"https://firma{n}.example.uz/" for n in range(5)]
    site = Site(
        clock,
        {
            BRAVE_URL: lambda _: answer(*urls),
            urls[0]: httpx.Response(403),
            urls[1]: httpx.Response(200, html=LANDING),
        },
    )
    report = await crawl(site, clock, tmp_path)
    assert report.status in ("ok", "partial") and report.error is None
    run = await last_run(session)
    assert run.meta["site_fetches"] == 3
    clock.advance(3600)
    await crawl(site, clock, tmp_path)
    assert (await last_run(session)).meta["site_fetches"] == 0


async def test_without_an_engine_the_run_says_so(on, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "brave_api_key", "")
    assert SerpLayer.unavailable() == serp_layer.NOT_CONFIGURED
    site = Site(FakeClock(), {})
    await crawl(site, site.clock, tmp_path)
    assert site.seen == []
