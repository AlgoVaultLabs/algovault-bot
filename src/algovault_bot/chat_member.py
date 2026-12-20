"""The moment Telegram reports that a private chat blocked or unblocked the bot — TG-BLOCK-MOMENTS-W1.

WHY THIS EXISTS. The block stamp on `subscribers` is written when a LATER send raises `Forbidden`,
and every later `Forbidden` writes it again (measured 2026-12-20: 73 of 104 blocked chats stamped
in the previous 7 days). It is detection time, so no read could ever say what preceded a block.
Telegram reports the moment itself: in a private chat the bot receives `my_chat_member` only when
the user blocks (`new_status` `kicked`) or unblocks (`kicked` → `member`) it, and `bot.py` polls
with `allowed_updates=Update.ALL_TYPES`, which carries it. This module records that moment in
`chat_member_events`, with what came before it, and does nothing else.

THE CONTRACT
  * Private chats only. `classify` is the rule; every other transition and every group is ignored.
  * `block_context` is the ONE derivation of every context column, read from rows at or before
    the moment, in one read snapshot. The ledgers hold two stamp forms (`YYYY-MM-DD HH:MM:SS` and
    ISO with `T` and an offset) and string order breaks across them (`'T'` > `' '`), so every
    comparison is through `julianday()`.
  * It NEVER sends a message, never creates or touches a `subscribers` row, and never writes the
    detection stamp. The two series are never summed or compared in one figure.
  * It NEVER raises into polling: a DB error or a malformed update is logged and the update is
    dropped. A redelivered `update_id` inserts nothing (`db.record_chat_member_event`).
"""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Coroutine, Final, Literal, get_args

from telegram import Chat, ChatMember, Update
from telegram.ext import ContextTypes

from .db import Database
from .notices import WallFollowupKind

log = logging.getLogger(__name__)

Event = Literal["blocked", "unblocked"]
BLOCKED: Final[Event] = "blocked"
UNBLOCKED: Final[Event] = "unblocked"

#: The wall follow-up kinds a `notice_ledger` row can carry — read from the cadence's own type,
#: never re-typed here, so a third touch added to `WALL_FOLLOWUPS` is a wall kind here too.
WALL_KINDS: Final[tuple[str, ...]] = get_args(WallFollowupKind)
#: `alerts_fired.source` values that only a STANDING configuration produces. `/unwatch` and
#: `/unscanwatch` DELETE their rows, so a chat that set an alert and removed it is found here.
#: `scan` is a one-shot pull and configures nothing.
CONFIGURED_SOURCES: Final[tuple[str, ...]] = ("watch", "scanwatch")

#: This bot's stamp form (`datetime('now')`), so `event_at` orders with `alerts_fired.fired_at`.
BOT_TIME_FORMAT: Final = "%Y-%m-%d %H:%M:%S"

#: Its own handler group, so no handler registered in group 0 can ever shadow it — the property
#: does not rest on registration order.
HANDLER_GROUP: Final = -2


def _sql_list(values: tuple[str, ...]) -> str:
    """A literal IN-list from this module's own constants (never from input)."""
    return ", ".join("'" + v.replace("'", "''") + "'" for v in values)


def classify(old_status: str, new_status: str) -> Event | None:
    """The rule: `new_status` `kicked` → blocked; `kicked` → `member` → unblocked; else None."""
    if new_status == ChatMember.BANNED:
        return BLOCKED
    if old_status == ChatMember.BANNED and new_status == ChatMember.MEMBER:
        return UNBLOCKED
    return None


def bot_form(moment: datetime) -> str:
    """A Telegram `date` (UTC) in this bot's stamp form."""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).strftime(BOT_TIME_FORMAT)


@dataclass(frozen=True)
class BlockContext:
    """What came before the moment. Every field is read from rows at or before `event_at`."""

    last_delivery_kind: str | None
    last_delivery_at: str | None
    hours_since_start: float | None
    ever_configured: int
    ever_walled: int
    lifetime_delivered: int


_LAST_DELIVERY_SQL: Final = (
    "SELECT kind, datetime(at) AS at FROM ("
    "  SELECT 'alert:' || kind || ':' || source AS kind, fired_at AS at FROM alerts_fired"
    "   WHERE chat_id = :chat AND julianday(fired_at) <= julianday(:at)"
    "  UNION ALL"
    "  SELECT 'notice:' || kind, sent_at FROM notice_ledger"
    "   WHERE chat_id = :chat AND status = 'sent' AND julianday(sent_at) <= julianday(:at)"
    "  UNION ALL"
    "  SELECT 'quota_notice:' || COALESCE(limit_kind, 'unrecorded'), fired_at"
    "   FROM quota_notices_fired"
    "   WHERE chat_id = :chat AND julianday(fired_at) <= julianday(:at)"
    ") ORDER BY julianday(at) DESC, kind LIMIT 1"
)

_HOURS_SINCE_START_SQL: Final = (
    "SELECT (julianday(:at) - julianday(created_at)) * 24.0 FROM subscribers WHERE chat_id = :chat"
)

_EVER_CONFIGURED_SQL: Final = (
    "SELECT EXISTS (SELECT 1 FROM watchlists"
    "   WHERE chat_id = :chat AND julianday(added_at) <= julianday(:at))"
    " OR EXISTS (SELECT 1 FROM scan_watches"
    "   WHERE chat_id = :chat AND julianday(added_at) <= julianday(:at))"
    " OR EXISTS (SELECT 1 FROM alerts_fired"
    f"   WHERE chat_id = :chat AND source IN ({_sql_list(CONFIGURED_SOURCES)})"
    "   AND julianday(fired_at) <= julianday(:at))"
)

# `tg-conversion-baseline.sh`'s walled rule (either wall stamp set), bounded at the moment the same
# way that script compares them — the monthly stamp is an instant, the daily one a UTC day key —
# united with a wall follow-up ledger row of either status (a row exists only for a walled chat).
_EVER_WALLED_SQL: Final = (
    "SELECT EXISTS (SELECT 1 FROM subscribers WHERE chat_id = :chat AND ("
    "   (quota_100_last_fired_at IS NOT NULL"
    "    AND julianday(quota_100_last_fired_at) <= julianday(:at))"
    "   OR (quota_day_notice_day IS NOT NULL AND quota_day_notice_day <= date(:at))))"
    " OR EXISTS (SELECT 1 FROM notice_ledger"
    f"   WHERE chat_id = :chat AND kind IN ({_sql_list(WALL_KINDS)})"
    "   AND julianday(sent_at) <= julianday(:at))"
)

_LIFETIME_DELIVERED_SQL: Final = (
    "SELECT COUNT(*) FROM alerts_fired WHERE chat_id = :chat AND julianday(fired_at) <= julianday(:at)"
)


def block_context(db: Database, chat_id: int, event_at: str) -> BlockContext:
    """THE one derivation of every context column, in one read snapshot."""
    params = {"chat": chat_id, "at": event_at}
    with db._cursor() as cur:
        cur.execute("BEGIN")
        try:
            last = cur.execute(_LAST_DELIVERY_SQL, params).fetchone()
            started = cur.execute(_HOURS_SINCE_START_SQL, params).fetchone()
            configured = cur.execute(_EVER_CONFIGURED_SQL, params).fetchone()[0]
            walled = cur.execute(_EVER_WALLED_SQL, params).fetchone()[0]
            delivered = cur.execute(_LIFETIME_DELIVERED_SQL, params).fetchone()[0]
        finally:
            cur.execute("COMMIT")
    hours = None if started is None or started[0] is None else round(float(started[0]), 3)
    return BlockContext(
        last_delivery_kind=None if last is None else str(last["kind"]),
        last_delivery_at=None if last is None else str(last["at"]),
        hours_since_start=hours,
        ever_configured=1 if configured else 0,
        ever_walled=1 if walled else 0,
        lifetime_delivered=int(delivered),
    )


async def record_update(db: Database, update: Update) -> bool:
    """Record one reported moment. Returns whether a row landed. NEVER raises."""
    try:
        moment = update.my_chat_member
        if moment is None or moment.chat.type != Chat.PRIVATE:
            return False
        old_status = str(moment.old_chat_member.status)
        new_status = str(moment.new_chat_member.status)
        event = classify(old_status, new_status)
        if event is None:
            return False
        chat_id = int(moment.chat.id)
        event_at = bot_form(moment.date)
        context = block_context(db, chat_id, event_at)
        landed = db.record_chat_member_event(
            update_id=int(update.update_id),
            chat_id=chat_id,
            event=event,
            old_status=old_status,
            new_status=new_status,
            event_at=event_at,
            **asdict(context),
        )
        log.info(json.dumps({
            "event": "chat_member_event_recorded" if landed else "chat_member_event_duplicate",
            "update_id": int(update.update_id),
            "chat_id": chat_id,
            "moment": event,
            "event_at": event_at,
        }))
        return landed
    except Exception:  # noqa: BLE001 — a record of the moment may never take polling down
        log.exception(
            '{"event": "chat_member_event_failed", "update_id": %s}',
            json.dumps(getattr(update, "update_id", None)),
        )
        return False


def make_callback(
    db: Database,
) -> Callable[[Update, ContextTypes.DEFAULT_TYPE], Coroutine[Any, Any, None]]:
    """The `ChatMemberHandler` callback, bound to the bot's `Database`."""

    async def _on_my_chat_member(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await record_update(db, update)

    return _on_my_chat_member
