"""TG-CHECK-W1 — `/check`: the MCP's `pre_trade_check` for a private chat, GO / CAUTION / WAIT.

WHAT THIS MODULE OWNS (the wave's taxonomy row)
  * the request: a coin and a side, and the stated defaults — `sizeUsd` 1000 and the tool's own for
    everything else. `CheckRequest.tool_args` sends nothing the user did not set, so the tool's
    defaults (its regime timeframe, its hold, every venue it prices) apply unchanged;
  * the line: `parse_line` reads `/check BTC long` forgivingly, and `parse_value` the value a user
    types after an `Others` button (copy v3);
  * the tap flow: every button carries the whole check it belongs to in its callback data
    (`chk:<act>:<coin>:<side>:<size>:<leverage>:<stop>`, at most 64 bytes);
  * the call: `pre_trade_check` through `alert_engine.call_tool_async`, under a 20 s limit;
  * the result model: from the tool's answer it takes decision, reasons, rules, best_venue, calc,
    venues, hold_hours, timeframe and regime — nothing else — so an answer can never name a venue
    the tool did not return (ruling Q3);
  * delivery: the answer replaces the "Checking…" message, and ONE `check` row is written through
    `quota.record_call_delivered` only after Telegram accepted it.

WHAT IT MAY NOT DO
  * push. Every message here answers the chat's own command, tap or reply — a reply or an edit —
    so nothing leaves through `outbound.py`; `scripts/check-push-seam.py` holds that.
  * meter an answer that was not delivered. A failure, a timeout, an unknown coin, the wall, a
    prompt, a group refusal, or a send Telegram refused writes no row (instrument contract IC3,
    `audits/TG-CHECK-60D-preregistration.md` in the vault).

THE WALL is `handle_check`, the lane `quota.REFUSAL_LANES` declares `pull`: it is the ONE function
here that reads the quota decision, and its refusal is a returned notice (the user is waiting).

THE WORDS live in `messages.py` (Mr.1's copy v3). This module arranges them; `CheckCopy` binds them,
so the metering tests can run on placeholder words.

TWO IN-PROCESS MAPS, by design (the wizards' ConversationHandler state is in-process too):
`_ANSWERS` keeps the last answer on each message, so `📋 All the numbers` needs no second call,
and `_PENDING` maps an `Others` prompt to the answer it re-checks. A restart forgets both: a
`📋 All the numbers` tap then runs the check again, and a reply to a forgotten prompt gets the
failure reply, so nothing ends in silence.

ONE CAP (review 1, F5): a chat's tool calls that end without an answer — a failure, a timeout, a
coin the tool does not list — cost no alert, so they are capped at `UNMETERED_CAP` in any
`UNMETERED_WINDOW_S`, counting calls still in flight. Past it the chat gets the failure reply and
no call is made. A delivered (metered) answer never counts.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import time
from collections import OrderedDict, deque
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, replace
from typing import Any, Final, Generic, Literal, TypeVar

from telegram import (
    CallbackQuery,
    ForceReply,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from telegram.ext import filters

from . import asset_universe, coin_names, messages
from .alert_engine import call_tool_async
# THE GRAMMAR's shared half (TG-FORGIVING-W1): one tokenizer, one value layer, one coin reader for
# every command. The underscore names are /check's own spellings of them, kept so nothing here (or
# in its tests) changed name when the code moved.
from .grammar import (  # noqa: F401 — re-exported: SIZE_MAX_USD … COIN_MAX_LEN are /check's bounds
    COIN_MAX_LEN,
    FILLER as _FILLER,
    LEVERAGE_MAX,
    LEVERAGE_MIN,
    LEVERAGE_SHAPED as _LEVERAGE_SHAPED,
    LONG_WORDS as _LONG_WORDS,
    MARKER_TOKEN as _MARKER_TOKEN,
    QUICK_COINS,
    READER_UNITS,
    SEP_LED as _SEP_LED,
    SHORT_WORDS as _SHORT_WORDS,
    SIZE_MAX_USD,
    STOP_MARKERS as _STOP_MARKERS,
    STOP_MAX_PCT,
    STOP_MIN_PCT,
    TARGET_MARKERS as _TARGET_MARKERS,
    VALUE_SHAPED as _VALUE_SHAPED,
    Field,
    coin_of as _coin_of,
    in_range as _in_range,
    name_of,
    number as _number,
    pick_coin,
    read_token as _read_token,
    tokens as _tokens,
    units_of as _units_of,
)
from .db import Database
from .mcp_client import from_env
from .notices import MoneyNotice
from .quota import build_check_refusal_text, get_quota_state, record_call_delivered
from .reply import send_reply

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

#: The answer's buttons (Mr.1's layout, copy v3). None is "No leverage".
SIZE_PRESETS: Final[tuple[float, ...]] = (100, 1000, 10000)
LEVERAGE_PRESETS: Final[tuple[float | None, ...]] = (None, 5, 10, 20)
STOP_PRESETS: Final[tuple[float, ...]] = (1, 2, 5)
#: `/check` alone: QUICK_COINS (`grammar`), then up to `MAX_WATCHED_COINS` coins the chat watches.
MAX_WATCHED_COINS: Final = 3

Side = Literal["long", "short"]
Decision = Literal["GO", "CAUTION", "WAIT"]
DECISIONS: Final[tuple[Decision, ...]] = ("GO", "CAUTION", "WAIT")

#: `CheckError.code` values minted here; any other code is the tool's own (e.g. `coin_not_listed`).
ERR_TIMEOUT: Final = "timeout"
ERR_UNREACHABLE: Final = "unreachable"
ERR_MALFORMED: Final = "malformed"
#: The tool's code for a coin it does not list — answered with the coin buttons, not a failure.
ERR_COIN_NOT_LISTED: Final = "coin_not_listed"

#: Telegram's hard limit on `callback_data`.
CALLBACK_MAX_BYTES: Final = 64
CALLBACK_PATTERN: Final = r"^chk:"
_NOOP: Final = "chk:k"


# ── the request ──────────────────────────────────────────────────────────────────────────────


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

    def draft(self) -> Draft:
        return Draft(self.coin, self.side, self.size_usd, self.leverage, self.stop_pct)


@dataclass(frozen=True)
class Draft:
    """A check still missing its coin or its side — what the line or the taps gave so far."""

    coin: str | None = None
    side: Side | None = None
    size_usd: float = DEFAULT_SIZE_USD
    leverage: float | None = None
    stop_pct: float | None = None

    def request(self) -> CheckRequest | None:
        if self.coin is None or self.side is None:
            return None
        return CheckRequest(self.coin, self.side, self.size_usd, self.leverage, self.stop_pct)


# ── the forgiving line ───────────────────────────────────────────────────────────────────────
# THE GRAMMAR (TG-CHECK-W1-R2, CH-G). TG-FORGIVING-W1 moved G1 (the tokenizer), G2 (the value
# shapes), the three value readers and G6's coin reader into `grammar.py`, where every command reads
# through them; what stays here is only /check's: its sides, G3/G4 (a marker takes its value) and
# G5 (an unmarked value goes to the size or the leverage reader).
# G1 TOKENS: whitespace words, each stripped first of its edges (`grammar.strip_edges`: the end loses
#    punctuation and symbols except `%` and `$`, the start opening brackets and quotes); `stop loss` /
#    `take profit` join into one token; a VALUE-SHAPED or marked token is never split on its comma.
#    A unit typed as its own word joins its number only when every unit on the joined token belongs
#    to ONE reader (`2500 usd`, `3 x`, `$ 2500`; never `$1000 x`). A spaced `x` between two numbers
#    joins the one that reads as a valid leverage — the right one if both do — and the other keeps
#    its own reading (`$1000 x 10` → $1,000, 10x).
# G2 VALUE-SHAPED: an optional `-`, an optional `$` or usd prefix, digits with `,`/`.`, then an
#    optional `k`, `x`, `%` or usd suffix (`k` may precede the usd suffix), or an `x` prefix.
#    Tickers (`1INCH`, `1000PEPE`, `SLP`, `XRP`) are not. Shaped counts whether or not a reader
#    accepts the value.
# G3 MARKERS: stop — sl, s/l, stop, stop loss, stop-loss, stop_loss, stoploss; target — tp, t/p,
#    target, take profit, take-profit, take_profit, takeprofit (never `tgt`: a ticker). Any case,
#    an optional `:`/`=`. A marker takes, in this order: (1) its attached value; (2) the first
#    VALUE-SHAPED token after it (a `:`/`=`-led one included), passing over any other word and
#    stopping at the next marker; (3) when nothing after it, the nearest VALUE-SHAPED token before
#    it that no other marker took; (4) when still nothing, the nearest such token after it,
#    crossing other markers. (Rulings 2026-12-20T18:38 and 18:52.)
# G4 A marker ALWAYS consumes its value: a stop → parse_value("stop", v) (None → no stop); a target
#    → dropped. A marked value never reaches the size or the leverage.
# G5 An unmarked VALUE-SHAPED token: an `x` form → parse_value("leverage"); a `%` form → ignored;
#    anything else → parse_value("size"). The three readers are the only value parsers, and each
#    accepts only its own units (`READER_UNITS`).
# G6 Coin and side as before; a marker or a VALUE-SHAPED token is never a coin candidate. The coin
#    is picked by `grammar.pick_coin`: one on the coin list, then QUICK_COINS or the chat's watched
#    coins, then the first.
_TIMEFRAME_TOKEN: Final = re.compile(r"^\d+[mhdw]$")


def _one_typo(word: str, target: str) -> bool:
    """True iff `word` is `target` with one letter added, dropped, changed or two swapped."""
    if word == target:
        return True
    lw, lt = len(word), len(target)
    if abs(lw - lt) > 1:
        return False
    if lw == lt:
        diff = [i for i in range(lw) if word[i] != target[i]]
        if len(diff) == 1:
            return True
        return (
            len(diff) == 2 and diff[1] == diff[0] + 1
            and word[diff[0]] == target[diff[1]] and word[diff[1]] == target[diff[0]]
        )
    short, long_ = (word, target) if lw < lt else (target, word)
    return any(long_[:i] + long_[i + 1:] == short for i in range(len(long_)))


def _side_of(token: str, *, typos: bool) -> Side | None:
    t = token.lower()
    if t in _LONG_WORDS:
        return "long"
    if t in _SHORT_WORDS:
        return "short"
    if typos and len(t) >= 4 and t.isalpha():
        if _one_typo(t, "long"):
            return "long"
        if _one_typo(t, "short"):
            return "short"
    return None


def _warm_universe() -> frozenset[str]:
    """The coin list as `asset_universe`'s cache holds it right now: empty when that cache is cold
    or past its TTL. It never fetches — `parse_line` must not wait on a resource read; a typed
    `/check` fetches first (`on_command`) and passes what it got."""
    return asset_universe.warm_coins() or frozenset()


def _claim_marked_values(lows: list[str]) -> tuple[set[int], list[tuple[str, str]]]:
    """G3: each marker's value, in three phases — attached or the first VALUE-SHAPED token after it
    (passing over other words, stopping at the next marker); then, for a marker that found
    nothing, the nearest unclaimed VALUE-SHAPED token before it; then, for one that still has
    nothing, the nearest unclaimed one after it, crossing other markers. Returns every token index
    a marker owns (the markers' own included) and, in line order, each (marker, value) pair."""
    markers = [(i, m) for i, low in enumerate(lows) if (m := _MARKER_TOKEN.fullmatch(low))]
    owned = {i for i, _ in markers}
    values: dict[int, str] = {}
    for i, low in enumerate(lows):
        if i in owned:
            continue
        if _VALUE_SHAPED.fullmatch(low):
            values[i] = low
        elif led := _SEP_LED.fullmatch(low):
            values[i] = led.group("v")
    found: dict[int, str] = {}
    waiting: list[int] = []
    for pos, (i, m) in enumerate(markers):
        if m.group("v"):
            found[i] = m.group("v")
            continue
        end = markers[pos + 1][0] if pos + 1 < len(markers) else len(lows)
        j = next((j for j in range(i + 1, end) if j in values and j not in owned), None)
        if j is None:
            waiting.append(i)
            continue
        found[i] = values[j]
        owned.add(j)
    for i in waiting:
        j = next((j for j in range(i - 1, -1, -1) if j in values and j not in owned), None)
        if j is not None:
            found[i] = values[j]
            owned.add(j)
    for i in waiting:
        if i in found:
            continue
        j = next((j for j in range(i + 1, len(lows)) if j in values and j not in owned), None)
        if j is not None:
            found[i] = values[j]
            owned.add(j)
    return owned, [(m.group("m"), found[i]) for i, m in markers if i in found]


def parse_line(
    words: list[str], known: Collection[str] = (), universe: Collection[str] | None = None
) -> Draft:
    """`/check`'s words → a draft, forgivingly (copy v3, "Typing is forgiving").

    Any order, any case. `buy`/`sell` are long/short, and a one-letter slip of `long` or `short`
    still counts. Values follow THE GRAMMAR above (G1–G6): a marker always consumes its value, a
    stop through `parse_value("stop", …)`; an unmarked value goes to the size or the leverage
    reader. Words it does not know are ignored: when several could be the coin, a coin on the coin
    list wins (`universe`, what the typed command fetched; when None, the warm cache), then one of
    QUICK_COINS or `known` (the chat's watched coins), then the first. A value a reader refuses is
    ignored too, so the default stands — the answer's first line shows what was checked. It never
    fetches.
    """
    coins = _warm_universe() if universe is None else frozenset(c.upper() for c in universe)
    got = _read_words(words, coins | frozenset(QUICK_COINS) | {c.upper() for c in known})
    return Draft(
        pick_coin(list(got.candidates), known, coins), got.side,
        DEFAULT_SIZE_USD if got.size is None else got.size, got.leverage, got.stop,
    )


@dataclass(frozen=True)
class _Words:
    """What `/check` reads from one line before it picks the coin (G1–G5): the side, the values,
    the coin-shaped words in line order, the words it reads as nothing at all, and where a value
    no marker owns is a usual name too."""

    side: Side | None
    size: float | None
    leverage: float | None
    stop: float | None
    candidates: tuple[str, ...]
    unread: tuple[str, ...]
    names_too: tuple[int, ...] = ()


def _read_words(words: list[str], tracked: Collection[str]) -> _Words:
    """THE reading of a /check line: `parse_line` and `reads_whole_line` both project from it.

    A value that is also a usual name (`$4`, `USD1`) is the coin of a line that names no `tracked`
    coin, and a value beside one."""
    tokens = _tokens(words)
    got = _read_tokens(tokens)
    if got.names_too and not set(got.candidates) & set(tracked):
        i = got.names_too[0]
        name = _coin_of(tokens[i]) or ""
        rest = _read_tokens(tokens[:i] + tokens[i + 1:])
        return replace(rest, candidates=(name, *(c for c in rest.candidates if c != name)))
    return got


def _read_tokens(tokens: list[str]) -> _Words:
    lows = [t.lower() for t in tokens]
    exact_side = next((s for t in tokens if (s := _side_of(t, typos=False))), None)
    taken, marked = _claim_marked_values(lows)
    stop: float | None = None
    for name, value in marked:  # G4
        if name in _STOP_MARKERS and stop is None:
            stop = parse_value("stop", value)
    candidates: list[str] = []
    unread: list[str] = []
    names_too: list[int] = []
    side: Side | None = exact_side
    size: float | None = None
    leverage: float | None = None
    for i, token in enumerate(tokens):
        low = lows[i]
        if i in taken:
            continue
        if _side_of(token, typos=False):
            continue
        if exact_side is None and side is None and (typo := _side_of(token, typos=True)):
            side = typo
            continue
        if _VALUE_SHAPED.fullmatch(low):  # G5
            if name_of(token) is not None:
                names_too.append(i)
            if low.endswith("%"):
                continue
            if _LEVERAGE_SHAPED.fullmatch(low):
                if leverage is None:
                    leverage = parse_value("leverage", low)
            elif size is None:
                size = parse_value("size", low)
            continue
        if _TIMEFRAME_TOKEN.fullmatch(low) or low in _FILLER:
            continue
        if (coin := _coin_of(token)) is None:
            unread.append(token)
        elif coin not in candidates:
            candidates.append(coin)
    return _Words(
        side, size, leverage, stop, tuple(candidates), tuple(unread), tuple(names_too)
    )


def reads_whole_line(words: list[str], tracked: Collection[str]) -> bool:
    """TG-FORGIVING-W1 rule 8 for a slashless `check …` line: `/check` reads every word — a side,
    a value or its marker, a timeframe, a filler word — and each coin-shaped word is one of
    `tracked`, at least one. The very reading `parse_line` makes (one derivation, review 1 R5)."""
    listed = {c.upper() for c in tracked}
    got = _read_words(words, listed)
    listed |= coin_names.names()  # `HL` too: no word of a check names an exchange
    return bool(got.candidates) and not got.unread and set(got.candidates) <= listed


_EDGE_PUNCT: Final = "\"'()[]{}!?;:"


def parse_value(field: Field, text: str) -> float | None:
    """The value typed after an `Others` prompt, forgivingly (copy v3), or None to ask again.

    size: `2500` `2,500` `$2,500` `2.5k` `2500 usd` · leverage: `3` `3x` `3X` `x3` `3 x` ·
    stop: `1.5` `1.5%` `1,5` `stop 1.5` `sl 1.5`. Case and stray words are ignored; the first
    number is the value. A value in another reader's unit (`READER_UNITS`) or outside what the
    tool accepts is None. The line's grammar reads every value through this same function."""
    words = [w for w in (w.strip(_EDGE_PUNCT).rstrip(".") for w in text.split()) if w]
    first = next((t for t in _tokens(words) if _units_of(t.lower()) is not None), None)
    return None if first is None else _read_token(field, first)


# ── the callback data ────────────────────────────────────────────────────────────────────────

_SIDE_CODE: Final[dict[str, str]] = {"long": "l", "short": "s"}
_CODE_SIDE: Final[dict[str, Side]] = {"l": "long", "s": "short"}
_ACTS: Final = frozenset({"c", "r", "oz", "ox", "op", "n"})
_OTHERS_FIELD: Final[dict[str, Field]] = {"oz": "size", "ox": "leverage", "op": "stop"}


def _enc(value: float | None) -> str:
    if value is None:
        return "0"
    return str(int(value)) if value == int(value) else f"{value:.2f}".rstrip("0").rstrip(".")


def encode(act: str, draft: Draft) -> str:
    """`chk:<act>:<coin>:<side>:<size>:<leverage>:<stop>`; `-` for a missing coin or side, `0`
    for no leverage or no stop. No exchange, so the coin is its usual name (TG-COIN-NAMES-W1)."""
    return ":".join([
        "chk", act, coin_names.name(draft.coin or "-"), _SIDE_CODE.get(draft.side or "", "-"),
        _enc(draft.size_usd), _enc(draft.leverage), _enc(draft.stop_pct),
    ])


def decode(data: str | None) -> tuple[str, Draft] | None:
    """The inverse of `encode`, refusing anything it did not mint (a forged or stale payload). A
    button sent before the names came holds an old text: it reads as its name."""
    parts = (data or "").split(":")
    if len(parts) != 7 or parts[0] != "chk" or parts[1] not in _ACTS:
        return None
    _, act, coin, side, size, lev, stop = parts
    # with `$`, as a name of one letter is read (`_coin_of`): without a table it changes nothing
    coin_ok = None if coin == "-" else _coin_of(f"${coin}")
    if coin != "-" and coin_ok != coin:
        return None
    if side != "-" and side not in _CODE_SIDE:
        return None
    size_v = _in_range("size", _number(size))
    lev_v = None if lev == "0" else _in_range("leverage", _number(lev))
    stop_v = None if stop == "0" else _in_range("stop", _number(stop))
    if size_v is None or (lev != "0" and lev_v is None) or (stop != "0" and stop_v is None):
        return None
    named = None if coin_ok is None else coin_names.name(coin_ok)
    return act, Draft(named, _CODE_SIDE.get(side), size_v, lev_v, stop_v)


# ── the result ───────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class CheckResult:
    """The tool's answer, reduced to the nine fields an answer may be built from (2.1, ruling Q3)."""

    decision: Decision
    reasons: tuple[Mapping[str, Any], ...]
    rules: tuple[Mapping[str, Any], ...]
    best_venue: Mapping[str, Any] | None
    calc: Mapping[str, Any]
    venues: tuple[Mapping[str, Any], ...]
    hold_hours: float | None
    timeframe: str | None
    regime: Mapping[str, Any] | None


@dataclass(frozen=True)
class CheckError:
    """A check that produced no answer. `code` is the tool's own when it sent one."""

    code: str


CheckOutcome = CheckResult | CheckError


def _dicts(value: Any) -> tuple[Mapping[str, Any], ...]:
    return tuple(v for v in value if isinstance(v, Mapping)) if isinstance(value, list) else ()


def _num(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value) if math.isfinite(value) else None


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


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
    regime = answer.get("regime")
    return CheckResult(
        decision=decision,
        reasons=_dicts(answer.get("reasons")),
        rules=_dicts(answer.get("rules")),
        best_venue=best if isinstance(best, Mapping) else None,
        calc=calc if isinstance(calc, Mapping) else {},
        venues=_dicts(answer.get("venues")),
        hold_hours=_num(answer.get("hold_hours")),
        timeframe=_text(answer.get("timeframe")),
        regime=regime if isinstance(regime, Mapping) else None,
    )


# ── the words, arranged ──────────────────────────────────────────────────────────────────────


def _headline(req: CheckRequest, res: CheckResult) -> str:
    return messages.check_headline(
        res.decision, coin_names.show_typed(req.coin), req.side, req.size_usd, req.leverage,
        req.stop_pct, res.hold_hours,
    )


def render_answer(req: CheckRequest, res: CheckResult) -> str:
    """The answer (copy v3 §7): the headline, why it is not a GO, then the deciding numbers.

    The ✗ lines are the tool's own sentences for every reason that blocks or adjusts — the reasons
    ARE the failed rules in the tool's words, and they are also how a CAUTION with no failed rule
    of the user's (funding due in minutes, a closed market) still says why. A GO has none."""
    lines = [_headline(req, res)]
    failed = [
        messages.check_failed_line(d)
        for r in res.reasons
        if r.get("severity") in ("block", "adjust") and (d := _text(r.get("detail")))
    ]
    lines += failed or [messages.CHECK_NO_RULE_FAILED]
    numbers: list[str] = []
    best = res.best_venue or {}
    exchange, usd, bps = _text(best.get("exchange")), _num(best.get("est_cost_usd")), _num(best.get("est_cost_bps"))
    if exchange and usd is not None and bps is not None:
        numbers.append(messages.check_cheapest(exchange, usd, bps))
    if (accuracy := _num(res.calc.get("accuracy_needed_pct"))) is not None:
        numbers.append(messages.check_break_even(accuracy))
    funding = next((r for r in res.rules if r.get("id") == "maxFundingBps"), None)
    if funding is not None and res.hold_hours is not None:
        value, limit = _num(funding.get("value")), _num(funding.get("limit"))
        if value is not None and limit is not None:
            numbers.append(messages.check_funding(res.hold_hours, value, limit))
    regime = res.regime or {}
    label, conf, tf = _text(regime.get("label")), _num(regime.get("confidence")), _text(regime.get("timeframe"))
    if label and conf is not None and tf:
        numbers.append(messages.check_regime(tf, label, conf))
    if numbers:
        lines += ["", *numbers]
    return "\n".join(lines)


#: The default rule whose unchecked sentence names an API field (copy §8 rewords it).
_LIQ_RULE: Final = "noLiqBeforeStop"


def render_numbers(req: CheckRequest, res: CheckResult) -> str:
    """`📋 All the numbers` (copy v3 §8, v1's text): the answer stays, the detail goes beneath it.

    One line per rule — ✓, ✗ or · and the tool's sentence, the unchecked ones last — except the
    unchecked liquidation rule, which the bot words itself. Then ONE venue line, cheapest first,
    and the break-even line. Venue names are v1's (`messages.check_venue_name`)."""
    rules = sorted(res.rules, key=lambda r: r.get("result") == "not_evaluated")
    lines = [
        messages.CHECK_LIQ_UNCHECKED
        if r.get("id") == _LIQ_RULE and r.get("result") == "not_evaluated"
        else messages.check_rule_line(str(r.get("result")), d)
        for r in rules
        if (d := _text(r.get("detail")))
    ]
    costs = sorted(
        ((ex, usd) for v in res.venues
         if (ex := _text(v.get("exchange"))) and (usd := _num(v.get("est_cost_usd"))) is not None),
        key=lambda c: c[1],
    )
    if costs and res.hold_hours is not None:
        lines.append(messages.check_venue_costs(costs, res.hold_hours))
    accuracy = _num(res.calc.get("accuracy_needed_pct"))
    move = _num(res.calc.get("expected_move_pct"))
    if accuracy is not None and move is not None and res.hold_hours is not None:
        lines.append(messages.check_break_even_detail(accuracy, res.hold_hours, move))
    answer = render_answer(req, res)
    return answer + "\n\n" + "\n".join(lines) if lines else answer


def _button(label: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(label, callback_data=data)


def answer_kb(req: CheckRequest) -> InlineKeyboardMarkup:
    """The answer's buttons, ✓ on what is in use (copy v3 §7, Mr.1's layout).

    A preset re-checks with its value. The button in use does nothing — except a stop, where it
    takes the stop off (there is no `No stop` button). `Others` asks for a typed value; once one is
    in use, that slot shows it with the ✓ and still opens the prompt."""
    draft, mark = req.draft(), messages.CHECK_IN_USE_MARK

    def row(field: Field, presets: tuple[float | None, ...], current: float | None,
            label: Callable[[float | None], str], others: str) -> list[InlineKeyboardButton]:
        buttons = []
        for value in presets:
            if value == current:
                data = encode("r", replace(draft, stop_pct=None)) if field == "stop" else _NOOP
                buttons.append(_button(label(value) + mark, data))
            else:
                buttons.append(_button(label(value), encode("r", _with(draft, field, value))))
        custom = current is not None and current not in presets
        buttons.append(_button(
            label(current) + mark if custom else messages.CHECK_OTHERS_BUTTON, encode(others, draft)
        ))
        return buttons

    return InlineKeyboardMarkup([
        row("size", SIZE_PRESETS, req.size_usd,
            lambda v: messages.check_usd_order(v or 0), "oz"),
        row("leverage", LEVERAGE_PRESETS, req.leverage,
            lambda v: messages.CHECK_NO_LEVERAGE_BUTTON if v is None else messages.check_leverage(v), "ox"),
        row("stop", STOP_PRESETS, req.stop_pct,
            lambda v: messages.check_stop(v or 0), "op"),
        [_button(messages.CHECK_ALL_NUMBERS_BUTTON, encode("n", draft))],
    ])


def _with(draft: Draft, field: Field, value: float | None) -> Draft:
    if field == "size":
        return replace(draft, size_usd=value if value is not None else DEFAULT_SIZE_USD)
    if field == "leverage":
        return replace(draft, leverage=value)
    return replace(draft, stop_pct=value)


def watched_coins(db: Database, chat_id: int) -> list[str]:
    """The coins this chat watches, as tickers, outside QUICK_COINS, first-seen order: each by the
    name its watch shows, or, for want of one there, the name other exchanges give that text."""
    watched: list[str] = []
    try:
        rows = db.list_watches(chat_id)
    except Exception:  # noqa: BLE001 — a read blip costs the extra row, never the prompt
        rows = []
    for r in rows:
        coin = _coin_of(f"${coin_names.name(coin_names.name(str(r['coin']), str(r['exchange'])))}")
        if coin and coin not in QUICK_COINS and coin not in watched:
            watched.append(coin)
    return watched


def coin_kb(db: Database, chat_id: int, draft: Draft) -> InlineKeyboardMarkup:
    """BTC ETH SOL, then up to three coins this chat watches. Each tap keeps the rest of the line."""
    watched = watched_coins(db, chat_id)[:MAX_WATCHED_COINS]
    return InlineKeyboardMarkup([
        [_coin_button(c, draft) for c in row] for row in (QUICK_COINS, watched) if row
    ])


def _coin_button(coin: str, draft: Draft) -> InlineKeyboardButton:
    return _button(coin_names.show(coin), encode("c", replace(draft, coin=coin)))


def side_kb(draft: Draft) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[
        _button(messages.CHECK_LONG_BUTTON, encode("r", replace(draft, side="long"))),
        _button(messages.CHECK_SHORT_BUTTON, encode("r", replace(draft, side="short"))),
    ]])


# ── the call ─────────────────────────────────────────────────────────────────────────────────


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


# ── delivery ─────────────────────────────────────────────────────────────────────────────────

Screen = Any  # a Message, a CallbackQuery, or a `_MessageRef` — anything `_edit` can edit
Markup = InlineKeyboardMarkup | None


@dataclass(frozen=True)
class CheckCopy:
    """The words, arranged. `COPY` binds Mr.1's; the metering tests bind placeholders."""

    #: "⏳ Checking …" for a request.
    checking: Callable[[CheckRequest], str]
    #: The answer and its buttons.
    answer: Callable[[CheckRequest, CheckResult], tuple[str, Markup]]
    #: `📋 All the numbers` and its buttons.
    numbers: Callable[[CheckRequest, CheckResult], tuple[str, Markup]]
    #: The reply to a check that produced no answer. It uses no alert.
    failed: str
    #: A coin the tool does not list: the coin prompt again. It uses no alert.
    unknown_coin: Callable[[CheckRequest], tuple[str, Markup]]


def _unknown_coin(req: CheckRequest) -> tuple[str, Markup]:
    # The coin buttons need the chat's watches; `run_check` has no db here, so this binding shows
    # the three quick coins. The handler's `COPY` is rebound per chat in `_copy_for`.
    draft = replace(req.draft(), coin=None)
    keyboard = [[_coin_button(c, draft) for c in QUICK_COINS]]
    return messages.check_unknown_coin(req.coin), InlineKeyboardMarkup(keyboard)


COPY: Final = CheckCopy(
    checking=lambda req: messages.check_checking(coin_names.show_typed(req.coin), req.side),
    answer=lambda req, res: (render_answer(req, res), answer_kb(req)),
    numbers=lambda req, res: (render_numbers(req, res), answer_kb(req)),
    failed=messages.CHECK_FAILED,
    unknown_coin=_unknown_coin,
)


def _copy_for(db: Database, chat_id: int) -> CheckCopy:
    """`COPY`, with the unknown-coin prompt carrying this chat's watched coins too."""

    def unknown(req: CheckRequest) -> tuple[str, Markup]:
        draft = replace(req.draft(), coin=None)
        return messages.check_unknown_coin(req.coin), coin_kb(db, chat_id, draft)

    return replace(COPY, unknown_coin=unknown)


_K = TypeVar("_K")
_V = TypeVar("_V")


class _Bounded(Generic[_K, _V]):
    """A small LRU map: the newest `cap` entries."""

    def __init__(self, cap: int = 1024) -> None:
        self._cap = cap
        self._data: OrderedDict[_K, _V] = OrderedDict()

    def get(self, key: _K) -> _V | None:
        if key in self._data:
            self._data.move_to_end(key)
            return self._data[key]
        return None

    def put(self, key: _K, value: _V) -> None:
        self._data[key] = value
        self._data.move_to_end(key)
        while len(self._data) > self._cap:
            self._data.popitem(last=False)

    def pop(self, key: _K) -> _V | None:
        return self._data.pop(key, None)

    def keys(self) -> list[_K]:
        return list(self._data)

    def clear(self) -> None:
        self._data.clear()


@dataclass(frozen=True)
class _Pending:
    """An `Others` prompt: which value it asks for, and the answer message it re-checks."""

    field: Field
    answer_message_id: int
    request: CheckRequest


_ANSWERS: _Bounded[tuple[int, int], tuple[CheckRequest, CheckResult]] = _Bounded()
#: (chat, prompt message) → the prompt. A Telegram reply to a prompt finds it here.
_PENDING: _Bounded[tuple[int, int], _Pending] = _Bounded()
#: chat → its latest prompt still waiting. The chat's next non-command text answers it, reply or
#: not (copy §7: "sent so the user's next message answers it"; ruling 2026-12-20T17:32 #1).
_LATEST: _Bounded[int, int] = _Bounded()
#: (chat, answer message) while its check runs: a second tap on it starts nothing (ruling #2).
_RUNNING: set[tuple[int, int]] = set()
#: TG-FORGIVING-W1 rule 8: (chat, message) → the `/` command a private slashless line means. The
#: handlers' FORGET_GROUP callback decides it ONCE per message (`mark_slashless`); this module's
#: forget and prompt-reply filter, and the free-text handler, all read that one decision.
_SLASHLESS: _Bounded[tuple[int, int], str] = _Bounded(256)
#: The handler group that forgets a chat's waiting prompt on a command or another flow's button.
#: A group of its own, ahead of every other (PTB runs at most one handler per group, so sharing
#: one — `chat_member.HANDLER_GROUP` is -2 — would rest on registration order). Never stops an
#: update.
FORGET_GROUP: Final = -3

# ── F5: the per-chat cap on unanswered tool calls ──
UNMETERED_CAP: Final = 5
UNMETERED_WINDOW_S: Final = 60.0
#: Test seam: the clock the cap's window reads.
_clock: Callable[[], float] = time.monotonic
#: chat → tool calls running now (each counts toward the cap until it ends metered).
_IN_FLIGHT: dict[int, int] = {}
#: chat → when each of its recent calls ended without an answer.
_UNMETERED: dict[int, deque[float]] = {}

#: Mr.1's three prompts → the value each asks for.
PROMPT_FIELD: Final[dict[str, Field]] = {
    messages.CHECK_FILL_SIZE: "size",
    messages.CHECK_FILL_LEVERAGE: "leverage",
    messages.CHECK_FILL_STOP: "stop",
}
FIELD_PROMPT: Final[dict[Field, str]] = {v: k for k, v in PROMPT_FIELD.items()}


def reset_state() -> None:
    """Tests, and what a restart does: forget every cached answer and waiting prompt."""
    _ANSWERS.clear()
    _PENDING.clear()
    _LATEST.clear()
    _RUNNING.clear()
    _IN_FLIGHT.clear()
    _UNMETERED.clear()
    _SLASHLESS.clear()


def _may_call(chat_id: int) -> bool:
    """Under the cap: calls in flight plus calls that ended unanswered in the window."""
    ended = _UNMETERED.get(chat_id)
    if ended is not None:
        cutoff = _clock() - UNMETERED_WINDOW_S
        while ended and ended[0] <= cutoff:
            ended.popleft()
        if not ended:
            del _UNMETERED[chat_id]
            ended = None
    return _IN_FLIGHT.get(chat_id, 0) + (len(ended) if ended else 0) < UNMETERED_CAP


def _settle(chat_id: int, *, metered: bool) -> None:
    left = _IN_FLIGHT.get(chat_id, 1) - 1
    if left > 0:
        _IN_FLIGHT[chat_id] = left
    else:
        _IN_FLIGHT.pop(chat_id, None)
    if not metered:
        _UNMETERED.setdefault(chat_id, deque()).append(_clock())


def _wait_for(chat_id: int, prompt_id: int, pending: _Pending) -> None:
    _PENDING.put((chat_id, prompt_id), pending)
    _LATEST.put(chat_id, prompt_id)


def _forget(chat_id: int, *, answer_message_id: int | None = None) -> None:
    """Forget this chat's waiting prompts — all of them, or only those of one answer."""
    for key in _PENDING.keys():
        pending = _PENDING.get(key)
        if key[0] == chat_id and pending is not None and (
            answer_message_id is None or pending.answer_message_id == answer_message_id
        ):
            _PENDING.pop(key)
    latest = _LATEST.get(chat_id)
    if latest is not None and _PENDING.get((chat_id, latest)) is None:
        _LATEST.pop(chat_id)


def _is_prompt(message: Any) -> bool:
    author = getattr(message, "from_user", None)
    return bool(
        message is not None and getattr(author, "is_bot", False)
        and (getattr(message, "text", None) or "") in PROMPT_FIELD
    )


def _message_key(message: Any) -> tuple[int, int] | None:
    chat_id = getattr(getattr(message, "chat", None), "id", None)
    message_id = getattr(message, "message_id", None)
    return (chat_id, message_id) if isinstance(chat_id, int) and isinstance(message_id, int) else None


def mark_slashless(message: Any, command: str) -> None:
    """TG-FORGIVING-W1 rule 8: this private line means `command` (`/watch eth 4h`)."""
    if (key := _message_key(message)) is not None:
        _SLASHLESS.put(key, command)


def slashless_command(message: Any) -> str | None:
    """The `/` command this private slashless line was read as (rule 8), or None."""
    key = _message_key(message)
    return None if key is None else _SLASHLESS.get(key)


def is_command(message: Any) -> bool:
    """A `/` command, or a line read as one (rule 8): it clears a waiting prompt and is never a
    prompt's answer."""
    text = getattr(message, "text", None) or ""
    return text.startswith("/") or (bool(text) and slashless_command(message) is not None)


def takes_text(message: Any) -> bool:
    """Whether `/check` answers this private-chat text: it replies to one of the three prompts, or
    the chat has a prompt waiting. A command never is (it clears the prompt instead) — and nor is a
    line read as one (TG-FORGIVING-W1 rule 8)."""
    text = getattr(message, "text", None) or ""
    chat = getattr(message, "chat", None)
    if not text or is_command(message) or not is_private(chat):
        return False
    if _is_prompt(getattr(message, "reply_to_message", None)):
        return True
    return _LATEST.get(getattr(chat, "id", 0)) is not None


def forget_on_update(update: Any) -> None:
    """FORGET_GROUP's callback: a command (or a line read as one, TG-FORGIVING-W1 rule 8), or a
    tap on another flow's button, clears the chat's waiting prompt — so a wizard's typed ticker is
    never read as a size."""
    chat = getattr(update, "effective_chat", None)
    chat_id = getattr(chat, "id", None)
    if not isinstance(chat_id, int):
        return
    query = getattr(update, "callback_query", None)
    if query is not None:
        if not (getattr(query, "data", None) or "").startswith("chk:"):
            _forget(chat_id)
        return
    message = getattr(update, "message", None)
    if is_command(message):
        _forget(chat_id)


def _message_id(target: Any) -> int | None:
    msg = getattr(target, "message", None) if isinstance(target, CallbackQuery) or hasattr(
        target, "edit_message_text"
    ) else target
    mid = getattr(msg, "message_id", None)
    return mid if isinstance(mid, int) else None


class _MessageRef:
    """An earlier answer, known by its id — what an `Others` reply re-checks in place."""

    def __init__(self, bot: Any, chat_id: int, message_id: int) -> None:
        self._bot, self._chat_id, self.message_id = bot, chat_id, message_id

    async def edit_text(self, text: str, reply_markup: Markup = None, **_kw: Any) -> None:
        await self._bot.edit_message_text(
            text=text, chat_id=self._chat_id, message_id=self.message_id,
            reply_markup=reply_markup, disable_web_page_preview=True,
        )


async def _edit(target: Screen, text: str, markup: Markup) -> None:
    """Edit `target` in place: a `CallbackQuery` edits the tapped message, a `Message` itself."""
    if isinstance(target, CallbackQuery) or hasattr(target, "edit_message_text"):
        await target.edit_message_text(text, reply_markup=markup, disable_web_page_preview=True)
        return
    await target.edit_text(text, reply_markup=markup, disable_web_page_preview=True)


async def _reply(fallback: Any, text: str, markup: Markup) -> int | None | bool:
    """One reply under `fallback`: its message id, True when Telegram gave none back, else False."""
    try:
        sent = await fallback.reply_text(text, reply_markup=markup, disable_web_page_preview=True)
    except Exception as e:  # noqa: BLE001 — blocked, or Telegram refused the send
        log.warning(json.dumps({"event": "check_send_failed", "err": str(e)[:160]}))
        return False
    mid = getattr(sent, "message_id", None)
    return mid if isinstance(mid, int) else True


async def _show(screen: Screen | None, fallback: Any, text: str, markup: Markup) -> int | None | bool:
    """Put `text` on the screen: the edit, else one reply under `fallback`.

    Returns the id of the message that now holds it (True when the id is unknown), or False when
    Telegram accepted neither — the only meaning of "delivered" a `check` row may rest on (IC2)."""
    if screen is not None:
        try:
            await _edit(screen, text, markup)
            return _message_id(screen) or True
        except Exception as e:  # noqa: BLE001 — the message went away, or Telegram refused the edit
            log.warning(json.dumps({"event": "check_edit_failed", "err": str(e)[:160]}))
    if fallback is None:
        return False
    return await _reply(fallback, text, markup)


async def run_check(
    db: Database,
    chat_id: int,
    req: CheckRequest,
    screen: Screen,
    copy: CheckCopy = COPY,
    *,
    fallback: Any = None,
    view: Literal["answer", "numbers"] = "answer",
) -> bool:
    """Run one check and turn `screen` (already showing "Checking…") into its answer.

    Returns True iff an answer was delivered — and then, and only then, writes the one `check` row
    (`record_call_delivered`, which also meters it). A check without an answer turns `screen` into
    the failure reply (or, for a coin the tool does not list, the coin prompt) and writes nothing.
    A chat at the cap (`UNMETERED_CAP`) gets the failure reply with no call at all."""
    if not _may_call(chat_id):
        await _show(screen, fallback, copy.failed, None)
        log.info(json.dumps({"event": "check_capped", "chat_id": chat_id}))
        return False
    _IN_FLIGHT[chat_id] = _IN_FLIGHT.get(chat_id, 0) + 1
    metered = False
    try:
        metered = await _call_and_show(db, chat_id, req, screen, copy, fallback=fallback, view=view)
    finally:
        _settle(chat_id, metered=metered)
    return metered


async def _call_and_show(
    db: Database,
    chat_id: int,
    req: CheckRequest,
    screen: Screen,
    copy: CheckCopy,
    *,
    fallback: Any,
    view: Literal["answer", "numbers"],
) -> bool:
    outcome = await fetch_check(req)
    if isinstance(outcome, CheckError):
        if outcome.code == ERR_COIN_NOT_LISTED:
            text, markup = copy.unknown_coin(req)
        else:
            text, markup = copy.failed, None
        await _show(screen, fallback, text, markup)
        log.info(json.dumps({
            "event": "check_failed", "chat_id": chat_id, "coin": req.coin, "code": outcome.code,
        }))
        return False
    text, markup = (copy.numbers if view == "numbers" else copy.answer)(req, outcome)
    shown = await _show(screen, fallback, text, markup)
    if shown is False:
        log.info(json.dumps({"event": "check_undelivered", "chat_id": chat_id, "coin": req.coin}))
        return False
    record_call_delivered(db, chat_id, ALERT_SOURCE)
    if isinstance(shown, int) and not isinstance(shown, bool):
        _ANSWERS.put((chat_id, shown), (req, outcome))
    log.info(json.dumps({
        "event": "check_answered", "chat_id": chat_id, "coin": req.coin, "side": req.side,
        "decision": outcome.decision,
    }))
    return True


async def _begin(screen: Screen | None, fallback: Any, text: str) -> Screen | None:
    """Show "⏳ Checking…": edit `screen`, else reply under `fallback`. Returns what to edit next."""
    if screen is not None:
        try:
            await _edit(screen, text, None)
            return screen
        except Exception as e:  # noqa: BLE001
            log.warning(json.dumps({"event": "check_edit_failed", "err": str(e)[:160]}))
    if fallback is None:
        return None
    try:
        return await fallback.reply_text(text, disable_web_page_preview=True)
    except Exception as e:  # noqa: BLE001
        log.warning(json.dumps({"event": "check_send_failed", "err": str(e)[:160]}))
        return None


async def _run(
    db: Database,
    chat_id: int,
    req: CheckRequest,
    *,
    screen: Screen | None,
    fallback: Any,
    wall_to: Any,
    view: Literal["answer", "numbers"] = "answer",
) -> bool:
    """The wall first (no row), then "⏳ Checking…", then the answer (one row, once delivered).

    An answer whose check is running takes no second one: the key is taken before the first await,
    so a second tap — however quick — finds it and starts nothing (no call, no alert)."""
    mid = _message_id(screen) if screen is not None else None
    key = (chat_id, mid) if mid is not None else None
    if key is not None:
        if key in _RUNNING:
            log.info(json.dumps({"event": "check_tap_while_running", "chat_id": chat_id}))
            return False
        _RUNNING.add(key)
        _forget(chat_id, answer_message_id=mid)
    try:
        wall = handle_check(db, chat_id)
        if wall is not None:
            await send_reply(wall_to, wall)
            return False
        copy = _copy_for(db, chat_id)
        shown = await _begin(screen, fallback, copy.checking(req))
        if shown is None:
            return False
        return await run_check(db, chat_id, req, shown, copy, fallback=fallback, view=view)
    finally:
        if key is not None:
            _RUNNING.discard(key)


async def _advance(
    db: Database, chat_id: int, draft: Draft, *, query: Any, origin: Any
) -> None:
    """Ask for what is missing — the coin, then the side — or run the check."""
    req = draft.request()
    if req is not None:
        await _run(db, chat_id, req, screen=query, fallback=origin,
                   wall_to=query if query is not None else origin)
        return
    if draft.coin is None:
        text, markup = messages.CHECK_WHICH_COIN, coin_kb(db, chat_id, draft)
    else:
        text = messages.check_which_side(coin_names.show_typed(draft.coin))
        markup = side_kb(draft)
    try:
        if query is not None:
            await query.edit_message_text(text, reply_markup=markup, disable_web_page_preview=True)
        else:
            await origin.reply_text(text, reply_markup=markup, disable_web_page_preview=True)
    except Exception as e:  # noqa: BLE001 — a prompt Telegram refused costs nothing; log, never raise
        log.warning(json.dumps({"event": "check_prompt_failed", "err": str(e)[:160]}))


# ── the three ways in ────────────────────────────────────────────────────────────────────────


async def on_command(db: Database, chat_id: int, message: Any, words: list[str]) -> None:
    """`/check [line]` in a private chat (the handler refuses groups first). A walled chat gets
    the wall at once, before any prompt."""
    wall = handle_check(db, chat_id)
    if wall is not None:
        await send_reply(message, wall)
        return
    # TG-FORGIVING-W1: the line is read against the coins the bot tracks (copy T5, rule 2), so
    # `/check i want to long DOGE` reads DOGE. The fetch is bounded and never raises; None → the
    # warm cache, as before.
    universe = await asyncio.to_thread(asset_universe.coin_list) if words else None
    await _advance(db, chat_id, parse_line(words, watched_coins(db, chat_id), universe),
                   query=None, origin=message)


async def on_callback(db: Database, chat_id: int, query: Any) -> None:
    """A `chk:` button. Picking a coin or a side, opening a prompt, the button in use and
    `📋 All the numbers` on a cached answer use no alert; a re-check is one, once delivered."""
    try:
        await query.answer()
    except Exception:  # noqa: BLE001 — an expired tap still does its work
        pass
    msg = query.message
    # Duck-typed, like `reply.send_reply`: a tap on a message too old to read (`InaccessibleMessage`)
    # has a chat but no `reply_text`, and is refused below by `_show` rather than here.
    mid = getattr(msg, "message_id", None)
    if msg is None or not isinstance(mid, int) or not is_private(getattr(msg, "chat", None)):
        return
    parsed = decode(query.data)
    if parsed is None:
        return
    act, draft = parsed
    if act in ("c", "r"):
        await _advance(db, chat_id, draft, query=query, origin=msg)
        return
    req = draft.request()
    if req is None:
        return
    if act in _OTHERS_FIELD:
        field = _OTHERS_FIELD[act]
        prompt = await msg.reply_text(FIELD_PROMPT[field], reply_markup=ForceReply())
        if isinstance(pid := getattr(prompt, "message_id", None), int):
            _wait_for(chat_id, pid, _Pending(field, mid, req))
        return
    cached = _ANSWERS.get((chat_id, mid))
    # the typed word was checked as typed; its buttons hold its name
    if cached is not None and replace(cached[0], coin=coin_names.name(cached[0].coin)) == req:
        text, markup = COPY.numbers(req, cached[1])
        try:
            await query.edit_message_text(text, reply_markup=markup, disable_web_page_preview=True)
        except Exception as e:  # noqa: BLE001 — "message is not modified" on a second tap
            log.info(json.dumps({"event": "check_numbers_unchanged", "err": str(e)[:120]}))
        return
    await _run(db, chat_id, req, screen=query, fallback=msg, wall_to=query, view="numbers")


async def on_text(db: Database, chat_id: int, bot: Any, message: Any) -> None:
    """The answer to an `Others` prompt: a reply to it, or the chat's next text while it waits.

    Re-checks that answer in place with the value; asks again in the same words when the value
    cannot be read or the tool would refuse it. A reply to a prompt the bot no longer knows (a
    restart) gets the failure reply, so it never ends in silence."""
    target = getattr(message, "reply_to_message", None)
    key: tuple[int, int] | None
    if _is_prompt(target) and isinstance(tid := getattr(target, "message_id", None), int):
        key = (chat_id, tid)
        pending = _PENDING.get(key)
        if pending is None:
            await message.reply_text(messages.CHECK_FAILED, disable_web_page_preview=True)
            return
    else:
        latest = _LATEST.get(chat_id)
        key = (chat_id, latest) if latest is not None else None
        pending = _PENDING.get(key) if key is not None else None
        if pending is None:
            return
    field = pending.field
    value = parse_value(field, getattr(message, "text", None) or "")
    if value is None:
        prompt = await message.reply_text(FIELD_PROMPT[field], reply_markup=ForceReply())
        if key is not None:
            _PENDING.pop(key)
        if isinstance(pid := getattr(prompt, "message_id", None), int):
            _wait_for(chat_id, pid, pending)
        return
    current = _ANSWERS.get((chat_id, pending.answer_message_id))
    base = current[0] if current is not None else pending.request
    req = _with(base.draft(), field, value).request()
    if req is None:
        return
    screen = _MessageRef(bot, chat_id, pending.answer_message_id)
    await _run(db, chat_id, req, screen=screen, fallback=message, wall_to=message)


class _PromptReplyFilter(filters.MessageFilter):
    """`takes_text` as a filter: a reply to a prompt, or any text while the chat's prompt waits."""

    def filter(self, message: Message) -> bool:
        return takes_text(message)


class _CommandFilter(filters.MessageFilter):
    """`is_command` as a filter: a `/` command, or a line read as one (rule 8)."""

    def filter(self, message: Message) -> bool:
        return is_command(message)


#: A `/` command or a line read as one (TG-FORGIVING-W1 rule 8, review 1 R3): a text step of a
#: wizard skips it, so the line runs as its command.
COMMAND_LIKE: filters.MessageFilter = _CommandFilter()

#: The handler's filter: a private-chat text that answers an `Others` prompt.
PROMPT_REPLY: Final = (
    filters.TEXT & ~filters.COMMAND & filters.ChatType.PRIVATE & _PromptReplyFilter()
)
