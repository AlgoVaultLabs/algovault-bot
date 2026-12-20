"""TG-BUTTON-UX-W1 / C1 — keyboard builders (pure) + confirmation card + curated commands."""
from __future__ import annotations

from algovault_bot.quota import FREE_TIER_MONTHLY_QUOTA

import pytest
from telegram import InlineKeyboardMarkup

from algovault_bot import keyboards as k
from algovault_bot import messages
from algovault_bot.handlers import CURATED_COMMANDS
from algovault_bot.validators import EXCHANGES


def _buttons(kb: InlineKeyboardMarkup):
    return [b for row in kb.inline_keyboard for b in row]


def _assert_cb_valid(kb: InlineKeyboardMarkup) -> None:
    for b in _buttons(kb):
        if b.callback_data is not None:
            assert b.callback_data.isascii(), b.callback_data
            assert len(b.callback_data.encode()) <= 64, b.callback_data


# ── keyboards ──

def test_keyboard_main_menu_shape_and_callbacks():
    kb = k.main_menu_kb()
    _assert_cb_valid(kb)
    cbs = [b.callback_data for b in _buttons(kb) if b.callback_data]
    assert "mnu:watch" in cbs and "mnu:scan" in cbs
    # GROWTH-TG-PLAN-PICKER-W1 R4: Upgrade is a CALLBACK now, not a url button — it opens the
    # four-SKU picker inside Telegram. The menu therefore carries NO urls at all.
    assert "mnu:upgrade" in cbs
    assert [b.url for b in _buttons(kb) if b.url] == []
    assert all(len(row) <= 3 for row in kb.inline_keyboard)


def test_keyboard_tf_grid_full_parity_and_has_nav():
    kb = k.tf_grid_kb("wz")
    _assert_cb_valid(kb)
    cbs = [b.callback_data for b in _buttons(kb)]
    assert "wz:tf:1m" in cbs  # full parity with typed /watch — no floor
    assert "wz:tf:3m" in cbs and "wz:tf:1d" in cbs
    assert "wz:back" in cbs and "wz:cancel" in cbs


def test_watch_quickpicks_showcase_crypto_and_tradfi():
    # curated quick-picks mix crypto majors + TradFi (XAU/QQQ/SPCX) — all live-universe perps
    assert k.WATCH_QUICKPICKS == ("BTC", "ETH", "SOL", "SPCX", "QQQ", "XAU")
    cbs = [b.callback_data for b in _buttons(k.coin_grid_kb(list(k.WATCH_QUICKPICKS), "wz"))]
    for sym in ("BTC", "XAU", "QQQ", "SPCX"):
        assert f"wz:coin:{sym}" in cbs
    assert "wz:type" in cbs  # Type-ticker still reaches the full universe


def test_keyboard_grids_reuse_prefix_for_both_wizards():
    # ONE builder serves the watch (wz) AND scan (scn) wizards (single-derivation).
    assert any(b.callback_data == "scn:tf:15m" for b in _buttons(k.tf_grid_kb("scn")))
    assert any(b.callback_data == "scn:ex:BINANCE" for b in _buttons(k.exchange_grid_kb("scn")))


def test_keyboard_exchange_grid_covers_the_five():
    cbs = {b.callback_data for b in _buttons(k.exchange_grid_kb("wz")) if b.callback_data and ":ex:" in b.callback_data}
    assert {f"wz:ex:{e}" for e in EXCHANGES} == cbs


def test_keyboard_mode_grid_has_three_modes():
    cbs = [b.callback_data for b in _buttons(k.mode_kb("wz"))]
    for m in ("calls", "regime", "both"):
        assert f"wz:mode:{m}" in cbs


def test_keyboard_coin_grid_has_type_ticker_and_coins():
    kb = k.coin_grid_kb(["BTC", "ETH", "SOL"], "wz")
    _assert_cb_valid(kb)
    cbs = [b.callback_data for b in _buttons(kb)]
    assert "wz:coin:BTC" in cbs and "wz:type" in cbs


# ── confirmation card (shared renderer) ──

def test_confirmation_watch_card_content():
    card = messages.format_subscription_confirmation(
        "watch", coin="BTC", tf="15m", exchange="BYBIT", mode="both",
        monthly_total=FREE_TIER_MONTHLY_QUOTA,
    )
    assert "BTC · 15m · BYBIT · Regime + Calls" in card
    assert f"{FREE_TIER_MONTHLY_QUOTA}/mo" in card and "/unwatch" in card
    assert "<" not in card and ">" not in card  # plain text → parse-mode safe


def test_confirmation_scanwatch_card_content():
    card = messages.format_subscription_confirmation(
        "scanwatch", top_n=10, tf="15m", exchange="BINANCE", cadence="1h",
        monthly_total=FREE_TIER_MONTHLY_QUOTA,
    )
    # TG-SCANWATCH-TF-CADENCE-W1: cadence == the TF; content-deduped to new calls.
    assert "top 10 · 15m · BINANCE" in card
    assert "re-check every 15m" in card and "NEW BUY/SELL" in card
    assert "HOLD" in card and "/unscanwatch" in card


def test_confirmation_unknown_kind_raises():
    with pytest.raises(ValueError):
        messages.format_subscription_confirmation(
            "bogus", tf="15m", exchange="HL", monthly_total=FREE_TIER_MONTHLY_QUOTA
        )


# ── curated commands (Menu button SoT) ──

def test_commands_curated_list_covers_all_and_is_within_telegram_limits():
    names = {c.command for c in CURATED_COMMANDS}
    for expected in (
        "watch", "scan", "scanwatch", "unscanwatch", "regime", "call",
        "funding", "list", "unwatch", "unwatchall", "referral", "help",
        "stop",  # TG-STOP-PAUSE-W1
    ):
        assert expected in names
    for c in CURATED_COMMANDS:
        assert 1 <= len(c.command) <= 32
        assert 1 <= len(c.description) <= 256
