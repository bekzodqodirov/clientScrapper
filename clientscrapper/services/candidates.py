"""The candidate state machine (02 §2.9) and the job that scores (04 §0, §5).

``TRANSITIONS`` is 02 §2.9's table and the only statement of it: every state
change of a ``lead_candidates`` row goes through :func:`transition`, which
refuses a step the table does not have (``IllegalTransition``) and a step that
lacks what its target state means — an exclusion without a reason, a
suppression without its row, an approval without a well-formed
``approved_by`` or without a usable phone («it is never pushed without a
usable phone», 04 §5.2). The database checks values and invariants only.

Producers built here:

* the resolver's hook (``after_resolve``, registered with
  ``companies.register_after_resolve`` when this module is imported): the
  observation's rule signals (``services/signals``) and, when the company has
  no open candidate and 02 §2.9's re-opening rule allows one, a ``found``
  candidate — attributed to the observation's source when the observation
  brought a volume or origin signal; else ``primary_source_key`` stays NULL
  until the first score names the source whose signal it scored on
  (``_attribute``: 02 §2.9 «the source whose signal created the candidate»);
* the classifier's signals (04 §4.3, §5.3 rule 3): an applied ImportSignal
  becomes model signals through ``signals.from_model`` on the same evidence
  as the rules' (``emit``'s upsert: the model's verified «2 kub mato» takes
  the rule's «2 kub»), and its validated ``goods`` merged into
  ``companies.goods`` (``merged_goods``, ≤ 6 — what the ERP note's «NIMA
  OLIB KELADI» names). Classify runs in seconds, the resolver every two
  minutes, so the result meets its company on whichever side comes second:
  ``after_classify`` (registered with ``classify.register_after_classify``)
  when the observation is resolved already, ``after_resolve`` through
  ``classify.classification_for`` when it is resolved later. Either side
  also names the company on the ``classify`` job (``model_jobs.company_id``)
  when the job was asked before the company existed: gate 1's «ImportSignal
  b2b ∧ buyer» and the B2C read (``gates``) find the classifications by it;
* ``score_job`` (04 §0: on ``NOTIFY cs_interaction``, sweep every 15 min):
  each open candidate marked stale (``last_scored_at`` NULL — set by every
  signal written, every resolution and every merge — or older than the
  company's newest signal, or a hold whose ``hold_until`` ran out since its
  last score) is scored and routed by its tier: ``found``/``scored`` →
  ``review`` (hot; ``approved(auto:<source>)`` when the source pushes
  itself), ``enriching`` (warm, ``next_enrich_at`` in one hour) or ``hold``
  (cold). A ``found`` candidate waits for a volume signal (02 §2.9). A
  ``review`` row stays the owner's — unless it lost its usable phone and is
  not the phone-less handoff (06 §1.3: such a card is refused), then it steps
  back to ``hold`` until a phone or a signal re-scores it. The gates
  (``services/gates``, 04 §6) step in before the routing: the first failing
  gate decides — ``excluded``/``suppressed`` at once, a ``hold`` (with the
  gate's ``hold_until``) instead of the route — except gate 1's «not yet
  B2B», which waits until the candidate is bound for a card (``review``,
  ``approved``) or sits in one, because enrichment is what may make it B2B
  (``gated_walk``). Every gate's mark lands in ``score_breakdown.gates``;
* ``phone_less_review`` — 02 §2.9's ``enriching → review`` for a candidate
  that kept no phone after the third enrichment attempt but scores ≥ 60 and
  has a Telegram username (``tier='warm'``, ``gates.no_phone=true``; T-24's
  ``enrich_job`` calls it);
* ``manager_phone_rescore`` — a manager's ``/tel`` phone: ``hold → scored →
  approved(approved_by='manager:<tg_id>')`` (06 §1.7; the owner's earlier
  ``handoff`` answer was the owner's approval).

**Lock order: ``companies`` before ``lead_candidates``.** The resolver (its
updates of the company, then ``signals.emit`` → ``mark_stale``), ``emit`` and
``companies.merge_into`` all take them in that order. ``score_job`` claims the
candidate and its company in one ``FOR NO KEY UPDATE … SKIP LOCKED`` (a
company a writer holds is skipped, and re-marked stale by that writer), so it
never waits on either; ``rescore`` takes the company before it writes, so a
caller that has not locked the candidate first (T-24, the bot) keeps the
order too.
"""

from __future__ import annotations

import logging
import re
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Final

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from clientscrapper.config import settings
from clientscrapper.db import enums as e
from clientscrapper.db.enums import sql_list
from clientscrapper.db.models import (
    Company,
    Contact,
    Evidence,
    LeadCandidate,
    ModelJob,
    Observation,
    Outcome,
    Signal,
    Source,
)
from clientscrapper.db.session import SessionLocal
from clientscrapper.services import (
    classify,
    companies,
    gates,
    scoring,
    signals,
    validators,
)
from clientscrapper.services.scoring import ScoreResult, Tier
from clientscrapper.services.signals import VolumeReading

log = logging.getLogger(__name__)

# 02 §2.9, row by row.
TRANSITIONS: Final[Mapping[str, frozenset[str]]] = {
    "found": frozenset({"enriching", "scored", "excluded", "suppressed"}),
    "enriching": frozenset({"scored", "review", "hold", "excluded", "suppressed"}),
    "scored": frozenset(
        {"review", "enriching", "hold", "approved", "excluded", "suppressed"}
    ),
    "review": frozenset({"approved", "rejected", "hold", "suppressed", "excluded"}),
    "approved": frozenset({"pushed", "review", "suppressed"}),
    "hold": frozenset({"scored", "excluded", "suppressed"}),
    "pushed": frozenset(),
    "rejected": frozenset(),
    "excluded": frozenset(),
    "suppressed": frozenset(),
}
TERMINAL_STATES: Final = frozenset(s for s, to in TRANSITIONS.items() if not to)
# 02 §2.9: 'owner:<id>' | 'auto:<source_key>' | 'manager:<tg_id>', exactly.
APPROVED_BY_RE: Final = re.compile(r"^(?:owner:\d+|manager:\d+|auto:[a-z][a-z0-9_]*)$")
# 9.1: a warm candidate's first enrichment attempt is an hour away.
FIRST_ENRICH_DELAY: Final = timedelta(hours=1)
# enrich_attempts' CHECK; the phone-less review is the third attempt's verdict.
MAX_ENRICH_ATTEMPTS: Final = 3
# How long after its show an exhibitor is still worth a first look whatever
# its tier (04 open question 27 b).
FRESH_EXHIBITOR: Final = timedelta(days=90)
# 02 §2.9 re-opening windows.
REOPEN_AFTER_PUSH: Final = timedelta(days=90)
REOPEN_AFTER_REJECT: Final = timedelta(days=180)
# An exclusion that holds while the company flag behind it stands (02 §2.9:
# «never (owner can clear the company flag by hand)»).
FLAGGED_EXCLUSIONS: Final = frozenset({"competitor", "supplier_cn", "liquidated"})
SCORE_LIMIT: Final = 200
RESCORE_STATES: Final = signals.RESCORE_STATES
# The groups whose signal attributes a candidate to its source (02 §2.9
# ``primary_source_key``): what makes a lead, not a negative or a solidity row.
ATTRIBUTING_KEYS: Final = frozenset(
    w.key for w in e.WEIGHTS_V1 if w.group_key in scoring.CORROBORATION_GROUPS
)
# Where a card or a push is next (04 §6: the gates run «before a card»).
CARD_BOUND_STATES: Final = frozenset({"review", "approved"})


class IllegalTransition(Exception):
    def __init__(self, source: str, target: str, why: str = "not in TRANSITIONS") -> None:
        super().__init__(f"{source} → {target}: {why}")
        self.source = source
        self.target = target
        self.why = why


def check_transition(source: str, target: str) -> None:
    """Raise unless 02 §2.9's table has the step ``source → target``."""
    if target not in TRANSITIONS.get(source, frozenset()):
        raise IllegalTransition(source, target)


async def _has_usable_phone(session: AsyncSession, company_id: uuid.UUID) -> bool:
    company = await session.get(Company, company_id)
    if company is None:
        return False
    _, contacts = await scoring.views_for(session, company)
    return any(scoring.usable_phone(c) for c in contacts)


async def transition(
    session: AsyncSession,
    candidate: LeadCandidate,
    target: str,
    *,
    now: datetime,
    exclude_reason: str | None = None,
    suppressed_by: int | None = None,
    approved_by: str | None = None,
    hold_until: datetime | None = None,
    next_enrich_at: datetime | None = None,
    external_id: str | None = None,
) -> None:
    """Move ``candidate`` to ``target`` (02 §2.9) and set what the target
    state carries; flushes. Raises IllegalTransition for a step the table
    does not have or a target whose meaning is missing."""
    source = candidate.state
    check_transition(source, target)
    if target in ("scored", "review", "approved") and candidate.score is None:
        raise IllegalTransition(source, target, "not scored")
    if target == "excluded":
        if exclude_reason not in e.EXCLUDE_REASONS:
            raise IllegalTransition(source, target, "exclude_reason")
        candidate.exclude_reason = exclude_reason
    elif target == "suppressed":
        if suppressed_by is None:
            raise IllegalTransition(source, target, "suppressed_by")
        candidate.suppressed_by = suppressed_by
    elif target == "approved":
        if approved_by is None or not APPROVED_BY_RE.match(approved_by):
            raise IllegalTransition(source, target, "approved_by")
        if not await _has_usable_phone(session, candidate.company_id):
            raise IllegalTransition(source, target, "no usable phone")
        candidate.approved_by = approved_by
        candidate.approved_at = now
    elif target == "rejected":
        candidate.rejected_at = now
    elif target == "pushed":
        if external_id is None:
            raise IllegalTransition(source, target, "external_id")
        candidate.external_id = external_id
        candidate.pushed_at = now
    elif target == "hold":
        candidate.hold_until = hold_until
    elif target == "enriching":
        candidate.next_enrich_at = (
            next_enrich_at or candidate.next_enrich_at or (now + FIRST_ENRICH_DELAY)
        )
    if source == "hold" and target != "hold":
        candidate.hold_until = None
    candidate.state = target
    await session.flush()


# --- routing (pure) ------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class RouteFacts:
    auto_push: bool = False
    hold_until: datetime | None = None
    enrich_attempts: int = 0
    # The fresh score's usable phone, and the phone-less handoff flag
    # (``score_breakdown.gates.no_phone``) the row carries.
    usable_phone: bool = True
    no_phone: bool = False
    # ``gates.warm_card`` is set and the fresh score still carries it: a
    # usable phone and a total at or over the floor (``warm_card_holds``).
    warm_card: bool = False
    # Exhibited within ``FRESH_EXHIBITOR``, or no such show.
    fresh_exhibitor: bool = False


def route(state: str, tier: Tier, facts: RouteFacts, *, now: datetime) -> tuple[str, ...]:
    """The states a fresh score walks ``state`` through (02 §2.9), in order;
    empty = the candidate stays where it is (its score is still updated).

    * ``found``/``scored``: hot → review (approved when the source pushes
      itself), warm → enriching, cold → hold — through ``scored``;
    * ``enriching``: hot → review, cold → hold; warm stays (enrichment's own
      clock runs on);
    * ``hold``: a hold that has not run out stays (a cooldown, a handoff);
      else hot → review, warm → enriching while attempts are left; cold stays;
    * a warm-card candidate (``warm_card``) coming back from a hold goes to
      ``review`` as a hot one would — never to ``approved``;
    * a cold **fresh exhibitor** gets one enrichment attempt before it is held
      (04 open question 27 b): a show's list alone scores 22–25, so nobody
      ever looked for its phone;
    * ``review``: stays — the owner answers it — unless it has no usable phone
      and is not the phone-less handoff: then ``hold`` (06 §1.3 refuses a
      review card with neither)."""
    hot_to = "approved" if facts.auto_push else "review"
    first_look = tier == "cold" and facts.fresh_exhibitor and facts.enrich_attempts == 0
    if state in ("found", "scored"):
        to = {"hot": hot_to, "warm": "enriching", "cold": "hold"}[tier]
        if first_look:
            to = "enriching"
        return ("scored", to) if state == "found" else (to,)
    if state == "enriching":
        if first_look:
            return ()
        return {"hot": ("scored", hot_to), "warm": (), "cold": ("scored", "hold")}[tier]
    if state == "hold":
        if facts.hold_until is not None and facts.hold_until > now:
            return ()
        if tier == "hot":
            return ("scored", hot_to)
        if tier == "warm" and facts.warm_card:
            return ("scored", "review")
        if first_look:
            return ("scored", "enriching")
        if tier == "warm" and facts.enrich_attempts < MAX_ENRICH_ATTEMPTS:
            return ("scored", "enriching")
        return ()
    if state == "review" and not facts.usable_phone and not facts.no_phone:
        return ("hold",)
    return ()


def card_bound(state: str, walk: tuple[str, ...]) -> bool:
    """The candidate sits in a card or the walk takes it to a card or a
    push: gate 1's hold is judged (``GateResult.decide(card=…)``)."""
    target = walk[-1] if walk else state
    return state == "review" or target in CARD_BOUND_STATES


def gated_walk(
    state: str,
    walk: tuple[str, ...],
    failure: gates.Failure | None,
    *,
    enrich_left: bool = False,
) -> tuple[str, ...]:
    """The walk once the deciding gate has spoken (04 §6): an exclusion or
    a suppression at once; a hold instead of the route (``found`` passes
    through ``scored``; a held candidate stays held).

    Gate 1's «not yet B2B» (no B2C either) on a candidate bound for a card
    goes to enrichment instead while attempts are left (``enrich_left``,
    T-24): enrichment is what may make it B2B (04 §6 gate 1 «may become B2B
    after enrichment»). A candidate in ``enriching`` stays there; a
    ``review`` row has no step to ``enriching`` (02 §2.9) and is held."""
    if failure is None:
        return walk
    if failure.decision in ("excluded", "suppressed"):
        return (failure.decision,)
    if (
        enrich_left
        and failure.gate == "is_b2b"
        and failure.decision == "hold"
        and state in ENRICHABLE_STATES
    ):
        return ENRICHABLE_STATES[state]
    if state == "hold":
        return ()
    return ("scored", "hold") if state == "found" else ("hold",)


# Gate 1's «not yet B2B» sends a card-bound candidate to enrichment from
# these states, by these steps of 02 §2.9's table.
ENRICHABLE_STATES: Final[Mapping[str, tuple[str, ...]]] = {
    "found": ("scored", "enriching"),
    "scored": ("enriching",),
    "hold": ("scored", "enriching"),
    "enriching": (),
}


def _later(a: datetime | None, b: datetime | None) -> datetime | None:
    return max((x for x in (a, b) if x is not None), default=None)


# --- the 'found' candidate (02 §2.9) ------------------------------------------------


@dataclass(frozen=True, slots=True)
class LastCandidate:
    state: str
    pushed_at: datetime | None = None
    rejected_at: datetime | None = None
    suppressed_by: int | None = None
    exclude_reason: str | None = None
    updated_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class ReopenFacts:
    newest_signal_at: datetime | None = None
    # The pushed lead's ERP outcome: True terminal, False still open, None absent.
    outcome_terminal: bool | None = None
    is_competitor: bool = False
    is_supplier_cn: bool = False
    liquidated: bool = False


def _month(moment: datetime) -> tuple[int, int]:
    local = moment.astimezone(settings.tz)
    return local.year, local.month


def _newer(facts: ReopenFacts, than: datetime | None) -> bool:
    return (
        facts.newest_signal_at is not None
        and than is not None
        and facts.newest_signal_at > than
    )


def may_reopen(last: LastCandidate, facts: ReopenFacts, *, now: datetime) -> bool:
    """02 §2.9: may a new candidate follow ``last``, the company's newest one?
    After ``pushed``: the outcome is terminal, or absent for 90 days; a signal
    is newer than ``pushed_at``; and the month differs (the external id is the
    month's). After ``rejected``: 180 days and a newer signal. After
    ``suppressed``: only when the suppression row is gone. After ``excluded``
    as a competitor, a Chinese supplier or liquidated: only once the company
    flag is cleared; another exclusion: on a signal newer than it."""
    if last.state == "pushed":
        pushed = last.pushed_at
        if pushed is None:
            return False
        settled = facts.outcome_terminal is True or (
            facts.outcome_terminal is None and now - pushed >= REOPEN_AFTER_PUSH
        )
        return settled and _newer(facts, pushed) and _month(now) != _month(pushed)
    if last.state == "rejected":
        rejected = last.rejected_at
        return (
            rejected is not None
            and now - rejected >= REOPEN_AFTER_REJECT
            and _newer(facts, rejected)
        )
    if last.state == "suppressed":
        return last.suppressed_by is None
    if last.state == "excluded":
        if last.exclude_reason == "competitor":
            return not facts.is_competitor
        if last.exclude_reason == "supplier_cn":
            return not facts.is_supplier_cn
        if last.exclude_reason == "liquidated":
            return not facts.liquidated
        return _newer(facts, last.updated_at)
    return False


def outcome_terminal(outcome: Outcome | None) -> bool | None:
    """A pushed lead's outcome is terminal when the ERP closed it (won/lost)
    or never kept it as a lead of its own (landed on a client, dropped)."""
    if outcome is None:
        return None
    return outcome.landing in ("client", "dropped") or outcome.stage_kind in (
        "won",
        "lost",
    )


async def open_candidate(
    session: AsyncSession, company_id: uuid.UUID
) -> LeadCandidate | None:
    found: LeadCandidate | None = await session.scalar(
        sa.select(LeadCandidate).where(
            LeadCandidate.company_id == company_id,
            LeadCandidate.state.in_(e.CANDIDATE_OPEN_STATES),
        )
    )
    return found


async def ensure_found(
    session: AsyncSession,
    company: Company,
    *,
    source_key: str | None,
    contact_id: uuid.UUID | None,
    now: datetime,
) -> LeadCandidate | None:
    """The company's open candidate, or a new ``found`` one attributed to
    ``source_key`` (``primary_source_key``, the precision attribution; None
    = not yet known, ``_attribute`` names it at the first score) when 02 §2.9
    allows one; None when it does not. A concurrent resolution that made the
    same candidate first wins (ON CONFLICT on the open index)."""
    held = await open_candidate(session, company.id)
    if held is not None:
        return held
    if company.state in ("excluded", "merged", "purged"):
        return None
    last = await session.scalar(
        sa.select(LeadCandidate)
        .where(LeadCandidate.company_id == company.id)
        .order_by(LeadCandidate.created_at.desc(), LeadCandidate.id.desc())
        .limit(1)
    )
    if last is not None:
        outcome = (
            await session.get(Outcome, last.external_id) if last.external_id else None
        )
        facts = ReopenFacts(
            newest_signal_at=company.last_signal_at,
            outcome_terminal=outcome_terminal(outcome),
            is_competitor=company.is_competitor,
            is_supplier_cn=company.is_supplier_cn,
            liquidated=company.registry_status == "liquidated",
        )
        previous = LastCandidate(
            state=last.state,
            pushed_at=last.pushed_at,
            rejected_at=last.rejected_at,
            suppressed_by=last.suppressed_by,
            exclude_reason=last.exclude_reason,
            updated_at=last.updated_at,
        )
        if not may_reopen(previous, facts, now=now):
            return None
    await session.execute(
        pg_insert(LeadCandidate)
        .values(
            company_id=company.id,
            contact_id=contact_id,
            state="found",
            primary_source_key=source_key,
        )
        .on_conflict_do_nothing(
            index_elements=["company_id"],
            index_where=sa.text(f"state IN ({sql_list(e.CANDIDATE_OPEN_STATES)})"),
        )
    )
    return await open_candidate(session, company.id)


def _evidence_of(
    obs: Observation, contact_id: uuid.UUID | None, now: datetime
) -> signals.EvidenceRef:
    return signals.EvidenceRef(
        id=obs.evidence_id,
        source_key=obs.source_key,
        fetched_at=obs.created_at or now,
        observation_id=obs.id,
        contact_id=contact_id,
    )


def model_drafts(
    evidence: signals.EvidenceRef,
    obs: Observation,
    classified: classify.Classified,
    facts: signals.CompanyFacts,
) -> list[signals.SignalDraft]:
    """The classifier's signals of ``obs`` (04 §4.3, §5.3 rule 3): the
    validated ImportSignal and its verified volume quote — ``stated`` with a
    quote and 1 ≤ m³ < 3 → ``vol_stated_1_3``, ≥ 3 → ``vol_stated_3plus``;
    ``container``/``truck`` with a quote → ``vol_container`` (with no number
    when the model gave none: the unit is what the text says); ``weight`` →
    rule 1 on the quoted tonnes; no quote → no volume signal. ``cn_origin``
    is never the model's: ImportSignal carries no origin quote, and a model
    signal that needs one is not written without it (04 §4.7) — the rule's
    CHINA_RE already writes it with the excerpt's own fragment."""
    return signals.from_model(
        evidence,
        obs.parsed,
        classified.signal,
        quote=classified.quote,
        company=facts,
        model=classified.model,
        model_job_id=classified.model_job_id,
    )


async def _name_classification(
    session: AsyncSession, model_job_id: int, company_id: uuid.UUID
) -> None:
    """The company a classification was asked about before it existed: the
    job carries ``company_id`` from now on (gates read ImportSignals by the
    company lineage, ``gates.CLASSIFY_KIND``). A job that names one already
    keeps it."""
    await session.execute(
        sa.update(ModelJob)
        .where(ModelJob.id == model_job_id, ModelJob.company_id.is_(None))
        .values(company_id=company_id)
    )


def merged_goods(held: Sequence[str], said: Any) -> list[str]:
    """``companies.goods`` with what a validated ImportSignal names (02 §2.2
    «from ImportSignal»; 04 §4.3 ``goods``): the goods held first, then the
    new ones, through ``validators.clean_goods`` (lower-cased, letters only,
    deduplicated, at most ``GOODS_MAX`` — the first said stays)."""
    fresh = [g for g in said if isinstance(g, str)] if isinstance(said, list) else []
    return validators.clean_goods([*held, *fresh])


async def _take_goods(
    session: AsyncSession, company: Company, classified: classify.Classified
) -> None:
    """The model's goods onto the company — the ERP note's «NIMA OLIB
    KELADI» and ``imports`` read them (05 §B.1). A tout's goods are an
    offer's, never the company's trade."""
    if classified.signal.get("speaker_role") == "tout":
        return
    goods = merged_goods(list(company.goods or ()), classified.signal.get("goods"))
    if goods != list(company.goods or ()):
        company.goods = goods
        await session.flush()


async def _land(
    session: AsyncSession,
    company: Company,
    obs: Observation,
    drafts: list[signals.SignalDraft],
    *,
    contact_id: uuid.UUID | None,
    now: datetime,
) -> None:
    """Write ``drafts``, then the ``found`` candidate (attributed to the
    observation's source when a draft makes a lead) and the stale mark."""
    weights = await scoring.load_weights(session)
    await signals.emit(session, company.id, drafts, weights=weights)
    await session.refresh(company, ["last_signal_at"])
    attributing = any(d.key in ATTRIBUTING_KEYS for d in drafts)
    await ensure_found(
        session,
        company,
        source_key=obs.source_key if attributing else None,
        contact_id=contact_id,
        now=now,
    )
    await signals.mark_stale(session, company.id)


async def after_resolve(
    session: AsyncSession,
    obs: Observation,
    resolution: companies.Resolution,
    now: datetime,
) -> None:
    """The resolver's hook (04 §0 «→ signals, lead_candidates(found)»): the
    observation's rule signals — and, for a Telegram message the classifier
    answered before the company existed, its model signals — the ``found``
    candidate, and the open candidate marked for re-scoring: a resolution
    may have added a phone or a handle even when it brought no signal."""
    company = resolution.company
    if company.state in ("merged", "purged"):
        return
    contact_id = resolution.contact.id if resolution.contact is not None else None
    evidence = _evidence_of(obs, contact_id, now)
    facts = await signals.company_facts(session, company)
    drafts = signals.from_rules(evidence, obs.parsed, facts)
    if obs.source_key == companies.TELEGRAM_SOURCE:
        # Classify holds the observation while it asks (classify._claim), so
        # a result is either committed by now or comes later through
        # ``after_classify`` — never lost between the two.
        classified = await classify.classification_for(session, obs.evidence_id)
        if classified is not None:
            drafts += model_drafts(evidence, obs, classified, facts)
            await _name_classification(session, classified.model_job_id, company.id)
            await _take_goods(session, company, classified)
    await _land(session, company, obs, drafts, contact_id=contact_id, now=now)


async def after_classify(
    session: AsyncSession, classified: classify.Classified, now: datetime
) -> None:
    """The classifier's hook (04 §0: classify → signals): an applied
    ImportSignal whose observation is resolved already becomes model signals
    on the company that holds the observation's rows now (a merge moved
    them, ``merged_into``), then the ``found`` candidate and the stale mark
    as the resolver's hook does — score_job hears classify's own
    ``classify:<id>`` at commit."""
    if classified.observation_id is None or classified.company_id is None:
        return
    obs = await session.get(Observation, classified.observation_id)
    company = await session.get(Company, classified.company_id)
    if obs is None or company is None:
        return
    company = await companies.root_company(session, company)
    if company.state in ("merged", "purged"):
        return
    evidence = _evidence_of(obs, obs.contact_id, now)
    facts = await signals.company_facts(session, company)
    drafts = model_drafts(evidence, obs, classified, facts)
    await _take_goods(session, company, classified)
    await _land(session, company, obs, drafts, contact_id=obs.contact_id, now=now)


companies.register_after_resolve(after_resolve)
classify.register_after_classify(after_classify)


# --- scoring a candidate ------------------------------------------------------------


# What other writers keep in score_breakdown beside the gates and the
# enrichment trail: the opener (05 §B.1's NIMA DEYISH, 06 §1.7's «Taklif»),
# and when the owner's /stir was last answered by the registry (T-24,
# ``services/enrich``: a re-run stays due until then).
STIR_ANSWERED: Final = "stir_answered"
CARRIED_KEYS: Final = ("opener", "opener_meta", STIR_ANSWERED)


def _carried(
    previous: Mapping[str, Any] | None, breakdown: dict[str, Any]
) -> dict[str, Any]:
    """A re-score keeps what other writers put in the breakdown: the gates'
    verdicts (T-19, incl. ``gates.no_phone``), the enrichment trail (T-24)
    and the opener with how it was made (``opener``/``opener_meta``, T-30's
    ``services/openers``).
    ``gates.no_phone`` is the phone-less handoff's mark and holds only while
    there is no usable phone: a score that finds one drops it (the card is
    the ordinary one again, 06 §1.3; a manager's approval is recorded by
    ``approved_by='manager:<tg_id>'``)."""
    merged = dict(breakdown)
    if previous:
        gates = previous.get("gates")
        enrichment = previous.get("enrichment")
        if isinstance(gates, Mapping):
            merged["gates"] = {**dict(gates), **merged["gates"]}
        if isinstance(enrichment, list):
            merged["enrichment"] = list(enrichment)
        for key in CARRIED_KEYS:
            if key in previous and key not in merged:
                merged[key] = previous[key]
    if merged.get("usable_phone") is True and "no_phone" in merged["gates"]:
        merged["gates"] = {k: v for k, v in merged["gates"].items() if k != "no_phone"}
    return merged


def is_handoff(breakdown: Mapping[str, Any] | None) -> bool:
    """``score_breakdown.gates.no_phone`` is set (the phone-less handoff;
    the owner card's handoff variant reads this too, 06 §1.3)."""
    gates = (breakdown or {}).get("gates")
    return isinstance(gates, Mapping) and gates.get("no_phone") is True


_handoff = is_handoff

# ``score_breakdown.gates`` keys: this candidate may be carded at the warm
# floor; and when the sweep of parked candidates last judged it.
WARM_CARD: Final = "warm_card"
PARKED_JUDGED: Final = "parked_judged"


def is_warm_card(breakdown: Mapping[str, Any] | None) -> bool:
    """``score_breakdown.gates.warm_card`` is set and warm cards are on."""
    gates = (breakdown or {}).get("gates")
    return (
        settings.warm_card_min > 0
        and isinstance(gates, Mapping)
        and gates.get(WARM_CARD) is True
    )


def card_floor(breakdown: Mapping[str, Any] | None) -> int:
    """The total a candidate's card, its ✅ and its push need: 60, or
    ``WARM_CARD_MIN`` for a candidate carded warm. One home, so the card, the
    tap and the push gate cannot disagree (04 §7 item 13)."""
    if is_warm_card(breakdown):
        return min(settings.warm_card_min, scoring.HOT_MIN)
    return scoring.HOT_MIN


def warm_card_due(result: ScoreResult) -> bool:
    """A company worth one «oʻrtacha ball» card: warm, at or over
    ``WARM_CARD_MIN``, with a phone a manager can ring."""
    return (
        settings.warm_card_min > 0
        and result.tier == "warm"
        and result.usable_phone
        and result.total >= settings.warm_card_min
    )


def _mark_gate(candidate: LeadCandidate, key: str, value: Any) -> None:
    breakdown = dict(candidate.score_breakdown or {})
    breakdown["gates"] = {**dict(breakdown.get("gates") or {}), key: value}
    candidate.score_breakdown = breakdown


def mark_warm_card(candidate: LeadCandidate) -> None:
    _mark_gate(candidate, WARM_CARD, True)


def mark_parked_judged(candidate: LeadCandidate, *, now: datetime) -> None:
    _mark_gate(candidate, PARKED_JUDGED, now.isoformat())


def fresh_exhibitor_sql(now: datetime) -> sa.ColumnElement[bool]:
    """The candidate's company was on a show's list within
    ``FRESH_EXHIBITOR`` (04 open question 27 b)."""
    return (
        sa.select(Signal.id)
        .where(
            Signal.company_id == LeadCandidate.company_id,
            Signal.key == "vol_exhibitor",
            Signal.observed_at >= now - FRESH_EXHIBITOR,
        )
        .exists()
    )


async def _fresh_exhibitor(
    session: AsyncSession, candidate: LeadCandidate, result: ScoreResult, now: datetime
) -> bool:
    if result.tier != "cold" or candidate.enrich_attempts > 0:
        return False  # the only case ``route`` asks about
    found = await session.scalar(
        sa.select(fresh_exhibitor_sql(now)).where(LeadCandidate.id == candidate.id)
    )
    return bool(found)


async def _attribute(session: AsyncSession, candidate: LeadCandidate) -> None:
    """Name the candidate's source when its creation could not (02 §2.9
    «the source whose signal created the candidate»): the source of the
    company's first volume or origin signal written since the candidate was
    made — the signal a ``found`` row is first scored on — or, for a row
    older than every signal, the first one at all."""
    if candidate.primary_source_key is not None:
        return
    base = (
        sa.select(Signal.source_key)
        .where(
            Signal.company_id == candidate.company_id,
            Signal.key.in_(ATTRIBUTING_KEYS),
        )
        .order_by(Signal.observed_at, Signal.id)
        .limit(1)
    )
    made = (
        sa.select(LeadCandidate.created_at)
        .where(LeadCandidate.id == candidate.id)
        .scalar_subquery()
    )
    found = await session.scalar(
        base.where(Signal.created_at >= made)
    ) or await session.scalar(base)
    if found is not None:
        candidate.primary_source_key = found


async def rescore(
    session: AsyncSession,
    candidate: LeadCandidate,
    *,
    now: datetime,
    weights: scoring.WeightSet | None = None,
    families: Mapping[str, str] | None = None,
) -> ScoreResult:
    """Score ``candidate``'s company now and write the score (not the state):
    ``score``, ``tier``, ``score_breakdown`` (other writers' keys carried),
    ``weights_version``, ``last_scored_at``, ``primary_source_key`` when it
    is not yet known (``_attribute``), and ``companies.best_score``. The
    company row is locked first (``FOR NO KEY UPDATE``; the module's lock
    order)."""
    company = await session.get(
        Company,
        candidate.company_id,
        with_for_update={"key_share": True},
        populate_existing=True,
    )
    if company is None:
        raise LookupError(f"company {candidate.company_id} is gone")
    weights = weights or await scoring.load_weights(session)
    result = await _score_company(
        session, company, now=now, weights=weights, families=families
    )
    candidate.score = result.total
    candidate.tier = result.tier
    candidate.score_breakdown = _carried(candidate.score_breakdown, result.breakdown)
    candidate.weights_version = weights.version
    candidate.last_scored_at = now
    await _attribute(session, candidate)
    company.best_score = max(company.best_score or 0, result.total)
    await session.flush()
    return result


async def _score_company(
    session: AsyncSession,
    company: Company,
    *,
    now: datetime,
    weights: scoring.WeightSet,
    families: Mapping[str, str] | None,
) -> ScoreResult:
    if families is None:
        families = await source_families(session)
    signal_views, contact_views = await scoring.views_for(session, company)
    return scoring.score(
        signal_views, contact_views, source_families=families, weights=weights, now=now
    )


async def live_score(
    session: AsyncSession, candidate: LeadCandidate, *, now: datetime
) -> ScoreResult | None:
    """``candidate``'s company scored now and written nowhere — no lock, no
    write: what an owner card is judged by before it is shown (04 §7 item
    13's measure read before the owner is asked, not only at the push;
    ``cards.render_review``'s ``score_low``). A ``review`` row keeps its
    score between signals (score_job re-scores it on a new signal, never on
    plain decay), so the stored total of a card put off for a week is not
    the live one. None when the company is gone."""
    company = await session.get(Company, candidate.company_id)
    if company is None:
        return None
    weights = await scoring.load_weights(session)
    return await _score_company(session, company, now=now, weights=weights, families=None)


async def source_families(session: AsyncSession) -> dict[str, str]:
    rows = await session.execute(sa.select(Source.key, Source.family))
    return {str(k): str(f) for k, f in rows.all()}


def auto_approves(auto_push: bool) -> bool:
    """A source's ``auto_push`` approves its hot candidates (02 §2.9
    ``scored → approved(auto:<source>)``) only while ``AUTO_APPROVE`` is on.
    The weekly precision job earns ``auto_push`` (05 §B.2); whether earning
    it lets a lead skip the owner's card is the owner's switch — off until
    he turns it on (07 T-39, 06 open question 2: review everything until
    the precision numbers exist). /manbalar and /holat say «avto» by this."""
    return settings.auto_approve and auto_push


async def _auto_push(session: AsyncSession, source_key: str | None) -> bool:
    if source_key is None:
        return False
    found = await session.scalar(
        sa.select(Source.auto_push).where(Source.key == source_key)
    )
    return auto_approves(bool(found))


# make push-test's company (05 §B.1, tools/push_test.py): the only candidate
# whose breakdown says ``gates.test``; never pushed by the job, never counted.
SYNTHETIC_MARK: Final[Mapping[str, Any]] = {"gates": {"test": True}}


def synthetic_marked(candidate: LeadCandidate) -> bool:
    """``score_breakdown.gates.test`` is the JSON ``true``."""
    breakdown = candidate.score_breakdown or {}
    marks = breakdown.get("gates") if isinstance(breakdown, Mapping) else None
    return isinstance(marks, Mapping) and marks.get("test") is True


def synthetic_sql() -> sa.ColumnElement[bool]:
    """``synthetic_marked`` as SQL: true for the JSON ``true`` only, false
    (never NULL) for a candidate with no breakdown — so ``~synthetic_sql()``
    keeps every other row (crm_push.due_candidates, services/metrics)."""
    return LeadCandidate.score_breakdown.contains(SYNTHETIC_MARK).is_(sa.true())


async def apply_score(
    session: AsyncSession,
    candidate: LeadCandidate,
    result: ScoreResult,
    *,
    now: datetime,
    auto_push: bool,
    gate: gates.GateResult | None = None,
    walk: tuple[str, ...] | None = None,
) -> tuple[str, ...]:
    """Walk ``candidate`` through ``route``'s states — or the ``walk`` the
    caller decided (enrichment's warm re-ask, T-24) — or, when ``gate`` has
    a deciding failure, through ``gated_walk``'s, and record every gate's
    mark in ``score_breakdown.gates``; returns the walk."""
    facts = RouteFacts(
        auto_push=auto_push,
        hold_until=candidate.hold_until,
        enrich_attempts=candidate.enrich_attempts,
        usable_phone=result.usable_phone,
        no_phone=_handoff(candidate.score_breakdown),
        warm_card=is_warm_card(candidate.score_breakdown) and warm_card_due(result),
        fresh_exhibitor=await _fresh_exhibitor(session, candidate, result, now),
    )
    state = candidate.state
    if walk is None:
        walk = route(state, result.tier, facts, now=now)
    failure: gates.Failure | None = None
    if gate is not None:
        failure = gate.decide(card=card_bound(state, walk))
        walk = gated_walk(
            state,
            walk,
            failure,
            enrich_left=candidate.enrich_attempts < MAX_ENRICH_ATTEMPTS,
        )
        breakdown = dict(candidate.score_breakdown or {})
        breakdown["gates"] = {**dict(breakdown.get("gates") or {}), **gate.marks}
        candidate.score_breakdown = breakdown
        await gates.apply_effects(session, candidate.company_id, failure)
    held_until = failure.until if failure is not None else None
    for target in walk:
        await transition(
            session,
            candidate,
            target,
            now=now,
            approved_by=(
                f"auto:{candidate.primary_source_key}" if target == "approved" else None
            ),
            exclude_reason=failure.reason if target == "excluded" and failure else None,
            suppressed_by=(
                failure.hit.id
                if target == "suppressed" and failure and failure.hit
                else None
            ),
            hold_until=held_until if target == "hold" else None,
        )
    if failure is not None and failure.decision == "hold" and not walk:
        # Already held: the gate's window extends the hold, never shortens it.
        candidate.hold_until = _later(candidate.hold_until, held_until)
        await session.flush()
    return walk


# --- the two other producers ----------------------------------------------------------


async def phone_less_review(
    session: AsyncSession, candidate: LeadCandidate, *, now: datetime
) -> None:
    """02 §2.9 / 04 §5.2 F-12: ``enriching → review`` after the third attempt
    for a candidate with no usable phone, ``score ≥ 60`` and a Telegram
    username on a contact: ``tier='warm'``, ``score_breakdown.gates.no_phone
    = true`` (the owner card's handoff variant, 06 §1.3). Raises
    IllegalTransition when any of that does not hold."""
    source = candidate.state
    if source != "enriching":
        raise IllegalTransition(source, "review", "not enriching")
    if candidate.enrich_attempts < MAX_ENRICH_ATTEMPTS:
        raise IllegalTransition(source, "review", "attempts left")
    if candidate.score is None or candidate.score < scoring.HOT_MIN:
        raise IllegalTransition(source, "review", "score below 60")
    company = await session.get(Company, candidate.company_id)
    if company is None:
        raise LookupError(f"company {candidate.company_id} is gone")
    _, contacts = await scoring.views_for(session, company)
    if any(scoring.usable_phone(c) for c in contacts):
        raise IllegalTransition(source, "review", "has a phone")
    # A contact row's username (02 §2.9 «contacts.telegram_username IS NOT
    # NULL») — the person a manager writes to; the company's own channel
    # (``companies.telegram_channel``) is a broadcast nobody can answer.
    writable = await session.scalar(
        sa.select(
            sa.exists().where(
                Contact.company_id == company.id,
                Contact.telegram_username.is_not(None),
                Contact.anonymised_at.is_(None),
            )
        )
    )
    if not writable:
        raise IllegalTransition(source, "review", "no telegram username")
    breakdown = dict(candidate.score_breakdown or {})
    breakdown["gates"] = {**dict(breakdown.get("gates") or {}), "no_phone": True}
    candidate.score_breakdown = breakdown
    candidate.tier = "warm"
    await transition(session, candidate, "review", now=now)


async def manager_phone_rescore(
    session: AsyncSession, candidate: LeadCandidate, *, tg_id: int, now: datetime
) -> ScoreResult:
    """A manager's ``/tel`` phone after a handoff (06 §1.7): re-score at once
    and, with a usable phone, ``hold → scored → approved`` with
    ``approved_by='manager:<tg_id>'``. Without one the candidate stays in
    ``hold`` with its new score. Raises IllegalTransition unless in hold."""
    if candidate.state != "hold":
        raise IllegalTransition(candidate.state, "scored", "not in hold")
    result = await rescore(session, candidate, now=now)
    if result.usable_phone:
        await transition(session, candidate, "scored", now=now)
        await transition(
            session, candidate, "approved", now=now, approved_by=f"manager:{tg_id}"
        )
    return result


# --- score_job (04 §0) --------------------------------------------------------------

SessionFactory = Callable[[], AsyncSession]


@dataclass(slots=True)
class ScoreReport:
    claimed: int = 0
    scored: int = 0
    failed: int = 0
    moved: dict[str, int] = field(default_factory=dict)

    def as_dict(self) -> dict[str, int]:
        counts = {"claimed": self.claimed, "scored": self.scored, "failed": self.failed}
        counts.update({f"to_{state}": n for state, n in sorted(self.moved.items())})
        return counts


def _stale(now: datetime) -> sa.ColumnElement[bool]:
    """A candidate score_job owes a score: open in a re-scored state, and
    marked stale, or older than its company's newest signal, or a hold whose
    ``hold_until`` ran out since its last score (a review that expired, a
    cooldown — 02 §2.9's timed holds come back without a new signal); and —
    for ``found`` — a volume signal to score on (02 §2.9)."""
    has_volume = (
        sa.select(Signal.id)
        .where(
            Signal.company_id == LeadCandidate.company_id,
            Signal.key.in_(signals.VOLUME_KEYS),
        )
        .exists()
    )
    hold_ran_out = sa.and_(
        LeadCandidate.state == "hold",
        LeadCandidate.hold_until <= now,
        LeadCandidate.last_scored_at < LeadCandidate.hold_until,
    )
    return sa.and_(
        LeadCandidate.state.in_(RESCORE_STATES),
        sa.or_(
            LeadCandidate.last_scored_at.is_(None),
            Company.last_signal_at > LeadCandidate.last_scored_at,
            hold_ran_out,
        ),
        sa.or_(LeadCandidate.state != "found", has_volume),
    )


async def _score_one(
    session_factory: SessionFactory,
    *,
    now: datetime,
    done: set[uuid.UUID],
    weights: scoring.WeightSet,
    families: Mapping[str, str],
    report: ScoreReport,
) -> bool:
    """Claim the oldest stale candidate with its company (``FOR NO KEY UPDATE
    OF lead_candidates, companies SKIP LOCKED``: the module's lock order, and
    a company a writer holds is skipped — that writer marks it stale again)
    and score it in its own transaction. False when nothing is owed."""
    async with session_factory() as session, session.begin():
        stmt = (
            sa.select(LeadCandidate)
            .join(Company, Company.id == LeadCandidate.company_id)
            .where(_stale(now))
        )
        if done:
            stmt = stmt.where(LeadCandidate.id.not_in(done))
        candidate = await session.scalar(
            stmt.order_by(LeadCandidate.created_at, LeadCandidate.id)
            .limit(1)
            .with_for_update(
                # A column names its table: OF lead_candidates, companies.
                of=[LeadCandidate.id, Company.id],
                skip_locked=True,
                key_share=True,
            )
        )
        if candidate is None:
            return False
        report.claimed += 1
        # Read before the savepoint: its rollback expires the row, and an
        # expired attribute cannot be loaded in the handler.
        candidate_id = candidate.id
        done.add(candidate_id)
        try:
            async with session.begin_nested():
                result = await rescore(
                    session, candidate, now=now, weights=weights, families=families
                )
                walk = await apply_score(
                    session,
                    candidate,
                    result,
                    now=now,
                    auto_push=await _auto_push(session, candidate.primary_source_key),
                    gate=await gates.evaluate(session, candidate.company_id, now=now),
                )
        except Exception as exc:
            # A candidate that cannot be scored costs only itself; the error
            # class only (a message may carry a row's values, 06 §4.5).
            log.error(
                "scoring failed",
                extra={"candidate_id": str(candidate_id), "error": type(exc).__name__},
            )
            report.failed += 1
            return True
        report.scored += 1
        if walk:
            report.moved[walk[-1]] = report.moved.get(walk[-1], 0) + 1
    return True


async def score_batch(
    session_factory: SessionFactory = SessionLocal,
    *,
    now: datetime,
    limit: int = SCORE_LIMIT,
) -> ScoreReport:
    """Score up to ``limit`` stale candidates, one transaction each, with the
    weights and source families read once for the batch."""
    async with session_factory() as session:
        weights = await scoring.load_weights(session)
        families = await source_families(session)
    report = ScoreReport()
    done: set[uuid.UUID] = set()
    for _ in range(limit):
        if not await _score_one(
            session_factory,
            now=now,
            done=done,
            weights=weights,
            families=families,
            report=report,
        ):
            break
    return report


async def score_job(
    *, now: datetime | None = None, limit: int = SCORE_LIMIT
) -> dict[str, int]:
    """The scheduled job: the ``score`` slot of the worker table (every 15
    min, and at once on ``NOTIFY cs_interaction``, 04 §0); its listener
    records the ``job:score`` heartbeat. Counts are logged (ids and counts
    only) and returned."""
    report = await score_batch(now=now or datetime.now(settings.tz), limit=limit)
    counts = report.as_dict()
    if report.claimed:
        log.info("score_job", extra={"counts": counts})
    return counts


# --- what a push reads (05 §B.1 ``CandidateView``) -----------------------------------


@dataclass(frozen=True, slots=True)
class SignalEvidence:
    """One signal of the company's lineage with the evidence it stands on:
    what the ERP note cites (URL + date + verbatim quote)."""

    signal_id: int
    key: str
    group: str
    points: int
    value: Decimal | None
    quote: str | None
    observed_at: datetime
    source_key: str
    source_family: str
    evidence_id: int
    url: str
    published_at: datetime | None
    fetched_at: datetime
    excerpt: str


@dataclass(frozen=True, slots=True)
class PersonView:
    """The person the note's «Masʼul» line may name — a person-tier contact
    with its ``legal_basis`` (05 §B.1), the decision maker first (CLAUDE.md:
    at most one per company). Only a decision maker's handle is ever sent as
    ``telegram`` (``load_view``)."""

    full_name: str
    role: str | None
    telegram_username: str | None


@dataclass(frozen=True, slots=True)
class CandidateView:
    """Read-only: everything ``crm_push.build_payload`` reads (05 §B.1). The
    signals are ranked best first — the volume group before origin before
    the rest, by points, then the newest."""

    candidate_id: uuid.UUID
    company_id: uuid.UUID
    external_id: str
    display_name: str
    legal_form: str | None
    stir: str | None
    city: str | None
    address: str | None
    website_domain: str | None
    telegram: str | None
    instagram: str | None
    registry_status: str
    sectors: tuple[str, ...]
    goods: tuple[str, ...]
    volume_band: str
    phone: str | None
    person: PersonView | None
    signals: tuple[SignalEvidence, ...]
    stated_m3: Decimal | None
    score: int
    breakdown: Mapping[str, Any]
    opener: str | None = None
    per_month: str | None = None
    # A weight or a half truck converted to m³ (``push_gate.estimated_m3``):
    # said as «taxminan», never sent as ``kub``.
    estimated_m3: VolumeReading | None = None


# The groups a note's first line may cite, in the order it prefers them.
CITED_GROUPS: Final = ("volume", "origin", "solidity")


def _signal_rank(s: SignalEvidence) -> tuple[int, int, float]:
    group = CITED_GROUPS.index(s.group) if s.group in CITED_GROUPS else len(CITED_GROUPS)
    return (group, -s.points, -s.observed_at.timestamp())


async def load_view(
    session: AsyncSession, candidate_id: uuid.UUID, *, now: datetime
) -> CandidateView:
    """Assemble the ``CandidateView`` of ``candidate_id`` (05 §B.1): the
    company, the lead contact the push gate chooses (``push_gate.lead_contact``),
    the decision maker with a legal basis, the lineage's live signals with
    their evidence, the stated volume, the score's breakdown and — when 04's
    draft or the playbook template stored one — the opener
    (``score_breakdown.opener``, ``services/openers``). Raises LookupError for a candidate
    or a company that is gone."""
    from clientscrapper.services import push_gate  # it imports this module

    candidate = await session.get(LeadCandidate, candidate_id, populate_existing=True)
    if candidate is None:
        raise LookupError(f"candidate {candidate_id} is gone")
    company = await session.get(Company, candidate.company_id, populate_existing=True)
    if company is None:
        raise LookupError(f"company {candidate.company_id} is gone")
    lineage = sorted((await companies.lineages(session, [company.id]))[company.id])
    lead = await push_gate.lead_contact(session, candidate)
    contacts = (
        await session.scalars(
            sa.select(Contact)
            .where(Contact.company_id.in_(lineage), Contact.anonymised_at.is_(None))
            .order_by(Contact.created_at, Contact.id)
        )
    ).all()
    person = next(
        (
            PersonView(c.full_name, c.role, c.telegram_username)
            for c in sorted(contacts, key=lambda c: not c.is_decision_maker)
            if c.tier == "person" and c.legal_basis and c.full_name
        ),
        None,
    )
    company_tier = [c for c in contacts if c.tier == "company"]
    if lead is not None and lead.tier == "company":
        company_tier.sort(key=lambda c: c.id != lead.id)
    telegram = company.telegram_channel or next(
        (c.telegram_username for c in company_tier if c.telegram_username), None
    )
    if telegram is None:
        # 05 §B.1: '@company' or the decision maker's handle only with its
        # legal basis — a person who is no decision maker (a bio-less poster)
        # is named on the «Masʼul» line at most, never sent as `telegram`.
        telegram = next(
            (
                c.telegram_username
                for c in contacts
                if c.tier == "person"
                and c.is_decision_maker
                and c.legal_basis
                and c.telegram_username
            ),
            None,
        )
    instagram = company.instagram or next(
        (c.instagram for c in company_tier if c.instagram), None
    )
    try:
        weights = await scoring.load_weights(session)
    except LookupError:
        weights = scoring.weights_v1()
    families = await source_families(session)
    rows = (
        await session.execute(
            sa.select(Signal, Evidence)
            .join(Evidence, Evidence.id == Signal.evidence_id)
            .where(
                Signal.company_id.in_(lineage),
                sa.or_(Signal.expires_at.is_(None), Signal.expires_at > now),
            )
        )
    ).all()
    found = [
        SignalEvidence(
            signal_id=sig.id,
            key=sig.key,
            group=weights.rows[sig.key].group if sig.key in weights.rows else "other",
            points=weights.rows[sig.key].points if sig.key in weights.rows else 0,
            value=sig.value,
            quote=sig.quote,
            observed_at=sig.observed_at,
            source_key=sig.source_key,
            source_family=families.get(sig.source_key, sig.source_key),
            evidence_id=ev.id,
            url=ev.url,
            published_at=ev.published_at,
            fetched_at=ev.fetched_at,
            excerpt=ev.excerpt,
        )
        for sig, ev in rows
    ]
    breakdown = candidate.score_breakdown or {}
    opener = breakdown.get("opener")
    return CandidateView(
        candidate_id=candidate.id,
        company_id=company.id,
        external_id=push_gate.external_id_for(company.id, now),
        display_name=company.display_name,
        legal_form=company.legal_form,
        stir=company.stir.strip() if company.stir else None,
        city=company.city,
        address=company.address,
        website_domain=company.website_domain,
        telegram=telegram,
        instagram=instagram,
        registry_status=company.registry_status,
        sectors=tuple(company.sectors or ()),
        goods=tuple(company.goods or ()),
        volume_band=company.volume_band,
        phone=lead.phone if lead is not None else None,
        person=person,
        signals=tuple(sorted(found, key=_signal_rank)),
        stated_m3=await push_gate.stated_m3(session, lineage),
        estimated_m3=await push_gate.estimated_m3(session, lineage),
        score=candidate.score or 0,
        breakdown=breakdown,
        opener=opener if isinstance(opener, str) and opener.strip() else None,
    )
