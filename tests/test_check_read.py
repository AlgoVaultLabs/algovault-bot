"""TG-CHECK-READ-W1 CH1 — `check_read`, the read-only auditor the 60-day `/check` read counts through.

The pre-registration (vault `audits/TG-CHECK-60D-preregistration.md`, §3, §4 and §6) fixes the arms,
the windows and their edges. This file pins each definition on a synthetic fixture, one test per
definition, every inclusive or exclusive edge one second either side. It also pins what the auditor
may print: `KEY=value` counts or booleans and one token, never a chat and never a row.

The clocks are the pre-registration's own. The data is synthetic. Fixture ids are under 8 digits
and epochs are digit-grouped (`check-chat-id-literals.py`).
"""
from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from algovault_bot import block_audit, check_read
from algovault_bot.db import Database

T3 = "2026-12-20T11:47:49Z"
TOKEN = "CHECK_READ_VERDICT="

# The pre-registration's clocks in the bot's stamp form, written out here and not imported, so a
# drifted constant in the module cannot agree with itself.
B_START = "2026-12-20 08:15:04"
B_START_MINUS_1 = "2026-12-20 08:15:03"
T3_BOT = "2026-12-20 11:47:49"
T3_MINUS_1 = "2026-12-20 11:47:48"
A_END = "2027-02-11 11:47:49"            # T3 + 53 d, inclusive
A_END_PLUS_1 = "2027-02-11 11:47:50"
CLEAN_EDGE = "2026-12-13 11:47:49"       # T3 - 7 d: B_clean is strictly before it
READ_AT = "2027-02-18 11:47:49"          # T3 + 60 d, exclusive

# Distinctive ids, so "never printed" is a real check rather than a coincidence of small numbers.
IDS = [742_100 + i for i in range(40)]
GROUP = -742_199
UPDATE_BASE = 953_400

READ_KEYS = (
    "mode", "b_start", "t3_deploy_at",
    "n_B", "k_B", "n_A", "k_A", "n_B_clean", "k_B_clean", "m2_k_A",
    "check_rows_since_t3", "check_rows_before_t3", "blocked_private_in_read_span",
    "detected_new", "detected_new_with_moment", "max_day_n_B", "max_day_n_A",
    "created_at_unparsed", "blocked_event_at_unparsed", "check_fired_at_unparsed",
)
INSTRUMENT_KEYS = (
    "mode", "b_start", "t3_deploy_at", "store_readable", "table_subscribers",
    "table_chat_member_events", "table_alerts_fired", "columns_present", "t3_at_or_after_b_start",
)
FIRST_ANSWER_KEYS = ("mode", "b_start", "t3_deploy_at", "check_row_since_t3")


# ── fixture helpers ─────────────────────────────────────────────────────────────────────────


def _sub(db: Database, chat_id: int, created_at: str, blocked_at: str | None = None) -> None:
    db.upsert_subscriber(chat_id, "u", "en")
    with db._cursor() as cur:
        cur.execute(
            "UPDATE subscribers SET created_at = ?, bot_blocked_at = ? WHERE chat_id = ?",
            (created_at, blocked_at, chat_id),
        )


_n = [0]


def _event(db: Database, chat_id: int, event_at: str, event: str = "blocked") -> None:
    _n[0] += 1
    assert db.record_chat_member_event(
        update_id=UPDATE_BASE + _n[0], chat_id=chat_id, event=event,
        old_status="member" if event == "blocked" else "kicked",
        new_status="kicked" if event == "blocked" else "member",
        event_at=event_at, last_delivery_kind=None, last_delivery_at=None,
        hours_since_start=None, ever_configured=0, ever_walled=0, lifetime_delivered=0,
    )


def _fired(db: Database, chat_id: int, fired_at: str, source: str = "check") -> None:
    with db._cursor() as cur:
        cur.execute(
            "INSERT INTO alerts_fired (chat_id, kind, fired_at, source) VALUES (?, 'call', ?, ?)",
            (chat_id, fired_at, source),
        )


def _epoch(bot_form: str) -> float:
    return datetime.strptime(bot_form, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp()


@pytest.fixture(autouse=True)
def _as_at_read_at(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every test reads as at READ_AT + 1 s unless it sets the module's clock itself: the counts
    below are the 60-day read's, which only runs then. The guard's own tests move the clock back."""
    monkeypatch.setattr(check_read, "_clock", lambda: _epoch(READ_AT) + 1)


def _run(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, str]:
    rc = check_read.main(list(args))
    return rc, capsys.readouterr().out


def _read(capsys: pytest.CaptureFixture[str], db: Database, mode: str = "read",
          t3: str = T3) -> dict[str, str]:
    rc, out = _run(capsys, "--mode", mode, "--t3-deploy-at", t3, "--db", db.path)
    assert rc == 0, out
    return _parse(out)


def _parse(out: str) -> dict[str, str]:
    lines = out.rstrip("\n").split("\n")
    assert lines[-1] == TOKEN + "PASS", out
    assert re.findall(rf"^{TOKEN}([A-Z]+)$", out, re.M) == ["PASS"]
    got = {}
    for line in lines[:-1]:
        key, sep, value = line.partition("=")
        assert sep and re.fullmatch(r"[a-zA-Z0-9_]+", key), line
        assert key not in got, "key printed twice: " + key
        got[key] = value
    return got


def _int(got: dict[str, str], key: str) -> int:
    return int(got[key])


# ── the arms (prereg §3, its SQL verbatim) ───────────────────────────────────────────────────


def test_arm_b_is_b_start_inclusive_to_t3_exclusive(tmp_db: Database, capsys) -> None:
    _sub(tmp_db, IDS[0], B_START_MINUS_1)     # before B_START: no arm
    _sub(tmp_db, IDS[1], B_START)             # B_START itself: B
    _sub(tmp_db, IDS[2], T3_MINUS_1)          # last second before T3: B
    _sub(tmp_db, IDS[3], T3_BOT)              # T3 itself: A, not B
    got = _read(capsys, tmp_db)
    assert (_int(got, "n_B"), _int(got, "n_A")) == (2, 1)


def test_arm_a_is_t3_inclusive_to_t3_plus_53_days_inclusive(tmp_db: Database, capsys) -> None:
    _sub(tmp_db, IDS[0], T3_BOT)
    _sub(tmp_db, IDS[1], A_END)               # T3 + 53 d exactly: A
    _sub(tmp_db, IDS[2], A_END_PLUS_1)        # one second later: a successor's chat
    got = _read(capsys, tmp_db)
    assert (_int(got, "n_B"), _int(got, "n_A")) == (0, 2)


def test_b_clean_is_empty_at_the_real_clocks(tmp_db: Database, capsys) -> None:
    """T3 - 7 d (2026-12-13T11:47:49Z) is before B_START: prereg §4 'empty if T3 deploys within
    7 d of B_START'. A chat started before T3 - 7 d belongs to no arm at all."""
    _sub(tmp_db, IDS[0], B_START)
    _sub(tmp_db, IDS[1], T3_MINUS_1)
    _sub(tmp_db, IDS[2], "2026-12-13 11:47:48")
    _event(tmp_db, IDS[0], "2026-12-21 00:00:00")
    got = _read(capsys, tmp_db)
    assert (_int(got, "n_B"), _int(got, "n_B_clean"), _int(got, "k_B_clean")) == (2, 0, 0)
    assert CLEAN_EDGE < B_START


def test_b_clean_edges_at_a_later_t3(tmp_db: Database, capsys, monkeypatch: pytest.MonkeyPatch) -> None:
    t3 = "2027-01-30T00:00:00Z"                        # T3 - 7 d = 2027-01-23 00:00:00
    monkeypatch.setattr(check_read, "_clock", lambda: _epoch("2027-03-31 00:00:00"))  # its READ_AT
    _sub(tmp_db, IDS[0], "2027-01-22 23:59:59")        # clean
    _sub(tmp_db, IDS[1], "2027-01-23 00:00:00")        # the edge: B, not clean
    _sub(tmp_db, IDS[2], "2027-01-29 23:59:59")        # B, not clean
    _event(tmp_db, IDS[0], "2027-01-23 01:00:00")
    _event(tmp_db, IDS[1], "2027-01-23 01:00:00")
    got = _read(capsys, tmp_db, t3=t3)
    assert (_int(got, "n_B"), _int(got, "n_B_clean"), _int(got, "k_B_clean")) == (3, 1, 1)
    assert _int(got, "k_B") == 2


def test_only_private_chats_enter_an_arm(tmp_db: Database, capsys) -> None:
    _sub(tmp_db, GROUP, T3_BOT)
    _event(tmp_db, GROUP, T3_BOT)
    _fired(tmp_db, GROUP, T3_BOT)
    _sub(tmp_db, IDS[0], T3_BOT)
    got = _read(capsys, tmp_db)
    assert (_int(got, "n_A"), _int(got, "k_A"), _int(got, "m2_k_A")) == (1, 0, 0)
    assert _int(got, "blocked_private_in_read_span") == 0


def test_every_stamp_form_is_compared_through_julianday(tmp_db: Database, capsys) -> None:
    """The ledgers hold two stamp forms (prereg P6); string order would put 'T' after ' '."""
    _sub(tmp_db, IDS[0], "2026-12-20T11:47:49+00:00")    # ISO-T, an offset: T3 itself → A
    _sub(tmp_db, IDS[1], "2026-12-20T19:47:48+08:00")    # = 11:47:48 UTC → B
    _event(tmp_db, IDS[0], "2026-12-27 11:47:49")        # exactly 7 d after its start
    got = _read(capsys, tmp_db)
    assert (_int(got, "n_B"), _int(got, "n_A"), _int(got, "k_A")) == (1, 1, 1)


def test_an_unparseable_start_enters_no_arm_and_is_counted(tmp_db: Database, capsys) -> None:
    _sub(tmp_db, IDS[0], "not a time")
    _sub(tmp_db, IDS[1], T3_BOT)
    _sub(tmp_db, GROUP, "not a time")                    # a group is not a private chat
    got = _read(capsys, tmp_db)
    assert (_int(got, "n_A"), _int(got, "created_at_unparsed")) == (1, 1)


# ── M1 (prereg §4): a reported block within 7 d of the chat's start ──────────────────────────


def test_m1_window_is_created_at_to_plus_7_days_both_inclusive(tmp_db: Database, capsys) -> None:
    start = "2026-12-21 10:00:00"
    for chat, event_at in ((IDS[0], start),                    # at the start: counted
                           (IDS[1], "2026-12-28 10:00:00"),    # exactly 7 d: counted
                           (IDS[2], "2026-12-28 10:00:01"),    # 7 d + 1 s: not
                           (IDS[3], "2026-12-21 09:59:59")):   # before its start: not
        _sub(tmp_db, chat, start)
        _event(tmp_db, chat, event_at)
    got = _read(capsys, tmp_db)
    assert (_int(got, "n_A"), _int(got, "k_A")) == (4, 2)


def test_m1_a_later_unblock_does_not_undo_a_block(tmp_db: Database, capsys) -> None:
    _sub(tmp_db, IDS[0], "2026-12-21 10:00:00")
    _event(tmp_db, IDS[0], "2026-12-22 10:00:00", "blocked")
    _event(tmp_db, IDS[0], "2026-12-22 11:00:00", "unblocked")
    _sub(tmp_db, IDS[1], "2026-12-21 10:00:00")
    _event(tmp_db, IDS[1], "2026-12-22 11:00:00", "unblocked")   # an unblock alone is no block
    got = _read(capsys, tmp_db)
    assert (_int(got, "n_A"), _int(got, "k_A")) == (2, 1)


def test_m1_counts_a_chat_once_however_many_blocks(tmp_db: Database, capsys) -> None:
    _sub(tmp_db, IDS[0], T3_MINUS_1)
    for at in ("2026-12-20 12:00:00", "2026-12-21 12:00:00", "2026-12-22 12:00:00"):
        _event(tmp_db, IDS[0], at)
    got = _read(capsys, tmp_db)
    assert (_int(got, "n_B"), _int(got, "k_B")) == (1, 1)


def test_m1_a_block_on_another_chat_is_not_this_chats(tmp_db: Database, capsys) -> None:
    _sub(tmp_db, IDS[0], T3_BOT)
    _sub(tmp_db, IDS[1], T3_BOT)
    _event(tmp_db, IDS[1], "2026-12-21 00:00:00")
    got = _read(capsys, tmp_db)
    assert (_int(got, "n_A"), _int(got, "k_A")) == (2, 1)


# ── M2 and its instrument (prereg §4, M2_DARK) ───────────────────────────────────────────────


def test_m2_counts_a_chats_with_a_check_row_within_7_days(tmp_db: Database, capsys) -> None:
    start = "2026-12-22 08:00:00"
    for chat, fired_at, source in ((IDS[0], start, "check"),                   # counted
                                   (IDS[1], "2026-12-29 08:00:00", "check"),   # +7 d: counted
                                   (IDS[2], "2026-12-29 08:00:01", "check"),   # +7 d +1 s: not
                                   (IDS[3], "2026-12-23 08:00:00", "scan"),    # not a check
                                   (IDS[4], "2026-12-22 07:59:59", "check")):  # before start
        _sub(tmp_db, chat, start)
        _fired(tmp_db, chat, fired_at, source)
    got = _read(capsys, tmp_db)
    assert (_int(got, "n_A"), _int(got, "m2_k_A")) == (5, 2)


def test_m2_is_an_a_arm_measure_only(tmp_db: Database, capsys) -> None:
    _sub(tmp_db, IDS[0], T3_MINUS_1)          # a B chat
    _fired(tmp_db, IDS[0], "2026-12-20 12:00:00")
    got = _read(capsys, tmp_db)
    assert (_int(got, "n_B"), _int(got, "m2_k_A")) == (1, 0)


def test_check_rows_split_at_t3_for_any_chat(tmp_db: Database, capsys) -> None:
    _fired(tmp_db, IDS[0], T3_BOT)            # at T3: since
    _fired(tmp_db, GROUP, "2026-12-25 00:00:00")
    _fired(tmp_db, IDS[1], T3_MINUS_1)        # before T3: an instrument fault, reported
    _fired(tmp_db, IDS[2], "2026-12-25 00:00:00", "watch")
    _fired(tmp_db, IDS[3], "garbled", "check")
    got = _read(capsys, tmp_db)
    assert (_int(got, "check_rows_since_t3"), _int(got, "check_rows_before_t3")) == (2, 1)
    assert _int(got, "check_fired_at_unparsed") == 1


# ── INSTRUMENT_DARK's two inputs (prereg §6 rule 2) ──────────────────────────────────────────


def test_dark_a_blocked_private_rows_in_b_start_to_read_at(tmp_db: Database, capsys) -> None:
    _event(tmp_db, IDS[0], B_START_MINUS_1)               # before B_START: not
    _event(tmp_db, IDS[1], B_START)                       # B_START: counted
    _event(tmp_db, IDS[2], "2027-02-18 11:47:48")         # last second before READ_AT: counted
    _event(tmp_db, IDS[3], READ_AT)                       # READ_AT: not (exclusive)
    _event(tmp_db, IDS[4], "2026-12-25 00:00:00", "unblocked")
    _event(tmp_db, GROUP, "2026-12-25 00:00:00")
    _event(tmp_db, IDS[5], "garbled")
    got = _read(capsys, tmp_db)
    assert _int(got, "blocked_private_in_read_span") == 2
    assert _int(got, "blocked_event_at_unparsed") == 1


def test_dark_a_reads_zero_on_an_empty_record(tmp_db: Database, capsys) -> None:
    """Branch (a)'s input: a dark handler leaves no blocked row at all."""
    _sub(tmp_db, IDS[0], T3_BOT, "2026-12-22T00:00:00+00:00")
    got = _read(capsys, tmp_db)
    assert _int(got, "blocked_private_in_read_span") == 0


def test_dark_b_is_block_audits_own_count_since_b_start(tmp_db: Database, capsys) -> None:
    """Branch (b)'s input: three chats started after B_START and detected blocked, none with a
    reported moment. The counts are block_audit's own (one derivation), read since B_START."""
    for chat in IDS[:2]:
        _sub(tmp_db, chat, "2026-12-21 00:00:00", "2026-12-22T00:00:00+00:00")
    _sub(tmp_db, IDS[2], B_START, "2026-12-22T00:00:00+00:00")           # B_START itself, before T3
    _sub(tmp_db, IDS[3], B_START_MINUS_1, "2026-12-22T00:00:00+00:00")   # started before: out
    got = _read(capsys, tmp_db)
    assert (_int(got, "detected_new"), _int(got, "detected_new_with_moment")) == (3, 0)
    _event(tmp_db, IDS[0], "2026-12-21 12:00:00")                         # a moment before detection
    got = _read(capsys, tmp_db)
    assert (_int(got, "detected_new"), _int(got, "detected_new_with_moment")) == (3, 1)
    direct = block_audit.audit(tmp_db.path, B_START)
    assert (direct["detected_new"], direct["detected_new_with_moment"]) == (3, 1)


# ── one-day shares (prereg §6 "Always reported") ─────────────────────────────────────────────


def test_largest_one_day_count_per_arm(tmp_db: Database, capsys) -> None:
    for chat, at in ((IDS[0], "2026-12-20 09:00:00"), (IDS[1], "2026-12-20 10:00:00"),
                     (IDS[2], "2026-12-21 23:59:59"), (IDS[3], "2026-12-22 00:00:00"),
                     (IDS[4], "2026-12-22 01:00:00"), (IDS[5], "2026-12-22 02:00:00"),
                     (IDS[6], "2026-12-20T23:30:00-01:00")):     # = 2026-12-21 00:30 UTC
        _sub(tmp_db, chat, at)
    got = _read(capsys, tmp_db)
    assert (_int(got, "n_B"), _int(got, "max_day_n_B")) == (2, 2)
    assert (_int(got, "n_A"), _int(got, "max_day_n_A")) == (5, 3)


def test_an_empty_store_is_an_honest_zero(tmp_db: Database, capsys) -> None:
    got = _read(capsys, tmp_db)
    assert set(got) == set(READ_KEYS)
    assert all(got[k] == "0" for k in READ_KEYS if k not in ("mode", "b_start", "t3_deploy_at"))


# ── what it prints ───────────────────────────────────────────────────────────────────────────


def _seed_everything(db: Database) -> None:
    for i, chat in enumerate(IDS[:20]):
        at = "2026-12-20 %02d:%02d:00" % (9 + i // 6, (i * 7) % 60)
        _sub(db, chat, at, "2026-12-23T00:00:00+00:00" if i % 3 == 0 else None)
        if i % 2:
            _event(db, chat, "2026-12-21 00:00:00")
        if i % 4 == 0:
            _fired(db, chat, "2026-12-21 00:00:00")
    _sub(db, GROUP, T3_BOT)


@pytest.mark.parametrize("mode", ["read", "instrument", "first-answer"])
def test_no_chat_id_or_row_is_ever_printed(tmp_db: Database, capsys, mode: str) -> None:
    _seed_everything(tmp_db)
    rc, out = _run(capsys, "--mode", mode, "--t3-deploy-at", T3, "--db", tmp_db.path)
    assert rc == 0, out
    for n in [*IDS, abs(GROUP), *(UPDATE_BASE + i for i in range(1, _n[0] + 1))]:
        assert str(n) not in out
    for line in out.rstrip("\n").split("\n"):
        assert re.fullmatch(r"[a-zA-Z0-9_]+=[A-Za-z0-9:_\-]*", line), line
    keys = [line.split("=", 1)[0] for line in out.rstrip("\n").split("\n")[:-1]]
    assert keys == list({"read": READ_KEYS, "instrument": INSTRUMENT_KEYS,
                         "first-answer": FIRST_ANSWER_KEYS}[mode])


@pytest.mark.parametrize("mode", ["instrument", "first-answer"])
def test_modes_before_read_at_print_booleans_never_a_count(tmp_db: Database, capsys, mode: str,
                                                           monkeypatch: pytest.MonkeyPatch) -> None:
    """Before READ_AT only these two modes run on production data (spec § Never before READ_AT)."""
    monkeypatch.setattr(check_read, "_clock", lambda: _epoch(T3_BOT) + 3600)
    _seed_everything(tmp_db)
    got = _read(capsys, tmp_db, mode=mode)
    for key, value in got.items():
        if key in ("mode", "b_start", "t3_deploy_at"):
            continue
        assert value in ("true", "false"), (key, value)
    assert not set(got) & {"n_A", "n_B", "k_A", "k_B", "m2_k_A", "detected_new"}


def test_instrument_mode_reads_no_row(tmp_db: Database, capsys) -> None:
    got = _read(capsys, tmp_db, mode="instrument")
    assert got == {"mode": "instrument", "b_start": "2026-12-20T08:15:04Z", "t3_deploy_at": T3,
                   "store_readable": "true", "table_subscribers": "true",
                   "table_chat_member_events": "true", "table_alerts_fired": "true",
                   "columns_present": "true", "t3_at_or_after_b_start": "true"}


def test_first_answer_is_one_boolean(tmp_db: Database, capsys) -> None:
    assert _read(capsys, tmp_db, mode="first-answer")["check_row_since_t3"] == "false"
    _fired(tmp_db, IDS[0], T3_MINUS_1)                         # before T3: not it
    _fired(tmp_db, IDS[1], "2026-12-21 00:00:00", "scan")      # not a check
    assert _read(capsys, tmp_db, mode="first-answer")["check_row_since_t3"] == "false"
    _fired(tmp_db, IDS[2], T3_BOT)                             # at T3: it
    assert _read(capsys, tmp_db, mode="first-answer")["check_row_since_t3"] == "true"


# ── read mode before READ_AT: not_due, on the module's own clock (review 1, F3) ─────────────

NOT_DUE = "CHECK_READ_REASON=not_due read_at=2027-02-18T11:47:49Z\n" + TOKEN + "INDETERMINATE\n"


def _no_store(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_a: object, **_k: object) -> None:
        raise AssertionError("the store was touched before READ_AT")
    monkeypatch.setattr(check_read, "drop_privileges_to_owner", refuse)
    monkeypatch.setattr(check_read, "open_read_only", refuse)
    monkeypatch.setattr(check_read.block_audit, "audit", refuse)


@pytest.mark.parametrize("before", [1, 3600, 59 * 86_400], ids=["1s", "1h", "59d"])
def test_read_mode_before_read_at_is_not_due_and_opens_no_store(
        tmp_db: Database, capsys, monkeypatch: pytest.MonkeyPatch, before: int) -> None:
    _seed_everything(tmp_db)
    monkeypatch.setattr(check_read, "_clock", lambda: _epoch(READ_AT) - before)
    _no_store(monkeypatch)
    rc, out = _run(capsys, "--mode", "read", "--t3-deploy-at", T3, "--db", tmp_db.path)
    assert (rc, out) == (3, NOT_DUE)


def test_read_mode_at_read_at_reads(tmp_db: Database, capsys, monkeypatch: pytest.MonkeyPatch) -> None:
    _seed_everything(tmp_db)
    monkeypatch.setattr(check_read, "_clock", lambda: _epoch(READ_AT))
    assert _read(capsys, tmp_db)["mode"] == "read"


def test_no_bound_brings_read_at_earlier(tmp_db: Database, capsys, monkeypatch: pytest.MonkeyPatch) -> None:
    """READ_AT is the later of the registered one and the bound + 60 d: the earliest bound the
    module accepts (B_START) still waits for the registered READ_AT, and a later bound waits longer."""
    monkeypatch.setattr(check_read, "_clock", lambda: _epoch(READ_AT) - 1)
    _no_store(monkeypatch)
    rc, out = _run(capsys, "--mode", "read", "--t3-deploy-at", "2026-12-20T08:15:04Z", "--db", tmp_db.path)
    assert (rc, out) == (3, NOT_DUE)
    monkeypatch.setattr(check_read, "_clock", lambda: _epoch(READ_AT) + 86_400)
    rc, out = _run(capsys, "--mode", "read", "--t3-deploy-at", "2026-12-22T00:00:00Z", "--db", tmp_db.path)
    assert (rc, out) == (3, "CHECK_READ_REASON=not_due read_at=2027-02-20T00:00:00Z\n"
                            + TOKEN + "INDETERMINATE\n")


@pytest.mark.parametrize("flag", [("--now", "2027-03-01T00:00:00Z"), ("--read-at", "2026-12-20T12:00:00Z")])
def test_no_flag_moves_the_clock(tmp_db: Database, capsys, monkeypatch: pytest.MonkeyPatch, flag) -> None:
    monkeypatch.setattr(check_read, "_clock", lambda: _epoch(READ_AT) - 1)
    _no_store(monkeypatch)
    rc, out = _run(capsys, "--mode", "read", "--t3-deploy-at", T3, "--db", tmp_db.path, *flag)
    assert (rc, _verdict(out)) == (3, "INDETERMINATE")
    assert not re.search(r"^(n_|k_|m2_|detected)", out, re.M)


@pytest.mark.skipif(time.time() >= _epoch(READ_AT), reason="the wall clock is past READ_AT")
def test_the_real_cli_on_the_wall_clock_is_not_due(tmp_db: Database) -> None:
    """`python -B -m` as an ad-hoc caller on signal-1 would run it today: no seam, no figure."""
    _seed_everything(tmp_db)
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    r = subprocess.run(
        [sys.executable, "-B", "-m", "algovault_bot.check_read", "--mode", "read",
         "--t3-deploy-at", T3, "--db", tmp_db.path],
        capture_output=True, text=True, env=env, timeout=60,
    )
    assert (r.returncode, r.stdout) == (3, NOT_DUE), r.stdout + r.stderr


def test_the_echo_is_the_bound_it_read(tmp_db: Database, capsys) -> None:
    got = _read(capsys, tmp_db, t3="2026-12-20T19:47:49+08:00")
    assert (got["b_start"], got["t3_deploy_at"]) == ("2026-12-20T08:15:04Z", T3)
    assert got["mode"] == "read"


# ── it cannot write; what it cannot read ─────────────────────────────────────────────────────


@pytest.mark.parametrize("mode", ["read", "instrument", "first-answer"])
def test_it_cannot_write(tmp_db: Database, capsys, mode: str) -> None:
    _seed_everything(tmp_db)
    before = hashlib.sha256(Path(tmp_db.path).read_bytes()).hexdigest()
    rc, out = _run(capsys, "--mode", mode, "--t3-deploy-at", T3, "--db", tmp_db.path)
    assert rc == 0, out
    assert hashlib.sha256(Path(tmp_db.path).read_bytes()).hexdigest() == before
    conn = check_read.open_read_only(tmp_db.path)
    with pytest.raises(sqlite3.OperationalError):
        conn.execute("DELETE FROM alerts_fired")
    conn.close()


def _verdict(out: str) -> str:
    tokens = re.findall(rf"^{TOKEN}([A-Z]+)$", out, re.M)
    assert len(tokens) == 1, out
    assert out.rstrip("\n").split("\n")[-1] == TOKEN + tokens[0]
    return tokens[0]


@pytest.mark.parametrize(
    "args",
    [
        ("--mode", "read", "--t3-deploy-at", T3, "--db", "/nonexistent/state.db"),
        ("--mode", "read", "--t3-deploy-at", "yesterday"),
        ("--mode", "read", "--t3-deploy-at", "2026-12-20T08:15:03Z"),     # before B_START
        ("--mode", "count-everything", "--t3-deploy-at", T3),
        ("--t3-deploy-at", T3),
        ("--mode", "read"),
    ],
    ids=["missing-db", "unparseable-t3", "t3-before-b-start", "unknown-mode", "no-mode", "no-t3"],
)
def test_anything_unreadable_is_indeterminate_exit_3(tmp_db: Database, capsys, args) -> None:
    if "--db" not in args:
        args = (*args, "--db", tmp_db.path)
    rc, out = _run(capsys, *args)
    assert (rc, _verdict(out)) == (3, "INDETERMINATE")
    assert "CHECK_READ_REASON=" in out
    assert not re.search(r"^(n_|k_|m2_|check_row)", out, re.M)


def _bare(tmp_path: Path, drop: tuple[str, str] | None = None, no_table: str | None = None) -> str:
    """A store with exactly the columns the prereg's SQL reads, less one."""
    tables = {
        "subscribers": ("chat_id", "created_at", "bot_blocked_at"),
        "chat_member_events": ("chat_id", "event", "event_at", "last_delivery_kind",
                               "last_delivery_at", "hours_since_start", "ever_configured",
                               "ever_walled", "lifetime_delivered"),
        "alerts_fired": ("chat_id", "source", "fired_at"),
    }
    path = tmp_path / "bare.db"
    conn = sqlite3.connect(path)
    for table, cols in tables.items():
        if table == no_table:
            continue
        cols = tuple(c for c in cols if (table, c) != drop)
        conn.execute("CREATE TABLE %s (%s)" % (table, ", ".join(cols)))
    conn.commit()
    conn.close()
    return str(path)


@pytest.mark.parametrize("mode", ["read", "instrument", "first-answer"])
@pytest.mark.parametrize(
    "missing",
    [("table", "alerts_fired"), ("column", ("alerts_fired", "source")),
     ("column", ("subscribers", "created_at")), ("column", ("chat_member_events", "event_at")),
     ("table", "chat_member_events")],
    ids=["no-alerts_fired", "no-source", "no-created_at", "no-event_at", "no-chat_member_events"],
)
def test_a_missing_table_or_column_is_fail_exit_1(tmp_path: Path, capsys, mode, missing) -> None:
    kind, what = missing
    db = _bare(tmp_path, no_table=what if kind == "table" else None,
               drop=what if kind == "column" else None)
    rc, out = _run(capsys, "--mode", mode, "--t3-deploy-at", T3, "--db", db)
    assert (rc, _verdict(out)) == (1, "FAIL"), out
    assert "CHECK_READ_REASON=schema_missing" in out


def test_the_bare_store_itself_reads(tmp_path: Path, capsys) -> None:
    """The FAIL above is the missing piece, not the bare store: whole, it reads PASS."""
    rc, out = _run(capsys, "--mode", "read", "--t3-deploy-at", T3, "--db", _bare(tmp_path))
    assert (rc, _verdict(out)) == (0, "PASS"), out


def test_the_module_runs_as_the_owed_read_runs_it(tmp_db: Database) -> None:
    """`python -B -m algovault_bot.check_read` — the exact form the signal-1 reads invoke."""
    _seed_everything(tmp_db)
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    r = subprocess.run(
        [sys.executable, "-B", "-m", "algovault_bot.check_read", "--mode", "first-answer",
         "--t3-deploy-at", T3, "--db", tmp_db.path],
        capture_output=True, text=True, env=env, timeout=60,
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert r.stdout.rstrip("\n").split("\n")[-1] == TOKEN + "PASS"
    assert "check_row_since_t3=true" in r.stdout        # _seed_everything fires checks on 12-21


def test_the_clocks_are_the_preregistrations() -> None:
    assert check_read.B_START == "2026-12-20 08:15:04"
    assert check_read.EXIT_CODE == {"PASS": 0, "FAIL": 1, "INDETERMINATE": 3}
