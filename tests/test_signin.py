"""TG-SIGNIN-W1 CH1 — 🔑 Sign In, through the REAL registration.

Every §Copy B row is asserted verbatim, and the pasted-key path is driven in the order the spec
fixes — (a) group refused, (b) key message deleted, (c) free key, (d) attempt limit, (e) the one
linker — plus the guard the `/start auth_` deep link now shares.

Network is stubbed at the two seams the code reaches through: `handlers.validate_api_key` (the
link check) and `signin.read_state` (the plan read behind the quota line). Nothing here talks to
a server.

The mutation this file must catch (R1.4): delete the private-chat check in `submit_key` and
`test_a_key_in_a_group_is_refused_deleted_and_never_linked` goes red.
"""
from __future__ import annotations

import asyncio
import sqlite3
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from telegram import Chat, ForceReply, Message, MessageEntity, Update, User
from telegram.error import TimedOut
from telegram.ext import (
    ApplicationBuilder,
    ApplicationHandlerStop,
    CallbackQueryHandler,
    CommandHandler,
    ConversationHandler,
    MessageHandler,
)

from algovault_bot import keyboards, messages, signin, wizard
from algovault_bot.db import Database
from algovault_bot.handlers import CURATED_COMMANDS, register_handlers
from algovault_bot.link_validator import KeyCheck

LIVE_KEY = "av_live_" + "0123456789abcdef01234567"
FREE_KEY = "av_free_" + "0123456789abcdef01234567"
PRIVATE, GROUP, SUPERGROUP = "private", "group", "supergroup"

VALID = KeyCheck(status="VALID", tier="starter", customer_id="cus_t", reason="ok")
INVALID = KeyCheck(status="INVALID", tier=None, customer_id=None, reason="no_active_subscription")
UNKNOWN = KeyCheck(status="INDETERMINATE", tier=None, customer_id=None, reason="http_503")
STATE = {"ok": True, "tier": "starter", "used": 12, "total": 345, "allowed": True,
         "limit": None, "period_start": "2026-11-16T00:00:00+00:00", "daily_day": None,
         "next_plan": None}

B2 = (
    "🔑 Paste your AlgoVault API key (it starts with av_live_).\n"
    "It's in your welcome email, or at https://api.algovault.com/account"
)
B3_FIRST = "✅ Signed in — Starter plan\n📊 Quota: 12 / 345 calls · Resets 16 Dec 2026."
B6 = "❌ Key not recognized. Check it and try again.\nJust subscribed? Your key can take a minute to activate."
B7 = (
    "That's a free key — no sign-in needed. This chat already has its free allowance.\n"
    "Upgrade any time: /upgrade"
)
B8 = "🔒 For your security, sign in in a private chat with me."
B9 = "Too many attempts. Try again in an hour."
RETRY = messages.link_could_not_verify_message()


# ── harness ────────────────────────────────────────────────────────────────


class _Msg:
    """A message double that records replies and deletion. `delete_fails` simulates a chat where
    the bot has no right to delete (or a message older than 48 h); `reply_raises` simulates a
    Telegram send that fails (a TimedOut / NetworkError on the confirmation)."""

    def __init__(self, text: str = "", *, chat_id: int = 42, chat_type: str = PRIVATE,
                 reply_to: Any = None, delete_fails: bool = False,
                 reply_raises: BaseException | None = None) -> None:
        self.text = text
        self.chat = SimpleNamespace(id=chat_id, type=chat_type)
        self.reply_to_message = reply_to
        self.replies: list[tuple[str, Any, dict]] = []
        self.deleted = False
        self._delete_fails = delete_fails
        self._reply_raises = reply_raises

    async def reply_text(self, text: str, reply_markup: Any = None, **kw: Any) -> None:
        if self._reply_raises is not None:
            raise self._reply_raises
        self.replies.append((text, reply_markup, kw))

    async def delete(self) -> None:
        if self._delete_fails:
            raise RuntimeError("Message can't be deleted")
        self.deleted = True


def _update(msg: _Msg) -> SimpleNamespace:
    return SimpleNamespace(
        message=msg,
        effective_chat=msg.chat,
        effective_user=SimpleNamespace(username="tester", language_code="en"),
        callback_query=None,
    )


class _CallbackMessage(Message):
    """A real `telegram.Message` subclass: the button handler guards on `isinstance(.., Message)`,
    and a duck-typed double would make the button tests vacuous."""

    def __init__(self, chat_id: int, chat_type: str) -> None:
        super().__init__(
            message_id=1,
            date=datetime.now(timezone.utc),
            chat=SimpleNamespace(id=chat_id, type=chat_type),  # type: ignore[arg-type]
        )
        object.__setattr__(self, "replies", [])

    async def reply_text(self, text, reply_markup=None, **kw):  # noqa: ANN001
        self.replies.append((text, reply_markup, kw))


class _Query:
    def __init__(self, data: str, chat_id: int = 42, chat_type: str = PRIVATE) -> None:
        self.data = data
        self.from_user = SimpleNamespace(id=chat_id, username="tester", language_code="en")
        self.message = _CallbackMessage(chat_id, chat_type)
        self.answered = False

    async def answer(self, *a: Any, **k: Any) -> None:
        self.answered = True


class _App:
    def __init__(self) -> None:
        self.captured: list[tuple[Any, int]] = []

    def add_handler(self, handler: Any, group: int = 0) -> None:
        self.captured.append((handler, group))


def _registered(db: Database) -> list[tuple[Any, int]]:
    app = _App()
    register_handlers(app, db)  # type: ignore[arg-type]
    return app.captured


def _command(db: Database, name: str) -> Any:
    for h, _g in _registered(db):
        if isinstance(h, CommandHandler) and name in h.commands:
            return h.callback
    raise AssertionError(f"/{name} is not registered")


def _text_handler(db: Database) -> tuple[Any, int]:
    hits = [(h, g) for h, g in _registered(db) if isinstance(h, MessageHandler)
            and h.callback.__name__ == "on_text"]
    assert len(hits) == 1, hits
    return hits[0]


def _button(db: Database) -> Any:
    for h, _g in _registered(db):
        if isinstance(h, CallbackQueryHandler) and h.pattern is not None \
                and h.pattern.match(keyboards.SIGNIN_CALLBACK):
            return h.callback
    raise AssertionError("mnu:signin is not routed")


def _run(coro: Any) -> Any:
    return asyncio.run(coro)


def _linked(db: Database, chat_id: int = 42) -> tuple[Any, Any]:
    row = db.get_subscriber(chat_id)
    return (None, None) if row is None else (row["linked_api_key"], row["linked_tier"])


@pytest.fixture(autouse=True)
def _fresh_limiter() -> Any:
    signin.LIMITER.reset()
    yield
    signin.LIMITER.reset()


def _paste(db: Database, msg: _Msg, check: KeyCheck = VALID, state: dict | None = STATE) -> Any:
    """Drive the group -1 text handler. Returns the validate mock, so a test can assert it was
    (or was NOT) reached. A handled key raises ApplicationHandlerStop; anything else returns."""
    handler, _group = _text_handler(db)
    with patch("algovault_bot.handlers.validate_api_key", return_value=check) as v, \
         patch("algovault_bot.signin.read_state", return_value=state):
        try:
            _run(handler.callback(_update(msg), SimpleNamespace(args=[])))
            v.stopped = False
        except ApplicationHandlerStop:
            v.stopped = True
    return v


def _signin_cmd(db: Database, msg: _Msg, args: list[str], check: KeyCheck = VALID) -> Any:
    with patch("algovault_bot.handlers.validate_api_key", return_value=check) as v, \
         patch("algovault_bot.signin.read_state", return_value=STATE):
        _run(_command(db, "signin")(_update(msg), SimpleNamespace(args=args)))
    return v


def _prompt_reply(text: str, **kw: Any) -> _Msg:
    """A user's reply to B2, as Telegram delivers it."""
    prompt = SimpleNamespace(text=B2, from_user=SimpleNamespace(is_bot=True, id=7))
    return _Msg(text, reply_to=prompt, **kw)


# ── B1 — the command, 14 -> 15 (16 since TG-STOP-PAUSE-W1 added /stop) ─────────────────────


def test_B1_signin_joins_the_curated_commands() -> None:
    by_name = {c.command: c.description for c in CURATED_COMMANDS}
    assert by_name["signin"] == "🔑 Sign in with your API key"
    assert len(CURATED_COMMANDS) == 16
    names = [c.command for c in CURATED_COMMANDS]
    assert names.index("signin") < names.index("help")


# ── B2 — the prompt, from all three entries ────────────────────────────────


def _assert_is_B2(reply: tuple[str, Any, dict]) -> None:
    text, markup, _kw = reply
    assert text == B2
    assert isinstance(markup, ForceReply)
    assert markup.input_field_placeholder == "av_live_…"


def test_B2_bare_signin_sends_the_prompt_with_a_force_reply(tmp_db: Database) -> None:
    msg = _Msg("/signin")
    _signin_cmd(tmp_db, msg, [])
    _assert_is_B2(msg.replies[0])
    assert not msg.deleted, "a bare /signin holds no key — nothing to delete"


def test_B2_the_sign_in_button_sends_the_prompt(tmp_db: Database) -> None:
    q = _Query(keyboards.SIGNIN_CALLBACK)
    _run(_button(tmp_db)(SimpleNamespace(callback_query=q), SimpleNamespace()))
    assert q.answered
    _assert_is_B2(q.message.replies[0])


def test_B2_start_signin_sends_the_prompt_and_nothing_after_it(tmp_db: Database) -> None:
    msg = _Msg("/start signin")
    _run(_command(tmp_db, "start")(_update(msg), SimpleNamespace(args=["signin"], user_data={})))
    assert len(msg.replies) == 1, "the ForceReply prompt must stay the last message"
    _assert_is_B2(msg.replies[0])


# ── B8 — the prompt, and any key, refused in a group ───────────────────────


@pytest.mark.parametrize("chat_type", [GROUP, SUPERGROUP])
def test_B8_the_prompt_is_refused_in_a_group(tmp_db: Database, chat_type: str) -> None:
    msg = _Msg("/signin", chat_type=chat_type)
    _signin_cmd(tmp_db, msg, [])
    text, markup, _kw = msg.replies[0]
    assert text == B8
    (button,) = [b for row in markup.inline_keyboard for b in row]
    assert button.text == "Open private chat"
    assert button.url == "https://t.me/algovaultofficialbot?start=signin"


def test_B8_the_button_in_a_group_is_refused_too(tmp_db: Database) -> None:
    q = _Query(keyboards.SIGNIN_CALLBACK, chat_type=GROUP)
    _run(_button(tmp_db)(SimpleNamespace(callback_query=q), SimpleNamespace()))
    assert q.message.replies[0][0] == B8


# ── (a) — a key in a group: deleted if able, B8, never linked ──────────────


@pytest.mark.parametrize("chat_type", [GROUP, SUPERGROUP])
def test_a_key_in_a_group_is_refused_deleted_and_never_linked(
    tmp_db: Database, chat_type: str
) -> None:
    msg = _Msg(f"/signin {LIVE_KEY}", chat_id=-42, chat_type=chat_type)
    v = _signin_cmd(tmp_db, msg, [LIVE_KEY])
    assert msg.deleted
    assert [r[0] for r in msg.replies] == [B8]
    assert msg.replies[0][2].get("do_quote") is False, "never quote the message just deleted"
    assert not v.called, "a group must never reach the linker"
    assert _linked(tmp_db, -42) == (None, None)


def test_a_a_reply_to_the_prompt_in_a_group_is_refused_too(tmp_db: Database) -> None:
    msg = _prompt_reply(LIVE_KEY, chat_id=-43, chat_type=GROUP)
    v = _paste(tmp_db, msg)
    assert v.stopped and msg.deleted
    assert [r[0] for r in msg.replies] == [B8]
    assert not v.called
    assert _linked(tmp_db, -43) == (None, None)


def test_a_a_group_that_cannot_delete_is_still_refused(tmp_db: Database) -> None:
    msg = _Msg("x", chat_id=-44, chat_type=GROUP, delete_fails=True)
    v = _signin_cmd(tmp_db, msg, [LIVE_KEY])
    assert [r[0] for r in msg.replies] == [B8]
    assert not v.called


def test_a_bare_key_shaped_text_in_a_group_is_not_ours(tmp_db: Database) -> None:
    """Spec: the BARE trigger is private-chat only. In a group it passes through untouched."""
    msg = _Msg(LIVE_KEY, chat_id=-45, chat_type=GROUP)
    v = _paste(tmp_db, msg)
    assert not v.stopped and not msg.replies and not msg.deleted


# ── (b) — the key message is deleted, and a failed delete never blocks ─────


def test_b_the_key_message_is_deleted_before_anything_else(tmp_db: Database) -> None:
    msg = _Msg(f"/signin {LIVE_KEY}")
    _signin_cmd(tmp_db, msg, [LIVE_KEY])
    assert msg.deleted
    assert msg.replies[0][0] == B3_FIRST


def test_b_a_failed_delete_never_blocks_the_sign_in(tmp_db: Database) -> None:
    msg = _Msg(f"/signin {LIVE_KEY}", delete_fails=True)
    _signin_cmd(tmp_db, msg, [LIVE_KEY])
    assert msg.replies[0][0] == B3_FIRST
    assert _linked(tmp_db) == (LIVE_KEY, "starter")


# ── (c) — a free key ───────────────────────────────────────────────────────


def test_c_B7_a_free_key_needs_no_sign_in(tmp_db: Database) -> None:
    msg = _Msg(FREE_KEY)
    v = _paste(tmp_db, msg)
    assert v.stopped and msg.deleted
    assert [r[0] for r in msg.replies] == [B7]
    assert not v.called, "a free key is never sent to the linker"
    assert _linked(tmp_db) == (None, None)


# ── (d) — five determined failures per chat per rolling hour ───────────────


def test_d_B9_the_sixth_attempt_after_five_failures_is_refused_unchecked(
    tmp_db: Database,
) -> None:
    for _ in range(signin.MAX_FAILURES):
        msg = _Msg(LIVE_KEY)
        _paste(tmp_db, msg, check=INVALID)
        assert msg.replies[0][0] == B6
    msg = _Msg(LIVE_KEY)
    v = _paste(tmp_db, msg, check=VALID)
    assert [r[0] for r in msg.replies] == [B9]
    assert not v.called, "a limited chat must not reach the validator"
    assert msg.deleted, "(b) still runs before (d) — the key never stays in the chat"


def test_d_the_limit_is_per_chat(tmp_db: Database) -> None:
    for _ in range(signin.MAX_FAILURES):
        _paste(tmp_db, _Msg(LIVE_KEY, chat_id=51), check=INVALID)
    other = _Msg(LIVE_KEY, chat_id=52)
    _paste(tmp_db, other)
    assert other.replies[0][0].startswith("✅ Signed in")


def test_d_an_INDETERMINATE_is_ours_and_never_counts(tmp_db: Database) -> None:
    for _ in range(signin.MAX_FAILURES + 2):
        msg = _Msg(LIVE_KEY)
        _paste(tmp_db, msg, check=UNKNOWN)
        assert msg.replies[0][0] == RETRY
    msg = _Msg(LIVE_KEY)
    _paste(tmp_db, msg)
    assert msg.replies[0][0] == B3_FIRST


def test_d_the_window_rolls() -> None:
    now = [1000.0]
    lim = signin.FailureLimiter(max_failures=2, window_s=60.0, clock=lambda: now[0])
    lim.record_failure(7)
    lim.record_failure(7)
    assert lim.blocked(7)
    now[0] += 61.0
    assert not lim.blocked(7)


# ── (e) — the one linker, as the deep link uses it ─────────────────────────


def test_e_B3_a_valid_key_signs_the_chat_in_with_the_quota_line(tmp_db: Database) -> None:
    msg = _prompt_reply(LIVE_KEY)
    v = _paste(tmp_db, msg)
    assert v.stopped and v.called
    assert [r[0] for r in msg.replies] == [B3_FIRST]
    assert _linked(tmp_db) == (LIVE_KEY, "starter")


def test_e_B6_a_determined_invalid(tmp_db: Database) -> None:
    msg = _Msg(LIVE_KEY)
    _paste(tmp_db, msg, check=INVALID)
    assert [r[0] for r in msg.replies] == [B6]
    assert _linked(tmp_db) == (None, None)


def test_e_an_INDETERMINATE_answers_the_existing_retry_text(tmp_db: Database) -> None:
    msg = _Msg(LIVE_KEY)
    _paste(tmp_db, msg, check=UNKNOWN)
    assert [r[0] for r in msg.replies] == [RETRY]
    assert _linked(tmp_db) == (None, None)


# ── which text is a key ────────────────────────────────────────────────────


def test_a_bare_key_in_a_private_chat_is_taken_and_stops_the_update(tmp_db: Database) -> None:
    msg = _Msg(f"  {LIVE_KEY}\n")
    v = _paste(tmp_db, msg)
    assert v.stopped, "a taken key must not reach the wizards in group 0"
    assert msg.replies[0][0] == B3_FIRST


@pytest.mark.parametrize("text", [
    "BTC",
    "av_live_short",
    "av_test_0123456789abcdef01234567",
    "my key is av_live_0123456789abcdef01234567",
    "av_live_0123456789ABCDEF01234567",
])
def test_other_private_text_passes_through_untouched(tmp_db: Database, text: str) -> None:
    msg = _Msg(text)
    v = _paste(tmp_db, msg)
    assert not v.stopped and not msg.replies and not msg.deleted


def test_a_reply_to_some_other_bot_message_is_not_a_key(tmp_db: Database) -> None:
    other = SimpleNamespace(text="Type a ticker:", from_user=SimpleNamespace(is_bot=True, id=7))
    msg = _Msg("BTC", reply_to=other)
    v = _paste(tmp_db, msg)
    assert not v.stopped and not msg.replies


def test_any_reply_to_the_prompt_is_an_attempt(tmp_db: Database) -> None:
    """A mistyped key replied to B2 is still an attempt: deleted, checked, answered."""
    msg = _prompt_reply("av_live_typo")
    v = _paste(tmp_db, msg, check=INVALID)
    assert v.stopped and msg.deleted
    assert msg.replies[0][0] == B6


def test_the_key_handler_registers_ahead_of_the_wizards(tmp_db: Database) -> None:
    _handler, group = _text_handler(tmp_db)
    assert group < 0


# ── review 1, finding 2 — a taken key ENDS the update, whatever fails after ─
#
# PTB hands an update to the next handler group when a handler raises and no error handler stops
# it. A key the group -1 handler has taken must never reach group 0: the watch wizard parked at
# "Type a ticker:" answers "Invalid coin '<text>'", which re-posts the key step (b) just deleted.


@pytest.mark.parametrize("make", [
    lambda: _Msg(LIVE_KEY, reply_raises=TimedOut("simulated sendMessage timeout")),
    lambda: _prompt_reply(LIVE_KEY, reply_raises=TimedOut("simulated sendMessage timeout")),
], ids=["bare", "reply_to_B2"])
def test_a_failed_confirmation_still_ends_the_update(
    tmp_db: Database, caplog: pytest.LogCaptureFixture, make: Any
) -> None:
    caplog.set_level("INFO")
    msg = make()
    v = _paste(tmp_db, msg)
    assert v.stopped, "the update must stop at group -1 even when the reply raises"
    assert msg.deleted, "(b) ran before the failure"
    failed = [r for r in caplog.records if "signin_submit_failed" in r.getMessage()]
    assert failed, "the failure is logged"
    # Neither the line nor its traceback may carry the key.
    rendered = [caplog.handler.format(r) for r in caplog.records]
    assert all(LIVE_KEY not in line for line in rendered)
    assert any("TimedOut" in line for line in rendered), "the traceback is kept for forensics"


def test_a_failure_inside_the_linker_still_ends_the_update(tmp_db: Database) -> None:
    """A SQLite lock past its timeout, raised from inside the linker."""
    handler, _group = _text_handler(tmp_db)
    msg = _Msg(LIVE_KEY)
    with patch("algovault_bot.handlers.validate_api_key",
               side_effect=sqlite3.OperationalError("database is locked")), \
         patch("algovault_bot.signin.read_state", return_value=STATE):
        with pytest.raises(ApplicationHandlerStop):
            _run(handler.callback(_update(msg), SimpleNamespace(args=[])))
    assert msg.deleted and not msg.replies


# The same failure through REAL PTB dispatch and the REAL registration, for every path that takes
# a key. The watch wizard is parked at W_COIN for chat 42 — an abandoned "Type a ticker:" step,
# which persists until a restart because that conversation has no timeout.

_B2_FROM_BOT = Message(
    message_id=1,
    date=datetime.now(timezone.utc),
    chat=Chat(id=42, type=PRIVATE),
    from_user=User(id=7, first_name="bot", is_bot=True),
    text=B2,
)


def _real_message(path: str) -> Message:
    base: dict[str, Any] = {
        "message_id": 2,
        "date": datetime.now(timezone.utc),
        "chat": Chat(id=42, type=PRIVATE),
        "from_user": User(id=42, first_name="t", is_bot=False),
    }
    if path == "bare":
        return Message(text=LIVE_KEY, **base)
    if path == "reply_to_B2":
        return Message(text=LIVE_KEY, reply_to_message=_B2_FROM_BOT, **base)
    command = {"signin_command": f"/signin {LIVE_KEY}", "start_auth": f"/start auth_{LIVE_KEY}"}[path]
    head = command.split(" ", 1)[0]
    return Message(
        text=command,
        entities=(MessageEntity(type=MessageEntity.BOT_COMMAND, offset=0, length=len(head)),),
        **base,
    )


def _offline_app() -> Any:
    """A real Application that never talks to Telegram. A CommandHandler reads the bot's username
    (for `/cmd@bot`), which `get_me()` would normally fill — set it by hand instead."""
    app = ApplicationBuilder().token("123456:TESTTOKEN").build()
    app._initialized = True
    app.bot._bot_user = User(id=7, first_name="bot", is_bot=True, username="algovaultofficialbot")
    return app


@pytest.mark.parametrize("fail_confirmation", [False, True], ids=["ok", "reply_raises"])
@pytest.mark.parametrize("path", ["bare", "reply_to_B2", "signin_command", "start_auth"])
def test_real_dispatch_never_echoes_a_key(
    tmp_db: Database, path: str, fail_confirmation: bool
) -> None:
    app = _offline_app()
    register_handlers(app, tmp_db)
    wizard_conv = next(h for grp in app.handlers.values() for h in grp
                       if isinstance(h, ConversationHandler) and h.name == "watch_wizard")
    wizard_conv._conversations[(42, 42)] = wizard.W_COIN
    sent: list[str] = []

    async def fake_reply_text(self: Message, text: str, *a: Any, **k: Any) -> None:
        if fail_confirmation and text.startswith("✅"):
            raise TimedOut("simulated sendMessage timeout")
        sent.append(text)

    async def fake_delete(self: Message, *a: Any, **k: Any) -> bool:
        return True

    with patch.object(Message, "reply_text", fake_reply_text), \
         patch.object(Message, "delete", fake_delete), \
         patch("algovault_bot.handlers.validate_api_key", return_value=VALID), \
         patch("algovault_bot.signin.read_state", return_value=STATE):
        msg = _real_message(path)
        msg.set_bot(app.bot)
        _run(app.process_update(Update(update_id=1, message=msg)))

    assert not any(LIVE_KEY in s for s in sent), f"the bot re-posted the key: {sent}"
    assert _linked(tmp_db) == (LIVE_KEY, "starter")
    if not fail_confirmation:
        assert sent == [B3_FIRST]


# ── the /start auth_ guard: (a) + (b), then its existing path ──────────────


def _start_auth(db: Database, msg: _Msg, check: KeyCheck = VALID) -> Any:
    with patch("algovault_bot.handlers.validate_api_key", return_value=check) as v, \
         patch("algovault_bot.signin.read_state", return_value=STATE):
        _run(_command(db, "start")(_update(msg), SimpleNamespace(args=[f"auth_{LIVE_KEY}"],
                                                                 user_data={})))
    return v


def test_start_auth_in_a_group_is_refused_and_never_linked(tmp_db: Database) -> None:
    msg = _Msg(f"/start auth_{LIVE_KEY}", chat_id=-46, chat_type=GROUP)
    v = _start_auth(tmp_db, msg)
    assert msg.deleted
    assert [r[0] for r in msg.replies] == [B8]
    assert not v.called
    assert _linked(tmp_db, -46) == (None, None)


def test_start_auth_in_private_deletes_the_key_then_links_as_before(tmp_db: Database) -> None:
    msg = _Msg(f"/start auth_{LIVE_KEY}")
    _start_auth(tmp_db, msg)
    assert msg.deleted
    assert msg.replies[0][0] == B3_FIRST
    assert _linked(tmp_db) == (LIVE_KEY, "starter")


def test_start_auth_is_never_rate_limited(tmp_db: Database) -> None:
    """The deep link runs (a)+(b) only — never (c) or (d)."""
    for _ in range(signin.MAX_FAILURES):
        signin.LIMITER.record_failure(42)
    msg = _Msg(f"/start auth_{LIVE_KEY}")
    _start_auth(tmp_db, msg)
    assert msg.replies[0][0] == B3_FIRST


# ── the 🔑 Sign In button's three homes ────────────────────────────────────


def _callbacks(markup: Any) -> list[str]:
    return [b.callback_data for row in markup.inline_keyboard for b in row if b.callback_data]


def test_the_menu_carries_sign_in_and_can_leave_it_out() -> None:
    assert keyboards.SIGNIN_CALLBACK in _callbacks(keyboards.main_menu_kb())
    assert keyboards.SIGNIN_CALLBACK not in _callbacks(keyboards.main_menu_kb(signin=False))


def test_plain_start_offers_sign_in_only_to_a_chat_that_is_not_signed_in(
    tmp_db: Database,
) -> None:
    def start(chat_id: int) -> list[str]:
        msg = _Msg("/start", chat_id=chat_id)
        _run(_command(tmp_db, "start")(_update(msg), SimpleNamespace(args=[], user_data={})))
        return _callbacks(msg.replies[0][1])

    assert keyboards.SIGNIN_CALLBACK in start(61)
    tmp_db.upsert_subscriber(62, "t", "en")
    tmp_db.link_subscriber(62, LIVE_KEY, "starter")
    assert keyboards.SIGNIN_CALLBACK not in start(62)


def test_help_carries_the_sign_in_button(tmp_db: Database) -> None:
    msg = _Msg("/help")
    _run(_command(tmp_db, "help")(_update(msg), SimpleNamespace(args=[], user_data={})))
    markup = msg.replies[0][1]
    first = markup.inline_keyboard[0]
    assert [(b.text, b.callback_data) for b in first] == [("🔑 Sign In", "mnu:signin")]


def test_help_at_the_top_of_the_ladder_still_carries_sign_in() -> None:
    """The picker returns None for a Pro subscriber; the sign-in row stands alone."""
    markup = keyboards.with_signin_row(None)
    assert _callbacks(markup) == [keyboards.SIGNIN_CALLBACK]


# ── never log a key ────────────────────────────────────────────────────────


def test_no_key_ever_reaches_the_log(tmp_db: Database, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level("DEBUG")
    _paste(tmp_db, _Msg(LIVE_KEY))
    _paste(tmp_db, _prompt_reply(FREE_KEY))
    _signin_cmd(tmp_db, _Msg("x", chat_type=GROUP, chat_id=-47), [LIVE_KEY])
    assert caplog.records, "the flow logs its events"
    assert all(LIVE_KEY not in r.getMessage() and FREE_KEY not in r.getMessage()
               for r in caplog.records)
