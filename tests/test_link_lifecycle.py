"""OPS-BOT-LINKED-TIER-REFRESH-W1 CH3 — the link has a lifecycle.

A link used to have creation and no other state: nothing ever re-asked the server, so a
revoked key kept paid treatment forever. Chat last4 9937 has been in exactly that state
since 2026-05-08 — `linked_tier='starter'`, `validate-key` answering 404 — and because
`linked_tier in PAID_TIERS` makes `consume_quota` a no-op, the bot-side 100/mo wall never
applied to them.

🛑 BUILD RULE 5 IS WHAT THESE TESTS ARE FOR. Every transition that could reduce a
subscriber's entitlement fires only on a DETERMINED negative. An INDETERMINATE keeps
current state, always. A wrong downgrade walls a paying customer; a late one serves a
lapsed customer a few days longer. Only one of those is worth avoiding.
"""

from __future__ import annotations

from algovault_bot.quota import FREE_TIER_DAILY_QUOTA, FREE_TIER_MONTHLY_QUOTA, Ladder, _fallback_ladder

from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

from algovault_bot import entitlement_drain
from algovault_bot.db import Database
from algovault_bot.entitlement_drain import LINK_INVALID_GRACE, MIN_INVALID_OBSERVATIONS
from algovault_bot.link_validator import KeyCheck


VALID_PRO = KeyCheck(status="VALID", tier="pro", customer_id="cus_x", reason="ok")
VALID_STARTER = KeyCheck(
    status="VALID", tier="starter", customer_id="cus_x", reason="ok"
)
INVALID = KeyCheck(
    status="INVALID", tier=None, customer_id=None, reason="no_active_subscription"
)
INDETERMINATE = KeyCheck(
    status="INDETERMINATE", tier=None, customer_id=None, reason="http_503"
)
BOT_MISCONFIGURED = KeyCheck(
    status="INDETERMINATE", tier=None, customer_id=None, reason="bot_misconfigured"
)


@pytest.fixture()
def db(tmp_path: Path) -> Database:
    """Three linked subscribers, mirroring the live shape measured 2026-08-21."""
    d = Database(str(tmp_path / "t.db"))
    d.upsert_subscriber(1, "free", "en")
    d.upsert_subscriber(2, "paid", "en")
    d.upsert_subscriber(3, "dead", "en")
    d.upsert_subscriber(4, "control", "en")
    d.link_subscriber(2, "av_live_paidkey", "starter")
    d.link_subscriber(3, "av_live_deadkey", "starter")
    d.link_subscriber(4, "av_live_ctrlkey", "starter")
    return d


def _drain(db: Database, checks: dict[int, KeyCheck]) -> dict[str, int]:
    """Run one drain pass with a scripted validator, no network anywhere."""
    key_to_chat = {}
    for chat_id in (2, 3, 4):
        row = db.get_subscriber(chat_id)
        if row is not None and row["linked_api_key"]:
            key_to_chat[row["linked_api_key"]] = chat_id

    def _fake_validate(api_key: str) -> KeyCheck:
        return checks.get(key_to_chat.get(api_key, -1), INDETERMINATE)

    with patch.object(entitlement_drain, "validate_api_key", side_effect=_fake_validate), \
         patch.object(entitlement_drain, "read_state", return_value=None), \
         patch.object(entitlement_drain, "consume", return_value=None):
        return entitlement_drain.drain_entitlement_debits(db.path)


def _row(db: Database, chat_id: int) -> dict:
    r = db.get_subscriber(chat_id)
    assert r is not None
    return {k: r[k] for k in r.keys()}


def _age_the_streak(
    db: Database, chat_id: int, hours: float, observations: int | None = None
) -> None:
    """Backdate `link_invalid_since` — the grace window measures WALL-CLOCK, so this is
    how a long-running streak is expressed without waiting three days.

    OPS-VALIDATE-KEY-INDETERMINATE-W1 CH3 — it now ages the OBSERVATION COUNT too, because
    teardown requires BOTH conditions and a streak that is old is, in reality, a streak that
    accumulated observations while it aged. The drain runs 10x/hour, so that is the rate used.
    Pass `observations=` explicitly to construct the case this helper's default would hide:
    a long ELAPSED window containing almost no determined observations, which is exactly the
    outage shape `MIN_INVALID_OBSERVATIONS` exists to refuse.
    """
    since = (datetime.now(timezone.utc) - timedelta(hours=hours)).strftime(
        "%Y-%m-%d %H:%M:%S"
    )
    streak = observations if observations is not None else max(1, int(hours * 10))
    with db._cursor() as cur:
        cur.execute(
            "UPDATE subscribers SET link_invalid_since = ?, link_invalid_streak = ? "
            "WHERE chat_id = ?",
            (since, streak, chat_id),
        )


# ── the state machine, one test per row ────────────────────────────────────────


def test_VALID_with_matching_tier_is_silent_and_leaves_the_link_alone(db: Database) -> None:
    counts = _drain(db, {2: VALID_STARTER, 3: VALID_STARTER, 4: VALID_STARTER})
    assert counts["revalidated"] == 3
    assert counts["key_invalid"] == 0 and counts["downgraded"] == 0
    for chat_id in (2, 3, 4):
        r = _row(db, chat_id)
        assert r["linked_api_key"] is not None
        assert r["link_invalid_streak"] == 0
        assert r["link_invalid_since"] is None


def test_VALID_with_a_DIFFERENT_tier_updates_silently(db: Database) -> None:
    """A customer who just upgraded does not need a bot message about it — CH2 already
    renders the new tier off the mirror the next refresh writes."""
    counts = _drain(db, {2: VALID_PRO, 3: VALID_STARTER, 4: VALID_STARTER})
    assert counts["downgraded"] == 0
    assert _row(db, 2)["linked_api_key"] is not None


def test_INVALID_advances_the_streak_and_stamps_first_seen(db: Database) -> None:
    counts = _drain(db, {2: VALID_STARTER, 3: INVALID, 4: VALID_STARTER})
    assert counts["key_invalid"] == 1
    r = _row(db, 3)
    assert r["link_invalid_streak"] == 1
    assert r["link_invalid_since"] is not None
    assert r["linked_api_key"] is not None, "one observation is not a downgrade"


def test_INVALID_streak_accumulates_across_passes(db: Database) -> None:
    for expected in (1, 2, 3):
        _drain(db, {2: VALID_STARTER, 3: INVALID, 4: VALID_STARTER})
        assert _row(db, 3)["link_invalid_streak"] == expected
    # ...and `since` is stamped ONCE, at the start
    first = _row(db, 3)["link_invalid_since"]
    _drain(db, {2: VALID_STARTER, 3: INVALID, 4: VALID_STARTER})
    assert _row(db, 3)["link_invalid_since"] == first


# ── 🛑 INDETERMINATE: the proof that matters most ──────────────────────────────


@pytest.mark.parametrize("unknown", [INDETERMINATE, BOT_MISCONFIGURED])
def test_INDETERMINATE_never_advances_the_streak(db: Database, unknown: KeyCheck) -> None:
    counts = _drain(db, {2: VALID_STARTER, 3: unknown, 4: VALID_STARTER})
    assert counts["key_invalid"] == 0
    assert counts["indeterminate"] == 1
    r = _row(db, 3)
    assert r["link_invalid_streak"] == 0
    assert r["link_invalid_since"] is None


@pytest.mark.parametrize("unknown", [INDETERMINATE, BOT_MISCONFIGURED])
def test_INDETERMINATE_never_downgrades_even_past_the_grace_window(
    db: Database, unknown: KeyCheck
) -> None:
    """The single most important assertion in this file."""
    _drain(db, {2: VALID_STARTER, 3: INVALID, 4: VALID_STARTER})
    _age_the_streak(db, 3, hours=LINK_INVALID_GRACE.total_seconds() / 3600.0 + 48)
    aged = _row(db, 3)["link_invalid_streak"]

    counts = _drain(db, {2: VALID_STARTER, 3: unknown, 4: VALID_STARTER})

    assert counts["downgraded"] == 0
    r = _row(db, 3)
    assert r["linked_api_key"] is not None, "an unknown must never tear down a link"
    assert r["linked_tier"] == "starter"
    # OPS-VALIDATE-KEY-INDETERMINATE-W1 CH3 — this line used to read `== 0` with the rationale
    # "an unknown ENDS a streak, it does not extend it". It does neither: it HOLDS. See
    # `test_INDETERMINATE_HOLDS_a_long_running_streak` below for the measured reason.
    # The streak was aged to a realistic count by `_age_the_streak`; the assertion that matters
    # is that the unknown left it EXACTLY where it was.
    assert r["link_invalid_streak"] == aged, "an unknown holds — it neither advances nor resets"


def test_INDETERMINATE_HOLDS_a_long_running_streak(db: Database) -> None:
    """🛑 THE LIVELOCK, RETIRED. OPS-VALIDATE-KEY-INDETERMINATE-W1 CH3.

    This test previously asserted the opposite (`test_INDETERMINATE_resets_a_long_running_streak`)
    and was the specification the defect was written to. `_apply_link_observation`'s own docstring
    has always said an INDETERMINATE "keeps current state and does not advance the grace counter";
    RESETTING is not keeping — it credits the subscriber with a determined VALID on the strength
    of a measurement we failed to take.

    And the signal is GLOBAL: when signal-MCP blips, every linked chat resets in the same pass.

    MEASURED over the entire retained drain log — 3,014 passes, 2026-08-23 to 2026-09-04:
        passes with downgraded > 0      0     (never, not once)
        passes with uncorroborated > 0  0     (corroboration was never the blocker)
        reset events                    9
        longest clean run               578 passes = 57.8h
        needed for the 72h teardown     720 passes = 72.0h
    The teardown was UNREACHABLE for the whole observed record, and two determinedly-invalid
    subscribers sat in that limbo indefinitely — served, unmetered, and invisible.
    """
    for _ in range(5):
        _drain(db, {2: VALID_STARTER, 3: INVALID, 4: VALID_STARTER})
    assert _row(db, 3)["link_invalid_streak"] == 5
    since = _row(db, 3)["link_invalid_since"]

    _drain(db, {2: VALID_STARTER, 3: INDETERMINATE, 4: VALID_STARTER})

    r = _row(db, 3)
    assert r["link_invalid_streak"] == 5, "an unknown must not reset a determined streak"
    assert r["link_invalid_since"] == since, "nor move the clock it is measured against"


def test_an_outage_between_two_invalids_CANNOT_tear_down(db: Database) -> None:
    """The hazard that HOLDING introduces, and the reason elapsed time is no longer sufficient.

    One determined-invalid, a long outage, one more determined-invalid: `elapsed >= 72h` is
    satisfied while we have observed the subscriber as invalid exactly twice. Tearing down there
    would be Build Rule 5 violated by arithmetic instead of by branch. `MIN_INVALID_OBSERVATIONS`
    is the second condition; NEITHER alone may downgrade.
    """
    _drain(db, {2: VALID_STARTER, 3: INVALID, 4: VALID_STARTER})
    # `observations=1` is the whole point: a huge ELAPSED window that contains one determined
    # negative. The helper's default would fabricate 1680 observations and hide the case.
    _age_the_streak(db, 3, hours=LINK_INVALID_GRACE.total_seconds() / 3600.0 + 96, observations=1)
    for _ in range(20):  # well past the grace window, far short of the observation floor
        _drain(db, {2: VALID_STARTER, 3: INDETERMINATE, 4: VALID_STARTER})
    counts = _drain(db, {2: VALID_STARTER, 3: INVALID, 4: VALID_STARTER})

    assert counts["downgraded"] == 0
    assert _row(db, 3)["linked_api_key"] is not None


def test_sustained_invalidity_past_BOTH_conditions_DOES_tear_down(db: Database) -> None:
    """The other direction. A guard that can never fire is not a guard — and for 12.5 measured
    days this one never fired. This is the assertion that proves the retirement actually works."""
    for _ in range(MIN_INVALID_OBSERVATIONS + 1):
        _drain(db, {2: VALID_STARTER, 3: INVALID, 4: VALID_STARTER})
    _age_the_streak(db, 3, hours=LINK_INVALID_GRACE.total_seconds() / 3600.0 + 1)
    counts = _drain(db, {2: VALID_STARTER, 3: INVALID, 4: VALID_STARTER})

    assert counts["downgraded"] == 1
    assert _row(db, 3)["linked_api_key"] is None


def test_VALID_resets_a_long_running_streak(db: Database) -> None:
    """A card that failed once and recovered must cost the customer nothing."""
    for _ in range(5):
        _drain(db, {2: VALID_STARTER, 3: INVALID, 4: VALID_STARTER})
    _age_the_streak(db, 3, hours=71.0)
    _drain(db, {2: VALID_STARTER, 3: VALID_STARTER, 4: VALID_STARTER})
    r = _row(db, 3)
    assert r["link_invalid_streak"] == 0 and r["link_invalid_since"] is None
    # ...and a fresh streak starting now restarts the whole 72h, not the last 1h
    _drain(db, {2: VALID_STARTER, 3: INVALID, 4: VALID_STARTER})
    _drain(db, {2: VALID_STARTER, 3: INVALID, 4: VALID_STARTER})
    assert _row(db, 3)["linked_api_key"] is not None


# ── the grace window ───────────────────────────────────────────────────────────


def test_71h_of_sustained_invalidity_does_NOT_downgrade(db: Database) -> None:
    _drain(db, {2: VALID_STARTER, 3: INVALID, 4: VALID_STARTER})
    _age_the_streak(db, 3, hours=71.0)
    counts = _drain(db, {2: VALID_STARTER, 3: INVALID, 4: VALID_STARTER})
    assert counts["downgraded"] == 0
    assert _row(db, 3)["linked_api_key"] is not None


def test_73h_of_sustained_invalidity_DOES_downgrade(db: Database) -> None:
    _drain(db, {2: VALID_STARTER, 3: INVALID, 4: VALID_STARTER})
    _age_the_streak(db, 3, hours=73.0)
    counts = _drain(db, {2: VALID_STARTER, 3: INVALID, 4: VALID_STARTER})
    assert counts["downgraded"] == 1
    r = _row(db, 3)
    assert r["linked_api_key"] is None, "unlink_subscriber() ran"
    assert r["linked_tier"] is None
    assert r["link_invalid_streak"] == 0, "the episode is over; the counter is cleared"
    assert r["link_invalid_since"] is None


def test_the_downgraded_subscriber_becomes_a_NORMAL_FREE_USER(db: Database) -> None:
    from algovault_bot.quota import FREE_TIER_MONTHLY_QUOTA, get_quota_state

    _drain(db, {2: VALID_STARTER, 3: INVALID, 4: VALID_STARTER})
    _age_the_streak(db, 3, hours=73.0)
    _drain(db, {2: VALID_STARTER, 3: INVALID, 4: VALID_STARTER})

    state = get_quota_state(db, 3)
    assert state.is_paid is False
    assert state.effective_tier == (None, "unknown")
    # GROWTH-TG-QUOTA-PARITY-W1: the CONSTANT, not a literal. The assertion is "this chat is
    # back on the FREE meter", which is a statement about WHICH meter, never about its value.
    assert state.total == FREE_TIER_MONTHLY_QUOTA, "back on the free monthly meter"


def test_a_stale_streak_cannot_survive_an_unlink_into_the_NEXT_link(db: Database) -> None:
    """A streak carried across an unlink could downgrade a brand-new subscription on
    someone else's history."""
    _drain(db, {2: VALID_STARTER, 3: INVALID, 4: VALID_STARTER})
    _age_the_streak(db, 3, hours=73.0)
    _drain(db, {2: VALID_STARTER, 3: INVALID, 4: VALID_STARTER})
    assert _row(db, 3)["linked_api_key"] is None

    db.link_subscriber(3, "av_live_brandnew", "pro")
    r = _row(db, 3)
    assert r["link_invalid_streak"] == 0 and r["link_invalid_since"] is None


def test_a_stale_streak_cannot_survive_a_RELINK_to_a_new_key_either(db: Database) -> None:
    """TG-SIGNIN-W1-R2 review 1 finding 2. A streak describes the key it measured. A chat one
    observation from teardown that re-subscribes and signs in with its NEW key — no unlink in
    between — must not hand the old key's streak to the new one. The notice stamp is not the
    link's to clear."""
    _age_the_streak(db, 3, hours=80.0, observations=MIN_INVALID_OBSERVATIONS - 1)
    db.mark_link_downgrade_notified(3)
    stamp = _row(db, 3)["link_downgrade_notice_at"]
    assert stamp is not None

    db.link_subscriber(3, "av_live_brandnew", "pro")
    r = _row(db, 3)
    assert (r["linked_api_key"], r["linked_tier"]) == ("av_live_brandnew", "pro")
    assert r["link_invalid_streak"] == 0 and r["link_invalid_since"] is None
    assert r["link_downgrade_notice_at"] == stamp


def test_a_relink_to_the_SAME_key_keeps_its_streak(db: Database) -> None:
    """Linking the same key again says nothing about that key, so its record goes on."""
    _age_the_streak(db, 3, hours=80.0, observations=MIN_INVALID_OBSERVATIONS - 1)
    before = _row(db, 3)

    db.link_subscriber(3, "av_live_deadkey", "starter")
    r = _row(db, 3)
    assert r["link_invalid_streak"] == MIN_INVALID_OBSERVATIONS - 1
    assert r["link_invalid_since"] == before["link_invalid_since"]


# ── the cohort-corroboration guard (the 404 ambiguity containment) ─────────────


def test_an_ALL_INVALID_pass_advances_NOTHING(db: Database) -> None:
    """A Stripe outage, or one lost STRIPE_SECRET_KEY, presents as every linked key
    answering 404 at once, because signal-MCP's route drops `validateApiKey`'s
    `indeterminate` flag. N simultaneous cancellations is not a thing that happens."""
    counts = _drain(db, {2: INVALID, 3: INVALID, 4: INVALID})
    assert counts["uncorroborated"] == 3
    assert counts["key_invalid"] == 0
    assert counts["downgraded"] == 0
    for chat_id in (2, 3, 4):
        r = _row(db, chat_id)
        assert r["linked_api_key"] is not None
        assert r["link_invalid_streak"] == 0


def test_an_ALL_INVALID_pass_cannot_downgrade_even_past_the_grace_window(
    db: Database,
) -> None:
    _drain(db, {2: VALID_STARTER, 3: INVALID, 4: VALID_STARTER})
    _age_the_streak(db, 3, hours=999.0)
    counts = _drain(db, {2: INVALID, 3: INVALID, 4: INVALID})
    assert counts["downgraded"] == 0
    assert _row(db, 3)["linked_api_key"] is not None


def test_ONE_invalid_among_valid_peers_IS_corroborated(db: Database) -> None:
    """The real dead key must still be caught — the guard filters outages, not cancellations."""
    counts = _drain(db, {2: VALID_STARTER, 3: INVALID, 4: VALID_STARTER})
    assert counts["uncorroborated"] == 0
    assert counts["key_invalid"] == 1


def test_a_sole_linked_subscriber_is_never_downgraded(db: Database) -> None:
    """Fail-safe direction: with no peer to corroborate against, we cannot tell a
    cancellation from an outage, so we serve. Logged, not absorbed."""
    db.unlink_subscriber(2)
    db.unlink_subscriber(4)
    _drain(db, {3: INVALID})
    _age_the_streak(db, 3, hours=999.0)
    counts = _drain(db, {3: INVALID})
    assert counts["downgraded"] == 0
    assert counts["uncorroborated"] == 1
    assert _row(db, 3)["linked_api_key"] is not None


# ── free-tier and unrelated subscribers are untouched ──────────────────────────


def test_a_free_subscriber_is_never_revalidated_or_touched(db: Database) -> None:
    before = _row(db, 1)
    _drain(db, {2: VALID_STARTER, 3: INVALID, 4: VALID_STARTER})
    _age_the_streak(db, 3, hours=73.0)
    _drain(db, {2: VALID_STARTER, 3: INVALID, 4: VALID_STARTER})
    assert _row(db, 1) == before, "a free subscriber's row must be byte-identical"


def test_a_downgrade_touches_only_the_downgraded_row(db: Database) -> None:
    _drain(db, {2: VALID_STARTER, 3: INVALID, 4: VALID_STARTER})
    peers_before = {c: _row(db, c) for c in (1, 2, 4)}
    _age_the_streak(db, 3, hours=73.0)
    _drain(db, {2: VALID_STARTER, 3: INVALID, 4: VALID_STARTER})
    for c in (1, 2, 4):
        assert _row(db, c) == peers_before[c], f"chat {c} moved during another's downgrade"


def test_revalidation_runs_ABOVE_the_staleness_filter(db: Database) -> None:
    """The placement that makes the lifecycle work at all.

    The mirror-warming poll `continue`s on a FRESH mirror. If revalidation sat underneath
    it, an ACTIVE subscriber — the one whose mirror is always fresh — would never be
    re-asked, which is exactly the population the lifecycle is for.
    """
    db.update_plan_mirror(3, {"tier": "starter", "used": 1, "total": 10}, source="debit")
    assert db.get_subscriber(3)["plan_state_as_of"] is not None  # fresh ⇒ poll would skip
    counts = _drain(db, {2: VALID_STARTER, 3: INVALID, 4: VALID_STARTER})
    assert counts["polled"] == 0, "the fresh mirror was indeed skipped by the poll"
    assert counts["revalidated"] == 3, "...and yet all three were revalidated"
    assert _row(db, 3)["link_invalid_streak"] == 1


# ── 3d — the notice is RATIFIED (architect, 2026-08-21) and LIVE ──────────────
#
# These assertions used to read the other way round: the gate was fail-CLOSED and the tests
# asserted that an unset env var meant NO SEND, because the copy was PENDING-MR1 and an unset
# var must never mean "ship unratified copy to paying customers". Ratification inverts the
# risk — a flag that must be SET on every host to get approved behaviour is one that is off by
# accident on the next host — so the default flipped and these flipped with it. Each is
# annotated with what it used to assert.


def test_the_downgrade_notice_SENDS_by_default_now_that_the_copy_is_ratified(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    # was: `send.assert_not_called()` with the env var unset (PENDING-MR1)
    monkeypatch.delenv("ALGOVAULT_LINK_DOWNGRADE_NOTICE_ENABLED", raising=False)
    _drain(db, {2: VALID_STARTER, 3: INVALID, 4: VALID_STARTER})
    _age_the_streak(db, 3, hours=73.0)
    with patch.object(entitlement_drain, "_send_downgrade_notice", return_value=True) as send:
        _drain(db, {2: VALID_STARTER, 3: INVALID, 4: VALID_STARTER})
        assert send.call_count == 1, "ratified copy must not depend on host env to send"
    assert _row(db, 3)["linked_api_key"] is None, "the DOWNGRADE still happens"
    assert _row(db, 3)["link_downgrade_notice_at"] is not None


def _ladder(monthly: int, daily: int) -> Ladder:
    """The resolved ladder `compose_downgrade` now takes (review 1 F2), with the free figures the
    pin needs. Every other rung is the pinned one; only the two free figures reach the text."""
    return _fallback_ladder()._replace(free_monthly=monthly, free_daily=daily)


def test_the_notice_carries_the_RATIFIED_english_string_verbatim() -> None:
    """Pins the approved wording. A wording change is a public-copy change needing fresh
    ratification, so it must fail here rather than ship quietly.

    RE-PINNED by GROWTH-TG-NOTICE-COMPOSER-AND-WALL-CADENCE-W1-V2 CH2 R7c, whose dispatch is the
    fresh ratification. Everything up to the final clause is byte-identical to the 2026-08-21
    approval; the clause that changed is exactly the one that broke — `Reactivate any time:
    <bare domain>` became `Reactivate any time — tap a plan below`, with the URL moved onto a
    plan-picker button.

    🛑 THE OLD PIN COULD NOT HAVE CAUGHT THIS. It built its expected string by CALLING
    `signup_url` — so when the scheme moved into `SIGNUP_BASE`, both sides changed together and
    the assertion stayed green through a live copy change. The literal below is spelled out in
    full, with no builder call, for exactly that reason.
    """
    from algovault_bot.notices import compose_downgrade

    # GROWTH-TG-FREE-ALLOWANCE-W1: at the pinned ladder the daily cap is NOT material (it equals
    # the monthly allowance), so the live notice is the §Copy C form — the ratified string with
    # only the daily clause removed. Both branches, all three languages: see the pins below.
    notice = compose_downgrade(_ladder(FREE_TIER_MONTHLY_QUOTA, FREE_TIER_DAILY_QUOTA), "en")
    assert notice.text == (
        "Your AlgoVault subscription no longer appears active, so this chat has moved back "
        f"to the free tier ({FREE_TIER_MONTHLY_QUOTA} alerts/month). "
        "Your watchlist is unchanged. Reactivate any time — tap a plan below."
    )
    assert "algovault.com" not in notice.text, "the CTA is a button; the body carries no URL"
    assert notice.campaign == "link_downgraded"
    urls = [b.url for row in notice.markup.inline_keyboard for b in row if b.url]
    assert urls and all("utm_campaign=link_downgraded" in u for u in urls)
    assert all(u.startswith("https://") for u in urls), (
        "a scheme-less domain is what Telegram auto-linked as http:// and failed to open"
    )


# GROWTH-TG-FREE-ALLOWANCE-W1 R2.6 — the downgrade notice, VERBATIM, both branches × three languages.
# Spelled out in full with no builder call, for the reason the EN pin above gives. The material
# branch (a ladder whose daily cap is below its monthly allowance) must stay byte-identical to the
# 2026-09-08 ratification; the non-material branch is §Copy C, ratified at this wave's dispatch.
_DOWNGRADE_PINS = [
    (200, 100, "en",
     "Your AlgoVault subscription no longer appears active, so this chat has moved back "
     "to the free tier (200 alerts/month, 100/day). "
     "Your watchlist is unchanged. Reactivate any time — tap a plan below."),
    (200, 100, "id",
     "Langganan AlgoVault Anda tampaknya sudah tidak aktif, jadi chat ini kembali ke "
     "tier gratis (200 alert/bulan, 100/hari). "
     "Watchlist Anda tidak berubah. Aktifkan kembali kapan saja — ketuk paket di bawah."),
    (200, 100, "zh",
     "你的 AlgoVault 订阅似乎已不再有效，此对话已回到免费套餐（每月 200 条提醒，"
     "每日 100 条）。你的自选列表未受影响。随时可重新订阅——点击下方套餐。"),
    (100, 100, "en",
     "Your AlgoVault subscription no longer appears active, so this chat has moved back "
     "to the free tier (100 alerts/month). "
     "Your watchlist is unchanged. Reactivate any time — tap a plan below."),
    (100, 100, "id",
     "Langganan AlgoVault Anda tampaknya sudah tidak aktif, jadi chat ini kembali ke "
     "tier gratis (100 alert/bulan). "
     "Watchlist Anda tidak berubah. Aktifkan kembali kapan saja — ketuk paket di bawah."),
    (100, 100, "zh",
     "你的 AlgoVault 订阅似乎已不再有效，此对话已回到免费套餐（每月 100 条提醒）。"
     "你的自选列表未受影响。随时可重新订阅——点击下方套餐。"),
]


@pytest.mark.parametrize(
    "monthly,daily,lang,expected", _DOWNGRADE_PINS, ids=[f"{m}-{d}-{lang}" for m, d, lang, _ in _DOWNGRADE_PINS]
)
def test_the_downgrade_notice_is_pinned_verbatim_in_both_branches(
    monthly: int, daily: int, lang: str, expected: str
) -> None:
    from algovault_bot.notices import compose_downgrade

    assert compose_downgrade(_ladder(monthly, daily), lang).text == expected


@pytest.mark.parametrize("flag", ["", "1", "true", "yes", "TRUE", " ", "anything"])
def test_everything_except_literal_0_leaves_the_notice_ENABLED(
    db: Database, monkeypatch: pytest.MonkeyPatch, flag: str
) -> None:
    """Backwards-compatible in the SAFE direction: hosts still carrying the
    pre-ratification `=1` keep sending, and a typo cannot silently mute a ratified notice."""
    monkeypatch.setenv("ALGOVAULT_LINK_DOWNGRADE_NOTICE_ENABLED", flag)
    assert entitlement_drain._downgrade_notice_enabled() is True


def test_the_kill_switch_is_exactly_0(monkeypatch: pytest.MonkeyPatch) -> None:
    # was: `test_the_gate_opens_on_exactly_1`
    monkeypatch.setenv("ALGOVAULT_LINK_DOWNGRADE_NOTICE_ENABLED", "0")
    assert entitlement_drain._downgrade_notice_enabled() is False


def test_the_kill_switch_suppresses_the_send_but_NOT_the_downgrade(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Killing the notice must never wedge the lifecycle — a subscriber is still returned to
    the free tier, they just are not told. That asymmetry is logged at WARNING."""
    monkeypatch.setenv("ALGOVAULT_LINK_DOWNGRADE_NOTICE_ENABLED", "0")
    _drain(db, {2: VALID_STARTER, 3: INVALID, 4: VALID_STARTER})
    _age_the_streak(db, 3, hours=73.0)
    with patch.object(entitlement_drain, "_send_downgrade_notice") as send:
        _drain(db, {2: VALID_STARTER, 3: INVALID, 4: VALID_STARTER})
        send.assert_not_called()
    assert _row(db, 3)["linked_api_key"] is None
    assert _row(db, 3)["link_downgrade_notice_at"] is None


def test_when_ENABLED_the_notice_sends_once_and_is_stamped(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ALGOVAULT_LINK_DOWNGRADE_NOTICE_ENABLED", "1")
    _drain(db, {2: VALID_STARTER, 3: INVALID, 4: VALID_STARTER})
    _age_the_streak(db, 3, hours=73.0)
    with patch.object(entitlement_drain, "_send_downgrade_notice", return_value=True) as send:
        _drain(db, {2: VALID_STARTER, 3: INVALID, 4: VALID_STARTER})
        assert send.call_count == 1
    assert _row(db, 3)["link_downgrade_notice_at"] is not None


def test_a_notice_failure_REFUSES_and_never_takes_the_loop_down(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ALGOVAULT_LINK_DOWNGRADE_NOTICE_ENABLED", raising=False)
    _drain(db, {2: VALID_STARTER, 3: INVALID, 4: VALID_STARTER})
    _age_the_streak(db, 3, hours=73.0)
    with patch.object(entitlement_drain, "_send_downgrade_notice", return_value=False):
        counts = _drain(db, {2: VALID_STARTER, 3: INVALID, 4: VALID_STARTER})
    assert counts["downgraded"] == 1, "the drain completed"
    assert _row(db, 3)["link_downgrade_notice_at"] is None, "not stamped — it did not send"


def test_the_send_helper_refuses_rather_than_raising(db: Database) -> None:
    """`_send_downgrade_notice` is called from a cron loop. It must never raise, even with
    no bot token, no network and no Telegram stack available."""
    with patch("algovault_bot.broadcast.sendDM", side_effect=RuntimeError("no token")):
        assert entitlement_drain._send_downgrade_notice(3, "en", db.path, db) is False


# PRICING-PREPAID-FIRST-BOT-W1 review 1 F2 — the downgrade picker follows the MIRRORED lead. The
# notice used to build its keyboard from `_fallback_ladder()`, so a producer flip of
# `lead_interval` reached every money surface but this one. Driven through the real send path:
# the drain resolves the ladder once, and the notice's figures AND its picker project from it.
_DOWNGRADE_PICKER_BY_LEAD = {
    "month": [
        ["Starter · $9.99/mo", "Starter · $39.90/6mo"],
        ["Pro · $49/mo", "Pro · $129/6mo"],
        ["⭐ Pay with Stars"],
    ],
    "6month": [
        ["Starter · 6 months · $39.90 ($6.65/mo)"],
        ["Pro · 6 months · $129 ($21.50/mo)"],
        ["Pay monthly instead"],
        ["⭐ Pay with Stars"],
    ],
}


@pytest.mark.parametrize("lead", sorted(_DOWNGRADE_PICKER_BY_LEAD))
def test_the_downgrade_picker_follows_the_MIRRORED_lead(db: Database, lead: str) -> None:
    db.upsert_free_tier_ladder(
        free_monthly=FREE_TIER_MONTHLY_QUOTA, free_daily=FREE_TIER_DAILY_QUOTA,
        starter_price_usd=9.99, starter_monthly_calls=10_000,
        fetched_at=datetime.now(timezone.utc).isoformat(),
        lead_interval=lead,
    )
    with patch("algovault_bot.broadcast.sendDM", return_value=True) as send:
        assert entitlement_drain._send_downgrade_notice(3, "en", db.path, db) is True
    markup = send.call_args.kwargs["reply_markup"]
    assert [[b.text for b in row] for row in markup.inline_keyboard] == (
        _DOWNGRADE_PICKER_BY_LEAD[lead]
    )
    urls = [b.url for row in markup.inline_keyboard for b in row if b.url]
    assert urls and all("utm_campaign=link_downgraded" in u for u in urls)
    # The ratified text is untouched by the lead: the §Copy C form at the pinned ladder.
    assert send.call_args.args[1] == (
        "Your AlgoVault subscription no longer appears active, so this chat has moved back "
        f"to the free tier ({FREE_TIER_MONTHLY_QUOTA} alerts/month). "
        "Your watchlist is unchanged. Reactivate any time — tap a plan below."
    )


def test_the_notice_copy_is_trilingual_and_within_300_chars() -> None:
    from algovault_bot.notices import compose_downgrade

    rendered = {
        lang: compose_downgrade(_ladder(FREE_TIER_MONTHLY_QUOTA, FREE_TIER_DAILY_QUOTA), lang).text
        for lang in (None, "en", "id", "zh-Hans")
    }
    for lang, body in rendered.items():
        assert len(body) <= 300, f"{lang} exceeds 300 chars"
        # "one action, and it must be reactivation" — unchanged intent, moved surface. The
        # action used to be asserted by finding a URL in the prose; it is now the BUTTON, and
        # the body must NOT carry a link at all.
        assert "algovault.com" not in body
        assert compose_downgrade(
            _ladder(FREE_TIER_MONTHLY_QUOTA, FREE_TIER_DAILY_QUOTA), lang
        ).markup is not None, f"{lang} must offer the reactivation buttons"
        assert "watchlist" in body.lower() or "自选" in body or "Watchlist" in body
    assert len({rendered["en"], rendered["id"], rendered["zh-Hans"]}) == 3


# ── the counters are a real denominator, not decoration ────────────────────────


def test_revalidated_is_a_denominator_so_a_dark_loop_is_visible(db: Database) -> None:
    """A run of zeroes with no denominator is indistinguishable from a loop that never
    executed — the shape that let a canary alert nobody for 40 consecutive runs."""
    counts = _drain(db, {2: VALID_STARTER, 3: VALID_STARTER, 4: VALID_STARTER})
    assert counts["revalidated"] == 3
    db.unlink_subscriber(2)
    db.unlink_subscriber(3)
    db.unlink_subscriber(4)
    assert _drain(db, {})["revalidated"] == 0


def test_dry_run_revalidates_nothing_and_downgrades_nothing(db: Database) -> None:
    with patch.object(entitlement_drain, "validate_api_key") as v:
        counts = entitlement_drain.drain_entitlement_debits(db.path, dry_run=True)
        v.assert_not_called()
    assert counts["revalidated"] == 0 and counts["downgraded"] == 0


# ── REVENUE-DUNNING-BOUND-W1-V2 CH2 — the lapse can never stall for want of a corroborator ──
#
# MEASURED 2026-10-08 (vault `audits/REVENUE-DUNNING-BOUND-W1-step0.md`, F1): the live linked
# cohort was 3 chats, 0 ENTITLED, all `past_due`. Once each one's retries are exhausted, every
# key answers 404 in the same pass, the cohort guard reads that as an outage, and each chat
# stays linked — uncharged (`key_invalid_404`) and, once its mirror is stale, uncapped —
# forever. A `dunning_exhausted` 404 is not an outage shape: signal-MCP can emit it only after
# Stripe answered for THAT subscription.

EXHAUSTED = KeyCheck(
    status="INVALID", tier=None, customer_id=None, reason="dunning_exhausted"
)


def test_an_ALL_EXHAUSTED_cohort_still_advances_every_streak(db: Database) -> None:
    """The livelock shape: nobody left to corroborate, and the lapse proceeds anyway."""
    counts = _drain(db, {2: EXHAUSTED, 3: EXHAUSTED, 4: EXHAUSTED})
    assert counts["key_invalid"] == 3
    assert counts["uncorroborated"] == 0
    for chat_id in (2, 3, 4):
        assert _row(db, chat_id)["link_invalid_streak"] == 1


def test_a_self_corroborating_INVALID_never_vouches_for_OTHER_chats(db: Database) -> None:
    counts = _drain(db, {2: INVALID, 3: EXHAUSTED, 4: INVALID})
    assert counts["key_invalid"] == 1
    assert counts["uncorroborated"] == 2
    assert _row(db, 3)["link_invalid_streak"] == 1
    assert _row(db, 2)["link_invalid_streak"] == 0, "no vouching for a corroboration-gated reason"
    assert _row(db, 4)["link_invalid_streak"] == 0


@pytest.mark.parametrize(
    "reason",
    ["unrecognised_price", "no_customer", "no_active_subscription", "subscription_ended"],
)
def test_every_other_reason_stays_corroboration_gated(db: Database, reason: str) -> None:
    """The systemic guard is intact for every reason a config-wide fault can produce."""
    other = KeyCheck(status="INVALID", tier=None, customer_id=None, reason=reason)
    counts = _drain(db, {2: other, 3: other, 4: other})
    assert counts["uncorroborated"] == 3
    assert counts["key_invalid"] == 0
    for chat_id in (2, 3, 4):
        assert _row(db, chat_id)["link_invalid_streak"] == 0

    _age_the_streak(db, 3, hours=999.0)
    counts = _drain(db, {2: other, 3: other, 4: other})
    assert counts["downgraded"] == 0, "and no age makes an uncorroborated one act"
    assert _row(db, 3)["linked_api_key"] is not None


def _sole_linked_exhausted(db: Database) -> None:
    """Chat 3 alone in the cohort — the exact shape that used to livelock."""
    db.unlink_subscriber(2)
    db.unlink_subscriber(4)


def test_a_self_corroborating_INVALID_past_the_grace_window_but_short_of_the_floor_holds(
    db: Database,
) -> None:
    _sole_linked_exhausted(db)
    _drain(db, {3: EXHAUSTED})
    _age_the_streak(
        db, 3, hours=LINK_INVALID_GRACE.total_seconds() / 3600.0 + 96, observations=1
    )
    counts = _drain(db, {3: EXHAUSTED})
    assert counts["downgraded"] == 0, "elapsed alone is not sufficient"
    assert _row(db, 3)["link_invalid_streak"] == 2


def test_a_self_corroborating_INVALID_past_the_floor_but_inside_the_grace_window_holds(
    db: Database,
) -> None:
    _sole_linked_exhausted(db)
    for _ in range(MIN_INVALID_OBSERVATIONS + 1):
        counts = _drain(db, {3: EXHAUSTED})
        assert counts["downgraded"] == 0, "observations alone are not sufficient"
    assert _row(db, 3)["link_invalid_streak"] == MIN_INVALID_OBSERVATIONS + 1
    assert _row(db, 3)["linked_api_key"] is not None


def test_a_SOLE_exhausted_subscriber_IS_notified_and_downgraded_past_BOTH_conditions(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Contrast `test_a_sole_linked_subscriber_is_never_downgraded`: same shape, but the
    reason proves the server asked Stripe, so the ratified lapse runs end to end."""
    monkeypatch.delenv("ALGOVAULT_LINK_DOWNGRADE_NOTICE_ENABLED", raising=False)
    _sole_linked_exhausted(db)
    _drain(db, {3: EXHAUSTED})
    _age_the_streak(db, 3, hours=LINK_INVALID_GRACE.total_seconds() / 3600.0 + 1)
    with patch.object(entitlement_drain, "_send_downgrade_notice", return_value=True) as send:
        counts = _drain(db, {3: EXHAUSTED})
        assert send.call_count == 1
    assert counts["downgraded"] == 1
    r = _row(db, 3)
    assert r["linked_api_key"] is None
    assert r["link_downgrade_notice_at"] is not None


def test_the_kill_switch_still_governs_a_self_corroborating_lapse(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ALGOVAULT_LINK_DOWNGRADE_NOTICE_ENABLED", "0")
    _sole_linked_exhausted(db)
    _drain(db, {3: EXHAUSTED})
    _age_the_streak(db, 3, hours=LINK_INVALID_GRACE.total_seconds() / 3600.0 + 1)
    with patch.object(entitlement_drain, "_send_downgrade_notice", return_value=True) as send:
        counts = _drain(db, {3: EXHAUSTED})
        send.assert_not_called()
    assert counts["downgraded"] == 1
    assert _row(db, 3)["link_downgrade_notice_at"] is None
