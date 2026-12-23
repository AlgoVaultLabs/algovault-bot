"""TG-WATCH-DEDUP-W1 — a `/watch` trade call is sent when it says something new.

The rule (Mr.1, 2026-12-23): send a BUY/SELL when it is the first one, flips direction, or returns
after a HOLD. While the direction holds, send again only when confidence has moved 10 points or
more, EITHER way, from the last call SENT. Every other repeat is silent and uses no quota.

Why: one subscriber got 20 XRP 5m BUY cards in one night, one per candle, for one unchanged call.

Every test drives the real `run_cycle`, one call per candle, so the row it reads is the row
`list_due_watches` selects and the state it writes is the state the next candle reads.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from typing import Any

import pytest

from algovault_bot import alert_engine, mcp_client
from algovault_bot.db import Database
from algovault_bot.mcp_client import McpError
from algovault_bot.quota import FREE_TIER_MONTHLY_QUOTA

CHAT = 1


class _Mcp:
    """`McpClient` answering one candle: `calls` maps "COIN" or "COIN TF" to a (call, confidence)
    pair or an exception. The regime lane answers `regime`, or fails when it is None."""

    def __init__(self, calls: dict[str, Any], regime: str | None = "RANGING") -> None:
        self.calls = calls
        self.regime = regime
        self.read: list[str] = []

    def __enter__(self) -> "_Mcp":
        return self

    def __exit__(self, *_a: Any) -> None:
        return None

    def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if name == "get_market_regime":
            if self.regime is None:
                raise McpError("upstream 502")
            return {"regime": self.regime, "confidence": 70}
        self.read.append(arguments["coin"])
        by_tf = f"{arguments['coin']} {arguments['timeframe']}"
        outcome = self.calls[by_tf if by_tf in self.calls else arguments["coin"]]
        if isinstance(outcome, Exception):
            raise outcome
        call, confidence = outcome
        return {"call": call, "confidence": confidence, "price": 2.5}


class _Bot:
    """Records what reached Telegram. `accept` False is a send Telegram or the pause refused."""

    def __init__(self) -> None:
        self.captions: list[str] = []
        self.notices: list[str] = []
        self.accept = True

    async def push_photo(self, _bot: Any, _chat: int, _png: bytes, caption: str = "", **_k: Any) -> bool:
        if self.accept:
            self.captions.append(caption)
        return self.accept

    async def push(self, _bot: Any, _chat: int, text: str, *_a: Any, **_k: Any) -> bool:
        self.notices.append(text)
        return True


@pytest.fixture()
def bot(monkeypatch: pytest.MonkeyPatch) -> _Bot:
    b = _Bot()
    monkeypatch.setattr(alert_engine, "_push_photo", b.push_photo)
    monkeypatch.setattr(alert_engine, "_push", b.push)
    return b


@pytest.fixture()
def events(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    seen: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(alert_engine, "log_alert_event", lambda name, **f: seen.append((name, f)))
    return seen


@pytest.fixture()
def watch(tmp_db: Database, bot: _Bot, monkeypatch: pytest.MonkeyPatch) -> Any:
    """`await watch(("BUY", 57), …)` runs one candle per outcome for the XRP watch and returns, per
    candle, whether an alert reached the chat."""
    tmp_db.upsert_subscriber(CHAT, "u", "en")
    tmp_db.add_watch(CHAT, "XRP", "5m", "BINGX", "calls")

    async def _candles(*outcomes: Any, regime: str | None = "RANGING") -> list[bool]:
        sent = []
        for outcome in outcomes:
            before = len(bot.captions)
            await _candle(tmp_db, monkeypatch, _Mcp({"XRP": outcome}, regime))
            sent.append(len(bot.captions) > before)
        return sent

    return _candles


async def _candle(db: Database, monkeypatch: pytest.MonkeyPatch, mcp: _Mcp) -> dict[str, int]:
    with db._cursor() as cur:  # the next candle: every row is due again
        cur.execute("UPDATE watchlists SET last_fetched_at = NULL")
    monkeypatch.setattr(mcp_client, "McpClient", lambda _cfg: mcp)
    return await alert_engine.run_cycle("tok", db.path, "http://x/mcp", "key")


def _used(db: Database) -> tuple[int, int]:
    """(monthly meter, delivered-alert rows) — what a send costs and what it records."""
    with db._cursor() as cur:
        used = cur.execute(
            "SELECT alert_count FROM subscribers WHERE chat_id = ?", (CHAT,)
        ).fetchone()[0]
        rows = cur.execute(
            "SELECT COUNT(*) FROM alerts_fired WHERE chat_id = ?", (CHAT,)
        ).fetchone()[0]
    return int(used), int(rows)


def _wall(db: Database, used: int = FREE_TIER_MONTHLY_QUOTA) -> None:
    with db._cursor() as cur:
        cur.execute(
            "UPDATE subscribers SET alert_count = ?, alerts_window_start = ?, "
            "alerts_day_count = 0 WHERE chat_id = ?",
            (used, datetime.now(timezone.utc).isoformat(), CHAT),
        )


# ── the rule ───────────────────────────────────────────────────────────────


async def test_the_first_call_is_sent(watch: Any) -> None:
    assert await watch(("BUY", 57)) == [True]


@pytest.mark.parametrize("confidence", [57, 48, 66])
async def test_a_repeat_that_moved_under_ten_points_is_silent(watch: Any, confidence: int) -> None:
    assert await watch(("BUY", 57), ("BUY", confidence)) == [True, False]


@pytest.mark.parametrize("confidence", [47, 67, 30, 90])
async def test_a_repeat_that_moved_ten_points_either_way_is_sent(
    watch: Any, confidence: int
) -> None:
    assert await watch(("BUY", 57), ("BUY", confidence)) == [True, True]


async def test_the_move_is_measured_from_the_last_call_sent_not_the_last_seen(watch: Any) -> None:
    """57 → 62 → 66 → 67 climbs in steps under ten: only 67 is ten from the 57 the user holds.
    67 then becomes the reference, so 58 is silent and 57 is sent."""
    sent = await watch(("BUY", 57), ("BUY", 62), ("BUY", 66), ("BUY", 67), ("BUY", 58), ("BUY", 57))
    assert sent == [True, False, False, True, False, True]


async def test_a_flip_is_sent_at_the_same_confidence(watch: Any) -> None:
    assert await watch(("BUY", 57), ("SELL", 57), ("SELL", 57), ("BUY", 57)) == [
        True, True, False, True,
    ]


async def test_the_same_call_after_a_hold_is_sent(watch: Any) -> None:
    assert await watch(("BUY", 57), ("HOLD", 40), ("BUY", 57)) == [True, False, True]


async def test_each_watch_keeps_its_own_last_call(
    tmp_db: Database, bot: _Bot, monkeypatch: pytest.MonkeyPatch
) -> None:
    tmp_db.upsert_subscriber(CHAT, "u", "en")
    for coin, tf in (("XRP", "5m"), ("XRP", "15m"), ("SOL", "5m")):
        tmp_db.add_watch(CHAT, coin, tf, "BINGX", "calls")
    calls = {"XRP 5m": ("BUY", 57), "XRP 15m": ("SELL", 57), "SOL 5m": ("BUY", 80)}
    await _candle(tmp_db, monkeypatch, _Mcp(calls))
    assert len(bot.captions) == 3
    await _candle(tmp_db, monkeypatch, _Mcp(calls))
    assert len(bot.captions) == 3
    await _candle(tmp_db, monkeypatch, _Mcp({**calls, "SOL 5m": ("SELL", 80)}))
    assert len(bot.captions) == 4
    assert "SOL" in bot.captions[-1]


# ── what silence costs, and what it leaves behind ──────────────────────────


async def test_a_silent_repeat_uses_no_quota_and_records_no_delivery(
    watch: Any, tmp_db: Database
) -> None:
    await watch(("BUY", 57))
    assert _used(tmp_db) == (1, 1)
    await watch(("BUY", 60), ("BUY", 50))
    assert _used(tmp_db) == (1, 1)


async def test_a_silent_repeat_is_logged_with_both_confidences(
    watch: Any, events: list[tuple[str, dict[str, Any]]]
) -> None:
    await watch(("BUY", 57), ("BUY", 60))
    (fields,) = [f for name, f in events if name == "trade_call_repeat_silent"]
    assert (fields["call"], fields["primary_confidence"], fields["last_sent_confidence"]) == (
        "BUY", 60, 57,
    )


async def test_a_silent_repeat_still_services_the_candle(
    watch: Any, tmp_db: Database
) -> None:
    await watch(("BUY", 57), ("BUY", 60))
    with tmp_db._cursor() as cur:
        stamp = cur.execute("SELECT last_fetched_at FROM watchlists").fetchone()[0]
    assert stamp is not None


# ── the reference is what the chat RECEIVED ────────────────────────────────


async def test_a_call_that_did_not_reach_the_chat_is_tried_again(watch: Any, bot: _Bot) -> None:
    bot.accept = False
    assert await watch(("BUY", 57)) == [False]
    bot.accept = True
    assert await watch(("BUY", 57)) == [True]


async def test_an_undelivered_move_keeps_the_older_reference(watch: Any, bot: _Bot) -> None:
    await watch(("BUY", 57))
    bot.accept = False
    await watch(("BUY", 70))
    bot.accept = True
    assert await watch(("BUY", 61), ("BUY", 70)) == [False, True]


async def test_a_failed_read_keeps_the_reference(watch: Any) -> None:
    assert await watch(("BUY", 57), McpError("502"), ("BUY", 57)) == [True, False, False]


async def test_a_retry_forced_by_the_regime_lane_does_not_resend_the_call(
    watch: Any, tmp_db: Database
) -> None:
    """On a `both` watch a failed regime read holds the candle open for a retry, and the retry
    reads the trade call again. The call it already sent must not go out twice."""
    tmp_db.add_watch(CHAT, "XRP", "5m", "BINGX", "both")
    assert await watch(("BUY", 57), ("BUY", 57), regime=None) == [True, False]


# ── a call nobody was reading is not "the same call" ───────────────────────


async def test_a_call_refused_at_the_wall_is_sent_once_quota_returns(
    watch: Any, tmp_db: Database
) -> None:
    tmp_db.add_watch(CHAT, "XRP", "5m", "BINGX", "both")  # `both` rows are read while walled
    _wall(tmp_db)
    assert await watch(("BUY", 57)) == [False]
    _wall(tmp_db, used=0)
    assert await watch(("BUY", 57)) == [True]


async def test_a_watch_skipped_at_the_wall_forgets_its_last_call(
    watch: Any, tmp_db: Database, bot: _Bot, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A walled owner's `calls` watch is not read at all, for up to 30 days, so a HOLD in between
    goes unseen. Its next BUY is news even at the old confidence."""
    await watch(("BUY", 57))
    _wall(tmp_db)
    skipped = _Mcp({"XRP": ("BUY", 57)})
    await _candle(tmp_db, monkeypatch, skipped)
    assert skipped.read == [], "premise: the walled row is skipped, not read"
    _wall(tmp_db, used=0)
    assert await watch(("BUY", 57)) == [True]


async def test_a_watch_switched_to_regime_only_forgets_its_last_call(
    watch: Any, tmp_db: Database
) -> None:
    await watch(("BUY", 57))
    tmp_db.add_watch(CHAT, "XRP", "5m", "BINGX", "regime")
    await watch(("BUY", 57))
    tmp_db.add_watch(CHAT, "XRP", "5m", "BINGX", "calls")
    assert await watch(("BUY", 57)) == [True]


async def test_a_watch_removed_and_added_again_starts_fresh(watch: Any, tmp_db: Database) -> None:
    await watch(("BUY", 57))
    tmp_db.remove_watch(CHAT, "XRP", "5m", "BINGX")
    tmp_db.add_watch(CHAT, "XRP", "5m", "BINGX", "calls")
    assert await watch(("BUY", 57)) == [True]


# ── the cutover ────────────────────────────────────────────────────────────

_NEW_COLS = ("last_sent_call", "last_sent_confidence")


async def test_an_existing_database_gains_the_columns_and_keeps_its_watches(
    watch: Any, tmp_db: Database
) -> None:
    """A database as `origin/main` left it. Its watches survive, and each one's next BUY/SELL is
    sent, because nothing is known about what it last received."""
    with sqlite3.connect(tmp_db.path) as conn:
        for col in _NEW_COLS:
            conn.execute(f"ALTER TABLE watchlists DROP COLUMN {col}")
    Database(tmp_db.path)
    Database(tmp_db.path)  # and again: the service and the cron both open it at boot
    with sqlite3.connect(tmp_db.path) as conn:
        got = conn.execute(
            "SELECT coin, last_sent_call, last_sent_confidence FROM watchlists"
        ).fetchall()
    assert got == [("XRP", None, None)]
    assert await watch(("BUY", 57), ("BUY", 57)) == [True, False]
