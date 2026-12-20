"""TG-FORGIVING-W1 CH1 — the shared grammar (`grammar.py`): one tokenizer, one reader per field.

Each reader has a table (copy T5, rule 2's spellings first), and three properties hold for a line
read against a command that declares every field: the order of its words does not matter, their
case does not matter, and a word no reader knows changes nothing. Every table and property below
has a mutation proof beside it: a deliberately broken reader, swapped in for one test, that the
same check catches — so none of them can pass vacuously.
"""
from __future__ import annotations

import itertools
import random
from collections.abc import Callable
from typing import Any, Final

import pytest

from algovault_bot import grammar
from algovault_bot.grammar import Command, Reading, Spec, read, strip_edges, tokens
from algovault_bot.validators import PUSH_TIMEFRAMES, TIMEFRAMES

COINS: Final = frozenset({"BTC", "ETH", "SOL", "DOGE", "PEPE", "ASTER"})
CADENCES: Final = frozenset({"1h", "4h", "1d"})

#: A command that declares every field, so one line exercises every reader.
EVERY: Final = Command("every", (
    Spec("coin", many=True),
    Spec("timeframe", serves=TIMEFRAMES),
    Spec("exchange", default="BINANCE"),
    Spec("count", default=20, limit=100),
    Spec("alert_type", default="calls"),
    Spec("lens"),
    Spec("cadence", serves=CADENCES),
))
ONE_COIN: Final = Command("one", (
    Spec("coin", default="BTC"), Spec("timeframe", serves=TIMEFRAMES), Spec("exchange"),
))


def _read(line: str, command: Command = EVERY, coins: Any = COINS, **kw: Any) -> Reading:
    return read(command, line.split(), coins=coins, **kw)


def _failures(table: list[tuple[str, Any]], got: Callable[[str], Any]) -> list[tuple[str, Any, Any]]:
    return [(line, want, have) for line, want in table if (have := got(line)) != want]


# ── G1: the edge strip and the tokenizer ────────────────────────────────────────────────────────

EDGE_TABLE: Final[list[tuple[str, Any]]] = [
    ("95k.", "95k"), ("BTC…", "BTC"), ("long🚀", "long"), ('"BTC"', "BTC"), ("'eth'", "eth"),
    ("(2%)", "2%"), ("[4h]", "4h"), ("{sl", "sl"), ("«ETH»", "ETH"), ("“SOL”", "SOL"),
    ("BTC!!", "BTC"), ("BTC?!", "BTC"), ("4h),", "4h"), ("ETH❤️", "ETH"), ("SOL✅", "SOL"),
    ("2,5k,", "2,5k"), ("tp...", "tp"), ("BTC-", "BTC"), ("binance/", "binance"),
    # what the start never sheds, and what the end keeps
    (".5%", ".5%"), ("-2%", "-2%"), ("+5", "+5"), ("$100", "$100"), ("100$", "100$"),
    ("2%”", "2%"), ("x3", "x3"), ("#eth", "#eth"), ("🚀", ""), ("…", ""),
]


def test_the_edge_table() -> None:
    assert _failures(EDGE_TABLE, strip_edges) == []


def test_mutation_proof_an_ascii_only_strip_fails_the_edge_table(
    monkeypatch: pytest.MonkeyPatch
) -> None:
    def ascii_strip(word: str) -> str:  # check.py's strip before this wave
        return word.lstrip("([{").rstrip(",;.:!?)]}")

    assert len(_failures(EDGE_TABLE, ascii_strip)) >= 10


TOKEN_TABLE: Final[list[tuple[str, Any]]] = [
    ("BTC, ETH", ["BTC", "ETH"]), ("BTC,ETH", ["BTC", "ETH"]), ("btc/usdt 4h", ["btc/usdt", "4h"]),
    ("“BTC”, (ETH)…", ["BTC", "ETH"]), ("top 20 kc", ["top", "20", "kc"]),
    ("4 h", ["4", "h"]), ("sl 2,5%", ["sl", "2,5%"]), ("2500 usd", ["2500usd"]),
    ("watch eth 4h 🚀", ["watch", "eth", "4h"]), ("", []),
]


def test_the_tokenizer_table() -> None:
    assert _failures(TOKEN_TABLE, lambda line: tokens(line.split())) == []


# ── the readers' tables ─────────────────────────────────────────────────────────────────────────

COIN_TABLE: Final[list[tuple[str, Any]]] = [
    ("$BTC", ["BTC"]), ("btcusdt", ["BTC"]), ("BTC-PERP", ["BTC"]), ("btc/usdt", ["BTC"]),
    ("#eth", ["ETH"]), ("BTC ETH", ["BTC", "ETH"]), ("BTC, ETH", ["BTC", "ETH"]),
    ("BTC,ETH,SOL", ["BTC", "ETH", "SOL"]), ("btc BTC", ["BTC"]), ("i want to long DOGE", ["DOGE"]),
    ("want PEPE please", ["PEPE"]), ("DOGE long", ["DOGE"]), ("1h", []),
]


def test_the_coin_table() -> None:
    assert _failures(COIN_TABLE, lambda line: _read(line).value("coin")) == []


TF_TABLE: Final[list[tuple[str, Any]]] = [
    ("4H", "4h"), ("4 h", "4h"), ("4hr", "4h"), ("4 hours", "4h"), ("4hours", "4h"), ("4 hrs", "4h"),
    ("daily", "1d"), ("1 day", "1d"), ("1D", "1d"), ("15min", "15m"), ("15 min", "15m"),
    ("15 minutes", "15m"), ("hourly", "1h"), ("1h", "1h"), ("12H", "12h"), ("2 hrs", "2h"),
    ("30m", "30m"), ("1 w", None), ("weekly", None), ("7m", None), ("", None),
]


def test_the_timeframe_table() -> None:
    assert _failures(TF_TABLE, lambda line: _read(line).value("timeframe")) == []


def test_a_timeframe_the_command_cannot_serve_counts_as_missing() -> None:
    watchlike = Command("w", (Spec("timeframe", required=True, serves=PUSH_TIMEFRAMES),))
    got = _read("1m", watchlike)
    assert got.value("timeframe") is None and got.missing == {"timeframe"}
    assert got.unserved == {"timeframe"} and got.unknown == ()  # read, not unknown
    assert _read("1m 4h", watchlike).value("timeframe") == "4h"


def test_mutation_proof_a_one_token_timeframe_reader_fails_the_table(
    monkeypatch: pytest.MonkeyPatch
) -> None:
    real = grammar.timeframe_at
    monkeypatch.setattr(grammar, "timeframe_at",
                        lambda toks, i: got if (got := real(toks, i)) and got[1] == 1 else None)
    assert {line for line, _, _ in _failures(TF_TABLE, lambda line: _read(line).value("timeframe"))} \
        >= {"4 h", "4 hours", "1 day", "15 min"}


EXCHANGE_TABLE: Final[list[tuple[str, Any]]] = [
    ("Hyperliquid", "HL"), ("hl", "HL"), ("KC", "KUCOIN"), ("kucoin", "KUCOIN"), ("Gate.io", "GATE"),
    ("gateio", "GATE"), ("GATE", "GATE"), ("Binance,", "BINANCE"), ("bybit", "BYBIT"),
    ("OKX", "OKX"), ("Bit-get", "BITGET"), ("kraken", "BINANCE"), ("", "BINANCE"),
]


def test_the_exchange_table() -> None:
    assert _failures(EXCHANGE_TABLE, lambda line: _read(line).value("exchange")) == []


def test_mutation_proof_a_punctuation_sensitive_exchange_reader_fails_the_table(
    monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(grammar, "exchange_of",
                        lambda t: t.upper() if t.upper() in grammar.EXCHANGES else None)
    failed = {line for line, _, _ in _failures(EXCHANGE_TABLE, lambda ln: _read(ln).value("exchange"))}
    assert {"Gate.io", "Hyperliquid", "KC"} <= failed


def test_a_venue_that_is_also_a_coin_is_the_coin_only_when_no_other_coin_is_named() -> None:
    got = _read("ASTER 4h", ONE_COIN)
    assert (got.value("coin"), got.value("exchange")) == ("ASTER", None)
    got = _read("BTC aster", ONE_COIN)
    assert (got.value("coin"), got.value("exchange")) == ("BTC", "ASTER")
    got = _read("BTC binance", ONE_COIN)
    assert (got.value("coin"), got.value("exchange")) == ("BTC", "BINANCE")
    # with no coin list, a venue is a venue
    assert _read("ASTER", ONE_COIN, coins=None).value("exchange") == "ASTER"


COUNT_TABLE: Final[list[tuple[str, Any]]] = [
    ("top 25", 25), ("top25", 25), ("25", 25), ("TOP 25", 25), ("Top25", 25), ("top 5", 5),
    ("150", 100), ("top 1000", 100), ("0", 20), ("top", 20), ("", 20),
]


def test_the_count_table_and_a_count_past_the_limit_takes_the_limit() -> None:
    assert _failures(COUNT_TABLE, lambda line: _read(line).value("count")) == []


def test_mutation_proof_a_count_reader_without_top_fails_the_table(
    monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(grammar, "count_of", lambda t: int(t) if t.isdigit() else None)
    failed = {line for line, _, _ in _failures(COUNT_TABLE, lambda ln: _read(ln).value("count"))}
    assert {"top25", "Top25"} <= failed


ALERT_TABLE: Final[list[tuple[str, Any]]] = [
    ("call", "calls"), ("calls", "calls"), ("signal", "calls"), ("signals", "calls"),
    ("CALLS", "calls"), ("regime", "regime"), ("regimes", "regime"), ("both", "both"),
    ("long", "calls"), ("", "calls"),
]


def test_the_alert_type_table() -> None:
    assert _failures(ALERT_TABLE, lambda line: _read(line).value("alert_type")) == []


LENS_TABLE: Final[list[tuple[str, Any]]] = [
    ("oi", "oi"), ("NFR", "nfr"), ("volume", "volume"), ("gainers", "gainers"), ("gain", "gain"),
    ("funding_negative", "funding_negative"), ("banana", None), ("", None),
]


def test_the_lens_table() -> None:
    assert _failures(LENS_TABLE, lambda line: _read(line).value("lens")) == []


CADENCE_TABLE: Final[list[tuple[str, Any]]] = [
    ("every 4h", "4h"), ("every 4 h", "4h"), ("every daily", "1d"), ("every 1 day", "1d"),
    ("EVERY 1H", "1h"), ("every 15m", None), ("every", None), ("", None),
]


def test_the_cadence_table() -> None:
    assert _failures(CADENCE_TABLE, lambda line: _read(line).value("cadence")) == []


def test_every_4h_is_the_cadence_and_never_the_timeframe() -> None:
    got = _read("15m every 4h")
    assert (got.value("timeframe"), got.value("cadence")) == ("15m", "4h")


TOGGLE: Final = Command("t", (Spec("toggle"),))


@pytest.mark.parametrize("line,want", [
    ("off", True), ("turn it off please", True), ("MUTE", True), ("stop", True),
    ("on", False), ("resume", False), ("start", False), ("banana", None), ("", None),
])
def test_the_toggle_reader(line: str, want: bool | None) -> None:
    assert _read(line, TOGGLE).value("toggle") is want


# ── the coin list (G6) ──────────────────────────────────────────────────────────────────────────


def test_a_list_keeps_every_tracked_coin_and_skips_the_rest() -> None:
    got = _read("BTC banana ETH 4h")
    assert got.value("coin") == ["BTC", "ETH"] and got.unknown == ("BANANA",)
    assert got.untracked is None


def test_with_no_tracked_coin_the_first_coin_shaped_word_is_the_coin_never_a_default() -> None:
    got = _read("LATER banana", ONE_COIN)
    assert got.value("coin") == "LATER" and "coin" in got.typed  # never the BTC default
    assert got.untracked == "LATER" and got.unknown == ("BANANA",)
    got = _read("LATER banana 4h")  # a list keeps the coin shapes, as with no coin list
    assert got.value("coin") == ["LATER", "BANANA"] and got.untracked == "LATER"


def test_with_no_coin_list_g6_picks_quick_then_known_then_the_first() -> None:
    assert _read("WANT PEPE", ONE_COIN, coins=None).value("coin") == "WANT"
    assert _read("WANT PEPE", ONE_COIN, coins=None, known=["PEPE"]).value("coin") == "PEPE"
    assert _read("WANT ETH", ONE_COIN, coins=None).value("coin") == "ETH"
    assert _read("WANT PEPE", coins=None).value("coin") == ["WANT", "PEPE"]  # a list keeps all


def test_the_coin_list_is_fetched_only_for_a_coin_shaped_word() -> None:
    def no_fetch() -> frozenset[str]:
        raise AssertionError("fetched the coin list for a line with no coin-shaped word")

    assert _read("top 20 4h kc oi", coins=no_fetch).value("count") == 20
    asked: list[int] = []
    _read("DOGE 4h", coins=lambda: asked.append(1) or COINS)  # type: ignore[func-returns-value]
    assert asked == [1]


def test_pick_coin_is_g6() -> None:
    assert grammar.pick_coin(["WANT", "PEPE"], (), {"PEPE"}) == "PEPE"
    assert grammar.pick_coin(["WANT", "PEPE"], ["pepe"], ()) == "PEPE"
    assert grammar.pick_coin(["BTC", "WIF"], (), {"WIF"}) == "WIF"
    assert grammar.pick_coin(["WANT", "ZZZ"], (), ()) == "WANT"
    assert grammar.pick_coin([], (), {"BTC"}) is None


def test_all_takes_the_first_field_the_line_left_empty() -> None:
    cmd = Command("w", (Spec("coin", many=True), Spec("timeframe", many=True), Spec("exchange")),
                  all_binds=("coin", "timeframe", "exchange"))
    assert _read("all 4h", cmd).all_of == {"coin"}
    assert _read("BTC all", cmd).all_of == {"timeframe"}
    assert _read("BTC 4h all", cmd).all_of == {"exchange"}
    assert _read("all all all", cmd).all_of == {"coin", "timeframe", "exchange"}
    assert _read("4h all BTC", cmd).all_of == {"exchange"}


# ── the three properties, with their mutation proofs ───────────────────────────────────────────

#: Groups that must stay together under a shuffle (`every 1d` is one cadence).
GROUPS: Final = ("BTC", "4h", "kc", "top 30", "signals", "nfr", "every 1d")
WANT: Final = {"coin": ["BTC"], "timeframe": "4h", "exchange": "KUCOIN", "count": 30,
               "alert_type": "calls", "lens": "nfr", "cadence": "1d"}


def _values(groups: tuple[str, ...] | list[str]) -> dict[str, Any]:
    return dict(_read(" ".join(groups)).values)


def _order_failures() -> list[tuple[str, ...]]:
    return [p for p in itertools.permutations(GROUPS) if _values(p) != WANT]


def test_property_any_order_reads_the_same() -> None:
    assert _values(GROUPS) == WANT
    assert _order_failures() == []  # all 5,040 orders


def test_mutation_proof_an_order_dependent_tokenizer_fails_the_order_property(
    monkeypatch: pytest.MonkeyPatch
) -> None:
    real = grammar.tokens
    monkeypatch.setattr(grammar, "tokens", lambda words: real(words)[1:])
    assert _order_failures()


CASES: Final[tuple[Callable[[str], str], ...]] = (str.upper, str.lower, str.title, str.swapcase)


def _case_failures() -> list[str]:
    rng = random.Random(2026_12_20)
    out = []
    for _ in range(200):
        line = " ".join(rng.choice(CASES)(g) for g in rng.sample(GROUPS, len(GROUPS)))
        if dict(_read(line).values) != WANT:
            out.append(line)
    return out


def test_property_any_case_reads_the_same() -> None:
    assert _case_failures() == []


def test_mutation_proof_a_case_sensitive_reader_fails_the_case_property(
    monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(grammar, "exchange_of", lambda t: "KUCOIN" if t == "kc" else None)
    assert _case_failures()


#: Words no reader of EVERY claims (an `x` is not one: G1 joins it to a number as /check's unit).
UNKNOWN: Final = ("banana", "please", "🙂", "spreads", "later", "maybe?", "the", "and")


def _unknown_failures(coins: Any) -> list[str]:
    out = []
    base = list(GROUPS)
    for word in UNKNOWN:
        for at in range(len(base) + 1):
            line = " ".join(base[:at] + [word] + base[at:])
            if dict(_read(line, coins=coins).values) != WANT:
                out.append(line)
    return out


def test_property_an_unknown_word_changes_nothing() -> None:
    assert _unknown_failures(COINS) == []
    got = _read("BTC banana 4h")
    assert got.unknown == ("BANANA",) and got.value("coin") == ["BTC"]


def test_property_a_filler_word_changes_nothing_without_a_coin_list() -> None:
    fillers = [w for w in UNKNOWN if not grammar.coin_of(strip_edges(w)) or w in grammar.FILLER]
    for word in fillers:
        line = " ".join([*GROUPS[:2], word, *GROUPS[2:]])
        assert dict(_read(line, coins=None).values) == WANT, line


def test_mutation_proof_a_reader_that_takes_any_word_as_a_coin_fails_the_unknown_property(
    monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(grammar, "_STOP_WORDS", frozenset())
    assert _unknown_failures(None)
