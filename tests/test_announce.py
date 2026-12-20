"""TG-ANNOUNCE-W1 — one approved message about /check and forgiving typing, to exactly the approved
audience (P6 A), once.

The seam: `broadcast.Audience` picks the cohort in SQL, with ONE reason per subscriber (`blocked`,
`paused`, `group`, `unparsed`, `new`, else `send`); the pick and the dry run's breakdown both
project from it. `entities` pass through `outbound.push_message` to `send_message`. A call with
neither argument picks and sends exactly as before.

The script: `scripts/announce-check-forgiving.py` holds the one text and its code spans, refuses a
second send on any day, and prints one verdict line.

The claims: `python -m tests.test_announce` replays the five lines the text says work, on the
deployed code, and prints `ANNOUNCE_CLAIMS_VERDICT=PASS|FAIL|INDETERMINATE` (no pytest needed).
"""
from __future__ import annotations

import importlib.util
import os
import sqlite3
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from algovault_bot import broadcast, check, grammar, handlers, keyboards, outbound
from algovault_bot.db import Database

if TYPE_CHECKING:  # pragma: no cover — pytest is not needed to replay the claims
    import pytest

_SCRIPT: Final = Path(__file__).resolve().parent.parent / "scripts" / "announce-check-forgiving.py"
_SPEC = importlib.util.spec_from_file_location("announce_check_forgiving", _SCRIPT)
assert _SPEC is not None and _SPEC.loader is not None
announce = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(announce)

#: The send the fixtures are measured against (before the T4 corpus cut-off).
SEND_AT: Final = datetime(2026, 12, 22, 10, 0, 0, tzinfo=timezone.utc)
DAY: Final = timedelta(days=1)
SECOND: Final = timedelta(seconds=1)


def _stamp(at: datetime) -> str:
    """The bot's 19-char UTC form (`datetime('now')`)."""
    return at.strftime("%Y-%m-%d %H:%M:%S")


def _chat(db: Database, chat_id: int, created_at: str, *, blocked: bool = False,
          paused: bool = False) -> None:
    db.upsert_subscriber(chat_id, "u", "en")
    with sqlite3.connect(db.path) as conn:
        conn.execute(
            "UPDATE subscribers SET created_at = ?, bot_blocked_at = ?, paused_at = ? "
            "WHERE chat_id = ?",
            (created_at, _stamp(SEND_AT - DAY) if blocked else None,
             _stamp(SEND_AT - DAY) if paused else None, chat_id),
        )


#: chat id → why it is, or is not, in the approved audience.
COHORT: Final[dict[int, str]] = {
    11: "send",       # private, 8 days old
    12: "send",       # private, 7 days and 1 second old
    19: "send",       # private, 21 days old, written in the ISO form with an offset
    20: "new",        # private, exactly 7 days old: not MORE than 7 days (P6 A; ruling 2026-12-21)
    13: "new",        # private, 1 second short of 7 days
    14: "new",        # private, 1 day old
    15: "blocked",    # private, 30 days old, blocked
    18: "blocked",    # private, 30 days old, blocked AND paused: blocked is tried first
    16: "paused",     # private, 30 days old, paused
    -21: "group",     # a group, 30 days old
    -22: "group",     # a group, 1 day old
    17: "unparsed",   # a created_at julianday cannot read: never sent
}


def _cohort(db: Database) -> None:
    old = _stamp(SEND_AT - 30 * DAY)
    _chat(db, 11, _stamp(SEND_AT - 8 * DAY))
    _chat(db, 12, _stamp(SEND_AT - 7 * DAY - SECOND))
    _chat(db, 19, (SEND_AT - 21 * DAY).isoformat(timespec="seconds"))
    _chat(db, 20, _stamp(SEND_AT - 7 * DAY))
    _chat(db, 13, _stamp(SEND_AT - 7 * DAY + SECOND))
    _chat(db, 14, _stamp(SEND_AT - DAY))
    _chat(db, 15, old, blocked=True)
    _chat(db, 18, old, blocked=True, paused=True)
    _chat(db, 16, old, paused=True)
    _chat(db, -21, old)
    _chat(db, -22, _stamp(SEND_AT - DAY))
    _chat(db, 17, "not-a-date")


PICKED: Final = {c for c, r in COHORT.items() if r == "send"}
#: Today's cohort (no audience): every chat neither blocked nor paused — groups, new and unparsed too.
TODAY: Final = {c for c, r in COHORT.items() if r not in ("blocked", "paused")}


class RecordingBot:
    def __init__(self) -> None:
        self.sends: list[dict[str, Any]] = []

    async def send_message(self, **kwargs: Any) -> object:
        self.sends.append(kwargs)
        return object()


def _at(monkeypatch: pytest.MonkeyPatch, when: datetime) -> None:
    monkeypatch.setattr(broadcast, "utc_now", lambda: when)


AUDIENCE: Final = broadcast.Audience(min_age_days=7)


# ── the seam: the audience ──────────────────────────────────────────────────────────────────────

def test_the_audience_picks_exactly_the_approved_cohort(tmp_db: Database) -> None:
    _cohort(tmp_db)
    reasons = broadcast.audience_reasons(tmp_db.path, AUDIENCE, _stamp(SEND_AT))
    assert dict(reasons) == COHORT
    assert broadcast.audience_breakdown(reasons) == {
        "send": 3, "blocked": 2, "paused": 1, "group": 2, "new": 3, "unparsed": 1}


def test_the_seven_day_edge_is_strict(tmp_db: Database) -> None:
    """P6 A: "more than 7 days". 7 days and 1 second is sent; exactly 7 days and 1 second short of
    it are `new` (ruling 2026-12-21: `julianday(created_at) < julianday(<send time>) - 7`)."""
    _cohort(tmp_db)
    reasons = dict(broadcast.audience_reasons(tmp_db.path, AUDIENCE, _stamp(SEND_AT)))
    assert (reasons[12], reasons[20], reasons[13]) == ("send", "new", "new")
    later = dict(broadcast.audience_reasons(tmp_db.path, AUDIENCE, _stamp(SEND_AT + SECOND)))
    assert (later[20], later[13]) == ("send", "new"), "one second later exactly 7 days is past"


async def test_a_send_reaches_exactly_the_audience_with_its_entities(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    _cohort(tmp_db)
    _at(monkeypatch, SEND_AT)
    bot = RecordingBot()
    ents = announce.entities()
    res = await broadcast.send_broadcast_async(
        bot, tmp_db, announce.TEXT, "t_announce", audience=AUDIENCE, entities=ents)  # type: ignore[arg-type]
    assert (res["status"], res["sent"], res["skipped"], res["failed"]) == ("sent", 3, 0, 0)
    assert {s["chat_id"] for s in bot.sends} == PICKED
    assert all(s["entities"] == ents and s["parse_mode"] is None for s in bot.sends)


async def test_the_dry_run_counts_every_exclusion_by_reason(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    _cohort(tmp_db)
    _at(monkeypatch, SEND_AT)
    bot = RecordingBot()
    dry = await broadcast.send_broadcast_async(
        bot, tmp_db, "hi", "t_dry", dry_run=True, audience=AUDIENCE)  # type: ignore[arg-type]
    assert dry["status"] == "dry_run" and dry["would_send"] == 3
    assert dry["excluded"] == {"blocked": 2, "paused": 1, "group": 2, "new": 3, "unparsed": 1}
    assert bot.sends == []


async def test_entities_reach_push_message(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[dict[str, Any]] = []
    real = outbound.push_message

    async def spy(bot: Any, db: Any, chat_id: int, **kwargs: Any) -> bool:
        seen.append(kwargs)
        return await real(bot, db, chat_id, **kwargs)

    monkeypatch.setattr(broadcast.outbound, "push_message", spy)
    _chat(tmp_db, 11, _stamp(SEND_AT - 8 * DAY))
    _at(monkeypatch, SEND_AT)
    ents = announce.entities()
    await broadcast.send_broadcast_async(
        RecordingBot(), tmp_db, announce.TEXT, "t_ents", audience=AUDIENCE, entities=ents)  # type: ignore[arg-type]
    assert [k["entities"] for k in seen] == [ents] and seen[0]["parse_mode"] is None


async def test_neither_argument_picks_and_sends_exactly_as_before(tmp_db: Database) -> None:
    _cohort(tmp_db)
    bot = RecordingBot()
    dry = await broadcast.send_broadcast_async(bot, tmp_db, "hi", "t_before_dry", dry_run=True)  # type: ignore[arg-type]
    assert set(dry) == {"status", "would_send", "would_skip_blocked", "event_id"}
    assert (dry["would_send"], dry["would_skip_blocked"]) == (len(TODAY), 0)
    res = await broadcast.send_broadcast_async(bot, tmp_db, "hi", "t_before")  # type: ignore[arg-type]
    assert set(res) == {"status", "sent", "skipped", "failed", "event_id"}
    assert [s["chat_id"] for s in bot.sends] == sorted(TODAY)
    assert all(set(s) == {"chat_id", "text", "disable_web_page_preview", "parse_mode",
                          "reply_markup"} for s in bot.sends), "no entities key is added"


def test_an_unreadable_db_raises_on_the_audience_path_and_is_never_created(tmp_path: Path) -> None:
    missing = tmp_path / "absent.db"
    try:
        broadcast.audience_reasons(str(missing), AUDIENCE, _stamp(SEND_AT))
    except sqlite3.Error:
        pass
    else:  # pragma: no cover — the assertion below explains it
        raise AssertionError("an unreadable DB must raise, never read as an empty cohort")
    assert not missing.exists()


def test_mutation_proof_an_age_rule_off_by_the_sign_fails_the_cohort(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    _cohort(tmp_db)
    monkeypatch.setattr(broadcast, "_AUDIENCE_SQL",
                        broadcast._AUDIENCE_SQL.replace("- :min_age_days", "+ :min_age_days"))
    assert dict(broadcast.audience_reasons(tmp_db.path, AUDIENCE, _stamp(SEND_AT))) != COHORT


def test_mutation_proof_a_cohort_without_the_private_rule_fails(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    _cohort(tmp_db)
    monkeypatch.setattr(broadcast, "_AUDIENCE_SQL",
                        broadcast._AUDIENCE_SQL.replace("chat_id <= 0", "0"))
    got = dict(broadcast.audience_reasons(tmp_db.path, AUDIENCE, _stamp(SEND_AT)))
    assert got[-21] == "send" and got != COHORT


# ── the script: one text, its code spans ────────────────────────────────────────────────────────

def _utf16_slice(text: str, offset: int, length: int) -> str:
    raw = text.encode("utf-16-le")
    return raw[2 * offset: 2 * (offset + length)].decode("utf-16-le")


def test_the_text_holds_no_backtick_and_each_code_span_once() -> None:
    assert "`" not in announce.TEXT
    assert announce.CODE_SPANS == ("/check BTC long", "/watch 4h eth", "/regime sol", "/scan top 10")
    assert all(announce.TEXT.count(span) == 1 for span in announce.CODE_SPANS)


def test_each_code_entity_covers_exactly_its_example() -> None:
    ents = announce.entities()
    assert [e.type for e in ents] == ["code"] * 4
    assert [_utf16_slice(announce.TEXT, e.offset, e.length) for e in ents] == list(
        announce.CODE_SPANS)
    # 🆕 is one Python character and two UTF-16 units: every offset sits one past its index.
    assert [e.offset - announce.TEXT.index(s) for e, s in zip(ents, announce.CODE_SPANS)] == [1] * 4


def test_the_offsets_come_from_the_hints_utf16_helper(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(handlers, "_utf16", len)  # a helper counting Python characters
    ents = announce.entities()
    assert [_utf16_slice(announce.TEXT, e.offset, e.length) for e in ents] != list(
        announce.CODE_SPANS), "one derivation: the script measures through handlers._utf16"


def test_the_commands_stay_plain_text() -> None:
    covered = [(e.offset, e.offset + e.length) for e in announce.entities()]
    for command in ("/check —", "/help", "/stop"):
        at = announce.TEXT.index(command)
        u = len(announce.TEXT[:at].encode("utf-16-le")) // 2
        assert not any(a <= u < b for a, b in covered), command




# ── the script: verdicts ────────────────────────────────────────────────────────────────────────

DRY_LINE: Final = ("ANNOUNCE_DRY_RUN would_send=3 excluded_blocked=2 excluded_paused=1 "
                   "excluded_group=2 excluded_new=3 excluded_unparsed=1")
SENT_RE: Final = (r"^ANNOUNCE_SENT sent=3 skipped=0 failed=0 "
                  r"event_id=announce_check_forgiving:\d{4}-\d{2}-\d{2}:[0-9a-f]{8}$")


def _run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str]:
    code = announce.main(list(argv))
    return code, capsys.readouterr().out.strip()


def _live(monkeypatch: pytest.MonkeyPatch, when: datetime = SEND_AT) -> RecordingBot:
    """`--send` against the fixture DB: a recording bot stands in for Telegram."""
    bot = RecordingBot()
    monkeypatch.setattr(broadcast, "Bot", lambda token: bot)
    monkeypatch.setenv("PUBLIC_BOT_TOKEN", "123:test")
    _at(monkeypatch, when)
    return bot


def _ledger(db: Database) -> list[tuple[Any, ...]]:
    with sqlite3.connect(db.path) as conn:
        return conn.execute(
            "SELECT event_id, sent_count, skipped_count, failed_count FROM tg_broadcasts "
            "WHERE broadcast_type = ?", (announce.BROADCAST_TYPE,)).fetchall()


def _ledger_row_on(db: Database, broadcast_type: str, day: str) -> None:
    with sqlite3.connect(db.path) as conn:
        conn.execute(
            "INSERT INTO tg_broadcasts (event_id, broadcast_type, body_hash, sent_count, "
            "skipped_count, failed_count, fired_at) VALUES (?, ?, 'deadbeef', 3, 0, 0, ?)",
            (f"{broadcast_type}:{day}:deadbeef", broadcast_type, f"{day}T10:00:00+00:00"))


def test_the_dry_run_is_the_default_and_prints_its_line(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _cohort(tmp_db)
    _at(monkeypatch, SEND_AT)
    assert _run(capsys, "--db", tmp_db.path) == (0, DRY_LINE)
    assert _run(capsys, "--dry-run", "--db", tmp_db.path) == (0, DRY_LINE)
    assert _ledger(tmp_db) == []


def test_the_sent_text_equals_the_constant(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import re

    _cohort(tmp_db)
    bot = _live(monkeypatch)
    code, out = _run(capsys, "--send", "--db", tmp_db.path)
    assert code == 0 and re.match(SENT_RE, out), out
    assert {s["chat_id"] for s in bot.sends} == PICKED
    assert all(s["text"] == announce.TEXT for s in bot.sends)
    assert all(s["entities"] == announce.entities() and s["parse_mode"] is None
               for s in bot.sends)
    ((event_id, *counts),) = _ledger(tmp_db)
    assert out.endswith(f"event_id={event_id}") and counts == [3, 0, 0]


def test_the_once_only_guard_holds_across_days(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _cohort(tmp_db)
    bot = _live(monkeypatch)
    # A send on another day: its event_id is not today's, so the seam's same-day guard misses it.
    _ledger_row_on(tmp_db, announce.BROADCAST_TYPE, "2026-12-01")
    assert _run(capsys, "--send", "--db", tmp_db.path) == (1, "ANNOUNCE_ALREADY_SENT")
    assert _run(capsys, "--db", tmp_db.path) == (1, "ANNOUNCE_ALREADY_SENT")
    assert bot.sends == []


def test_a_second_send_is_refused(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _cohort(tmp_db)
    bot = _live(monkeypatch)
    assert _run(capsys, "--send", "--db", tmp_db.path)[0] == 0
    sent = len(bot.sends)
    _at(monkeypatch, SEND_AT + 2 * DAY)
    assert _run(capsys, "--send", "--db", tmp_db.path) == (1, "ANNOUNCE_ALREADY_SENT")
    assert len(bot.sends) == sent and len(_ledger(tmp_db)) == 1


def test_already_sent_keys_on_its_own_type_only(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _cohort(tmp_db)
    _at(monkeypatch, SEND_AT)
    _ledger_row_on(tmp_db, "daily_digest_2026-12-01", "2026-12-01")
    assert _run(capsys, "--db", tmp_db.path) == (0, DRY_LINE)


def test_an_unreadable_db_is_indeterminate_and_never_created(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    missing = tmp_path / "absent.db"
    for argv in (("--db", str(missing)), ("--send", "--db", str(missing))):
        code, out = _run(capsys, *argv)
        assert code == 3 and out.startswith("ANNOUNCE_INDETERMINATE: ") and "\n" not in out
    assert not missing.exists()


def test_a_db_without_the_bot_tables_is_indeterminate(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    empty = tmp_path / "empty.db"
    sqlite3.connect(empty).close()
    code, out = _run(capsys, "--db", str(empty))
    assert code == 3 and out.startswith("ANNOUNCE_INDETERMINATE: ") and "subscribers" in out


def test_no_token_is_indeterminate_and_records_nothing(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _cohort(tmp_db)
    _at(monkeypatch, SEND_AT)
    for var in ("PUBLIC_BOT_TOKEN", "ALGOVAULT_BOT_TOKEN", "TELEGRAM_BOT_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    code, out = _run(capsys, "--send", "--db", tmp_db.path)
    assert code == 3 and out.startswith("ANNOUNCE_INDETERMINATE: ") and _ledger(tmp_db) == []


def test_a_send_at_the_t4_cut_off_is_refused(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _cohort(tmp_db)
    cut = datetime(2026, 12, 27, 8, 15, 4, tzinfo=timezone.utc)
    bot = _live(monkeypatch, when=cut)
    code, out = _run(capsys, "--send", "--db", tmp_db.path)
    assert code == 3 and out.startswith("ANNOUNCE_INDETERMINATE: ") and "2026-12-27T08:15:04Z" in out
    assert bot.sends == [] and _ledger(tmp_db) == []
    _at(monkeypatch, cut - SECOND)
    assert _run(capsys, "--send", "--db", tmp_db.path)[0] == 0 and bot.sends


def test_a_send_the_ledger_did_not_record_is_indeterminate(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _cohort(tmp_db)
    _live(monkeypatch)
    monkeypatch.setattr(broadcast, "_record_broadcast", lambda *a, **k: None)
    code, out = _run(capsys, "--send", "--db", tmp_db.path)
    assert code == 3 and out.startswith("ANNOUNCE_INDETERMINATE: ") and "sent=3" in out


# ── the text's claims, replayed on the code that serves them (2.2: on the host, no pytest) ──────

CLAIMS: Final = ("/check BTC long", "/watch 4h eth", "/regime sol", "/scan top 10", "/watch btc")


def _watch_ask() -> tuple[str, Any]:
    """`/watch btc` through the REAL dispatch and registration, on a throwaway DB."""
    from tests.test_forgiving_commands import _Chat

    with tempfile.TemporaryDirectory() as tmp:
        chat = _Chat(Database(os.path.join(tmp, "claims.db")))
        chat.say("/watch btc")
    ((text, markup),) = chat.sent
    return text, markup


def read_claims(coins: frozenset[str] | None) -> list[tuple[str, bool, str]]:
    """Each claim line → (line, held, what the code read). `coins`: the coin list the typed
    commands read against (None: no list, coin shapes)."""
    from tests.test_forgiving_commands import _callbacks, coin_list

    out: list[tuple[str, bool, str]] = []
    d = check.parse_line(["BTC", "long"], (), frozenset() if coins is None else coins)
    out.append((CLAIMS[0], (d.coin, d.side) == ("BTC", "long"), f"coin={d.coin} side={d.side}"))
    with coin_list(coins):
        w = handlers.read_watch(["4h", "eth"])
        out.append((CLAIMS[1], (w.coins, w.tfs) == (["ETH"], ["4h"]), f"coins={w.coins} tfs={w.tfs}"))
        coin, tf, _ = handlers.read_coin_tf_exchange(grammar.REGIME, ["sol"])
        out.append((CLAIMS[2], (coin, tf) == ("SOL", grammar.DEFAULT_TIMEFRAME),
                    f"coin={coin} timeframe={tf} default={grammar.DEFAULT_TIMEFRAME}"))
        count = handlers._parse_scan_args(["top", "10"])[0]
        out.append((CLAIMS[3], count == 10, f"count={count}"))
        text, markup = _watch_ask()
    buttons = _callbacks(markup)
    want = _callbacks(keyboards.tf_grid_kb("wz", push_only=True))
    out.append((CLAIMS[4], text == "📈 BTC — pick a timeframe:" and bool(buttons) and buttons == want,
                f"reply={text!r} buttons={len(buttons)}"))
    return out


def test_every_claim_of_the_text_reads_on_the_code() -> None:
    from tests.test_forgiving_commands import COINS

    for coins in (COINS, None):
        got = read_claims(coins)
        assert [line for line, _, _ in got] == list(CLAIMS)
        assert all(held for _, held, _ in got), got


def main() -> int:
    """Print one line per claim (with the coin list and without it) and the verdict. PASS: every
    claim held both ways; FAIL: any did not; INDETERMINATE: the replay raised or read no claim."""
    from tests.test_forgiving_commands import COINS

    rows: list[tuple[str, str, bool, str]] = []
    try:
        for label, coins in (("list", COINS), ("none", None)):
            rows += [(label, line, held, what) for line, held, what in read_claims(coins)]
    except Exception as e:  # noqa: BLE001 — a replay that cannot run verified nothing
        print(f"ANNOUNCE_CLAIMS_ERROR {type(e).__name__}: {e}")
        print("ANNOUNCE_CLAIMS_VERDICT=INDETERMINATE")
        return 3
    for label, line, held, what in rows:
        print(f"ANNOUNCE_CLAIM coins={label} {'PASS' if held else 'FAIL'} {line!r}: {what}")
    if len(rows) != 2 * len(CLAIMS):
        print("ANNOUNCE_CLAIMS_VERDICT=INDETERMINATE")
        return 3
    ok = all(held for _, _, held, _ in rows)
    print(f"ANNOUNCE_CLAIMS_VERDICT={'PASS' if ok else 'FAIL'}")
    return 0 if ok else 1


def test_the_claims_token_is_two_way(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main() == 0 and "ANNOUNCE_CLAIMS_VERDICT=PASS" in capsys.readouterr().out
    with monkeypatch.context() as m:
        m.setattr(handlers, "_parse_scan_args", lambda args: (20, "15m", "BINANCE", None))
        assert main() == 1
        out = capsys.readouterr().out
        assert "ANNOUNCE_CLAIMS_VERDICT=FAIL" in out and "FAIL '/scan top 10'" in out
    with monkeypatch.context() as m:
        m.setattr(handlers, "read_watch", lambda *a, **k: 1 / 0)
        assert main() == 3 and "ANNOUNCE_CLAIMS_VERDICT=INDETERMINATE" in capsys.readouterr().out


if __name__ == "__main__":
    sys.exit(main())
