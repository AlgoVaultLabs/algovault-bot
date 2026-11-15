"""BOT-W2 C2 — /start auth_<key> deep-link flow tests.

Verifies the bot-side branch of the attribution loop:
1. ``/start auth_<api_key>`` calls ``validate_api_key`` (mocked here),
2. on valid: links chat → api_key/tier in subscribers, emits the right reply,
3. on invalid: leaves subscribers untouched + emits the invalid-key message,
4. re-linking with same tier vs upgraded tier produces the right reply,
5. db helpers (link_subscriber / unlink_subscriber) are exercised end-to-end.

OPS-BOT-LINKED-TIER-REFRESH-W1 CH3c DELETED `db.get_linked_state`: P5 measured it
callerless in `src/` and this file was its only consumer, which is precisely the "dark code
that looks wired" shape 3c exists to end. The local `_linked_state` helper below reads the
same pair off `get_subscriber`, which returns the whole row for the same one query.

Live HTTP round-trip against /api/bot/validate-key is NOT exercised here —
that lives in the C2 verification gate (curl against the Hetzner deploy).
"""

from __future__ import annotations

from unittest.mock import patch

import pytest

from algovault_bot.db import Database
from algovault_bot.handlers import handle_link, handle_start
from algovault_bot.link_validator import KeyCheck


TEST_KEY = "av_live_aaaaaaaaaaaaaaaaaaaaaaaa"


def _linked_state(db: Database, chat_id: int) -> tuple[str | None, str | None]:
    """Replaces the deleted `db.get_linked_state` — a test helper, not a shipped API."""
    row = db.get_subscriber(chat_id)
    if row is None:
        return None, None
    return row["linked_api_key"], row["linked_tier"]


# ── db helpers ─────────────────────────────────────────────────


def test_link_subscriber_first_time(tmp_db: Database) -> None:
    tmp_db.upsert_subscriber(42, "alice", "en")
    prev_tier, is_new = tmp_db.link_subscriber(42, TEST_KEY, "starter")
    assert is_new is True
    assert prev_tier is None
    api_key, tier = _linked_state(tmp_db, 42)
    assert api_key == TEST_KEY
    assert tier == "starter"


def test_link_subscriber_re_link_same_tier(tmp_db: Database) -> None:
    tmp_db.upsert_subscriber(42, "alice", "en")
    tmp_db.link_subscriber(42, TEST_KEY, "starter")
    prev_tier, is_new = tmp_db.link_subscriber(42, TEST_KEY, "starter")
    assert is_new is False
    assert prev_tier == "starter"


def test_link_subscriber_upgrade(tmp_db: Database) -> None:
    tmp_db.upsert_subscriber(42, "alice", "en")
    tmp_db.link_subscriber(42, TEST_KEY, "starter")
    prev_tier, is_new = tmp_db.link_subscriber(42, "av_live_NEW", "pro")
    assert is_new is False
    assert prev_tier == "starter"
    api_key, tier = _linked_state(tmp_db, 42)
    assert api_key == "av_live_NEW"
    assert tier == "pro"


def test_unlink_subscriber(tmp_db: Database) -> None:
    tmp_db.upsert_subscriber(42, "alice", "en")
    tmp_db.link_subscriber(42, TEST_KEY, "starter")
    tmp_db.unlink_subscriber(42)
    api_key, tier = _linked_state(tmp_db, 42)
    assert api_key is None
    assert tier is None


def test_linked_state_of_an_unknown_chat_is_empty(tmp_db: Database) -> None:
    api_key, tier = _linked_state(tmp_db, 9999)
    assert api_key is None
    assert tier is None


# ── handle_link replies ────────────────────────────────────────


@pytest.fixture()
def _valid_starter() -> KeyCheck:
    return KeyCheck(
        status="VALID", tier="starter", customer_id="cus_test123", reason="ok"
    )


@pytest.fixture()
def _valid_pro() -> KeyCheck:
    return KeyCheck(status="VALID", tier="pro", customer_id="cus_test123", reason="ok")


@pytest.fixture()
def _determined_invalid() -> KeyCheck:
    """OPS-BOT-LINKED-TIER-REFRESH-W1 CH1: the invalid-key message is now reachable ONLY
    from a DETERMINED negative. `validate_api_key` no longer has a None inhabitant, so a
    test that used to stub `None` must say WHICH of the six former meanings it means."""
    return KeyCheck(
        status="INVALID", tier=None, customer_id=None, reason="no_active_subscription"
    )


# TG-SIGNIN-W1 R1.3 — every confirmation is §Copy B3 plus the live quota line. The figures below
# are DELIBERATELY not any plan's real size: the line must render what the server said, so a
# renderer that typed a plan's figure would fail here.
PERIOD_START = "2026-11-16T00:00:00+00:00"
RESETS = "Resets 16 Dec 2026."  # PERIOD_START + the 30-day window, in the one reset format


def _state(used: int | None = 1234, total: int | None = 4321, period_start: str | None = PERIOD_START,
           tier: str = "starter") -> dict:
    """An `/api/entitlement/state` 200 body, in the server's own key names."""
    return {
        "ok": True, "outcome": "READ", "tier": tier, "used": used, "total": total,
        "remaining": None if total is None else total - (used or 0), "allowed": True,
        "limit": None, "period_start": period_start, "daily_day": None, "next_plan": None,
    }


def _link(db: Database, check: KeyCheck, state: dict | None, key: str = TEST_KEY,
          chat_id: int = 42) -> str:
    with patch("algovault_bot.handlers.validate_api_key", return_value=check), \
         patch("algovault_bot.signin.read_state", return_value=state):
        return handle_link(db, chat_id, "alice", "en", key)


def test_handle_link_first_time_starter(tmp_db: Database, _valid_starter: KeyCheck) -> None:
    reply = _link(tmp_db, _valid_starter, _state())
    assert reply == f"✅ Signed in — Starter plan\n📊 Quota: 1,234 / 4,321 calls · {RESETS}"
    api_key, tier = _linked_state(tmp_db, 42)
    assert api_key == TEST_KEY
    assert tier == "starter"


def test_the_quota_line_is_read_FROM_the_mirror_it_just_wrote(
    tmp_db: Database, _valid_starter: KeyCheck
) -> None:
    """R1.3: read_state -> update_plan_mirror (source `signin`) -> used/total from the mirror."""
    _link(tmp_db, _valid_starter, _state())
    row = tmp_db.get_subscriber(42)
    assert (row["plan_used"], row["plan_total"]) == (1234, 4321)
    assert row["plan_state_source"] == "signin"
    assert row["plan_state_as_of"] is not None
    assert row["plan_period_start"] == PERIOD_START


def test_handle_link_invalid_key(tmp_db: Database, _determined_invalid: KeyCheck) -> None:
    reply = _link(tmp_db, _determined_invalid, _state())
    # §Copy B6, verbatim.
    assert reply == (
        "❌ Key not recognized. Check it and try again.\n"
        "Just subscribed? Your key can take a minute to activate."
    )
    api_key, tier = _linked_state(tmp_db, 42)
    assert api_key is None
    assert tier is None


def test_handle_link_re_link_same_tier(tmp_db: Database, _valid_starter: KeyCheck) -> None:
    _link(tmp_db, _valid_starter, _state())
    reply = _link(tmp_db, _valid_starter, _state(used=1300))
    assert reply == f"✅ Already signed in — Starter plan\n📊 Quota: 1,300 / 4,321 calls · {RESETS}"


def test_handle_link_tier_upgrade(
    tmp_db: Database, _valid_starter: KeyCheck, _valid_pro: KeyCheck
) -> None:
    _link(tmp_db, _valid_starter, _state())
    reply = _link(tmp_db, _valid_pro, _state(used=0, total=98765, tier="pro"), key="av_live_NEW")
    assert reply == f"✅ Plan updated: Starter → Pro\n📊 Quota: 0 / 98,765 calls · {RESETS}"
    api_key, tier = _linked_state(tmp_db, 42)
    assert api_key == "av_live_NEW"
    assert tier == "pro"


# ── R1.3's three fallbacks: read failed · no ceiling · no window yet ──────────


@pytest.mark.parametrize("failed", [None, {"_http_status": 404}, {"_http_status": 503}])
def test_a_failed_read_states_the_plan_size_from_the_ladder(
    tmp_db: Database, _valid_starter: KeyCheck, failed: dict | None
) -> None:
    from algovault_bot.quota import resolve_ladder

    reply = _link(tmp_db, _valid_starter, failed)
    total = resolve_ladder(tmp_db).starter_monthly_calls
    assert reply == f"✅ Signed in — Starter plan\n📊 Quota: {total:,} calls / 30 days"
    # Nothing was observed, so nothing is written into the mirror.
    assert tmp_db.get_subscriber(42)["plan_state_as_of"] is None


def test_a_body_without_an_integer_used_is_a_failed_read_and_writes_nothing(
    tmp_db: Database, _valid_pro: KeyCheck
) -> None:
    from algovault_bot.quota import resolve_ladder

    reply = _link(tmp_db, _valid_pro, {"valid": True, "tier": "pro"})
    assert reply.endswith(f"📊 Quota: {resolve_ladder(tmp_db).pro_monthly_calls:,} calls / 30 days")
    assert tmp_db.get_subscriber(42)["plan_state_as_of"] is None


def test_no_ceiling_states_usage_only_and_never_unlimited(
    tmp_db: Database, _valid_starter: KeyCheck
) -> None:
    reply = _link(tmp_db, _valid_starter, _state(used=77, total=None))
    assert reply == "✅ Signed in — Starter plan\n📊 Quota: 77 calls used"
    assert "unlimited" not in reply.lower()


def test_no_window_yet_says_when_the_plan_window_rolls(
    tmp_db: Database, _valid_starter: KeyCheck
) -> None:
    """`period_start` is null until the key's first call — the reset sentence's own fallback."""
    reply = _link(tmp_db, _valid_starter, _state(used=0, period_start=None))
    assert reply.endswith("📊 Quota: 0 / 4,321 calls · Resets when your 30-day plan window rolls.")


def test_a_tier_the_ladder_cannot_size_carries_no_guessed_line(tmp_db: Database) -> None:
    enterprise = KeyCheck(status="VALID", tier="enterprise", customer_id="c", reason="ok")
    reply = _link(tmp_db, enterprise, None)
    assert reply == "✅ Signed in — Enterprise plan"


def test_handle_link_creates_subscriber_implicitly(
    tmp_db: Database, _valid_starter: KeyCheck
) -> None:
    # New chat going straight to /start auth_<key> with no prior /start
    _link(tmp_db, _valid_starter, None, chat_id=999)
    assert tmp_db.get_subscriber(999) is not None


# ── plain /start preserves W1 behavior ─────────────────────────


def test_handle_start_no_param_unchanged(tmp_db: Database) -> None:
    reply = handle_start(tmp_db, 42, "alice", "en")
    assert "👋 Welcome to AlgoVault" in reply
