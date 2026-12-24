"""Pure command-handler implementations.

Each ``handle_*`` function is a sync pure function returning the reply string.
The ``register_handlers`` adapter wires these to ``python-telegram-bot``'s
async ``Update`` API. Splitting the logic from the framework gives us a clean
unit-test seam — the C2 verification gate runs the pure handlers directly with
a temp SQLite, no Telegram sockets in the loop.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import secrets
import time
from dataclasses import dataclass, field, replace
from typing import Callable, Collection, Final, Sequence

from telegram import (
    BotCommand,
    BotCommandScopeAllPrivateChats,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    MessageEntity,
    Update,
)
from telegram.ext import (
    Application,
    ApplicationHandlerStop,
    CallbackQueryHandler,
    ChatMemberHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    TypeHandler,
    filters,
)

from datetime import datetime, timezone

from . import (
    adoption, asset_universe, batch, chat_member, check, coin_names, grammar, keyboards, messages,
    referral, referral_client, remove_picker, signin, signin_token, wizard,
)
from .messages import STARS_INTEREST_TOAST
from .admin import handle_stats as admin_handle_stats
from .coverage_nudge import compute_coverage_estimate, format_nudge, format_nudge_short
from .db import (
    STARS_INTEREST_KIND,
    Database,
    PER_USER_WATCHLIST_CAP,
    normalize_acquisition_source,
)
from .link_validator import validate_api_key
from .log_setup import log_alert_event
from .mcp_client import McpError, from_env
from .validators import (
    DEFAULT_ALERT_TYPE,
    DEFAULT_EXCHANGE,
    ValidationError,
)
from .notices import MoneyNotice, compose_pull_refusal
from .reply import send_reply
from .quota import (
    consume_quota,
    effective_tier,
    get_quota_state,
    higher_picker_rung,
    picker_above_tier,
    record_call_delivered,
    resolve_ladder,
)
from .capabilities import rank_label
from .regime_timeframes import read_note, resolve_regime_tf
from .scan_digest import cadence_for_timeframe, render_scan_digest_line

log = logging.getLogger(__name__)


# ── BOT-WATCH-VALIDATE-W1 — symbol preflight at /watch time ───
#
# Discovered 2026-05-17: a watch row whose symbol the upstream doesn't
# recognize (e.g. `XAUUSD` instead of `GOLD` / `XAU`) gets a 200 OK with
# null call/price on every cron tick — the alert engine treats null call
# as HOLD-equivalent and silently absorbs it. Result: the watch sits dead
# in the DB forever, never firing a single alert.
#
# Fix: at /watch insert time, fire one preflight `get_trade_call` against
# the proposed (coin, tf, exchange). If the upstream returns a clean null
# response, reject the watch before it lands. If the MCP itself errors,
# fail-open (allow the watch through; cron will sort it out — beats
# blocking legitimate watches during a transient outage).


def _validate_symbol_impl(coin: str, timeframe: str, exchange: str) -> str | None:
    """Real preflight implementation — fires a live MCP call. Tests call this
    directly to exercise the real logic; production calls ``_validate_symbol``
    which is just an alias (the alias seam exists so the test fixture can
    monkeypatch the alias to a no-op without breaking direct-impl tests)."""
    try:
        with from_env() as cli:
            result = cli.call_tool(
                "get_trade_call",
                {
                    "coin": coin,
                    "timeframe": timeframe,
                    "exchange": exchange,
                    "includeReasoning": False,
                },
            )
    except McpError as e:
        log.warning(
            json.dumps({
                "event": "watch_validate_mcp_failed",
                "coin": coin,
                "timeframe": timeframe,
                "exchange": exchange,
                "err": str(e)[:200],
            })
        )
        return None  # fail-open
    # Clean null response = upstream silently doesn't know this symbol.
    # A valid HOLD call returns call='HOLD' + a real price.
    if result.get("call") is None and result.get("price") is None:
        log.info(
            json.dumps({
                "event": "watch_rejected_unknown_symbol",
                "coin": coin,
                "timeframe": timeframe,
                "exchange": exchange,
            })
        )
        return messages.symbol_unknown_message(coin, exchange)
    return None


# Test seam — production wires through this alias. The conftest autouse
# fixture monkeypatches THIS alias to a no-op so handler tests don't hit
# a live MCP server. Tests that want to exercise the real logic call
# ``_validate_symbol_impl`` directly (which the autouse fixture leaves
# untouched).
def _validate_symbol(coin: str, timeframe: str, exchange: str) -> str | None:
    return _validate_symbol_impl(coin, timeframe, exchange)


# ── TG-FORGIVING-W1 — every typed command reads its words through `grammar` ───
#
# Each command's fields are declared once (`grammar.COMMANDS`); a handler reads its line with
# `grammar.read` — any order, any case, common spellings, unknown words skipped, defaults, a
# count past the limit at the limit. No typed command shows a format wall any more.


def _coin_list() -> frozenset[str] | None:
    """The coins a typed command reads its words against (copy T5, rule 2): the 5-min cache,
    else one bounded fetch, else None (coin shapes). Test seam, like `_validate_symbol`."""
    return asset_universe.coin_list()


def read_coin_tf_exchange(
    command: grammar.Command, args: Sequence[str], known: Sequence[str] = ()
) -> tuple[str, str, str]:
    """/regime and /call: (coin, timeframe, exchange), each part typed or its default (rule 4).
    A line naming no coin the bot tracks keeps its first coin-shaped word, so the tool gives
    today's unknown-coin answer — never a silent BTC. ``known``: the coins the chat watches
    (G6, when the coin list cannot be had)."""
    got = grammar.read(command, list(args), coins=_coin_list, known=known)
    return str(got.value("coin")), str(got.value("timeframe")), str(got.value("exchange"))


# ── /start deep-link parameter (BOT-W2) ───────────────────────


_AUTH_PREFIX = "auth_"
_REF_PREFIX = "ref_"  # TG-REFERRAL-W1: /start ref_<CODE> deep-link referral join
# GROWTH-TG-CHANNEL-ACQUISITION-W1 (CH1): ?start=src_<channel> acquisition tag.
_SRC_PREFIX = "src_"
# Composite separator. '-' is base64url-legal (so Telegram accepts it) and appears
# in NEITHER live payload today: referral codes are [A-Z0-9]{8} and API keys are
# av_<tier>_<hex>. Channel slugs are [a-z0-9_] with '-' banned (db.ACQUISITION_CHANNELS),
# so the split point is unambiguous by construction rather than by convention.
_COMPOSITE_SEP = "-"

# Telegram deep-link ceiling — VERIFIED at core.telegram.org/api/links 2026-08-05:
# "Start parameter, up to 64 base64url characters", i.e. A-Z a-z 0-9 _ - and ONE
# payload per link. No '?', '=' or '&' — UTM-style parameters are impossible here,
# which is why a referral code and a source tag must share one token.
START_PAYLOAD_MAX_LEN = 64
_START_PAYLOAD_CHARSET = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-"
)

# Dark-guard law: a source-write that fails must be COUNTABLE, not merely logged —
# a silently-swallowed write is indistinguishable from "nobody arrived tagged".
# Read by tests and by the CH4 readout; never resets except on process restart.
_acquisition_write_failures = 0


def acquisition_write_failures() -> int:
    """Count of /start source-writes that raised since process start (dark-guard)."""
    return _acquisition_write_failures


def is_valid_start_payload(payload: str) -> bool:
    """True iff Telegram would actually carry this payload (<=64 base64url chars)."""
    return (
        0 < len(payload) <= START_PAYLOAD_MAX_LEN
        and all(c in _START_PAYLOAD_CHARSET for c in payload)
    )


def parse_start_payload(payload: str) -> tuple[str, str | None]:
    """Split a /start deep-link payload into ``(primary, acquisition_source)``.

    Telegram carries exactly ONE payload of <=64 base64url chars, so a referral
    code and a source tag cannot each have their own parameter — they share one
    token, separated by ``-``:

        src_<channel>              -> ("",           "<channel>")
        ref_<CODE>                 -> ("ref_<CODE>", None)
        ref_<CODE>-src_<channel>   -> ("ref_<CODE>", "<channel>")
        auth_<key>                 -> ("auth_<key>", None)
        tgl_<token>                -> ("tgl_<token>", None)
        <anything else>            -> (<payload>,    None)

    ``auth_`` is deliberately NEVER composed: an API key's charset belongs to the
    key issuer, not to us, so splitting one on '-' could corrupt a live linking
    flow. Auth is a linking path, not an acquisition path — it has nothing to tag.
    TG-SIGNIN-W1-R2: a ``tgl_`` sign-in token is the same kind of payload and is kept
    whole the same way — only the exact token shape is ever redeemed (`_start`).

    Pure function, no I/O — the whole grammar is unit-testable without a bot. The
    returned source is RAW; default-deny normalisation is db.normalize_acquisition_source.
    """
    if not payload or payload.startswith((_AUTH_PREFIX, signin_token.TOKEN_PREFIX)):
        return payload, None
    head, sep, tail = payload.partition(_COMPOSITE_SEP)
    if sep and tail.startswith(_SRC_PREFIX):
        return head, tail[len(_SRC_PREFIX):]
    if payload.startswith(_SRC_PREFIX):
        return "", payload[len(_SRC_PREFIX):]
    return payload, None


# TG-BUTTON-UX-W1: curated Menu-button + `/` autocomplete list, set on boot via
# post_init → app.bot.set_my_commands (the Menu button is empty by default).
CURATED_COMMANDS: list[BotCommand] = [
    BotCommand("watch", "Recurring BUY/SELL + regime alerts for a coin"),
    BotCommand("scan", "One-shot scan of the top perps for actionable calls"),
    BotCommand("scanwatch", "Standing scan digest (BUY/SELL only)"),
    BotCommand("regime", "One-shot market regime for a coin"),
    BotCommand("call", "One-shot BUY/SELL/HOLD call for a coin"),
    BotCommand("funding", "Cross-venue funding-rate arbitrage scan"),
    BotCommand("list", "Show your watches + scan digests"),
    BotCommand("unwatch", "Remove a watch (tap from your list)"),
    BotCommand("unwatchall", "Clear your entire watchlist"),
    BotCommand("unscanwatch", "Stop a scan digest (tap from your list)"),
    BotCommand("unscanwatchall", "Stop all your scan digests"),
    # TG-STOP-PAUSE-W1 — pause every bot-initiated message; watches are kept.
    BotCommand("stop", messages.STOP_COMMAND_DESCRIPTION),
    BotCommand("referral", "Invite friends — they get bonus calls, you earn"),
    # TG-SIGNIN-W1 R1.1 — a paid subscriber signs this chat in by pasting a key (B1).
    BotCommand("signin", messages.SIGNIN_COMMAND_DESCRIPTION),
    BotCommand("upgrade", "Plans and pricing — upgrade in two taps"),
    BotCommand("help", "Full command list"),
]

# TG-CHECK-W1 — the private-chat menu: the curated list with `/check` after `/call`. Telegram shows
# a private chat this list and every other chat `CURATED_COMMANDS`, so a group's menu never offers
# a command that answers it with a pointer (`/check` works in private chats only).
PRIVATE_COMMANDS: list[BotCommand] = [
    entry
    for c in CURATED_COMMANDS
    for entry in (
        (c, BotCommand("check", messages.CHECK_COMMAND_DESCRIPTION)) if c.command == "call" else (c,)
    )
]


async def post_init(app: Application) -> None:
    """Populate Telegram's Menu button + `/` autocomplete on startup (TG-BUTTON-UX-W1).
    Best-effort — never block the polling loop on a transient Bot-API error.

    TG-CHECK-W1: two lists. The private-chat scope goes FIRST, so the first `set_my_commands_ok`
    after a deploy is the one carrying `/check` (n = 17) — what the wave's host smoke reads.

    TG-COIN-NAMES-W1: the read of the names starts first, so it runs whatever Telegram answers."""
    coin_names.keep_reading()
    scoped: tuple[tuple[list[BotCommand], BotCommandScopeAllPrivateChats | None, str], ...] = (
        (PRIVATE_COMMANDS, BotCommandScopeAllPrivateChats(), "all_private_chats"),
        (CURATED_COMMANDS, None, "default"),
    )
    for commands, scope, name in scoped:
        try:
            await app.bot.set_my_commands(commands, scope=scope)
            log.info(
                '{"event": "set_my_commands_ok", "n": %d, "scope": "%s"}', len(commands), name
            )
        except Exception as e:  # noqa: BLE001
            log.warning(
                '{"event": "set_my_commands_failed", "scope": "%s", "err": "%s"}', name, str(e)[:160]
            )


# ── TG-BATCH-WATCHLIST-W1 — batch reply + helpers ──────────────


class BatchReply(str):
    """A handler reply that behaves exactly like its message string (so the
    existing pure-handler tests' ``in`` / ``==`` / ``startswith`` assertions
    keep working) while optionally carrying confirmation-keyboard metadata for
    the async wrapper:

    - ``confirm``: True → the wrapper attaches an inline keyboard instead of
      committing immediately.
    - ``pending``: the batch spec to stash in ``ctx.user_data`` under a token.
    - ``combos``: the expansion size (for the "Add all N" button label).
    - ``ask``: a /watch missing its coin or timeframe (TG-FORGIVING-W1 rule 5) — the
      watch wizard asks for it and finishes this spec.
    """

    confirm: bool
    pending: dict | None
    combos: int
    ask: "WatchSpec | None"

    def __new__(
        cls,
        text: str,
        *,
        confirm: bool = False,
        pending: dict | None = None,
        combos: int = 0,
        ask: "WatchSpec | None" = None,
    ) -> "BatchReply":
        obj = super().__new__(cls, text)
        obj.confirm = confirm
        obj.pending = pending
        obj.combos = combos
        obj.ask = ask  # TG-FORGIVING-W1: the text is the wizard prompt for what is missing
        return obj


def _batch_threshold() -> int:
    """Confirmation-nudge threshold (env ``BATCH_CONFIRM_THRESHOLD``, default 50)."""
    try:
        return int(
            os.environ.get("BATCH_CONFIRM_THRESHOLD", batch.DEFAULT_BATCH_CONFIRM_THRESHOLD)
        )
    except (TypeError, ValueError):
        return batch.DEFAULT_BATCH_CONFIRM_THRESHOLD


def _watched_texts(db: Database, chat_id: int) -> dict[tuple[str, str, str], str]:
    """TG-COIN-NAMES-W1: (name shown, timeframe, exchange) → the stored text of the watch this
    chat has there. Another word for the same contract is that watch, not a second one."""
    return {
        (coin_names.name(r["coin"], r["exchange"]), r["timeframe"], r["exchange"]): r["coin"]
        for r in db.list_watches(chat_id)
    }


def _commit_watch_combos(
    db: Database,
    chat_id: int,
    combos: list[tuple[str, str, str]],
    n_coins: int,
    n_tfs: int,
    n_exch: int,
    alert_type: str,
    skip_preflight: bool,
) -> str:
    """Insert a batch of combos (idempotent). Preflights each DISTINCT new coin
    ONCE (never per combo — avoids the 41K-preflight trap on `all all all`);
    universe-sourced coins (`all` / Top-N) skip preflight (known-valid). On a
    rejected coin, nothing is inserted and the error is returned.

    TG-COIN-NAMES-W1: each word is saved as the text it reaches its contract by on that exchange,
    so two words for one contract are one row; the preflight gets the word."""
    watched = _watched_texts(db, chat_id)
    rows: dict[tuple[str, str, str], None] = {}
    shown: set[str] = set()
    checked: set[str] = set()
    for word, tf, exch in combos:
        text = coin_names.stored(word, exch)
        name = coin_names.name(text, exch)
        if not skip_preflight and word not in checked and (name, tf, exch) not in watched:
            checked.add(word)
            err = _validate_symbol(word, tf, exch)
            if err:
                return err
        rows[watched.get((name, tf, exch), text), tf, exch] = None
        shown.add(name)
    words, combos = combos, list(rows)

    inserted = db.add_watch_batch(chat_id, combos, alert_type)

    # TG-WATCH-ADOPTION-BROADCAST-W1 (R4): instrument typed-command watch
    # creation (source=command). The one-tap button path emits its own
    # source-attributed event in the callback handler; this is the single
    # signal for the "I typed /watch" path. One event per user action.
    if inserted > 0:
        first = combos[0] if combos else ("(batch)", "", "")
        adoption.emit_watch_created(
            chat_id,
            coin=first[0] if len(combos) == 1 else "(batch)",
            timeframe=first[1] if len(combos) == 1 else "",
            exchange=first[2] if len(combos) == 1 else "",
            source=adoption.SOURCE_COMMAND,
            created=True,
        )

    if len(combos) == 1:
        # TG-BUTTON-UX-W1: persistent confirmation card (shared renderer) + coverage nudge.
        coin, tf, exch = combos[0]
        name = coin_names.show_typed(words[0][0], exch)
        base = messages.format_subscription_confirmation(
            "watch", coin=name, tf=tf, exchange=exch, mode=alert_type,
            monthly_total=resolve_ladder(db).free_monthly,
        )
        try:
            est = compute_coverage_estimate(coin, tf, exch)
            return base + format_nudge(name, tf, exch, est)
        except Exception as exc:  # noqa: BLE001 — bot must never crash on nudge failure
            log.warning("coverage nudge failed for %s %s %s: %s", coin, tf, exch, exc)
            return base
    return messages.batch_watch_added_message(
        len(combos), min(n_coins, len(shown)), n_tfs, n_exch, alert_type
    )


# ── pure handlers ──────────────────────────────────────────────


def handle_start(
    db: Database, chat_id: int, username: str | None, lang_code: str | None
) -> str:
    db.upsert_subscriber(chat_id, username, lang_code)
    # BOT-ZOMBIE-W1: if this subscriber was previously marked bot-blocked,
    # /start is hard proof they've unblocked. Clear the flag so digest/stats
    # count them as a reachable subscriber again.
    db.unmark_subscriber_blocked(chat_id)
    lad = resolve_ladder(db)
    return messages.welcome_message(
        lad.free_monthly, lad.free_daily, lad.starter_price_usd, lad.starter_monthly_calls,
        lad.starter_price_usd_6month,
    )


# ── TG-STOP-PAUSE-W1 — `/stop`, Resume, and `/start` while paused ─────────────────────────
#
# `/stop` writes ONE column, `subscribers.paused_at`; `outbound.py` is the only reader that
# decides anything from it, and refuses every push to a paused chat. Replies to this chat's own
# commands (everything in this module) are not pushes and still come. Nothing skipped while
# paused is queued, so resuming sends nothing by itself.


def handle_stop(db: Database, chat_id: int, username: str | None, lang_code: str | None) -> str:
    """Pause this chat; the reply depends on whether it was already paused."""
    db.upsert_subscriber(chat_id, username, lang_code)
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    return messages.STOP_PAUSED if db.pause_chat(chat_id, now) else messages.STOP_ALREADY_PAUSED


def handle_resume(db: Database, chat_id: int) -> str:
    """The Resume button. A stale tap (the chat is not paused) answers the same text."""
    db.resume_chat(chat_id)
    return messages.RESUMED


def resume_on_start(db: Database, chat_id: int) -> bool:
    """Every `/start` resumes. True when this one did. Fail-soft: a pause that cannot be cleared
    must not cost the user their `/start` — `outbound` still refuses while it stands."""
    try:
        return db.resume_chat(chat_id)
    except Exception as e:  # noqa: BLE001
        log.warning('{"event": "resume_on_start_failed", "chat_id": %d, "err": "%s"}', chat_id, str(e)[:160])
        return False


def link_with_key(
    db: Database,
    chat_id: int,
    username: str | None,
    lang_code: str | None,
    api_key: str,
) -> signin.LinkOutcome:
    """Validate api_key against signal-MCP, then link this chat to it — and say which way it went.

    BOT-W2 / D1-C: api_key arrives via the `/start auth_<api_key>` deep-link
    fired from the /welcome page. Bot validates the key via signal-MCP's
    /api/bot/validate-key endpoint (loopback, internal-bypass-gated) and
    stores the linked tier so the C3 quota gate can honor it.

    TG-SIGNIN-W1: also the linker behind 🔑 Sign In (a pasted key). The status rides beside the
    reply because the sign-in path counts DETERMINED failures toward its attempt limit, and must
    never count an INDETERMINATE — that is our outage, not the user's attempt. A confirmation
    carries the live quota line (`signin.plan_quota_line`, R1.3).

    NEVER log the api_key value at INFO. Only structured fields.
    """
    db.upsert_subscriber(chat_id, username, lang_code)
    check = validate_api_key(api_key)

    if check.status == "INDETERMINATE":
        # OPS-BOT-LINKED-TIER-REFRESH-W1 CH1 — WE could not check. That is not a fact about
        # their key, so we do not tell them it is bad and we write NO linked_* state. Before
        # this branch existed, an unset bypass key or a signal-MCP blip sent a paying
        # customer the invalid-key message on the paid conversion funnel.
        log.info(
            '{"event": "link_failed", "chat_id": %d, "status": "INDETERMINATE", '
            '"reason": "%s"}',
            chat_id,
            check.reason,
        )
        return signin.LinkOutcome(messages.link_could_not_verify_message(), check.status)

    if check.status == "INVALID":
        log.info(
            '{"event": "link_failed", "chat_id": %d, "status": "INVALID", "reason": "%s"}',
            chat_id,
            check.reason,
        )
        return signin.LinkOutcome(messages.link_invalid_key_message(), check.status)

    tier = check.tier
    if tier is None:
        # Unreachable by construction: VALID is only built by `link_validator._valid`, which
        # requires a tier. REFUSE rather than raise — a guard on a live serving path must
        # never throw into the /start handler.
        log.warning('{"event": "link_valid_without_tier", "chat_id": %d}', chat_id)
        return signin.LinkOutcome(messages.link_could_not_verify_message(), check.status)

    previous_tier, is_new_link = db.link_subscriber(chat_id, api_key, tier)
    log.info(
        '{"event": "link_ok", "chat_id": %d, "tier": "%s", "is_new_link": %s, '
        '"previous_tier": "%s"}',
        chat_id,
        tier,
        "true" if is_new_link else "false",
        previous_tier or "null",
    )

    quota = signin.plan_quota_line(db, chat_id, api_key, tier)
    if is_new_link:
        reply = messages.link_first_time_message(tier, quota)
    elif previous_tier != tier:
        reply = messages.link_tier_changed_message(previous_tier, tier, quota)
    else:
        reply = messages.link_already_linked_message(tier, quota)
    return signin.LinkOutcome(reply, check.status)


def handle_link(
    db: Database,
    chat_id: int,
    username: str | None,
    lang_code: str | None,
    api_key: str,
) -> str:
    """`link_with_key`'s reply — the `/start auth_<key>` deep link's linker, unchanged in shape."""
    return link_with_key(db, chat_id, username, lang_code, api_key).reply


def handle_help(db: Database, chat_id: int, username: str | None, lang_code: str | None) -> str:
    db.upsert_subscriber(chat_id, username, lang_code)
    lad = resolve_ladder(db)
    return messages.help_message(lad.free_monthly, lad.free_daily)


# ── FEATURE-PARITY-CHANNELS-W1 CH3 — /scan (pull the market scanner) ──
DEFAULT_SCAN_TOP_N = grammar.SCAN_DEFAULT_COUNT
DEFAULT_SCAN_TF = grammar.SCAN_DEFAULT_TIMEFRAME


def _scan_via_mcp_impl(top_n: int, timeframe: str, exchange: str, rank_by: str | None = None) -> dict:
    """Real scan call — fires scan_trade_calls over the internal-bypass MCP edge. The RAW
    rank token is forwarded as `rankBy` (the MCP resolves the alias); omitted ⇒ default oi
    (byte-identical to the historical /scan call)."""
    # SCAN-DIGEST-MCP-PARITY-W1 CH3: /scan renders the enriched line (price + drivers +
    # reasoning) from ONE enriched scan — no per-coin get_trade_call depth call.
    payload: dict = {"topN": top_n, "timeframe": timeframe, "exchange": exchange, "includeReasoning": True}
    if rank_by is not None:
        payload["rankBy"] = rank_by
    with from_env() as cli:
        return cli.call_tool("scan_trade_calls", payload)


# Test seam (mirrors _validate_symbol): tests monkeypatch THIS alias to return a
# fixture result without a live MCP server.
def _scan_via_mcp(top_n: int, timeframe: str, exchange: str, rank_by: str | None = None) -> dict:
    return _scan_via_mcp_impl(top_n, timeframe, exchange, rank_by)


def _parse_scan_args(args: Sequence[str]) -> tuple[int, str, str, str | None]:
    """/scan [lens] [N] [TF] [EXCH] through the grammar (`grammar.SCAN`): any order, `top 20`,
    `KC`, `Gate.io`; a word it does not know (a coin included — the scanner ranks the whole
    market) is skipped, a count past 100 is 100. Never raises. The RANK token is forwarded RAW
    (the MCP resolves the alias). Bare: top 20 by OI on Binance @ 15m."""
    got = grammar.read(grammar.SCAN, list(args))
    return (int(got.value("count")), str(got.value("timeframe")), str(got.value("exchange")),
            got.value("lens"))


def _format_scan_reply(
    result: dict, top_n: int, timeframe: str, exchange: str, rank: str | None = None
) -> str:
    calls = result.get("calls") or []
    non_hold = [c for c in calls if c.get("call") not in (None, "HOLD")]
    scanned = result.get("scanned", 0)
    header = f"🔍 Scan — top {top_n} perps by {rank_label(rank)} on {exchange} @ {timeframe}"
    if not non_hold:
        return f"{header}\n\nNo actionable BUY/SELL calls right now ({scanned} scanned)."
    # SCAN-DIGEST-MCP-PARITY-W1 CH3: render each actionable line via the ONE shared
    # render_scan_digest_line (== the MCP renderScanDigestLine + the /scanwatch digest;
    # single-derivation). The enriched scan carries price + drivers + reasoning per call;
    # the rank lens still SELECTS the universe (rank_value rides in the structured payload).
    blocks = [render_scan_digest_line(coin_names.show_in(c)) for c in non_hold]
    return "\n\n".join([f"{header} — {len(non_hold)} actionable:", *blocks])


def handle_scan(
    db: Database, chat_id: int, username: str | None, lang_code: str | None, args: list[str]
) -> str | MoneyNotice:
    """Pull the market scanner (scan_trade_calls) + meter max(1, non-HOLD) against the
    user's monthly quota (HOLD-only scan = 1; paid tiers = no-op via consume_quota)."""
    db.upsert_subscriber(chat_id, username, lang_code)
    top_n, timeframe, exchange, rank = _parse_scan_args(args)
    state = get_quota_state(db, chat_id)
    if state.exhausted:
        # GROWTH-TG-LEVER-ACTIVATION-W1 (CH2): carry the first-touch acquisition
        # source. This is the CTA that produced BOTH real conversions, so without
        # it the readout can say a user converted but not where they came from —
        # on the one path where conversion actually happens.
        # V2 CH1 R3 — the refusal branch still RETURNS a value (L2's rule for a `pull` lane),
        # but the value is a `MoneyNotice` and the CTA is a picker BUTTON. The acquisition
        # source still rides it: it is carried into every button URL as `utm_medium`, which is
        # what `tests/test_quota_cta_source.py` now asserts. This is the CTA that produced both
        # real conversions, so the attribution property MOVED — it was never dropped.
        return compose_pull_refusal(
            "scan", state, resolve_ladder(db), db.get_acquisition_source(chat_id), lang_code
        )
    try:
        result = _scan_via_mcp(top_n, timeframe, exchange, rank)
    except McpError as e:
        log.warning(json.dumps({"event": "scan_mcp_failed", "err": str(e)[:200]}))
        return "⚠️ The scanner is temporarily unavailable — please try again shortly."
    calls = result.get("calls") or []
    non_hold = sum(1 for c in calls if c.get("call") not in (None, "HOLD"))
    # BOT-DIGEST-COUNT-ALL-CALLS-W1: record + meter one per actionable call returned
    # (alerts_fired + quota via the shared recorder) so /scan calls show in the digest.
    # K≥1 → K units == the prior max(1, K). An all-HOLD scan (K=0) delivers no call to
    # record but still charges the 1-unit request floor (unchanged /scan billing).
    for _ in range(non_hold):
        record_call_delivered(db, chat_id, "scan")
    if non_hold == 0:
        consume_quota(db, chat_id)
    return _format_scan_reply(result, top_n, timeframe, exchange, rank)


# ── ON-DEMAND PER-COIN PULLS — /regime + /call ───────────────────────
#
# /scan covers the whole-market scanner (scan_trade_calls); these two add the
# per-coin one-shot pulls for get_market_regime / get_trade_call. Both tools are
# channels.bot=true in the feature registry (SOT), so this is ADDITIVE bot
# surface — no registry change. The recurring side of the same tools is
# /watch <COIN> <TF> [EXCH] regime|calls|both. Shape mirrors /scan (impl +
# test-seam + parse + format).
#
# TG-REGIME-15M-W1: the timeframe read is `regime_timeframes.resolve_regime_tf` — the ONE mapping,
# shared with the alert engine and fed by /capabilities.

_REGIME_GLYPHS = {
    "TRENDING_UP": "📈",
    "TRENDING_DOWN": "📉",
    "RANGING": "↔️",
    "VOLATILE": "🌪️",
}

def _regime_via_mcp_impl(coin: str, timeframe: str, exchange: str) -> dict:
    """Real call — fires get_market_regime over the internal-bypass MCP edge."""
    with from_env() as cli:
        return cli.call_tool(
            "get_market_regime",
            {"coin": coin, "timeframe": timeframe, "exchange": exchange},
        )


# Test seam (mirrors _scan_via_mcp): tests monkeypatch THIS alias.
def _regime_via_mcp(coin: str, timeframe: str, exchange: str) -> dict:
    return _regime_via_mcp_impl(coin, timeframe, exchange)


def _call_via_mcp_impl(coin: str, timeframe: str, exchange: str) -> dict:
    """Real call — fires get_trade_call (with reasoning) over the bypass edge."""
    with from_env() as cli:
        return cli.call_tool(
            "get_trade_call",
            {
                "coin": coin,
                "timeframe": timeframe,
                "exchange": exchange,
                "includeReasoning": True,
            },
        )


# Test seam.
def _call_via_mcp(coin: str, timeframe: str, exchange: str) -> dict:
    return _call_via_mcp_impl(coin, timeframe, exchange)


def _format_regime_reply(
    coin: str, timeframe: str, exchange: str, result: dict, *, asked_tf: str | None = None
) -> str:
    """Titled by the timeframe READ. TG-REGIME-15M-W1 (C7): when that differs from the asked
    one, the line under the title says so; equal (or not given) → no line, the pre-wave shape."""
    regime = result.get("regime", "?")
    conf = result.get("confidence")
    glyph = _REGIME_GLYPHS.get(str(regime), "📊")
    conf_str = f" · conf {conf}" if conf is not None else ""
    lines = [f"📊 Regime — {coin} {timeframe} on {exchange}"]
    if asked_tf is not None and asked_tf != timeframe:
        lines.append(read_note(timeframe))
    lines += ["", f"{glyph} {regime}{conf_str}"]
    suggestion = result.get("suggestion")
    if suggestion:
        lines.append(f"💡 {suggestion}")
    return "\n".join(lines)


def handle_regime(
    db: Database, chat_id: int, username: str | None, lang_code: str | None, args: list[str]
) -> str | MoneyNotice:
    """On-demand get_market_regime for one coin. Per-call quota (not HOLD-free):
    an exhausted user is asked to upgrade before the call fires (like /scan)."""
    db.upsert_subscriber(chat_id, username, lang_code)
    # TG-FORGIVING-W1: any order, every part defaulted (bare /regime = BTC 1h Binance, as before).
    coin, timeframe, exchange = read_coin_tf_exchange(
        grammar.REGIME, args, check.watched_coins(db, chat_id)
    )
    state = get_quota_state(db, chat_id)
    if state.exhausted:
        # V2 CH1 R3 — still RETURNS a value (L2's `pull` rule), but the value is a
        # `MoneyNotice` and the CTA is a picker BUTTON. The acquisition source rides every
        # button URL as `utm_medium`, so the attribution property MOVED, it was not dropped.
        return compose_pull_refusal(
            "regime", state, resolve_ladder(db), db.get_acquisition_source(chat_id), lang_code
        )
    regime_tf = resolve_regime_tf(timeframe)
    try:
        result = _regime_via_mcp(coin, regime_tf, exchange)
    except McpError as e:
        log.warning(json.dumps({"event": "regime_mcp_failed", "err": str(e)[:200]}))
        return "⚠️ The regime classifier is temporarily unavailable — please try again shortly."
    if not result.get("regime"):
        return messages.symbol_unknown_message(coin, exchange)
    consume_quota(db, chat_id, units=1)
    shown = coin_names.show_typed(coin, exchange)
    return _format_regime_reply(shown, regime_tf, exchange, result, asked_tf=timeframe)


def _format_call_reply(
    coin: str, timeframe: str, exchange: str, result: dict
) -> str:
    call = (result.get("call") or "HOLD").upper()
    mark = {"BUY": "🟢", "SELL": "🔴"}.get(call, "⚪")
    bits = []
    conf = result.get("confidence")
    if conf is not None:
        bits.append(f"conf {conf}")
    regime = result.get("regime")
    if regime:
        bits.append(str(regime))
    price = result.get("price")
    if isinstance(price, (int, float)):
        bits.append(f"${price:,.2f}")
    lines = [f"{mark} {call}: {coin} {timeframe} on {exchange}"]
    if bits:
        lines.append(" · ".join(bits))
    reasoning = result.get("reasoning")
    if reasoning:
        lines += ["", str(reasoning)]
    return "\n".join(lines)


def handle_call(
    db: Database, chat_id: int, username: str | None, lang_code: str | None, args: list[str]
) -> str | MoneyNotice:
    """On-demand get_trade_call for one coin. HOLD-free metering (parity with the
    watch engine): a HOLD is always shown free; a BUY/SELL costs 1 call and is
    gated behind the monthly quota."""
    db.upsert_subscriber(chat_id, username, lang_code)
    # TG-FORGIVING-W1: any order, every part defaulted (bare /call = BTC 1h Binance, as before).
    coin, timeframe, exchange = read_coin_tf_exchange(
        grammar.CALL, args, check.watched_coins(db, chat_id)
    )
    try:
        result = _call_via_mcp(coin, timeframe, exchange)
    except McpError as e:
        log.warning(json.dumps({"event": "call_mcp_failed", "err": str(e)[:200]}))
        return "⚠️ The signal engine is temporarily unavailable — please try again shortly."
    call = (result.get("call") or "").upper()
    if not call and result.get("price") is None:
        return messages.symbol_unknown_message(coin, exchange)
    if call in ("BUY", "SELL"):
        state = get_quota_state(db, chat_id)
        if state.exhausted:
            # V2 CH1 R3 — still RETURNS a value (L2's `pull` rule), but the value is a
            # `MoneyNotice` and the CTA is a picker BUTTON. The acquisition source rides every
            # button URL as `utm_medium`, so the attribution property MOVED, it was not dropped.
            return compose_pull_refusal(
                "call", state, resolve_ladder(db), db.get_acquisition_source(chat_id), lang_code
            )
        consume_quota(db, chat_id, units=1)
    return _format_call_reply(coin_names.show_typed(coin, exchange), timeframe, exchange, result)


# ── /funding — cross-venue funding-rate arbitrage (scan_funding_arb) ──────
# BOT-FUNDING-SOT-W1: scan_funding_arb was flipped channels.bot=true in the MCP
# registry (the SOT); this is its bot command. Cross-venue (NO exchange arg) —
# ranks the largest long/short funding spreads across all 5 venues.
DEFAULT_FUNDING_LIMIT = grammar.FUNDING_DEFAULT_COUNT
_DEFAULT_FUNDING_MIN_BPS = 5


def _funding_via_mcp_impl(limit: int, min_spread_bps: int) -> dict:
    """Real call — fires scan_funding_arb over the internal-bypass MCP edge."""
    with from_env() as cli:
        return cli.call_tool(
            "scan_funding_arb",
            {"limit": limit, "minSpreadBps": min_spread_bps},
        )


# Test seam.
def _funding_via_mcp(limit: int, min_spread_bps: int) -> dict:
    return _funding_via_mcp_impl(limit, min_spread_bps)


def _parse_funding_args(args: Sequence[str]) -> int:
    """/funding [N] through the grammar (`grammar.FUNDING`): `10`, `top 10`, `top10`; 25 is the
    top 20 (rule 6); other words are skipped. Never raises. Bare: top 5."""
    return int(grammar.read(grammar.FUNDING, list(args)).value("count"))


def _format_funding_reply(opps: list, limit: int) -> str:
    header = f"💰 Funding arb — top {limit} cross-venue spreads"
    if not opps:
        return f"{header}\n\nNo funding spreads above threshold right now."
    lines = [f"{header} — {min(len(opps), limit)} found:", ""]
    for o in opps[:limit]:
        coin = coin_names.show_in(o).get("coin", "?")
        arb = o.get("bestArb") or {}
        longv = arb.get("longVenue", "?")
        shortv = arb.get("shortVenue", "?")
        bits = []
        bps = arb.get("spreadBps")
        if isinstance(bps, (int, float)):
            bits.append(f"{bps:.1f}bps")
        apr = arb.get("annualizedPct")
        if isinstance(apr, (int, float)):
            bits.append(f"{apr:.0f}% APR")
        urgency = (arb.get("urgency") or {}).get("label")
        if urgency:
            bits.append(str(urgency))
        suffix = (" · " + " · ".join(bits)) if bits else ""
        lines.append(f"• {coin}: long {longv} / short {shortv}{suffix}")
    return "\n".join(lines)


def handle_funding(
    db: Database, chat_id: int, username: str | None, lang_code: str | None, args: list[str]
) -> str | MoneyNotice:
    """On-demand scan_funding_arb (cross-venue). Per-call quota (like /scan): an
    exhausted user is asked to upgrade before the scan fires."""
    db.upsert_subscriber(chat_id, username, lang_code)
    limit = _parse_funding_args(args)
    state = get_quota_state(db, chat_id)
    if state.exhausted:
        # V2 CH1 R3 — still RETURNS a value (L2's `pull` rule), but the value is a
        # `MoneyNotice` and the CTA is a picker BUTTON. The acquisition source rides every
        # button URL as `utm_medium`, so the attribution property MOVED, it was not dropped.
        return compose_pull_refusal(
            "funding", state, resolve_ladder(db), db.get_acquisition_source(chat_id), lang_code
        )
    try:
        result = _funding_via_mcp(limit, _DEFAULT_FUNDING_MIN_BPS)
    except McpError as e:
        log.warning(json.dumps({"event": "funding_mcp_failed", "err": str(e)[:200]}))
        return "⚠️ The funding scanner is temporarily unavailable — please try again shortly."
    consume_quota(db, chat_id, units=1)
    return _format_funding_reply(result.get("opportunities") or [], limit)


# ── FEATURE-PARITY-CHANNELS-W1 CH4 — /scanwatch (scheduled scan digest → chat) ──


def _parse_scanwatch_args(args: Sequence[str]) -> tuple[int, str, str, str, str | None]:
    """/scanwatch [lens] [N] [TF] [EXCH] [every CADENCE] through the grammar (`grammar.SCANWATCH`).
    /list prints "top 20 on BINGX", so that spelling reads back. A second timeframe is the cadence
    as before (`4h 1h`), and so is `every 4h`. /scanwatch SCHEDULES a repeating alert, so a
    timeframe outside the push set (1m) counts as missing, and so does a cadence outside 1h/4h/1d:
    each takes its default. Never raises. Cadence defaults to cadence_for_timeframe(tf); rank to
    None (→ 'oi')."""
    got = grammar.read(grammar.SCANWATCH, list(args))
    timeframe = str(got.value("timeframe"))
    cadence = got.value("cadence") or cadence_for_timeframe(timeframe)
    return int(got.value("count")), timeframe, str(got.value("exchange")), cadence, got.value("lens")


def handle_scanwatch(
    db: Database, chat_id: int, username: str | None, lang_code: str | None, args: list[str]
) -> str:
    """Create/update a scheduled scan-digest subscription (the alert-engine cron pushes it)."""
    db.upsert_subscriber(chat_id, username, lang_code)
    top_n, timeframe, exchange, cadence, rank = _parse_scanwatch_args(args)
    rank_by = rank or "oi"
    inserted = db.add_scan_watch(chat_id, top_n, timeframe, exchange, cadence, rank_by)
    if inserted:
        # TG-WATCH-ADOPTION-BROADCAST-W1 (R4): instrument typed `/scanwatch`.
        adoption.emit_scan_watch_created(
            chat_id, top_n, timeframe, exchange, cadence,
            source=adoption.SOURCE_COMMAND, created=True,
        )
    # TG-BUTTON-UX-W1: persistent standing-scan confirmation card (shared renderer)
    # + the cadence-vs-timeframe reminder (preserves the faster-than-TF heads-up).
    card = messages.format_subscription_confirmation(
        "scanwatch", top_n=top_n, tf=timeframe, exchange=exchange, cadence=cadence,
        monthly_total=resolve_ladder(db).free_monthly,
    )
    # SCAN-RANKBY-W1: surface the lens on the confirmation when it's not the default oi.
    if rank_by != "oi":
        card = f"{card}\nLens: {rank_label(rank_by)}."
    # TG-SCANWATCH-TF-CADENCE-W1: the card states the TF re-check cadence directly; the old
    # cadence-vs-tf "repeats results" reminder (from the coarsening model) no longer applies.
    return card


def read_unscanwatch(
    args: Sequence[str],
) -> tuple[bool, tuple[int, str, str, str], remove_picker.ScanFilter]:
    """One /unscanwatch line (`grammar.UNSCANWATCH`): (removes, the digest key it names — each
    part typed or its default — and the filter of only the typed parts; empty = it named
    nothing). It removes when it names a part and is read whole (review 1 R2)."""
    got = grammar.read(grammar.UNSCANWATCH, list(args))
    top_n, timeframe = int(got.value("count")), str(got.value("timeframe"))
    exchange, rank_by = str(got.value("exchange")), str(got.value("lens") or "oi")
    only = remove_picker.ScanFilter(
        top_n=top_n if "count" in got.typed else None,
        timeframe=timeframe if "timeframe" in got.typed else None,
        exchange=exchange if "exchange" in got.typed else None,
        rank_by=rank_by if "lens" in got.typed else None,
    )
    return bool(only) and _reads_whole(got), (top_n, timeframe, exchange, rank_by), only


def handle_unscanwatch(
    db: Database, chat_id: int, username: str | None, lang_code: str | None, args: Sequence[str]
) -> str | remove_picker.Picker:
    """Remove a scheduled scan-digest subscription (matched by TOP_N/TF/EXCHANGE/lens) — the TYPED
    path. TG-UNWATCH-BUTTONS-W1: a bare /unscanwatch never reaches here; the adapter opens the
    tap-to-remove picker instead, because the all-defaults key silently missed every other row.
    TG-FORGIVING-W1: the words read through the grammar (`grammar.UNSCANWATCH`), and a miss opens
    the same picker, showing only the digests that match what was typed. A line with a word it
    cannot read removes nothing (review 1 R2): it opens that picker, filtered by what it read."""
    db.upsert_subscriber(chat_id, username, lang_code)
    removes, (top_n, timeframe, exchange, rank_by), only = read_unscanwatch(args)
    if not only:  # nothing readable: the same picker a bare /unscanwatch opens
        return remove_picker.scan_picker(db, chat_id)
    lens = "" if rank_by == "oi" else f" [{rank_label(rank_by)}]"
    if removes and db.remove_scan_watch(chat_id, top_n, timeframe, exchange, rank_by):
        return f"Removed scan digest — top {top_n} on {exchange} @ {timeframe}{lens}."
    return remove_picker.scan_picker(
        db, chat_id, only=only,
        notice_if_none=f"No scan digest found for top {top_n} on {exchange} @ {timeframe}{lens}.",
    )


def _format_scan_watch_section(scan_rows: list) -> str:
    """The scan-digest block appended to /list — empty string when there are none
    (so /list's watchlist rendering stays byte-identical for users with no digests)."""
    if not scan_rows:
        return ""
    lines = ["🔁 Scheduled scan digests:"]
    for r in scan_rows:
        # TG-UNWATCH-BUTTONS-W1: the lens is part of the digest's identity — show it when it
        # is not the default, or two digests on one TOP_N/TF/EXCH read as duplicates.
        lens = "" if r["rank_by"] == "oi" else f" · {rank_label(r['rank_by'])}"
        lines.append(
            f"  • top {r['top_n']} on {r['exchange']} @ {r['timeframe']}{lens} — every {r['cadence']}"
        )
    lines.append("Tap /unscanwatch to stop one, or /unscanwatchall to stop them all.")
    return "\n".join(lines)


def _with_scan(base: str, scan_section: str) -> str:
    """Append the scan-digest section to a /list reply (no-op when there are none)."""
    return f"{base}\n\n{scan_section}" if scan_section else base


def handle_watch(
    db: Database,
    chat_id: int,
    username: str | None,
    lang_code: str | None,
    args: Sequence[str],
) -> BatchReply:
    """TG-BATCH-WATCHLIST-W1: bulk-capable /watch. Each of COINS / TFS /
    EXCHANGES may be a single token, a list, or ``all``. Returns a
    ``BatchReply`` — if ``.confirm`` is set the async wrapper shows a
    confirmation keyboard (large expansion or `all` coins) instead of
    committing. The cap is GONE; server safety lives in the C2 fetch budget.

    TG-FORGIVING-W1: the words read through the grammar (`grammar.WATCH`) in any order; the
    exchange and alert type are typed or default. A line missing its coin or its timeframe (or
    naming only one the push schedule cannot serve) is not refused: the reply carries ``.ask``
    and its text is the watch wizard's prompt for what is missing (rule 5).
    """
    db.upsert_subscriber(chat_id, username, lang_code)

    spec = read_watch(args, check.watched_coins(db, chat_id))
    if spec.needs_coin:
        return BatchReply(messages.WATCH_COIN_PROMPT, ask=spec)
    if spec.needs_timeframe:
        return BatchReply(messages.watch_tf_prompt(spec.coin_label), ask=spec)
    return watch_spec(db, chat_id, spec)


def read_watch(args: Sequence[str], known: Sequence[str] = ()) -> WatchSpec:
    """One /watch line, read (`grammar.WATCH`). Bare: BTC 1h Binance calls (TG-COPY-DEFAULTS-
    VENUES-W1 R8, unchanged). ``known``: the coins the chat watches (G6, no coin list)."""
    if not args:
        return WatchSpec(coins=["BTC"], tfs=["1h"])
    got = grammar.read(grammar.WATCH, list(args), coins=_coin_list, known=known)
    return WatchSpec(
        coins=None if "coin" not in got.typed else list(got.value("coin")),
        tfs=None if "timeframe" not in got.typed else list(got.value("timeframe")),
        exchanges=list(got.value("exchange")),
        alert_type=str(got.value("alert_type")),
        coins_is_all="coin" in got.all_of,
        tfs_is_all="timeframe" in got.all_of,
        exchanges_is_all="exchange" in got.all_of,
    )


@dataclass
class WatchSpec:
    """One /watch, read: each dimension a list, or ``all`` (``*_is_all``). ``None`` = not yet
    given — the watch wizard asks for it (TG-FORGIVING-W1 rule 5)."""

    coins: list[str] | None
    tfs: list[str] | None
    exchanges: list[str] = field(default_factory=lambda: [DEFAULT_EXCHANGE])
    alert_type: str = DEFAULT_ALERT_TYPE
    coins_is_all: bool = False
    tfs_is_all: bool = False
    exchanges_is_all: bool = False

    @property
    def needs_coin(self) -> bool:
        return not self.coins and not self.coins_is_all

    @property
    def needs_timeframe(self) -> bool:
        return not self.tfs and not self.tfs_is_all

    @property
    def coin_label(self) -> str:
        if self.coins_is_all:
            return batch.ALL_TOKEN
        return ", ".join(coin_names.show_typed(c) for c in self.coins or ())

    def raw(self, dim: str) -> str:
        """The pending spec's raw form of one dimension (`commit_watch_batch` re-parses it)."""
        if getattr(self, f"{dim}_is_all"):
            return batch.ALL_TOKEN
        words = getattr(self, dim) or ()
        if dim == "coins" and coin_names.on():  # `$ALL` is the coin, `all` is every coin
            words = [f"${w}" if batch.is_all(w) else w for w in words]
        return ",".join(words)


def watch_spec(db: Database, chat_id: int, spec: WatchSpec) -> BatchReply:
    """Commit one complete /watch (typed, or finished in the wizard): expand, confirm a large or
    `all`-coins batch, else preflight and insert."""
    coins_raw, tfs_raw, exch_raw = spec.raw("coins"), spec.raw("tfs"), spec.raw("exchanges")
    universe = asset_universe.get_asset_universe() if spec.coins_is_all else []
    if spec.coins_is_all and not universe:
        return BatchReply(
            "⚠️ Couldn't load the asset list right now. Try specific coins, "
            "e.g. /watch BTC,ETH 1h."
        )

    try:
        coins = batch.parse_coins(coins_raw, universe)
        tfs = batch.parse_timeframes(tfs_raw)
        exchanges = batch.parse_exchanges(exch_raw)
    except ValidationError as e:
        return BatchReply(f"❌ {e}")

    combos = batch.cartesian(coins, tfs, exchanges)
    n_combos, n_coins, n_tfs, n_exch = len(combos), len(coins), len(tfs), len(exchanges)

    if batch.should_confirm(n_combos, coins_raw, _batch_threshold()):
        pending = {
            "kind": "watch",
            "coins_raw": coins_raw,
            "tfs_raw": tfs_raw,
            "exch_raw": exch_raw,
            "alert_type": spec.alert_type,
            "coins_is_all": spec.coins_is_all,
            "n_combos": n_combos,
            "n_coins": n_coins,
            "n_tfs": n_tfs,
            "n_exch": n_exch,
        }
        return BatchReply(
            messages.batch_confirm_message(
                n_combos, n_coins, n_tfs, n_exch, resolve_ladder(db).free_monthly
            ),
            confirm=True,
            pending=pending,
            combos=n_combos,
        )

    return BatchReply(
        _commit_watch_combos(
            db, chat_id, combos, n_coins, n_tfs, n_exch, spec.alert_type,
            skip_preflight=spec.coins_is_all,
        )
    )


def commit_watch_batch(db: Database, chat_id: int, pending: dict | None, choice: str) -> str:
    """Commit a confirmed batch (``choice`` ∈ {"add", "top", "cancel"}). Called
    by the inline-keyboard callback after the confirmation nudge. Re-expands
    from the stored raw spec; ``top`` clamps COINS to the Top-N most-active."""
    if not pending:
        return messages.batch_expired_message()
    if choice == "cancel":
        return messages.batch_cancelled_message()

    try:
        tfs = batch.parse_timeframes(pending["tfs_raw"])
        exchanges = batch.parse_exchanges(pending["exch_raw"])
        if choice == "top":
            coins = asset_universe.get_top_assets(batch.DEFAULT_TOP_N)
            skip_preflight = True  # Top-N coins are universe-sourced → known valid
        else:  # "add"
            coins_is_all = bool(pending.get("coins_is_all"))
            universe = asset_universe.get_asset_universe() if coins_is_all else []
            coins = batch.parse_coins(pending["coins_raw"], universe)
            skip_preflight = coins_is_all
    except ValidationError as e:
        return f"❌ {e}"

    if not coins:
        return messages.batch_expired_message()

    combos = batch.cartesian(coins, tfs, exchanges)
    return _commit_watch_combos(
        db, chat_id, combos, len(coins), len(tfs), len(exchanges),
        pending["alert_type"], skip_preflight=skip_preflight,
    )


def handle_unwatch(
    db: Database,
    chat_id: int,
    username: str | None,
    lang_code: str | None,
    args: Sequence[str],
) -> BatchReply | remove_picker.Picker:
    """TG-BATCH-WATCHLIST-W1: bulk-capable /unwatch. Each dimension is either a
    specific token (filter) or ``all`` / omitted (wildcard — no filter). So
    ``/unwatch BTC all`` removes every BTC row; ``/unwatch all 1m`` removes
    every 1m row; ``/unwatch BTC 4h`` removes BTC 4h on any exchange.

    TG-FORGIVING-W1 (rule 7): the words read through the grammar (`grammar.UNWATCH`), against
    the coins this chat watches. A coin AND a timeframe (each typed or ``all``) remove — each
    named coin's match (``/unwatch BTC ETH 4h``); less — ``/unwatch BTC`` — opens the
    tap-to-remove picker showing only the watches that match, and a filter matching none opens
    the whole picker under "Nothing matched". A line with a word it cannot read removes nothing
    (review 1 R2): it opens the picker, filtered by what it did read."""
    db.upsert_subscriber(chat_id, username, lang_code)

    removes, coins, only = read_unwatch(args, watched_coins(db, chat_id))
    if removes and not coins:
        return BatchReply(messages.batch_unwatch_message(
            db.remove_watch_batch(chat_id, timeframe=only.timeframe, exchange=only.exchange)
        ))
    if removes:
        # TG-COIN-NAMES-W1: each word against the watches as they stood when it was sent
        rows = db.list_watches(chat_id)
        removed = sum(
            db.remove_watch(chat_id, r["coin"], r["timeframe"], r["exchange"])
            for coin in coins for r in replace(only, coin=coin).among(rows)
        )
        return BatchReply(messages.batch_unwatch_message(removed))
    return remove_picker.watch_picker(
        db, chat_id, only=only, notice_if_none=messages.batch_unwatch_message(0)
    )


def _reads_whole(got: grammar.Reading) -> bool:
    """Review 1 R2 — rule 3 never widens a removal: the line has no word the command skipped (an
    unknown word, a coin the chat does not watch, a value it cannot serve)."""
    return not got.unknown and got.untracked is None and not got.unserved


def read_unwatch(
    args: Sequence[str], watched: Collection[str]
) -> tuple[bool, tuple[str, ...], remove_picker.WatchFilter]:
    """One /unwatch line, read against the coins the chat watches (`grammar.UNWATCH`): (removes,
    every coin it names, the watches it names — None = any). It removes when it is read whole
    and names a coin AND a timeframe, each typed or ``all``; otherwise the filter picks what the
    picker lists (rule 7) — its coin only when the line named one."""
    got = grammar.read(grammar.UNWATCH, list(args), coins=watched)
    coins = tuple(got.value("coin")) if "coin" in got.typed else ()
    # TIMEFRAMES (the full on-demand set), NOT the push set: REMOVAL must accept any timeframe
    # that could ever have been added, or a retired push timeframe would strand its rows.
    timeframe = got.value("timeframe") if "timeframe" in got.typed else None
    exchange = got.value("exchange") if "exchange" in got.typed else None
    removes = _reads_whole(got) and bool(
        (coins or "coin" in got.all_of) and (timeframe is not None or "timeframe" in got.all_of)
    ) and set(coins) <= set(watched)
    only = remove_picker.WatchFilter(
        coin=coins[0] if len(coins) == 1 else None, timeframe=timeframe, exchange=exchange
    )
    return removes, coins, only


# ── TG-FORGIVING-W1 CH3 — slashless commands (rule 8) and the hint line (rule 9) ──────────────
#
# Private chats only. A line that starts with a command that takes words, then names at least one
# coin, timeframe or count and no word the command does not know, runs as that `/` command — it
# goes through the very handler the `/` command reaches (`call me later` runs nothing). Any other
# private text that no prompt reply, sign-in, Others or wizard flow takes gets the approved hint
# line, at most once per 10 minutes per chat (in-process).

#: The commands a slashless line can run: each takes a coin, a timeframe or a count.
SLASHLESS_COMMANDS: Final = frozenset({
    "watch", "scan", "scanwatch", "regime", "call", "check", "funding", "unwatch", "unscanwatch",
})
_SATISFIES: Final[frozenset[grammar.Kind]] = frozenset({"coin", "timeframe", "count"})
HINT_INTERVAL_S: Final = 600.0
#: Test seam: the clock the hint's 10-minute limit reads.
_hint_clock: Callable[[], float] = time.monotonic
#: chat → when it was last sent the hint line.
_HINT_SENT: dict[int, float] = {}


def read_slashless(
    text: str, coins: Collection[str] | None, known: Collection[str] = ()
) -> str | None:
    """Rule 8: the `/` command a private slashless line means (`/watch eth 4h`), or None.

    The first word names a command in SLASHLESS_COMMANDS (any case); the rest, read by that
    command's own fields, gives at least one coin, timeframe or count and leaves no word unknown.
    A coin counts only when the bot tracks it: on `coins` (the coin list), or — when the list
    cannot be had — one of QUICK_COINS or `known` (the chat's watched coins)."""
    words = text.split()
    if not words:
        return None
    head = grammar.strip_edges(words[0]).lower()
    if head not in SLASHLESS_COMMANDS:
        return None
    rest = words[1:]
    tracked = frozenset(
        c.upper() for c in (coins if coins is not None else (*grammar.QUICK_COINS, *known))
    )
    if head == "check":
        ok = check.reads_whole_line(rest, tracked)
    else:
        got = grammar.read(grammar.COMMANDS[head], rest, coins=tracked, known=known)
        ok = got.untracked is None and not got.unknown and bool(got.typed & _SATISFIES)
    return " ".join((f"/{head}", *rest)) if ok else None


#: The free-text handler's filter: a new private text message that is not a `/` command.
FREE_TEXT: Final = (
    filters.UpdateType.MESSAGE & filters.TEXT & ~filters.COMMAND & filters.ChatType.PRIVATE
)


def _hint_due(chat_id: int) -> bool:
    """At most one hint line per chat per HINT_INTERVAL_S; records the one it allows."""
    now = _hint_clock()
    last = _HINT_SENT.get(chat_id)
    if last is not None and now - last < HINT_INTERVAL_S:
        return False
    _HINT_SENT[chat_id] = now
    return True


def _utf16(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def hint_entities() -> list[MessageEntity]:
    """The hint line's entities: its three examples as code, and nothing else (UTF-16 offsets, as
    Telegram counts them). A sender sets only formatting entities; Telegram detects `/help` as a
    command itself (review 1 R6)."""
    text = messages.FREE_TEXT_HINT
    return [
        MessageEntity(type=MessageEntity.CODE, offset=_utf16(text[:text.index(part)]),
                      length=_utf16(part))
        for part in messages.FREE_TEXT_HINT_CODE
    ]


def as_command_message(message: Message, command: str) -> Message:
    """The same message, as the `/` command it was read as — what a CommandHandler expects."""
    head = command.split(" ", 1)[0]
    out = Message(
        message_id=message.message_id, date=message.date, chat=message.chat,
        from_user=message.from_user, text=command,
        entities=(MessageEntity(type=MessageEntity.BOT_COMMAND, offset=0, length=len(head)),),
    )
    out.set_bot(message.get_bot())
    return out


def notifications_choice(args: Sequence[str]) -> bool | None:
    """/notifications: True = opt out (off / stop / mute), False = opt in (on / start / resume),
    None = neither (the usage card). TG-FORGIVING-W1: the word may stand anywhere in the line."""
    flag = grammar.read(grammar.NOTIFICATIONS, list(args)).value("toggle")
    return None if flag is None else bool(flag)


def watched_coins(db: Database, chat_id: int) -> frozenset[str]:
    """Every coin this chat watches, by the name it shows and by its stored text: the coin list
    /unwatch reads its words against."""
    return frozenset(
        str(coin).upper() for r in db.list_watches(chat_id)
        for coin in (coin_names.name(r["coin"], r["exchange"]), r["coin"])
    )


def handle_unwatchall(
    db: Database, chat_id: int, username: str | None, lang_code: str | None
) -> BatchReply:
    """TG-BATCH-WATCHLIST-W1: clear the entire watchlist — confirm first."""
    db.upsert_subscriber(chat_id, username, lang_code)
    n = db.count_watches(chat_id)
    if n == 0:
        return BatchReply(messages.unwatchall_empty_message())
    return BatchReply(
        messages.unwatchall_confirm_message(n),
        confirm=True,
        pending={"kind": "unwatchall"},
        combos=n,
    )


def commit_unwatchall(db: Database, chat_id: int) -> str:
    """Delete every watchlist row for the user (after /unwatchall confirm)."""
    removed = db.remove_all_watches(chat_id)
    return messages.unwatchall_done_message(removed)


def handle_stats(db: Database, chat_id: int, username: str | None, lang_code: str | None) -> str:
    db.upsert_subscriber(chat_id, username, lang_code)
    return admin_handle_stats(db, chat_id)


def handle_list(db: Database, chat_id: int, username: str | None, lang_code: str | None) -> str:
    db.upsert_subscriber(chat_id, username, lang_code)
    rows = db.list_watches(chat_id)
    # FEATURE-PARITY-CHANNELS-W1 CH4: /list also shows scheduled scan digests. The
    # watchlist rendering below is BYTE-UNCHANGED; the scan section is appended (and
    # is "" for users with no digests, so existing /list output is identical).
    scan_section = _format_scan_watch_section(db.list_scan_watches(chat_id))
    if not rows:
        return scan_section or messages.list_empty_message()
    # TG-BATCH-WATCHLIST-W1: watchlists are now uncapped, so a per-row dump can
    # be thousands of lines. Above the page threshold (repurposed
    # PER_USER_WATCHLIST_CAP), show a bounded grouped summary (by TF + exchange)
    # and skip per-row coverage nudges (would be N MCP fetches).
    if len(rows) > PER_USER_WATCHLIST_CAP:
        return _with_scan(
            messages.list_summary_message(
                [
                    {
                        "coin": coin_names.name(r["coin"], r["exchange"]),
                        "timeframe": r["timeframe"],
                        "exchange": r["exchange"],
                        "alert_type": r["alert_type"],
                    }
                    for r in rows
                ]
            ),
            scan_section,
        )
    # OPS-TRADE-CALL-CLUSTER-W1 CH4 — append compact per-row nudge so existing
    # subscribers see expected fire-rate for each watched combo. Same coverage
    # source as /watch (signal-performance MCP resource; cached 5min in-process).
    enriched_rows: list[dict[str, str]] = []
    for r in rows:
        nudge = ""
        try:
            est = compute_coverage_estimate(r["coin"], r["timeframe"], r["exchange"])
            nudge = format_nudge_short(est)
        except Exception as exc:  # noqa: BLE001 — bot must never crash on nudge failure
            log.warning("coverage nudge failed for /list row %s: %s", r, exc)
        enriched_rows.append({
            "coin": coin_names.show(r["coin"], r["exchange"]),
            "timeframe": r["timeframe"],
            "exchange": r["exchange"],
            "alert_type": r["alert_type"],
            "nudge": nudge,
        })
    return _with_scan(messages.list_message(enriched_rows, cap=PER_USER_WATCHLIST_CAP), scan_section)


# ── telegram framework adapters ─────────────────────────────────


def _maybe_fire_first_command_event(db: Database, chat_id: int) -> None:
    """ACTIVATION-FUNNEL-AUDIT-W1 (2026-05-28): fire `tg_bot_first_command`
    (funnel stage 11) the FIRST time a subscriber issues any non-/start
    command. Dedup via `subscribers.first_command_fired_at` column: once-set,
    never re-emitted for the same chat_id. Q-C Option α: event lands in
    `/var/log/algovault-bot/alerts.log` as JSON line; snapshot reader greps
    for `"event": "tg_bot_first_command"` within window.

    Fail-open: any DB or log error is swallowed so the command handler still
    reaches reply_text(). The funnel emit is OBSERVATIONAL — it must not
    block user-visible bot behavior.
    """
    try:
        if db.get_first_command_fired_at(chat_id) is not None:
            return  # already fired for this subscriber; dedup
        now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
        db.set_first_command_fired_at(chat_id, now_iso)
        log_alert_event("tg_bot_first_command", chat_id=chat_id)
    except Exception as e:  # pragma: no cover — fail-open
        logging.warning("tg_bot_first_command emit failed for chat_id=%s: %s", chat_id, e)


def should_send_first_watch_nudge(db: Database, chat_id: int) -> bool:
    """TG-WATCH-ADOPTION-BROADCAST-W1 (R1): a subscriber is eligible for the
    one-time first-watch onboarding nudge iff they have ZERO engagement
    (no watch + no scan) AND the nudge has never been sent to them.

    Pure (no env / no network) so the dedup + segment logic is unit-tested
    directly. The caller separately gates the actual SEND on
    ``adoption.adoption_broadcasts_live()`` (the go-live flag)."""
    if db.get_first_watch_nudge_sent_at(chat_id) is not None:
        return False
    return not db.has_any_engagement(chat_id)


def handle_adoption_watch_tap(
    db: Database, chat_id: int, username: str | None, lang_code: str | None, data: str
) -> str | None:
    """Pure logic for a one-tap watch button (TG-WATCH-ADOPTION-BROADCAST-W1).
    Parses callback_data, creates the watch, emits the source-attributed
    ``watch_created`` event, pins the onboarding dedup flag on conversion, and
    returns the confirmation toast (≤200 chars). None on a malformed payload."""
    parsed = adoption.parse_watch_callback(data)
    if parsed is None:
        return None
    coin, tf, exch, source = parsed
    db.upsert_subscriber(chat_id, username, lang_code)
    # TG-COIN-NAMES-W1: the button holds a stored text; a watch that shows its name is that watch.
    name = coin_names.show(coin, exch)
    coin = _watched_texts(db, chat_id).get((name, tf, exch), coin)
    created = db.add_watch(chat_id, coin, tf, exch, DEFAULT_ALERT_TYPE)
    adoption.emit_watch_created(chat_id, coin, tf, exch, source, created)
    if source == adoption.SOURCE_ONBOARDING and db.get_first_watch_nudge_sent_at(chat_id) is None:
        db.mark_first_watch_nudge_sent(
            chat_id, datetime.now(timezone.utc).isoformat(timespec="seconds")
        )
    if created:
        return f"✅ Watching {name} {tf} on {exch} — I'll ping you when the verdict flips."
    return f"👁 You're already watching {name} {tf} on {exch}."


def handle_adoption_scanwatch_tap(
    db: Database, chat_id: int, username: str | None, lang_code: str | None, data: str
) -> str | None:
    """Pure logic for the one-tap 'set a standing scan' button. Creates a
    default scan_watch, emits ``scan_watch_created``, returns the toast."""
    source = adoption.parse_scanwatch_callback(data)
    if source is None:
        return None
    db.upsert_subscriber(chat_id, username, lang_code)
    created = db.add_scan_watch(
        chat_id,
        adoption.SCANWATCH_DEFAULT_TOP_N,
        adoption.SCANWATCH_DEFAULT_TF,
        adoption.SCANWATCH_DEFAULT_EXCHANGE,
        adoption.SCANWATCH_DEFAULT_CADENCE,
    )
    adoption.emit_scan_watch_created(
        chat_id,
        adoption.SCANWATCH_DEFAULT_TOP_N,
        adoption.SCANWATCH_DEFAULT_TF,
        adoption.SCANWATCH_DEFAULT_EXCHANGE,
        adoption.SCANWATCH_DEFAULT_CADENCE,
        source=source,
        created=created,
    )
    if created:
        # TG-ADOPTION-CONFIRM-MSG-W1: state the real re-check cadence — Approach B
        # dispatches on the scan_watch's TIMEFRAME, not the (vestigial) cadence column,
        # so "every 1h" was stale. The default TF (15m) is the true re-check interval.
        return (
            f"✅ Standing scan set — top {adoption.SCANWATCH_DEFAULT_TOP_N}, "
            f"re-checked every {adoption.SCANWATCH_DEFAULT_TF}. See /list."
        )
    return "📡 You already have this standing scan. See /list."


# TG-ADOPTION-CONFIRM-MSG-W1 — the one-tap adoption buttons answer with a transient
# toast (≤200 chars, vanishes). These pure builders render the SAME persistent
# confirmation card as the typed /watch and /scanwatch paths (shared renderer →
# tap==type parity) so the callback can ALSO send a durable message.
def adoption_scanwatch_confirmation_card(monthly_total: int) -> str:
    """Full confirmation card for the one-tap 'set a standing scan' button. The
    button always creates the DEFAULT standing scan, so the params are constants."""
    return messages.format_subscription_confirmation(
        "scanwatch",
        top_n=adoption.SCANWATCH_DEFAULT_TOP_N,
        tf=adoption.SCANWATCH_DEFAULT_TF,
        exchange=adoption.SCANWATCH_DEFAULT_EXCHANGE,
        monthly_total=monthly_total,
        cadence=adoption.SCANWATCH_DEFAULT_CADENCE,
    )


def adoption_watch_confirmation_card(data: str, monthly_total: int) -> str | None:
    """Full confirmation card for the one-tap watch button. None on a malformed
    payload — mirrors ``handle_adoption_watch_tap``'s guard so the callback stays
    symmetric (no card sent when nothing was created)."""
    parsed = adoption.parse_watch_callback(data)
    if parsed is None:
        return None
    coin, tf, exch, _source = parsed
    return messages.format_subscription_confirmation(
        "watch", coin=coin_names.show(coin, exch), tf=tf, exchange=exch, mode=DEFAULT_ALERT_TYPE,
        monthly_total=monthly_total,
    )


def _user_meta(update: Update) -> tuple[int, str | None, str | None]:
    chat = update.effective_chat
    user = update.effective_user
    chat_id = chat.id if chat else 0
    username = user.username if user else None
    lang = user.language_code if user else None
    return chat_id, username, lang


async def _send_picker(message: Message, picker: remove_picker.Picker) -> None:
    """TG-UNWATCH-BUTTONS-W1: reply with a picker's text + its keyboard (None = no buttons)."""
    await message.reply_text(picker.text, reply_markup=picker.markup, disable_web_page_preview=True)


def register_handlers(app: Application, db: Database) -> None:
    def _record_acquisition_source(
        chat_id: int, username: str | None, lang: str | None, src_raw: str
    ) -> None:
        """First-touch acquisition-channel write. Fail-soft, but COUNTABLE.

        /start is the entire first impression, so nothing here may raise into it —
        the same contract the ref_ path already states ("a blip never blocks
        /start"). But per this repo's dark-guard law a swallowed failure must stay
        observable, so the except branch bumps a counter as well as logging: a
        guard that exits quietly on every failure is indistinguishable from one
        that is working and simply never fires.

        The upsert comes first because the UPDATE is guarded on the row existing —
        without it a src-only /start would update zero rows and silently lose the
        tag. Same "ensure the row" step _handle_ref_start does for the bonus credit.
        """
        global _acquisition_write_failures
        source = normalize_acquisition_source(src_raw)
        try:
            db.upsert_subscriber(chat_id, username, lang)
            first_touch = db.set_acquisition_source_first_touch(chat_id, source)
        except Exception:
            _acquisition_write_failures += 1
            log.exception(
                '{"event": "start_source_write_failed", "chat_id": %d, "source": "%s"}',
                chat_id,
                source,
            )
            return
        # A raw tag is operator-authored and public (it rides a shareable link), so
        # logging the NORMALISED value is PII-safe. The raw value is never logged —
        # default-deny means an attacker-crafted tag never reaches the log either.
        log.info(
            '{"event": "start_source_param_received", "chat_id": %d, '
            '"source": "%s", "first_touch": %s}',
            chat_id,
            source,
            "true" if first_touch else "false",
        )

    def _acquisition_source_or_none(chat_id: int) -> str | None:
        """Stored first-touch source for CTA carriage, fail-soft.

        GROWTH-TG-CHANNEL-ACQUISITION-W1 (CH2). A read failure must degrade to the
        pre-wave URL, never to a broken /start — so this returns None on any error,
        which signup_url() renders byte-identically to before this wave.
        """
        try:
            return db.get_acquisition_source(chat_id)
        except Exception:
            log.exception(
                '{"event": "acquisition_source_read_failed", "chat_id": %d}', chat_id
            )
            return None

    def _picker_above_tier(chat_id: int) -> str | None:
        """The rung this chat is ALREADY on, so the picker never sells it back to them.

        A thin DB-reading shell over `quota.picker_above_tier`, which owns the RULE — including
        the one that matters, that only a FRESH MIRROR may withhold a rung. Read that docstring
        before changing anything here; this function must never grow a second copy of it.

        Fail-soft, deliberately: a DB read error returns None, which renders the FULL ladder. The
        worst case is re-offering a subscriber the plan they already hold, which is a recoverable
        annoyance; the alternative failure — hiding a rung from someone willing to buy it — is a
        lost sale that announces nothing. Same direction as every other fallback in this lane.
        """
        try:
            return picker_above_tier(get_quota_state(db, chat_id))
        except Exception:
            log.exception('{"event": "picker_tier_read_failed", "chat_id": %d}', chat_id)
            return None

    def _is_signed_in(chat_id: int) -> bool:
        """Whether this chat holds a linked key — `/start` shows 🔑 Sign In only when it does not.

        Fail-soft toward SHOWING the button: a read error returns False, and the worst case is a
        signed-in chat seeing a button it does not need."""
        try:
            row = db.get_subscriber(chat_id)
        except Exception:
            log.exception('{"event": "signin_state_read_failed", "chat_id": %d}', chat_id)
            return False
        return bool(row is not None and row["linked_api_key"])

    async def _start_token(
        update: Update, chat_id: int, username: str | None, lang: str | None, token: str
    ) -> bool:
        """TG-SIGNIN-W1-R2 CH1 — `/start tgl_<token>`, from the after-payment page's Open Telegram
        button: sign THIS chat in with the paid key the one-time token stands for.

        (a) A group or supergroup BURNS the token — redeemed, the answer dropped, nothing linked —
            then gets B8: a token readable by a whole group is spent before anyone can use it.
        (b) Otherwise the `/start` message is deleted (never blocking), the chat is recorded
            (`upsert_subscriber` — before the redeem, as `link_with_key` records it before it
            validates, so a database failure here leaves the token unspent) and the token redeemed:
              OK            -> the linker's own steps — `link_subscriber`, the quota line — then
                               B10. Never validate-key: its Stripe search can miss a key in its
                               first minute, and this key arrives in it.
              INVALID       -> a chat already signed in gets B3 (a second tap on the same button);
                               any other chat gets B2, whose ForceReply must stay the last message.
              INDETERMINATE -> the existing retry text; the route left the token redeemable.

        The attempt limit (`signin.LIMITER`) is not consulted: a token carries 128 random bits and
        an unknown one costs one indexed lookup. Returns whether `/start` goes on to the
        first-watch nudge — False after B8 and B2, as on the `auth_` group and prompt paths.

        🛑 NEVER LOG THE TOKEN OR THE KEY. Events carry the chat id and the redeem status only.
        Once the token is taken a failure ends the update here — logged with the chat id only,
        then `ApplicationHandlerStop`, so no later handler can see the payload, let alone echo it
        (the same guard as `signin.on_text`, review 1 finding 2).
        """
        message, chat = update.message, update.effective_chat
        if message is None:
            return False
        try:
            if signin.is_group(chat):  # (a)
                burned = await asyncio.to_thread(signin_token.redeem, token)
                log.info(
                    '{"event": "signin_token_burned_in_group", "chat_id": %d, "status": "%s"}',
                    chat_id,
                    burned.status,
                )
                await signin.refuse_in_group(message)
                return False
            await signin.try_delete(message)  # (b)
            db.upsert_subscriber(chat_id, username, lang)
            got = await asyncio.to_thread(signin_token.redeem, token)
            log.info(
                '{"event": "signin_token_redeemed", "chat_id": %d, "status": "%s", '
                '"reason": "%s"}',
                chat_id,
                got.status,
                got.reason,
            )
            if got.status == "OK" and got.api_key and got.tier and got.email_masked:
                previous_tier, is_new_link = db.link_subscriber(chat_id, got.api_key, got.tier)
                log.info(
                    '{"event": "link_ok", "chat_id": %d, "tier": "%s", "is_new_link": %s, '
                    '"previous_tier": "%s", "source": "token"}',
                    chat_id,
                    got.tier,
                    "true" if is_new_link else "false",
                    previous_tier or "null",
                )
                quota_line = signin.plan_quota_line(db, chat_id, got.api_key, got.tier)
                await message.reply_text(
                    messages.link_signed_in_message(got.tier, got.email_masked, quota_line),
                    disable_web_page_preview=True,
                    do_quote=False,
                )
                return True
            if got.status == "INVALID":
                row = db.get_subscriber(chat_id)
                if row is not None and row["linked_api_key"]:
                    quota_line = signin.plan_quota_line(
                        db, chat_id, row["linked_api_key"], effective_tier(row).tier or ""
                    )
                    # The label projects from the ONE tier derivation, after the read above
                    # refreshed the mirror.
                    tier = effective_tier(db.get_subscriber(chat_id)).tier
                    if tier:
                        await message.reply_text(
                            messages.link_already_linked_message(tier, quota_line),
                            disable_web_page_preview=True,
                            do_quote=False,
                        )
                        return True
                await signin.send_prompt(message, chat)
                return False
            await message.reply_text(
                messages.link_could_not_verify_message(),
                disable_web_page_preview=True,
                do_quote=False,
            )
            return True
        except Exception:  # noqa: BLE001 — a taken token must never reach another handler
            log.exception('{"event": "signin_token_failed", "chat_id": %d}', chat_id)
            raise ApplicationHandlerStop from None

    async def _start(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if update.message is None:
            return
        chat_id, username, lang = _user_meta(update)
        # BOT-W2: detect deep-link param `/start auth_<api_key>`.
        # NEVER log args[0] value at INFO — it may carry the api_key, or (TG-SIGNIN-W1-R2) a
        # one-time sign-in token.
        args = ctx.args or []
        # GROWTH-TG-CHANNEL-ACQUISITION-W1 (CH1): peel any `-src_<channel>` suffix
        # BEFORE dispatch, so `payload` below is byte-identical to what the auth_ /
        # ref_ / plain branches saw prior to this wave for every link that carries
        # no source tag. The three branches are otherwise untouched.
        raw_payload = args[0] if args and isinstance(args[0], str) else ""
        # TG-STOP-PAUSE-W1 — ANY /start resumes a paused chat. A payload (sign-in, source,
        # referral) then runs exactly as before; only a bare /start answers "Resumed" in place of
        # the welcome (below).
        resumed = resume_on_start(db, chat_id)
        payload, src_raw = parse_start_payload(raw_payload)
        if src_raw is not None:
            _record_acquisition_source(chat_id, username, lang, src_raw)
        args = [payload] if payload else []
        if args and isinstance(args[0], str) and args[0].startswith(_AUTH_PREFIX):
            api_key = args[0][len(_AUTH_PREFIX):]
            log.info(
                '{"event": "start_auth_param_received", "chat_id": %d, '
                '"has_param": true, "param_kind": "auth", "param_len": %d}',
                chat_id,
                len(api_key),
            )
            # TG-SIGNIN-W1 R1.2 — the deep link carries a key too, so it gets sign-in's (a) and
            # (b): a group is refused and never linked (a key typed where a group reads it), and
            # the message holding the key is deleted — never blocking — before the existing path.
            if signin.is_group(update.effective_chat):
                log.info('{"event": "signin_refused_group", "chat_id": %d}', chat_id)
                await signin.refuse_in_group(update.message)
                return
            await signin.try_delete(update.message)
            reply = handle_link(db, chat_id, username, lang, api_key)
            # Link-confirmation replies are plain text.
            await update.message.reply_text(reply, disable_web_page_preview=True)
        elif args and isinstance(args[0], str) and signin_token.TOKEN_RE.fullmatch(args[0]):
            # TG-SIGNIN-W1-R2 CH1 — the after-payment page's Open Telegram button. Only this exact
            # shape is redeemed; any other `tgl_` text falls through to the plain welcome.
            if not await _start_token(update, chat_id, username, lang, args[0]):
                return
        elif args and args[0] == signin.START_PAYLOAD:
            # TG-SIGNIN-W1 R1.2 — `/start signin`, the target of B8's "Open private chat". The
            # prompt's ForceReply must stay the LAST message, so nothing follows it here (the
            # first-watch nudge below would take the reply field).
            await signin.send_prompt(update.message, update.effective_chat)
            return
        elif args and args[0] == keyboards.CHECK_START_PAYLOAD:
            # TG-CHECK-W1 — `/start check`, the target of the group pointer's button: the coin
            # buttons. A /start is proof of an unblock, as on the welcome path; nothing else runs.
            db.upsert_subscriber(chat_id, username, lang)
            db.unmark_subscriber_blocked(chat_id)
            await _check_in(update, chat_id, [])
            return
        elif args and isinstance(args[0], str) and args[0].startswith(_REF_PREFIX):
            # TG-REFERRAL-W1: ?start=ref_<CODE> — record the referral + grant the
            # referee bonus, then onboard. The engine enforces one-grant-per-tg +
            # self-referral refusal; this path is fail-soft (a blip never blocks /start).
            ref_code = args[0][len(_REF_PREFIX):].upper()
            await _handle_ref_start(update, chat_id, username, lang, ref_code)
        else:
            # TG-COPY-DEFAULTS-VENUES-W1 (R1/F2): WELCOME is plain text now (no HTML
            # tags) — send WITHOUT parse_mode so the plain track-record domain auto-links.
            reply = handle_start(db, chat_id, username, lang)
            if resumed and not raw_payload:
                # TG-STOP-PAUSE-W1 — a bare /start from a paused chat: "Resumed" INSTEAD of the
                # welcome (approved copy). `handle_start` above still ran for its upsert + unblock.
                await update.message.reply_text(messages.RESUMED, disable_web_page_preview=True)
            else:
                # TG-BUTTON-UX-W1 (C4): append the inline button menu.
                # GROWTH-TG-PLAN-PICKER-W1 R4: ⬆️ Upgrade is a callback (`mnu:upgrade`) now, so
                # the menu is static and the acquisition source is threaded at the CALLBACK
                # instead — which is where the chat_id is, and where the picker's four URLs are
                # actually built.
                # TG-SIGNIN-W1 R1.1: 🔑 Sign In rides the menu for a chat that is not signed in.
                await update.message.reply_text(
                    reply, disable_web_page_preview=True,
                    reply_markup=keyboards.main_menu_kb(signin=not _is_signed_in(chat_id)),
                )
        # TG-WATCH-ADOPTION-BROADCAST-W1 (R1): fire the one-time first-watch
        # nudge for a 0-engagement sub right after /start. Gated by the go-live
        # flag; deduped via first_watch_nudge_sent_at (mark only on success).
        await _maybe_send_first_watch_nudge(update, chat_id)

    async def _maybe_send_first_watch_nudge(update: Update, chat_id: int) -> None:
        if update.message is None:
            return
        if not adoption.adoption_broadcasts_live():
            return
        if not should_send_first_watch_nudge(db, chat_id):
            return
        try:
            await update.message.reply_text(
                adoption.FIRST_WATCH_NUDGE_TEXT,
                reply_markup=adoption.onboarding_keyboard(),
                disable_web_page_preview=True,
            )
            now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
            db.mark_first_watch_nudge_sent(chat_id, now_iso)
            log_alert_event(
                "first_watch_nudge_sent", chat_id=chat_id, source="onboarding_start"
            )
        except Exception as e:  # noqa: BLE001 — never break /start on a nudge failure
            log.warning("first-watch nudge send failed chat_id=%s: %s", chat_id, e)

    async def _handle_ref_start(
        update: Update, chat_id: int, username: str | None, lang: str | None, ref_code: str
    ) -> None:
        """TG-REFERRAL-W1: a ?start=ref_<CODE> join — attribute via the engine,
        grant the referee bonus (engine-confirmed; one-grant-per-tg + self-ref
        refused server-side), then onboard. Fail-soft: a referral-engine blip never
        blocks onboarding (the standard welcome always sends)."""
        if update.message is None:
            return
        db.upsert_subscriber(chat_id, username, lang)  # ensure the row for the bonus credit
        log.info(
            '{"event": "start_ref_param_received", "chat_id": %d, "ref_code": "%s"}',
            chat_id,
            ref_code[:16],  # a referral code is public (shareable); PII-safe
        )
        res = referral_client.attribute(ref_code, chat_id)
        if res and res.get("recorded") and int(res.get("bonus_calls", 0) or 0) > 0:
            bonus = int(res["bonus_calls"])
            db.grant_referral_bonus(chat_id, bonus)
            code_data = referral_client.get_code(chat_id)  # the referee's own terms (+ their link, C3)
            terms = (code_data or {}).get("terms", {})
            await update.message.reply_text(
                referral.format_ref_join_greeting(
                    bonus, terms, resolve_ladder(db).free_monthly, lang
                ),
                disable_web_page_preview=True,
            )
            log_alert_event("tg_referral_join", chat_id=chat_id, lang_code=lang)
            # C3 compounding loop: the referee instantly becomes a referrer — show
            # THEIR own link + Share so this ring seeds the next (the K-factor loop).
            if code_data:
                await _send_referral_card(update.message, code_data, lang)
        # Onboard everyone (granted or not) with the standard welcome.
        welcome = handle_start(db, chat_id, username, lang)
        # TG-COPY-DEFAULTS-VENUES-W1: WELCOME is plain text now (no HTML).
        await update.message.reply_text(
            welcome, disable_web_page_preview=True
        )

    async def _help(update: Update, _ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if update.message is None:
            return
        chat_id, username, lang = _user_meta(update)
        _maybe_fire_first_command_event(db, chat_id)
        reply = handle_help(db, chat_id, username, lang)
        # TG-SCANWATCH-TF-CADENCE-W1 (B): the Upgrade CTA is an inline button, not a raw URL in
        # the body. GROWTH-TG-PLAN-PICKER-W1 R4: that one button became the four-SKU picker, and
        # a LINKED payer sees only what is actually above them (`_picker_above_tier`).
        # TG-SIGNIN-W1 R1.1: the 🔑 Sign In row sits above the picker, which is passed unchanged.
        await update.message.reply_text(
            reply, disable_web_page_preview=True,
            reply_markup=keyboards.with_signin_row(keyboards.plan_picker_kb(
                resolve_ladder(db), "help_message",
                _acquisition_source_or_none(chat_id),
                above_tier=_picker_above_tier(chat_id),
            )),
        )

    async def _send_referral_card(message: Message, code_data: dict, lang: str | None) -> None:
        """Render the /referral body + a one-tap Share url-button. Reused by the
        /referral command and the C3 ref-join compounding prompt (DRY)."""
        body = referral.format_referral_body(code_data, lang)
        share_text = referral.format_share_text(code_data.get("terms", {}), lang)
        share_url = referral.build_share_url(str(code_data.get("deep_link", "")), share_text)
        keyboard = InlineKeyboardMarkup(
            [[InlineKeyboardButton(referral.share_button_label(lang), url=share_url)]]
        )
        await message.reply_text(body, reply_markup=keyboard, disable_web_page_preview=True)

    async def _referral(update: Update, _ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """TG-REFERRAL-W1: show the user's referral code, deep link, stats + a
        one-tap Share button (double-sided framing from the engine SoT terms)."""
        if update.message is None:
            return
        chat_id, username, lang = _user_meta(update)
        _maybe_fire_first_command_event(db, chat_id)
        db.upsert_subscriber(chat_id, username, lang)
        code_data = referral_client.get_code(chat_id)
        if code_data is None:
            await update.message.reply_text(
                referral.format_referral_unavailable(lang), disable_web_page_preview=True
            )
            return
        # REFERRAL-PARITY-NOTIFS-W1 / C2: cache code→chat_id so the notification drain
        # can resolve a pending TG row (keyed by code) to this chat locally.
        ref_code = code_data.get("code")
        if isinstance(ref_code, str) and ref_code:
            db.set_referral_code(chat_id, ref_code)
        await _send_referral_card(update.message, code_data, lang)
        log_alert_event("tg_referral_shown", chat_id=chat_id, lang_code=lang)

    async def _menu(update: Update, _ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """TG-BUTTON-UX-W1 (C4): re-render the inline button menu on demand."""
        if update.message is None:
            return
        await update.message.reply_text(
            "📋 AlgoVault — tap to act:", reply_markup=keyboards.main_menu_kb()
        )

    async def _on_menu_callback(update: Update, _ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """Main-menu buttons that map to existing handlers (Watch/Scan are the wizards'
        OWN entry_points). mnu:regime/call need a coin → the handler's no-arg usage reply
        guides the user to type it.

        GROWTH-TG-PLAN-PICKER-W1 R4 adds `mnu:upgrade` (the ⬆️ Upgrade button, formerly a
        single-SKU url button) and attaches the picker to `mnu:help` as well. That second part
        closes a real inconsistency: `/help` typed as a command carried the Upgrade CTA and the
        SAME help text reached through the menu button did not, so which surface a user tapped
        decided whether they were ever shown a price.
        """
        q = update.callback_query
        if q is None or q.data is None or q.from_user is None:
            return
        await q.answer()
        u = q.from_user
        cid, un, lg = u.id, u.username, u.language_code
        _maybe_fire_first_command_event(db, cid)
        action = q.data.split(":", 1)[1]
        # V2 CH1 R3 — the money lanes return `str | MoneyNotice`, so the local that
        # carries their answer is a union too. `send_reply` unwraps it below.
        text: str | MoneyNotice
        # The picker rides ONE campaign per surface, so the funnel can tell them apart.
        markup: InlineKeyboardMarkup | None = None
        if action == "upgrade":
            text = messages.plan_picker_text(
                resolve_ladder(db), above_tier=_picker_above_tier(cid)
            )
            markup = keyboards.plan_picker_kb(
                resolve_ladder(db), "start_welcome",
                _acquisition_source_or_none(cid),
                above_tier=_picker_above_tier(cid),
            )
        elif action == "list":
            text = handle_list(db, cid, un, lg)
        elif action == "help":
            text = handle_help(db, cid, un, lg)
            # TG-SIGNIN-W1 R1.1: the same /help surface as the typed command, so the same
            # 🔑 Sign In row — two routes to one help text must not disagree about its buttons.
            markup = keyboards.with_signin_row(keyboards.plan_picker_kb(
                resolve_ladder(db), "help_message",
                _acquisition_source_or_none(cid),
                above_tier=_picker_above_tier(cid),
            ))
        elif action == "funding":
            text = handle_funding(db, cid, un, lg, [])
        elif action == "regime":
            text = handle_regime(db, cid, un, lg, [])
        elif action == "call":
            text = handle_call(db, cid, un, lg, [])
        else:
            return
        if isinstance(q.message, Message):
            # V2 CH1 R3 — `q.message` and NOT `q`: this site deliberately posts a NEW message
            # below the menu rather than editing it. `send_reply` picks reply-vs-edit from the
            # target's type, so passing the Message preserves that exactly. `markup` is the menu
            # keyboard and rides as `extra_markup`, which a MoneyNotice's own picker OVERRIDES —
            # when the answer to /scan is "you are out of alerts", the plan picker is what the
            # user needs and a menu must never displace it.
            await send_reply(q.message, text, extra_markup=markup)

    async def _on_stars_interest(update: Update, _ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """⭐ Pay with Stars — GROWTH-TG-STARS-DEMAND-PROBE-W1 R3.

        🛑 THIS TAKES NO PAYMENT. It answers a toast and writes one row. The Stars checkout is
        deferred behind the counter this feeds; building the rail first would be building on an
        opinion, which is the class this wave retires.

        🛑 IT NEVER SENDS A SECOND MESSAGE. `q.answer(text=...)` is a TOAST — it appears over the
        chat and leaves nothing behind. A probe that replies in-channel becomes a nag, and the
        one thing that would poison this measurement is users learning that tapping ⭐ costs them
        a notification.

        Fail-soft: a write failure still answers the toast. The user asked a question and
        deserves the answer; losing one row of a demand counter is not worth a visibly broken
        button, and the failure is logged where the operator can see it.
        """
        q = update.callback_query
        if q is None or q.data is None or q.from_user is None:
            return
        await q.answer(text=STARS_INTEREST_TOAST, show_alert=False)
        u = q.from_user
        # The campaign rides the payload after the second colon when it fitted in 64 bytes.
        parts = q.data.split(":", 2)
        campaign = parts[2] if len(parts) > 2 and parts[2] else None
        try:
            db.upsert_subscriber(u.id, u.username, u.language_code)
            _maybe_fire_first_command_event(db, u.id)
            db.record_interest(
                STARS_INTEREST_KIND, u.id, campaign, datetime.now(timezone.utc).isoformat()
            )
        except Exception:
            log.exception('{"event": "stars_interest_write_failed", "chat_id": %d}', u.id)
            return
        log_alert_event("tg_stars_interest", chat_id=u.id, lang_code=u.language_code)

    async def _on_pay_monthly(update: Update, _ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """`Pay monthly instead` — PRICING-PREPAID-FIRST-BOT-W1.

        Swaps the tapped message's plan picker for `keyboards.plan_picker_monthly_kb`. The TEXT
        stays: this edits the keyboard only, and every row that is not the picker's (the 🔑 Sign
        In row above /help's picker) stays where it was (`keyboards.swap_in_picker`).

        🛑 ONLY THE CAMPAIGN COMES FROM THE CALLBACK DATA. `above_tier` and the utm_medium source
        are recomputed from state, never from the payload, through the fail-soft helpers every
        picker surface uses — so a tap can never sell a rung already held or mis-tag a channel.

        WHOSE state (review 1 F3). In a private chat the chat IS the tapper, and both come from
        that one id. In a GROUP they are two identities, and the picker being replaced may have
        been rendered for either: the ⬆️ menu renders for the tapper (`_on_menu_callback`:
        from_user.id), /upgrade and /help for the chat (`_user_meta`: effective_chat.id). The swap
        edits a message every member sees and a signup link names no chat, so:

            above_tier = the HIGHER rung of the chat's and the tapper's (ladder order, None lowest;
                         `quota.higher_picker_rung`) — never re-offer what either already holds
            source     = the chat's acquisition source, else the tapper's

        A free member tapping a paid group's picker may therefore see fewer monthly rungs than
        the 6-month view offered them; that direction is accepted (ruling 2026-12-14).

        Refuses, never throws: no campaign (it did not fit the payload) means no truthful
        utm_campaign, so the message is left as it is; a failed edit (e.g. a second tap, "message
        is not modified") is logged and dropped.
        """
        q = update.callback_query
        if q is None or q.data is None:
            return
        await q.answer()
        match = re.match(keyboards.PAY_MONTHLY_PATTERN, q.data)
        campaign = match.group(1) if match else None
        chat = update.effective_chat
        cid = chat.id if chat is not None else (q.from_user.id if q.from_user else 0)
        uid = q.from_user.id if q.from_user is not None else cid
        if not campaign:
            log.warning(
                '{"event": "pay_monthly_without_campaign", "chat_id": %d, "data": %s}',
                cid, json.dumps(q.data),
            )
            return
        source = _acquisition_source_or_none(cid)
        above = _picker_above_tier(cid)
        if uid != cid:
            # A group: the tapper is a second identity (see the docstring). A private chat never
            # reaches here, so its two reads and its result are exactly what they were.
            source = source or _acquisition_source_or_none(uid)
            above = higher_picker_rung(above, _picker_above_tier(uid))
        monthly = keyboards.plan_picker_monthly_kb(
            resolve_ladder(db), campaign, source, above_tier=above
        )
        current = q.message.reply_markup if isinstance(q.message, Message) else None
        try:
            await q.edit_message_reply_markup(
                reply_markup=keyboards.swap_in_picker(current, monthly)
            )
        except Exception as e:  # noqa: BLE001 — e.g. "message is not modified"; log + drop
            log.warning("pay-monthly edit failed chat_id=%s err=%s", cid, e)

    async def _upgrade(update: Update, _ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """`/upgrade` — the plan picker as a first-class command. GROWTH-TG-PLAN-PICKER-W1 R4.

        Before this, asking "what does it cost?" meant running /start and finding a button, or
        hitting the wall. A curated command puts the ladder two taps from the `/` menu.

        A LINKED payer gets `above_tier`, so a Starter sees only Pro and a Pro sees the
        top-of-ladder sentence with no buttons — `plan_picker_kb` returns None on exactly the
        branch where `plan_picker_text` stops offering anything.
        """
        if update.message is None:
            return
        chat_id, username, lang = _user_meta(update)
        db.upsert_subscriber(chat_id, username, lang)
        _maybe_fire_first_command_event(db, chat_id)
        above = _picker_above_tier(chat_id)
        await update.message.reply_text(
            messages.plan_picker_text(resolve_ladder(db), above_tier=above),
            disable_web_page_preview=True,
            reply_markup=keyboards.plan_picker_kb(
                resolve_ladder(db), "upgrade_command",
                _acquisition_source_or_none(chat_id),
                above_tier=above,
            ),
        )

    async def _notifications(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """REFERRAL-PARITY-NOTIFS-W1 / C2: toggle referral join/earnings notifications
        (default-ON). `/notifications off | on`; no arg → usage. Writes the engine's
        notify_opt_out (the single source of truth across TG + email)."""
        if update.message is None:
            return
        chat_id, username, lang = _user_meta(update)
        _maybe_fire_first_command_event(db, chat_id)
        db.upsert_subscriber(chat_id, username, lang)
        opt_out = notifications_choice(ctx.args or [])
        if opt_out is not None:
            referral_client.set_notify_pref(chat_id, opt_out)
        await update.message.reply_text(referral.format_notifications_toggle(opt_out, lang))

    async def _scan(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if update.message is None:
            return
        chat_id, username, lang = _user_meta(update)
        _maybe_fire_first_command_event(db, chat_id)
        args = ctx.args or []
        reply = handle_scan(db, chat_id, username, lang, args)
        await send_reply(update.message, reply)

    async def _scanwatch(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if update.message is None:
            return
        chat_id, username, lang = _user_meta(update)
        _maybe_fire_first_command_event(db, chat_id)
        args = ctx.args or []
        reply = handle_scanwatch(db, chat_id, username, lang, args)
        await update.message.reply_text(reply, disable_web_page_preview=True)

    async def _unscanwatch(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if update.message is None:
            return
        chat_id, username, lang = _user_meta(update)
        args = ctx.args or []
        if not args:
            # TG-UNWATCH-BUTTONS-W1: bare → tap-to-remove picker (never the all-defaults key).
            db.upsert_subscriber(chat_id, username, lang)
            await _send_picker(update.message, remove_picker.scan_picker(db, chat_id))
            return
        reply = handle_unscanwatch(db, chat_id, username, lang, args)
        if isinstance(reply, remove_picker.Picker):  # TG-FORGIVING-W1: a miss lists what matches
            await _send_picker(update.message, reply)
            return
        await update.message.reply_text(reply, disable_web_page_preview=True)

    async def _unscanwatchall(update: Update, _ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if update.message is None:
            return
        chat_id, username, lang = _user_meta(update)
        db.upsert_subscriber(chat_id, username, lang)
        await _send_picker(update.message, remove_picker.open_unscanwatchall(db, chat_id))

    async def _on_unscanwatchall_callback(update: Update, _ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """Handles the /unscanwatchall [Yes, stop all] / [Cancel] taps."""
        query = update.callback_query
        if query is None or query.data is None:
            return
        await query.answer()
        chat_id = query.from_user.id if query.from_user else 0
        text = remove_picker.commit_unscanwatchall(db, chat_id, query.data.split(":")[-1])
        try:
            await query.edit_message_text(text)
        except Exception as e:  # noqa: BLE001 — message may be uneditable; log + drop
            log.warning("unscanwatchall callback edit failed chat_id=%s err=%s", chat_id, e)

    _picker_taps = {
        "rmw": remove_picker.tap_remove_watch,
        "rmwp": remove_picker.tap_page_watch,
        "rms": remove_picker.tap_remove_scan,
        "rmsp": remove_picker.tap_page_scan,
    }

    async def _on_remove_picker_callback(update: Update, _ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """TG-UNWATCH-BUTTONS-W1: a tap on a /unwatch or /unscanwatch picker button. The delete
        is keyed on the TAPPER (from_user.id), so a button can only remove the tapper's rows."""
        query = update.callback_query
        if query is None or query.data is None:
            return
        await query.answer()
        tap = _picker_taps.get(query.data.split(":", 1)[0])
        if tap is None:
            return
        chat_id = query.from_user.id if query.from_user else 0
        picker = tap(db, chat_id, query.data)
        try:
            await query.edit_message_text(
                picker.text, reply_markup=picker.markup, disable_web_page_preview=True
            )
        except Exception as e:  # noqa: BLE001 — e.g. "message is not modified"; log + drop
            log.warning("remove-picker callback edit failed chat_id=%s err=%s", chat_id, e)

    async def _regime(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if update.message is None:
            return
        chat_id, username, lang = _user_meta(update)
        _maybe_fire_first_command_event(db, chat_id)
        args = ctx.args or []
        reply = handle_regime(db, chat_id, username, lang, args)
        await send_reply(update.message, reply)

    async def _call(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if update.message is None:
            return
        chat_id, username, lang = _user_meta(update)
        _maybe_fire_first_command_event(db, chat_id)
        args = ctx.args or []
        reply = handle_call(db, chat_id, username, lang, args)
        await send_reply(update.message, reply)

    async def _check_in(update: Update, chat_id: int, words: list[str]) -> None:
        """TG-CHECK-W1 — `/check` in a private chat; anywhere else, the pointer (no row, no call)."""
        if update.message is None:
            return
        if not check.is_private(update.effective_chat):
            log.info('{"event": "check_refused_group", "chat_id": %d}', chat_id)
            await update.message.reply_text(
                messages.CHECK_PRIVATE_ONLY,
                reply_markup=keyboards.check_private_chat_kb(),
                disable_web_page_preview=True,
            )
            return
        await check.on_command(db, chat_id, update.message, words)

    async def _check(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if update.message is None:
            return
        chat_id, username, lang = _user_meta(update)
        if check.is_private(update.effective_chat):
            db.upsert_subscriber(chat_id, username, lang)
            _maybe_fire_first_command_event(db, chat_id)
        await _check_in(update, chat_id, list(ctx.args or []))

    async def _on_check_callback(update: Update, _ctx: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        if query is None or update.effective_chat is None:
            return
        await check.on_callback(db, update.effective_chat.id, query)

    async def _on_check_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if update.message is None or update.effective_chat is None:
            return
        await check.on_text(db, update.effective_chat.id, ctx.bot, update.message)

    async def _check_forget(update: Update, _ctx: ContextTypes.DEFAULT_TYPE) -> None:
        # TG-COIN-NAMES-W1 — a minute in which somebody is answered ends with a line. Noted here
        # because this handler sees every update, ahead of every other.
        if update.message is not None or update.callback_query is not None:
            coin_names.answered()
        # TG-FORGIVING-W1 rule 8 — decided here, ONCE per message, before any other group sees
        # it: a private slashless line read as a command clears a waiting /check prompt like a `/`
        # command, is never a prompt's answer, and the free-text handler runs it.
        message = update.message
        text = (message.text or "") if message is not None else ""
        if (message is not None and check.is_private(message.chat) and text
                and not text.startswith("/")
                and grammar.strip_edges(text.split()[0]).lower() in SLASHLESS_COMMANDS):
            coins = await asyncio.to_thread(_coin_list)
            command = read_slashless(text, coins, check.watched_coins(db, message.chat.id))
            if command is not None:
                check.mark_slashless(message, command)
        check.forget_on_update(update)

    async def _free_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """TG-FORGIVING-W1 — the private text no prompt reply, sign-in, Others or wizard took
        (this handler is the LAST of group 0). Rule 8: a line read as a command runs through the
        same handler its `/` form reaches. Rule 9: anything else gets the hint line, rate-limited."""
        message = update.message
        if message is None or not message.text:
            return
        command = check.slashless_command(message)
        if command is not None:
            await ctx.application.process_update(
                Update(update_id=update.update_id, message=as_command_message(message, command))
            )
            return
        if _hint_due(message.chat.id):
            await message.reply_text(messages.FREE_TEXT_HINT, entities=hint_entities())

    async def _funding(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if update.message is None:
            return
        chat_id, username, lang = _user_meta(update)
        _maybe_fire_first_command_event(db, chat_id)
        args = ctx.args or []
        reply = handle_funding(db, chat_id, username, lang, args)
        await send_reply(update.message, reply)

    def _batch_confirm_kb(reply: BatchReply, ctx: ContextTypes.DEFAULT_TYPE) -> InlineKeyboardMarkup:
        """Stash the pending spec under a short token; the callback re-reads it from
        ctx.user_data (per-user) and commits the chosen action."""
        assert reply.pending is not None
        token = secrets.token_urlsafe(6)
        if ctx.user_data is not None:
            ctx.user_data[token] = reply.pending
        rows = [
            [InlineKeyboardButton(
                messages.batch_btn_add_all(reply.combos), callback_data=f"bw:add:{token}"
            )]
        ]
        if reply.pending.get("coins_is_all"):
            # Top-N clamp only makes sense when COINS == all (it narrows coins).
            rows.append([InlineKeyboardButton(
                messages.batch_btn_top_n(batch.DEFAULT_TOP_N), callback_data=f"bw:top:{token}"
            )])
        rows.append([InlineKeyboardButton(
            messages.BATCH_BTN_CANCEL, callback_data=f"bw:cancel:{token}"
        )])
        return InlineKeyboardMarkup(rows)

    async def _watch(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> wizard.WatchAsk | None:
        """The typed /watch. TG-FORGIVING-W1 (rule 5): a line missing its coin or timeframe
        sends nothing here and returns the ask — the watch wizard (its caller) shows the prompt
        and finishes the watch with what was typed."""
        if update.message is None:
            return None
        chat_id, username, lang = _user_meta(update)
        _maybe_fire_first_command_event(db, chat_id)
        args = ctx.args or []
        reply = handle_watch(db, chat_id, username, lang, args)
        if reply.ask is not None:
            return wizard.WatchAsk(
                text=str(reply), spec=reply.ask,
                needs_coin=reply.ask.needs_coin, needs_timeframe=reply.ask.needs_timeframe,
            )
        if reply.confirm and reply.pending is not None:
            await update.message.reply_text(
                str(reply), reply_markup=_batch_confirm_kb(reply, ctx),
                disable_web_page_preview=True,
            )
        else:
            await update.message.reply_text(str(reply), disable_web_page_preview=True)
        return None

    async def _finish_watch(
        update: Update, ctx: ContextTypes.DEFAULT_TYPE, spec: object, coin: str | None,
        timeframe: str | None,
    ) -> None:
        """TG-FORGIVING-W1 (rule 5): the tap that completes a partial /watch. Commits the typed
        line with the tapped coin or timeframe — the same path a full typed /watch takes — and
        shows its card (it states what was used) or its batch confirmation."""
        assert isinstance(spec, WatchSpec)
        if coin is not None:
            spec = replace(spec, coins=[coin], coins_is_all=False)
        if timeframe is not None:
            spec = replace(spec, tfs=[timeframe], tfs_is_all=False)
        # Review 1 R1: the chat the /watch was typed in — as its typed half read it — never the
        # tapper's own id (a group's tap would land in the tapper's DM, or fail its FK).
        chat_id, username, lang = _user_meta(update)
        db.upsert_subscriber(chat_id, username, lang)
        reply = watch_spec(db, chat_id, spec)
        markup = (
            _batch_confirm_kb(reply, ctx) if reply.confirm and reply.pending is not None
            else keyboards.confirm_followup_kb()
        )
        q = update.callback_query
        if q is not None:
            await q.edit_message_text(str(reply), reply_markup=markup, disable_web_page_preview=True)
        elif update.message is not None:
            await update.message.reply_text(
                str(reply), reply_markup=markup, disable_web_page_preview=True
            )

    async def _stop(update: Update, _ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """TG-STOP-PAUSE-W1 — pause every bot-initiated message for this chat."""
        if update.message is None:
            return
        chat_id, username, lang = _user_meta(update)
        _maybe_fire_first_command_event(db, chat_id)
        reply = handle_stop(db, chat_id, username, lang)
        await update.message.reply_text(reply, reply_markup=keyboards.resume_kb())

    async def _on_resume(update: Update, _ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """TG-STOP-PAUSE-W1 — the ▶️ Resume tap. Resumes the chat the button was sent in and
        turns that message into the "Resumed" text (no button left to tap twice). A stale tap
        answers the same text."""
        query = update.callback_query
        if query is None or update.effective_chat is None:
            return
        await query.answer()
        text = handle_resume(db, update.effective_chat.id)
        try:
            await query.edit_message_text(text)
        except Exception as e:  # noqa: BLE001 — an un-editable message still gets the answer
            log.warning("resume callback edit failed chat_id=%s err=%s", update.effective_chat.id, e)
            if isinstance(query.message, Message):
                await query.message.reply_text(text)

    async def _unwatchall(update: Update, _ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if update.message is None:
            return
        chat_id, username, lang = _user_meta(update)
        _maybe_fire_first_command_event(db, chat_id)
        reply = handle_unwatchall(db, chat_id, username, lang)
        if reply.confirm:
            kb = InlineKeyboardMarkup([[
                InlineKeyboardButton(messages.UNWATCHALL_BTN_YES, callback_data="uwa:yes"),
                InlineKeyboardButton(messages.UNWATCHALL_BTN_CANCEL, callback_data="uwa:cancel"),
            ]])
            await update.message.reply_text(str(reply), reply_markup=kb)
        else:
            await update.message.reply_text(str(reply))

    async def _on_batch_watch_callback(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """Handles the [Add all N] / [Top N most-active] / [Cancel] nudge taps."""
        query = update.callback_query
        if query is None or query.data is None:
            return
        await query.answer()
        parts = query.data.split(":")
        if len(parts) != 3:
            return
        _, choice, token = parts
        pending = ctx.user_data.pop(token, None) if ctx.user_data is not None else None
        # from_user is always present on a callback query (the tapper).
        chat_id = query.from_user.id if query.from_user else 0
        text = commit_watch_batch(db, chat_id, pending, choice)
        try:
            await query.edit_message_text(text, disable_web_page_preview=True)
        except Exception as e:  # noqa: BLE001 — message may be uneditable; log + drop
            log.warning("batch-watch callback edit failed chat_id=%s err=%s", chat_id, e)

    async def _on_unwatchall_callback(update: Update, _ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """Handles the /unwatchall [Yes, clear all] / [Cancel] taps."""
        query = update.callback_query
        if query is None or query.data is None:
            return
        await query.answer()
        choice = query.data.split(":")[-1]
        chat_id = query.from_user.id if query.from_user else 0
        text = commit_unwatchall(db, chat_id) if choice == "yes" else messages.batch_cancelled_message()
        try:
            await query.edit_message_text(text)
        except Exception as e:  # noqa: BLE001
            log.warning("unwatchall callback edit failed chat_id=%s err=%s", chat_id, e)

    async def _unwatch(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if update.message is None:
            return
        chat_id, username, lang = _user_meta(update)
        _maybe_fire_first_command_event(db, chat_id)
        args = ctx.args or []
        if not args:
            # TG-UNWATCH-BUTTONS-W1: bare → tap-to-remove picker, 8 per page.
            db.upsert_subscriber(chat_id, username, lang)
            await _send_picker(update.message, remove_picker.watch_picker(db, chat_id))
            return
        reply = handle_unwatch(db, chat_id, username, lang, args)
        if isinstance(reply, remove_picker.Picker):  # TG-FORGIVING-W1 rule 7: a partial lists
            await _send_picker(update.message, reply)
            return
        await update.message.reply_text(reply, disable_web_page_preview=True)

    async def _list(update: Update, _ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if update.message is None:
            return
        chat_id, username, lang = _user_meta(update)
        _maybe_fire_first_command_event(db, chat_id)
        reply = handle_list(db, chat_id, username, lang)
        await update.message.reply_text(reply, disable_web_page_preview=True)

    async def _stats(update: Update, _ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if update.message is None:
            return
        chat_id, username, lang = _user_meta(update)
        _maybe_fire_first_command_event(db, chat_id)
        reply = handle_stats(db, chat_id, username, lang)
        await update.message.reply_text(reply, disable_web_page_preview=True)

    async def _on_adoption_watch_callback(update: Update, _ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """A5: one-tap watch button (nudge/digest). Thin shell over the pure
        ``handle_adoption_watch_tap``; answers with the confirmation toast."""
        query = update.callback_query
        if query is None or query.data is None:
            return
        user = query.from_user
        chat_id = user.id if user else 0
        _maybe_fire_first_command_event(db, chat_id)
        toast = handle_adoption_watch_tap(
            db, chat_id,
            user.username if user else None,
            user.language_code if user else None,
            query.data,
        )
        await query.answer(text=toast or "", show_alert=False)
        # TG-ADOPTION-CONFIRM-MSG-W1: a toast vanishes — ALSO send the persistent
        # confirmation card (same shared renderer as typed /watch) so the user gets a
        # durable message that they subscribed. toast is None only on a malformed
        # payload (nothing created) → no card.
        card = (
            adoption_watch_confirmation_card(query.data, resolve_ladder(db).free_monthly)
            if toast is not None
            else None
        )
        if card and isinstance(query.message, Message):
            await query.message.reply_text(card, disable_web_page_preview=True)

    async def _on_adoption_scanwatch_callback(update: Update, _ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """A5: one-tap 'set a standing scan' button (scan-showcase). Thin shell
        over the pure ``handle_adoption_scanwatch_tap``."""
        query = update.callback_query
        if query is None or query.data is None:
            return
        user = query.from_user
        chat_id = user.id if user else 0
        _maybe_fire_first_command_event(db, chat_id)
        toast = handle_adoption_scanwatch_tap(
            db, chat_id,
            user.username if user else None,
            user.language_code if user else None,
            query.data,
        )
        await query.answer(text=toast or "", show_alert=False)
        # TG-ADOPTION-CONFIRM-MSG-W1: ALSO send the persistent confirmation card (same
        # shared renderer as typed /scanwatch) so the user gets a durable message — the
        # reported gap was "Set a standing scan" only popping a toast. toast is None only
        # on a malformed payload (nothing created) → skip the card.
        if toast is not None and isinstance(query.message, Message):
            await query.message.reply_text(
                adoption_scanwatch_confirmation_card(resolve_ladder(db).free_monthly),
                disable_web_page_preview=True,
            )

    # TG-BLOCK-MOMENTS-W1 — the moment Telegram reports a block or an unblock (private chats only),
    # recorded with its context in `chat_member_events`. Its own group, so nothing can shadow it.
    app.add_handler(
        ChatMemberHandler(chat_member.make_callback(db), ChatMemberHandler.MY_CHAT_MEMBER),
        group=chat_member.HANDLER_GROUP,
    )
    app.add_handler(CommandHandler("start", _start))
    app.add_handler(CommandHandler("help", _help))
    # TG-STOP-PAUSE-W1 — /stop and its ▶️ Resume button (own `pause:` namespace).
    app.add_handler(CommandHandler("stop", _stop))
    app.add_handler(CallbackQueryHandler(_on_resume, pattern=keyboards.RESUME_PATTERN))
    # TG-SIGNIN-W1 R1.2 — /signin, the 🔑 Sign In button and a pasted key. The pasted-key handler
    # registers in group -1 (see `signin.build_handlers`), so it sees a key before the wizards do.
    for _handler, _group in signin.build_handlers(db, link=link_with_key):
        app.add_handler(_handler, group=_group)
    # TG-CHECK-W1 — /check, its `chk:` buttons and the answer to an `Others` prompt. Non-blocking:
    # a check waits up to 20 s on the tool, and no other chat waits behind it. The text handler
    # sits in group 0 BEFORE the wizards; its filter matches only a reply to one of the three
    # prompts or a chat's text while its prompt waits, so every other text passes by. A command or
    # another flow's button clears the waiting prompt first (`FORGET_GROUP`, a group of its own
    # ahead of every other, so it never shares one with the block record).
    app.add_handler(TypeHandler(Update, _check_forget), group=check.FORGET_GROUP)
    coin_names.use(db.path)  # TG-COIN-NAMES-W1 — the names beside this database
    app.add_handler(CommandHandler("check", _check, block=False))
    app.add_handler(CallbackQueryHandler(_on_check_callback, pattern=check.CALLBACK_PATTERN, block=False))
    app.add_handler(MessageHandler(check.PROMPT_REPLY, _on_check_text, block=False))
    # GROWTH-TG-PLAN-PICKER-W1 R4 — the plan picker as a command.
    app.add_handler(CommandHandler("upgrade", _upgrade))
    # GROWTH-TG-STARS-DEMAND-PROBE-W1 R3 — the demand probe. Its OWN handler and its own
    # `stars:` namespace, deliberately not folded into the mnu:* router: that router maps
    # buttons to EXISTING text handlers, and this one writes a row and answers a toast.
    app.add_handler(CallbackQueryHandler(_on_stars_interest, pattern=r"^stars:interest(?::[A-Za-z0-9_]{1,40})?$"))
    # PRICING-PREPAID-FIRST-BOT-W1 — `Pay monthly instead` swaps in the monthly picker. Its own
    # `plans:` namespace, routed by the ONE pattern the builder also checks its payload against.
    app.add_handler(CallbackQueryHandler(_on_pay_monthly, pattern=keyboards.PAY_MONTHLY_PATTERN))
    app.add_handler(CommandHandler("referral", _referral))
    # TG-BUTTON-UX-W1 (C4): /menu re-renders the inline menu; the mnu:* router serves the
    # menu buttons mapping to existing handlers (Watch/Scan are the wizards' own entry_points).
    app.add_handler(CommandHandler("menu", _menu))
    app.add_handler(CallbackQueryHandler(_on_menu_callback, pattern=r"^mnu:(regime|call|funding|list|help|upgrade)$"))
    app.add_handler(CommandHandler("notifications", _notifications))
    # TG-BUTTON-UX-W1 (C2): the Watch wizard's ConversationHandler IS the /watch entry —
    # args → typed _watch (verbatim), no-args → tap wizard; also entered via mnu:watch (C4).
    # Terminal reuses _commit_watch_combos (the typed path's persist) — no fork, normal quota.
    app.add_handler(wizard.build_watch_conversation(
        db,
        typed_watch=_watch,
        finish_watch=_finish_watch,
        commit_watch=lambda chat_id, coin, tf, exch, mode: _commit_watch_combos(
            db, chat_id, [(coin, tf, exch)], 1, 1, 1, mode, skip_preflight=True
        ),
        get_popular_coins=lambda: list(
            dict.fromkeys(coin_names.show(c) for c in keyboards.WATCH_QUICKPICKS)
        ),
        # the list, then every other word that is a coin (a recorded name inside a row, an old
        # text): from the cache that read just warmed, never a second fetch
        get_universe=lambda: [
            *asset_universe.get_asset_universe(), *(asset_universe.warm_coins() or ())
        ],
    ))
    app.add_handler(CommandHandler("unwatch", _unwatch))
    app.add_handler(CommandHandler("unwatchall", _unwatchall))
    app.add_handler(CommandHandler("list", _list))
    app.add_handler(CommandHandler("stats", _stats))
    # FEATURE-PARITY-CHANNELS-W1 CH3/CH4 + TG-BUTTON-UX-W1 (C3): the Scan wizard's
    # ConversationHandler IS the /scan (one-shot) + /scanwatch (standing) entry — args →
    # typed _scan/_scanwatch verbatim; no-args → tap wizard; also entered via mnu:scan (C4).
    # Reuses handle_scan / handle_scanwatch (no forked scan logic, normal quota).
    app.add_handler(wizard.build_scan_conversation(
        db,
        typed_scan=_scan,
        typed_scanwatch=_scanwatch,
        run_scan=lambda chat_id, username, lang, top_n, tf, exch: handle_scan(
            db, chat_id, username, lang, [str(top_n), tf, exch]
        ),
        commit_scanwatch=lambda chat_id, username, lang, top_n, tf, exch: handle_scanwatch(
            db, chat_id, username, lang, [str(top_n), tf, exch]
        ),
    ))
    app.add_handler(CommandHandler("unscanwatch", _unscanwatch))
    # TG-UNWATCH-BUTTONS-W1 — /unscanwatchall + the tap-to-remove pickers.
    app.add_handler(CommandHandler("unscanwatchall", _unscanwatchall))
    app.add_handler(
        CallbackQueryHandler(_on_unscanwatchall_callback, pattern=remove_picker.SCAN_ALL_PATTERN)
    )
    for _pattern in (
        remove_picker.WATCH_RM_PATTERN, remove_picker.WATCH_PAGE_PATTERN,
        remove_picker.SCAN_RM_PATTERN, remove_picker.SCAN_PAGE_PATTERN,
    ):
        app.add_handler(CallbackQueryHandler(_on_remove_picker_callback, pattern=_pattern))
    # On-demand per-coin pulls for the bot-flagged get_market_regime /
    # get_trade_call (additive surface; recurring side is /watch …regime|calls).
    app.add_handler(CommandHandler("regime", _regime))
    app.add_handler(CommandHandler("call", _call))
    # BOT-FUNDING-SOT-W1: scan_funding_arb flipped channels.bot=true → /funding.
    app.add_handler(CommandHandler("funding", _funding))
    # TG-BATCH-WATCHLIST-W1 — batch /watch confirm-nudge + /unwatchall confirm.
    app.add_handler(
        CallbackQueryHandler(_on_batch_watch_callback, pattern=r"^bw:(add|top|cancel):")
    )
    app.add_handler(
        CallbackQueryHandler(_on_unwatchall_callback, pattern=r"^uwa:(yes|cancel)$")
    )
    # TG-WATCH-ADOPTION-BROADCAST-W1 (A5): one-tap watch / scan adoption buttons.
    app.add_handler(
        CallbackQueryHandler(_on_adoption_watch_callback, pattern=adoption.WATCH_CB_PATTERN)
    )
    app.add_handler(
        CallbackQueryHandler(_on_adoption_scanwatch_callback, pattern=adoption.SCANWATCH_CB_PATTERN)
    )
    # TG-FORGIVING-W1 (rules 8, 9) — LAST in group 0, so it gets only the private text that the
    # /check prompt reply, sign-in (group -1) and the wizards' typed-ticker states left untaken.
    app.add_handler(MessageHandler(FREE_TEXT, _free_text))


# Re-export the constants kept (for now) so existing tests/import paths still work.
__all__ = [
    "DEFAULT_ALERT_TYPE",
    "DEFAULT_EXCHANGE",
    "BatchReply",
    "commit_unwatchall",
    "commit_watch_batch",
    "handle_help",
    "handle_list",
    "handle_scan",
    "handle_scanwatch",
    "handle_start",
    "handle_unscanwatch",
    "handle_unwatch",
    "handle_unwatchall",
    "handle_watch",
    "register_handlers",
]
