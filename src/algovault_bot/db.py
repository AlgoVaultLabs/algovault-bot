"""SQLite persistence for algovault-bot.

C2 schema — subscribers + watchlists with TF-aware fields for the C3 lazy
dispatcher. WAL mode + synchronous=NORMAL for safe concurrent reads from the
C3 cron service while the long-lived bot service writes.

D1-C: per-user virtual-API-key columns dropped — the bot uses ONE shared
internal-bypass key against signal-MCP and tracks user quota in its own
``subscribers.alert_count`` counter. Quota window is the calendar month.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Final, Iterator, Literal, NamedTuple, Sequence, get_args

from .dispatch_schedule import is_due


def _iso_to_epoch(value: object) -> int | None:
    """`last_fetched_at` is stored as an ISO datetime string. Returns None for NULL or for
    anything unparseable — callers treat None as never-fetched, so a corrupt stamp can never
    strand a row permanently un-dispatched."""
    if value is None:
        return None
    try:
        return int(datetime.fromisoformat(str(value)).replace(tzinfo=timezone.utc).timestamp())
    except (ValueError, TypeError):
        return None


log = logging.getLogger(__name__)

DEFAULT_DB_PATH: Final = "/var/lib/algovault-bot/state.db"

PER_USER_WATCHLIST_CAP: Final = 50


SCHEMA_SQL: Final = """
CREATE TABLE IF NOT EXISTS subscribers (
  chat_id            INTEGER PRIMARY KEY,
  username           TEXT,
  lang_code          TEXT,
  alert_count        INTEGER NOT NULL DEFAULT 0,
  alerts_window_start TIMESTAMP,
  created_at         TIMESTAMP NOT NULL DEFAULT (datetime('now')),
  last_seen_at       TIMESTAMP NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS watchlists (
  chat_id              INTEGER NOT NULL,
  coin                 TEXT NOT NULL,
  timeframe            TEXT NOT NULL,
  exchange             TEXT NOT NULL,
  alert_type           TEXT NOT NULL DEFAULT 'calls'
                         CHECK (alert_type IN ('regime', 'calls', 'both')),
  regime_last_seen     TEXT,
  regime_last_changed_at TIMESTAMP,
  regime_pending       TEXT,
  last_fetched_at      TIMESTAMP,
  last_verdict         TEXT,
  last_verdict_streak  INTEGER NOT NULL DEFAULT 0,
  added_at             TIMESTAMP NOT NULL DEFAULT (datetime('now')),
  regime_tf_read       TEXT,
  regime_bar_epoch     INTEGER,
  PRIMARY KEY (chat_id, coin, timeframe, exchange),
  FOREIGN KEY (chat_id) REFERENCES subscribers(chat_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_watchlists_due
  ON watchlists(timeframe, last_fetched_at);
CREATE INDEX IF NOT EXISTS idx_watchlists_chat ON watchlists(chat_id);
"""

# C4 migrations — additive columns for the regime-alert counter (drives the
# soft CTA on alert #1, 3, 7, 15, then every 10) and the admin /stats command.
# C5 will add 24h rate-limit window columns; we leave space for those by NOT
# putting them in the canonical SCHEMA_SQL (a wave's schema columns belong to
# the wave that introduced them).
C4_MIGRATIONS = (
    "ALTER TABLE subscribers ADD COLUMN total_regime_alerts INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE subscribers ADD COLUMN total_call_alerts INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE subscribers ADD COLUMN total_ctas_shown INTEGER NOT NULL DEFAULT 0",
)

# C5 — anti-abuse 24h counters + quota-burn suppression timestamp.
# These fields drive the per-user rate limit (20 regime + 30 calls per 24h)
# and the 50-call/24h quota-burn protection (suppressed-until timestamp).
# As of 2026-05-08 the 24h caps were removed (Telegram doesn't impose any),
# but the columns stay for backward-compat — no code reads/writes them.
C5_MIGRATIONS = (
    "ALTER TABLE subscribers ADD COLUMN alerts_24h_regime_count INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE subscribers ADD COLUMN alerts_24h_calls_count INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE subscribers ADD COLUMN alerts_24h_window_start TIMESTAMP",
    "ALTER TABLE subscribers ADD COLUMN calls_burn_suppressed_until TIMESTAMP",
)

# BOT-W2 C2 — Telegram bot per-user attribution via /start auth_<api_key>
# deep-link. The bot validates the api_key against signal-MCP's
# /api/bot/validate-key (internal-bypass-gated) and stores the linked tier
# here so the C3 quota gate can honor it.
W2_LINKED_MIGRATIONS = (
    "ALTER TABLE subscribers ADD COLUMN linked_api_key TEXT",
    "ALTER TABLE subscribers ADD COLUMN linked_tier TEXT",
    "ALTER TABLE subscribers ADD COLUMN linked_at TIMESTAMP",
)

# BOT-ALERT-CLEANUP-W1 (2026-05-08) — per-threshold last-fired timestamps so
# the soft 75% / urgent 90% trade-call CTAs can be throttled to once per 24h
# per threshold per user. cta.py reads these + ``_now`` to decide whether
# to render the CTA snippet; alert_engine writes via ``mark_quota_cta_fired``
# after a successful Telegram push.
ALERT_CLEANUP_MIGRATIONS = (
    "ALTER TABLE subscribers ADD COLUMN quota_75_last_fired_at TIMESTAMP",
    "ALTER TABLE subscribers ADD COLUMN quota_90_last_fired_at TIMESTAMP",
)

# BOT-ZOMBIE-W1 (2026-05-17) — mark subscribers who've blocked the bot so the
# digest/stats counts reflect reachable users only. Set by the alert engine
# when bot.send_message / send_photo raises Forbidden ("bot was blocked by
# the user"); cleared by handle_start when the subscriber sends /start
# again (i.e. they've unblocked).
ZOMBIE_MIGRATIONS = (
    "ALTER TABLE subscribers ADD COLUMN bot_blocked_at TIMESTAMP",
)

# BOT-DIGEST-LAST24H-W1 (2026-05-21) — per-alert log so the daily digest can
# report a rolling-24h window instead of the lifetime sum of
# subscribers.total_regime_alerts + total_call_alerts. The lifetime counters
# stay in place (admin /stats still reports them under a separate header),
# but the daily digest now answers "what happened yesterday" via a
# SELECT COUNT(*) ... WHERE fired_at >= datetime('now', '-1 day') filter
# against this table.
#
# Idempotent CREATE pattern: SQLite has CREATE TABLE IF NOT EXISTS so no
# try/except needed here, but we keep the ADD-COLUMN-style tuple shape for
# consistency with the rest of the wave migrations + so a later wave can
# tack on indexes via the same loop.
DIGEST_LAST24H_MIGRATIONS = (
    "CREATE TABLE IF NOT EXISTS alerts_fired ("
    "  id       INTEGER PRIMARY KEY AUTOINCREMENT,"
    "  chat_id  INTEGER NOT NULL,"
    "  kind     TEXT NOT NULL CHECK (kind IN ('regime', 'call')),"
    "  fired_at TIMESTAMP NOT NULL DEFAULT (datetime('now'))"
    ")",
    "CREATE INDEX IF NOT EXISTS idx_alerts_fired_at ON alerts_fired(fired_at)",
    "CREATE INDEX IF NOT EXISTS idx_alerts_fired_kind_at ON alerts_fired(kind, fired_at)",
)

# BOT-DIGEST-COUNT-ALL-CALLS-W1 (2026-06-25) — discriminate which delivery path wrote
# each alerts_fired row so the daily digest can break out 📈 Calls by source (watch push
# vs scanwatch digest vs on-demand scan). DEFAULT 'watch' backfills every historical row
# to the only path that ever wrote alerts_fired before this wave — no separate UPDATE.
# SQLite has no ADD COLUMN IF NOT EXISTS, so the shared _init_schema try/except (swallows
# "duplicate column name") makes this idempotent on every init.
DIGEST_SOURCE_MIGRATIONS = (
    "ALTER TABLE alerts_fired ADD COLUMN source TEXT NOT NULL DEFAULT 'watch'",
)

# Allowed alerts_fired.source values (BOT-DIGEST-COUNT-ALL-CALLS-W1). 'watch'|'scanwatch'|
# 'scan' are wired this wave; 'webhook'|'batch' are reserved for forward delivery paths
# (webhook top:N, batch tools) so they record correctly the day they ship.
# TG-CHECK-W1 CH2 (instrument contract IC1): 'check' — one delivered `/check` answer, written
# by `quota.record_call_delivered` (kind 'call') once Telegram accepted it.
ALLOWED_ALERT_SOURCES = frozenset({"watch", "scanwatch", "scan", "webhook", "batch", "check"})

# BOT-DIGEST-QUOTA-NOTICES-W1 (2026-06-15) — per-notice log for quota-exhausted
# trade-call notices, so the daily digest + admin /stats can surface a rolling
# 24h count of "BUY/SELL signals a watcher would have received but for the
# 100/mo free-quota cap". Deliberately a SEPARATE table from alerts_fired:
# alerts_fired tracks delivered signal volume (regime shifts + trade-call
# cards), whereas a quota-exhausted notice is an operator-UX nudge, not signal
# volume. Keeping it separate also freezes the alerts_fired
# CHECK(kind IN ('regime','call')) contract — no table rebuild, existing alert
# rows untouched. CREATE TABLE IF NOT EXISTS is idempotent on every init.
QUOTA_NOTICES_MIGRATIONS = (
    "CREATE TABLE IF NOT EXISTS quota_notices_fired ("
    "  id       INTEGER PRIMARY KEY AUTOINCREMENT,"
    "  chat_id  INTEGER NOT NULL,"
    "  fired_at TIMESTAMP NOT NULL DEFAULT (datetime('now'))"
    ")",
    "CREATE INDEX IF NOT EXISTS idx_quota_notices_fired_at "
    "ON quota_notices_fired(fired_at)",
)

# ACTIVATION-FUNNEL-AUDIT-W1 (2026-05-28): tracks the first non-/start command
# per subscriber for the `tg_bot_first_command` funnel stage. NULL = subscriber
# hasn't issued any non-/start command yet. Set once via
# `set_first_command_fired_at()` on the first wrapper invocation that detects
# the NULL value; never reset. Snapshot reader (scripts/funnel-snapshot.ts)
# grabs the COUNT from the alerts.log JSON-line stream rather than directly
# from this column — the column is a per-subscriber DEDUP flag for the
# `log_alert_event("tg_bot_first_command", ...)` emit, not the canonical
# count source.
ACTIVATION_FUNNEL_MIGRATIONS = (
    "ALTER TABLE subscribers ADD COLUMN first_command_fired_at TIMESTAMP",
)

# TG-BROADCAST-STACK-W1 C1 (2026-05-28): NEW tg_broadcasts ledger table for
# idempotent broadcast fanout via src/algovault_bot/broadcast.py. Per CH1
# spec: event_id PK = "<broadcast_type>:<YYYY-MM-DD>:<body_hash[:8]>";
# re-firing within the same day with the same body is suppressed at the
# iterate-start boundary; cleanup is operator-discretionary (retention is
# the ledger of WHEN + WHAT fired). Idempotent via CREATE TABLE IF NOT
# EXISTS — fresh installs and existing deployments converge cleanly.
BROADCASTS_TABLE_MIGRATIONS = (
    "CREATE TABLE IF NOT EXISTS tg_broadcasts ("
    "  event_id        TEXT PRIMARY KEY,"
    "  broadcast_type  TEXT NOT NULL,"
    "  body_hash       TEXT NOT NULL,"
    "  sent_count      INTEGER NOT NULL DEFAULT 0,"
    "  skipped_count   INTEGER NOT NULL DEFAULT 0,"
    "  failed_count    INTEGER NOT NULL DEFAULT 0,"
    "  fired_at        TIMESTAMP NOT NULL DEFAULT (datetime('now'))"
    ")",
    "CREATE INDEX IF NOT EXISTS idx_tg_broadcasts_fired_at ON tg_broadcasts(fired_at)",
    "CREATE INDEX IF NOT EXISTS idx_tg_broadcasts_type_fired ON tg_broadcasts(broadcast_type, fired_at)",
)

# TG-BROADCAST-STACK-W1 C3 (2026-05-28): paywall-at-quota dedup flags.
# Three columns track WHEN each threshold first fired DM to subscriber
# (per-month idempotency; resets via separate monthly-rollover process).
# NULL means threshold has never fired for this subscriber.
PAYWALL_HOOK_MIGRATIONS = (
    # DEAD since OPS-BOT-DEAD-SURFACE-SWEEP-W1 (2026-09-09) — `has_fired_this_month` and
    # `mark_fired` died with the composer wave, so these three columns have ZERO readers
    # anywhere outside these ALTERs. Kept, never read; dropping them on live SQLite
    # reclaims nothing and risks the file.
    "ALTER TABLE subscribers ADD COLUMN quota_hit_soft_at TIMESTAMP",
    "ALTER TABLE subscribers ADD COLUMN quota_hit_hard_at TIMESTAMP",
    "ALTER TABLE subscribers ADD COLUMN quota_hit_block_at TIMESTAMP",
)

# BOT-QUOTA-REFUSAL-SEAM-W1 (2026-08-16): the wall's own notice stamp. Completes
# the quota_<threshold>_last_fired_at family (75 / 90 existed; 100 did not, which
# is why ``mark_quota_cta_fired('100', …)`` was a silent no-op). Compared against
# ``alerts_window_start`` so the notice re-arms once per exhaustion window with no
# timer. NULL = this subscriber has never been told they hit the wall.
QUOTA_WALL_NOTICE_MIGRATIONS = (
    "ALTER TABLE subscribers ADD COLUMN quota_100_last_fired_at TIMESTAMP",
)

# PRICING-BOT-DELIVERY-METERING-W1 CH4a — the PLAN MIRROR.
#
# A paid-linked subscriber's allowance lives on signal-MCP (`quota_usage`), reachable only over
# HTTP. `evaluate_delivery` runs O(subscribers)/minute on the dispatch loop and is contractually a
# PURE LOCAL READ — so the wall cannot ask the network. These columns are a local copy of the
# server's answer, refreshed by the drainer whenever it debits or polls.
#
# They live ON `subscribers` rather than in a side table for one reason: `get_subscriber` already
# returns the whole row, so the mirror costs ZERO extra queries in the hot path.
#
# `plan_state_as_of IS NULL` means NEVER OBSERVED, which is distinct from "observed as zero" — CH5
# serves on it rather than walling, because you must never wall a paying customer on a measurement
# you could not take.
PLAN_MIRROR_MIGRATIONS = (
    "ALTER TABLE subscribers ADD COLUMN plan_used INTEGER",
    "ALTER TABLE subscribers ADD COLUMN plan_total INTEGER",          # NULL = no ceiling
    "ALTER TABLE subscribers ADD COLUMN plan_allowed INTEGER",        # 0/1
    "ALTER TABLE subscribers ADD COLUMN plan_limit_kind TEXT",        # 'monthly' | 'daily' | NULL
    "ALTER TABLE subscribers ADD COLUMN plan_period_start TEXT",      # monthly episode key
    "ALTER TABLE subscribers ADD COLUMN plan_daily_day TEXT",         # daily episode key
    "ALTER TABLE subscribers ADD COLUMN plan_next_json TEXT",         # verbatim next_plan JSON
    "ALTER TABLE subscribers ADD COLUMN plan_state_as_of TIMESTAMP",  # NULL = never observed
    "ALTER TABLE subscribers ADD COLUMN plan_state_source TEXT",      # 'debit' | 'poll'
    "ALTER TABLE subscribers ADD COLUMN plan_wall_notice_day TEXT",   # UTC date of last DAILY notice
)

# OPS-VALIDATE-KEY-INDETERMINATE-W1 CH4/CH6 — THE MIRROR CARRIES THE ENTITLEMENT STATE.
#
# The server has answered four distinct states since CH2 (ENTITLED / DUNNING / NOT_ENTITLED /
# INDETERMINATE) and the bot stored none of them, so "this subscriber is being served while
# Stripe dunns them" existed only as a log line in a file with no reader. That is exactly how
# 1,987 uncharged debits and 2,025 delivered alerts accumulated for nine days unnoticed.
#
# 🛑 NO SECOND FRESHNESS CLOCK, for the same reason `plan_tier` has none: this column is stamped
# by the EXISTING `plan_state_as_of` in the same `update_plan_mirror` write. A column with its own
# timestamp is a second clock to drift.
#
# NULL = never observed, and it MUST read as unobserved rather than as any state — a mirror
# written by a server predating CH2 carries no state, and defaulting that to ENTITLED would grant
# and to NOT_ENTITLED would revoke.
ENTITLEMENT_STATE_MIRROR_MIGRATIONS = (
    "ALTER TABLE subscribers ADD COLUMN plan_entitlement_state TEXT",
)

# OPS-BOT-LINKED-TIER-REFRESH-W1 CH2 — THE MIRROR CARRIES TIER.
#
# `linked_tier` was written once at /link and never re-read, while the server's CURRENT tier
# arrived in every entitlement response and was thrown away. Two copies of one fact, and the stale
# copy was the one every label read: chat last4 6212 upgraded to `pro` on the server, kept
# `linked_tier='starter'` in the bot, and was shown "Starter plan" on every trade-call card while
# its debits correctly charged the Pro allowance — the mirror already carried server truth for the
# FIGURES and `linked_tier` never got the same discipline.
#
# 🛑 NO SECOND FRESHNESS CLOCK. This column is stamped by the EXISTING `plan_state_as_of` /
# `plan_state_source`, because one `as_of` for the whole mirror row cannot disagree with itself
# about how fresh a single response was, and two of them eventually would.
#
# NULL = UNOBSERVED, which is distinct from "observed as free". `quota.effective_tier` falls back
# to `linked_tier` on NULL or stale, so the floor of this change is exactly the prior behaviour.
LINKED_TIER_MIRROR_MIGRATIONS = (
    "ALTER TABLE subscribers ADD COLUMN plan_tier TEXT",  # NULL = unobserved
)

# OPS-BOT-LINKED-TIER-REFRESH-W1 CH3 — THE LINK GETS A LIFECYCLE.
#
# Until now a link had creation and no other state: nothing ever re-asked the server, so a
# revoked key kept paid treatment forever. Chat last4 9937 has been in exactly that state
# since 2026-05-08 — `linked_tier='starter'`, `validate-key` answering 404 — and because
# `linked_tier in PAID_TIERS` makes `consume_quota` a no-op, the bot-side 100/mo wall never
# applied to them. Revenue leakage with no detector.
#
# The counter measures SUSTAINED DETERMINED INVALIDITY and nothing else:
#   `link_invalid_streak`  consecutive determined-INVALID observations. ANY `VALID` or
#                          `INDETERMINATE` resets it to 0.
#   `link_invalid_since`   when the CURRENT streak began. NULL whenever the streak is 0.
#   `link_downgrade_notice_at`  the episode stamp for 3d's notice — one per downgrade.
#
# 🛑 `link_invalid_streak` IS NOT A TIMER. The grace window is measured from
# `link_invalid_since`, not from the count, because the drain cadence is 10 fires/hour with
# a 16-minute gap at the top of the hour — a count would silently mean different amounts of
# wall-clock depending on where in the hour the streak started.
LINK_LIFECYCLE_MIGRATIONS = (
    "ALTER TABLE subscribers ADD COLUMN link_invalid_since TIMESTAMP",
    "ALTER TABLE subscribers ADD COLUMN link_invalid_streak INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE subscribers ADD COLUMN link_downgrade_notice_at TIMESTAMP",
)

# GROWTH-TG-QUOTA-PARITY-W1 CH2 (2026-08-27) — the DAILY free meter + the LADDER MIRROR.
#
# A NEW tuple, never an edit to an existing one: the tuples above are applied to live databases
# and editing one changes what a replayed migration means on a box that already ran it.
#
# ── The three subscriber columns (2c) ────────────────────────────────────────────────────────
# The free lane metered MONTHLY only. It now meters monthly AND daily, and a call is refused when
# EITHER is exhausted — two real caps, not a cap and a sub-limit.
#   `alerts_day_count`      alerts delivered in the CURRENT UTC day
#   `alerts_day`            that day's UTC key, 'YYYY-MM-DD'. A mismatch IS the roll signal, so
#                           there is no reset job and no timer — the same self-cleaning shape the
#                           paid lane's `plan_daily_day` already uses.
#   `quota_day_notice_day`  UTC date of the last DAILY-wall notice.
#
# 🛑 `quota_day_notice_day` MUST NOT be collapsed into `quota_100_last_fired_at`. The monthly stamp
# is scoped to a 30-day window; the daily wall re-arms every UTC day. Reusing it would announce the
# daily wall at most ONCE EVER — the user hits it again on day 2 and hears nothing, which is the
# silent-refusal population BOT-QUOTA-REFUSAL-SEAM-W1 found refused ~10,000 times.
#
# ── The ladder mirror (2a + 3b-2) ────────────────────────────────────────────────────────────
# A single row holding signal-MCP's published ladder, refreshed by the EXISTING entitlement drain.
# It carries the free rung AND the starter rung because BOTH are hand-typed in shipped copy today
# and both arrive in the SAME response — one read, one table, one fallback path. Shipping the free
# rung now and widening for the price later would be two migrations for one need.
#
# `CHECK (id = 1)` is the single-row guard. Without it a retried write can mint a second row and
# the read silently becomes ordering-dependent — a load-bearing property rented from SQLite's row
# order, which is exactly what `build-and-runtime.md` forbids.
# GROWTH-TG-QUOTA-PARITY-W1 FOLLOW-UP (2026-08-27) — WHICH WALL FIRED.
#
# 🛑 WITHOUT THIS COLUMN THE DAILY CAP IS UNMEASURABLE, and the +30d impact wave
# (`GROWTH-TG-DAILY-CAP-IMPACT-W1`) cannot answer its own question.
#
# The reason is a censoring effect, not an oversight in the analysis:
#   • CH0/P5 measured "does the daily cap bind?" from `alerts_fired` — max 74 alerts/UTC-day
#     over 298 free chat-days, zero days above 100.
#   • `record_call_delivered` writes `alerts_fired` ONLY on the delivered path, AFTER the quota
#     gate allows. A REFUSED alert never lands a row.
#   • So the moment the 100/day cap ships, `alerts_fired` is capped at 100/day BY CONSTRUCTION.
#     Re-running the exact CH0 query at +30d returns the same frozen pre-cap rows whether the
#     cap bound zero times or five hundred — a confident ZERO from an instrument structurally
#     incapable of seeing the thing (`verification-gates.md`, the OPS-CF-ORIGIN-LOCK-W1 sign).
#
# `quota_notices_fired` is the one table the REFUSAL path writes. It carried
# `(id, chat_id, fired_at)` and could not tell a monthly wall from a daily one. `limit_kind`
# makes it the durable per-episode record the impact wave needs.
#
# NULL is honest and expected: every row written before this migration predates the daily cap
# and is therefore monthly by construction. Backfilling them to 'monthly' would be inventing
# a measurement nobody took — an absent value is not a zero.
QUOTA_NOTICE_LIMIT_KIND_MIGRATIONS = (
    "ALTER TABLE quota_notices_fired ADD COLUMN limit_kind TEXT",
)

# OPS-BOT-DISPATCH-LATENCY-W1 CH1 — BOUNDED RETRY FOR A FAILED FETCH.
#
# `update_watch_after_fetch` sat at function-body indent in `process_one_row`, OUTSIDE both
# `except McpError` blocks, so a failed MCP call still stamped `last_fetched_at` and advanced
# the dispatch bucket. `is_due` is a strict bucket comparison, so that bar's alert was never
# retried and never delivered — silently, with only a `warning` line. Measured: 150 MCP
# failures over the 40-day journal, and on a 4h row one of them costs a 4-hour blind spot.
#
# Simply NOT stamping is the wrong fix and would have been worse: the row then stays due on
# EVERY tick for the rest of its bucket — up to 240 retries on a 4h row against the venue and
# the quota meter. So the stamp is SPLIT instead:
#   - what we LEARNED (last_verdict / streak / regime_last_seen) persists either way; the
#     regime lane's own comment already establishes that flap-suppression state must survive
#     a non-delivery, and a failed fetch is the same case.
#   - whether the bucket was SERVICED is now conditional, bounded by this counter.
FETCH_RETRY_MIGRATIONS = (
    "ALTER TABLE watchlists ADD COLUMN fetch_fail_streak INTEGER NOT NULL DEFAULT 0",
)

# Attempts per bucket before the row gives up and lets the bucket advance. 3 is one original
# plus two retries, i.e. ~2 extra minutes of recovery on the 60s tick — comfortably inside the
# shortest schedulable timeframe (3m; 1m is excluded from PUSH_TIMEFRAMES) so a retry can never
# leak into the following bar even at the fastest cadence.
MAX_FETCH_ATTEMPTS_PER_BUCKET: Final = 3

# OPS-CLOSEDBAR-DISPATCH-OFFSET-INCIDENT-W2 R1 — THE DISPATCHER'S OWN ACCOUNT OF EACH TICK.
#
# Only the producer knows why a due row was serviced on the tick it was, or not at all: a budget
# or deadline deferral, a bounded fetch retry, an exception, an exhausted owner, a first fetch.
# Until this table every one of those left at most a count, so the liveness guard had to
# re-derive the schedule in bash and guess — and it paged designed recovery as a fault every time
# the producer gained a behaviour the copy did not have (six fix commits to that copy, then the
# 2026-10-07 page: a 4h-boundary budget deferral read as "the offset value is wrong").
#
# ONE row per (row, bucket, disposition); `n` counts the ticks that disposition held. The
# disposition set is CLOSED and enforced twice from ONE list: the `Disposition` Literal below
# and the SQL CHECK generated from it. ⚠ SQLite cannot ALTER a CHECK: a new member needs a
# table-rebuild migration, or every write of it fails the CHECK on an EXISTING database and the
# tick logs `dispatch_ledger_write_failed` (noise, never silence — R11).
Disposition = Literal[
    "serviced",
    "serviced_first",
    "fetch_failed",
    "gave_up",
    "errored",
    "deferred_budget",
    "deferred_deadline",
    "skipped_exhausted",
]
DISPOSITIONS: Final[tuple[str, ...]] = get_args(Disposition)
# The three that write `watchlists.last_fetched_at`; `fired_epoch` is that stamp.
STAMPING_DISPOSITIONS: Final[frozenset[str]] = frozenset(
    {"serviced", "serviced_first", "gave_up"}
)
# Eight days: the auditor's longest lookback is three serviced 1d buckets plus realignment.
DISPATCH_LEDGER_RETENTION_SECONDS: Final = 8 * 86_400

DISPATCH_LEDGER_MIGRATIONS = (
    "CREATE TABLE IF NOT EXISTS dispatch_ledger ("
    "  chat_id      INTEGER NOT NULL,"
    "  coin         TEXT    NOT NULL,"
    "  timeframe    TEXT    NOT NULL,"
    "  exchange     TEXT    NOT NULL,"
    "  bucket_epoch INTEGER NOT NULL,"
    "  disposition  TEXT    NOT NULL CHECK (disposition IN ("
    + ",".join(f"'{d}'" for d in DISPOSITIONS)
    + ")),"
    "  due_epoch    INTEGER NOT NULL,"
    "  first_tick   INTEGER NOT NULL,"
    "  last_tick    INTEGER NOT NULL,"
    "  n            INTEGER NOT NULL DEFAULT 1,"
    "  fired_epoch  INTEGER,"
    "  PRIMARY KEY (chat_id, coin, timeframe, exchange, bucket_epoch, disposition)"
    ")",
    "CREATE INDEX IF NOT EXISTS idx_dispatch_ledger_tf_bucket"
    " ON dispatch_ledger(timeframe, bucket_epoch)",
    "CREATE INDEX IF NOT EXISTS idx_dispatch_ledger_bucket ON dispatch_ledger(bucket_epoch)",
)

# A repeat of the same disposition in the same bucket is a further TICK of it, never a second
# row: `n` advances, `last_tick` moves, `fired_epoch` keeps the first stamp it was given.
_DISPATCH_LEDGER_UPSERT = (
    "INSERT INTO dispatch_ledger (chat_id, coin, timeframe, exchange, bucket_epoch, disposition,"
    " due_epoch, first_tick, last_tick, n, fired_epoch)"
    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)"
    " ON CONFLICT(chat_id, coin, timeframe, exchange, bucket_epoch, disposition) DO UPDATE SET"
    " n = n + 1, last_tick = excluded.last_tick,"
    " fired_epoch = COALESCE(excluded.fired_epoch, fired_epoch)"
)

# GROWTH-TG-FREE-ALLOWANCE-W1 (2026-10-09) — the free allowance a 30-day window OPENED with.
#
# NULLABLE on purpose: NULL means "no stamp" and the reader serves the live ladder, so a row the
# old code wrote is never misread as a zero cap. Written in three places, all in this module or
# its one reader: stamped by `consume_quota_atomic` in the same statement that opens the window,
# cleared by the roll in `quota.get_quota_state`, and back-filled for every open, unstamped window
# by `upsert_free_tier_ladder` in the same transaction that moves the mirror. The reader serves
# max(stamp, live) while the window is open (`quota.effective_free_total`).
FREE_ALLOWANCE_WINDOW_MIGRATIONS = (
    "ALTER TABLE subscribers ADD COLUMN alerts_window_cap INTEGER",
)

# PRICING-PREPAID-FIRST-BOT-W1 — the mirror carries the published `lead_interval`: the paid period
# signal-MCP's own pages offer first ('6month' or 'month'), which the plan picker follows.
#
# NULLABLE and unconstrained on purpose, the same terms as PLAN_PICKER_MIGRATIONS: NULL means "the
# server did not say" (an older server, or a value the parser refused), and `quota.resolve_ladder`
# serves the pinned `LEAD_INTERVAL` for NULL or for any value outside `BillingInterval`. No CHECK:
# a constraint violation would raise inside the drain's ladder upsert, and a lead period we cannot
# read must never cost the free rung beside it. Old code never names the column, so it ignores it.
LEAD_INTERVAL_MIGRATIONS = (
    "ALTER TABLE free_tier_ladder ADD COLUMN lead_interval TEXT",
)

# TG-BLOCK-MOMENTS-W1 CH1 — THE MOMENT TELEGRAM REPORTS A BLOCK OR AN UNBLOCK.
#
# The block stamp on `subscribers` (written by `mark_subscriber_blocked`) is DETECTION time: a later
# send's `Forbidden` stamps it, and every later `Forbidden` stamps it again, so no read can tie a
# block to what came before it. Telegram
# reports the moment itself — in a private chat the bot receives `my_chat_member` only on a block
# (`kicked`) or an unblock (`kicked` → `member`). One row per reported event, written by
# `chat_member.py`, whose `block_context()` is the ONE derivation of every context column.
#
# A NEW table, never a column on `subscribers` and never a second writer of the detection stamp:
# the two series answer different questions and are never summed or compared in one figure.
#   `update_id` UNIQUE   Telegram's own identity for the update — a redelivery inserts nothing.
#   `event_at`           the update's `date`, in this bot's `YYYY-MM-DD HH:MM:SS` UTC form, so it
#                        orders with `alerts_fired.fired_at`. Every context column reads rows at or
#                        before it (through julianday(): the ledgers hold two stamp forms).
#   `last_delivery_*`    newest of `alerts_fired` (`alert:<kind>:<source>`), `notice_ledger` sent
#                        (`notice:<kind>`) and `quota_notices_fired` (`quota_notice:<limit_kind>`).
#                        NULL = never delivered.
#
# Additive and LAST; nothing existing is touched. Down (recorded, never run by a wave):
# revert the code, then `DROP TABLE IF EXISTS chat_member_events`.
CHAT_MEMBER_EVENTS_MIGRATIONS = (
    "CREATE TABLE IF NOT EXISTS chat_member_events ("
    "  id                 INTEGER PRIMARY KEY AUTOINCREMENT,"
    "  update_id          INTEGER UNIQUE NOT NULL,"
    "  chat_id            INTEGER NOT NULL,"
    "  event              TEXT CHECK (event IN ('blocked', 'unblocked')),"
    "  old_status         TEXT NOT NULL,"
    "  new_status         TEXT NOT NULL,"
    "  event_at           TIMESTAMP NOT NULL,"
    "  recorded_at        TIMESTAMP DEFAULT (datetime('now')),"
    "  last_delivery_kind TEXT,"
    "  last_delivery_at   TIMESTAMP,"
    "  hours_since_start  REAL,"
    "  ever_configured    INTEGER CHECK (ever_configured IN (0, 1)),"
    "  ever_walled        INTEGER CHECK (ever_walled IN (0, 1)),"
    "  lifetime_delivered INTEGER NOT NULL"
    ")",
    "CREATE INDEX IF NOT EXISTS idx_chat_member_events_event_at"
    " ON chat_member_events(event, event_at)",
)

# TG-STOP-PAUSE-W1 CH1 — `/stop` PAUSES EVERY MESSAGE THE BOT SENDS ON ITS OWN.
#
# `paused_at` is the moment the chat sent `/stop`; NULL means not paused. Its one reader that
# DECIDES is `outbound.py`, the seam every push leaves through: a paused chat's push is refused
# there (returns False, logs, never raises), so no lane can forget it. `/start` and the Resume
# button clear it. Watches, scan watches and every other column are untouched by a pause —
# "your watches are kept" is a property of this column being the only thing `/stop` writes.
#
# One nullable column, additive and LAST; old code ignores it. Down (recorded, never run by a
# wave): revert the code. The column may stay — nothing older reads it.
PAUSE_MIGRATIONS = (
    "ALTER TABLE subscribers ADD COLUMN paused_at TIMESTAMP",
)

# TG-WATCH-DEDUP-W1 — the last BUY/SELL this watch DELIVERED and the confidence it showed. NULL =
# nothing to repeat, so the next BUY/SELL is sent. `alert_engine.is_repeat_call` is the only reader.
WATCH_LAST_CALL_MIGRATIONS = (
    "ALTER TABLE watchlists ADD COLUMN last_sent_call TEXT",
    "ALTER TABLE watchlists ADD COLUMN last_sent_confidence INTEGER",
)

#: `hours_since_start` buckets over BLOCKED rows, disjoint: [<1 h), [1, 24 h), [24, 168 h),
#: [≥ 168 h), and no subscriber row at the moment.
HOURS_SINCE_START_BUCKETS: Final = ("lt_1h", "lt_24h", "lt_168h", "ge_168h", "null")


class ChatMemberSummary(NamedTuple):
    """Aggregates over `chat_member_events` rows with `event_at` at or after a bound.

    THE one derivation the operator digest line and `block_audit` both read (TG-BLOCK-MOMENTS-W1),
    so the two can never define "a delivery in the 24 h before" differently. Every field but
    `unblocked` is over BLOCKED rows. Counts only — never an id."""

    blocked: int
    unblocked: int
    never_configured: int
    walled: int
    delivery_24h_before: int
    hours_since_start: dict[str, int]

    @classmethod
    def empty(cls) -> "ChatMemberSummary":
        return cls(0, 0, 0, 0, 0, {k: 0 for k in HOURS_SINCE_START_BUCKETS})


# `last_delivery_at` is bounded at or before `event_at` when the row is written, so "in the 24 h
# before" needs only the lower bound. julianday() on both: the bound comes in either stamp form.
_CHAT_MEMBER_SUMMARY_SQL: Final = (
    "SELECT"
    " COALESCE(SUM(event = 'blocked'), 0),"
    " COALESCE(SUM(event = 'unblocked'), 0),"
    " COALESCE(SUM(event = 'blocked' AND ever_configured = 0), 0),"
    " COALESCE(SUM(event = 'blocked' AND ever_walled = 1), 0),"
    " COALESCE(SUM(event = 'blocked' AND last_delivery_at IS NOT NULL"
    "   AND julianday(event_at) - julianday(last_delivery_at) <= 1.0), 0),"
    " COALESCE(SUM(event = 'blocked' AND hours_since_start < 1), 0),"
    " COALESCE(SUM(event = 'blocked' AND hours_since_start >= 1 AND hours_since_start < 24), 0),"
    " COALESCE(SUM(event = 'blocked' AND hours_since_start >= 24 AND hours_since_start < 168), 0),"
    " COALESCE(SUM(event = 'blocked' AND hours_since_start >= 168), 0),"
    " COALESCE(SUM(event = 'blocked' AND hours_since_start IS NULL), 0)"
    " FROM chat_member_events WHERE julianday(event_at) >= julianday(?)"
)


def summarize_chat_member_events(
    conn: sqlite3.Connection | sqlite3.Cursor, since: str
) -> ChatMemberSummary:
    """`ChatMemberSummary` for rows with `event_at` ≥ `since` (any SQLite time form).

    Takes a bare connection so the read-only auditor can call it without `Database` (whose init
    writes). Raises `sqlite3.OperationalError` when the table is absent — each caller decides
    what an absent table means."""
    row = conn.execute(_CHAT_MEMBER_SUMMARY_SQL, (since,)).fetchone()
    n = [int(v) for v in tuple(row)]
    return ChatMemberSummary(
        blocked=n[0],
        unblocked=n[1],
        never_configured=n[2],
        walled=n[3],
        delivery_24h_before=n[4],
        hours_since_start=dict(zip(HOURS_SINCE_START_BUCKETS, n[5:10])),
    )

class LadderWindowStamp(NamedTuple):
    """What `upsert_free_tier_ladder` stamped before it moved the mirror (GROWTH-TG-FREE-ALLOWANCE-W1).

    `cap` is the allowance the open windows were stamped with — the mirror's value BEFORE the
    write — or None when there was no mirror row to stamp from. `expected` counts the open,
    unstamped windows and `stamped` the rows the UPDATE changed, both inside one transaction.
    """

    cap: int | None
    expected: int
    stamped: int


QUOTA_PARITY_MIGRATIONS = (
    "ALTER TABLE subscribers ADD COLUMN alerts_day_count INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE subscribers ADD COLUMN alerts_day TEXT",
    "ALTER TABLE subscribers ADD COLUMN quota_day_notice_day TEXT",
    "CREATE TABLE IF NOT EXISTS free_tier_ladder ("
    "  id                    INTEGER PRIMARY KEY CHECK (id = 1),"
    "  free_monthly          INTEGER,"
    "  free_daily            INTEGER,"
    "  starter_price_usd     REAL,"
    "  starter_monthly_calls INTEGER,"
    "  fetched_at            TIMESTAMP"
    ")",
)

# GROWTH-TG-STARS-DEMAND-PROBE-W1 R1 — the demand ledger.
#
# ONE ROW PER (kind, chat_id), never one per tap. The product is "how many DISTINCT people want
# this", and a row-per-tap table answers a different question badly: it lets one enthusiastic user
# look like ten, which is precisely the failure mode a demand probe exists to avoid.
#
# 🛑 `kind` IS THE EXTENSION POINT. A second probe — a Gram wallet rail, a Team plan, an annual
# term — is one more `kind` value and ZERO schema. Do not add a `stars_interest` table; that is how
# the third probe ends up with three shapes and no shared reader.
#
# `campaign` is nullable ON PURPOSE: it records WHICH money surface the tap came from (the picker
# under /upgrade vs the one stapled to a quota wall), which is a nice-to-have. The COUNT is the
# product, so a payload that cannot carry a campaign must still record the interest.
#: The `kind` this wave writes. A CONSTANT because three modules read it (the handler that
#: writes, the digest that counts, the tests that pin) and a fourth — the deferred checkout
#: wave — will read it to find its own demand. Three string literals of one value is how the
#: fourth ends up counting a `kind` nothing writes.
STARS_INTEREST_KIND: Final = "stars_checkout"

INTEREST_EVENTS_MIGRATIONS = (
    "CREATE TABLE IF NOT EXISTS interest_events ("
    "  kind      TEXT NOT NULL,"
    "  chat_id   INTEGER NOT NULL,"
    "  campaign  TEXT,"
    "  first_at  TIMESTAMP NOT NULL,"
    "  last_at   TIMESTAMP NOT NULL,"
    "  taps      INTEGER NOT NULL DEFAULT 1,"
    "  PRIMARY KEY (kind, chat_id)"
    ")",
)

# GROWTH-TG-NOTICE-COMPOSER-AND-WALL-CADENCE-W1-V2 CH2 R7 — the notice ledger.
#
# WHY A TABLE AND NOT AN ELEVENTH COLUMN STAMP. `subscribers` already carries ten single-purpose
# stamps (`quota_100_last_fired_at`, `quota_day_notice_day`, `plan_wall_notice_day`, …), each
# hard-coding exactly one notice kind. A cadence adds a kind per touch, so that shape means a
# migration every time the cadence grows — and the wave's whole point is that a fourth touch, a
# paid-lane cadence or a re-engagement should be a TUPLE in `WALL_FOLLOWUPS`, not a scheduler
# and not a schema change.
#
# The shape is a PROJECTION of two that already work here rather than a third invention: the
# `(kind, chat_id)` composite PK and single-statement upsert of `interest_events` above, and the
# `sent_at`-terminal-stamp discipline of `entitlement_outbox`.
#
# `episode_key` is `alerts_window_start` — the SAME quantity `QuotaState.window_start` parses,
# so the ledger key and the candidate filter cannot disagree about which episode a chat is in.
# When the 30-day window rolls, the key changes and the cadence legitimately re-arms.
#
# `status` is CHECK-constrained to two values on purpose. 'superseded' is not a failure: it
# records that an EARLIER touch was due at the same moment as a later one and was deliberately
# not sent, so the ledger can distinguish "we chose not to" from "we never got there".
NOTICE_LEDGER_MIGRATIONS = (
    "CREATE TABLE IF NOT EXISTS notice_ledger ("
    "  chat_id     INTEGER NOT NULL,"
    "  kind        TEXT NOT NULL,"
    "  episode_key TEXT NOT NULL,"
    "  status      TEXT NOT NULL CHECK (status IN ('sent','superseded')),"
    "  campaign    TEXT,"
    "  sent_at     TIMESTAMP NOT NULL,"
    "  PRIMARY KEY (chat_id, kind, episode_key)"
    ")",
)

# GROWTH-TG-PLAN-PICKER-W1 R2 — the mirror widens from the free + starter rungs to the whole
# four-SKU ladder the plan picker renders (starter/pro x month/6month, plus both daily caps).
#
# ALL NULLABLE, deliberately. A drain that runs against a signal-MCP which has not yet deployed
# `price_usd_6month` writes NULL here, and `quota.resolve_ladder` reads NULL as "absent" and
# serves its pinned constant. That is what makes the deploy ORDER of the two repos free rather
# than lockstep — and a NOT NULL column without a default would take the serving path down for
# the whole window between the two deploys.
#
# A separate tuple rather than more lines in QUOTA_PARITY_MIGRATIONS: these run against a table
# the previous tuple CREATES, so the ordering is a real dependency, and a tuple named for its
# wave is how the next reader can tell which columns arrived together.
PLAN_PICKER_MIGRATIONS = (
    "ALTER TABLE free_tier_ladder ADD COLUMN starter_daily_calls INTEGER",
    "ALTER TABLE free_tier_ladder ADD COLUMN starter_price_usd_6month REAL",
    "ALTER TABLE free_tier_ladder ADD COLUMN pro_price_usd REAL",
    "ALTER TABLE free_tier_ladder ADD COLUMN pro_monthly_calls INTEGER",
    "ALTER TABLE free_tier_ladder ADD COLUMN pro_daily_calls INTEGER",
    "ALTER TABLE free_tier_ladder ADD COLUMN pro_price_usd_6month REAL",
)

# PRICING-BOT-DELIVERY-METERING-W1 CH4a — the DEBIT OUTBOX.
#
# A delivery must never be blocked, delayed or lost by a metering call. The recorder enqueues here
# (local SQLite, same autocommitting path as the alerts_fired INSERT it sits beside — it cannot
# fail the delivery), and a cron drainer POSTs to the server out of band.
#
# 🛑 `api_key` is deliberately NOT a column. The drainer reads `subscribers.linked_api_key` at SEND
# time. A key copied into a queue row would survive an unlink and charge a revoked key — the row
# stores `chat_id`, an identity to resolve, never a credential to replay.
#
# `idem_key` is UNIQUE: it is `bot:<chat_id>:<alerts_fired.id>`, so the delivery ledger IS the
# idempotency source. No clock, no UUID, no counter.
ENTITLEMENT_OUTBOX_MIGRATIONS = (
    """CREATE TABLE IF NOT EXISTS entitlement_outbox (
      id         INTEGER PRIMARY KEY AUTOINCREMENT,
      idem_key   TEXT NOT NULL UNIQUE,
      chat_id    INTEGER NOT NULL,
      channel    TEXT NOT NULL,
      kind       TEXT NOT NULL CHECK (kind IN ('regime','call')),
      units      INTEGER NOT NULL,
      created_at TIMESTAMP NOT NULL DEFAULT (datetime('now')),
      sent_at    TIMESTAMP,
      attempts   INTEGER NOT NULL DEFAULT 0,
      last_error TEXT
    )""",
    "CREATE INDEX IF NOT EXISTS idx_entitlement_outbox_pending ON entitlement_outbox(sent_at, id)",
)

# TG-BROADCAST-STACK-W1 C4 (2026-05-28): viral /unlock_premium_alerts state
# machine. unlock_status enum: 'not_started' | 'pending_x_screenshot' |
# 'pending_npm_call' | 'verified' | 'expired'. unlock_method: 'x_follow'
# | 'npm_install'. NULL on all 4 columns until first /unlock attempt.
UNLOCK_STATE_MIGRATIONS = (
    # DEAD since OPS-BOT-DEAD-SURFACE-SWEEP-W1 (2026-09-09) — the /unlock_premium_alerts
    # grant was retired with 0 rows ever written. Columns and table kept, never read;
    # dropping them on live SQLite reclaims nothing and risks the file.
    # The FIFTH statement in this tuple (`referral_code`) is LIVE and NOT covered by the
    # note above — it is read by handlers.py + referral_drain.py. That is why this comment
    # sits above the four unlock ALTERs and never above the tuple as a whole.
    "ALTER TABLE subscribers ADD COLUMN unlock_status TEXT",
    "ALTER TABLE subscribers ADD COLUMN unlock_verified_at TIMESTAMP",
    "ALTER TABLE subscribers ADD COLUMN unlock_method TEXT",
    "ALTER TABLE subscribers ADD COLUMN unlock_screenshot_path TEXT",
    # REFERRAL-PARITY-NOTIFS-W1 / C2: cache the engine's referral CODE for this
    # chat (set when the user runs /referral) so the notification drain can map a
    # pending TG row (keyed by code) → chat_id locally — no engine chat_id, no
    # cross-repo HMAC.
    "ALTER TABLE subscribers ADD COLUMN referral_code TEXT",
)

# TG-BROADCAST-STACK-W1 C4 (2026-05-28): NEW tg_pro_grants table — separate
# from real Stripe Pro tier (this is a 30-day GRANT not a CHARGE).
# chat_id PK = one active grant per subscriber at a time; insert-or-replace
# semantics on re-grant (e.g. extended via another verified action).
PRO_GRANTS_TABLE_MIGRATIONS = (
    # DEAD since OPS-BOT-DEAD-SURFACE-SWEEP-W1 (2026-09-09) — the /unlock_premium_alerts
    # grant was retired with 0 rows ever written. Columns and table kept, never read;
    # dropping them on live SQLite reclaims nothing and risks the file.
    "CREATE TABLE IF NOT EXISTS tg_pro_grants ("
    "  chat_id     INTEGER PRIMARY KEY,"
    "  granted_at  TIMESTAMP NOT NULL DEFAULT (datetime('now')),"
    "  expires_at  TIMESTAMP NOT NULL,"
    "  method      TEXT NOT NULL"
    ")",
    "CREATE INDEX IF NOT EXISTS idx_tg_pro_grants_expires_at ON tg_pro_grants(expires_at)",
)

# TG-BROADCAST-STACK-W1 C6 (2026-05-28): npm-install verification tracking.
# npm_unlock_session_id = UUIDv4 generated by bot when subscriber taps the
# [Install] inline button. npm_unlock_detected_at = when scripts/check-npm-
# unlocks.py first detected a matching funnel_events row.
NPM_UNLOCK_MIGRATIONS = (
    # DEAD since OPS-BOT-DEAD-SURFACE-SWEEP-W1 (2026-09-09) — the /unlock_premium_alerts
    # grant was retired with 0 rows ever written. Columns and table kept, never read;
    # dropping them on live SQLite reclaims nothing and risks the file.
    "ALTER TABLE subscribers ADD COLUMN npm_unlock_session_id TEXT",
    "ALTER TABLE subscribers ADD COLUMN npm_unlock_detected_at TIMESTAMP",
)

# FEATURE-PARITY-CHANNELS-W1 CH4 (2026-06-08): scheduled scan-digest subscriptions —
# the TG-bot twin of the webhook scan_digest. One row per (chat, top_n, tf, exchange)
# scan filter; `cadence` is timeframe-derived by default (floor 1h); `last_fired_bucket`
# is the epoch of the last cadence bucket pushed → at most one digest per bucket.
# SCAN-RANKBY-W1 (2026-06-27): `rank_by` is part of the watch IDENTITY — a chat can
# hold both an `oi` and an `nfr` standing scan for the same (top_n,tf,exchange), so it
# joins the PRIMARY KEY. Fresh DBs get this shape directly; EXISTING DBs are migrated
# by the row-preserving table-recreate in `_migrate_scan_watches_rank_by` (idempotent).
SCAN_WATCHES_CREATE_SQL = (
    "CREATE TABLE IF NOT EXISTS scan_watches ("
    "  chat_id           INTEGER NOT NULL,"
    "  top_n             INTEGER NOT NULL DEFAULT 20,"
    "  timeframe         TEXT NOT NULL DEFAULT '15m',"
    "  exchange          TEXT NOT NULL DEFAULT 'BINANCE',"
    "  cadence           TEXT NOT NULL DEFAULT '1h' CHECK (cadence IN ('1h','4h','1d')),"
    "  last_fired_bucket INTEGER NOT NULL DEFAULT 0,"
    "  added_at          TIMESTAMP NOT NULL DEFAULT (datetime('now')),"
    "  rank_by           TEXT NOT NULL DEFAULT 'oi',"
    "  PRIMARY KEY (chat_id, top_n, timeframe, exchange, rank_by),"
    "  FOREIGN KEY (chat_id) REFERENCES subscribers(chat_id) ON DELETE CASCADE"
    ")"
)
SCAN_WATCHES_TABLE_MIGRATIONS = (
    SCAN_WATCHES_CREATE_SQL,
    "CREATE INDEX IF NOT EXISTS idx_scan_watches_chat ON scan_watches(chat_id)",
)

# TG-WATCH-ADOPTION-BROADCAST-W1 (2026-06-19): one-time first-watch onboarding
# nudge dedup flag. NULL = the 0-watch onboarding nudge has never been sent to
# this subscriber; an ISO timestamp = it fired once (never re-send — anti-spam).
# Set via ``mark_first_watch_nudge_sent``; the 0-engagement segment query
# (``list_zero_engagement_unnudged``) excludes any row where this is non-NULL.
FIRST_WATCH_NUDGE_MIGRATIONS = (
    "ALTER TABLE subscribers ADD COLUMN first_watch_nudge_sent_at TIMESTAMP",
)

# TG-REFERRAL-W1 (C2): bot-side referee bonus-call pool. A user referred via a
# ?start=ref_<CODE> deep link gets +N here (N = the engine's SoT bonus_calls);
# consume_quota draws it AFTER the monthly free 100 (quota.py). Persistent —
# NOT reset on the 30-day window roll (mirrors the server's referral_bonus pool).
REFERRAL_BONUS_MIGRATIONS = (
    "ALTER TABLE subscribers ADD COLUMN referral_bonus_remaining INTEGER NOT NULL DEFAULT 0",
)

# TG-REFERRAL-W1 (C3): value-moment referral-nudge throttle (≤1 per 7d per user;
# enforced in cta.referral_nudge_text). NULL until the first nudge fires.
REFERRAL_NUDGE_MIGRATIONS = (
    "ALTER TABLE subscribers ADD COLUMN referral_nudge_last_at TIMESTAMP",
)

# TG-SCANWATCH-TF-CADENCE-W1 (2026-07-09): per-scanwatch "last-sent signature" for content
# dedup — a stable hash of the last-delivered actionable (coin:call) set. NULL = never sent.
# With TF-based re-scan cadence a persistent BUY would re-send each TF-bucket; comparing this
# sig makes the digest fire ONLY on a NEW/changed set (all-HOLD resets it to ''). Additive
# ADD COLUMN (no CHECK, no table-rebuild) — idempotent via the _init_schema try/except loop.
SCANWATCH_SIG_MIGRATIONS = (
    "ALTER TABLE scan_watches ADD COLUMN last_sent_sig TEXT",
)

# GROWTH-TG-CHANNEL-ACQUISITION-W1 (CH1): first-touch acquisition channel for a
# subscriber, set from a ``?start=src_<channel>`` deep link. NULL = joined before
# this wave, or via an untagged link — absence is absence, never a synthetic value.
#
# WHY THIS AND NOT signup_attribution: a /start payload arrives THROUGH Telegram, so
# the chat_id is authenticated by construction. The funnel's `utm_source` is a query
# string on a public URL — Step 0 measured 21 rows (12 tg_bot + 9 direct) minted by a
# single Baidu crawler replaying a discovered signup link, which is what produced the
# false "tg_bot converts 7.69%". This column is the trustworthy side of that pair.
#
# Additive ADD COLUMN (no CHECK, no table-rebuild) — idempotent via the _init_schema
# try/except loop, because SQLite has no ADD COLUMN IF NOT EXISTS.
ACQUISITION_SOURCE_MIGRATIONS = (
    "ALTER TABLE subscribers ADD COLUMN acquisition_source TEXT",
)

# Recorded when a payload carries a source we do not recognise. Default-DENY: an
# unknown tag is never trusted into a channel metric, but it is also never dropped —
# the count of `unknown` IS the attribution-coverage ceiling CH4 has to report.
UNKNOWN_ACQUISITION_SOURCE: Final = "unknown"

# The closed acquisition-channel vocabulary (mirrors adoption._VALID_SOURCES).
# Adding a channel = adding a row here; nothing else changes. Slugs are
# lowercase [a-z0-9_] and MUST NOT contain '-', which is the composite separator
# in the deep-link grammar (see handlers.parse_start_payload).
ACQUISITION_CHANNELS: Final = frozenset(
    {
        "x",             # X/Twitter posts + replies
        "devto",         # dev.to articles (canonical announcement channel)
        "github",        # repo READMEs / releases / issues
        "npm",           # npm package page
        "geo",           # AI-engine / GEO answer surfaces
        "awesome_list",  # crypto-vertical awesome-list entries
        "referral_card", # the in-bot referral share card
        "landing",       # algovault.com landing + docs
        "partner",       # partner / integration placements
    }
)


def normalize_acquisition_source(raw: str | None) -> str:
    """Default-deny a raw deep-link channel tag to a storable value.

    Anything not in ``ACQUISITION_CHANNELS`` becomes ``unknown`` — never the raw
    string, so a crafted payload cannot invent a channel in the readout. Returns
    ``unknown`` (not None) for empty/garbage: the user DID arrive via a tagged
    link we could not read, and that is a different fact from "no tag at all".
    """
    if not raw:
        return UNKNOWN_ACQUISITION_SOURCE
    slug = raw.strip().lower()
    if slug in ACQUISITION_CHANNELS:
        return slug
    return UNKNOWN_ACQUISITION_SOURCE


def _migrate_scan_watches_rank_by(cur: sqlite3.Cursor) -> None:
    """SCAN-RANKBY-W1: widen the scan_watches PRIMARY KEY to include ``rank_by`` on an
    EXISTING DB. SQLite can't ALTER a PK → recreate-and-copy. Guardrails (ratified):
      • IDEMPOTENT — PRAGMA table_info pre-check; no-op when rank_by already present
        (fresh DBs already have the new shape) or the table doesn't exist yet.
      • BACKED UP — snapshot `scan_watches_backup_rankby` before any structural change.
      • ATOMIC — the whole recreate runs in one BEGIN IMMEDIATE … COMMIT (ROLLBACK on error;
        the connection is autocommit, so the transaction is explicit).
      • ROW-PRESERVING — assert COUNT(*) pre == post; existing rows backfill rank_by='oi'
        (byte-unchanged behavior for current subscribers).
    quota.py / 100-mo / PAID_TIERS / units are untouched.
    """
    cols = [r[1] for r in cur.execute("PRAGMA table_info(scan_watches)").fetchall()]
    if not cols or "rank_by" in cols:
        return  # table absent (CREATE handles it) OR already migrated → no-op
    pre = cur.execute("SELECT COUNT(*) FROM scan_watches").fetchone()[0]
    # Official SQLite recreate procedure: foreign_keys OFF for the duration (cannot toggle
    # inside a txn), so an orphan row (chat_id not in subscribers — data drift) is PRESERVED
    # rather than crashing boot. The new table still DECLARES the FK for future writes.
    fk_was_on = bool(cur.execute("PRAGMA foreign_keys").fetchone()[0])
    if fk_was_on:
        cur.execute("PRAGMA foreign_keys=OFF")
    try:
        cur.execute("BEGIN IMMEDIATE")
        try:
            cur.execute("DROP TABLE IF EXISTS scan_watches_backup_rankby")
            cur.execute("CREATE TABLE scan_watches_backup_rankby AS SELECT * FROM scan_watches")
            cur.execute("ALTER TABLE scan_watches RENAME TO scan_watches_pre_rankby")
            cur.execute(SCAN_WATCHES_CREATE_SQL)
            cur.execute(
                "INSERT INTO scan_watches "
                "(chat_id, top_n, timeframe, exchange, cadence, last_fired_bucket, added_at, rank_by) "
                "SELECT chat_id, top_n, timeframe, exchange, cadence, last_fired_bucket, added_at, 'oi' "
                "FROM scan_watches_pre_rankby"
            )
            post = cur.execute("SELECT COUNT(*) FROM scan_watches").fetchone()[0]
            if post != pre:
                raise RuntimeError(f"scan_watches rank_by migration row-count mismatch: pre={pre} post={post}")
            cur.execute("DROP TABLE scan_watches_pre_rankby")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_scan_watches_chat ON scan_watches(chat_id)")
            cur.execute("COMMIT")
        except Exception:
            cur.execute("ROLLBACK")
            raise
    finally:
        if fk_was_on:
            cur.execute("PRAGMA foreign_keys=ON")


# TG-REGIME-15M-W1 CH2 — the read the PRE-wave code made for a regime watch: the watch's timeframe
# if 1h/4h/1d, else 1h (the handlers module tuple + the alert engine's inline one, both retired by
# this wave). Frozen for the one-time backfill below and used nowhere else. Its same-shaped sibling
# `regime_timeframes.FALLBACK_REGIME_TIMEFRAMES` is a DIFFERENT fact (what every server serves);
# keep the two apart.
_LEGACY_REGIME_READ_SQL: Final = (
    "CASE WHEN timeframe IN ('1h', '4h', '1d') THEN timeframe ELSE '1h' END"
)


def _migrate_watchlists_regime_read(cur: sqlite3.Cursor) -> None:
    """TG-REGIME-15M-W1 CH2: add `regime_tf_read` (the timeframe a regime watch was last read at)
    and `regime_bar_epoch` (the start of the bar that read counted) to an EXISTING watchlists
    table, and backfill `regime_tf_read` with the pre-wave read on every row that holds regime
    state: every regime/both row, and a `calls` row with a `regime_last_seen` (review 1 F2 —
    `add_watch` flips alert_type in place and keeps that state, so switching such a row back to
    regime after the deploy must re-baseline too).

    That backfill is what makes the cutover SILENT: the alert engine re-baselines a row whose
    stored read differs from the read it now makes, instead of comparing a 15m regime against a
    1h `regime_last_seen` and paging a shift that is only the timeframe changing.

    Guardrails (`_migrate_scan_watches_rank_by`'s): IDEMPOTENT — a PRAGMA pre-check, so a fresh DB
    (its CREATE TABLE carries both columns) and an already-migrated one are no-ops; ATOMIC — the
    ALTERs and the backfill run in one BEGIN IMMEDIATE … COMMIT and the pre-check is repeated
    inside it, so the bot service and the cron racing to migrate at boot cannot both add a
    column; ROW-PRESERVING — additive nullable columns, one UPDATE, nothing dropped.
    """
    cols = {r[1] for r in cur.execute("PRAGMA table_info(watchlists)").fetchall()}
    if not cols or {"regime_tf_read", "regime_bar_epoch"} <= cols:
        return  # table absent (CREATE handles it) OR already migrated → no-op
    cur.execute("BEGIN IMMEDIATE")
    try:
        cols = {r[1] for r in cur.execute("PRAGMA table_info(watchlists)").fetchall()}
        if {"regime_tf_read", "regime_bar_epoch"} <= cols:
            cur.execute("COMMIT")  # another process migrated between the check and the lock
            return
        if "regime_tf_read" not in cols:
            cur.execute("ALTER TABLE watchlists ADD COLUMN regime_tf_read TEXT")
        if "regime_bar_epoch" not in cols:
            cur.execute("ALTER TABLE watchlists ADD COLUMN regime_bar_epoch INTEGER")
        cur.execute(
            f"UPDATE watchlists SET regime_tf_read = {_LEGACY_REGIME_READ_SQL} "
            "WHERE (alert_type IN ('regime', 'both') OR regime_last_seen IS NOT NULL) "
            "AND regime_tf_read IS NULL"
        )
        rows = cur.rowcount
        cur.execute("COMMIT")
    except Exception:
        cur.execute("ROLLBACK")
        raise
    log.info(json.dumps({"event": "watchlists_regime_read_backfill", "rows": rows}))


def _connect(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path, isolation_level=None, timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    return conn


class Database:
    """Thin SQLite wrapper. Threadsafe via per-call connections."""

    def __init__(self, path: str = DEFAULT_DB_PATH) -> None:
        self.path = path
        self._ensure_parent_dir()
        self._init_schema()
        self._enforce_mode_660()

    def _ensure_parent_dir(self) -> None:
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)

    def _init_schema(self) -> None:
        with self._cursor() as cur:
            cur.executescript(SCHEMA_SQL)
            # C4 additive migrations — idempotent via try/except on
            # "duplicate column name" (SQLite < 3.35 lacks ADD COLUMN IF NOT EXISTS).
            for stmt in (
                *C4_MIGRATIONS,
                *C5_MIGRATIONS,
                *W2_LINKED_MIGRATIONS,
                *ALERT_CLEANUP_MIGRATIONS,
                *ZOMBIE_MIGRATIONS,
                *DIGEST_LAST24H_MIGRATIONS,
                *QUOTA_NOTICES_MIGRATIONS,
                *ACTIVATION_FUNNEL_MIGRATIONS,
                # TG-BROADCAST-STACK-W1 (2026-05-28): broadcast ledger +
                # paywall flags + unlock state + pro-grants + npm-unlock cols.
                *BROADCASTS_TABLE_MIGRATIONS,
                *PAYWALL_HOOK_MIGRATIONS,
                *UNLOCK_STATE_MIGRATIONS,
                *PRO_GRANTS_TABLE_MIGRATIONS,
                *NPM_UNLOCK_MIGRATIONS,
                *SCAN_WATCHES_TABLE_MIGRATIONS,
                # TG-WATCH-ADOPTION-BROADCAST-W1 (2026-06-19): first-watch nudge flag.
                *FIRST_WATCH_NUDGE_MIGRATIONS,
                # TG-REFERRAL-W1 (2026-06-20): bot-side referee bonus-call pool.
                *REFERRAL_BONUS_MIGRATIONS,
                # TG-REFERRAL-W1 C3 (2026-06-20): value-moment nudge throttle.
                *REFERRAL_NUDGE_MIGRATIONS,
                # BOT-DIGEST-COUNT-ALL-CALLS-W1 (2026-06-25): alerts_fired.source
                # discriminator (runs after DIGEST_LAST24H_MIGRATIONS creates the table).
                *DIGEST_SOURCE_MIGRATIONS,
                # GROWTH-TG-CHANNEL-ACQUISITION-W1 (2026-08-05, CH1): first-touch
                # acquisition channel from ?start=src_<channel>.
                *ACQUISITION_SOURCE_MIGRATIONS,
                # BOT-QUOTA-REFUSAL-SEAM-W1 (2026-08-16): the wall's notice stamp.
                *QUOTA_WALL_NOTICE_MIGRATIONS,
                # PRICING-BOT-DELIVERY-METERING-W1 (2026-08-17): plan mirror + debit outbox.
                *PLAN_MIRROR_MIGRATIONS,
                *ENTITLEMENT_STATE_MIRROR_MIGRATIONS,
                *ENTITLEMENT_OUTBOX_MIGRATIONS,
                # OPS-BOT-LINKED-TIER-REFRESH-W1 (2026-08-21): server-authoritative tier,
                # stamped by the plan mirror's existing as_of.
                *LINKED_TIER_MIRROR_MIGRATIONS,
                *LINK_LIFECYCLE_MIGRATIONS,
                # GROWTH-TG-QUOTA-PARITY-W1 (2026-08-27): daily free meter + ladder mirror.
                *QUOTA_PARITY_MIGRATIONS,
                # GROWTH-TG-PLAN-PICKER-W1 (2026-09-06): the mirror carries all four SKUs.
                # MUST follow QUOTA_PARITY_MIGRATIONS — it ALTERs the table that one creates.
                *PLAN_PICKER_MIGRATIONS,
                # …and the notice ledger learns WHICH wall fired (runs after the table exists).
                *QUOTA_NOTICE_LIMIT_KIND_MIGRATIONS,
                # OPS-BOT-DISPATCH-LATENCY-W1 CH1 (2026-09-04): bounded per-bucket retry so a
                # failed MCP call stops silently consuming the bar.
                *FETCH_RETRY_MIGRATIONS,
                # GROWTH-TG-STARS-DEMAND-PROBE-W1 (2026-09-06): the demand ledger.
                *INTEREST_EVENTS_MIGRATIONS,
                # GROWTH-TG-NOTICE-COMPOSER-AND-WALL-CADENCE-W1-V2 (2026-09-08): the OUTBOUND
                # notice ledger — what we have already told this chat, this episode.
                *NOTICE_LEDGER_MIGRATIONS,
                # OPS-CLOSEDBAR-DISPATCH-OFFSET-INCIDENT-W2 (2026-10-08): one disposition per due
                # row per tick — the record the dispatch-timing guard judges.
                *DISPATCH_LEDGER_MIGRATIONS,
                # GROWTH-TG-FREE-ALLOWANCE-W1 (2026-10-09): the allowance each 30-day free
                # window opened with.
                *FREE_ALLOWANCE_WINDOW_MIGRATIONS,
                # PRICING-PREPAID-FIRST-BOT-W1 (2026-12-14): the published lead period, mirrored.
                # Follows QUOTA_PARITY_MIGRATIONS, which creates the table. Additive.
                *LEAD_INTERVAL_MIGRATIONS,
                # TG-BLOCK-MOMENTS-W1 (2026-12-20): the moment Telegram reports a block or an
                # unblock. A new table; touches nothing above. Additive.
                *CHAT_MEMBER_EVENTS_MIGRATIONS,
                # TG-STOP-PAUSE-W1 (2026-12-20): `/stop`'s pause, read by `outbound.py`.
                # One nullable column; touches nothing above. Additive.
                *PAUSE_MIGRATIONS,
                # TG-WATCH-DEDUP-W1 (2026-12-23): the last call each watch delivered.
                # Two nullable columns; touches nothing above. Additive, LAST.
                *WATCH_LAST_CALL_MIGRATIONS,
            ):
                try:
                    cur.execute(stmt)
                except sqlite3.OperationalError as e:
                    msg = str(e).lower()
                    if (
                        "duplicate column name" not in msg
                        and "already exists" not in msg
                    ):
                        raise
            # SCAN-RANKBY-W1: widen scan_watches PK to include rank_by on EXISTING DBs.
            # Row-preserving + atomic + backed-up; idempotent (no-op once rank_by present).
            _migrate_scan_watches_rank_by(cur)
            # TG-SCANWATCH-TF-CADENCE-W1: add last_sent_sig AFTER the rank_by recreate so it
            # lands on the FINAL table shape regardless of migration order. Idempotent.
            for stmt in SCANWATCH_SIG_MIGRATIONS:
                try:
                    cur.execute(stmt)
                except sqlite3.OperationalError as e:
                    if "duplicate column name" not in str(e).lower():
                        raise
            # TG-REGIME-15M-W1 CH2: the regime read + its bar, backfilled with the pre-wave read.
            _migrate_watchlists_regime_read(cur)

    def _enforce_mode_660(self) -> None:
        # Spec C2 line 180: state.db mode 660 owner algovault-bot:algovault-bot.
        # SQLite creates the file with the process's umask, so we re-chmod after init.
        # WAL/SHM siblings get the same treatment so concurrent C3 cron readers don't
        # see permission errors.
        for suffix in ("", "-wal", "-shm"):
            p = self.path + suffix
            try:
                os.chmod(p, 0o660)
            except FileNotFoundError:
                pass

    @contextmanager
    def _cursor(self) -> Iterator[sqlite3.Cursor]:
        conn = _connect(self.path)
        try:
            cur = conn.cursor()
            yield cur
        finally:
            conn.close()

    # ── subscribers ────────────────────────────────────────────

    def upsert_subscriber(
        self, chat_id: int, username: str | None, lang_code: str | None
    ) -> None:
        with self._cursor() as cur:
            cur.execute(
                """
                INSERT INTO subscribers(chat_id, username, lang_code, last_seen_at)
                VALUES (?, ?, ?, datetime('now'))
                ON CONFLICT(chat_id) DO UPDATE SET
                  username     = excluded.username,
                  lang_code    = excluded.lang_code,
                  last_seen_at = excluded.last_seen_at
                """,
                (chat_id, username, lang_code),
            )

    def get_subscriber(self, chat_id: int) -> sqlite3.Row | None:
        with self._cursor() as cur:
            cur.execute("SELECT * FROM subscribers WHERE chat_id = ?", (chat_id,))
            return cur.fetchone()

    def count_subscribers(self) -> int:
        with self._cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM subscribers")
            return int(cur.fetchone()[0])

    # ── GROWTH-TG-CHANNEL-ACQUISITION-W1 (CH1): first-touch acquisition source ──

    def set_acquisition_source_first_touch(self, chat_id: int, source: str) -> bool:
        """Record the acquisition channel for this chat, FIRST TOUCH ONLY.

        Returns True iff this call is what set the value. The ``IS NULL`` guard in
        the WHERE clause is the immutability: a second /start carrying a different
        tag updates zero rows, so a later click can never claim a signup the first
        one earned. Idempotent — re-sending the SAME tag also returns False, which
        is correct (it did not set it; the first touch did).

        Caller must have upserted the subscriber row first; a missing row updates
        nothing and returns False rather than creating a sourced-but-unonboarded
        subscriber.
        """
        with self._cursor() as cur:
            cur.execute(
                "UPDATE subscribers SET acquisition_source = ? "
                "WHERE chat_id = ? AND acquisition_source IS NULL",
                (source, chat_id),
            )
            return cur.rowcount > 0

    def get_acquisition_source(self, chat_id: int) -> str | None:
        """First-touch acquisition channel, or None for a pre-CH1 / untagged join.

        None is meaningful and must stay None: CH2 emits the signup URL exactly as
        it did before this wave for these users (absence is absence, no empty param).
        """
        with self._cursor() as cur:
            cur.execute(
                "SELECT acquisition_source FROM subscribers WHERE chat_id = ?",
                (chat_id,),
            )
            row = cur.fetchone()
            return row[0] if row and row[0] else None

    def count_by_acquisition_source(self) -> dict[str, int]:
        """Subscribers per channel, for the CH4 readout. NULL is reported under the
        key ``(untagged)`` rather than dropped — the untagged share IS the coverage
        ceiling on every channel number, so it must never silently vanish."""
        with self._cursor() as cur:
            cur.execute(
                "SELECT COALESCE(acquisition_source, '(untagged)') AS s, COUNT(*) "
                "FROM subscribers GROUP BY s ORDER BY COUNT(*) DESC"
            )
            return {str(r[0]): int(r[1]) for r in cur.fetchall()}

    def referral_mint_rate(self) -> tuple[int, int]:
        """(minted, total) subscribers — READ-ONLY, zero schema change.

        GROWTH-TG-LEVER-ACTIVATION-W1 (CH3). ``referral_code`` is written by
        ``set_referral_code`` when a user runs /referral, so a non-NULL value means
        that subscriber actually minted a shareable code.

        Retained as a STANDING OBSERVATION, not as anyone's primary metric. CH3's
        premise — that the referral loop was merely undiscovered — was falsified at
        Step 0: the value-moment nudge (``cta.referral_nudge_text``, live and
        ungated via ``alert_engine``) had already reached 19 of 50 subscribers and
        the mint rate was still 1 of 50. A referral loop is a multiplier on an
        engaged base; with 1-3 daily actives there is nothing to multiply. This
        exists so the successor activation wave has the control series — NOT to
        justify more surfacing.
        """
        with self._cursor() as cur:
            cur.execute(
                "SELECT COUNT(*) FILTER (WHERE referral_code IS NOT NULL), COUNT(*) "
                "FROM subscribers"
            )
            row = cur.fetchone()
            return (int(row[0]), int(row[1]))

    # ── REFERRAL-PARITY-NOTIFS-W1 / C2: referral-code ↔ chat_id mapping ──
    def set_referral_code(self, chat_id: int, code: str) -> None:
        """Cache the engine's referral code for this chat (idempotent, set on /referral)."""
        with self._cursor() as cur:
            cur.execute("UPDATE subscribers SET referral_code = ? WHERE chat_id = ?", (code, chat_id))

    def chat_ids_for_referral_code(self, code: str) -> list[int]:
        """Non-blocked chat_ids whose cached referral_code matches (the drain's local map)."""
        with self._cursor() as cur:
            cur.execute(
                "SELECT chat_id FROM subscribers WHERE referral_code = ? AND bot_blocked_at IS NULL",
                (code,),
            )
            return [int(r[0]) for r in cur.fetchall()]

    # ── TG-REFERRAL-W1: bot-side referee bonus-call pool ─────────────────

    def get_referral_bonus(self, chat_id: int) -> int:
        """Bot-side referee bonus calls remaining (0 if none / row absent)."""
        with self._cursor() as cur:
            cur.execute(
                "SELECT referral_bonus_remaining FROM subscribers WHERE chat_id = ?",
                (chat_id,),
            )
            row = cur.fetchone()
            return int(row[0]) if row and row[0] is not None else 0

    def grant_referral_bonus(self, chat_id: int, calls: int) -> int:
        """Additively credit `calls` bonus calls to a subscriber; returns the new remaining.

        One-grant-per-referee is enforced UPSTREAM by the engine's attribution
        UNIQUE — the bot credits here only once the engine confirms a fresh
        attribution. Clamps negatives to 0 (default-deny). The subscriber row must
        already exist (the ref-join path upserts first); a missing row is a no-op.
        """
        add = max(0, int(calls))
        with self._cursor() as cur:
            cur.execute(
                "UPDATE subscribers SET referral_bonus_remaining = "
                "referral_bonus_remaining + ? WHERE chat_id = ?",
                (add, chat_id),
            )
            cur.execute(
                "SELECT referral_bonus_remaining FROM subscribers WHERE chat_id = ?",
                (chat_id,),
            )
            row = cur.fetchone()
            return int(row[0]) if row and row[0] is not None else 0

    def mark_referral_nudge_sent(self, chat_id: int, now_iso: str) -> None:
        """Stamp the value-moment referral nudge (the 7d throttle lives in
        cta.referral_nudge_text; this records when it last fired)."""
        with self._cursor() as cur:
            cur.execute(
                "UPDATE subscribers SET referral_nudge_last_at = ? WHERE chat_id = ?",
                (now_iso, chat_id),
            )

    # ── TG-WATCH-ADOPTION-BROADCAST-W1: first-watch onboarding nudge ──────

    def has_any_engagement(self, chat_id: int) -> bool:
        """True iff this subscriber has ≥1 watchlist OR ≥1 scan_watch row.

        The first-watch onboarding nudge targets subscribers with ZERO of
        either (passive subscribers who generate ~0 calls).
        """
        with self._cursor() as cur:
            cur.execute("SELECT 1 FROM watchlists WHERE chat_id = ? LIMIT 1", (chat_id,))
            if cur.fetchone() is not None:
                return True
            cur.execute("SELECT 1 FROM scan_watches WHERE chat_id = ? LIMIT 1", (chat_id,))
            return cur.fetchone() is not None

    def get_first_watch_nudge_sent_at(self, chat_id: int) -> str | None:
        """Return the ISO timestamp the first-watch nudge fired for this
        subscriber, or None if it never has (or the subscriber is absent)."""
        row = self.get_subscriber(chat_id)
        if row is None:
            return None
        return row["first_watch_nudge_sent_at"]

    def mark_first_watch_nudge_sent(self, chat_id: int, now_iso: str) -> None:
        """Set the one-time first-watch-nudge dedup flag. Idempotent in spirit —
        callers MUST check ``get_first_watch_nudge_sent_at(chat_id) is None``
        before sending so the nudge fires at most once per subscriber, ever."""
        with self._cursor() as cur:
            cur.execute(
                "UPDATE subscribers SET first_watch_nudge_sent_at = ? WHERE chat_id = ?",
                (now_iso, chat_id),
            )

    def list_zero_engagement_unnudged(self) -> list[int]:
        """Return chat_ids of REACHABLE subscribers (not bot-blocked) who have
        ZERO watchlist + ZERO scan_watch rows AND have never been sent the
        first-watch onboarding nudge. This is the batch-sweep target segment.

        TG-STOP-PAUSE-W1 — a paused chat leaves the segment where a blocked one already does
        (`outbound` would refuse its send anyway); its nudge stays unsent, so a resumed chat
        that still has nothing set up is still in the segment.
        """
        with self._cursor() as cur:
            cur.execute(
                """
                SELECT s.chat_id FROM subscribers s
                WHERE s.bot_blocked_at IS NULL
                  AND s.paused_at IS NULL
                  AND s.first_watch_nudge_sent_at IS NULL
                  AND s.chat_id NOT IN (SELECT chat_id FROM watchlists)
                  AND s.chat_id NOT IN (SELECT chat_id FROM scan_watches)
                ORDER BY s.created_at ASC
                """
            )
            return [int(r[0]) for r in cur.fetchall()]

    # ── watchlists ─────────────────────────────────────────────

    def add_watch(
        self, chat_id: int, coin: str, timeframe: str, exchange: str, alert_type: str
    ) -> bool:
        """Insert a watchlist row. Returns True on insert, False if already present."""
        with self._cursor() as cur:
            try:
                cur.execute(
                    """
                    INSERT INTO watchlists(chat_id, coin, timeframe, exchange, alert_type)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (chat_id, coin, timeframe, exchange, alert_type),
                )
                return True
            except sqlite3.IntegrityError as e:
                if "UNIQUE" in str(e) or "PRIMARY KEY" in str(e):
                    # Update alert_type if the entry exists with a different type
                    cur.execute(
                        """
                        UPDATE watchlists SET alert_type = ?
                        WHERE chat_id = ? AND coin = ? AND timeframe = ? AND exchange = ?
                        """,
                        (alert_type, chat_id, coin, timeframe, exchange),
                    )
                    return False
                raise

    def remove_watch(
        self, chat_id: int, coin: str, timeframe: str, exchange: str
    ) -> bool:
        with self._cursor() as cur:
            cur.execute(
                """
                DELETE FROM watchlists
                WHERE chat_id = ? AND coin = ? AND timeframe = ? AND exchange = ?
                """,
                (chat_id, coin, timeframe, exchange),
            )
            return cur.rowcount > 0

    def add_watch_batch(
        self,
        chat_id: int,
        combos: "list[tuple[str, str, str]]",
        alert_type: str,
    ) -> int:
        """TG-BATCH-WATCHLIST-W1: insert many (coin, tf, exchange) rows in one
        ``executemany``. Idempotent — PK conflicts update ``alert_type`` instead
        of duplicating (SQLite 3.45+ ``ON CONFLICT DO UPDATE``). Returns the
        number of NEWLY-inserted rows (count delta; conflicts count as 0)."""
        if not combos:
            return 0
        with self._cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM watchlists WHERE chat_id = ?", (chat_id,))
            before = int(cur.fetchone()[0])
            cur.executemany(
                """
                INSERT INTO watchlists(chat_id, coin, timeframe, exchange, alert_type)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(chat_id, coin, timeframe, exchange)
                DO UPDATE SET alert_type = excluded.alert_type
                """,
                [(chat_id, c, t, x, alert_type) for (c, t, x) in combos],
            )
            cur.execute("SELECT COUNT(*) FROM watchlists WHERE chat_id = ?", (chat_id,))
            after = int(cur.fetchone()[0])
        return after - before

    def remove_watch_batch(
        self,
        chat_id: int,
        coin: str | None = None,
        timeframe: str | None = None,
        exchange: str | None = None,
    ) -> int:
        """TG-BATCH-WATCHLIST-W1: scoped bulk DELETE for one user. A ``None``
        dimension is a wildcard (no filter on it); a value filters exactly.
        Returns the number of rows removed."""
        clauses = ["chat_id = ?"]
        params: list[object] = [chat_id]
        if coin is not None:
            clauses.append("coin = ?")
            params.append(coin)
        if timeframe is not None:
            clauses.append("timeframe = ?")
            params.append(timeframe)
        if exchange is not None:
            clauses.append("exchange = ?")
            params.append(exchange)
        sql = f"DELETE FROM watchlists WHERE {' AND '.join(clauses)}"
        with self._cursor() as cur:
            cur.execute(sql, params)
            return cur.rowcount

    def remove_all_watches(self, chat_id: int) -> int:
        """Remove every watchlist row for one user. Returns rows removed."""
        with self._cursor() as cur:
            cur.execute("DELETE FROM watchlists WHERE chat_id = ?", (chat_id,))
            return cur.rowcount

    def list_watches(self, chat_id: int) -> list[sqlite3.Row]:
        with self._cursor() as cur:
            cur.execute(
                """
                SELECT coin, timeframe, exchange, alert_type, added_at
                FROM watchlists
                WHERE chat_id = ?
                ORDER BY added_at ASC
                """,
                (chat_id,),
            )
            return list(cur.fetchall())

    def list_all_watches(self) -> list[sqlite3.Row]:
        """TG-COIN-NAMES-W1: every chat's watches, the key only, oldest first."""
        with self._cursor() as cur:
            cur.execute(
                "SELECT chat_id, coin, timeframe, exchange FROM watchlists ORDER BY added_at, rowid"
            )
            return list(cur.fetchall())

    def join_watches(
        self, chat_id: int, timeframe: str, exchange: str, *, keep: str, gone: str
    ) -> dict[str, object] | None:
        """TG-COIN-NAMES-W1: two rows of one chat, timeframe and exchange that are one contract
        become the row ``keep``, which takes both alert types. Returns the removed row, every
        column of it, or None when either row is no longer there (then nothing changes). One
        transaction: the bot service removes and adds rows while the dispatcher runs."""
        where = "WHERE chat_id = ? AND coin = ? AND timeframe = ? AND exchange = ?"
        with self._cursor() as cur:
            cur.execute("BEGIN IMMEDIATE")
            try:
                rows = [
                    cur.execute(
                        f"SELECT * FROM watchlists {where}", (chat_id, coin, timeframe, exchange)
                    ).fetchone()
                    for coin in (keep, gone)
                ]
                if keep == gone or None in rows:
                    cur.execute("ROLLBACK")
                    return None
                kept, removed = rows
                if kept["alert_type"] != removed["alert_type"]:
                    cur.execute(
                        f"UPDATE watchlists SET alert_type = 'both' {where}",
                        (chat_id, keep, timeframe, exchange),
                    )
                cur.execute(f"DELETE FROM watchlists {where}", (chat_id, gone, timeframe, exchange))
                cur.execute("COMMIT")
            except Exception:
                cur.execute("ROLLBACK")
                raise
        return dict(removed)

    def count_watches(self, chat_id: int) -> int:
        with self._cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM watchlists WHERE chat_id = ?", (chat_id,))
            return int(cur.fetchone()[0])

    def count_scan_watches(self, chat_id: int) -> int:
        """The scan-digest subscriptions, COUNTED rather than listed.

        V2 CH2 R7. `list_scan_watches` existed and the follow-up pass only ever needed the
        cardinality — building a row list per candidate to call `len()` on it is the shape that
        turns a cheap cron pass into an O(rows) one, and the pass runs over every walled chat on
        the drain's schedule.
        """
        with self._cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM scan_watches WHERE chat_id = ?", (chat_id,))
            return int(cur.fetchone()[0])

    # ── the notice ledger (V2 CH2 R7) ───────────────────────────────────────────────────────

    def record_notice(
        self,
        chat_id: int,
        kind: str,
        episode_key: str,
        status: str,
        campaign: str | None,
        now_iso: str,
    ) -> None:
        """Record that we told this chat something, this episode. ONE statement, idempotent.

        `ON CONFLICT DO NOTHING` and not an upsert: the first record of a (chat, kind, episode)
        is the true one. A second write would move `sent_at` and make a re-send look like a
        first send, which is precisely the fact the cadence is idempotent on.
        """
        with self._cursor() as cur:
            cur.execute(
                "INSERT INTO notice_ledger "
                "(chat_id, kind, episode_key, status, campaign, sent_at) "
                "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING",
                (chat_id, kind, episode_key, status, campaign, now_iso),
            )

    def has_notice(self, chat_id: int, kind: str, episode_key: str) -> bool:
        """Has this chat already been told this, this episode? Either status counts.

        A 'superseded' row means we DELIBERATELY did not send it, so treating it as unsent would
        re-open a decision the pass already made and send the earlier touch late.
        """
        with self._cursor() as cur:
            cur.execute(
                "SELECT 1 FROM notice_ledger "
                "WHERE chat_id = ? AND kind = ? AND episode_key = ? LIMIT 1",
                (chat_id, kind, episode_key),
            )
            return cur.fetchone() is not None

    def count_notices(self, kind: str, since_iso: str) -> tuple[int, int]:
        """(sent, superseded) for a kind since a timestamp — the digest's numbers.

        Returns both because reporting only `sent` would make a cadence that superseded
        everything indistinguishable from one that ran and found nobody.
        """
        with self._cursor() as cur:
            cur.execute(
                "SELECT status, COUNT(*) FROM notice_ledger "
                "WHERE kind = ? AND sent_at >= ? GROUP BY status",
                (kind, since_iso),
            )
            counts = {str(r[0]): int(r[1]) for r in cur.fetchall()}
        return counts.get("sent", 0), counts.get("superseded", 0)

    # ── FEATURE-PARITY-CHANNELS-W1 CH4 — scan_watches (scheduled scan-digest subs) ──

    def add_scan_watch(
        self, chat_id: int, top_n: int, timeframe: str, exchange: str, cadence: str,
        rank_by: str = "oi",
    ) -> bool:
        """Insert a scan-digest subscription. Returns True on insert, False if it already
        existed (updates the cadence in that case). SCAN-RANKBY-W1: `rank_by` is part of
        the watch identity (PK) — a chat can hold several lenses for one (top_n,tf,exchange);
        omitted ⇒ 'oi' (back-compat for the wizard / showcase / typed-no-lens callers)."""
        with self._cursor() as cur:
            try:
                cur.execute(
                    "INSERT INTO scan_watches(chat_id, top_n, timeframe, exchange, cadence, rank_by) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (chat_id, top_n, timeframe, exchange, cadence, rank_by),
                )
                return True
            except sqlite3.IntegrityError as e:
                if "UNIQUE" in str(e) or "PRIMARY KEY" in str(e):
                    cur.execute(
                        "UPDATE scan_watches SET cadence = ? "
                        "WHERE chat_id = ? AND top_n = ? AND timeframe = ? AND exchange = ? AND rank_by = ?",
                        (cadence, chat_id, top_n, timeframe, exchange, rank_by),
                    )
                    return False
                raise

    def remove_scan_watch(
        self, chat_id: int, top_n: int, timeframe: str, exchange: str, rank_by: str = "oi"
    ) -> bool:
        with self._cursor() as cur:
            cur.execute(
                "DELETE FROM scan_watches "
                "WHERE chat_id = ? AND top_n = ? AND timeframe = ? AND exchange = ? AND rank_by = ?",
                (chat_id, top_n, timeframe, exchange, rank_by),
            )
            return cur.rowcount > 0

    def remove_all_scan_watches(self, chat_id: int) -> int:
        """TG-UNWATCH-BUTTONS-W1: remove every scan digest for one user. Returns rows removed."""
        with self._cursor() as cur:
            cur.execute("DELETE FROM scan_watches WHERE chat_id = ?", (chat_id,))
            return cur.rowcount

    def list_scan_watches(self, chat_id: int) -> list[sqlite3.Row]:
        with self._cursor() as cur:
            cur.execute(
                "SELECT chat_id, top_n, timeframe, exchange, cadence, last_fired_bucket, added_at, rank_by "
                "FROM scan_watches WHERE chat_id = ? ORDER BY added_at ASC",
                (chat_id,),
            )
            return list(cur.fetchall())

    def list_all_scan_watches(self) -> list[sqlite3.Row]:
        """Every scan-digest subscription (the cron's candidate set; due is computed in Python
        via timeframe_bucket_epoch — the re-scan bucket period is the row's OWN timeframe,
        TG-SCANWATCH-TF-CADENCE-W1). ``last_sent_sig`` drives content-dedup."""
        with self._cursor() as cur:
            cur.execute(
                "SELECT chat_id, top_n, timeframe, exchange, cadence, last_fired_bucket, rank_by, "
                "last_sent_sig "
                "FROM scan_watches ORDER BY chat_id ASC"
            )
            return list(cur.fetchall())

    def mark_scan_watch_fired(
        self, chat_id: int, top_n: int, timeframe: str, exchange: str, bucket: int,
        rank_by: str = "oi", sig: str | None = None,
    ) -> None:
        # TG-SCANWATCH-TF-CADENCE-W1: `sig` (when not None) ALSO updates the content-dedup
        # signature (the last-delivered actionable set). Pass sig="" on an all-HOLD round so a
        # returning set re-fires; the new set's sig on a successful push; leave None (advance
        # the bucket only) for exhausted / deduped-unchanged owners.
        with self._cursor() as cur:
            if sig is None:
                cur.execute(
                    "UPDATE scan_watches SET last_fired_bucket = ? "
                    "WHERE chat_id = ? AND top_n = ? AND timeframe = ? AND exchange = ? AND rank_by = ?",
                    (bucket, chat_id, top_n, timeframe, exchange, rank_by),
                )
            else:
                cur.execute(
                    "UPDATE scan_watches SET last_fired_bucket = ?, last_sent_sig = ? "
                    "WHERE chat_id = ? AND top_n = ? AND timeframe = ? AND exchange = ? AND rank_by = ?",
                    (bucket, sig, chat_id, top_n, timeframe, exchange, rank_by),
                )

    def list_due_watches(self, now_epoch_seconds: int, tf_seconds: dict[str, int]) -> list[sqlite3.Row]:
        """Return rows due for the next cron fire (C3 consumer).

        SIGNAL-CLOSEDBAR-SHADOW-W1 CH6 — due-ness is now BUCKET-DETERMINISTIC:

            due iff target_epoch(tf, now) > target_epoch(tf, last_fetched_at)

        It used to be RELATIVE AGE (``now - last_fetched_at >= TF_SECONDS[tf]``) with the
        anchor re-stamped at fetch COMPLETION, seconds past the ``OnCalendar=*:*:00`` tick —
        so every fire slipped later than the last, forever. Measured on the live box:
        ``00:44:04 -> 01:45:07 -> ... -> 13:56:03``, exact +61min steps on a 1h row.

        A bucket is a function of the instant alone, so a fetch completing at :04 and one at
        :07 map to the SAME bucket and produce the same next due-time — the ratchet cannot
        accumulate. No new column, no migration: each row self-aligns on its first cycle and
        ``last_fetched_at`` keeps its existing meaning and its existing writer.

        ``tf_seconds`` stays in the signature (callers pass ``TF_SECONDS``) and still decides
        which timeframes are dispatchable at all, so an unknown timeframe is skipped exactly
        as before.
        """
        with self._cursor() as cur:
            cur.execute(
                """
                SELECT chat_id, coin, timeframe, exchange, alert_type,
                       regime_last_seen, regime_pending, last_fetched_at,
                       last_verdict, last_verdict_streak, fetch_fail_streak,
                       regime_tf_read, regime_bar_epoch,
                       last_sent_call, last_sent_confidence
                FROM watchlists
                """
            )
            all_rows = list(cur.fetchall())
        # Filter in Python — keeps the SQL portable and the math local to TF_SECONDS.
        due: list[sqlite3.Row] = []
        for r in all_rows:
            if not tf_seconds.get(r["timeframe"], 0):
                continue
            # An unparseable stamp resolves to None ⇒ treated as never-fetched ⇒ due, which
            # preserves the prior behaviour: a row must never strand itself on a bad value.
            if is_due(
                r["timeframe"],
                now_epoch_seconds,
                _iso_to_epoch(r["last_fetched_at"]),
                r["chat_id"],
                r["coin"],
                r["exchange"],
            ):
                due.append(r)
        return due

    # ── BOT-W2: per-user signup attribution (linked_api_key / linked_tier) ──

    def link_subscriber(
        self, chat_id: int, api_key: str, tier: str
    ) -> tuple[str | None, bool]:
        """Bind chat_id to (api_key, tier).

        Returns ``(previous_tier, is_new_link)``:
        - ``previous_tier`` = the tier this chat was linked to before, or None
          if this is the first link (or the previous record was 'free'/None).
        - ``is_new_link`` = True iff this chat had no prior `linked_api_key`.
          Used by the handler to decide whether to send a "Linked!" DM (new)
          vs a "Tier updated" DM (re-link from upgrade) — C3 will use this.

        TG-SIGNIN-W1-R2 (review 1, finding 2): a link to a DIFFERENT key starts a new lapse
        record — `link_invalid_streak` and `link_invalid_since` are zeroed in the same
        statement, because a streak describes the key it measured (`unlink_subscriber` zeroes
        them for the same reason). Without this, a chat one observation from teardown that
        re-subscribed and signed in with its new key handed the old key's streak to the new
        one, and the drain's next INVALID — a key in its first minute can read INVALID
        through Stripe's search lag — tore the new paid link down. Linking the SAME key again
        says nothing about it, so its counters are kept. `link_downgrade_notice_at` is not
        touched. SET reads the row as it was, so the key comparison sees the OLD key.
        """
        with self._cursor() as cur:
            cur.execute(
                "SELECT linked_api_key, linked_tier FROM subscribers WHERE chat_id = ?",
                (chat_id,),
            )
            row = cur.fetchone()
            previous_tier = row["linked_tier"] if row else None
            is_new_link = not (row and row["linked_api_key"])
            cur.execute(
                """
                UPDATE subscribers
                SET link_invalid_streak = CASE WHEN linked_api_key IS ?
                                               THEN link_invalid_streak ELSE 0 END,
                    link_invalid_since  = CASE WHEN linked_api_key IS ?
                                               THEN link_invalid_since ELSE NULL END,
                    linked_api_key = ?,
                    linked_tier    = ?,
                    linked_at      = datetime('now')
                WHERE chat_id = ?
                """,
                (api_key, api_key, api_key, tier, chat_id),
            )
        return previous_tier, is_new_link

    def unlink_subscriber(self, chat_id: int) -> None:
        """Return this chat to the free tier.

        OPS-BOT-LINKED-TIER-REFRESH-W1 CH3 gave this its first production caller. The
        lifecycle counters are cleared in the SAME statement: a streak that survived an
        unlink would carry into whatever link came next and could downgrade a brand-new
        subscription on someone else's history. The plan mirror is left alone — it is
        already unreadable without a `linked_api_key`, and clearing it here would be a
        second place that decides what "unlinked" means.
        """
        with self._cursor() as cur:
            cur.execute(
                "UPDATE subscribers SET linked_api_key = NULL, linked_tier = NULL, "
                "linked_at = NULL, link_invalid_streak = 0, link_invalid_since = NULL "
                "WHERE chat_id = ?",
                (chat_id,),
            )

    # OPS-BOT-LINKED-TIER-REFRESH-W1 CH3 — `get_linked_state` was DELETED here.
    #
    # P5 measured it callerless in `src/` (tests only) after two prior waves, and 3c is
    # explicit: wire it or delete it, never leave it as-is. Nothing in this chapter needed
    # it — the revalidation loop already holds the row from `paid_linked_chat_ids()` — and
    # dark code that LOOKS wired is the L2b hazard this repo names: a stale entry rots into
    # a permission slip. Callers wanting the pair read `get_subscriber(chat_id)`, which
    # returns the whole row and costs the same one query.
    #
    # `unlink_subscriber` above got its first real caller in the same chapter: the
    # downgrade transition in `entitlement_drain._apply_link_observation`.

    # ── CH3: the link lifecycle counters ────────────────────────────────

    def advance_link_invalid_streak(self, chat_id: int) -> tuple[int, str | None]:
        """Record ONE determined-invalid observation. Returns ``(streak, since)``.

        `link_invalid_since` is stamped only when the streak starts, so the grace window
        measures WALL-CLOCK from the first determined negative rather than counting drain
        passes — see the note on LINK_LIFECYCLE_MIGRATIONS for why that distinction matters.
        """
        with self._cursor() as cur:
            cur.execute(
                "UPDATE subscribers SET "
                "link_invalid_streak = COALESCE(link_invalid_streak, 0) + 1, "
                "link_invalid_since = COALESCE(link_invalid_since, datetime('now')) "
                "WHERE chat_id = ?",
                (chat_id,),
            )
            cur.execute(
                "SELECT link_invalid_streak, link_invalid_since FROM subscribers "
                "WHERE chat_id = ?",
                (chat_id,),
            )
            row = cur.fetchone()
        if row is None:
            return 0, None
        return int(row["link_invalid_streak"] or 0), row["link_invalid_since"]

    def reset_link_invalid_streak(self, chat_id: int) -> None:
        """Clear the streak. Called on ANY `VALID` or `INDETERMINATE` observation —
        the counter measures sustained determined invalidity, so anything else ends it."""
        with self._cursor() as cur:
            cur.execute(
                "UPDATE subscribers SET link_invalid_streak = 0, link_invalid_since = NULL "
                "WHERE chat_id = ? AND (link_invalid_streak != 0 OR link_invalid_since IS NOT NULL)",
                (chat_id,),
            )

    def mark_link_downgrade_notified(self, chat_id: int) -> None:
        """Stamp the downgrade-notice episode, like `quota_100_last_fired_at`."""
        with self._cursor() as cur:
            cur.execute(
                "UPDATE subscribers SET link_downgrade_notice_at = datetime('now') "
                "WHERE chat_id = ?",
                (chat_id,),
            )

    # ── C4: per-subscriber counters for CTA logic + admin stats ─────

    def increment_total_regime_alerts(self, chat_id: int) -> int:
        """Increment + return the subscriber's lifetime regime-alert count."""
        with self._cursor() as cur:
            cur.execute(
                "UPDATE subscribers SET total_regime_alerts = total_regime_alerts + 1 "
                "WHERE chat_id = ? RETURNING total_regime_alerts",
                (chat_id,),
            )
            row = cur.fetchone()
        return int(row[0]) if row else 0

    def increment_total_call_alerts(self, chat_id: int) -> int:
        """Increment + return the subscriber's lifetime trade-call-alert count."""
        with self._cursor() as cur:
            cur.execute(
                "UPDATE subscribers SET total_call_alerts = total_call_alerts + 1 "
                "WHERE chat_id = ? RETURNING total_call_alerts",
                (chat_id,),
            )
            row = cur.fetchone()
        return int(row[0]) if row else 0

    def increment_total_ctas_shown(self, chat_id: int) -> int:
        """Increment + return the subscriber's lifetime CTA-shown count (admin /stats)."""
        with self._cursor() as cur:
            cur.execute(
                "UPDATE subscribers SET total_ctas_shown = total_ctas_shown + 1 "
                "WHERE chat_id = ? RETURNING total_ctas_shown",
                (chat_id,),
            )
            row = cur.fetchone()
        return int(row[0]) if row else 0

    # ── ACTIVATION-FUNNEL-AUDIT-W1: first-command dedup flag ─────────────

    def get_first_command_fired_at(self, chat_id: int) -> str | None:
        """Return the raw `first_command_fired_at` ISO string for a subscriber,
        or None if the subscriber has never fired a non-/start command (or
        the row is absent).

        Used by handlers.py wrappers to dedup the `tg_bot_first_command`
        funnel-stage 11 emit per CLAUDE.md Q-C Option α — only fire the
        log_alert_event once per subscriber, ever.
        """
        row = self.get_subscriber(chat_id)
        if row is None:
            return None
        return row["first_command_fired_at"]

    def set_first_command_fired_at(self, chat_id: int, now_iso: str) -> None:
        """Set the `first_command_fired_at` flag for a subscriber (once-ever
        marker). Idempotent in spirit — callers should check
        `get_first_command_fired_at(chat_id) is None` BEFORE invoking, but
        re-calling this method just overwrites the same row.

        Used by handlers.py wrappers in coordination with the
        `tg_bot_first_command` funnel-stage 11 emit (ACTIVATION-FUNNEL-AUDIT-W1).
        """
        with self._cursor() as cur:
            cur.execute(
                "UPDATE subscribers SET first_command_fired_at = ? WHERE chat_id = ?",
                (now_iso, chat_id),
            )

    # ── BOT-ALERT-CLEANUP-W1: soft/urgent CTA per-threshold throttle ────

    def get_quota_cta_fired_at(self, chat_id: int) -> tuple[str | None, str | None]:
        """Returns ``(quota_75_last_fired_at, quota_90_last_fired_at)`` raw strings.

        Either may be ``None`` if the threshold has never fired for the user.
        Caller (``cta.py``) parses to ``datetime`` via ``quota._parse_ts``.
        """
        row = self.get_subscriber(chat_id)
        if row is None:
            return None, None
        return row["quota_75_last_fired_at"], row["quota_90_last_fired_at"]

    def mark_quota_cta_fired(self, chat_id: int, threshold: str, now_iso: str) -> None:
        """Record that the {threshold}% trade-call CTA was just shown to the user.

        ``threshold`` ∈ {'75', '90', '100'}. Writes ``quota_<threshold>_last_fired_at``.

        BOT-QUOTA-REFUSAL-SEAM-W1 (2026-08-16): '100' used to fall through to a
        SILENT no-op ("not throttled"), so any caller stamping the wall wrote
        nothing and got no error. The wall IS throttled now — once per exhaustion
        window, keyed on ``alerts_window_start`` (see ``quota._notice_due``) —
        so '100' is a real column. An unknown threshold still no-ops, but loudly.
        """
        col = {
            "75": "quota_75_last_fired_at",
            "90": "quota_90_last_fired_at",
            "100": "quota_100_last_fired_at",
        }.get(threshold)
        if col is None:
            log.warning("mark_quota_cta_fired: unknown threshold %r — no-op", threshold)
            return
        with self._cursor() as cur:
            cur.execute(
                f"UPDATE subscribers SET {col} = ? WHERE chat_id = ?",
                (now_iso, chat_id),
            )

    def get_active_chat_ids(self) -> list[int]:
        """Every REACHABLE subscriber's chat_id (excludes bot-blocked and /stop-paused).

        BOT-QUOTA-REFUSAL-SEAM-W1: the iteration set for ``quota.count_walled_now``.
        Deliberately returns ids only — the caller projects each one through
        ``evaluate_delivery`` so the walled count derives from the SAME decision
        the seam enforces, never from a second ``alert_count >= 100`` in SQL.

        TG-STOP-PAUSE-W1 (review 1): the PUSH cohort — a paused chat leaves it where a blocked
        one already does. A chat walled while paused is never told by design (`outbound` refuses
        the notice), and `walled_silent > 0` means a seam defect to the digest and the signal-MCP
        TG line; counting it there would make a correct pause read as a broken seam.
        """
        with self._cursor() as cur:
            cur.execute(
                "SELECT chat_id FROM subscribers "
                "WHERE bot_blocked_at IS NULL AND paused_at IS NULL"
            )
            return [int(r[0]) for r in cur.fetchall()]

    # ── PRICING-BOT-DELIVERY-METERING-W1 CH4: outbox + plan mirror ───

    def enqueue_entitlement_debit(
        self, idem_key: str, chat_id: int, kind: str, units: int = 1, channel: str = "bot"
    ) -> bool:
        """Queue ONE plan debit. Returns True if this call enqueued it.

        `INSERT OR IGNORE` on the UNIQUE `idem_key`: a duplicate is a no-op, not an error, because
        the same delivery must never be queued twice. Swallows nothing else — a real failure
        raises to the recorder, which is inside the delivery path's existing try/except.
        """
        with self._cursor() as cur:
            cur.execute(
                "INSERT OR IGNORE INTO entitlement_outbox(idem_key, chat_id, channel, kind, units) "
                "VALUES (?, ?, ?, ?, ?)",
                (idem_key, chat_id, channel, kind, units),
            )
            return cur.rowcount > 0

    def pending_entitlement_debits(self, limit: int = 100) -> list[sqlite3.Row]:
        """Oldest-first pending batch, joined to the identity the drainer needs.

        `linked_api_key` is read HERE, at send time, never from the queue row — so an unlinked
        subscriber's queued rows resolve to NULL and terminate rather than charging a revoked key.
        """
        with self._cursor() as cur:
            cur.execute(
                "SELECT o.*, s.linked_api_key, s.linked_tier FROM entitlement_outbox o "
                "LEFT JOIN subscribers s ON s.chat_id = o.chat_id "
                "WHERE o.sent_at IS NULL ORDER BY o.id LIMIT ?",
                (limit,),
            )
            return list(cur.fetchall())

    def mark_entitlement_debit_sent(self, row_id: int, last_error: str | None = None) -> None:
        """Terminal: stamp `sent_at`. `last_error` carries a terminal REASON (e.g. 'unlinked',
        'REFUSED') — a stamped row with a reason is a decision, not a silent drop."""
        with self._cursor() as cur:
            cur.execute(
                "UPDATE entitlement_outbox SET sent_at = datetime('now'), last_error = ? WHERE id = ?",
                (last_error, row_id),
            )

    def bump_entitlement_debit_attempt(self, row_id: int, last_error: str) -> None:
        """Non-terminal: the row stays pending and is retried with backoff."""
        with self._cursor() as cur:
            cur.execute(
                "UPDATE entitlement_outbox SET attempts = attempts + 1, last_error = ? WHERE id = ?",
                (last_error, row_id),
            )

    def count_pending_entitlement_debits(self) -> int:
        with self._cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM entitlement_outbox WHERE sent_at IS NULL")
            return int(cur.fetchone()[0])

    def count_unmetered_deliveries_last_24h(self) -> int:
        """Debits stamped TERMINAL because the key would not validate — the revenue-leak meter.

        OPS-VALIDATE-KEY-INDETERMINATE-W1 CH6. Every row counted here is an alert we DELIVERED
        and will never charge for: `entitlement_drain` stamps `key_invalid_404` and the row is
        never charged and never retried. Measured 2026-09-04 at 1,987 such rows for a single
        `past_due` customer across nine days, while `plan_units_debited` sat healthy and nothing
        anywhere said a word — the digest reported the debits that WORKED and had no denominator.

        A non-zero value is not automatically a fault: a genuinely cancelled subscriber's queued
        debits land here too, and that is correct. It is the SUSTAINED non-zero that means a live
        subscriber is being served for nothing.
        """
        with self._cursor() as cur:
            cur.execute(
                "SELECT COUNT(*) FROM entitlement_outbox "
                "WHERE sent_at IS NOT NULL AND last_error LIKE 'key_invalid%' "
                "AND sent_at >= datetime('now', '-24 hours')"
            )
            return int(cur.fetchone()[0])

    def count_linked_by_entitlement_state(self) -> dict[str, int]:
        """Linked subscribers grouped by the state their mirror last observed.

        NULL groups under `unobserved` and is NEVER folded into any state: a mirror written by a
        server predating CH2 carries no state, and reporting that as ENTITLED would manufacture
        the very reassurance this line exists to withhold.
        """
        with self._cursor() as cur:
            cur.execute(
                "SELECT COALESCE(plan_entitlement_state, 'unobserved') AS st, COUNT(*) AS n "
                "FROM subscribers WHERE linked_api_key IS NOT NULL GROUP BY st"
            )
            return {str(r["st"]): int(r["n"]) for r in cur.fetchall()}

    def count_plan_units_debited_last_24h(self) -> int:
        """Units the drainer CONFIRMED charged in the last 24h — `sent_at` set with no terminal
        error, i.e. CHARGED or ALREADY_CHARGED. A REFUSED or unlinked row carries a reason and is
        excluded: it is a decision, not a debit."""
        with self._cursor() as cur:
            cur.execute(
                "SELECT COALESCE(SUM(units), 0) FROM entitlement_outbox "
                "WHERE sent_at >= datetime('now', '-1 day') AND last_error IS NULL"
            )
            return int(cur.fetchone()[0])

    def update_plan_mirror(self, chat_id: int, state: dict, source: str) -> None:
        """Write the server's answer into the local mirror.

        `total`/`remaining` arrive as JSON `null` for an uncapped tier — stored as NULL, which CH5
        reads as "no ceiling", NEVER as zero. `plan_state_as_of` is stamped here and ONLY here: it
        is the freshness key the wall's three-state decision turns on.
        """
        import json as _json
        nxt = state.get("next_plan")
        with self._cursor() as cur:
            cur.execute(
                "UPDATE subscribers SET plan_used = ?, plan_total = ?, plan_allowed = ?, "
                "plan_limit_kind = ?, plan_period_start = ?, plan_daily_day = ?, "
                "plan_next_json = ?, plan_tier = ?, plan_entitlement_state = ?, "
                "plan_state_as_of = datetime('now'), plan_state_source = ? "
                "WHERE chat_id = ?",
                (
                    state.get("used"),
                    state.get("total"),
                    1 if state.get("allowed") else 0,
                    state.get("limit"),
                    state.get("period_start"),
                    state.get("daily_day"),
                    _json.dumps(nxt) if nxt is not None else None,
                    # OPS-BOT-LINKED-TIER-REFRESH-W1 CH2: same 200 body, same call, same cadence.
                    # `tier` has been arriving in every consume/state response all along —
                    # verified live on both routes 2026-08-21 — and was simply discarded.
                    # A body without it stores NULL, which reads as UNOBSERVED and falls back;
                    # it never overwrites a known tier with nothing.
                    state.get("tier"),
                    # CH4/CH6 — same 200 body, same call, same cadence, as `tier` before it.
                    # A body without it stores NULL, which reads as UNOBSERVED; it never
                    # overwrites a known state with nothing.
                    state.get("entitlement_state"),
                    source,
                    chat_id,
                ),
            )

    def paid_linked_chat_ids(self) -> list[sqlite3.Row]:
        """Reachable subscribers with a linked key — the poll set that keeps idle mirrors warm."""
        with self._cursor() as cur:
            cur.execute(
                "SELECT chat_id, linked_api_key, linked_tier, plan_tier, plan_state_as_of, "
                "plan_entitlement_state, "
                "lang_code, link_invalid_since, link_invalid_streak, link_downgrade_notice_at "
                "FROM subscribers "
                "WHERE linked_api_key IS NOT NULL AND bot_blocked_at IS NULL"
            )
            return list(cur.fetchall())

    def mark_plan_wall_notice_day(self, chat_id: int, day: str) -> None:
        """Stamp the DAILY wall's episode key. Separate from `quota_100_last_fired_at` because the
        daily cap re-arms every UTC day — reusing the monthly stamp would send at most one notice
        ever (CH5c)."""
        with self._cursor() as cur:
            cur.execute(
                "UPDATE subscribers SET plan_wall_notice_day = ? WHERE chat_id = ?", (day, chat_id)
            )

    # ── GROWTH-TG-QUOTA-PARITY-W1 CH2: the FREE lane's daily wall + the ladder mirror ──

    def mark_quota_day_notice(self, chat_id: int, day: str) -> None:
        """Stamp the FREE lane's DAILY-wall episode key.

        The free-lane sibling of `mark_plan_wall_notice_day`, and separate from it for the same
        reason that one is separate from `quota_100_last_fired_at`: three lanes wall on three
        clocks, so they need three stamps. Collapsing any pair silences a lane.
        """
        with self._cursor() as cur:
            cur.execute(
                "UPDATE subscribers SET quota_day_notice_day = ? WHERE chat_id = ?",
                (day, chat_id),
            )

    def get_free_tier_ladder(self) -> sqlite3.Row | None:
        """The mirrored ladder row, or None when it has never been fetched.

        None is a FACT, not an error: on a box that has not yet run a drain since the migration
        there is genuinely no mirror, and the caller serves the pinned fallbacks. It never refuses.
        """
        with self._cursor() as cur:
            try:
                cur.execute(
                    "SELECT free_monthly, free_daily, starter_price_usd, starter_monthly_calls, "
                    "starter_daily_calls, starter_price_usd_6month, pro_price_usd, "
                    "pro_monthly_calls, pro_daily_calls, pro_price_usd_6month, "
                    "lead_interval, fetched_at FROM free_tier_ladder WHERE id = 1"
                )
            except sqlite3.OperationalError:
                # A DB that predates EITHER migration. Same tolerance as the per-row mirror
                # columns — and `quota._row_get` gives the caller a second, per-column layer,
                # because a partial migration must degrade one figure rather than the ladder.
                return None
            return cur.fetchone()

    def upsert_free_tier_ladder(
        self,
        free_monthly: int,
        free_daily: int,
        starter_price_usd: float | None,
        starter_monthly_calls: int | None,
        fetched_at: str,
        *,
        starter_daily_calls: int | None = None,
        starter_price_usd_6month: float | None = None,
        pro_price_usd: float | None = None,
        pro_monthly_calls: int | None = None,
        pro_daily_calls: int | None = None,
        pro_price_usd_6month: float | None = None,
        lead_interval: str | None = None,
    ) -> LadderWindowStamp:
        """Replace the single mirror row. `id = 1` is pinned by the table's own CHECK.

        GROWTH-TG-PLAN-PICKER-W1 R2 added the six keyword-only rungs. They default to None so
        every pre-existing caller and fixture emits an IDENTICAL row — absence writes NULL, and
        `quota.resolve_ladder` reads NULL as "serve the pinned constant". Keyword-only because a
        ten-argument positional call is where a price and a call count get swapped.
        PRICING-PREPAID-FIRST-BOT-W1 added `lead_interval` on the same terms: None writes NULL.

        GROWTH-TG-FREE-ALLOWANCE-W1 (ruling Q1 = A) — THE MIRROR NEVER MOVES UNDER AN UNSTAMPED
        OPEN WINDOW. In ONE `BEGIN IMMEDIATE` transaction, before the row is replaced, every free
        window that is open (`quota`'s "not > WINDOW") and carries no `alerts_window_cap` is
        stamped with the allowance the mirror holds NOW — the one that window opened under. Only
        then does the new figure land. This is the cutover backfill, run by the only writer at
        the only moment it can matter, so it holds in any deploy order and on every future change
        in either direction. At steady state it stamps nothing: `consume_quota_atomic` stamps
        each window at its first charge. NULL-only, so it is idempotent. No mirror row yet means
        nothing to stamp from: the stamp is skipped and that is logged.
        """
        from .quota import WINDOW_DAYS  # deferred: quota imports this module at load

        with self._cursor() as cur:
            cur.execute("BEGIN IMMEDIATE")
            try:
                stamp = self._stamp_open_windows(cur, fetched_at, WINDOW_DAYS)
                self._write_free_tier_ladder(
                    cur,
                    (
                        free_monthly,
                        free_daily,
                        starter_price_usd,
                        starter_monthly_calls,
                        starter_daily_calls,
                        starter_price_usd_6month,
                        pro_price_usd,
                        pro_monthly_calls,
                        pro_daily_calls,
                        pro_price_usd_6month,
                        lead_interval,
                        fetched_at,
                    ),
                )
                cur.execute("COMMIT")
            except Exception:
                cur.execute("ROLLBACK")
                raise
        if stamp.cap is None:
            log.warning(json.dumps({
                "event": "ladder_window_caps_skipped", "reason": "no_mirror_row",
                "open_unstamped": stamp.expected,
            }))
        elif stamp.expected or stamp.stamped:
            log.warning(json.dumps({
                "event": "ladder_window_caps_stamped", "cap": stamp.cap,
                "expected": stamp.expected, "stamped": stamp.stamped,
            }))
        return stamp

    @staticmethod
    def _stamp_open_windows(
        cur: sqlite3.Cursor, now_iso: str, window_days: int
    ) -> LadderWindowStamp:
        """Inside the caller's transaction: stamp open, unstamped windows with the CURRENT mirror.

        `expected` is counted in the same transaction as the UPDATE, so `stamped` can differ from
        it only by a bug, never by a race. The open-window predicate is `quota`'s roll inverted:
        a window rolls when `now - start > WINDOW`, so it is open while `now - start <= WINDOW`.
        """
        row = cur.execute("SELECT free_monthly FROM free_tier_ladder WHERE id = 1").fetchone()
        prev = row["free_monthly"] if row is not None else None
        open_unstamped = (
            "alerts_window_cap IS NULL AND alerts_window_start IS NOT NULL "
            "AND julianday(?) - julianday(alerts_window_start) <= ?"
        )
        expected = int(
            cur.execute(
                f"SELECT COUNT(*) FROM subscribers WHERE {open_unstamped}", (now_iso, window_days)
            ).fetchone()[0]
        )
        if not isinstance(prev, int) or isinstance(prev, bool) or prev <= 0:
            return LadderWindowStamp(cap=None, expected=expected, stamped=0)
        cur.execute(
            f"UPDATE subscribers SET alerts_window_cap = ? WHERE {open_unstamped}",
            (prev, now_iso, window_days),
        )
        return LadderWindowStamp(cap=prev, expected=expected, stamped=int(cur.rowcount))

    @staticmethod
    def _write_free_tier_ladder(cur: sqlite3.Cursor, values: tuple[object, ...]) -> None:
        """The mirror row's one write statement — unchanged by GROWTH-TG-FREE-ALLOWANCE-W1.

        PRICING-PREPAID-FIRST-BOT-W1 adds `lead_interval`, written like every other rung: the
        value the parser passed, NULL when it passed None."""
        cur.execute(
            "INSERT INTO free_tier_ladder "
            "(id, free_monthly, free_daily, starter_price_usd, starter_monthly_calls, "
            " starter_daily_calls, starter_price_usd_6month, pro_price_usd, "
            " pro_monthly_calls, pro_daily_calls, pro_price_usd_6month, lead_interval, "
            " fetched_at) "
            "VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET "
            "  free_monthly = excluded.free_monthly,"
            "  free_daily = excluded.free_daily,"
            "  starter_price_usd = excluded.starter_price_usd,"
            "  starter_monthly_calls = excluded.starter_monthly_calls,"
            "  starter_daily_calls = excluded.starter_daily_calls,"
            "  starter_price_usd_6month = excluded.starter_price_usd_6month,"
            "  pro_price_usd = excluded.pro_price_usd,"
            "  pro_monthly_calls = excluded.pro_monthly_calls,"
            "  pro_daily_calls = excluded.pro_daily_calls,"
            "  pro_price_usd_6month = excluded.pro_price_usd_6month,"
            "  lead_interval = excluded.lead_interval,"
            "  fetched_at = excluded.fetched_at",
            values,
        )

    # ── GROWTH-TG-STARS-DEMAND-PROBE-W1: the demand ledger ───────────

    def record_interest(
        self, kind: str, chat_id: int, campaign: str | None, now_iso: str
    ) -> None:
        """Record that this chat wants `kind`. Idempotent per user; taps accumulate.

        🛑 ONE STATEMENT, never a read-modify-write. Two taps arriving in the same second from
        the dispatch loop and a callback would interleave a SELECT-then-UPDATE and lose one —
        the same discipline `9892083` applied to the free meter's charge, for the same reason.

        `first_at` is written ONLY on insert (the conflict clause does not touch it), so it stays
        the moment the user first asked. `campaign` likewise: the FIRST surface that converted
        them is the interesting one, and letting a later tap overwrite it would quietly turn a
        first-touch field into a last-touch field with nothing to notice. `COALESCE` fills it in
        if the first tap could not carry one.
        """
        with self._cursor() as cur:
            cur.execute(
                "INSERT INTO interest_events (kind, chat_id, campaign, first_at, last_at, taps) "
                "VALUES (?, ?, ?, ?, ?, 1) "
                "ON CONFLICT(kind, chat_id) DO UPDATE SET "
                "  taps = taps + 1,"
                "  last_at = excluded.last_at,"
                "  campaign = COALESCE(interest_events.campaign, excluded.campaign)",
                (kind, chat_id, campaign, now_iso, now_iso),
            )

    def count_interest(self, kind: str, since_iso: str) -> tuple[int, int]:
        """``(distinct_users, taps)`` for `kind` with activity at or after `since_iso`.

        Windowed on `last_at`, not `first_at`: the question the trigger answers is "is there
        demand NOW", and a user who first tapped 40 days ago and tapped again yesterday is
        current demand. Keying on `first_at` would silently retire live interest.

        `taps` sums only the rows inside the window, so it is taps-by-currently-active-users
        rather than a lifetime total — stated here because the two diverge and the digest line
        says which it renders.
        """
        with self._cursor() as cur:
            try:
                cur.execute(
                    "SELECT COUNT(*), COALESCE(SUM(taps), 0) FROM interest_events "
                    "WHERE kind = ? AND last_at >= ?",
                    (kind, since_iso),
                )
            except sqlite3.OperationalError:
                # A DB predating the migration. Zero is the honest answer, and the digest
                # renders it rather than dropping the line — a dark probe must be visible.
                return (0, 0)
            row = cur.fetchone()
            return (int(row[0] or 0), int(row[1] or 0))

    # ── BOT-ZOMBIE-W1: bot-blocked subscriber bookkeeping ────────────

    def mark_subscriber_blocked(self, chat_id: int, now_iso: str) -> None:
        """Record that bot.send_* returned Forbidden ("bot was blocked by the
        user") for this chat. Digest/stats exclude subscribers with a
        non-null ``bot_blocked_at`` so the count reflects reachable users.
        Idempotent — re-blocking just updates the timestamp."""
        with self._cursor() as cur:
            cur.execute(
                "UPDATE subscribers SET bot_blocked_at = ? WHERE chat_id = ?",
                (now_iso, chat_id),
            )

    def unmark_subscriber_blocked(self, chat_id: int) -> None:
        """Clear ``bot_blocked_at`` — called from handle_start when a previously
        blocked subscriber sends /start again (i.e. they've unblocked).
        No-op if the column was already NULL."""
        with self._cursor() as cur:
            cur.execute(
                "UPDATE subscribers SET bot_blocked_at = NULL "
                "WHERE chat_id = ? AND bot_blocked_at IS NOT NULL",
                (chat_id,),
            )

    def count_active_subscribers(self) -> int:
        """Count subscribers who haven't blocked the bot."""
        with self._cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM subscribers WHERE bot_blocked_at IS NULL")
            return int(cur.fetchone()[0])

    def count_blocked_subscribers(self) -> int:
        """Count subscribers who HAVE blocked the bot (zombies)."""
        with self._cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM subscribers WHERE bot_blocked_at IS NOT NULL")
            return int(cur.fetchone()[0])

    # ── TG-STOP-PAUSE-W1: `/stop` pauses every bot-initiated message ──────────

    def pause_chat(self, chat_id: int, now_iso: str) -> bool:
        """Pause this chat. True if it was running and is now paused; False if it was already
        paused or has no subscriber row (the caller upserts first). Writes `paused_at` only:
        watches, scan watches and every other column stay exactly as they were."""
        with self._cursor() as cur:
            cur.execute(
                "UPDATE subscribers SET paused_at = ? WHERE chat_id = ? AND paused_at IS NULL",
                (now_iso, chat_id),
            )
            return cur.rowcount > 0

    def resume_chat(self, chat_id: int) -> bool:
        """Clear this chat's pause. True if it was paused; False if it was not (a stale Resume
        tap, a `/start` from a running chat). Nothing skipped while paused is queued anywhere,
        so there is nothing to send here."""
        with self._cursor() as cur:
            cur.execute(
                "UPDATE subscribers SET paused_at = NULL "
                "WHERE chat_id = ? AND paused_at IS NOT NULL",
                (chat_id,),
            )
            return cur.rowcount > 0

    def is_paused(self, chat_id: int) -> bool:
        """Whether this chat asked not to be messaged. Raises on a read error: the ONE deciding
        reader, `outbound.py`, turns that into a refusal rather than guessing."""
        with self._cursor() as cur:
            cur.execute("SELECT paused_at FROM subscribers WHERE chat_id = ?", (chat_id,))
            row = cur.fetchone()
            return row is not None and row[0] is not None

    def count_paused_subscribers(self) -> int:
        """Chats paused right now — the digest's `⏸️ Paused (/stop)` figure. A point-in-time
        state, not a 24h window. A paused chat that later blocked the bot still counts: it is
        still paused, and the two series are never combined."""
        with self._cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM subscribers WHERE paused_at IS NOT NULL")
            return int(cur.fetchone()[0])

    # ── TG-BLOCK-MOMENTS-W1: the moment Telegram reports ──────────

    def record_chat_member_event(
        self,
        *,
        update_id: int,
        chat_id: int,
        event: str,
        old_status: str,
        new_status: str,
        event_at: str,
        last_delivery_kind: str | None,
        last_delivery_at: str | None,
        hours_since_start: float | None,
        ever_configured: int,
        ever_walled: int,
        lifetime_delivered: int,
    ) -> bool:
        """Write one `chat_member_events` row. Returns whether it landed.

        This helper WRITES and never derives: every value comes from `chat_member.block_context`.
        `ON CONFLICT(update_id) DO NOTHING` — scoped to the one identity, never a blanket
        `OR IGNORE` that would also swallow a CHECK violation — so a redelivered update inserts
        nothing and the first record of an update stays the true one."""
        with self._cursor() as cur:
            cur.execute(
                "INSERT INTO chat_member_events (update_id, chat_id, event, old_status, new_status,"
                " event_at, last_delivery_kind, last_delivery_at, hours_since_start,"
                " ever_configured, ever_walled, lifetime_delivered)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(update_id) DO NOTHING",
                (
                    update_id, chat_id, event, old_status, new_status, event_at,
                    last_delivery_kind, last_delivery_at, hours_since_start,
                    ever_configured, ever_walled, lifetime_delivered,
                ),
            )
            return cur.rowcount == 1

    def chat_member_summary(self, since_iso: str) -> ChatMemberSummary:
        """`summarize_chat_member_events` for the operator digest. A DB without the table reads
        as zeros, and the digest still renders the line — a dark record must stay visible."""
        with self._cursor() as cur:
            try:
                return summarize_chat_member_events(cur, since_iso)
            except sqlite3.OperationalError as e:
                if "no such table" not in str(e).lower():
                    raise
                return ChatMemberSummary.empty()

    # ── BOT-DIGEST-LAST24H-W1: per-alert log for rolling-24h digest ──

    def record_alert_fired(self, chat_id: int, kind: str, source: str = "watch") -> int:
        """Record one successful Telegram alert delivery for the rolling-24h
        digest count. ``kind`` ∈ {'regime', 'call'}; ``source`` ∈
        ALLOWED_ALERT_SOURCES discriminates the delivery path (watch push /
        scanwatch digest / on-demand scan; webhook+batch reserved). Quota-
        exhausted notices are operator UX nudges, not signal volume, so they are
        NOT recorded. ``fired_at`` defaults to ``datetime('now')`` (UTC).

        RETURNS the new ``alerts_fired.id`` (PRICING-BOT-DELIVERY-METERING-W1 CH4b). That id IS
        the entitlement idempotency source: ``bot:<chat_id>:<id>``. It is an
        INTEGER PRIMARY KEY AUTOINCREMENT written on exactly the event being billed, so it is
        globally unique per bot and monotonic — no clock, no UUID, no counter. Existing callers
        that ignore the return value are unaffected.
        Prefer the ``quota.record_call_delivered`` / ``record_regime_delivered``
        recorders (BOT-DIGEST-COUNT-ALL-CALLS-W1) so every delivery both logs
        here AND meters quota from ONE seam — do not call this raw on a new path."""
        if kind not in ("regime", "call"):
            raise ValueError(f"alerts_fired.kind must be 'regime' or 'call', got {kind!r}")
        if source not in ALLOWED_ALERT_SOURCES:
            raise ValueError(
                f"alerts_fired.source must be one of {sorted(ALLOWED_ALERT_SOURCES)}, got {source!r}"
            )
        with self._cursor() as cur:
            cur.execute(
                "INSERT INTO alerts_fired(chat_id, kind, source) VALUES (?, ?, ?)",
                (chat_id, kind, source),
            )
            return int(cur.lastrowid or 0)

    def count_alerts_fired_last_24h(self) -> tuple[int, int]:
        """Return ``(regime_count, call_count)`` for the rolling-24h window
        ending now. UTC throughout; SQLite ``datetime('now')`` is UTC by
        default, matching the digest cron fire time (03:00 UTC nightly)."""
        with self._cursor() as cur:
            cur.execute(
                "SELECT kind, COUNT(*) FROM alerts_fired "
                "WHERE fired_at >= datetime('now', '-1 day') "
                "GROUP BY kind"
            )
            counts = {row[0]: int(row[1]) for row in cur.fetchall()}
        return counts.get("regime", 0), counts.get("call", 0)

    # ── BOT-DIGEST-QUOTA-NOTICES-W1: per-notice log for rolling-24h digest ──

    def record_quota_notice_fired(self, chat_id: int, limit_kind: str | None = None) -> None:
        """Record one successfully-delivered quota-exhausted notice for the
        rolling-24h digest line. Called from ``alert_engine`` AFTER the
        Telegram API returns OK on the quota-exhausted trade-call branch —
        failed sends are not counted. Distinct from ``record_alert_fired``:
        these are operator-UX nudges (the watcher is at their free cap),
        NOT signal volume, so they live in their own table and never
        inflate the regime/call counts. ``fired_at`` defaults to
        ``datetime('now')`` (UTC) at the DB layer.

        ``limit_kind`` ∈ {'monthly', 'daily', None} — WHICH wall fired.

        🛑 THIS IS THE ONLY DURABLE RECORD THAT A DAILY WALL BOUND. `alerts_fired` cannot
        show it: refusals never reach that table, so it is censored at the cap by
        construction. `subscribers.quota_day_notice_day` holds only the LAST such day and is
        overwritten. Without this column `GROWTH-TG-DAILY-CAP-IMPACT-W1` would read a
        confident zero regardless of the truth. See QUOTA_NOTICE_LIMIT_KIND_MIGRATIONS.

        Defaulted so the paid lane's callers keep working unchanged; None means "not recorded"
        and is what every pre-2026-08-27 row carries."""
        with self._cursor() as cur:
            cur.execute(
                "INSERT INTO quota_notices_fired(chat_id, limit_kind) VALUES (?, ?)",
                (chat_id, limit_kind),
            )

    def count_quota_notices_last_24h(self) -> int:
        """Return the count of quota-exhausted notices delivered in the
        rolling-24h window ending now. UTC throughout (SQLite
        ``datetime('now')`` is UTC), matching the 03:00-UTC digest fire."""
        with self._cursor() as cur:
            cur.execute(
                "SELECT COUNT(*) FROM quota_notices_fired "
                "WHERE fired_at >= datetime('now', '-1 day')"
            )
            return int(cur.fetchone()[0])

    def set_watch_last_call(
        self,
        chat_id: int,
        coin: str,
        timeframe: str,
        exchange: str,
        call: str | None,
        confidence: int | None,
    ) -> None:
        """TG-WATCH-DEDUP-W1 — remember the BUY/SELL just delivered on this watch, or forget it
        (None, None) so that the next one is sent whatever it says."""
        with self._cursor() as cur:
            cur.execute(
                """
                UPDATE watchlists SET last_sent_call = ?, last_sent_confidence = ?
                WHERE chat_id = ? AND coin = ? AND timeframe = ? AND exchange = ?
                """,
                (call, confidence, chat_id, coin, timeframe, exchange),
            )

    def update_watch_after_fetch(
        self,
        chat_id: int,
        coin: str,
        timeframe: str,
        exchange: str,
        last_verdict: str,
        last_verdict_streak: int,
        regime_last_seen: str | None,
        *,
        regime_tf_read: str | None = None,
        regime_bar_epoch: int | None = None,
        clear_regime_pending: bool = False,
    ) -> int | None:
        """Stamp the bucket as SERVICED. Returns the epoch actually written to
        `last_fetched_at` (RETURNING — the dispatch ledger records this exact value as
        `fired_epoch`, never a second clock read), or None when the row is gone.

        TG-REGIME-15M-W1: `regime_tf_read` / `regime_bar_epoch` are written when given and kept
        when None (a calls-only tick, or a tick whose regime read came back empty);
        `clear_regime_pending` is the re-baseline's reset."""
        with self._cursor() as cur:
            row = cur.execute(
                """
                UPDATE watchlists
                SET last_fetched_at = datetime('now'),
                    last_verdict = ?,
                    last_verdict_streak = ?,
                    regime_last_seen = COALESCE(?, regime_last_seen),
                    fetch_fail_streak = 0,
                    regime_tf_read = COALESCE(?, regime_tf_read),
                    regime_bar_epoch = COALESCE(?, regime_bar_epoch),
                    regime_pending = CASE WHEN ? THEN NULL ELSE regime_pending END
                WHERE chat_id = ? AND coin = ? AND timeframe = ? AND exchange = ?
                RETURNING last_fetched_at
                """,
                (
                    last_verdict, last_verdict_streak, regime_last_seen,
                    regime_tf_read, regime_bar_epoch, int(clear_regime_pending),
                    chat_id, coin, timeframe, exchange,
                ),
            ).fetchone()
        return None if row is None else _iso_to_epoch(row["last_fetched_at"])

    def record_dispatch_dispositions(self, rows: Sequence[tuple]) -> int:
        """OPS-CLOSEDBAR-DISPATCH-OFFSET-INCIDENT-W2 R1 — write one tick's dispositions.

        Each tuple is `(chat_id, coin, timeframe, exchange, bucket_epoch, disposition, due_epoch,
        tick, tick, fired_epoch)`. ONE transaction, one `executemany`, so a tick's account is
        written whole or not at all — a half-written tick would read as rows the dispatcher never
        acted on. Returns the number of rows written.
        """
        if not rows:
            return 0
        with self._cursor() as cur:
            cur.execute("BEGIN IMMEDIATE")
            try:
                cur.executemany(_DISPATCH_LEDGER_UPSERT, rows)
            except BaseException:
                cur.execute("ROLLBACK")
                raise
            cur.execute("COMMIT")
        return len(rows)

    def prune_dispatch_ledger(self, before_epoch: int) -> int:
        """Drop ledger rows whose bucket opened before `before_epoch` (retention, R11). Keyed on
        `bucket_epoch` so the delete walks `idx_dispatch_ledger_bucket`."""
        with self._cursor() as cur:
            cur.execute("DELETE FROM dispatch_ledger WHERE bucket_epoch < ?", (int(before_epoch),))
            return int(cur.rowcount)

    def consume_quota_atomic(
        self,
        chat_id: int,
        units: int,
        monthly_total: int,
        day_key: str,
        now_iso: str,
        *,
        window_cap: int,
    ) -> tuple[int, int, int, str | None] | None:
        """OPS-BOT-DISPATCH-LATENCY-W1 CH2 — the free meter's charge, as ONE statement.

        GROWTH-TG-FREE-ALLOWANCE-W1: `window_cap` is the LIVE free allowance (the ladder, never
        the effective total). It is stamped with the same COALESCE that stamps
        `alerts_window_start`, so the charge that opens a window records the allowance that window
        opened with, and no later charge in that window can overwrite it. Keyword-only and
        required: a caller cannot forget it and silently open an unstamped window.

        `consume_quota` was a read-modify-write: `get_quota_state` read `alert_count`, Python
        computed `used + units`, and an UPDATE wrote the ABSOLUTE result. Two charges
        interleaving on one subscriber therefore both read N and both wrote N+1 — one delivered
        alert billed to nobody.

        That is not theoretical here and it does not need concurrency inside the engine to
        happen: `record_call_delivered` is called from the cron engine AND from `handlers.py`
        inside the separate, always-running `algovault-bot.service`, and both open the SAME
        `/var/lib/algovault-bot/state.db`. A user pressing a button while their watch tick
        fires is the whole reproduction.

        Every counter is now RELATIVE and derived inside the statement. SQLite evaluates every
        SET expression against the row's PRE-UPDATE values, so `alert_count` on the right-hand
        side of the bonus arm is the same snapshot the monthly arm used — the two cannot
        disagree, which a two-statement version could not guarantee at any isolation level we
        control.

        Precedent for the idiom, on this very table, three columns away:
        `increment_total_call_alerts` / `increment_total_regime_alerts` /
        `increment_total_ctas_shown` (`UPDATE … SET col = col + 1 … RETURNING col`). The
        counters that fund the product were the ones still doing it the unsafe way.

        `referral_bonus_remaining` is covered deliberately, not incidentally: it carries granted
        user value, so fixing only `alert_count` would close the lost-update class on the
        counter nobody was losing and leave it open on the one that costs a user something.

        Returns `(alert_count, referral_bonus_remaining, alerts_day_count, alerts_window_start)`
        after the write, or None when no such subscriber exists.
        """
        # The monthly charge: capped at remaining headroom ONLY when a bonus pool exists, which
        # is what makes the overflow land on the bonus. With no pool the meter is uncapped and
        # the user crosses the wall — byte-identical to the pre-wave Python for that (today:
        # 100%) base, which is why this reads as two arms rather than one tidy expression.
        monthly_charge = (
            "CASE WHEN COALESCE(referral_bonus_remaining, 0) > 0 "
            "THEN MIN(?, MAX(0, ? - alert_count)) ELSE ? END"
        )
        sql = f"""
            UPDATE subscribers
            SET alert_count = alert_count + ({monthly_charge}),
                referral_bonus_remaining =
                    CASE WHEN COALESCE(referral_bonus_remaining, 0) > 0
                         THEN MAX(0, referral_bonus_remaining - (? - ({monthly_charge})))
                         ELSE 0 END,
                -- Rolled on WRITE as well as on read: a stale day contributes 0, so a
                -- subscriber walled yesterday is served today with nothing having run overnight.
                alerts_day_count =
                    CASE WHEN alerts_day = ? THEN COALESCE(alerts_day_count, 0) ELSE 0 END + ?,
                alerts_day = ?,
                -- Replaces the `if state.window_start is None` branch. COALESCE is the same
                -- decision expressed atomically, so two first-charges cannot each start a window.
                alerts_window_start = COALESCE(alerts_window_start, ?),
                -- …and the allowance that window opened with, by the same idiom in the same
                -- statement (GROWTH-TG-FREE-ALLOWANCE-W1).
                alerts_window_cap = COALESCE(alerts_window_cap, ?)
            WHERE chat_id = ?
            RETURNING alert_count, referral_bonus_remaining, alerts_day_count, alerts_window_start
        """
        params = (
            units, monthly_total, units,               # monthly arm
            units, units, monthly_total, units,        # bonus arm (units, then the same CASE)
            day_key, units, day_key,                   # daily meter
            now_iso, window_cap, chat_id,
        )
        with self._cursor() as cur:
            row = cur.execute(sql, params).fetchone()
        if row is None:
            return None
        return (
            int(row["alert_count"] or 0),
            int(row["referral_bonus_remaining"] or 0),
            int(row["alerts_day_count"] or 0),
            row["alerts_window_start"],
        )

    def record_fetch_failure(
        self,
        chat_id: int,
        coin: str,
        timeframe: str,
        exchange: str,
        last_verdict: str,
        last_verdict_streak: int,
        regime_last_seen: str | None,
        max_attempts: int = MAX_FETCH_ATTEMPTS_PER_BUCKET,
        *,
        regime_tf_read: str | None = None,
        regime_bar_epoch: int | None = None,
        clear_regime_pending: bool = False,
    ) -> tuple[int, bool, int | None]:
        """The failure counterpart of :meth:`update_watch_after_fetch`.

        Persists what the tick LEARNED (verdict / streak / regime_last_seen — flap-suppression
        state, which must survive a non-delivery exactly as it survives a quota refusal) while
        holding the dispatch bucket OPEN so the row is retried on the next tick.

        Returns ``(attempts_used, bucket_advanced, stamped_epoch)``. ``stamped_epoch`` is the
        `last_fetched_at` the give-up tick wrote (RETURNING), and None whenever the bucket was
        held open — the dispatch ledger records it as that tick's `fired_epoch`.

        ONE STATEMENT, deliberately. Read-then-write here would be a lost-update race against
        the interactive `algovault-bot.service`, which shares this database file — the same
        class `AOE-RETUNE-IDEMPOTENCY-W1` ruled on ("a last line of defence may not have a race
        in it"). Both CASE arms read the PRE-update `fetch_fail_streak`, so the increment, the
        give-up test and the reset are one atomic decision.

        On the give-up tick the counter returns to 0 rather than staying at the cap: the cap is
        per BUCKET, and the bucket is over the moment `last_fetched_at` advances.
        """
        with self._cursor() as cur:
            row = cur.execute(
                """
                UPDATE watchlists
                SET last_verdict = ?,
                    last_verdict_streak = ?,
                    regime_last_seen = COALESCE(?, regime_last_seen),
                    fetch_fail_streak =
                        CASE WHEN fetch_fail_streak + 1 >= ? THEN 0
                             ELSE fetch_fail_streak + 1 END,
                    last_fetched_at =
                        CASE WHEN fetch_fail_streak + 1 >= ? THEN datetime('now')
                             ELSE last_fetched_at END,
                    regime_tf_read = COALESCE(?, regime_tf_read),
                    regime_bar_epoch = COALESCE(?, regime_bar_epoch),
                    regime_pending = CASE WHEN ? THEN NULL ELSE regime_pending END
                WHERE chat_id = ? AND coin = ? AND timeframe = ? AND exchange = ?
                RETURNING fetch_fail_streak, last_fetched_at
                """,
                (
                    last_verdict, last_verdict_streak, regime_last_seen,
                    max_attempts, max_attempts,
                    regime_tf_read, regime_bar_epoch, int(clear_regime_pending),
                    chat_id, coin, timeframe, exchange,
                ),
            ).fetchone()
        if row is None:
            # Row deleted mid-tick (an /unwatch between dispatch and failure). Nothing to
            # retry and nothing to hold open.
            return (0, True, None)
        # fetch_fail_streak reads 0 on the give-up tick, so derive `advanced` from the counter
        # rather than re-reading the clock: 0 after a failure means the CASE took the cap arm.
        advanced = row["fetch_fail_streak"] == 0
        stamped = _iso_to_epoch(row["last_fetched_at"]) if advanced else None
        return (max_attempts if advanced else row["fetch_fail_streak"], advanced, stamped)
