"""TG-SIGNIN-W1 CH1 — 🔑 Sign In: a paid subscriber signs this chat in by pasting an API key.

Before this module a chat could be linked ONLY through the `/start auth_<key>` deep link on the
one-time `/welcome` page, so a website subscriber who closed that page had no way in. Now:

    /signin · the 🔑 Sign In button · /start signin  -> B2, with a ForceReply (`send_prompt`)
    /signin <key> · a reply to B2 · a bare key        -> `build_handlers` -> `submit_key`

`submit_key` runs the checks IN THIS ORDER, and the order is the contract:

    (a) a group or supergroup: delete the message if we can, answer B8, link NOTHING. A key typed
        where other people read it is a leaked key; signing the group in would also hand every
        member the subscriber's plan.
    (b) delete the key message — never blocking: a failed delete is logged and the flow goes on.
    (c) a free key (`av_free_`): B7. The chat already has the free allowance.
    (d) MAX_FAILURES determined failures for this chat in the rolling hour: B9.
    (e) the ONE linker, exactly as the deep link uses it (`handlers.link_with_key`): a determined
        INVALID answers B6 and counts toward (d); INDETERMINATE answers the existing retry text.

`/start auth_<key>` runs (a) and (b) here, then its existing path in `handlers._start`.

Dependency-injected, never importing `handlers` — the same one-way edge `wizard.py` keeps:
`handlers` imports this module and passes its linker in through `build_handlers(link=...)`.

🛑 NEVER LOG A KEY. Events carry the chat id and a key KIND (`live` / `free` / `other`) only.
"""
from __future__ import annotations

import logging
import re
import time
from collections import deque
from typing import Any, Callable, Final, NamedTuple

from telegram import ForceReply, Message, Update
from telegram.ext import (
    ApplicationHandlerStop,
    BaseHandler,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from . import keyboards, messages
from .db import Database
from .entitlement_client import read_state
from .quota import _parse_ts, get_quota_state, reset_horizon, reset_sentence, resolve_ladder

log = logging.getLogger(__name__)

#: A bare private-chat message is a key only if it is EXACTLY one of ours.
KEY_RE: Final = re.compile(r"^av_(live|free)_[0-9a-f]{24}$")
FREE_KEY_PREFIX: Final = "av_free_"
#: `/start signin` — what B8's "Open private chat" button opens.
START_PAYLOAD: Final = "signin"
CALLBACK_PATTERN: Final = rf"^{keyboards.SIGNIN_CALLBACK}$"
PROMPT_PLACEHOLDER: Final = "av_live_…"
#: (d): at most this many DETERMINED failures per chat in the rolling window, then B9.
MAX_FAILURES: Final = 5
FAILURE_WINDOW_S: Final = 3600.0
GROUP_CHAT_TYPES: Final = frozenset({"group", "supergroup"})


class LinkOutcome(NamedTuple):
    """What the linker answered: the reply to send and the key check's status."""

    reply: str
    status: str


#: `handlers.link_with_key` — injected, so this module never imports `handlers`.
LinkFn = Callable[[Database, int, str | None, str | None, str], LinkOutcome]


class FailureLimiter:
    """(d) — determined failures per chat in a rolling window. In-process by design.

    The bot is ONE long-polling process; a restart forgetting a few failure stamps costs nothing
    an attacker can use (they cannot restart the bot). Only a DETERMINED failure is recorded —
    an INDETERMINATE is our fault, never the user's attempt.
    """

    def __init__(
        self,
        max_failures: int = MAX_FAILURES,
        window_s: float = FAILURE_WINDOW_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._max = max_failures
        self._window = window_s
        self._clock = clock
        self._hits: dict[int, deque[float]] = {}

    def _live(self, chat_id: int) -> deque[float]:
        hits = self._hits.get(chat_id)
        if hits is None:
            return deque()
        cutoff = self._clock() - self._window
        while hits and hits[0] <= cutoff:
            hits.popleft()
        if not hits:
            del self._hits[chat_id]
        return hits

    def blocked(self, chat_id: int) -> bool:
        return len(self._live(chat_id)) >= self._max

    def record_failure(self, chat_id: int) -> None:
        self._live(chat_id)
        self._hits.setdefault(chat_id, deque()).append(self._clock())

    def reset(self) -> None:
        self._hits.clear()


#: The process's limiter. Tests call `.reset()`.
LIMITER = FailureLimiter()


def is_group(chat: Any) -> bool:
    """A group or supergroup — where a pasted key is readable by everyone in it."""
    return getattr(chat, "type", None) in GROUP_CHAT_TYPES


def key_kind(key: str) -> str:
    """The loggable KIND of a key — never the key."""
    if key.startswith("av_live_"):
        return "live"
    if key.startswith(FREE_KEY_PREFIX):
        return "free"
    return "other"


async def try_delete(message: Any) -> bool:
    """(b) — delete the message carrying a key. NEVER blocking: a delete can fail (no rights in
    a group, a message older than 48 h, a double that cannot delete) and the flow carries on."""
    try:
        await message.delete()
        return True
    except Exception as err:  # noqa: BLE001 — a failed delete must never stop a sign-in
        log.info('{"event": "signin_delete_failed", "err": "%s"}', type(err).__name__)
        return False


async def refuse_in_group(message: Any) -> None:
    """(a) — delete if able, answer B8, link nothing.

    `do_quote=False`: in a group a reply quotes by default, and quoting the message just deleted
    would fail the send."""
    await try_delete(message)
    await message.reply_text(
        messages.SIGNIN_PRIVATE_ONLY,
        reply_markup=keyboards.open_private_chat_kb(),
        disable_web_page_preview=True,
        do_quote=False,
    )


async def send_prompt(message: Any, chat: Any) -> None:
    """B2 with a ForceReply — or B8 in a group, where a key must never be pasted."""
    chat_id = getattr(chat, "id", 0)
    if is_group(chat):
        log.info('{"event": "signin_prompt_refused_group", "chat_id": %d}', chat_id)
        await message.reply_text(
            messages.SIGNIN_PRIVATE_ONLY,
            reply_markup=keyboards.open_private_chat_kb(),
            disable_web_page_preview=True,
        )
        return
    log.info('{"event": "signin_prompt_sent", "chat_id": %d}', chat_id)
    await message.reply_text(
        messages.SIGNIN_PROMPT,
        reply_markup=ForceReply(input_field_placeholder=PROMPT_PLACEHOLDER),
        disable_web_page_preview=True,
    )


def prompt_reply_key(message: Any) -> str | None:
    """The text of a message that REPLIES to B2, or None when it does not."""
    target = getattr(message, "reply_to_message", None)
    if target is None:
        return None
    author = getattr(target, "from_user", None)
    if author is None or not getattr(author, "is_bot", False):
        return None
    if not (getattr(target, "text", None) or "").startswith(messages.SIGNIN_PROMPT_FIRST_LINE):
        return None
    return (getattr(message, "text", None) or "").strip()


def _ladder_calls(db: Database, tier: str) -> int | None:
    """The plan's monthly size from the LADDER mirror — the read-failed fallback."""
    ladder = resolve_ladder(db)
    if tier == "starter":
        return ladder.starter_monthly_calls
    if tier == "pro":
        return ladder.pro_monthly_calls
    return None


def plan_quota_line(db: Database, chat_id: int, api_key: str, tier: str) -> str | None:
    """The live quota line for a chat that was just signed in (R1.3).

    Reads the plan WITHOUT charging (`entitlement_client.read_state`), writes it into the plan
    mirror (`db.update_plan_mirror`, source `signin`) and renders used/total FROM the mirror, with
    the date from the one reset derivation (`quota.reset_horizon` + `quota.reset_sentence`).

    A failed read states the plan's size from the ladder mirror. A tier the ladder has no size for
    returns None, and the confirmation then carries no quota line — never a guessed figure.

    A 200 without an integer `used` is a body we do not understand: it counts as a failed read and
    is NOT written into the mirror (`total` may be null — no ceiling — but `used` never is).
    """
    state = read_state(api_key, "bot")
    used_raw = state.get("used") if state else None
    readable = (
        state is not None
        and "_http_status" not in state
        and isinstance(used_raw, int)
        and not isinstance(used_raw, bool)
    )
    if state is not None and readable:
        db.update_plan_mirror(chat_id, state, source="signin")
        qs = get_quota_state(db, chat_id)
        used = int(qs.plan_used or 0)
        reset = reset_sentence("plan", None, reset_horizon(_parse_ts(qs.plan_period_start)))
        return messages.quota_line(used, qs.plan_total, reset)
    if state is None:
        why = "transport"
    elif "_http_status" in state:
        why = f"http_{state['_http_status']}"
    else:
        why = "bad_body"
    log.info('{"event": "signin_quota_read_failed", "chat_id": %d, "why": "%s"}', chat_id, why)
    total = _ladder_calls(db, tier)
    return messages.quota_line_unread(total) if total is not None else None


def build_handlers(
    db: Database, *, link: LinkFn, limiter: FailureLimiter | None = None
) -> list[tuple[BaseHandler[Update, Any, object], int]]:
    """The sign-in handlers and the handler GROUP each registers in.

    The text handler sits in group -1 so it sees a key BEFORE the wizards' typed-ticker states in
    group 0 do, and stops the update there (`ApplicationHandlerStop`) once it has taken it — a
    key pasted mid-wizard is a sign-in, never a ticker echoed back. Any other text passes through
    untouched.
    """
    lim = limiter if limiter is not None else LIMITER

    async def submit_key(update: Update, key: str, source: str) -> None:
        message, chat, user = update.message, update.effective_chat, update.effective_user
        if message is None or chat is None:
            return
        chat_id = chat.id
        log.info(
            '{"event": "signin_key_received", "chat_id": %d, "source": "%s", "kind": "%s"}',
            chat_id,
            source,
            key_kind(key),
        )
        if is_group(chat):  # (a)
            log.info('{"event": "signin_refused_group", "chat_id": %d}', chat_id)
            await refuse_in_group(message)
            return
        await try_delete(message)  # (b)
        if key.startswith(FREE_KEY_PREFIX):  # (c)
            log.info('{"event": "signin_free_key", "chat_id": %d}', chat_id)
            await message.reply_text(
                messages.SIGNIN_FREE_KEY, disable_web_page_preview=True, do_quote=False
            )
            return
        if lim.blocked(chat_id):  # (d)
            log.info('{"event": "signin_rate_limited", "chat_id": %d}', chat_id)
            await message.reply_text(
                messages.SIGNIN_TOO_MANY_ATTEMPTS, disable_web_page_preview=True, do_quote=False
            )
            return
        outcome = link(  # (e)
            db,
            chat_id,
            user.username if user else None,
            user.language_code if user else None,
            key,
        )
        if outcome.status == "INVALID":
            lim.record_failure(chat_id)
        await message.reply_text(outcome.reply, disable_web_page_preview=True, do_quote=False)

    async def on_command(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if update.message is None:
            return
        args = ctx.args or []
        if args:
            await submit_key(update, args[0].strip(), "command")
            return
        await send_prompt(update.message, update.effective_chat)

    async def on_button(update: Update, _ctx: ContextTypes.DEFAULT_TYPE) -> None:
        q = update.callback_query
        if q is None:
            return
        await q.answer()
        if isinstance(q.message, Message):
            await send_prompt(q.message, q.message.chat)

    async def on_text(update: Update, _ctx: ContextTypes.DEFAULT_TYPE) -> None:
        message = update.message
        if message is None or not message.text:
            return
        key = prompt_reply_key(message)
        source = "reply"
        if key is None:
            text = message.text.strip()
            if not is_group(update.effective_chat) and KEY_RE.fullmatch(text):
                key, source = text, "bare"
        if key is None:
            return  # not ours — group 0 handles it as before
        # 🛑 ONCE A KEY IS TAKEN, THIS UPDATE ENDS HERE — whatever happens inside the flow.
        # PTB hands an update to the next handler group when a handler raises and no error
        # handler stops it, and group 0 holds the wizards: one parked at "Type a ticker:" answers
        # "Invalid coin '<text>'", which re-posts the key step (b) just deleted (review 1,
        # finding 2). A Telegram TimedOut on the confirmation or a SQLite lock past its timeout
        # is enough. So the failure is logged — the chat id only, never the key — and the stop
        # below is unconditional. The command paths (`/signin <key>`, `/start auth_<key>`) need
        # no such guard: they are group 0 themselves, no handler group follows it, and the
        # wizards' text states exclude commands (pinned by the real-dispatch test).
        try:
            await submit_key(update, key, source)
        except Exception:  # noqa: BLE001 — a taken key must never fall through to group 0
            chat_id = update.effective_chat.id if update.effective_chat else 0
            log.exception('{"event": "signin_submit_failed", "chat_id": %d}', chat_id)
        raise ApplicationHandlerStop

    return [
        (CommandHandler("signin", on_command), 0),
        (CallbackQueryHandler(on_button, pattern=CALLBACK_PATTERN), 0),
        (MessageHandler(filters.UpdateType.MESSAGE & filters.TEXT & ~filters.COMMAND, on_text), -1),
    ]
