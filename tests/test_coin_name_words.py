"""TG-COIN-NAMES-W1 CH2: the bot reads back every name it shows.

Every command's own reader gets all 1,762 usual names of the recorded day, and the word tables of
the grammar, the typed commands, the slashless lines and /check are read again with the table on.
"""
from __future__ import annotations

import json
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Final
from unittest.mock import patch

import pytest

from algovault_bot import asset_universe, batch, check, coin_names, grammar, handlers
from algovault_bot.db import Database
from algovault_bot.validators import ValidationError, normalize_coin
from tests import test_check, test_forgiving_commands, test_free_text, test_grammar
from tests.test_coin_names import FIXTURE, ROUTE
from tests.test_free_text import _Chat

NAMES: Final[list[str]] = sorted(ROUTE["list"])
ONE_LETTER: Final = {n for n in NAMES if len(n) == 1}
#: names that every command reads as something else when typed without `$`
FILLER: Final = {"AT", "IN", "ME", "ON", "ORDER", "THE", "USDC"}
REPO: Final = Path(__file__).resolve().parent.parent


def turn_on(db_path: str | Path, answer: Any = ROUTE) -> None:
    """The table as the last good answer beside a database gives it."""
    coin_names._file(str(db_path)).write_text(json.dumps({"etag": None, "answer": answer}))
    coin_names.use(str(db_path))


@pytest.fixture(autouse=True)
def _fresh(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Off, and today's public list in the cache (a command never fetches here)."""
    coin_names._reset_for_test()
    check.reset_state()
    public_list(monkeypatch, "by_asset")
    yield
    coin_names._reset_for_test()
    check.reset_state()


def public_list(monkeypatch: pytest.MonkeyPatch, shape: str) -> None:
    monkeypatch.setattr(asset_universe, "_cached_perf", {"byAsset": FIXTURE[shape]})
    monkeypatch.setattr(asset_universe, "_cached_at", time.time())


@pytest.fixture()
def table_on(tmp_path: Path) -> None:
    turn_on(tmp_path / "state.db")


# ── AC 2.1: every name, every reader ────────────────────────────────────────────────────────────

def _call(word: str) -> Any:
    return handlers.read_coin_tf_exchange(grammar.CALL, [word, "4h"])


def _slashless(word: str) -> Any:
    return handlers.read_slashless(f"call {word} 4h", asset_universe.coin_list())


#: command → what the bot's own reader makes of one typed name, as the name (None = not read)
READERS: Final[dict[str, Callable[[str], Any]]] = {
    "watch": lambda w: ",".join(handlers.read_watch([w, "4h"]).coins or ()) or None,
    "call": lambda w: (got := _call(w))[1:] == ("4h", "BINANCE") and got[0],
    "regime": lambda w: handlers.read_coin_tf_exchange(grammar.REGIME, ["4h", w])[0],
    "check": lambda w: check.parse_line([w, "long"], (), asset_universe.coin_list()).coin,
    "a line without a slash": lambda w: _call(w)[0] if _slashless(w) == f"/call {w} 4h" else None,
    "unwatch": lambda w: " ".join(handlers.read_unwatch([w, "4h"], NAMES)[1]) or None,
}


def _missed(command: str, mark: str = "") -> set[str]:
    coins = asset_universe.coin_list()
    with patch.object(asset_universe, "coin_list", lambda: coins):  # built once, not 1,762 times
        return {n for n in NAMES if READERS[command](mark + n) != n}


@pytest.mark.parametrize("shape", ["by_asset", "by_asset_joined"])
@pytest.mark.parametrize("command", READERS)
def test_every_name_typed_with_a_dollar_reads_back(
    command: str, shape: str, table_on: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    public_list(monkeypatch, shape)
    assert len(NAMES) == 1762
    assert _missed(command, "$") == set()


@pytest.mark.parametrize("shape", ["by_asset", "by_asset_joined"])
def test_without_a_dollar_only_command_words_and_one_letter_names_are_missed(
    shape: str, table_on: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`HL` is Hyperliquid's word: today's list has no such coin, so it stays the exchange."""
    public_list(monkeypatch, shape)
    assert _missed("watch") == ONE_LETTER | FILLER | {"ALL", "HL"}
    assert _missed("call") == _missed("regime") == ONE_LETTER | FILLER | {"HL"}
    assert _missed("a line without a slash") == ONE_LETTER | FILLER | {"HL"}
    assert _missed("check") == {"4", "A"} | FILLER  # it always read one letter as a ticker


def test_off_misses_what_it_misses_today() -> None:
    assert not coin_names.on()
    today = _missed("call", "$") & set(FIXTURE["by_asset"])
    cut_or_refused = {n for n in NAMES if grammar._coin_candidate(f"${n}") != n}
    assert len(cut_or_refused) == 44 and today <= cut_or_refused
    assert {n for n in NAMES if grammar.coin_of(f"${n}") != n} == {"4", "EURUSD", "GBPUSD", "NZDUSD"}


@pytest.mark.parametrize("case", [str.lower, str.title])
def test_any_case(case: Callable[[str], str], table_on: None) -> None:
    assert [n for n in NAMES if READERS["watch"](case("$" + n)) != n] == []


@pytest.mark.parametrize("joiner", [",", ", ", " "])
def test_a_list_of_names_reads_back_through_the_batch_parser(joiner: str, table_on: None) -> None:
    """/watch $A,$B … 4h: the line, then the pending text the confirmation button reads again."""
    for at in range(0, len(NAMES), 25):
        some = NAMES[at:at + 25]
        spec = handlers.read_watch([*joiner.join(f"${n}" for n in some).split(), "4h"])
        assert spec.coins == some
        assert batch.parse_coins(spec.raw("coins"), ["no"]) == some
        assert batch.parse_coins(",".join(f"${n}" for n in some), ["no"]) == some


def test_the_reply_to_which_coin_reads_every_name(table_on: None, tmp_path: Path) -> None:
    """The wizard's own text step, once with the name alone and once with `$`."""
    db = Database(str(tmp_path / "state.db"))
    chat = _Chat(db)
    wizard_step = _ticker_step(chat)
    for mark in ("", "$"):
        got = [wizard_step(mark + n) for n in NAMES]
        assert got == NAMES


def _ticker_step(chat: _Chat) -> Callable[[str], str | None]:
    """The coin the watch wizard's typed-ticker step keeps (None = it asked again)."""
    import asyncio
    from types import SimpleNamespace

    from telegram.ext import ConversationHandler, MessageHandler

    conv = next(h for hs in chat.app.handlers.values() for h in hs
                if isinstance(h, ConversationHandler) and h.name == "watch_wizard")
    (step,) = [h for h in conv.states[0] if isinstance(h, MessageHandler)]

    async def reply_text(*_a: Any, **_k: Any) -> None:
        return None

    def run(text: str) -> str | None:
        ctx = SimpleNamespace(user_data={})
        message = SimpleNamespace(text=text, reply_text=reply_text)
        asyncio.run(step.callback(SimpleNamespace(message=message), ctx))  # type: ignore[arg-type]
        return ctx.user_data.get("wz_watch", {}).get("coin")

    return run


def test_the_wizard_still_refuses_what_is_no_coin(table_on: None, tmp_path: Path) -> None:
    step = _ticker_step(_Chat(Database(str(tmp_path / "state.db"))))
    assert [step(t) for t in ("NOTACOIN", "$", "", "BTC ETH", "$NOTACOIN", "BTC/USDT")] == [None] * 6


# ── the rules, one by one ───────────────────────────────────────────────────────────────────────

def test_a_name_counts_whole_before_a_quote_ending_is_cut(table_on: None) -> None:
    assert [grammar.coin_of(w) for w in ("eurusd", "$EURUSD", "GBPUSD", "BTCUSD", "btc/usdt", "WIFUSD")] \
        == ["EURUSD", "EURUSD", "GBPUSD", "BTC", "BTC", "WIF"]


def test_a_name_counts_before_the_2_to_10_rule_up_to_20_characters(table_on: None, tmp_path: Path) -> None:
    assert grammar._coin_candidate("shanmianmian") == "SHANMIANMIAN"
    assert grammar._coin_candidate("shanmianmia") is None  # eleven letters, on no list
    assert normalize_coin("shanmianmian") == "SHANMIANMIAN"
    with pytest.raises(ValidationError):
        normalize_coin("shanmianmia")
    long_ = {**ROUTE, "list": [*ROUTE["list"], "N" * 20, "N" * 21]}
    turn_on(tmp_path / "long.db", long_)
    assert grammar.coin_of("n" * 20) == "N" * 20 and grammar.coin_of("n" * 21) is None
    assert grammar._coin_candidate("$" + "n" * 21) is None
    with pytest.raises(ValidationError):
        normalize_coin("n" * 21)


def test_one_letter_and_4_only_with_a_dollar(table_on: None) -> None:
    for word in sorted(ONE_LETTER):
        assert grammar._coin_candidate(word) is None, word
        assert grammar._coin_candidate("$" + word) == word
    assert handlers.read_watch(["BTC", "4", "h"]).coins == ["BTC"]
    assert handlers.read_watch(["BTC", "4", "4h"]).coins == ["BTC"]
    assert handlers.read_watch(["BTC", "$4", "4h"]).coins == ["BTC", "4"]


def test_a_command_word_is_the_coin_only_with_a_dollar(table_on: None) -> None:
    for name in sorted(FILLER):
        assert handlers.read_watch([name, "4h"]).coins is None
        assert _call(name)[0] == "BTC" and _call("$" + name)[0] == name
    assert handlers.read_coin_tf_exchange(grammar.CALL, ["hl"]) == ("BTC", "1h", "HL")
    assert handlers.read_coin_tf_exchange(grammar.CALL, ["$hl", "hl"]) == ("HL", "1h", "HL")
    assert handlers.read_watch(["$HL", "BTC", "4h"]).coins == ["HL", "BTC"]


def test_an_exchange_that_is_a_coin_today_stays_one(table_on: None) -> None:
    assert _call("aster") == ("ASTER", "4h", "BINANCE")
    assert handlers.read_coin_tf_exchange(grammar.CALL, ["btc", "aster"]) == ("BTC", "1h", "ASTER")


def test_a_removal_that_names_a_coin_not_watched_removes_nothing(table_on: None) -> None:
    """`$HL` is a coin with no row in the list: it must not pass for one of the watched coins."""
    for line in ("$HL 4h", "BTC $HL 4h", "BTC $QQQ 4h"):
        assert not handlers.read_unwatch(line.split(), {"BTC"})[0], line
    assert handlers.read_unwatch(["BTC", "4h"], {"BTC"})[0]


def test_a_word_off_the_list_reads_as_today(table_on: None) -> None:
    for line in ("$KPEPE 4h", "KPEPE 4h", "NOTACOIN 4h", "btcusdt 4h", "#BTC 4h", "BTC-PERP 4h"):
        words = line.split()
        on = handlers.read_watch(words)
        state, coin_names._state = coin_names._state, (coin_names._OFF, None)
        assert handlers.read_watch(words) == on, line
        coin_names._state = state


def test_the_coin_named_all_is_never_every_coin(table_on: None, tmp_path: Path) -> None:
    db = Database(str(tmp_path / "state.db"))
    spec = handlers.read_watch(["$ALL", "4h"])
    assert (spec.coins, spec.coins_is_all) == (["ALL"], False)
    assert handlers.read_watch(["all", "4h"]).coins_is_all
    reply = handlers.handle_watch(db, 42, None, None, ["$ALL", "4h"])
    assert not reply.confirm
    assert [(r["coin"], r["timeframe"]) for r in db.list_watches(42)] == [("ALL", "4h")]


def test_the_coin_named_all_survives_the_confirmation_button(table_on: None, tmp_path: Path) -> None:
    db = Database(str(tmp_path / "state.db"))
    spec = handlers.read_watch(["$ALL", "4h"])
    db.upsert_subscriber(42, None, None)
    pending = {"coins_raw": spec.raw("coins"), "tfs_raw": "4h", "exch_raw": "BINANCE",
               "alert_type": "calls", "coins_is_all": False}
    handlers.commit_watch_batch(db, 42, pending, "add")
    assert [r["coin"] for r in db.list_watches(42)] == ["ALL"]


# /check: a name that is also a value

def _check(line: str) -> tuple[Any, ...]:
    d = check.parse_line(line.split(), (), asset_universe.coin_list())
    return d.coin, d.side, d.size_usd, d.leverage, d.stop_pct


@pytest.mark.parametrize("line,want", [
    ("$4 long", ("4", "long", 1000, None, None)),
    ("long $4 500 5x sl 2", ("4", "long", 500, 5, 2)),
    ("btc long $4", ("BTC", "long", 4, None, None)),       # beside a coin it is the size
    ("long sl $4", (None, "long", 1000, None, None)),      # a marker's value is never the coin
    ("4 long", (None, "long", 4, None, None)),             # without `$` it is a number
    ("please $4 now-ish long", ("4", "long", 1000, None, None)),  # beside a word on no list
    ("usd1 long", ("USD1", "long", 1000, None, None)),
    ("btc long usd1", ("BTC", "long", 1, None, None)),
    ("$on long", ("ON", "long", 1000, None, None)),
    ("$t short", ("T", "short", 1000, None, None)),
])
def test_check_reads_a_name_that_is_also_a_value(
    line: str, want: tuple[Any, ...], table_on: None
) -> None:
    assert _check(line) == want


def test_a_slashless_check_reads_every_name(table_on: None) -> None:
    coins = asset_universe.coin_list()
    assert [n for n in NAMES if handlers.read_slashless(f"check ${n} long", coins) is None] == []


def test_every_name_survives_a_check_button(table_on: None) -> None:
    for name in NAMES:
        data = check.encode("c", check.Draft(coin=name, side="long"))
        assert len(data.encode()) <= check.CALLBACK_MAX_BYTES
        assert check.decode(data) == ("c", check.Draft(coin=name, side="long")), name
    assert check.decode("chk:c:NO COIN:l:1000:0:0") is None
    assert check.decode("chk:c:$BTC:l:1000:0:0") is None


# the coin list a typed command checks against

def test_the_coin_list_holds_every_name_and_every_old_text(
    table_on: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    today = set(FIXTURE["by_asset"])
    assert asset_universe.warm_coins() == (coin_names.words() | today) - {"HL"}
    public_list(monkeypatch, "by_asset_joined")
    assert asset_universe.warm_coins() >= (coin_names.words() | today) - {"HL"}


def test_with_no_public_list_the_table_is_the_coin_list(
    table_on: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(asset_universe, "_cached_perf", None)
    monkeypatch.setattr(asset_universe, "_fetch_perf", lambda: None)
    assert asset_universe.coin_list() == coin_names.words() - {"HL", "ASTER"}


def test_a_cold_coin_list_is_still_fetched_with_the_table_on(
    table_on: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`warm_coins` answers from the table alone; the command's own read goes and gets the list."""
    monkeypatch.setattr(asset_universe, "_cached_perf", None)

    def fetch() -> None:
        public_list(monkeypatch, "by_asset")

    monkeypatch.setattr(asset_universe, "_fetch_perf", fetch)
    assert "ASTER" not in (asset_universe.warm_coins() or ())
    assert "ASTER" in (asset_universe.coin_list() or ())


def test_both_shapes_of_the_public_list_hold_every_recorded_word(
    monkeypatch: pytest.MonkeyPatch
) -> None:
    """Off, the list may already have its new shape: the recorded names in `coins` still count."""
    recorded = {str(w).upper() for w in FIXTURE["by_asset"]}
    assert asset_universe.warm_coins() == recorded
    public_list(monkeypatch, "by_asset_joined")
    warm = asset_universe.warm_coins()
    assert warm is not None and len(recorded - warm) == 0


# ── AC 2.2: the four files' own tables, read again with the table on ────────────────────────────

def _lines_of(test: Any) -> list[str]:
    """The first argument of a parametrized test's rows."""
    (mark,) = [m for m in test.pytestmark if m.name == "parametrize"]
    rows = mark.args[1]
    return [r if isinstance(r, str) else r[0] for r in rows]


def _table_lines() -> dict[str, tuple[Callable[[str], Any], list[str]]]:
    """reader → (how it reads a line, every line the four files' tables give it)."""
    every = [line for name in ("EDGE", "TOKEN", "COIN", "TF", "EXCHANGE", "COUNT", "ALERT", "LENS",
                               "CADENCE") for line, _ in getattr(test_grammar, f"{name}_TABLE")]
    marked = [line for marker in test_check.STOP_MARKERS + test_check.TARGET_MARKERS
              for form in test_check.G2_FORMS for c in test_check.CONNECTORS
              for line in (f"BTC long {marker} {c} {form}", f"{marker} {c} {form} BTC long")]
    checks = [line for line, _ in test_check.PARSER_TABLE] + [
        *_lines_of(test_check.test_grammar_markers_and_value_shaped_tokens_are_never_coins),
        *_lines_of(test_free_text.test_the_check_predicate_is_parse_lines_own_reading), *marked,
    ]
    free = [
        *_lines_of(test_free_text.test_a_line_with_an_unknown_word_or_nothing_to_read_runs_nothing),
        *(line for command, rows in test_forgiving_commands.PARSER_TABLE.items() if command != "notifications"
          for line in (f"{command} {row[0]}" for row in rows)),
    ]
    out: dict[str, tuple[Callable[[str], Any], list[str]]] = {
        "any command": (lambda x: _plain(grammar.read(test_grammar.EVERY, x.split(),
                                                      coins=handlers._coin_list)), every),
        "check": (lambda x: check.parse_line(x.split(), (), handlers._coin_list()), checks),
        "no slash": (lambda x: handlers.read_slashless(x, handlers._coin_list()), free),
    }
    for command, rows in test_forgiving_commands.PARSER_TABLE.items():
        out[command] = (lambda x, c=command: test_forgiving_commands.reading(c, x),
                        [line for line, _ in rows])
    return out


def _plain(got: grammar.Reading) -> Any:
    return dict(got.values), got.typed, got.all_of, got.unknown, got.untracked


@pytest.mark.parametrize("shape", ["by_asset", "by_asset_joined"])
def test_the_existing_tables_read_the_same_with_the_table_on(
    shape: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Against the live public list of the recorded day, off and on. No line of the four files
    holds a word that is a coin only now, so not one of them may differ."""
    def readings() -> dict[tuple[str, str], Any]:
        coins = asset_universe.coin_list()
        monkeypatch.setattr(handlers, "_coin_list", lambda: coins)
        return {(r, x): read(x) for r, (read, lines) in _table_lines().items() for x in lines}

    off = readings()
    turn_on(tmp_path / "state.db")
    public_list(monkeypatch, shape)
    on = readings()
    assert len(off) > 2500
    assert {k: (off[k], on[k]) for k in off if off[k] != on[k]} == {}
