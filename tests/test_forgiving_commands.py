"""TG-FORGIVING-W1 CH2 — every typed command reads its words through the shared grammar.

`PARSER_TABLE` holds, per command, every before/after row of the approved copy (T5), every
example of its nine rules, every failing input of the survey, the forms that already worked, and
the bare form (unchanged). Each row is replayed through the handler's OWN reader — the function
the handler itself calls — against a fixed coin list, so the table pins the code that serves.

Three properties hold for every command: any order reads the same, any case reads the same, and
a word no reader knows changes nothing. Each table and property carries a mutation proof.

The table replay needs no pytest: `python -m tests.test_forgiving_commands` (the deployed tree,
CH4) prints one `FORGIVING_TABLES_ROWS` line per command and `FORGIVING_TABLES_VERDICT`.
"""
from __future__ import annotations

import asyncio
import itertools
import random
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Final
from unittest.mock import patch

from algovault_bot import grammar, handlers, keyboards, messages, remove_picker, wizard
from algovault_bot.grammar import Command, Spec

if TYPE_CHECKING:  # pragma: no cover — pytest is not needed to replay the tables
    import pytest

    from algovault_bot.db import Database

#: The coin list every row reads against (the live one is the signal-performance assets).
COINS: Final = frozenset({"BTC", "ETH", "SOL", "DOGE", "PEPE", "ARB", "ZEC", "ASTER"})
BINANCE: Final = "BINANCE"


# ── each command's reader, normalized to a comparable tuple ─────────────────────────────────────

def _watch(words: list[str]) -> Any:
    s = handlers.read_watch(words)
    return (
        "all" if s.coins_is_all else (tuple(s.coins) if s.coins else None),
        "all" if s.tfs_is_all else (tuple(s.tfs) if s.tfs else None),
        "all" if s.exchanges_is_all else tuple(s.exchanges),
        s.alert_type,
    )


def _unwatch(words: list[str]) -> Any:
    """(removes, every named coin, the timeframe, the exchange) — None = any."""
    removes, coins, only = handlers.read_unwatch(words, COINS)
    return (removes, " ".join(coins) or None, only.timeframe, only.exchange)


def _unscanwatch(words: list[str]) -> Any:
    """(the digest key, removes) — removes: the line named a part and read whole."""
    removes, key, _ = handlers.read_unscanwatch(words)
    return (*key, removes)


READERS: Final[dict[str, Callable[[list[str]], Any]]] = {
    "watch": _watch,
    "regime": lambda w: handlers.read_coin_tf_exchange(grammar.REGIME, w),
    "call": lambda w: handlers.read_coin_tf_exchange(grammar.CALL, w),
    "scan": handlers._parse_scan_args,
    "scanwatch": handlers._parse_scanwatch_args,
    "funding": handlers._parse_funding_args,
    "unwatch": _unwatch,
    "unscanwatch": _unscanwatch,
    "notifications": handlers.notifications_choice,
}


@contextmanager
def coin_list(coins: frozenset[str] | None = COINS) -> Iterator[None]:
    """Every typed command reads against `handlers._coin_list`; pin it for the replay."""
    real = handlers._coin_list
    handlers._coin_list = lambda: coins  # type: ignore[assignment]
    try:
        yield
    finally:
        handlers._coin_list = real  # type: ignore[assignment]


def reading(command: str, line: str) -> Any:
    return READERS[command](line.split())


# ── PARSER_TABLE ────────────────────────────────────────────────────────────────────────────────

def _w(coins: Any, tfs: Any, exch: Any = (BINANCE,), kind: str = "calls") -> Any:
    return (coins, tfs, exch, kind)


BTC_4H: Final = _w(("BTC",), ("4h",))
ASK_TF_BTC: Final = _w(("BTC",), None)

PARSER_TABLE: Final[dict[str, list[tuple[str, Any]]]] = {
    "watch": [
        ("", _w(("BTC",), ("1h",))),                          # bare, unchanged
        ("4h BTC", BTC_4H), ("BTC 4h long", BTC_4H),          # copy rows, survey
        ("btc", ASK_TF_BTC), ("BTC, ETH 4h", _w(("BTC", "ETH"), ("4h",))),
        ("BTC 4h", BTC_4H), ("BTC,ETH 1h,4h binance,bybit regime",
                             _w(("BTC", "ETH"), ("1h", "4h"), ("BINANCE", "BYBIT"), "regime")),
        ("ETH 1h Bybit regime", _w(("ETH",), ("1h",), ("BYBIT",), "regime")),
        ("all 4h", _w("all", ("4h",))), ("BTC all", _w(("BTC",), "all")),
        ("BTC 4h all", _w(("BTC",), ("4h",), "all")),
        # rule 2 — coins
        ("$BTC 4h", BTC_4H), ("btcusdt 4h", BTC_4H), ("BTC-PERP 4h", BTC_4H),
        ("btc/usdt 4h", BTC_4H), ("BTC ETH 4h", _w(("BTC", "ETH"), ("4h",))),
        # rule 2 — timeframes
        ("BTC 4H", BTC_4H), ("BTC 4 h", BTC_4H), ("BTC 4hr", BTC_4H), ("BTC 4 hours", BTC_4H),
        ("BTC daily", _w(("BTC",), ("1d",))), ("BTC 1 day", _w(("BTC",), ("1d",))),
        ("BTC 15min", _w(("BTC",), ("15m",))),
        # rule 2 — exchanges, alert types
        ("BTC 4h Hyperliquid", _w(("BTC",), ("4h",), ("HL",))),
        ("BTC 4h KC", _w(("BTC",), ("4h",), ("KUCOIN",))),
        ("BTC 4h Gate.io", _w(("BTC",), ("4h",), ("GATE",))),
        ("BTC 4h call", BTC_4H), ("BTC 4h calls", BTC_4H), ("BTC 4h signals", BTC_4H),
        ("BTC 4h both", _w(("BTC",), ("4h",), (BINANCE,), "both")),
        # rule 3 — unknown words skipped; rule 5 — a missing coin or timeframe is asked for
        ("BTC 4h please banana", BTC_4H), ("BTC 1m", ASK_TF_BTC), ("BTC 5h", ASK_TF_BTC),
        ("4h kc regime", _w(None, ("4h",), ("KUCOIN",), "regime")), ("kc", _w(None, None, ("KUCOIN",))),
    ],
    "regime": [
        ("", ("BTC", "1h", BINANCE)),                         # bare, unchanged (and mnu:regime)
        ("Eth", ("ETH", "1h", BINANCE)), ("4h eth", ("ETH", "4h", BINANCE)),
        ("ETH 4h bybit extra", ("ETH", "4h", "BYBIT")), ("BTC 4h", ("BTC", "4h", BINANCE)),
        ("ETH 1h Bybit", ("ETH", "1h", "BYBIT")), ("$BTC", ("BTC", "1h", BINANCE)),
        ("btcusdt daily", ("BTC", "1d", BINANCE)), ("BTC-PERP 4 hours", ("BTC", "4h", BINANCE)),
        ("sol Hyperliquid", ("SOL", "1h", "HL")), ("SOL KC", ("SOL", "1h", "KUCOIN")),
        ("SOL Gate.io 15min", ("SOL", "15m", "GATE")), ("NOTACOIN", ("NOTACOIN", "1h", BINANCE)),
    ],
    "call": [
        ("", ("BTC", "1h", BINANCE)),                         # bare, unchanged (and mnu:call)
        ("SOL short", ("SOL", "1h", BINANCE)), ("SOL short please", ("SOL", "1h", BINANCE)),
        ("btc", ("BTC", "1h", BINANCE)), ("BTC 1h long", ("BTC", "1h", BINANCE)),
        ("BTC 4h", ("BTC", "4h", BINANCE)), ("ETH 1h Bybit", ("ETH", "1h", "BYBIT")),
        ("btc/usdt 4H Hyperliquid", ("BTC", "4h", "HL")), ("eth kc 1 day", ("ETH", "1d", "KUCOIN")),
        ("ETH gate.io", ("ETH", "1h", "GATE")), ("PEPE 15 min", ("PEPE", "15m", BINANCE)),
    ],
    "scan": [
        ("", (20, "15m", BINANCE, None)),                     # bare, unchanged
        ("top 20", (20, "15m", BINANCE, None)), ("20 kc", (20, "15m", "KUCOIN", None)),
        ("HYPERLIQUID", (20, "15m", "HL", None)), ("BTC", (20, "15m", BINANCE, None)),
        ("top20", (20, "15m", BINANCE, None)), ("20", (20, "15m", BINANCE, None)),
        ("Gate.io", (20, "15m", "GATE", None)), ("nfr 20", (20, "15m", BINANCE, "nfr")),
        ("gain 1h", (20, "1h", BINANCE, "gain")), ("150", (100, "15m", BINANCE, None)),
        ("20 1m BINANCE", (20, "1m", BINANCE, None)), ("top 10 4 hours bybit volume",
                                                       (10, "4h", "BYBIT", "volume")),
        ("garbage", (20, "15m", BINANCE, None)), ("0", (20, "15m", BINANCE, None)),
    ],
    "scanwatch": [
        ("", (20, "15m", BINANCE, "1h", None)),               # bare, unchanged
        ("4h 1h", (20, "4h", BINANCE, "1h", None)), ("kc", (20, "15m", "KUCOIN", "1h", None)),
        ("nfr 4h", (20, "4h", BINANCE, "4h", "nfr")), ("1d BYBIT", (20, "1d", "BYBIT", "1d", None)),
        ("top 20 on BINGX", (20, "15m", "BINGX", "1h", None)), ("top20 4h", (20, "4h", BINANCE, "4h", None)),
        ("15m every 4h", (20, "15m", BINANCE, "4h", None)),
        ("every 4h 15m", (20, "15m", BINANCE, "4h", None)),
        ("Hyperliquid 1h every daily", (20, "1h", "HL", "1d", None)),
        ("Gate.io", (20, "15m", "GATE", "1h", None)), ("top 500", (100, "15m", BINANCE, "1h", None)),
        ("20 1m BINANCE", (20, "15m", BINANCE, "1h", None)),
        ("4h every 15m", (20, "4h", BINANCE, "4h", None)),
    ],
    "funding": [
        ("", 5),                                              # bare, unchanged (and mnu:funding)
        ("top 10", 10), ("10 spreads", 10), ("25", 20), ("10", 10), ("top10", 10),
        ("banana", 5), ("0", 5), ("20", 20),
    ],
    "unwatch": [
        ("", (False, None, None, None)),                      # bare: the picker, unchanged
        ("BTC", (False, "BTC", None, None)), ("BTC 4h", (True, "BTC", "4h", None)),
        ("4h BTC", (True, "BTC", "4h", None)), ("BTC all", (True, "BTC", None, None)),
        ("all 1m", (True, None, "1m", None)), ("BTC 4h binance", (True, "BTC", "4h", BINANCE)),
        ("$btc 4 hours KC", (True, "BTC", "4h", "KUCOIN")), ("4h", (False, None, "4h", None)),
        ("eth Hyperliquid", (False, "ETH", None, "HL")), ("btc please", (False, "BTC", None, None)),
        ("Gate.io", (False, None, None, "GATE")),
        # review 1 R2: a word it cannot read never widens a removal — it lists instead
        ("BTC all kraken", (False, "BTC", None, None)), ("all all binance.us", (False, None, None, None)),
        ("BTC all 5h", (False, "BTC", None, None)), ("WIF 4h", (False, "WIF", "4h", None)),
        # review 1 R4: several coins, each removed
        ("BTC ETH 4h", (True, "BTC ETH", "4h", None)), ("BTC, ETH 4h", (True, "BTC ETH", "4h", None)),
    ],
    "unscanwatch": [
        ("", (20, "15m", BINANCE, "oi", False)),             # bare: the picker, unchanged
        ("top 20 4h kc", (20, "4h", "KUCOIN", "oi", True)),
        ("nfr 4h", (20, "4h", BINANCE, "nfr", True)), ("top 20 on BINGX", (20, "15m", "BINGX", "oi", True)),
        ("banana", (20, "15m", BINANCE, "oi", False)), ("Gate.io", (20, "15m", "GATE", "oi", True)),
        ("Hyperliquid 4h 1h", (20, "4h", "HL", "oi", True)),
        ("top10 4 hours", (10, "4h", BINANCE, "oi", True)), ("NFR", (20, "15m", BINANCE, "nfr", True)),
        ("top 150 daily", (100, "1d", BINANCE, "oi", True)),
        ("4h every 4h", (20, "4h", BINANCE, "oi", True)),
        ("20 4h kraken", (20, "4h", BINANCE, "oi", False)),  # review 1 R2: lists, removes nothing
    ],
    "notifications": [
        ("", None),                                           # bare: the usage card, unchanged
        ("off", True), ("stop", True), ("mute", True), ("on", False), ("start", False),
        ("resume", False), ("OFF", True), ("turn them off please", True), ("please mute", True),
        ("banana", None),
    ],
}


def replay(table: dict[str, list[tuple[str, Any]]] = PARSER_TABLE) -> dict[str, list[Any]]:
    """Every row, per command: the rows whose reading differs from the table."""
    failures: dict[str, list[Any]] = {}
    with coin_list():
        for command, rows in table.items():
            failures[command] = [
                (line, want, got) for line, want in rows if (got := reading(command, line)) != want
            ]
    return failures


def test_parser_table_covers_every_command_that_takes_words() -> None:
    assert set(PARSER_TABLE) == set(grammar.COMMANDS) == set(READERS)
    assert all(len(rows) >= 8 for rows in PARSER_TABLE.values())


def test_parser_table() -> None:
    failures = replay()
    assert {c: f for c, f in failures.items() if f} == {}


def test_mutation_proof_a_strict_exchange_reader_fails_the_table(
    monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(grammar, "exchange_of",
                        lambda t: t.upper() if t.upper() in grammar.EXCHANGES else None)
    failed = {c for c, f in replay().items() if f}
    assert failed >= {"watch", "regime", "call", "scan", "scanwatch", "unwatch", "unscanwatch"}


def test_mutation_proof_a_count_without_its_limit_fails_the_table(
    monkeypatch: pytest.MonkeyPatch
) -> None:
    unlimited = Command("funding", (Spec("count", default=5),))
    monkeypatch.setattr(grammar, "FUNDING", unlimited)
    assert [line for line, _, _ in replay()["funding"]] == ["25"]


def test_mutation_proof_a_watch_that_defaults_a_missing_timeframe_fails_the_table(
    monkeypatch: pytest.MonkeyPatch
) -> None:
    real = handlers.read_watch

    def defaults(args: Any, known: Any = ()) -> Any:
        spec = real(args, known)
        return replace(spec, tfs=spec.tfs or ["1h"])

    monkeypatch.setattr(handlers, "read_watch", defaults)
    failed = {line for line, _, _ in replay()["watch"]}
    assert {"btc", "BTC 1m", "BTC 5h", "kc"} <= failed


# ── the three properties, per command ───────────────────────────────────────────────────────────

#: A full line per command, as groups that must stay together under a shuffle.
GROUPS: Final[dict[str, tuple[str, ...]]] = {
    "watch": ("BTC", "4h", "kc", "regime"),
    "regime": ("ETH", "4h", "bybit"),
    "call": ("SOL", "4 hours", "Hyperliquid"),
    "scan": ("top 30", "4h", "kc", "nfr"),
    "scanwatch": ("top 30", "4h", "kc", "nfr", "every 1d"),
    "funding": ("top 10", "spreads"),
    "unwatch": ("BTC", "4h", "kc"),
    "unscanwatch": ("top 30", "4h", "kc", "nfr"),
    "notifications": ("turn", "off"),
}
UNKNOWN: Final = ("banana", "please", "🙂", "maybe?", "the", "XYZQ")
#: Review 1 R2: on a removal an unknown word withholds the delete (the line lists instead), so the
#: unknown-word property compares what the line names; where each reading keeps `removes`.
REMOVALS: Final[dict[str, int]] = {"unwatch": 0, "unscanwatch": -1}


def _named(command: str, got: Any) -> Any:
    """A reading without its `removes` part (removal commands only)."""
    if command not in REMOVALS:
        return got
    parts = list(got)
    del parts[REMOVALS[command]]
    return tuple(parts)


def _order_failures() -> list[tuple[str, str]]:
    out = []
    with coin_list():
        for command, groups in GROUPS.items():
            want = reading(command, " ".join(groups))
            out += [(command, " ".join(p)) for p in itertools.permutations(groups)
                    if reading(command, " ".join(p)) != want]
    return out


def _case_failures() -> list[tuple[str, str]]:
    rng = random.Random(2026_12_20)
    cases = (str.upper, str.lower, str.title, str.swapcase)
    out = []
    with coin_list():
        for command, groups in GROUPS.items():
            want = reading(command, " ".join(groups))
            for _ in range(60):
                line = " ".join(rng.choice(cases)(g) for g in groups)
                if reading(command, line) != want:
                    out.append((command, line))
    return out


def _unknown_failures() -> list[tuple[str, str]]:
    out = []
    with coin_list():
        for command, groups in GROUPS.items():
            want = _named(command, reading(command, " ".join(groups)))
            for word in UNKNOWN:
                for at in range(len(groups) + 1):
                    line = " ".join((*groups[:at], word, *groups[at:]))
                    if _named(command, reading(command, line)) != want:
                        out.append((command, line))
    return out


def test_property_any_order_reads_the_same_for_every_command() -> None:
    assert _order_failures() == []


def test_property_any_case_reads_the_same_for_every_command() -> None:
    assert _case_failures() == []


def test_property_an_unknown_word_changes_nothing_for_every_command() -> None:
    assert _unknown_failures() == []


def test_property_on_a_removal_an_unknown_word_withholds_the_delete() -> None:
    with coin_list():
        for command, at in REMOVALS.items():
            groups = GROUPS[command]
            assert reading(command, " ".join(groups))[at] is True, command
            for word in ("banana", "maybe?", "XYZQ"):
                for pos in range(len(groups) + 1):
                    line = " ".join((*groups[:pos], word, *groups[pos:]))
                    assert reading(command, line)[at] is False, (command, line)


def test_mutation_proof_an_order_dependent_tokenizer_fails_the_order_property(
    monkeypatch: pytest.MonkeyPatch
) -> None:
    real = grammar.tokens
    monkeypatch.setattr(grammar, "tokens", lambda words: real(words)[1:])
    assert {c for c, _ in _order_failures()} >= {"watch", "regime", "scan", "unwatch"}


def test_mutation_proof_a_case_sensitive_reader_fails_the_case_property(
    monkeypatch: pytest.MonkeyPatch
) -> None:
    real = grammar.exchange_of
    monkeypatch.setattr(grammar, "exchange_of", lambda t: real(t) if t.islower() else None)
    assert {c for c, _ in _case_failures()} >= {"watch", "scan", "unwatch", "unscanwatch"}


def test_mutation_proof_a_reader_claiming_unknown_words_fails_the_unknown_property(
    monkeypatch: pytest.MonkeyPatch
) -> None:
    real = grammar.exchange_of
    monkeypatch.setattr(grammar, "exchange_of", lambda t: real(t) or (
        "BINANCE" if t.isalpha() and t.upper() not in COINS else None))
    monkeypatch.setattr(grammar, "lens_of", lambda t: t)
    assert {c for c, _ in _unknown_failures()} >= {
        "watch", "regime", "call", "scan", "scanwatch", "unwatch", "unscanwatch"}


# ── the copy's before/after rows, with the reply each one gets ──────────────────────────────────
# The copy's after column names each reply's existing title (`📊 Regime — ETH 1h on Binance`); the
# titles are unchanged by this wave, so each row asserts the real one (evidence: CORRECTIONS).
# `watch eth 4h` and `hello` are free text: tests/test_free_text.py.

COPY_ROWS: Final[list[tuple[str, list[str], str]]] = [
    ("handle_watch", ["4h", "BTC"], "BTC · 4h · BINANCE · Trade calls"),
    ("handle_watch", ["BTC", "4h", "long"], "BTC · 4h · BINANCE · Trade calls"),
    ("handle_watch", ["btc"], "📈 BTC — pick a timeframe:"),
    ("handle_regime", ["Eth"], "📊 Regime — ETH 1h on BINANCE"),
    ("handle_call", ["SOL", "short"], "🔴 SELL: SOL 1h on BINANCE"),
    ("handle_scan", ["top", "20"], "🔍 Scan — top 20 perps by OI on BINANCE @ 15m"),
    ("handle_scan", ["20", "kc"], "🔍 Scan — top 20 perps by OI on KUCOIN @ 15m"),
    ("handle_funding", ["top", "10"], "💰 Funding arb — top 10 cross-venue spreads"),
]


def test_every_copy_row_gets_its_reply(tmp_db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(handlers, "_coin_list", lambda: COINS)
    monkeypatch.setattr(handlers, "_regime_via_mcp", lambda c, tf, ex: {"regime": "RANGING"})
    monkeypatch.setattr(handlers, "_call_via_mcp", lambda c, tf, ex: {"call": "SELL"})
    monkeypatch.setattr(handlers, "_scan_via_mcp", lambda *a: {"calls": []})
    monkeypatch.setattr(handlers, "_funding_via_mcp", lambda n, bps: {"opportunities": []})
    for chat_id, (handler, args, want) in enumerate(COPY_ROWS, start=1):
        reply = getattr(handlers, handler)(tmp_db, chat_id, "u", "en", args)
        text = str(getattr(reply, "text", reply))
        assert want in text.split("\n")[0] or want in text, (args, text[:120])


def test_the_copy_unwatch_row_lists_each_btc_watch_with_its_remove_button(tmp_db: Database) -> None:
    _watch_rows(tmp_db)
    p = handlers.handle_unwatch(tmp_db, 42, "u", "en", ["BTC"])
    assert isinstance(p, remove_picker.Picker)
    assert [(b.text, b.callback_data[:4]) for row in p.markup.inline_keyboard for b in row] == [
        ("🗑 BTC · 4h · BINANCE", "rmw:"), ("🗑 BTC · 1h · BYBIT", "rmw:")]


# ── rule 2 on every command: the exchange spellings ─────────────────────────────────────────────

def test_every_exchange_spelling_reads_on_every_command_that_takes_one() -> None:
    lines = {"watch": "BTC 4h {}", "regime": "BTC {}", "call": "BTC {}", "scan": "{}",
             "scanwatch": "{}", "unwatch": "BTC 4h {}", "unscanwatch": "{}"}
    position = {"watch": 2, "regime": 2, "call": 2, "scan": 2, "scanwatch": 2, "unwatch": 3,
                "unscanwatch": 2}
    with coin_list():
        for command, line in lines.items():
            for spelling, want in (("Hyperliquid", "HL"), ("KC", "KUCOIN"), ("Gate.io", "GATE")):
                got = reading(command, line.format(spelling))
                value = got[position[command]]
                assert (value[0] if isinstance(value, tuple) else value) == want, (command, spelling)


# ── rule 5: a partial /watch asks through the wizard, and the tap completes it ──────────────────

def _offline_app() -> Any:
    from telegram import User
    from telegram.ext import ApplicationBuilder

    app = ApplicationBuilder().token("123456:TESTTOKEN").build()
    app._initialized = True
    app.bot._bot_user = User(id=7, first_name="bot", is_bot=True, username="algovaultofficialbot")
    return app


class _Chat:
    """A private chat driven through REAL PTB dispatch and the REAL registration."""

    def __init__(self, db: Database, chat_id: int = 42) -> None:
        from telegram import CallbackQuery, Message

        self.db, self.chat_id, self.app = db, chat_id, _offline_app()
        handlers.register_handlers(self.app, db)
        self.sent: list[tuple[str, Any]] = []
        self.edits: list[tuple[str, Any]] = []
        self._n = 0

        async def reply_text(msg: Message, text: str, *a: Any, **k: Any) -> Message:
            self.sent.append((text, k.get("reply_markup")))
            return self._bot_message(text)

        async def edit(q: CallbackQuery, text: str, *a: Any, **k: Any) -> bool:
            self.edits.append((text, k.get("reply_markup")))
            return True

        async def answer(q: CallbackQuery, *a: Any, **k: Any) -> bool:
            return True

        self._patches = [patch.object(Message, "reply_text", reply_text),
                         patch.object(CallbackQuery, "edit_message_text", edit),
                         patch.object(CallbackQuery, "answer", answer)]

    def _bot_message(self, text: str) -> Any:
        from telegram import Chat, Message, User

        self._n += 1
        msg = Message(message_id=1000 + self._n, date=datetime.now(timezone.utc),
                      chat=Chat(id=self.chat_id, type="private"), text=text,
                      from_user=User(id=7, first_name="bot", is_bot=True))
        msg.set_bot(self.app.bot)
        return msg

    def _run(self, update: Any) -> None:
        for p in self._patches:
            p.start()
        try:
            asyncio.run(self.app.process_update(update))
        finally:
            for p in self._patches:
                p.stop()

    def say(self, text: str) -> None:
        from telegram import Chat, Message, MessageEntity, Update, User

        self._n += 1
        head = text.split(" ", 1)[0]
        entities = (
            (MessageEntity(type=MessageEntity.BOT_COMMAND, offset=0, length=len(head)),)
            if text.startswith("/") else ()
        )
        msg = Message(message_id=self._n, date=datetime.now(timezone.utc),
                      chat=Chat(id=self.chat_id, type="private"), text=text, entities=entities,
                      from_user=User(id=self.chat_id, first_name="t", is_bot=False))
        msg.set_bot(self.app.bot)
        self._run(Update(update_id=self._n, message=msg))

    def tap(self, data: str) -> None:
        from telegram import CallbackQuery, Update, User

        self._n += 1
        q = CallbackQuery(id=str(self._n), chat_instance="c", data=data,
                          from_user=User(id=self.chat_id, first_name="t", is_bot=False),
                          message=self._bot_message("prompt"))
        q.set_bot(self.app.bot)
        self._run(Update(update_id=self._n, callback_query=q))


def _labels(markup: Any) -> list[str]:
    return [b.text for row in markup.inline_keyboard for b in row] if markup else []


def _callbacks(markup: Any) -> list[str]:
    return [b.callback_data for row in markup.inline_keyboard for b in row] if markup else []


def test_watch_coin_alone_asks_for_the_timeframe_and_the_tap_completes_it(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(handlers, "_coin_list", lambda: COINS)
    chat = _Chat(tmp_db)
    chat.say("/watch btc")
    ((text, markup),) = chat.sent
    assert text == "📈 BTC — pick a timeframe:"
    assert _callbacks(markup) == _callbacks(keyboards.tf_grid_kb("wz", push_only=True))
    assert tmp_db.count_watches(42) == 0
    chat.tap("wz:tf:4h")
    ((card, after),) = chat.edits
    assert "BTC · 4h · BINANCE · Trade calls" in card  # the card states what it used
    assert _callbacks(after) == _callbacks(keyboards.confirm_followup_kb())
    (row,) = tmp_db.list_watches(42)
    assert (row["coin"], row["timeframe"], row["exchange"], row["alert_type"]) == (
        "BTC", "4h", "BINANCE", "calls")


def test_watch_timeframe_alone_asks_for_the_coin_and_keeps_the_typed_exchange_and_type(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(handlers, "_coin_list", lambda: COINS)
    chat = _Chat(tmp_db)
    chat.say("/watch 4h kc regime")
    ((text, markup),) = chat.sent
    assert text == messages.WATCH_COIN_PROMPT
    assert _callbacks(markup) == _callbacks(
        keyboards.coin_grid_kb(list(keyboards.WATCH_QUICKPICKS), "wz"))
    chat.tap("wz:coin:ETH")
    ((card, _),) = chat.edits
    assert "ETH · 4h · KUCOIN · Regime" in card
    (row,) = tmp_db.list_watches(42)
    assert (row["coin"], row["timeframe"], row["exchange"], row["alert_type"]) == (
        "ETH", "4h", "KUCOIN", "regime")


def test_watch_with_neither_asks_coin_then_timeframe(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(handlers, "_coin_list", lambda: COINS)
    chat = _Chat(tmp_db)
    chat.say("/watch Hyperliquid")
    assert chat.sent[-1][0] == messages.WATCH_COIN_PROMPT
    chat.tap("wz:coin:SOL")
    assert chat.edits[-1][0] == "📈 SOL — pick a timeframe:"
    chat.tap("wz:tf:1h")
    assert "SOL · 1h · HL · Trade calls" in chat.edits[-1][0]
    assert tmp_db.count_watches(42) == 1


def test_watch_a_typed_ticker_completes_a_missing_coin(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    from algovault_bot import asset_universe

    monkeypatch.setattr(handlers, "_coin_list", lambda: COINS)
    monkeypatch.setattr(asset_universe, "get_asset_universe", lambda: sorted(COINS))
    chat = _Chat(tmp_db)
    chat.say("/watch 4h")
    chat.tap("wz:type")
    chat.say("arb")
    assert "ARB · 4h · BINANCE · Trade calls" in chat.sent[-1][0]
    assert tmp_db.count_watches(42) == 1


def test_a_full_watch_typed_while_the_wizard_waits_is_not_swallowed(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(handlers, "_coin_list", lambda: COINS)
    chat = _Chat(tmp_db)
    chat.say("/watch btc")  # the wizard now waits for a timeframe
    chat.say("/watch ETH 1h")
    assert "ETH · 1h · BINANCE · Trade calls" in chat.sent[-1][0]
    chat.tap("wz:tf:4h")  # the old prompt no longer completes anything
    assert chat.edits == [] and [r["coin"] for r in tmp_db.list_watches(42)] == ["ETH"]


def test_mutation_proof_a_wizard_without_finish_never_completes_the_typed_line(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = wizard.build_watch_conversation
    monkeypatch.setattr(handlers, "_coin_list", lambda: COINS)
    monkeypatch.setattr(wizard, "build_watch_conversation",
                        lambda db, **k: real(db, **{**k, "finish_watch": None}))
    chat = _Chat(tmp_db)
    chat.say("/watch btc")
    assert chat.sent == []  # nothing asks: the line is dropped
    assert tmp_db.count_watches(42) == 0


# ── rule 7: a partial /unwatch, and a missed /unscanwatch, open the picker filtered ─────────────

def _watch_rows(db: Database) -> None:
    db.upsert_subscriber(42, "u", "en")
    for coin, tf, exch in (("BTC", "4h", "BINANCE"), ("BTC", "1h", "BYBIT"), ("ETH", "4h", "BINANCE"),
                           ("SOL", "1d", "HL")):
        db.add_watch(42, coin, tf, exch, "calls")


def test_unwatch_a_coin_alone_lists_only_its_watches_and_counts_what_it_lists(
    tmp_db: Database
) -> None:
    _watch_rows(tmp_db)
    p = handlers.handle_unwatch(tmp_db, 42, "u", "en", ["btc"])
    assert isinstance(p, remove_picker.Picker)
    assert p.text == messages.unwatch_picker_message(2, 0, 1)
    assert _labels(p.markup) == ["🗑 BTC · 4h · BINANCE", "🗑 BTC · 1h · BYBIT"]
    assert tmp_db.count_watches(42) == 4  # nothing removed


def test_unwatch_a_filter_rides_the_tap_so_the_list_stays_filtered(tmp_db: Database) -> None:
    _watch_rows(tmp_db)
    p = handlers.handle_unwatch(tmp_db, 42, "u", "en", ["BTC"])
    assert isinstance(p, remove_picker.Picker)
    first = _callbacks(p.markup)[0]
    after = remove_picker.tap_remove_watch(tmp_db, 42, first)
    assert _labels(after.markup) == ["🗑 BTC · 1h · BYBIT"]
    assert after.text.endswith(messages.unwatch_picker_message(1, 0, 1))
    last = remove_picker.tap_remove_watch(tmp_db, 42, _callbacks(after.markup)[0])
    assert _labels(last.markup) == ["🗑 ETH · 4h · BINANCE", "🗑 SOL · 1d · HL"]  # none left: all


def test_unwatch_a_filter_matching_nothing_shows_the_whole_list_under_nothing_matched(
    tmp_db: Database
) -> None:
    _watch_rows(tmp_db)
    p = handlers.handle_unwatch(tmp_db, 42, "u", "en", ["DOGE"])
    assert isinstance(p, remove_picker.Picker)
    assert p.text.startswith(messages.batch_unwatch_message(0) + "\n\n")
    assert len(_labels(p.markup)) == 4


def test_unwatch_a_coin_and_timeframe_still_remove_as_typed(tmp_db: Database) -> None:
    _watch_rows(tmp_db)
    reply = handlers.handle_unwatch(tmp_db, 42, "u", "en", ["4h", "btc"])
    assert reply == messages.batch_unwatch_message(1) and tmp_db.count_watches(42) == 3


def test_a_filtered_page_button_keeps_its_filter(tmp_db: Database) -> None:
    tmp_db.upsert_subscriber(42, "u", "en")
    for i in range(10):
        tmp_db.add_watch(42, "BTC", "4h", f"X{i}", "calls")
    tmp_db.add_watch(42, "ETH", "4h", "BINANCE", "calls")
    p = handlers.handle_unwatch(tmp_db, 42, "u", "en", ["BTC"])
    assert isinstance(p, remove_picker.Picker)
    nxt = [d for d in _callbacks(p.markup) if d.startswith("rmwp:")]
    assert nxt == ["rmwp:1|BTC,,"]
    page2 = remove_picker.tap_page_watch(tmp_db, 42, nxt[0])
    assert all(label.startswith("🗑 BTC") for label in _labels(page2.markup) if "🗑" in label)


def test_unscanwatch_a_miss_lists_what_matches_what_was_typed(tmp_db: Database) -> None:
    tmp_db.upsert_subscriber(42, "u", "en")
    tmp_db.add_scan_watch(42, 10, "4h", "BINANCE", "4h", "oi")
    tmp_db.add_scan_watch(42, 20, "1h", "BYBIT", "1h", "oi")
    p = handlers.handle_unscanwatch(tmp_db, 42, "u", "en", ["4h"])
    assert isinstance(p, remove_picker.Picker)
    assert p.text == messages.unscanwatch_picker_message(1, 0, 1)
    assert _labels(p.markup) == ["🗑 top 10 · BINANCE · 4h · OI"]
    assert tmp_db.count_scan_watches(42) == 2


def test_unscanwatch_a_miss_matching_nothing_shows_all_under_the_miss(tmp_db: Database) -> None:
    tmp_db.upsert_subscriber(42, "u", "en")
    tmp_db.add_scan_watch(42, 10, "4h", "BINANCE", "4h", "oi")
    p = handlers.handle_unscanwatch(tmp_db, 42, "u", "en", ["kc"])
    assert isinstance(p, remove_picker.Picker)
    assert p.text.startswith("No scan digest found for top 20 on KUCOIN @ 15m.\n\n")
    assert len(_labels(p.markup)) == 1


def test_unscanwatch_a_typed_hit_still_removes(tmp_db: Database) -> None:
    tmp_db.upsert_subscriber(42, "u", "en")
    tmp_db.add_scan_watch(42, 10, "4h", "BINANCE", "4h", "oi")
    reply = handlers.handle_unscanwatch(tmp_db, 42, "u", "en", ["top", "10", "4H"])
    assert reply == "Removed scan digest — top 10 on BINANCE @ 4h."
    assert tmp_db.count_scan_watches(42) == 0


def test_unscanwatch_nothing_readable_opens_the_bare_picker(tmp_db: Database) -> None:
    tmp_db.upsert_subscriber(42, "u", "en")
    tmp_db.add_scan_watch(42, 20, "15m", "BINANCE", "1h", "oi")
    p = handlers.handle_unscanwatch(tmp_db, 42, "u", "en", ["banana"])
    assert p == remove_picker.scan_picker(tmp_db, 42)
    assert tmp_db.count_scan_watches(42) == 1  # never the all-defaults key


# ── review 1 R2: rule 3 never widens a removal; R4: /unwatch removes each named coin ──────────

_BTC_ROWS: Final = ["🗑 BTC · 4h · BINANCE", "🗑 BTC · 1h · BYBIT"]
#: The review's lines (and an unserved timeframe): each deletes nothing and lists what it read.
UNREAD_REMOVALS: Final = [
    ("BTC all kraken", _BTC_ROWS),
    ("all all binance.us", [*_BTC_ROWS, "🗑 ETH · 4h · BINANCE", "🗑 SOL · 1d · HL"]),
    ("BTC all 5h", _BTC_ROWS),
]


def test_an_unwatch_line_with_a_word_it_cannot_read_deletes_nothing_and_lists_what_it_read(
    tmp_db: Database
) -> None:
    _watch_rows(tmp_db)
    for line, listed in UNREAD_REMOVALS:
        p = handlers.handle_unwatch(tmp_db, 42, "u", "en", line.split())
        assert isinstance(p, remove_picker.Picker), line
        assert tmp_db.count_watches(42) == 4, line
        assert _labels(p.markup) == listed, line


def test_an_unwatch_line_with_an_untracked_coin_deletes_nothing(tmp_db: Database) -> None:
    _watch_rows(tmp_db)
    p = handlers.handle_unwatch(tmp_db, 42, "u", "en", ["DOGE", "all"])
    assert isinstance(p, remove_picker.Picker)
    assert p.text.startswith(messages.batch_unwatch_message(0) + "\n\n")
    assert tmp_db.count_watches(42) == 4


def test_an_unscanwatch_line_with_a_word_it_cannot_read_deletes_nothing_and_lists_what_it_read(
    tmp_db: Database
) -> None:
    tmp_db.upsert_subscriber(42, "u", "en")
    tmp_db.add_scan_watch(42, 20, "4h", "BINANCE", "4h", "oi")
    tmp_db.add_scan_watch(42, 10, "1h", "BYBIT", "1h", "oi")
    p = handlers.handle_unscanwatch(tmp_db, 42, "u", "en", ["20", "4h", "kraken"])
    assert isinstance(p, remove_picker.Picker)
    assert _labels(p.markup) == ["🗑 top 20 · BINANCE · 4h · OI"]
    assert tmp_db.count_scan_watches(42) == 2


def test_unwatch_a_line_read_whole_still_removes_as_typed(tmp_db: Database) -> None:
    _watch_rows(tmp_db)
    reply = handlers.handle_unwatch(tmp_db, 42, "u", "en", ["BTC", "all"])
    assert reply == messages.batch_unwatch_message(2) and tmp_db.count_watches(42) == 2


def test_mutation_proof_a_removal_that_skips_unknown_words_deletes_wider(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = grammar.read
    monkeypatch.setattr(grammar, "read", lambda *a, **k: replace(real(*a, **k), unknown=()))
    _watch_rows(tmp_db)
    handlers.handle_unwatch(tmp_db, 42, "u", "en", ["BTC", "all", "kraken"])
    assert tmp_db.count_watches(42) == 2  # both BTC rows gone: the widening R2 forbids


def test_unwatch_removes_each_named_coin(tmp_db: Database) -> None:
    for chat_id, line in ((42, "BTC ETH 4h"), (43, "BTC, ETH 4h")):
        tmp_db.upsert_subscriber(chat_id, "u", "en")
        for coin, tf, exch in (("BTC", "4h", "BINANCE"), ("BTC", "1h", "BYBIT"),
                               ("ETH", "4h", "BINANCE"), ("SOL", "1d", "HL")):
            tmp_db.add_watch(chat_id, coin, tf, exch, "calls")
        reply = handlers.handle_unwatch(tmp_db, chat_id, "u", "en", line.split())
        assert reply == messages.batch_unwatch_message(2), line
        assert sorted((r["coin"], r["timeframe"]) for r in tmp_db.list_watches(chat_id)) == [
            ("BTC", "1h"), ("SOL", "1d")], line


# ── the host replay (CH4): no pytest needed ─────────────────────────────────────────────────────

def main() -> int:
    """Print one line per command and the verdict. PASS: every row of every command read as the
    table says; FAIL: any did not; INDETERMINATE: a command had no row, or the replay raised."""
    try:
        failures = replay()
    except Exception as e:  # noqa: BLE001 — a replay that cannot run verified nothing
        print(f"FORGIVING_TABLES_ERROR {type(e).__name__}: {e}")
        print("FORGIVING_TABLES_VERDICT=INDETERMINATE")
        return 3
    for command, rows in PARSER_TABLE.items():
        print(f"FORGIVING_TABLES_ROWS command={command} rows={len(rows)} "
              f"failed={len(failures[command])}")
        for line, want, got in failures[command]:
            print(f"  FAIL {command} {line!r}: want {want!r} got {got!r}")
    if any(not rows for rows in PARSER_TABLE.values()) or set(PARSER_TABLE) != set(grammar.COMMANDS):
        print("FORGIVING_TABLES_VERDICT=INDETERMINATE")
        return 3
    ok = not any(failures.values())
    print(f"FORGIVING_TABLES_VERDICT={'PASS' if ok else 'FAIL'}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())


def test_the_host_replay_token_is_two_way(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main() == 0 and "FORGIVING_TABLES_VERDICT=PASS" in capsys.readouterr().out
    with monkeypatch.context() as m:
        m.setattr(grammar, "exchange_of", lambda t: None)
        assert main() == 1
        out = capsys.readouterr().out
        assert "FORGIVING_TABLES_VERDICT=FAIL" in out and "FAIL watch 'BTC 4h KC'" in out
    with monkeypatch.context() as m:
        m.setitem(PARSER_TABLE, "funding", [])
        assert main() == 3 and "FORGIVING_TABLES_VERDICT=INDETERMINATE" in capsys.readouterr().out
    with monkeypatch.context() as m:
        m.setitem(READERS, "scan", lambda w: 1 / 0)
        assert main() == 3 and "FORGIVING_TABLES_VERDICT=INDETERMINATE" in capsys.readouterr().out
