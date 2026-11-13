"""TG-UNWATCH-BUTTONS-W1 — tap-to-remove pickers for /unwatch and /unscanwatch, plus /unscanwatchall.

Typed removal was unreliable: bare ``/unscanwatch`` silently targeted the defaults, ``top 20`` was
rejected, and /list never showed the lens that is part of a scan digest's identity. A picker lists
the user's rows as buttons; each button carries that row's full primary key, so one tap removes
exactly that row.

Stateless by construction: nothing is stashed per user — the callback data IS the row key, so a
button still works after a restart, and a tap always re-reads the DB (a double tap or a stale page
re-renders instead of misfiring). Every delete is keyed on the TAPPER's id, never on anything in
the callback data, so a button can only ever remove the tapper's own rows.

Callback namespaces (≤ 64 bytes, disjoint from ``bw: uwa: wb: sw: mnu: wz: scn: stars: unlock:``):
  - ``rmw:<coin>|<tf>|<exch>|<page>``            remove one watch
  - ``rmwp:<page>``                               watch picker page
  - ``rms:<top_n>|<tf>|<exch>|<rank_by>|<page>``  remove one scan digest
  - ``rmsp:<page>``                               scan picker page
  - ``rmsa:yes`` / ``rmsa:cancel``                /unscanwatchall confirm
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from . import messages
from .capabilities import rank_label

if TYPE_CHECKING:  # pragma: no cover — types only
    from .db import Database

PAGE_SIZE: Final = 8
_MAX_CALLBACK_BYTES: Final = 64  # Telegram's hard limit on callback_data

WATCH_RM_PATTERN: Final = r"^rmw:([^|:]{1,24})\|([^|]{1,4})\|([^|]{1,16})\|(\d{1,4})$"
WATCH_PAGE_PATTERN: Final = r"^rmwp:(\d{1,4})$"
SCAN_RM_PATTERN: Final = r"^rms:(\d{1,3})\|([^|]{1,4})\|([^|]{1,16})\|([a-z_]{1,24})\|(\d{1,4})$"
SCAN_PAGE_PATTERN: Final = r"^rmsp:(\d{1,4})$"
SCAN_ALL_PATTERN: Final = r"^rmsa:(yes|cancel)$"


@dataclass(frozen=True)
class Picker:
    """A reply (or an edit) with its optional inline keyboard. ``markup`` None = no buttons."""

    text: str
    markup: InlineKeyboardMarkup | None = None


# ── callback encoding — refuse (None), never throw, on a live serving path ──

def _fits(data: str) -> str | None:
    return data if len(data.encode()) <= _MAX_CALLBACK_BYTES else None


def encode_watch_rm(coin: str, timeframe: str, exchange: str, page: int) -> str | None:
    data = f"rmw:{coin}|{timeframe}|{exchange}|{page}"
    return _fits(data) if re.match(WATCH_RM_PATTERN, data) else None


def decode_watch_rm(data: str) -> tuple[str, str, str, int] | None:
    m = re.match(WATCH_RM_PATTERN, data)
    return (m[1], m[2], m[3], int(m[4])) if m else None


def encode_scan_rm(top_n: int, timeframe: str, exchange: str, rank_by: str, page: int) -> str | None:
    data = f"rms:{top_n}|{timeframe}|{exchange}|{rank_by}|{page}"
    return _fits(data) if re.match(SCAN_RM_PATTERN, data) else None


def decode_scan_rm(data: str) -> tuple[int, str, str, str, int] | None:
    m = re.match(SCAN_RM_PATTERN, data)
    return (int(m[1]), m[2], m[3], m[4], int(m[5])) if m else None


def _decode_page(pattern: str, data: str) -> int:
    m = re.match(pattern, data)
    return int(m[1]) if m else 0


def _clamp(n_items: int, page: int) -> tuple[int, int]:
    """(clamped page, page count) — a stale or out-of-range page lands on the nearest real one."""
    n_pages = max(1, -(-n_items // PAGE_SIZE))
    return min(max(page, 0), n_pages - 1), n_pages


def _nav_row(page_prefix: str, page: int, n_pages: int) -> list[InlineKeyboardButton]:
    row = []
    if page > 0:
        row.append(InlineKeyboardButton(messages.PICKER_BTN_PREV, callback_data=f"{page_prefix}:{page - 1}"))
    if page < n_pages - 1:
        row.append(InlineKeyboardButton(messages.PICKER_BTN_NEXT, callback_data=f"{page_prefix}:{page + 1}"))
    return row


def _with_notice(notice: str | None, body: str) -> str:
    return f"{notice}\n\n{body}" if notice else body


# ── /unwatch picker ──

def watch_picker(db: Database, chat_id: int, page: int = 0, notice: str | None = None) -> Picker:
    rows = db.list_watches(chat_id)
    if not rows:
        return Picker(_with_notice(notice, messages.unwatch_picker_empty_message()))
    page, n_pages = _clamp(len(rows), page)
    keyboard: list[list[InlineKeyboardButton]] = []
    for r in rows[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]:
        data = encode_watch_rm(r["coin"], r["timeframe"], r["exchange"], page)
        if data is None:
            continue  # not representable as a button; still removable by typing
        label = f"🗑 {r['coin']} · {r['timeframe']} · {r['exchange']}"
        keyboard.append([InlineKeyboardButton(label, callback_data=data)])
    nav = _nav_row("rmwp", page, n_pages)
    if nav:
        keyboard.append(nav)
    body = messages.unwatch_picker_message(len(rows), page, n_pages)
    return Picker(_with_notice(notice, body), InlineKeyboardMarkup(keyboard))


def tap_remove_watch(db: Database, chat_id: int, data: str) -> Picker:
    key = decode_watch_rm(data)
    if key is None:
        return watch_picker(db, chat_id)
    coin, timeframe, exchange, page = key
    removed = db.remove_watch(chat_id, coin, timeframe, exchange)
    notice = (
        messages.watch_removed_message(coin, timeframe, exchange)
        if removed else messages.watch_already_removed_message()
    )
    return watch_picker(db, chat_id, page, notice)


def tap_page_watch(db: Database, chat_id: int, data: str) -> Picker:
    return watch_picker(db, chat_id, _decode_page(WATCH_PAGE_PATTERN, data))


# ── /unscanwatch picker ──

def scan_picker(db: Database, chat_id: int, page: int = 0, notice: str | None = None) -> Picker:
    rows = db.list_scan_watches(chat_id)
    if not rows:
        return Picker(_with_notice(notice, messages.unscanwatch_picker_empty_message()))
    page, n_pages = _clamp(len(rows), page)
    keyboard: list[list[InlineKeyboardButton]] = []
    for r in rows[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]:
        data = encode_scan_rm(r["top_n"], r["timeframe"], r["exchange"], r["rank_by"], page)
        if data is None:
            continue
        label = f"🗑 top {r['top_n']} · {r['exchange']} · {r['timeframe']} · {rank_label(r['rank_by'])}"
        keyboard.append([InlineKeyboardButton(label, callback_data=data)])
    nav = _nav_row("rmsp", page, n_pages)
    if nav:
        keyboard.append(nav)
    body = messages.unscanwatch_picker_message(len(rows), page, n_pages)
    return Picker(_with_notice(notice, body), InlineKeyboardMarkup(keyboard))


def tap_remove_scan(db: Database, chat_id: int, data: str) -> Picker:
    key = decode_scan_rm(data)
    if key is None:
        return scan_picker(db, chat_id)
    top_n, timeframe, exchange, rank_by, page = key
    removed = db.remove_scan_watch(chat_id, top_n, timeframe, exchange, rank_by)
    notice = (
        messages.scan_watch_removed_message(top_n, timeframe, exchange, rank_label(rank_by))
        if removed else messages.scan_watch_already_removed_message()
    )
    return scan_picker(db, chat_id, page, notice)


def tap_page_scan(db: Database, chat_id: int, data: str) -> Picker:
    return scan_picker(db, chat_id, _decode_page(SCAN_PAGE_PATTERN, data))


# ── /unscanwatchall ──

def open_unscanwatchall(db: Database, chat_id: int) -> Picker:
    n = db.count_scan_watches(chat_id)
    if n == 0:
        return Picker(messages.unscanwatch_picker_empty_message())
    kb = InlineKeyboardMarkup([[
        InlineKeyboardButton(messages.UNSCANWATCHALL_BTN_YES, callback_data="rmsa:yes"),
        InlineKeyboardButton(messages.UNSCANWATCHALL_BTN_CANCEL, callback_data="rmsa:cancel"),
    ]])
    return Picker(messages.unscanwatchall_confirm_message(n), kb)


def commit_unscanwatchall(db: Database, chat_id: int, choice: str) -> str:
    if choice != "yes":
        return messages.removal_cancelled_message()
    return messages.unscanwatchall_done_message(db.remove_all_scan_watches(chat_id))
