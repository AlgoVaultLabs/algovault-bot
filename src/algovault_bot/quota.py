"""Bot-side per-user quota tracking (D1-C).

signal-MCP's free tier is keyed by IP hash (one bucket per request IP). The
bot calls signal-MCP from one Hetzner host → all bot users would share one
bucket. D1-C resolves this by:

1. Bot calls signal-MCP with the X-AlgoVault-Internal-Key header → maps to
   ``tier:'internal'`` server-side → quota counter bypassed.
2. Bot enforces the user-facing 100 calls/month cap **here**, in its own
   SQLite ``subscribers`` table.

Calendar-month windowing matches signal-MCP's existing ``MONTH_MS`` rolling
30-day model: at first trade-call alert each new window, ``alerts_window_start``
is set to the current ``datetime('now')``; subsequent calls in the same
30-day window increment ``alert_count``.

Both **trade-call alerts (BUY/SELL)** and **regime-shift alerts** that actually
fire consume quota — parity with signal-MCP, which meters get_trade_call
(non-HOLD), get_market_regime, and scan_funding_arb alike. Only **HOLD trade
calls** stay free (silent, no tick), mirroring signal-MCP's free-HOLD policy in
``getTradeSignal``.

QUOTA-CONSISTENCY-COUNT-ALL-W1 (2026-06-08): corrected the prior premise that
regime alerts were free. (Funding-arb / market-scan are not yet bot features —
metering for those is deferred to a follow-up wave.)

BOT-QUOTA-REFUSAL-SEAM-W1 (2026-08-16): this module also owns the REFUSAL
side of the meter. See ``refuse_and_notify`` below — before it, three push
lanes each re-derived "is this user out of quota?" independently and drifted
to three different answers (silent-refuse / silent-refuse-and-invisible /
never-refuse-at-all), leaving two walled users refused ~10,000 times without
ever being told. Both halves of the meter now live here.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Final, Literal, NamedTuple

from telegram import InlineKeyboardMarkup

from .db import Database
# GROWTH-TG-NOTICE-COMPOSER-AND-WALL-CADENCE-W1-V2 CH1 R2c — `plan_picker_kb`, `signup_url` and
# `format_paywall_body` all left this module in the same edit, and their absence IS the wave.
# (`format_paywall_body` lived in `paywall.py`, which OPS-BOT-DEAD-SURFACE-SWEEP-W1 deleted once
# it had been a docstring-only tombstone with zero importers for a day; its two reachable
# levels are `notices.compose_wall`. Do not go looking for the file.)
# This file decides WHETHER to refuse and stamps that it did; `notices.py` decides what the
# refusal SAYS and what it attaches. While the keyboard was built here and the body there, the
# free wall could ship — and did — a working button beside a scheme-less URL in its own text.
# TYPE_CHECKING-only: `notices` imports this module's pure helpers, so a runtime import here
# would close a cycle. The composers themselves are imported lazily inside the two builders —
# a deferred import inside the function body, which is how this package breaks an import cycle
# when a `TYPE_CHECKING` guard cannot (the value is needed at runtime, not just for typing).
if TYPE_CHECKING:  # pragma: no cover - typing only
    from .notices import MoneyNotice

from .messages import TOP_SELF_SERVE_EN, TOP_SELF_SERVE_ID, TOP_SELF_SERVE_ZH


log = logging.getLogger(__name__)

# GROWTH-TG-QUOTA-PARITY-W1 CH2b (2026-08-27) — these four are PINNED FALLBACKS, not the answer.
#
# The live values come from the ladder mirror (`free_tier_ladder`, refreshed by the entitlement
# drain from signal-MCP's `GET /api/plans/public`, whose SoT is `src/lib/plans.ts`). These are what
# we SERVE when that mirror is absent or stale — never a reason to refuse anyone.
#
# 🛑 They must EQUAL the live ladder at ship time, and `tests/test_ladder_client.py` asserts
# exactly that against the endpoint's real response. A fallback that has drifted from the thing it
# stands in for is the same defect as a hand-typed constant, wearing a different coat.
#
# PER-SURFACE since GROWTH-TG-FREE-ALLOWANCE-W1 (Mr.1, 2026-10-08: "Lower the Telegram free limit
# from 200 to 100"). The 2026-08-27 ruling had unified the allowance by pointing the bot at the
# API's figure, which coupled the two surfaces: moving either moved both. The bot now mirrors its
# OWN figure, `free.telegram.monthly_alerts` / `daily_alerts`, and these pinned values must equal
# THAT live — not the API's `free.monthly_calls`, which stays where it is. The daily cap is the
# API's, derived and unchanged. The UNIT rule survives untouched: the API meters a returned verdict
# (a HOLD is a call); the bot meters a DELIVERED ALERT (a silent HOLD costs nothing) — Rules 1 + 3
# of `docs/METERING-DIVERGENCE.md`.
#
# A chat's window keeps the allowance it OPENED with (`subscribers.alerts_window_cap`), so moving
# this constant — or the mirror — never walls anyone mid-window. See `effective_free_total`.
FREE_TIER_MONTHLY_QUOTA: Final = 100
FREE_TIER_DAILY_QUOTA: Final = 100
#: Starter rung, mirrored for COPY only — it gates nothing. CH3 renders the upgrade line from it.
STARTER_PRICE_USD: Final = 9.99
STARTER_MONTHLY_CALLS: Final = 10_000

# GROWTH-TG-PLAN-PICKER-W1 R2 — the rest of the four-SKU ladder, pinned on the same terms as the
# two above: COPY ONLY, gating nothing, and they SERVE when the mirror is absent or stale.
#
# RE-EXPORTED, not defined here, and this module stays the place to import them from. They live in
# the leaf `plan_ladder.py` for one measured reason: `messages.welcome_message` needs the six-month
# total as a DEFAULT ARGUMENT, defaults are evaluated at `def` time, and `quota` imports `messages`
# — so the deferred-import trick this module uses for its own `notices` cycle cannot supply one.
# The only
# alternative was hand-typing 39.90 a second time in `messages.py`, which is the `_TIER_QUOTA`
# defect this wave exists to retire. See that module's docstring for the full argument.
#
# Before this wave the two six-month totals were hand-typed inside shipped copy strings, because
# `/api/plans/public` carried no prepay field. R1 of this wave added `price_usd_6month` to that
# endpoint, so they are mirrored now and these constants are the fallback, not the source.
from .plan_ladder import (  # noqa: E402  (re-export beside its siblings, not at the import block)
    LEAD_INTERVAL,
    PRO_DAILY_CALLS,
    PRO_MONTHLY_CALLS,
    PRO_PRICE_6MONTH_USD,
    PRO_PRICE_USD,
    STARTER_DAILY_CALLS,
    STARTER_PRICE_6MONTH_USD,
    BillingInterval,
    billing_interval,
)

__all__ = [
    "LEAD_INTERVAL",
    "PRO_DAILY_CALLS",
    "PRO_MONTHLY_CALLS",
    "PRO_PRICE_6MONTH_USD",
    "PRO_PRICE_USD",
    "STARTER_DAILY_CALLS",
    "STARTER_PRICE_6MONTH_USD",
    "BillingInterval",
]

WINDOW_DAYS: Final = 30
WINDOW = timedelta(days=WINDOW_DAYS)

# BOT-W2 C3, amended by PRICING-BOT-DELIVERY-METERING-W1 (2026-08-17).
#
# Paid tiers bypass the bot-side 100/mo cap — that part is unchanged, and it is why the free
# meter never ticks for them. What changed is the other half: a paid-linked delivery now DEBITS
# the subscriber's plan allowance through the entitlement primitive, and the subscriber is HARD
# WALLED at the plan ceiling (architect ruling R-1). The old claim here — that paid users got
# uncapped bot pushes — is retired, and so are the per-tier figures that used to sit in this
# comment: they named a ladder the server had already moved past, i.e. they had been wrong for
# every linked subscriber since.
#
# The ladder's SoT is signal-MCP's `src/lib/plans.ts`, reached through the entitlement API. It is
# deliberately NOT restated here — a restated number is a number that goes stale, which is the
# whole reason gate leg L4b now fails a ladder-shaped run of figures in a comment.
PAID_TIERS: Final[frozenset[str]] = frozenset({"starter", "pro", "enterprise", "x402"})

# PRICING-BOT-DELIVERY-METERING-W1 CH5 — how old a plan mirror may be before the wall stops
# trusting it. THE SoT: `entitlement_drain` imports this rather than keeping its own copy, because
# two thresholds that must agree are two thresholds that will drift.
PLAN_MIRROR_STALE_AFTER: Final = timedelta(minutes=90)

# GROWTH-TG-QUOTA-PARITY-W1 CH2 — how old the LADDER mirror may be before the meter falls back to
# the pinned constants above.
#
# 🛑 DELIBERATELY NOT `PLAN_MIRROR_STALE_AFTER`, and these two must never be "aligned". They answer
# different questions. The plan mirror is a PER-SUBSCRIBER entitlement whose staleness means "this
# person's allowance may have changed while we were not looking" — 90 minutes is right for that.
# The ladder is near-static CONFIG that moves maybe monthly and identically for everyone; a
# 90-minute TTL would drop the whole free base to the fallback on any drain hiccup, for a value
# that had not changed. Two thresholds that answer different questions are not drift.
LADDER_STALE_AFTER: Final = timedelta(days=7)

#: Where an effective tier came from. Carried beside the value so a caller can say "last
#: known" rather than implying the server confirmed it a moment ago.
TierSource = Literal["mirror", "link", "unknown"]


class PlanState(Enum):
    """Three states, not two — the whole point of this chapter.

    A boolean cannot distinguish "the server says no" from "we could not ask", and collapsing them
    is how a paying customer gets walled by a network blip. Same discipline as
    `verification-gates.md`'s exit-3, applied to a live serving path, and the same lesson as the
    prior wave's `?? 0` rendering: an absent value is not a zero.
    """

    ALLOW = "allow"
    REFUSE = "refuse"
    INDETERMINATE = "indeterminate"


@dataclass
class QuotaState:
    used: int
    total: int
    window_start: datetime | None
    pct_used: float
    # BOT-W2 C3 — set when subscribers.linked_tier is in PAID_TIERS.
    # Engine reads this to skip the quota gate + the quota line in the alert
    # message + all 75/90/100% CTAs (the user is already paying).
    linked_tier: str | None = None
    # BOT-ALERT-CLEANUP-W1 — last-fired timestamps for the soft 75% / urgent
    # 90% trade-call CTAs. ``cta.trade_call_cta_text`` uses these to enforce a
    # 24h-per-threshold throttle so users see at most one nudge per threshold
    # per day. Both are ``None`` until the threshold first fires.
    quota_75_last_fired_at: datetime | None = None
    quota_90_last_fired_at: datetime | None = None
    # BOT-QUOTA-REFUSAL-SEAM-W1 — when this subscriber was last TOLD they hit the
    # wall. Compared against ``window_start`` by ``_notice_due`` so the notice fires
    # once per exhaustion episode. None = never told (a walled user with None here
    # is the exact population this wave found refused ~10,000 times in silence).
    quota_100_last_fired_at: datetime | None = None
    # TG-REFERRAL-W1 (C2) — bot-side referee bonus-call pool (persistent; NOT
    # window-reset). Drawn AFTER the monthly free `total` by consume_quota, and
    # it extends `remaining`/`exhausted`. 0 for everyone who wasn't referred →
    # byte-identical behaviour for the existing free/paid base.
    referral_bonus_remaining: int = 0
    # TG-REFERRAL-W1 (C3) — last value-moment referral-nudge timestamp; the 7d
    # throttle lives in cta.referral_nudge_text. None until the first nudge fires.
    referral_nudge_last_at: datetime | None = None
    # PRICING-BOT-DELIVERY-METERING-W1 CH5 — the PLAN MIRROR: a local copy of the server's answer
    # for a paid-linked subscriber, refreshed by the drainer.
    # 🛑 EVERY field below MUST keep a default. The existing suite constructs QuotaState
    # POSITIONALLY (e.g. `QuotaState(47, 100, now, 0.47)`), so a non-defaulted field breaks the
    # whole suite at construction rather than at the assertion.
    plan_used: int | None = None
    plan_total: int | None = None          # None = no ceiling (uncapped tier), NEVER zero
    plan_allowed: int | None = None        # 0/1 as stored
    plan_limit_kind: str | None = None     # 'monthly' | 'daily' | None
    plan_period_start: str | None = None   # monthly episode key
    plan_daily_day: str | None = None      # daily episode key
    plan_next_json: str | None = None      # verbatim next_plan JSON from the server
    plan_state_as_of: datetime | None = None   # None = NEVER OBSERVED
    plan_wall_notice_day: str | None = None    # UTC date of the last DAILY-wall notice
    # OPS-BOT-LINKED-TIER-REFRESH-W1 CH2 — the server's CURRENT tier, from the same response
    # and stamped by the same `plan_state_as_of`. None = unobserved. Read it through
    # `effective_tier`, never directly: the fallback to `linked_tier` is the whole contract.
    plan_tier: str | None = None
    # GROWTH-TG-QUOTA-PARITY-W1 CH2c — the FREE lane's DAILY meter. `day_total` defaults to the
    # pinned fallback rather than to None: a meter with no ceiling is not a meter, and every
    # construction site that does not pass one is one the ladder has not reached yet.
    #
    # 🛑 These keep defaults for the reason stated above — the suite constructs QuotaState
    # POSITIONALLY (`QuotaState(47, 100, now, 0.47)`), so a non-defaulted field here breaks every
    # such test at CONSTRUCTION, before any assertion runs, and the failure names the wrong thing.
    day_used: int = 0
    day_total: int = FREE_TIER_DAILY_QUOTA
    #: UTC date of the last DAILY-wall notice. The daily lane's episode key — see `_notice_due`.
    quota_day_notice_day: str | None = None
    # CH3 renders the upgrade line from these. COPY ONLY — neither gates anything.
    starter_price_usd: float = STARTER_PRICE_USD
    starter_monthly_calls: int = STARTER_MONTHLY_CALLS
    # GROWTH-TG-PLAN-PICKER-W1 R2 — the six-month total, carried exactly the way the two above
    # are. It retires the `$39.90/6mo` string that `cta.py` hand-typed beside them, which was the
    # last figure in this lane bound to the server's ladder by nothing at all.
    #
    # 🛑 It keeps a default for the same reason they do: the suite constructs QuotaState
    # POSITIONALLY, so a non-defaulted field breaks every such test at CONSTRUCTION.
    starter_price_usd_6month: float = STARTER_PRICE_6MONTH_USD
    # GROWTH-TG-FREE-ALLOWANCE-W1 — `total` is the EFFECTIVE allowance (`effective_free_total`).
    # These carry its two inputs: the LIVE ladder value, which is what a charge that opens a window
    # must stamp (never `total`), and the window's own stamp, for observability. Defaulted for the
    # positional-construction reason above.
    free_monthly_live: int = FREE_TIER_MONTHLY_QUOTA
    window_cap: int | None = None

    @property
    def plan_state(self) -> PlanState:
        """The paid lane's three-state read of the mirror.

        INDETERMINATE covers BOTH "never observed" (`plan_state_as_of is None`) and "too old to
        trust". Both mean the same thing operationally: we do not currently know, so we must not
        refuse. Only a FRESH mirror may wall anyone.
        """
        if self.plan_state_as_of is None:
            return PlanState.INDETERMINATE
        if (_now() - self.plan_state_as_of) > PLAN_MIRROR_STALE_AFTER:
            return PlanState.INDETERMINATE
        return PlanState.ALLOW if self.plan_allowed else PlanState.REFUSE

    @property
    def effective_tier(self) -> EffectiveTier:
        """THE tier of this subscriber, and where it came from. See `_derive_tier`.

        🛑 THIS IS FOR LABELS, NOT FOR ENTITLEMENT. `is_paid` / `remaining` / `exhausted`
        below deliberately keep reading `linked_tier`, and that is not an oversight to be
        tidied up later:

          - The two agree on PAID_TIERS MEMBERSHIP in every reachable state, so nothing is
            gained. `plan_tier` is only ever written from an entitlement 200, whose `tier`
            comes from the same `validateApiKey` that must have returned a paid tier for the
            call to succeed at all — a 404 never reaches `update_plan_mirror`.
          - What WOULD change is the failure mode. Routing entitlement through the mirror
            means any future server response carrying a non-paid `tier` instantly strips paid
            treatment, with no grace window and no notice — a downgrade on a single
            observation, which is precisely what Build Rule 5 and CH3's 72h streak exist to
            prevent. Membership must move only through the lifecycle.

        The defect this wave fixes is a wrong LABEL, and the label is what re-points here.
        """
        return _derive_tier(self.plan_tier, self.plan_state_as_of, self.linked_tier)

    @property
    def remaining(self) -> int:
        if self.linked_tier in PAID_TIERS:
            # Project the PLAN's headroom when the mirror is fresh and the tier is capped.
            # `plan_total is None` means NO CEILING — never zero — so it falls through to the
            # effectively-uncapped sentinel rather than rendering a wall.
            if (
                self.plan_state is not PlanState.INDETERMINATE
                and self.plan_total is not None
                and self.plan_used is not None
            ):
                return max(0, self.plan_total - self.plan_used)
            return 10**9  # unknown or uncapped — never present a ceiling we cannot prove
        return max(0, self.total - self.used) + self.referral_bonus_remaining

    @property
    def monthly_exhausted(self) -> bool:
        """The FREE lane's 30-day rolling meter, bonus pool included."""
        return self.used >= self.total and self.referral_bonus_remaining <= 0

    @property
    def daily_exhausted(self) -> bool:
        """The FREE lane's UTC-day meter.

        🛑 The referral bonus does NOT lift this cap, deliberately. The bonus is extra BUDGET, and
        the daily cap is PACING — `OPS-QUOTA-CLAIM-ALIAS-W1` Probe 3 settled that "pacing is not
        budget". A referred user gets more alerts in total, spread over more days; they do not get
        to spend the whole pool in one afternoon.
        """
        return self.day_used >= self.day_total

    @property
    def exhausted(self) -> bool:
        if self.linked_tier in PAID_TIERS:
            # PRICING-BOT-DELIVERY-METERING-W1 R-1: a paid subscriber IS walled at the plan
            # ceiling — but ONLY on a fresh REFUSE. INDETERMINATE serves (fail-open): never wall a
            # paying customer on a measurement we could not take.
            return self.plan_state is PlanState.REFUSE
        # GROWTH-TG-QUOTA-PARITY-W1 CH2c: two REAL caps, not a cap and a sub-limit. A call is
        # refused when EITHER is spent — the same shape `plans.ts` documents for the API side.
        return self.monthly_exhausted or self.daily_exhausted

    @property
    def limit_kind(self) -> Literal["monthly", "daily"] | None:
        """WHICH free-lane meter refused, or None when nothing did.

        Single-derivation (CH2d): `evaluate_delivery` decides ONCE and every consumer projects
        from that answer. The copy layer must never re-derive which wall was hit — two
        independent derivations of one classification drift to contradiction, and here the
        contradiction would be telling a user to wait for a 30-day window that is not what
        stopped them.

        Monthly wins a tie: it is the wall with the longer horizon, so naming it is the more
        useful thing to tell someone who is out of both.
        """
        if self.linked_tier in PAID_TIERS:
            return None
        if self.monthly_exhausted:
            return "monthly"
        if self.daily_exhausted:
            return "daily"
        return None

    @property
    def is_paid(self) -> bool:
        return self.linked_tier in PAID_TIERS


class EffectiveTier(NamedTuple):
    """A tier and the provenance of that answer. Unpacks as ``(tier, source)``."""

    tier: str | None
    source: TierSource


def _derive_tier(
    plan_tier: str | None,
    plan_state_as_of: datetime | None,
    linked_tier: str | None,
) -> EffectiveTier:
    """THE SINGLE DERIVATION of "what tier is this subscriber".

    OPS-BOT-LINKED-TIER-REFRESH-W1 CH2. Every tier-labelled surface — the card badge, the
    link messages, the CTAs, the digest, admin stats — projects from this one function.
    There is no second copy, because a second copy is exactly what this wave retired:
    `linked_tier` was written once at /link and never refreshed while the server's answer
    arrived every few minutes and was discarded.

        fresh mirror        -> (plan_tier,   "mirror")   server truth
        absent/stale mirror -> (linked_tier, "link")     last known, LABELLED as such
        no link at all      -> (None,        "unknown")

    🛑 A STALE MIRROR FALLS BACK; it never renders blank and never fabricates. That is why
    this change cannot make anything worse than the behaviour it replaces: the floor is
    exactly `linked_tier`, which is what every surface read before.

    Freshness is `PLAN_MIRROR_STALE_AFTER` — the SAME window the wall's three-state decision
    turns on, not a second one. Two windows that must agree are two windows that will drift.
    """
    if plan_tier and plan_state_as_of is not None:
        if (_now() - plan_state_as_of) <= PLAN_MIRROR_STALE_AFTER:
            return EffectiveTier(plan_tier, "mirror")
    if linked_tier:
        return EffectiveTier(linked_tier, "link")
    return EffectiveTier(None, "unknown")


def effective_tier(row: Any) -> EffectiveTier:
    """Row adapter for `_derive_tier` — for callers holding a `subscribers` row rather than
    a QuotaState. Tolerant of a DB predating either migration."""
    keys = row.keys() if hasattr(row, "keys") else ()
    def _c(col: str) -> Any:
        return row[col] if col in keys else None
    return _derive_tier(_c("plan_tier"), _parse_ts(_c("plan_state_as_of")), _c("linked_tier"))


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _utc_day_key(now: datetime | None = None) -> str:
    """Today's UTC calendar day as 'YYYY-MM-DD'.

    GROWTH-TG-QUOTA-PARITY-W1 CH2c. The free lane's daily meter keys on the same shape the paid
    lane's server-supplied `plan_daily_day` already uses, so a mismatch IS the roll signal and the
    daily counter needs no reset job, no timer and no cleanup cron.

    A CALENDAR boundary on purpose: unlike the rolling 30-day window — which starts at each user's
    own first alert and therefore resets on a date nobody can be told in advance — 00:00 UTC can be
    STATED in the refusal copy. That is what CH3's daily-wall strings say.
    """
    return (now or _now()).strftime("%Y-%m-%d")


def _parse_ts(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        # SQLite datetime('now') yields "YYYY-MM-DD HH:MM:SS" (UTC, no tz suffix)
        if "T" in raw:
            dt = datetime.fromisoformat(raw)
        else:
            dt = datetime.fromisoformat(raw.replace(" ", "T"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


class Ladder(NamedTuple):
    """The whole ladder the meter and the copy serve from, and where it came from.

    GROWTH-TG-PLAN-PICKER-W1 R2 widened this from the free + starter rungs to all four SKUs the
    plan picker renders. ONE VOCABULARY throughout: the field names here are the wire names
    `/api/plans/public` publishes and the column names `free_tier_ladder` stores, so a figure keeps
    the same name from `plans.ts` to the button label. Two names for one number is how the two
    sides of a mirror drift apart while every individual file reads correct.
    """

    free_monthly: int
    free_daily: int
    starter_price_usd: float
    starter_monthly_calls: int
    starter_daily_calls: int
    starter_price_usd_6month: float
    pro_price_usd: float
    pro_monthly_calls: int
    pro_daily_calls: int
    pro_price_usd_6month: float
    #: PRICING-PREPAID-FIRST-BOT-W1 — the paid period `keyboards.plan_picker_kb` LEADS with, the
    #: published `lead_interval`. Always one of `BillingInterval`: `resolve_ladder` serves the
    #: pinned `LEAD_INTERVAL` for a NULL or unknown mirror value, so a caller never re-validates.
    lead_interval: BillingInterval
    #: 'mirror' = the live ladder signal-MCP published. 'fallback' = the pinned constants, because
    #: the mirror was absent, stale, or unreadable. Carried so a caller can SAY which it served.
    #:
    #: 🛑 KEEP THIS LAST and construct `Ladder` by KEYWORD. It is a NamedTuple, so a positional
    #: construction silently re-binds every field when the ladder next widens — and this one has
    #: already widened once.
    source: Literal["mirror", "fallback"]


def _fallback_ladder() -> Ladder:
    """The pinned ladder, served whenever the mirror is absent, stale or unreadable.

    ONE construction site rather than one per fallback branch: two literals of the same ladder is
    the duplication this whole module exists to retire, and the second copy is the one that gets
    forgotten when a rung is added.
    """
    return Ladder(
        free_monthly=FREE_TIER_MONTHLY_QUOTA,
        free_daily=FREE_TIER_DAILY_QUOTA,
        starter_price_usd=STARTER_PRICE_USD,
        starter_monthly_calls=STARTER_MONTHLY_CALLS,
        starter_daily_calls=STARTER_DAILY_CALLS,
        starter_price_usd_6month=STARTER_PRICE_6MONTH_USD,
        pro_price_usd=PRO_PRICE_USD,
        pro_monthly_calls=PRO_MONTHLY_CALLS,
        pro_daily_calls=PRO_DAILY_CALLS,
        pro_price_usd_6month=PRO_PRICE_6MONTH_USD,
        lead_interval=LEAD_INTERVAL,
        source="fallback",
    )


def _row_get(row: sqlite3.Row, column: str) -> Any:
    """A column's value, or None when the row predates the migration that added it.

    `sqlite3.Row` raises `IndexError` on an unknown column rather than returning None, so a bot
    running against a DB that has not yet applied `PLAN_PICKER_MIGRATIONS` would crash the whole
    serving path on a read the caller is fully prepared to fall back on. The same tolerance
    `build_plan_refusal_text` already applies to `lang_code`.
    """
    return row[column] if column in row.keys() else None


def _pos_int(value: Any, pinned: int) -> int:
    """A mirrored count, or the pinned fallback. `bool` is not a count; zero is not a cap."""
    return int(value) if isinstance(value, int) and not isinstance(value, bool) and value > 0 else pinned


def _pos_float(value: Any, pinned: float) -> float:
    """A mirrored price, or the pinned fallback. A free plan is not something this ladder sells."""
    return (
        float(value)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0
        else pinned
    )


def resolve_ladder(db: Database, now: datetime | None = None) -> Ladder:
    """The ONE derivation of "what is the free allowance right now?".

    GROWTH-TG-QUOTA-PARITY-W1 CH2b. Reads the mirror written by the entitlement drain and falls
    back, PER FIELD, to the pinned constants.

    🛑 THE FALLBACK SERVES, IT NEVER REFUSES — the same discipline as `PlanState.INDETERMINATE` on
    the paid lane. A ladder we could not read is not evidence that a user is out of quota, and
    walling someone on a failed config read would be the fail-closed mistake this codebase has
    already paid for once.

    Per-field fallback rather than all-or-nothing: the starter rung feeds COPY and the free rung
    feeds ENFORCEMENT, so a response that carried the free rung but no starter tier should still
    move the meter. `parse_ladder` already refuses a payload missing the free rung outright.

    GROWTH-TG-PLAN-PICKER-W1 R2: the six new rungs inherit that discipline UNCHANGED. A DB that
    predates their migration returns a row without them, so `row[...]` is read through
    `_row_get` and every one of them independently degrades to its pinned constant. The source
    still reads 'mirror' in that case, and it is honest: the free rung — the only part that gates
    anything — genuinely did come from the mirror.
    """
    row = db.get_free_tier_ladder()
    if row is None:
        return _fallback_ladder()
    fetched = _parse_ts(row["fetched_at"])
    if fetched is None or ((now or _now()) - fetched) > LADDER_STALE_AFTER:
        return _fallback_ladder()
    return Ladder(
        free_monthly=_pos_int(_row_get(row, "free_monthly"), FREE_TIER_MONTHLY_QUOTA),
        free_daily=_pos_int(_row_get(row, "free_daily"), FREE_TIER_DAILY_QUOTA),
        starter_price_usd=_pos_float(_row_get(row, "starter_price_usd"), STARTER_PRICE_USD),
        starter_monthly_calls=_pos_int(_row_get(row, "starter_monthly_calls"), STARTER_MONTHLY_CALLS),
        starter_daily_calls=_pos_int(_row_get(row, "starter_daily_calls"), STARTER_DAILY_CALLS),
        starter_price_usd_6month=_pos_float(
            _row_get(row, "starter_price_usd_6month"), STARTER_PRICE_6MONTH_USD
        ),
        pro_price_usd=_pos_float(_row_get(row, "pro_price_usd"), PRO_PRICE_USD),
        pro_monthly_calls=_pos_int(_row_get(row, "pro_monthly_calls"), PRO_MONTHLY_CALLS),
        pro_daily_calls=_pos_int(_row_get(row, "pro_daily_calls"), PRO_DAILY_CALLS),
        pro_price_usd_6month=_pos_float(
            _row_get(row, "pro_price_usd_6month"), PRO_PRICE_6MONTH_USD
        ),
        # PRICING-PREPAID-FIRST-BOT-W1 — per field like the rest. The column is unconstrained (see
        # `db.LEAD_INTERVAL_MIGRATIONS`), so this read is the last line: NULL, or any value outside
        # `BillingInterval`, REFUSES to the pin and never throws.
        lead_interval=billing_interval(_row_get(row, "lead_interval")) or LEAD_INTERVAL,
        source="mirror",
    )


def effective_free_total(live: int, window_cap: Any, window_open: bool) -> int:
    """THE one derivation of a chat's free monthly allowance (GROWTH-TG-FREE-ALLOWANCE-W1 R2.3).

    While its 30-day window is open, a chat is served max(the allowance that window opened with,
    the live ladder): a cut never claws back an open window, and a raise applies at once. A closed
    window — or one with no usable stamp — is served the live ladder. `QuotaState.total` is this
    value, and the wall, the 75 % / 90 % thresholds, every "used all N" notice and the charge's
    `monthly_total` all project from it, never from the ladder directly.
    """
    if (
        window_open
        and isinstance(window_cap, int)
        and not isinstance(window_cap, bool)
        and window_cap > 0
    ):
        return max(live, window_cap)
    return live


def get_quota_state(
    db: Database, chat_id: int, *, persist_roll: bool = True
) -> QuotaState:
    """Read the user's current quota state. Auto-rolls expired window.

    ``persist_roll`` — GROWTH-TG-NOTICE-COMPOSER-AND-WALL-CADENCE-W1-V2 R2b. This function's
    docstring said "auto-rolls" and its callers read that as a pure read; measured, the roll
    below EXECUTES an ``UPDATE``, so a "dry run" through ``evaluate_delivery`` mutated the very
    column it was inspecting. The roll is now always COMPUTED (the returned state is identical
    either way) and WRITTEN only when ``persist_roll`` is true, which is the default — every
    existing call site keeps byte-identical behaviour. The wall-follow-up dry run passes False.

    🛑 Keyword-only ON PURPOSE. ``tests/test_quota_consume_atomicity.py`` monkeypatches this
    function with a rigid two-positional double and no ``**kwargs``; a positional third argument
    would break it at CALL time, in a test whose subject is unrelated. Forward it ONLY from
    ``evaluate_delivery`` — ``consume_quota`` must keep calling with two positionals.

    BOT-W2 C3: when the subscriber is linked to a paid tier, the QuotaState's ``linked_tier``
    field is populated and the FREE meter is skipped. Since
    PRICING-BOT-DELIVERY-METERING-W1 that no longer means "served without limit": the paid lane is
    gated by the PLAN mirror instead (see ``plan_state`` / ``exhausted``).
    """
    ladder = resolve_ladder(db)
    row = db.get_subscriber(chat_id)
    if row is None:
        return QuotaState(
            0, ladder.free_monthly, None, 0.0, linked_tier=None,
            day_total=ladder.free_daily,
            starter_price_usd=ladder.starter_price_usd,
            starter_monthly_calls=ladder.starter_monthly_calls,
            starter_price_usd_6month=ladder.starter_price_usd_6month,
            free_monthly_live=ladder.free_monthly,
        )

    used = int(row["alert_count"] or 0)
    window_start = _parse_ts(row["alerts_window_start"])
    linked_tier = row["linked_tier"]
    last_75 = _parse_ts(row["quota_75_last_fired_at"]) if "quota_75_last_fired_at" in row.keys() else None
    last_90 = _parse_ts(row["quota_90_last_fired_at"]) if "quota_90_last_fired_at" in row.keys() else None
    last_100 = _parse_ts(row["quota_100_last_fired_at"]) if "quota_100_last_fired_at" in row.keys() else None
    bonus = int(row["referral_bonus_remaining"] or 0) if "referral_bonus_remaining" in row.keys() else 0
    nudge_last = _parse_ts(row["referral_nudge_last_at"]) if "referral_nudge_last_at" in row.keys() else None
    k = row.keys()
    def _m(col: str):  # mirror column, tolerant of a DB that predates the migration
        return row[col] if col in k else None
    window_cap = _m("alerts_window_cap")

    # Window expired → reset counter (still applies to free-tier users; paid
    # users don't tick the counter at all per ``consume_quota`` below).
    # GROWTH-TG-FREE-ALLOWANCE-W1: the roll clears the window's allowance stamp with it, so the
    # next window is stamped afresh — at the allowance live when IT opens.
    if window_start is not None and (_now() - window_start) > WINDOW:
        used = 0
        window_start = None
        window_cap = None
        if persist_roll:
            with db._cursor() as cur:
                cur.execute(
                    "UPDATE subscribers SET alert_count = 0, alerts_window_start = NULL"
                    + (", alerts_window_cap = NULL" if "alerts_window_cap" in k else "")
                    + " WHERE chat_id = ?",
                    (chat_id,),
                )

    # GROWTH-TG-QUOTA-PARITY-W1 CH2c — the DAILY meter, rolled on READ as well as on write.
    # Reading a stale day as 0 is what makes the roll free: no cron, no timer, and a subscriber who
    # was walled yesterday is served today without anything having run overnight.
    day_key = _utc_day_key()
    stored_day = _m("alerts_day")
    day_used = int(_m("alerts_day_count") or 0) if stored_day == day_key else 0

    total = effective_free_total(ladder.free_monthly, window_cap, window_start is not None)
    pct = (used / total) if total else 0.0
    return QuotaState(
        used,
        total,
        window_start,
        pct,
        free_monthly_live=ladder.free_monthly,
        window_cap=window_cap if isinstance(window_cap, int) else None,
        linked_tier=linked_tier,
        day_used=day_used,
        day_total=ladder.free_daily,
        quota_day_notice_day=_m("quota_day_notice_day"),
        starter_price_usd=ladder.starter_price_usd,
        starter_monthly_calls=ladder.starter_monthly_calls,
        starter_price_usd_6month=ladder.starter_price_usd_6month,
        quota_75_last_fired_at=last_75,
        quota_90_last_fired_at=last_90,
        quota_100_last_fired_at=last_100,
        referral_bonus_remaining=bonus,
        referral_nudge_last_at=nudge_last,
        plan_tier=_m("plan_tier"),
        plan_used=_m("plan_used"),
        plan_total=_m("plan_total"),
        plan_allowed=_m("plan_allowed"),
        plan_limit_kind=_m("plan_limit_kind"),
        plan_period_start=_m("plan_period_start"),
        plan_daily_day=_m("plan_daily_day"),
        plan_next_json=_m("plan_next_json"),
        plan_state_as_of=_parse_ts(_m("plan_state_as_of")),
        plan_wall_notice_day=_m("plan_wall_notice_day"),
    )


def _clamp_units(units: int) -> int:
    """Default-deny clamp (CLAUDE.md): NaN/invalid/<1 → 1; else floor to an int ≥ 1."""
    try:
        u = int(units)
    except (TypeError, ValueError):
        return 1
    return u if u >= 1 else 1


def consume_quota(db: Database, chat_id: int, units: int = 1) -> QuotaState:
    """Increment the user's billable-alert counter by `units` (default 1 = byte-identical
    for existing callers; the scanner rule passes max(1, non-HOLD) — FEATURE-PARITY-CHANNELS-W1
    CH3). Starts a new window if needed.

    BOT-W2 C3: paid-tier-linked users SKIP the increment entirely (no-op
    return of current state). Their bot-pushed alerts don't count against
    anything — not the bot's 100/mo, not signal-MCP's per-key quota (bot
    calls go through tier:'internal' which bypasses the counter server-side).

    Free / unlinked users: same as W1 — increment + start a new 30-day window
    if needed, write the timestamp via Python (canonical ISO 8601) so the
    next ``get_quota_state`` reads back the exact same value (no microsecond
    drift across calls within the same window).
    """
    state = get_quota_state(db, chat_id)
    if state.is_paid:
        return state  # no-op for paid tiers
    units = _clamp_units(units)

    # OPS-BOT-DISPATCH-LATENCY-W1 CH2 — THE CHARGE IS ONE STATEMENT.
    #
    # This was a read-modify-write: the `get_quota_state` above read `alert_count`, the bonus
    # arithmetic ran here in Python, and an UPDATE wrote the ABSOLUTE result. Two charges
    # interleaving on one subscriber both read N and both wrote N+1 — one delivered alert
    # billed to nobody. It needs no concurrency inside the engine to happen:
    # `record_call_delivered` runs in the cron engine AND in `handlers.py` inside the separate,
    # always-running `algovault-bot.service`, and both open the same state.db.
    #
    # The bonus/headroom rule, the daily roll and the first-window stamp all moved INTO the
    # statement — not for tidiness, but because each of them read a counter that the other
    # writer could move underneath it. `referral_bonus_remaining` is covered deliberately: it
    # carries granted user value, and fixing only `alert_count` would close the lost-update
    # class on the counter nobody was losing while leaving it open on the one that costs a
    # user something.
    #
    # GROWTH-TG-FREE-ALLOWANCE-W1: the headroom arm reads the EFFECTIVE total (`state.total`); the
    # window stamp is the LIVE ladder value, because a charge that opens a window records the
    # allowance that window opens under — and COALESCE keeps any stamp already there.
    charged = db.consume_quota_atomic(
        chat_id, units, state.total, _utc_day_key(), _now().isoformat(),
        window_cap=state.free_monthly_live,
    )
    if charged is None:
        # Subscriber deleted between the read and the charge. Nothing to meter.
        return state
    new_used, new_bonus, new_day_used, window_raw = charged
    window_start = _parse_ts(window_raw)

    return QuotaState(
        new_used,
        state.total,
        window_start,
        (new_used / state.total) if state.total else 0.0,
        free_monthly_live=state.free_monthly_live,
        window_cap=state.window_cap if state.window_cap is not None else state.free_monthly_live,
        referral_bonus_remaining=new_bonus,
        day_used=new_day_used,
        day_total=state.day_total,
        quota_day_notice_day=state.quota_day_notice_day,
        starter_price_usd=state.starter_price_usd,
        starter_monthly_calls=state.starter_monthly_calls,
        starter_price_usd_6month=state.starter_price_usd_6month,
    )


# ── BOT-DIGEST-COUNT-ALL-CALLS-W1: the single delivery seam ──────────────────
# Every bot delivery path routes one actionable item through one of these recorders,
# which BOTH log the row for the digest AND meter quota — so alerts_fired can never
# again drift from the quota meter (the bug this wave fixes: scanwatch + scan charged
# quota but never wrote alerts_fired, so the digest undercounted). Future delivery
# paths (webhook top:N, batch tools) inherit correct telemetry by calling these.


def _enqueue_plan_debit(db: Database, chat_id: int, kind: str, alerts_fired_id: int) -> None:
    """PRICING-BOT-DELIVERY-METERING-W1 CH4d — queue ONE plan debit for a paid-linked subscriber.

    THE BOT-SIDE GENERATOR HOOK. This sits inside the two recorders rather than at any lane, so
    every current lane (watch / scanwatch / scan) and every future one (webhook, batch — already in
    ALLOWED_ALERT_SOURCES) inherits plan metering by calling the recorder it already calls. Adding
    the enqueue to a lane directly would be the per-channel decision this whole wave retires.

    FREE SUBSCRIBERS ARE UNTOUCHED — no row, no behaviour change, not one byte. The free lane's
    meter remains the bot's own SQLite (docs/METERING-DIVERGENCE.md), and only the PAID lane is
    unified with the server's.

    Local SQLite in the same already-autocommitting path as the alerts_fired INSERT above it, so it
    cannot fail or delay the delivery. It also cannot RAISE into the dispatch loop: a metering
    bookkeeping fault must never cost a subscriber an alert they were entitled to.
    """
    try:
        row = db.get_subscriber(chat_id)
        if row is None:
            return
        keys = row.keys()
        if "linked_api_key" not in keys or not row["linked_api_key"]:
            return
        if row["linked_tier"] not in PAID_TIERS:
            return
        if not alerts_fired_id:
            # No delivery-ledger id ⇒ no idempotency source. Refuse to mint a substitute: a
            # synthesised key defeats the guard on exactly the retry it exists for.
            log.warning(
                '{"event": "plan_debit_no_ledger_id", "chat_id": %d, "kind": "%s"}', chat_id, kind
            )
            return
        db.enqueue_entitlement_debit(f"bot:{chat_id}:{alerts_fired_id}", chat_id, kind)
    except Exception as err:  # noqa: BLE001 — never break a delivery over bookkeeping
        log.warning("plan debit enqueue failed chat_id=%s err=%s", chat_id, err)


def record_call_delivered(db: Database, chat_id: int, source: str) -> None:
    """Record + meter ONE delivered actionable trade call. ``alerts_fired`` INSERT
    ALWAYS (even paid tiers — the digest is delivery volume, not billing); quota
    ``consume_quota`` is a no-op for paid tiers. Call exactly once per non-HOLD call
    delivered (HOLD verdicts stay silent + free and never reach here). ``source`` ∈
    {'watch','scanwatch','scan',...} per ALLOWED_ALERT_SOURCES.

    PRICING-BOT-DELIVERY-METERING-W1 CH4d: a paid-linked subscriber ALSO gets one
    ``entitlement_outbox`` row, keyed on the ``alerts_fired`` id this call just wrote."""
    alerts_fired_id = db.record_alert_fired(chat_id, "call", source)
    consume_quota(db, chat_id)
    _enqueue_plan_debit(db, chat_id, "call", alerts_fired_id)


def record_regime_delivered(db: Database, chat_id: int, source: str) -> None:
    """Record + meter ONE delivered regime-shift alert — same insert+meter contract
    as ``record_call_delivered`` (regime alerts count toward quota since
    QUOTA-CONSISTENCY-COUNT-ALL-W1). Bot regime pushes are ``source='watch'``."""
    alerts_fired_id = db.record_alert_fired(chat_id, "regime", source)
    consume_quota(db, chat_id)
    _enqueue_plan_debit(db, chat_id, "regime", alerts_fired_id)


# ── BOT-QUOTA-REFUSAL-SEAM-W1: the single REFUSAL seam ───────────────────────
# The symmetric counterpart of the delivery seam above. Every lane that can be
# refused for quota routes through ``evaluate_delivery`` (the ONE derivation) and,
# if it is a PUSH lane, through ``refuse_and_notify`` (the ONE notice). Before this
# wave three push lanes each re-derived the decision and drifted to three different
# behaviours; `scripts/check-quota-refusal-seam.py` now makes that unwritable.

# The lane table IS the gate's source of truth. A lane is keyed by the name of the
# function that reads the decision, and its VALUE declares how it refuses:
#   'push' — the user is ABSENT. Refusing silently is invisible to them, so the lane
#            MUST call ``refuse_and_notify``.
#   'pull' — the user is PRESENT and waiting on a reply. The returned message IS the
#            notice, so the lane MUST return a value from the refusal branch.
#   'followup' — the user is ABSENT and was ALREADY refused in an earlier episode. There is no
#            refusal to notify, because the follow-up IS the notice; what makes it safe is that
#            it is recorded, so it cannot repeat. The lane MUST call ``record_notice`` inside the
#            delivered-send branch and MUST NOT call ``refuse_and_notify``.
# Adding a lane without declaring it here FAILS the gate; declaring one that no
# longer reads the decision FAILS it too (a stale entry rots into a permission slip
# — that is exactly how the dark `paywall.py` survived 80 days).
REFUSAL_LANES: Final[dict[str, Literal["push", "pull", "followup"]]] = {
    "process_one_row": "push",
    "run_cycle": "push",
    "process_scan_digests": "push",
    "handle_scan": "pull",
    "handle_regime": "pull",
    "handle_call": "pull",
    "handle_funding": "pull",
    # V2 CH2 R8 — the ONE line this chapter writes in this file, as a DECLARED firewall
    # exception. It has to be here and not in CH1 because L2b requires the key to name a real
    # function that reads the decision, and `wall_followup_pass` does not exist until CH2. CH1
    # shipped the Literal and the gate's `followup` rule; this is the entry that arms them.
    "wall_followup_pass": "followup",
    # TG-CHECK-W1 CH2 — `/check`, the pre-trade check. The user is waiting on the answer, so its
    # refusal is the returned wall (`build_check_refusal_text`), never a push.
    "handle_check": "pull",
}


@dataclass(frozen=True)
class QuotaDecision:
    """The ONE derivation of "may this user be served?".

    Consumers PROJECT from these fields; they never re-read ``.exhausted``
    themselves (the gate enforces it). ``state`` is carried so a caller that
    needs the numbers renders them from the same snapshot the decision was
    made on, rather than issuing a second read that can disagree.
    """

    allowed: bool
    state: QuotaState
    notify: bool
    # GROWTH-TG-QUOTA-PARITY-W1 CH2d — WHICH free-lane meter refused ('monthly' | 'daily'), or
    # None when nothing did or the subscriber is on the paid lane. Projected from
    # `QuotaState.limit_kind`, never re-decided: `build_refusal_text` reads this to pick the copy,
    # so the wall a user is TOLD about is by construction the wall that actually stopped them.
    #
    # Defaulted so every existing positional construction in the suite keeps working, for the same
    # reason QuotaState's fields are defaulted.
    limit_kind: Literal["monthly", "daily"] | None = None


def _notice_due(state: QuotaState) -> bool:
    """Has this exhaustion EPISODE already been announced?

    Window-scoped rather than time-throttled: the key is the window the user is
    currently walled in, so a new window re-arms the notice by itself with no timer and no
    cleanup job. A walled user stays walled for up to 30 days — a 24h-style throttle (the shape
    used by the 75%/90% CTAs) would send the same "you are out" message ~21 times and earn the
    bot a block.

    PRICING-BOT-DELIVERY-METERING-W1 CH5c — THREE lanes, because they wall on different clocks:

      free                     episode = `window_start`        stamp = quota_100_last_fired_at
      paid, limit = 'monthly'  episode = `plan_period_start`   stamp = quota_100_last_fired_at
      paid, limit = 'daily'    episode = `plan_daily_day`      stamp = plan_wall_notice_day

    The daily cap re-arms every UTC day. Reusing the monthly stamp for it would send at most ONE
    notice ever — the user would hit the daily wall on day 2 and hear nothing. The free lane's
    arithmetic below is byte-identical to before this wave and is pinned by a regression test.
    """
    if state.is_paid:
        if state.plan_limit_kind == "daily":
            # A calendar-day episode: a plain string compare is the whole test.
            return bool(state.plan_daily_day) and state.plan_wall_notice_day != state.plan_daily_day
        if state.plan_limit_kind == "monthly":
            period = _parse_ts(state.plan_period_start)
            if period is None:
                return False
            last = state.quota_100_last_fired_at
            return last is None or last < period
        # Walled with no limit_kind: we cannot scope an episode, so announce once ever rather
        # than risk a loop.
        return state.quota_100_last_fired_at is None
    # GROWTH-TG-QUOTA-PARITY-W1 CH2e — the FREE lane now walls on TWO clocks, so it needs two
    # episode keys, exactly as the paid lane above already does.
    #
    # 🛑 The daily branch MUST NOT reuse `quota_100_last_fired_at`. That stamp is scoped to a
    # 30-day window; the daily wall re-arms every UTC day. Reusing it announces the daily wall at
    # most ONCE EVER — the user hits it again on day 2 and hears nothing. Same string-compare
    # shape as the paid `daily` branch, against the free lane's own `quota_day_notice_day`.
    #
    # Ordering mirrors `limit_kind`: monthly first, so a user out of both is told about the wall
    # with the longer horizon rather than the one that resets tonight.
    if state.monthly_exhausted:
        if state.window_start is None:
            return False  # never consumed anything ⇒ cannot be exhausted
        last = state.quota_100_last_fired_at
        return last is None or last < state.window_start
    if state.daily_exhausted:
        today = _utc_day_key()
        return state.quota_day_notice_day != today
    return False


def evaluate_delivery(
    db: Database, chat_id: int, *, persist_roll: bool = True
) -> QuotaDecision:
    """THE decision. No network; safe to call on every cycle.

    🛑 NOT a pure read by default, and the old docstring's "Pure read — no writes" was FALSE.
    ``get_quota_state`` rolls an expired 30-day window and, when ``persist_roll`` is true,
    WRITES that roll. Callers that must not mutate — the wall-follow-up dry run — pass
    ``persist_roll=False`` and get the identical decision with nothing written.
    (GROWTH-TG-NOTICE-COMPOSER-AND-WALL-CADENCE-W1-V2 R2b.)

    CH5: for a paid-linked subscriber this projects from the local plan MIRROR, which is why the
    mirror lives on `subscribers` and why the drainer keeps it warm. This function must never
    acquire network I/O — it runs O(subscribers)/minute on the dispatch loop.
    """
    state = get_quota_state(db, chat_id, persist_roll=persist_roll)
    if state.is_paid and state.plan_state is PlanState.INDETERMINATE:
        # SERVE, and say so. A paying customer is never walled on a measurement we could not take;
        # CH6 counts these so a silently-dark mirror is visible rather than free service forever.
        log.info(
            '{"event": "plan_mirror_indeterminate", "chat_id": %d, "as_of": "%s"}',
            chat_id,
            state.plan_state_as_of.isoformat() if state.plan_state_as_of else "never",
        )
    exhausted = state.exhausted
    return QuotaDecision(
        allowed=not exhausted,
        state=state,
        notify=exhausted and _notice_due(state),
        # CH2d — projected from the state's single derivation, never re-decided downstream.
        limit_kind=state.limit_kind,
    )


#: The reset DATE format. ONE literal, because it was two — `build_refusal_text` and
#: `build_plan_refusal_text` each carried their own `.strftime("%d %b %Y")`, and a third would
#: have arrived with the wall follow-ups. Every rendered reset date in the estate comes from here.
_RESET_DATE_FMT: Final = "%d %b %Y"

#: Which meter a reset sentence is describing. NOT cosmetic — see `reset_sentence`.
ResetLane = Literal["free", "plan"]


def reset_horizon(
    window_start: datetime | None, *, span: timedelta = WINDOW, now: datetime | None = None
) -> tuple[str, int] | None:
    """THE one derivation of "when does this window re-open, and how far away is that".

    Returns ``(formatted_date, days_left)`` or ``None`` when the window has no start — which is
    a real state, not an error: a subscriber who has never consumed, and the value the 30-day
    roll writes back. Callers MUST branch on ``None`` rather than render it; `reset_sentence`
    is that branch.

    ``days_left`` is CEILED, not truncated. `timedelta.days` floors, so a user 0.9 days from
    their reset would be told "0 days" — a sentence that names a future date and a zero in the
    same breath. It floors at 0 for a window that is already due.

    GROWTH-TG-NOTICE-COMPOSER-AND-WALL-CADENCE-W1-V2 R2a (drift row 14).
    """
    if window_start is None:
        return None
    resets_at = window_start + span
    remaining = resets_at - (now or _now())
    days_left = max(0, -((-remaining.total_seconds()) // 86400))
    return resets_at.strftime(_RESET_DATE_FMT), int(days_left)


def reset_sentence(lane: ResetLane, lang: str | None, horizon: tuple[str, int] | None) -> str:
    """The ratified "Resets …" sentence for a lane, in the caller's language.

    🛑 TWO fallback sets, selected by LANE, and that is deliberate — a sanctioned exception to
    single-derivation, because they are two different FACTS about two different windows. The free
    lane's window is the subscriber's own 30-day alert window; the paid lane's is their PLAN
    period. Collapsing them into one sentence would tell a paying subscriber that their *free*
    window rolls, which is both false and an unratified trilingual copy change. What IS shared is
    the DATE — `reset_horizon` — which is the derived quantity. (Q13, 2026-09-07.)

    Both fallback strings are byte-identical to what shipped before this wave: the free lane's
    from `paywall.py` (retired by OPS-BOT-DEAD-SURFACE-SWEEP-W1; the string moved here
    byte-identical), the paid lane's from `build_plan_refusal_text`.
    """
    code = (lang or "en").lower().replace("_", "-")
    if horizon is not None:
        date = horizon[0]
        if code.startswith("id"):
            return f"Direset {date}."
        if code.startswith("zh"):
            return f"{date} 重置。"
        return f"Resets {date}."
    if lane == "plan":
        if code.startswith("id"):
            return "Direset saat jendela 30 hari paket Anda berputar."
        if code.startswith("zh"):
            return "您的 30 天套餐周期结束后重置。"
        return "Resets when your 30-day plan window rolls."
    if code.startswith("id"):
        return "Direset saat jendela 30 hari Anda berputar."
    if code.startswith("zh"):
        return "您的 30 天周期结束后重置。"
    return "Resets when your 30-day window rolls."


def build_refusal_text(db: Database, chat_id: int, state: QuotaState) -> MoneyNotice:
    """The ONE walled-user notice for the FREE lane. Now a `MoneyNotice`, not a string.

    THE NAME IS KEPT ON PURPOSE. `REFUSAL_LANES` and `scripts/check-quota-refusal-seam.py` cite
    the LANE functions, not this one — but `tests/` and `alert_engine` both reach for it by name,
    and renaming a function whose behaviour is changing is how a rename gets blamed for a
    regression. Only the return type moved.

    The body itself moved to `notices.compose_wall`. What used to happen here — build a string,
    then have `refuse_and_notify` separately build a keyboard for it — was two derivations of one
    notice, and it is exactly how the free wall ended up shipping a working button beside a
    scheme-less URL in its own text. One composer now owns both halves.
    """
    from .notices import compose_wall

    row = db.get_subscriber(chat_id)
    lang_code = None
    if row is not None and "lang_code" in row.keys():
        lang_code = row["lang_code"]
    return compose_wall(state, resolve_ladder(db), db.get_acquisition_source(chat_id), lang_code)


def build_plan_refusal_text(db: Database, chat_id: int, state: QuotaState) -> MoneyNotice:
    """The PAID lane's walled notice. PRICING-BOT-DELIVERY-METERING-W1 CH5d, recomposed.

    🛑 ZERO HAND-TYPED FIGURES still holds, and the next rung is still the SERVER's answer, not
    ours: `plan_next_json` is passed straight through to the composer, which renders the label
    and the allowance the server declared for THIS subscriber. Naming a rung in the copy would
    make the bot the authority on the shape of the ladder — the `_TIER_QUOTA` failure mode that
    was wrong for every linked subscriber from the day the ladder moved (architect ruling Q6).

    `next_plan is None` (enterprise, or a server that declared no next rung) still renders the
    ratified top-of-ladder sentence with NO keyboard.
    """
    from .notices import compose_plan_wall

    row = db.get_subscriber(chat_id)
    lang = None
    if row is not None and "lang_code" in row.keys():
        lang = row["lang_code"]
    lang = (lang or "en").lower().replace("_", "-")

    nxt = None
    if state.plan_next_json:
        try:
            nxt = json.loads(state.plan_next_json)
        except (ValueError, TypeError):
            nxt = None

    top = TOP_SELF_SERVE_EN
    if lang.startswith("id"):
        top = TOP_SELF_SERVE_ID
    elif lang.startswith("zh"):
        top = TOP_SELF_SERVE_ZH

    return compose_plan_wall(
        state,
        resolve_ladder(db),
        db.get_acquisition_source(chat_id),
        lang,
        next_plan=nxt,
        top_of_ladder=top,
    )


def build_check_refusal_text(db: Database, chat_id: int, state: QuotaState) -> MoneyNotice:
    """`/check`'s wall — TG-CHECK-W1 CH2, instrument contract IC5 (`audits/TG-CHECK-60D-preregistration.md`).

    The body is today's wall, word for word: `build_refusal_text` for the free lane and
    `build_plan_refusal_text` for the paid one, the same choice `refuse_and_notify` makes. Only the
    keyboard is re-keyed, so every link `/check` shows carries `utm_source=tg_bot` and
    `utm_campaign=tg_check` — the `Pay monthly instead` swap too, because its campaign rides the
    callback this picker mints (`plans:monthly:tg_check`). The rung rule is the wall's own: the
    free lane offers the full ladder, the paid lane `picker_above_tier`, and a wall with no
    keyboard (the top of the ladder) stays without one.

    🛑 THE CAMPAIGN IS A QUOTED LITERAL AT THIS SITE, and this function is the only place in `src/`
    that names it (IC6). `tests/test_signup_url_source.py` inventories campaign tags by regex over
    this module and sees only a literal second argument; a variable here would make the tag
    invisible while that gate still passed. The body carries no URL, so this keyboard is the only
    money link on the notice — nothing in the text can disagree with it.
    """
    from .keyboards import plan_picker_kb
    from .notices import MoneyNotice

    wall = (
        build_plan_refusal_text(db, chat_id, state)
        if state.is_paid
        else build_refusal_text(db, chat_id, state)
    )
    markup = None
    if wall.markup is not None:
        markup = plan_picker_kb(
            resolve_ladder(db),
            "tg_check",
            db.get_acquisition_source(chat_id),
            above_tier=picker_above_tier(state) if state.is_paid else None,
        )
    return MoneyNotice(text=wall.text, markup=markup, campaign="tg_check")


#: The self-serve ladder's rungs, LOWEST FIRST — the only values `picker_above_tier` returns
#: besides None, and the order `higher_picker_rung` compares in.
_PICKER_RUNGS: Final[tuple[str, ...]] = ("starter", "pro", "enterprise")


def picker_above_tier(state: QuotaState) -> str | None:
    """THE one derivation of "which rung must the plan picker NOT offer this chat".

    GROWTH-TG-PLAN-PICKER-W1 R4b, correcting R4.

    🛑 A TIER IS ONLY GOOD ENOUGH TO WITHHOLD A PURCHASE OPTION WHEN IT CAME FROM A FRESH
    MIRROR. R4 read `effective_tier.tier` and ignored `.source`, which is precisely the misuse
    that property's own docstring warns about: "THIS IS FOR LABELS, NOT FOR ENTITLEMENT."
    Deciding not to sell someone Starter is an ENTITLEMENT decision wearing a label's clothes.

    MEASURED COST, live on 2026-09-06: chat last4 9937 carried `linked_tier='starter'` written
    once at /link on 2026-05-08 and NEVER refreshed — no plan mirror had ever been observed for
    it, and the server had answered that key INVALID 568 consecutive times since 2026-09-04. The
    picker read "starter" and offered them Pro at $49/$129 ONLY. A lapsed subscriber was refused
    the chance to re-buy the plan they had lapsed from, which is the worst possible outcome for
    exactly the cohort most likely to convert. `linked_tier` being stale is the defect
    OPS-BOT-LINKED-TIER-REFRESH-W1 exists to contain, and the `source` field is the container.

    DIRECTION OF FAILURE, stated so it is not "tidied" later: `mirror` SUPPRESSES a rung;
    `link` and `unknown` SHOW THE FULL LADDER. That is the same asymmetry the wall already
    applies one screen up — "never wall a paying customer on a measurement we could not take"
    — pointed at the commercial mirror image: never withhold a purchase option on a measurement
    we could not take. A stale-mirror payer briefly re-offered their own plan is a recoverable
    annoyance; a lapsed customer shown no way back is a lost sale that announces nothing.
    """
    et = state.effective_tier
    if et.source != "mirror":
        return None
    return et.tier if et.tier in _PICKER_RUNGS else None


def higher_picker_rung(a: str | None, b: str | None) -> str | None:
    """The higher of two `picker_above_tier` results, in ladder order, None lowest.

    PRICING-PREPAID-FIRST-BOT-W1 review 1 F3 — `Pay monthly instead` in a GROUP answers for two
    identities at once (the chat, and the member who tapped), and must withhold whatever either of
    them already holds. A value outside the ladder ranks with None — refuse, never throw — so an
    unrecognised tier can never withhold a rung.
    """

    def rank(rung: str | None) -> int:
        return _PICKER_RUNGS.index(rung) + 1 if rung in _PICKER_RUNGS else 0

    top = max(rank(a), rank(b))
    return _PICKER_RUNGS[top - 1] if top else None


async def refuse_and_notify(
    db: Database,
    chat_id: int,
    source: str,
    *,
    send: Callable[[str, InlineKeyboardMarkup | None], Awaitable[bool]],
    decision: QuotaDecision | None = None,
) -> bool:
    """Refuse ONE push-lane delivery, and tell the user the first time it happens.

    Returns True iff a notice was delivered on this call.

    ``send`` is INJECTED rather than imported so this module stays a leaf against
    ``alert_engine`` — importing ``alert_engine._push`` here would close a cycle (alert_engine
    already imports this module). ``decision`` may be passed by a caller that already evaluated,
    so a lane never derives the decision twice within one cycle.

    GROWTH-TG-PLAN-PICKER-W1 R4: the notice now carries the plan picker, and ``send`` takes the
    markup as its SECOND argument. The wall is the single highest-intent moment this bot has —
    the user wanted one more alert and could not have it — and until now it offered a bare URL to
    ONE SKU. The ≤300-char BODY is unchanged in all three languages; only a keyboard was attached.

    Which picker depends on the lane, and both are derived, never branched on a literal:
      free lane  -> the full ladder, campaign ``quota_exhausted_push``
      paid lane  -> ``above_tier`` = the subscriber's effective tier, campaign ``plan_wall``, so
                    a walled Starter is offered Pro and a walled Pro gets NO keyboard at all
                    (``plan_picker_kb`` returns None there, and ``build_plan_refusal_text``
                    already ends with the ratified top-of-ladder sentence for that case).

    Telemetry is a LOG LINE, never a table row: refusals run at ~10k/week and a row
    per refusal is write amplification for a quantity that is a STATE, not an event.
    The digest renders that state live (``walled_now``).

    Refuses, never throws (`build-and-runtime.md`: a guard on a live serving path
    REFUSES, it does not THROW). A failure to render or send a notice must not take
    the dispatch loop down for every other subscriber — and that now covers the keyboard build
    too, since it sits inside the same try.
    """
    d = decision if decision is not None else evaluate_delivery(db, chat_id)
    notified = False
    try:
        if d.notify:
            # CH5e: the paid lane gets the PLAN wall's copy (server figures, plan clock); the free
            # lane keeps its own, byte-identical to before this wave.
            # ONE composer owns the body AND the keyboard. This block used to build the text
            # here and the markup there, which is how the wall shipped a working button beside a
            # broken-looking link in its own body — two derivations of one notice.
            notice = (
                build_plan_refusal_text(db, chat_id, d.state)
                if d.state.is_paid
                else build_refusal_text(db, chat_id, d.state)
            )
            if await send(notice.text, notice.markup):
                # Stamp ONLY after a delivered send — a blocked or rate-limited
                # subscriber must not silently burn the one notice of the episode
                # (the discipline the pre-seam watch lane already applied to
                # ``quota_notices_fired``, preserved here).
                # Stamp the episode key this wall actually belongs to. The daily wall re-arms
                # every UTC day, so it carries its own stamp — see `_notice_due`.
                # GROWTH-TG-QUOTA-PARITY-W1 CH2e — THREE lanes, three stamps. `_notice_due`
                # reads a different episode key per lane, so stamping the wrong one is not a
                # cosmetic slip: it either re-notifies forever or silences the lane for good.
                #
                #   paid + daily   -> plan_wall_notice_day     (server's day key)
                #   FREE + daily   -> quota_day_notice_day     (our UTC day key)   <- NEW
                #   everything else-> quota_100_last_fired_at  (the monthly episode)
                #
                # Without the free-daily branch the daily wall fell through to the MONTHLY stamp,
                # which `_notice_due`'s daily branch never reads — so the notice would have
                # re-fired on EVERY dispatch cycle while the user stayed walled, and it would have
                # corrupted the monthly episode key on the way past. Caught in review, not by a
                # test: the tests covered the DECISION and not the stamping that follows it.
                if d.state.is_paid and d.state.plan_limit_kind == "daily" and d.state.plan_daily_day:
                    db.mark_plan_wall_notice_day(chat_id, d.state.plan_daily_day)
                elif not d.state.is_paid and d.limit_kind == "daily":
                    db.mark_quota_day_notice(chat_id, _utc_day_key())
                else:
                    db.mark_quota_cta_fired(chat_id, "100", _now().isoformat())
                # Record WHICH wall fired. For the paid lane `d.limit_kind` is None by
                # design (it describes the FREE lane's two meters); the paid wall's own
                # episode key is `plan_wall_notice_day`, stamped above.
                db.record_quota_notice_fired(chat_id, d.limit_kind)
                db.increment_total_ctas_shown(chat_id)
                notified = True
    except Exception as err:  # noqa: BLE001 — never break the dispatch loop
        log.warning(
            "refusal notice failed chat_id=%s source=%s err=%s", chat_id, source, err
        )
    log.info(
        '{"event": "quota_refused", "chat_id": %d, "source": "%s", '
        '"used": %d, "total": %d, "notified": %s, "tier": "%s", "limit_kind": "%s"}',
        chat_id,
        source,
        d.state.used,
        d.state.total,
        "true" if notified else "false",
        d.state.effective_tier.tier or "free",
        d.state.plan_limit_kind or "",
    )
    return notified


def count_walled_now(db: Database) -> tuple[int, int, int]:
    """``(walled, silent, walled_paid)`` across live subscribers, RIGHT NOW.

    Projects from ``evaluate_delivery`` — never a re-implemented ``alert_count >=
    100`` in SQL, which would be a second derivation of the very decision this
    module exists to own. ``silent`` counts walled users who have not been told;
    it is 0 in a healthy system and any non-zero value is a seam defect, which is
    precisely the signal the digest was missing.
    """
    walled = silent = walled_paid = 0
    for chat_id in db.get_active_chat_ids():
        d = evaluate_delivery(db, chat_id)
        if d.allowed:
            continue
        walled += 1
        if d.state.is_paid:
            # CH5f: a walled PAYING subscriber is a different operator signal from a walled free
            # one — it is revenue at its ceiling, not a conversion opportunity.
            walled_paid += 1
        if d.state.quota_100_last_fired_at is None:
            silent += 1
    return walled, silent, walled_paid
