"""TG-COIN-NAMES-W1 CH1: `coin_names.py`, the server's two tables and the look-ups over them.

The fixture is the route's real answer for the recorded day (2026-12-23) with that day's 10,845
contracts, each with the text a call reaches it by and its usual name.
"""
from __future__ import annotations

import gzip
import json
import logging
import os
import threading
from collections import defaultdict
from pathlib import Path
from typing import Any, Final

import httpx
import pytest

from algovault_bot import coin_names

FIXTURE: Final = json.loads(
    gzip.decompress((Path(__file__).parent / "fixtures" / "coin-names.json.gz").read_bytes())
)
ROUTE: Final[dict[str, Any]] = FIXTURE["route"]
#: (exchange, the text a call reaches the contract by, its usual name): the four nameless left out
CONTRACTS: Final = [(e, text, name) for e, text, name, _ in FIXTURE["contracts"] if name]
KEY: Final = "k-internal-for-a-test"
OFF: Final = {"on": False}


class Server:
    """The route, answered by a real httpx client: headers are built and checked as in production."""

    def __init__(self, answer: Any = OFF, etag: str | None = '"a"') -> None:
        self.answer, self.etag = answer, etag
        self.status = 200
        self.raises: Exception | None = None
        self.seen: list[httpx.Request] = []
        self.timeouts: list[Any] = []
        self._client = httpx.Client(transport=httpx.MockTransport(self._serve))

    def _serve(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        if self.raises:
            raise self.raises
        headers = {"ETag": self.etag} if self.etag else {}
        if self.etag and request.headers.get("If-None-Match") == self.etag:
            return httpx.Response(304, headers=headers)
        body = self.answer if isinstance(self.answer, bytes) else json.dumps(self.answer).encode()
        return httpx.Response(self.status, headers=headers, content=body)

    def get(self, url: str, **kw: Any) -> httpx.Response:
        self.timeouts.append(kw.get("timeout"))
        return self._client.get(url, **kw)


@pytest.fixture(autouse=True)
def _fresh(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv("ALGOVAULT_INTERNAL_BYPASS_KEY", KEY)
    monkeypatch.setenv("ALGOVAULT_MCP_URL", "http://127.0.0.1:3000/mcp")
    coin_names._reset_for_test()
    yield
    coin_names._reset_for_test()


@pytest.fixture()
def server(monkeypatch: pytest.MonkeyPatch) -> Server:
    s = Server()
    monkeypatch.setattr(coin_names.httpx, "get", s.get)
    return s


@pytest.fixture()
def db_path(tmp_path: Path) -> str:
    coin_names.use(str(tmp_path / "state.db"))
    return str(tmp_path / "state.db")


def _read(server: Server, answer: Any, etag: str | None = '"on"') -> None:
    server.answer, server.etag = answer, etag
    coin_names.refresh()


def _files(db_path: str) -> list[str]:
    return sorted(p.name for p in Path(db_path).parent.iterdir())


# ── AC 1.1: the recorded day ─────────────────────────────────────────────────


def _wrong_pairs() -> tuple[int, list[tuple[str, str]]]:
    """(pairs, the wrong ones): a pair is a known word that reaches a named contract there."""
    reach: dict[str, set[str]] = defaultdict(set)
    for exchange, text, _ in CONTRACTS:
        reach[exchange].add(text)
    words = set(ROUTE["list"]).union(*ROUTE["names"].values())
    pairs, wrong = 0, []
    for exchange, texts in reach.items():
        for word in words:
            text = coin_names.stored(word, exchange)
            if text not in texts:
                continue
            pairs += 1
            if coin_names.stored(coin_names.name(text, exchange), exchange) != text:
                wrong.append((exchange, word))
    return pairs, wrong


def test_the_recorded_day_reads_19229_pairs_and_none_wrong(server: Server, db_path: str) -> None:
    _read(server, ROUTE)
    assert _wrong_pairs() == (19_229, [])


def test_mutation_proof_reading_a_stored_text_as_a_typed_word_goes_wrong(
    server: Server, db_path: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _read(server, ROUTE)
    real = coin_names.name
    monkeypatch.setattr(
        coin_names, "name", lambda text, ex=None: real(coin_names.stored(text, ex), ex)
    )
    assert _wrong_pairs()[1] != []


def test_every_contract_has_its_name_and_its_name_leads_back(server: Server, db_path: str) -> None:
    _read(server, ROUTE)
    assert len(CONTRACTS) == 10_841
    assert [c for c in CONTRACTS if coin_names.name(c[1], c[0]) != c[2]] == []
    assert [c for c in CONTRACTS if coin_names.stored(c[2], c[0]) != c[1]] == []


def test_a_stored_text_keeps_the_meaning_it_had(server: Server, db_path: str) -> None:
    """The five texts that mean another contract when typed after the switch."""
    _read(server, ROUTE)
    old = [("BINGX", "GOLD", "XAUT"), ("MEXC", "GOLD", "XAUT"), ("BYBIT", "ON", "ONSTOCK"),
           ("OKX", "QNT", "QNTX"), ("BITGET", "CAT", "CATSTOCK")]
    for exchange, text, name in old:
        assert coin_names.name(text, exchange) == name
        assert coin_names.stored(text, exchange) != text


def test_a_text_that_reached_nothing_before_shows_what_it_reaches_now(
    server: Server, db_path: str
) -> None:
    """`all` and top N saved such rows unchecked: they are read as typed words are."""
    _read(server, ROUTE)
    unmet = [(e, w) for e, texts in ROUTE["texts"].items() for w in texts
             if w not in ROUTE["names"].get(e, {})]
    assert len(unmet) > 7_000
    named = {(e, text): name for e, text, name in CONTRACTS}
    for exchange, word in unmet:
        want = named.get((exchange, coin_names.stored(word, exchange)))
        assert coin_names.name(word, exchange) == (want or word)


def test_a_text_without_an_exchange(server: Server, db_path: str) -> None:
    """A usual name stays, an old text takes the name most exchanges give it."""
    _read(server, ROUTE)
    assert [n for n in ROUTE["list"] if coin_names.name(n) != n] == []
    given: dict[str, set[str]] = defaultdict(set)
    for texts in ROUTE["names"].values():
        for text, name in texts.items():
            given[text].add(name)
    old = set(given) - set(ROUTE["list"])
    assert len(old) == 1_275
    assert [t for t in old if given[t] != {coin_names.name(t)}] == []
    assert coin_names.name("NOBODYHASTHIS") == "NOBODYHASTHIS"


def test_most_exchanges_decide_and_a_draw_is_stable(server: Server, db_path: str) -> None:
    names = {"BYBIT": {"OLD": "B"}, "HL": {"OLD": "A"}, "OKX": {"OLD": "B"}}
    _read(server, {"on": True, "hour": "h", "list": ["A", "B"], "names": names, "texts": {}})
    assert coin_names.name("OLD") == "B"
    del names["OKX"]
    _read(server, {"on": True, "hour": "h", "list": ["A", "B"], "names": names, "texts": {}}, '"2"')
    assert coin_names.name("OLD") == "A"


def test_the_names_alone_and_the_known_words(server: Server, db_path: str) -> None:
    _read(server, ROUTE)
    assert coin_names.on()
    assert coin_names.names() == frozenset(ROUTE["list"]) and len(coin_names.names()) == 1_762
    # NOTES' 3,037 words, and the code of BINGX's second STXX contract, which has no name
    assert len(coin_names.words()) == 3_038
    assert {text for _, text, _ in CONTRACTS} <= coin_names.words()


# ── the read ─────────────────────────────────────────────────────────────────


def test_address_key_header_and_timeout_are_the_entitlement_clients(
    server: Server, db_path: str
) -> None:
    from algovault_bot import entitlement_client

    _read(server, OFF)
    (request,) = server.seen
    assert str(request.url) == "http://127.0.0.1:3000/api/bot/coin-names"
    assert request.headers["X-AlgoVault-Internal-Key"] == KEY
    assert "Cache-Control" not in request.headers  # with it the server never answers 304
    assert server.timeouts == [entitlement_client.HTTP_TIMEOUT]


def test_the_last_etag_goes_along_and_304_changes_nothing(server: Server, db_path: str) -> None:
    _read(server, ROUTE)
    coin_names.refresh()
    assert [r.headers.get("If-None-Match") for r in server.seen] == [None, '"on"']
    assert coin_names.on() and len(coin_names.names()) == 1_762


def test_a_new_process_starts_from_the_file_and_its_etag(server: Server, db_path: str) -> None:
    _read(server, ROUTE)
    coin_names._reset_for_test()
    coin_names.use(db_path)
    assert coin_names.on() and _wrong_pairs() == (19_229, [])
    coin_names.refresh()
    assert server.seen[-1].headers["If-None-Match"] == '"on"'
    assert coin_names.on()


class _Stop(BaseException):
    """Ends the reader's endless loop from its sleep."""


def test_the_bot_reads_once_a_minute_in_a_thread_of_its_own(
    monkeypatch: pytest.MonkeyPatch, server: Server
) -> None:
    assert coin_names.READ_EVERY_S == 60
    did: list[Any] = []
    ended = threading.Event()

    def sleep(seconds: float) -> None:
        did.append(seconds)
        if did.count(seconds) == 3:
            me = threading.current_thread()
            did.append((me is not threading.main_thread(), me.daemon))
            ended.set()
            raise _Stop

    monkeypatch.setattr(threading, "excepthook", lambda _args: None)
    monkeypatch.setattr(coin_names, "refresh", lambda: did.append("read"))
    monkeypatch.setattr(coin_names, "end_minute", lambda: did.append("line"))
    monkeypatch.setattr(coin_names.time, "sleep", sleep)
    coin_names.keep_reading()  # returns at once
    assert ended.wait(5)
    # a read at once, then one a minute; each minute's line comes after it. A daemon: it holds up no stop.
    assert did == ["read", 60, "line", "read", 60, "line", "read", 60, (True, True)]


@pytest.mark.parametrize("step", ["refresh", "end_minute"])
def test_the_reader_outlives_a_round_that_raises(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, step: str
) -> None:
    did: list[Any] = []

    def each(name: str) -> Any:
        def run() -> None:
            did.append(name)
            if name == step and did.count(name) == 1:
                raise RuntimeError(KEY)
        return run

    def sleep(seconds: float) -> None:
        did.append(seconds)
        if did.count(seconds) == 3:
            raise _Stop

    for name in ("refresh", "end_minute"):
        monkeypatch.setattr(coin_names, name, each(name))
    monkeypatch.setattr(coin_names.time, "sleep", sleep)
    with pytest.raises(_Stop):
        coin_names._read_each_minute()
    # every round whole, and a minute between two reads, the failed one's too
    assert did == ["refresh", 60, "end_minute", "refresh", 60, "end_minute", "refresh", 60]
    assert caplog.messages == ['{"event": "coin_names_round_failed", "err": "RuntimeError"}']


def test_without_the_key_there_is_no_reader(monkeypatch: pytest.MonkeyPatch, server: Server) -> None:
    monkeypatch.delenv("ALGOVAULT_INTERNAL_BYPASS_KEY")
    before = threading.active_count()
    monkeypatch.setattr(coin_names, "_read_each_minute", lambda: threading.Event().wait(5))
    coin_names.keep_reading()
    assert threading.active_count() == before


def test_an_answer_without_an_etag_is_read_whole_each_time(server: Server, db_path: str) -> None:
    _read(server, ROUTE, etag=None)
    coin_names.refresh()
    assert all("If-None-Match" not in r.headers for r in server.seen)
    assert coin_names.on()


def test_switching_off_reaches_the_file_too(server: Server, db_path: str) -> None:
    _read(server, ROUTE)
    _read(server, OFF, '"off"')
    assert not coin_names.on()
    coin_names._reset_for_test()
    coin_names.use(db_path)
    assert not coin_names.on()


def test_the_file_is_replaced_in_one_step(
    server: Server, db_path: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The new answer is written whole beside the old one, then takes its place: a write that
    fails leaves the old file as it was, no stray file, and the new table in use."""
    _read(server, ROUTE)
    (name,) = _files(db_path)
    before = (Path(db_path).parent / name).read_bytes()

    def no_replace(src: Any, dst: Any) -> None:
        assert json.loads(Path(src).read_bytes())["answer"] == OFF
        raise OSError("disk full")

    with monkeypatch.context() as m:
        m.setattr(coin_names.os, "replace", no_replace)
        _read(server, OFF, '"off"')
    assert _files(db_path) == [name]
    assert (Path(db_path).parent / name).read_bytes() == before
    assert not coin_names.on()


#: a good answer that can be read and not written: `json.dump` gives up on its depth
DEEP: Final = b'{"on":false,"x":' + b"[" * 1_500 + b"]" * 1_500 + b"}"


def _in_file(db_path: str) -> Any:
    (name,) = _files(db_path)  # and nothing beside it
    return json.loads((Path(db_path).parent / name).read_bytes())["answer"]


def test_an_answer_that_cannot_be_written_is_used_and_the_next_one_is_kept(
    server: Server, db_path: str
) -> None:
    _read(server, DEEP, '"deep"')
    _as_today()
    assert _files(db_path) == []
    _read(server, ROUTE)
    assert coin_names.on() and _in_file(db_path) == ROUTE
    _read(server, DEEP, '"deep"')
    _as_today()
    assert _in_file(db_path) == ROUTE
    _read(server, OFF, '"off"')
    assert _in_file(db_path) == OFF


@pytest.mark.parametrize("step", ["mkstemp", "fdopen", "chmod", "replace"])
def test_a_write_that_failed_is_made_good_at_the_next_read(
    server: Server, db_path: str, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    """The dispatcher and the digest live on the file: an answer that isn't in it is read whole
    again, though the server still has the same one."""
    _read(server, OFF, '"off"')

    def fails(*_a: Any, **_k: Any) -> Any:
        raise OSError("disk full")

    with monkeypatch.context() as m:
        m.setattr(coin_names.tempfile if step == "mkstemp" else coin_names.os, step, fails)
        _read(server, ROUTE)
    assert coin_names.on() and _in_file(db_path) == OFF
    coin_names.refresh()
    assert "If-None-Match" not in server.seen[-1].headers
    assert coin_names.on() and _in_file(db_path) == ROUTE
    coin_names.refresh()
    assert server.seen[-1].headers["If-None-Match"] == '"on"'


def test_a_clean_up_that_fails_raises_nothing(
    server: Server, db_path: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def fails(*_a: Any, **_k: Any) -> Any:
        raise PermissionError("no")

    monkeypatch.setattr(coin_names.os, "replace", fails)
    monkeypatch.setattr(coin_names.Path, "unlink", fails)
    with caplog.at_level(logging.INFO, "algovault_bot.coin_names"):
        _read(server, ROUTE)
    assert coin_names.on()
    assert [json.loads(m)["event"] for m in caplog.messages] == [
        "coin_names_file_not_written", "coin_names_read"]  # a good read all the same


@pytest.mark.parametrize("step", ["_headers", "_referral_base", "_parse", "_keep"])
def test_nothing_that_fails_in_a_read_leaves_it(
    server: Server, db_path: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    step: str,
) -> None:
    def fails(*_a: Any) -> Any:
        raise MemoryError(KEY)

    monkeypatch.setattr(coin_names, step, fails)
    _read(server, ROUTE)
    assert coin_names.on() == (step == "_keep")  # what was read is used
    assert caplog.messages == ['{"event": "coin_names_read_failed", "err": "MemoryError"}']


def test_the_file_stands_beside_its_own_database_and_the_service_group_may_read_it(
    server: Server, tmp_path: Path
) -> None:
    for db in ("a.db", "b.db"):
        coin_names.use(str(tmp_path / db))
        _read(server, ROUTE if db == "a.db" else OFF, f'"{db}"')
    a, b = _files(str(tmp_path / "a.db"))
    assert a.startswith("a.db") and b.startswith("b.db")
    assert os.stat(tmp_path / a).st_mode & 0o777 == 0o640


# ── AC 1.2: off, nothing, broken: as today or as the last table, never an exception ──────────

BROKEN: Final[dict[str, Any]] = {
    "no json": b"<html>502</html>",
    "empty": b"",
    "not utf-8": b"\xff\xfe{",
    "a list": [],
    "null": None,
    "no on": {"list": ["BTC"], "names": {}, "texts": {}},
    "on is a word": {**ROUTE, "on": "yes"},
    "nothing in it": {"on": True},
    "an empty list": {**ROUTE, "list": []},
    "a list of numbers": {**ROUTE, "list": [1, 2]},
    "names is a list": {**ROUTE, "names": []},
    "texts is missing": {k: v for k, v in ROUTE.items() if k != "texts"},
    "an exchange holds a list": {**ROUTE, "names": {"BINGX": ["GOLD"]}},
    "a name is null": {**ROUTE, "names": {"BINGX": {"GOLD": None}}},
}


def _as_today() -> None:
    assert not coin_names.on()
    assert coin_names.names() == coin_names.words() == frozenset()
    for exchange, text, _ in CONTRACTS:
        assert coin_names.name(text, exchange) == coin_names.name(text) == text
        assert coin_names.stored(text, exchange) == text


def _fail(server: Server, how: str) -> None:
    server.etag = '"broken"'
    if how in BROKEN:
        server.answer = BROKEN[how]
    elif how.isdigit():
        server.status, server.answer = int(how), OFF  # a refusal's text is never an answer
    else:
        server.raises = {"refused": httpx.ConnectError("refused"),
                         "slow": httpx.ReadTimeout("slow"), "bug": RuntimeError("bug")}[how]


FAILURES: Final = [*BROKEN, "401", "403", "404", "429", "500", "503", "refused", "slow", "bug"]


@pytest.mark.parametrize("how", FAILURES)
def test_a_failed_read_with_no_table_is_as_today(server: Server, db_path: str, how: str) -> None:
    _fail(server, how)
    coin_names.refresh()
    _as_today()
    assert _files(db_path) == []


@pytest.mark.parametrize("how", FAILURES)
def test_a_failed_read_keeps_the_last_table(server: Server, db_path: str, how: str) -> None:
    _read(server, ROUTE)
    (name,) = _files(db_path)
    before = (Path(db_path).parent / name).read_bytes()
    _fail(server, how)
    coin_names.refresh()
    assert coin_names.on() and coin_names.name("GOLD", "BINGX") == "XAUT"
    assert (Path(db_path).parent / name).read_bytes() == before
    # and the next good answer is asked for with the etag of the table in use, not the broken one's
    server.raises, server.status = None, 200
    coin_names.refresh()
    assert server.seen[-1].headers["If-None-Match"] == '"on"'


def test_off_is_as_today(server: Server, db_path: str) -> None:
    _as_today()  # before any read
    _read(server, OFF)
    _as_today()
    _read(server, {**ROUTE, "on": False}, '"2"')  # off wins over whatever else it says
    _as_today()


@pytest.mark.parametrize("content", [
    b"", b"{", b"[]", b"null", b"\xff", b'{"etag": "x"}', b'{"etag": "x", "answer": {"on": true}}',
    b'{"etag": 7, "answer": []}', b'{"etag": 7, "answer": {"on": false}}',
])
def test_a_broken_file_is_no_table(server: Server, db_path: str, content: bytes) -> None:
    _read(server, ROUTE)
    (name,) = _files(db_path)
    (Path(db_path).parent / name).write_bytes(content)
    coin_names._reset_for_test()
    coin_names.use(db_path)
    _as_today()
    coin_names.refresh()  # and it is read whole again, its etag forgotten
    assert "If-None-Match" not in server.seen[-1].headers
    assert coin_names.on()


def test_a_folder_that_is_gone_or_a_file_that_is_a_folder(server: Server, tmp_path: Path) -> None:
    coin_names.use(str(tmp_path / "gone" / "state.db"))
    _read(server, ROUTE)
    assert coin_names.on()  # in use, only not kept
    (tmp_path / coin_names._file(str(tmp_path / "x.db")).name).mkdir()
    coin_names._reset_for_test()
    coin_names.use(str(tmp_path / "x.db"))
    assert not coin_names.on()


def test_without_the_key_nothing_is_asked(
    server: Server, db_path: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ALGOVAULT_INTERNAL_BYPASS_KEY")
    _read(server, ROUTE)
    assert server.seen == []
    _as_today()


# ── AC 1.3: the key ──────────────────────────────────────────────────────────


@pytest.mark.parametrize("key", [KEY, KEY + "\nx", KEY + "é", KEY + "\x00"])
def test_the_key_is_in_no_log_line(
    server: Server, db_path: str, monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture, key: str,
) -> None:
    """The odd keys make the header itself fail: h11 and the codecs quote the value they refuse."""
    if "\x00" in key:  # the environment can't hold it; a client can
        monkeypatch.setattr(coin_names, "_headers", lambda: {"X-AlgoVault-Internal-Key": key})
    else:
        monkeypatch.setenv("ALGOVAULT_INTERNAL_BYPASS_KEY", key)
    caplog.set_level(logging.DEBUG)
    _read(server, ROUTE)
    for how in FAILURES:
        server.raises, server.status = None, 200
        _fail(server, how)
        coin_names.refresh()
    server.raises = httpx.LocalProtocolError(f"Illegal header value b'{KEY}'")
    coin_names.refresh()
    assert caplog.records, "nothing was logged, so nothing was checked"
    said = caplog.text + "".join(str(r.__dict__) for r in caplog.records)
    assert KEY not in said
