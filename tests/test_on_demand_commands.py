"""On-demand per-coin commands /regime + /call (get_market_regime / get_trade_call).

These surface two already-bot-flagged tools as one-shot pulls; the recurring side
is /watch …regime|calls. Tests monkeypatch the _regime_via_mcp / _call_via_mcp
seams so no live MCP server is needed (mirrors the /scan _scan_via_mcp seam).
"""

from __future__ import annotations

import pytest

from algovault_bot import handlers, messages, regime_timeframes
from algovault_bot.db import Database
from algovault_bot.handlers import handle_call, handle_regime, register_handlers
from algovault_bot.mcp_client import McpError
from algovault_bot.quota import FREE_TIER_MONTHLY_QUOTA, consume_quota, get_quota_state


def _exhaust(db: Database, chat_id: int) -> None:
    db.upsert_subscriber(chat_id, "u", "en")
    for _ in range(FREE_TIER_MONTHLY_QUOTA):
        consume_quota(db, chat_id)


# ── /regime ───────────────────────────────────────────────────


def test_regime_coin_alone_reads_its_1h_on_binance(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    # TG-FORGIVING-W1 (flipped from the C5 format wall): a coin alone takes the defaults (rule 4).
    asked: list[tuple[str, str]] = []
    monkeypatch.setattr(handlers, "_regime_via_mcp",
                        lambda c, tf, ex: asked.append((c, ex)) or {"regime": "RANGING"})
    reply = handle_regime(tmp_db, 1, "u", "en", ["Eth"])
    assert asked == [("ETH", "BINANCE")] and "ETH 1h" in reply


def test_regime_success_consumes_one(tmp_db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        handlers,
        "_regime_via_mcp",
        lambda c, tf, ex: {"regime": "TRENDING_UP", "confidence": 72, "suggestion": "ride the trend"},
    )
    reply = handle_regime(tmp_db, 1, "u", "en", ["BTC", "1h", "BINANCE"])
    assert "TRENDING_UP" in reply
    assert "conf 72" in reply
    assert "ride the trend" in reply
    assert get_quota_state(tmp_db, 1).used == 1


def test_regime_reads_the_finest_served_tf_at_or_above(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict[str, str] = {}

    def _fake(coin: str, tf: str, exchange: str) -> dict:
        captured["tf"] = tf
        return {"regime": "RANGING", "confidence": 50}

    # TG-REGIME-15M-W1: the served set comes from /capabilities (here: what SERVE publishes).
    served = {"tools": [{"name": "get_market_regime", "timeframes": ["15m", "1h", "4h", "1d"]}]}
    monkeypatch.setattr(regime_timeframes, "fetch_capabilities", lambda *a, **k: served)
    regime_timeframes._reset_regime_timeframes_cache()
    monkeypatch.setattr(handlers, "_regime_via_mcp", _fake)
    try:
        handle_regime(tmp_db, 1, "u", "en", ["BTC", "5m"])
    finally:
        regime_timeframes._reset_regime_timeframes_cache()
    assert captured["tf"] == "15m", "5m reads 15m — the finest served timeframe at or above it"


def test_regime_exhausted_returns_upgrade(tmp_db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(handlers, "_regime_via_mcp", lambda c, tf, ex: {"regime": "RANGING"})
    _exhaust(tmp_db, 1)
    reply = handle_regime(tmp_db, 1, "u", "en", ["BTC", "1h"])
    # V2 CH1 R3 — the refusal is a `MoneyNotice`, so read `.text`. What this asserts is the
    # `pull` lane's L2 rule: the branch RETURNS a value rather than sending, and that value is
    # now the composed notice the caller routes through `send_reply`.
    assert "used all" in reply.text.lower()
    assert reply.markup is not None, "the refusal carries the plan picker"
    assert "algovault.com" not in reply.text, "and no URL in the body"
    # "upgrade" left the BODY with the URL it used to introduce — §Copy E says "Tap a plan
    # below for more". The intent it stood for is asserted structurally instead: there IS a
    # money CTA, and it is a button.
    assert reply.campaign.endswith("_quota_exhausted")


def test_regime_unknown_symbol_not_charged(tmp_db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(handlers, "_regime_via_mcp", lambda c, tf, ex: {})  # no regime key
    reply = handle_regime(tmp_db, 1, "u", "en", ["NOPE", "1h"])
    assert reply == messages.symbol_unknown_message("NOPE", "BINANCE")
    assert get_quota_state(tmp_db, 1).used == 0


def test_regime_mcp_error_graceful(tmp_db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(c: str, tf: str, ex: str) -> dict:
        raise McpError("down")

    monkeypatch.setattr(handlers, "_regime_via_mcp", _boom)
    reply = handle_regime(tmp_db, 1, "u", "en", ["BTC", "1h"])
    assert "temporarily unavailable" in reply
    assert get_quota_state(tmp_db, 1).used == 0


# ── /call ─────────────────────────────────────────────────────


def test_call_hold_is_free(tmp_db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        handlers,
        "_call_via_mcp",
        lambda c, tf, ex: {"call": "HOLD", "confidence": 40, "regime": "RANGING", "price": 100.0},
    )
    reply = handle_call(tmp_db, 1, "u", "en", ["BTC", "1h"])
    assert "HOLD" in reply
    assert get_quota_state(tmp_db, 1).used == 0  # HOLD consumes no quota (the real "free")


def test_call_buy_consumes_one(tmp_db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        handlers,
        "_call_via_mcp",
        lambda c, tf, ex: {
            "call": "BUY", "confidence": 78, "regime": "TRENDING_UP",
            "price": 84250.5, "reasoning": "trend up + funding mild",
        },
    )
    reply = handle_call(tmp_db, 1, "u", "en", ["BTC", "1h"])
    assert "🟢 BUY" in reply
    assert "conf 78" in reply
    assert "$84,250.50" in reply
    assert "trend up + funding mild" in reply
    assert get_quota_state(tmp_db, 1).used == 1


def test_call_buy_when_exhausted_returns_upgrade(tmp_db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        handlers,
        "_call_via_mcp",
        lambda c, tf, ex: {"call": "SELL", "confidence": 70, "price": 100.0},
    )
    _exhaust(tmp_db, 1)
    reply = handle_call(tmp_db, 1, "u", "en", ["BTC", "1h"])
    # V2 CH1 R3 — the refusal is a `MoneyNotice`, so read `.text`. What this asserts is the
    # `pull` lane's L2 rule: the branch RETURNS a value rather than sending, and that value is
    # now the composed notice the caller routes through `send_reply`.
    assert "used all" in reply.text.lower()
    assert reply.markup is not None, "the refusal carries the plan picker"
    assert "algovault.com" not in reply.text, "and no URL in the body"
    assert "SELL" not in reply.text, "the paid call is not revealed to an exhausted user"


def test_call_unknown_symbol_not_charged(tmp_db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(handlers, "_call_via_mcp", lambda c, tf, ex: {"call": None, "price": None})
    reply = handle_call(tmp_db, 1, "u", "en", ["NOPE", "1h"])
    assert reply == messages.symbol_unknown_message("NOPE", "BINANCE")
    assert get_quota_state(tmp_db, 1).used == 0


def test_call_mcp_error_graceful(tmp_db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(c: str, tf: str, ex: str) -> dict:
        raise McpError("down")

    monkeypatch.setattr(handlers, "_call_via_mcp", _boom)
    reply = handle_call(tmp_db, 1, "u", "en", ["BTC", "1h"])
    assert "temporarily unavailable" in reply


# ── registration ──────────────────────────────────────────────


class _CapturingApp:
    def __init__(self) -> None:
        self.captured: list = []

    def add_handler(self, handler, *a, **k) -> None:  # noqa: ANN001, ANN002, ANN003
        self.captured.append(handler)


def test_regime_and_call_registered(tmp_db: Database) -> None:
    app = _CapturingApp()
    register_handlers(app, tmp_db)  # type: ignore[arg-type]
    cmds: set[str] = set()
    for h in app.captured:
        c = getattr(h, "commands", None)
        if c:
            cmds |= set(c)
    assert {"regime", "call"} <= cmds


# ── /funding (BOT-FUNDING-SOT-W1) ─────────────────────────────

_FUNDING_RESULT = {
    "opportunities": [
        {
            "coin": "BTC",
            "bestArb": {
                "longVenue": "BINANCE", "shortVenue": "OKX",
                "spreadBps": 12.3, "annualizedPct": 45.0,
                "urgency": {"label": "HIGH"},
            },
        },
        {
            "coin": "ETH",
            "bestArb": {
                "longVenue": "BYBIT", "shortVenue": "HL",
                "spreadBps": 8.0, "annualizedPct": 29.0,
                "urgency": {"label": "MEDIUM"},
            },
        },
    ],
    "scannedPairs": 80,
}


def test_funding_an_unknown_word_is_skipped(tmp_db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    # TG-FORGIVING-W1 (flipped from the format wall): `banana` is skipped → the bare top 5.
    asked: list[int] = []
    monkeypatch.setattr(handlers, "_funding_via_mcp",
                        lambda limit, bps: asked.append(limit) or _FUNDING_RESULT)
    reply = handlers.handle_funding(tmp_db, 1, "u", "en", ["banana"])
    assert asked == [5] and "Funding arb" in reply


def test_funding_success_renders_and_charges(tmp_db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(handlers, "_funding_via_mcp", lambda limit, bps: _FUNDING_RESULT)
    reply = handlers.handle_funding(tmp_db, 1, "u", "en", [])
    assert "Funding arb" in reply
    assert "BTC: long BINANCE / short OKX" in reply
    assert "12.3bps" in reply
    assert "45% APR" in reply
    assert "HIGH" in reply
    assert get_quota_state(tmp_db, 1).used == 1


def test_funding_empty_still_charges(tmp_db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(handlers, "_funding_via_mcp", lambda limit, bps: {"opportunities": []})
    reply = handlers.handle_funding(tmp_db, 1, "u", "en", [])
    assert "No funding spreads" in reply
    assert get_quota_state(tmp_db, 1).used == 1


def test_funding_exhausted_returns_upgrade(tmp_db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(handlers, "_funding_via_mcp", lambda limit, bps: _FUNDING_RESULT)
    _exhaust(tmp_db, 1)
    reply = handlers.handle_funding(tmp_db, 1, "u", "en", [])
    # V2 CH1 R3 — the refusal is a `MoneyNotice`, so read `.text`. What this asserts is the
    # `pull` lane's L2 rule: the branch RETURNS a value rather than sending, and that value is
    # now the composed notice the caller routes through `send_reply`.
    assert "used all" in reply.text.lower()
    assert reply.markup is not None, "the refusal carries the plan picker"
    assert "algovault.com" not in reply.text, "and no URL in the body"


def test_funding_mcp_error_graceful(tmp_db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(limit: int, bps: int) -> dict:
        raise McpError("down")

    monkeypatch.setattr(handlers, "_funding_via_mcp", _boom)
    reply = handlers.handle_funding(tmp_db, 1, "u", "en", [])
    assert "temporarily unavailable" in reply
    assert get_quota_state(tmp_db, 1).used == 0
