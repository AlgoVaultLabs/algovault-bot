#!/usr/bin/env python3
"""TG-WATCH-DEDUP-W1 — tell every reachable Telegram chat that /watch repeats are silent now, ONCE.

One approved text (Mr.1, 2026-12-23), sent through the broadcast seam every broadcast uses, to the
seam's own default cohort: every chat neither blocked nor paused, groups and new chats included
(Mr.1: "to all subscribers"). The few chats started since 2026-12-20T08:15:04Z are in T4's 60-day
corpus, so its reader must count this message as one they received.

    announce-watch-repeats.py [--dry-run]   count the audience; send nothing, write nothing
    announce-watch-repeats.py --send        send it once

Prints ONE verdict line. Callers gate on the token, never the exit code:
    ANNOUNCE_DRY_RUN would_send=<n>                                 exit 0
    ANNOUNCE_SENT sent=<n> skipped=<n> failed=<n> event_id=<id>     exit 0
    ANNOUNCE_ALREADY_SENT  (tg_broadcasts holds a row of this type, any day)  exit 1
    ANNOUNCE_INDETERMINATE: <reason>                                exit 3

ONCE: the seam suppresses a re-fire on the SAME day only, so this refuses on ANY row of its
broadcast_type before it sends, and reads its ledger row back after. A run killed mid-send leaves no
row: do not re-run it, or the chats already reached hear it twice.

The bot token (`PUBLIC_BOT_TOKEN`, the bot's env) is read only by `--send` and never printed.
"""
from __future__ import annotations

import argparse
import logging
import os
import sys
from pathlib import Path
from typing import Final

# Importable when run as a CLI from the deploy root.
_PKG_PARENT = Path(__file__).resolve().parent.parent / "src"
if _PKG_PARENT.is_dir() and str(_PKG_PARENT) not in sys.path:
    sys.path.insert(0, str(_PKG_PARENT))

from algovault_bot import broadcast  # noqa: E402
from algovault_bot.db import DEFAULT_DB_PATH  # noqa: E402
from algovault_bot.dispatch_audit import open_read_only  # noqa: E402

BROADCAST_TYPE: Final = "announce_watch_repeats"

#: The approved text, verbatim. Plain text: Telegram links /list and /stop itself.
TEXT: Final = (
    "🔕 Fewer repeat alerts on your watches\n"
    "\n"
    "Until now, a watch could send you the same BUY or SELL on every candle, even when nothing had "
    "changed.\n"
    "\n"
    "From today, you get a trade call only when:\n"
    "• it's a new BUY or SELL\n"
    "• it flips direction\n"
    "• it comes back after a HOLD\n"
    "• its confidence moves 10 points or more, up or down, since your last alert\n"
    "\n"
    "Example: after a BUY at 57%, the next BUY alert comes at 67% or higher, or 47% or lower.\n"
    "\n"
    "Repeats in between stay silent and don't use up your alerts. Regime alerts work as before.\n"
    "\n"
    "You don't need to change anything. Thanks to the subscriber who flagged this!\n"
    "\n"
    "/list shows your watches · /stop pauses my messages"
)


class _Indeterminate(Exception):
    """Nothing could be verified; the message is the reason."""


def _ledger(db_path: str) -> dict[str, tuple[int, int, int]]:
    """This announcement's rows, any day: event_id → (sent, skipped, failed). Read-only; a missing
    DB raises and is never created, a DB without the ledger raises."""
    conn = open_read_only(db_path)
    try:
        return {
            str(r[0]): (int(r[1]), int(r[2]), int(r[3])) for r in conn.execute(
                "SELECT event_id, sent_count, skipped_count, failed_count FROM tg_broadcasts "
                "WHERE broadcast_type = ?", (BROADCAST_TYPE,))
        }
    finally:
        conn.close()


def _run(db_path: str, *, send: bool) -> tuple[str, int]:
    if _ledger(db_path):
        return "ANNOUNCE_ALREADY_SENT", 1
    would_send = int(broadcast.sendBroadcast(
        TEXT, BROADCAST_TYPE, dry_run=True, db_path=db_path)["would_send"])
    if would_send == 0:
        raise _Indeterminate("the audience read back empty; nothing was sent")
    if not send:
        return f"ANNOUNCE_DRY_RUN would_send={would_send}", 0
    result = broadcast.sendBroadcast(TEXT, BROADCAST_TYPE, dry_run=False, db_path=db_path)
    if result["status"] == "suppressed_duplicate":
        return "ANNOUNCE_ALREADY_SENT", 1
    if result["status"] == "no_token":
        raise _Indeterminate("no bot token in the env (PUBLIC_BOT_TOKEN); nothing was sent")
    if result["status"] != "sent":
        raise _Indeterminate(f"the seam returned status={result['status']!r}")
    counts = (int(result["sent"]), int(result["skipped"]), int(result["failed"]))
    event_id = str(result["event_id"])
    line = "sent={} skipped={} failed={} event_id={}".format(*counts, event_id)
    if _ledger(db_path).get(event_id) != counts:
        raise _Indeterminate(f"{line}, but tg_broadcasts holds no matching row")
    return f"ANNOUNCE_SENT {line}", 0


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, stream=sys.stderr,
                        format="[%(asctime)s] %(levelname)s %(name)s: %(message)s")
    # httpx INFO puts the bot token in the request URL — keep it out of every log.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    p = argparse.ArgumentParser(description="TG-WATCH-DEDUP-W1: announce silent /watch repeats")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="count the audience (the default)")
    mode.add_argument("--send", action="store_true", help="send the announcement once")
    p.add_argument("--db", default=os.environ.get("ALGOVAULT_BOT_DB_PATH", DEFAULT_DB_PATH),
                   help="the bot's state DB")
    args = p.parse_args(argv)
    try:
        line, code = _run(args.db, send=args.send)
    except _Indeterminate as e:
        line, code = f"ANNOUNCE_INDETERMINATE: {e}", 3
    except Exception as e:  # noqa: BLE001 — a run that cannot finish verified nothing
        reason = " ".join(f"{type(e).__name__}: {e}".split())
        line, code = f"ANNOUNCE_INDETERMINATE: {reason}", 3
    print(line)
    return code


if __name__ == "__main__":
    sys.exit(main())
