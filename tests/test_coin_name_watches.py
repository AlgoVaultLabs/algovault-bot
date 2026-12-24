"""TG-COIN-NAMES-W1 CH3: watches and buttons. A row keeps the text it was saved with, a reader sees
the usual name, and two spellings of one contract are one watch.

The recorded day's coins (every text a call was recorded under, per exchange) stand in for the
watches people have.
"""
from __future__ import annotations

import json
import logging
import re
import time
from collections import Counter
from pathlib import Path
from typing import Any, Final

import pytest

from algovault_bot import (
    adoption, alert_engine, asset_universe, batch, check, coin_names, coverage_nudge, handlers,
    keyboards, mcp_client, remove_picker as rp,
)
from algovault_bot.db import Database
from algovault_bot.validators import EXCHANGES
from tests.test_coin_name_words import public_list, turn_on
from tests.test_coin_names import CONTRACTS, FIXTURE, ROUTE
from tests.test_free_text import _Chat, _tool

SHAPES: Final = ["by_asset", "by_asset_joined"]
#: (exchange, text) → the usual name of the contract a call reached by that text
NAME_OF: Final = {(e, text): name for e, text, name in CONTRACTS}
#: (exchange, name) → that contract's own text
TEXT_OF: Final = {(e, name): text for e, text, name in CONTRACTS}
Row = tuple[str, str]  # (exchange, stored text)


def both_lists(monkeypatch: pytest.MonkeyPatch, shape: str) -> None:
    """The public list, in both caches that read it."""
    public_list(monkeypatch, shape)
    monkeypatch.setattr(coverage_nudge, "_cached_perf", {"byAsset": FIXTURE[shape]})
    monkeypatch.setattr(coverage_nudge, "_cached_at", time.time())


@pytest.fixture(autouse=True)
def _fresh(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    coin_names._reset_for_test()
    check.reset_state()
    monkeypatch.setenv("ALGOVAULT_BOT_DB_PATH", str(tmp_path / "state.db"))  # the daily digest's way in
    both_lists(monkeypatch, "by_asset")
    yield
    coin_names._reset_for_test()
    check.reset_state()


@pytest.fixture()
def db(tmp_path: Path) -> Database:
    return _db(tmp_path)


def _db(folder: Path) -> Database:
    made = Database(str(folder / "state.db"))
    made.upsert_subscriber(42, "u", "en")
    return made


@pytest.fixture()
def table_on(tmp_path: Path) -> None:
    turn_on(tmp_path / "state.db")


def recorded() -> list[Row]:
    """Every recorded coin of the bot's exchanges."""
    return [(ex, text) for ex in sorted(EXCHANGES) for text in sorted(FIXTURE["called"][ex])]


def recorded_contracts() -> list[Row]:
    """The same, one per contract: of two texts with one name, the contract's own."""
    rows: dict[Row, str] = {}
    for ex, text in recorded():
        shown = coin_names.name(text, ex)
        if (ex, shown) not in rows or TEXT_OF.get((ex, shown)) == text:
            rows[ex, shown] = text
    return [(ex, text) for (ex, _), text in rows.items()]


def rows_of(db: Database, chat_id: int = 42) -> list[tuple[str, str, str, str]]:
    return [(r["coin"], r["timeframe"], r["exchange"], r["alert_type"]) for r in db.list_watches(chat_id)]


def save(db: Database, *rows: tuple[str, str], tf: str = "4h", kind: str = "calls", chat: int = 42) -> None:
    db.upsert_subscriber(chat, "u", "en")
    db.add_watch_batch(chat, [(text, tf, ex) for ex, text in rows], kind)


def buttons(markup: Any) -> list[tuple[str, str]]:
    return [(b.text, b.callback_data) for row in markup.inline_keyboard for b in row]


# ── AC 3.1: every recorded coin, listed, removed by its button, saved again ─────────────────────

def test_each_list_line_shows_the_name_and_each_button_removes_its_own_row(
    db: Database, table_on: None
) -> None:
    contracts = sorted(recorded_contracts(), key=lambda c: coin_names.name(c[1], c[0]) == c[1])
    assert len(contracts) > 9_000
    renamed = 0
    for start in range(0, len(contracts), 50):
        some, chat = contracts[start:start + 50], 1000 + start
        save(db, *some, chat=chat)
        stored = rows_of(db, chat)
        lines = handlers.handle_list(db, chat, "u", "en").splitlines()[1:-2]
        want = [NAME_OF.get((ex, text), coin_names.name(text, ex)) for text, _, ex, _ in stored]
        renamed += sum(name != text for name, (text, *_) in zip(want, stored))
        assert [line.split(" on ")[0] for line in lines] == [f"  📈 {name} 4h" for name in want]
        assert [line.split(" on ")[1].split()[0] for line in lines] == [ex for _, _, ex, _ in stored]

        page = rp.watch_picker(db, chat)
        if all(name == text for name, (text, *_) in zip(want, stored)):  # every button, unpressed
            pages = [rp.tap_page_watch(db, chat, f"rmwp:{n}") for n in range(-(-len(stored) // 8))]
            got = [b for p in pages for b in buttons(p.markup) if b[1].startswith("rmw:")]
            assert [label for label, _ in got] == [f"🗑 {n} · {tf} · {ex}" for n, tf, ex, _ in stored]
            assert [(rp.decode_watch_rm(data) or ())[:3] for _, data in got] == [r[:3] for r in stored]
            continue
        while page.markup is not None:  # a renamed coin among them: press each one
            label, data = buttons(page.markup)[0]
            text, tf, ex, _ = rows_of(db, chat)[0]
            assert label == f"🗑 {want.pop(0)} · {tf} · {ex}"
            page = rp.tap_remove_watch(db, chat, data)
            assert page.text.startswith(f"🗑️ No longer watching {label[2:].split(' · ')[0]} {tf} on {ex}.")
            assert rows_of(db, chat) == stored[-len(want):] if want else rows_of(db, chat) == []
    assert renamed > 700


def test_a_shown_name_saved_again_is_the_watch_it_shows(
    db: Database, table_on: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    checked: list[Any] = []
    monkeypatch.setattr(handlers, "_validate_symbol", lambda *a: checked.append(a))
    coins = asset_universe.coin_list()
    monkeypatch.setattr(asset_universe, "coin_list", lambda: coins)  # built once
    by_exchange: dict[str, list[str]] = {}
    for ex, text in recorded_contracts():
        by_exchange.setdefault(ex, []).append(text)
    for ex, texts in by_exchange.items():
        save(db, *((ex, text) for text in texts))
        before = rows_of(db)
        for at in range(0, len(texts), 40):
            line = ",".join(f"${coin_names.name(t, ex)}" for t in texts[at:at + 40])
            reply = handlers.handle_watch(db, 42, "u", "en", [line, "4h", ex])
            assert reply.startswith(("✅ Watching", "✅ You're now watching"))
        assert rows_of(db) == before, ex
        assert checked == [], ex
        db.remove_all_watches(42)


def test_a_watch_saved_again_takes_the_new_alert_type(db: Database, table_on: None) -> None:
    save(db, ("BINGX", "GOLD"))
    reply = handlers.handle_watch(db, 42, "u", "en", ["XAUT", "4h", "BINGX", "both"])
    assert rows_of(db) == [("GOLD", "4h", "BINGX", "both")]
    assert "XAUT · 4h · BINGX" in reply


# ── save: the word becomes its stored text ──────────────────────────────────────────────────────

def test_every_way_to_save_stores_the_text_and_shows_the_name(
    db: Database, table_on: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    checked: list[Any] = []
    monkeypatch.setattr(handlers, "_validate_symbol", lambda *a: checked.append(a))
    text = TEXT_OF["BINGX", "GOLD"]
    assert text != "GOLD"

    reply = handlers.handle_watch(db, 42, "u", "en", ["gold", "4h", "bingx"])
    assert rows_of(db) == [(text, "4h", "BINGX", "calls")]
    assert "\nGOLD · 4h · BINGX" in reply and text not in reply
    assert checked == [("GOLD", "4h", "BINGX")]  # the live check gets the word as typed
    db.remove_all_watches(42)

    reply = handlers.handle_watch(db, 42, "u", "en", ["gold,btc", "4h", "bingx"])
    assert sorted(r[0] for r in rows_of(db)) == sorted([text, "BTC"])
    db.remove_all_watches(42)

    chat = _Chat(db)  # the wizard, by its own quick button
    chat.say("/watch 4h bingx")
    grid = chat.sent[-1]
    assert [b for b, _ in buttons(grid["markup"])][:6] == ["BTC", "ETH", "SOL", "SPCX", "QQQ", "GOLD"]
    chat.tap(grid["id"], "GOLD")
    assert rows_of(db) == [(text, "4h", "BINGX", "calls")]
    assert any("\nGOLD · 4h · BINGX" in m["text"] for m in chat.bot_msgs.values())


def test_a_refused_word_is_echoed_as_typed(db: Database, table_on: None, monkeypatch: pytest.MonkeyPatch) -> None:
    from algovault_bot import messages

    monkeypatch.setattr(handlers, "_validate_symbol", lambda coin, tf, ex: messages.symbol_unknown_message(coin, ex))
    assert handlers.handle_watch(db, 42, "u", "en", ["$GOLD", "4h", "BINGX"]).startswith("❌ 'GOLD' isn't")
    assert rows_of(db) == []


def test_two_words_for_one_contract_are_one_watch_and_counted_once(db: Database, table_on: None) -> None:
    text = TEXT_OF["BINGX", "GOLD"]
    assert coin_names.stored("XAU", "BINGX") == text
    reply = handlers.handle_watch(db, 42, "u", "en", ["GOLD,XAU", "1h,4h", "BINGX"])
    assert sorted(rows_of(db)) == [(text, "1h", "BINGX", "calls"), (text, "4h", "BINGX", "calls")]
    assert "Watching 2 combos: 1 coins × 2 TFs × 1 exchanges" in reply


def test_all_is_the_names_of_the_table_one_watch_per_contract(db: Database, table_on: None) -> None:
    assert asset_universe.get_asset_universe() == sorted(ROUTE["list"])
    for ex in ("OKX", "KUCOIN", "HL"):
        ask = handlers.handle_watch(db, 42, "u", "en", ["all", "4h", ex])
        assert ask.confirm and ask.combos == 1762
        reply = handlers.commit_watch_batch(db, 42, ask.pending, "add")
        shown = Counter(coin_names.name(text, x) for text, _, x, _ in rows_of(db))
        assert max(shown.values()) == 1 and 1700 < len(shown) < 1762
        assert f"Watching {len(shown)} combos: {len(shown)} coins × 1 TFs" in reply
        db.remove_all_watches(42)


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("on", [False, True])
def test_top_n_is_n_different_coins_in_the_lists_own_order(
    shape: str, on: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    both_lists(monkeypatch, shape)
    if on:
        turn_on(tmp_path / "state.db")
    ranked = sorted(FIXTURE[shape], key=lambda a: -int(FIXTURE[shape][a]["count"]))
    for n in (1, batch.DEFAULT_TOP_N, 500):
        top = asset_universe.get_top_assets(n)
        assert len(top) == len(set(top)) == n
        assert top == list(dict.fromkeys(coin_names.name(a) for a in ranked))[:n]
    if not on:
        assert asset_universe.get_top_assets(30) == ranked[:30]
        assert asset_universe.get_asset_universe() == sorted(FIXTURE[shape])


def test_the_top_button_saves_each_contract_once(db: Database, table_on: None) -> None:
    for ex in sorted(EXCHANGES):
        asked = {"coins_raw": "all", "tfs_raw": "4h", "exch_raw": ex, "alert_type": "calls"}
        reply = handlers.commit_watch_batch(db, 42, asked, "top")
        shown = {coin_names.name(text, x) for text, _, x, _ in rows_of(db)}
        assert len(shown) == len(rows_of(db)) >= batch.DEFAULT_TOP_N - 1  # KUCOIN: one gold
        assert f"Watching {len(shown)} combos: {len(shown)} coins" in reply
        db.remove_all_watches(42)


# ── AC 3.2: twins ───────────────────────────────────────────────────────────────────────────────

def _twins(db: Database) -> tuple[str, str]:
    """(the contract's own text, another text that shows the same name), on BITGET."""
    own, other = TEXT_OF["BITGET", "ANT"], next(
        t for t in FIXTURE["called"]["BITGET"]
        if coin_names.name(t, "BITGET") == "ANT" and t != TEXT_OF["BITGET", "ANT"]
    )
    save(db, ("BITGET", other), kind="regime")
    with db._cursor() as cur:
        cur.execute("UPDATE watchlists SET last_fetched_at = '2026-12-23 08:00:00', last_verdict = 'HOLD'")
    save(db, ("BITGET", own), ("BITGET", "BTC"), kind="calls")
    save(db, ("BITGET", other), tf="1h", kind="regime")  # another timeframe, exchange or chat
    save(db, ("BINANCE", "BTC"))
    save(db, ("BITGET", own), chat=43)
    return own, other


def test_twins_become_one_watch(db: Database, table_on: None, caplog: pytest.LogCaptureFixture) -> None:
    own, other = _twins(db)
    with caplog.at_level(logging.INFO):
        alert_engine.join_twins(db)
    assert sorted(rows_of(db)) == sorted([
        (own, "4h", "BITGET", "both"), ("BTC", "4h", "BITGET", "calls"),
        (other, "1h", "BITGET", "regime"), ("BTC", "4h", "BINANCE", "calls"),
    ])
    assert rows_of(db, 43) == [(own, "4h", "BITGET", "calls")]
    (line,) = [json.loads(r.getMessage()) for r in caplog.records if "watch_twin_joined" in r.getMessage()]
    assert line["kept"] == own and line["name"] == "ANT"
    gone = line["removed"]
    with db._cursor() as cur:  # the whole row: it can be put back
        columns = {c[1] for c in cur.execute("PRAGMA table_info(watchlists)").fetchall()}
    assert set(gone) == columns
    assert (gone["coin"], gone["alert_type"], gone["last_fetched_at"], gone["last_verdict"]) \
        == (other, "regime", "2026-12-23 08:00:00", "HOLD")

    caplog.clear()
    after = rows_of(db)
    with caplog.at_level(logging.INFO):
        alert_engine.join_twins(db)
    assert rows_of(db) == after and not caplog.records


@pytest.mark.parametrize("kinds, left", [
    (("calls", "calls"), "calls"), (("regime", "regime"), "regime"), (("both", "calls"), "both"),
    (("regime", "both"), "both"), (("calls", "regime"), "both"),
])
def test_twins_join_their_alert_types(
    kinds: tuple[str, str], left: str, db: Database, table_on: None
) -> None:
    own, other = "ANTHROPIC", "ANT"
    assert {TEXT_OF["BITGET", "ANT"]} <= {own, other}
    save(db, ("BITGET", own), kind=kinds[0], tf="1h")
    save(db, ("BITGET", other), kind=kinds[1], tf="1h")
    alert_engine.join_twins(db)
    assert rows_of(db) == [(TEXT_OF["BITGET", "ANT"], "1h", "BITGET", left)]


def test_of_two_other_texts_the_older_row_stays(db: Database, tmp_path: Path) -> None:
    """Neither is the contract's own text: an old row of a contract whose text has changed since."""
    turn_on(tmp_path / "state.db", {
        "on": True, "hour": "x", "list": ["NEW"],
        "names": {"BINANCE": {"OLDER": "NEW", "OLD": "NEW", "OWN": "NEW"}}, "texts": {"BINANCE": {"NEW": "OWN"}},
    })
    save(db, ("BINANCE", "OLDER"))
    save(db, ("BINANCE", "OLD"))
    alert_engine.join_twins(db)
    assert [r[0] for r in rows_of(db)] == ["OLDER"]


async def test_the_run_joins_twins_before_it_lists_what_is_due(
    db: Database, table_on: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[str] = []

    class _Mcp:
        def __enter__(self) -> _Mcp:
            return self

        def __exit__(self, *_a: Any) -> None:
            return None

        def call_tool(self, tool: str, args: dict[str, Any]) -> dict[str, Any]:
            asked.append(tool)
            return {"call": "HOLD", "confidence": 10, "price": 1.0}

    monkeypatch.setattr(mcp_client, "McpClient", lambda _cfg: _Mcp())
    monkeypatch.setattr(alert_engine, "_SATURATION_STATE_PATH", str(tmp_path / "saturation.json"))
    save(db, ("BITGET", "ANTHROPIC"), ("BITGET", "ANT"))
    counts = await alert_engine.run_cycle("tok", db.path, None, "key")
    assert (counts["due"], asked) == (1, ["get_trade_call"])


def test_off_there_are_no_twins(
    db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    turn_on(tmp_path / "state.db")
    _twins(db)
    coin_names._reset_for_test()
    before, read = rows_of(db), []
    monkeypatch.setattr(Database, "list_all_watches", lambda _db: read.append(1) or [])
    alert_engine.join_twins(db)
    assert rows_of(db) == before and not read  # nor one read more than today


def test_a_twin_that_cannot_be_joined_does_not_stop_the_run(
    db: Database, table_on: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    _twins(db)
    before = rows_of(db)

    def broken(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("locked")

    monkeypatch.setattr(Database, "join_watches", broken)
    alert_engine.join_twins(db)
    assert rows_of(db) == before


def test_a_twin_removed_meanwhile_leaves_the_other_alone(db: Database, table_on: None) -> None:
    own, other = _twins(db)
    db.remove_watch(42, own, "4h", "BITGET")
    assert db.join_watches(42, "4h", "BITGET", keep=own, gone=other) is None
    assert (other, "4h", "BITGET", "regime") in rows_of(db)
    assert db.join_watches(42, "4h", "BITGET", keep=other, gone=other) is None  # no twin of itself
    assert (other, "4h", "BITGET", "regime") in rows_of(db)


# ── AC 3.3: an old button and a new one ─────────────────────────────────────────────────────────

def _digest_button(coin: str, ex: str) -> tuple[str, str]:
    kb = adoption.digest_keyboard([{"coin": coin, "timeframe": "4h", "exchange": ex}])
    ((label, data),) = buttons(kb)
    return label, data


def test_an_old_digest_button_and_a_new_one_are_the_same_button(db: Database, tmp_path: Path) -> None:
    pairs = [(ex, text, name) for (ex, text), name in NAME_OF.items() if ex in EXCHANGES and text != name]
    assert len(pairs) > 700
    old = {(ex, text): _digest_button(text, ex) for ex, text, _ in pairs}
    turn_on(tmp_path / "state.db")
    for ex, text, name in pairs:
        label, data = _digest_button(name, ex)
        assert data == old[ex, text][1]
        assert label == f"👁 Watch {name} 4h"


def test_a_tap_on_either_saves_one_row_and_names_it(db: Database, tmp_path: Path) -> None:
    text = TEXT_OF["BINGX", "XAUT"]
    assert text == "GOLD"
    _, old = _digest_button(text, "BINGX")
    turn_on(tmp_path / "state.db")
    _, new = _digest_button("XAUT", "BINGX")
    for data, toast in ((old, "✅ Watching XAUT 4h on BINGX"), (new, "👁 You're already watching XAUT 4h on BINGX")):
        assert (handlers.handle_adoption_watch_tap(db, 42, "u", "en", data) or "").startswith(toast)
        assert "\nXAUT · 4h · BINGX" in (handlers.adoption_watch_confirmation_card(data, 100) or "")
    assert rows_of(db) == [("GOLD", "4h", "BINGX", "calls")]


def test_a_tap_on_a_coin_watched_under_its_other_text_adds_nothing(db: Database, table_on: None) -> None:
    own = TEXT_OF["BITGET", "ANT"]
    other = {"ANT": "ANTHROPIC", "ANTHROPIC": "ANT"}[own]
    save(db, ("BITGET", other))
    toast = handlers.handle_adoption_watch_tap(db, 42, "u", "en", _digest_button("ANT", "BITGET")[1])
    assert (toast or "").startswith("👁 You're already watching ANT")
    assert rows_of(db) == [(other, "4h", "BITGET", "calls")]


def test_an_old_remove_button_removes_the_same_row(db: Database, tmp_path: Path) -> None:
    save(db, ("BINGX", "GOLD"), ("BINGX", "BTC"))
    (_, old), *_ = buttons(rp.watch_picker(db, 42).markup)
    turn_on(tmp_path / "state.db")
    (label, new), *_ = buttons(rp.watch_picker(db, 42).markup)
    assert (label, new) == ("🗑 XAUT · 4h · BINGX", old)
    assert "No longer watching XAUT 4h on BINGX" in rp.tap_remove_watch(db, 42, old).text
    assert rows_of(db) == [("BTC", "4h", "BINGX", "calls")]


@pytest.mark.parametrize("ex", ["BINGX", "KUCOIN"])
def test_old_and_new_quick_buttons_of_the_wizard(ex: str, db: Database, table_on: None) -> None:
    text = coin_names.stored("GOLD", ex)
    name = coin_names.name(text, ex)
    assert (coin_names.stored("XAU", ex) == text) is (ex == "BINGX")  # on KUCOIN the old word is nothing
    chat = _Chat(db)
    for coin in ("XAU", "GOLD"):
        chat.say(f"/watch 4h {ex}")
        grid = chat.sent[-1]
        grid["markup"] = keyboards.coin_grid_kb([coin])  # XAU: a grid sent before the switch
        chat.tap(grid["id"], coin)
        assert rows_of(db) == [(text, "4h", ex, "calls")]
        assert f"\n{name} · 4h · {ex}" in chat.bot_msgs[grid["id"]]["text"]


def test_the_wizards_questions_show_the_name(db: Database, table_on: None) -> None:
    chat = _Chat(db)
    chat.say("/watch xau")
    assert chat.texts()[-1] == "📈 GOLD — pick a timeframe:"
    chat = _Chat(db)
    chat.say("/list")
    menu = chat.sent[-1]
    menu["markup"] = keyboards.confirm_followup_kb()
    chat.tap(menu["id"], "➕ Add another")
    chat.tap(menu["id"], "🔤 Type ticker")
    chat.say("xau")
    asked = chat.sent[-1]
    assert asked["text"] == "📈 GOLD — pick a timeframe:"
    chat.tap(asked["id"], "4h")
    assert chat.bot_msgs[asked["id"]]["text"] == "📈 GOLD · 4h — pick an exchange:"


def test_old_and_new_check_buttons_ask_the_same(
    db: Database, table_on: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    old, new = check.decode("chk:r:XAU:l:1000:0:0"), check.decode("chk:r:GOLD:l:1000:0:0")
    assert old == new and old is not None
    assert old[1].request() is not None and old[1].request().tool_args()["coin"] == "GOLD"

    save(db, ("BINGX", TEXT_OF["BINGX", "GOLD"]), ("BINGX", "GOLD"), ("BITGET", "CAT"), ("HL", "BTC"))
    keyboard = buttons(check.coin_kb(db, 42, check.Draft(side="long")))
    assert [label for label, _ in keyboard] == ["BTC", "ETH", "SOL", "GOLD", "XAUT", "CATSTOCK"]
    assert keyboard[3][1] == "chk:c:GOLD:l:1000:0:0"
    assert check.watched_coins(db, 42) == ["GOLD", "XAUT", "CATSTOCK"]
    # a text without a name on its own exchange reads as elsewhere: one coin, one button
    db.remove_all_watches(42)
    assert coin_names.name("RTX", "ASTER") == "RTX" and "RTXSTOCK" in ROUTE["list"]
    save(db, ("ASTER", "RTX"), ("GATE", "RTX"))
    assert check.watched_coins(db, 42) == ["RTXSTOCK"]


def test_check_shows_the_name_and_sends_the_word_as_typed(
    db: Database, table_on: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = check.Draft("XAU", "long", 1000).request()
    assert asked is not None and "GOLD" in check.COPY.checking(asked) and "XAU" not in check.COPY.checking(asked)
    tool = _tool(monkeypatch)
    chat = _Chat(db)
    chat.say("/check xau long")
    assert tool.calls[-1][1]["coin"] == "XAU"
    (answer,) = [m for m in chat.bot_msgs.values() if m.get("markup")]
    assert "GOLD long" in answer["text"] and "XAU" not in answer["text"]
    assert {d.split(":")[2] for _, d in buttons(answer["markup"]) if d != check._NOOP} == {"GOLD"}
    chat.tap(answer["id"], "📋 All the numbers")
    assert len(tool.calls) == 1  # the same check: read from what it already has
    chat.tap(answer["id"], next(b for b, d in buttons(answer["markup"]) if d.startswith("chk:r:")))
    assert tool.calls[-1][1]["coin"] == "GOLD"
    chat.say("/check xau")
    assert chat.sent[-1]["text"] == "GOLD: long or short?"


# ── lists, replies and typed removal ────────────────────────────────────────────────────────────

def test_a_long_list_counts_the_coins_people_see(db: Database, table_on: None) -> None:
    save(db, ("BITGET", "CAT"), ("BINANCE", "CATSTOCK"), *(("BINANCE", f"C{i:02}") for i in range(50)))
    assert coin_names.name("CATSTOCK", "BINANCE") == coin_names.name("CAT", "BITGET") == "CATSTOCK"
    assert "52 watches (51 coins," in handlers.handle_list(db, 42, "u", "en")


@pytest.mark.parametrize("handler, seam, answer, title", [
    (handlers.handle_call, "_call_via_mcp", {"call": "HOLD", "price": 1.0}, "⚪ HOLD: {} 4h on BINGX"),
    (handlers.handle_regime, "_regime_via_mcp", {"regime": "RANGING"}, "📊 Regime — {} 4h on BINGX"),
])
def test_call_and_regime_send_the_word_and_show_the_name(
    handler: Any, seam: str, answer: dict[str, Any], title: str,
    db: Database, table_on: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[str] = []
    monkeypatch.setattr(handlers, seam, lambda coin, *_a: sent.append(coin) or answer)
    for word in ("GOLD", "XAU"):
        assert str(handler(db, 42, "u", "en", [word, "4h", "BINGX"])).startswith(title.format("GOLD"))
    assert sent == ["GOLD", "XAU"]
    monkeypatch.setattr(handlers, seam, lambda *_a: {})
    assert "❌ 'XAU' isn't" in str(handler(db, 42, "u", "en", ["XAU", "4h", "BINGX"]))


def test_a_typed_removal_finds_the_shown_name_first_then_the_text(db: Database, table_on: None) -> None:
    gold = TEXT_OF["BINGX", "GOLD"]

    def unwatch(*words: str) -> Any:
        return handlers.handle_unwatch(db, 42, "u", "en", words)

    save(db, ("BINGX", "GOLD"), ("BINGX", gold))
    save(db, ("BINGX", "GOLD"), tf="1h")
    assert "Removed 1 watch." in unwatch("gold", "4h")
    assert rows_of(db) == [("GOLD", "4h", "BINGX", "calls"), ("GOLD", "1h", "BINGX", "calls")]

    save(db, ("BINGX", gold))
    # shown GOLD has no 1h watch; the one shown XAUT is not what was asked for
    assert "Nothing matched" in unwatch("gold", "1h")
    picked = unwatch("gold")
    assert [b for b, _ in buttons(picked.markup)] == ["🗑 GOLD · 4h · BINGX"]
    assert "Removed 1 watch." in unwatch("gold", "4h")

    # nothing shows GOLD any more: the word is now the text of the row shown XAUT
    picked = unwatch("gold")
    assert [b for b, _ in buttons(picked.markup)] == ["🗑 XAUT · 4h · BINGX", "🗑 XAUT · 1h · BINGX"]
    data = buttons(picked.markup)[0][1]
    assert data.endswith("|GOLD,,")
    left = rp.tap_remove_watch(db, 42, data)
    assert [b for b, _ in buttons(left.markup)] == ["🗑 XAUT · 1h · BINGX"]
    assert "Removed 1 watch." in unwatch("gold", "1h") and rows_of(db) == []


def test_two_words_for_one_watch_remove_that_one_alone(db: Database, table_on: None) -> None:
    assert [coin_names.name(t, "MEXC") for t in ("XAU", "GOLD")] == ["GOLD", "XAUT"]
    save(db, ("MEXC", "XAU"), ("MEXC", "GOLD"))
    reply = handlers.handle_unwatch(db, 42, "u", "en", ["XAU", "GOLD", "4h"])
    assert "Removed 1 watch" in str(reply) and rows_of(db) == [("GOLD", "4h", "MEXC", "calls")]


def test_a_typed_removal_of_several_coins_and_exchanges(db: Database, table_on: None) -> None:
    save(db, ("BINGX", "GOLD"), ("BINGX", "BTC"), ("BINANCE", "BTC"), ("BINANCE", "ETH"))
    reply = handlers.handle_unwatch(db, 42, "u", "en", ["XAUT", "BTC", "4h"])
    assert "Removed 3 watches." in reply and [r[0] for r in rows_of(db)] == ["ETH"]
    assert "Removed 1 watch." in handlers.handle_unwatch(db, 42, "u", "en", ["all", "4h"])


# ── AC 3.4: the coverage line, on both shapes of the list ───────────────────────────────────────

@pytest.mark.parametrize("on", [False, True])
@pytest.mark.parametrize("shape", SHAPES)
def test_every_recorded_watch_finds_its_count(
    shape: str, on: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    both_lists(monkeypatch, shape)
    if on:
        turn_on(tmp_path / "state.db")
    none = [
        (ex, text) for ex, text in recorded()
        if coverage_nudge.compute_coverage_estimate(text, "4h", ex)["coin_total_signals"] <= 0
    ]
    assert none == []


def _count(text: str, ex: str) -> int:
    return coverage_nudge.compute_coverage_estimate(text, "4h", ex)["coin_total_signals"]


def test_the_coverage_line_reads_the_contracts_own_row_first(
    table_on: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    today, joined = FIXTURE["by_asset"], FIXTURE["by_asset_joined"]
    assert _count("CAT", "BITGET") == today["CATSTOCK"]["count"] != today["CAT"]["count"]
    both_lists(monkeypatch, "by_asset_joined")
    assert "1000PEPE" not in joined and "1000PEPE" in joined["PEPE"]["coins"]
    assert _count("1000PEPE", "BINANCE") == joined["PEPE"]["count"]
    assert "CAT" in joined["CATSTOCK"]["coins"]
    assert _count("CAT", "BITGET") == joined["CATSTOCK"]["count"] != joined["CAT"]["count"]
    # the four places, in order: a row by name, a name in `coins`, the text as a row, in `coins`
    text = "GOLD"  # on BINGX: the coin shown XAUT
    for by_asset, count in (
        ({"XAUT": {"count": 1}, "A": {"count": 2, "coins": ["XAUT"]}, "GOLD": {"count": 3}}, 1),
        ({"A": {"count": 2, "coins": ["XAUT"]}, "GOLD": {"count": 3}}, 2),
        ({"B": {"count": 4, "coins": ["GOLD"]}, "GOLD": {"count": 3}}, 3),
        ({"B": {"count": 4, "coins": ["GOLD"]}}, 4),
        ({"B": {"count": 4}}, 0),
    ):
        monkeypatch.setattr(coverage_nudge, "_cached_perf", {"byAsset": by_asset})
        assert _count(text, "BINGX") == count


def test_the_coverage_line_of_a_new_watch_names_the_coin(
    db: Database, table_on: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    reply = handlers.handle_watch(db, 42, "u", "en", ["GOLD", "4h", "BINGX"])
    assert "no recent signal history" not in reply
    # XAUT's row is not this coin's, though `GOLD` was once the token's text
    monkeypatch.setattr(coverage_nudge, "_cached_perf", {"byAsset": {"XAUT": {"count": 900, "tier": 1}}})
    reply = handlers.handle_watch(db, 42, "u", "en", ["GOLD", "4h", "BINGX"])
    assert "Heads up: GOLD has no recent signal history" in reply


@pytest.mark.parametrize("on", [False, True])
def test_the_wizard_takes_every_recorded_name_of_the_joined_list(
    on: bool, db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.test_coin_name_words import _ticker_step

    both_lists(monkeypatch, "by_asset_joined")
    if on:
        turn_on(tmp_path / "state.db")
    step = _ticker_step(_Chat(db))
    words = {c for row in FIXTURE["by_asset_joined"].values() for c in row.get("coins", ())}
    assert "1000PEPE" in words
    plain = sorted(w for w in words if re.fullmatch(r"[A-Z0-9]{2,10}", w) and w[-3:] != "USD")
    assert len(plain) > 1000
    monkeypatch.setattr(asset_universe, "warm_coins", lambda got=asset_universe.warm_coins(): got)
    assert [w for w in plain if step(w) != w] == []
    assert step("NOTACOIN") is None


# ── off: nothing moves ──────────────────────────────────────────────────────────────────────────

def test_off_every_surface_prints_the_text(db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    save(db, ("BINGX", "GOLD"), ("BITGET", "CAT"))
    listed = handlers.handle_list(db, 42, "u", "en")
    assert "GOLD 4h on BINGX" in listed and "CAT 4h on BITGET" in listed
    assert [b for b, _ in buttons(rp.watch_picker(db, 42).markup)] \
        == ["🗑 GOLD · 4h · BINGX", "🗑 CAT · 4h · BITGET"]
    assert check.watched_coins(db, 42) == ["GOLD", "CAT"]
    assert _digest_button("GOLD", "BINGX") == ("👁 Watch GOLD 4h", "wb:GOLD:4h:BINGX:digest")
    assert "\nXAU · 4h · BINGX" in handlers.handle_watch(db, 42, "u", "en", ["XAU", "4h", "BINGX"])
    assert ("XAU", "4h", "BINGX", "calls") in rows_of(db)
    assert "Removed 1 watch." in handlers.handle_unwatch(db, 42, "u", "en", ["GOLD", "4h"])
    chat = _Chat(db)
    chat.say("/watch 4h bingx")
    assert [b for b, _ in buttons(chat.sent[-1]["markup"])][:6] == list(keyboards.WATCH_QUICKPICKS)
