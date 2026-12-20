"""TG-STOP-PAUSE-W1 — `/stop` pauses every message the bot sends on its own.

CH1: every PUSH lane is driven here through its REAL code down to a recording `Bot`, with only
the network faked. For each lane a paused chat gets ZERO Telegram calls and none of the writes a
delivery makes (`alerts_fired`, quota metering, `quota_notices_fired` + the wall stamp,
`notice_ledger` 'sent', `bot_blocked_at`), and after resume the same lane delivers.

Each lane has at least one path on which `outbound`'s pause check is the ONLY guard — the cohort
filters and the per-tick skip are savings, never the property. Removing that check turns every
lane's test below red (the CH1 mutation proof, recorded in the wave's evidence file).

Fixture chat ids are small on purpose: this repo is public, and the chat-id gate refuses bare
8–16 digit literals.
"""
from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from algovault_bot import alert_engine, broadcast, dispatch_schedule, mcp_client, outbound, quota
from algovault_bot.alert_engine import WatchRow, process_one_row
from algovault_bot.db import Database
from algovault_bot.quota import FREE_TIER_MONTHLY_QUOTA, get_quota_state
from algovault_bot.validators import TF_SECONDS

PAUSED_AT = "2026-12-20 06:00:00"


class RecordingBot:
    """A `telegram.Bot` stand-in that records every send it is handed."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def send_message(self, **kwargs: Any) -> object:
        self.calls.append(("send_message", kwargs))
        return object()

    async def send_photo(self, **kwargs: Any) -> object:
        self.calls.append(("send_photo", kwargs))
        return object()

    def to(self, chat_id: int) -> list[tuple[str, dict[str, Any]]]:
        return [c for c in self.calls if c[1].get("chat_id") == chat_id]


class _Mcp:
    """Sync `call_tool` stub, one response per tool name."""

    def __init__(self, responses: dict[str, dict[str, Any]]) -> None:
        self._responses = responses

    def __enter__(self) -> "_Mcp":
        return self

    def __exit__(self, *_a: Any) -> None:
        return None

    def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        return self._responses[name]


BUY = {"get_trade_call": {"call": "BUY", "confidence": 78, "price": 723.58}}
REGIME = {"get_market_regime": {"regime": "TRENDING_UP", "confidence": 70}}


# ── the writes a delivery makes, read straight from the tables ────────────────────────────


def _count(db: Database, sql: str, *args: Any) -> int:
    with db._cursor() as cur:
        return int(cur.execute(sql, args).fetchone()[0])


def _delivery_writes(db: Database, chat_id: int) -> dict[str, Any]:
    sub = db.get_subscriber(chat_id)
    return {
        "alerts_fired": _count(db, "SELECT COUNT(*) FROM alerts_fired WHERE chat_id = ?", chat_id),
        "quota_used": get_quota_state(db, chat_id).used,
        "quota_notices_fired": _count(
            db, "SELECT COUNT(*) FROM quota_notices_fired WHERE chat_id = ?", chat_id
        ),
        "wall_stamp": sub["quota_100_last_fired_at"] if sub is not None else None,
        "notice_sent": _count(
            db, "SELECT COUNT(*) FROM notice_ledger WHERE chat_id = ? AND status = 'sent'", chat_id
        ),
        "bot_blocked_at": sub["bot_blocked_at"] if sub is not None else None,
    }


def _paused(db: Database, chat_id: int) -> None:
    db.upsert_subscriber(chat_id, "u", "en")
    assert db.pause_chat(chat_id, PAUSED_AT) is True


def _wall(db: Database, chat_id: int) -> None:
    """A free chat walled on the monthly meter, not yet told."""
    with db._cursor() as cur:
        cur.execute(
            "UPDATE subscribers SET alert_count = ?, alerts_window_start = ? WHERE chat_id = ?",
            (FREE_TIER_MONTHLY_QUOTA, datetime.now(timezone.utc).isoformat(), chat_id),
        )


def _calls_row(chat_id: int) -> WatchRow:
    return WatchRow(
        chat_id=chat_id, coin="ETH", timeframe="1h", exchange="BINANCE",
        alert_type="calls", regime_last_seen=None, last_verdict=None, last_verdict_streak=0,
    )


def _regime_row(chat_id: int) -> WatchRow:
    """Primed so ONE matching read crosses the streak>=2 flap gate and fires."""
    return WatchRow(
        chat_id=chat_id, coin="BTC", timeframe="4h", exchange="BINANCE",
        alert_type="regime", regime_last_seen=None, last_verdict="TRENDING_UP",
        last_verdict_streak=1,
    )


# ── the pause column and its helpers ─────────────────────────────────────────────────────


def test_pause_and_resume_report_the_transition_and_keep_every_watch(tmp_db: Database) -> None:
    tmp_db.upsert_subscriber(11, "u", "en")
    tmp_db.add_watch(11, "BTC", "4h", "BINANCE", "calls")
    tmp_db.add_scan_watch(11, 20, "15m", "BINANCE", "1h")
    assert tmp_db.is_paused(11) is False

    assert tmp_db.pause_chat(11, PAUSED_AT) is True
    assert tmp_db.pause_chat(11, PAUSED_AT) is False, "already paused"
    assert tmp_db.is_paused(11) is True
    assert tmp_db.count_paused_subscribers() == 1
    assert tmp_db.count_watches(11) == 1 and tmp_db.count_scan_watches(11) == 1

    assert tmp_db.resume_chat(11) is True
    assert tmp_db.resume_chat(11) is False, "a stale resume changes nothing"
    assert tmp_db.is_paused(11) is False
    assert tmp_db.count_paused_subscribers() == 0
    assert tmp_db.count_watches(11) == 1 and tmp_db.count_scan_watches(11) == 1


def test_a_chat_with_no_row_is_neither_paused_nor_pausable(tmp_db: Database) -> None:
    assert tmp_db.is_paused(12) is False
    assert tmp_db.pause_chat(12, PAUSED_AT) is False


def test_the_migration_is_idempotent_on_reopen(tmp_db: Database) -> None:
    _paused(tmp_db, 13)
    again = Database(tmp_db.path)  # re-runs every migration, PAUSE_MIGRATIONS included
    assert again.is_paused(13) is True


# ── the seam itself ──────────────────────────────────────────────────────────────────────


async def test_the_seam_refuses_a_paused_chat_and_logs_once(
    tmp_db: Database, caplog: pytest.LogCaptureFixture
) -> None:
    _paused(tmp_db, 21)
    bot = RecordingBot()
    with caplog.at_level(logging.INFO, logger="algovault_bot.outbound"):
        ok = await outbound.push_message(bot, tmp_db, 21, text="x")  # type: ignore[arg-type]
    assert ok is False and bot.calls == []
    (line,) = [json.loads(r.getMessage()) for r in caplog.records]
    assert line == {"event": "push_refused", "reason": "paused", "chat_id": 21, "method": "send_message"}


async def test_the_seam_passes_kwargs_through_untouched(tmp_db: Database) -> None:
    tmp_db.upsert_subscriber(22, "u", "en")
    bot = RecordingBot()
    assert await outbound.push_photo(bot, tmp_db, 22, photo=b"png", caption="c", reply_markup=None)  # type: ignore[arg-type]
    assert bot.calls == [("send_photo", {"chat_id": 22, "photo": b"png", "caption": "c", "reply_markup": None})]


async def test_the_seam_fails_closed_without_a_readable_pause(tmp_db: Database) -> None:
    bot = RecordingBot()
    assert await outbound.push_message(bot, None, 23, text="x") is False  # type: ignore[arg-type]

    class _Broken:
        def is_paused(self, _cid: int) -> bool:
            raise sqlite3.OperationalError("no such column: paused_at")

    assert await outbound.push_message(bot, _Broken(), 23, text="x") is False  # type: ignore[arg-type]
    assert bot.calls == []
    # …and the per-tick skip helper never SKIPS on doubt: the seam still decides.
    assert outbound.is_paused(_Broken(), 23) is False  # type: ignore[arg-type]


async def test_telegram_errors_still_reach_the_callers_handling(tmp_db: Database) -> None:
    """The seam decides, it does not swallow: an unpaused chat's Forbidden still marks it blocked
    through `_push`'s existing handling."""
    from telegram.error import Forbidden

    tmp_db.upsert_subscriber(24, "u", "en")

    class _BlockedBot(RecordingBot):
        async def send_message(self, **kwargs: Any) -> object:
            raise Forbidden("Forbidden: bot was blocked by the user")

    assert await alert_engine._push(_BlockedBot(), 24, "x", db=tmp_db) is False  # type: ignore[arg-type]
    assert tmp_db.get_subscriber(24)["bot_blocked_at"] is not None


# ── lane 1: watch trade call (alert_engine.process_one_row → _push_photo) ─────────────────


async def test_lane_watch_trade_call(tmp_db: Database) -> None:
    _paused(tmp_db, 31)
    bot = RecordingBot()
    before = _delivery_writes(tmp_db, 31)

    await process_one_row(bot, _Mcp(BUY), tmp_db, _calls_row(31))  # type: ignore[arg-type]
    assert bot.calls == []
    assert _delivery_writes(tmp_db, 31) == before

    assert tmp_db.resume_chat(31) is True
    await process_one_row(bot, _Mcp(BUY), tmp_db, _calls_row(31))  # type: ignore[arg-type]
    assert [m for m, _ in bot.calls] == ["send_photo"]
    assert _delivery_writes(tmp_db, 31)["alerts_fired"] == 1


# ── lane 2: regime shift (process_one_row → _push) ───────────────────────────────────────


async def test_lane_regime_shift(tmp_db: Database) -> None:
    _paused(tmp_db, 32)
    bot = RecordingBot()
    before = _delivery_writes(tmp_db, 32)

    await process_one_row(bot, _Mcp(REGIME), tmp_db, _regime_row(32))  # type: ignore[arg-type]
    assert bot.calls == []
    assert _delivery_writes(tmp_db, 32) == before

    tmp_db.resume_chat(32)
    await process_one_row(bot, _Mcp(REGIME), tmp_db, _regime_row(32))  # type: ignore[arg-type]
    assert [m for m, _ in bot.calls] == ["send_message"]
    assert _delivery_writes(tmp_db, 32)["alerts_fired"] == 1


# ── lane 3: the wall notice (quota.refuse_and_notify → alert_engine._sender → _push) ───────


async def test_lane_wall_notice_in_row(tmp_db: Database) -> None:
    """The in-row refusal: a walled chat's BUY call. Only the seam stands between it and a send."""
    _paused(tmp_db, 33)
    _wall(tmp_db, 33)
    bot = RecordingBot()
    before = _delivery_writes(tmp_db, 33)

    await process_one_row(bot, _Mcp(BUY), tmp_db, _calls_row(33))  # type: ignore[arg-type]
    assert bot.calls == []
    assert _delivery_writes(tmp_db, 33) == before, "a refused notice must stay un-stamped"

    tmp_db.resume_chat(33)
    await process_one_row(bot, _Mcp(BUY), tmp_db, _calls_row(33))  # type: ignore[arg-type]
    assert [m for m, _ in bot.calls] == ["send_message"], "the wall is told once, after resume"
    after = _delivery_writes(tmp_db, 33)
    assert after["quota_notices_fired"] == 1 and after["wall_stamp"] is not None


# ── lane 4: scan digest (process_scan_digests → _push) ───────────────────────────────────

SCAN = {
    "scan_trade_calls": {
        "scanned": 20, "eligible_non_hold": 1, "holds": 0, "errors": 0, "partial": False,
        "calls": [{"coin": "BTC", "timeframe": "15m", "exchange": "BINANCE", "call": "BUY",
                   "confidence": 80, "regime": "TRENDING_UP"}],
    }
}
SCAN_BUCKET = int(datetime(2026, 12, 20, 6, 0, tzinfo=timezone.utc).timestamp())


async def test_lane_scan_digest(tmp_db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    _paused(tmp_db, 34)
    tmp_db.add_scan_watch(34, 20, "15m", "BINANCE", "1h")
    bot = RecordingBot()
    monkeypatch.setattr(alert_engine, "McpClient", lambda _cfg: _Mcp(SCAN))
    monkeypatch.setattr(alert_engine, "Bot", lambda token: bot)
    before = _delivery_writes(tmp_db, 34)

    c1 = await alert_engine.process_scan_digests("tok", tmp_db.path, "u", "k", now_epoch=SCAN_BUCKET)
    assert c1["scan_due"] == 1 and c1["scan_fired"] == 0
    assert bot.calls == []
    assert _delivery_writes(tmp_db, 34) == before

    tmp_db.resume_chat(34)
    c2 = await alert_engine.process_scan_digests(
        "tok", tmp_db.path, "u", "k", now_epoch=SCAN_BUCKET + 900
    )
    assert c2["scan_fired"] == 1, "the NEXT bucket's digest, read fresh — not the skipped one"
    assert [m for m, _ in bot.calls] == ["send_message"]


# ── the dispatcher keeps servicing a paused chat's rows ───────────────────────────────────

BAR = int(datetime(2026, 12, 20, 4, 0, tzinfo=timezone.utc).timestamp())


def _iso(epoch: int) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


async def _tick(db: Database, monkeypatch: pytest.MonkeyPatch, bot: RecordingBot, mcp: _Mcp) -> None:
    monkeypatch.setenv(dispatch_schedule.ENV_OFFSET_PCT, "0")
    monkeypatch.setenv(dispatch_schedule.ENV_CLOSE_GRACE_MIN, "0")
    monkeypatch.setenv(dispatch_schedule.ENV_JITTER_WINDOW_MIN, "1")
    monkeypatch.setattr(mcp_client, "McpClient", lambda _cfg: mcp)
    monkeypatch.setattr(alert_engine, "Bot", lambda token: bot)
    monkeypatch.setattr(alert_engine.time, "time", lambda: float(BAR + 10))
    await alert_engine.run_cycle("tok", db.path, "http://x/mcp", "key")


def _seed_due(db: Database, chat_id: int) -> None:
    db.add_watch(chat_id, "ETH", "4h", "BINANCE", "calls")
    with db._cursor() as cur:
        cur.execute(
            "UPDATE watchlists SET last_fetched_at = ? WHERE chat_id = ?",
            (_iso(BAR - TF_SECONDS["4h"] + 12), chat_id),
        )


def _dispositions(db: Database, chat_id: int) -> list[str]:
    with db._cursor() as cur:
        return [
            r[0] for r in cur.execute(
                "SELECT disposition FROM dispatch_ledger WHERE chat_id = ?", (chat_id,)
            )
        ]


async def test_a_paused_row_is_serviced_with_one_disposition_and_no_send(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`dispatch_audit` calls a due row with no ledger event MISSED and pages. A paused chat's
    rows are therefore still fetched and serviced — exactly one disposition, the same as a
    running chat's — and only the push is refused."""
    _paused(tmp_db, 35)
    _seed_due(tmp_db, 35)
    tmp_db.upsert_subscriber(36, "u", "en")
    _seed_due(tmp_db, 36)
    bot = RecordingBot()

    await _tick(tmp_db, monkeypatch, bot, _Mcp(BUY))

    assert _dispositions(tmp_db, 35) == ["serviced"] == _dispositions(tmp_db, 36)
    assert [c[1]["chat_id"] for c in bot.calls] == [36]
    assert _delivery_writes(tmp_db, 35)["alerts_fired"] == 0


async def test_run_cycle_does_not_retry_a_paused_walled_chats_notice_every_tick(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A walled owner's notice is refused at the seam and so never stamped, which would make the
    per-tick announcement loop compose and refuse it on every tick. That loop skips paused chats
    (as the 1.2 rule asks); the running walled control is still announced."""
    _paused(tmp_db, 37)
    _wall(tmp_db, 37)
    _seed_due(tmp_db, 37)
    tmp_db.upsert_subscriber(38, "u", "en")
    _wall(tmp_db, 38)
    _seed_due(tmp_db, 38)
    told: list[int] = []
    real = alert_engine.refuse_and_notify

    async def spy(db: Database, chat_id: int, *a: Any, **k: Any) -> bool:
        told.append(chat_id)
        return await real(db, chat_id, *a, **k)

    monkeypatch.setattr(alert_engine, "refuse_and_notify", spy)
    bot = RecordingBot()
    await _tick(tmp_db, monkeypatch, bot, _Mcp(BUY))

    assert 37 not in told and 38 in told
    assert [c[1]["chat_id"] for c in bot.calls] == [38]
    assert _delivery_writes(tmp_db, 37)["wall_stamp"] is None


# ── lane 5: broadcasts (daily digest, scan showcase → send_broadcast_async) ───────────────


async def test_lane_broadcast(tmp_db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    _paused(tmp_db, 41)
    tmp_db.upsert_subscriber(42, "u", "en")
    bot = RecordingBot()

    dry = await broadcast.send_broadcast_async(bot, tmp_db, "hi", "t_pause_dry", dry_run=True)  # type: ignore[arg-type]
    assert dry["would_send"] == 1, "the cohort leaves a paused chat out, as it does a blocked one"

    # Paused AFTER the cohort read: the seam alone holds. Refused = skipped, no retry, no backoff.
    monkeypatch.setattr(broadcast, "_list_non_blocked_chat_ids", lambda _p: [41, 42])
    slept: list[float] = []

    async def _no_sleep(s: float) -> None:
        slept.append(s)

    monkeypatch.setattr(broadcast.asyncio, "sleep", _no_sleep)
    res = await broadcast.send_broadcast_async(bot, tmp_db, "hi", "t_pause")  # type: ignore[arg-type]
    assert (res["sent"], res["skipped"], res["failed"]) == (1, 1, 0)
    assert bot.to(41) == [] and len(bot.to(42)) == 1 and slept == []
    assert _delivery_writes(tmp_db, 41)["bot_blocked_at"] is None

    tmp_db.resume_chat(41)
    res2 = await broadcast.send_broadcast_async(bot, tmp_db, "hi again", "t_pause_2")  # type: ignore[arg-type]
    assert res2["sent"] == 2 and len(bot.to(41)) == 1


# ── lane 6: single DMs (sendDM → send_dm_async). Downgrade notice, wall follow-up, referral
#    notification, first-watch nudge and the scan-showcase operator preview all leave here. ──


@pytest.fixture()
def dm_bot(monkeypatch: pytest.MonkeyPatch) -> RecordingBot:
    bot = RecordingBot()
    monkeypatch.setenv("PUBLIC_BOT_TOKEN", "1:test")
    monkeypatch.setattr(broadcast, "Bot", lambda token: bot)
    return bot


def test_lane_single_dm(tmp_db: Database, dm_bot: RecordingBot) -> None:
    _paused(tmp_db, 51)
    assert broadcast.sendDM(51, "hello", db_path=tmp_db.path) is False
    assert dm_bot.calls == []
    assert _delivery_writes(tmp_db, 51)["bot_blocked_at"] is None

    tmp_db.resume_chat(51)
    assert broadcast.sendDM(51, "hello", db_path=tmp_db.path) is True
    assert len(dm_bot.to(51)) == 1


def test_lane_downgrade_notice(tmp_db: Database, dm_bot: RecordingBot) -> None:
    from algovault_bot import entitlement_drain

    _paused(tmp_db, 52)
    assert entitlement_drain._send_downgrade_notice(52, "en", tmp_db.path, tmp_db) is False
    assert dm_bot.calls == []

    tmp_db.resume_chat(52)
    assert entitlement_drain._send_downgrade_notice(52, "en", tmp_db.path, tmp_db) is True
    assert len(dm_bot.to(52)) == 1


NOW = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)


def test_lane_wall_followup(
    tmp_db: Database, dm_bot: RecordingBot, monkeypatch: pytest.MonkeyPatch
) -> None:
    from algovault_bot import entitlement_drain as ed

    monkeypatch.setenv(ed.WALL_FOLLOWUPS_FLAG, "1")
    monkeypatch.setattr(quota, "_now", lambda: NOW)
    _paused(tmp_db, 53)
    with tmp_db._cursor() as cur:
        cur.execute(
            "UPDATE subscribers SET alert_count = ?, alerts_window_start = ?, "
            "quota_100_last_fired_at = ? WHERE chat_id = ?",
            (FREE_TIER_MONTHLY_QUOTA, (NOW - timedelta(days=5)).isoformat(),
             (NOW - timedelta(days=4)).isoformat(), 53),
        )
    tmp_db.add_watch(53, "BTC", "1h", "BINANCE", "calls")

    counts, _ = ed.wall_followup_pass(tmp_db, tmp_db.path, now=NOW)
    assert counts["wall_followup_3d"] == 0
    assert dm_bot.calls == []
    assert _delivery_writes(tmp_db, 53)["notice_sent"] == 0

    tmp_db.resume_chat(53)
    counts, _ = ed.wall_followup_pass(tmp_db, tmp_db.path, now=NOW)
    assert counts["wall_followup_3d"] == 1 and len(dm_bot.to(53)) == 1


def test_lane_referral_notification(
    tmp_db: Database, dm_bot: RecordingBot, monkeypatch: pytest.MonkeyPatch
) -> None:
    from algovault_bot import referral_client, referral_drain

    _paused(tmp_db, 54)
    tmp_db.set_referral_code(54, "PAUSE54")
    marked: list[int] = []
    monkeypatch.setattr(
        referral_client, "get_notifications",
        lambda *a, **k: [{"id": 9, "code": "PAUSE54", "event": "friend_joined", "payload": {}}],
    )
    monkeypatch.setattr(referral_client, "mark_delivered", lambda nid: marked.append(nid))

    referral_drain.drain_referral_notifications(db_path=tmp_db.path)
    assert dm_bot.calls == [] and marked == []

    tmp_db.resume_chat(54)
    referral_drain.drain_referral_notifications(db_path=tmp_db.path)
    assert len(dm_bot.to(54)) == 1 and marked == [9]


def test_lane_first_watch_nudge(tmp_db: Database, dm_bot: RecordingBot) -> None:
    _paused(tmp_db, 55)
    tmp_db.upsert_subscriber(56, "u", "en")
    assert tmp_db.list_zero_engagement_unnudged() == [56], "the sweep leaves a paused chat out"
    # …and a paused chat that reached the send anyway is refused by the seam.
    assert broadcast.sendDM(55, "nudge", db_path=tmp_db.path) is False
    assert dm_bot.calls == []

    tmp_db.resume_chat(55)
    assert sorted(tmp_db.list_zero_engagement_unnudged()) == [55, 56]


def test_every_push_lane_reaches_telegram_only_through_the_seam() -> None:
    """The structural half of the property: the source has exactly three push call sites and
    each routes through `outbound`. `scripts/check-push-seam.py` enforces the rest by AST."""
    import inspect

    for fn in (alert_engine._push, alert_engine._push_photo, broadcast._send_with_retry):
        src = inspect.getsource(fn)
        assert "outbound.push_" in src, fn.__name__
        assert "bot.send_" not in src, fn.__name__

