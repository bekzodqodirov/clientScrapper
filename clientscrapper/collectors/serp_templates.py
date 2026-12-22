"""The searches the agent asks for (03 §2.1): 17 bulky categories in three
scripts, with a wholesale or an import marker, and a place.

Every query looks for a page something of ours reads: a company's own site
(read by ``serp_layer``) or a public Telegram channel (queued for the reader).
03 §2.1 also lists ``site:instagram.com`` and ``site:olx.uz``: no collector
reads those hits yet, so asking would spend the day's quota on nothing; they
join with their collectors (T-27, T-28).
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date
from typing import Final, Literal, NamedTuple

from clientscrapper.services.serp import QueryLang, SerpQuery

Script = Literal["uz-Latn", "uz-Cyrl", "ru"]


class Names(NamedTuple):
    latn: str
    cyrl: str
    ru: str


# One word per script for each key of keywords.BULKY_CATEGORIES (pinned by
# tests): that table mixes the scripts, and a query needs to know its own.
CATEGORY_NAMES: Final[dict[str, Names]] = {
    "textile": Names("gazlama", "газлама", "ткани"),
    "footwear": Names("poyabzal", "пойабзал", "обувь"),
    "apparel": Names("kiyim", "кийим", "одежда"),
    "household": Names("xoztovar", "хўжалик моллари", "хозтовары"),
    "auto_parts": Names("avto ehtiyot qismlar", "авто эҳтиёт қисмлар", "автозапчасти"),
    "building": Names("qurilish mollari", "қурилиш моллари", "стройматериалы"),
    "furniture": Names("mebel", "мебель фурнитура", "мебель"),
    "toys": Names("oʻyinchoq", "ўйинчоқ", "игрушки"),
    "cosmetics": Names("kosmetika", "косметика парфюмерия", "косметика"),
    "electronics": Names("maishiy texnika", "маиший техника", "бытовая техника"),
    "lighting": Names("yoritish chiroqlar", "ёритиш чироқлари", "светильники"),
    "equipment": Names("uskunalar", "ускуналар", "оборудование"),
    "raw": Names("xomashyo", "хомашё", "сырьё"),
    "packaging": Names("qadoqlash", "қадоқлаш", "упаковка"),
    "stationery": Names("kanselyariya", "канцелярия моллари", "канцтовары"),
    "bags": Names("sumka", "сумка чамадон", "сумки"),
    "sport": Names("sport anjomlari", "спорт анжомлари", "спорттовары"),
}
MARKERS: Final[dict[Script, tuple[str, str, str]]] = {
    "ru": ("оптом", "импортёр", "дистрибьютор"),
    "uz-Latn": ("ulgurji", "optom", "Xitoydan import"),
    "uz-Cyrl": ("улгуржи", "оптом", "Хитойдан импорт"),
}
PLACES: Final[dict[str, Names]] = {
    "Toshkent": Names("Toshkent", "Тошкент", "Ташкент"),
    "Samarqand": Names("Samarqand", "Самарқанд", "Самарканд"),
    "Fargʻona": Names("Fargʻona", "Фарғона", "Фергана"),
    "Andijon": Names("Andijon", "Андижон", "Андижан"),
    # Where no city is named: Russian wholesale words alone find Moscow.
    "Oʻzbekiston": Names("Oʻzbekiston", "Ўзбекистон", "Узбекистан"),
}
SECOND_CITIES: Final = ("Samarqand", "Fargʻona", "Andijon")
_LANG: Final[dict[Script, QueryLang]] = {"ru": "ru", "uz-Latn": "uz", "uz-Cyrl": "uz"}


def _name(names: Names, script: Script) -> str:
    return {"ru": names.ru, "uz-Latn": names.latn, "uz-Cyrl": names.cyrl}[script]


def queries(today: date) -> Iterator[SerpQuery]:
    """The week's queries, best first. The category turns fastest, so any
    slice of the list covers every trade; the second city turns by the ISO
    week."""
    names = CATEGORY_NAMES.values()
    for category in names:
        yield SerpQuery(f'"импорт из Китая" "{category.ru}" оптом', "ru", site=".uz")
    for category in names:
        yield SerpQuery(f'"оптом" "{category.ru}" Ташкент', "ru", site="t.me")
    for category in names:
        yield SerpQuery(f'"ulgurji" "{category.latn}" MChJ', "uz", site=".uz")
    second = SECOND_CITIES[today.isocalendar().week % len(SECOND_CITIES)]
    for place in ("Toshkent", second, "Oʻzbekiston"):
        for nth in range(3):
            for script in MARKERS:
                for category in names:
                    words = (
                        MARKERS[script][nth],
                        _name(category, script),
                        _name(PLACES[place], script),
                    )
                    yield SerpQuery(" ".join(f'"{w}"' for w in words), _LANG[script])
