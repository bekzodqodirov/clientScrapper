# 06 — Owner bot, manager handoff, Telegram account, deployment, operations, security

Scope: everything between the pipeline (02–05) and the people who run it. The shared context
(budget, threshold, env names, ERP contract, legal rules) is assumed, not restated. Table and
column names are 02's; push and feed semantics are 05's; collector schedules are 03's.
Owner-facing strings are Uzbek Latin with ʻ/ʼ; all identifiers are English.

## 1. Owner bot (`clientscrapper/bot/`)

### 1.1 Skeleton

Copied from MIYA `miya/bot/` (`main.py`, `formatting.py`, `keyboards.py`, `notices.py`,
`handlers.py` → split into `handlers/{review,sources,chats,status,admin,manager}.py`,
`replies.py` → `texts.py`). Kept verbatim: aiogram 3 long polling with
`drop_pending_updates=False`; `get_me` retry ×5 (as built, the docker re-run of 2026-11-09: 5, 10,
20, 40 s, then once a minute in the same process — an exit was a restart every ~95 s); HTML
default parse mode with the plain-text
retry in `_send`; `@dp.errors()` that answers «⚠️ Xatolik yuz berdi — birozdan keyin qaytadan
urinib koʻring.» so a tapped button never spins; the 5-minute watchdog (`heartbeats.bot`,
`worker_silent`, in-memory `db_down` memo); `set_my_commands` from `COMMAND_MENU`. Startup
refuses to run without `ASSISTANT_BOT_TOKEN` and `OWNER_TELEGRAM_ID` (never an unrestricted bot).
As built (the docker re-run): a bot that cannot start — no token, no owner, a token Telegram
refuses or one of the wrong shape — logs the `start.*` reason once and idles with no beat
(unhealthy, never a restart loop); `make reload` after fixing `.env` starts it.

Routers, in registration order:

| Router | Filter | Reaches |
|---|---|---|
| `owner_router` | `F.from_user.id == settings.owner_telegram_id` on messages and callbacks | every command and button |
| `manager_router` | `F.from_user.id in settings.manager_telegram_ids` | `/start`, `/yordam`, `/qidir`, `/tel`, buttons `mh:*` on the manager's own cards only (`lead_reviews.by_telegram_id` must match) |
| `reject_router` | everything else | answers nothing; logs `rejected_update` with the user id at most once per id per hour; `my_chat_member` → `leave_chat` when the bot is added to any group or channel |

The bot never speaks to anyone who is not the owner or an allow-listed manager, and never
posts into a group.

### 1.2 Commands

| Command | Answer | Writes |
|---|---|---|
| `/lidlar` | Sends the next ≤ `REVIEW_BURST_MAX` pending review cards now (ignores `REVIEW_HOURS`: the owner asked) and «Navbatda yana N ta». `/lidlar holat` prints counts per `lead_candidates.state` and the oldest `review` age | `lead_reviews.state=asked`, `card_message_id`, `card_hash`, `expires_at` |
| `/manbalar` | One line per `sources` row, paged by 8 — schedulable rows (`cron IS NOT NULL`: `serp_layer`, `directories`, `maps`, …) first, then the attribution-only sub-source rows of 03 §2.1 (`search_brave`, `maps_2gis`, …): `{✅/⏸/⛔} {title_uz} · oxirgi {age} · bugun {pages}/{budget} sahifa · ${cost} · aniqlik {p}% ({pushes_30d}) · {avto/qoʻlda}`; buttons per row `src:<key>:t` (on/off) and `src:<key>:i` (last 5 `collector_runs`, breaker, paused reason) | `sources.enabled`; `src:<key>:a` sets `config.auto_push_forbidden=true` (owner can only forbid auto-push, never grant it — F-11 computes it; 05 §B.2 `source_precision_job` never flips `auto_push` on while the flag is set) |
| `/chats` | MIYA `chats_keyboard` with one toggle: `{✅/❌} {👥/📢} {title} · {hit_7d} signal / {seen_7d} xabar`; `/chats qoʻsh @username` enqueues `chat_monitors(status='queued', priority=0)` (joined by `userbot/joiner.py`, still ≤ 3/day) | `chat_monitors.monitor_enabled`, `decided_by='owner'` |
| `/holat` | §4.1 layout: processes, db, disk, backup, Anthropic, ERP (last push, last full/delta pull, breaker), per-source lines, queues, pushes today/cap, cost today/month, open problems each with its remedy line | — |
| `/xarajat` | Today and month by `usage_log.provider` and `operation`; refusals = the `usage_log` rows `costs.ask` persists on a refusal (`cost_usd=0, units=0, model='refused:<code>'`, 04 §8 — the counter is never in-process: the bot is another process than the worker), counted per code; top 5 companies by spend (ids and names only — the name is `companies.display_name`, which `costs.report` joins (`TOP_COMPANIES = 5`) and which is never a person's name, 04 §1.6; the rendering is T-21's), `% of DAILY_COST_CAP_USD` / `MONTHLY_COST_CAP_USD` | — |
| `/toxtat [sabab]` | Global pause at once, no confirmation (a safety action): collectors fetch nothing, no paid call, no push, no card, no join. The userbot keeps its connection and keeps storing prefilter hits (no egress, no cost). Reply: «⏸ Toʻxtatildi. Davom ettirish: /yoq» | `runtime_flags('paused')` §6 |
| `/yoq` | Confirm card «Davom ettiraymi?» `ps:y` / `ps:n`; `/yoq crm` clears `sources.erp_sync.breaker_until` after confirm `ps:c` | `runtime_flags`, `sources` |
| `/import` | Reply `/import` to an XLSX/CSV, or send it with that caption: `client_import.plan` → «{n} ta telefon: {new} yangi, {same} bor, {bad} notoʻgʻri» → `im:<plan_id>:y|n`; plan kept in memory 10 min (restart = send again) | `suppression(kind='client', key_type='phone_tail', source='manual_import')` — clear tails (the future agent secret is unknown); a row is retired when a full pull brings the hash of the same tail (05 §B.2 step 5) |
| `/unut <STIR \| +998… \| @user \| domen \| uuid \| nom>` | `purge.plan_company` → plan card (§5.4) → `pg:<purge_log_id>:y|n` → counts | `purge_log`, deletions, `suppression(legal|dnc)` |
| `/qidir <soʻz>` | Resolves `+998…`/tail-9, `@username`, STIR, domain, or trigram name match (≤ 5) to a company card: company-tier fields, state, best score, last push + outcome label, and `🚫 Bostirilgan: {kind_uz} ({source}, {dd.mm.yyyy})` when `is_suppressed()` hits. Read-only, creates nothing | — |
| `/dnc <+998… \| tail-9 \| @user>` | Own do-not-contact without a card (02 §2.8, 04 §7): the key is normalised (`phone_tail` / `username`), the matching company (if any) is shown, and a confirm card `dn:<plan_id>:y|n` precedes the write; answer «🔒 DNC yozildi — {key}» or «Allaqachon bor ({kind}, {dd.mm.yyyy})» | `suppression(kind='dnc', key_type ∈ {phone_tail, username}, source='owner_bot', reason='owner_command')`; open `lead_candidates` of that company → `suppressed`. As built (T-19): `owner_bot` is `suppression.OWNER_SOURCE` (the `suppression.source` CHECK has no `'bot'`, which this row first said); `/dnc` writes nothing when a lasting row of any kind already holds the key (a cooldown is not lasting) and answers from `suppression.dnc_command`'s `DncResult` — the handler is T-20's |
| `/vazn <key> <points>` | Scoring weight edit (02 §2.7): `key` must exist in the active `scoring_weights` version, `points` an integer within the group cap; answer shows old → new and the new version number; `/vazn` alone lists the active version | copies the active version into `version+1`, applies the change, sets `approved_by='owner:<id>'`, `approved_at=now()` (trigger `cs_scoring_weights_frozen` keeps older versions immutable) |
| `/push tekshir <external_id>` | For a delivered `push_log` row (`unknown`, or `sent`) that the outcomes feed has not shown (02 §2.10 rule 5, §4.2 `push_unconfirmed`): shows company, attempt, `sent_at`, `http_status`, whether rule 5 already re-pushed it, and whether tonight's outcomes read saw the id; confirm `pt:<push_log_id>:y|n` | `push_log.superseded_at = now()` (status and `http_status` stay — a 2xx row can never become `failed` under `ck_push_log_sent`) and an immediate `push_one(repush_of=…)` with the identical payload as `attempt + 1`; refused when the ERP already reported the `external_id` (then the row is promoted to `sent` instead), when `attempt = 3`, or when the payload is gone (> 90 d) |
| `/stir <candidate_id> <9 digits>` | Manual answer to the registry queue of the weekly digest (04 §3 E4, captcha path): validates 9 digits, refuses a STIR already held by another company (answers that company instead of merging), re-runs E4 for the candidate | `companies.stir`, `evidence(source_key='registry_lookup', url=NULL, excerpt='owner:/stir')`, candidate `next_enrich_at=now()` |
| `/yordam` | The command list | — |

Every handler has a test in `tests/test_bot_commands.py` (F-13) driven by MIYA's fake-bot
pattern (`tests/test_jarvis_cards.py::_owner_message`, `_Callback`).

As built (T-20, T-21, T-31, T-36 and the seam review, wave 4, at `48cc857`):

- **`/lidlar`** answers the owner at any hour: it ignores `REVIEW_HOURS`, `QUIET_HOURS` and `REVIEW_DAILY_CAP` (only `REVIEW_BURST_MAX` applies; Open question 10) and sends nothing while `/toxtat` is on. It runs `reviews.ensure_pending` first (a candidate that just reached `review` is not invisible), claims each card before it is sent (`cards.claim_owner_review`, `FOR UPDATE OF lead_reviews SKIP LOCKED`, §1.6's order) and fills the burst past a card it cannot show, which leaves the queue (`cards.set_aside`, §1.3). It writes the pending rows it creates as well as the asked ones. `/lidlar holat` also lists the auto-approved candidates a push refused (`lead_candidates.push_note`, 02 §2.9; five shown, the count says the rest).
- **`/manbalar`** prints «avto» only when it is in effect (`auto_push` and `AUTO_APPROVE`); the ℹ️ view says «aniqlik yetarli, lekin hali yoqilmagan — lidlar sizning kartangizdan oʻtadi» for a source that earned it while `AUTO_APPROVE` is off, and lists no smoke run as a run. One tap on a row the weekly job paused for low precision resumes it (the source stays on) and takes its line out of the open `source_low_precision` alert; a breaker's pause is left alone.
- **`/chats`** reads «{hits} signal (7 kun) / jami {seen} xabar»: `chat_monitors.seen_count` is a lifetime count and no seven-day count is stored (Open question 11).
- **`/xarajat`** is rendered by T-20 (`cards.render_xarajat`), not T-21.
- **`/toxtat`** stops every paid call too: `costs.ask` refuses `paused` first (04 §8), and a manager card waits as `pending` until `/yoq`.
- **`/dnc`** refuses another country's number (its tail-9 may be an Uzbek one: «+998…», a bare tail-9 or `@user` only) and names a holder by its root company.
- **`/vazn`** writes the next free version above every stored one, so an owner edit made while a `fit_weights` proposal waits supersedes it (T-40 re-proposes).
- **`/stir`** writes `evidence(url='owner:/stir:<company_id>')` (`evidence.url` is NOT NULL) and refuses a STIR a purged firm keeps («Bu STIR soʻrov boʻyicha oʻchirilgan firmaga tegishli (/unut). Yozilmadi.», `stir.purged`); its «E4 re-run» is `next_enrich_at = now` alone, which nothing read until T-24. As built (T-24, wave 5): enrichment's `/stir` queue re-runs E4 by STIR on the candidate in `found|scored|review|hold` whose owner mark was written at that `next_enrich_at` (`enrich._stir_asked`), its state left to `score_job`; the re-run stays due until the registry answers (`score_breakdown.stir_answered`), waits while `registry_lookup` is off or out of the day's lookups, and is given up after three failed runs. It is the one way a held exhibitor-only firm reaches the registry (04 Q27).
- **`/unut`** always plans `reason='legal_request'` (`make purge REASON=…` takes the others); the plan lives in memory for 10 minutes (a restart closes it as `expired`); the plan card adds «⚠️ Nom boʻyicha topildi — avval /qidir <uuid> bilan shu kompaniya ekanini tekshiring.» when only the name match found the firm; `@username` plans by the ids the username was seen on (`purge.plan_handle`, §5.4); a purge that stopped part-way is found again and planned again; the answers are `unut.done`, `unut.closed`, `unut.running`, `unut.unfinished`, `unut.failed`. A phone held by no company is `make purge PHONE=`'s only (Open question 17).
- **`/yordam`** lists exactly the router's commands (the owner's includes `/tel`); every command is registered once; a forwarded message runs no command; `set_my_commands` is set per chat (the owner's menu, the manager menu, an empty default). «⛔ Baza javob bermayapti» answers a connection error only; the error answer goes only to the owner or a listed manager, in their own private chat.

### 1.3 Review card

Rendered by `services/cards.render_review(view: CandidateView) -> Card(text, keyboard, hash)`;
pure, golden-tested. `services/cards.py` owns every card (owner review card, the handoff variant,
the manager card of §1.7, the digest of §1.8 — 07 §1.11/T-20); `bot/` only delivers what it
returns. `view` is 05's `CandidateView`. HTML-escaped; quote verbatim from `evidence.excerpt`,
≤ 140 chars; whole card ≤ 3,500 chars.

```
🆕 Nomzod · {score}/100 · {segment_label_uz}
🏢 {display_name}{ ({legal_form})} · {city}{ · STIR {stir}}{ · {registry_status_uz}}
📦 {goods joined ', '} · Xitoy: {ha|ehtimol}
📐 Hajm: {«2 kub» | 1–3 kub | 3–10 kub | fura | konteyner} — {oʻzi yozgan | eʼlon | vakansiya | katalog | koʻrgazma}
📞 {phone} ({mobil|shahar|qisqa}){ · 👤 {full_name}, {role}}{ · @{telegram_username}}{ · IG {instagram}}{ · {website_domain}}
🔎 «{quote}» — {source_title_uz}, {dd.mm.yyyy}
🔗 {evidence_url}
🧮 hajm {v} · Xitoy {o} · firma {s} · yangilik {r} · aloqa {c} · tasdiq {k}{ · minus {negatives}}
✔️ mijoz emas · DNC yoʻq · 90 kunda yuborilmagan
```

The last line is literal: a card exists only because every gate passed — «90 kunda
yuborilmagan» is gate 6 of 02 §2.9 / 04 §6 (no open push for this company in 90 days and none
for this phone in 24 hours), not a 30-day rule; the gate is re-run inside the push transaction
(02 §2.10), never trusted from the card.

Keyboard (row 1, row 2, row 3):

```
[✅ CRMʼga yubor] [✖️ Yoʻq]
[🔀 Birlashtir] [🔒 DNC] [⏭ Keyinroq]
[⋯ Boshqa]  →  [🙍 B2C] [🚚 Kargo/raqobatchi] [✏️ Telefon] [◀️ Orqaga]
```

**Handoff variant.** A candidate reaches `review` without a usable phone through exactly one
producer: `enrich_job` after attempt 3 with `score ≥ 60 AND contacts.telegram_username IS NOT
NULL` sets `state='review'`, `tier='warm'`, `score_breakdown.gates.no_phone=true` (02 §2.9,
04 §3 S4). For that row `review_cards_job` renders the handoff variant: the 📞 line becomes
«📨 Faqat Telegram: @{telegram_username}» and row 1 is `[👤 Menejerga] [✖️ Yoʻq]` (§1.7). A
`review` row with neither a phone nor `gates.no_phone` is a bug, and the renderer refuses it
(`test_cards`). After a tap the card is edited in place (same `card_message_id`), keyboard
removed, one footer line appended:

| Tap | `lead_reviews.answer` | Candidate | Footer |
|---|---|---|---|
| ✅ | `push` | `approved(approved_by='owner:<id>')` — as built, re-scored under the tap's locks first: under 60 the candidate is held 7 days instead and the footer is «⚠️ Ball tushdi (N/100) — CRMʼga yuborilmadi, 7 kun kutiladi» (04 §7 item 13) | «✅ Navbatda — CRMʼga yuboriladi» → worker edits to «✅ CRMʼga yuborildi {hh:mm}» on `push_log.sent` (as built: however late it lands — an `unknown` push the outcomes walk promotes the next night, or an answer that landed before a long `/toxtat`; every writer of a push's answer clears the ✅ card's `card_hash`, `outcomes.footer_moved`, and the card job re-renders such cards for 14 days), or «⏳ Ertaga 09:30 da yuboriladi» outside `PUSH_WINDOW`, or «⚠️ CRM javob bermadi — qayta soʻrayman» after attempt 3 (as built the promise cannot be kept in the same month: the `external_id` is the month's, a re-approval meets its three spent attempts — 04 §7 item 6 — and `/push tekshir` refuses at attempt 3, so T-20/T-21 reword the footer to say the retry comes next month) |
| ✖️ | `decline` | `rejected` | «✖️ Rad etildi» |
| 🔀 | `merge` | `excluded(merged)` after target chosen | card shows ≤ 5 targets from `companies.suggest_merge_targets()` (the resolver's own function) as `mg:<review_id>:<uuid>` + `◀️`; footer «🔀 Birlashtirildi → {target}»; a refused merge (two STIRs) answers an alert and keeps the card |
| 🔒 | `dnc` | `suppressed` | writes `suppression(dnc, phone_tail)` plus `tg_username`/`instagram`/`domain`/`stir` rows the company has (the STIR as built in seam review wave 4 — CLAUDE.md's DNC keys); «🔒 DNC — boshqa koʻrsatilmaydi». As built (T-19 review): the phone is `push_gate.lead_contact`'s — the push's — and the card shows that same phone; the card's own handle is the lead contact's (the 04 §9.1 poster's username) |
| ⏭ | `later` | stays `review`; `expires_at += 24 h` | «⏭ Keyinroq — ertaga qayta soʻrayman» |
| 🙍 | `not_b2b` | `excluded(b2c)` + `suppression(b2c, company_id)` | «🙍 B2C — chiqarildi» |
| 🚚 | `competitor` | `excluded(competitor)`, `companies.is_competitor=true` | «🚚 Kargo — chiqarildi; kanali manba sifatida qoladi» |
| ✏️ | `edit_phone` | stays `review`; the owner's next message within 5 min must be a phone; digits replaced on the same contact row (typo fix, `legal_basis`/`source_url` unchanged); card re-rendered | «✏️ Telefon tuzatildi» |
| 👤 | `handoff` | `hold`, `hold_until=+30 d`, manager card sent (§1.7) | «👤 Menejerga yuborildi — {manager}» |

Expiry: the first step of every `review_cards_job` run (every 2 min, §1.6; this step also runs
outside `REVIEW_HOURS`, only the sending does not) marks `asked` rows past `expires_at` as
`expired`, candidate → `hold` 7 d, re-asked at most twice (02 §2.9). A tap on an expired or already
answered card answers «Bu karta eskirgan — /lidlar» and nothing else (idempotent: the
`UPDATE … WHERE state='asked'` row count decides).

What wave 3's push gate needs from the card (T-19/T-28 as built at `8a1935e`; T-20/T-21 build it): the shared-phone approval writes `lead_reviews.note = 'shared_ok'` exactly — the owner's word, which a later refusal is written after («shared_ok · <refusal>», `push_gate.noted`) and which the card strips when it shows a refusal (`push_gate.owner_word`); the card shows `push_gate.lead_contact`'s phone, the one 🔒 writes; a pending or asked card whose candidate left `review` (`score_job`'s `review → hold` when the phone went, 04 §5.2) is stale — edit it, never transition; an approved candidate's refusal that sends it back (`push_gate.TO_REVIEW`, 04 §7) arrives as a new card; an auto-approved candidate's transient push refusals have no owner row and go to the log only until `/lidlar` gets a home for them (T-21). `review_cards_job` calls `gates.evaluate` before every card (04 §6). `/push tekshir` (§1.2) exists as services (`crm_push.push_tekshir_view`, `render_push_check`, `push_tekshir_confirm`, 05 §B.1); its handler and the `pt:` buttons are T-20's.

As built (T-20, T-21, T-30 and the seam review, wave 4, at `48cc857`; `services/cards.py`, `services/reviews.py`):

- **Lines.** The quote line reads «🔎 «{quote}» — {author} · {source}, {dd.mm.yyyy}», the author being the cited message's `sender_name` or `@sender_username`; the matched contact shows on the 📞 line as «👤 … (raqam egasi)» only when that person holds the phone shown (Open question 13). The verdict's lines «🤖 AI xulosasi: …», «🤖 AI xulosasi: byudjet tugadi» and «⚠️ AI: yuk 1 kubdan kam koʻrinadi (ball qoʻshilmadi)» sit between 🔗 and 🧮 (04 §4.4). A converted volume reads «taxminan 15 kub (5 tonna)» (05 §B.1). Segment labels A «Bozor optom», E «Elektronika».
- **The handoff variant** is chosen when `score_breakdown.gates.no_phone` is set and the lead phone is not usable (04 §1.1 — a shared phone is not), not only when it is absent; its ⋯ fold has no ✏️ Telefon. A tap whose letter the card's layout lacks answers «Bu tugma eskirgan»; a tap on an answered or expired card, or on one whose candidate moved on, closes the row (`expired`, note `stale:<state>`, buttons stripped) and never transitions the candidate. Managers read «Bu karta eskirgan» without «/lidlar».
- **A card that cannot be shown leaves the queue** (`cards.set_aside`): a failed gate takes the score job's walk with that gate (hold, or suppression for a DNC); `no_quote` (expired signals too), `no_username` and `too_long` hold the candidate `CARD_REFUSED_HOLD` = 7 d; `score_low` — `candidates.live_score` under 60 — holds it the same way, except on a card a push refusal sent back (04 §7 item 13). Refusals are noted `refused:<code>`.
- **⏭** adds 24 h to `expires_at`, sets `lead_reviews.remind_at` = tap + 24 h (02 §2.9, `0003_review_flow`) and strips the message's buttons; the card is asked again as a fresh message on the first run inside `REVIEW_HOURS` after `remind_at`, with `expires_at ≥ resend + REVIEW_EXPIRY_HOURS`; the sweep never expires a ⏭ card before it was asked again, and a second ⏭ on the same message is stale.
- **Footers.** ✅'s failure footer keeps «⚠️ CRM javob bermadi — qayta soʻrayman» (`attempts_spent` and `erp_refused` are `push_gate.TO_REVIEW` codes: the owner is asked again), and «⏳ {Bugun|Ertaga|dd.mm.yyyy} 09:30 da yuboriladi» while a push waits for its window. 👤 has three forms and never a numeric id: «👤 Menejerga yuborildi — {the manager's Telegram first name}» (or without a name), «👤 Menejerga navbatda — hali yetkazilmadi» until the job delivers the manager card — the owner's card is then edited once (`follow_handoff`) — and «👤 Kutishda — menejer qoʻshilgach yuboriladi» while `MANAGER_TELEGRAM_IDS` is empty (§3.4's «empty = Telegram-only prospects wait in hold»: the candidate is held 30 d with a pending manager row whose `by_telegram_id` is NULL).
- **Re-judging live cards.** `refresh_live` re-renders `REFRESH_MAX` = 20 live owner cards per run (the newest 10 plus a window over the rest that moves each 2-minute slot) and edits only on a changed `card_hash`; it and the ⏭ resend hold the card's row (`FOR UPDATE SKIP LOCKED`) across the Telegram edit, so a tap landing meanwhile waits and its own edit comes last. A card closed during `/toxtat` or while no bot was wired loses its buttons on the first run after (`strip_closed`, `STRIP_WINDOW` = 14 d, then `card_message_id` is cleared).
- **Answers.** 🔀 excludes the candidate as `merged` even when `merge_into` moved it onto a target with no open candidate (an unmerge moves it back, still excluded). ✏️'s wait is in process memory (`PhoneWaits`, 5 min; a bot restart drops it); the corrected phone resets the shared flag and is refused when another contact holds it.
### 1.4 `/holat` and `/xarajat` layouts

```
🩺 Agent holati — {dd.mm.yyyy hh:mm}
Jarayonlar: bot ✅ · worker ✅ ({age}) · oʻquvchi ✅ ({chats_on} chat, oxirgi xabar {age}) | ⏸ oʻchiq | ❌ {age}
Baza ✅ · Disk {free} GB boʻsh ({evidence_gb} GB dalil) · Zaxira {age} {✅ Telegramga yetdi | ⚠️}
Anthropic: oxirgi muvaffaqiyat {age} · ERP: oxirgi push {age} · roʻyxat toʻliq {age} / farq {age} · breaker {yoʻq|{until}}
Navbat: koʻrib chiqish {n} (eng eskisi {age}) · boyitish {n} · kutish {n} · push navbati {n}
Bugun: push {sent}/{PUSH_DAILY_CAP} · karta {asked}/{REVIEW_DAILY_CAP} · xarajat ${d}/{cap} · oy ${m}/{cap}
Manbalar: {title} {✅|⏸|⛔} {age} · {new_companies} yangi · aniqlik {p}%   (one line per enabled source)
Muammolar: yoʻq | {n} ta:
  ⛔ {problem text with remedy}
```

```
💸 Xarajat — bugun ${d} ({pct}% / ${cap}) · oy ${m} ({pct}% / ${cap}) · rad etilgan chaqiruvlar {n}
Anthropic ${a}: tasnif {n} ta ${x} · xulosa {n} ta ${x} · tungi batch {n} ta ${x} · qoralama ${x}
Qidiruv ${s}: Brave {q} · Yandex {q} (bepul) · SearXNG {q} · Places {q} · 2GIS {q}
Apify ${p} · proksi ${p}
Eng qimmat kompaniyalar: {name} ${x} …
```

As built (T-36 and its review, wave 4): each enabled source's line reads «{title} {icon} {age} · bugun {n} yangi · aniqlik {p}% ({pushes_30d})[ · avto]» — `bugun {n} yangi` sums `collector_runs.new_companies` of the runs started since Tashkent midnight, which the resolver credits to the minting run (02 §2.2); «avto» only while `AUTO_APPROVE` is on. A «Natija (30 kun)» block of `metrics.Results` follows the sources (pushes, hot, contacted in one business day, real importer rate and precision, quoted, the `won` proxy — each labelled, «hali yoʻq» when nothing is counted) and «⚠️ Sinflanmagan yoʻqotish sabablari: …» (the first 10, «· va yana N ta sabab»); when the numbers cannot be read the rest of `/holat` still answers.

### 1.5 `callback_data` grammar, parser, fence

Telegram caps `callback_data` at 64 bytes. All payloads are ASCII, colon-separated, prefix first:

```
rv:<review_id>:<a>        a ∈ p push · d decline · l later · x dnc · m merge-menu · b not_b2b · c competitor · e edit_phone · h handoff · o more · k back
mg:<review_id>:<uuid>     merge into target company (36-char uuid; 3+19+1+36 = 59 bytes worst case)
mh:<review_id>:<a>        manager card: c contacted · n no_reply · x said_no · w wrong_or_b2c · l later
src:<key>:<a>             a ∈ t toggle · i info · a forbid-auto        (key ≤ 40 chars → ≤ 46 bytes)
src:p:<page>              sources page
ch:t:<monitor_id> · ch:p:<page> · ch:noop
ps:<a>                    a ∈ y resume · n keep-paused · c clear-crm-breaker
im:<plan_id>:<y|n>        import plan
pg:<purge_log_id>:<y|n>   purge plan
dn:<plan_id>:<y|n>        /dnc confirm (plan in memory 10 min, like /import)
pt:<push_log_id>:<y|n>    /push tekshir confirm
```

This section is the one home of the grammar (02 §2.9 points here; the letter codes above, not
`rv:<review_id>:<answer>` words, are what the keyboards build).

```python
# bot/callbacks.py
@dataclass(frozen=True, slots=True)
class Callback:
    kind: Literal["rv", "mg", "mh", "src", "srcp", "ch", "chp", "chnoop", "ps", "im", "pg", "dn", "pt"]
    action: str | None = None
    ref: int | None = None          # review_id | monitor_id | plan_id | purge_log_id | push_log_id
    target: str | None = None       # uuid | source key
    page: int | None = None

_GRAMMAR: dict[str, re.Pattern[str]] = {
    "rv":  re.compile(r"^rv:(?P<ref>\d{1,19}):(?P<action>[pdlxmbcehok])$"),
    "mg":  re.compile(r"^mg:(?P<ref>\d{1,19}):(?P<target>[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$"),
    "mh":  re.compile(r"^mh:(?P<ref>\d{1,19}):(?P<action>[cnxwl])$"),
    "src": re.compile(r"^src:(?P<target>[a-z][a-z0-9_]{2,40}):(?P<action>[tia])$"),
    "srcp": re.compile(r"^src:p:(?P<page>\d{1,3})$"),
    "ch":  re.compile(r"^ch:t:(?P<ref>\d{1,10})$"), "chp": re.compile(r"^ch:p:(?P<page>\d{1,3})$"),
    "chnoop": re.compile(r"^ch:noop$"),
    "ps":  re.compile(r"^ps:(?P<action>[ync])$"),
    "im":  re.compile(r"^im:(?P<ref>\d{1,10}):(?P<action>[yn])$"),
    "pg":  re.compile(r"^pg:(?P<ref>\d{1,19}):(?P<action>[yn])$"),
    "dn":  re.compile(r"^dn:(?P<ref>\d{1,10}):(?P<action>[yn])$"),
    "pt":  re.compile(r"^pt:(?P<ref>\d{1,19}):(?P<action>[yn])$"),
}

def parse(data: str) -> Callback | None: ...   # each pattern by re.fullmatch (with re.match, «^…$» also accepts a trailing
                                               # newline: «rv:1:p\n» would parse); first full match wins; never guesses;
                                               # None → handler answers «Bu tugma eskirgan»
```

`tests/test_bot_callbacks.py` (the fence, F-08): `bot/keyboards.py` exports
`KEYBOARD_SAMPLES: list[tuple[Callable[..., InlineKeyboardMarkup], dict]]` — one entry per
builder with synthetic arguments, including the longest legal `source.key`, a 19-digit
`review_id` and a uuid target. The test (a) builds every keyboard, collects every
`callback_data`, asserts `parse(d) is not None` and `len(d.encode()) <= 64`; (b) asserts every
`(kind, action)` the parser can return has a registered handler (`HANDLERS[kind][action]`, the
dict the routers are built from) and every handler key is producible by some sample; (c) feeds
200 random ASCII strings and MIYA-style near-misses (`rv:1:P`, `rv::p`, `mg:1:not-a-uuid`) and
expects `None` (a trailing newline, `rv:1:p\n`, among them). An unparsed `callback_data` is answered by nobody and the button spins 15 s
(MIYA #937) — hence (a) and (b) together.

As built (T-20, wave 4): the patterns read ASCII digits only (`[0-9]`; `\d` also matches fullwidth and Arabic-Indic digits), and a `ch:t:<monitor_id>` ref above `chat_monitors.id`'s int4 range answers «Bu tugma eskirgan». `mh:n` (`no_reply`) is in the grammar and the state table but no button produces it (Open question 12).

### 1.6 Delivery budget and quiet hours

| Setting | Default | Rule |
|---|---|---|
| `REVIEW_HOURS` | `09:00-18:00` Mon–Sat | `review_cards_job` sends only inside; `pending` rows wait |
| `REVIEW_BURST_MAX` | 10 | cards per job run (the job runs every 2 min inside `REVIEW_HOURS`; most runs find nothing to send) |
| `REVIEW_DAILY_CAP` | 40 | `asked` rows per Tashkent day; beyond it the digest says «Navbatda N ta» |
| `WARM_CARD_MIN` | 45 | a warm company (40–59) with a usable phone is carded from this score up, after one enrichment attempt, marked «Oʻrtacha ball»; 0 = off |
| `REVIEW_EXPIRY_HOURS` | 72 | `expires_at` |
| `QUIET_HOURS` | `21:00-08:00` | warnings and the recovery line are held (first tick after quiet hours says them); **critical** problems (§4.2) are said at any hour; cards never go out in quiet hours |
| `DIGEST_TIME` | `09:00` | must lie inside `REVIEW_HOURS` and outside `QUIET_HOURS` (Settings validator, MIYA `MORNING_BRIEF_TIME` shape) |
| `ALERT_REPEAT_HOURS` | 6 | same problem repeated no more often; one «tiklandi» when it clears |

Ordering inside a burst: score desc, then `created_at` asc. Cards are the only unsolicited
question the bot asks; the join queue, merges and enrichment never ask (03, 04).

**The Telegram path is event-driven** (01 N-06: «Telegram intent → owner card p90 < 5
minutes»). The userbot's insert transaction ends with `NOTIFY cs_interaction, '<id>'` (02
§2.12); `classify_job` and `score_job` `LISTEN` on it and run at once, their 15-minute sweep
being only the fallback for a lost notification (04 §0); `review_cards_job` runs every 2 min
inside `REVIEW_HOURS` and sends what is `pending`. The burst and daily caps above are unchanged
— the 2-minute cadence changes latency, never volume. Every other source keeps its cron and
reaches a card on the next job run.

As built (seam review wave 4): a card is sent before its row is written (`asked`, the chat and message ids). When the database fails between the two, the next run sends the card again; the copy already in the chat is edited to «⚠️ Bu karta yozib olinmadi — qayta yuboriladi.» with no buttons (`reviews._recorded`, the owner's, the managers' and the re-sent cards alike), so a chat never holds two live copies of one card.

As built (T-20, T-21 and the seam review, wave 4): «cards never go out in quiet hours» binds `review_cards_job`; the owner's own `/lidlar` is exempt (§1.2). `REVIEW_DAILY_CAP` counts first asks and ⏭ resends to the owner in the Tashkent day (`reminder_log(kind='review_resent', ref=review_id)`, 02 §2.13); a manager's card is not in the owner's cap. `REVIEW_DAYS` (Mon–Sat) is a constant in `services/reviews.py` beside `REVIEW_HOURS` (Open question 14). The `DIGEST_TIME` validator now exists: Settings refuses a time outside `REVIEW_HOURS` or inside `QUIET_HOURS` at start, and `make doctor` says it in Uzbek.

### 1.7 Manager handoff — Telegram-only prospects

The agent sends nothing to a prospect. A hot candidate without a phone goes to a human who
writes from their own account. Mechanism: `lead_reviews(kind='manager')` (§6) delivered by the
owner bot to one id from `MANAGER_TELEGRAM_IDS` — the manager with the fewest
`kind='manager'` cards today (ties: list order). A manager who has not `/start`ed the bot cannot
receive it; `make doctor` and the go-live checklist verify each id with `get_chat`. This card
ships in v1 — T-20/T-21 with `tests/test_manager_handoff.py` (07); only an on-duty rota in place
of the least-loaded rule is month-2 backlog (07 §4.1).

```
📨 Telegram orqali nomzod · {score}/100 · {segment_label_uz}
🏢 {display_name | «firma nomaʼlum»}{ · {city}}
📦 {goods} · 📐 {volume_label}
🔎 «{quote}» — {chat_title}, {dd.mm.yyyy}
🔗 {message_url}
👤 Yozish: t.me/{username} — oʻz akkauntingizdan, 10:00–17:00 (Du–Sha)
✍️ Taklif: {opener ≤ 220, 04's draft or the segment template of docs/sotuv-playbook.md §3}
⚠️ Birinchi xabarda narx yoʻq. Oxirgi jumla: «Agar qiziq boʻlmasa, "yoʻq" deb yozing — boshqa yozmayman.»
[📞 Bogʻlandim] [🙅 Yozmang dedi] [❌ Notoʻgʻri / B2C] [⏭ Keyinroq]
```

As built (T-20; seam review wave 4 records it): line 1 reads «📨 Nomzod · {score}/100 · {segment}» — «Telegram orqali» did not fit the first line of a 360 px phone, and the 📨 and the «👤 Yozish: t.me/…» line already say it (`cards.render_manager`, pinned by `tests/test_manager_handoff.py`).

| Tap | Effect |
|---|---|
| 📞 Bogʻlandim | `answer='contacted'`; candidate stays `hold`; digest counts it; the manager may then send `/tel <review_id> +998…` — stored as the company's person-tier phone with `legal_basis='pre_contract_request'`, `source_url=message_url`, `collected_at=now()` (as built, seam review wave 4: a person who already holds another number takes the given one in its place on the same row — never a company-tier copy, which R4 and the person-tier rules would not see; a number the firm already lists stays the firm's); the new phone re-scores the candidate at once: `hold → scored → approved(approved_by='manager:<tg_id>')` (02 §2.9 — the owner's earlier `handoff` answer was the owner's approval; `approved_by` takes exactly `'owner:<id>'`, `'auto:<source>'` or `'manager:<tg_id>'`) → normal push gate → ERP lead with phone |
| 🙅 Yozmang dedi | `answer='said_no'` → `suppression(dnc, tg_username, source='owner_bot', reason='manager_report')`; candidate `suppressed`; the owner's digest lists it |
| ❌ Notoʻgʻri / B2C | `answer='wrong_or_b2c'` → `excluded(b2c)` + `suppression(b2c, company_id, source='owner_bot', reason='manager_report')` — the company-wide row the owner's 🙍 writes (seam review wave 4: excluding the one candidate let the poster's next ask go round to a manager again). As built it is **not** fed to source precision: precision is ERP-outcome-only (05 §B.2, `erp_feeds._precision_numbers` — a handoff lead the manager judged never reached the ERP, so it is in no push's denominator); the digest says «Menejerlar kecha: notoʻgʻri/B2C N» |
| ⏭ Keyinroq | `expires_at += 24 h` |

No card after 72 h → `expired`, owner digest line «Menejer javob bermadi: {n}». Managers never
receive health alerts, never see `/lidlar`, `/manbalar`, `/unut`. `tests/test_manager_handoff.py`
pins: round-robin, allowlist (a non-listed id tapping `mh:` gets nothing), `/tel` creates a
person-tier contact with all three legal columns, and no Telethon call exists anywhere in
`bot/` (the AST fence of §5.3 covers the package).

As built (T-21, T-30 and the seam review, wave 4): `send_pending_managers` reads up to its sweep limit, delivers at most `REVIEW_BURST_MAX` and skips for the rest of the run a manager Telegram refused, so one who blocked the bot holds back nobody — but is never reassigned (the month-2 rota). A ⏭ manager card whose manager left `MANAGER_TELEGRAM_IDS` goes to another. The card carries its opener when it is sent (`reviews.ensure_manager_opener` before the claim, 04 §4.5) and shows it whole (≤ 520, `DraftOpener`'s bound — the «≤ 220» above is the ERP note's, 05 §B.1). `/tel` runs the gates over the new phone before the approval: a refused company takes the gate's walk and the manager reads «Raqam yozildi, lekin lid CRMʼga yuborilmaydi …». The ownership of a manager card is `reviews.answer`'s question alone, under the candidate lock.

### 1.8 Daily digest (`digest_job`, `DIGEST_TIME`, owner only)

```
☀️ {dd.mm.yyyy} — Qidiruv agenti
Kecha: topildi {found} · ball olgan {scored} · karta {asked} · tasdiq {approved} · CRMʼga {pushed}/{cap} · rad {rejected}
Navbat: koʻrib chiqish {review} (eng eskisi {age}) · boyitish {enriching} · kutish {hold} · menejerda {handoff_open}
ERP (30 kun): bogʻlanildi {contacted_pct}% · yutuq {won} · yoʻqotildi {lost} (shundan «Qayta qilinmasin» {lost_no_contact}, notoʻgʻri raqam {lost_wrong_number})
Manbalar: {title} {n} yangi · {p}% ({pushes_30d}) {✅|⏸|⛔} …   (enabled sources; a flip of auto_push is its own line)
Telegram oʻquvchi: {chats_on} chat · kecha {hits} signal · {joined_yesterday} yangi chat · flood {yoʻq|{until}}
Xarajat: kecha ${d} · oy ${m}/{cap} ({pct}%)
Tizim: hammasi joyida | {n} ta muammo — /holat
Sizni {pending} ta karta kutmoqda → /lidlar
```

Lines with nothing to say are omitted. `reminder_log(kind='digest', ref=date)` prevents a
second digest after a restart.

As built (T-35, the integration and the seam review, wave 4, at `48cc857`; `services/digest.py`):

- The ERP line is 07 §3.2's measure, read from T-36's `metrics` (one home): «ERP (30 kun): 1 ish kunida bogʻlanildi {pct}% ({n}/{of}) · …», pushes dated by the live delivered row; under 40 % with ≥ 20 pushes «⚠️ Menejer javobi: …, maqsad ≥ 40% (faqat ERP koʻrgani)» (07 §3, R9). `make push-test`'s company is in no count of «Kecha».
- Lines the layout did not name: «🔁 Avtomatik push yoqildi|oʻchirildi: {manba} — aniqlik {p}% ({n} push)» (the numbers when the weekly job made them within 8 days; an «on» flip adds «AUTO_APPROVE oʻchiq — bu manbalarning kartalari hali ham sizga keladi» while it is off), «⏸ {manba}: aniqlik {p}% — bir haftaga toʻxtatildi», at most 3 flips («🔁 … yana N ta oʻzgarish — /manbalar») and 2 pauses («⏸ … yana N ta manba — /manbalar»); the smoke line ✓/✗/skipped with the changed and skipped names, and «⚠️ Haftalik tekshiruv N kundan beri boʻlmadi — serverdagi cron (make smoke-cron)» after 8 days; the dead-man line («Tashqi kuzatuvchi sozlanmagan», or «oxirgi signalni olmadi (HTTP n / javob yoʻq)»); the card-cap line; «ERP qabul qilmadi» by reason; «⚠️ Sinflanmagan yoʻqotish sabablari: …» (the first 10, «· va yana N ta sabab»); «Menejer javob bermadi: {n}» and «Menejerlar kecha: notoʻgʻri/B2C N». Quotes-sent stays out (Open question 20).
- `fit` keeps the message under 4,096 UTF-16 units of the HTML (never splitting a surrogate pair), keeping the first and the last lines and «Tizim», dropping middle lines first; a flip whose line it dropped is not remembered as told (`digest.told`), so the next digest says it. The flips seen are remembered in `runtime_flags('digest_auto_push')` only when a digest is delivered.
- An undelivered digest is retried while it is due — 5, 15, 30 min, then hourly (`DIGEST_RETRY`), a new day restarting the backoff — and caught up at start-up; with no bot or no owner wired the job returns at once. Two speakers at once send one digest (the day's claim under a lock).

## 2. Telegram reader account

| Step | Rule |
|---|---|
| Provisioning | A new +998 SIM owned by the company, registered to the account on an ordinary phone; profile: real-looking first name, photo, no links; 2FA password set the same day; ageing **≥ 30 days** of normal use (join 2–3 chats by hand, read daily) before the agent logs in and before its first join (03 §2.3, 07 §5.2 — one number everywhere); Telegram Premium optional (raises the chat cap to 1,000 and, per vendor claims, tolerance — UNVERIFIED; the agent caps itself at `USERBOT_MAX_CHATS=60`) |
| api_id / api_hash | From my.telegram.org under the company account; a **separate** app from MIYA's; stored only in `.env` |
| Login | `make userbot-login` → `tools/userbot_login.py` (MIYA's, adapted): interactive phone, code, 2FA → prints `TELETHON_SESSION=<StringSession>`; paste into `.env`, `make reload`. The string is a full credential; a leak is handled by Settings → Devices → terminate, then a new login. As built (the docker re-run, 2026-11-09): `run --no-deps` (the login never touches the database, and without it compose re-ran `init`). As built after the owner's first install (2026-11-12 — the code «arrived neither by SMS nor in the app»; why is **not verified**: a number typed without +998, which Telegram reads as another country's — «90…» is +90, Turkey — is one plausible cause, and +90 with seven digits is too short for a Turkish number, so Telegram more likely refused it; a code delivered to the app's «Telegram» chat, perhaps under another account there, and SMS that Telegram withholds from third-party clients — core.telegram.org/api/auth: in some conditions «only the official applications can receive a login/signup code via SMS/call» — are likelier; the masked echo and the «where it went» line settle it on the next run): the flow is the tool's own, not Telethon's `start()`, every prompt and line Uzbek. The number must carry its country code — a leading «+», a leading «00», or digits starting with 998 taken as +998… (a +998 number has 9 digits after the code; ASCII digits only; spaces, dashes, dots and brackets go); a bare «901234567», and a «+» with nine digits starting like an Uzbek operator code («+90 123 45 67»), are refused naming the reading, a bot token too; another country's number is taken only after «ha»; the number is echoed masked («+99890*****67») before `send_code_request`. Where the code went is said from `SentCode.type` (Telethon 1.44: `SentCodeTypeApp` → the «Telegram» chat of the app where the number is logged in, and to switch to the reader account in an app holding several; `Sms`, `SmsWord`/`SmsPhrase` (typed as is) → SMS, with «it may not come: log in to the reader account in the official app, Ctrl+C, run again»; `FirebaseSms` → an SMS only the official app can get; `Call`/`MissedCall` → a call; `FlashCall` → the code is the whole calling number, typed with or without its «+»; `EmailCode` → the login e-mail with its pattern; `FragmentSms` → fragment.com; `SetUpEmailRequired` → stop with what to do in the official app; any other → its class name); one line says to type the code by hand and send it to no chat (Telegram invalidates a code sent in a chat, api/auth). «(kelmasa: qayta)» is offered only when `next_type` is set; the line above says by which way and after how many seconds (`timeout`); «qayta» before that says how long to wait and asks nothing, with no `next_type` it asks nothing; otherwise the raw `auth.ResendCodeRequest`, keeping the new `phone_code_hash`, in `_resend_code`; a resend refused with `SendCodeUnavailable`, `PhoneNumberFlood` or `FloodWait` keeps the code already sent (one sentence, the prompt again; after a flood wait «qayta» is timed by it); after an expired code «qayta» asks for a fresh one. A code sent to the login e-mail goes in auth.signIn's `email_verification` (`emailVerificationCode`) through the raw `SignInRequest` in `_sign_in_by_email` — Telethon's `sign_in` only fills `phone_code`, documented as the code from the phone; `auth.authorizationSignUpRequired` → the no-account sentence. The two raw requests are the only ones outside `userbot/` (07 `RAW_ALLOWED`). At most three wrong codes and three wrong 2FA passwords, then exit 1. Every refusal — `FloodWait` (seconds below 120, then minutes, then hours), `PhoneNumberFlood`, `PhonePasswordFlood`, `PhoneNumberInvalid`, `PhoneNumberBanned`, `PhoneNumberUnoccupied` / `PhoneNumberAppSignupForbidden` (no account: the tool never signs up), `ApiIdInvalid`, `ApiIdPublishedFlood`, `SendCodeUnavailable`, `UpdateAppToLogin` (send it to the developer: a newer Telethon), a lost or silent connection, end of input, Ctrl+C — is one Uzbek sentence and exit 1, never a traceback; anything else names its class («Kutilmagan xato», or «Telegram kutilmagan javob berdi» for an unknown RPC error) with the error's text, clipped and long digit runs masked, on a second line. A connect that fails in any way — an HTTP proxy or block page on the route ends Telethon's auth-key read with an `IncompleteReadError` — is the no-connection sentence or that catch-all. Each request is bounded at 120 s (past Telethon's own 60 s flood sleep), each `sign_in` at 300 s (up to five requests, each of which may sleep through one); a sign-in that got no answer is followed by one bounded `get_me`, and if the account is in after all the session is printed, never left an orphan. `main()` holds its own SIGINT handler while it runs, so one Ctrl+C stops the tool (asyncio's own only cancelled the task and a prompt blocked in `input()` waited for a second). The client is disconnected on every way out. Telethon's English connection warnings («Attempt 1 at connecting failed: …») still print on a bad line |
| One client per session | `AuthKeyDuplicatedError` = two processes on one string; `make doctor` refuses to start when `USERBOT_ENABLED=true` and a second `userbot` container is running; never run the session on a phone and the server at once |
| Runtime | `connect()` not `start()`; `is_user_authorized()` false → beat `{"enabled": true, "authorized": false, "error": code}` and idle (no login prompt in a container); `USERBOT_ENABLED=false` → beat `{"enabled": false}` and idle forever (the container never exits, so `unless-stopped` is safe). As built (the docker dry run, 2026-11-09): `USERBOT_ENABLED=true` with no session yet — the normal state between `make up` and `make userbot-login` — or with the api id/hash missing, or a session string that does not parse, logs which (never echoing the string), beats `authorized: false` with `error` `NO_SESSION` / `NO_API_KEYS` / `BAD_SESSION` every minute and idles without a client (it used to exit, a restart loop); `userbot_unauthorized` then names the step (`health.USERBOT_SETUP_TEXTS`), not a restriction. Whether a value parses is one rule, `tools/session_string.parse`, which `make doctor` asks too (the re-run's doubled «TELETHON_SESSION=» was green there). Each `get_me` check and each `connect()` has a 60 s deadline (`AUTH_CHECK_SECONDS`, `CONNECT_SECONDS`): a route that took the TCP connection and never answered MTProto left them waiting for good, with no beat. `connect()` never exits: backoff 5, 10, 20, 40 s, then once a minute, every miss (whatever it raises — the sandbox's HTTP answer was an `IncompleteReadError`) beating `authorized: null, connected: false` with the error's code; after five misses it used to end the process, a restart loop |
| Join policy | `userbot/joiner.py`, daily at a random minute 10:00–20:00, `USERBOT_JOINS_PER_DAY=3`, public usernames only, no invite links, `≥ 90 s` between joins, cap 60 chats, nothing joined while `flood_until` or the global pause is set; the agent **never leaves** a chat — the owner leaves by hand from the phone; `/chats` off only stops reading |
| About reads | `userbot/about.py` (`read_about`) drains `chat_monitors(status='queued', priority 3)` rows enqueued by enrichment step E3 (04 §3 — E3 itself reads the public `https://t.me/s/<username>` page through `Fetcher`; the worker never imports `telethon`) and by the tout filter (03 §2.3): `GetFullChannelRequest` ≤ 20/day → `evidence` + `observations(kind='profile')`, `GetFullUserRequest` ≤ 50/day (cached 30 d) → `interactions.sender_bio`. With the joiner these are the only raw requests the reader is allowed (07 `RAW_ALLOWED`; outside it only the login tool's `auth.ResendCodeRequest` and e-mail-code `auth.SignInRequest`, §2 Login); nothing is read while `flood_until` or the global pause is set |
| `chat_monitors` defaults | groups and channels `monitor_enabled=true, decided_by='rule:default'`; private chats `false, decided_by='rule:private_off'` and never read (MIYA default flipped; `services/chats.default_monitor_enabled` is the one home); `role='calibration'` rows (GSR's own `@gsrgroupchat`, 03 §2.3) are `monitor_enabled=false` and nothing is read or stored from them — the account may sit in the chat, its members are existing clients |
| FloodWait | `flood_sleep_threshold=60`; a `FloodWaitError`/`FloodPremiumWaitError` > `USERBOT_FLOOD_BREAKER_SECONDS=300` sets `runtime_flags('flood_until') = now + USERBOT_FLOOD_BREAKER_HOURS (24)`, beats it, raises problem `flood_breaker`; while set: no joins, no backfill, no `GetFullUser`, no dialog sync; live `events.NewMessage` keeps flowing (it is a push from Telegram, not a request) |
| Restriction | `UserDeactivatedBanError`, `AuthKeyUnregisteredError`, `SessionRevokedError`, `PhoneNumberBannedError`, `UserDeactivatedError` → beat `authorized=false`, problem `userbot_unauthorized` (critical), process idles with a 15-min re-check, no reconnect storm. Runbook §4.6 |
| Never | `SendMessage`, `SendReaction`, `SetTyping`, `ReadHistory`, `GetParticipants`, `ImportChatInvite`, `LeaveChannel`, `DeleteHistory`, media download (v1). Fences: `tests/test_no_telegram_writes.py` (MIYA `WRITE_CALLS` + `RAW_REQUEST` scan over every module importing telethon), `test_join_only_in_joiner` (`JoinChannelRequest` appears only in `userbot/joiner.py`), `test_no_participants_calls` |
| Standby | A second SIM, aged the same way, 2FA on, **never** logged into the agent until needed; its `api_id` is the same app |

## 3. Deployment

### 3.1 `docker-compose.yml`

```yaml
name: clientscrapper
x-logging: &log { driver: json-file, options: { max-size: "10m", max-file: "3" } }
x-app: &app
  build: .
  restart: unless-stopped
  env_file: .env
  logging: *log
  environment: { TZ: "${TIMEZONE:-Asia/Tashkent}" }
  volumes: [ "./data:/data", "./secrets:/app/secrets:ro" ]
  depends_on:
    db:   { condition: service_healthy }
    init: { condition: service_completed_successfully }
services:
  db:
    image: postgres:16            # plain postgres: no pgvector, no embeddings in this project
    restart: unless-stopped
    oom_score_adj: -500
    mem_limit: 1536m
    logging: *log
    environment: { POSTGRES_USER: "${POSTGRES_USER:-clientscrapper}", POSTGRES_PASSWORD: "${POSTGRES_PASSWORD:?required}", POSTGRES_DB: "${POSTGRES_DB:-clientscrapper}", TZ: "${TIMEZONE:-Asia/Tashkent}" }
    command: ["postgres", "-c", "shared_buffers=384MB", "-c", "work_mem=16MB", "-c", "timezone=Asia/Tashkent", "-c", "log_min_duration_statement=2000"]
    volumes: [ "db_data:/var/lib/postgresql/data" ]
    ports: [ "127.0.0.1:${DB_PORT:-5433}:5432" ]   # localhost only; 5433 because MIYA may hold 5432 on the same VPS
    healthcheck: { test: ["CMD-SHELL", "pg_isready -U ${POSTGRES_USER:-clientscrapper} -d ${POSTGRES_DB:-clientscrapper}"], interval: 5s, timeout: 5s, retries: 20 }
  init:                            # chown ./data, ./secrets to uid 10001, then alembic upgrade head
    build: .
    user: root
    env_file: .env
    logging: *log
    depends_on: { db: { condition: service_healthy } }
    volumes: [ "./data:/data", "./secrets:/secrets" ]
    command: ["sh", "-c", "mkdir -p /data/evidence /data/backups /data/imports && { chown -R 10001:10001 /data /secrets || echo 'chown skipped'; } && su -s /bin/sh clientscrapper -c 'alembic upgrade head'"]
    restart: "no"
  worker:  { <<: *app, mem_limit: 2g,   cpus: 2.0, command: ["python", "-m", "clientscrapper.worker.main"] }
  userbot: { <<: *app, mem_limit: 768m, cpus: 0.5, command: ["python", "-m", "clientscrapper.userbot.main"] }
  bot:     { <<: *app, mem_limit: 512m, cpus: 0.5, command: ["python", "-m", "clientscrapper.bot.main"] }
  searxng:                         # optional: docker compose --profile searxng up -d
    image: searxng/searxng:2026.10.1      # UNVERIFIED tag — pin the current one on day 1
    profiles: ["searxng"]
    restart: unless-stopped
    mem_limit: 512m
    logging: *log
    volumes: [ "./searxng:/etc/searxng:ro" ]   # settings.yml: json format on, limiter off, engines duckduckgo,startpage,mojeek,brave; Google/Bing disabled (03 §2.1)
    # no ports: reachable only as http://searxng:8080 inside the compose network
volumes: { db_data: {} }
```

«Healthy» for the three app services means **running with a fresh heartbeat** (§4.1): as built
(T-01) only `db` carries a container `healthcheck` (which `init` and every app service wait on); the
skeleton processes write no heartbeat until T-08, and a heartbeat-based check now would mark all
three unhealthy. T-08 decides whether to add one per app service (a `tools/healthcheck <component>`
that reads `heartbeats.last_seen_at`) — Open question 9; §7.1 step 3 and 07 §3.1 read «healthy» this
way until then. As built (T-08; the docker re-run of 2026-11-09): each app service carries
`tools/healthcheck <component>`, and a beat older than the container's PID 1 (`/proc`) is the
previous container's and does not count — after `make reload` the old beat read «healthy» for up
to five minutes over a reader that never beat. No service publishes a port to the network; the only host binding is Postgres on `127.0.0.1`
for `make psql`. There is no `api` service in v1 (CLAUDE.md: FastAPI optional, not built). No
reverse proxy, no TLS, no public DNS. `tests/test_compose.py` asserts: no `ports:` entry
without the `127.0.0.1:` prefix, every app service has `mem_limit`, `env_file`, `depends_on
init completed`, `restart: unless-stopped`, log rotation, and the service set is exactly
`{db, init, worker, userbot, bot, searxng}` (built in the T-01/T-02 review together with
`tests/test_requirements_pinned.py`, §5.6 — neither had a task in 07 §4.1).

### 3.2 `Dockerfile`

MIYA's minus torch, ffmpeg and the HF cache: `FROM python:3.12-slim` (tag pinned, digest recorded
in a comment and refreshed monthly), `ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
TZ=Asia/Tashkent PIP_DEFAULT_TIMEOUT=120 PIP_RETRIES=10`, `apt-get install --no-install-recommends
tzdata ca-certificates curl age postgresql-client`, the PGDG `postgresql-client-16` attempt
(non-fatal, MIYA verbatim, so `pg_dump` matches the server major) and `ENV
PATH=/usr/lib/postgresql/16/bin:$PATH` after it (as built, the docker dry run of 2026-11-09:
trixie's `postgresql-client` is 17 and pg_wrapper picks the newest major, so without it
`pg_restore` 17 sent `SET transaction_timeout` to the 16 server and every drill failed), `pip install -r
requirements.txt` under a cache mount, `COPY alembic.ini alembic clientscrapper`, `useradd
--uid 10001 clientscrapper`, `mkdir -p /data/evidence /data/backups && chown`, `USER
clientscrapper`, `CMD ["python", "-m", "clientscrapper.worker.main"]`. Image ≈ 350 MB.
`tests/test_dockerfile.py`: no `torch`, `ffmpeg`, `sentence-transformers`, `huggingface` strings;
`USER clientscrapper` after the last `COPY`; `age` and `postgresql-client` present.

### 3.3 `Makefile` targets

| Target | Does |
|---|---|
| `env` | `cp .env.example .env` if missing |
| `doctor` | builds the image, runs `tools/doctor.py` with `.env` injected: every key of `EXPECTED_ENV_KEYS` present (a test keeps that tuple equal to `.env.example`), `POSTGRES_PASSWORD` inside `DATABASE_URL`, `OWNER_TELEGRAM_ID` numeric, `MANAGER_TELEGRAM_IDS` each reachable via `get_chat`, bot token via `get_me`, `TELETHON_*` when `USERBOT_ENABLED`, `CRM_BASE_URL` starts with `https://` (❌ otherwise: production's Caddy answers an `http://` request with a 308 the agent never follows, 05 §B.1) and, while `feeds_configured()`, answers `GET /api/agent/suppression?limit=1` (200 ok · 404 «kalit yoki manba yoʻq» warning when `CRM_PUSH_ENABLED=false`, error when true · 3xx error); during the «Boshqa» fallback the feed GET is skipped (that key reads nothing, 05 §B.3) and no POST is tried (it would land a lead), `ANTHROPIC_API_KEY` present (no call), `BACKUP_AGE_RECIPIENT` starts `age1` and `secrets/backup-key.txt` exists, RAM ≥ 4 GB, swap ≥ 1 GB, free disk ≥ `DISK_MIN_FREE_GB`, `age`/`pg_dump` binaries, `DIGEST_TIME` inside `REVIEW_HOURS`. Exit 1 on any ❌. As built (the docker re-run, 2026-11-09): `TELETHON_SESSION`, when set, must parse (`tools/session_string`); a database that answers and refuses the password is ❌ naming `make db-password-sync` (it read «not up yet» and a green summary, then `make up` died on `init`); inside `make up` the all-clear says «make up davom etadi» (`CS_IN_UP`) |
| `up` | `env` → `doctor` (skip with `SKIP_DOCTOR=1`) → `compose up -d --build db init` → `compose up -d --build worker userbot bot` |
| `migrate` | `db-password` → `compose run --rm init alembic upgrade head` |
| `db-password` / `db-password-sync` | (as built, the docker dry run and its re-run) a prerequisite of every target that can start the db (`backup-key`, `up`, `migrate`, `downgrade`, `reload`, `db-password-sync`): refuses `POSTGRES_PASSWORD` empty or `CHANGE_ME` and a `DATABASE_URL` still holding `CHANGE_ME`, before any docker call / after a password change: `compose up -d --wait db` (the container takes the new value) then `ALTER ROLE` over the container's local socket, the password read by psql from the container's own environment |
| `revision m="…"` / `downgrade` (`db-password` first) | Alembic autogenerate, minting `000N_<slug>` through `scripts/revision_id.py` and `alembic.ini` `file_template = %%(rev)s` (02 §5) / `-1` |
| `userbot-login` | `compose run --rm --no-deps -it userbot python -m clientscrapper.tools.userbot_login` |
| `backup` / `backup-key` / `backup-key-show` / `restore FILE= [DRY=1] [FORCE=1]` | MIYA verbatim (§4.4). As built (the docker re-run): `backup-key` migrates through `compose run --rm init` and stops with «Baza tayyorlanmadi …» when it fails (an attached `up init` exited 0 over a failed init and the key came out anyway); `restore` looks a bare file name up in `/data/backups/` |
| `update` | `backup` (fails = stop) → `git pull --ff-only` → `compose stop worker userbot bot` → `up IN_UPDATE=1` → `docker image prune -f` → «Yangilandi. Botda /holat ni tekshir.» |
| `import-clients FILE= [APPLY=1]` | `tools/import_clients.py` → `suppression(manual_import)`; dry run by default; a written import deletes its file from `data/imports/` (the export is every client's phones) |
| `erp-sync WALK=full\|delta\|outcomes\|quarter\|year [ACCEPT_SHRINK=1]` | `tools/erp_sync.py --<walk>`: one ERP feed walk by hand, the run the scheduler makes; exit 0 ran, 1 failed, 3 skipped (disabled, feeds not configured, already running); any other `WALK` stops make |
| `collect SOURCE=<slot> [FULL=1]` | (as built, after the go-live) `compose run --rm --no-deps worker python -m clientscrapper.worker.main collect '<slot>' [full]` (`SOURCE` single-quoted: data, never shell) → `tools/collect.py`: one run of a built collector slot of `JOB_TABLE` now — the slot's own `job` (`collector_job(<Collector>)`, what the scheduler registers) in a one-off process beside the leader, which keeps its lock and its scheduler. The one-off holds the source's own advisory lock (`worker.COLLECT_LOCK`, `cs:collect:<source>`) for the run's life: the leader's `reclaim_runs` (a worker start or resume) leaves a source whose lock is held alone, and a second `make collect` of it runs nothing; the runner's one-running claim keeps the scheduler's run and the manual one apart (`already_running`, said with the latest time the source frees). `SOURCE` is derived from the table: today `directories` and `exhibitors`; an empty slot says «hali qurilmagan», a built variant runs only when named in `MANUAL_VARIANTS` (none today), `telegram_monitor` and the ERP feeds are refused by name. Refusals asked first, one Uzbek sentence each, nothing written (except the runner's own `skipped` row when the scheduler's run claimed the source first): the runner's `skip_reason` (COLLECTORS_ENABLED, `/toxtat`, the row off, a pause — until when, Tashkent time, and why), the directories' per-site rule (the parent alone crawls nothing), the day's page budget (`runner.build_budget`, read only). `FULL=1` is refused (the full crawl's site is the night's, `SubSource.full_night`; a site chosen by hand is later work); a plain directories run on the 1st–7th is `plan(None, …)` — that night's site in full — and says so before the crawl. The summary is the run's own `collector_runs` row (per site from `meta.subsources`/`meta.sources`, the sites not reached, per list from `meta.lists`) and ends with REVIEW_HOURS and REVIEW_DAILY_CAP (or «no new row»; a failed run with what to do); exit 0 finished, 1 refused, 2 failed or stopped (Ctrl-C closes the run `cancelled`), the database down or the tool's own failure (one line, no traceback) |
| `push-test` | 05 §B.1 synthetic push |
| `mvp-report [START=YYYY-MM-DD]` | `tools/mvp_report.py`: 07 §3.2's four numbers (T-36) |
| `smoke [FULL=1]` / `smoke-cron` | the live smoke tests in the Dockerfile `smoke` stage through the compose `smoke` service (`--no-deps`; the quarterly full run with `FULL=1`); `smoke-cron` prints the host crontab lines, guarded to Tashkent time (07 §1.12, `docs/SMOKE.md`) |
| `purge COMPANY=<uuid> \| PHONE=<tail9> \| TG_USER=<id> \| TG_HANDLE=@<username> [REASON=legal_request\|dnc\|b2c\|owner] [APPLY=1]` | `tools/purge.py` (§5.4; make variables, not flags — `make purge --company` is a make error) |
| `reload` | `db-password` → `compose up -d --force-recreate --no-deps worker userbot bot` after editing `.env` (`--no-deps`: never `init`'s `chown -R` and migration under the running processes) |
| `logs` / `ps` / `psql` / `bot` / `worker` / `userbot` | tails and shells |
| `test` / `lint` / `fmt` / `typecheck` / `check` | `pytest -q` · `ruff check .` · `ruff format .` · `mypy` (the strict `files` list in `pyproject.toml`, 07 §2.3) |
| `db-test` | a throwaway `postgres:16` on `127.0.0.1:${DB_PORT:-5433}`: creates `cs_test` (migrated to head) and `cs_test_rt` (for `test_migrations`' round trip) and prints both URLs as the line to run (`DATABASE_URL=… CS_MIGRATION_DATABASE_URL=… CS_REQUIRE_DB=1 make test`) |
| `hooks` | links `scripts/pre-push.sh` into git's hooks directory (`git rev-parse --git-path hooks`, so a worktree shares it) |

### 3.4 `.env.example` (complete; defaults as shown; blank = must be filled or feature off)

Comments stand on their own lines — 07 §1.2 `test_env_example` refuses an inline comment on an
assignment line. `POSTGRES_PASSWORD` carries the placeholder `CHANGE_ME` (not blank) because
compose expands `${POSTGRES_PASSWORD:?required}` and `:?` treats empty as unset, which would fail
`docker compose config` in the CI docker job (07 §2.1); `make doctor` refuses to start while the
placeholder is still in place. Model prices and the Claude cap have **no** line here: prices are
`MODEL_PRICES` in `usage.py`, the per-family cap is `FAMILY_CAPS["anthropic"] = 5.00` in code,
and only the three per-role overrides below are env (04 §8).

```
# --- Database ---
POSTGRES_USER=clientscrapper
# placeholder on purpose: compose requires a non-empty value; doctor refuses CHANGE_ME
POSTGRES_PASSWORD=CHANGE_ME
POSTGRES_DB=clientscrapper
# the same password as above, literally
DATABASE_URL=postgresql+psycopg://clientscrapper:CHANGE_ME@db:5432/clientscrapper
# host-side bind on 127.0.0.1 only
DB_PORT=5433
# --- Claude ---
ANTHROPIC_API_KEY=
# ImportSignal / classify
EXTRACT_MODEL=claude-haiku-5-5
# RelevanceVerdict
VERDICT_MODEL=claude-sonnet-5-5
# nightly company verdicts via Message Batches (-50 %)
BATCH_MODEL=claude-opus-5-5
# optional price overrides "in/out[/cache_read/cache_write]" in $/MTok (04 §8 parse_price);
# blank = the code table MODEL_PRICES in usage.py; an unpriced model is refused by costs.ask
EXTRACT_MODEL_PRICE=
VERDICT_MODEL_PRICE=
BATCH_MODEL_PRICE=
# the Claude family cap is FAMILY_CAPS["anthropic"] in code (04 §8), not an env value
DAILY_COST_CAP_USD=10
MONTHLY_COST_CAP_USD=250
SPEND_ALERT_PCT=80
# --- Telegram: owner bot and managers ---
ASSISTANT_BOT_TOKEN=
OWNER_TELEGRAM_ID=
# comma-separated; empty = Telegram-only prospects wait in hold
MANAGER_TELEGRAM_IDS=
# --- Telegram: reader account ---
USERBOT_ENABLED=true
TELETHON_API_ID=
TELETHON_API_HASH=
# make userbot-login
TELETHON_SESSION=
USERBOT_JOINS_PER_DAY=3
USERBOT_MAX_CHATS=60
USERBOT_FLOOD_BREAKER_SECONDS=300
USERBOT_FLOOD_BREAKER_HOURS=24
# --- Collectors ---
COLLECTORS_ENABLED=true
COLLECTOR_RPS_DEFAULT=0.3
# sum over sources; per-source budgets in the sources table
COLLECTOR_DAILY_PAGE_BUDGET=3000
# "<app name> (<contact e-mail>)" as hh.ru requires
HH_USER_AGENT=
HH_APP_TOKEN=
BRAVE_API_KEY=
YANDEX_SEARCH_API_KEY=
YANDEX_FOLDER_ID=
GOOGLE_PLACES_API_KEY=
APIFY_TOKEN=
# blank = SearXNG off; with the optional profile: http://searxng:8080
SEARXNG_URL=
# phase 2 (Uzum); blank = no proxy ever used
PROXY_URL=
IG_GRAPH_TOKEN=
IG_BUSINESS_ACCOUNT_ID=
TWOGIS_API_KEY=
# --- ERP (fullprompt) ---
# true only after make push-test succeeded
CRM_PUSH_ENABLED=false
CRM_BASE_URL=https://erp.example.uz
# other = fallback door (05 §B.3)
CRM_PUSH_SOURCE=agent
CRM_AGENT_KEY=
PUSH_DAILY_CAP=25
PUSH_WINDOW=09:30-17:30
# ISO weekdays Mon-Sat
PUSH_DAYS=1-6
# a number the owner controls; used by make push-test and the day-1 checklist (05 §B.1, 07 §5.6)
TEST_PHONE=
# «price given» ERP stage-name fragments, ;-separated; every won stage counts too (01 §7 decision 5a)
QUOTE_STAGE_NAMES=narx
# true = a source that earned auto-push sends its hot leads without the owner's card (T-39); false until the owner decides
AUTO_APPROVE=false
# --- Owner bot cadence ---
REVIEW_HOURS=09:00-18:00
REVIEW_BURST_MAX=10
REVIEW_DAILY_CAP=40
WARM_CARD_MIN=45
REVIEW_EXPIRY_HOURS=72
DIGEST_TIME=09:00
QUIET_HOURS=21:00-08:00
ALERT_REPEAT_HOURS=6
# --- Health ---
HEARTBEAT_STALE_MINUTES=10
USERBOT_STALE_MINUTES=5
DISK_MIN_FREE_GB=5
DEADMAN_PING_URL=
DEADMAN_PING_MINUTES=5
# --- Backups ---
BACKUP_DIR=/data/backups
# after erp_sync outcomes (03:00), before retention (04:15)
BACKUP_TIME=03:45
BACKUP_RETENTION_DAYS=14
# make backup-key; blank = no backup is written at all
BACKUP_AGE_RECIPIENT=
BACKUP_TO_TELEGRAM=true
BACKUP_MAX_AGE_HOURS=30
RESTORE_DRILL_ENABLED=true
RESTORE_DRILL_DAY=sun
# --- Data on disk ---
EVIDENCE_DIR=/data/evidence
EVIDENCE_MAX_GB=30
# --- Misc ---
TIMEZONE=Asia/Tashkent
LOG_LEVEL=INFO
LOG_FORMAT=json
```

`tests/test_env_example.py` (MIYA shape, 07 §1.2): every `Settings` field has a line in
`.env.example` and vice versa; `tools/doctor.EXPECTED_ENV_KEYS` equals the file's keys; no
assignment line carries an inline comment; `POSTGRES_PASSWORD` is non-empty; no value in the
example looks like a real secret (`sk-ant-`, a 46-char Telegram token, an `age1` key, `1A…`
session); `MODEL_PRICES` and `CLAUDE_DAILY_CAP_USD` appear nowhere (their homes are code,
04 §8).

### 3.5 Secrets, server, time, disk

- Secrets exist in exactly one place: the server's `.env` (mode 0600, owner root) and
  `secrets/backup-key.txt` (0600). `.env`, `secrets/`, `data/`, `searxng/` are gitignored.
  Nothing is passed on the command line (`PGPASSWORD` via env, MIYA `libpq_dsn_and_env`).
  Rotation: `CRM_AGENT_KEY` (re-mint in the ERP → `.env` → `make reload`; the next feed pull
  sees the new `salt_id`, 05 §B.2), `ASSISTANT_BOT_TOKEN` (BotFather revoke → `.env` →
  `make reload`), `TELETHON_SESSION` (§2), API keys (provider console; all keys carry the
  provider's hard spend limit as the second fence behind `costs.ask`).
- Server: **4 vCPU / 8 GB RAM / 80 GB SSD**, Ubuntu 24.04, Docker Engine + Compose v2, 2 GB
  swap, `ufw default deny incoming`, SSH key-only. RAM budget: db 1.5 GB, worker 2 GB, userbot
  0.75 GB, bot 0.5 GB, searxng 0.5 GB, OS 1 GB ≈ 6.3 GB. Co-location with MIYA is allowed only
  as a separate compose project, database container, port, backup key, bot token and Telegram
  account (audit memo §4: the owner's private ledger never shares a container or a key with a
  sales database). **As deployed (2026-10-29, Q6 «a»):** co-located with MIYA and a LogisticsERP
  installation on one 23 GB host — see Open question 6 for the ports and firewall as found.
- Outbound hosts (document every addition in this table, MIYA «Documented egress» rule):
  `api.anthropic.com` (pseudonymised text), `api.telegram.org` (bot), Telegram MTProto (reader),
  `CRM_BASE_URL`, `api.search.brave.com`, `searchapi.api.cloud.yandex.net`, `places.googleapis.com`,
  `api.apify.com`, `api.hh.uz`, `graph.facebook.com`, `catalog.api.2gis.com`, the crawled sites
  of 03, `DEADMAN_PING_URL`. A proxy host only when `PROXY_URL` is set.
- Time: `TZ=Asia/Tashkent` in every container, Postgres `timezone`, APScheduler timezone,
  `settings.tz`; «today» for caps, budgets, `external_id` months and the digest is the Tashkent
  calendar day (`services/time.day_start`).
- Disk: evidence at `EVIDENCE_DIR/<yy>/<sha256>.gz` (02 §3); expected ≈ 150–250 MB/day at 200
  observations/h → ≤ 45 GB at the 180-day horizon, hence `EVIDENCE_MAX_GB=30`: `retention_job`
  R1 deletes expired files first, then, while the directory exceeds the cap, the oldest
  `raw_path` files (rows stay), and raises `evidence_over_cap` (warning) when it had to.
  Backups ≈ 50–300 MB each × 14 days. `disk_low` (critical) at `DISK_MIN_FREE_GB`.

## 4. Operations

### 4.1 Health model (`services/health.py`, MIYA core verbatim)

Heartbeats: `bot`, `worker`, `userbot`, `backup`, `restore_drill`, `job:<id>` for every
scheduler job, `collector:<key>[.variant]` per collector run (03 §1.2 — e.g.
`collector:serp_layer.brave`, `collector:erp_sync.full`; the component name is the same string
in 02 §2.13, 03 and 05). `gather()` adds: db ping, disk, evidence size, newest backup, last
Anthropic success, ERP (last `push_log.sent`, `erp_sync.config` timestamps, breaker), queue
depths, today's pushes/cards/spend, per-source rows. The alert ledger is `reminder_log` with
kinds `alert:<key>` / `recovered:<key>` (MIYA constants; 02 §2.13's column comment carries the
same names). Whichever of the worker's `health_job` (every 5 min) or the bot's watchdog is
alive speaks; neither repeats the other. One scheduler at a time: the worker schedules only while it
holds the session-level advisory lock `cs:worker` on a connection of its own (`worker.Leadership`);
a second worker process stands by — alive, logging, beating nothing — and takes over when the
leader's connection goes; a leader that finds the lock taken by another (its connection dropped)
pauses its scheduler until the lock is its own again; a database that cannot be asked is no other
leader, so the worker runs and can say `db_down`. The startup catch-up hands a missed backup and
missed nightly outcomes walks (`erp_feeds.NIGHTLY_MAX_AGE`) to the scheduler's own jobs
(`next_run_time = now`), so `max_instances=1` keeps them from running beside their cron.

### 4.2 Problems (`PROBLEM_KEYS`, ordered as shown; each has Uzbek text with its remedy and a recovery line)

| key | severity | condition | alert text (first line) |
|---|---|---|---|
| `db_down` | critical | the bot cannot reach Postgres (in-memory memo; the first sweep that reaches the database again writes the memo into the ledger as `alert:<key>` at the moment each was said, so the recovery line is said — `health.adopt_offline`) | «⛔ Baza javob bermayapti — `make ps`, `make logs`» |
| `disk_low` | critical | free < `DISK_MIN_FREE_GB` | «⛔ Diskda {free} GB qoldi — `make backup` tekshir, `EVIDENCE_MAX_GB` kamaytir» |
| `worker_silent` | critical | `worker` beat older than `HEARTBEAT_STALE_MINUTES` | «⛔ Rejalashtiruvchi {age} jim — `make worker`» |
| `userbot_unauthorized` | critical | userbot detail `authorized=false` | «⛔ Telegram oʻquvchi akkaunti chiqib ketgan/cheklangan ({code}). @SpamBot tekshiring; `make userbot-login`» |
| `push_404` | critical | ERP 404 on push or feed (05 §A.2/§A.5: door off, `agent` source deactivated, key wrong, `X-ERP-Key` only, re-minted key) — never raised for a 503, which means «the ERP database is down, retry» | «⛔ ERP kaliti yoki manba notoʻgʻri: 404. Kelgan arizalar → Reklama havolalari → Agent → kalit; `.env` CRM_AGENT_KEY; `make reload`; `/yoq crm`» |
| `erp_redirect` | critical | a push or a feed call got a 3xx (05 §B.1: never followed; breaker 6 h with `breaker_reason='erp_redirect'`, `/yoq crm` clears it) — almost always an `http://` `CRM_BASE_URL` behind production's Caddy | «⛔ ERP manzili yoʻnaltiryapti (HTTP {code}): `.env` dagi CRM_BASE_URL `https://` bilan boshlanishi kerak; `make reload`; `/yoq crm`» |
| `backup_failed` | critical | `backup` heartbeat `ok=false` | «⛔ Tungi zaxira yozilmadi: {error}» |
| `restore_drill_failed` | critical | drill beat `ok=false`; as built (seam review wave 4) also a drill skipped `no_key` (the age identity is not on the server: «⛔ Zaxirani tiklash sinovi qilinmayapti: serverda kalit fayli yoʻq …») and, while `RESTORE_DRILL_ENABLED` with backups configured, no proof for longer than `DRILL_STALE` = 8 days — since the beat's `proved_at` (the last run that restored and matched, carried across skips) or, never proved, since the oldest backup on disk («⛔ Zaxirani tiklash sinovi N kundan beri oʻtmadi …»); `catch_up` hands such an overdue drill to the scheduler at start | «⛔ Zaxirani tiklash sinovi oʻtmadi — zaxiralar ishonchsiz» |
| `suppression_stale` | warning → critical after 6 h | `services/erp_feeds.suppression_fresh()` is false (the one home, 05 §B.2 / 03 §2.2): feed configured and last successful full pull > `FULL_MAX_AGE_H` = 26 h, or last delta > `DELTA_MAX_AGE_H` = 3 h, or `salt_id` mismatch; during the «Boshqa» fallback (feeds not configured, 05 §B.3): no XLSX import yet, the last one older than `IMPORT_MAX_AGE_D` = 8 days, or older than the last completed full pull (critical 6 h after the 8 days ran out; never imported stays a warning); the push gate refuses meanwhile; with the feeds configured but `sources.erp_sync.enabled=false` (the seed ships it off, so no pull ever runs) the line adds «· «erp_sync» manbasi oʻchiq — /manbalar orqali yoqing» | «⚠️ ERP bostirish roʻyxati yangilanmadi: toʻliq {full_age} (chegara 26 soat) · farq {delta_age} (chegara 3 soat) — push toʻxtatildi»; fallback: «⚠️ Mijozlar roʻyxati hali import qilinmagan: ERP → Mijozlar → XLSX, `make import-clients` — push toʻxtatildi» / «… {age} oldin import qilingan (chegara 8 kun): …» / «… ERP roʻyxatidan oldin import qilingan, «Boshqa» eshigida qayta import kerak: …» |
| `suppression_selftest_failed` | warning | a full pull completed but the hash of a tail the agent knows is a client (the `push_log.phone_tail` of the newest `landed_client` **or `won`** outcome — `landed_client` exists only through the fallback door, 05 §B.2 step 5(b)) is absent from the feed (04 §7); the pull is still applied; a client recognised by a 7–8-digit card can fail it spuriously (05 §A.8) | «⚠️ ERP roʻyxati oʻz-oʻzini tekshirishdan oʻtmadi — maʼlum mijoz raqami roʻyxatda yoʻq; kalit, salt va ERP feedini tekshiring» |
| `suppression_stale_hit` | warning | the outcomes feed reports a push `outcome='dropped', reason='suppressed'` — the ERP's belt refused a phone our gate passed: our copy was stale, or the client card holds a 7–8-digit number the feed can never carry as a hash (05 §A.8). The tail is written to local `suppression` at once (02 §2.11), so the same number is never pushed again; cleared by the next completed full pull (no extra pull is forced — the nightly one is already due) | «⚠️ ERP {n} ta pushni «bostirilgan» deb qaytardi — bu raqamlar endi bizda ham yopiq; tungi toʻliq yuklashdan keyin bu ogohlantirish oʻchadi» |
| `userbot_silent` | warning | userbot beat > `USERBOT_STALE_MINUTES`, not disabled | «⚠️ Telegram oʻquvchi {age} jim — `make userbot`» |
| `flood_breaker` | warning | `runtime_flags.flood_until > now` | «⚠️ Telegram FloodWait ({seconds} s) — oʻquvchi {until} gacha qoʻshilmaydi/oʻqimaydi (jonli xabarlar davom etadi)» |
| `collector_blocked` | warning | any `sources.breaker_until > now` with reason `host_blocked:<host>` (the runner writes it beside `paused_until`, same reason, 03 §1.1) | «⚠️ {title}: sayt bloklayapti (403/429) — {until} gacha toʻxtadi» |
| `collector_silent` | warning | enabled source with cron, `last_run_at` older than 2× its interval — **excluding** sources that are disabled, paused (`paused_until > now`), breaker-paused or globally paused (`/toxtat`): a skipped run writes its `collector_runs(status='skipped')` row but never beats (03 §1.2) | «⚠️ {title} {age} ishlamadi — `/manbalar`» |
| `job_failing` | warning | the worker is fresh and (a) a scheduler job's last `JOB_FAILING_STREAK` = 3 runs raised (the `job:<id>` beat carries `{ok, error, failures}`, `failures` = runs in a row that raised, reset by a success); as built (seam review wave 4) a run APScheduler skipped because the last one has not ended counts as a failed run `still_running` for the health sweep and for every in-process `every ≤ 15m` job (review_cards, crm_push, resolve, score, verdict …, `worker.skip_interval`), its interval in the beat (`every`): such a streak is job_failing once it spans ≥ 15 min and ≥ 3 skips (`health.job_failing_streak`); and a raise carries the job's period (`worker.job_period`): a job that runs once a day or less often (backup, digest, retention, the weekly drill and source_precision) is job_failing on its first raise, not its third run — a job hung on a row lock is said, not silent; app connections carry `lock_timeout=5min` and postgres ends a session idle in a transaction after 15 min, or (b) a cadence (`source_key` + `meta.variant`) of a source `collector_silent` judges ended its last 3 finished runs `failed` with an error other than `host_blocked` (that is `collector_blocked`) or `cancelled` (a deploy) — a run that fails every time moves `sources.last_run_at`, so `collector_silent` never sees it — or (c) the oldest `observations(status='new')` is older than `RESOLVE_BACKLOG_AGE` = 6 h (the resolver takes 6,000 an hour); one line per item | «⚠️ `{job}` ishi oxirgi {n} marta xato bilan tugadi ({error}) — `make worker` loglari» / «⚠️ {title} · {variant}: oxirgi {n} ta ishga tushirish xato bilan tugadi ({error}) — `make worker` loglari; /manbalar» / «⚠️ {n} ta topilma navbatda kutmoqda (eng eskisi {age}) — saralash (resolve) ishlamayapti; `make worker` loglari» |
| `cost_cap` | warning, told first by `costs.ask` (once per Tashkent day through `costs.claim_alert`, 04 §8; delivered by the notifier T-08 registers with `costs.set_cap_notifier`) | today ≥ `DAILY_COST_CAP_USD` or month ≥ monthly cap | «💸 Kunlik xarajat chegarasi ($10) — ertagacha pullik chaqiruvlar toʻxtadi; kollektorlar bepul qismini davom ettiradi» |
| `spend_high` | warning | ≥ `SPEND_ALERT_PCT` of either cap | «⚠️ Xarajat {pct}% ga yetdi (${d}/${cap})» |
| `no_signals_24h` | warning | userbot enabled, ≥ 1 chat on, zero `interactions` in 24 h | «⚠️ 24 soatda bitta ham Telegram signal yoʻq — chatlar oʻlikmi? `/chats`» |
| `push_failing` | warning | 3 consecutive candidates failed on 5xx (the ERP's 503 «unavailable» included) or a connection error after their three in-attempt tries | «⚠️ ERP javob bermayapti ({n} ta push muvaffaqiyatsiz)» |
| `push_rejected` | warning | a push answered with a 4xx other than 404 — a proxy or a wrong `CRM_BASE_URL` (05 §B.1); told first by `crm_push`, cleared by the next push the ERP accepts (wave 4, T-35) | «⚠️ ERP pushni rad etdi (HTTP {code}): .env dagi CRM_BASE_URL va ERP oldidagi proksini tekshiring; lid koʻrib chiqishga qaytdi» / «✅ ERP pushlarni yana qabul qilyapti — tiklandi» |
| `push_unconfirmed` | warning | a delivered `push_log` row (`sent` or `unknown`, not superseded) older than 48 h that no outcomes walk has shown — checked only while the feeds are configured and that night's `cursor` and `recent` walks completed (02 §2.10 rule 5); rule 5 re-pushes each such id once by itself | «⚠️ {n} ta push 48 soatdan beri ERPda koʻrinmadi — bir marta qayta yuborildi; qolganini `/push tekshir` bilan koʻring» |
| `feed_contract` | warning | one key for every contract break of 05 §B.2 / §B.6, which raise only this key, with `{code}` ∈ `bad_request` (an ERP 400, or any 4xx but 401/403/404; the detail carries its `bad_cursor` / `bad_since`) / `rule_changed` / `runaway` (past `MAX_PAGES`, or a `next` equal to the cursor just sent) / `shape` (`FeedShapeError`: non-JSON, a missing key, a row with a PII key). `feed_rule_changed`, `feed_shape` and `feed_503` are only fake-ERP modes (05 §B.4), never keys | «⚠️ ERP feed shakli oʻzgardi ({code}) — dasturchi kerak» |
| `suppression_shrunk` | warning | full pull < 90 % of previous count | «⚠️ ERP roʻyxati {pct}% ga qisqardi — oʻchirish toʻxtatildi» |
| `review_backlog` | warning | ≥ 30 candidates in `review` older than 72 h | «⚠️ {n} ta karta 3 kundan beri kutmoqda — /lidlar» |
| `anthropic_failing` | warning | ≥ 5 `API_FAILURES` in 1 h | «⚠️ Anthropic javob bermayapti ({code})» |
| `anthropic_silence` | warning | no successful Anthropic call for ≥ 3 h (MIYA `ANTHROPIC_SILENCE`) while work waits for an answer (as built, integration `616f3b0`: classify's own queue — the Telegram messages it has still to ask about — plus any instant-lane job left `pending`; the batch lane's `company_verdict` jobs wait for 23:30 by design and are `batch_stuck`'s to report — counting them made the text call them a classify queue), and only once a call *failed* after the last success; while it holds, `costs.ask` refuses `anthropic` ops with code `anthropic_silence` (04 §8 step 6; the check is the one T-08 registers with `costs.set_anthropic_health`) — signals queue, nothing is lost. Because `ask` then refuses the very call that would prove the API back, the problem latches unless the check has a probe path outside `ask` (T-08, 04 Q12) | «⚠️ Anthropic {age} jim — tasnif navbatda ({n} ta); kalit va status.anthropic.com ni tekshiring» |
| `batch_stuck` | warning | a `model_jobs` Message Batch older than 26 h without `processing_status='ended'` (04 §4.8; after 3 attempts the instant lane takes the jobs). As built (T-16 review): the next 23:30 submit reads the batch once more and, if it still runs, gives it up — each job one failed attempt, the batch cancelled — so the instant lane takes a job only on its third attempt; the text no longer promises «tomorrow» | «⚠️ Tungi batch {age} tugamadi ({batch_id}{ va yana N ta}) — `make worker` loglari; ishlar keyingi tunda qayta yuboriladi, 3-urinishdan keyin tezkor yoʻl oʻzi oladi» |
| `pii_leak` | warning | a validator found a raw `+998\d{9}`, `@\w{5,}` or 14-digit run in a model output field (04 §4.7: field dropped, job flagged) — a stop-the-line bug per 07 R13 | «⚠️ Model javobida shaxsiy maʼlumot chiqdi ({n} ta, maydon tashlandi) — dasturchi kerak» |
| `backup_unconfigured` / `backup_stale` | warning | no recipient / newest older than `BACKUP_MAX_AGE_HOURS` | «⚠️ Zaxira sozlanmagan — `make backup-key`» / «⚠️ Oxirgi zaxira {age}» |
| `ig_token_expired` | warning | Graph API 190 | «⚠️ Instagram tokeni eskirdi — yangilang» |
| `source_low_precision` | warning, once per source per week | `pushes_30d ≥ 30` and `precision_30d < 0.20` → `sources.paused_until = +7 d` | «⚠️ {title} aniqligi {pct}% — bir haftaga toʻxtatildi (`/manbalar` bilan yoqiladi)» |
| `evidence_over_cap` | warning | retention had to delete under-age files | «⚠️ Dalil papkasi {gb} GB — eski fayllar muddatidan oldin oʻchirildi» |
| `exhibitor_list_short` | warning | the exhibitors run walked an in-window show list to its end with fewer than half the organiser's figure (`calendar[].expected`), or the site no longer has an in-window list (only the catalogue's own first page can say so); `detail.lists` names each; a later run that reads the same show whole clears its line, a line expires with its window, and a walk cut short by the budget, the deadline or the breaker is never judged short (03 §2.8 as built; a `REPORTED_KEYS` key) | «⚠️ {show} {year}: koʻrgazma roʻyxatida {rows} ta ishtirokchi, tashkilotchi {expected} ta deydi ({pct}%) — roʻyxat chala, sayt oʻzgargan boʻlishi mumkin» / «⚠️ {show} {year}: koʻrgazma ishtirokchilari roʻyxati saytda topilmadi — olib tashlangan yoki hali chiqmagan; manzilni qoʻlda tekshiring»; recovery «✅ Koʻrgazma roʻyxatlari yana toʻliq — tiklandi» |

This table is the one list of keys: 04 §8 raises `spend_high` (its former `cost_80` /
`cost_month_80` are gone), `cost_cap`, `anthropic_silence`, `batch_stuck`, `pii_leak`,
`suppression_selftest_failed`, `suppression_stale_hit`; 05 raises `push_404`, `erp_redirect`, `feed_contract`,
`suppression_stale`, `suppression_shrunk`, `suppression_stale_hit`; `tests/test_health.py`
fails on a key raised anywhere that is not a row here. Critical problems ignore `QUIET_HOURS`.
`TOLD_FIRST_ELSEWHERE = {cost_cap, push_404, erp_redirect}` (their own job says it at once; the
sweep repeats after `ALERT_REPEAT_HOURS`). `flood_breaker` is not one of them: the reader writes
`runtime_flags.flood_until` and says nothing (§4.3 — a component never reports its own problem), so
the worker's sweep says it first and announces its end (seam review 2026-10-24). `cost_cap` and `spend_high` are said once per Tashkent day by
`costs` (04 §8) — the repeat rule and that rule disagree for `cost_cap`; T-08 reconciles them (04 Q11:
recommended, the money keys keep once a day).
Dead-man: the worker GETs `DEADMAN_PING_URL` every `DEADMAN_PING_MINUTES` from `heartbeat_job`
(a healthchecks.io-style monitor with a 15-minute grace; the free tier is UNVERIFIED — check
the plan before relying on it). This is the only alarm that does not depend on the bot.

As built (T-35, T-36 and the seam review, wave 4, at `48cc857`): `TOLD_FIRST_ELSEWHERE` = {`cost_cap`, `push_404`, `erp_redirect`, `push_rejected`}; when the owning job could not deliver its line it leaves `reminder_log(kind='undelivered:<key>')` — one row per key, moved to the newest such moment (`costs.note_undelivered`) — and the sweep says the key, at most once inside its repeat window and only after its last recovery; a quiet-hours hold is no failed delivery. The money keys stay once a Tashkent day (`health.DAILY_KEYS`, 04 Q11's recommended option). `job_failing` is said per subject — `job:<id>`, `run:<key>[.<variant>]`, `resolve_backlog` — each on its own `ALERT_REPEAT_HOURS` clock, so a second failing job is never hidden behind the first. `source_low_precision` pauses and names enabled sources only; its recovery line is «✅ Past aniqlik pauzasi tugadi — tiklandi»; a flip of `auto_push` is told by the weekly job outside `QUIET_HOURS`, or by the first sweep after them (`runtime_flags('precision_flips')`, its `told_at` claim given back when undelivered). The dead-man ping's last answer (`at`, `ok`, `status`) rides the next `worker` heartbeat's detail; the digest reads it, `/holat` does not.

### 4.3 Alert routing

Owner only, through the bot (`notify()` with the plain-text retry, delivered-then-marked).
Managers receive only their own cards. Problems that depend on a component are never reported
by that component (the bot watches the worker, the worker watches the userbot and itself, the
outside watcher watches the worker).

As built (T-35 and the seam review, wave 4): the bot's watchdog also says `job_failing` for the health sweep (`health.sweep_failing`, subject `job:health`, from `job:health` heartbeats with a streak of 3 while the worker is fresh) and falls back to `health.status_from_beats` when the shared gather raises; it never announces that recovery (the sweep does). A sweep APScheduler skips because the last one never ended is a failed run (`still_running`, «ishi tugamayapti: oxirgi N ta navbati oʻtkazib yuborildi»), so a hung sweep is said. The worker that takes the leader lock back after a blip closes the dead leader's runs and hands the missed jobs to its scheduler (`take_over`); a standing-by worker resumes only on an answered acquire.

As built (wave 5): the new slots are `directories` (`0 23 * * 4`, the weekly diff), `directories_full` (`0 23 1-7 * *`, variant `full`), `exhibitors` (`0 9 * * 1`) and `enrich` (`*/10 7-21 * * *`); their beats are `collector:directories` (the detail names each site), `collector:exhibitors` and `job:enrich`. `worker.skip_interval` reads a single `*/n <hours> * * *` cron with n ≤ 15 minutes as a short cadence (`_cron_step`), so a hung `enrich` run's skipped runs are counted for `job_failing` (a) like every `every ≤ 15m` job, its period 10 minutes and the 21:50 → 07:00 gap no streak. `directories` (and each site's row), `exhibitors` and `registry_lookup` are seeded off and stay off until switched on (§7.1 step 14); `enrich_site` is seeded on, so the `enrich` slot fetches sites and channel pages from its first run (step 15).

### 4.4 Backups

- `backup_job` at `BACKUP_TIME`: `pg_dump -Fc | age -r $BACKUP_AGE_RECIPIENT -o
  /data/backups/clientscrapper-<yyyymmdd-hhmmss>.dump.age` (plaintext only inside the pipe; age
  writes into a `.<pid>-<random>.partial` of its own, created `O_EXCL` 0600 and renamed only when
  whole, so two runs in one second never share a file; a `.partial` older than twice the dump
  timeout is a killed run's and is swept),
  prune older than `BACKUP_RETENTION_DAYS`, then send the file to the owner's Telegram as a
  document (`BACKUP_TO_TELEGRAM`, split into ≤ 45 MB `.partNN` pieces, ciphertext), beat
  `backup` with `{ok, size, sent, path}` and `backup_counts` with row counts of
  `COUNTED_TABLES = (companies, contacts, lead_candidates, push_log, suppression, outcomes)`.
  No recipient → nothing written (an unencrypted dump of a phone book is not a fallback).
- Key: `make backup-key` once (refuses to overwrite), `make backup-key-show` → password manager
  off the server. Losing the key loses every backup.
- `restore_drill` weekly (`RESTORE_DRILL_DAY` 05:00): restore the newest file into
  `clientscrapper_restore_drill`, compare counts with `backup_counts`, drop the scratch db, beat
  `restore_drill`. One drill at a time (advisory lock `cs:restore_drill`): a second one skips
  `busy` and writes no beat. A restore (the drill and `make restore`) never puts plaintext on a
  disk: the file is decrypted twice — once to check all of it authenticates to a pg_dump archive
  before the target is touched, then straight into `pg_restore`'s stdin (`--list` too). Monthly the owner also runs the real procedure on a scratch VPS or laptop:
  `docker compose up -d db` → `make restore FILE=… DRY=1` → `make restore FILE=…` → `make up`
  (`FORCE=1` only on a non-empty database).
- Not in the dump: `EVIDENCE_DIR` (cards and ERP notes need only `evidence.url/excerpt`, which
  are rows). Optional `restic` to object storage is an ops choice, not v1.
- `make update` begins with a backup that must succeed.

As built (the seam review, wave 4): the nightly backup document goes with `disable_notification` (it is sent at 03:45, inside `QUIET_HOURS`) and a file under a megabyte reads «<1 MB»; the drill beat carries `proved_at` across skips, and `catch_up` hands an overdue drill to the scheduler at start (`restore_drill_failed`, §4.2).

### 4.5 Logs

JSON lines (`LOG_FORMAT=json`), ids and counts only. `RedactBodies` drops extras named
`text, body, raw_text, transcript, draft, phone, phones, note, payload, headers, key, secret,
token, session, html, quote, bio`. A second filter, `RedactPatterns`, renders the message once
(`msg % args`, stored back with no args, so no formatter can re-insert an argument) and rewrites it,
the traceback, the stack and **the value of every other extra** — strings, the strings inside lists,
tuples and dicts (keys too), the `str()` of anything JSON cannot carry; under a key-header key a value
becomes `<key>`, under a body-shaped key `<redacted>`; numbers, booleans and None are ids and stay.
Applied in this order (as built, T-01/T-02 review and seam review):

| pattern | replacement |
|---|---|
| `sk-ant-[A-Za-z0-9_-]{20,}` · `\d{8,10}:[A-Za-z0-9_-]{35}` · `(?i)telethon_session=\S+` | `<secret>` |
| `(?i)(x-gsr-key|x-erp-key|proxy-authorization|authorization|x-api-key)["']?\s*[=:]\s*` then an optional `bearer|basic|digest|token|api-key|bot` word and the value, quoted (`'…'`/`"…"`, as a dict's repr prints it) or not | `\1=<key>` (the whole value, the scheme word too — `[=:]\s*\S+` stopped at «Bearer» and logged the credential after it) |
| `postgresql(\+\w+)?://([^:/]+):([^@]+)@` | `postgresql\1://\2:***@` |
| `keywords.EMAIL_RE` (before the handle rule can eat its «@domain») | `<email>` |
| `keywords.PHONE_RE` — the normaliser's pattern, not a `+998`-only one: «93 517 22 84», «(93) 517-22-84» and nine bare digits are phones (it over-matches, the safe direction for a log) | `<phone>` |
| `keywords.IG_RE` | the label kept, the handle → `…` («insta: …») |
| `@[A-Za-z][A-Za-z0-9_]{4,}` (outside URLs: a DSN's «@host» or a link's «user@» is not a handle) | `@…` |

PHONE_RE, EMAIL_RE and IG_RE are imported from `collectors/keywords.py` (§5.2's one-home rule holds
for the redactor too); `tests/test_logs.py` runs every phone shape of `test_normalise`'s table that
`parse_phones` reads through a real JSON handler and asserts `parse_phones(line) == []`.

Logged: component, job id, counts, durations, HTTP status, host, `source_key`, `company_id`,
`candidate_id`, `external_id`, `push_log.id`, error codes, `usage_log` cost. Never logged:
message bodies, names, phones, handles, quotes, payloads, headers, any `.env` value, evidence
bytes. `tests/test_logs.py` feeds each pattern through a real handler and reads the line back.
Container logs rotate at 3 × 10 MB; the database (`collector_runs`, `push_log`, `usage_log`) is
the durable record.

### 4.6 Runbook

| Incident | Signs | Steps | Verify |
|---|---|---|---|
| Reader account restricted | `userbot_unauthorized`; `/holat` oʻquvchi ❌ `{code}` | (1) On the phone with that SIM open @SpamBot → read the status, appeal if offered. (2) `USERBOT_ENABLED=false`, `make reload` — collectors continue. (3) If a temporary limit: wait it out, then `make userbot-login`, new `TELETHON_SESSION`, `make reload`. (4) If banned: standby SIM → `make userbot-login` → `.env` → `make reload`; `chat_monitors.joined_at := NULL` for all rows (tool `tools/chats.py --rejoin`), the joiner re-joins 3/day by priority. (5) Review what tripped it: joins/day, backfill size, `GetFullUser` count in `usage_log`/logs | `/holat` oʻquvchi ✅; first `interactions` row within 1 h |
| ERP key rotated / 404 | `push_404`; pushes `failed`; feeds `failed` | New key from **Kelgan arizalar → Reklama havolalari → Agent**; `.env CRM_AGENT_KEY`; `make reload`; `/yoq crm`; the next hourly delta sees a new `salt_id` → full pull runs (05 §B.2); pushes stay refused by `suppression_stale` until it finishes | `/holat`: roʻyxat toʻliq {minutes ago}; `make push-test` 200 |
| Cost cap hit | `cost_cap` at hh:mm | Nothing to do today: `costs.ask` refuses, collectors keep the free part, signals queue. Tomorrow: `/xarajat` → which operation; lower `sources.daily_cost_cap_usd` for the offender via `/manbalar`, or raise `DAILY_COST_CAP_USD` only with a matching provider-side limit | spend < 80 % by noon next day |
| Disk full | `disk_low`; writes failing | `du -sh data/evidence data/backups`; `docker system df`; `make backup` must still work; lower `EVIDENCE_MAX_GB` and run `tools/retention.py --step R1 --now`; `docker image prune -f`; never delete `data/backups` newer than 3 days | free ≥ `DISK_MIN_FREE_GB` × 2 |
| Duplicate pushes suspected | manager reports two leads for one company | `SELECT external_id, attempt, status, http_status FROM push_log WHERE company_id=… ORDER BY sent_at`; one `sent` per month per company is correct; two different months with new signals is correct by design (02 §2.9); two `sent` in one month is impossible (`ux_push_log_delivered`) — if the ERP shows two leads, they came through different doors (`other` fallback + `agent`): delete the `manba=other` route (05 §B.3) and tell the manager to join the leads in the ERP. One lead with a «🔁 Qayta yozdi» but no «🆕» is the ERP's orphan after a 503 half-way (05 §A.2) — not a duplicate. The one known cause that repeats on every attempt (503 each time, one more lenta note each) is a body of tens of MB (about 40 MB of JSON, ERP AGENT-FEED.md §1 §5); the agent's few-KB bodies cannot reach it, so a note per retry on an agent lead points at the ERP's database failing half-way again, not at the payload | `push_log` matches `outcomes`; `push_unconfirmed` clear |
| Worker silent | `worker_silent` | `make worker` → traceback; usually a migration or a failing job at startup; `make update` rollback = `git checkout <prev>` + `make up` + `make restore` only if a migration broke data | heartbeat fresh; `/holat` |
| Backup failed | `backup_failed` | `make backup` by hand → error: pg_dump major (rebuild image), disk, missing recipient | `backup` beat `ok=true`, file in Telegram |
| «Qayta qilinmasin» renamed in the dictionary | a seller says a «never again» lead came back, or `/holat` shows no new `lost` rows for weeks | Renaming a lost-reason label never rewrites old leads (they keep suppressing while the setting lists the old spelling), but NEW losses under the new spelling are not in `agent_no_contact_reasons`: they never enter the feed and arrive with `no_contact=false` (05 §B.6). **Boshqaruv → Sozlamalar → `agent_no_contact_reasons`**: add the new spelling (`;`), keep the old one while old leads carry it; then `make erp-sync WALK=full` | the next full pull holds the new losses as `kind='lost'`; their outcome rows read `no_contact=true` |
| Feed shrank | `suppression_shrunk` | Nothing deleted; check the ERP: did a client export change, did `agent_no_contact_reasons` get renamed (05 §A.10), did the ERP retire a class of tails (05 §B.2 step 4)? Fix the label, then `make erp-sync WALK=full ACCEPT_SHRINK=1` once | full pull count ≥ 90 % of the previous one |

## 5. Security and legal as code

### 5.1 Data tiers by column

| Tier | Columns | Rule in code |
|---|---|---|
| Company (free) | `companies.*`, `company_aliases`, `company_ids` (its `ID_TYPES` has no `tg_user`: a poster's personal Telegram id is person-tier and lives only in `contacts.telegram_id`, 02 §2.4), `contacts(tier='company')`: switchboard `phone`, `info@` `email`, `telegram_username` of the @company channel, `instagram` of the business account; `signals`, `evidence.url/excerpt`, `lead_candidates.score*`, `outcomes` | stored for the life of the company; mirrored to Sheets/digest freely. A person-shaped name never becomes `companies.display_name` (an OLX seller «Sardor» is `OLX sotuvchi <olx_user_id>` plus one person-tier contact, 03 §2.5 / 04 §1.6) |
| Person (restricted) | `contacts(tier='person')`: `full_name`, `role`, personal `phone`, `telegram_id`, `telegram_username`, `instagram`, `email`; `interactions.sender_*`; `observations.parsed.person/phones`; `model_jobs.pseudonyms` | one live row per company (`ux_contacts_one_person`); `legal_basis`, `source_url`, `collected_at` NOT NULL by CHECK; never in Sheets, logs, digest; anonymised by R4/R5; purged on request |
| Forbidden | passports, PINFL, birth dates, home addresses, member lists, profile photos, full chat logs, customs declaration rows, second/third personal numbers | no columns exist; `ck_contacts_no_pinfl`; `interactions` accepts only prefilter hits; `tests/test_schema_tiers.py` greps every module of the `db/models/` package (02 §6 — a package, not one file) for forbidden names (`pinfl`, `passport`, `birth`, `members`, `photo`) |

As built (wave 3: T-14 and the E2E review): a Telegram tout's observation carries no person data and no identity (`telegram_monitor` emits it with `competitor` alone; the resolver makes no company or contact of it), because a competitor's person has no lead purpose; and a poster's display name is stored by its name-shaped words only (`normalise.display_name`: no number, handle or messenger id — the «second/third personal numbers» of the Forbidden row arrive that way, typed into the name), while the ERP note drops a «Masʼul» line that still carries one (05 §B.1).

As built (wave 5: T-22, T-24, the integration and the seam review, at `6a660f4`):

- **Registry pages** are stored as their evidence row only (URL, sha256, size, the name-free excerpt; `evidence.store(keep_file=False)`, `meta.file='not_kept'`): an orginfo.uz company page lists the founders, their shares and an e-mail beside the director — people beyond the one decision maker — and the excerpt and the observation hold what E4 needs. E4 keeps the director as the one person (`public_registry`) and never reads the founders (Open question 24).
- **A sole trader** (ИП, YaTT, ЯТТ, the directories' «ИндП»): a directory parser keeps the person's name in no field (company name, excerpt, attrs) and a taxpayer number only in a legal entity's shape (first digit 2–3); a top.uz or yellowpages card of a sole trader, whose slug may be the person's name, is never requested — the complete payload row is kept at the list page's URL; E2 reads a sole trader's site with no STIR, no legal sentence and no `entity_solid`. The shop's phone and address stay company-tier (Open question 25). glotr's slug is the seller's id and no person-named one was recorded; an exhibitor row of a person-named sole trader would keep the name in its excerpt (none recorded) — both day-1 checks.
- **Logs** name a directory request by `url_id`, never the URL (a card's path can name a person; §4.5, 03 §1.1); `tests/test_logs.py` fences every log call in the package against a URL extra.

### 5.2 Pseudonymisation before any model call (`services/pseudonyms.py`)

The module, its names and the token order are 04 §4.2's; this section only states what the
fences enforce. There is no `services/pseudonym.py`, `Masked`, `mask` or `unmask`:

```python
# services/pseudonyms.py — signatures as 04 §4.2
class Pseudonymised: text: str; reverse: dict[str, str]     # {"<PHONE_1>": "+998901234567", "<TG_1>": "namuna_tekstil", "<NAME_1>": "Rustam"}; stored in model_jobs.pseudonyms (30 d), never logged
def pseudonymise(text: str, *, names: Iterable[str] = (), prior: Pseudonymised | None = None) -> Pseudonymised
def restore(text: str, reverse: Mapping[str, str]) -> str
def assert_masked(text: str) -> None      # raises UnmaskedPayload when PHONE_RE / TG_RE / IG_RE / EMAIL_RE still match
```

As built (T-15 and the E2E review, at `8a1935e`): `assert_masked` and the tests' PII fence (`tests/fakes.py`) ask one function, `pseudonyms.unmasked` — the four patterns above plus `PINFL_RE`, `INTL_PHONE_RE`, `LONG_NUMBER_RE` and `MESSENGER_ID_RE` (03 §1.4), a labelled STIR exempt for both (company-tier) — so a foreign number, a long digit run, a WeChat id or a handle written without «@» after a label can no longer reach the model unseen by both fences, as four kinds did before the review. Classify also passes the sender's own username and Telegram id as `handles` to be masked verbatim (04 §4.2).

The regexes are **imported** from `collectors/keywords.py` (03 §1.4 owns `PHONE_RE`, `TG_RE`,
`IG_RE`; `EMAIL_RE` lives beside them) and never redefined — one pattern, one home, so the
collectors, the pseudonymiser and the log redactor of §4.5 agree on what a phone is.

`services/extraction.call()` (instant lane) and `services/model_jobs.py` (`model_batch_submit`,
the batch lane; there is no `services/batch.py`) accept only `Pseudonymised` and run
`assert_masked` on every request before dispatch; the response is restored locally. Fences:
`tests/test_pseudonyms.py` (round trip, idempotence, stable numbering across a bundle, golden
Uzbek/Russian/Cyrillic cases); `tests/test_pseudonymised_requests.py` — `tests/conftest.py`
installs an `httpx.MockTransport` on the Anthropic client for the whole suite that fails any
test whose request body matches `PHONE_RE`/`TG_RE`; `tests/test_imports_fence.py` (AST, as built in the T-04 integration) holds the
`anthropic` half: `import anthropic` only in `services/extraction.py`, `services/model_jobs.py`,
`services/costs.py`; the `telethon` half — only in `userbot/` and `tools/userbot_login.py` — lives in
`tests/test_collector_imports.py::test_telethon_is_imported_only_by_the_reader` (07 §1.2; one rule,
one test), and T-15 extends these files rather than adding new ones. `httpx` opens a connection only in
its four homes (`services/http.py`, `serp.py`, `erp_feeds.py`, `crm_push.py`), package-wide.
`EMAIL_RE` is defined in `collectors/keywords.py` beside the other three (03 §1.4).

### 5.3 No outbound contact, ever

No sender module, no outbox, no draft send. `tests/test_no_telegram_writes.py` (MIYA
`WRITE_CALLS`, `RAW_REQUEST` scan over every module that imports telethon) and the aiogram side:
`bot/` may call `send_message`/`edit_message_text`/`answer` only with `chat_id ∈ {owner} ∪
managers` — enforced by one wrapper `bot/deliver.py::to_person(bot, telegram_id, …)` that checks
the allowlist, and an AST test that no other module in `bot/` calls `bot.send_*` directly. No
SMS, e-mail or telephony dependency exists in `requirements.txt` (test).

As built (seam review wave 4): the fenced Bot API set is read off aiogram — every `TelegramMethod` with `chat_id`, `user_id` or `business_connection_id` among its fields, reads (`get_*`) and `leave_chat` aside — so a method a release adds (`send_checklist`, `send_gift`, `set_message_reaction`, …) is refused outside `to_person` the day it is installed; the hand list stays as the floor it must hold. The type shortcuts whose caller picks the destination — a required `chat_id`/`user_id` (`Message.copy_to`, `forward`, `send_copy`, `Chat.ban`, …) and a join request's `*_pm` answers — are refused outside `deliver.py` in `bot/` too: the routers admit only the owner and the managers, and these answer neither. The bot's error answer (`bot/main.py` `on_error`) goes where `to_person` would send: to the owner or a listed manager in their own private chat — a handler that raises on a stranger's update answers nobody.

### 5.4 Retention and purge

Retention is 02 §4 (`retention_job` 04:15, steps R1–R7 including R4b — a Google Places phone
copied into `contacts` is cleared after 30 days unless the company has a `sent|unknown` push —
and R3's scrubbing of a poster's personal handles on `intent_post` rows; each step its own
`purge_log(retention)` row); 06 adds the evidence cap (§3.5). Purge:

```python
# services/purge.py (MIYA plan→execute shape)
def plan_company(session, company_id, *, reason) -> PurgePlan      # counts per table + files; nothing changes
def plan_contact(session, phone_tail | tg_user_id) -> PurgePlan      # resolves to companies first
async def execute(session, plan, *, requested_by) -> PurgeResult     # one transaction per table group; files unlinked last
```

Deleted: `contacts`, `observations`, `interactions` of the subject's `tg_user_id`,
`model_jobs.request/pseudonyms`, `evidence` raw files whose only rows belong to the subject,
`company_aliases`, `company_ids`, open `lead_candidates`/`lead_reviews` — **except a candidate with
`push_log` rows**, which `push_log.candidate_id ON DELETE RESTRICT` keeps on purpose (the append-only
ledger keeps its candidate, 02 §2.10): such a candidate moves to a terminal state instead —
`suppressed`, pointing at the `legal`/`dnc` row the purge writes (`suppressed_by`, 02 §2.9), or
`excluded` with `exclude_reason='owner'` for any other purge reason — `sheet_rows`
(tombstoned). Anonymised: `push_log.payload := NULL`, `companies.display_name := '[oʻchirilgan]'`, `companies.address := NULL` (as built, seam review wave 4: a sole trader's address may be a home, §5.1)
and `state='purged'` when the whole company goes (a company row is never deleted; a merged source's
`merged_into` is cleared in the same UPDATE, 02 §2.4). Kept: `outcomes`, `purge_log` (hash only),
`usage_log`, and hashed `suppression` rows; with `reason='legal_request'` or `'dnc'` a
`suppression(legal|dnc)` row is written for every key the subject had, so the same company
cannot be re-created by the next observation. The plan card shows counts, never names.
`/unut` and `tools/purge.py` share the same two functions; execution requires the explicit
`pg:<id>:y` tap or `--apply`.

As built (seam review wave 5): a purge keeps every lineage company's `company_ids` rows (a platform's number for the firm — company-tier, §5.1; `ID_TYPES` has no `tg_user`) beside the root's STIR, domain, channel and Instagram, so the resolver answers «purged» to the next observation carrying one. A directory or exhibitor firm carries no other key, and the next run made it again under its own name — its registry director and a card with it — whatever the reason. The plan and result cards no longer count platform ids, and «Qoladi» names them.

As built (the wave-5 integration, `737d207`): enrichment leaves pages that no observation cites — a registry search by the firm's name or STIR, a card that turned out to be another firm's — so every enrichment page is tagged `evidence.meta.for_company`, and `purge.collect` takes those pages and the owner's `/stir` mark (`owner:/stir:<company_id>`) with the subject's evidence; before, `/unut` left them with the firm's name in their URL. A channel name E3 queued for the reader (`runtime_flags('tg_pending')`, `by='enrich:<candidate id>'`) is taken out of the pending list under the list's lock (`chats.forget_pending_of`, together with names matching the subject's channel, contact or sender usernames), counted under «chats», so the joiner never resolves and joins a purged firm's channel later. Directory and exhibitor rows are their own evidence, so their observations cite them and the purge takes them; the enrichment trail entries hold counts only.

As built (seam review wave 4): the cards a purged lead left in the owner's and the managers' chats are closed too — they named the company, its phone, its person and its quotes, and the purge deletes their `lead_reviews` rows. Group 1 writes where each card is (`purge_log.executed.cards`: `[chat id, message id]`, our own chats only) in the transaction of the delete; `purge.close_purged_cards` edits each to «🗑 Bu lid maʼlumotlari oʻchirildi.» with no buttons and forgets it — at once after the `/unut` confirm, and from `review_cards_job` every run (even under `/toxtat`: an edit is silent and takes data out of a chat), so a `make purge` without a bot, or a card Telegram refused, is closed by the worker; pointers older than 14 days after the plan are dropped unasked. A card's message is our own; its text is the only copy of the lead the agent leaves.

As built (seam review wave 4): `/unut @username` (and `make purge TG_HANDLE=@…`) for a person the agent keeps under no contact by that name plans `purge.plan_handle` instead of answering «nothing found»: a `tg_user` plan over every id the username was seen on (`interactions.sender_username`, an intent post's `handles.tg_user_id`), with the username as a key of its own; a username named only by posts (a channel poster) plans those posts. Every purge also takes the intent posts whose `handles` name the subject's ids or username, wherever they resolved. A username that matches a company's contact still plans that company.

As built (seam review wave 4): the `model_jobs` a purge clears are also every request about another company whose reverse map names the subject — `pseudonyms` holding one of its phones (by tail, under a `<PHONE_n>` token, as first written) or one of its usernames or Telegram ids (under `<TG_n>`): a reply that quoted the number, a dealer list. `<NAME_n>` values are not matched (a given name is not the subject's alone); the masked request itself carries no raw value.

As built (seam review wave 4): `execute` locks the plan's lineages (`FOR UPDATE`, id order) before it reads the scope, in the transaction of group 1 — a push that committed between the read and the lock made a candidate with push history the stale scope still deleted, and `push_log`'s RESTRICT failed the purge part-way; a push or a verdict holding the company now finishes first and the next waits for the purge. Group 2 also clears the company's jobs written since the scope was read.

As built (seam review wave 4): the plan and the result cards count the leads the ERP received (`erp_leads`: a `sent` or `unknown` push) and say «⚠️ ERPʼga yuborilgan lid: N ta — ism va telefoni ERPda qoladi: uni ERPning oʻzida oʻchiring.» — 05 has no erasure call, so a purge here never reaches the lead the managers work in the ERP.

As built (T-31, its review and the seam review, wave 4, at `48cc857`; `services/purge.py`, `services/retention.py`, `tools/purge.py`):

- `execute` runs in table groups, files last. Its claim (`purge_log.error='running'`) commits in a transaction of its own before anything is collected, so a second tap closes nothing; `purge_log.error` is `running` while an execute holds the row (or after its process stopped), `failed:<class>` after a failed group, `cancelled` or `expired` for `/unut`'s two closings; a `make purge` dry run writes no row.
- A purged company that still holds rows groups 2 and 3 remove is `unfinished` (`purge.unfinished`); `/unut` and `make purge` find it again — by STIR, uuid, the merged source's uuid, a leftover contact's phone or `@username` — and plan it again. `make purge` prints its refusals in Uzbek and reads `PHONE=` as written (+998 … or a tail-9; another country's number refused).
- The suppression keys of a `legal_request` or `dnc` purge include the poster of every message the subject's observations came from (a positive `tg_user_id`, a channel's negative peer id skipped, and the `tg_username`) — Open question 16. A firm that loses signals with the subject's messages is re-scored, not purged (`Scope.bystanders`, `signals.mark_stale`).
- A merged source gives up a STIR or domain only when another non-merged company holds the same value (`purge._released`); a key only it had stays, so the resolver answers «purged». `/stir` refuses such a STIR (§1.2).
- Every NULL the purge writes into a JSONB column is SQL NULL (`sa.null()`; no model sets `none_as_null`, so a Python `None` would store JSON `null`). A kept (push-history) candidate loses `score_breakdown.opener`/`opener_meta` — the one free text there, a draft asked with the firm's name; `lead_candidates.push_note` holds only the gate's coded refusal words and stays with a kept candidate.
- `evidence_over_cap` clears only on a run whose directory started within `EVIDENCE_MAX_GB`; a directory over the cap with nothing left to free stays reported (Open question 19).

### 5.5 Suppression precedence and overrides

`services/suppression.is_suppressed()` (02 §2.8) orders hits by
`KIND_RANK = legal 0 · dnc 1 · client 2 · lost 3 · bounced 4 · competitor 5 · manager_veto 6 · b2c 7 · cooldown 8`
and returns the first. `KIND_RANK` is one constant in `services/suppression.py`; the SQL is
rendered from it as `ORDER BY array_position(ARRAY['legal','dnc',…,'cooldown'], kind) LIMIT 1`
(never `ORDER BY kind`, which would put `b2c`/`bounced` first), and
`tests/test_suppression_precedence.py` pins the order against the constant, not a copy. A hit
stops a card, a manager card, a push and a Sheets row; the owner
has no button that overrides it (a candidate that became suppressed between card and tap gets
«🚫 Bu raqam endi bostirilgan» and the card closes). Removal: `client`/`lost` rows belong to the
ERP and disappear only when the feed stops listing them; `legal` rows are never removed;
`dnc`/`manager_veto`/`b2c`/`competitor` rows only via `tools/suppression.py remove <id> --reason`
(logged in `purge_log(reason='owner')`). Consent: the agent asks no one for anything; the only
consent-like facts it stores are `contacts.legal_basis` (`public_source`, `public_registry`,
`pre_contract_request` from a manager's `/tel`) with `source_url` and `collected_at`.
`consent_status` and refusals live in the ERP (contacted/lost reasons) and reach the agent as
outcomes and feed entries.

### 5.6 Access control, surface, dependencies

- Bot: owner id on every owner router; managers only on `manager_router`; everyone else is
  ignored; the bot leaves any group it is added to. No web UI, no public API, no open port
  (`tests/test_compose.py`). Postgres reachable only from the compose network and `127.0.0.1`.
- Processes run as uid 10001; `secrets/` is read-only in app containers; `data/` is 0750.
- Dependencies: every line in `requirements.txt` and `requirements-dev.txt` is `name==x.y.z`
  (`tests/test_requirements_pinned.py`, built in the T-01/T-02 review: exact pins, the dev file
  includes the runtime one, no heavy or out-of-scope package); starting set from MIYA: `SQLAlchemy==2.0.36`,
  `alembic==1.14.0`, `psycopg[binary,pool]==3.2.3`, `APScheduler==3.11.0`, `httpx==0.28.1`,
  `anthropic==0.122.0`, `aiogram==3.30.0`, `Telethon==1.44.0`, `rapidfuzz==3.14.5`,
  `pydantic==2.10.4`, `pydantic-settings==2.7.1`, `openpyxl==3.1.5` (versions as of MIYA's
  2026-10-22 HEAD — bump on day 1 and re-pin); no `sentence-transformers`, `torch`, `fastapi`.
  Monthly bump PR (Dependabot or by hand) run through `make check` and a 24-hour canary.
- The Docker base image tag is pinned and its digest recorded; `make update` never pulls `latest`.

## 6. Schema this section relies on (all in 02 §5 `0001_initial`)

Everything below is defined in 02 and ships in `0001` (25 tables / 23 `sources` rows / 26
weights, 02 AC 1); nothing here waits for a `0002`. The table says where 06 reads or writes it:

| Table | What 06 uses | Home in 02 |
|---|---|---|
| `runtime_flags` | `key text PRIMARY KEY, value jsonb NOT NULL, updated_at, updated_by`; keys `paused` (`{"since","reason"}`), `flood_until`, `review_hours_override` — `/toxtat` and the flood breaker survive restarts and are read by bot, worker and userbot | 02 §2.13 |
| `lead_reviews` | `kind IN ('owner','manager') DEFAULT 'owner'`; `answer` CHECK includes `handoff, contacted, said_no, wrong_or_b2c, no_reply`; `ux_lead_reviews_live (candidate_id, kind)` — manager cards (§1.7) without a new table | 02 §2.9 |
| `reminder_log` | kinds `alert:<key>`, `recovered:<key>`, `digest`, `review_expired`, `push_unconfirmed`, `source_paused` (§4.1) | 02 §2.13 |
| `chat_monitors` | `status IN ('queued','joined','gone','left') DEFAULT 'queued'`, `priority smallint DEFAULT 5`, `backfilled_at`, `role` incl. `calibration` — the joiner and `about.py` (§2) read them | 02 §2.12 |
| `usage_log` | `model='refused:<code>'` rows with `cost_usd=0, units=0` for `/xarajat` (§1.2) | 02 §2.13 |
| `lead_candidates` | `approved_by ∈ {'owner:<id>','auto:<source>','manager:<tg_id>'}`, `score_breakdown.gates.no_phone` (§1.3, §1.7) | 02 §2.9 |
| `push_log` | `superseded_at` — `/push tekshir` (§1.2) supersedes a delivered row instead of marking it `failed`; **the one exception to «nothing waits for a `0002`»**: it ships in `0002_erp_contract` (T-10, 02 §5), added after the ERP was built (2026-10-24) | 02 §2.10 |

## 7. Checklists

### 7.1 Go-live (ops, English)

1. VPS per §3.5; `ufw` enabled; Docker installed; repo cloned; `make env` (written mode 600); fill `.env` — a new `POSTGRES_PASSWORD` (also inside `DATABASE_URL`; every target that can start the db refuses `CHANGE_ME` in either, since the database is created with whatever the first start finds; changed afterwards → `make db-password-sync`), `ANTHROPIC_API_KEY`, `ASSISTANT_BOT_TOKEN` and `OWNER_TELEGRAM_ID` (step 4's BotFather part and the owner's `/start` come first: the doctor's `get_chat` needs them), `TELETHON_API_ID`/`TELETHON_API_HASH`; `chmod 600 .env`.
2. `make backup-key` (it creates and migrates the database; a failed migration stops it before any key); secret key stored off-server (two places); `BACKUP_AGE_RECIPIENT` set.
3. `make doctor` green; `make up`; `make ps` shows db healthy and worker, userbot, bot healthy, each on a heartbeat its own process wrote (§3.1); `/holat` from the owner account answers; the reader's «hali ulanmagan» line is expected until step 5's `make reload`.
4. BotFather: bot created, group joining disabled; owner and every manager `/start` the bot; `make doctor` shows each manager id reachable.
5. Reader account: SIM aged ≥ 30 days (§2, 03 §2.3), 2FA, logged in to the official Telegram app on the reader phone first (the login code then comes to that app's «Telegram» chat; a third-party login may get no SMS at all, api/auth), `make userbot-login` (the number with +998; the screen says where the code went, typed by hand and sent to no chat; `qayta` re-sends it when Telegram offers another way — §2 Login), the whole `TELETHON_SESSION=` line replaced in `.env`, `make reload`, `/chats` lists the 3 seed chats within 24 h.
6. ERP (fullprompt `agent-feed` deployed — the build stamp at `/api/version` is newer than the merge; no migration, so the count proves nothing): the owner's five steps of 05 §A.14 done — key minted, «Qayta qilinmasin» in the dictionary, routing rules A and B present, `kub` mapped after the first test push, `agent_no_contact_reasons` matches the label; `make push-test` → 200 (a new `external_id` each run); `CRM_PUSH_ENABLED=true`; first delta pull shows a non-zero suppression count in `/holat`; the read-only count of client cards whose `phones` is not a JSON array is known (07 §5.3 — on `agent-feed` such a card is never suppressed, 05 §A.13).
7. Fallback if `agent-feed` is not deployed: the same count first (on production one such card makes every push land nowhere, 05 §B.3); `CRM_PUSH_SOURCE=other`, `make import-clients FILE=clients.xlsx APPLY=1` (exported from an unfiltered client screen, 03 §2.2), `PUSH_DAILY_CAP=10`.
8. Billing: Anthropic monthly limit $150 and e-mail alert at $100; Google Cloud budget $5/month with hard cap; Brave $5 credit only (the code side is 32 queries/day — 0.165 under the ≥ rule — and ≤ 1,000/month in `costs.ask`, 03 §1.3 / 04 §8 — past the credit the card is charged silently); Apify prepaid ≤ $20.
9. `DEADMAN_PING_URL` configured and a test alert received on the owner's phone; `make backup` run once by hand and the file seen in Telegram; `make restore FILE=<file> DRY=1` on the file (a bare name is looked for in `data/backups/`).
10. Legal: pd.gov.uz registration filed (owner); `docs/huquqiy-memo.md` §4 checklist signed off; managers briefed on `docs/sotuv-playbook.md` §2 (own account, 10:00–17:00, opt-out line).
11. Week 1 settings: `REVIEW_DAILY_CAP=20`, `PUSH_DAILY_CAP=10`, one manager in `MANAGER_TELEGRAM_IDS`; raise after the first weekly review.
12. Smoke cron installed: `(crontab -l; make -s smoke-cron) | crontab -` (`docs/SMOKE.md`; the lines fire in Tashkent time whatever the host's zone); `make smoke` run once by hand and its line seen in the next digest.
13. `QUOTE_STAGE_NAMES` set to the ERP's «price given» stage name fragment(s) (Open question 21); `AUTO_APPROVE=false` until the owner's go (Open question 22).
14. Wave 5 (the wave-5 integration; as landed at `6a660f4`): `directories` with each site's own row (`directories_goldenpages`, `_yellowpages`, `_glotr`, `_topuz` — the fan-out reads a site only while its row is on; `directories_prom` stays off, no parser), `exhibitors` and `registry_lookup` are seeded off: switch each on in `/manbalar` only after `make smoke` (the directories and exhibitors live tests) and 07 §5.3's «Registry hosts» check passed from the VPS, one a day; `docs/OPS.md` §2 step 12 is the operator's list.
15. Wave 5 day-1 recordings and watch (T-29): record what the fixture READMEs list as owed before the matching row is switched on — the unrecorded directory seeds (the goldenpages Abu-Sahiy street page, the yellowpages rubric index and its target-goods rubrika), a person-named glotr showcase, a goldenpages «из Китая» card, one real company site and one `t.me/s/` page (E2/E3 run on synthetic fixtures), t.me's robots.txt, a liquidated orginfo card. `enrich_site` is seeded **on**: E2 and E3 fetch company sites and channel pages from the first `enrich` slot once a candidate is warm; switch it off on `/manbalar` until the first real site is recorded if wanted. Keep `sources.exhibitors.config.calendar`'s organiser figures current (a stale figure raises `exhibitor_list_short`). In week 1 read the first enrichment trails (`lead_candidates.score_breakdown.enrichment[]`) — the digest's manual `/stir` queue is T-40's, not built; the legal questions (Open questions 24–26) go to `docs/huquqiy-memo.md` before the directories run unattended.

### 7.2 Haftalik koʻrik (egasi uchun, dushanba 10:00, 20 daqiqa)

- `/holat` — qizil muammo bormi? Bor boʻlsa avval shu, keyin qolgani.
- `/xarajat` — oʻtgan hafta kuniga oʻrtacha necha dollar? $10 ga yaqinlashsa qaysi manba yeyapti?
- `/manbalar` — har manba boʻyicha aniqlik: 60 % dan past boʻlsa kamaytiring yoki toʻxtating; 20 % dan past boʻlsa agent oʻzi toʻxtatgan — sababini soʻrang.
- ERP: oʻtgan haftadagi agent lidlari — nechtasi 1 ish kunida bogʻlanildi? «Qayta qilinmasin» va «Notoʻgʻri raqam» nechta? Koʻp boʻlsa manbani kamaytiring.
- Menejerlar bilan: eng yaxshi 3 va eng yomon 3 lid — nega? Kartadagi «NIMA DEYISH» ishladimi?
- `/chats` — kecha signal bermagan chatlar; oʻlik chatlarni oʻchiring, yangi 1–3 ta chat qoʻshing (`/chats qoʻsh @…`).
- Telegram akkaunt: @SpamBot toza; FloodWait boʻlganmi (`/holat`)? Boʻlsa — bu hafta yangi chat qoʻshilmaydi.
- Zaxira: oxirgi zaxira Telegramga kelganmi; tiklash sinovi ✅ mi; disk necha GB boʻsh?
- Huquqiy: oʻchirish soʻrovi keldimi (`/unut` qilindimi); menejerlar faqat oʻz akkauntidan, 10:00–17:00 da yozdimi?
- Qaror yozib qoʻyiladi: qaysi manba kuchaytiriladi/toʻxtatiladi, kunlik push limiti, menejerlar roʻyxati.

## Open questions

1. ~~`runtime_flags` and the `lead_reviews.kind` widening (§6): accepted into 02's `0001`, or a `0002` on day 2?~~ Resolved: all of §6 is in `0001` (02 §5).
2. Owner review of **every** candidate in week 1 (`REVIEW_DAILY_CAP=20`) versus auto-push from day 1 for `hh_vacancies`/`exhibitors` (company-tier only, no person data) — recommended: review everything until the first precision numbers exist.
3. Manager-provided phones (`/tel`) use `legal_basis='pre_contract_request'`; is a phone the prospect typed to a manager in Telegram a pre-contract request under ЗРУ-547 Art. 18 (huquqiy-memo §5 q.1), or should it stay `public_source` with the chat URL?
4. Telegram Premium for the reader account ($5/month): buy, or stay at the free 500-chat cap given `USERBOT_MAX_CHATS=60`? Recommended: skip until a FloodWait pattern appears.
5. Healthchecks.io (or equivalent) free tier for `DEADMAN_PING_URL` — UNVERIFIED; alternative is a cron on the owner's laptop that curls nothing (no) or MIYA's worker pinging this one's heartbeat table (couples the two systems; not recommended).
6. ~~Co-location with MIYA on one VPS: acceptable with separate projects (§3.5), or a second VPS from day 1?~~ **Answered by Bekzod on 2026-10-29 — «a»: co-located.** The production host is his existing Contabo VPS (23 GB RAM, 4 GB swap, 290 GB disk), already running MIYA (`miya-*`, db on `127.0.0.1:5432`, api on `127.0.0.1:8000`) and a LogisticsERP installation (`logisticserp-*`, Caddy on public 80/443). This repo is cloned at `/opt/clientScrapper`; compose project `clientscrapper`, db on `127.0.0.1:5433` (checked free), no public port. `ufw` allows OpenSSH, 80/tcp and 443/tcp (the last two for LogisticsERP's Caddy; Docker-published ports bypass `ufw` anyway); `fail2ban` guards sshd. SSH is still password-based — key-only (§3.5) is owed. Every `make` target runs from `/opt/clientScrapper` and touches only its own project; never `docker compose down -v` anywhere on this host.
7. Should `/qidir` be available to managers (shows suppression kind, which reveals «client of ours» for a phone)? Recommended: yes — that is exactly what stops a wrong call.
8. `QUIET_HOURS=21:00-08:00` for warnings; the owner may prefer MIYA's `23:30-07:30` so evening pushes' failures are seen the same night.
9. **App-service healthchecks (T-08).** §3.1's compose gives only `db` a healthcheck; «healthy» for worker, userbot and bot is «running + a fresh heartbeat». Add a heartbeat-based container healthcheck per app service (`tools/healthcheck <component>` reading `heartbeats.last_seen_at`) so `make ps` and `docker compose up --wait` say it — recommended once each process beats — or keep the heartbeat as the only signal?

Raised by the wave-4 build (2026-10-29) — each an owner decision the build took a default for:

10. **`/lidlar` at any hour** (T-20). As built it ignores `QUIET_HOURS` and `REVIEW_DAILY_CAP` as well as `REVIEW_HOURS` («the owner asked»). ⭐ (a) keep; (b) honour quiet hours (a `/lidlar` at 23:00 answers «ertalab 09:00 da»).
11. **`/chats` message count** (T-20). No seven-day count is stored, so the line says «jami {seen} xabar» (lifetime). ⭐ (a) keep; (b) add a seven-day counter (a migration on `chat_monitors`).
12. **«⌛ Javob bermadi» on the manager card** (T-20/T-21). `mh:n` (`no_reply`) is in the grammar, the state table and the footer texts, but no button produces it, so a card whose prospect stayed silent expires at 72 h and is counted as «Menejer javob bermadi» — the manager's silence. ⭐ (a) add it as the fifth button; (b) drop `mh:n` from the grammar.
13. **The card's words** (T-21). The failure and waiting footers, the three 👤 forms, «⚠️ Ball tushdi (N/100) …» and the quote line «🔎 «q» — {author} · {source}, {date}» with «👤 … (raqam egasi)» (§1.3 as built). ⭐ (a) keep as built; Bekzod reads them on the first cards and dictates changes; (b) review the texts before the pilot.
14. **`REVIEW_DAYS`** (T-21) — Mon–Sat is a constant beside the `REVIEW_HOURS` setting. ⭐ (a) keep; (b) a setting.
15. **The manager's ❌ and source precision** (§1.7 vs 05 §B.2). As built the answer excludes the company (`suppression(b2c)`) and is not counted: precision is ERP-outcome-only, and a handoff lead the manager judged never reached the ERP. ⭐ (a) keep it out of precision (the digest counts the answers); (b) count it as a negative for the source (05 §B.2 gains a second input).
16. **Third parties in a legal purge** (T-31). Every poster of a message the subject's observations came from becomes a legal key, which may suppress a third party who posted about the firm. ⭐ (a) keep — over-suppression only means the agent never cards that poster, under-suppression lets the subject return through its own post; (b) only the subject's own ids.
17. **`/unut` for a phone no company holds** (T-31). `/unut <phone>` plans a company only; `make purge PHONE=` covers a phone seen only in messages. ⭐ (a) widen `/unut` to `plan_contact` when no company holds the phone — a legal request should not need the server's terminal; (b) keep the terminal for it.
18. **Templates A–E** (T-30, `docs/sotuv-playbook.md` §3.0, the price-free first messages). ⭐ (a) Bekzod reads and approves or edits them before the pilot; (b) start with them and adjust after week 1.
19. **«Over the cap, nothing left to free»** (T-31). The `evidence_over_cap` text says old files were deleted early even when none could be. ⭐ (a) a second text «… boʻshatadigan eski fayl qolmadi — diskni kengaytiring yoki `EVIDENCE_MAX_GB` ni oshiring»; (b) keep one text.
20. **Quotes sent in the digest** (T-35). The count (stage-name snapshots, labelled approximate) is in `/holat` and the MVP report. ⭐ (a) keep it out of the digest, which runs near its 4,096 limit; (b) add a line.
21. **`QUOTE_STAGE_NAMES`** (T-36). The default fragment «narx» was not checked against the ERP's stage names. ⭐ (a) on day 1 read the funnel's stage names in the ERP and set the fragment(s); (b) keep «narx».
22. **Who turns `AUTO_APPROVE` on, and when** (T-36/T-39, with Open question 2). ⭐ (a) off for the pilot; on by the owner's word once T-39 lands and a source has held ≥ 15 pushes at ≥ 60 % for two weekly runs; (b) on as soon as a source earns it.
23. **A low-precision pause on a sub-source** (T-36). The weekly job pauses the source a lead is attributed to, which can be an attribution-only row (`search_brave`, `maps_google`, `directories_*`) the runner never reads. ⭐ (a) pause that sub-source alone — the fan-out collectors skip it (T-22, T-25, T-33); (b) pause the parent row.
24. **A registry card's founders** (the wave-5 integration; T-24's deferred suspected 1, for T-29 and `docs/huquqiy-memo.md`). An orginfo.uz company page names the founders, their shares and an e-mail beside the director — people beyond the one decision maker CLAUDE.md allows. As built the registry's pages are stored as their evidence row alone (URL, sha256, size, the name-free excerpt; `evidence.store(keep_file=False)`, `meta.file='not_kept'`), never as a file; E4 keeps the director (`legal_basis='public_registry'`) and the company's columns. ⭐ (a) keep it so; (b) keep the file with the founders' block cut out (a redacted copy, its sha256 then not the page's); (c) keep the whole page 180 days like every other page (R1).

Raised by the wave-5 seam review (2026-10-30):

25. **A sole trader's directory phone and address** (the seam review's privacy findings; for T-29 and `docs/huquqiy-memo.md`). A directory card of an individual entrepreneur (YaTT/ИП) is kept with its phone and address as company data; the person's name is kept nowhere (§5.1 as built). ⭐ (a) keep so — the number is the shop's, printed as the business's contact; (b) the number is personal data too: keep it only as the one decision maker (person-tier, `public_source`); (c) take no sole trader's card at all.
26. **A registry phone beside the company's own person** (T-24's deferred suspected item 2; for T-29). When the company already keeps its own decision maker, E4 does not store the registry's director and keeps the registry phone as the firm's company-tier number without a name, as orginfo prints it in the organisation's contact block; it may be the director's own mobile (04 §3 as built). ⭐ (a) keep it company-tier until the legal memo answers; (b) drop the number when the director is not stored; (c) keep it only on a person-tier row.

## Acceptance criteria

- `tests/test_bot_commands.py`: every command of §1.2 has a handler test with the fake bot — including `/dnc` (writes `suppression(dnc)` after `dn:` confirm), `/vazn` (new `scoring_weights` version, old one untouched), `/push tekshir` (supersedes the delivered row and re-pushes once as `attempt + 1`, never `failed`; refused for an id the ERP already reported, at attempt 3, and without a payload) and `/stir` (writes `companies.stir`, re-queues E4, refuses a STIR held elsewhere); a non-owner message produces no reply; a manager id reaches only the manager surface; the bot leaves a group it is added to.
- `tests/test_bot_callbacks.py`: every `callback_data` built by `KEYBOARD_SAMPLES` parses, is ≤ 64 bytes and has a handler; 200 random strings and the listed near-misses parse to `None`; every handler key is producible.
- `tests/test_cards.py`: review card, manager card and digest render from synthetic views to the §1.3/§1.7/§1.8 templates; quote ≤ 140, card ≤ 3,500, apostrophes are ʻ/ʼ, a card for a suppressed or phone-less candidate is refused or switches to `[👤 Menejerga]`; after-tap footers match the table; a tap on an answered card changes nothing.
- `tests/test_manager_handoff.py`: least-loaded manager chosen; the handoff variant is rendered only for a `review` row with `gates.no_phone=true`; `/tel` writes a person-tier contact with `legal_basis`, `source_url`, `collected_at` and moves the candidate `hold → scored → approved` with `approved_by='manager:<tg_id>'`; «Yozmang dedi» writes `suppression(dnc)`; no Telethon import in `bot/`.
- `tests/test_no_telegram_writes.py`, `test_join_only_in_joiner`, `test_imports_fence.py`, the `anthropic_guard` transport: green; a deliberately injected `send_message` in `userbot/main.py` and a raw phone in a prompt each turn the suite red (red proof documented in 07).
- `tests/test_health.py`: `problems()` returns the §4.2 keys for synthetic statuses with the stated severities; `alerts_due` repeats after `ALERT_REPEAT_HOURS` only, recovers once, holds warnings in quiet hours and never critical ones; `TOLD_FIRST_ELSEWHERE` keys are not said first by the sweep.
- `tests/test_backup.py`, `test_restore_drill.py`: no recipient → nothing written; a dump is produced and pruned on a scratch database; the drill compares counts and drops its database even on failure.
- `tests/test_logs.py`: each `RedactPatterns` row and each `REDACTED_EXTRAS` name is proven on a real handler.
- `tests/test_pseudonyms.py`, `test_purge.py`, `test_suppression_precedence.py`, `test_pause.py`: golden masks; plan counts equal executed counts and the `purge_log` row holds only a hash; rank order equals `KIND_RANK` and the SQL's `array_position` array is rendered from it; `/toxtat` stops collectors, pushes, cards and joins while the userbot keeps storing hits, and survives a worker restart.
- `tests/test_env_example.py` additionally: no inline comment on an assignment line, `POSTGRES_PASSWORD` non-empty, `TEST_PHONE` present, no `MODEL_PRICES`/`CLAUDE_DAILY_CAP_USD` line.
- `tests/test_compose.py`, `test_dockerfile.py`, `test_env_example.py`, `test_requirements_pinned.py`: as specified in §3.
- `make doctor` on a fresh VPS with a correct `.env` prints no ❌; `make up` starts four containers; `/holat` answers within 60 s; the dead-man monitor receives its first ping within 5 minutes; a forced `docker stop worker` produces «⛔ Rejalashtiruvchi … jim» within 15 minutes and «tiklandi» once after `docker start`.

## Review pass changelog

Items of the consistency review applied to this file (numbers are the review's):

- **3** — §1.2 `/import`: clear `phone_tail` rows, `source='manual_import'`, retired when a full pull brings the same tail's hash (05 §B.2 step 5).
- **4** — §6 restated as "schema this section relies on, all in 02 §5 `0001`" with the home of each item (incl. `backfilled_at`, `role`, `usage_log` refusal rows, `approved_by` values); Open Q1 resolved.
- **6** — §5.5: `KIND_RANK` is one constant in `services/suppression.py`, SQL rendered as `array_position(...)`; AC pins the order against the constant.
- **7** — §4.2 `suppression_stale`: condition is `services/erp_feeds.suppression_fresh()` (26 h full / 3 h delta / `salt_id`), alert text names the 26-hour and 3-hour limits.
- **8** — §1.6: `review_cards_job` every 2 min inside `REVIEW_HOURS`, new paragraph on the event-driven chain (`NOTIFY cs_interaction` → classify/score wake → cards; N-06 p90 < 5 min); §1.3 expiry is the first step of the same job (there is no separate 20-minute sweep).
- **9** — §1.3: the one producer of the phone-less card (02 §2.9 / 04 §3 S4) and the handoff variant's rendering rule; §1.7 `/tel` → `hold → scored → approved(approved_by='manager:<tg_id>')`; AC updated.
- **10** — §2 new row "About reads": `userbot/about.py` drains `chat_monitors(status='queued', priority 3)`; E3 reads `t.me/s/<username>` through `Fetcher`; the worker never imports `telethon`.
- **12** — §5.1: `company_ids` has no `tg_user` type; a person-shaped name never becomes `display_name`; §5.4 names R4b and R3's handle scrub.
- **13** — §3.4: comments on their own lines, `POSTGRES_PASSWORD=CHANGE_ME`, `SEARXNG_URL=` blank, `TEST_PHONE=` added; test paragraph restated.
- **14/15** — §3.4: `MODEL_PRICES` and `CLAUDE_DAILY_CAP_USD` removed; `EXTRACT_MODEL_PRICE`/`VERDICT_MODEL_PRICE`/`BATCH_MODEL_PRICE` are the only price lines (blank = `usage.py` table); the Claude cap is `FAMILY_CAPS["anthropic"]` in code (04 §8).
- **17** — §4.1: heartbeat component `collector:<key>[.variant]`; the ledger kinds `alert:`/`recovered:` now point to 02 §2.13 instead of asking it to align.
- **18** — §4.2: rows added for `suppression_selftest_failed`, `suppression_stale_hit`, `anthropic_silence`, `batch_stuck`, `pii_leak` (all warning); `anthropic_failing` narrowed to the failure streak so the two Anthropic keys do not overlap; `feed_contract` states that 05's `feed_bad_request`/`feed_rule_changed`/`feed_runaway` fold into it; closing note that this table is the one list of keys.
- **19** — §1.2: rows for `/dnc`, `/vazn`, `/push tekshir`, `/stir` with their writes; §1.5 grammar gains the two confirm prefixes `dn:`/`pt:` they need; AC names their handler tests.
- **24** — §2 ageing `≥ 30 days`; §7.1 step 5 `≥ 30 days`.
- **27** — §1.3 gate line «90 kunda yuborilmagan», with the rule (90 d per company, 24 h per phone) named.
- **29** — §5.2 rewritten to 04 §4.2's names (`services/pseudonyms.py`: `Pseudonymised`, `pseudonymise`, `restore`, `assert_masked`), regexes imported from `collectors/keywords.py`, `services/extraction.call()` and `services/model_jobs.py`, `tests/test_pseudonyms.py`; import-fence allow-list names `services/model_jobs.py`.
- **30** — §1.2 `/xarajat` counts refusals from persisted `usage_log` rows (`model='refused:<code>'`), not a worker counter.
- **31** — §7.1 step 8 names the code-side Brave caps (33/day, ≤ 1,000/month).
- **33** — §1.2 `/manbalar`: `source_precision_job` never flips `auto_push` on while `auto_push_forbidden` is set.
- **34** — §1.7: the manager card ships in T-20/T-21; only the on-duty rota is month 2.
- **35** — §3.1 SearXNG comment: engines `duckduckgo,startpage,mojeek,brave`; Google/Bing disabled.
- **37** — §1.3 renderer is `services/cards.py`; §5.1 `test_schema_tiers` greps the `db/models/` package; §1.5 declared the home of the callback grammar.
- **38** — §2 `chat_monitors` defaults: `role='calibration'` rows (`@gsrgroupchat`) are `monitor_enabled=false`, nothing read or stored.
- **1** (consequence) — §1.2 `/manbalar` lists schedulable parent rows first, attribution-only sub-source rows after.

Not applied here (other files' homes): 2, 5, 11, 16, 20–23, 25, 26, 28, 32, 36 (06 §3.4's `searxng` tag was already marked UNVERIFIED).

**T-07 as built (2026-10-24)** — fullprompt `agent-feed` shipped at `23fe1736` (05 Part A); the problems and the commands that depend on its answers:

- §4.2 `push_404` is a 404 only, never the ERP's 503; `push_failing` counts the 503; `suppression_stale_hit` now writes the tail locally and clears with the next full pull instead of forcing one (a 7–8-digit card would have forced one every night); `push_unconfirmed` covers `sent` rows too (the «Boshqa» door's 200-on-throw) and says rule 5 already re-pushed once; `feed_contract` codes name the ERP's `bad_cursor`/`bad_since` and the repeated-cursor runaway.
- §1.2 `/push tekshir` supersedes the row (`push_log.superseded_at`, 02 §2.10) and re-pushes at once — the old «mark it `failed`» broke `ck_push_log_sent` on a 2xx row; AC updated.
- §4.6 runbook: the shrink row names the ERP retiring a class of tails; the duplicate row names the orphan join. §7.1 step 6: `/api/version` and the five owner steps of 05 §A.14.
- §6: `push_log.superseded_at` listed, with its migration `0002_erp_contract` named as the one item that is not in `0001`.

**T-07 verification (2026-10-24)** — checked against fullprompt `agent-feed` at `23fe1736` (and its compose file's Caddy service):

- §4.2: new critical key `erp_redirect` (a 3xx on a push or feed — production's Caddy answers an `http://` `CRM_BASE_URL` with 308, which the agent never follows; 05 §B.1), added to the «05 raises» list and to `TOLD_FIRST_ELSEWHERE`; `suppression_selftest_failed` reads the newest `landed_client` **or `won`** tail (05 §B.2 step 5(b)) and states the 7–8-digit caveat.
- §3.3 `doctor`: `CRM_BASE_URL` must be `https://`; the keyed feed GET runs only while `feeds_configured()` — during the fallback the «Boshqa» key reads nothing, so the old check would have failed `doctor` whenever `CRM_PUSH_ENABLED=true`.
- §4.6: runbook row for a renamed «Qayta qilinmasin» dictionary label (new losses unsuppressed until the setting lists the new spelling, 05 §B.6).

**T-07 fourth review (2026-10-24)** — fullprompt `agent-feed` moved to `d138b3bc` (DECISIONS #1566–#1567; 05 §A.0):

- §4.6 «Duplicate pushes suspected»: the orphan after a 503 half-way names the one known input-driven cause that repeats on every attempt — a body of tens of MB (about 40 MB of JSON, measured in postgres), which the agent's few-KB bodies cannot reach. The fourth review's other fix (an `external_id` too long for the ledger's index stored as `sha256:<hex>`) needs nothing here: the agent's ids are 46 bytes.

**Wave 1 as built (2026-10-24)** — folded from the wave-1 build notes, the T-02 review and the seam review, checked against `docker-compose.yml`, `Makefile`, `logs.py`, `services/costs.py`, `services/http.py`, `tests/test_imports_fence.py` and `tests/test_collector_imports.py` at `f8c3303`; the door wording against fullprompt `agent-feed` `d138b3bc`:

- §1.2/§1.4 `/xarajat` names come from `companies.display_name` (rendering is T-21's). §1.5 the command grammar is parsed with `re.fullmatch` — `^…$` under `re.match` accepts a trailing newline.
- §3.1 «healthy» means running plus a fresh heartbeat (the app services carry no container healthcheck; Q9), with `test_compose`/`test_requirements_pinned`. §3.3 `make revision` (`scripts/revision_id.py`, `000N_<slug>`), `make test`'s files, `make db-test`, the hooks.
- §4.2: `collector_blocked` reads `breaker_until` (the breaker writes both columns); `collector_silent` excludes disabled, paused, breaker-paused and globally paused sources (a skipped run never beats); `cost_cap` is one `claim_alert` claim, delivered through `set_cap_notifier`; `feed_contract`'s codes named as 05 §B.2 names them; `anthropic_silence` latches while `ask` refuses every Anthropic op (04 Q12); the repeat conflict with `ALERT_REPEAT_HOURS` noted (04 Q11).
- §4.5 the redactor as built: the key-header row scheme-aware (`x-gsr-key | x-erp-key | proxy-authorization | authorization | x-api-key`), phones by `keywords.PHONE_RE`, `EMAIL_RE` → `<email>`, `IG_RE` → the handle masked. §5.2 `test_imports_fence.py` holds the anthropic half, the telethon half lives in `test_collector_imports` (telethon also allowed in `tools/userbot_login.py`), the httpx homes are package-wide, `EMAIL_RE` lives in `keywords.py`.
- §5.4 a purged company's candidate that has `push_log` rows (RESTRICT) is not deleted: it moves to `suppressed`, or to `excluded` (`owner`) for other reasons, and `merged_into` pointing at the company is cleared (decided here). §5.6 pinned requirements. §7.1 steps 3, 6, 7 and 8 (Brave 32/day).
- Open question 9 added: app-service healthchecks.

**Wave 2 seam review (2026-10-24)** — found by probing the merged T-08/T-09/T-10/T-11/T-13/T-17 code:

- §4.1: one scheduler at a time (`cs:worker` advisory lock, standby workers beat nothing; the new leader closes the dead worker's `running` collector runs of its own cadences); the startup catch-up moves a missed backup and missed nightly outcomes walks onto the scheduler's own jobs.
- §4.2: new warning key `job_failing` (a job raising 3 runs in a row, a cadence failing its last 3 finished runs, a resolver queue older than 6 h — a collector failing every run still moves `last_run_at`, so `collector_silent` never saw it); `flood_breaker` left `TOLD_FIRST_ELSEWHERE` (the reader never reports its own problem, so the sweep says it); `db_down`'s recovery line is said once the database answers (`health.adopt_offline`); `suppression_stale` covers the «Boshqa» fallback (an XLSX import ≤ 8 days old and newer than the last full pull, 05 §B.3) and names a switched-off `erp_sync` source.
- §3.3: `make erp-sync WALK=…` (07 §5.6 named a `make job` that never existed); a written `import-clients` deletes its file from `data/imports/`, an unreadable one is given to uid 10001 rather than opened to all (02 §4 R6b sweeps leftovers, T-31).
- §4.4: per-run `.partial` names created `O_EXCL`; one restore drill at a time; a restore decrypts twice and never to disk. Evidence files are written 0600.

**Wave 3 as built (2026-10-29)** — folded from the T-14, T-15, T-16, T-19 and T-28 builds and reviews, the integration (`616f3b0`) and the E2E seam review (`5219a76`), checked against `services/suppression.py`, `services/push_gate.py`, `services/health.py`, `services/pseudonyms.py` and `services/crm_push.py` at `8a1935e`:

- §1.2: `/dnc` writes `source='owner_bot'` (no `'bot'` exists), and nothing when a lasting row already holds the key; the handler renders `DncResult` (T-20).
- §1.3: the 🔒 phone is `push_gate.lead_contact`'s; the «CRM javob bermadi — qayta soʻrayman» footer cannot be kept in the same month (T-20/T-21 reword it); what the push gate needs from the card (`shared_ok` exactly, the stale card, refusals back to a card, `gates.evaluate` before every card, `/push tekshir` as services).
- §4.2: `batch_stuck`'s text follows the ladder («ishlar keyingi tunda qayta yuboriladi, 3-urinishdan keyin tezkor yoʻl oʻzi oladi»); `anthropic_silence` counts classify's queue and instant jobs left pending, never the batch lane.
- §5.1: a tout carries no person data; a display name keeps only its name-shaped words. §5.2: `pseudonyms.unmasked` is the one list `assert_masked` and the PII fence ask (the four patterns, `PINFL_RE`, foreign and long numbers, messenger ids).

**Wave 4 as built (2026-10-29)** — folded from the T-20, T-21, T-30, T-31, T-35 and T-36 builds, their reviews and fixes, the integration (`wt/integ4`) and the seam review's fixes, checked against `bot/`, `services/cards.py`, `services/reviews.py`, `services/digest.py`, `services/health.py`, `services/purge.py`, `services/erp_feeds.py`, the Makefile and `.env.example` at `48cc857` (the seam review's own edits to §1.3, §1.6, §1.7, §3.3, §4.2 and §5.4 kept as they were):

- §1.2: `/lidlar` (at any hour, the claim, `ensure_pending`, `/lidlar holat`'s auto-approved list), `/manbalar` («avto» with `AUTO_APPROVE`, the paused row resumed by one tap), `/chats` (lifetime count), `/xarajat` (T-20's), `/toxtat` (paid calls, manager cards), `/dnc`, `/vazn`, `/stir`, `/unut`, `/yordam` and the error answer as built.
- §1.3: the quote and AI lines, the handoff variant by usable phone, stale taps, cards set aside, ⏭'s `remind_at`, the footers, the refresh rotation and row locks, 🔀 and ✏️ as built. §1.4: `/holat`'s source line and «Natija (30 kun)». §1.5: ASCII digits, the int4 ref, `mh:n` without a button. §1.6: `/lidlar`'s exemption, the cap counting resends, `REVIEW_DAYS`, the `DIGEST_TIME` validator. §1.7: the managers' burst, the opener, `/tel`'s gates. §1.8: the digest's lines, caps, `fit`, the retry.
- §3.3: `mvp-report`, `smoke`, `smoke-cron`. §3.4: `QUOTE_STAGE_NAMES`, `AUTO_APPROVE`. §4.2: the `push_rejected` row; `undelivered:<key>`, `job_failing` per subject, the low-precision rule and the flip telling as built. §4.3: the watchdog and the hung sweep, `take_over`. §4.4: the silent backup document, the drill's `proved_at`. §5.4: the purge as built (the claim, `unfinished`, third-party keys, released keys, SQL NULL, the kept candidate's opener, the cap rule). §7.1: steps 12–13.
- Open questions 10–23 added (each with the build's default as ⭐).

**Wave 5 as built (2026-10-30)** — folded from the T-22, T-24 and T-32 builds, the integration (`wt/integ5`) and the seam review's fixes, checked against the code at `6a660f4` (`services/purge.py`, `services/evidence.py`, `services/enrich.py`, `services/health.py`, `services/chats.py`, `worker/main.py`, `collectors/directories/`, `collectors/company_site.py`, `docs/OPS.md`):

- §1.2: `/stir`'s E4 re-run as built (the enrichment queue, due until the registry answers).
- §4.2: the `exhibitor_list_short` row; the wave-5 slots, their beats and the short-cadence cron (`_cron_step`).
- §5.1: registry pages without a file, a sole trader's name, card slug and site footer kept nowhere, `url_id` in the directories' logs. §5.4: the purge takes enrichment pages (`meta.for_company`), the `/stir` mark and E3's queued channel names.
- §7.1: step 14 as landed; step 15, the wave-5 day-1 recordings and the week-1 watch.
- Open questions 25–26 added: a sole trader's directory phone, a registry phone beside the company's own person.

**The docker dry run and its re-run (2026-11-09)** — the first `docker compose` install of the
whole OPS §2 path on a throwaway project, then an independent re-run from a fresh clone:

- §1.1: the bot idles on a reason it cannot start under (no exit, no restart loop); `get_me` is
  asked once a minute after the first five misses.
- §2: the login runs `--no-deps`; Telethon's own English lines after the prompts; one session
  parse (`tools/session_string`) for the reader and the doctor; a 60 s deadline on each `get_me`
  and each `connect()`, and a reader that cannot connect keeps trying and beating instead of
  exiting.
- §3.1: a container's healthcheck counts only a beat written after its PID 1 started.
- §3.2: the PGDG 16 client first on `PATH` (the drill's `pg_restore` was 17).
- §3.3: `db-password` before every target that can start the db, `db-password-sync`, `reload`
  and `userbot-login` `--no-deps`, `backup-key` stops on a failed `init`, `restore` reads a bare
  name from `/data/backups/`; the doctor's refused-password, session and in-`up` lines.
- §7.1: steps 1–3, 5 and 9 as the install now runs.

**The owner's first install (2026-11-12)** — `make userbot-login` on the VPS: the login code
arrived neither by SMS nor in the account's app, and the tool could not say where it went:

- §2 Login: the tool's own flow instead of Telethon's `start()` — the number with its country
  code (a bare «90…» is read as another country's, +90 Turkey — a plausible cause of the
  missing code, not a verified one), echoed masked; where the code went, from `SentCode.type`;
  «qayta» re-sends (`auth.ResendCodeRequest`, now in 07 `RAW_ALLOWED` for `_resend_code`); three
  wrong codes / passwords; every refusal one Uzbek sentence and exit 1; Telethon's English
  prompts and lines gone, its connection warnings not. About reads: the login tool's resend is
  the one raw request outside the reader.
- The review of that change (same day): a connect answered by a proxy or block page
  (`IncompleteReadError`) no longer ends in a traceback; a code sent to the login e-mail signs in
  through auth.signIn's `email_verification` (`_sign_in_by_email`, a second login entry in 07
  `RAW_ALLOWED`); «qayta» is offered only with `next_type`, waits out `timeout`, and a refused
  resend keeps the code already sent; «+90 123 45 67» is refused and a foreign number needs «ha»;
  the Turkey reading is stated as unverified; the app line names a multi-account app and «send
  the code to no chat»; the SMS lines say the SMS may not come and what then (the official app
  first, also §7.1 step 5); `FirebaseSms` and `FlashCall` have true sentences; one Ctrl+C stops
  the tool; `sign_in` bounded at 300 s, with a late sign-in's session printed; a local error is
  not blamed on Telegram and carries its text; `UpdateAppToLogin` has its sentence.
