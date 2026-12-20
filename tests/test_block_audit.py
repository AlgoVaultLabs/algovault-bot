"""TG-BLOCK-MOMENTS-W1 CH2 — `block_audit`, the read-only reader of `chat_member_events`.

It prints counts and one verdict token, never a chat: the owed read on signal-1 and arc T4 read
the record through it, so its output is the only shape the record leaves the bot's DB in. These
tests pin the counts on a fixture, that no fixture id or per-chat row reaches stdout, that it can
not write, and that anything it cannot read is INDETERMINATE (exit 3) with the token still last.

Fixture ids are under 8 digits; epochs, where any, are digit-grouped (`check-chat-id-literals.py`).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from algovault_bot import block_audit
from algovault_bot.db import HOURS_SINCE_START_BUCKETS, Database

SINCE = "2026-12-20T05:00:00Z"
TOKEN = "BLOCK_AUDIT_VERDICT="

# Distinctive ids, so "never in stdout" is a real check and not a coincidence of small numbers.
A, B, C, D, E, F, G = 731_901, 731_902, 731_903, 731_904, 731_905, 731_906, 731_907
UPDATE_BASE = 864_200


def _moment(
    db: Database, n: int, chat_id: int, event: str, event_at: str, **ctx: Any
) -> None:
    row: dict[str, Any] = {
        "last_delivery_kind": None, "last_delivery_at": None, "hours_since_start": None,
        "ever_configured": 0, "ever_walled": 0, "lifetime_delivered": 0,
    }
    row.update(ctx)
    assert db.record_chat_member_event(
        update_id=UPDATE_BASE + n, chat_id=chat_id, event=event,
        old_status="member" if event == "blocked" else "kicked",
        new_status="kicked" if event == "blocked" else "member",
        event_at=event_at, **row,
    )


def _subscriber(db: Database, chat_id: int, created_at: str, blocked_at: str | None) -> None:
    db.upsert_subscriber(chat_id, "u", "en")
    with db._cursor() as cur:
        cur.execute(
            "UPDATE subscribers SET created_at = ?, bot_blocked_at = ? WHERE chat_id = ?",
            (created_at, blocked_at, chat_id),
        )


def _seed(db: Database) -> None:
    # before the bound: never counted
    _moment(db, 1, A, "blocked", "2026-12-20 04:59:59", hours_since_start=0.5)
    # blocked, never configured, walled, a delivery 23 h before, 0.5 h after starting
    _moment(db, 2, B, "blocked", "2026-12-20 06:00:00", ever_walled=1, hours_since_start=0.5,
            last_delivery_kind="alert:call:scan", last_delivery_at="2026-12-19 07:00:00")
    # blocked, configured, its last delivery 25 h before, 30 h after starting
    _moment(db, 3, C, "blocked", "2026-12-20 08:00:00", ever_configured=1, hours_since_start=30.0,
            last_delivery_kind="alert:call:watch", last_delivery_at="2026-12-19 07:00:00")
    # blocked, never configured, no subscriber row at the moment
    _moment(db, 4, D, "blocked", "2026-12-20 09:00:00")
    # blocked, configured, a week and more after starting, delivery exactly 24 h before
    _moment(db, 5, E, "blocked", "2026-12-21 09:00:00", ever_configured=1, hours_since_start=200.0,
            last_delivery_kind="notice:wall_followup_3d", last_delivery_at="2026-12-20 09:00:00")
    # an unblock, and a block at 1 h exactly (the [1, 24) bucket)
    _moment(db, 6, C, "unblocked", "2026-12-20 10:00:00")
    _moment(db, 7, F, "blocked", "2026-12-20 11:00:00", hours_since_start=1.0)

    # detected_new: started AND detected blocked at or after the bound
    _subscriber(db, B, "2026-12-20 05:30:00", "2026-12-20T06:10:00+00:00")  # moment before → with
    _subscriber(db, F, "2026-12-20 10:00:00", "2026-12-20T10:30:00+00:00")  # moment AFTER → without
    _subscriber(db, G, "2026-12-20 05:10:00", "2026-12-20T07:00:00+00:00")  # no moment → without
    _subscriber(db, A, "2026-12-19 00:00:00", "2026-12-20T06:00:00+00:00")  # started before → out
    _subscriber(db, C, "2026-12-20 06:00:00", None)                          # not blocked → out


def _main(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, str]:
    rc = block_audit.main(list(args))
    return rc, capsys.readouterr().out


def _verdicts(out: str) -> list[str]:
    return re.findall(rf"^{TOKEN}([A-Z]+)$", out, re.M)


def test_counts_on_the_fixture(tmp_db: Database, capsys: pytest.CaptureFixture[str]) -> None:
    _seed(tmp_db)
    rc, out = _main(capsys, "--db", tmp_db.path, "--since", SINCE)
    assert rc == 0, out
    lines = out.rstrip("\n").split("\n")
    assert lines[-1] == "BLOCK_AUDIT_VERDICT=PASS"
    assert _verdicts(out) == ["PASS"]
    objects = [line for line in lines if line.startswith("{")]
    assert len(objects) == 1
    got = json.loads(objects[0])
    assert got == {
        "since": "2026-12-20 05:00:00",
        "blocked": 5,
        "unblocked": 1,
        "never_configured": 3,
        "walled": 1,
        "delivery_24h_before": 2,
        "hours_since_start": {"lt_1h": 1, "lt_24h": 1, "lt_168h": 1, "ge_168h": 1, "null": 1},
        "detected_new": 3,
        "detected_new_with_moment": 1,
    }
    assert tuple(got["hours_since_start"]) == HOURS_SINCE_START_BUCKETS


def test_detected_new_counts_private_chats_only(
    tmp_db: Database, capsys: pytest.CaptureFixture[str]
) -> None:
    """A group (negative chat id) is never reported by `my_chat_member` in a private chat, so it
    can never have a moment: counting it would let groups alone push the read toward FAIL."""
    GROUP = -731_908
    _subscriber(tmp_db, GROUP, "2026-12-20 05:30:00", "2026-12-20T06:10:00+00:00")
    _subscriber(tmp_db, B, "2026-12-20 05:30:00", "2026-12-20T06:10:00+00:00")
    rc, out = _main(capsys, "--db", tmp_db.path, "--since", SINCE)
    assert rc == 0, out
    got = json.loads(out.split("\n")[0])
    assert (got["detected_new"], got["detected_new_with_moment"]) == (1, 0)
    assert str(abs(GROUP)) not in out


def test_no_fixture_id_or_row_reaches_stdout(
    tmp_db: Database, capsys: pytest.CaptureFixture[str]
) -> None:
    _seed(tmp_db)
    _rc, out = _main(capsys, "--db", tmp_db.path, "--since", SINCE)
    for n in (A, B, C, D, E, F, G, *(UPDATE_BASE + i for i in range(1, 8))):
        assert str(n) not in out
    for kind in ("alert:call", "notice:", "kicked", "member"):
        assert kind not in out
    # the output is the JSON object and the token — nothing else to leak through
    assert len(out.rstrip("\n").split("\n")) == 2


def test_an_empty_record_is_an_honest_zero(
    tmp_db: Database, capsys: pytest.CaptureFixture[str]
) -> None:
    rc, out = _main(capsys, "--db", tmp_db.path, "--since", SINCE)
    assert rc == 0 and _verdicts(out) == ["PASS"]
    assert json.loads(out.split("\n")[0])["blocked"] == 0


def test_it_cannot_write(tmp_db: Database, capsys: pytest.CaptureFixture[str]) -> None:
    _seed(tmp_db)
    conn = block_audit.open_read_only(tmp_db.path)
    with pytest.raises(sqlite3.OperationalError):
        conn.execute("INSERT INTO scan_watches(chat_id) VALUES (1)")
    with pytest.raises(sqlite3.OperationalError):
        conn.execute("DELETE FROM chat_member_events")
    conn.close()
    before = hashlib.sha256(Path(tmp_db.path).read_bytes()).hexdigest()
    rc, _out = _main(capsys, "--db", tmp_db.path, "--since", SINCE)
    assert rc == 0
    assert hashlib.sha256(Path(tmp_db.path).read_bytes()).hexdigest() == before


def test_no_table_is_indeterminate_exit_3(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "old.db"
    sqlite3.connect(path).execute("CREATE TABLE subscribers (chat_id INTEGER)").connection.close()
    rc, out = _main(capsys, "--db", str(path), "--since", SINCE)
    assert rc == 3
    assert out.rstrip("\n").split("\n")[-1] == "BLOCK_AUDIT_VERDICT=INDETERMINATE"
    assert _verdicts(out) == ["INDETERMINATE"]
    assert "BLOCK_AUDIT_REASON=" in out
    assert not any(line.startswith("{") for line in out.split("\n"))


@pytest.mark.parametrize(
    "args",
    [
        ("--db", "/nonexistent/state.db", "--since", SINCE),
        ("--since", "yesterday"),
        ("--since", ""),
    ],
    ids=["missing-db", "unparseable-since", "empty-since"],
)
def test_anything_unreadable_is_indeterminate(
    tmp_db: Database, capsys: pytest.CaptureFixture[str], args: tuple[str, ...]
) -> None:
    if "--db" not in args:
        args = ("--db", tmp_db.path, *args)
    rc, out = _main(capsys, *args)
    assert rc == 3
    assert _verdicts(out) == ["INDETERMINATE"]
    assert out.rstrip("\n").split("\n")[-1] == "BLOCK_AUDIT_VERDICT=INDETERMINATE"


def test_the_module_runs_as_the_owed_read_runs_it(tmp_db: Database) -> None:
    """`python -B -m algovault_bot.block_audit` — the exact form the signal-1 read invokes."""
    _seed(tmp_db)
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    r = subprocess.run(
        [sys.executable, "-B", "-m", "algovault_bot.block_audit",
         "--db", tmp_db.path, "--since", SINCE],
        capture_output=True, text=True, env=env, timeout=60,
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert _verdicts(r.stdout) == ["PASS"]
    assert json.loads(r.stdout.split("\n")[0])["blocked"] == 5
