"""Read-only auditor of the moments Telegram reported — TG-BLOCK-MOMENTS-W1 CH2.

`chat_member_events` (written by `chat_member.py`) holds one row per block or unblock Telegram
reported in a private chat. This module is how that record leaves the bot's database: as COUNTS,
never as a chat. The owed read `tg-block-moment-first` (signal-MCP repo, run on signal-1 by the
owed-read runner) and arc T4's 60-day read both go through it.

READ-ONLY, structurally (as `dispatch_audit`, whose two helpers it reuses):
  * Run as root, it drops to `state.db`'s owner BEFORE SQLite opens the file.
  * SQLite opened `file:…?mode=ro` with `PRAGMA query_only = ON`, inside one read transaction.
    `Database(...)` is never constructed — its `_init_schema` writes.

CLI:
  python -B -m algovault_bot.block_audit --since <ISO-8601> [--db PATH]

Output, two lines:
  {"since": …, "blocked": …, "unblocked": …, "never_configured": …, "walled": …,
   "delivery_24h_before": …, "hours_since_start": {"lt_1h", "lt_24h", "lt_168h", "ge_168h",
   "null"}, "detected_new": …, "detected_new_with_moment": …}
  BLOCK_AUDIT_VERDICT=PASS                                                      exit 0
or, when anything could not be read (no DB, no table, a bound it cannot parse, any exception):
  BLOCK_AUDIT_REASON=<reason> <detail>
  BLOCK_AUDIT_VERDICT=INDETERMINATE                                             exit 3
The token is always the last line. A zero is a PASS: whether zero is bad is the reader's question.

The context counts come from `db.summarize_chat_member_events` — THE one derivation the operator
digest line reads too. `detected_new` is this auditor's own: PRIVATE chats (`chat_id > 0`, the
only population `chat_member_events` can hold — a group is never reported there) that STARTED at
or after the bound and that a later send then found blocked (`subscribers.bot_blocked_at`,
detection time) at or after it; `detected_new_with_moment` is those for which Telegram's own
report of the block is recorded at or before that detection. A detected block with no reported
moment is what a dark handler looks like. A deactivated account still counts: a failed send cannot
tell "deactivated" from "blocked", and Telegram reports no block for it, so it can only ever add to
`detected_new` without a moment.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from typing import Final, Sequence

from .db import DEFAULT_DB_PATH, summarize_chat_member_events
from .dispatch_audit import drop_privileges_to_owner, open_read_only

TOKEN: Final = "BLOCK_AUDIT_VERDICT="
EXIT_CODE: Final[dict[str, int]] = {"PASS": 0, "INDETERMINATE": 3}

_DETECTED_NEW_SQL: Final = (
    "SELECT COUNT(*),"
    " COALESCE(SUM(EXISTS (SELECT 1 FROM chat_member_events e"
    "   WHERE e.chat_id = s.chat_id AND e.event = 'blocked'"
    "   AND julianday(e.event_at) <= julianday(s.bot_blocked_at))), 0)"
    " FROM subscribers s"
    " WHERE s.chat_id > 0"
    " AND julianday(s.created_at) >= julianday(:since)"
    " AND s.bot_blocked_at IS NOT NULL"
    " AND julianday(s.bot_blocked_at) >= julianday(:since)"
)


class Unreadable(Exception):
    """Input this auditor was handed and could not read. Always INDETERMINATE."""


def normalize_since(value: str) -> str:
    """An ISO-8601 bound (`Z` or an offset; naive = UTC) in the bot's `YYYY-MM-DD HH:MM:SS` UTC."""
    try:
        moment = datetime.fromisoformat(value.strip())
    except ValueError as e:
        raise Unreadable(f"since_unparseable {value!r}") from e
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def audit(db_path: str, since: str) -> dict[str, object]:
    """Counts over the record at or after `since` (bot form). Raises on anything unreadable."""
    drop_privileges_to_owner(db_path)
    conn = open_read_only(db_path)
    try:
        conn.execute("BEGIN")
        try:
            has_table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'chat_member_events'"
            ).fetchone()
            if has_table is None:
                raise Unreadable("schema_missing chat_member_events")
            summary = summarize_chat_member_events(conn, since)
            detected = conn.execute(_DETECTED_NEW_SQL, {"since": since}).fetchone()
        finally:
            conn.execute("COMMIT")
    finally:
        conn.close()
    return {
        "since": since,
        "blocked": summary.blocked,
        "unblocked": summary.unblocked,
        "never_configured": summary.never_configured,
        "walled": summary.walled,
        "delivery_24h_before": summary.delivery_24h_before,
        "hours_since_start": dict(summary.hours_since_start),
        "detected_new": int(detected[0]),
        "detected_new_with_moment": int(detected[1]),
    }


def _indeterminate(reason: str) -> int:
    print("BLOCK_AUDIT_REASON=" + " ".join(reason.split())[:300])
    print(TOKEN + "INDETERMINATE", flush=True)
    return EXIT_CODE["INDETERMINATE"]


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:  # type: ignore[override]
        raise Unreadable(f"usage {message}")


def main(argv: Sequence[str] | None = None) -> int:
    try:
        parser = _Parser(prog="python -B -m algovault_bot.block_audit", add_help=False)
        parser.add_argument("--since", required=True)
        parser.add_argument("--db", default=DEFAULT_DB_PATH)
        args = parser.parse_args(argv)
        result = audit(args.db, normalize_since(args.since))
    except Unreadable as e:
        return _indeterminate(str(e))
    except Exception as e:  # noqa: BLE001 — anything unread is INDETERMINATE, never a missing token
        return _indeterminate(f"crash {type(e).__name__}: {e}")
    print(json.dumps(result, separators=(", ", ": ")))
    print(TOKEN + "PASS", flush=True)
    return EXIT_CODE["PASS"]


if __name__ == "__main__":
    sys.exit(main())
