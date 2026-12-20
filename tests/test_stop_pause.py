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
from pathlib import Path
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


# ── lane 7: wall follow-ups (entitlement_drain.wall_followup_pass). Ruling Q1: a paused chat is
#    never composed or pushed; a kind that comes due WHILE paused is recorded once as
#    'superseded' (its moment passed unsent), so it is never sent after resume; a kind that comes
#    due after resume sends as today. ─────────────────────────────────────────────────────────


@pytest.fixture()
def followups(
    tmp_db: Database, dm_bot: RecordingBot, monkeypatch: pytest.MonkeyPatch
) -> Any:
    """Run the pass at `NOW + days`, with quota's clock pinned to the same instant."""
    from algovault_bot import entitlement_drain as ed

    monkeypatch.setenv(ed.WALL_FOLLOWUPS_FLAG, "1")

    def run(days: float = 0.0, *, dry_run: bool = False) -> tuple[dict[str, int], list[Any]]:
        at = NOW + timedelta(days=days)
        monkeypatch.setattr(quota, "_now", lambda: at)
        return ed.wall_followup_pass(tmp_db, tmp_db.path, now=at, dry_run=dry_run)

    return run


def _walled_days_ago(db: Database, chat_id: int, days: float) -> None:
    """A free chat walled on the monthly meter `days` before NOW, with a watch to resume."""
    db.upsert_subscriber(chat_id, "u", "en")
    with db._cursor() as cur:
        cur.execute(
            "UPDATE subscribers SET alert_count = ?, alerts_window_start = ?, "
            "quota_100_last_fired_at = ? WHERE chat_id = ?",
            (FREE_TIER_MONTHLY_QUOTA, (NOW - timedelta(days=days + 1)).isoformat(),
             (NOW - timedelta(days=days)).isoformat(), chat_id),
        )
    db.add_watch(chat_id, "BTC", "1h", "BINANCE", "calls")


def _notices(db: Database, chat_id: int) -> dict[str, str]:
    with db._cursor() as cur:
        return {
            r[0]: r[1] for r in cur.execute(
                "SELECT kind, status FROM notice_ledger WHERE chat_id = ?", (chat_id,)
            )
        }


def test_lane_wall_followup_paused_across_the_3d_due_date(
    tmp_db: Database, dm_bot: RecordingBot, followups: Any
) -> None:
    """(a) paused across the 3d due date, then resumed → 3d never sent, 7d sent when due."""
    _walled_days_ago(tmp_db, 53, 4)
    assert tmp_db.pause_chat(53, PAUSED_AT)

    counts, table = followups(0)
    assert dm_bot.calls == []
    assert counts["wall_followup_paused"] == 1 and counts["wall_followup_3d"] == 0
    assert _notices(tmp_db, 53) == {"wall_followup_3d": "superseded"}
    assert table[0]["skip_reason"] == "paused" and table[0]["would_send"] is None

    counts, _ = followups(0.5)  # still paused: recorded ONCE, never again
    assert counts["wall_followup_paused"] == 0 and dm_bot.calls == []

    tmp_db.resume_chat(53)
    counts, _ = followups(1)  # resumed: the 3d moment passed unsent, nothing to send
    assert dm_bot.calls == [] and counts["wall_followup_3d"] == 0

    counts, _ = followups(4)  # day 8: the 7d touch came due AFTER resume → sent as today
    assert counts["wall_followup_7d"] == 1 and len(dm_bot.to(53)) == 1
    assert _notices(tmp_db, 53) == {
        "wall_followup_3d": "superseded", "wall_followup_7d": "sent",
    }


def test_lane_wall_followup_paused_across_both_due_dates(
    tmp_db: Database, dm_bot: RecordingBot, followups: Any
) -> None:
    """(b) paused across both → neither sent."""
    _walled_days_ago(tmp_db, 57, 4)
    tmp_db.pause_chat(57, PAUSED_AT)
    followups(0)
    counts, _ = followups(4)
    assert counts["wall_followup_paused"] == 1
    tmp_db.resume_chat(57)
    counts, _ = followups(5)
    assert dm_bot.calls == []
    assert counts["wall_followup_3d"] == counts["wall_followup_7d"] == 0
    assert _notices(tmp_db, 57) == {
        "wall_followup_3d": "superseded", "wall_followup_7d": "superseded",
    }


def test_lane_wall_followup_never_paused_is_unchanged(
    tmp_db: Database, dm_bot: RecordingBot, followups: Any
) -> None:
    """(c) never paused → unchanged."""
    _walled_days_ago(tmp_db, 58, 4)
    counts, _ = followups(0)
    assert counts["wall_followup_3d"] == 1 and counts["wall_followup_paused"] == 0
    counts, _ = followups(4)
    assert counts["wall_followup_7d"] == 1
    assert len(dm_bot.to(58)) == 2
    assert _notices(tmp_db, 58) == {"wall_followup_3d": "sent", "wall_followup_7d": "sent"}


def test_lane_wall_followup_dry_run_reports_the_pause_and_writes_nothing(
    tmp_db: Database, dm_bot: RecordingBot, followups: Any
) -> None:
    _walled_days_ago(tmp_db, 59, 4)
    tmp_db.pause_chat(59, PAUSED_AT)
    counts, table = followups(0, dry_run=True)
    assert table[0]["skip_reason"] == "paused" and table[0]["would_send"] is None
    assert _notices(tmp_db, 59) == {} and dm_bot.calls == []


def test_lane_wall_followup_seam_alone_holds_a_chat_paused_after_the_check(
    tmp_db: Database, dm_bot: RecordingBot, followups: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Paused between the pass's check and its send: the seam refuses, nothing is recorded."""
    _walled_days_ago(tmp_db, 60, 4)
    tmp_db.pause_chat(60, PAUSED_AT)
    monkeypatch.setattr(outbound, "is_paused", lambda _db, _cid: False)
    counts, _ = followups(0)
    assert dm_bot.calls == [] and counts["wall_followup_3d"] == 0
    assert _notices(tmp_db, 60) == {}


# ── lane 8: referral notifications (referral_drain). Ruling Q2: when EVERY chat mapped to the
#    code is readably paused, the notice is marked delivered without a send and counted
#    `skipped_paused`; a pause-read error keeps it pending; a mix keeps today's path. ────────


@pytest.fixture()
def referral(monkeypatch: pytest.MonkeyPatch) -> Any:
    from algovault_bot import referral_client, referral_drain

    state: dict[str, Any] = {"pending": [], "marked": []}
    monkeypatch.setattr(referral_client, "get_notifications", lambda *a, **k: list(state["pending"]))

    def _mark(nid: int) -> bool:
        state["marked"].append(nid)
        state["pending"] = [n for n in state["pending"] if n["id"] != nid]
        return True

    monkeypatch.setattr(referral_client, "mark_delivered", _mark)
    state["drain"] = referral_drain.drain_referral_notifications
    return state


def _notification(nid: int, code: str) -> dict[str, Any]:
    return {"id": nid, "code": code, "event": "friend_joined", "payload": {}}


def test_lane_referral_all_paused_is_consumed_unsent(
    tmp_db: Database, dm_bot: RecordingBot, referral: Any, caplog: pytest.LogCaptureFixture
) -> None:
    _paused(tmp_db, 54)
    tmp_db.set_referral_code(54, "PAUSE54")
    referral["pending"] = [_notification(9, "PAUSE54")]

    with caplog.at_level(logging.INFO, logger="algovault_bot.referral_drain"):
        res = referral["drain"](db_path=tmp_db.path)
    assert dm_bot.calls == [] and referral["marked"] == [9]
    assert res["skipped_paused"] == 1 and res["sent"] == 0 and res["failed"] == 0
    lines = [
        json.loads(r.getMessage()) for r in caplog.records
        if "referral_notification_skipped_paused" in r.getMessage()
    ]
    assert lines == [{"event": "referral_notification_skipped_paused", "id": 9, "chats": 1}]

    tmp_db.resume_chat(54)
    referral["drain"](db_path=tmp_db.path)
    assert dm_bot.calls == [], "nothing skipped while paused is sent later"

    referral["pending"] = [_notification(10, "PAUSE54")]  # a new event after resume
    res = referral["drain"](db_path=tmp_db.path)
    assert len(dm_bot.to(54)) == 1 and referral["marked"] == [9, 10] and res["sent"] == 1


def test_lane_referral_pause_read_error_keeps_it_pending(
    tmp_db: Database, dm_bot: RecordingBot, referral: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _paused(tmp_db, 73)
    tmp_db.set_referral_code(73, "PAUSE73")
    referral["pending"] = [_notification(11, "PAUSE73")]

    def _broken(self: Database, _cid: int) -> bool:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(Database, "is_paused", _broken)
    res = referral["drain"](db_path=tmp_db.path)
    assert dm_bot.calls == [] and referral["marked"] == [] and res["skipped_paused"] == 0


def test_lane_referral_mixed_paused_and_running_keeps_todays_path(
    tmp_db: Database, dm_bot: RecordingBot, referral: Any
) -> None:
    _paused(tmp_db, 74)
    tmp_db.upsert_subscriber(75, "u", "en")
    tmp_db.set_referral_code(74, "MIX74")
    tmp_db.set_referral_code(75, "MIX74")
    referral["pending"] = [_notification(12, "MIX74")]
    res = referral["drain"](db_path=tmp_db.path)
    assert dm_bot.to(74) == [] and len(dm_bot.to(75)) == 1
    assert referral["marked"] == [12] and res["sent"] == 1 and res["skipped_paused"] == 0
    # review 1 LOW 2: the paused chat is a pause, never a delivery failure
    assert res["failed"] == 0 and res["paused_chats"] == 1


def test_lane_referral_dry_run_marks_nothing(
    tmp_db: Database, dm_bot: RecordingBot, referral: Any
) -> None:
    _paused(tmp_db, 76)
    tmp_db.set_referral_code(76, "PAUSE76")
    referral["pending"] = [_notification(13, "PAUSE76")]
    res = referral["drain"](db_path=tmp_db.path, dry_run=True)
    assert referral["marked"] == [] and dm_bot.calls == [] and res["skipped_paused"] == 1


def test_lane_referral_seam_alone_holds_a_chat_paused_after_the_check(
    tmp_db: Database, dm_bot: RecordingBot, referral: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _paused(tmp_db, 77)
    tmp_db.set_referral_code(77, "PAUSE77")
    referral["pending"] = [_notification(14, "PAUSE77")]
    monkeypatch.setattr(outbound, "is_paused", lambda _db, _cid: False)
    referral["drain"](db_path=tmp_db.path)
    assert dm_bot.calls == [] and referral["marked"] == []


def test_a_chat_walled_while_paused_is_neither_walled_nor_silent(tmp_db: Database) -> None:
    """Review 1 MEDIUM 1. `walled_silent > 0` means a seam defect to the operator digest and the
    signal-MCP TG line. A chat walled while paused is never told by design, so it leaves the
    walled cohort where a blocked chat already does — and counts again once resumed."""
    from algovault_bot.quota import count_walled_now

    _paused(tmp_db, 78)
    _wall(tmp_db, 78)
    tmp_db.upsert_subscriber(79, "u", "en")
    _wall(tmp_db, 79)
    assert count_walled_now(tmp_db) == (1, 1, 0), "only the running walled chat counts"

    tmp_db.resume_chat(78)
    assert count_walled_now(tmp_db) == (2, 2, 0)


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



# ══ CH2 — the copy (approved 2026-12-20, `Prompt/ARC-TG-CHECK-copy-T2.md`), pinned byte-exact ══

from types import SimpleNamespace  # noqa: E402

from telegram import Message as TgMessage  # noqa: E402
from telegram.ext import CallbackQueryHandler, CommandHandler  # noqa: E402

from algovault_bot import handlers, keyboards, messages  # noqa: E402

COPY_STOP = (
    "⏸️ Paused. I won't message you on my own — no alerts, scan digests or notices — until you "
    "resume. Your watches are kept.\n\nTap Resume or send /start to turn messages back on."
)
COPY_ALREADY = "You're already paused. Tap Resume or send /start to turn messages back on."
COPY_RESUMED = "▶️ Resumed. Your alerts are back on.\n📋 See your picks → /list"
COPY_HELP_LINE = "⏸️ /stop    pause my messages (your watches stay) · /start resumes"


class _Msg:
    def __init__(self, chat_id: int) -> None:
        self.chat = SimpleNamespace(id=chat_id, type="private")
        self.text = ""
        self.replies: list[tuple[str, Any, dict[str, Any]]] = []

    async def reply_text(self, text: str, reply_markup: Any = None, **kw: Any) -> None:
        self.replies.append((text, reply_markup, kw))

    async def delete(self) -> None:
        return None


def _update(msg: _Msg) -> SimpleNamespace:
    return SimpleNamespace(
        message=msg, effective_chat=msg.chat, callback_query=None,
        effective_user=SimpleNamespace(username="tester", language_code="en"),
    )


class _App:
    def __init__(self) -> None:
        self.captured: list[Any] = []

    def add_handler(self, handler: Any, group: int = 0) -> None:
        self.captured.append(handler)


def _registered(db: Database) -> list[Any]:
    app = _App()
    handlers.register_handlers(app, db)  # type: ignore[arg-type]
    return app.captured


def _command(db: Database, name: str) -> Any:
    hits = [h for h in _registered(db) if isinstance(h, CommandHandler) and name in h.commands]
    assert len(hits) == 1, f"/{name} must be registered exactly once"
    return hits[0].callback


def _resume_handler(db: Database) -> CallbackQueryHandler:
    hits = [
        h for h in _registered(db)
        if isinstance(h, CallbackQueryHandler) and h.pattern is not None
        and h.pattern.match("pause:resume")
    ]
    assert len(hits) == 1, "exactly one handler routes pause:resume"
    return hits[0]


async def _say(db: Database, command: str, chat_id: int, args: list[str] | None = None) -> _Msg:
    msg = _Msg(chat_id)
    await _command(db, command)(_update(msg), SimpleNamespace(args=args or [], user_data={}))
    return msg


def _button(markup: Any) -> tuple[str, str]:
    (row,) = markup.inline_keyboard
    (btn,) = row
    return btn.text, btn.callback_data


def test_the_copy_constants_are_the_approved_bytes() -> None:
    assert messages.STOP_PAUSED == COPY_STOP
    assert messages.STOP_ALREADY_PAUSED == COPY_ALREADY
    assert messages.RESUMED == COPY_RESUMED
    assert messages.RESUME_BUTTON_LABEL == "▶️ Resume"
    assert messages.HELP_STOP_LINE == COPY_HELP_LINE


def test_the_menu_entry_and_its_position() -> None:
    names = [c.command for c in handlers.CURATED_COMMANDS]
    by_name = {c.command: c.description for c in handlers.CURATED_COMMANDS}
    assert by_name["stop"] == "Pause my messages (your watches stay)"
    assert names.index("stop") == names.index("unscanwatchall") + 1
    assert len(names) == 16 and len(set(names)) == 16


def test_the_resume_button_and_its_route() -> None:
    assert _button(keyboards.resume_kb()) == ("▶️ Resume", "pause:resume")
    assert keyboards.RESUME_CALLBACK == "pause:resume"
    assert len(keyboards.RESUME_CALLBACK.encode()) <= 64


def test_the_help_line_sits_under_manage_after_unscanwatchall() -> None:
    from algovault_bot.messages import help_message

    lines = help_message(200, 100).split("\n")
    i = lines.index(COPY_HELP_LINE)
    assert lines[i - 1].startswith("🧹 /unscanwatchall")
    assert lines.index("━━ Manage ━━") < i
    golden = (
        Path(__file__).resolve().parent / "fixtures" / "allowance_copy" / "help_200_100.golden.txt"
    ).read_text(encoding="utf-8")
    assert COPY_HELP_LINE + "\n" in golden


async def test_stop_pauses_with_the_approved_reply_and_keeps_watches(tmp_db: Database) -> None:
    tmp_db.upsert_subscriber(61, "u", "en")
    tmp_db.add_watch(61, "BTC", "4h", "BINANCE", "calls")
    msg = await _say(tmp_db, "stop", 61)
    ((text, markup, _kw),) = msg.replies
    assert text == COPY_STOP
    assert _button(markup) == ("▶️ Resume", "pause:resume")
    assert tmp_db.is_paused(61) and tmp_db.count_watches(61) == 1


async def test_stop_from_a_chat_with_no_row_creates_and_pauses_it(tmp_db: Database) -> None:
    msg = await _say(tmp_db, "stop", 62)
    assert msg.replies[0][0] == COPY_STOP and tmp_db.is_paused(62)


async def test_stop_while_paused_answers_already_paused(tmp_db: Database) -> None:
    _paused(tmp_db, 63)
    msg = await _say(tmp_db, "stop", 63)
    ((text, markup, _kw),) = msg.replies
    assert text == COPY_ALREADY
    assert _button(markup) == ("▶️ Resume", "pause:resume")


class _CbMessage(TgMessage):
    """A real `telegram.Message` subclass, so the handler's `isinstance(.., Message)` fallback
    is exercised for real."""

    def __init__(self, chat_id: int) -> None:
        super().__init__(
            message_id=1, date=datetime.now(timezone.utc),
            chat=SimpleNamespace(id=chat_id, type="private"),  # type: ignore[arg-type]
        )
        object.__setattr__(self, "replies", [])

    async def reply_text(self, text: str, reply_markup: Any = None, **kw: Any) -> None:  # type: ignore[override]
        self.replies.append(text)  # type: ignore[attr-defined]


class _Query:
    def __init__(self, chat_id: int, *, edit_fails: bool = False) -> None:
        self.data = "pause:resume"
        self.message = _CbMessage(chat_id)
        self.from_user = SimpleNamespace(id=chat_id)
        self.answered = False
        self.edits: list[str] = []
        self._edit_fails = edit_fails

    async def answer(self, *a: Any, **k: Any) -> None:
        self.answered = True

    async def edit_message_text(self, text: str, **kw: Any) -> None:
        if self._edit_fails:
            raise RuntimeError("Message can't be edited")
        self.edits.append(text)


async def _tap_resume(db: Database, chat_id: int, **kw: Any) -> _Query:
    q = _Query(chat_id, **kw)
    upd = SimpleNamespace(callback_query=q, effective_chat=q.message.chat, message=None)
    await _resume_handler(db).callback(upd, SimpleNamespace())
    return q


async def test_resume_tap_resumes_and_answers_the_resumed_text(tmp_db: Database) -> None:
    _paused(tmp_db, 64)
    q = await _tap_resume(tmp_db, 64)
    assert q.answered and q.edits == [COPY_RESUMED]
    assert tmp_db.is_paused(64) is False


async def test_a_stale_resume_tap_answers_the_resumed_text(tmp_db: Database) -> None:
    tmp_db.upsert_subscriber(65, "u", "en")
    q = await _tap_resume(tmp_db, 65)
    assert q.edits == [COPY_RESUMED] and tmp_db.is_paused(65) is False


async def test_an_uneditable_resume_message_still_gets_the_answer(tmp_db: Database) -> None:
    _paused(tmp_db, 66)
    q = await _tap_resume(tmp_db, 66, edit_fails=True)
    assert q.message.replies == [COPY_RESUMED]  # type: ignore[attr-defined]
    assert tmp_db.is_paused(66) is False


async def test_bare_start_while_paused_answers_resumed_instead_of_the_welcome(
    tmp_db: Database,
) -> None:
    _paused(tmp_db, 67)
    with tmp_db._cursor() as cur:
        cur.execute("UPDATE subscribers SET bot_blocked_at = '2026-12-01 00:00:00' WHERE chat_id = 67")
    msg = await _say(tmp_db, "start", 67)
    assert [r[0] for r in msg.replies] == [COPY_RESUMED]
    assert msg.replies[0][1] is None
    assert tmp_db.is_paused(67) is False
    assert tmp_db.get_subscriber(67)["bot_blocked_at"] is None, "/start still clears the block"


async def test_bare_start_from_a_running_chat_is_the_welcome_unchanged(tmp_db: Database) -> None:
    tmp_db.upsert_subscriber(68, "u", "en")
    msg = await _say(tmp_db, "start", 68)
    expected = handlers.handle_start(tmp_db, 68, "tester", "en")
    assert msg.replies[0][0] == expected and COPY_RESUMED not in expected
    assert msg.replies[0][1] is not None, "the welcome keeps its menu"


async def test_start_with_a_payload_while_paused_resumes_then_runs_the_payload_flow(
    tmp_db: Database,
) -> None:
    # the sign-in payload: the prompt, as today — never the resumed text
    _paused(tmp_db, 69)
    msg = await _say(tmp_db, "start", 69, ["signin"])
    assert tmp_db.is_paused(69) is False
    assert msg.replies and msg.replies[0][0].startswith(messages.SIGNIN_PROMPT_FIRST_LINE)
    assert all(r[0] != COPY_RESUMED for r in msg.replies)

    # a source-only payload: the welcome, as today, and the source recorded
    _paused(tmp_db, 70)
    msg = await _say(tmp_db, "start", 70, ["src_devto"])
    assert tmp_db.is_paused(70) is False
    assert msg.replies[0][0] == handlers.handle_start(tmp_db, 70, "tester", "en")
    assert tmp_db.get_acquisition_source(70) == "devto"
