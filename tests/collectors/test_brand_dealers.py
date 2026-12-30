"""T-34: the dealers of Chinese brands (03 §2.10). The site pages are
SYNTHETIC; the directory cards are the recorded ones of
``tests/fixtures/directories``. No live search answer is recorded yet."""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import httpx
import pytest
import sqlalchemy as sa

from clientscrapper.collectors import brand_dealers as bd
from clientscrapper.collectors import brands, company_site
from clientscrapper.collectors.brand_dealers import BrandDealers
from clientscrapper.collectors.runner import run_collector
from clientscrapper.config import settings
from clientscrapper.db.models import CollectorRun, Observation, Source
from clientscrapper.db.session import SessionLocal
from clientscrapper.services.serp import SEARXNG, SerpHit, SerpQuery
from tests.fakes import T0, FakeClock, Site, fetcher_for

CARDS = Path(__file__).parents[1] / "fixtures" / "directories"
SEARX_URL = "http://searxng:8080/search"
XCMG = next(b for b in brands.BRANDS if b.name == "XCMG")
JACK = next(b for b in brands.BRANDS if b.name == "Jack")

OFFICIAL = """<html><head><title>Namuna Texnika | Главная</title></head><body>
<h1>Спецтехника для стройки</h1>
<p>Namuna Texnika — официальный дистрибьютор XCMG в Узбекистане</p>
<p>Погрузчики и экскаваторы на складе</p>
<a href="tel:+998901234567">+998 90 123-45-67</a>
<footer>© 2026 «Namuna Texnika» MChJ</footer></body></html>"""
PRODUCT = """<html><head><title>Погрузчик XCMG LW300 купить</title></head><body>
<p>Погрузчик XCMG LW300 в наличии, доставка по областям</p>
<a href="tel:+998901234567">+998 90 123-45-67</a></body></html>"""


def pages(*htmls: str, url: str = "https://namuna-texnika.example.uz/"):
    found = []
    for n, html in enumerate(htmls):
        at = url if n == 0 else f"{url}p{n}"
        [obs] = company_site.parse_company_site(
            html.encode(), url=at, fetched_at=T0, source=bd.SOURCE
        )
        root = bd.markup.parse(html)
        text = "\n".join([root.find("title").text(), *root.find("body").lines()])
        found.append((text, obs))
    return found


# --- the searches ----------------------------------------------------------------


def test_every_brand_is_asked_before_any_is_asked_twice():
    month = list(bd.dealer_queries(date(2027, 1, 1)))
    count = len(brands.BRANDS)
    assert len(month) == len({q.query.q for q in month}) == 3 * count
    assert {q.brand for q in month[:count]} == set(brands.BRANDS)
    assert month[0].brand.group == "machinery"
    assert month[count - 1].brand.group == "electronics"
    # Ten days of a month's slices ask all of it.
    assert len(month) <= bd.QUERIES_PER_RUN * 10


def test_a_brand_that_is_a_word_is_asked_with_its_goods():
    texts = [q.query.text for q in bd.dealer_queries(date(2027, 1, 1))]
    assert '"Jack" оборудование официальный дистрибьютор Узбекистан' in texts
    assert '"XCMG" официальный дистрибьютор Узбекистан' in texts


def hit(url: str, title: str = "", snippet: str = "") -> SerpHit:
    host = httpx.URL(url).host
    return SerpHit(SEARXNG, 1, url, host, title, snippet, T0)


def test_the_brand_must_stand_in_the_hit():
    assert bd.names_brand(hit("https://a.uz/", "Техника xcmg в Ташкенте"), XCMG)
    assert not bd.names_brand(hit("https://a.uz/", "Техника в Ташкенте"), XCMG)
    assert not bd.names_brand(hit("https://a.uz/", "Jacket optom"), JACK)


@pytest.mark.parametrize(
    ("host", "own"),
    [
        ("sany.com", True),
        ("haier-global.com", True),
        ("xcmg.uz", False),
        ("sany-uz.com", False),
        ("namuna.com", False),
        # A word many firms take is no proof of the maker.
        ("jackservice.com", False),
    ],
)
def test_the_makers_own_site_is_not_a_dealers(host, own):
    assert bd.brands_own_host(host) is own


@pytest.mark.parametrize(
    ("url", "card"),
    [
        (
            "https://www.goldenpages.uz/en/company/?Id=88226",
            ("directories_goldenpages", "https://www.goldenpages.uz/company/?Id=88226"),
        ),
        (
            "https://www.yellowpages.uz/kompaniya/midea-tm?x=1",
            (
                "directories_yellowpages",
                "https://www.yellowpages.uz/kompaniya/midea-tm",
            ),
        ),
        (
            "https://glotr.uz/uz/showcase/npgllc-10184/servis/",
            ("directories_glotr", "https://glotr.uz/showcase/npgllc-10184/"),
        ),
        ("https://www.goldenpages.uz/rubrics/?Id=108708", None),
        ("https://www.yellowpages.uz/rubrika/remont-kondicionerov-midea", None),
        ("https://hh.uz/employer/9365068", None),
    ],
)
def test_a_directory_hit_is_read_at_its_own_card(url, card):
    found = bd.directory_card(url)
    assert (found and found[:2]) == card


# --- one site --------------------------------------------------------------------


def test_an_official_dealer_is_container_scale_and_quoted():
    kept, why = bd.judge_site(pages(OFFICIAL, PRODUCT), XCMG)
    assert why == "official"
    landing, product = kept
    assert landing.signal_types.count("brand_distributor") == 1
    assert (landing.attrs["brand"], landing.attrs["brand_group"]) == ("XCMG", "machinery")
    assert landing.attrs["official"] is True
    assert "Namuna Texnika — официальный дистрибьютор XCMG" in landing.excerpt
    assert "MChJ" in landing.excerpt  # the legal sentence still closes it
    assert len(landing.excerpt) <= company_site.EXCERPT_MAX
    assert landing.phones == ["+998901234567"]
    # A product page's title is not the firm's name.
    assert product.company_name_raw == landing.company_name_raw == "Namuna Texnika"


def test_a_plain_dealer_is_kept_and_not_called_official():
    kept, why = bd.judge_site(pages(PRODUCT), XCMG)
    assert why == "dealer" and kept[0].attrs["official"] is False


def test_official_far_from_the_brand_is_not_official():
    far = "<p>" + "слово " * 60 + "</p>"
    html = (
        "<title>Namuna</title><body><p>официальный дилер Bosch</p>"
        f"{far}<p>Погрузчики XCMG</p><a href='tel:+998901234567'>t</a></body>"
    )
    deal = bd.dealership(pages(html)[0][0], XCMG)
    assert deal is not None and deal.official is False


PHONE = "<a href='tel:+998901234567'>+998 90 123-45-67</a>"


@pytest.mark.parametrize(
    ("html", "url", "why"),
    [
        (
            f"<title>SANY UZBEKISTAN</title><body><p>Техника SANY</p>{PHONE}</body>",
            "https://sany.example.uz/",
            "own_office",
        ),
        (
            "<title>Ремонт кондиционеров Midea</title>"
            f"<body><p>Мастера Midea</p>{PHONE}</body>",
            "https://usta.example.uz/",
            "repair",
        ),
        (
            "<title>Namuna Market</title><body><p>Gree, Haier, Midea, Hisense, "
            f"TCL, Chigo, Xiaomi</p>{PHONE}</body>",
            "https://market.example.uz/",
            "shop",
        ),
        (
            "<title>Namuna</title><body><p>официальный дилер XCMG</p>"
            "<a href='tel:+77010000000'>+7 701 000 00 00</a></body>",
            "https://namuna.example.kz/",
            "not_uzbek",
        ),
        (
            f"<title>Namuna</title><body><p>Мебель и двери оптом</p>{PHONE}</body>",
            "https://namuna.example.uz/",
            "no_brand",
        ),
    ],
)
def test_what_is_turned_away(html, url, why):
    assert bd.judge_site(pages(html, url=url), XCMG) == ([], why)


# --- the run ---------------------------------------------------------------------

ROWS = ("brand_dealers", SEARXNG, "directories_glotr", "directories_goldenpages")


@pytest.fixture
async def on(session, monkeypatch):
    monkeypatch.setattr(settings, "brave_api_key", "")
    monkeypatch.setattr(settings, "searxng_url", "http://searxng:8080")
    columns = [
        c.name for c in Source.__table__.columns if c.name not in ("key", "updated_at")
    ]
    async with SessionLocal() as s:
        rows = await s.scalars(sa.select(Source).where(Source.key.in_(ROWS)))
        kept = {r.key: {c: getattr(r, c) for c in columns} for r in rows}
        await s.execute(
            sa.update(Source)
            .where(Source.key.in_(("brand_dealers", "directories_glotr")))
            .values(enabled=True, paused_until=None)
        )
        await s.execute(
            sa.update(Source)
            .where(Source.key == "directories_goldenpages")
            .values(enabled=False)
        )
        await s.commit()
    yield
    async with SessionLocal() as s:
        for key, values in kept.items():
            await s.execute(sa.update(Source).where(Source.key == key).values(**values))
        await s.commit()


async def last_run(session) -> CollectorRun:
    return await session.scalar(
        sa.select(CollectorRun)
        .where(CollectorRun.source_key == "brand_dealers")
        .order_by(CollectorRun.id.desc())
        .limit(1)
    )


async def test_a_run_keeps_dealers_and_reads_nobody_twice(
    on, session, tmp_path, monkeypatch
):
    asks = [
        bd.BrandQuery(XCMG, SerpQuery("xcmg", "ru")),
        bd.BrandQuery(JACK, SerpQuery("jack", "ru")),
    ]
    monkeypatch.setattr(bd, "dealer_queries", lambda today: iter(asks))
    dealer = "https://namuna-texnika.example.uz/"
    showcase = "https://glotr.uz/showcase/jack-1/"
    answers = {
        "xcmg": [
            (f"{dealer}pogruzchik", "Погрузчик XCMG"),
            ("https://olcha.uz/xcmg", "XCMG"),
            ("https://www.xcmg.com/dealers", "XCMG dealers"),
            ("https://boshqa.example.uz/", "Погрузчики"),
            ("https://www.goldenpages.uz/company/?Id=1", "XCMG"),
        ],
        "jack": [(showcase, "Jack швейные машины")],
    }

    def search(request: httpx.Request) -> httpx.Response:
        rows = answers[request.url.params["q"]]
        return httpx.Response(
            200, json={"results": [{"url": u, "title": t} for u, t in rows]}
        )

    clock = FakeClock(T0 + timedelta(days=100))
    card = (CARDS / "glotr_showcase_jack.html").read_bytes()
    site = Site(
        clock,
        {
            SEARX_URL: search,
            dealer: httpx.Response(200, html=OFFICIAL),
            f"{dealer}pogruzchik": httpx.Response(200, html=PRODUCT),
            showcase: httpx.Response(200, content=card),
        },
    )

    async def crawl():
        return await run_collector(
            BrandDealers,
            fetcher=fetcher_for(site),
            now=clock.now(),
            clock=clock.now,
            evidence_root=tmp_path,
        )

    report = await crawl()
    assert (report.status, report.error) == ("ok", None)
    run = await last_run(session)
    assert run.meta["hits"] == {
        "company_site": 1,
        "retailer": 1,
        "brands_own": 1,
        "no_brand": 1,
        "directory_off": 1,  # its /manbalar row is off
        "directory_card": 1,
    }
    assert run.meta["verdicts"] == {"official": 1, "card": 1}
    pages = list(
        await session.scalars(
            sa.select(Observation).where(Observation.source_key == "brand_dealers")
        )
    )
    assert len(pages) == 2 and {o.parsed["kind"] for o in pages} == {"dealer_page"}
    # The directory's card is its own row's, as its collector would write it.
    assert await session.scalar(
        sa.select(sa.func.count())
        .select_from(Observation)
        .where(Observation.source_key == "directories_glotr")
    )
    hosts = {s.request.url.host for s in site.seen}
    assert hosts == {"searxng", "namuna-texnika.example.uz", "glotr.uz"}

    clock.advance(24 * 3600)
    before = len(site.seen)
    await crawl()
    assert len(site.seen) == before  # nothing asked, nobody read again


async def test_without_our_own_search_the_run_says_so(on, monkeypatch):
    monkeypatch.setattr(settings, "searxng_url", "")
    assert BrandDealers.unavailable() == bd.NOT_CONFIGURED
