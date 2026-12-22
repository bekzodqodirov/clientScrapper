"""The owner bot's cards (06 §1.3, §1.7; 07 §4.1 T-20).

``services/cards`` renders a view into ``Card(text, keyboard, hash)``; these
are its goldens. The gate line is the gates' own words for gates 4–6 — a
card exists only because every gate passed, so a failing one (a push to the
company inside 90 days, to the phone inside 24 hours) is a refusal, never a
card. The handoff variant (``score_breakdown.gates.no_phone``) says «📨 Faqat
Telegram» and carries ``[👤 Menejerga]``; the manager card ends with the
owner's decision 2a line (01 §7). Line 1 is measured against a 360 px phone.

Synthetic data only (07 §1.0).
"""

from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

import pytest

from clientscrapper.bot import keyboards
from clientscrapper.services import candidates, cards, gates, signals
from clientscrapper.services.candidates import PersonView
from clientscrapper.services.cards import CardRefused, ManagerView, ReviewView
from clientscrapper.services.suppression import Hit
from tests.fixtures.candidate_views import BREAKDOWN, sig, view
from tests.gate_fixtures import NOW

COMPANY = gates.GateCompany(
    id=uuid.UUID(int=2),
    display_name="Namuna Tekstil Savdo",
    legal_form="MChJ",
    stir="300000011",
)


def gate(recent: gates.Recent | None = None, hit: Hit | None = None) -> gates.GateResult:
    """The real gates over a passing company (04 §6)."""
    return gates.run_gates(COMPANY, (), (), None, hit, recent or gates.Recent(), NOW)


def review(**changes: object) -> ReviewView:
    base = ReviewView(
        review_id=5, candidate=view(), gate=gate(), segment="A", phone_kind="mobile"
    )
    return replace(base, **changes)  # type: ignore[arg-type]


OWNER_CARD = (
    "🆕 Nomzod · 74/100 · Bozor optom\n"
    "🏢 Namuna Tekstil Savdo (MChJ) · Toshkent · STIR 300000011 · faol\n"
    "📦 mato, aksessuar · Xitoy: ha\n"
    "📐 Hajm: «5 kub» — oʻzi yozgan\n"
    "📞 +998 90 000 00 61 (mobil) · @namuna_tekstil · IG namuna_tekstil · "
    "namuna-tekstil.example.uz\n"
    "🔎 «5 kub mato kerak» — Telegram guruh, 25.10.2026\n"
    "🔗 https://t.me/namuna_optom/101\n"
    "🧮 hajm 30 · Xitoy 20 · firma 8 · yangilik 10 · aloqa 6 · tasdiq 0\n"
    "✔️ mijoz emas · DNC yoʻq · 90 kunda yuborilmagan"
)


def test_the_owner_card_is_rendered_line_by_line():
    card = cards.render_review(review())
    assert card.text == OWNER_CARD
    assert card.keyboard == "review"
    assert card.hash == cards.card_hash(OWNER_CARD, "review")
    # The hash covers the keyboard too: a layout change re-edits the card.
    assert cards.card_hash(OWNER_CARD, "handoff") != card.hash


def test_the_verdicts_uzbek_reasons_sit_between_the_link_and_the_breakdown():
    card = cards.render_review(
        review(
            verdict_reasons=(
                "Guangzhoudan mato olib keladi",
                "Abu Sahiy bozorida doʻkon",
            ),
            verdict_small=True,
        )
    )
    lines = card.text.split("\n")
    link = lines.index("🔗 https://t.me/namuna_optom/101")
    assert lines[link + 1 : link + 3] == [
        "🤖 AI xulosasi: Guangzhoudan mato olib keladi; Abu Sahiy bozorida doʻkon",
        "⚠️ AI: yuk 1 kubdan kam koʻrinadi (ball qoʻshilmadi)",
    ]
    assert lines[link + 3].startswith("🧮 hajm 30")
    assert card.hash != cards.render_review(review()).hash


def test_a_budget_refusal_says_so_and_reasons_win_over_it():
    refused = cards.render_review(review(verdict_refused=True))
    assert "🤖 AI xulosasi: byudjet tugadi" in refused.text.split("\n")
    both = cards.render_review(
        review(verdict_reasons=("Xitoydan import qiladi",), verdict_refused=True)
    )
    assert "byudjet tugadi" not in both.text
    assert "🤖 AI xulosasi: Xitoydan import qiladi" in both.text.split("\n")
    # No verdict, no refusal: no AI line at all (the golden card above).
    assert "🤖" not in cards.render_review(review()).text


def test_the_verdict_reasons_are_escaped_on_the_card():
    card = cards.render_review(review(verdict_reasons=("<b>optom</b> & chakana",)))
    assert "🤖 AI xulosasi: &lt;b&gt;optom&lt;/b&gt; &amp; chakana" in card.text


def test_the_gate_line_is_gates_4_to_6_in_their_own_words():
    lines = dict(zip(gates.GATES, gate().lines, strict=True))
    assert lines["not_recent"] == "90 kunda yuborilmagan ✓"
    last = cards.render_review(review()).text.splitlines()[-1]
    assert last == "✔️ mijoz emas · DNC yoʻq · 90 kunda yuborilmagan"


@pytest.mark.parametrize(
    "recent",
    [
        # Gate 6: an open push for the company within 90 days …
        gates.Recent(company_push_until=NOW + timedelta(days=89)),
        # … or for this phone within 24 hours.
        gates.Recent(phone_push_until=NOW + timedelta(hours=23)),
    ],
)
def test_a_card_whose_gate_6_fails_is_refused(recent):
    with pytest.raises(CardRefused) as refused:
        cards.render_review(review(gate=gate(recent)))
    assert refused.value.code == "gate"


def test_a_dnc_hit_refuses_the_card():
    hit = Hit(
        id=1, kind="dnc", key_type="phone_tail", key="900000061", source="owner_bot"
    )
    with pytest.raises(CardRefused) as refused:
        cards.render_review(review(gate=gate(hit=hit)))
    assert refused.value.code == "gate"


def test_the_breakdown_line_names_every_group_and_the_negatives():
    negative = {**BREAKDOWN, "negatives": [{"key": "neg_b2c_words", "points": -10}]}
    card = cards.render_review(review(candidate=view(breakdown=negative)))
    assert card.text.splitlines()[-2] == (
        "🧮 hajm 30 · Xitoy 20 · firma 8 · yangilik 10 · aloqa 6 · tasdiq 0 · minus 10"
    )


def test_the_quote_is_verbatim_from_the_evidence_and_cut_at_140():
    card = cards.render_review(review())
    assert "«5 kub mato kerak»" in card.text
    assert "5 kub mato kerak" in view().signals[0].excerpt
    long_text = "Yiwu dan 5 kub mato kerak " + "va boshqa tovarlar ham kerak " * 10
    long = sig(quote=long_text.strip(), excerpt=long_text)
    shown = cards.render_review(review(candidate=view(signals=(long,))))
    quote = next(x for x in shown.text.splitlines() if x.startswith("🔎"))
    inner = quote.split("«", 1)[1].split("»", 1)[0]
    assert len(inner) <= cards.QUOTE_MAX
    assert long_text.startswith(inner.rstrip("…").rstrip())


def test_a_quote_not_in_its_evidence_refuses_the_card():
    invented = sig(quote="10 kub kerak", excerpt="Salom, narxi qancha?")
    with pytest.raises(CardRefused) as refused:
        cards.render_review(review(candidate=view(signals=(invented,))))
    assert refused.value.code == "no_quote"


HANDOFF_CARD = OWNER_CARD.replace(
    "📞 +998 90 000 00 61 (mobil) · @namuna_tekstil · IG namuna_tekstil · "
    "namuna-tekstil.example.uz",
    "📨 Faqat Telegram: @namuna_tekstil",
)


def test_the_handoff_variant_for_a_no_phone_row():
    rv = review(
        candidate=view(phone=None), handoff=True, handoff_username="namuna_tekstil"
    )
    card = cards.render_review(rv)
    assert card.text == HANDOFF_CARD
    assert card.keyboard == "handoff"
    first_row = keyboards.review_keyboard(5, card.keyboard).inline_keyboard[0]
    assert [b.text for b in first_row] == ["👤 Menejerga", "✖️ Yoʻq"]
    assert [b.callback_data for b in first_row] == ["rv:5:h", "rv:5:d"]


def test_the_review_keyboard_rows():
    rows = keyboards.review_keyboard(5, "review").inline_keyboard
    assert [[b.text for b in row] for row in rows] == [
        ["✅ CRMʼga yubor", "✖️ Yoʻq"],
        ["🔀 Birlashtir", "🔒 DNC", "⏭ Keyinroq"],
        ["⋯ Boshqa"],
    ]
    more = keyboards.review_keyboard(5, "review", expanded=True).inline_keyboard
    assert [[b.text for b in row] for row in more[2:]] == [
        ["🙍 B2C", "🚚 Kargo/raqobatchi"],
        ["✏️ Telefon", "◀️ Orqaga"],
    ]


def test_the_handoff_cards_fold_has_no_phone_to_correct():
    more = keyboards.review_keyboard(5, "handoff", expanded=True).inline_keyboard
    assert [[b.text for b in row] for row in more] == [
        ["👤 Menejerga", "✖️ Yoʻq"],
        ["🔀 Birlashtir", "🔒 DNC", "⏭ Keyinroq"],
        ["🙍 B2C", "🚚 Kargo/raqobatchi"],
        ["◀️ Orqaga"],
    ]
    assert keyboards.layout_actions("handoff") == frozenset("hdmxlbcok")
    assert keyboards.layout_actions("review") == frozenset("pdmxlbceok")
    assert keyboards.layout_actions("manager") == frozenset()


def test_a_review_row_with_no_phone_and_no_handoff_flag_is_refused():
    with pytest.raises(CardRefused) as refused:
        cards.render_review(review(candidate=view(phone=None)))
    assert refused.value.code == "no_phone"
    with pytest.raises(CardRefused) as nobody:
        cards.render_review(review(candidate=view(phone=None), handoff=True))
    assert nobody.value.code == "no_username"


def test_a_handoff_flag_with_a_phone_is_the_normal_card():
    card = cards.render_review(review(handoff=True, handoff_username="x_user"))
    assert card.keyboard == "review"
    assert card.text == OWNER_CARD


def test_a_handoff_row_whose_phone_is_not_usable_is_the_handoff_card():
    # A short or foreign number (04 §1.1): ✅ would be refused by the push
    # gate's item 4, so the card offers the manager instead.
    rv = review(handoff=True, handoff_username="namuna_tekstil", phone_usable=False)
    card = cards.render_review(rv)
    assert card.text == HANDOFF_CARD
    assert card.keyboard == "handoff"
    # The same phone without the handoff flag is the ordinary card.
    assert cards.render_review(replace(rv, handoff=False)).keyboard == "review"


def test_the_shared_phone_warning_is_the_review_cards_alone():
    rv = review(
        handoff=True,
        handoff_username="namuna_tekstil",
        phone_usable=False,
        shared_phone=True,
    )
    assert cards.render_review(rv).text == HANDOFF_CARD


def test_a_card_over_3500_characters_is_refused(monkeypatch):
    monkeypatch.setattr(cards, "CARD_MAX", len(OWNER_CARD) - 1)
    with pytest.raises(CardRefused) as refused:
        cards.render_review(review())
    assert refused.value.code == "too_long"
    monkeypatch.setattr(cards, "CARD_MAX", len(OWNER_CARD))
    assert cards.render_review(review()).text == OWNER_CARD


def test_a_shared_phone_adds_its_warning_line():
    lines = cards.render_review(review(shared_phone=True)).text.splitlines()
    assert lines[5] == "⚠️ Raqam 3+ firmada uchraydi"
    assert lines[4].startswith("📞 +998 90 000 00 61")


def test_the_quote_line_names_the_messages_author_before_the_source():
    lines = cards.render_review(review(author="Rustam Karimov")).text.splitlines()
    assert (
        lines[5] == "🔎 «5 kub mato kerak» — Rustam Karimov · Telegram guruh, 25.10.2026"
    )
    # Escaped like every value from the database.
    lines = cards.render_review(review(author="<b>A&B</b>")).text.splitlines()
    assert lines[5].startswith("🔎 «5 kub mato kerak» — &lt;b&gt;A&amp;B&lt;/b&gt; · ")


def test_the_person_holding_the_shown_phone_is_named_as_its_holder():
    person = view(person=PersonView("Rustam Karimov", "direktori", None))
    held = cards.render_review(review(candidate=person, person_holds_phone=True))
    assert held.text.splitlines()[4] == (
        "📞 +998 90 000 00 61 (mobil) · 👤 Rustam Karimov, direktori (raqam egasi)"
        " · @namuna_tekstil · IG namuna_tekstil · namuna-tekstil.example.uz"
    )
    # A person who does not hold the number is not called its holder.
    other = cards.render_review(review(candidate=person)).text.splitlines()[4]
    assert "👤 Rustam Karimov, direktori · @namuna_tekstil" in other
    assert cards.PHONE_HOLDER_UZ not in other


def test_a_push_refusal_note_is_line_two_and_the_owners_word_is_not_shown():
    lines = cards.render_review(review(note="Ball tushdi: 58 < 60")).text.splitlines()
    assert lines[1] == "⚠️ Ball tushdi: 58 &lt; 60"
    assert lines[2].startswith("🏢 Namuna Tekstil Savdo")
    shared = review(note="shared_ok · Raqam DNC roʻyxatida")
    assert cards.render_review(shared).text.splitlines()[1] == ("⚠️ Raqam DNC roʻyxatida")
    # The owner's word alone is no refusal: no line at all.
    assert cards.render_review(review(note="shared_ok")).text == OWNER_CARD
    assert cards.refusal_note(None) is None
    assert cards.refusal_note("  ") is None


def test_a_warm_card_says_so_and_holds_to_its_own_floor():
    breakdown = {**view().breakdown, "gates": {candidates.WARM_CARD: True}}
    warm = replace(view(), score=52, breakdown=breakdown)
    lines = cards.render_review(review(candidate=warm, live_score=52)).text.splitlines()
    assert lines[1] == cards.WARM_CARD_UZ
    # 45 is its floor, not 60; under it the card is refused like any other.
    with pytest.raises(CardRefused):
        cards.render_review(review(candidate=warm, live_score=44))
    # Carded warm and grown hot since: an ordinary card.
    hot = replace(warm, score=74)
    assert cards.WARM_CARD_UZ not in cards.render_review(review(candidate=hot)).text
    # The same score never carded warm is still refused under 60.
    with pytest.raises(CardRefused):
        cards.render_review(review(live_score=52))


def test_an_answered_card_keeps_its_body_without_the_gate_line_or_the_note():
    answered = cards.render_review(review(note="Ball tushdi"), answered=True)
    assert answered.text == OWNER_CARD.rsplit("\n", 1)[0]
    # Its gates are not asked again: once pushed, gate 6 reads the push
    # itself as «sent within 90 days» — the answered card is still shown.
    sent = gates.Recent(company_push_until=NOW + timedelta(days=89))
    assert cards.render_review(review(gate=gate(sent)), answered=True).text == (
        answered.text
    )
    with pytest.raises(CardRefused):
        cards.render_review(review(gate=gate(sent)))


def test_a_footer_is_appended_after_a_blank_line_and_escaped():
    line = cards.footer("merge", target="A<B")
    assert line == "🔀 Birlashtirildi → A&lt;B"
    assert cards.with_footer("body", line) == "body\n\n🔀 Birlashtirildi → A&lt;B"


MANAGER_CARD = (
    "📨 Nomzod · 74/100 · Bozor optom\n"
    "🏢 Namuna Tekstil Savdo · Toshkent\n"
    "📦 mato, aksessuar · 📐 «5 kub»\n"
    "🔎 «5 kub mato kerak» — Optom bozor chat, 25.10.2026\n"
    "🔗 https://t.me/namuna_optom/101\n"
    "👤 Yozish: t.me/namuna_tekstil — oʻz akkauntingizdan, 10:00–17:00 (Du–Sha)\n"
    "✍️ Taklif: sotuv qoʻllanmasidagi «Bozor optom» shabloni (§3.0)\n"
    "⚠️ Birinchi xabarda narx yoʻq. Oxirgi jumla: «Agar qiziq boʻlmasa, "
    '"yoʻq" deb yozing — boshqa yozmayman.»\n'
    "🔍 Yozishdan oldin ERPda nomi boʻyicha qidiring"
)


def test_the_manager_card_carries_the_erp_first_line():
    mv = ManagerView(
        review_id=6,
        candidate=view(phone=None),
        username="namuna_tekstil",
        segment="A",
        chat_title="Optom bozor chat",
    )
    card = cards.render_manager(mv)
    assert card.text == MANAGER_CARD
    assert card.text.splitlines()[-1] == "🔍 Yozishdan oldin ERPda nomi boʻyicha qidiring"
    assert card.keyboard == "manager"
    rows = keyboards.review_keyboard(6, card.keyboard).inline_keyboard
    assert [[(b.text, b.callback_data) for b in row] for row in rows] == [
        [("📞 Bogʻlandim", "mh:6:c"), ("🙅 Yozmang dedi", "mh:6:x")],
        [("❌ Notoʻgʻri / B2C", "mh:6:w"), ("⏭ Keyinroq", "mh:6:l")],
    ]


def test_the_manager_card_uses_04s_opener_when_there_is_one():
    opener = "Assalomu alaykum! Xitoydan yuk olib kelishda yordam beramiz."
    mv = ManagerView(review_id=6, candidate=view(opener=opener), username="u_x")
    assert f"✍️ Taklif: {opener}" in cards.render_manager(mv).text


def test_values_from_the_database_are_escaped():
    rv = review(candidate=view(display_name="Namuna <b>&</b> Savdo", legal_form=None))
    line = cards.render_review(rv).text.splitlines()[1]
    assert line.startswith("🏢 Namuna &lt;b&gt;&amp;&lt;/b&gt; Savdo · Toshkent")


def test_a_company_card_names_the_suppression_that_holds_it():
    hit = Hit(
        id=3,
        kind="lost",
        key_type="phone_tail",
        key="900000061",
        source="outcomes",
        created_at=NOW,
    )
    card = cards.CompanyCard(
        company_id=uuid.UUID(int=2),
        display_name="Namuna Tekstil Savdo",
        legal_form="MChJ",
        city="Toshkent",
        stir="300000011",
        registry_status="active",
        website_domain=None,
        telegram="namuna_tekstil",
        instagram=None,
        state="suppressed",
        best_score=74,
        candidate_state="suppressed",
        candidate_id=uuid.UUID(int=1),
        last_push=None,
        hit=hit,
    )
    text = cards.render_company(card, state_words={"suppressed": "bostirilgan"})
    assert text.splitlines() == [
        "🏢 Namuna Tekstil Savdo (MChJ) · Toshkent · STIR 300000011 · faol",
        "🔗 @namuna_tekstil",
        "Holat: bostirilgan · eng yaxshi ball 74 · nomzod: bostirilgan",
        f"<code>{uuid.UUID(int=1)}</code>",
        "🚫 Bostirilgan: «Qayta qilinmasin» (outcomes, 27.10.2026)",
    ]


# --- line 1 on a 360 px phone (07 §3.1) ----------------------------------------------
#
# Roboto's advance widths (per 1000 em) at Telegram's 16 sp; an emoji is
# 1.2 em. A 360 px screen leaves a private chat's text bubble ~280 px once
# Telegram's margins and the bubble's padding are taken (an estimate: the
# real phone is 07 §3.1's manual check).
_ROBOTO = {
    **dict(
        zip(
            "abcdefghijklmnopqrstuvwxyz",
            (
                *(544, 561, 523, 564, 530, 347, 561, 551, 243, 239, 507, 243, 876),
                *(552, 570, 561, 568, 338, 516, 327, 551, 484, 751, 496, 473, 496),
            ),
            strict=True,
        )
    ),
    **dict(
        zip(
            "ABCDEFGHIJKLMNOPQRSTUVWXYZ",
            (
                *(652, 623, 651, 656, 568, 553, 681, 713, 272, 552, 627, 538, 873),
                *(713, 688, 631, 688, 616, 593, 597, 648, 636, 887, 627, 601, 599),
            ),
            strict=True,
        )
    ),
    **dict.fromkeys("0123456789", 561),
    " ": 248,
    "·": 263,
    "/": 412,
    "ʻ": 200,
}
BUBBLE_PX = 280


def width_px(text: str, sp: float = 16) -> float:
    units = sum(_ROBOTO.get(ch, 1200 if ord(ch) > 0x2000 else 600) for ch in text)
    return units / 1000 * sp


def test_the_width_model_is_not_vacuous():
    assert width_px("🆕 Nomzod · 100/100 · Bozor optomchisi") > BUBBLE_PX
    assert width_px("📨 Telegram orqali nomzod · 74/100 · Fabrika") > BUBBLE_PX


@pytest.mark.parametrize("segment", [*cards.SEGMENT_UZ, None])
def test_line_one_fits_a_360px_phone_at_the_widest_score(segment):
    full = view(score=100)
    owner = cards.render_review(review(candidate=full, segment=segment))
    manager = cards.render_manager(
        ManagerView(review_id=6, candidate=full, username="u_x", segment=segment)
    )
    for card in (owner, manager):
        first = card.text.splitlines()[0]
        assert width_px(first) <= BUBBLE_PX, (first, width_px(first))


def test_a_card_stays_under_3500_characters_at_its_longest():
    long_goods = tuple(f"tovar nomi {n} juda uzun nom bilan" for n in range(20))
    big = view(goods=long_goods, display_name="Namuna " * 40, stated_m3=Decimal(999))
    assert len(cards.render_review(review(candidate=big)).text) <= cards.CARD_MAX


def test_a_converted_volume_reads_as_the_agents_estimate():
    """«5 tonna» is the poster's word and 15 m³ the agent's 1 t ≈ 3 m³: the
    guillemets hold only the poster's words (seam review: the card said
    «15 kub» — oʻzi yozgan)."""
    reading = signals.estimated("5 tonna mato")
    v = view(stated_m3=None, estimated_m3=reading)
    assert cards.volume_label(v) == "taxminan 15 kub («5 tonna»)"
    stated = view(stated_m3=Decimal(2), estimated_m3=reading)
    assert cards.volume_label(stated) == "«2 kub»"


@pytest.mark.parametrize(
    ("display", "form"),
    [
        ('"NAMUNA ALLIANCE" ООО', "OOO"),
        ("Namuna Savdo ЧП", "ChP"),
        ("Namuna Qurilish МЧЖ", "MChJ"),
    ],
)
def test_a_cyrillic_form_in_the_name_is_not_printed_again(display, form):
    """The stored form is the Latin enum value; a directory name carries the
    Cyrillic one — compared as the same form, it is printed once on the owner
    card and on /qidir (the wave-5 seam review: «"ASM ALLIANCE" ООО (OOO)»)."""
    line = cards.render_review(
        review(candidate=view(display_name=display, legal_form=form))
    )
    company = next(x for x in line.text.splitlines() if x.startswith("🏢"))
    assert company.startswith(f"🏢 {cards.esc(display)} · ")
    found = cards.CompanyCard(
        company_id=uuid.UUID(int=2),
        display_name=display,
        legal_form=form,
        city=None,
        stir=None,
        registry_status="unknown",
        website_domain=None,
        telegram=None,
        instagram=None,
        state="active",
        best_score=None,
        candidate_state=None,
        candidate_id=None,
        last_push=None,
        hit=None,
    )
    text = cards.render_company(found, state_words={})
    assert text.splitlines()[0] == f"🏢 {cards.esc(display)}"
