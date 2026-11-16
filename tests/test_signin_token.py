"""TG-SIGNIN-W1-R2 CH1 — `/start tgl_<token>` signs in the chat that opens it.

The after-payment page (R2 CH2, signal-MCP) shows an Open Telegram button carrying a one-time
token: `https://t.me/algovaultofficialbot?start=tgl_<token>`. The chat that opens it sends
`/start tgl_<token>`, and that chat — only that chat — is signed in with the payer's key, which
the bot reads once from `POST /api/bot/signin-token/redeem`. A plan link copied from someone
else's chat carries no token, so it can never sign that chat in.

Nothing here talks to a server. Two seams are stubbed: `signin_token.httpx.post` for the client
(R1.2), and `algovault_bot.signin_token.redeem` + `algovault_bot.signin.read_state` for the
`/start` arm (R1.1, R1.3), which is driven through the REAL registration.

The mutation this file must catch (R1.4): drop the group check in the token arm, and
`test_a_group_burns_the_token_and_never_links` goes red — a group would be signed in.
"""
from __future__ import annotations

import asyncio
import sqlite3
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import httpx
import pytest
from telegram import Chat, ForceReply, Message, MessageEntity, Update, User
from telegram.error import TimedOut
from telegram.ext import (
    ApplicationBuilder,
    ApplicationHandlerStop,
    CommandHandler,
    ConversationHandler,
)

from algovault_bot import adoption, entitlement_drain, messages, signin, signin_token, wizard
from algovault_bot.db import Database
from algovault_bot.entitlement_drain import LINK_INVALID_GRACE, MIN_INVALID_OBSERVATIONS
from algovault_bot.handlers import is_valid_start_payload, parse_start_payload, register_handlers
from algovault_bot.link_validator import KeyCheck
from algovault_bot.quota import resolve_ladder

TOKEN = "tgl_3f9a0c7e5b1d2468ace0bd13579f2a6c"
LIVE_KEY = "av_live_" + "0123456789abcdef01234567"
OLD_KEY = "av_live_" + "fedcba9876543210fedcba98"
PEER_KEY = "av_live_" + "a1b2c3d4e5f6a7b8c9d0e1f2"
EMAIL = "j***@example.com"
BYPASS = "test-bypass-key"
PRIVATE, GROUP, SUPERGROUP = "private", "group", "supergroup"

STATE = {"ok": True, "tier": "starter", "used": 12, "total": 345, "allowed": True,
         "limit": None, "period_start": "2026-11-16T00:00:00+00:00", "daily_day": None,
         "next_plan": None}

# §Copy, verbatim (TG-SIGNIN-W1 §Copy B2 / B3 / B8 / B10 / quota_line, bound by R2).
B2 = (
    "🔑 Paste your AlgoVault API key (it starts with av_live_).\n"
    "It's in your welcome email, or at https://api.algovault.com/account"
)
B3_AGAIN = "✅ Already signed in — Starter plan\n📊 Quota: 12 / 345 calls · Resets 16 Dec 2026."
B8 = "🔒 For your security, sign in in a private chat with me."
B10 = (
    "✅ You're signed in — Starter plan (j***@example.com)\n"
    "📊 Quota: 12 / 345 calls · Resets 16 Dec 2026."
)
RETRY = messages.link_could_not_verify_message()

OK = signin_token.Redemption("OK", "ok", tier="starter", email_masked=EMAIL, api_key=LIVE_KEY)
NOT_REDEEMABLE = signin_token.Redemption("INVALID", "not_redeemable")
UNKNOWN = signin_token.Redemption("INDETERMINATE", "http_503")


@pytest.fixture(autouse=True)
def _configured(monkeypatch: pytest.MonkeyPatch) -> Any:
    """A CONFIGURED bot by default, the first-watch nudge OFF, a clean attempt limiter."""
    monkeypatch.setenv("ALGOVAULT_INTERNAL_BYPASS_KEY", BYPASS)
    monkeypatch.delenv("ALGOVAULT_MCP_URL", raising=False)
    monkeypatch.delenv("ADOPTION_BROADCASTS_LIVE", raising=False)
    signin.LIMITER.reset()
    yield
    signin.LIMITER.reset()


# ══ R1.2 — the redeem client ═══════════════════════════════════════════════════════════════════


class _Resp:
    """Minimal httpx.Response stand-in: only what `redeem` touches."""

    def __init__(self, status_code: int, payload: Any = None, bad_json: bool = False) -> None:
        self.status_code = status_code
        self._payload = payload
        self._bad_json = bad_json

    def json(self) -> Any:
        if self._bad_json:
            raise ValueError("Expecting value: line 1 column 1 (char 0)")
        return self._payload


OK_BODY = {"ok": True, "api_key": LIVE_KEY, "tier": "starter", "email_masked": EMAIL}
_NO_EMAIL = {k: v for k, v in OK_BODY.items() if k != "email_masked"}


def _post(resp: _Resp) -> Any:
    return patch.object(signin_token.httpx, "post", return_value=resp)


def test_redeem_posts_the_token_in_a_json_body_with_the_internal_key() -> None:
    with _post(_Resp(200, OK_BODY)) as post:
        signin_token.redeem(TOKEN)
    assert post.call_count == 1
    args, kw = post.call_args
    assert args == ("http://127.0.0.1:3000/api/bot/signin-token/redeem",)
    assert kw["json"] == {"token": TOKEN}
    assert kw["headers"]["X-AlgoVault-Internal-Key"] == BYPASS
    assert kw["timeout"] == 10.0
    assert "params" not in kw, "the token never rides the URL — httpx logs URLs"


def test_redeem_derives_its_base_from_the_mcp_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ALGOVAULT_MCP_URL", "https://api.example.test/mcp")
    with _post(_Resp(200, OK_BODY)) as post:
        signin_token.redeem(TOKEN)
    assert post.call_args.args == ("https://api.example.test/api/bot/signin-token/redeem",)


@pytest.mark.parametrize("tier", ["starter", "pro"])
def test_redeem_OK_carries_the_key_the_tier_and_the_masked_email(tier: str) -> None:
    with _post(_Resp(200, dict(OK_BODY, tier=tier))):
        got = signin_token.redeem(TOKEN)
    assert (got.status, got.api_key, got.tier, got.email_masked) == ("OK", LIVE_KEY, tier, EMAIL)


def test_redeem_ok_false_is_INVALID_and_carries_nothing() -> None:
    with _post(_Resp(200, {"ok": False})):
        got = signin_token.redeem(TOKEN)
    assert got.status == "INVALID"
    assert (got.api_key, got.tier, got.email_masked) == (None, None, None)


@pytest.mark.parametrize("resp", [
    _Resp(401, {"error": "unauthorized"}),
    _Resp(403, {"error": "forbidden"}),
    _Resp(404, None),
    _Resp(500, None),
    _Resp(503, {"ok": False, "error": "stripe_unavailable"}),
    _Resp(200, bad_json=True),
    _Resp(200, ["ok"]),
    _Resp(200, {}),
    _Resp(200, dict(OK_BODY, ok="true")),
    _Resp(200, dict(OK_BODY, ok=1)),
    _Resp(200, {"ok": 0}),
    _Resp(200, {"ok": True}),
    _Resp(200, dict(OK_BODY, api_key=None)),
    _Resp(200, dict(OK_BODY, api_key=7)),
    _Resp(200, dict(OK_BODY, api_key="")),
    _Resp(200, dict(OK_BODY, tier="free")),
    _Resp(200, dict(OK_BODY, tier="Starter")),
    _Resp(200, dict(OK_BODY, tier=["starter"])),
    _Resp(200, dict(OK_BODY, tier=None)),
    _Resp(200, _NO_EMAIL),
    _Resp(200, dict(OK_BODY, email_masked="")),
    _Resp(200, dict(OK_BODY, email_masked=7)),
], ids=[
    "401", "403", "404", "500", "503_even_with_ok_false", "bad_json", "a_list", "empty_object",
    "ok_string", "ok_one", "ok_zero", "ok_alone", "key_null", "key_not_a_string", "key_empty",
    "tier_free", "tier_capitalised", "tier_a_list", "tier_null", "no_email", "email_empty",
    "email_not_a_string",
])
def test_anything_else_is_INDETERMINATE(resp: _Resp) -> None:
    with _post(resp):
        got = signin_token.redeem(TOKEN)
    assert got.status == "INDETERMINATE"
    assert (got.api_key, got.tier, got.email_masked) == (None, None, None)


@pytest.mark.parametrize("exc", [
    httpx.ReadTimeout("slow"), httpx.ConnectTimeout("slow"), httpx.ConnectError("refused"),
    RuntimeError("boom"),
], ids=["read_timeout", "connect_timeout", "connect_error", "anything"])
def test_a_transport_failure_is_INDETERMINATE_and_never_raises(exc: Exception) -> None:
    with patch.object(signin_token.httpx, "post", side_effect=exc):
        got = signin_token.redeem(TOKEN)
    assert got.status == "INDETERMINATE"
    assert got.reason == f"transport_{type(exc).__name__}"


def test_no_internal_key_is_INDETERMINATE_and_sends_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ALGOVAULT_INTERNAL_BYPASS_KEY", raising=False)
    with _post(_Resp(200, OK_BODY)) as post:
        got = signin_token.redeem(TOKEN)
    assert got.status == "INDETERMINATE"
    assert not post.called


def test_the_client_never_logs_the_token_the_key_or_the_email(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("DEBUG")
    leak = f"{TOKEN} {LIVE_KEY} {EMAIL}"
    for resp in (_Resp(200, OK_BODY), _Resp(200, {"ok": False}), _Resp(503, {"echo": leak}),
                 _Resp(200, {"ok": "?", "echo": leak}), _Resp(200, bad_json=True)):
        with _post(resp):
            signin_token.redeem(TOKEN)
    with patch.object(signin_token.httpx, "post", side_effect=RuntimeError(leak)):
        signin_token.redeem(TOKEN)
    assert caplog.records, "the failures are logged"
    rendered = [caplog.handler.format(r) for r in caplog.records]
    for secret in (TOKEN, LIVE_KEY, EMAIL):
        assert all(secret not in line for line in rendered), secret


def test_a_redemption_never_prints_the_key_or_the_email() -> None:
    assert LIVE_KEY not in repr(OK) and EMAIL not in repr(OK)


# ══ R1.1 — which payload is a token ════════════════════════════════════════════════════════════


def test_parse_start_payload_keeps_a_token_whole() -> None:
    assert parse_start_payload(TOKEN) == (TOKEN, None)
    composite = f"{TOKEN}-src_x"
    assert parse_start_payload(composite) == (composite, None), "never split, like auth_"


def test_the_token_fits_telegrams_start_parameter() -> None:
    """core.telegram.org/bots/features#deep-linking, re-read 2026-11-16 (R0): up to 64
    characters of A-Z, a-z, 0-9, _ and -."""
    assert len(TOKEN) == 36
    assert is_valid_start_payload(TOKEN)
    assert signin_token.TOKEN_RE.fullmatch(TOKEN)


# ══ R1.1 + R1.3 — the `/start tgl_<token>` arm, through the real registration ═══════════════════


class _Msg:
    """A message double that records replies and deletion. `delete_fails` simulates a chat where
    the bot cannot delete; `reply_raises` a Telegram send that fails."""

    def __init__(self, text: str = "", *, chat_id: int = 42, chat_type: str = PRIVATE,
                 delete_fails: bool = False, reply_raises: BaseException | None = None) -> None:
        self.text = text
        self.chat = SimpleNamespace(id=chat_id, type=chat_type)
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


class _App:
    def __init__(self) -> None:
        self.captured: list[tuple[Any, int]] = []

    def add_handler(self, handler: Any, group: int = 0) -> None:
        self.captured.append((handler, group))


def _start(db: Database) -> Any:
    app = _App()
    register_handlers(app, db)  # type: ignore[arg-type]
    for h, _g in app.captured:
        if isinstance(h, CommandHandler) and "start" in h.commands:
            return h.callback
    raise AssertionError("/start is not registered")


def _run(coro: Any) -> Any:
    return asyncio.run(coro)


def _linked(db: Database, chat_id: int = 42) -> tuple[Any, Any]:
    row = db.get_subscriber(chat_id)
    return (None, None) if row is None else (row["linked_api_key"], row["linked_tier"])


def _texts(msg: _Msg) -> list[str]:
    return [r[0] for r in msg.replies]


def _tap(db: Database, msg: _Msg, result: Any = OK, state: dict | None = STATE,
         payload: str = TOKEN) -> SimpleNamespace:
    """Drive `/start <payload>` through the registered handler. `result` is what `redeem`
    answers — a Redemption, or a callable standing in for it."""
    redeem_kw = {"side_effect": result} if callable(result) else {"return_value": result}
    with patch("algovault_bot.signin_token.redeem", **redeem_kw) as redeem, \
         patch("algovault_bot.signin.read_state", return_value=state) as read_state, \
         patch("algovault_bot.handlers.validate_api_key") as validate:
        stopped = False
        try:
            _run(_start(db)(_update(msg), SimpleNamespace(args=[payload], user_data={})))
        except ApplicationHandlerStop:
            stopped = True
    return SimpleNamespace(redeem=redeem, read_state=read_state, validate=validate,
                           stopped=stopped)


# ── OK — B10, through the linker's own steps, never validate-key ───────────


def test_OK_signs_the_private_chat_in_with_B10(tmp_db: Database) -> None:
    msg = _Msg(f"/start {TOKEN}")
    seen: dict[str, Any] = {}

    def redeem(token: str) -> signin_token.Redemption:
        seen.update(token=token, deleted_first=msg.deleted)
        return OK

    t = _tap(tmp_db, msg, result=redeem)
    assert seen == {"token": TOKEN, "deleted_first": True}, "(b) the /start is deleted first"
    assert _texts(msg) == [B10]
    assert msg.replies[0][2].get("do_quote") is False, "never quote the message just deleted"
    assert _linked(tmp_db) == (LIVE_KEY, "starter")
    assert not t.validate.called, "never validate-key: its Stripe search can miss a new key"
    assert t.read_state.call_args.args == (LIVE_KEY, "bot")


def test_OK_on_the_pro_plan(tmp_db: Database) -> None:
    msg = _Msg(f"/start {TOKEN}")
    pro = signin_token.Redemption("OK", "ok", tier="pro", email_masked=EMAIL, api_key=LIVE_KEY)
    _tap(tmp_db, msg, result=pro, state=dict(STATE, tier="pro"))
    assert _texts(msg) == [
        "✅ You're signed in — Pro plan (j***@example.com)\n"
        "📊 Quota: 12 / 345 calls · Resets 16 Dec 2026."
    ]
    assert _linked(tmp_db) == (LIVE_KEY, "pro")


def test_OK_with_an_unreadable_plan_states_the_plan_size(tmp_db: Database) -> None:
    msg = _Msg(f"/start {TOKEN}")
    _tap(tmp_db, msg, state=None)
    size = resolve_ladder(tmp_db).starter_monthly_calls
    assert _texts(msg) == [
        f"✅ You're signed in — Starter plan (j***@example.com)\n📊 Quota: {size:,} calls / 30 days"
    ]
    assert _linked(tmp_db) == (LIVE_KEY, "starter")


def test_a_failed_delete_never_blocks_the_sign_in(tmp_db: Database) -> None:
    msg = _Msg(f"/start {TOKEN}", delete_fails=True)
    _tap(tmp_db, msg)
    assert _texts(msg) == [B10]
    assert _linked(tmp_db) == (LIVE_KEY, "starter")


def test_OK_relinks_a_chat_by_its_own_tap(tmp_db: Database) -> None:
    """Build Rule 5: a chat re-linked by its own tap is approved behaviour."""
    tmp_db.upsert_subscriber(42, "tester", "en")
    tmp_db.link_subscriber(42, OLD_KEY, "starter")
    msg = _Msg(f"/start {TOKEN}")
    pro = signin_token.Redemption("OK", "ok", tier="pro", email_masked=EMAIL, api_key=LIVE_KEY)
    _tap(tmp_db, msg, result=pro, state=dict(STATE, tier="pro"))
    assert _linked(tmp_db) == (LIVE_KEY, "pro")
    assert _texts(msg)[0].startswith("✅ You're signed in — Pro plan (j***@example.com)")


# ── INVALID — B3 for a chat already signed in, else B2; never a link ───────


def test_INVALID_on_a_signed_in_chat_answers_B3_with_its_quota_line(tmp_db: Database) -> None:
    """A second tap on the same button: the token is used, the chat is already in."""
    tmp_db.upsert_subscriber(42, "tester", "en")
    tmp_db.link_subscriber(42, LIVE_KEY, "starter")
    msg = _Msg(f"/start {TOKEN}")
    t = _tap(tmp_db, msg, result=NOT_REDEEMABLE)
    assert msg.deleted
    assert _texts(msg) == [B3_AGAIN]
    assert _linked(tmp_db) == (LIVE_KEY, "starter")
    assert t.read_state.call_args.args == (LIVE_KEY, "bot")


def test_INVALID_B3_names_the_plan_from_the_one_tier_derivation(tmp_db: Database) -> None:
    """The plan label projects from `quota.effective_tier` after the read refreshed the mirror,
    never from a second copy of the tier."""
    tmp_db.upsert_subscriber(42, "tester", "en")
    tmp_db.link_subscriber(42, LIVE_KEY, "starter")
    msg = _Msg(f"/start {TOKEN}")
    _tap(tmp_db, msg, result=NOT_REDEEMABLE, state=dict(STATE, tier="pro"))
    assert _texts(msg) == [
        "✅ Already signed in — Pro plan\n📊 Quota: 12 / 345 calls · Resets 16 Dec 2026."
    ]


def test_INVALID_on_a_chat_not_signed_in_sends_B2_and_nothing_after_it(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first-watch nudge is LIVE here, so a missing `return` would show as a second message."""
    monkeypatch.setenv("ADOPTION_BROADCASTS_LIVE", "1")
    msg = _Msg(f"/start {TOKEN}")
    with patch("algovault_bot.handlers.log_alert_event"):
        _tap(tmp_db, msg, result=NOT_REDEEMABLE)
    assert msg.deleted
    assert len(msg.replies) == 1, "the ForceReply prompt must stay the last message"
    text, markup, _kw = msg.replies[0]
    assert text == B2
    assert isinstance(markup, ForceReply)
    assert _linked(tmp_db) == (None, None)


def test_the_other_arms_go_on_to_the_first_watch_nudge_as_the_auth_link_does(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The two-way half of the test above: with the nudge live, this harness DOES see it."""
    monkeypatch.setenv("ADOPTION_BROADCASTS_LIVE", "1")
    msg = _Msg(f"/start {TOKEN}")
    with patch("algovault_bot.handlers.log_alert_event"):
        _tap(tmp_db, msg)
    assert _texts(msg) == [B10, adoption.FIRST_WATCH_NUDGE_TEXT]


# ── INDETERMINATE — the existing retry text; nothing changes ──────────────


def test_INDETERMINATE_answers_the_retry_text_and_links_nothing(tmp_db: Database) -> None:
    msg = _Msg(f"/start {TOKEN}")
    _tap(tmp_db, msg, result=UNKNOWN)
    assert msg.deleted
    assert _texts(msg) == [RETRY]
    assert _linked(tmp_db) == (None, None)


# ── (a) — a group burns the token, links nothing, answers B8 ──────────────
#
# Every group below gets its `subscribers` row FIRST. `link_subscriber` is a bare UPDATE, so a
# link written for a chat with no row lands nowhere and "never links" could not fail (review 1,
# finding 1). In production any group that ever ran /start has a row — handle_start upserts it.


def _seed_group(db: Database, chat_id: int) -> None:
    db.upsert_subscriber(chat_id, None, None)
    assert db.get_subscriber(chat_id) is not None, "the row a link would land in"


@pytest.mark.parametrize("chat_type", [GROUP, SUPERGROUP])
def test_a_group_burns_the_token_and_never_links(tmp_db: Database, chat_type: str) -> None:
    _seed_group(tmp_db, -42)
    msg = _Msg(f"/start {TOKEN}", chat_id=-42, chat_type=chat_type)
    seen: dict[str, Any] = {}

    def redeem(token: str) -> signin_token.Redemption:
        seen.update(token=token, deleted_first=msg.deleted)
        return OK  # a live key comes back — and is dropped

    t = _tap(tmp_db, msg, result=redeem)
    assert seen == {"token": TOKEN, "deleted_first": False}, "burned, then refused"
    assert t.redeem.call_count == 1
    assert msg.deleted
    assert _texts(msg) == [B8]
    assert msg.replies[0][2].get("do_quote") is False
    (button,) = [b for row in msg.replies[0][1].inline_keyboard for b in row]
    assert (button.text, button.url) == (
        "Open private chat", "https://t.me/algovaultofficialbot?start=signin"
    )
    assert _linked(tmp_db, -42) == (None, None)
    assert not t.read_state.called, "no plan is read for a group"


def test_a_group_whose_burn_fails_is_still_refused(tmp_db: Database) -> None:
    _seed_group(tmp_db, -43)
    msg = _Msg(f"/start {TOKEN}", chat_id=-43, chat_type=GROUP, delete_fails=True)
    t = _tap(tmp_db, msg, result=UNKNOWN)
    assert t.redeem.call_count == 1
    assert _texts(msg) == [B8]
    assert _linked(tmp_db, -43) == (None, None)


# ── what is NOT a token ────────────────────────────────────────────────────


@pytest.mark.parametrize("payload", [
    "tgl_",
    "tgl_3f9a0c7e5b1d2468ace0bd13579f2a6",
    "tgl_3f9a0c7e5b1d2468ace0bd13579f2a6c0",
    "tgl_3F9A0C7E5B1D2468ACE0BD13579F2A6C",
    "tgl_3f9a0c7e5b1d2468ace0bd13579f2a6g",
    f"{TOKEN}-src_x",
    "TGL_3f9a0c7e5b1d2468ace0bd13579f2a6c",
], ids=["empty", "31_hex", "33_hex", "uppercase", "not_hex", "with_source", "prefix_case"])
def test_other_tgl_text_gets_the_plain_welcome(tmp_db: Database, payload: str) -> None:
    plain = _Msg("/start", chat_id=77)
    _run(_start(tmp_db)(_update(plain), SimpleNamespace(args=[], user_data={})))
    msg = _Msg(f"/start {payload}", chat_id=78)
    t = _tap(tmp_db, msg, payload=payload)
    assert not t.redeem.called, "only a well-formed token is ever redeemed"
    assert not msg.deleted
    assert _texts(msg) == _texts(plain)


# ── the attempt limit is not the token path's ──────────────────────────────


def test_the_token_path_ignores_the_attempt_limit(tmp_db: Database) -> None:
    for _ in range(signin.MAX_FAILURES):
        signin.LIMITER.record_failure(42)
    msg = _Msg(f"/start {TOKEN}")
    _tap(tmp_db, msg)
    assert _texts(msg) == [B10]


def test_an_INVALID_token_is_never_counted_as_an_attempt(tmp_db: Database) -> None:
    for _ in range(signin.MAX_FAILURES + 1):
        _tap(tmp_db, _Msg(f"/start {TOKEN}"), result=NOT_REDEEMABLE)
    assert not signin.LIMITER.blocked(42)


# ── after the token is taken, a failure ends the update and echoes nothing ─


def test_a_failed_confirmation_ends_the_update(
    tmp_db: Database, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO")
    msg = _Msg(f"/start {TOKEN}", reply_raises=TimedOut("simulated sendMessage timeout"))
    t = _tap(tmp_db, msg)
    assert t.stopped, "the update must end here even when the reply raises"
    assert msg.deleted and not msg.replies
    assert _linked(tmp_db) == (LIVE_KEY, "starter"), "the link landed before the send failed"
    rendered = [caplog.handler.format(r) for r in caplog.records]
    assert any("signin_token_failed" in line for line in rendered), "the failure is logged"
    assert any("TimedOut" in line for line in rendered), "the traceback is kept for forensics"
    assert all(TOKEN not in line and LIVE_KEY not in line for line in rendered)


def test_a_database_failure_before_the_redeem_leaves_the_token_unspent(tmp_db: Database) -> None:
    """The chat is recorded BEFORE the token is spent: a lock there costs a retry, not the token."""
    msg = _Msg(f"/start {TOKEN}")
    with patch.object(Database, "upsert_subscriber",
                      side_effect=sqlite3.OperationalError("database is locked")):
        t = _tap(tmp_db, msg)
    assert t.stopped
    assert not t.redeem.called, "the token was never spent"
    assert not msg.replies


def test_every_private_arm_records_the_chat(tmp_db: Database) -> None:
    for chat_id, result in ((91, OK), (92, NOT_REDEEMABLE), (93, UNKNOWN)):
        _tap(tmp_db, _Msg(f"/start {TOKEN}", chat_id=chat_id), result=result)
        assert tmp_db.get_subscriber(chat_id) is not None, chat_id


def test_a_failure_inside_the_link_ends_the_update(
    tmp_db: Database, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO")
    msg = _Msg(f"/start {TOKEN}")
    with patch.object(Database, "link_subscriber",
                      side_effect=sqlite3.OperationalError("database is locked")):
        t = _tap(tmp_db, msg)
    assert t.stopped
    assert msg.deleted and not msg.replies
    assert _linked(tmp_db) == (None, None)
    rendered = [caplog.handler.format(r) for r in caplog.records]
    assert all(TOKEN not in line and LIVE_KEY not in line for line in rendered)


# ── review 1 finding 2 — a sign-in with a NEW key starts a new lapse record ─
#
# The token arm links a key in its first minute, by design (R1.3: never validate-key), and the
# drain's next validate-key can read that key as a determined INVALID through Stripe's search
# lag. A streak describes the key it measured: if the OLD key's counters survived the link, that
# one INVALID would tear the new paid link down and send the downgrade notice.


def _drain_once(db: Database, checks: dict[str, KeyCheck]) -> tuple[dict[str, int], Any]:
    """One entitlement-drain pass, the validator scripted per API key. Hermetic: no network."""
    with patch.object(entitlement_drain, "validate_api_key", side_effect=lambda k: checks[k]), \
         patch.object(entitlement_drain, "read_state", return_value=None), \
         patch.object(entitlement_drain, "consume", return_value=None), \
         patch.object(entitlement_drain, "fetch_ladder", return_value=None), \
         patch.object(entitlement_drain, "_send_downgrade_notice", return_value=True) as notice:
        counts = entitlement_drain.drain_entitlement_debits(db.path)
    return counts, notice


def test_a_token_sign_in_with_a_new_key_starts_a_new_lapse_record(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(entitlement_drain.WALL_FOLLOWUPS_FLAG, raising=False)
    # Chat 42 held a cancelled key ONE observation from teardown: 23 of 24, past the 72 h grace.
    tmp_db.upsert_subscriber(42, "tester", "en")
    tmp_db.link_subscriber(42, OLD_KEY, "starter")
    since = (datetime.now(timezone.utc) - LINK_INVALID_GRACE - timedelta(hours=8)).strftime(
        "%Y-%m-%d %H:%M:%S"
    )
    with tmp_db._cursor() as cur:
        cur.execute(
            "UPDATE subscribers SET link_invalid_streak = ?, link_invalid_since = ? "
            "WHERE chat_id = 42",
            (MIN_INVALID_OBSERVATIONS - 1, since),
        )
    # A peer that validates in the same pass, so the INVALID below is corroborated.
    tmp_db.upsert_subscriber(43, "peer", "en")
    tmp_db.link_subscriber(43, PEER_KEY, "starter")

    msg = _Msg(f"/start {TOKEN}")
    _tap(tmp_db, msg)  # the re-subscription's NEW key
    assert _texts(msg) == [B10]
    row = tmp_db.get_subscriber(42)
    assert row["linked_api_key"] == LIVE_KEY
    assert (row["link_invalid_streak"], row["link_invalid_since"]) == (0, None), \
        "the old key's lapse record did not carry over to the new key"

    invalid = KeyCheck(status="INVALID", tier=None, customer_id=None,
                       reason="no_active_subscription")
    valid = KeyCheck(status="VALID", tier="starter", customer_id="cus_peer", reason="ok")
    counts, notice = _drain_once(tmp_db, {LIVE_KEY: invalid, PEER_KEY: valid})
    assert counts["key_invalid"] == 1, "the first-minute INVALID was observed, corroborated"
    assert counts["downgraded"] == 0
    assert not notice.called, "no downgrade notice"
    row = tmp_db.get_subscriber(42)
    assert (row["linked_api_key"], row["link_invalid_streak"]) == (LIVE_KEY, 1)


# ── never log the token or the key; no message carries either ─────────────


def test_no_log_line_or_message_carries_the_token_or_the_key(
    tmp_db: Database, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("DEBUG")
    msgs = [_Msg(f"/start {TOKEN}", chat_id=81)]
    _tap(tmp_db, msgs[-1])
    tmp_db.upsert_subscriber(82, "tester", "en")
    tmp_db.link_subscriber(82, LIVE_KEY, "starter")
    msgs.append(_Msg(f"/start {TOKEN}", chat_id=82))
    _tap(tmp_db, msgs[-1], result=NOT_REDEEMABLE)
    msgs.append(_Msg(f"/start {TOKEN}", chat_id=83))
    _tap(tmp_db, msgs[-1], result=NOT_REDEEMABLE)
    msgs.append(_Msg(f"/start {TOKEN}", chat_id=84))
    _tap(tmp_db, msgs[-1], result=UNKNOWN)
    _seed_group(tmp_db, -85)
    msgs.append(_Msg(f"/start {TOKEN}", chat_id=-85, chat_type=GROUP))
    _tap(tmp_db, msgs[-1])
    assert _linked(tmp_db, -85) == (None, None), "the group's burned key is dropped"
    assert caplog.records, "the arms log their events"
    rendered = [caplog.handler.format(r) for r in caplog.records]
    for secret in (TOKEN, LIVE_KEY, EMAIL):
        assert all(secret not in line for line in rendered), secret
    sent = [text for m in msgs for text in _texts(m)]
    assert sent == [B10, B3_AGAIN, B2, RETRY, B8], "every arm ran"
    assert all(TOKEN not in s and LIVE_KEY not in s for s in sent)


# ── real PTB dispatch, the watch wizard parked at W_COIN ───────────────────


def _offline_app() -> Any:
    """A real Application that never talks to Telegram. A CommandHandler reads the bot's username
    (for `/cmd@bot`), which `get_me()` would normally fill — set it by hand instead."""
    app = ApplicationBuilder().token("123456:TESTTOKEN").build()
    app._initialized = True
    app.bot._bot_user = User(id=7, first_name="bot", is_bot=True, username="algovaultofficialbot")
    return app


@pytest.mark.parametrize("fail_confirmation", [False, True], ids=["ok", "reply_raises"])
def test_real_dispatch_signs_in_with_the_wizard_parked_and_never_echoes(
    tmp_db: Database, fail_confirmation: bool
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
         patch("algovault_bot.signin_token.redeem", return_value=OK) as redeem, \
         patch("algovault_bot.signin.read_state", return_value=STATE):
        msg = Message(
            message_id=2,
            date=datetime.now(timezone.utc),
            chat=Chat(id=42, type=PRIVATE),
            from_user=User(id=42, first_name="t", is_bot=False),
            text=f"/start {TOKEN}",
            entities=(MessageEntity(type=MessageEntity.BOT_COMMAND, offset=0, length=6),),
        )
        msg.set_bot(app.bot)
        _run(app.process_update(Update(update_id=1, message=msg)))

    assert redeem.call_args.args == (TOKEN,)
    assert not any(TOKEN in s or LIVE_KEY in s for s in sent), f"echoed: {sent}"
    assert _linked(tmp_db) == (LIVE_KEY, "starter")
    assert wizard_conv._conversations.get((42, 42)) == wizard.W_COIN, "the wizard never saw it"
    assert sent == ([] if fail_confirmation else [B10])
