"""TG-CHECK-W1 — `/check`, the pre-trade check in the chat.

Each IC test pins one line of the instrument contract the 60-day read registered before this wave
(`audits/TG-CHECK-60D-preregistration.md` in the vault, § Instrument contract T3 must meet):

  IC1  `check` is an allowed `alerts_fired.source`
  IC2  each delivered answer leaves exactly one `check` row, written after Telegram accepted it
  IC3  no row for a failure, a timeout, the wall, a group refusal, or a refused delivery
  IC5  every picker link `/check` shows carries `utm_source=tg_bot` + `utm_campaign=tg_check`
  IC6  `tg_check` is named nowhere in `src/` but `/check`'s wall composer
  IC9  `/check` writes no column the arms read

Synthetic chat ids only, all under 8 digits (`check-chat-id-literals.py`).
"""
from __future__ import annotations

import asyncio
import inspect
import random
import re
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Final
from urllib.parse import parse_qs, urlsplit

import pytest
from telegram import InlineKeyboardMarkup, Message
from telegram.ext import CallbackQueryHandler

from algovault_bot import capabilities as cap
from algovault_bot import asset_universe, check, keyboards, quota
from algovault_bot.check import CheckCopy, CheckError, CheckRequest, CheckResult
from algovault_bot.db import ALLOWED_ALERT_SOURCES, Database
from algovault_bot.handlers import register_handlers
from algovault_bot.quota import FREE_TIER_MONTHLY_QUOTA, consume_quota, get_quota_state

REPO = Path(__file__).resolve().parent.parent
SRC = REPO / "src" / "algovault_bot"

#: One live answer (BTC long $1,000, 2026-12-20 08:50 UTC, through the Algovault connector),
#: trimmed to the fields the bot reads plus one it must ignore (`ledger`).
LIVE_ANSWER: dict[str, Any] = {
    "coin": "BTC", "side": "long", "size_usd": 1000, "hold_hours": 8, "timeframe": "4h",
    "decision": "GO",
    "reasons": [],
    "rules": [
        {"id": "noLiqBeforeStop", "source": "default", "limit": True, "value": None,
         "result": "not_evaluated", "detail": "Send leverage and stopPct to check this rule."},
        {"id": "maxFundingBps", "source": "default", "limit": 10, "value": 0.1587, "result": "pass",
         "detail": "Funding over the hold 0.1587 bps is below the limit of 10 bps."},
        {"id": "maxSizePctOf24hVolume", "source": "default", "limit": 0.1, "value": 0,
         "result": "pass",
         "detail": "The order is 0% of 24h volume, within the limit of 0.1% ($3,651,731 on OKX)."},
        {"id": "regimeCheck", "source": "default", "limit": True, "value": "RANGING",
         "result": "pass", "detail": "The 4h regime is RANGING at confidence 30."},
    ],
    "best_venue": {"exchange": "OKX", "est_cost_bps": 10.1587, "est_cost_usd": 1.02,
                   "capacity_usd": 3651731.04},
    "regime": {"label": "RANGING", "confidence": 30, "timeframe": "4h"},
    "calc": {"sigma_hold_pct": 1.223, "expected_move_pct": 0.9758, "round_trip_bps": 10.0215,
             "accuracy_needed_pct": 55.13},
    "venues": [
        {"exchange": "BINANCE", "est_cost_bps": 10.8849, "est_cost_usd": 1.09},
        {"exchange": "BYBIT", "est_cost_bps": 12, "est_cost_usd": 1.2},
        {"exchange": "OKX", "est_cost_bps": 10.1587, "est_cost_usd": 1.02},
        {"exchange": "BITGET", "est_cost_bps": 12.95, "est_cost_usd": 1.3},
    ],
    "ledger": {"id": "pcl_x"},
}

#: Placeholder words — the core takes its copy from the caller, and these tests assert metering,
#: not wording. The approved strings are pinned in the copy tests.
COPY = CheckCopy(
    checking=lambda req: f"checking {req.coin} {req.side}",
    answer=lambda req, res: (f"answer {res.decision}", None),
    numbers=lambda req, res: (f"numbers {res.decision}", None),
    failed="failed",
    unknown_coin=lambda req: (f"unknown {req.coin}", None),
)


@pytest.fixture(autouse=True)
def _fresh_check_state() -> None:
    check.reset_state()
    asset_universe._reset_cache_for_test()  # every test starts with a cold asset-universe cache


def _check_rows(db: Database, chat_id: int) -> int:
    with db._cursor() as cur:
        cur.execute(
            "SELECT COUNT(*) FROM alerts_fired WHERE chat_id=? AND source='check'", (chat_id,)
        )
        return int(cur.fetchone()[0])


def _all_check_rows(db: Database) -> int:
    with db._cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM alerts_fired WHERE source='check'")
        return int(cur.fetchone()[0])


class _Tool:
    """The MCP client stub `check._mcp_factory` hands out: a blocking `call_tool`."""

    def __init__(self, answer: Any = None, *, raises: Exception | None = None,
                 sleep_s: float = 0.0) -> None:
        self.answer = LIVE_ANSWER if answer is None else answer
        self.raises = raises
        self.sleep_s = sleep_s
        self.calls: list[tuple[str, dict]] = []

    def __call__(self) -> _Tool:  # the factory returns the stub itself
        return self

    def call_tool(self, name: str, arguments: dict) -> Any:
        self.calls.append((name, arguments))
        if self.sleep_s:
            time.sleep(self.sleep_s)
        if self.raises is not None:
            raise self.raises
        return self.answer


class _Screen:
    """The "Checking…" message: a `Message` stand-in that records each edit and, at that moment,
    how many `check` rows existed — so a test can prove the row came AFTER Telegram's accept."""

    def __init__(self, db: Database, chat_id: int, *, fail: bool = False) -> None:
        self.db, self.chat_id, self.fail = db, chat_id, fail
        self.edits: list[tuple[str, Any]] = []
        self.rows_at_edit: list[int] = []

    async def edit_text(self, text: str, reply_markup: Any = None, **_k: Any) -> None:
        self.rows_at_edit.append(_check_rows(self.db, self.chat_id))
        if self.fail:
            raise RuntimeError("Message to edit not found")
        self.edits.append((text, reply_markup))


class _Chat:
    """The user's own message, for the fallback reply."""

    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.replies: list[tuple[str, Any]] = []

    async def reply_text(self, text: str, reply_markup: Any = None, **_k: Any) -> None:
        if self.fail:
            raise RuntimeError("Forbidden: bot was blocked by the user")
        self.replies.append((text, reply_markup))


def _run(db: Database, chat_id: int, monkeypatch: pytest.MonkeyPatch, tool: _Tool,
         screen: _Screen | None = None, fallback: _Chat | None = None,
         req: CheckRequest | None = None) -> tuple[bool, _Screen]:
    monkeypatch.setattr(check, "_mcp_factory", tool)
    screen = screen or _Screen(db, chat_id)
    ok = asyncio.run(check.run_check(
        db, chat_id, req or CheckRequest("BTC", "long"), screen, COPY, fallback=fallback,  # type: ignore[arg-type]
    ))
    return ok, screen


# ── 2.1 — defaults, the timeout, the result model ──────────────────────────────


def test_the_defaults_are_1000_usd_and_the_tools_own_for_everything_else() -> None:
    assert check.DEFAULT_SIZE_USD == 1000
    assert CheckRequest("BTC", "long").tool_args() == {"coin": "BTC", "side": "long", "sizeUsd": 1000}
    # leverage and stop are sent only when the user set them; nothing else ever is
    assert CheckRequest("ETH", "short", 500, leverage=10, stop_pct=2).tool_args() == {
        "coin": "ETH", "side": "short", "sizeUsd": 500, "leverage": 10, "stopPct": 2,
    }


def test_the_call_is_pre_trade_check_through_call_tool_async(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[tuple[Any, str, dict]] = []
    real = check.call_tool_async

    async def _spy(mcp: Any, name: str, arguments: dict) -> Any:
        seen.append((mcp, name, arguments))
        return await real(mcp, name, arguments)

    monkeypatch.setattr(check, "call_tool_async", _spy)
    tool = _Tool()
    tmp_db.upsert_subscriber(4101, "u", "en")
    _run(tmp_db, 4101, monkeypatch, tool)
    assert [(n, a) for _, n, a in seen] == [("pre_trade_check", {"coin": "BTC", "side": "long", "sizeUsd": 1000})]
    assert tool.calls == [("pre_trade_check", {"coin": "BTC", "side": "long", "sizeUsd": 1000})]


def test_the_call_times_out_at_20_seconds(monkeypatch: pytest.MonkeyPatch) -> None:
    assert check.TIMEOUT_S == 20.0
    monkeypatch.setattr(check, "TIMEOUT_S", 0.05)
    monkeypatch.setattr(check, "_mcp_factory", _Tool(sleep_s=0.5))

    async def _timed() -> tuple[Any, float]:
        started = time.monotonic()
        outcome = await check.fetch_check(CheckRequest("BTC", "long"))
        return outcome, time.monotonic() - started

    # Timed inside the loop: `asyncio.run` itself joins the worker thread on exit, the bot's
    # long-lived loop does not.
    outcome, took = asyncio.run(_timed())
    assert outcome == CheckError("timeout")
    assert took < 0.4, "the timeout must not wait for the worker thread"


def test_the_result_model_takes_only_the_nine_fields() -> None:
    # 2.1's six, plus hold_hours, timeframe and regime (ruling Q3): copy v3 renders the hold and
    # the regime, and a sentence the tool may reword is no source. Venues still come only from
    # best_venue and venues.
    res = check.read_answer(LIVE_ANSWER)
    assert isinstance(res, CheckResult)
    assert {f for f in CheckResult.__dataclass_fields__} == {
        "decision", "reasons", "rules", "best_venue", "calc", "venues",
        "hold_hours", "timeframe", "regime",
    }
    assert (res.hold_hours, res.timeframe) == (8.0, "4h")
    assert res.regime == {"label": "RANGING", "confidence": 30, "timeframe": "4h"}
    assert res.decision == "GO"
    assert res.best_venue == LIVE_ANSWER["best_venue"]
    assert [v["exchange"] for v in res.venues] == ["BINANCE", "BYBIT", "OKX", "BITGET"]
    assert len(res.rules) == 4 and res.calc["accuracy_needed_pct"] == 55.13


@pytest.mark.parametrize("answer,code", [
    ({"error": "coin_not_listed", "code": "coin_not_listed", "coin": "DOGEE"}, "coin_not_listed"),
    ({"decision": "MAYBE"}, "malformed"),
    ({"_raw_text": "upstream exploded"}, "malformed"),
    ("not a dict", "malformed"),
])
def test_an_answer_without_a_decision_is_an_error_never_a_result(answer: Any, code: str) -> None:
    assert check.read_answer(answer) == CheckError(code)


# ── IC1 ─────────────────────────────────────────────────────────────────────────


def test_IC1_check_is_an_allowed_alert_source(tmp_db: Database) -> None:
    assert "check" in ALLOWED_ALERT_SOURCES
    assert check.ALERT_SOURCE == "check"
    tmp_db.upsert_subscriber(4102, "u", "en")
    tmp_db.record_alert_fired(4102, "call", "check")  # raised before this wave
    assert _check_rows(tmp_db, 4102) == 1


# ── IC2 — one row per delivered answer, after Telegram accepted it ────────────


def test_IC2_a_delivered_answer_leaves_exactly_one_check_row(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    tmp_db.upsert_subscriber(4103, "u", "en")
    ok, screen = _run(tmp_db, 4103, monkeypatch, _Tool())
    assert ok is True
    assert screen.edits == [("answer GO", None)]
    assert _check_rows(tmp_db, 4103) == 1
    assert screen.rows_at_edit == [0], "the row is written AFTER the edit was accepted"
    with tmp_db._cursor() as cur:
        cur.execute("SELECT kind FROM alerts_fired WHERE chat_id=4103")
        assert [r[0] for r in cur.fetchall()] == ["call"]  # inside CHECK (kind IN ('regime','call'))
    # and it is metered: one alert against the chat's allowance
    assert get_quota_state(tmp_db, 4103).used == 1


def test_IC2_two_delivered_answers_two_rows(tmp_db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    tmp_db.upsert_subscriber(4104, "u", "en")
    _run(tmp_db, 4104, monkeypatch, _Tool())
    _run(tmp_db, 4104, monkeypatch, _Tool())
    assert _check_rows(tmp_db, 4104) == 2


def test_IC2_an_edit_that_fails_but_a_send_that_lands_is_one_row(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    tmp_db.upsert_subscriber(4105, "u", "en")
    chat = _Chat()
    ok, _ = _run(tmp_db, 4105, monkeypatch, _Tool(), screen=_Screen(tmp_db, 4105, fail=True),
                 fallback=chat)
    assert ok is True and chat.replies == [("answer GO", None)]
    assert _check_rows(tmp_db, 4105) == 1


def test_IC2_the_row_goes_through_the_one_recorder(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[int, str]] = []
    real = check.record_call_delivered
    monkeypatch.setattr(check, "record_call_delivered",
                        lambda db, cid, src: (calls.append((cid, src)), real(db, cid, src))[1])
    tmp_db.upsert_subscriber(4106, "u", "en")
    _run(tmp_db, 4106, monkeypatch, _Tool())
    assert calls == [(4106, "check")]


# ── IC3 — no row without a delivered answer ───────────────────────────────────


@pytest.mark.parametrize("tool", [
    _Tool(raises=RuntimeError("HTTP 502 from MCP server")),
    _Tool({"error": "upstream_unavailable", "code": "upstream_unavailable"}),
    _Tool({"_raw_text": "not json"}),
], ids=["call-failed", "tool-error", "malformed"])
def test_IC3_a_failed_check_writes_no_row_and_says_so(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch, tool: _Tool
) -> None:
    tmp_db.upsert_subscriber(4107, "u", "en")
    ok, screen = _run(tmp_db, 4107, monkeypatch, tool)
    assert ok is False
    assert screen.edits == [("failed", None)]
    assert _check_rows(tmp_db, 4107) == 0
    assert get_quota_state(tmp_db, 4107).used == 0


def test_IC3_an_unknown_coin_asks_for_the_coin_and_writes_no_row(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    tmp_db.upsert_subscriber(4120, "u", "en")
    tool = _Tool({"error": "coin_not_listed", "code": "coin_not_listed", "coin": "DOGEE"})
    ok, screen = _run(tmp_db, 4120, monkeypatch, tool, req=CheckRequest("DOGEE", "long"))
    assert ok is False
    assert screen.edits == [("unknown DOGEE", None)]
    assert _check_rows(tmp_db, 4120) == 0 and get_quota_state(tmp_db, 4120).used == 0


def test_IC3_a_timed_out_check_writes_no_row(tmp_db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(check, "TIMEOUT_S", 0.05)
    tmp_db.upsert_subscriber(4108, "u", "en")
    ok, screen = _run(tmp_db, 4108, monkeypatch, _Tool(sleep_s=0.5))
    assert ok is False and screen.edits == [("failed", None)]
    assert _check_rows(tmp_db, 4108) == 0


def test_IC3_a_delivery_telegram_refused_writes_no_row(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    tmp_db.upsert_subscriber(4109, "u", "en")
    ok, _ = _run(tmp_db, 4109, monkeypatch, _Tool(), screen=_Screen(tmp_db, 4109, fail=True),
                 fallback=_Chat(fail=True))
    assert ok is False
    assert _check_rows(tmp_db, 4109) == 0
    assert get_quota_state(tmp_db, 4109).used == 0


def test_IC3_a_refused_edit_with_nowhere_to_send_writes_no_row(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    tmp_db.upsert_subscriber(4110, "u", "en")
    ok, _ = _run(tmp_db, 4110, monkeypatch, _Tool(), screen=_Screen(tmp_db, 4110, fail=True))
    assert ok is False and _check_rows(tmp_db, 4110) == 0


def _exhaust(db: Database, chat_id: int) -> None:
    db.upsert_subscriber(chat_id, "u", "en")
    for _ in range(FREE_TIER_MONTHLY_QUOTA):
        consume_quota(db, chat_id)


def test_IC3_the_wall_writes_no_row_and_calls_no_tool(tmp_db: Database) -> None:
    _exhaust(tmp_db, 4111)
    before = get_quota_state(tmp_db, 4111).used
    wall = check.handle_check(tmp_db, 4111)
    assert wall is not None and wall.markup is not None
    assert _check_rows(tmp_db, 4111) == 0
    assert get_quota_state(tmp_db, 4111).used == before


def test_a_chat_with_allowance_left_is_served(tmp_db: Database) -> None:
    tmp_db.upsert_subscriber(4112, "u", "en")
    assert check.handle_check(tmp_db, 4112) is None


def test_only_a_private_chat_is_answered() -> None:
    assert check.is_private(SimpleNamespace(type="private"))
    for kind in ("group", "supergroup", "channel", None):
        assert not check.is_private(SimpleNamespace(type=kind))


# ── IC5 — every picker link /check shows carries tg_bot + tg_check ───────────


def _urls(kb: InlineKeyboardMarkup | None) -> list[str]:
    assert kb is not None
    return [b.url for row in kb.inline_keyboard for b in row if b.url]


def _assert_tagged(kb: InlineKeyboardMarkup | None) -> None:
    urls = _urls(kb)
    assert urls, "the wall must offer at least one plan"
    for url in urls:
        q = parse_qs(urlsplit(url).query)
        assert q["utm_source"] == ["tg_bot"], url
        assert q["utm_campaign"] == ["tg_check"], url


def _pay_monthly_handler(db: Database):  # noqa: ANN202
    class _App:
        def __init__(self) -> None:
            self.captured: list = []

        def add_handler(self, handler: Any, *a: Any, **k: Any) -> None:
            self.captured.append(handler)

    app = _App()
    register_handlers(app, db)
    (hit,) = [h for h in app.captured if isinstance(h, CallbackQueryHandler)
              and h.pattern is not None and h.pattern.match("plans:monthly:tg_check")]
    return hit.callback


class _Tap:
    def __init__(self, data: str, chat_id: int, markup: InlineKeyboardMarkup) -> None:
        self.data = data
        self.from_user = SimpleNamespace(id=chat_id, username="u", language_code="en")
        self.message = Message(
            message_id=1, date=datetime.now(timezone.utc),
            chat=SimpleNamespace(id=chat_id, type="private"),  # type: ignore[arg-type]
            text="wall", reply_markup=markup,
        )
        self.edits: list[InlineKeyboardMarkup | None] = []

    async def answer(self, *a: Any, **k: Any) -> None:
        return None

    async def edit_message_reply_markup(self, reply_markup: Any = None, **k: Any) -> None:
        self.edits.append(reply_markup)


def test_IC5_the_check_wall_and_its_monthly_swap_carry_tg_check(tmp_db: Database) -> None:
    _exhaust(tmp_db, 4113)
    wall = check.handle_check(tmp_db, 4113)
    assert wall is not None and wall.campaign == "tg_check"
    _assert_tagged(wall.markup)
    # the body is today's wall, word for word
    assert wall.text == quota.build_refusal_text(tmp_db, 4113, get_quota_state(tmp_db, 4113)).text
    # `Pay monthly instead`: whichever picker the ladder leads with, the swap's campaign rides
    # the callback — drive the REAL handler with it and every swapped-in link must still carry it
    six_led = quota._fallback_ladder()._replace(lead_interval="6month")
    picker = keyboards.plan_picker_kb(six_led, "tg_check")
    assert picker is not None
    datas = [b.callback_data for row in picker.inline_keyboard for b in row if b.callback_data]
    assert "plans:monthly:tg_check" in datas
    tap = _Tap("plans:monthly:tg_check", 4113, picker)
    upd = SimpleNamespace(callback_query=tap, effective_chat=SimpleNamespace(id=4113))
    asyncio.run(_pay_monthly_handler(tmp_db)(upd, SimpleNamespace()))
    (swapped,) = tap.edits
    _assert_tagged(swapped)


def test_IC5_a_walled_paid_chat_gets_the_plan_wall_tagged_tg_check(tmp_db: Database) -> None:
    tmp_db.upsert_subscriber(4114, "u", "en")
    tmp_db.link_subscriber(4114, "av_live_4114", "starter")
    now = datetime.now(timezone.utc)
    tmp_db.update_plan_mirror(
        4114,
        {"used": 10000, "total": 10000, "allowed": False, "limit": "monthly",
         "period_start": (now - timedelta(days=3)).isoformat(),
         "daily_day": now.strftime("%Y-%m-%d"), "tier": "starter",
         "next_plan": {"tier": "pro", "label": "Pro", "monthly_calls": 100000}},
        source="debit",
    )
    state = get_quota_state(tmp_db, 4114)
    assert state.is_paid and state.exhausted
    wall = check.handle_check(tmp_db, 4114)
    assert wall is not None
    assert wall.text == quota.build_plan_refusal_text(tmp_db, 4114, state).text
    _assert_tagged(wall.markup)
    labels = [b.text for row in wall.markup.inline_keyboard for b in row if b.url]  # type: ignore[union-attr]
    assert labels and all(lbl.startswith("Pro") for lbl in labels), "never re-sell the rung held"


# ── IC6 — the tag names /check and nothing else ──────────────────────────────


def test_IC6_tg_check_appears_only_in_the_check_composer() -> None:
    out = subprocess.run(
        ["git", "grep", "-n", "tg_check", "--", "src"], cwd=REPO, capture_output=True, text=True,
        check=False,
    )
    hits = [ln for ln in out.stdout.splitlines() if ln]
    assert hits, "the composer must name the campaign (IC5)"
    src, start = inspect.getsourcelines(quota.build_check_refusal_text)
    lines = range(start, start + len(src))
    for hit in hits:
        path, lineno, _ = hit.split(":", 2)
        assert path == "src/algovault_bot/quota.py" and int(lineno) in lines, hit


# ── IC9 — no column the arms read ────────────────────────────────────────────


def test_IC9_created_at_has_no_UPDATE_and_check_creates_no_subscriber_row() -> None:
    for path in SRC.glob("*.py"):
        for stmt in re.findall(r"UPDATE\s+subscribers\s+SET[^\"']*", path.read_text(), flags=re.I):
            assert "created_at" not in stmt, (path.name, stmt)
    code = (SRC / "check.py").read_text()
    assert not re.search(r"INSERT\s+INTO\s+subscribers", code, flags=re.I)
    assert not re.search(r"chat_member_events", code)


# ── 2.4 — the bot sees pre_trade_check from /capabilities ─────────────────────


def test_capabilities_map_pre_trade_check_to_the_check_command() -> None:
    assert cap.BOT_TOOL_SURFACE["pre_trade_check"] == {"kind": "command", "commands": ["check"]}
    live = {"tools": [{"name": "pre_trade_check", "canonical": "pre_trade_check",
                       "channels": {"bot": True}}]}
    assert cap.derive_commands(live) == {"check"}
    assert cap.surface_coverage_gap(live) == set()


def test_the_fallback_snapshot_agrees_with_the_registry_row() -> None:
    snap = cap._load_fallback_snapshot()
    assert snap is not None
    (row,) = [t for t in snap["tools"] if t["name"] == "pre_trade_check"]
    assert row["channels"]["bot"] is True
    assert "pre_trade_check" in cap.bot_flagged_tools(snap)
    assert "check" in cap.derive_commands(snap)


# ═════════════════════════════════════════════════════════════════════════════════════════════
# CH3 — Mr.1's words and buttons (vault `Prompt/ARC-TG-CHECK-copy-T3.md`, v3, approved P3)
# ═════════════════════════════════════════════════════════════════════════════════════════════

from telegram import (  # noqa: E402 — the CH3 block keeps its own imports beside its tests
    BotCommandScopeAllPrivateChats,
    Chat,
    ForceReply,
    Update,
    User,
)
from telegram.ext import CommandHandler, MessageHandler  # noqa: E402

from algovault_bot import handlers, messages  # noqa: E402
from algovault_bot.check import Draft, decode, encode, parse_line, parse_value  # noqa: E402

#: Every user-facing string of copy v3, byte for byte as the copy file has it.
COPY_V3 = {
    "menu": "Check a trade before you place it: GO, CAUTION or WAIT",
    "help": "✅ /check BTC long                 GO, CAUTION or WAIT before you trade "
            "(or send /check and tap)",
    "start": "✅ Check a trade first → /check BTC long",
    "which_coin": "✅ Which coin? Tap one, or type /check DOGE long",
    "unknown_coin": "I couldn't find DOGEE. Which coin?",
    "which_side": "BTC: long or short?",
    "long": "🟢 Long",
    "short": "🔴 Short",
    "checking": "⏳ Checking BTC long…",
    "answer": (
        "✅ GO — BTC long, $1,000 order, 8h hold\n"
        "No rule failed.\n"
        "\n"
        "💸 Cheapest: OKX, $1.03 in fees and funding (10.3 bps)\n"
        "🎯 To break even, be right 55% of the time\n"
        "💰 Funding over 8h: 0.32 bps (limit 10)\n"
        "📊 4h regime: RANGING (confidence 30)"
    ),
    "buttons": [
        ["$100", "$1,000 ✓", "$10,000", "Others"],
        ["No leverage ✓", "5x", "10x", "20x", "Others"],
        ["Stop 1%", "Stop 2%", "Stop 5%", "Others"],
        ["📋 All the numbers"],
    ],
    "fill_size": "Fill $...",
    "fill_leverage": "Fill ..x",
    "fill_stop": "Fill Stop .. %",
    "caution": "⚠️ CAUTION —",
    "wait": "🛑 WAIT —",
    "failed": "⌛ I couldn't finish that check. Try again in a minute.",
    "group": "🔒 I answer /check in a private chat with me.",
    "group_button": "Open private chat",
    "liq_unchecked": "· Liquidation before your stop: add leverage and a stop to check it.",
    "venue_line": "OKX $1.03 · Binance $1.07 · Bybit $1.16 · Bitget $1.26 (fees + funding over 8h)",
    "break_even_line": "Break-even accuracy 55.0% · expected move over 8h 1.00%",
}

#: The copy's own example, as the tool would answer it: the answer must render the copy's block.
COPY_EXAMPLE: dict[str, Any] = {
    **LIVE_ANSWER,
    "best_venue": {"exchange": "OKX", "est_cost_bps": 10.3, "est_cost_usd": 1.03},
    "calc": {"accuracy_needed_pct": 55, "expected_move_pct": 0.9758},
    "rules": [{"id": "maxFundingBps", "source": "default", "limit": 10, "value": 0.32,
               "result": "pass", "detail": "Funding over the hold 0.32 bps is below 10 bps."}],
}


def _labels(kb: InlineKeyboardMarkup | None) -> list[list[str]]:
    assert kb is not None
    return [[b.text for b in row] for row in kb.inline_keyboard]


def _datas(kb: InlineKeyboardMarkup | None) -> list[str]:
    assert kb is not None
    return [b.callback_data for row in kb.inline_keyboard for b in row if b.callback_data]


# ── 3.2 every string byte-exact ────────────────────────────────────────────────


def test_every_string_is_the_approved_bytes() -> None:
    assert messages.CHECK_COMMAND_DESCRIPTION == COPY_V3["menu"]
    assert messages.HELP_CHECK_LINE == COPY_V3["help"]
    assert messages.WELCOME_CHECK_LINE == COPY_V3["start"]
    assert messages.CHECK_WHICH_COIN == COPY_V3["which_coin"]
    assert messages.check_unknown_coin("DOGEE") == COPY_V3["unknown_coin"]
    assert messages.check_which_side("BTC") == COPY_V3["which_side"]
    assert (messages.CHECK_LONG_BUTTON, messages.CHECK_SHORT_BUTTON) == (COPY_V3["long"], COPY_V3["short"])
    assert messages.check_checking("BTC", "long") == COPY_V3["checking"]
    assert messages.CHECK_FILL_SIZE == COPY_V3["fill_size"]
    assert messages.CHECK_FILL_LEVERAGE == COPY_V3["fill_leverage"]
    assert messages.CHECK_FILL_STOP == COPY_V3["fill_stop"]
    assert messages.CHECK_FAILED == COPY_V3["failed"]
    assert messages.CHECK_PRIVATE_ONLY == COPY_V3["group"]
    assert keyboards.OPEN_PRIVATE_CHAT_LABEL == COPY_V3["group_button"]
    assert messages.CHECK_NO_RULE_FAILED == "No rule failed."
    # "I only check. I place no orders." was removed by Mr.1 (P2) and appears nowhere
    assert "I place no orders" not in (SRC / "messages.py").read_text(encoding="utf-8")


def test_the_answer_renders_the_copys_block_byte_for_byte() -> None:
    res = check.read_answer(COPY_EXAMPLE)
    assert isinstance(res, CheckResult)
    assert check.render_answer(CheckRequest("BTC", "long"), res) == COPY_V3["answer"]


def test_the_answer_from_a_live_reply() -> None:
    res = check.read_answer(LIVE_ANSWER)
    assert isinstance(res, CheckResult)
    assert check.render_answer(CheckRequest("BTC", "long"), res) == (
        "✅ GO — BTC long, $1,000 order, 8h hold\n"
        "No rule failed.\n"
        "\n"
        "💸 Cheapest: OKX, $1.02 in fees and funding (10.2 bps)\n"
        "🎯 To break even, be right 55% of the time\n"
        "💰 Funding over 8h: 0.16 bps (limit 10)\n"
        "📊 4h regime: RANGING (confidence 30)"
    )


def test_caution_and_wait_open_with_their_words_and_list_each_failed_rule_with_a_cross() -> None:
    caution = {**LIVE_ANSWER, "decision": "CAUTION", "reasons": [
        {"code": "FUNDING_COST_HIGH", "severity": "adjust",
         "detail": "Funding on OKX costs this long about 12 bps over the 8h hold at the current rate."},
        {"code": "NEXT_FUNDING_UNKNOWN", "severity": "info", "detail": "An info line, never shown."},
    ]}
    res = check.read_answer(caution)
    assert isinstance(res, CheckResult)
    text = check.render_answer(CheckRequest("BTC", "long", 5000, leverage=10, stop_pct=2), res)
    lines = text.split("\n")
    assert lines[0] == "⚠️ CAUTION — BTC long, $5,000 order, 10x, stop 2%, 8h hold"
    assert lines[0].startswith(COPY_V3["caution"])
    assert lines[1] == ("✗ Funding on OKX costs this long about 12 bps over the 8h hold at the "
                        "current rate.")
    assert "No rule failed." not in text and "info line" not in text
    wait = {**LIVE_ANSWER, "decision": "WAIT", "best_venue": None, "reasons": [
        {"code": "NO_TRADABLE_VENUE", "severity": "block", "detail": "No venue can take this long."},
    ]}
    res = check.read_answer(wait)
    assert isinstance(res, CheckResult)
    text = check.render_answer(CheckRequest("BTC", "long"), res)
    assert text.startswith(COPY_V3["wait"] + " BTC long")
    assert "✗ No venue can take this long." in text
    assert "Cheapest" not in text  # no venue the tool did not return


#: Copy §8's own sample (v1, restored verbatim), as the tool would answer it.
COPY_V1_DETAIL_ANSWER: dict[str, Any] = {
    **LIVE_ANSWER,
    "rules": [
        {"id": "noLiqBeforeStop", "source": "default", "limit": True, "value": None,
         "result": "not_evaluated", "detail": "Send leverage and stopPct to check this rule."},
        {"id": "maxFundingBps", "source": "default", "limit": 10, "value": 0.3176, "result": "pass",
         "detail": "Funding over the hold 0.3176 bps is below the limit of 10 bps."},
        {"id": "maxSizePctOf24hVolume", "source": "default", "limit": 0.1, "value": 0,
         "result": "pass",
         "detail": "The order is 0% of 24h volume, within the limit of 0.1% ($4,076,936 on OKX)."},
        {"id": "regimeCheck", "source": "default", "limit": True, "value": "RANGING",
         "result": "pass", "detail": "The 4h regime is RANGING at confidence 30."},
    ],
    "venues": [  # the tool's order; the line sorts cheapest first
        {"exchange": "BINANCE", "est_cost_bps": 10.7, "est_cost_usd": 1.07},
        {"exchange": "BYBIT", "est_cost_bps": 11.6, "est_cost_usd": 1.16},
        {"exchange": "OKX", "est_cost_bps": 10.3, "est_cost_usd": 1.03},
        {"exchange": "BITGET", "est_cost_bps": 12.6, "est_cost_usd": 1.26},
    ],
    "calc": {"accuracy_needed_pct": 55.0, "expected_move_pct": 1.0},
}
COPY_V1_DETAIL = (
    "✓ Funding over the hold 0.3176 bps is below the limit of 10 bps.\n"
    "✓ The order is 0% of 24h volume, within the limit of 0.1% ($4,076,936 on OKX).\n"
    "✓ The 4h regime is RANGING at confidence 30.\n"
    "· Liquidation before your stop: add leverage and a stop to check it.\n"
    "OKX $1.03 · Binance $1.07 · Bybit $1.16 · Bitget $1.26 (fees + funding over 8h)\n"
    "Break-even accuracy 55.0% · expected move over 8h 1.00%"
)


def test_all_the_numbers_is_copy_section_8_byte_for_byte_beneath_the_answer() -> None:
    res = check.read_answer(COPY_V1_DETAIL_ANSWER)
    assert isinstance(res, CheckResult)
    req = CheckRequest("BTC", "long")
    assert check.render_numbers(req, res) == check.render_answer(req, res) + "\n\n" + COPY_V1_DETAIL


def test_all_the_numbers_from_a_live_reply() -> None:
    res = check.read_answer(LIVE_ANSWER)
    assert isinstance(res, CheckResult)
    req = CheckRequest("BTC", "long")
    assert check.render_numbers(req, res) == check.render_answer(req, res) + "\n\n" + (
        "✓ Funding over the hold 0.1587 bps is below the limit of 10 bps.\n"
        "✓ The order is 0% of 24h volume, within the limit of 0.1% ($3,651,731 on OKX).\n"
        "✓ The 4h regime is RANGING at confidence 30.\n"
        "· Liquidation before your stop: add leverage and a stop to check it.\n"
        "OKX $1.02 · Binance $1.09 · Bybit $1.20 · Bitget $1.30 (fees + funding over 8h)\n"
        "Break-even accuracy 55.1% · expected move over 8h 0.98%"
    )


def test_a_failed_rule_and_an_unchecked_rule_of_another_kind_keep_the_tools_words() -> None:
    caution = {**LIVE_ANSWER, "decision": "CAUTION", "rules": [
        {"id": "noLiqBeforeStop", "result": "fail",
         "detail": "Isolated liquidation at 4.5817% from entry is at or inside the 5% stop."},
        {"id": "maxRoundTripBps", "result": "not_evaluated", "detail": "No venue priced the trip."},
    ], "venues": [{"exchange": "HL", "est_cost_bps": 9, "est_cost_usd": 9},
                  {"exchange": "ASTER", "est_cost_bps": 8, "est_cost_usd": 8}]}
    res = check.read_answer(caution)
    assert isinstance(res, CheckResult)
    detail = check.render_numbers(CheckRequest("SOL", "short"), res).split("\n\n")[-1]
    assert detail.split("\n") == [
        "✗ Isolated liquidation at 4.5817% from entry is at or inside the 5% stop.",
        "· No venue priced the trip.",
        "ASTER $8.00 · HL $9.00 (fees + funding over 8h)",  # other venues as the tool spells them
        "Break-even accuracy 55.1% · expected move over 8h 0.98%",
    ]


def test_the_cheapest_line_names_the_venue_as_v1_does() -> None:
    res = check.read_answer({**LIVE_ANSWER, "best_venue": {
        "exchange": "BINANCE", "est_cost_bps": 10.7, "est_cost_usd": 1.07}})
    assert isinstance(res, CheckResult)
    assert "💸 Cheapest: Binance, $1.07 in fees and funding (10.7 bps)" in check.render_answer(
        CheckRequest("BTC", "long"), res
    )


def test_the_answer_buttons_are_mr1s_layout_with_the_tick_on_what_is_in_use() -> None:
    assert _labels(check.answer_kb(CheckRequest("BTC", "long"))) == COPY_V3["buttons"]
    custom = check.answer_kb(CheckRequest("BTC", "long", 2500, leverage=3, stop_pct=1.5))
    assert _labels(custom) == [
        ["$100", "$1,000", "$10,000", "$2,500 ✓"],
        ["No leverage", "5x", "10x", "20x", "3x ✓"],
        ["Stop 1%", "Stop 2%", "Stop 5%", "Stop 1.5% ✓"],
        ["📋 All the numbers"],
    ]
    preset = check.answer_kb(CheckRequest("BTC", "long", 10000, leverage=20, stop_pct=5))
    assert _labels(preset)[:3] == [
        ["$100", "$1,000", "$10,000 ✓", "Others"],
        ["No leverage", "5x", "10x", "20x ✓", "Others"],
        ["Stop 1%", "Stop 2%", "Stop 5% ✓", "Others"],
    ]


# ── the menu, /help and /start ────────────────────────────────────────────────


def test_the_menu_entry_follows_call_in_private_chats_only() -> None:
    private = [c.command for c in handlers.PRIVATE_COMMANDS]
    default = [c.command for c in handlers.CURATED_COMMANDS]
    assert len(private) == 17 and len(set(private)) == 17
    assert private.index("check") == private.index("call") + 1
    assert [c for c in private if c != "check"] == default
    assert "check" not in default and len(default) == 16
    by_name = {c.command: c.description for c in handlers.PRIVATE_COMMANDS}
    assert by_name["check"] == COPY_V3["menu"]


async def test_post_init_sets_the_private_menu_first_then_the_default(
    caplog: pytest.LogCaptureFixture,
) -> None:
    calls: list[tuple[list, Any]] = []

    async def _set(commands: list, scope: Any = None) -> None:
        calls.append((commands, scope))

    app = SimpleNamespace(bot=SimpleNamespace(set_my_commands=_set))
    with caplog.at_level("INFO", logger="algovault_bot.handlers"):
        await handlers.post_init(app)  # type: ignore[arg-type]
    (first, s1), (second, s2) = calls
    assert isinstance(s1, BotCommandScopeAllPrivateChats) and len(first) == 17
    assert s2 is None and len(second) == 16
    ok = [r.getMessage() for r in caplog.records if "set_my_commands_ok" in r.getMessage()]
    assert '"n": 17' in ok[0] and '"n": 16' in ok[1]


def test_the_help_line_is_the_first_under_check_right_now() -> None:
    lines = messages.help_message(200, 100).split("\n")
    assert lines[lines.index("━━ Check right now ━━") + 1] == COPY_V3["help"]
    golden = (REPO / "tests" / "fixtures" / "allowance_copy" / "help_200_100.golden.txt").read_text(
        encoding="utf-8"
    )
    assert COPY_V3["help"] + "\n" in golden


def test_the_start_line_follows_the_call_line() -> None:
    lines = messages.welcome_message(100, 100, 9.99, 10000).split("\n")
    assert lines[lines.index("📈 Get one call now → /call ETH 1h") + 1] == COPY_V3["start"]


# ── 3.2 the forgiving parser ────────────────────────────────────────────────────

PARSER_TABLE: list[tuple[str, tuple[str | None, str | None, float, float | None, float | None]]] = [
    ("BTC long", ("BTC", "long", 1000, None, None)),
    ("long BTC", ("BTC", "long", 1000, None, None)),
    ("btc LONG", ("BTC", "long", 1000, None, None)),
    ("eth short", ("ETH", "short", 1000, None, None)),
    ("SOL buy", ("SOL", "long", 1000, None, None)),
    ("doge sell", ("DOGE", "short", 1000, None, None)),
    ("BTC long 500", ("BTC", "long", 500, None, None)),
    ("BTC long 2k", ("BTC", "long", 2000, None, None)),
    ("BTC long $2,000", ("BTC", "long", 2000, None, None)),
    ("BTC long 10x", ("BTC", "long", 1000, 10, None)),
    ("10x 2.5k short eth", ("ETH", "short", 2500, 10, None)),
    ("BTC long x20", ("BTC", "long", 1000, 20, None)),
    ("BTC long 5 x", ("BTC", "long", 1000, 5, None)),
    ("BTC lnog", ("BTC", "long", 1000, None, None)),        # typo: two letters swapped
    ("BTC shrot", ("BTC", "short", 1000, None, None)),      # typo: two letters swapped
    ("BTC shrt", ("BTC", "short", 1000, None, None)),       # typo: a letter dropped
    ("BTC loong", ("BTC", "long", 1000, None, None)),       # typo: a letter added
    ("BTC", ("BTC", None, 1000, None, None)),
    ("long", (None, "long", 1000, None, None)),
    ("", (None, None, 1000, None, None)),
    ("BTCUSDT long", ("BTC", "long", 1000, None, None)),
    ("$eth short", ("ETH", "short", 1000, None, None)),
    ("pls check BTC long for 500 usd", ("BTC", "long", 500, None, None)),
    ("BTC long 1h", ("BTC", "long", 1000, None, None)),     # a timeframe word is ignored
    ("BTC long 500x", ("BTC", "long", 1000, None, None)),   # beyond the tool's 200x: ignored
    ("BTC long 0", ("BTC", "long", 1000, None, None)),      # not an order size: ignored
    ("BTC,long", ("BTC", "long", 1000, None, None)),
    ("ETH short 2500 usd", ("ETH", "short", 2500, None, None)),
    # review 1, F2: a word it doesn't know never takes the coin's place
    ("i want to long BTC", ("BTC", "long", 1000, None, None)),
    ("go long eth", ("ETH", "long", 1000, None, None)),
    ("should i short sol", ("SOL", "short", 1000, None, None)),
    ("can i long btc", ("BTC", "long", 1000, None, None)),
    # a number right after sl / stop is the stop %; after tp it is skipped
    ("BTC long sl 2", ("BTC", "long", 1000, None, 2)),
    ("long btc 2k tp 3", ("BTC", "long", 2000, None, None)),
    ("BTC long stop 1.5%", ("BTC", "long", 1000, None, 1.5)),
    ("BTC long 10x SL 2 tp 4", ("BTC", "long", 1000, 10, 2)),
    ("BTC long sl 80", ("BTC", "long", 1000, None, None)),    # a stop the tool refuses: ignored
    # review 2: a value parse_value reads whole is never split; every stop / target marker
    ("BTC long stop 1,5%", ("BTC", "long", 1000, None, 1.5)),
    ("BTC long sl 2,5%", ("BTC", "long", 1000, None, 2.5)),
    ("BTC long stop loss 2", ("BTC", "long", 1000, None, 2)),
    ("BTC long stop-loss 2", ("BTC", "long", 1000, None, 2)),
    ("BTC long sl2", ("BTC", "long", 1000, None, 2)),
    ("btc long take profit 3", ("BTC", "long", 1000, None, None)),
    ("BTC long Stoploss 1,5", ("BTC", "long", 1000, None, 1.5)),
    ("BTC long sl2% tp3", ("BTC", "long", 1000, None, 2)),
    ("BTC long stop1.5 take-profit 4", ("BTC", "long", 1000, None, 1.5)),
    ("BTC long target 3 500", ("BTC", "long", 500, None, None)),
    ("BTC long sl: 2", ("BTC", "long", 1000, None, 2)),
    ("BTC long 1,5x", ("BTC", "long", 1000, 1.5, None)),      # the leverage prompt reads 1.5 too
    ("BTC long 2,5k", ("BTC", "long", 2500, None, None)),
    # review 3 (R2, G4): a marker always consumes its value; it never reaches the size
    ("BTC long sl 95k", ("BTC", "long", 1000, None, None)),
    ("BTC long tp 105k sl 2", ("BTC", "long", 1000, None, 2)),
    ("BTC long take profit $110k", ("BTC", "long", 1000, None, None)),
    ("BTC long 2k sl 95k", ("BTC", "long", 2000, None, None)),
    ("BTC long sl $95,000", ("BTC", "long", 1000, None, None)),
    ("BTC long stop = 2", ("BTC", "long", 1000, None, 2)),
    # R2 ruling 18:23: each reader accepts only its own unit
    ("ETH long sl 2.5k", ("ETH", "long", 1000, None, None)),     # a $2,500 level, not a 2.5% stop
    ("BTC long sl 3x", ("BTC", "long", 1000, None, None)),
    ("BTC long sl $2", ("BTC", "long", 1000, None, None)),
    ("BTC long $5x", ("BTC", "long", 1000, None, None)),         # ignored, as in W1
    ("long $5x", (None, "long", 1000, None, None)),               # and never a coin
    # R2 review 1, F1: a spaced x between two numbers joins the one that reads as a leverage
    ("BTC long $1000 x 10", ("BTC", "long", 1000, 10, None)),
    ("BTC long $2,500 x 3", ("BTC", "long", 2500, 3, None)),
    ("BTC long 1000 x 10", ("BTC", "long", 1000, 10, None)),
    ("BTC long 3 x 1000", ("BTC", "long", 1000, 3, None)),
    ("BTC long 3 x 10", ("BTC", "long", 3, 10, None)),            # both read: the right one
    # F2: a connecting word, or the value first
    ("BTC long sl at 2", ("BTC", "long", 1000, None, 2)),
    ("BTC long stop loss at 95,000", ("BTC", "long", 1000, None, None)),
    ("BTC long tp to 105k", ("BTC", "long", 1000, None, None)),
    ("BTC long take profit around 110k", ("BTC", "long", 1000, None, None)),
    ("BTC long with a 2% stop", ("BTC", "long", 1000, None, 2)),
    ("BTC long 95k stop", ("BTC", "long", 1000, None, None)),
    ("sl BTC long 2", ("BTC", "long", 1000, None, 2)),
    ("BTC long 2% sl tp 3", ("BTC", "long", 1000, None, 2)),
    # F3: a leading minus; a usd prefix
    ("BTC long sl -2%", ("BTC", "long", 1000, None, 2)),
    ("BTC long -2500", ("BTC", "long", 1000, None, None)),
    ("BTC long usd2500", ("BTC", "long", 2500, None, None)),
    # R2 review 2: trailing punctuation never splits a marked value; G3 phase 3; new markers
    ("BTC long sl 2,5k, tp 4", ("BTC", "long", 1000, None, None)),
    ("BTC long tp 1,5x, sl 2", ("BTC", "long", 1000, None, 2)),
    ("BTC long tp 2,500usd, sl 2", ("BTC", "long", 1000, None, 2)),
    ("BTC long sl $2,5k, tp 3", ("BTC", "long", 1000, None, None)),
    ("BTC long sl 1,5%, tp 3", ("BTC", "long", 1000, None, 1.5)),
    ("BTC long 2,5k, 3x", ("BTC", "long", 2500, 3, None)),
    ("BTC long tp; 95k", ("BTC", "long", 1000, None, None)),
    ("BTC long tp... 95k", ("BTC", "long", 1000, None, None)),
    ("BTC long 95k.", ("BTC", "long", 95000, None, None)),
    ("BTC. long (2%)", ("BTC", "long", 1000, None, None)),
    ("BTC long sl usd 2", ("BTC", "long", 1000, None, None)),
    ("BTC long sl tp 95k 105k", ("BTC", "long", 1000, None, None)),
    ("BTC long stop_loss 2", ("BTC", "long", 1000, None, 2)),
    ("BTC long s/l 2", ("BTC", "long", 1000, None, 2)),
    ("BTC long take_profit 110k", ("BTC", "long", 1000, None, None)),
    ("BTC long takeprofit 110k", ("BTC", "long", 1000, None, None)),
    ("BTC long t/p 3x", ("BTC", "long", 1000, None, None)),
]


@pytest.mark.parametrize("line,want", PARSER_TABLE, ids=[t[0] or "<empty>" for t in PARSER_TABLE])
def test_the_parser_is_forgiving(line: str, want: tuple) -> None:
    got = parse_line(line.split())
    assert (got.coin, got.side, got.size_usd, got.leverage, got.stop_pct) == want


#: Copy v3 §7's stop forms, plus `2,5%` (review 2), and every stop marker the ruling names.
COPY_STOP_FORMS: Final = ("1.5", "1.5%", "1,5", "stop 1.5", "sl 1.5", "2,5%")
STOP_MARKERS: Final = ("sl", "stop", "stop loss", "stop-loss", "stoploss", "stop_loss", "s/l")
TARGET_MARKERS: Final = ("tp", "target", "take profit", "take-profit", "take_profit", "takeprofit", "t/p")


@pytest.mark.parametrize("marker", STOP_MARKERS)
@pytest.mark.parametrize("form", COPY_STOP_FORMS)
def test_a_typed_stop_reads_as_the_stop_prompt_reads_it(marker: str, form: str) -> None:
    """Single derivation: `/check BTC long <marker> <form>` → parse_value("stop", form)."""
    want = parse_value("stop", form)
    assert want is not None
    for line in (f"BTC long {marker} {form}", f"{marker} {form} BTC long"):
        got = parse_line(line.split())
        assert (got.coin, got.side, got.size_usd, got.stop_pct) == ("BTC", "long", 1000, want), line
    if " " not in form:  # attached to the marker: `sl2`, `stop1.5`, `stop loss1,5`
        got = parse_line(f"BTC long {marker}{form}".split())
        assert (got.coin, got.size_usd, got.stop_pct) == ("BTC", 1000, want), marker + form


@pytest.mark.parametrize("marker", TARGET_MARKERS)
@pytest.mark.parametrize("form", ("3", "3%", "2,5%", "1.5"))
def test_a_typed_target_and_its_number_are_skipped(marker: str, form: str) -> None:
    for line in (f"BTC long {marker} {form}", f"BTC long {marker}{form}"):
        got = parse_line(line.split())
        assert (got.coin, got.side, got.size_usd, got.stop_pct) == ("BTC", "long", 1000, None), line


@pytest.mark.parametrize("token", ["1,5%", "2,5%", "1.5%", "1,5", "2,5k", "1,5x", "x1,5", "sl1,5%"])
def test_the_tokenizer_never_splits_a_value_it_can_read_whole(token: str) -> None:
    assert check._tokens([token]) == [token]


def _warm_universe(monkeypatch: pytest.MonkeyPatch, coins: list[str]) -> None:
    monkeypatch.setattr(asset_universe, "_cached_perf", {"byAsset": {c: {"count": 1} for c in coins}})
    monkeypatch.setattr(asset_universe, "_cached_at", time.time())


def test_with_a_cold_cache_and_no_known_coin_the_first_candidate_is_the_coin() -> None:
    assert parse_line("want PEPE long".split()).coin == "WANT"


def test_a_watched_coin_beats_an_unknown_word() -> None:
    assert parse_line("want PEPE long".split(), ["PEPE"]).coin == "PEPE"


def test_a_coin_in_the_warm_universe_comes_first(monkeypatch: pytest.MonkeyPatch) -> None:
    _warm_universe(monkeypatch, ["PEPE", "WIF"])
    assert parse_line("want PEPE long".split()).coin == "PEPE"
    assert parse_line("BTC WIF long".split()).coin == "WIF"  # the universe outranks QUICK_COINS
    assert parse_line("want ZZZ long".split()).coin == "WANT"  # none known: the first stands


def test_a_stale_universe_cache_is_not_warm(monkeypatch: pytest.MonkeyPatch) -> None:
    _warm_universe(monkeypatch, ["PEPE"])
    monkeypatch.setattr(asset_universe, "_cached_at", time.time() - 3600)
    assert parse_line("want PEPE long".split()).coin == "WANT"


def test_the_parser_never_fetches_the_universe(monkeypatch: pytest.MonkeyPatch) -> None:
    def _no_fetch(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("the parser fetched the asset universe")

    monkeypatch.setattr(asset_universe, "from_env", _no_fetch)
    monkeypatch.setattr(asset_universe, "_fetch_perf", _no_fetch)
    assert parse_line("i want to long BTC".split()).coin == "BTC"


# ── TG-FORGIVING-W1: a typed /check reads its line against the coin list it fetched ──────────────

#: The only W1 PARSER_TABLE rows a coin list can change: each holds a second coin-shaped word, and
#: reads differently only when that word is listed and the real coin is not. The live list holds
#: none of them (the evidence file records the read), so every W1 row reads as before.
COIN_LIST_ROWS: Final = {
    "i want to long BTC": "WANT", "go long eth": "GO", "should i short sol": "SHOULD",
    "can i long btc": "CAN", "BTC long take profit around 110k": "AROUND",
}


def test_only_the_listed_w1_rows_can_change_with_the_coin_list() -> None:
    changed = {}
    for line, want in PARSER_TABLE:
        for token in check._tokens(line.split()):
            coin = check._coin_of(token)
            if coin and parse_line(line.split(), universe={coin}).coin != want[0]:
                changed[line] = coin
    assert changed == COIN_LIST_ROWS


def test_a_given_coin_list_outranks_the_warm_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    _warm_universe(monkeypatch, ["PEPE"])
    assert parse_line("want PEPE DOGE long".split(), universe={"DOGE"}).coin == "DOGE"
    assert parse_line("want PEPE DOGE long".split()).coin == "PEPE"


async def test_a_typed_check_fetches_the_coin_list_so_doge_reads_as_doge(
    bot: _Bot, tmp_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = _tool(monkeypatch)
    monkeypatch.setattr(asset_universe, "coin_list", lambda: frozenset({"BTC", "ETH", "DOGE"}))
    await bot.say(4180, "/check i want to long DOGE")
    assert tool.calls == [("pre_trade_check", {"coin": "DOGE", "side": "long", "sizeUsd": 1000})]


async def test_with_no_coin_list_a_typed_check_reads_as_before(
    bot: _Bot, tmp_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = _tool(monkeypatch)
    monkeypatch.setattr(asset_universe, "coin_list", lambda: None)
    await bot.say(4181, "/check i want to long BTC")
    assert tool.calls == [("pre_trade_check", {"coin": "BTC", "side": "long", "sizeUsd": 1000})]


def test_the_coin_list_waits_a_bounded_time_then_falls_back(monkeypatch: pytest.MonkeyPatch) -> None:
    """A cold cache and a fetch that hangs: the command gets None (coin shapes) within the bound,
    and never an exception."""
    import threading

    release = threading.Event()

    def _slow(*_a: Any, **_k: Any) -> None:
        release.wait(5)
        return None

    asset_universe._reset_cache_for_test()
    monkeypatch.setattr(asset_universe, "_fetch_perf", _slow)
    monkeypatch.setattr(asset_universe, "_in_flight", None)
    started = time.perf_counter()
    try:
        assert asset_universe.coin_list(timeout_s=0.2) is None
    finally:
        release.set()
    assert time.perf_counter() - started < 1.0


def test_the_coin_list_is_the_warm_cache_without_a_fetch(monkeypatch: pytest.MonkeyPatch) -> None:
    def _no_fetch(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("fetched while the cache was warm")

    _warm_universe(monkeypatch, ["PEPE", "WIF"])
    monkeypatch.setattr(asset_universe, "_fetch_perf", _no_fetch)
    assert asset_universe.coin_list() == {"PEPE", "WIF"}


def test_the_parser_table_has_at_least_15_lines_with_typos() -> None:
    assert len(PARSER_TABLE) >= 15
    typos = {"BTC lnog", "BTC shrot", "BTC shrt", "BTC loong"}
    assert typos <= {line for line, _ in PARSER_TABLE}


@pytest.mark.parametrize("field,text,want", [
    *[("size", t, 2500) for t in ("2500", "2,500", "$2,500", "2.5k", "2500 usd", "2500 USD")],
    *[("leverage", t, 3) for t in ("3", "3x", "3X", "x3", "3 x")],
    *[("stop", t, 1.5) for t in ("1.5", "1.5%", "1,5", "stop 1.5", "sl 1.5", "SL 1.5 please")],
])
def test_an_others_value_is_read_forgivingly(field: str, text: str, want: float) -> None:
    assert parse_value(field, text) == want  # type: ignore[arg-type]


@pytest.mark.parametrize("field,text", [
    ("size", "abc"), ("size", "0"), ("size", "200,000,000"), ("size", ""),
    ("leverage", "0"), ("leverage", "500x"), ("leverage", "lots"),
    ("stop", "60"), ("stop", "0"), ("stop", "none"),
])
def test_an_unreadable_or_out_of_range_value_is_none(field: str, text: str) -> None:
    assert parse_value(field, text) is None  # type: ignore[arg-type]


# ── 3.2 callback data, at Telegram's 64-byte maximum ──────────────────────────


def test_every_button_fits_in_64_bytes_at_the_longest_coin_and_values() -> None:
    longest = "A" * check.COIN_MAX_LEN
    req = CheckRequest(longest, "short", 99_999_999.99, leverage=199.99, stop_pct=49.99)
    datas = _datas(check.answer_kb(req))
    datas += _datas(check.side_kb(Draft(longest, None, 99_999_999.99, 199.99, 49.99)))
    datas += [check.encode(a, req.draft()) for a in ("c", "r", "oz", "ox", "op", "n")]
    assert datas and max(len(d.encode()) for d in datas) <= check.CALLBACK_MAX_BYTES == 64
    for d in datas:
        assert re.match(check.CALLBACK_PATTERN, d)
        if d != "chk:k":
            assert decode(d) is not None, d


def test_the_callback_data_round_trips_and_refuses_what_it_did_not_mint() -> None:
    draft = Draft("BTC", "long", 2500, 3, 1.5)
    assert decode(encode("r", draft)) == ("r", draft)
    assert decode(encode("c", Draft("ETH"))) == ("c", Draft("ETH"))
    for forged in ("chk:r:BTC:l:0:0:0", "chk:r:BTC:l:1000:500:0", "chk:r:BTC:l:1000:0:60",
                   "chk:zz:BTC:l:1000:0:0", "chk:r:B C:l:1000:0:0", "chk:r:BTC:q:1000:0:0",
                   "chk:r:BTC:l:1000:0", "plans:monthly:tg_check", None):
        assert decode(forged) is None, forged


# ── the flows, through the registered handlers ────────────────────────────────


class _World:
    """One Telegram chat history: every message by id, and the bot's own edit-by-id."""

    def __init__(self) -> None:
        self.msgs: dict[int, _Msg] = {}
        self._next = 100
        self.bot = SimpleNamespace(edit_message_text=self._bot_edit)

    def new_id(self) -> int:
        self._next += 1
        return self._next

    async def _bot_edit(self, text: str, chat_id: int, message_id: int,
                        reply_markup: Any = None, **_k: Any) -> None:
        m = self.msgs[message_id]
        assert m.chat.id == chat_id
        await m.edit_text(text, reply_markup=reply_markup)

    def said(self, chat_id: int, text: str, *, chat_type: str = "private",
             reply_to: _Msg | None = None) -> _Msg:
        return _Msg(self, chat_id, text, from_bot=False, chat_type=chat_type, reply_to=reply_to)

    def bot_msgs(self, chat_id: int) -> list[_Msg]:
        return [m for m in self.msgs.values() if m.chat.id == chat_id and m.from_user.is_bot]


class _Msg:
    def __init__(self, world: _World, chat_id: int, text: str, *, from_bot: bool, chat_type: str,
                 reply_to: _Msg | None = None, markup: Any = None) -> None:
        self.world, self.message_id = world, world.new_id()
        world.msgs[self.message_id] = self
        self.chat = SimpleNamespace(id=chat_id, type=chat_type)
        self.from_user = SimpleNamespace(id=0 if from_bot else chat_id, is_bot=from_bot,
                                         username="u", language_code="en")
        self.text, self.reply_to_message, self.markup = text, reply_to, markup
        self.edits: list[str] = []

    async def reply_text(self, text: str, reply_markup: Any = None, **_k: Any) -> _Msg:
        return _Msg(self.world, self.chat.id, text, from_bot=True, chat_type=self.chat.type,
                    reply_to=self, markup=reply_markup)

    async def edit_text(self, text: str, reply_markup: Any = None, **_k: Any) -> None:
        self.text, self.markup = text, reply_markup
        self.edits.append(text)


class _Q:
    def __init__(self, msg: _Msg, data: str) -> None:
        self.message, self.data = msg, data
        self.from_user = SimpleNamespace(id=msg.chat.id, username="u", language_code="en")

    async def answer(self, *a: Any, **k: Any) -> None:
        return None

    async def edit_message_text(self, text: str, reply_markup: Any = None, **_k: Any) -> None:
        await self.message.edit_text(text, reply_markup=reply_markup)


class _App:
    def __init__(self) -> None:
        self.captured: list[tuple[Any, int]] = []

    def add_handler(self, handler: Any, group: int = 0) -> None:
        self.captured.append((handler, group))


class _Bot:
    """The registered handlers, driven the way Telegram would."""

    def __init__(self, db: Database, world: _World) -> None:
        app = _App()
        register_handlers(app, db)  # type: ignore[arg-type]
        self.handlers = app.captured
        self.db, self.world = db, world

    def _ctx(self, args: list[str]) -> SimpleNamespace:
        return SimpleNamespace(args=args, bot=self.world.bot)

    def _command(self, name: str) -> Any:
        (h,) = [h for h, _ in self.handlers if isinstance(h, CommandHandler) and name in h.commands]
        return h

    async def _before(self, upd: Any) -> None:
        """The groups that run before group 0, as Telegram's dispatcher would (type handlers)."""
        from telegram.ext import TypeHandler

        for h, g in sorted(self.handlers, key=lambda hg: hg[1]):
            if g < 0 and isinstance(h, TypeHandler):
                await h.callback(upd, self._ctx([]))

    async def say(self, chat_id: int, line: str, *, chat_type: str = "private") -> _Msg:
        msg = self.world.said(chat_id, line, chat_type=chat_type)
        cmd, *args = line.split()
        upd = SimpleNamespace(message=msg, effective_chat=msg.chat, effective_user=msg.from_user,
                              callback_query=None)
        await self._before(upd)
        await self._command(cmd.lstrip("/")).callback(upd, self._ctx(args))
        return msg

    async def text(self, chat_id: int, text: str, *, reply_to: _Msg | None = None) -> bool:
        """A plain message. True iff `/check`'s prompt handler took it (its filter matched)."""
        msg = self.world.said(chat_id, text, reply_to=reply_to)
        upd = SimpleNamespace(message=msg, effective_chat=msg.chat, effective_user=msg.from_user,
                              callback_query=None)
        await self._before(upd)
        if not check.takes_text(msg):
            return False
        (h,) = [h for h, _ in self.handlers if isinstance(h, MessageHandler)
                and h.filters is check.PROMPT_REPLY]
        await h.callback(upd, self._ctx([]))
        return True

    async def tap(self, msg: _Msg, label: str, *, row: int | None = None) -> None:
        rows = msg.markup.inline_keyboard if row is None else [msg.markup.inline_keyboard[row]]
        (data,) = [b.callback_data for r in rows for b in r if b.text == label]
        (h,) = [h for h, _ in self.handlers if isinstance(h, CallbackQueryHandler)
                and h.pattern is not None and h.pattern.match(data)]
        upd = SimpleNamespace(callback_query=_Q(msg, data), effective_chat=msg.chat,
                              effective_user=msg.from_user, message=None)
        await self._before(upd)
        await h.callback(upd, self._ctx([]))

    async def reply(self, prompt: _Msg, text: str) -> None:
        assert await self.text(prompt.chat.id, text, reply_to=prompt)


@pytest.fixture()
def bot(tmp_db: Database) -> _Bot:
    return _Bot(tmp_db, _World())


def _tool(monkeypatch: pytest.MonkeyPatch, answer: Any = None, **kw: Any) -> _Tool:
    tool = _Tool(answer, **kw)
    monkeypatch.setattr(check, "_mcp_factory", tool)
    return tool


def _last(bot: _Bot, chat_id: int) -> _Msg:
    return bot.world.bot_msgs(chat_id)[-1]


async def test_bare_check_asks_for_the_coin_with_three_coins_and_up_to_three_watched(
    bot: _Bot, tmp_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = _tool(monkeypatch)
    tmp_db.upsert_subscriber(4130, "u", "en")
    for coin in ("DOGE", "BTC", "PEPE", "WIF", "ARB"):
        tmp_db.add_watch(4130, coin, "4h", "BINANCE", "calls")
    await bot.say(4130, "/check")
    prompt = _last(bot, 4130)
    assert prompt.text == COPY_V3["which_coin"]
    assert _labels(prompt.markup) == [["BTC", "ETH", "SOL"], ["DOGE", "PEPE", "WIF"]]
    assert tool.calls == [] and _check_rows(tmp_db, 4130) == 0


async def test_tap_a_coin_then_a_side_and_the_answer_follows(
    bot: _Bot, tmp_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = _tool(monkeypatch)
    await bot.say(4131, "/check")
    prompt = _last(bot, 4131)
    await bot.tap(prompt, "BTC")
    assert prompt.text == COPY_V3["which_side"]
    assert _labels(prompt.markup) == [[COPY_V3["long"], COPY_V3["short"]]]
    assert tool.calls == [] and _check_rows(tmp_db, 4131) == 0  # picking uses no alert
    await bot.tap(prompt, "🟢 Long")
    assert COPY_V3["checking"] in prompt.edits
    assert prompt.text.startswith("✅ GO — BTC long, $1,000 order, 8h hold")
    assert _labels(prompt.markup) == COPY_V3["buttons"]
    assert tool.calls == [("pre_trade_check", {"coin": "BTC", "side": "long", "sizeUsd": 1000})]
    assert _check_rows(tmp_db, 4131) == 1


async def test_a_typed_line_answers_straight_away(
    bot: _Bot, tmp_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = _tool(monkeypatch)
    await bot.say(4132, "/check btc LONG 2k 10x")
    (answer,) = bot.world.bot_msgs(4132)
    assert answer.text == "⏳ Checking BTC long…" or answer.edits  # shown first, then edited
    assert answer.text.startswith("✅ GO — BTC long, $2,000 order, 10x, 8h hold")
    assert tool.calls == [("pre_trade_check",
                           {"coin": "BTC", "side": "long", "sizeUsd": 2000, "leverage": 10})]
    assert _check_rows(tmp_db, 4132) == 1


async def test_a_size_button_rechecks_in_place_and_uses_one_alert(
    bot: _Bot, tmp_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = _tool(monkeypatch)
    await bot.say(4133, "/check BTC long")
    answer = _last(bot, 4133)
    await bot.tap(answer, "$10,000")
    assert len(bot.world.bot_msgs(4133)) == 1  # the same message, edited
    assert tool.calls[-1][1] == {"coin": "BTC", "side": "long", "sizeUsd": 10000}
    assert answer.text.startswith("✅ GO — BTC long, $10,000 order, 8h hold")
    assert _labels(answer.markup)[0] == ["$100", "$1,000", "$10,000 ✓", "Others"]
    assert _check_rows(tmp_db, 4133) == 2  # IC4: a delivered re-check is an answer


async def test_the_button_in_use_does_nothing_and_the_stop_in_use_comes_off(
    bot: _Bot, tmp_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = _tool(monkeypatch)
    await bot.say(4134, "/check BTC long")
    answer = _last(bot, 4134)
    await bot.tap(answer, "$1,000 ✓")
    await bot.tap(answer, "No leverage ✓")
    assert len(tool.calls) == 1 and _check_rows(tmp_db, 4134) == 1
    await bot.tap(answer, "Stop 2%")
    assert tool.calls[-1][1]["stopPct"] == 2
    await bot.tap(answer, "Stop 2% ✓")
    assert "stopPct" not in tool.calls[-1][1]
    assert _check_rows(tmp_db, 4134) == 3


@pytest.mark.parametrize("row,prompt,typed,arg,want,label", [
    (0, "Fill $...", "2.5k", "sizeUsd", 2500, "$2,500 ✓"),
    (1, "Fill ..x", "3 x", "leverage", 3, "3x ✓"),
    (2, "Fill Stop .. %", "sl 1,5", "stopPct", 1.5, "Stop 1.5% ✓"),
], ids=["size", "leverage", "stop"])
async def test_each_others_row_prompts_and_the_reply_rechecks_in_place(
    bot: _Bot, tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
    row: int, prompt: str, typed: str, arg: str, want: float, label: str,
) -> None:
    tool = _tool(monkeypatch)
    await bot.say(4135, "/check BTC long")
    answer = _last(bot, 4135)
    assert answer.markup.inline_keyboard[row][-1].text == "Others"
    await bot.tap(answer, "Others", row=row)
    asked = _last(bot, 4135)
    assert asked.text == prompt and isinstance(asked.markup, ForceReply)
    assert tool.calls and len(tool.calls) == 1 and _check_rows(tmp_db, 4135) == 1  # a prompt: none
    await bot.reply(asked, typed)
    assert tool.calls[-1][1][arg] == want
    assert label in [b for r in _labels(answer.markup) for b in r]
    assert answer.text.startswith("✅ GO — BTC long")
    assert _check_rows(tmp_db, 4135) == 2


async def test_an_unreadable_reply_gets_the_same_prompt_again_with_no_new_words(
    bot: _Bot, tmp_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = _tool(monkeypatch)
    await bot.say(4136, "/check BTC long")
    answer = _last(bot, 4136)
    await bot.tap(answer, "Others", row=0)
    asked = _last(bot, 4136)
    await bot.reply(asked, "a lot")
    again = _last(bot, 4136)
    assert again is not asked and again.text == "Fill $..." and isinstance(again.markup, ForceReply)
    await bot.reply(again, "500,000,000")  # above the tool's maximum
    third = _last(bot, 4136)
    assert third.text == "Fill $..."
    assert len(tool.calls) == 1 and _check_rows(tmp_db, 4136) == 1
    await bot.reply(third, "$750")
    assert tool.calls[-1][1]["sizeUsd"] == 750 and answer.text.startswith("✅ GO — BTC long, $750 order")


async def test_a_reply_reaches_the_check_its_prompt_belongs_to(
    bot: _Bot, tmp_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = _tool(monkeypatch)
    await bot.say(4137, "/check BTC long")
    first = _last(bot, 4137)
    await bot.say(4137, "/check ETH short")
    second = _last(bot, 4137)
    await bot.tap(first, "Others", row=0)
    ask_first = _last(bot, 4137)
    await bot.tap(second, "Others", row=0)
    ask_second = _last(bot, 4137)
    await bot.reply(ask_second, "300")
    assert tool.calls[-1][1] == {"coin": "ETH", "side": "short", "sizeUsd": 300}
    assert second.text.startswith("✅ GO — ETH short, $300 order")
    assert first.text.startswith("✅ GO — BTC long, $1,000 order")
    await bot.reply(ask_first, "2500")
    assert tool.calls[-1][1] == {"coin": "BTC", "side": "long", "sizeUsd": 2500}
    assert first.text.startswith("✅ GO — BTC long, $2,500 order")
    assert second.text.startswith("✅ GO — ETH short, $300 order")


async def test_a_reply_to_a_prompt_from_before_a_restart_says_try_again(
    bot: _Bot, tmp_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = _tool(monkeypatch)
    await bot.say(4138, "/check BTC long")
    await bot.tap(_last(bot, 4138), "Others", row=0)
    asked = _last(bot, 4138)
    check.reset_state()  # a restart
    await bot.reply(asked, "2500")
    assert _last(bot, 4138).text == COPY_V3["failed"]
    assert len(tool.calls) == 1 and _check_rows(tmp_db, 4138) == 1


async def test_all_the_numbers_shows_the_same_answer_without_a_second_alert(
    bot: _Bot, tmp_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = _tool(monkeypatch)
    await bot.say(4139, "/check BTC long")
    answer = _last(bot, 4139)
    shown = answer.text
    await bot.tap(answer, "📋 All the numbers")
    res = check.read_answer(LIVE_ANSWER)
    assert isinstance(res, CheckResult)
    assert answer.text == check.render_numbers(CheckRequest("BTC", "long"), res)
    assert answer.text.startswith(shown + "\n\n")  # the answer stays; the detail is beneath
    assert _labels(answer.markup) == COPY_V3["buttons"]
    assert len(tool.calls) == 1 and _check_rows(tmp_db, 4139) == 1
    check.reset_state()  # after a restart the numbers need the tool again: one answer, one alert
    await bot.tap(answer, "📋 All the numbers")
    assert len(tool.calls) == 2 and _check_rows(tmp_db, 4139) == 2


async def test_group_check_points_to_the_private_chat_and_meters_nothing(
    bot: _Bot, tmp_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = _tool(monkeypatch)
    await bot.say(-4140, "/check BTC long", chat_type="supergroup")
    (pointer,) = bot.world.bot_msgs(-4140)
    assert pointer.text == COPY_V3["group"]
    ((button,),) = pointer.markup.inline_keyboard
    assert (button.text, button.url) == (
        COPY_V3["group_button"], "https://t.me/algovaultofficialbot?start=check"
    )
    assert tool.calls == [] and _all_check_rows(tmp_db) == 0
    assert tmp_db.get_subscriber(-4140) is None


async def test_start_check_opens_the_coin_buttons_and_writes_no_source(
    bot: _Bot, tmp_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = _tool(monkeypatch)
    await bot.say(4141, "/start check")
    assert _last(bot, 4141).text == COPY_V3["which_coin"]
    assert tmp_db.get_acquisition_source(4141) is None
    assert tool.calls == [] and _check_rows(tmp_db, 4141) == 0


async def test_a_walled_chat_gets_the_tg_check_wall_at_once(
    bot: _Bot, tmp_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = _tool(monkeypatch)
    _exhaust(tmp_db, 4142)
    for line in ("/check", "/check BTC long"):
        await bot.say(4142, line)
        wall = _last(bot, 4142)
        assert wall.text == quota.build_refusal_text(tmp_db, 4142, get_quota_state(tmp_db, 4142)).text
        _assert_tagged(wall.markup)
    assert tool.calls == [] and _check_rows(tmp_db, 4142) == 0


async def test_a_failed_check_says_try_again_and_uses_no_alert(
    bot: _Bot, tmp_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    _tool(monkeypatch, raises=RuntimeError("HTTP 502"))
    await bot.say(4143, "/check BTC long")
    assert _last(bot, 4143).text == COPY_V3["failed"]
    assert _check_rows(tmp_db, 4143) == 0


async def test_an_unknown_coin_asks_again_and_keeps_the_side(
    bot: _Bot, tmp_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = _tool(monkeypatch, {"error": "coin_not_listed", "code": "coin_not_listed"})
    await bot.say(4144, "/check DOGEE long")
    prompt = _last(bot, 4144)
    assert prompt.text == COPY_V3["unknown_coin"]
    assert _labels(prompt.markup)[0] == ["BTC", "ETH", "SOL"]
    assert _check_rows(tmp_db, 4144) == 0
    tool.answer = LIVE_ANSWER
    await bot.tap(prompt, "BTC")  # the side typed first is kept: straight to the answer
    assert tool.calls[-1][1] == {"coin": "BTC", "side": "long", "sizeUsd": 1000}
    assert prompt.text.startswith("✅ GO — BTC long") and _check_rows(tmp_db, 4144) == 1


# ── the reply handler: its filter, and its place before the wizards ────────────


def _real_reply(text: str, to_text: str, *, chat_type: str = "private", bot: bool = True) -> Update:
    from telegram import MessageEntity

    chat = Chat(id=4150, type=chat_type)
    prompt = Message(message_id=1, date=datetime.now(timezone.utc), chat=chat, text=to_text,
                     from_user=User(id=9, first_name="AlgoVault", is_bot=bot))
    entities = (
        [MessageEntity(MessageEntity.BOT_COMMAND, 0, len(text.split()[0]))]
        if text.startswith("/") else None
    )
    msg = Message(message_id=2, date=datetime.now(timezone.utc), chat=chat, text=text,
                  from_user=User(id=4150, first_name="u", is_bot=False), reply_to_message=prompt,
                  entities=entities)
    return Update(update_id=1, message=msg)


def test_the_reply_filter_takes_only_replies_to_the_three_prompts() -> None:
    for prompt in (COPY_V3["fill_size"], COPY_V3["fill_leverage"], COPY_V3["fill_stop"]):
        assert check.PROMPT_REPLY.check_update(_real_reply("2500", prompt))
    assert not check.PROMPT_REPLY.check_update(_real_reply("2500", "Type a ticker:"))
    assert not check.PROMPT_REPLY.check_update(_real_reply("2500", COPY_V3["fill_size"], bot=False))
    assert not check.PROMPT_REPLY.check_update(
        _real_reply("2500", COPY_V3["fill_size"], chat_type="group")
    )
    assert not check.PROMPT_REPLY.check_update(_real_reply("/list", COPY_V3["fill_size"]))


def test_the_reply_handler_runs_before_the_wizards_and_after_sign_in(tmp_db: Database) -> None:
    from telegram.ext import ConversationHandler

    app = _App()
    register_handlers(app, tmp_db)  # type: ignore[arg-type]
    group0 = [h for h, g in app.captured if g == 0]
    mine = next(i for i, h in enumerate(group0)
                if isinstance(h, MessageHandler) and h.filters is check.PROMPT_REPLY)
    wizards = [i for i, h in enumerate(group0) if isinstance(h, ConversationHandler)]
    assert wizards and mine < min(wizards)
    # sign-in's text handler is group -1 and lets a non-key reply through
    from algovault_bot import signin

    assert not signin.KEY_RE.fullmatch("2500")
    assert any(g == -1 and isinstance(h, MessageHandler) for h, g in app.captured)


# ── rulings 2026-12-20T17:32 — the next message answers a prompt; one check per answer at a time ──


async def test_a_plain_message_that_is_not_a_reply_answers_the_pending_prompt(
    bot: _Bot, tmp_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = _tool(monkeypatch)
    await bot.say(4160, "/check BTC long")
    answer = _last(bot, 4160)
    await bot.tap(answer, "Others", row=1)
    assert _last(bot, 4160).text == "Fill ..x"
    assert await bot.text(4160, "7x")  # not a Telegram reply
    assert tool.calls[-1][1] == {"coin": "BTC", "side": "long", "sizeUsd": 1000, "leverage": 7}
    assert "7x ✓" in [b for r in _labels(answer.markup) for b in r]
    assert _check_rows(tmp_db, 4160) == 2
    # answered: the next plain message is nobody's prompt answer
    assert not await bot.text(4160, "hello")


async def test_with_no_prompt_pending_a_plain_message_is_not_taken(
    bot: _Bot, monkeypatch: pytest.MonkeyPatch
) -> None:
    _tool(monkeypatch)
    await bot.say(4161, "/check BTC long")
    assert not await bot.text(4161, "2500")


async def test_a_command_clears_the_pending_prompt(
    bot: _Bot, tmp_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = _tool(monkeypatch)
    await bot.say(4162, "/check BTC long")
    await bot.tap(_last(bot, 4162), "Others", row=0)
    await bot.say(4162, "/help")
    assert not await bot.text(4162, "2500")
    assert len(tool.calls) == 1 and _check_rows(tmp_db, 4162) == 1


async def test_a_new_check_of_that_answer_clears_its_pending_prompt(
    bot: _Bot, tmp_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = _tool(monkeypatch)
    await bot.say(4163, "/check BTC long")
    answer = _last(bot, 4163)
    await bot.tap(answer, "Others", row=0)
    await bot.tap(answer, "$10,000")
    assert not await bot.text(4163, "2500")
    assert len(tool.calls) == 2 and tool.calls[-1][1]["sizeUsd"] == 10000


async def test_another_flows_button_clears_the_pending_prompt(
    bot: _Bot, monkeypatch: pytest.MonkeyPatch
) -> None:
    _tool(monkeypatch)
    await bot.say(4164, "/check BTC long")
    await bot.tap(_last(bot, 4164), "Others", row=2)
    menu = bot.world.said(4164, "menu")
    menu.markup = InlineKeyboardMarkup.de_json(
        {"inline_keyboard": [[{"text": "Watch", "callback_data": "mnu:watch"}]]}, None
    )
    upd = SimpleNamespace(callback_query=_Q(menu, "mnu:watch"), effective_chat=menu.chat,
                          effective_user=menu.from_user, message=None)
    await bot._before(upd)
    assert not await bot.text(4164, "BTC")  # the wizard's ticker, not a stop


async def test_two_quick_taps_on_one_answer_give_one_call_and_one_row(
    bot: _Bot, tmp_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = _tool(monkeypatch)
    await bot.say(4165, "/check BTC long")
    answer = _last(bot, 4165)
    keyboard = answer.markup
    tool.sleep_s = 0.2
    # both taps land on the keyboard as it was before either check began
    datas = [b.callback_data for b in keyboard.inline_keyboard[0][:3:2]]  # $100 and $10,000
    (h,) = [h for h, _ in bot.handlers if isinstance(h, CallbackQueryHandler)
            and h.pattern is not None and h.pattern.match(datas[0])]
    taps = [SimpleNamespace(callback_query=_Q(answer, d), effective_chat=answer.chat,
                            effective_user=answer.from_user, message=None) for d in datas]
    await asyncio.gather(*(h.callback(t, bot._ctx([])) for t in taps))
    assert len(tool.calls) == 2  # the first /check, then ONE re-check
    assert _check_rows(tmp_db, 4165) == 2
    # and the answer showed "⏳ Checking BTC long…" with no buttons while it ran
    assert COPY_V3["checking"] in answer.edits


# ── review 1 — F1: the forget handler has a group of its own ──────────────────────────────────


def _registered(db: Database) -> list[tuple[Any, int]]:
    app = _App()
    register_handlers(app, db)  # type: ignore[arg-type]
    return app.captured


def test_the_forget_group_is_a_group_of_its_own(tmp_db: Database) -> None:
    from telegram.ext import TypeHandler

    from algovault_bot import chat_member

    captured = _registered(tmp_db)
    (forget,) = [(h, g) for h, g in captured if isinstance(h, TypeHandler)]
    assert forget[1] == check.FORGET_GROUP
    assert check.FORGET_GROUP != chat_member.HANDLER_GROUP
    assert check.FORGET_GROUP not in {g for h, g in captured if h is not forget[0]}


async def test_the_forget_handler_registered_first_still_lets_the_block_be_recorded(
    tmp_db: Database,
) -> None:
    from telegram import Update, User
    from telegram.ext import ApplicationBuilder, ChatMemberHandler, TypeHandler

    from algovault_bot import chat_member

    captured = _registered(tmp_db)
    (forget,) = [h for h, _ in captured if isinstance(h, TypeHandler)]
    (member,) = [h for h, _ in captured if isinstance(h, ChatMemberHandler)]
    app = ApplicationBuilder().token("123456:TESTTOKEN").build()
    app._initialized = True
    app.bot._bot_user = User(id=7, first_name="bot", is_bot=True, username="algovaultofficialbot")
    app.add_handler(forget, group=check.FORGET_GROUP)  # BEFORE the ChatMemberHandler
    app.add_handler(member, group=chat_member.HANDLER_GROUP)
    bot_user = {"id": 7, "is_bot": True, "first_name": "bot", "username": "algovaultofficialbot"}
    payload = {
        "update_id": 4190,
        "my_chat_member": {
            "chat": {"id": 4190, "type": "private", "first_name": "A"},
            "from": {"id": 4190, "is_bot": False, "first_name": "A"},
            "date": 1_797_300_000,
            "old_chat_member": {"user": bot_user, "status": "member"},
            "new_chat_member": {"user": bot_user, "status": "kicked", "until_date": 0},
        },
    }
    await app.process_update(Update.de_json(payload, app.bot))
    with tmp_db._cursor() as cur:
        cur.execute("SELECT update_id, event FROM chat_member_events")
        rows = [tuple(r) for r in cur.fetchall()]
    assert rows == [(4190, "blocked")]


# ── review 1 — F2 in the flow: the chat's watched coins outrank an unknown word ────────────────


async def test_a_typed_line_prefers_the_chats_watched_coin(
    bot: _Bot, tmp_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = _tool(monkeypatch)
    tmp_db.upsert_subscriber(4191, "u", "en")
    tmp_db.add_watch(4191, "PEPE", "1h", "binance", "calls")
    await bot.say(4191, "/check i want to long PEPE")
    assert tool.calls[-1][1]["coin"] == "PEPE"


async def test_a_typed_stop_reaches_the_tool(bot: _Bot, monkeypatch: pytest.MonkeyPatch) -> None:
    tool = _tool(monkeypatch)
    await bot.say(4192, "/check BTC long sl 2")
    assert tool.calls[-1][1] == {"coin": "BTC", "side": "long", "sizeUsd": 1000, "stopPct": 2}


# ── review 1 — F5: unanswered tool calls are capped per chat ──────────────────────────────────

_UNLISTED = {"error": "coin_not_listed", "code": "coin_not_listed"}


async def test_twenty_concurrent_unknown_coin_lines_make_at_most_five_calls(
    bot: _Bot, tmp_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = _tool(monkeypatch, _UNLISTED, sleep_s=0.05)
    await asyncio.gather(*(bot.say(4193, "/check ZZZ long") for _ in range(20)))
    assert len(tool.calls) <= check.UNMETERED_CAP == 5
    assert _check_rows(tmp_db, 4193) == 0
    failed = [m for m in bot.world.bot_msgs(4193) if m.text == COPY_V3["failed"]]
    assert len(failed) >= 20 - check.UNMETERED_CAP  # past the cap: copy §9, no call


async def test_past_the_cap_no_call_until_the_window_moves(
    bot: _Bot, tmp_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [1000.0]
    monkeypatch.setattr(check, "_clock", lambda: now[0])
    tool = _tool(monkeypatch, _UNLISTED)
    for _ in range(5):
        await bot.say(4194, "/check ZZZ long")
    assert len(tool.calls) == 5
    tool.answer = LIVE_ANSWER
    await bot.say(4194, "/check BTC long")  # a good line, but the chat is at the cap
    assert len(tool.calls) == 5 and _check_rows(tmp_db, 4194) == 0
    assert _last(bot, 4194).text == COPY_V3["failed"]
    now[0] += check.UNMETERED_WINDOW_S
    await bot.say(4194, "/check BTC long")
    assert len(tool.calls) == 6 and _check_rows(tmp_db, 4194) == 1


async def test_metered_answers_never_count_toward_the_cap(
    bot: _Bot, tmp_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = _tool(monkeypatch)
    for _ in range(8):
        await bot.say(4195, "/check BTC long")
    assert len(tool.calls) == 8 and _check_rows(tmp_db, 4195) == 8


async def test_the_cap_is_per_chat(bot: _Bot, monkeypatch: pytest.MonkeyPatch) -> None:
    tool = _tool(monkeypatch, _UNLISTED)
    for _ in range(5):
        await bot.say(4196, "/check ZZZ long")
    await bot.say(4197, "/check ZZZ long")
    assert len(tool.calls) == 6



# ── TG-CHECK-W1-R2, CH-G: ONE closed grammar for the typed line (G1–G7) ─────────────────────────

#: G2's VALUE-SHAPED examples, and copy v3 §7's size, leverage and stop forms.
G2_FORMS: Final = (
    "2500", "2,500", "$2,500", "2.5k", "2,5k", "$2k", "2500usd", "95k", "$95,000",
    "3x", "x3", "1,5x", "1,5%", "80",
)
COPY_FORMS: Final = (
    "2500", "2,500", "$2,500", "2.5k", "2500 usd",       # size
    "3", "3x", "3X", "x3", "3 x",                         # leverage
    "1.5", "1.5%", "1,5", "stop 1.5", "sl 1.5",           # stop
)
GRAMMAR_FORMS: Final = tuple(dict.fromkeys(G2_FORMS + COPY_FORMS))
#: How a form is joined to its marker: attached, spaced, `:` and `=` (each tight and spaced).
JOINERS: Final = ("", " ", ":", ": ", " : ", " :", "=", "= ", " = ")
_STOP_WORDS_OF_FORMS: Final = ("stop ", "sl ")
#: R2 review 2: what a word may end with (`sl 2,5k, tp 4`); "" is the form as written.
TRAILING: Final = (",", ";", ".", ":", "!", "?", ")")


def _marked_lines(marker: str, form: str) -> list[str]:
    joiners = JOINERS if not form.startswith(_STOP_WORDS_OF_FORMS) else (" ", ": ", " : ", "= ", " = ")
    lines = []
    for j in joiners:
        for end in ("", *TRAILING):
            marked = f"{marker}{j}{form}{end}"
            lines += [f"{marked} BTC long", f"BTC {marked} long", f"BTC long {marked}"]
    return lines


@pytest.mark.parametrize("marker", STOP_MARKERS + TARGET_MARKERS)
@pytest.mark.parametrize("form", GRAMMAR_FORMS)
def test_grammar_property_1_a_marked_value_never_reaches_the_size_or_the_leverage(
    marker: str, form: str
) -> None:
    """G3/G4: whatever the marker, the join and the place, the size stays $1,000 and the leverage
    unset. Under a stop marker the stop is parse_value("stop", form); under a target marker there
    is none (unless the form itself is a stop, like `sl 1.5`)."""
    if marker in STOP_MARKERS or form.startswith(_STOP_WORDS_OF_FORMS):
        want_stop = parse_value("stop", form)
    else:
        want_stop = None
    for line in _marked_lines(marker, form):
        got = parse_line(line.split())
        assert (got.coin, got.side, got.size_usd, got.leverage, got.stop_pct) == (
            "BTC", "long", 1000, None, want_stop,
        ), line


#: G5: each unmarked form and the reader it routes to (written out, not derived from the code).
UNMARKED_KIND: Final[dict[str, str]] = {
    "2500": "size", "2,500": "size", "$2,500": "size", "2.5k": "size", "2,5k": "size",
    "$2k": "size", "2500usd": "size", "95k": "size", "$95,000": "size", "80": "size",
    "2500 usd": "size", "3": "size", "1.5": "size", "1,5": "size", "2.5kusd": "size",
    "0": "size", "200,000,000": "size",
    "3x": "leverage", "x3": "leverage", "1,5x": "leverage", "3X": "leverage", "3 x": "leverage",
    "$5x": "leverage", "500x": "leverage",
    "1,5%": "none", "1.5%": "none", "$5%": "none",
}


def test_grammar_property_2_covers_every_unmarked_form() -> None:
    marked = {f for f in GRAMMAR_FORMS if f.startswith(_STOP_WORDS_OF_FORMS)}
    assert set(GRAMMAR_FORMS) - marked <= set(UNMARKED_KIND)


@pytest.mark.parametrize("form,kind", sorted(UNMARKED_KIND.items()))
def test_grammar_property_2_an_unmarked_value_reads_as_its_reader_reads_it(
    form: str, kind: str
) -> None:
    size = parse_value("size", form) if kind == "size" else None
    leverage = parse_value("leverage", form) if kind == "leverage" else None
    for end in ("", *TRAILING):
        got = parse_line(f"BTC long {form}{end}".split())
        assert (got.coin, got.side, got.size_usd, got.leverage, got.stop_pct) == (
            "BTC", "long", 1000 if size is None else size, leverage, None,
        ), form + end


@pytest.mark.parametrize("token", [*G2_FORMS, "$5x", "2.5kusd", "sl95k", "tp$110k", "stop-loss:2,5%"])
def test_grammar_value_shaped_and_marked_tokens_are_never_split(token: str) -> None:
    assert check._tokens([token]) == [token]
    for end in TRAILING:  # R2 review 2: the stripped word is kept whole
        assert check._tokens([token + end]) == [token], token + end
    assert check._tokens(["(" + token]) == [token]


@pytest.mark.parametrize("line,coin", [
    ("1INCH long", "1INCH"), ("1000PEPE short", "1000PEPE"), ("SLP long", "SLP"), ("XRP long", "XRP"),
    ("long 95k", None), ("long sl 2", None), ("long $5x", None),
    ("long s/l 2", None), ("long t/p 3x", None), ("long takeprofit 110k", None), ("TGT long", "TGT"),
])
def test_grammar_markers_and_value_shaped_tokens_are_never_coins(line: str, coin: str | None) -> None:
    assert parse_line(line.split()).coin == coin


def test_the_size_reader_reads_thousands_before_a_usd_suffix_as_the_line_always_did() -> None:
    """R2 routes every size through parse_value("size"); W1's line read `2.5kusd` as $2,500, so
    the reader does too (G5: exactly as W1 reads it)."""
    for text in ("2.5kusd", "2.5kUSDT", "$2.5kusdc", "2.5k usd", "2.5k"):
        assert parse_value("size", text) == 2500, text



# ── R2 ruling 18:23 — each reader accepts only its own unit ──────────────────────────────────────

#: Each G2 form (plus a few more) and the units it carries, written out.
FORM_UNITS: Final[dict[str, frozenset[str]]] = {
    "2500": frozenset(), "2,500": frozenset(), "80": frozenset(),
    "$2,500": frozenset({"$"}), "$95,000": frozenset({"$"}), "$2": frozenset({"$"}),
    "2.5k": frozenset({"k"}), "2,5k": frozenset({"k"}), "95k": frozenset({"k"}),
    "$2k": frozenset({"$", "k"}), "2500usd": frozenset({"usd"}), "2kusdt": frozenset({"k", "usd"}),
    "2500 usd": frozenset({"usd"}),
    "3x": frozenset({"x"}), "x3": frozenset({"x"}), "1,5x": frozenset({"x"}), "3 x": frozenset({"x"}),
    "$5x": frozenset({"$", "x"}),
    "1,5%": frozenset({"%"}), "1.5%": frozenset({"%"}), "1.5 %": frozenset({"%"}),
}
#: The units each reader refuses (the ruling, verbatim in sets).
FOREIGN_UNITS: Final[dict[str, frozenset[str]]] = {
    "stop": frozenset({"k", "$", "x", "usd"}),
    "leverage": frozenset({"$", "k", "%", "usd"}),
    "size": frozenset({"x", "%"}),
}


def test_grammar_property_3_covers_g2() -> None:
    assert set(G2_FORMS) <= set(FORM_UNITS)


@pytest.mark.parametrize("field", ["size", "leverage", "stop"])
@pytest.mark.parametrize("form", sorted(FORM_UNITS))
def test_grammar_property_3_a_foreign_unit_gives_none(field: str, form: str) -> None:
    """A token carrying another reader's unit is None for this reader; its own units read."""
    got = parse_value(field, form)  # type: ignore[arg-type]
    if FORM_UNITS[form] & FOREIGN_UNITS[field]:
        assert got is None, (field, form)
        return
    lo, hi = {"size": (0.01, check.SIZE_MAX_USD), "leverage": (check.LEVERAGE_MIN, check.LEVERAGE_MAX),
              "stop": (check.STOP_MIN_PCT, check.STOP_MAX_PCT)}[field]
    magnitude = FORM_MAGNITUDE[form]
    assert got == (magnitude if lo <= magnitude <= hi else None), (field, form)


#: What each form's number is, units applied (written out).
FORM_MAGNITUDE: Final[dict[str, float]] = {
    "2500": 2500, "2,500": 2500, "80": 80, "$2,500": 2500, "$95,000": 95000, "$2": 2,
    "2.5k": 2500, "2,5k": 2500, "95k": 95000, "$2k": 2000, "2500usd": 2500, "2kusdt": 2000,
    "2500 usd": 2500, "3x": 3, "x3": 3, "1,5x": 1.5, "3 x": 3, "$5x": 5,
    "1,5%": 1.5, "1.5%": 1.5, "1.5 %": 1.5,
}


#: Copy v3 §7's approved prompt forms and what each read at 3a2113b — pinned byte for byte.
APPROVED_PROMPT_FORMS: Final = [
    *[("size", t, 2500) for t in ("2500", "2,500", "$2,500", "2.5k", "2500 usd", "2500 USD")],
    *[("leverage", t, 3) for t in ("3", "3x", "3X", "x3", "3 x")],
    *[("stop", t, 1.5) for t in ("1.5", "1.5%", "1,5", "stop 1.5", "sl 1.5", "SL 1.5 please")],
]


@pytest.mark.parametrize("field,text,want", APPROVED_PROMPT_FORMS)
def test_every_approved_prompt_form_reads_as_before(field: str, text: str, want: float) -> None:
    assert parse_value(field, text) == want  # type: ignore[arg-type]


@pytest.mark.parametrize("field,text", [
    ("stop", "2.5k"), ("stop", "3x"), ("stop", "$2"), ("stop", "2500 usd"),
    ("leverage", "$5"), ("leverage", "5%"), ("leverage", "2k"), ("leverage", "5 usd"),
    ("size", "3x"), ("size", "5%"), ("size", "x3"),
])
def test_a_reply_in_another_readers_unit_is_none(field: str, text: str) -> None:
    assert parse_value(field, text) is None  # type: ignore[arg-type]


async def test_the_stop_prompt_asks_again_on_a_price_level(
    bot: _Bot, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = _tool(monkeypatch)
    await bot.say(4198, "/check ETH long")
    await bot.tap(_last(bot, 4198), "Others", row=2)
    asked = _last(bot, 4198)
    await bot.reply(asked, "2.5k")
    again = _last(bot, 4198)
    assert again is not asked and again.text == "Fill Stop .. %"
    assert len(tool.calls) == 1



# ── R2 review 1 — F1: a unit word joins one reader's number; a spaced x between two numbers ───────


@pytest.mark.parametrize("words,want", [
    (["$1000", "x", "10"], ["$1000", "x10"]),
    (["1000", "x", "10"], ["1000", "x10"]),
    (["3", "x", "1000"], ["3x", "1000"]),
    (["3", "x", "10"], ["3", "x10"]),
    (["$1000", "x"], ["$1000", "x"]),                 # {$, x} is two readers' units: no join
    (["2500", "usd"], ["2500usd"]), (["3", "x"], ["3x"]), (["1.5", "%"], ["1.5%"]),
    (["$", "2500"], ["$2500"]), (["sl3", "x"], ["sl3x"]), (["x", "3"], ["x3"]),
    (["2.5", "k", "usd"], ["2.5kusd"]),
    (["usd", "2"], ["usd2"]), (["USDT", "2500"], ["USDT2500"]), (["2,5k,", "tp"], ["2,5k", "tp"]),
    (["tp;", "95k."], ["tp", "95k"]), (["tp...", "(2%)"], ["tp", "2%"]), (["...", "?", ":"], []),
])
def test_a_unit_word_joins_only_one_readers_number(words: list[str], want: list[str]) -> None:
    assert check._tokens(words) == want


# ── R2 review 1 — F2: G3 amended; grammar property 4 ─────────────────────────────────────────────

CONNECTORS: Final = ("at", "@", "is", "to", "~", "-", "->", "around", "near", "at about", "of", "=", ":")


def _g4_stop(marker: str, form: str) -> float | None:
    return parse_value("stop", form) if marker in STOP_MARKERS else None


@pytest.mark.parametrize("marker", STOP_MARKERS + TARGET_MARKERS)
@pytest.mark.parametrize("form", G2_FORMS)
def test_grammar_property_4_a_marker_takes_its_value_across_connectors_and_in_either_order(
    marker: str, form: str
) -> None:
    want = ("BTC", "long", 1000, None, _g4_stop(marker, form))
    lines = []
    for end in ("", *TRAILING):
        lines += [f"BTC long {marker} {c} {form}{end}" for c in CONNECTORS]
        lines += [f"{marker} {c} {form}{end} BTC long" for c in CONNECTORS]
        lines += [f"BTC long {form}{end} {marker}", f"BTC long with a {form}{end} {marker}",
                  f"{form}{end} {marker} BTC long"]
    for line in lines:
        got = parse_line(line.split())
        assert (got.coin, got.side, got.size_usd, got.leverage, got.stop_pct) == want, line


def test_g3_never_gives_a_marker_a_value_another_marker_took() -> None:
    got = parse_line("BTC long tp sl 2".split())
    assert (got.size_usd, got.stop_pct) == (1000, 2)  # tp: sl's 2 is taken, nothing before it
    got = parse_line("BTC long sl tp 3".split())
    assert (got.size_usd, got.stop_pct) == (1000, None)


def test_g3_phase_3_a_marker_with_nothing_takes_the_nearest_free_value_after_it() -> None:
    got = parse_line("BTC long sl tp 95k 105k".split())  # tp: 95k; sl: 105k, past tp
    assert (got.size_usd, got.leverage, got.stop_pct) == (1000, None, None)
    got = parse_line("BTC long sl tp 3 2%".split())
    assert (got.size_usd, got.leverage, got.stop_pct) == (1000, None, 2)


# ── R2 review 1 — F3: a leading minus; a usd prefix ─────────────────────────────────────────────


@pytest.mark.parametrize("field,text,want", [
    ("stop", "-1.5", 1.5), ("stop", "-1.5%", 1.5), ("stop", "- 1.5", 1.5),
    ("size", "-2500", None), ("leverage", "-3", None), ("leverage", "-3x", None),
    ("size", "usd2500", 2500), ("size", "usdt2500", 2500), ("size", "€2500", None),
    ("stop", "usd2", None), ("leverage", "usd3", None),
    # R2 review 2: a usd typed as its own word before the number is a prefix too
    ("stop", "usd 2", None), ("leverage", "usd 3", None), ("size", "usd 2500", 2500),
    ("stop", "USDT 2", None), ("size", "usdc 2500", 2500), ("stop", "1,5%,", 1.5),
])
def test_a_minus_is_dropped_by_the_stop_reader_only_and_usd_prefixes_a_size(
    field: str, text: str, want: float | None
) -> None:
    assert parse_value(field, text) == want  # type: ignore[arg-type]



# ── R2 review 2 — grammar property 5: the gate for the marked-value class ───────────────────────

FUZZ_SEED: Final = 2026_12_20
FUZZ_LINES: Final = 10_000


#: TG-FORGIVING-W1 (review 3, F2/F3): the fuzz's wider alphabet — minus and usd-prefix forms and
#: spaced units on top of GRAMMAR_FORMS; multi-character tails, `…`, quotes and an emoji; leading
#: brackets and quotes. Written out, not derived from the tokenizer.
FUZZ_FORMS: Final = GRAMMAR_FORMS + (
    "-2%", "-1.5", "-2500", "-3x", "-$2,500", "usd2500", "usdt2,500", "usd 2500", "USDC 2.5k",
    "x 3", "$ 2500", "95 k", "2.5 k usd", "1.5 %",
)
FUZZ_TAILS: Final = ("", *TRAILING, "…", '"', "'", "”", "’", "🚀", "🔥🔥", "!!", "?!", "...", "),",
                     ".)", "!)", '".', "…🚀", "✅", "❤️")
FUZZ_LEADS: Final = ("", "(", "[", "{", '"', "'", "“", "«")
#: A word that is two words (`2.5 k usd`) never takes an attached join: `sl2.5 k usd` is not a form.
_SPACED_FORMS: Final = tuple(f for f in FUZZ_FORMS if " " in f)


def _fuzz_group(rng: random.Random) -> str:
    marker = rng.choice(STOP_MARKERS + TARGET_MARKERS)
    form = rng.choice(FUZZ_FORMS)
    joins = [" "] if form.startswith(_STOP_WORDS_OF_FORMS) or form in _SPACED_FORMS else ["", " "]
    join = rng.choice(joins + [f" {c} " for c in CONNECTORS])
    return f"{rng.choice(FUZZ_LEADS)}{marker}{join}{form}{rng.choice(FUZZ_TAILS)}"


def _fuzz_lines() -> list[tuple[str, str, str]]:
    rng = random.Random(FUZZ_SEED)
    out = []
    for _ in range(FUZZ_LINES):
        coin, side = rng.choice(("BTC", "ETH", "SOL")), rng.choice(("long", "short"))
        dressed = [f"{rng.choice(FUZZ_LEADS)}{w}{rng.choice(FUZZ_TAILS)}" for w in (coin, side)]
        parts = [*dressed, *(_fuzz_group(rng) for _ in range(rng.randint(1, 3)))]
        rng.shuffle(parts)
        out.append((" ".join(parts), coin, side))
    return out


def test_grammar_property_5_alphabet_holds_every_review_3_class() -> None:
    """The wider alphabet is the property's subject, so its vacuity guard sits where it is built:
    each review 3 class is present in the corpus, not only in the tuples."""
    corpus = " ".join(line for line, _, _ in _fuzz_lines())
    for needle in ("…", '"', "🚀", "!!", "-2%", "usd2500", "x 3", "$ 2500", "95 k", "(", "«"):
        assert needle in corpus, needle


def test_grammar_property_5_a_seeded_fuzz_never_sizes_or_levers_a_marked_value() -> None:
    """The gate the build law requires after the 5th same-class fix: 10,000 seeded lines of a coin,
    a side and 1-3 groups (marker, connector, a G2, copy, minus, usd-prefix or spaced form, a tail
    of one or more characters, a leading bracket or quote) in any order, the coin and the side
    dressed the same way. Every line keeps bar (a): size $1,000 and no leverage."""
    lines = _fuzz_lines()
    assert len(set(lines)) > 9_000  # the corpus is built here, so its vacuity guard is too
    started = time.perf_counter()
    bad = []
    for line, coin, side in lines:
        got = parse_line(line.split())
        if (got.coin, got.side, got.size_usd, got.leverage) != (coin, side, 1000, None):
            bad.append((line, got.coin, got.side, got.size_usd, got.leverage))
    elapsed = time.perf_counter() - started
    assert not bad, f"{len(bad)} of {FUZZ_LINES} lines: {bad[:10]}"
    assert elapsed < 10, elapsed
