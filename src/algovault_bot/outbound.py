"""TG-STOP-PAUSE-W1 — THE ONE SEAM EVERY PUSH LEAVES THROUGH.

A PUSH is a message the bot sends on its own: a watch alert, a regime shift, a scan digest, a wall
or downgrade notice, a referral notification, a nudge, a broadcast. A REPLY answers the chat's own
command or tap (`message.reply_text`, `query.edit_message_text`) and never comes here.

Every push calls `push_message` or `push_photo` below, and nothing else in `src/` or `scripts/` may
call a Telegram send, copy or forward method — `scripts/check-push-seam.py` fails CI and
`hooks/pre-push` on one that does. So a rule about whether a push may leave is written ONCE, here,
and every lane inherits it, including lanes that do not exist yet.

The rule today: a chat that sent `/stop` (`subscribers.paused_at`) gets nothing until `/start` or
Resume. A refused push:
  * returns False and logs one `push_refused` line — it never raises into a dispatch loop;
  * makes no Telegram call, so no `Forbidden` and no `bot_blocked_at` stamp can follow;
  * is not queued. Every caller already records a delivery only on True, so nothing is metered,
    ledgered or announced, and nothing skipped while paused is sent later by this module.

Fail-closed on doubt: with no pause reader (`db is None`) or an unreadable one the push is refused
too. The user asked not to be messaged; a push we cannot clear is a push we do not send.

Telegram errors are NOT handled here. They propagate unchanged to the caller, whose existing
`Forbidden` / `TelegramError` handling stays exactly as it was.
"""
from __future__ import annotations

import json
import logging
from typing import Any, Final

from telegram import Bot

from .db import Database

log = logging.getLogger(__name__)

REFUSED_EVENT: Final = "push_refused"
#: Why a push was refused. `paused` is the designed case; the other two are anomalies.
REASON_PAUSED: Final = "paused"
REASON_NO_READER: Final = "no_pause_reader"
REASON_UNREADABLE: Final = "pause_unreadable"


def _refused(chat_id: int, method: str, reason: str, err: str | None = None) -> None:
    fields: dict[str, Any] = {
        "event": REFUSED_EVENT, "reason": reason, "chat_id": chat_id, "method": method,
    }
    if err is not None:
        fields["err"] = err
    if reason == REASON_PAUSED:
        log.info(json.dumps(fields))
    else:
        log.warning(json.dumps(fields))


def may_push(db: Database | None, chat_id: int, method: str) -> bool:
    """THE decision: may a push to `chat_id` leave now? Refuses (False, one log line), never
    raises."""
    if db is None:
        _refused(chat_id, method, REASON_NO_READER)
        return False
    try:
        paused = db.is_paused(chat_id)
    except Exception as e:  # noqa: BLE001 — a guard on a live path refuses, it does not throw
        _refused(chat_id, method, REASON_UNREADABLE, err=str(e)[:200])
        return False
    if paused:
        _refused(chat_id, method, REASON_PAUSED)
        return False
    return True


def is_paused(db: Database, chat_id: int) -> bool:
    """For a lane that would otherwise retry a refused push every tick: skip a chat that is
    READABLY paused. An unreadable pause reads False here — the lane then runs and the seam
    refuses — so this can only ever save work, never let a push through."""
    try:
        return db.is_paused(chat_id)
    except Exception:  # noqa: BLE001
        return False


async def push_message(bot: Bot, db: Database | None, chat_id: int, **kwargs: Any) -> bool:
    """`bot.send_message(chat_id=chat_id, **kwargs)` if the chat may be pushed to. True = handed
    to Telegram; False = refused here. The keyword arguments pass through untouched."""
    if not may_push(db, chat_id, "send_message"):
        return False
    await bot.send_message(chat_id=chat_id, **kwargs)
    return True


async def push_photo(bot: Bot, db: Database | None, chat_id: int, **kwargs: Any) -> bool:
    """`bot.send_photo(chat_id=chat_id, **kwargs)` under the same rule as `push_message`."""
    if not may_push(db, chat_id, "send_photo"):
        return False
    await bot.send_photo(chat_id=chat_id, **kwargs)
    return True
