"""GROWTH-TG-QUOTA-PARITY-W1 CH2a — the ladder mirror's parser.

The single most important property here is NEGATIVE: the parser must IGNORE keys it does not
know. signal-MCP's `/api/plans/public` is a public endpoint that will grow fields; a strict parser
would turn every additive change there into a silent bot outage, dropping the whole free base to
the fallback ladder for no reason. That is pinned below with a fixture carrying invented keys.
"""
from __future__ import annotations

import os
from unittest.mock import patch

import pytest

from algovault_bot import entitlement_drain
from algovault_bot.db import Database
from algovault_bot.ladder_client import ladder_url, parse_ladder
from algovault_bot.quota import (
    FREE_TIER_DAILY_QUOTA,
    FREE_TIER_MONTHLY_QUOTA,
    LEAD_INTERVAL,
    PRO_DAILY_CALLS,
    PRO_MONTHLY_CALLS,
    PRO_PRICE_6MONTH_USD,
    PRO_PRICE_USD,
    STARTER_DAILY_CALLS,
    STARTER_MONTHLY_CALLS,
    STARTER_PRICE_6MONTH_USD,
    STARTER_PRICE_USD,
    _fallback_ladder,
    resolve_ladder,
)

_CTA = {
    "brand": "The Brain Layer for AI Trading Agents",
    "note": "Building an agent? Get a free API key — higher limits, all tools, x402 pay-per-call.",
    "get_started": "https://algovault.com/#pricing",
    "docs": "https://algovault.com/docs.html",
}

#: The live response, captured verbatim 2026-12-14T13:32:50Z (cache-busted) from production after
#: PRICING-PREPAID-FIRST-W1 (signal `b6ea6a3e`) added the top-level `lead_interval` — the paid
#: period AlgoVault's own pages offer first, which the bot's plan picker now follows. It also
#: carries `free.keyless`, a key the bot does not read and must ignore.
LIVE_BODY = {
    "free": {"monthly_calls": 200, "daily_calls": 100,
             "telegram": {"monthly_alerts": 100, "daily_alerts": 100},
             "keyless": {"monthly_calls": 20}},
    "tiers": [
        {"id": "starter", "label": "Starter", "monthly_calls": 10000,
         "daily_calls": 1000, "price_usd": 9.99, "price_usd_6month": 39.9},
        {"id": "pro", "label": "Pro", "monthly_calls": 100000,
         "daily_calls": 10000, "price_usd": 49, "price_usd_6month": 129},
        {"id": "enterprise", "label": "Enterprise", "monthly_calls": None,
         "daily_calls": None, "price_usd": None, "price_usd_6month": None},
    ],
    "lead_interval": "6month",
    "generated_at": "2026-12-14T13:32:50.495Z",
    "_algovault": _CTA,
}

#: The response as it was BEFORE PRICING-PREPAID-FIRST-W1 — captured verbatim 2026-10-09T07:53:31Z
#: (cache-busted) after GROWTH-TG-FREE-ALLOWANCE-W1 CH1 (signal `0b1ea5d0`) added `free.telegram`.
#: Contract: audits/api-plans-public-shape-snapshot-2026-10-09.json (signal-MCP).
#:
#: 🛑 The DEPLOY-ORDER fixture for the lead period: it carries no `lead_interval`, which is what an
#: older (or rolled-back) server publishes. It must still parse WHOLE, with `lead_interval` None —
#: the drain writes NULL and the picker serves the pinned `LEAD_INTERVAL`.
PRE_LEAD_BODY = {
    "free": {"monthly_calls": 200, "daily_calls": 100,
             "telegram": {"monthly_alerts": 100, "daily_alerts": 100}},
    "tiers": [
        {"id": "starter", "label": "Starter", "monthly_calls": 10000,
         "daily_calls": 1000, "price_usd": 9.99, "price_usd_6month": 39.9},
        {"id": "pro", "label": "Pro", "monthly_calls": 100000,
         "daily_calls": 10000, "price_usd": 49, "price_usd_6month": 129},
        {"id": "enterprise", "label": "Enterprise", "monthly_calls": None,
         "daily_calls": None, "price_usd": None, "price_usd_6month": None},
    ],
    "generated_at": "2026-10-09T07:53:31.158Z",
    "_algovault": _CTA,
}

#: The response as it was BEFORE GROWTH-TG-FREE-ALLOWANCE-W1 CH1 — captured verbatim 2026-09-06
#: (then the live body; Contract: audits/api-plans-public-shape-snapshot-2026-09-06.json).
#:
#: 🛑 The DEPLOY-ORDER fixture for the per-surface allowance: it carries no `free.telegram`, which
#: is what an older (or rolled-back) server publishes. The parser must then read the API pair, so
#: the meter keeps serving the ladder that server actually enforces.
PRE_TELEGRAM_BODY = {
    "free": {"monthly_calls": 200, "daily_calls": 100},
    "tiers": [
        {"id": "starter", "label": "Starter", "monthly_calls": 10000,
         "daily_calls": 1000, "price_usd": 9.99, "price_usd_6month": 39.9},
        {"id": "pro", "label": "Pro", "monthly_calls": 100000,
         "daily_calls": 10000, "price_usd": 49, "price_usd_6month": 129},
        {"id": "enterprise", "label": "Enterprise", "monthly_calls": 100000,
         "daily_calls": None, "price_usd": 299, "price_usd_6month": None},
    ],
    "generated_at": "2026-09-06T14:58:22.411Z",
    "_algovault": _CTA,
}

#: The response as it was BEFORE R1 — captured verbatim 2026-08-27, kept on purpose.
#:
#: 🛑 This is not dead history. It is the DEPLOY-ORDER fixture: for the window between the bot
#: deploying and signal-MCP deploying (or if that deploy is ever rolled back), this is what the
#: mirror actually receives. The parser must read the absent prepay field as None — never as a
#: synthetic zero, and never by rejecting the whole payload — so the caller serves its pinned
#: constant. That property is what makes the two repos' deploy order free rather than lockstep.
PRE_PREPAY_BODY = {
    "free": {"monthly_calls": 200, "daily_calls": 100},
    "tiers": [
        {"id": "starter", "label": "Starter", "monthly_calls": 10000,
         "daily_calls": 1000, "price_usd": 9.99},
        {"id": "pro", "label": "Pro", "monthly_calls": 100000,
         "daily_calls": 10000, "price_usd": 49},
        {"id": "enterprise", "label": "Enterprise", "monthly_calls": 100000,
         "daily_calls": None, "price_usd": 299},
    ],
    "generated_at": "2026-08-27T12:59:58.767Z",
    "_algovault": _CTA,
}


#: What both captured bodies mirror, apart from the lead period. ONE literal, so the old-body and
#: new-body assertions below cannot drift apart on a field neither of them is about.
_MIRRORED_RUNGS = {
    "free_monthly": 100,
    "free_daily": 100,
    "starter_price_usd": 9.99,
    "starter_monthly_calls": 10000,
    "starter_daily_calls": 1000,
    "starter_price_usd_6month": 39.9,
    "pro_price_usd": 49.0,
    "pro_monthly_calls": 100000,
    "pro_daily_calls": 10000,
    "pro_price_usd_6month": 129.0,
}


def test_parses_the_live_response() -> None:
    out = parse_ladder(LIVE_BODY)
    assert out == {**_MIRRORED_RUNGS, "lead_interval": "6month"}


# ── PRICING-PREPAID-FIRST-BOT-W1 — the published lead period ─────────────────────────────────


def test_the_pre_lead_body_still_parses_whole_with_the_lead_absent() -> None:
    """AC 1.3, old body: everything it carried still mirrors; the lead period reads ABSENT."""
    assert parse_ladder(PRE_LEAD_BODY) == {**_MIRRORED_RUNGS, "lead_interval": None}


def test_a_published_month_lead_parses_to_month() -> None:
    assert parse_ladder({**LIVE_BODY, "lead_interval": "month"}) == {
        **_MIRRORED_RUNGS, "lead_interval": "month",
    }


@pytest.mark.parametrize(
    "value",
    ["year", "", "6Month", "MONTH", "6months", "annual", 6, 0, None, True, ["6month"],
     {"interval": "6month"}],
)
def test_an_unknown_lead_interval_reads_ABSENT_and_drops_nothing_else(value) -> None:
    """Refuse, never throw: a lead period outside `BillingInterval` is None, and the ladder beside
    it — the free rung the meter enforces — still mirrors whole."""
    assert parse_ladder({**LIVE_BODY, "lead_interval": value}) == {
        **_MIRRORED_RUNGS, "lead_interval": None,
    }


def _drain_with(db: Database, body: dict) -> None:
    """One real entitlement-drain pass whose ladder fetch returns `parse_ladder(body)`.

    Hermetic: the DB holds no subscriber, and the three per-subscriber network seams are stubbed
    anyway, so the only thing this pass can do is the ladder refresh under test.
    """
    with patch.object(entitlement_drain, "fetch_ladder", return_value=parse_ladder(body)), \
         patch.object(entitlement_drain, "validate_api_key", side_effect=AssertionError), \
         patch.object(entitlement_drain, "read_state", return_value=None), \
         patch.object(entitlement_drain, "consume", return_value=None):
        counts = entitlement_drain.drain_entitlement_debits(db.path)
    assert counts["ladder_fetched"] == 1


def _mirrored_lead(db: Database) -> object:
    row = db.get_free_tier_ladder()
    assert row is not None
    return row["lead_interval"]


@pytest.mark.parametrize(
    ("body", "column", "resolved"),
    [
        (LIVE_BODY, "6month", "6month"),
        ({**LIVE_BODY, "lead_interval": "month"}, "month", "month"),
        (PRE_LEAD_BODY, None, LEAD_INTERVAL),
        ({**LIVE_BODY, "lead_interval": "year"}, None, LEAD_INTERVAL),
    ],
    ids=["new-body-6month", "mirrored-month", "old-body", "unknown-value"],
)
def test_the_drain_mirrors_the_lead_and_resolve_ladder_serves_it(
    tmp_db: Database, body: dict, column: object, resolved: str
) -> None:
    """AC 1.1 end to end: parse → the drain's upsert → `free_tier_ladder.lead_interval` →
    `resolve_ladder`. A mirrored `month` resolves to `month`; NULL resolves to the pin."""
    _drain_with(tmp_db, body)
    assert _mirrored_lead(tmp_db) == column
    ladder = resolve_ladder(tmp_db)
    assert ladder.source == "mirror"
    assert ladder.lead_interval == resolved
    # The rest of the ladder mirrored alongside, whatever the lead period did.
    assert ladder.free_monthly == 100 and ladder.pro_price_usd_6month == 129.0


def test_a_mirrored_month_survives_a_later_body_without_the_key_only_as_NULL(
    tmp_db: Database,
) -> None:
    """A rolled-back server stops publishing the key: the next drain overwrites the mirror with
    NULL, and the picker goes back to the pin. A stale `month` must not outlive its source."""
    _drain_with(tmp_db, {**LIVE_BODY, "lead_interval": "month"})
    assert resolve_ladder(tmp_db).lead_interval == "month"
    _drain_with(tmp_db, PRE_LEAD_BODY)
    assert _mirrored_lead(tmp_db) is None
    assert resolve_ladder(tmp_db).lead_interval == LEAD_INTERVAL


@pytest.mark.parametrize("stored", ["year", "6MONTH", "", "monthly"])
def test_an_unknown_value_IN_THE_COLUMN_resolves_to_the_pin(tmp_db: Database, stored: str) -> None:
    """The column is unconstrained, so the reader is the last line: a value no parser of ours would
    write (a future term, a hand edit) refuses to the pin and never throws."""
    _drain_with(tmp_db, LIVE_BODY)
    with tmp_db._cursor() as cur:
        cur.execute("UPDATE free_tier_ladder SET lead_interval = ? WHERE id = 1", (stored,))
    ladder = resolve_ladder(tmp_db)
    assert ladder.lead_interval == LEAD_INTERVAL
    assert ladder.source == "mirror", "one unreadable field must not drop the whole mirror"


def test_the_fallback_ladder_leads_with_the_pin() -> None:
    assert LEAD_INTERVAL == "6month"
    assert _fallback_ladder().lead_interval == LEAD_INTERVAL


# ── GROWTH-TG-FREE-ALLOWANCE-W1 R2.1 — the bot reads its OWN allowance ──────────────────────────


def test_the_free_allowance_comes_from_free_telegram_not_the_api_pair() -> None:
    """New body: `free.telegram` is the bot's allowance. The API pair beside it (200) is a
    different surface's figure and must not leak into the meter."""
    out = parse_ladder(LIVE_BODY)
    assert out is not None
    assert (out["free_monthly"], out["free_daily"]) == (100, 100)
    assert out["free_monthly"] != LIVE_BODY["free"]["monthly_calls"]


def test_an_older_server_falls_back_to_the_api_pair() -> None:
    """Old body: no `free.telegram` → the API pair, i.e. the ladder that server enforces. This is
    what makes the two repos' deploy order free."""
    out = parse_ladder(PRE_TELEGRAM_BODY)
    assert out is not None
    assert (out["free_monthly"], out["free_daily"]) == (200, 100)


@pytest.mark.parametrize(
    "telegram",
    [
        "not-an-object",
        {},
        {"monthly_alerts": 100},                                  # no daily
        {"monthly_alerts": 0, "daily_alerts": 100},               # zero is not an allowance
        {"monthly_alerts": -5, "daily_alerts": 100},
        {"monthly_alerts": "100", "daily_alerts": 100},           # a string is not an int
        {"monthly_alerts": True, "daily_alerts": 100},            # bool is an int subclass
        {"monthly_alerts": 100, "daily_alerts": None},
    ],
)
def test_a_garbage_telegram_block_falls_back_to_the_api_pair_as_a_PAIR(telegram) -> None:
    """Garbage: an unusable block is ignored WHOLE. Taking a usable monthly from it beside the
    API's daily would serve a ladder nobody published."""
    body = {**LIVE_BODY, "free": {"monthly_calls": 200, "daily_calls": 100, "telegram": telegram}}
    out = parse_ladder(body)
    assert out is not None
    assert (out["free_monthly"], out["free_daily"]) == (200, 100)


def test_a_body_without_the_prepay_field_reads_ABSENT_never_synthetic() -> None:
    """GROWTH-TG-PLAN-PICKER-W1 R2 — the deploy-order property, asserted.

    A bot deployed BEFORE signal-MCP's R1 (or after a rollback of it) receives exactly
    `PRE_PREPAY_BODY`. Every other rung must still mirror, and the two prepay totals must be
    None — the caller's signal to serve its pinned constant. A zero here would render `$0/6mo`
    to a paying prospect; a rejected payload would drop the whole free base to the fallback.
    """
    out = parse_ladder(PRE_PREPAY_BODY)
    assert out is not None
    assert out["starter_price_usd_6month"] is None
    assert out["pro_price_usd_6month"] is None
    # Everything the older endpoint DID carry still mirrors — absence is per-field, not total.
    assert out["free_monthly"] == 200 and out["free_daily"] == 100
    assert out["starter_price_usd"] == 9.99 and out["starter_daily_calls"] == 1000
    assert out["pro_price_usd"] == 49.0 and out["pro_daily_calls"] == 10000


def test_the_pro_rung_is_selected_by_id_not_position() -> None:
    """The same rule as the starter rung, on the generalised `_rung` reader.

    Reversing the ladder puts Enterprise first. A position-indexed reader would mirror
    Enterprise's $299 as Pro's price and publish it on a button.
    """
    body = {**LIVE_BODY, "tiers": list(reversed(LIVE_BODY["tiers"]))}
    out = parse_ladder(body)
    assert out is not None
    assert out["pro_price_usd"] == 49.0
    assert out["pro_monthly_calls"] == 100000
    assert out["pro_price_usd_6month"] == 129.0


def test_unknown_keys_are_IGNORED_never_rejected() -> None:
    """🛑 The ratified contract (CH1 §2 / Q3=b).

    `_algovault` is already an unknown-to-the-meter key and is in the live body above. This adds
    two INVENTED ones, top-level and per-tier, standing in for whatever signal-MCP ships next. A
    parser that rejected them would take the bot's whole free lane to the fallback ladder on a
    change that broke nothing.
    """
    body = {
        **LIVE_BODY,
        "some_future_field": {"nested": [1, 2, 3]},
        "another_new_key": "whatever",
    }
    body["tiers"] = [{**t, "future_per_tier_key": True} for t in body["tiers"]]
    assert parse_ladder(body) == parse_ladder(LIVE_BODY)


def test_the_starter_rung_is_selected_by_id_not_position() -> None:
    """`tiers[0]` would silently become Pro the day the ladder is reordered."""
    body = {**LIVE_BODY, "tiers": list(reversed(LIVE_BODY["tiers"]))}
    out = parse_ladder(body)
    assert out is not None
    assert out["starter_price_usd"] == 9.99
    assert out["starter_monthly_calls"] == 10000


def test_a_missing_starter_rung_degrades_only_the_price() -> None:
    """The starter rung feeds COPY; the free rung feeds ENFORCEMENT. Losing the former must not
    drop the latter."""
    body = {**LIVE_BODY, "tiers": [t for t in LIVE_BODY["tiers"] if t["id"] != "starter"]}
    out = parse_ladder(body)
    assert out is not None
    tg = LIVE_BODY["free"]["telegram"]
    assert (out["free_monthly"], out["free_daily"]) == (tg["monthly_alerts"], tg["daily_alerts"])
    assert out["starter_price_usd"] is None and out["starter_monthly_calls"] is None


@pytest.mark.parametrize(
    "body",
    [
        None,
        "not a dict",
        {},
        {"free": None},
        {"free": {}},
        {"free": {"monthly_calls": 200}},                      # no daily
        {"free": {"daily_calls": 100}},                        # no monthly
        {"free": {"monthly_calls": 0, "daily_calls": 100}},    # zero is not a quota
        {"free": {"monthly_calls": -5, "daily_calls": 100}},
        {"free": {"monthly_calls": "200", "daily_calls": 100}},  # a string is not an int
        {"free": {"monthly_calls": True, "daily_calls": 100}},   # bool is an int subclass
    ],
)
def test_an_unusable_payload_returns_none(body) -> None:
    """None means "keep the mirror you have and serve the fallback" — never "refuse the user"."""
    assert parse_ladder(body) is None


def test_ladder_url_is_derived_from_the_mcp_url(monkeypatch) -> None:
    """No third URL env var: the base is the /mcp sibling, exactly as referral_client does it."""
    monkeypatch.setenv("ALGOVAULT_MCP_URL", "https://api.algovault.com/mcp")
    assert ladder_url() == "https://api.algovault.com/api/plans/public"
    monkeypatch.setenv("ALGOVAULT_MCP_URL", "https://api.algovault.com/mcp/")
    assert ladder_url() == "https://api.algovault.com/api/plans/public"
    monkeypatch.delenv("ALGOVAULT_MCP_URL", raising=False)
    assert ladder_url() == "http://127.0.0.1:3000/api/plans/public"


def test_the_pinned_fallbacks_equal_the_captured_live_ladder() -> None:
    """🛑 CH2b's acceptance criterion, in the deterministic form.

    A fallback that has drifted from the thing it stands in for is the same defect as a hand-typed
    constant. This asserts against LIVE_BODY, captured verbatim from production on 2026-12-14 —
    hermetic, so it cannot flake on a network blip. The NON-hermetic half (does LIVE_BODY still
    match production?) is `test_live_endpoint_still_matches_the_pinned_fallbacks` below, which is
    opt-in precisely because a suite that needs the internet is a suite that fails on a train.
    """
    out = parse_ladder(LIVE_BODY)
    assert out is not None
    assert out["free_monthly"] == FREE_TIER_MONTHLY_QUOTA
    assert out["free_daily"] == FREE_TIER_DAILY_QUOTA
    assert out["starter_price_usd"] == STARTER_PRICE_USD
    assert out["starter_monthly_calls"] == STARTER_MONTHLY_CALLS
    # GROWTH-TG-PLAN-PICKER-W1 R2 — the six new rungs inherit the criterion. A pinned fallback
    # that has drifted from the ladder it stands in for renders a WRONG PRICE on a live button.
    assert out["starter_daily_calls"] == STARTER_DAILY_CALLS
    assert out["starter_price_usd_6month"] == STARTER_PRICE_6MONTH_USD
    assert out["pro_price_usd"] == PRO_PRICE_USD
    assert out["pro_monthly_calls"] == PRO_MONTHLY_CALLS
    assert out["pro_daily_calls"] == PRO_DAILY_CALLS
    assert out["pro_price_usd_6month"] == PRO_PRICE_6MONTH_USD
    # PRICING-PREPAID-FIRST-BOT-W1 — the pinned lead period inherits it too: a drifted pin would
    # lead the picker with a period AlgoVault's own pages no longer lead with.
    assert out["lead_interval"] == LEAD_INTERVAL


@pytest.mark.skipif(
    not os.environ.get("ALGOVAULT_LIVE_LADDER_CHECK"),
    reason="live network probe; set ALGOVAULT_LIVE_LADDER_CHECK=1 to run",
)
def test_live_endpoint_still_matches_the_pinned_fallbacks() -> None:
    """The seam the hermetic test above is structurally blind to.

    A hermetic fixture cannot notice that production has moved away from it — that is exactly what
    `verification-gates.md` means by "a hermetic self-test is blind to what its own seam replaces".
    This hits the real endpoint. Opt-in, and run by hand at ship time with the output pasted into
    the wave report.
    """
    import httpx

    url = os.environ.get(
        "ALGOVAULT_LIVE_LADDER_URL", "https://api.algovault.com/api/plans/public"
    )
    out = parse_ladder(httpx.get(url, timeout=20.0).json())
    assert out is not None, f"live endpoint returned an unusable body: {url}"
    assert out["free_monthly"] == FREE_TIER_MONTHLY_QUOTA
    assert out["free_daily"] == FREE_TIER_DAILY_QUOTA
    assert out["starter_price_usd"] == STARTER_PRICE_USD
    assert out["starter_monthly_calls"] == STARTER_MONTHLY_CALLS
    assert out["starter_daily_calls"] == STARTER_DAILY_CALLS
    assert out["starter_price_usd_6month"] == STARTER_PRICE_6MONTH_USD
    assert out["pro_price_usd"] == PRO_PRICE_USD
    assert out["pro_monthly_calls"] == PRO_MONTHLY_CALLS
    assert out["pro_daily_calls"] == PRO_DAILY_CALLS
    assert out["pro_price_usd_6month"] == PRO_PRICE_6MONTH_USD
    assert out["lead_interval"] == LEAD_INTERVAL
