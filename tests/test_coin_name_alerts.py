"""TG-COIN-NAMES-W1 CH4: alerts and digests. A due row asks and speaks by its name and is kept by its
text, the first digest after the switch repeats nothing, and each run writes down what it showed.

The recorded day's contracts are the watches of one dispatcher run, done twice: table off, table on.
"""
from __future__ import annotations

import json
import logging
import re
import sqlite3
import threading
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Final

import httpx
import pytest
from telegram import Update

from algovault_bot import (
    adoption, alert_engine, check, coin_names, dispatch_audit, dispatch_schedule, handlers, mcp_client,
)
from algovault_bot import db as db_module
from algovault_bot.caption import format_verdict_caption_line
from algovault_bot.db import Database
from algovault_bot.mcp_client import McpError
from algovault_bot.quota import get_quota_state
from tests.test_coin_name_words import public_list, turn_on
from tests.test_coin_names import FIXTURE, ROUTE
from tests.test_coin_name_watches import Row, recorded_contracts
from tests.test_free_text import _Chat

#: a 4h bar and the dispatcher's tick in it (computed: this file is public, no long digit literal)
BAR: Final = int(datetime(2026, 10, 7, 4, 0, tzinfo=timezone.utc).timestamp())
TICK: Final = BAR + 10
HOUR: Final = 3600
#: what the server's daily check calls an exchange's own code (OPS-COIN-NAMES-W6)
CODE: Final = re.compile(r"^.{21,}$|^NC[A-Z0-9]{7,}|2(USD[TC]?|EUR|GBP|JPY)$|[_:/ a-z]")
LISTED: Final = frozenset(ROUTE["list"])
KINDS: Final = ("calls", "regime", "both")
PER_CHAT: Final = 30


@pytest.fixture(autouse=True)
def _fresh(monkeypatch: pytest.MonkeyPatch) -> Any:
    coin_names._reset_for_test()
    check.reset_state()
    public_list(monkeypatch, "by_asset")
    yield
    coin_names._reset_for_test()
    check.reset_state()


@pytest.fixture()
def db(tmp_path: Path) -> Database:
    made = Database(str(tmp_path / "state.db"))
    made.upsert_subscriber(42, "u", "en")
    return made


@pytest.fixture()
def table_on(tmp_path: Path) -> None:
    turn_on(tmp_path / "state.db")


def _iso(epoch: int) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _records(messages: list[str]) -> list[dict[str, Any]]:
    return [json.loads(m) for m in messages if '"coin_names_shown"' in m]


def _printed(coins: list[str]) -> dict[str, Any]:
    """The line a run must end with, from the coins its messages show."""
    unnamed = sorted({c for c in coins if c not in LISTED})
    return {"event": "coin_names_shown", "shown": sum(c in LISTED for c in coins),
            "unnamed": unnamed[:50], "unnamed_more": len(unnamed[50:])}


# ── one dispatcher run over the recorded watches, table off and on ──────────────────────────────

@dataclass
class Run:
    due: list[tuple[Any, ...]] = field(default_factory=list)
    asked: list[tuple[str, str, str]] = field(default_factory=list)  # tool, coin, exchange
    regimes: list[tuple[int, str]] = field(default_factory=list)
    cards: list[Any] = field(default_factory=list)
    captions: list[str] = field(default_factory=list)
    logged: list[str] = field(default_factory=list)
    read: list[str] = field(default_factory=list)  # what it asked the route: nothing
    events: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    ledger: list[tuple[Any, ...]] = field(default_factory=list)
    kept: list[tuple[Any, ...]] = field(default_factory=list)
    audit: Any = None

    def coins(self) -> list[str]:
        """Every coin its messages show."""
        shown = [t.splitlines()[0].removeprefix("📊 Regime shift: ").split(" ")[0] for _, t in self.regimes]
        for card in self.cards:
            shown += [card.coin] + ([card.see_also.coin] if card.see_also else [])
        return shown


class _Server:
    """Answers each contract the same whether it is asked by its text or by its name, and names the
    others in its answers as it does before (`text`) or after (`name`) the switch."""

    def __init__(self, rows: list[Row], run: Run, *, on: bool) -> None:
        self.run, self.on = run, on
        self.turn = {(ex, coin_names.name(text, ex)): (n, text) for n, (ex, text) in enumerate(rows)}

    def __enter__(self) -> _Server:
        return self

    def __exit__(self, *_a: Any) -> None:
        return None

    def call_tool(self, tool: str, args: dict[str, Any]) -> dict[str, Any]:
        coin, ex = args["coin"], args["exchange"]
        self.run.asked.append((tool, coin, ex))
        n, text = self.turn[ex, coin]
        if n % 11 == 5:
            raise McpError("upstream 502")
        if tool == "get_market_regime":
            return {"regime": "TRENDING_UP", "confidence": 70}
        if n % 11 == 6:
            return {"call": "HOLD", "confidence": 20, "price": 1.0}
        other = {"timeframe": "4h", "exchange": ex, "confidence": 85,
                 "coin": "1000PEPE" if self.on else "KPEPE"}
        return {"call": "BUY", "confidence": 40, "price": 1.0, "also_see": [
            {**other, "coin": coin, "confidence": 95}, other]}


def _seed(path: Path, rows: list[Row]) -> None:
    """The rows, each last served one bar earlier and one look away from a regime alert."""
    Database(str(path))
    stamp, added = _iso(BAR - 4 * HOUR + 12), _iso(BAR - 720 * HOUR)
    with sqlite3.connect(path) as con:
        con.executemany(
            "INSERT INTO subscribers (chat_id) VALUES (?)",
            [(1000 + n,) for n in range(len(rows) // PER_CHAT + 1)],
        )
        con.executemany(
            "INSERT INTO watchlists (chat_id, coin, timeframe, exchange, alert_type, added_at,"
            " last_fetched_at, last_verdict, last_verdict_streak, regime_last_seen, last_sent_call,"
            " last_sent_confidence) VALUES (?, ?, '4h', ?, ?, ?, ?, 'TRENDING_UP', 1, 'RANGING', 'SELL', 60)",
            [(1000 + n // PER_CHAT, text, ex, KINDS[n % 3], added, stamp) for n, (ex, text) in enumerate(rows)],
        )
        # that service on record, and a ledger old enough that the audit judges this bar
        last, old = BAR - 4 * HOUR, BAR - 24 * HOUR
        con.executemany(
            "INSERT INTO dispatch_ledger (chat_id, coin, timeframe, exchange, bucket_epoch, disposition,"
            " due_epoch, first_tick, last_tick, n, fired_epoch)"
            " VALUES (?, ?, '4h', ?, ?, 'serviced', ?, ?, ?, 1, ?)",
            [(1000 + n // PER_CHAT, text, ex, last, last, last + 10, last + 10, last + 12)
             for n, (ex, text) in enumerate(rows)]
            + [(1, "OLD", "BINANCE", old, old, old + 10, old + 10, old + 12)],
        )


def _connect_at(epoch: int, connect: Callable[[str], sqlite3.Connection]) -> Any:
    """Connections whose `datetime('now')` is this instant: the stamps are SQLite's own."""
    real = sqlite3.connect(":memory:", check_same_thread=False)

    def at(*args: Any) -> Any:
        args = (_iso(epoch), *args[1:]) if args[:1] == ("now",) else args
        return real.execute(f"SELECT datetime({','.join('?' * len(args))})", args).fetchone()[0]

    def made(path: str) -> sqlite3.Connection:
        con = connect(path)
        con.create_function("datetime", -1, at)
        return con

    return made


def _no_route(asked: list[str]) -> Any:
    """A server that is down for every plain request. It notes those for the names."""
    def get(url: str, **_k: Any) -> Any:
        if url.endswith(coin_names.ROUTE):
            asked.append(url)
        raise httpx.ConnectError("the server is down")

    return get


def _dispatch(path: Path, rows: list[Row], *, on: bool) -> Run:
    """`main()`, as the timer starts it, with Telegram, the server and the clock stood in for."""
    run = Run()
    with pytest.MonkeyPatch.context() as mp:
        coin_names._reset_for_test()
        if on:
            turn_on(path)
        server = _Server(rows, run, on=on)
        coin_names._reset_for_test()  # main() finds the table by itself
        for key, value in {
            "PUBLIC_BOT_TOKEN": "tok", "ALGOVAULT_INTERNAL_BYPASS_KEY": "key",
            "ALGOVAULT_BOT_DB_PATH": str(path), "FETCH_BUDGET_PER_MIN": "100000",
            "FETCH_TICK_DEADLINE_SEC": "100000",
            dispatch_schedule.ENV_OFFSET_PCT: "0", dispatch_schedule.ENV_CLOSE_GRACE_MIN: "0",
            dispatch_schedule.ENV_JITTER_WINDOW_MIN: "1",
        }.items():
            mp.setenv(key, value)

        async def push(_bot: Any, chat_id: int, text: str, *_a: Any, **_k: Any) -> bool:
            run.regimes.append((chat_id, text))
            return True

        async def push_photo(_bot: Any, _chat: int, _png: bytes, caption: str, **_k: Any) -> bool:
            run.captions.append(caption)
            return True

        real_due = Database.list_due_watches

        def due(self: Database, *a: Any) -> list[Any]:
            found = real_due(self, *a)
            run.due = sorted((r["chat_id"], r["coin"], r["exchange"]) for r in found)
            return found

        mp.setattr(Database, "list_due_watches", due)
        mp.setattr(coin_names.httpx, "get", _no_route(run.read))
        mp.setattr(mcp_client, "McpClient", lambda _cfg: server)
        mp.setattr(alert_engine, "_push", push)
        mp.setattr(alert_engine, "_push_photo", push_photo)
        mp.setattr(alert_engine, "render_trade_call_card", lambda view: run.cards.append(view) or b"")
        mp.setattr(alert_engine, "_SATURATION_STATE_PATH", str(path.with_suffix(".saturation")))
        mp.setattr(alert_engine, "log_alert_event", lambda event, **f: run.events.append((event, f)))
        mp.setattr(alert_engine.time, "time", lambda: float(TICK))
        mp.setattr(db_module, "_connect", _connect_at(TICK + 2, db_module._connect))
        heard = logging.Handler()
        heard.emit = lambda r: run.logged.append(r.getMessage())  # type: ignore[method-assign]
        root, level = logging.getLogger(), logging.getLogger().level
        root.addHandler(heard)
        root.setLevel(logging.INFO)
        try:
            alert_engine.main()
        finally:
            root.removeHandler(heard)
            root.setLevel(level)
    with sqlite3.connect(path) as con:
        run.ledger = sorted(con.execute(
            "SELECT chat_id, coin, timeframe, exchange, bucket_epoch, disposition, due_epoch, n"
            " FROM dispatch_ledger WHERE bucket_epoch = ?", (BAR,)))
        run.kept = sorted(con.execute(
            "SELECT chat_id, coin, timeframe, exchange, alert_type, last_fetched_at, last_verdict,"
            " last_verdict_streak, regime_last_seen, fetch_fail_streak, last_sent_call,"
            " last_sent_confidence FROM watchlists"), key=str)
    conn = dispatch_audit.open_read_only(str(path))
    try:
        run.audit = dispatch_audit.audit(conn, now=BAR + 150, tf_scope="4h", env_literals={
            dispatch_schedule.ENV_OFFSET_PCT: "0", dispatch_schedule.ENV_CLOSE_GRACE_MIN: "0",
            dispatch_schedule.ENV_JITTER_WINDOW_MIN: "1"})
    finally:
        conn.close()
    return run


@pytest.fixture(scope="module")
def rows(tmp_path_factory: pytest.TempPathFactory) -> Iterator[list[Row]]:
    """The recorded watches, one per contract."""
    turn_on(tmp_path_factory.mktemp("rows") / "state.db")
    yield recorded_contracts()


@pytest.fixture(scope="module")
def runs(rows: list[Row], tmp_path_factory: pytest.TempPathFactory) -> dict[bool, Run]:
    folder = tmp_path_factory.mktemp("runs")
    done = {}
    for on in (False, True):
        path = folder / f"{on}.db"
        _seed(path, rows)
        held = sqlite3.connect(path)  # the bot's own process holds it open too: no file per write
        held.execute("SELECT 1 FROM watchlists").fetchone()
        done[on] = _dispatch(path, rows, on=on)
        held.close()
    return done


def test_the_same_rows_are_due_at_the_same_slots_with_one_outcome_each(
    rows: list[Row], runs: dict[bool, Run]
) -> None:
    off, on = runs[False], runs[True]
    assert len(rows) > 9_000 and len(off.due) == len(rows)
    assert on.due == off.due
    assert on.ledger == off.ledger and on.kept == off.kept
    assert Counter((r[0], r[1], r[3]) for r in off.ledger) == Counter(off.due)  # one outcome each
    assert set(Counter(r[5] for r in off.ledger)) == {"serviced", "fetch_failed"}
    # the log keeps the stored text. Rows run side by side, so the order and the running totals are
    # the clock's; the last line holds the run's times; "also see" has a test of its own.
    loose = {"see_also_shown", "quota_used", "total_regime_alerts", "cta_shown"}
    said = [Counter(repr((e, sorted((k, v) for k, v in f.items() if k not in loose)))
                    for e, f in run.events[:-1]) for run in (off, on)]
    assert said[0] == said[1]
    assert {e for e, _ in on.events} == {
        "regime_alert_fired", "trade_call_alert_fired", "watch_fetch_failed", "cycle_complete"}


def test_every_request_and_every_text_carries_the_name(
    rows: list[Row], runs: dict[bool, Run], tmp_path: Path
) -> None:
    off, on = runs[False], runs[True]
    assert {(coin, ex) for _, coin, ex in off.asked} == {(text, ex) for ex, text in rows}
    turn_on(tmp_path / "state.db")
    named = {(ex, text): coin_names.name(text, ex) for ex, text in rows}
    assert sum(name != text for (_, text), name in named.items()) > 700
    assert Counter((t, named[ex, c], ex) for t, c, ex in off.asked) == Counter(on.asked)

    def said(run: Run, coin_of: Any) -> Counter[Any]:
        found: Counter[Any] = Counter()
        for chat, text in run.regimes:
            coin, _, ex = text.splitlines()[0].removeprefix("📊 Regime shift: ").replace(" on ", " ").split(" ")
            found[chat, coin_of(ex, coin), ex, text.split("\n", 1)[1]] += 1
        for card, caption in zip(run.cards, run.captions, strict=True):
            assert caption.splitlines()[0] == format_verdict_caption_line(
                card.coin, "4h", "BUY", 40, card.exchange)
            found[coin_of(card.exchange, card.coin), card.exchange] += 1
        return found

    assert said(off, lambda ex, text: named[ex, text]) == said(on, lambda _ex, name: name)
    # what is still a code has no name in the table; of the contracts trading that day, one
    sent = {coin for _, coin, _ in on.asked} | set(on.coins())
    codes = {c for c in sent if CODE.search(c)}
    assert codes and not codes & LISTED
    trading = {text for ex, text, _name, _raw in FIXTURE["contracts"] if (ex, text) in rows}
    assert codes & trading == {"NCSKSTXX2USD"}
    assert len({coin for _, coin, _ in off.asked if CODE.search(coin)}) > 5 * len(codes)


def test_a_see_also_never_points_at_the_same_coin(runs: dict[bool, Run]) -> None:
    assert {c.see_also.coin for c in runs[False].cards} > {"BTC"}  # as today: the server's best one
    assert {c.see_also.coin for c in runs[True].cards if c.coin != "1000PEPE"} == {"1000PEPE"}
    assert [c.see_also for c in runs[True].cards if c.coin == "1000PEPE"] == [None] * sum(
        c.coin == "1000PEPE" for c in runs[True].cards)


def test_the_audit_gives_both_runs_the_same_verdict_and_no_fault(
    rows: list[Row], runs: dict[bool, Run]
) -> None:
    off, on = runs[False].audit, runs[True].audit
    assert on.lines == off.lines and on.verdict == off.verdict
    assert len(off.findings) == len(rows)
    assert on.verdict == "OK"
    # judged while a failed fetch still has its retries
    assert Counter((f.cls, f.verdict) for f in on.findings) == Counter(
        ("ON_TIME", "OK") if n % 11 != 5 else ("NOT_YET_DUE", None) for n in range(len(rows)))


def test_the_run_ends_with_what_it_showed(runs: dict[bool, Run]) -> None:
    assert _records(runs[False].logged) == [] and runs[False].read == runs[True].read == []
    run = runs[True]
    want = _printed(run.coins())
    assert want["shown"] > 5_000 and len(want["unnamed"]) == 50 and want["unnamed_more"] > 100
    assert _records(run.logged) == [want] and json.loads(run.logged[-1]) == want


@pytest.mark.parametrize("table", ["on", "off", "no file"])
def test_a_run_never_asks_the_route_and_takes_the_file(tmp_path: Path, table: str) -> None:
    """A slow or silent server delays no alert: the bot reads, the run takes the file it keeps."""
    path = tmp_path / "state.db"
    _seed(path, [("BINGX", "GOLD")])
    if table == "off":
        turn_on(path, {"on": False})
    run = _dispatch(path, [("BINGX", "GOLD")], on=table == "on")
    assert run.read == []
    assert run.asked == [("get_trade_call", "XAUT" if table == "on" else "GOLD", "BINGX")]
    assert run.coins()[:1] == ["XAUT" if table == "on" else "GOLD"]
    assert [r[5] for r in run.ledger] == ["serviced"]


def test_mutation_proof_a_run_that_reads_for_itself_is_seen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "state.db"
    _seed(path, [("BINGX", "GOLD")])
    use = coin_names.use
    monkeypatch.setattr(coin_names, "use", lambda db: (use(db), coin_names.refresh()))
    assert len(_dispatch(path, [("BINGX", "GOLD")], on=False).read) == 1


def test_a_run_that_crashes_still_says_what_it_showed(
    db: Database, table_on: None, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def crash(*_a: Any) -> dict[str, int]:
        coin_names.show("GOLD", "BINGX")
        raise RuntimeError("disk full")

    for key, value in {"PUBLIC_BOT_TOKEN": "tok", "ALGOVAULT_INTERNAL_BYPASS_KEY": "key",
                       "ALGOVAULT_BOT_DB_PATH": db.path}.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(alert_engine, "run_cycle", crash)
    with caplog.at_level(logging.INFO), pytest.raises(RuntimeError):
        alert_engine.main()
    assert [r["shown"] for r in _records(caplog.messages)] == [1]


def test_a_row_gets_its_name_once_when_it_is_loaded(
    db: Database, table_on: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    db.add_watch(42, "GOLD", "4h", "BINGX", "calls")
    asked: list[Any] = []
    real = coin_names.name
    monkeypatch.setattr(coin_names, "name", lambda *a: asked.append(a) or real(*a))
    found = db.list_due_watches(TICK, dispatch_schedule.TF_SECONDS)
    asked.clear()
    (row,) = [alert_engine._row_from_sqlite(r) for r in found]
    assert (row.coin, row.name) == ("GOLD", "XAUT")
    assert asked == [("GOLD", "BINGX")]


def test_the_alert_as_text_names_the_coin(db: Database, table_on: None) -> None:
    row = alert_engine.WatchRow(42, "GOLD", "4h", "BINGX", "calls", None, None, 0)
    text = alert_engine.format_trade_call_alert(
        row, "BUY", 80, 1.0, "TRENDING_UP", "NORMAL", None, get_quota_state(db, 42))
    assert text.startswith("🟢 BUY: XAUT 4h on BINGX\n") and "GOLD" not in text


# ── "also see" ──────────────────────────────────────────────────────────────────────────────────

def _cell(coin: str, confidence: int) -> dict[str, Any]:
    return {"coin": coin, "timeframe": "4h", "exchange": "BINGX", "confidence": confidence}


def _pick(*cells: dict[str, Any], own: str | None) -> str | None:
    cell = alert_engine._pick_see_also(
        list(cells), primary_confidence=40, same_tf="4h", same_exchange="BINGX", own=own)
    return cell and cell.coin


def test_see_also_compares_names_and_shows_one(table_on: None) -> None:
    assert _pick(_cell("GOLD", 95), _cell("BTC", 85), own="GOLD") == "BTC"
    assert _pick(_cell("KPEPE", 95), _cell("BTC", 85), own="1000PEPE") == "BTC"  # an old text
    assert _pick(_cell("GOLD", 95), own="XAUT") == "GOLD"  # a name, not the old text of XAUT
    assert _pick(_cell("KPEPE", 95), own="BTC") == "1000PEPE"
    assert _pick(_cell("GOLD", 95), own="GOLD") is None


def test_see_also_is_as_today_with_the_table_off() -> None:
    assert _pick(_cell("KPEPE", 95), _cell("BTC", 85), own=None) == "KPEPE"


# ── digests ─────────────────────────────────────────────────────────────────────────────────────

def _call(coin: str, call: str = "BUY") -> dict[str, Any]:
    return {"coin": coin, "timeframe": "4h", "exchange": "BINGX", "call": call, "confidence": 80,
            "regime": "TRENDING_UP", "price": 1.0}


class _Scan:
    """The scanner's answer per exchange."""

    def __init__(self, calls: dict[str, list[dict[str, Any]]]) -> None:
        self.calls = calls

    def __enter__(self) -> _Scan:
        return self

    def __exit__(self, *_a: Any) -> None:
        return None

    def call_tool(self, _name: str, args: dict[str, Any]) -> dict[str, Any]:
        return {"scanned": 20, "calls": self.calls[args["exchange"]]}


class _Digests:
    def __init__(self, db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
        self.db, self.mp, self.hour = db, monkeypatch, 0
        monkeypatch.setattr(alert_engine, "Bot", lambda token: object())
        monkeypatch.setattr(alert_engine, "_push", self._push)
        monkeypatch.setattr(alert_engine, "record_call_delivered", lambda *_a: None)  # no quota here
        self.sent: list[str] = []

    async def _push(self, _bot: Any, _chat: int, text: str, *_a: Any, **_k: Any) -> bool:
        self.sent.append(text)
        return True

    def watch(self, ex: str, saved: str = "") -> None:
        self.db.add_scan_watch(42, 20, "4h", ex, "1h")
        with self.db._cursor() as cur:
            cur.execute("UPDATE scan_watches SET last_sent_sig = ? WHERE exchange = ?", (saved, ex))

    async def next(self, **calls: list[dict[str, Any]]) -> int:
        """The digests of the next bar; how many went out."""
        self.hour += 4
        self.mp.setattr(alert_engine, "McpClient", lambda _cfg: _Scan(calls))
        before = len(self.sent)
        done = await alert_engine.process_scan_digests(
            "tok", self.db.path, None, "key", now_epoch=BAR + self.hour * HOUR)
        assert done["scan_errors"] == 0 and done["scan_fired"] == len(self.sent) - before
        return done["scan_fired"]

    def saved(self) -> dict[str, str]:
        return {r["exchange"]: r["last_sent_sig"] for r in self.db.list_all_scan_watches()}


@pytest.fixture()
def digests(db: Database, monkeypatch: pytest.MonkeyPatch) -> _Digests:
    return _Digests(db, monkeypatch)


def _old_sig(calls: list[tuple[str, str]]) -> str:
    """As the bot saved it before the switch: sorted by the stored text."""
    return ",".join(f"{text}:{call}" for text, call in sorted(calls))


async def test_the_first_digest_after_the_switch_with_the_same_calls_is_not_sent(
    digests: _Digests, tmp_path: Path, rows: list[Row]
) -> None:
    turn_on(tmp_path / "state.db")
    by_exchange: dict[str, list[tuple[str, str, str]]] = {}
    for n, (ex, text) in enumerate(rows):  # every recorded contract, as text and as name
        by_exchange.setdefault(ex, []).append((text, coin_names.name(text, ex), "BUY" if n % 3 else "SELL"))
    resorted = 0
    for ex, calls in by_exchange.items():
        digests.watch(ex, _old_sig([(text, call) for text, _, call in calls]))
        resorted += [c[1] for c in sorted(calls)] != sorted(c[1] for c in calls)
    assert len(by_exchange) == 12 and resorted > 6
    same = {ex: [_call(name, call) for _, name, call in reversed(calls)] for ex, calls in by_exchange.items()}
    assert await digests.next(**same) == 0
    assert await digests.next(**same) == 0  # and stays quiet
    turned = {ex: [{**calls[0], "call": "SELL" if calls[0]["call"] == "BUY" else "BUY"}, *calls[1:]]
              for ex, calls in same.items()}
    assert await digests.next(**turned) == 12  # one call turned: news
    assert await digests.next(**turned) == 0


async def test_a_signature_saved_since_the_switch_is_names_already(
    digests: _Digests, table_on: None
) -> None:
    digests.watch("BINGX", "GOLD:BUY")  # from before: the token, XAUT
    assert await digests.next(BINGX=[_call("XAUT")]) == 0
    assert await digests.next(BINGX=[_call("GOLD")]) == 1  # the metal is news
    assert await digests.next(BINGX=[_call("GOLD")]) == 0  # and now a name: read as it stands
    assert await digests.next(BINGX=[_call("XAUT")]) == 1


async def test_a_quiet_round_resets_the_signature_and_the_calls_come_again(
    digests: _Digests, table_on: None
) -> None:
    digests.watch("BINGX", "GOLD:BUY")
    assert await digests.next(BINGX=[_call("XAUT", "HOLD")]) == 0
    assert digests.saved() == {"BINGX": ""}
    assert await digests.next(BINGX=[_call("XAUT")]) == 1


async def test_switched_off_again_a_digest_with_the_same_calls_is_not_sent(
    digests: _Digests, table_on: None
) -> None:
    digests.watch("BINGX")
    assert await digests.next(BINGX=[_call("BTC")]) == 1
    coin_names._reset_for_test()
    assert await digests.next(BINGX=[_call("BTC")]) == 0


async def test_with_the_table_off_the_signature_is_saved_as_today(digests: _Digests) -> None:
    digests.watch("BINGX")
    assert await digests.next(BINGX=[_call("KPEPE"), _call("GOLD", "SELL")]) == 1
    assert digests.saved() == {"BINGX": "GOLD:SELL,KPEPE:BUY"}
    assert await digests.next(BINGX=[_call("GOLD", "SELL"), _call("KPEPE")]) == 0
    assert "KPEPE" in digests.sent[0] and "1000PEPE" not in digests.sent[0]


async def test_a_digest_line_shows_the_name(digests: _Digests, table_on: None) -> None:
    digests.watch("BINGX")
    answer = [_call("KPEPE"), _call("GOLD")]
    assert await digests.next(BINGX=answer) == 1
    first, second = digests.sent[0].split("\n\n")[1:3]
    assert "1000PEPE" in first and "KPEPE" not in first
    assert "GOLD" in second  # a name in the server's answer, not the old text of XAUT
    assert answer == [_call("KPEPE"), _call("GOLD")]  # the answer itself is left alone


# ── /scan and /funding ──────────────────────────────────────────────────────────────────────────

SPREAD: Final = {"coin": "KPEPE", "bestArb": {"longVenue": "HL", "shortVenue": "BINANCE", "spreadBps": 3.0}}


def test_scan_and_funding_show_the_name(tmp_path: Path) -> None:
    scan = {"scanned": 20, "calls": [_call("KPEPE"), _call("GOLD")]}
    off = (handlers._format_scan_reply(scan, 20, "4h", "BINGX"), handlers._format_funding_reply([SPREAD], 5))
    assert all("KPEPE" in text and "1000PEPE" not in text for text in off)
    turn_on(tmp_path / "state.db")
    on = (handlers._format_scan_reply(scan, 20, "4h", "BINGX"), handlers._format_funding_reply([SPREAD], 5))
    assert on == tuple(text.replace("KPEPE", "1000PEPE") for text in off)
    assert handlers._format_funding_reply([{"bestArb": {}}], 5).endswith("• ?: long ? / short ?")


# ── the record: the bot's minutes and the daily digest ──────────────────────────────────────────

def test_what_counts(table_on: None, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO):
        assert coin_names.show("GOLD", "BINGX") == "XAUT"
        assert coin_names.show("BTC", "BINGX") == "BTC"  # already the name: also shown by name
        assert coin_names.show("NCSKTQQQ2USD", "BINGX") == "NCSKTQQQ2USD"
        assert coin_names.show("NCSKTQQQ2USD", "BINGX") == "NCSKTQQQ2USD"
        assert coin_names.show_typed("GOLD", "BINGX") == "GOLD"
        assert coin_names.show_typed("MYSECRET", "BINGX") == "MYSECRET"  # somebody's word: not kept
        coin_names.name("NCSKSMH2USD", "BINGX")  # a look-up, nothing shown
        coin_names.report()
        coin_names.report()
    assert _records(caplog.messages) == [
        {"event": "coin_names_shown", "shown": 3, "unnamed": ["NCSKTQQQ2USD"], "unnamed_more": 0},
        {"event": "coin_names_shown", "shown": 0, "unnamed": [], "unnamed_more": 0}]


def test_off_counts_nothing_and_writes_no_line(
    db: Database, caplog: pytest.LogCaptureFixture, tmp_path: Path
) -> None:
    with caplog.at_level(logging.INFO):
        coin_names.show("GOLD", "BINGX")
        coin_names.show_typed("GOLD", "BINGX")
        coin_names.report()
        assert _records(caplog.messages) == []
        coin_names.show("GOLD", "BINGX")
        turn_on(tmp_path / "state.db")
        coin_names.report()
    assert [(r["shown"], r["unnamed"]) for r in _records(caplog.messages)] == [(0, [])]


def test_counting_from_many_threads_loses_nothing(
    table_on: None, caplog: pytest.LogCaptureFixture
) -> None:
    def many() -> None:
        for _ in range(5_000):
            coin_names.show("GOLD", "BINGX")

    threads = [threading.Thread(target=many) for _ in range(8)]
    for t in threads:
        t.start()
    with caplog.at_level(logging.INFO):
        while any(t.is_alive() for t in threads):
            coin_names.report()
        coin_names.report()
    assert sum(r["shown"] for r in _records(caplog.messages)) == 40_000


@pytest.mark.filterwarnings("ignore:Tasks created via")
def test_a_minute_in_which_the_bot_answered_ends_with_a_line(
    db: Database, table_on: None, caplog: pytest.LogCaptureFixture
) -> None:
    db.add_watch(42, "GOLD", "4h", "BINGX", "calls")
    db.add_watch(42, "NCSKTQQQ2USD", "4h", "BINGX", "calls")
    chat = _Chat(db)  # registers the handlers, which use the table beside this database
    assert coin_names.on()
    with caplog.at_level(logging.INFO):
        coin_names.end_minute()
        assert _records(caplog.messages) == []  # nobody wrote
        chat.say("/list")
        coin_names.end_minute()
        assert "XAUT" in chat.texts()[-1] and "NCSKTQQQ2USD" in chat.texts()[-1]
        chat.say("/help")  # an answer without a coin
        coin_names.end_minute()
        chat.say("/start")
        coin_names.report()
        chat.tap(max(chat.bot_msgs), "❓ Help")  # a tap is answered too
        coin_names.end_minute()
        chat._run(Update(update_id=999))  # nobody wrote: a member update, say
        coin_names.end_minute()
    lines = _records(caplog.messages)
    assert len(lines) == 4
    assert [(r["shown"], r["unnamed"]) for r in (lines[1], lines[3])] == [(0, []), (0, [])]
    assert lines[0]["shown"] >= 1 and lines[0]["unnamed"] == ["NCSKTQQQ2USD"]


def test_the_buttons_of_a_check_count(
    db: Database, table_on: None, caplog: pytest.LogCaptureFixture
) -> None:
    db.add_watch(42, "KPEPE", "4h", "HL", "calls")
    db.add_watch(42, "NCSKTQQQ2USD", "4h", "BINGX", "calls")
    with caplog.at_level(logging.INFO):
        kb = check.coin_kb(db, 42, check.Draft())
        coin_names.report()
    shown = [b.text for row in kb.inline_keyboard for b in row]
    assert shown == ["BTC", "ETH", "SOL", "1000PEPE", "NCSKTQQQ2"]  # a ticker, as today: no quote
    assert _records(caplog.messages) == [_printed(shown)]


def test_an_answer_that_outlives_its_minute_is_in_the_next_line(
    table_on: None, caplog: pytest.LogCaptureFixture
) -> None:
    coin_names.answered()
    with caplog.at_level(logging.INFO):
        coin_names.end_minute()
        coin_names.show("GOLD", "BINGX")
        coin_names.end_minute()
    assert [r["shown"] for r in _records(caplog.messages)] == [0, 1]


def test_the_bot_uses_the_table_beside_its_own_database(tmp_path: Path) -> None:
    turn_on(tmp_path / "state.db")
    coin_names._reset_for_test()
    _Chat(Database(str(tmp_path / "state.db")))
    assert coin_names.on()


async def test_the_bot_starts_reading_when_it_starts(monkeypatch: pytest.MonkeyPatch) -> None:
    started: list[bool] = []
    monkeypatch.setattr(coin_names, "keep_reading", lambda: started.append(True))

    class _Bot:
        async def set_my_commands(self, *_a: Any, **_k: Any) -> None:
            raise RuntimeError("telegram is down")

    class _App:
        bot = _Bot()

    await handlers.post_init(_App())  # type: ignore[arg-type]
    assert started == [True]


def test_the_daily_digest_ends_with_a_line_of_its_own(
    db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The script (root's cron) calls nothing of this module: its buttons are its way in."""
    monkeypatch.setenv("ALGOVAULT_BOT_DB_PATH", db.path)
    top3 = [{"coin": c, "timeframe": "4h", "exchange": "BINGX"} for c in ("KPEPE", "GOLD", "NCSKTQQQ2USD")]
    with caplog.at_level(logging.INFO):
        off = adoption.digest_keyboard(top3)
        assert _records(caplog.messages) == []
        turn_on(tmp_path / "state.db")
        coin_names._reset_for_test()
        on = adoption.digest_keyboard(top3)
    assert off is not None and on is not None
    assert "GOLD" in off.inline_keyboard[1][0].text and "GOLD" in on.inline_keyboard[1][0].text
    assert _records(caplog.messages) == [
        {"event": "coin_names_shown", "shown": 2, "unnamed": ["NCSKTQQQ2USD"], "unnamed_more": 0}]
