"""TG-REGIME-15M-W1 — the bot reads get_market_regime at the timeframe it is served, and says so.

CH1: ONE mapping (`regime_timeframes.resolve_regime_tf`) fed by `GET /capabilities`
`tools[].timeframes` (live -> committed snapshot -> the 1h/4h/1d fallback), the C5/C6 copy rendered
from the served set, and the C7 line on a /regime reply or regime alert whose read differs from the
asked timeframe.

Every test that feeds a served set resets the module cache before AND after, so no synthetic set
can leak into a later test's copy.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime, timezone
from typing import Any

import httpx
import pytest

from algovault_bot import alert_engine, handlers, messages
from algovault_bot import capabilities as cap
from algovault_bot import dispatch_schedule as ds
from algovault_bot import regime_timeframes as rtf
from algovault_bot.alert_engine import WatchRow, format_regime_alert, process_one_row
from algovault_bot.db import Database
from algovault_bot.handlers import handle_regime
from algovault_bot.mcp_client import McpError
from algovault_bot.quota import get_quota_state
from algovault_bot.validators import TF_SECONDS, TIMEFRAMES

SERVED_4 = ("15m", "1h", "4h", "1d")
FALLBACK = ("1h", "4h", "1d")

# The finest served timeframe at or above the asked one; above the coarsest -> the coarsest.
EXPECTED_SERVED_4 = {
    "1m": "15m", "3m": "15m", "5m": "15m", "15m": "15m",
    "30m": "1h", "1h": "1h",
    "2h": "4h", "4h": "4h",
    "8h": "1d", "12h": "1d", "1d": "1d",
}
EXPECTED_FALLBACK = {
    "1m": "1h", "3m": "1h", "5m": "1h", "15m": "1h", "30m": "1h", "1h": "1h",
    "2h": "4h", "4h": "4h",
    "8h": "1d", "12h": "1d", "1d": "1d",
}


def _caps(regime_tfs: Any = None, *, include_regime: bool = True) -> dict[str, Any]:
    """A minimal /capabilities projection. `regime_tfs=None` leaves get_market_regime WITHOUT a
    `timeframes` field (a server older than REGIME-15M-SERVE-W1)."""
    tools: list[dict[str, Any]] = [
        {"name": "get_trade_call", "canonical": "get_trade_call", "channels": {"bot": True},
         "timeframes": sorted(TIMEFRAMES, key=TF_SECONDS.__getitem__)},
    ]
    if include_regime:
        regime: dict[str, Any] = {
            "name": "get_market_regime", "canonical": "get_market_regime", "channels": {"bot": True},
        }
        if regime_tfs is not None:
            regime["timeframes"] = regime_tfs
        tools.append(regime)
    return {"server": "x", "version": "t", "tools": tools}


@pytest.fixture(autouse=True)
def _fresh_regime_cache() -> Any:
    rtf._reset_regime_timeframes_cache()
    yield
    rtf._reset_regime_timeframes_cache()


def _serve(monkeypatch: pytest.MonkeyPatch, caps: dict[str, Any]) -> list[int]:
    """Feed `caps` as what `fetch_capabilities` returns; count the fetches."""
    calls: list[int] = []

    def _fake(url: str | None = None) -> dict[str, Any]:
        calls.append(1)
        return caps

    monkeypatch.setattr(rtf, "fetch_capabilities", _fake)
    return calls


class _Resp:
    def __init__(self, payload: dict[str, Any]) -> None:
        self._p = payload

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict[str, Any]:
        return self._p


def _fallback_events(caplog: pytest.LogCaptureFixture) -> int:
    n = 0
    for rec in caplog.records:
        try:
            if json.loads(rec.getMessage()).get("event") == "regime_tfs_fallback":
                n += 1
        except (ValueError, AttributeError):
            continue
    return n


# ── derive: get_market_regime's timeframes from the projection ─────────────────────────────────


def test_derive_reads_get_market_regime_timeframes_in_duration_order() -> None:
    assert rtf.derive_regime_timeframes(_caps(list(SERVED_4))) == SERVED_4
    assert rtf.derive_regime_timeframes(_caps(["1d", "15m", "4h", "1h"])) == SERVED_4


def test_derive_is_none_when_absent_or_empty() -> None:
    assert rtf.derive_regime_timeframes(_caps(include_regime=False)) is None
    assert rtf.derive_regime_timeframes(_caps(None)) is None
    assert rtf.derive_regime_timeframes(_caps([])) is None
    assert rtf.derive_regime_timeframes(_caps("15m,1h")) is None
    assert rtf.derive_regime_timeframes({}) is None


def test_derive_drops_strings_it_does_not_know() -> None:
    assert rtf.derive_regime_timeframes(_caps(["15m", "45m", "2w", 7, None, "1h"])) == ("15m", "1h")
    assert rtf.derive_regime_timeframes(_caps(["45m", "2w"])) is None


# ── the three tiers ──────────────────────────────────────────────────────────────────────────


def test_tier1_live_capabilities(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cap.httpx, "get", lambda *a, **k: _Resp(_caps(list(SERVED_4))))
    assert rtf.regime_timeframes() == SERVED_4


def test_tier2_committed_snapshot_when_live_is_down(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        cap.httpx, "get", lambda *a, **k: (_ for _ in ()).throw(httpx.ConnectError("down"))
    )
    assert rtf.regime_timeframes() == SERVED_4  # the refreshed snapshot serves 15m


def test_tier3_fallback_logged_once_per_refresh(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(
        cap.httpx, "get", lambda *a, **k: (_ for _ in ()).throw(httpx.ConnectError("down"))
    )
    monkeypatch.setattr(cap, "_FALLBACK_PATH", tmp_path / "missing.json")
    caplog.set_level(logging.WARNING)
    assert rtf.regime_timeframes() == FALLBACK
    assert rtf.regime_timeframes() == FALLBACK  # cached: no second refresh, no second line
    assert _fallback_events(caplog) == 1
    assert rtf.regime_timeframes(force=True) == FALLBACK
    assert _fallback_events(caplog) == 2


def test_live_server_without_the_field_reads_the_fallback_not_the_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A live server that answers WITHOUT get_market_regime `timeframes` predates 15m; it is the
    authority, so the snapshot's 15m must not be trusted over it."""
    monkeypatch.setattr(cap.httpx, "get", lambda *a, **k: _Resp(_caps(None)))
    assert rtf.regime_timeframes() == FALLBACK


def test_cache_follows_the_rank_lenses_ttl_pattern(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _serve(monkeypatch, _caps(list(SERVED_4)))
    assert rtf.regime_timeframes() == SERVED_4
    assert rtf.regime_timeframes() == SERVED_4
    assert len(calls) == 1
    assert rtf.regime_timeframes(force=True) == SERVED_4
    assert len(calls) == 2
    monkeypatch.setattr(rtf, "_REGIME_TIMEFRAMES_TTL", 0.0)
    rtf.regime_timeframes()
    assert len(calls) == 3


def test_committed_snapshot_serves_15m() -> None:
    snap = cap._load_fallback_snapshot()
    assert snap is not None
    served = rtf.derive_regime_timeframes(snap)
    assert served is not None and "15m" in served


# ── resolve: the finest served timeframe at or above the asked one ────────────────────────────


def test_the_expected_tables_cover_every_timeframe() -> None:
    assert set(EXPECTED_SERVED_4) == set(TIMEFRAMES)
    assert set(EXPECTED_FALLBACK) == set(TIMEFRAMES)


@pytest.mark.parametrize("asked", sorted(TIMEFRAMES, key=TF_SECONDS.__getitem__))
def test_resolve_every_timeframe_against_both_sets(
    asked: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert rtf.resolve_regime_tf(asked, SERVED_4) == EXPECTED_SERVED_4[asked]
    assert rtf.resolve_regime_tf(asked, FALLBACK) == EXPECTED_FALLBACK[asked]
    # …and the default argument reads the served set.
    _serve(monkeypatch, _caps(list(SERVED_4)))
    assert rtf.resolve_regime_tf(asked) == EXPECTED_SERVED_4[asked]


def test_resolve_above_the_coarsest_reads_the_coarsest() -> None:
    assert rtf.resolve_regime_tf("4h", ("15m", "1h")) == "1h"
    assert rtf.resolve_regime_tf("1d", ("15m",)) == "15m"


# ── C6: rendered from the served set, never typed (C5 left with the usage wall) ───────────────


C6_SERVED_4 = "the market's mood, 15m/1h/4h/1d (default BTC 1h Binance)"
REGIME_BTC_TITLE = "📊 Regime — BTC 1h on BINANCE"


# TG-FORGIVING-W1 (ruling Q1 A): these three used a coin alone as the bad-input fixture for the C5
# usage wall, which that wave deleted ("format walls go"). Under copy rule 4 a coin alone takes the
# defaults, so each now asserts that after-state under its served set; every C6 /help assertion is
# unchanged.
def _regime_asks(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, str]]:
    asked: list[tuple[str, str, str]] = []

    def _fake(coin: str, tf: str, exchange: str) -> dict[str, Any]:
        asked.append((coin, tf, exchange))
        return {"regime": "RANGING", "confidence": 40}

    monkeypatch.setattr(handlers, "_regime_via_mcp", _fake)
    return asked


def test_coin_alone_runs_btc_1h_and_c6_verbatim_for_the_served_set(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    _serve(monkeypatch, _caps(list(SERVED_4)))
    asked = _regime_asks(monkeypatch)
    reply = handle_regime(tmp_db, 1, "u", "en", ["BTC"])
    assert asked == [("BTC", "1h", "BINANCE")]
    assert str(reply).startswith(REGIME_BTC_TITLE)
    assert C6_SERVED_4 in messages.help_message(200, 100)


def test_coin_alone_runs_btc_1h_and_c6_renders_a_synthetic_five_element_set(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No literal remains: a set no copy ever typed renders through /help."""
    _serve(monkeypatch, _caps(["5m", "15m", "1h", "4h", "1d"]))
    asked = _regime_asks(monkeypatch)
    reply = handle_regime(tmp_db, 1, "u", "en", ["BTC"])
    assert asked == [("BTC", "1h", "BINANCE")]
    assert str(reply).startswith(REGIME_BTC_TITLE)
    help_text = messages.help_message(200, 100)
    assert "the market's mood, 5m/15m/1h/4h/1d (default BTC 1h Binance)" in help_text
    assert "15m/1h/4h/1d (default" not in help_text.replace("5m/15m/1h/4h/1d", "")


def test_coin_alone_runs_btc_1h_for_the_fallback_set(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    _serve(monkeypatch, _caps(None))
    asked = _regime_asks(monkeypatch)
    reply = handle_regime(tmp_db, 1, "u", "en", ["BTC"])
    assert asked == [("BTC", "1h", "BINANCE")]
    assert str(reply).startswith(REGIME_BTC_TITLE)
    assert "the market's mood, 1h/4h/1d (default BTC 1h Binance)" in messages.help_message(200, 100)


# ── C7: the read differs from the asked timeframe → one line; equal → none ────────────────────


C7_15M = "Read at 15m — regime runs on 15m, 1h, 4h and 1d."


def _regime_reply(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch, args: list[str]
) -> tuple[str, list[str]]:
    seen: list[str] = []

    def _fake(coin: str, tf: str, exchange: str) -> dict[str, Any]:
        seen.append(tf)
        return {"regime": "RANGING", "confidence": 50, "suggestion": "wait for a break"}

    monkeypatch.setattr(handlers, "_regime_via_mcp", _fake)
    return handle_regime(tmp_db, 1, "u", "en", args), seen


def test_c7_on_a_reply_read_finer_than_asked(tmp_db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    _serve(monkeypatch, _caps(list(SERVED_4)))
    reply, seen = _regime_reply(tmp_db, monkeypatch, ["BTC", "5m"])
    assert seen == ["15m"]
    assert reply.splitlines()[0] == "📊 Regime — BTC 15m on BINANCE"  # titled by the read
    assert reply.count(C7_15M) == 1
    assert sum(1 for line in reply.splitlines() if line.startswith("Read at ")) == 1


def test_no_c7_when_the_read_is_the_asked_timeframe(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    _serve(monkeypatch, _caps(list(SERVED_4)))
    for asked in ("15m", "1h", "4h", "1d"):
        reply, seen = _regime_reply(tmp_db, monkeypatch, ["BTC", asked])
        assert seen == [asked]
        assert "Read at" not in reply
    # /regime BTC 1h keeps the pre-wave shape exactly.
    reply, _ = _regime_reply(tmp_db, monkeypatch, ["BTC", "1h"])
    assert reply == "📊 Regime — BTC 1h on BINANCE\n\n↔️ RANGING · conf 50\n💡 wait for a break"


def test_c7_on_the_fallback_set(tmp_db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    _serve(monkeypatch, _caps(None))
    reply, seen = _regime_reply(tmp_db, monkeypatch, ["BTC", "15m"])
    assert seen == ["1h"]
    assert "Read at 1h — regime runs on 1h, 4h and 1d." in reply


def _row(tf: str) -> WatchRow:
    return WatchRow(
        chat_id=1, coin="BTC", timeframe=tf, exchange="BINANCE", alert_type="regime",
        regime_last_seen="RANGING", last_verdict="TRENDING_UP", last_verdict_streak=1,
    )


def test_c7_on_an_alert_titled_by_the_watch(monkeypatch: pytest.MonkeyPatch) -> None:
    _serve(monkeypatch, _caps(list(SERVED_4)))
    msg = format_regime_alert(_row("5m"), "RANGING", "TRENDING_UP", 76, read_tf="15m")
    lines = msg.splitlines()
    assert lines[0] == "📊 Regime shift: BTC 5m on BINANCE"  # the watch's timeframe
    assert lines.count(C7_15M) == 1


def test_no_c7_on_an_alert_read_at_its_own_timeframe(monkeypatch: pytest.MonkeyPatch) -> None:
    _serve(monkeypatch, _caps(list(SERVED_4)))
    plain = format_regime_alert(_row("15m"), "RANGING", "TRENDING_UP", 76)
    assert format_regime_alert(_row("15m"), "RANGING", "TRENDING_UP", 76, read_tf="15m") == plain
    assert "Read at" not in plain


# ═══ CH2 — streaks count bars of the timeframe read; the cutover re-baselines silently ═════════
#
# Every tick below lands at the instant production services that bucket (review 1 F1): the
# dispatcher fires a bucket 75% into it plus grace plus the row's jitter, on the :10 tick, so a
# 15m bucket N is serviced 790 s (jitter 0) or 850 s (jitter 1) after it opens and its +60 s
# retry lands in the NEXT wall-clock bar. A test that polls at bar open cannot see that.

# 2026-11-02 00:00 UTC: aligned to every timeframe's bar.
BASE = int(datetime(2026, 11, 2, tzinfo=timezone.utc).timestamp())

# 15m rows: chat 1 draws jitter 0, chat 4 jitter 1 (asserted in `_due_tick`'s callers below).
JITTER_0, JITTER_1 = 1, 4


@pytest.fixture(autouse=True)
def _production_dispatch_config(monkeypatch: pytest.MonkeyPatch) -> None:
    """The default schedule (75% offset, 1 min grace, 3 min jitter window), whatever the env."""
    for name in (ds.ENV_OFFSET_PCT, ds.ENV_CLOSE_GRACE_MIN, ds.ENV_JITTER_WINDOW_MIN):
        monkeypatch.delenv(name, raising=False)


def _due_tick(key: tuple[int, str, str, str], bucket: int, late_ticks: int = 0) -> int:
    """The `OnCalendar=*:*:10` tick at which production services `bucket` for this row (plus
    `late_ticks` whole ticks: a retry, or a budget/deadline deferral)."""
    chat, coin, tf, ex = key
    due = (bucket + ds.offset_seconds(tf) + ds.close_grace_min() * 60
           + ds.jitter_minutes(chat, coin, tf, ex) * 60)
    tick = due + (10 - due) % 60 + late_ticks * 60
    assert ds.target_epoch(tf, tick, chat, coin, ex) == bucket, "the tick services THIS bucket"
    return tick


class _ScriptMcp:
    """Sync `call_tool` double. get_market_regime answers from `regimes`, get_trade_call from
    `calls` (HOLD once exhausted); an exception instance in either script is raised. Records the
    timeframe each regime read used."""

    def __init__(self, regimes: list[Any], calls: list[Any] | None = None) -> None:
        self._regimes = list(regimes)
        self._calls = list(calls or [])
        self.regime_tfs: list[str] = []

    def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if name == "get_market_regime":
            self.regime_tfs.append(arguments["timeframe"])
            nxt = self._regimes.pop(0)
            if isinstance(nxt, BaseException):
                raise nxt
            return {"regime": nxt, "confidence": 70}
        call = self._calls.pop(0) if self._calls else "HOLD"
        if isinstance(call, BaseException):
            raise call
        return {"call": call, "confidence": 30, "price": 100.0}


@pytest.fixture()
def sent(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every regime alert text `_push` would have delivered."""
    out: list[str] = []

    async def _push(_bot: Any, _chat_id: int, text: str, **_kw: Any) -> bool:
        out.append(text)
        return True

    monkeypatch.setattr(alert_engine, "_push", _push)
    return out


@pytest.fixture()
def served_4(monkeypatch: pytest.MonkeyPatch) -> None:
    _serve(monkeypatch, _caps(list(SERVED_4)))


def _seed(
    db: Database, tf: str, *, kind: str = "regime", chat_id: int = 1, **state: Any
) -> tuple[int, str, str, str]:
    db.upsert_subscriber(chat_id, "u", "en")
    db.add_watch(chat_id, "BTC", tf, "BINANCE", kind)
    if state:
        cols = ", ".join(f"{k} = ?" for k in state)
        with db._cursor() as cur:
            cur.execute(
                f"UPDATE watchlists SET {cols} WHERE chat_id = ? AND timeframe = ?",
                (*state.values(), chat_id, tf),
            )
    return (chat_id, "BTC", tf, "BINANCE")


def _reread(db: Database, key: tuple[int, str, str, str]) -> WatchRow:
    """The row as `run_cycle` reads it each tick."""
    with db._cursor() as cur:
        r = cur.execute(
            "SELECT * FROM watchlists WHERE chat_id = ? AND coin = ? AND timeframe = ? AND exchange = ?",
            key,
        ).fetchone()
    return alert_engine._row_from_sqlite(r)


def _state(db: Database, key: tuple[int, str, str, str]) -> dict[str, Any]:
    with db._cursor() as cur:
        r = cur.execute(
            "SELECT regime_last_seen, last_verdict, last_verdict_streak, regime_tf_read, "
            "regime_bar_epoch, regime_pending FROM watchlists "
            "WHERE chat_id = ? AND coin = ? AND timeframe = ? AND exchange = ?",
            key,
        ).fetchone()
    return dict(r)


async def _tick(db: Database, mcp: _ScriptMcp, key: tuple[int, str, str, str], now: int) -> dict:
    return await process_one_row(None, mcp, db, _reread(db, key), now_epoch=now)


# ── one 15m bar is one observation, however often a 5m watch polls it ─────────────────────────

M = BASE + 900  # a 15m bar; a 5m watch has three dispatch buckets in it: M, M+300, M+600


async def test_a_5m_watch_on_three_buckets_of_one_15m_bar_adds_one(
    tmp_db: Database, served_4: None, sent: list[str]
) -> None:
    key = _seed(tmp_db, "5m", regime_last_seen="RANGING", last_verdict="RANGING",
                last_verdict_streak=1, regime_tf_read="15m", regime_bar_epoch=BASE)
    mcp = _ScriptMcp(["RANGING"] * 3)
    for b in (M, M + 300, M + 600):
        await _tick(tmp_db, mcp, key, _due_tick(key, b))
    assert mcp.regime_tfs == ["15m", "15m", "15m"]
    assert _state(tmp_db, key)["last_verdict_streak"] == 2  # 1 + one bar, not 1 + three polls
    assert _state(tmp_db, key)["regime_bar_epoch"] == M
    assert sent == []


async def test_a_new_regime_alerts_only_on_the_second_15m_bar(
    tmp_db: Database, served_4: None, sent: list[str]
) -> None:
    key = _seed(tmp_db, "5m", regime_last_seen="RANGING", last_verdict="RANGING",
                last_verdict_streak=5, regime_tf_read="15m", regime_bar_epoch=BASE)
    mcp = _ScriptMcp(["TRENDING_UP"] * 6)
    for b in (M, M + 300, M + 600):  # the first 15m bar of the new regime
        await _tick(tmp_db, mcp, key, _due_tick(key, b))
    assert sent == [], "one 15m bar is one observation, however often a 5m watch polls it"
    assert _state(tmp_db, key)["last_verdict_streak"] == 1
    await _tick(tmp_db, mcp, key, _due_tick(key, M + 900))  # the second 15m bar
    assert len(sent) == 1
    lines = sent[0].splitlines()
    assert lines[0] == "📊 Regime shift: BTC 5m on BINANCE"
    assert lines[1] == C7_15M
    assert "RANGING → 🟢 TRENDING_UP" in sent[0]
    await _tick(tmp_db, mcp, key, _due_tick(key, M + 1200))
    await _tick(tmp_db, mcp, key, _due_tick(key, M + 1800))
    assert len(sent) == 1


# ── review 1 F1: the bar is the DISPATCH bucket's, so retries and deferrals stay in it ──────

N = BASE + 1800  # a 15m dispatch bucket; N - 900 is the bar before it


@pytest.mark.parametrize("chat_id", [JITTER_0, JITTER_1])
async def test_a_retry_after_a_counted_read_adds_nothing(
    chat_id: int, tmp_db: Database, served_4: None, sent: list[str]
) -> None:
    key = _seed(tmp_db, "15m", kind="both", chat_id=chat_id, regime_last_seen="RANGING",
                last_verdict="RANGING", last_verdict_streak=3, regime_tf_read="15m",
                regime_bar_epoch=N - 900)
    mcp = _ScriptMcp(["RANGING"] * 3, calls=[McpError("upstream 502"), "HOLD", "HOLD"])
    await _tick(tmp_db, mcp, key, _due_tick(key, N))  # counted; the calls lane fails
    assert _state(tmp_db, key)["last_verdict_streak"] == 4
    await _tick(tmp_db, mcp, key, _due_tick(key, N, late_ticks=1))  # the retry of bucket N
    assert _state(tmp_db, key)["last_verdict_streak"] == 4, "a retry is the same bar"
    await _tick(tmp_db, mcp, key, _due_tick(key, N + 900))
    assert _state(tmp_db, key)["last_verdict_streak"] == 5
    assert sent == []


@pytest.mark.parametrize("chat_id", [JITTER_0, JITTER_1])
async def test_a_retry_after_a_failed_regime_read_counts_its_bar(
    chat_id: int, tmp_db: Database, served_4: None, sent: list[str]
) -> None:
    """The new regime was seen on bar N-1. Bucket N's regime read fails and its retry succeeds:
    nothing counted bar N yet, so the retry must — and that is the second bar, so it alerts."""
    key = _seed(tmp_db, "15m", chat_id=chat_id, regime_last_seen="RANGING",
                last_verdict="TRENDING_UP", last_verdict_streak=1, regime_tf_read="15m",
                regime_bar_epoch=N - 900)
    mcp = _ScriptMcp([McpError("upstream 502"), "TRENDING_UP"])
    await _tick(tmp_db, mcp, key, _due_tick(key, N))
    assert sent == []
    await _tick(tmp_db, mcp, key, _due_tick(key, N, late_ticks=1))
    assert len(sent) == 1, "the alert fires on bucket N, not one bar late"
    assert _state(tmp_db, key)["last_verdict_streak"] == 2


@pytest.mark.parametrize("chat_id", [JITTER_0, JITTER_1])
async def test_a_new_regime_on_a_retried_bucket_alerts_on_bucket_n_plus_1(
    chat_id: int, tmp_db: Database, served_4: None, sent: list[str]
) -> None:
    key = _seed(tmp_db, "15m", kind="both", chat_id=chat_id, regime_last_seen="RANGING",
                last_verdict="RANGING", last_verdict_streak=5, regime_tf_read="15m",
                regime_bar_epoch=N - 900)
    mcp = _ScriptMcp(["TRENDING_UP"] * 3, calls=[McpError("upstream 502"), "HOLD", "HOLD"])
    await _tick(tmp_db, mcp, key, _due_tick(key, N))
    await _tick(tmp_db, mcp, key, _due_tick(key, N, late_ticks=1))
    assert sent == []
    assert _state(tmp_db, key)["regime_bar_epoch"] == N, "the retry stays in bucket N's bar"
    await _tick(tmp_db, mcp, key, _due_tick(key, N + 900))
    assert len(sent) == 1, "the second bar of the new regime alerts on bucket N+1"


@pytest.mark.parametrize("chat_id", [JITTER_0, JITTER_1])
async def test_a_one_tick_deferral_stays_in_its_bucket(
    chat_id: int, tmp_db: Database, served_4: None, sent: list[str]
) -> None:
    key = _seed(tmp_db, "15m", chat_id=chat_id, regime_last_seen="RANGING",
                last_verdict="RANGING", last_verdict_streak=5, regime_tf_read="15m",
                regime_bar_epoch=N - 900)
    mcp = _ScriptMcp(["TRENDING_UP"] * 2)
    await _tick(tmp_db, mcp, key, _due_tick(key, N, late_ticks=1))  # budget-deferred one tick
    assert _state(tmp_db, key)["regime_bar_epoch"] == N
    await _tick(tmp_db, mcp, key, _due_tick(key, N + 900))
    assert len(sent) == 1, "the second bar of the new regime alerts on bucket N+1"


def test_the_two_15m_fixture_rows_are_jitter_0_and_jitter_1() -> None:
    assert ds.jitter_minutes(JITTER_0, "BTC", "15m", "BINANCE") == 0
    assert ds.jitter_minutes(JITTER_1, "BTC", "15m", "BINANCE") == 1
    assert _due_tick((JITTER_0, "BTC", "15m", "BINANCE"), N) == N + 790
    assert _due_tick((JITTER_1, "BTC", "15m", "BINANCE"), N) == N + 850


# ── review 1 F3: CH2.2 governs a 30m watch too — read at 1h, it needs two 1h bars ───────────


@pytest.mark.parametrize("chat_id", [1, 5])  # jitter 0 and jitter 2 on 30m
async def test_a_30m_watch_read_at_1h_needs_two_1h_bars(
    chat_id: int, tmp_db: Database, served_4: None, sent: list[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    H = BASE + 3600
    key = _seed(tmp_db, "30m", chat_id=chat_id, regime_last_seen="RANGING",
                last_verdict="RANGING", last_verdict_streak=3, regime_tf_read="1h",
                regime_bar_epoch=H - 3600)
    caplog.set_level(logging.INFO, logger="algovault_bot.alert_engine")
    mcp = _ScriptMcp(["TRENDING_UP"] * 3)
    await _tick(tmp_db, mcp, key, _due_tick(key, H))
    await _tick(tmp_db, mcp, key, _due_tick(key, H + 1800))
    assert mcp.regime_tfs == ["1h", "1h"]
    assert sent == [], "two 30m buckets of one 1h bar are one observation"
    assert _state(tmp_db, key)["last_verdict_streak"] == 1
    await _tick(tmp_db, mcp, key, _due_tick(key, H + 3600))
    assert len(sent) == 1
    assert _rebaseline_events(caplog) == [], "the read did not change: no re-baseline"


def _rebaseline_events(caplog: pytest.LogCaptureFixture) -> list[dict[str, Any]]:
    out = []
    for rec in caplog.records:
        try:
            ev = json.loads(rec.getMessage())
        except ValueError:
            continue
        if isinstance(ev, dict) and ev.get("event") == "regime_rebaseline":
            out.append(ev)
    return out


# ── the silent cutover ────────────────────────────────────────────────────────────────────

D = BASE + 86_400  # a dispatch bucket aligned to every timeframe's bar


@pytest.mark.parametrize(
    ("asked", "new_read"),
    [("15m", "15m"), ("5m", "15m"), ("3m", "15m"), ("2h", "4h"), ("8h", "1d"), ("12h", "1d")],
)
async def test_the_cutover_tick_rebaselines_silently(
    asked: str, new_read: str, tmp_db: Database, served_4: None, sent: list[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The row was read at 1h by the old mapping (the backfill). Primed so that WITHOUT a
    re-baseline this tick would fire: the new read equals `last_verdict` (streak 1 -> 2) and
    differs from `regime_last_seen`."""
    key = _seed(tmp_db, asked, regime_last_seen="RANGING", last_verdict="TRENDING_UP",
                last_verdict_streak=1, regime_tf_read="1h", regime_pending="RANGING")
    caplog.set_level(logging.INFO, logger="algovault_bot.alert_engine")
    mcp = _ScriptMcp(["TRENDING_UP", "TRENDING_UP"])

    out = await _tick(tmp_db, mcp, key, _due_tick(key, D))

    assert mcp.regime_tfs == [new_read]
    assert sent == [], "the re-baselining tick sends nothing"
    assert get_quota_state(tmp_db, 1).used == 0, "and charges nothing"
    assert _state(tmp_db, key) == {
        "regime_last_seen": "TRENDING_UP", "last_verdict": "TRENDING_UP", "last_verdict_streak": 1,
        "regime_tf_read": new_read, "regime_bar_epoch": D, "regime_pending": None,
    }
    assert _rebaseline_events(caplog) == [{"event": "regime_rebaseline", "from": "1h", "to": new_read}]
    assert out["regime"] != "fired"

    # The next bar of the same regime is not a shift either: the baseline IS that regime now.
    await _tick(tmp_db, mcp, key, _due_tick(key, D + TF_SECONDS[new_read]))
    assert sent == []
    assert _state(tmp_db, key)["last_verdict_streak"] == 2


async def test_a_failed_read_defers_the_cutover_to_the_next_good_tick(
    tmp_db: Database, served_4: None, sent: list[str], caplog: pytest.LogCaptureFixture
) -> None:
    key = _seed(tmp_db, "15m", regime_last_seen="RANGING", last_verdict="TRENDING_UP",
                last_verdict_streak=1, regime_tf_read="1h")
    caplog.set_level(logging.INFO, logger="algovault_bot.alert_engine")
    mcp = _ScriptMcp([McpError("upstream 502"), "TRENDING_UP"])
    await _tick(tmp_db, mcp, key, _due_tick(key, N))
    assert _state(tmp_db, key)["regime_tf_read"] == "1h"
    assert _rebaseline_events(caplog) == []
    await _tick(tmp_db, mcp, key, _due_tick(key, N, late_ticks=1))
    assert _state(tmp_db, key)["regime_tf_read"] == "15m"
    assert sent == []
    assert len(_rebaseline_events(caplog)) == 1


async def test_a_calls_row_with_regime_state_switched_to_regime_rebaselines_silently(
    tmp_path: Any, served_4: None, sent: list[str], caplog: pytest.LogCaptureFixture
) -> None:
    """Review 1 F2. A watch that was regime/both before the wave and is `calls` at migration still
    holds 1h-read regime state; the backfill gives it the legacy read, so switching it back to
    regime after the deploy re-baselines instead of comparing a 15m read with a 1h baseline."""
    path = str(tmp_path / "state.db")
    d = Database(path)
    key = _seed(d, "15m", kind="calls", regime_last_seen="RANGING", last_verdict="RANGING",
                last_verdict_streak=4)
    with sqlite3.connect(path) as conn:  # the DB as origin/main left it
        conn.execute("ALTER TABLE watchlists DROP COLUMN regime_bar_epoch")
        conn.execute("ALTER TABLE watchlists DROP COLUMN regime_tf_read")
    d = Database(path)  # the new code's migration
    assert _state(d, key)["regime_tf_read"] == "1h"
    d.add_watch(1, "BTC", "15m", "BINANCE", "regime")  # /watch BTC 15m regime on the same row
    caplog.set_level(logging.INFO, logger="algovault_bot.alert_engine")
    mcp = _ScriptMcp(["TRENDING_UP", "TRENDING_UP"])
    await _tick(d, mcp, key, _due_tick(key, N))
    await _tick(d, mcp, key, _due_tick(key, N + 900))
    assert sent == []
    assert get_quota_state(d, 1).used == 0
    assert _rebaseline_events(caplog) == [{"event": "regime_rebaseline", "from": "1h", "to": "15m"}]


# ── a read equal to the watch's own timeframe behaves as origin/main did, send for send ──────
# (AC5's byte-identical claim covers exactly these rows; a 30m watch read at 1h is CH2.2's, above.)


def _origin_main_sends(
    seq: list[str], *, last_seen: str | None, last_verdict: str | None, streak: int
) -> list[tuple[str | None, str]]:
    """origin/main's regime lane on one poll per bar, no retries: +1 on the same regime, else 1;
    fire when the streak reaches 2 on a regime other than the last one sent."""
    sends: list[tuple[str | None, str]] = []
    for cur in seq:
        streak = streak + 1 if cur == last_verdict else 1
        last_verdict = cur
        if streak >= 2 and cur != last_seen:
            sends.append((last_seen, cur))
            last_seen = cur
    return sends


def _pre_wave_text(tf: str, prev: str | None, cur: str) -> str:
    g = alert_engine.REGIME_GLYPH
    return (
        f"📊 Regime shift: BTC {tf} on BINANCE\n"
        f"{g.get(prev or '', '')} {prev or 'UNKNOWN'} → {g.get(cur, '')} {cur}\n"
        "Confidence: 70"
    )


SEQ = ["RANGING", "RANGING", "TRENDING_UP", "TRENDING_UP", "TRENDING_UP", "RANGING", "VOLATILE",
       "RANGING", "RANGING", "TRENDING_DOWN", "TRENDING_DOWN", "RANGING", "RANGING"]


@pytest.mark.parametrize(
    ("tf", "kind", "read_before", "chat_id"),
    [("1h", "regime", "1h", 4), ("4h", "both", "4h", 6), ("1d", "regime", "1d", 5),
     ("1h", "both", None, 1), ("15m", "regime", "15m", JITTER_1)],
)
async def test_a_read_equal_to_the_watch_timeframe_sends_what_origin_main_sent(
    tf: str, kind: str, read_before: str | None, chat_id: int, tmp_db: Database, served_4: None,
    sent: list[str], caplog: pytest.LogCaptureFixture,
) -> None:
    key = _seed(tmp_db, tf, kind=kind, chat_id=chat_id, regime_last_seen="RANGING",
                last_verdict="RANGING", last_verdict_streak=3, regime_tf_read=read_before)
    caplog.set_level(logging.INFO, logger="algovault_bot.alert_engine")
    mcp = _ScriptMcp(list(SEQ))
    bar = TF_SECONDS[tf]
    for k in range(len(SEQ)):
        await _tick(tmp_db, mcp, key, _due_tick(key, BASE + (k + 1) * bar))  # one poll per bucket
    expected = _origin_main_sends(SEQ, last_seen="RANGING", last_verdict="RANGING", streak=3)
    assert expected, "the fixture must exercise sends"
    assert sent == [_pre_wave_text(tf, prev, cur) for prev, cur in expected]
    assert mcp.regime_tfs == [tf] * len(SEQ)
    assert _rebaseline_events(caplog) == []
