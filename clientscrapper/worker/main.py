# VENDORED_FROM dailyJournal@6b1f67f miya/worker/main.py
"""The scheduler process (APScheduler, Asia/Tashkent).

``JOB_TABLE`` is every scheduled job of the spec — 03 §3 (collectors), 04 §0
(the pipeline), 05 (push, reconcile, precision) and 06 (health, backups,
digest, retention) — in one place. A row whose ``job`` is set is registered;
a row whose ``job`` is None is a **slot**: the cadence is written down, the
task that builds it is named, and nothing is imported that does not exist
yet. The task fills its slot (``job=collector_job(ErpSync, "delta")`` or its
own coroutine) and ``tests/test_worker_schedule.py`` holds the table to the
spec.

Built here (T-08):

* ``heartbeat`` — every minute: the worker's own liveness row, then the
  dead-man GET of ``DEADMAN_PING_URL`` at most every ``DEADMAN_PING_MINUTES``
  (06 §4.2: the only alarm that does not depend on the bot);
* ``health`` — every 5 minutes: one status, its problems, and the alert
  ledger decides what is said (``health.tell``); with the database gone only
  the critical problems, deduped in this process;
* ``backup`` — at ``BACKUP_TIME``: ``pg_dump -Fc | age``, pruned, the
  ``backup`` heartbeat ``{ok, size, sent, path, error}`` and the
  ``backup_counts`` the drill compares with;
* ``restore_drill`` — ``RESTORE_DRILL_DAY`` 05:00.

Built by later tasks and registered here: the five ERP feed cadences, read
from ``collectors/erp_sync.JOBS`` (T-09's suppression delta/full, T-10's
outcomes/quarter/year walks), each ``run_collector(ErpSync, variant=…)``;
``resolve`` (T-17, ``services/companies.resolve_job``, every 2 minutes);
``telegram_monitor`` (T-14, ``run_collector(TelegramMonitor)``);
``exhibitors`` (T-32, ``run_collector(Exhibitors)``, Monday 09:00 on
``sources.exhibitors.cron``: the show lists in their window, 03 §2.8);
``serp_layer`` (T-25, ``run_collector(SerpLayer)``, 10:00 and 14:00: a slice
of the week's web searches and the firms' own sites they lead to);
``classify`` (T-15, ``services/classify.classify_job``, woken by
``cs_interaction``); the batch lane (T-16, ``services/model_jobs``):
``model_batch_submit`` at 23:30 and ``model_batch_collect`` every 30 minutes
00:30–08:00 — the ``company_verdict`` kind they carry, and the night's
selection the submit runs first, are T-30's ``services/verdict``, which also
fills ``verdict`` (every 10 minutes: the instant verdicts, then the openers;
never the batch lane's fallbacks, which only the 23:30 run takes);
``score`` (T-18, ``services/candidates.score_job``, every 15 minutes and at
once on ``cs_interaction``); ``review_cards`` (T-21,
``services/reviews.review_cards_job``, every 2 minutes: the expiry sweep at
any hour, the cards inside ``REVIEW_HOURS``, through the owner bot's
``BotCards`` that ``connect_owner_bot`` wires); ``enrich`` (T-24,
``services/enrich.enrich_job`` with the shared Fetcher, every 10 minutes
07:00–22:00: the warm re-asks, the ``/stir`` re-runs, the E0–E6 attempts);
``crm_push`` (T-28,
``services/crm_push.crm_push_job``, every minute, sending only inside the
push window) and ``reconcile`` (T-28, ``crm_push.reconcile_job``, every 10
minutes: a crashed claim, the ``unknown`` outcomes walk, rule 5's re-push);
``directories`` (T-22, ``run_collector(Directories)``: the weekly diff on
``sources.directories.cron``, and ``directories_full``, the monthly full
crawl, as the ``full`` variant);
``source_precision`` (T-36, ``erp_feeds.source_precision_job``, Sunday 04:00:
the 30-day precision, ``auto_push`` both ways, the low-precision pause);
``retention`` (T-31, ``services/retention.retention_job``, 04:15: 02 §4's
steps, each in its own transaction with its own ``purge_log`` row).

**The event-driven path** (04 §0, 01 N-06). A slot with ``wakes_on`` also
runs when its ``NOTIFY`` channel speaks: :func:`listen_for_wakes` holds a
``LISTEN`` connection of its own and moves each such job's next run to now
(``wake``); the cron is the fallback sweep for a notification lost while
nobody listened — and on every (re)connect the listener wakes them all once,
for what was said while it was away. A wake that lands while the job runs is
not dropped by ``max_instances=1``: the job is not moved (APScheduler would
only skip a second instance) but runs once more when it ends
(``wakeable``). A payload ``<slot id>:<…>`` is that job's own announcement
(``telegram_monitor`` linking a message for the classifier, ``classify`` a
result for the scorer) and wakes the jobs **after** it on the channel — the
table lists a channel's slots upstream first (telegram_monitor, classify,
score), and each stage wakes the next (04 §0) — never the one that said it
nor a stage before it: an applied classification has nothing for the
collector to read. ``resolve`` announces on the channel without waking on it
(``resolve:<id>``, a resolved Telegram row for the scorer): it stands after
``classify`` (``ANNOUNCES_AFTER``), so it wakes the scorer alone.

Every job's outcome is also recorded as a ``job:<id>`` heartbeat by an
APScheduler listener (04 §0: «every job … beats job:<id>»). Crons are
standard crontab read by ``services/crontab`` (day-of-week 0 = Sunday — never
APScheduler's own numbering). A collector's primary cadence is its
``sources.cron`` (editable from ``/manbalar``, 03 §3); the table carries the
seeded value and a test keeps the two equal.

Alerts reach the owner through one seam, :func:`set_owner_notifier`: a
callable ``(text) -> delivered`` with no recipient argument, wired by
``connect_owner_bot`` (``bot/deliver.to_person`` with ``OWNER_TELEGRAM_ID``)
when a bot token and an owner are configured; without them nothing is
delivered, nothing is marked said, and every problem stays due. Nothing in
this process sends a message to anyone else, ever.

``make collect`` runs one built collector slot's ``job`` once, in a one-off
process beside the leader (:func:`collect_now`, ``tools/collect.py``): the
function the scheduler registers, no leader lock taken; the source's own
``COLLECT_LOCK`` held instead, which the leader's reclaim of a dead worker's
runs respects.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import logging
import re
import sys
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta, tzinfo
from pathlib import Path
from time import monotonic
from typing import Any, Final

import httpx
import sqlalchemy as sa
from apscheduler.events import (
    EVENT_JOB_ERROR,
    EVENT_JOB_EXECUTED,
    EVENT_JOB_MAX_INSTANCES,
    JobExecutionEvent,
    JobSubmissionEvent,
)
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.base import BaseTrigger
from apscheduler.triggers.combining import OrTrigger
from apscheduler.triggers.interval import IntervalTrigger
from sqlalchemy.ext.asyncio import AsyncSession

from clientscrapper.collectors import erp_sync, runner
from clientscrapper.collectors.base import Collector
from clientscrapper.collectors.brand_dealers import BrandDealers
from clientscrapper.collectors.directories import Directories
from clientscrapper.collectors.exhibitors import Exhibitors
from clientscrapper.collectors.runner import run_collector
from clientscrapper.collectors.serp_layer import SerpLayer
from clientscrapper.collectors.telegram_monitor import TelegramMonitor
from clientscrapper.config import settings
from clientscrapper.db.models import CollectorRun, Heartbeat, Source
from clientscrapper.db.session import engine, session_scope
from clientscrapper.logs import setup_logging
from clientscrapper.services import (
    backup,
    candidates,
    chats,
    classify,
    companies,
    costs,
    crm_push,
    crontab,
    digest,
    enrich,
    erp_feeds,
    health,
    model_jobs,
    restore_drill,
    retention,
    reviews,
    verdict,
)
from clientscrapper.services import http as http_layer
from clientscrapper.services.lifecycle import (
    install_stop_signals,
    remove_stop_signals,
    run_main,
)

log = logging.getLogger(__name__)

Job = Callable[[], Awaitable[Any]]

# --- the owner seam ------------------------------------------------------------


async def _not_wired(text: str) -> bool:
    log.warning("owner notifier not wired: nothing delivered (the owner bot, T-20)")
    return False


@dataclass(slots=True)
class _Seams:
    notify: health.OwnerNotify = _not_wired
    # (piece, caption) -> delivered: the nightly file to the owner's Telegram.
    send_document: Callable[[Path, str], Awaitable[bool]] | None = None


_seams = _Seams()


def set_owner_notifier(notify: health.OwnerNotify | None) -> None:
    """Who tells the owner: ``(text) -> delivered``. The recipient is fixed
    inside it (``OWNER_TELEGRAM_ID``) — there is no argument to point it at
    anybody else (06 §4.3). ``costs.ask`` tells cost_cap through it too, held
    inside QUIET_HOURS like every warning (06 §4.2)."""
    _seams.notify = notify or _not_wired
    costs.set_cap_notifier(notify, hold=health.in_quiet_hours)


def set_backup_sender(send: Callable[[Path, str], Awaitable[bool]] | None) -> None:
    """``(file, caption) -> delivered``: one document to the owner (T-20)."""
    _seams.send_document = send


async def notify(text: str) -> bool:
    return await _seams.notify(text)


def connect_owner_bot() -> Any | None:
    """The owner seams over the owner bot (T-20): with a token and an owner,
    the notifier and the backup sender are ``bot/deliver``'s — whose
    ``to_person`` refuses every chat but the owner's; without them nothing
    is delivered and nothing is marked said. The bot client, or None.
    aiogram is imported here, not at the top: the scheduler's tests import
    this module and need no Telegram client."""
    from clientscrapper.bot import deliver
    from clientscrapper.bot.cards_out import BotCards

    if not deliver.configured():
        return None
    bot = deliver.make_bot()
    set_owner_notifier(deliver.owner_notifier(bot))
    set_backup_sender(deliver.document_sender(bot))
    # review_cards_job's cards (T-21): the owner's and the managers' only.
    reviews.set_card_sender(BotCards(bot))
    return bot


async def disconnect_owner_bot(bot: Any | None) -> None:
    set_owner_notifier(None)
    set_backup_sender(None)
    reviews.set_card_sender(None)
    if bot is not None:
        with contextlib.suppress(Exception):
            await bot.session.close()


# --- the table -------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class JobSlot:
    """One scheduled job. ``triggers`` are standard crontab expressions or
    ``every <n>m`` / ``every <n>s``; several fire as one job (an OrTrigger).
    ``wakes_on`` names the ``NOTIFY`` channel the job also listens on (04 §0,
    the event-driven Telegram path) — the cron is then the fallback sweep.
    ``source_key``/``variant`` name a collector run; ``primary`` says its
    cron is ``sources.cron``."""

    id: str
    triggers: tuple[str, ...]
    task: str
    job: Job | None = None
    source_key: str | None = None
    variant: str | None = None
    primary: bool = False
    wakes_on: str | None = None
    note: str = ""
    # Handed the scheduler (the heartbeat counts its jobs).
    pass_scheduler: bool = field(default=False, compare=False)


def _at(moment: time) -> str:
    return f"{moment.minute} {moment.hour} * * *"


def _collector(
    id: str,
    cron: str,
    task: str,
    source_key: str | None,
    variant: str | None = None,
    *,
    primary: bool = False,
    note: str = "",
) -> JobSlot:
    return JobSlot(
        id=id,
        triggers=(cron,),
        task=task,
        source_key=source_key,
        variant=variant,
        primary=primary,
        note=note,
    )


# The notes the table carries for the ERP cadences (03 §3, 05 §B.2).
_ERP_NOTES: Final[Mapping[str, str]] = {"outcomes": "cursor + recent walks"}
# The nightly outcomes cadence (cursor + recent walks), the one catch_up moves.
OUTCOMES_JOB: Final = next(j.id for j in erp_sync.JOBS if j.variant == "outcomes")


def _erp_sync_slot(erp: erp_sync.ErpJob) -> JobSlot:
    """One ERP cadence of ``erp_sync.JOBS`` as a built slot: the delta is the
    row's own cron (``sources.erp_sync.cron``), the others are variants."""
    return JobSlot(
        id=erp.id,
        triggers=(erp.cron,),
        task=erp.task,
        job=collector_job(erp_sync.ErpSync, erp.variant),
        source_key=erp_sync.ErpSync.key,
        variant=erp.variant,
        primary=erp.variant == "delta",
        note=_ERP_NOTES.get(erp.variant, ""),
    )


def job_table() -> tuple[JobSlot, ...]:
    """Every job of the spec, built or a slot (see the module docstring)."""
    drill_day = settings.restore_drill_day
    return (
        # --- 06: health, backups (T-08) -----------------------------------------
        JobSlot("heartbeat", ("every 1m",), "T-08", heartbeat_job, pass_scheduler=True),
        JobSlot("health", ("every 5m",), "T-08", health_job),
        JobSlot("backup", (_at(settings.backup_time_parsed),), "T-08", backup_job),
        JobSlot("restore_drill", (f"0 5 * * {drill_day}",), "T-08", restore_drill_job),
        # --- 03 §3: collectors --------------------------------------------------
        # The ERP feeds (T-09 suppression, T-10 outcomes): erp_sync.JOBS is the
        # one statement of their ids, crons and variants.
        *(_erp_sync_slot(erp) for erp in erp_sync.JOBS),
        JobSlot(
            "telegram_monitor",
            ("*/15 * * * *",),
            "T-14",
            collector_job(TelegramMonitor),
            source_key=TelegramMonitor.key,
            primary=True,
            wakes_on=chats.INTERACTION_CHANNEL,
            note="join (10–20 h) and backfill (01:00) run in the userbot process",
        ),
        JobSlot(
            "serp_layer",
            ("0 10,14 * * *",),
            "T-25",
            collector_job(SerpLayer),
            source_key=SerpLayer.key,
            primary=True,
        ),
        _collector("serp_layer_night", "10 2 * * *", "T-25", "serp_layer", "night"),
        _collector(
            "instagram_discovery",
            "0 11 * * *",
            "T-26",
            "instagram_discovery",
            primary=True,
        ),
        _collector(
            "instagram_hashtags", "0 12 * * *", "T-26", "instagram_discovery", "hashtags"
        ),
        _collector("olx_business", "0 7 * * *", "T-27", "olx_business", primary=True),
        _collector("olx_business_full", "0 7 * * 4", "T-27", "olx_business", "full"),
        # T-22: the directories — the weekly diff on the row's own cron, the
        # monthly full crawl (one site a night, 1st–7th) as its variant.
        JobSlot(
            "directories",
            ("0 23 * * 4",),
            "T-22",
            collector_job(Directories),
            source_key=Directories.key,
            primary=True,
            note="weekly diff; on a 1st–7th night that night's site in full too",
        ),
        JobSlot(
            "directories_full",
            ("0 23 1-7 * *",),
            "T-22",
            collector_job(Directories, "full"),
            source_key=Directories.key,
            variant="full",
            note="one site a night (SubSource.full_night), the diff too on its day",
        ),
        _collector("hh_vacancies", "20 */4 * * *", "T-23", "hh_vacancies", primary=True),
        JobSlot(
            "exhibitors",
            ("0 9 * * 1",),
            "T-32",
            collector_job(Exhibitors),
            source_key=Exhibitors.key,
            primary=True,
            note="the calendar's windows, and each show's archive once a year",
        ),
        _collector("maps", "0 10 * * 2", "T-33", "maps", primary=True, note="text"),
        _collector("maps_details", "30 10 * * *", "T-33", "maps", "details"),
        _collector("maps_2gis", "40 10 * * *", "T-33", "maps", "twogis"),
        JobSlot(
            "brand_dealers",
            ("0 13 1-10 * *",),
            "T-34",
            collector_job(BrandDealers),
            source_key=BrandDealers.key,
            primary=True,
            note="the month's brand searches, a slice a day",
        ),
        _collector("uzum_sellers", "0 9 * * 5", "T-37", "uzum_sellers", primary=True),
        _collector("uzum_shops", "0 4 15 * *", "T-37", "uzum_sellers", "shops"),
        _collector("tenders", "0 4 * * 6", "T-38", None, note="phase 2; no sources row"),
        # --- 04 §0: the pipeline -----------------------------------------------
        JobSlot(
            "classify",
            ("every 15m",),
            "T-15",
            classify.classify_job,
            wakes_on=chats.INTERACTION_CHANNEL,
        ),
        JobSlot(
            "model_batch_submit",
            ("30 23 * * *",),
            "T-16",
            model_jobs.model_batch_submit_job,
        ),
        JobSlot(
            "model_batch_collect",
            ("30 0 * * *", "0,30 1-7 * * *", "0 8 * * *"),
            "T-16",
            model_jobs.model_batch_collect_job,
            note="every 30 min 00:30–08:00",
        ),
        JobSlot("resolve", ("every 2m",), "T-17", companies.resolve_job),
        JobSlot(
            "score",
            ("every 15m",),
            "T-18",
            candidates.score_job,
            wakes_on=chats.INTERACTION_CHANNEL,
        ),
        JobSlot(
            "review_cards",
            ("every 2m",),
            "T-21",
            reviews.review_cards_job,
            note="sends inside REVIEW_HOURS",
        ),
        JobSlot(
            "enrich",
            ("*/10 7-21 * * *",),
            "T-24",
            enrich_job,
            note="every 10 min 07:00–22:00",
        ),
        JobSlot("verdict", ("every 10m",), "T-30", verdict.verdict_job),
        # --- 05: push, reconcile, precision ---------------------------------------
        JobSlot(
            "crm_push",
            ("every 1m",),
            "T-28",
            crm_push.crm_push_slot,
            note="sends inside PUSH_WINDOW",
        ),
        JobSlot("reconcile", ("every 10m",), "T-28", crm_push.reconcile_slot),
        JobSlot("source_precision", ("0 4 * * 0",), "T-36", source_precision_job),
        # --- 06: digest, retention --------------------------------------------------
        JobSlot(
            "digest",
            (_at(settings.digest_time_parsed),),
            "T-35",
            digest_job,
            note="an undelivered one is tried again with a backoff while it is due",
            pass_scheduler=True,
        ),
        JobSlot("retention", ("15 4 * * *",), "T-31", retention.retention_job),
    )


def build_trigger(specs: tuple[str, ...], tz: tzinfo) -> BaseTrigger:
    """One trigger for a slot's expressions (crontab or ``every <n>m|s``)."""
    parts: list[BaseTrigger] = []
    for spec in specs:
        if spec.startswith("every "):
            amount, unit = spec[len("every ") : -1], spec[-1]
            if not amount.isdigit() or unit not in {"m", "s"} or int(amount) < 1:
                raise crontab.CrontabError(f"interval {spec!r}")
            seconds = int(amount) * (60 if unit == "m" else 1)
            parts.append(IntervalTrigger(seconds=seconds, timezone=tz))
        else:
            parts.append(crontab.trigger(spec, tz))
    if not parts:
        raise crontab.CrontabError("a job needs a trigger")
    return parts[0] if len(parts) == 1 else OrTrigger(parts)


def slot_trigger(
    slot: JobSlot, source_crons: Mapping[str, str | None], tz: tzinfo
) -> BaseTrigger | None:
    """The trigger a built slot runs on, or None when it is not scheduled.

    A primary collector runs on its ``sources.cron`` (03 §3); a row whose
    cron is NULL is not scheduled (02 §2.1: NULL = never scheduled — health
    stops judging it too); a key absent from ``source_crons`` (the table
    could not be read) keeps the seeded cron. A ``sources.cron`` the
    translator refuses — an owner edit — falls back to the seeded cron with
    an error line, and ``health`` names it under collector_silent: one bad
    row must not keep the whole worker from starting (a crash loop under
    ``restart: unless-stopped``)."""
    if slot.primary and slot.source_key and slot.source_key in source_crons:
        override = source_crons[slot.source_key]
        if override is None:
            log.info("sources.cron is NULL: not scheduled", extra={"job": slot.id})
            return None
        try:
            return build_trigger((override,), tz)
        except crontab.CrontabError:
            log.error(
                "sources.cron refused; the seeded cron is used",
                extra={"job": slot.id, "source": slot.source_key},
            )
    return build_trigger(slot.triggers, tz)


def build_scheduler(
    slots: tuple[JobSlot, ...] | None = None,
    *,
    source_crons: Mapping[str, str | None] | None = None,
) -> AsyncIOScheduler:
    """The scheduler with every built row of ``slots`` (default: the table)
    registered: one instance at a time, a missed run coalesced, a cron run up
    to an hour late still made. ``source_crons`` (``sources.key`` → cron)
    overrides a primary collector's seeded cron (``slot_trigger``)."""
    tz = settings.tz
    scheduler = AsyncIOScheduler(timezone=tz)
    for slot in slots if slots is not None else job_table():
        if slot.job is None:
            continue
        trigger = slot_trigger(slot, source_crons or {}, tz)
        if trigger is None:
            continue
        args = [scheduler] if slot.pass_scheduler else []
        scheduler.add_job(
            wakeable(slot.id, slot.job) if slot.wakes_on else slot.job,
            trigger,
            args=args,
            id=slot.id,
            name=slot.id,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=3600,
        )
    return scheduler


# --- collector jobs --------------------------------------------------------------


@dataclass(slots=True)
class _Shared:
    # One Fetcher for every collector run: one breaker, one robots cache, one
    # set of host buckets (03 §1.1).
    fetcher: http_layer.Fetcher | None = None


_shared = _Shared()


def shared_fetcher() -> http_layer.Fetcher:
    if _shared.fetcher is None:
        # The disk copy of robots.txt (03 §1.1): a restart asks no host again
        # within the day (the wave-5 seam review).
        _shared.fetcher = http_layer.Fetcher(robots_dir=http_layer.robots_cache_dir())
    return _shared.fetcher


def collector_job(cls: type[Collector], variant: str | None = None) -> Job:
    """The scheduler entry of one collector cadence: ``runner.run_collector``
    with the shared Fetcher, at the wall clock of the run (03 §1.2). Its
    ``RunReport`` is returned: the scheduler drops it, ``make collect``
    (:func:`collect_now`) reads the run's row by its id."""

    async def job() -> runner.RunReport:
        return await run_collector(
            cls, fetcher=shared_fetcher(), now=datetime.now(settings.tz), variant=variant
        )

    job.__name__ = f"collector_{cls.key}{'_' + variant if variant else ''}"
    return job


async def enrich_job() -> dict[str, Any]:
    """The ``enrich`` slot (T-24, 04 §0/§3): ``services/enrich.enrich_job``
    with the shared Fetcher (one breaker, one robots cache with the
    collectors), at the wall clock of the run."""
    return await enrich.enrich_job(
        fetcher=shared_fetcher(), now=datetime.now(settings.tz)
    )


# --- the event-driven path (04 §0) -------------------------------------------------


def plain_dsn(url: str) -> str:
    """SQLAlchemy's ``postgresql+psycopg://…`` as psycopg's own connection
    string: the lock and the listener hold a connection of their own."""
    return re.sub(r"^postgresql\+\w+://", "postgresql://", url)


# How long the listener waits before it reconnects after losing its connection.
WAKE_RETRY: Final = timedelta(seconds=10)
# How long one wait for notifications lasts before ``stop`` is looked at again.
WAKE_POLL_SECONDS: Final = 1.0
# A stage that announces on a channel it does not wake on → the woken slot it
# follows there (04 §0: classify → resolve_job → score). Its payload wakes
# the slots after that one; any other unknown origin wakes them all.
ANNOUNCES_AFTER: Final[Mapping[str, str]] = {"resolve": "classify"}


@dataclass(slots=True)
class _Wakes:
    # Slot ids woken since their job last started: the job runs again.
    pending: set[str] = field(default_factory=set)
    # Slot ids whose job is running now: a wake is kept, not moved.
    running: set[str] = field(default_factory=set)


_wakes = _Wakes()


def wakeable(slot_id: str, job: Job) -> Job:
    """``job`` as a woken slot runs it: a wake that came while it ran (the
    scheduler's own run is refused by ``max_instances=1``) makes it run once
    more as soon as it ends, so a burst of notifications is never lost and
    never runs the job twice at once."""

    async def run(*args: Any) -> Any:
        _wakes.running.add(slot_id)
        try:
            while True:
                _wakes.pending.discard(slot_id)
                result = await job(*args)
                if slot_id not in _wakes.pending:
                    return result
        finally:
            _wakes.running.discard(slot_id)

    run.__name__ = f"woken_{slot_id}"
    return run


def waking(slots: tuple[JobSlot, ...] | None = None) -> dict[str, tuple[str, ...]]:
    """``NOTIFY`` channel → the built slots that wake on it."""
    found: dict[str, list[str]] = {}
    for slot in slots if slots is not None else job_table():
        if slot.job is not None and slot.wakes_on:
            found.setdefault(slot.wakes_on, []).append(slot.id)
    return {channel: tuple(ids) for channel, ids in found.items()}


def origin_of(payload: str) -> str | None:
    """The slot a payload ``<slot id>:<…>`` comes from; None for the reader's
    bare ``'<interaction id>'``."""
    head, sep, _ = payload.partition(":")
    return head if sep and head else None


def wake(
    scheduler: AsyncIOScheduler,
    slot_ids: tuple[str, ...],
    *,
    payload: str = "",
    now: datetime | None = None,
) -> list[str]:
    """Run each of ``slot_ids`` now — when ``payload`` names the slot it
    comes from, only the slots listed after it (downstream); the ids woken."""
    now = now or datetime.now(settings.tz)
    origin = origin_of(payload)
    if origin is not None:
        origin = ANNOUNCES_AFTER.get(origin, origin)
    if origin in slot_ids:
        slot_ids = slot_ids[slot_ids.index(origin) + 1 :]
    woken: list[str] = []
    for slot_id in slot_ids:
        if slot_id == origin:
            continue
        _wakes.pending.add(slot_id)
        # A running job goes round once more (``wakeable``); moving it would
        # only have APScheduler skip a second instance with a warning.
        if slot_id in _wakes.running or _run_now(scheduler, slot_id, now):
            woken.append(slot_id)
    return woken


async def listen_for_wakes(
    scheduler: AsyncIOScheduler,
    stop: asyncio.Event,
    *,
    slots: tuple[JobSlot, ...] | None = None,
    database_url: str | None = None,
    connected: Callable[[], None] | None = None,
) -> None:
    """``LISTEN`` on every channel a built slot wakes on, until ``stop``: a
    notification wakes its slots (``wake``). On each (re)connect every such
    slot is woken once — what was said while nobody listened is not heard
    again. A lost connection is a log line and a reconnect after
    ``WAKE_RETRY``; the cron sweep covers the gap. ``connected`` is called
    once the LISTENs hold (for tests)."""
    channels = waking(slots)
    if not channels:
        return
    import psycopg
    from psycopg import sql

    dsn = plain_dsn(database_url or settings.database_url)
    while not stop.is_set():
        try:
            conn = await psycopg.AsyncConnection.connect(
                dsn, autocommit=True, connect_timeout=10
            )
            try:
                for channel in channels:
                    await conn.execute(
                        sql.SQL("LISTEN {}").format(sql.Identifier(channel))
                    )
                for ids in channels.values():
                    wake(scheduler, ids)
                if connected is not None:
                    connected()
                while not stop.is_set():
                    async for note in conn.notifies(timeout=WAKE_POLL_SECONDS):
                        ids = channels.get(note.channel, ())
                        woken = wake(scheduler, ids, payload=note.payload)
                        log.debug(
                            "woken by a notification",
                            extra={"channel": note.channel, "jobs": woken},
                        )
            finally:
                await conn.close()
        except Exception as exc:
            log.warning(
                "wake listener lost its connection; the cron sweeps cover the gap",
                extra={"error": type(exc).__name__},
            )
            if await _wait(stop, WAKE_RETRY):
                return


# --- self-monitoring -----------------------------------------------------------------


async def record_job_event(
    job_id: str, *, ok: bool, error: str | None, every: int | None = None
) -> None:
    """Upsert the ``job:<id>`` heartbeat for one finished scheduler run:
    ``{ok, error, failures}``, ``failures`` being how many runs in a row have
    raised (06 §4.2 job_failing; a success resets it). Its own session, and it
    never raises: a heartbeat that cannot be written is a log line, not a
    second failure on top of the job's own. The error is the exception's
    class: a message may carry what a row said. ``every`` (seconds) rides on
    a skipped run of a short-interval job (``on_job_skipped``): health judges
    such a streak by the time it spans (``health.job_failing_streak``)."""
    component = health.JOB_PREFIX + job_id
    try:
        async with session_scope() as session:
            failures = 0
            if not ok:
                before = await session.scalar(
                    sa.select(Heartbeat.detail).where(Heartbeat.component == component)
                )
                count = before.get("failures") if isinstance(before, dict) else None
                if isinstance(count, bool) or not isinstance(count, int):
                    count = 0
                failures = count + 1
            detail: dict[str, Any] = {"ok": ok, "error": error, "failures": failures}
            if every is not None and not ok:
                detail["every"] = every
            await health.beat(session, component, detail=detail)
    except Exception as exc:
        log.error(
            "job outcome not recorded",
            extra={"job": job_id, "error": type(exc).__name__},
        )


def job_period(
    job_id: str, *, now: datetime | None = None, slots: tuple[JobSlot, ...] | None = None
) -> int | None:
    """Seconds between the job's next two fire times (its slot's triggers),
    or None for a job the table does not schedule: what a raise's streak is
    judged against (``health.job_failing_streak`` — a weekly job is said on
    its first raise, not its third Sunday)."""
    now = now or datetime.now(settings.tz)
    for slot in slots if slots is not None else job_table():
        if slot.id != job_id or slot.job is None:
            continue
        try:
            trigger = build_trigger(slot.triggers, settings.tz)
        except crontab.CrontabError:
            return None
        first = trigger.get_next_fire_time(None, now)
        if first is None:
            return None
        second = trigger.get_next_fire_time(first, first + timedelta(seconds=1))
        if second is None:
            return None
        return int((second - first).total_seconds())
    return None


def on_job_event(
    event: JobExecutionEvent, *, loop: asyncio.AbstractEventLoop
) -> asyncio.Future[None] | Any:
    """APScheduler listener (EVENT_JOB_EXECUTED | EVENT_JOB_ERROR). Listeners
    are plain callbacks: the upsert is handed to the loop; the future is for
    tests. A raise carries the job's period (``job_period``)."""
    exc = getattr(event, "exception", None)
    error = None if exc is None else type(exc).__name__
    every = job_period(event.job_id) if exc is not None else None
    return asyncio.run_coroutine_threadsafe(
        record_job_event(event.job_id, ok=exc is None, error=error, every=every), loop
    )


# A skipped run counts for an in-process job on a short interval: a hung
# review_cards (a row lock it waits on for ever) stops every card while
# max_instances=1 refuses the later runs, and nothing else would say so
# (seam review wave 4). A collector cadence may outlast its interval
# legitimately (a long run) — its skip is no failure.
SKIP_JUDGED_MAX: Final = timedelta(minutes=15)


def skip_interval(job_id: str, slots: tuple[JobSlot, ...] | None = None) -> int | None:
    """The interval in seconds of an in-process ``every <n>m|s`` job whose
    skipped runs count (``SKIP_JUDGED_MAX`` at most, no collector), else
    None. A cron that fires every ``n`` minutes inside its hours —
    ``*/<n> <hours> * * *``, the ``enrich`` slot's ``*/10 7-21 * * *`` (04 §0:
    «every 10 min 07:00–22:00», the wave-5 integration) — is such a cadence
    too: its skips are a run that never ended."""
    for slot in slots if slots is not None else job_table():
        if slot.id != job_id:
            continue
        if slot.job is None or slot.source_key is not None or len(slot.triggers) != 1:
            return None
        spec = slot.triggers[0]
        if not spec.startswith("every "):
            return _cron_step(spec)
        amount, unit = spec[len("every ") : -1], spec[-1]
        if not amount.isdigit() or unit not in {"m", "s"}:
            return None
        seconds = int(amount) * (60 if unit == "m" else 1)
        return seconds if seconds <= SKIP_JUDGED_MAX.total_seconds() else None
    return None


def _cron_step(spec: str) -> int | None:
    """``*/<n> <hours> * * *`` → ``n`` minutes in seconds, when that is a
    short cadence (``SKIP_JUDGED_MAX``); any other cron → None."""
    fields = spec.split()
    if len(fields) != 5 or fields[2:] != ["*", "*", "*"]:
        return None
    minute = fields[0]
    if not minute.startswith("*/") or not minute[2:].isdigit():
        return None
    seconds = int(minute[2:]) * 60
    return seconds if 0 < seconds <= SKIP_JUDGED_MAX.total_seconds() else None


def on_job_skipped(
    event: JobSubmissionEvent, *, loop: asyncio.AbstractEventLoop
) -> asyncio.Future[None] | Any | None:
    """APScheduler listener (EVENT_JOB_MAX_INSTANCES): a run skipped because
    the previous one of the same job has not ended (``health.STILL_RUNNING``).
    The health sweep's skip is a failed run: a hung sweep raises nothing and
    says nothing, and the bot's watchdog reads its streak
    (``health.sweep_failing``). An in-process short-interval job's skip
    (``skip_interval``) is counted with its interval, and health judges the
    streak by the time it spans (``health.job_failing_streak``: three skips
    and at least 15 minutes). A collector cadence may outlast its interval
    legitimately — its skip is no failure."""
    if event.job_id == health.HEALTH_JOB:
        every = None
    else:
        every = skip_interval(event.job_id)
        if every is None:
            return None
    return asyncio.run_coroutine_threadsafe(
        record_job_event(event.job_id, ok=False, error=health.STILL_RUNNING, every=every),
        loop,
    )


async def prune_job_heartbeats(registered: list[str]) -> int:
    """Drop ``job:*`` rows of jobs this worker no longer runs, so /holat never
    names a retired job."""
    async with session_scope() as session:
        result = await session.execute(
            sa.text(
                "DELETE FROM heartbeats WHERE component LIKE 'job:%' "
                "AND component <> ALL(:registered)"
            ),
            {"registered": registered},
        )
        return int(getattr(result, "rowcount", 0) or 0)


@dataclass(slots=True)
class _Deadman:
    last: float | None = None
    # The last ping's answer, carried in the next «worker» beat (``seen``) so
    # the digest can say the outside watcher is not taking pings — a wrong
    # URL is otherwise silent until the day it should have alarmed.
    seen: dict[str, Any] | None = None


_deadman = _Deadman()


async def deadman_ping(*, transport: httpx.AsyncBaseTransport | None = None) -> bool:
    """GET DEADMAN_PING_URL at most every DEADMAN_PING_MINUTES. Never raises."""
    url = settings.deadman_ping_url.strip()
    if not url:
        return False
    now = monotonic()
    every = settings.deadman_ping_minutes * 60
    if _deadman.last is not None and now - _deadman.last < every:
        return False
    _deadman.last = now
    status = await http_layer.ping(url, transport=transport)
    ok = status is not None and 200 <= status < 300
    _deadman.seen = {
        "at": datetime.now(settings.tz).isoformat(),
        "ok": ok,
        "status": status,
    }
    return ok


async def heartbeat_job(
    scheduler: AsyncIOScheduler | None = None,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> None:
    """The worker's own liveness row, once a minute; then the dead-man ping —
    only after the beat is durable, so a dead database stops the ping too and
    the outside watcher notices."""
    jobs = len(scheduler.get_jobs()) if scheduler is not None else 0
    detail: dict[str, Any] = {"jobs": jobs}
    if _deadman.seen is not None:
        detail["deadman"] = dict(_deadman.seen)
    async with session_scope() as session:
        await health.beat(session, "worker", detail=detail)
    await deadman_ping(transport=transport)


# When the database is down the alert ledger is down with it; this memo keeps
# «Baza javob bermayapti» from being repeated every five minutes.
_offline_alerted_at: dict[str, datetime] = {}
# What was last logged per key, so a problem is one log line per repeat window.
_logged: dict[str, datetime] = {}


def _log_problems(found: list[health.Problem], now: datetime) -> None:
    repeat = timedelta(hours=settings.alert_repeat_hours)
    for problem in found:
        last = _logged.get(problem.key)
        if last is None or now - last > repeat:
            _logged[problem.key] = now
            log.warning(
                "health problem",
                extra={"problem": problem.key, "severity": problem.severity},
            )


async def _adopt_offline() -> None:
    """What this process said with the database gone, into the ledger now that
    it answers — so «Baza qayta javob beryapti» is said once it is back."""
    try:
        await health.adopt_offline(_offline_alerted_at)
    except Exception as exc:
        log.warning(
            "offline alerts not recorded; tried again next sweep",
            extra={"error": type(exc).__name__},
        )


async def health_job(
    *, now: datetime | None = None, notify: health.OwnerNotify | None = None
) -> health.TellReport | None:
    """Judge the system and tell the owner what needs a hand (every 5 min).

    One status, the problems it shows, then the ledger decides (``health.tell``):
    a problem is said once per ALERT_REPEAT_HOURS while it lasts (the spend
    alerts once per Tashkent day), and once more as «tiklandi» when it clears;
    critical ones ignore quiet hours. With the database unreachable only the
    critical problems are said, deduped in this process; the first sweep that
    reaches it again writes them into the ledger, so their recovery is said."""
    now = now or datetime.now(settings.tz)
    speak = notify or _seams.notify
    status: health.Status | None = None
    try:
        async with session_scope() as session:
            status = await health.gather(session, now=now)
            if status.db_ok:
                await _adopt_offline()
                found = health.problems(status)
                _log_problems(found, now)
                report = await health.tell(
                    session, found, speak, now=now, unjudged=health.unjudged(status)
                )
                # A week's auto_push flips the precision job could not say in
                # QUIET_HOURS: the first sweep after them does (06 §4.3).
                await _tell_flips(now, speak)
                return report
    except Exception:
        # Leaving the scope commits; with the database gone that can fail
        # too. A failure with the database *up* is a real one and stays loud.
        if status is None or status.db_ok:
            raise
        log.warning("health sweep: the database is unreachable")
    assert status is not None  # gather answered; only the commit failed
    found = health.problems(status)
    _log_problems(found, now)
    await health.tell_offline(found, speak, now=now, memo=_offline_alerted_at)
    return None


# --- the digest (06 §1.8) --------------------------------------------------------------


# A digest Telegram did not take (or the owner seam not wired yet) is tried
# again this long after each attempt, the last step repeating, while it is
# still due (``digest_due``): a blip at 09:00 must not cost the day's digest.
DIGEST_RETRY: Final = (
    timedelta(minutes=5),
    timedelta(minutes=15),
    timedelta(minutes=30),
    timedelta(hours=1),
)


@dataclass(slots=True)
class _DigestRetry:
    day: str | None = None
    tries: int = 0


_digest_retry = _DigestRetry()


def _retry_digest(scheduler: AsyncIOScheduler | None, now: datetime) -> datetime | None:
    """Move the digest job's next run to the next backoff step (the cron's
    own job: ``max_instances=1`` holds), or None when it is due no longer
    then or there is no scheduler to ask."""
    day = digest.day_ref(now)
    if _digest_retry.day != day:
        _digest_retry.day, _digest_retry.tries = day, 0
    wait = DIGEST_RETRY[min(_digest_retry.tries, len(DIGEST_RETRY) - 1)]
    _digest_retry.tries += 1
    at = now + wait
    if not digest_due(at) or not _run_now(scheduler, "digest", at):
        log.warning("digest not delivered; due again at the next start-up")
        return None
    log.warning("digest not delivered; tried again", extra={"at": at.isoformat()})
    return at


async def digest_job(
    scheduler: AsyncIOScheduler | None = None,
    *,
    now: datetime | None = None,
    notify: health.OwnerNotify | None = None,
) -> digest.SendOutcome:
    """The owner's morning digest at DIGEST_TIME, once per Tashkent day
    (``reminder_log(kind='digest')``), through the owner seam. One that was
    not delivered — or whose run raised — is tried again (``DIGEST_RETRY``)
    while it is still due."""
    now = now or datetime.now(settings.tz)
    speak = notify or _seams.notify
    if speak is _not_wired:
        # No owner bot in this process (no token or no owner): nothing can
        # be delivered before a start-up wires one, so the digest is neither
        # read nor tried again all day (seam review wave 4) — the next
        # start-up's catch-up sends it while it is due.
        log.warning("digest not sent: the owner bot is not wired")
        return "undelivered"
    outcome: digest.SendOutcome = "undelivered"
    try:
        outcome = await digest.send(speak, now=now)
    finally:
        if outcome == "undelivered":
            _retry_digest(scheduler, now)
    return outcome


def digest_due(now: datetime) -> bool:
    """Past today's DIGEST_TIME and still inside REVIEW_HOURS (DIGEST_TIME's
    own window, 06 §1.6): a digest the worker missed — down at 09:00, or the
    owner's Telegram unreachable then — is still worth sending."""
    local = now.astimezone(settings.tz)
    start, end = settings.review_hours_parsed
    return settings.digest_time_parsed <= local.time() < end and local.time() >= start


async def _catch_up_digest(now: datetime, scheduler: AsyncIOScheduler | None) -> None:
    """Today's digest when it is due and not sent yet (``digest_due``)."""
    if not digest_due(now):
        return
    try:
        async with session_scope() as session:
            sent = await digest.sent_today(session, now)
        if not sent and _run_now(scheduler, "digest", now):
            log.info("catch-up: today's digest was not sent; sending it")
    except Exception as exc:
        log.error("catch-up of the digest failed", extra={"error": type(exc).__name__})


# --- backups -------------------------------------------------------------------------


def _caption(path: Path, size: int, index: int, total: int) -> str:
    stamp = backup.backup_stamp(path)
    when = health.clock_label(stamp) if stamp is not None else "?"
    return health.escape(f"🗄 Zaxira {when} · {health.size_label(size)} · {index}/{total}")


async def _send_backup(path: Path, size: int) -> tuple[bool, str | None]:
    """The nightly file to the owner's Telegram as documents (≤ 45 MB each,
    ciphertext). (delivered, error code)."""
    send = _seams.send_document
    if send is None:
        return False, "not_wired"
    parts: list[Path] = []
    try:
        parts = await asyncio.to_thread(backup.split_for_telegram, path)
        for index, part in enumerate(parts, 1):
            if not await send(part, _caption(path, size, index, len(parts))):
                return False, "not_delivered"
        return True, None
    except Exception as exc:
        log.warning("backup not sent to Telegram", extra={"error": type(exc).__name__})
        return False, type(exc).__name__
    finally:
        backup.remove_parts(parts)


async def backup_job(*, now: datetime | None = None) -> backup.BackupResult:
    """Nightly encrypted pg_dump (06 §4.4), then the copy to Telegram.

    No recipient → nothing is written and nothing beats: the health sweep
    says ``backup_unconfigured``. Otherwise the ``backup`` heartbeat says how
    tonight went — ``ok=false`` is the critical ``backup_failed`` — and a good
    file's row counts are kept for the weekly drill."""
    now = now or datetime.now(settings.tz)
    result = await backup.create_backup(
        now=now, count_tables=restore_drill.COUNTED_TABLES
    )
    if result.error == "no_recipient":
        log.warning("backup skipped: BACKUP_AGE_RECIPIENT is empty")
        return result
    try:
        folder = backup.backup_dir()
        # Pieces left by an upload the container died in the middle of.
        backup.remove_parts(sorted(folder.glob(f"*{backup.BACKUP_SUFFIX}.part[0-9]*")))
    except OSError:
        pass
    detail: dict[str, Any] = {
        "ok": result.ok,
        "path": str(result.path) if result.path is not None else None,
        "size": result.size,
        "sent": False,
        "error": result.error,
        "pruned": result.pruned,
    }
    if result.ok and result.path is not None:
        try:
            # Counted in the dump's own snapshot (backup.create_backup), so
            # the drill compares the file with exactly what it holds.
            async with session_scope() as session:
                await health.beat(
                    session,
                    health.BACKUP_COUNTS_COMPONENT,
                    detail={"path": str(result.path), "counts": result.counts},
                    now=now,
                )
        except Exception as exc:
            log.error(
                "backup row counts not recorded", extra={"error": type(exc).__name__}
            )
        if settings.backup_to_telegram:
            sent, error = await _send_backup(result.path, result.size)
            detail["sent"] = sent
            if not sent:
                detail["send_error"] = error
    try:
        async with session_scope() as session:
            await health.beat(session, health.BACKUP_COMPONENT, detail=detail, now=now)
    except Exception as exc:
        log.error("backup heartbeat not written", extra={"error": type(exc).__name__})
    return result


async def source_precision_job(*, now: datetime | None = None) -> dict[str, Any]:
    """Weekly, Sunday 04:00 (05 §B.2): every source's 30-day precision, its
    ``auto_push`` flipped both ways (never on while the owner forbids it)
    and a source below 20 % over 30 pushes paused for a week (06 §4.2,
    ``source_low_precision``: the health sweep tells it). The week's flips are
    told to the owner at once outside QUIET_HOURS, else by the first health
    sweep after them (``erp_feeds.tell_flips``); the digest names both."""
    now = now or datetime.now(settings.tz)
    run = await erp_feeds.source_precision_job(session_scope, now)
    await _tell_flips(now, _seams.notify)
    return run.as_dict()


async def _tell_flips(now: datetime, notify: health.OwnerNotify) -> None:
    """The precision job's flips to the owner (``erp_feeds.tell_flips``):
    never a failure of the job that asks."""
    try:
        await erp_feeds.tell_flips(session_scope, notify, now=now)
    except Exception as exc:
        log.error("auto_push flips not told", extra={"error": type(exc).__name__})


async def restore_drill_job(
    *, now: datetime | None = None
) -> restore_drill.DrillResult | None:
    """Weekly: restore the newest backup into a scratch database (06 §4.4).
    Its beat carries ``proved_at`` — the last run that restored and matched
    — across the skips, so health can say backups went unproved
    (``health.drill_stale``) whatever the last run's word."""
    if not settings.restore_drill_enabled:
        return None
    now = now or datetime.now(settings.tz)
    newest = await backup.newest_backup()
    expected: dict[str, int] | None = None
    async with session_scope() as session:
        rows = await health.beats(session)
        counted = rows.get(health.BACKUP_COUNTS_COMPONENT)
        detail = dict(counted.detail or {}) if counted is not None else {}
        if newest is not None and detail.get("path") == str(newest):
            counts = detail.get("counts")
            expected = dict(counts) if isinstance(counts, dict) else None
        drilled = rows.get(health.RESTORE_DRILL_COMPONENT)
        proved = health.drill_proved_at(
            health.component_of(health.RESTORE_DRILL_COMPONENT, drilled, now=now)
            if drilled is not None
            else None
        )
    result = await restore_drill.run(expected=expected)
    if result.skipped in ("no_backup", "busy"):
        # Nothing to prove yet / another process is proving it and beats.
        return result
    beat = result.detail()
    if result.ok and result.skipped is None:
        proved = now
    beat["proved_at"] = proved.isoformat() if proved is not None else None
    async with session_scope() as session:
        await health.beat(session, health.RESTORE_DRILL_COMPONENT, detail=beat, now=now)
    log.info(
        "restore drill finished",
        extra={"ok": result.ok, "skipped": result.skipped, "seconds": result.seconds},
    )
    return result


def last_scheduled(at: time, now: datetime) -> datetime:
    """The most recent moment ``at`` has already passed (today, else yesterday)."""
    local = now.astimezone(settings.tz)
    todays = datetime.combine(local.date(), at, tzinfo=settings.tz)
    return todays if todays <= local else todays - timedelta(days=1)


def backup_is_missing(now: datetime, directory: Path | None = None) -> bool:
    """No backup written since the last scheduled BACKUP_TIME. An absolute
    «older than 25 hours» misses the common case: the VPS is down at 03:45
    and back at 04:10, when yesterday's file is 24.5 hours old — the run
    would be skipped and the gap would stretch to 48 hours (MIYA)."""
    due = last_scheduled(settings.backup_time_parsed, now)
    newest = max(
        (
            stamp
            for path in backup.current_backups(directory)
            if (stamp := backup.backup_stamp(path)) is not None
        ),
        default=None,
    )
    return newest is None or newest < due


def _run_now(scheduler: AsyncIOScheduler | None, job_id: str, now: datetime) -> bool:
    """Move a registered job's next run to ``now``: it runs as the scheduler's
    own job, so ``max_instances=1`` keeps it from running beside its cron
    (a catch-up started at 03:44:59 and the 03:45 run). False when there is
    no such job to move."""
    job = scheduler.get_job(job_id) if scheduler is not None else None
    if job is None:
        return False
    job.modify(next_run_time=now)
    return True


async def catch_up(
    *, now: datetime | None = None, scheduler: AsyncIOScheduler | None = None
) -> None:
    """Run what the scheduler missed while the worker was down. The jobstore
    is in memory, so a deploy spanning BACKUP_TIME loses that night's backup,
    and one spanning 03:00 that night's outcomes walks (the next delta does
    not make them). Through ``scheduler`` the job is moved to now rather than
    called here. Every branch is guarded: a startup path that can raise is a
    crash loop under ``restart: unless-stopped``. Today's digest too, when
    DIGEST_TIME went by unsent (``digest_due``)."""
    now = now or datetime.now(settings.tz)
    await _catch_up_outcomes(now, scheduler)
    await _catch_up_digest(now, scheduler)
    await _catch_up_drill(now, scheduler)
    if not settings.backup_age_recipient:
        return
    try:
        missing = backup_is_missing(now)
    except OSError:
        log.error("catch-up could not read the backup directory")
        return
    if missing:
        log.info("catch-up: no backup since the last scheduled time; running one")
        try:
            if not _run_now(scheduler, "backup", now):
                await backup_job(now=now)
        except Exception as exc:
            log.error("catch-up backup failed", extra={"error": type(exc).__name__})


async def _catch_up_drill(now: datetime, scheduler: AsyncIOScheduler | None) -> None:
    """The weekly restore drill when backups have gone unproved longer than
    ``health.DRILL_STALE`` (a restart across its Sunday 05:00 is past the
    misfire grace): handed to the scheduler, never run here — it restores a
    whole database."""
    if scheduler is None or not settings.restore_drill_enabled:
        return
    if not settings.backup_age_recipient:
        return
    try:
        async with session_scope() as session:
            status = await health.gather(session, now=now)
        if health.drill_stale(status) is not None and _run_now(
            scheduler, "restore_drill", now
        ):
            log.info("catch-up: backups unproved for over a week; running the drill")
    except Exception as exc:
        log.error(
            "catch-up of the restore drill failed", extra={"error": type(exc).__name__}
        )


async def _catch_up_outcomes(now: datetime, scheduler: AsyncIOScheduler | None) -> None:
    """The nightly cursor + recent walks (05 §B.2) when the last ones are
    older than ``erp_feeds.NIGHTLY_MAX_AGE`` — the run then also makes any
    Sunday or monthly walk that is due. Only with the feeds configured and a
    scheduler to hand the job to."""
    if scheduler is None or not erp_feeds.feeds_configured():
        return
    try:
        async with session_scope() as session:
            cfg = await erp_feeds.outcomes_config(session)
        if not cfg.nightly_done(now) and _run_now(scheduler, OUTCOMES_JOB, now):
            log.info("catch-up: the nightly outcomes walks are due; running them")
    except Exception as exc:
        log.error(
            "catch-up of the outcomes walks failed",
            extra={"error": type(exc).__name__},
        )


async def reclaim_runs(
    slots: tuple[JobSlot, ...] | None = None, *, now: datetime | None = None
) -> int:
    """Close the ``running`` collector runs of the cadences this scheduler
    runs, as ``failed`` / ``abandoned``. Called once the scheduler lock is
    taken: no other scheduler is alive, so such a row is a dead worker's (an
    OOM kill, ``kill -9``) — and it held the source's one ``running`` slot
    (``ux_collector_runs_one_running``) until its deadline plus the stale
    margin, 2 h 30 min in which every ERP cadence was skipped
    ``already_running`` and suppression went stale. Only (source, variant)
    pairs of built slots: a run another process makes (the reader's
    ``telegram_monitor.backfill``) is not touched; nor is a source a one-off
    ``make collect`` holds now (its :data:`COLLECT_LOCK`): that row is a
    live process's. Returns how many."""
    now = now or datetime.now(settings.tz)
    pairs = sorted(
        {
            (slot.source_key, slot.variant or "")
            for slot in (slots if slots is not None else job_table())
            if slot.job is not None and slot.source_key is not None
        }
    )
    if not pairs:
        return 0
    variant = sa.func.coalesce(CollectorRun.meta["variant"].astext, "")
    async with session_scope() as session:
        live = await held_elsewhere(session, (key for key, _ in pairs))
        pairs = [pair for pair in pairs if pair[0] not in live]
        if live:
            log.info(
                "a make collect run is going; its source is left alone",
                extra={"sources": sorted(live)},
            )
        if not pairs:
            return 0
        result = await session.execute(
            sa.update(CollectorRun)
            .where(
                CollectorRun.status == "running",
                sa.tuple_(CollectorRun.source_key, variant).in_(pairs),
            )
            .values(status="failed", error=runner.ABANDONED, finished_at=now)
            .returning(CollectorRun.id)
        )
        closed = len(result.all())
    if closed:
        log.warning("a dead worker's collector runs were closed", extra={"runs": closed})
    return closed


async def source_crons() -> dict[str, str | None]:
    """``sources.key`` → ``cron``: the owner's cadence, read at start."""
    async with session_scope() as session:
        rows = await session.execute(sa.select(Source.key, Source.cron))
        return {str(key): cron for key, cron in rows.all()}


# --- one scheduler at a time -------------------------------------------------------

# A second worker process (a scaled service, an old container still up beside
# a new one) would fire every job twice: two backups into one file, two
# drills dropping each other's database, two feed walks. The scheduler runs
# only in the process holding this session-level advisory lock; the others
# stand by — alive, logging, beating nothing (the leader beats «worker») —
# and take over when its connection goes.
LEADER_LOCK: Final = "cs:worker"
LEADER_RETRY: Final = timedelta(seconds=60)
LEADER_CHECK: Final = timedelta(seconds=60)


class SessionLock:
    """A session-level advisory lock, ``pg_try_advisory_lock(hashtext(name))``,
    on a connection of its own, held until released (a session lock goes
    with its connection: a killed process frees it at once)."""

    def __init__(self, name: str, database_url: str | None = None) -> None:
        self.name = name
        self._dsn = plain_dsn(database_url or settings.database_url)
        self._conn: Any = None

    async def acquire(self) -> bool:
        """True when this process holds the lock now; False when another
        does. Raises when the database cannot be asked."""
        if await self.held():
            return True
        import psycopg

        conn = await psycopg.AsyncConnection.connect(
            self._dsn, autocommit=True, connect_timeout=10
        )
        try:
            asked = await conn.execute(
                "SELECT pg_try_advisory_lock(hashtext(%s))", (self.name,)
            )
            got = await asked.fetchone()
        except BaseException:
            await conn.close()
            raise
        if got is not None and got[0] is True:
            self._conn = conn
            return True
        await conn.close()
        return False

    async def held(self) -> bool:
        """The lock's connection still answers (a database restart drops it,
        and the lock with it)."""
        conn = self._conn
        if conn is None or conn.closed:
            self._conn = None
            return False
        try:
            await conn.execute("SELECT 1")
        except Exception:
            await self.release()
            return False
        return True

    async def release(self) -> None:
        conn, self._conn = self._conn, None
        if conn is not None:
            with contextlib.suppress(Exception):
                await conn.close()


class Leadership(SessionLock):
    """The ``LEADER_LOCK`` advisory lock on a connection of its own, held for
    the process's life (a session lock goes with its connection: a killed
    worker frees it at once)."""

    def __init__(self, database_url: str | None = None) -> None:
        super().__init__(LEADER_LOCK, database_url)


# ``make collect`` (:func:`collect_now`) holds this lock, per source, for its
# run's life, in a one-off process the leader cannot see: the leader's
# reclaim of a dead worker's runs (:func:`reclaim_runs`) leaves a source
# alone while its lock is held — a live one-off's ``running`` row is not a
# dead worker's (the make-collect review, finding 1: closed as abandoned, it
# freed the source for a second, concurrent run of the same site).
COLLECT_LOCK: Final = "cs:collect:{key}"


def collect_lock(source_key: str) -> str:
    return COLLECT_LOCK.format(key=source_key)


async def held_elsewhere(session: AsyncSession, keys: Iterable[str]) -> set[str]:
    """The sources whose :data:`COLLECT_LOCK` another session holds now (a
    one-off ``make collect`` run). Asked with ``pg_try_advisory_xact_lock``:
    obtained means free, and the transaction's end lets it go."""
    held: set[str] = set()
    for key in sorted(set(keys)):
        free = await session.scalar(
            sa.select(
                sa.func.pg_try_advisory_xact_lock(sa.func.hashtext(collect_lock(key)))
            )
        )
        if not free:
            held.add(key)
    return held


async def _wait(stop: asyncio.Event, delay: timedelta) -> bool:
    """Sleep ``delay`` unless ``stop`` is set first; True when stopped."""
    try:
        await asyncio.wait_for(stop.wait(), timeout=delay.total_seconds())
    except TimeoutError:
        return False
    return True


async def wait_for_leadership(
    leader: Leadership, stop: asyncio.Event, *, blind_runs: bool = True
) -> bool:
    """Return True once this process may schedule, False if stopped first.
    At process start (``blind_runs``) a database that cannot be asked is no
    other leader (the lock lives in it): the worker then runs, so health_job
    can say «Baza javob bermayapti», and :func:`keep_leadership` takes the
    lock later. A worker that paused because another one took the lock
    (``blind_runs=False``) asks again instead: one failed connect while it
    stands by is no proof the other is gone — resumed beside the live leader,
    both would schedule, and the resume fires every job that came due within
    the hour's misfire grace (seam review wave 4)."""
    told = False
    while not stop.is_set():
        try:
            if await leader.acquire():
                if told:
                    log.info("scheduler lock taken: this worker now schedules")
                return True
        except Exception as exc:
            if not blind_runs:
                log.warning(
                    "scheduler lock not asked; staying paused",
                    extra={"error": type(exc).__name__},
                )
                if await _wait(stop, LEADER_RETRY):
                    return False
                continue
            log.warning(
                "scheduler lock not asked; running without it for now",
                extra={"error": type(exc).__name__},
            )
            return True
        if not told:
            log.warning("another worker holds the scheduler lock; standing by")
            told = True
        if await _wait(stop, LEADER_RETRY):
            return False
    return False


async def keep_leadership(
    leader: Leadership, scheduler: AsyncIOScheduler, stop: asyncio.Event
) -> None:
    """Until ``stop``: every ``LEADER_CHECK`` make sure the lock is still
    this process's. Lost to another process (this one's connection went and
    the other took it), the scheduler pauses until it is ours again — and
    only an answered ``acquire`` gives it back (``blind_runs=False``). Taken
    back, the leader does what a new leader does (:func:`take_over`): the
    other worker may have died with its runs ``running`` and its Sunday jobs
    unmade."""
    while not await _wait(stop, LEADER_CHECK):
        try:
            if await leader.acquire():
                continue
        except Exception as exc:
            log.warning("scheduler lock not asked", extra={"error": type(exc).__name__})
            continue
        log.error("scheduler lock held by another worker: pausing this one")
        scheduler.pause()
        if not await wait_for_leadership(leader, stop, blind_runs=False):
            return
        await reclaim_dead_runs()
        scheduler.resume()
        log.info("scheduler resumed")
        await take_over(scheduler)


async def reclaim_dead_runs() -> None:
    """:func:`reclaim_runs`, guarded: a startup or a resume never raises."""
    try:
        await reclaim_runs()
    except Exception as exc:
        log.warning("dead runs not reclaimed", extra={"error": type(exc).__name__})


async def take_over(scheduler: AsyncIOScheduler) -> None:
    """What a leader does once it schedules, after the dead leader's runs are
    closed (:func:`reclaim_dead_runs`, before the scheduler runs or resumes):
    the missed jobs handed to the scheduler (:func:`catch_up`). The first
    start and a resume after a pause alike (seam review wave 4: a resumed
    leader left a dead standby's ``running`` erp_sync row holding the
    source's slot ~2 h 30 and its missed backup or digest unmade)."""
    try:
        await catch_up(scheduler=scheduler)
    except Exception as exc:
        log.error("catch-up failed", extra={"error": type(exc).__name__})


# --- the process ---------------------------------------------------------------------


def wire() -> None:
    """The hooks every worker process registers — the scheduler and a one-off
    run alike (``make backup``): the Anthropic switch costs.ask reads, the
    cap notifier with health's quiet hours, and the suppression freshness
    probe health judges ``suppression_stale`` by. The owner bot's seams (the
    notifier, the backup sender, T-20) are wired through the same setters."""
    costs.set_anthropic_health(health.anthropic_down_until)
    costs.set_cap_notifier(
        _seams.notify if _seams.notify is not _not_wired else None,
        hold=health.in_quiet_hours,
    )
    # suppression_stale is judged through the feed sync's own freshness rule
    # (T-09); unregistered, the key stays unjudged (06 §4.2).
    erp_feeds.register_health_probe()


async def backup_now(*, now: datetime | None = None) -> int:
    """``make backup`` (06 §3.3, §4.6): the nightly job run once by hand — the
    same ``backup`` heartbeat, the drill's counts and the Telegram copy, so a
    good manual run clears ``backup_failed`` (the runbook's «verify: backup
    beat ok=true»). 0 when the file was written, else 1 (``make update``
    stops)."""
    bot = connect_owner_bot()
    wire()
    try:
        result = await backup_job(now=now)
    finally:
        await disconnect_owner_bot(bot)
        await engine.dispose()
    # The JSON log line is what the operator reads (create_backup logs the
    # file and its size, or the failure).
    log.info(
        "manual backup finished",
        extra={"ok": result.ok, "bytes": result.size, "error": result.error},
    )
    return 0 if result.ok else 1


async def collect_now(slot: JobSlot) -> runner.RunReport:
    """``make collect`` (06 §3.3, ``tools/collect.py``): one run of a collector
    slot's own ``job`` — the function :func:`build_scheduler` registers for
    it, ``collector_job(<Collector>, <variant>)`` — in this one-off process,
    wired as the scheduler's process is (the owner seams, :func:`wire`: a
    cost cap ``costs.ask`` meets is told as it would be) and with this
    process's shared Fetcher, closed after. It takes no leader lock (nor
    releases one), reclaims no run and catches nothing up: the worker that
    leads goes on scheduling beside it. It holds the source's
    :data:`COLLECT_LOCK` for the run's life instead, so the leader's
    :func:`reclaim_runs` (a worker restart, a resume) leaves its row alone;
    the runner's one-running claim (``ux_collector_runs_one_running``) keeps
    the scheduler's run and this one apart (``already_running``). A second
    ``make collect`` of the source finds the lock held and runs nothing: its
    report is the runner's own ``already_running`` skip, with no row."""
    job = slot.job
    if job is None or slot.source_key is None:
        raise ValueError(f"{slot.id} is not a built collector slot")
    lock = SessionLock(collect_lock(slot.source_key))
    if not await lock.acquire():
        return runner.RunReport(
            slot.source_key,
            health.collector_component(slot.source_key, slot.variant),
            "skipped",
            meta={"note": "already_running"},
        )
    try:
        bot = connect_owner_bot()
        wire()
        try:
            report: runner.RunReport = await job()
        finally:
            fetcher, _shared.fetcher = _shared.fetcher, None
            if fetcher is not None:
                await fetcher.aclose()
            await disconnect_owner_bot(bot)
    finally:
        await lock.release()
    return report


async def run() -> None:
    setup_logging("worker")
    bot = connect_owner_bot()
    wire()
    stop = asyncio.Event()
    installed = install_stop_signals(stop)
    leader = Leadership()
    if not await wait_for_leadership(leader, stop):
        await leader.release()
        await disconnect_owner_bot(bot)
        await engine.dispose()
        remove_stop_signals(installed)
        log.info("worker stopped before it led")
        return
    await reclaim_dead_runs()
    try:
        crons = await source_crons()
    except Exception as exc:
        log.error(
            "sources.cron not read; seeded crons used",
            extra={"error": type(exc).__name__},
        )
        crons = {}
    scheduler = build_scheduler(source_crons=crons)
    scheduler.add_listener(
        functools.partial(on_job_event, loop=asyncio.get_running_loop()),
        EVENT_JOB_EXECUTED | EVENT_JOB_ERROR,
    )
    scheduler.add_listener(
        functools.partial(on_job_skipped, loop=asyncio.get_running_loop()),
        EVENT_JOB_MAX_INSTANCES,
    )
    scheduler.start()
    listener = asyncio.ensure_future(listen_for_wakes(scheduler, stop))
    registered = [job.id for job in scheduler.get_jobs()]
    log.info(
        "worker started",
        extra={"timezone": settings.timezone, "jobs": len(registered)},
    )
    try:
        await prune_job_heartbeats([health.JOB_PREFIX + job_id for job_id in registered])
    except Exception as exc:
        log.warning(
            "stale job heartbeats not pruned", extra={"error": type(exc).__name__}
        )
    # The first beat goes out before the catch-up, which can take minutes (a
    # backup): the bot's watchdog must not read that as silence.
    try:
        await heartbeat_job(scheduler)
    except Exception as exc:
        log.error("startup heartbeat failed", extra={"error": type(exc).__name__})
    await take_over(scheduler)
    try:
        await keep_leadership(leader, scheduler, stop)
    finally:
        listener.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await listener
        scheduler.shutdown(wait=False)
        if _shared.fetcher is not None:
            await _shared.fetcher.aclose()
        await leader.release()
        await disconnect_owner_bot(bot)
        await engine.dispose()
        remove_stop_signals(installed)
        log.info("worker stopped")


def main(argv: list[str] | None = None) -> int:
    """``python -m clientscrapper.worker.main`` runs the scheduler;
    ``… main backup`` runs one backup (``make backup``); ``… main collect
    <slot> [<variant>]`` runs one collector now (``make collect``,
    ``tools/collect.py``, which prints its lines: the tools are the
    package's terminal)."""
    args = sys.argv[1:] if argv is None else argv
    if args == ["backup"]:
        setup_logging("worker")
        return asyncio.run(backup_now())
    if args[:1] == ["collect"]:
        setup_logging("worker")
        try:
            # Imported here: the tool imports this module (its JOB_TABLE).
            from clientscrapper.tools import collect
        except KeyboardInterrupt:
            # Ctrl-C before the tool is loaded: nothing ran, no traceback.
            return 2
        return collect.main(args[1:])
    if args:
        raise SystemExit(f"unknown arguments: {args} (only «backup» or «collect»)")
    return run_main(run)


if __name__ == "__main__":
    raise SystemExit(main())
