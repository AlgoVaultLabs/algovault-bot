"""TG-COIN-NAMES-W1: an asset's usual name, as the server gives it. No naming rule lives here.

`GET /api/bot/coin-names` answers `{"on": false}`, or two tables per exchange that hold only what
differs:
  names[EXCHANGE][old text]  the name of the contract that text meant before the switch
  texts[EXCHANGE][word]      the text a typed word reaches its contract by
and `list`, every usual name. Text is stored, a name is shown: rows, the ledger, the sending slot
and a button that carries an exchange keep the text, a reader and the server get the name.

A stored text never goes through `texts` first: `GOLD` on BINGX meant `XAUT` when it was saved and
still does, though `GOLD` typed today is gold.

With no table, or with one that says off, every look-up returns what it was given and every set is
empty, so the bot does what it did before. Only the bot reads, once a minute (`keep_reading`). The
last good answer lies beside the database file, and the dispatcher and the daily digest take that
file (`use`): a server that is slow or silent delays no alert. A read that fails leaves the table
as it is. Nothing here raises into a caller.
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import tempfile
import threading
import time
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from .entitlement_client import HTTP_TIMEOUT, _headers
from .referral_client import _referral_base

log = logging.getLogger(__name__)

ROUTE = "/api/bot/coin-names"
READ_EVERY_S = 60.0
#: the longest name a typed word or a button is read as
TYPED_MAX = 20

_ByExchange = Mapping[str, Mapping[str, str]]


@dataclass(frozen=True)
class _Table:
    """One answer of the route. The default is "off"."""

    on: bool = False
    hour: str | None = None
    listed: frozenset[str] = frozenset()
    names: _ByExchange = field(default_factory=dict)
    texts: _ByExchange = field(default_factory=dict)
    #: every usual name and every old text
    words: frozenset[str] = frozenset()
    #: an old text → the name most exchanges give it
    anywhere: Mapping[str, str] = field(default_factory=dict)


_OFF = _Table()
#: (the table in use, the ETag it came with): replaced together, so a reader never sees half
_state: tuple[_Table, str | None] = (_OFF, None)
_db_path: str | None = None


def _parse(answer: Any) -> _Table:
    """The answer as a table. Raises ValueError on any shape the route never sends."""
    if not isinstance(answer, dict) or not isinstance(answer.get("on"), bool):
        raise ValueError("no on/off")
    if not answer["on"]:
        return _OFF
    listed = answer.get("list")
    if not isinstance(listed, list) or not listed or not all(isinstance(n, str) for n in listed):
        raise ValueError("no list of names")
    names, texts = _by_exchange(answer.get("names")), _by_exchange(answer.get("texts"))
    votes: dict[str, Counter[str]] = {}
    for by_text in names.values():
        for text, name in by_text.items():
            votes.setdefault(text, Counter())[name] += 1
    return _Table(
        on=True,
        hour=str(answer.get("hour")),
        listed=frozenset(listed),
        names=names,
        texts=texts,
        words=frozenset(listed).union(*names.values(), *texts.values()),
        anywhere={t: min(v, key=lambda name: (-v[name], name)) for t, v in votes.items()},
    )


def _by_exchange(table: Any) -> _ByExchange:
    if not isinstance(table, dict):
        raise ValueError("no table")
    for entries in table.values():
        if not isinstance(entries, dict) or not all(isinstance(v, str) for v in entries.values()):
            raise ValueError("an exchange without entries")
    return table


# ── reading ──────────────────────────────────────────────────────────────────


def _file(db_path: str) -> Path:
    return Path(f"{db_path}.coin-names.json")


def use(db_path: str | None = None) -> None:
    """Start from the last good answer beside this database (the service's own by default)."""
    from .db import DEFAULT_DB_PATH  # deferred: db reaches validators, which reads names here

    global _db_path, _state
    _db_path = db_path or os.environ.get("ALGOVAULT_BOT_DB_PATH", DEFAULT_DB_PATH)
    try:
        kept = json.loads(_file(_db_path).read_bytes())
        etag = kept["etag"]
        _state = (_parse(kept["answer"]), etag if isinstance(etag, str) else None)
    except FileNotFoundError:
        _state = (_OFF, None)
    except Exception as err:  # noqa: BLE001 — a broken file is no table
        log.warning('{"event": "coin_names_file_unreadable", "err": "%s"}', type(err).__name__)
        _state = (_OFF, None)


def refresh() -> None:
    """One read of the route with the last ETag. Anything but a good answer changes nothing, and
    nothing that fails here is raised.

    Only an error's TYPE is logged: httpx and the codecs quote the header they refuse, and that
    header is the internal key.
    """
    global _state
    try:
        headers = _headers()
        if headers is None:
            return
        if etag := _state[1]:
            headers["If-None-Match"] = etag
        r = httpx.get(f"{_referral_base()}{ROUTE}", headers=headers, timeout=HTTP_TIMEOUT)
        if r.status_code == 304:
            return
        if r.status_code != 200:
            log.warning('{"event": "coin_names_read_failed", "status": %d}', r.status_code)
            return
        answer = r.json()
        table, etag = _parse(answer), r.headers.get("etag")
        # in use at once; its ETag only once it is in the file: until then each read asks for the
        # whole answer, because the other processes have nothing but the file
        _state = (table, None)
        if _keep(answer, etag):
            _state = (table, etag)
        log.info('{"event": "coin_names_read", "on": %s, "hour": "%s"}', json.dumps(table.on), table.hour)
    except Exception as err:  # noqa: BLE001 — a slow, failed or broken read keeps the last table
        log.warning('{"event": "coin_names_read_failed", "err": "%s"}', type(err).__name__)


def keep_reading() -> None:
    """Start the bot's read: once a minute for as long as it runs, each minute closed by its
    record (`end_minute`). A thread and not a task: the bot's loop ends without cancelling one, and
    a stop would log an error each time. Without the key there is nothing to read."""
    if _headers() is not None:
        threading.Thread(target=_read_each_minute, name="coin-names", daemon=True).start()


def _read_each_minute() -> None:
    while True:
        _survive(refresh)
        time.sleep(READ_EVERY_S)
        _survive(end_minute)


def _survive(step: Callable[[], None]) -> None:
    """One step of the reader's round. Nothing starts a second reader, so none may end this one."""
    try:
        step()
    except Exception as err:  # noqa: BLE001 — the next minute runs whatever happened in this one
        log.warning('{"event": "coin_names_round_failed", "err": "%s"}', type(err).__name__)


def _keep(answer: Any, etag: str | None) -> bool:
    """Write the answer beside the old one, then put it in its place in one step. False: it isn't
    in the file, which is as it was."""
    if _db_path is None:
        return False
    target, new = _file(_db_path), None
    try:
        fd, new = tempfile.mkstemp(dir=target.parent, prefix=f"{target.name}.")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"etag": etag, "answer": answer}, f, separators=(",", ":"))
        os.chmod(new, 0o640)
        os.replace(new, target)
        return True
    except Exception as err:  # noqa: BLE001 — not only the disk: an answer too deep to write, too
        log.warning('{"event": "coin_names_file_not_written", "err": "%s"}', type(err).__name__)
        if new is not None:
            with contextlib.suppress(OSError):
                Path(new).unlink(missing_ok=True)
        return False


# ── the look-ups ─────────────────────────────────────────────────────────────


def on() -> bool:
    return _state[0].on


def names() -> frozenset[str]:
    """The usual names alone."""
    return _state[0].listed


def words() -> frozenset[str]:
    """Every word that is a coin: the usual names and every old text."""
    return _state[0].words


def typed(word: str) -> str | None:
    """The usual name this typed word is, in any case and with or without `$`, else None."""
    found = word.strip().lstrip("$#").upper()
    return found if found in _state[0].listed and len(found) <= TYPED_MAX else None


def stored(word: str, exchange: str) -> str:
    """The text a typed word is saved as on this exchange."""
    return _state[0].texts.get(exchange, {}).get(word, word)


def name(text: str, exchange: str | None = None) -> str:
    """The usual name of a stored text. Without an exchange (the public list, a quick button) a
    usual name stays, and an old text takes the name most exchanges give it."""
    return _find(text, exchange) or text


def show(text: str, exchange: str | None = None) -> str:
    """`name`, for a coin that goes out in a message or on a button: the record counts it."""
    found = _find(text, exchange)
    _count(found, text)
    return found or text


def show_typed(word: str, exchange: str | None = None) -> str:
    """The same for a word somebody typed: the name of the contract it reaches there. A word
    without a name stays out of the record: it is theirs, not an exchange's."""
    text = word if exchange is None else stored(word, exchange)
    found = _find(text, exchange)
    _count(found, None)
    return found or text


def show_in(row: dict[str, Any]) -> dict[str, Any]:
    """One coin's row of a server answer (a scan's call, a funding spread) with its coin as `show`
    gives it. The answer itself stays as it came."""
    coin = row.get("coin")
    return {**row, "coin": show(coin)} if isinstance(coin, str) else row


def _find(text: str, exchange: str | None) -> str | None:
    """The name, or None when there is none to give."""
    table = _state[0]
    if exchange is None:
        return text if text in table.listed else table.anywhere.get(text)
    here = table.names.get(exchange, {})
    if text in here:
        return here[text]
    reached = table.texts.get(exchange, {}).get(text, text)
    found = here.get(reached, reached)
    return found if found in table.listed else None


# ── the record ───────────────────────────────────────────────────────────────
#
# How many coin texts went out by name since the last line, and which went out as stored for want
# of a name. The server's daily check reads the lines from the journal (OPS-COIN-NAMES-W6).

UNNAMED_MAX = 50
#: the reader's thread closes the minutes, the bot's loop and its workers count
_counting = threading.Lock()
_shown = 0
_unnamed: set[str] = set()
_answered = False


def _count(found: str | None, unnamed: str | None) -> None:
    global _shown
    if not on():
        return
    with _counting:
        if found is not None:
            _shown += 1
        elif unnamed is not None:
            _unnamed.add(unnamed)


def answered() -> None:
    """The bot answers somebody: this minute ends with a line, even one without a coin."""
    global _answered
    with _counting:
        _answered = True


def end_minute() -> None:
    """The line of a minute with an answer in it; an answer that outlived its minute counts here."""
    if _answered or _shown or _unnamed:
        report()


def report() -> None:
    """One line of what went out since the last one. With the table off there is none."""
    global _shown, _answered
    with _counting:
        shown, unnamed = _shown, sorted(_unnamed)
        _shown, _answered = 0, False
        _unnamed.clear()
    if on():
        log.info(json.dumps({
            "event": "coin_names_shown", "shown": shown, "unnamed": unnamed[:UNNAMED_MAX],
            "unnamed_more": len(unnamed[UNNAMED_MAX:]),
        }))


def _reset_for_test() -> None:
    global _state, _db_path, _shown, _answered
    _state, _db_path, _shown, _answered = (_OFF, None), None, 0, False
    _unnamed.clear()
