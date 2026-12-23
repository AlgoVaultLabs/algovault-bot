"""TG-WATCH-DEDUP-W1 — the one approved message about fewer repeat alerts, to every reachable chat, once.

`scripts/announce-watch-repeats.py` holds the text and sends it through the broadcast seam to
today's cohort (every chat neither blocked nor paused — groups and new chats too). The audience and
the seam are covered in `test_announce.py`; here: the script's verdicts, and that what the text says
is what the code does.
"""
from __future__ import annotations

import importlib.util
import re
import sqlite3
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Final

from algovault_bot import alert_engine, broadcast
from algovault_bot.db import Database
from tests.test_announce import SEND_AT, TODAY, RecordingBot, _cohort, _ledger_row_on

if TYPE_CHECKING:  # pragma: no cover
    import pytest

_ROOT: Final = Path(__file__).resolve().parent.parent
_SPEC = importlib.util.spec_from_file_location(
    "announce_watch_repeats", _ROOT / "scripts" / "announce-watch-repeats.py")
assert _SPEC is not None and _SPEC.loader is not None
announce = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(announce)

DRY_LINE: Final = f"ANNOUNCE_DRY_RUN would_send={len(TODAY)}"


def _run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str]:
    code = announce.main(list(argv))
    return code, capsys.readouterr().out.strip()


def _live(monkeypatch: pytest.MonkeyPatch) -> RecordingBot:
    bot = RecordingBot()
    monkeypatch.setattr(broadcast, "Bot", lambda token: bot)
    monkeypatch.setenv("PUBLIC_BOT_TOKEN", "123:test")
    return bot


def _rows(db: Database) -> list[tuple[int, int, int]]:
    with sqlite3.connect(db.path) as conn:
        return conn.execute(
            "SELECT sent_count, skipped_count, failed_count FROM tg_broadcasts "
            "WHERE broadcast_type = ?", (announce.BROADCAST_TYPE,)).fetchall()


def test_the_dry_run_is_the_default_and_sends_nothing(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _cohort(tmp_db)
    bot = _live(monkeypatch)
    assert _run(capsys, "--db", tmp_db.path) == (0, DRY_LINE)
    assert _run(capsys, "--dry-run", "--db", tmp_db.path) == (0, DRY_LINE)
    assert bot.sends == [] and _rows(tmp_db) == []


def test_a_send_reaches_every_reachable_chat_once_with_the_text(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _cohort(tmp_db)
    bot = _live(monkeypatch)
    code, out = _run(capsys, "--send", "--db", tmp_db.path)
    n = len(TODAY)
    assert code == 0 and re.fullmatch(
        rf"ANNOUNCE_SENT sent={n} skipped=0 failed=0 event_id={announce.BROADCAST_TYPE}:\S+", out), out
    assert sorted(s["chat_id"] for s in bot.sends) == sorted(TODAY)
    assert {s["text"] for s in bot.sends} == {announce.TEXT}
    assert _rows(tmp_db) == [(n, 0, 0)]
    # Again: refused, and nobody hears it twice.
    assert _run(capsys, "--send", "--db", tmp_db.path) == (1, "ANNOUNCE_ALREADY_SENT")
    assert len(bot.sends) == n


def test_a_send_on_any_earlier_day_refuses(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _cohort(tmp_db)
    bot = _live(monkeypatch)
    _ledger_row_on(tmp_db, announce.BROADCAST_TYPE, f"{SEND_AT - timedelta(days=20):%Y-%m-%d}")
    assert _run(capsys, "--send", "--db", tmp_db.path) == (1, "ANNOUNCE_ALREADY_SENT")
    assert bot.sends == []


def test_nothing_verified_is_indeterminate(
    tmp_path: Path, tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str]
) -> None:
    missing, empty = tmp_path / "absent.db", tmp_path / "empty.db"
    sqlite3.connect(empty).close()
    for path in (missing, empty):
        code, out = _run(capsys, "--send", "--db", str(path))
        assert code == 3 and out.startswith("ANNOUNCE_INDETERMINATE: ") and "\n" not in out
    assert not missing.exists()
    # The bot's DB with nobody to reach: an empty cohort is not a send.
    assert _run(capsys, "--db", tmp_db.path)[0] == 3
    _cohort(tmp_db)
    for var in ("PUBLIC_BOT_TOKEN", "ALGOVAULT_BOT_TOKEN", "TELEGRAM_BOT_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    code, out = _run(capsys, "--send", "--db", tmp_db.path)
    assert code == 3 and "token" in out and _rows(tmp_db) == []


def test_a_send_the_ledger_did_not_record_is_indeterminate(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _cohort(tmp_db)
    _live(monkeypatch)
    monkeypatch.setattr(broadcast, "_record_broadcast", lambda *a, **k: None)
    code, out = _run(capsys, "--send", "--db", tmp_db.path)
    assert code == 3 and out.startswith("ANNOUNCE_INDETERMINATE: ") and f"sent={len(TODAY)}" in out


def test_the_text_says_what_the_rule_does() -> None:
    text = announce.TEXT
    move = re.search(r"moves (\d+) points or more, up or down", text)
    ex = re.search(r"after a BUY at (\d+)%, the next BUY alert comes at (\d+)% or higher, "
                   r"or (\d+)% or lower", text)
    assert move and int(move[1]) == alert_engine.REPEAT_CALL_CONFIDENCE_MOVE
    assert ex
    sent, high, low = (int(g) for g in ex.groups())
    row = alert_engine.WatchRow(
        chat_id=1, coin="BTC", timeframe="5m", exchange="BINANCE", alert_type="calls",
        regime_last_seen=None, last_verdict=None, last_verdict_streak=0,
        last_sent_call="BUY", last_sent_confidence=sent)
    repeat = alert_engine.is_repeat_call
    assert not repeat(row, "BUY", high) and not repeat(row, "BUY", low)
    assert repeat(row, "BUY", high - 1) and repeat(row, "BUY", low + 1)
    assert not repeat(row, "SELL", sent)


def test_the_commands_it_names_exist() -> None:
    src = (_ROOT / "src" / "algovault_bot" / "handlers.py").read_text(encoding="utf-8")
    named = re.findall(r"(?<!\S)/(\w+)", announce.TEXT)
    assert named == ["list", "stop"]
    assert all(f'CommandHandler("{c}"' in src for c in named)
