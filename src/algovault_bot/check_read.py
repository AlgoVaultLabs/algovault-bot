"""Read-only auditor for the 60-day `/check` read — TG-CHECK-READ-W1 CH1 (arc ARC-TG-CHECK, T4).

The pre-registration (vault `audits/TG-CHECK-60D-preregistration.md`) fixes two arms of new
private chats, before and after `/check` shipped, and asks how many of each blocked the bot within
their first 7 days. This module COUNTS what it measures, and nothing else: the intervals and the
decision live in the owed read `owed-read-tg-check-60d.py` (signal-MCP repo, run on signal-1), so
the rule exists in one place. The arms, windows and edges below are the pre-registration's own
text and SQL, verbatim: B_START is written as a literal, `T3_DEPLOY_AT` is the one bound passed in,
and A_END, B_clean and READ_AT are its `+ 53`, `- 7` and `+ 60` days.

READ-ONLY, structurally (as `block_audit`, whose helpers it reuses):
  * Run as root, it drops to `state.db`'s owner BEFORE SQLite opens the file.
  * SQLite opened `file:…?mode=ro` with `PRAGMA query_only = ON`, inside one read transaction.
    `Database(...)` is never constructed — its `_init_schema` writes.

CLI:
  python -B -m algovault_bot.check_read --mode read|instrument|first-answer --t3-deploy-at <ISO>
                                        [--db PATH]

Modes:
  read          the counts the pre-registration's §6 needs and its "Always reported" list. Run by
                the 60-day read at READ_AT only. Before READ_AT on this module's own clock (no flag
                or env moves it) it prints `CHECK_READ_REASON=not_due read_at=<ISO>` and
                INDETERMINATE, exits 3 and opens no store: an ad-hoc call cannot look early.
                READ_AT is the later of the registered one and the bound + 60 d.
  instrument    booleans only: the store opens, the three tables and every column the read's SQL
                reads are there, T3_DEPLOY_AT is at or after B_START. Reads no row.
  first-answer  one boolean: does any `check` row (a delivered `/check` answer) exist since
                T3_DEPLOY_AT, from any chat.

Output: `KEY=value` lines (counts or booleans, never a chat and never a row), then the token, last:
  CHECK_READ_VERDICT=PASS            exit 0   counted
  CHECK_READ_VERDICT=FAIL            exit 1   the store opened and a table or column the
                                              pre-registration's SQL reads is missing
  CHECK_READ_VERDICT=INDETERMINATE   exit 3   anything unread: no store, a bound it cannot parse
                                              or that precedes B_START, a bad argument, any error
FAIL and INDETERMINATE print `CHECK_READ_REASON=<reason>` before the token and no count.
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone
from typing import Callable, Final, NoReturn, Sequence

from . import block_audit
from .db import DEFAULT_DB_PATH
from .dispatch_audit import drop_privileges_to_owner, open_read_only

__all__ = ["B_START", "EXIT_CODE", "main", "open_read_only"]

TOKEN: Final = "CHECK_READ_VERDICT="
EXIT_CODE: Final[dict[str, int]] = {"PASS": 0, "FAIL": 1, "INDETERMINATE": 3}
MODES: Final = ("read", "instrument", "first-answer")

# Prereg §0: T2's deploy_at, in the bot's stamp form. Every bound below is compared through
# julianday(), because the ledgers hold two stamp forms (prereg P6).
B_START: Final = "2026-12-20 08:15:04"
B_START_ISO: Final = "2026-12-20T08:15:04Z"

# Prereg §0: READ_AT = T3_DEPLOY_AT + 60 d. T3 was recorded 2026-12-20T11:47:49Z, so the registered
# READ_AT is pinned here as well: no `--t3-deploy-at` brings read mode earlier than it.
READ_AT: Final = "2027-02-18 11:47:49"
READ_DAYS: Final = 60
# The module's clock seam. Tests replace it; nothing on the command line or in the env does.
_clock: Callable[[], float] = time.time

# What the pre-registration's SQL (and block_audit's, which it names) reads. A store without one
# of these cannot be read as registered: FAIL, never a zero.
REQUIRED_COLUMNS: Final[dict[str, tuple[str, ...]]] = {
    "subscribers": ("chat_id", "created_at", "bot_blocked_at"),
    "chat_member_events": ("chat_id", "event", "event_at"),
    "alerts_fired": ("chat_id", "source", "fired_at"),
}

# ── prereg §3, verbatim ──────────────────────────────────────────────────────────────────────
ARM_B: Final = (
    "s.chat_id > 0 AND julianday(s.created_at) >= julianday('2026-12-20 08:15:04')"
    " AND julianday(s.created_at) <  julianday(:t3_deploy_at)"
)
ARM_A: Final = (
    "s.chat_id > 0 AND julianday(s.created_at) >= julianday(:t3_deploy_at)"
    " AND julianday(s.created_at) <= julianday(:t3_deploy_at) + 53"
)
B_CLEAN: Final = "(" + ARM_B + ") AND julianday(s.created_at) < julianday(:t3_deploy_at) - 7"

# ── prereg §4 ────────────────────────────────────────────────────────────────────────────────
# M1: at least one `blocked` row with event_at in [created_at, created_at + 7 d]. A later
# `unblocked` row is never read, so it cannot undo the block.
M1_HIT: Final = (
    "EXISTS (SELECT 1 FROM chat_member_events e WHERE e.chat_id = s.chat_id"
    " AND e.event = 'blocked'"
    " AND julianday(e.event_at) >= julianday(s.created_at)"
    " AND julianday(e.event_at) <= julianday(s.created_at) + 7)"
)
# M2: at least one `alerts_fired` row `source = 'check'` with fired_at in [created_at, + 7 d].
M2_HIT: Final = (
    "EXISTS (SELECT 1 FROM alerts_fired f WHERE f.chat_id = s.chat_id"
    " AND f.source = 'check'"
    " AND julianday(f.fired_at) >= julianday(s.created_at)"
    " AND julianday(f.fired_at) <= julianday(s.created_at) + 7)"
)


def _arm_counts(where: str) -> str:
    return (
        "SELECT COUNT(*), COALESCE(SUM(" + M1_HIT + "), 0), COALESCE(SUM(" + M2_HIT + "), 0)"
        " FROM subscribers s WHERE " + where
    )


def _max_day(where: str) -> str:
    return (
        "SELECT COALESCE(MAX(n), 0) FROM (SELECT COUNT(*) AS n FROM subscribers s WHERE "
        + where + " GROUP BY date(s.created_at))"
    )


# M2_DARK (prereg §4) and "a `check` row before T3_DEPLOY_AT is an instrument fault": any chat.
CHECK_ROWS_SPLIT: Final = (
    "SELECT COALESCE(SUM(julianday(fired_at) >= julianday(:t3_deploy_at)), 0),"
    " COALESCE(SUM(julianday(fired_at) <  julianday(:t3_deploy_at)), 0),"
    " COALESCE(SUM(julianday(fired_at) IS NULL), 0)"
    " FROM alerts_fired WHERE source = 'check'"
)
CHECK_ROW_SINCE_T3: Final = (
    "SELECT EXISTS (SELECT 1 FROM alerts_fired WHERE source = 'check'"
    " AND julianday(fired_at) >= julianday(:t3_deploy_at))"
)
# INSTRUMENT_DARK (a), prereg §6 rule 2: a `blocked` row from any private chat in
# [B_START, READ_AT), READ_AT = T3_DEPLOY_AT + 60 d.
DARK_A: Final = (
    "SELECT COALESCE(SUM(julianday(event_at) >= julianday('2026-12-20 08:15:04')"
    " AND julianday(event_at) < julianday(:t3_deploy_at) + 60), 0),"
    " COALESCE(SUM(julianday(event_at) IS NULL), 0)"
    " FROM chat_member_events WHERE chat_id > 0 AND event = 'blocked'"
)
# Prereg §3 coverage: a chat whose start does not parse enters no arm; it is counted, never filled.
CREATED_AT_UNPARSED: Final = (
    "SELECT COUNT(*) FROM subscribers s WHERE s.chat_id > 0 AND julianday(s.created_at) IS NULL"
)

ECHO_KEYS: Final = ("mode", "b_start", "t3_deploy_at")
READ_KEYS: Final = ECHO_KEYS + (
    "n_B", "k_B", "n_A", "k_A", "n_B_clean", "k_B_clean", "m2_k_A",
    "check_rows_since_t3", "check_rows_before_t3", "blocked_private_in_read_span",
    "detected_new", "detected_new_with_moment", "max_day_n_B", "max_day_n_A",
    "created_at_unparsed", "blocked_event_at_unparsed", "check_fired_at_unparsed",
)


class Unreadable(Exception):
    """Input this auditor was handed and could not read. Always INDETERMINATE."""


class SchemaMissing(Exception):
    """The store opened and lacks a table or column the registered SQL reads. Always FAIL."""


class NotDue(Exception):
    """Read mode before READ_AT. Always INDETERMINATE, and raised before the store is touched."""


def _read_at(t3: str) -> datetime:
    """The later of the registered READ_AT and the bound + 60 d (both in the bot's UTC form)."""
    def utc(bot_form: str) -> datetime:
        return datetime.strptime(bot_form, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    return max(utc(READ_AT), utc(t3) + timedelta(days=READ_DAYS))


def _t3(value: str) -> tuple[str, str]:
    """-> (bot form, ISO `Z` form). Refuses anything before B_START: the arms would be empty."""
    bot = block_audit.normalize_since(value)          # raises block_audit.Unreadable
    if bot < B_START:                                  # both in the fixed 19-char UTC form
        raise Unreadable(f"t3_before_b_start {bot}")
    return bot, bot.replace(" ", "T") + "Z"


def _schema(conn: sqlite3.Connection) -> None:
    for table, columns in REQUIRED_COLUMNS.items():
        present = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        if not present:
            raise SchemaMissing(f"schema_missing table {table}")
        missing = [c for c in columns if c not in present]
        if missing:
            raise SchemaMissing(f"schema_missing column {table}.{','.join(missing)}")


def _count(value: object, key: str) -> int:
    if type(value) is not int or value < 0:
        raise Unreadable(f"block_audit_{key}_not_a_count")
    return value


def _bool(value: object) -> str:
    return "true" if value else "false"


def _read(conn: sqlite3.Connection, t3: str) -> dict[str, int]:
    p = {"t3_deploy_at": t3}
    n_b, k_b, _ = conn.execute(_arm_counts(ARM_B), p).fetchone()
    n_a, k_a, m2_k_a = conn.execute(_arm_counts(ARM_A), p).fetchone()
    n_c, k_c, _ = conn.execute(_arm_counts(B_CLEAN), p).fetchone()
    since, before, fired_unparsed = conn.execute(CHECK_ROWS_SPLIT, p).fetchone()
    dark_a, event_unparsed = conn.execute(DARK_A, p).fetchone()
    return {
        "n_B": n_b, "k_B": k_b, "n_A": n_a, "k_A": k_a, "n_B_clean": n_c, "k_B_clean": k_c,
        "m2_k_A": m2_k_a,
        "check_rows_since_t3": since, "check_rows_before_t3": before,
        "blocked_private_in_read_span": dark_a,
        "max_day_n_B": conn.execute(_max_day(ARM_B), p).fetchone()[0],
        "max_day_n_A": conn.execute(_max_day(ARM_A), p).fetchone()[0],
        "created_at_unparsed": conn.execute(CREATED_AT_UNPARSED).fetchone()[0],
        "blocked_event_at_unparsed": event_unparsed,
        "check_fired_at_unparsed": fired_unparsed,
    }


def audit(db_path: str, mode: str, t3_value: str) -> list[tuple[str, str]]:
    """-> the KEY=value pairs for `mode`, in print order. Raises on anything unread."""
    if mode not in MODES:
        raise Unreadable(f"mode_unknown {mode!r}")
    t3, t3_iso = _t3(t3_value)
    if mode == "read":
        read_at = _read_at(t3)
        if _clock() < read_at.timestamp():
            raise NotDue("not_due read_at=" + read_at.strftime("%Y-%m-%dT%H:%M:%SZ"))
    drop_privileges_to_owner(db_path)
    conn = open_read_only(db_path)
    try:
        conn.execute("BEGIN")
        try:
            _schema(conn)
            if mode == "instrument":
                body = [("store_readable", "true")]
                body += [("table_" + t, "true") for t in REQUIRED_COLUMNS]
                body += [("columns_present", "true"),
                         ("t3_at_or_after_b_start", _bool(t3 >= B_START))]
            elif mode == "first-answer":
                row = conn.execute(CHECK_ROW_SINCE_T3, {"t3_deploy_at": t3}).fetchone()
                body = [("check_row_since_t3", _bool(row[0]))]
            else:
                counts = _read(conn, t3)
        finally:
            conn.execute("COMMIT")
    finally:
        conn.close()
    if mode == "read":
        # INSTRUMENT_DARK (b): block_audit's own count since B_START — prereg §6 names it.
        detected = block_audit.audit(db_path, B_START)
        for key in ("detected_new", "detected_new_with_moment"):
            counts[key] = _count(detected[key], key)
        body = [(k, str(int(counts[k]))) for k in READ_KEYS if k not in ECHO_KEYS]
    return [("mode", mode), ("b_start", B_START_ISO), ("t3_deploy_at", t3_iso)] + body


def _refuse(word: str, reason: str) -> int:
    print("CHECK_READ_REASON=" + " ".join(reason.split())[:300])
    print(TOKEN + word, flush=True)
    return EXIT_CODE[word]


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise Unreadable(f"usage {message}")


def main(argv: Sequence[str] | None = None) -> int:
    try:
        parser = _Parser(prog="python -B -m algovault_bot.check_read", add_help=False)
        parser.add_argument("--mode", required=True)
        parser.add_argument("--t3-deploy-at", required=True)
        parser.add_argument("--db", default=DEFAULT_DB_PATH)
        args = parser.parse_args(argv)
        pairs = audit(args.db, args.mode, args.t3_deploy_at)
    except SchemaMissing as e:
        return _refuse("FAIL", str(e))
    except (NotDue, Unreadable, block_audit.Unreadable) as e:
        return _refuse("INDETERMINATE", str(e))
    except Exception as e:  # noqa: BLE001 — anything unread is INDETERMINATE, never a missing token
        return _refuse("INDETERMINATE", f"crash {type(e).__name__}: {e}")
    print("\n".join(f"{k}={v}" for k, v in pairs))
    print(TOKEN + "PASS", flush=True)
    return EXIT_CODE["PASS"]


if __name__ == "__main__":
    sys.exit(main())
