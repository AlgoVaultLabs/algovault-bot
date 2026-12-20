"""TG-CHECK-W1 — `/check`: the MCP's `pre_trade_check` for a private chat, GO / CAUTION / WAIT.

WHAT THIS MODULE OWNS (the wave's taxonomy row)
  * the request: a coin and a side, and the stated defaults — `sizeUsd` 1000 and the tool's own for
    everything else. `CheckRequest.tool_args` sends nothing the user did not set, so the tool's
    defaults (its regime timeframe, its hold, every venue it prices) apply unchanged;
  * the call: `pre_trade_check` through `alert_engine.call_tool_async`, under a 20 s limit;
  * the result model: from the tool's answer it takes decision, reasons, rules, best_venue, calc
    and venues — nothing else — so an answer can never name a venue the tool did not return;
  * delivery: the answer replaces the "Checking…" message, and ONE `check` row is written through
    `quota.record_call_delivered` only after Telegram accepted it.

WHAT IT MAY NOT DO
  * push. Every message here answers the chat's own command or tap — a reply or an edit — so
    nothing leaves through `outbound.py`; `scripts/check-push-seam.py` holds that.
  * meter an answer that was not delivered. A failure, a timeout, the wall, a group refusal, or a
    send Telegram refused writes no row (instrument contract IC3,
    `audits/TG-CHECK-60D-preregistration.md` in the vault).

THE WALL is `handle_check`, the lane `quota.REFUSAL_LANES` declares `pull`: it is the ONE function
here that reads the quota decision, and its refusal is a returned notice (the user is waiting).

THE WORDS ARE NOT IN THIS FILE. Every user-facing string arrives through `CheckCopy`, which the
handler binds from `messages.py`. The core can therefore be tested — metering, the wall, the
timeout — without a single approved string, and the copy can change without touching it.
"""
from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Final, Literal

from telegram import CallbackQuery, InlineKeyboardMarkup, Message

from .alert_engine import call_tool_async
from .db import Database
from .mcp_client import from_env
from .notices import MoneyNotice
from .quota import build_check_refusal_text, get_quota_state, record_call_delivered

log = logging.getLogger(__name__)

#: The MCP tool `/check` runs. The registry opens it to the bot (`channels.bot`), and
#: `capabilities.BOT_TOOL_SURFACE` maps it to this command.
TOOL: Final = "pre_trade_check"
#: `alerts_fired.source` of a delivered answer (IC1, IC2).
ALERT_SOURCE: Final = "check"
#: The order size every answer assumes unless the user changes it.
DEFAULT_SIZE_USD: Final = 1000
#: The longest a check may take before the chat is told it could not finish (2.1).
TIMEOUT_S: Final = 20.0
#: Telegram's own name for a one-to-one chat with the bot. `/check` answers there only.
PRIVATE_CHAT: Final = "private"

Side = Literal["long", "short"]
Decision = Literal["GO", "CAUTION", "WAIT"]
DECISIONS: Final[tuple[Decision, ...]] = ("GO", "CAUTION", "WAIT")

#: `CheckError.code` values minted here; any other code is the tool's own (e.g. `coin_not_listed`).
ERR_TIMEOUT: Final = "timeout"
ERR_UNREACHABLE: Final = "unreachable"
ERR_MALFORMED: Final = "malformed"


@dataclass(frozen=True)
class CheckRequest:
    """What one check asks. Every field but coin and side is optional and carries the default."""

    coin: str
    side: Side
    size_usd: float = DEFAULT_SIZE_USD
    leverage: float | None = None
    stop_pct: float | None = None

    def tool_args(self) -> dict[str, Any]:
        """The tool's arguments: the three it requires, then only what the user set."""
        args: dict[str, Any] = {"coin": self.coin, "side": self.side, "sizeUsd": self.size_usd}
        if self.leverage is not None:
            args["leverage"] = self.leverage
        if self.stop_pct is not None:
            args["stopPct"] = self.stop_pct
        return args


@dataclass(frozen=True)
class CheckResult:
    """The tool's answer, reduced to the six fields an answer may be built from (2.1)."""

    decision: Decision
    reasons: tuple[Mapping[str, Any], ...]
    rules: tuple[Mapping[str, Any], ...]
    best_venue: Mapping[str, Any] | None
    calc: Mapping[str, Any]
    venues: tuple[Mapping[str, Any], ...]


@dataclass(frozen=True)
class CheckError:
    """A check that produced no answer. `code` is the tool's own when it sent one."""

    code: str


CheckOutcome = CheckResult | CheckError


def _dicts(value: Any) -> tuple[Mapping[str, Any], ...]:
    return tuple(v for v in value if isinstance(v, Mapping)) if isinstance(value, list) else ()


def read_answer(answer: Any) -> CheckOutcome:
    """The tool's JSON → a `CheckResult`, or a `CheckError` naming why there is none.

    Refuses, never throws: an answer without one of the three decisions is not an answer, whatever
    else it carries. A tool error (`{"code": "coin_not_listed", …}`) keeps its code so the caller
    can tell an unknown coin from a failure."""
    if not isinstance(answer, Mapping):
        return CheckError(ERR_MALFORMED)
    decision = answer.get("decision")
    if decision not in DECISIONS:
        code = answer.get("code")
        return CheckError(code if isinstance(code, str) and code else ERR_MALFORMED)
    best = answer.get("best_venue")
    calc = answer.get("calc")
    return CheckResult(
        decision=decision,
        reasons=_dicts(answer.get("reasons")),
        rules=_dicts(answer.get("rules")),
        best_venue=best if isinstance(best, Mapping) else None,
        calc=calc if isinstance(calc, Mapping) else {},
        venues=_dicts(answer.get("venues")),
    )


class _OneShotMcp:
    """`call_tool_async` takes a client with a blocking `call_tool`. The MCP client is one-shot by
    design (a session per call), so this opens, calls and closes inside that same worker thread:
    the handshake never runs on the event loop, and a timeout leaves the thread to finish alone."""

    def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        with from_env() as cli:
            return cli.call_tool(name, arguments)


#: Test seam: the client the check calls. Tests replace it with a stub that has `call_tool`.
_mcp_factory: Callable[[], Any] = _OneShotMcp


async def fetch_check(req: CheckRequest) -> CheckOutcome:
    """Run `pre_trade_check` for `req` under `TIMEOUT_S`. Refuses, never throws."""
    try:
        answer = await asyncio.wait_for(
            call_tool_async(_mcp_factory(), TOOL, req.tool_args()), timeout=TIMEOUT_S
        )
    except asyncio.TimeoutError:
        return CheckError(ERR_TIMEOUT)
    except Exception as e:  # noqa: BLE001 — McpError, a transport error: the chat gets "try again"
        log.warning(json.dumps({"event": "check_call_failed", "err": str(e)[:200]}))
        return CheckError(ERR_UNREACHABLE)
    return read_answer(answer)


def is_private(chat: Any) -> bool:
    """`/check` answers in a private chat only; anywhere else it points there and meters nothing."""
    return getattr(chat, "type", None) == PRIVATE_CHAT


def handle_check(db: Database, chat_id: int) -> MoneyNotice | None:
    """THE pull lane (`quota.REFUSAL_LANES`): None means serve; a notice is the wall, sent as is.

    The only reader of the quota decision in this module. The wall itself is
    `quota.build_check_refusal_text` — today's wall with its picker tagged for `/check`."""
    state = get_quota_state(db, chat_id)
    if state.exhausted:
        return build_check_refusal_text(db, chat_id, state)
    return None


@dataclass(frozen=True)
class CheckCopy:
    """The words, bound by the handler from `messages.py` — the core reads none of its own."""

    #: "⏳ Checking …" for a request.
    checking: Callable[[CheckRequest], str]
    #: The answer and its buttons.
    answer: Callable[[CheckRequest, CheckResult], tuple[str, InlineKeyboardMarkup | None]]
    #: The reply to a check that produced no answer. It uses no alert.
    failed: str


async def _edit(target: Message | CallbackQuery, text: str, markup: InlineKeyboardMarkup | None) -> None:
    """Edit `target` in place: a `CallbackQuery` edits the tapped message, a `Message` itself."""
    if isinstance(target, CallbackQuery) or hasattr(target, "edit_message_text"):
        await target.edit_message_text(text, reply_markup=markup, disable_web_page_preview=True)
        return
    await target.edit_text(text, reply_markup=markup, disable_web_page_preview=True)


async def _show(
    screen: Message | CallbackQuery,
    fallback: Message | None,
    text: str,
    markup: InlineKeyboardMarkup | None,
) -> bool:
    """Put `text` on the screen: the edit, else one reply under `fallback`. True iff Telegram
    accepted one of them — the only meaning of "delivered" a `check` row may rest on (IC2)."""
    try:
        await _edit(screen, text, markup)
        return True
    except Exception as e:  # noqa: BLE001 — the message went away, or Telegram refused the edit
        log.warning(json.dumps({"event": "check_edit_failed", "err": str(e)[:160]}))
    if fallback is None:
        return False
    try:
        await fallback.reply_text(text, reply_markup=markup, disable_web_page_preview=True)
        return True
    except Exception as e:  # noqa: BLE001 — blocked, or Telegram refused the send
        log.warning(json.dumps({"event": "check_send_failed", "err": str(e)[:160]}))
        return False


async def run_check(
    db: Database,
    chat_id: int,
    req: CheckRequest,
    screen: Message | CallbackQuery,
    copy: CheckCopy,
    *,
    fallback: Message | None = None,
) -> bool:
    """Run one check and turn `screen` (already showing "Checking…") into its answer.

    Returns True iff an answer was delivered — and then, and only then, writes the one `check` row
    (`record_call_delivered`, which also meters it). A check without an answer turns `screen` into
    the failure reply and writes nothing."""
    outcome = await fetch_check(req)
    if isinstance(outcome, CheckError):
        await _show(screen, fallback, copy.failed, None)
        log.info(json.dumps({
            "event": "check_failed", "chat_id": chat_id, "coin": req.coin, "code": outcome.code,
        }))
        return False
    text, markup = copy.answer(req, outcome)
    if not await _show(screen, fallback, text, markup):
        log.info(json.dumps({"event": "check_undelivered", "chat_id": chat_id, "coin": req.coin}))
        return False
    record_call_delivered(db, chat_id, ALERT_SOURCE)
    log.info(json.dumps({
        "event": "check_answered", "chat_id": chat_id, "coin": req.coin, "side": req.side,
        "decision": outcome.decision,
    }))
    return True
