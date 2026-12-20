"""TG-BLOCK-MOMENTS-W1 CH1 — the moment Telegram reports a block or an unblock, with its context.

`subscribers.bot_blocked_at` is stamped when a LATER send raises `Forbidden`, and every later
`Forbidden` stamps it again — so it can never say what came before the block. Telegram itself
reports the moment: in a private chat the bot receives `my_chat_member` only when the user blocks
(`member` → `kicked`) or unblocks (`kicked` → `member`) it. These tests pin the record of that
moment: one row per reported event, every context field derived from rows at or before the
event, nothing for a group or an unrelated transition, one row per `update_id`, a handler that
never raises into polling, and a `subscribers` row left byte-for-byte as it was.

The updates are real Bot API JSON parsed by `Update.de_json`, not hand-built objects.
Fixture ids are under 8 digits; epochs are digit-grouped (`check-chat-id-literals.py`).
"""
from __future__ import annotations

import asyncio
import logging
import sqlite3
from typing import Any

import pytest
from telegram import Update, User
from telegram.ext import ApplicationBuilder, ChatMemberHandler

from algovault_bot import chat_member
from algovault_bot.db import Database
from algovault_bot.handlers import register_handlers

CHAT = 4242
OTHER = 5151
BOT_USER = {"id": 7, "is_bot": True, "first_name": "bot", "username": "algovaultofficialbot"}
EVENT_EPOCH = 1_797_300_000  # 2026-12-15 02:00:00 UTC
EVENT_AT = "2026-12-15 02:00:00"


def _payload(
    update_id: int,
    old: str,
    new: str,
    *,
    chat_id: int = CHAT,
    chat_type: str = "private",
    date: int = EVENT_EPOCH,
) -> dict[str, Any]:
    chat: dict[str, Any] = {"id": chat_id, "type": chat_type}
    if chat_type == "private":
        chat["first_name"] = "A"
    else:
        chat["title"] = "G"
    new_member: dict[str, Any] = {"user": BOT_USER, "status": new}
    if new == "kicked":
        new_member["until_date"] = 0
    old_member: dict[str, Any] = {"user": BOT_USER, "status": old}
    if old == "kicked":
        old_member["until_date"] = 0
    return {
        "update_id": update_id,
        "my_chat_member": {
            "chat": chat,
            "from": {"id": chat_id if chat_type == "private" else 9, "is_bot": False, "first_name": "A"},
            "date": date,
            "old_chat_member": old_member,
            "new_chat_member": new_member,
        },
    }


def _update(update_id: int, old: str, new: str, **kw: Any) -> Update:
    return Update.de_json(_payload(update_id, old, new, **kw), None)


def _record(db: Database, update: Update) -> bool:
    return asyncio.run(chat_member.record_update(db, update))


def _rows(db: Database) -> list[dict[str, Any]]:
    with db._cursor() as cur:
        cur.execute("SELECT * FROM chat_member_events ORDER BY id")
        return [dict(r) for r in cur.fetchall()]


def _subscriber(db: Database, chat_id: int, created_at: str) -> None:
    db.upsert_subscriber(chat_id, "u", "en")
    with db._cursor() as cur:
        cur.execute("UPDATE subscribers SET created_at = ? WHERE chat_id = ?", (created_at, chat_id))


def _alert(db: Database, chat_id: int, kind: str, source: str, fired_at: str) -> None:
    with db._cursor() as cur:
        cur.execute(
            "INSERT INTO alerts_fired(chat_id, kind, source, fired_at) VALUES (?, ?, ?, ?)",
            (chat_id, kind, source, fired_at),
        )


def _quota_notice(db: Database, chat_id: int, limit_kind: str | None, fired_at: str) -> None:
    with db._cursor() as cur:
        cur.execute(
            "INSERT INTO quota_notices_fired(chat_id, limit_kind, fired_at) VALUES (?, ?, ?)",
            (chat_id, limit_kind, fired_at),
        )


def _subscriber_row(db: Database, chat_id: int) -> tuple[Any, ...] | None:
    with db._cursor() as cur:
        cur.execute("SELECT * FROM subscribers WHERE chat_id = ?", (chat_id,))
        row = cur.fetchone()
        return tuple(row) if row is not None else None


# ── the record, every field ──────────────────────────────────────────────────────────────────


def test_a_block_is_one_row_with_every_field_per_rule(tmp_db: Database) -> None:
    _subscriber(tmp_db, CHAT, "2026-12-14 02:00:00")
    # deliveries before the moment, in all three per-chat delivery ledgers and both stamp forms
    _alert(tmp_db, CHAT, "call", "scanwatch", "2026-12-14 10:00:00")
    _alert(tmp_db, CHAT, "regime", "watch", "2026-12-15 01:00:00")
    _quota_notice(tmp_db, CHAT, "monthly", "2026-12-14 12:00:00")
    tmp_db.record_notice(
        CHAT, "wall_followup_3d", "k", "sent", "quota_followup_3d", "2026-12-15T01:30:00+00:00"
    )
    # and one after it, which must not count anywhere
    _alert(tmp_db, CHAT, "call", "watch", "2026-12-15 02:00:01")

    assert _record(tmp_db, _update(1001, "member", "kicked")) is True

    rows = _rows(tmp_db)
    assert len(rows) == 1
    r = rows[0]
    assert r["update_id"] == 1001
    assert r["chat_id"] == CHAT
    assert r["event"] == "blocked"
    assert (r["old_status"], r["new_status"]) == ("member", "kicked")
    assert r["event_at"] == EVENT_AT
    assert r["recorded_at"]
    assert r["last_delivery_kind"] == "notice:wall_followup_3d"
    assert r["last_delivery_at"] == "2026-12-15 01:30:00"
    assert r["hours_since_start"] == pytest.approx(24.0)
    assert r["ever_configured"] == 1  # the watch-source alerts; the watch row itself is gone
    assert r["ever_walled"] == 1  # the wall-kind ledger row
    assert r["lifetime_delivered"] == 2


def test_an_unblock_is_one_row_and_a_never_started_chat_reads_as_never(tmp_db: Database) -> None:
    assert _record(tmp_db, _update(1002, "kicked", "member", chat_id=OTHER)) is True

    rows = _rows(tmp_db)
    assert len(rows) == 1
    r = rows[0]
    assert (r["event"], r["old_status"], r["new_status"]) == ("unblocked", "kicked", "member")
    assert r["chat_id"] == OTHER
    assert r["event_at"] == EVENT_AT
    assert r["last_delivery_kind"] is None and r["last_delivery_at"] is None
    assert r["hours_since_start"] is None
    assert (r["ever_configured"], r["ever_walled"], r["lifetime_delivered"]) == (0, 0, 0)
    # recording a moment never creates a subscriber
    assert _subscriber_row(tmp_db, OTHER) is None


# ── which updates are recorded ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "chat_type,old,new",
    [
        ("group", "member", "kicked"),
        ("supergroup", "kicked", "member"),
        ("private", "member", "member"),
        ("private", "left", "member"),
        ("private", "member", "left"),
    ],
    ids=["group-block", "supergroup-unblock", "private-member-member", "private-left-member",
         "private-member-left"],
)
def test_groups_and_other_transitions_record_nothing(
    tmp_db: Database, chat_type: str, old: str, new: str
) -> None:
    assert _record(tmp_db, _update(1003, old, new, chat_type=chat_type)) is False
    assert _rows(tmp_db) == []


def test_classification_is_the_rule() -> None:
    assert chat_member.classify("member", "kicked") == "blocked"
    assert chat_member.classify("kicked", "member") == "unblocked"
    assert chat_member.classify("member", "member") is None
    assert chat_member.classify("left", "member") is None
    assert chat_member.classify("kicked", "left") is None


def test_a_redelivered_update_id_inserts_nothing(tmp_db: Database) -> None:
    u = _update(1004, "member", "kicked")
    assert _record(tmp_db, u) is True
    assert _record(tmp_db, u) is False
    # even if Telegram's second copy differed, the update_id is the identity
    assert _record(tmp_db, _update(1004, "kicked", "member")) is False
    assert len(_rows(tmp_db)) == 1


# ── context is read at or before the moment ──────────────────────────────────────────────────


@pytest.mark.parametrize("ledger", ["alerts_fired", "notice_ledger", "quota_notices_fired"])
@pytest.mark.parametrize(
    "offset,counted", [(-1, True), (0, True), (1, False)], ids=["1s-before", "at", "1s-after"]
)
def test_a_delivery_after_the_moment_is_excluded(
    tmp_db: Database, ledger: str, offset: int, counted: bool
) -> None:
    second = 0 + offset
    if second < 0:
        bot_form, iso_form = "2026-12-15 01:59:59", "2026-12-15T01:59:59+00:00"
    else:
        bot_form = f"2026-12-15 02:00:{second:02d}"
        iso_form = f"2026-12-15T02:00:{second:02d}+00:00"
    if ledger == "alerts_fired":
        _alert(tmp_db, CHAT, "call", "scan", bot_form)
        kind = "alert:call:scan"
    elif ledger == "notice_ledger":
        tmp_db.record_notice(CHAT, "wall_followup_7d", "k", "sent", "c", iso_form)
        kind = "notice:wall_followup_7d"
    else:
        _quota_notice(tmp_db, CHAT, "daily", bot_form)
        kind = "quota_notice:daily"

    assert _record(tmp_db, _update(1005, "member", "kicked")) is True
    r = _rows(tmp_db)[0]
    if counted:
        assert (r["last_delivery_kind"], r["last_delivery_at"]) == (kind, bot_form)
    else:
        assert (r["last_delivery_kind"], r["last_delivery_at"]) == (None, None)
    assert r["lifetime_delivered"] == (1 if counted and ledger == "alerts_fired" else 0)


def test_a_superseded_notice_is_not_a_delivery(tmp_db: Database) -> None:
    tmp_db.record_notice(CHAT, "wall_followup_3d", "k", "superseded", "c", "2026-12-15T01:00:00+00:00")
    assert _record(tmp_db, _update(1006, "member", "kicked")) is True
    r = _rows(tmp_db)[0]
    assert r["last_delivery_kind"] is None
    assert r["ever_walled"] == 1  # a ledger row exists only for a walled chat, either status


def test_an_unrecorded_wall_kind_is_labelled_unrecorded(tmp_db: Database) -> None:
    _quota_notice(tmp_db, CHAT, None, "2026-12-15 01:00:00")
    assert _record(tmp_db, _update(1007, "member", "kicked")) is True
    assert _rows(tmp_db)[0]["last_delivery_kind"] == "quota_notice:unrecorded"


@pytest.mark.parametrize(
    "setup,expected",
    [
        ("watch_row", 1),
        ("watch_row_after", 0),
        ("scan_row", 1),
        ("alert_watch", 1),
        ("alert_scanwatch", 1),
        ("alert_scan_only", 0),
        ("nothing", 0),
    ],
)
def test_ever_configured_reads_rows_and_the_watch_sources(
    tmp_db: Database, setup: str, expected: int
) -> None:
    _subscriber(tmp_db, CHAT, "2026-12-01 00:00:00")
    with tmp_db._cursor() as cur:
        if setup in ("watch_row", "watch_row_after"):
            added = "2026-12-10 00:00:00" if setup == "watch_row" else "2026-12-15 02:00:01"
            cur.execute(
                "INSERT INTO watchlists(chat_id, coin, timeframe, exchange, added_at) "
                "VALUES (?, 'BTC', '1h', 'BINANCE', ?)",
                (CHAT, added),
            )
        elif setup == "scan_row":
            cur.execute(
                "INSERT INTO scan_watches(chat_id, added_at) VALUES (?, '2026-12-10 00:00:00')",
                (CHAT,),
            )
    if setup == "alert_watch":
        _alert(tmp_db, CHAT, "regime", "watch", "2026-12-10 00:00:00")
    elif setup == "alert_scanwatch":
        _alert(tmp_db, CHAT, "call", "scanwatch", "2026-12-10 00:00:00")
    elif setup == "alert_scan_only":
        _alert(tmp_db, CHAT, "call", "scan", "2026-12-10 00:00:00")

    assert _record(tmp_db, _update(1008, "member", "kicked")) is True
    assert _rows(tmp_db)[0]["ever_configured"] == expected


@pytest.mark.parametrize(
    "column,value,expected",
    [
        ("quota_100_last_fired_at", "2026-12-15T01:59:59.000001+00:00", 1),
        ("quota_100_last_fired_at", "2026-12-15T02:00:01+00:00", 0),
        ("quota_day_notice_day", "2026-12-15", 1),
        ("quota_day_notice_day", "2026-12-16", 0),
        (None, None, 0),
    ],
    ids=["monthly-before", "monthly-after", "daily-same-day", "daily-next-day", "never"],
)
def test_ever_walled_is_the_baseline_rule_at_the_moment(
    tmp_db: Database, column: str | None, value: str | None, expected: int
) -> None:
    _subscriber(tmp_db, CHAT, "2026-12-01 00:00:00")
    if column is not None:
        with tmp_db._cursor() as cur:
            cur.execute(f"UPDATE subscribers SET {column} = ? WHERE chat_id = ?", (value, CHAT))
    assert _record(tmp_db, _update(1009, "member", "kicked")) is True
    assert _rows(tmp_db)[0]["ever_walled"] == expected


def test_the_wall_kinds_are_the_cadence_kinds() -> None:
    from algovault_bot.entitlement_drain import WALL_FOLLOWUPS

    assert set(chat_member.WALL_KINDS) == {kind for _, kind, _ in WALL_FOLLOWUPS}


# ── it never hurts the bot ───────────────────────────────────────────────────────────────────


def test_a_db_error_never_raises_and_drops_the_update(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def broken_cursor() -> Any:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(tmp_db, "_cursor", broken_cursor)
    with caplog.at_level(logging.ERROR, logger="algovault_bot.chat_member"):
        assert _record(tmp_db, _update(1010, "member", "kicked")) is False
    assert any("chat_member_event_failed" in r.getMessage() for r in caplog.records)


def test_a_malformed_update_never_raises(tmp_db: Database) -> None:
    assert _record(tmp_db, Update(update_id=1011)) is False
    assert _rows(tmp_db) == []


def test_the_subscribers_row_is_byte_equal(tmp_db: Database) -> None:
    _subscriber(tmp_db, CHAT, "2026-12-14 02:00:00")
    _alert(tmp_db, CHAT, "call", "watch", "2026-12-14 10:00:00")
    before = _subscriber_row(tmp_db, CHAT)
    assert _record(tmp_db, _update(1012, "member", "kicked")) is True
    assert _record(tmp_db, _update(1013, "kicked", "member", date=EVENT_EPOCH + 60)) is True
    assert _subscriber_row(tmp_db, CHAT) == before


# ── it is wired: the real registration, a real dispatch ──────────────────────────────────────


def _offline_app() -> Any:
    """A real Application that never talks to Telegram (`get_me` filled by hand)."""
    app = ApplicationBuilder().token("123456:TESTTOKEN").build()
    app._initialized = True
    app.bot._bot_user = User(id=7, first_name="bot", is_bot=True, username="algovaultofficialbot")
    return app


def test_register_handlers_adds_exactly_one_my_chat_member_handler(tmp_db: Database) -> None:
    app = _offline_app()
    register_handlers(app, tmp_db)
    found = [
        h for grp in app.handlers.values() for h in grp if isinstance(h, ChatMemberHandler)
    ]
    assert len(found) == 1
    assert found[0].chat_member_types == ChatMemberHandler.MY_CHAT_MEMBER


def test_a_dispatched_update_reaches_the_record(tmp_db: Database) -> None:
    app = _offline_app()
    register_handlers(app, tmp_db)
    update = Update.de_json(_payload(1014, "member", "kicked"), app.bot)
    asyncio.run(app.process_update(update))
    rows = _rows(tmp_db)
    assert [(r["update_id"], r["event"]) for r in rows] == [(1014, "blocked")]


def test_the_migration_is_idempotent_and_keys_on_update_id(tmp_db: Database) -> None:
    Database(tmp_db.path)  # a second init on the same file is a no-op
    with tmp_db._cursor() as cur:
        cur.execute("SELECT sql FROM sqlite_master WHERE name = 'chat_member_events'")
        ddl = cur.fetchone()[0]
        cur.execute("PRAGMA index_list(chat_member_events)")
        indexes = {r["name"]: r["unique"] for r in cur.fetchall()}
    assert "UNIQUE" in ddl.upper()
    assert any(unique for unique in indexes.values())
    assert "idx_chat_member_events_event_at" in indexes
