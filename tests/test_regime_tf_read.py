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
from typing import Any

import httpx
import pytest

from algovault_bot import capabilities as cap
from algovault_bot import handlers, messages
from algovault_bot import regime_timeframes as rtf
from algovault_bot.alert_engine import WatchRow, format_regime_alert
from algovault_bot.db import Database
from algovault_bot.handlers import handle_regime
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


# ── C5 / C6: rendered from the served set, never typed ────────────────────────────────────────


C5_SERVED_4 = "Regime works on 15m, 1h, 4h, or 1d. Exchange optional (default Binance)."
C6_SERVED_4 = "the market's mood, 15m/1h/4h/1d (default BTC 1h Binance)"


def test_c5_c6_verbatim_for_the_served_set(tmp_db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    _serve(monkeypatch, _caps(list(SERVED_4)))
    usage = handle_regime(tmp_db, 1, "u", "en", ["BTC"])
    assert C5_SERVED_4 in usage
    assert C6_SERVED_4 in messages.help_message(200, 100)


def test_c5_c6_render_a_synthetic_five_element_set(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No literal remains: a set no copy ever typed renders through both surfaces."""
    _serve(monkeypatch, _caps(["5m", "15m", "1h", "4h", "1d"]))
    usage = handle_regime(tmp_db, 1, "u", "en", ["BTC"])
    assert "Regime works on 5m, 15m, 1h, 4h, or 1d. Exchange optional (default Binance)." in usage
    help_text = messages.help_message(200, 100)
    assert "the market's mood, 5m/15m/1h/4h/1d (default BTC 1h Binance)" in help_text
    assert "15m/1h/4h/1d (default" not in help_text.replace("5m/15m/1h/4h/1d", "")


def test_c5_for_the_fallback_set_is_the_pre_wave_line(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    _serve(monkeypatch, _caps(None))
    usage = handle_regime(tmp_db, 1, "u", "en", ["BTC"])
    assert "Regime works on 1h, 4h, or 1d. Exchange optional (default Binance)." in usage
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
