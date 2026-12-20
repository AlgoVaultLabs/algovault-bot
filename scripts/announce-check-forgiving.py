#!/usr/bin/env python3
"""TG-ANNOUNCE-W1 — tell Telegram users about /check and forgiving typing, ONCE.

One approved text (copy T6 §P6, Mr.1 "P6 A", 2026-12-20), sent through the broadcast seam every
broadcast uses, to the approved audience only: private chats, neither blocked nor paused, whose
`subscribers.created_at` is more than 7 days before the send. Group chats never.

    announce-check-forgiving.py [--dry-run]   count the audience; send nothing, write nothing
    announce-check-forgiving.py --send        send it once

Prints ONE verdict line. Callers gate on the token, never the exit code:
    ANNOUNCE_DRY_RUN would_send=<n> excluded_blocked=<n> excluded_paused=<n> excluded_group=<n>
        excluded_new=<n> excluded_unparsed=<n>                                       exit 0
    ANNOUNCE_SENT sent=<n> skipped=<n> failed=<n> event_id=<id>                      exit 0
    ANNOUNCE_ALREADY_SENT  (tg_broadcasts holds a row of this broadcast_type, any day)  exit 1
    ANNOUNCE_INDETERMINATE: <reason>                                                 exit 3

ONCE: the seam's own guard suppresses a re-fire of the same body on the SAME day only. This script
refuses on ANY row of its broadcast_type, on any day, before it reads the audience — and after a
send it reads its ledger row back, so a send the ledger did not record is never a clean SENT.

ONE TEXT: `TEXT` is the copy with its backticks removed; the backticked parts are `CODE_SPANS`,
sent as CODE entities (a tap copies them). Their offsets are measured with the same UTF-16 helper
the hint line uses (`handlers._utf16`); /check, /help and /stop stay plain text, so Telegram
detects them as commands itself. Nothing else is formatted.

T4 stays clean: every chat in T4's 60-day read is 7 days old or younger until SEND_BEFORE
(B_START 2026-12-20T08:15:04Z + 7 d), so a send before then reaches none of them. `--send` at or
after it refuses.

The dry run opens the DB read-only. The bot token (`PUBLIC_BOT_TOKEN`, the bot's env) is read only
by `--send` and never printed.
"""
from __future__ import annotations

import argparse
import logging
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Final

# Importable when run as a CLI from the deploy root.
_PKG_PARENT = Path(__file__).resolve().parent.parent / "src"
if _PKG_PARENT.is_dir() and str(_PKG_PARENT) not in sys.path:
    sys.path.insert(0, str(_PKG_PARENT))

from telegram import MessageEntity  # noqa: E402

from algovault_bot import broadcast, handlers  # noqa: E402
from algovault_bot.db import DEFAULT_DB_PATH  # noqa: E402
from algovault_bot.dispatch_audit import open_read_only  # noqa: E402

BROADCAST_TYPE: Final = "announce_check_forgiving"

#: Copy T6 §P6, verbatim, with its backticks removed.
TEXT: Final = (
    "🆕 Two upgrades to AlgoVault\n"
    "\n"
    "✅ /check — ask before you trade. Type /check BTC long and get GO, CAUTION or WAIT, with the "
    "numbers behind it: funding, liquidity, regime and the cheapest venue. Each answer counts as "
    "one alert.\n"
    "\n"
    "⌨️ Every command now reads you the way you type: any order, any case, extra words skipped. "
    "/watch 4h eth, /regime sol and /scan top 10 all work, and if something's missing I'll ask "
    "with buttons.\n"
    "\n"
    "/help lists everything · /stop pauses my messages, your watches stay."
)
#: The copy's backticked parts, in order: each is a CODE entity.
CODE_SPANS: Final = ("/check BTC long", "/watch 4h eth", "/regime sol", "/scan top 10")

#: P6 A: private chats, neither blocked nor paused, started more than 7 days before the send.
AUDIENCE: Final = broadcast.Audience(min_age_days=7)

#: T4's B_START + 7 d: from here on a send could reach a chat in T4's corpus.
SEND_BEFORE: Final = datetime(2026, 12, 27, 8, 15, 4, tzinfo=timezone.utc)

ALREADY_SENT: Final = "ANNOUNCE_ALREADY_SENT"
_BOT_TABLES: Final = ("subscribers", "tg_broadcasts")


class _Indeterminate(Exception):
    """Nothing could be verified; the message is the reason."""


def entities() -> list[MessageEntity]:
    """Each code span as a CODE entity, offsets and lengths in UTF-16 units, as Telegram counts."""
    return [
        MessageEntity(type=MessageEntity.CODE, offset=handlers._utf16(TEXT[:TEXT.index(span)]),
                      length=handlers._utf16(span))
        for span in CODE_SPANS
    ]


def _already_sent(db_path: str) -> bool:
    """True when tg_broadcasts holds any row of BROADCAST_TYPE, on any day. Read-only."""
    conn = open_read_only(db_path)
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        missing = [t for t in _BOT_TABLES if t not in tables]
        if missing:
            raise _Indeterminate(f"{db_path} is not the bot's state DB (no {', '.join(missing)})")
        row = conn.execute(
            "SELECT 1 FROM tg_broadcasts WHERE broadcast_type = ? LIMIT 1", (BROADCAST_TYPE,)
        ).fetchone()
        return row is not None
    finally:
        conn.close()


def _ledger_row(db_path: str, event_id: str) -> tuple[int, int, int] | None:
    conn = open_read_only(db_path)
    try:
        row = conn.execute(
            "SELECT sent_count, skipped_count, failed_count FROM tg_broadcasts "
            "WHERE event_id = ? AND broadcast_type = ?", (event_id, BROADCAST_TYPE),
        ).fetchone()
    finally:
        conn.close()
    return None if row is None else (int(row[0]), int(row[1]), int(row[2]))


def _dry_run(db_path: str) -> str:
    counts = broadcast.audience_breakdown(broadcast.audience_reasons(db_path, AUDIENCE))
    return f"ANNOUNCE_DRY_RUN would_send={counts[broadcast.AUDIENCE_PICK]} " + " ".join(
        f"excluded_{reason}={counts[reason]}" for reason in broadcast.EXCLUSION_REASONS)


def _send(db_path: str) -> tuple[str, int]:
    now = broadcast.utc_now()
    if now >= SEND_BEFORE:
        raise _Indeterminate(
            f"the send window closed at {SEND_BEFORE:%Y-%m-%dT%H:%M:%SZ} (T4's corpus turns 7 days "
            f"old); it is {now:%Y-%m-%dT%H:%M:%SZ}")
    result: dict[str, Any] = broadcast.sendBroadcast(
        TEXT, BROADCAST_TYPE, dry_run=False, db_path=db_path, audience=AUDIENCE,
        entities=entities(),
    )
    status = result.get("status")
    if status == "suppressed_duplicate":
        return ALREADY_SENT, 1
    if status == "no_token":
        raise _Indeterminate("no bot token in the env (PUBLIC_BOT_TOKEN); nothing was sent")
    if status != "sent":
        raise _Indeterminate(f"the seam returned status={status!r}")
    sent, skipped, failed = int(result["sent"]), int(result["skipped"]), int(result["failed"])
    counts = f"sent={sent} skipped={skipped} failed={failed} event_id={result['event_id']}"
    if _ledger_row(db_path, str(result["event_id"])) != (sent, skipped, failed):
        raise _Indeterminate(f"{counts}, but tg_broadcasts holds no matching row")
    return f"ANNOUNCE_SENT {counts}", 0


def run(db_path: str, *, send: bool) -> tuple[str, int]:
    """The verdict line and its exit code."""
    try:
        if _already_sent(db_path):
            return ALREADY_SENT, 1
        return _send(db_path) if send else (_dry_run(db_path), 0)
    except _Indeterminate as e:
        return f"ANNOUNCE_INDETERMINATE: {e}", 3
    except Exception as e:  # noqa: BLE001 — a run that cannot finish verified nothing
        reason = " ".join(f"{type(e).__name__}: {e}".split())
        return f"ANNOUNCE_INDETERMINATE: {reason}", 3


def _parse_args(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="TG-ANNOUNCE-W1: announce /check and forgiving typing")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="count the audience (the default)")
    mode.add_argument("--send", action="store_true", help="send the announcement once")
    p.add_argument("--db", default=os.environ.get("ALGOVAULT_BOT_DB_PATH", DEFAULT_DB_PATH),
                   help="the bot's state DB")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, stream=sys.stderr,
                        format="[%(asctime)s] %(levelname)s %(name)s: %(message)s")
    # httpx INFO puts the bot token in the request URL — keep it out of every log.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    args = _parse_args(sys.argv[1:] if argv is None else argv)
    line, code = run(args.db, send=args.send)
    print(line)
    return code


if __name__ == "__main__":
    sys.exit(main())
