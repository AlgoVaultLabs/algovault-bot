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
import re
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from telegram import InlineKeyboardMarkup, Message
from telegram.ext import CallbackQueryHandler

from algovault_bot import capabilities as cap
from algovault_bot import check, keyboards, quota
from algovault_bot.check import CheckCopy, CheckError, CheckRequest, CheckResult
from algovault_bot.db import ALLOWED_ALERT_SOURCES, Database
from algovault_bot.handlers import register_handlers
from algovault_bot.quota import FREE_TIER_MONTHLY_QUOTA, consume_quota, get_quota_state

REPO = Path(__file__).resolve().parent.parent
SRC = REPO / "src" / "algovault_bot"

#: One live answer (BTC long $1,000, 2026-12-20 08:50 UTC, through the Algovault connector),
#: trimmed to the fields the bot reads plus two it must ignore (`regime`, `ledger`).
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
    failed="failed",
)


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


def test_the_result_model_takes_only_the_six_fields() -> None:
    res = check.read_answer(LIVE_ANSWER)
    assert isinstance(res, CheckResult)
    assert {f for f in CheckResult.__dataclass_fields__} == {
        "decision", "reasons", "rules", "best_venue", "calc", "venues",
    }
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
    _Tool({"error": "coin_not_listed", "code": "coin_not_listed"}),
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
