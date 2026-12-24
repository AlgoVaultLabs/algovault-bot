"""TG-FORGIVING-W1 — the ONE grammar every typed command reads through (copy T5, rules 1–3).

WHAT THIS MODULE OWNS
  * G1, the tokenizer (moved here from `check._tokens`): whitespace words, edge-stripped
    Unicode-aware, split on commas outside a value, with units and two-word markers joined;
  * G2, the value shapes and the three value readers `/check` uses (size, leverage, stop), with
    the tool's bounds — a reader accepts only its own units (`READER_UNITS`);
  * the field readers every command uses: coin (G6 + the coin list), timeframe (`4h`, `4 h`,
    `4hr`, `4 hours`, `daily`, `1 day`, `15min`), exchange (`EXCHANGES` + aliases, punctuation-
    insensitive: `Gate.io` → GATE), count (`top 20`, `top20`, `20`), alert type (`call`, `calls`,
    `signal(s)` → calls), lens (`recognized_rank_tokens`), cadence (`every <tf>`) and the
    notifications toggle;
  * `read`: one line → a `Reading` for any `Command` that declares its fields. Any order, any
    case (rule 1); a word no reader claims is skipped (rule 3), and kept in `Reading.unknown` so
    the slashless rule can refuse a line that holds one.

WHAT IT MAY NOT DO
  * fetch. The coin list is the caller's to fetch (`asset_universe.coin_list`); `read` takes it
    as a value, or as a function it calls only when the line holds a coin-shaped word.
  * reply. Every word a user sees lives in `messages.py`.
"""
from __future__ import annotations

import math
import re
import unicodedata
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field
from typing import Any, Final, Literal

from . import coin_names
from .capabilities import recognized_rank_tokens
from .scan_digest import VALID_CADENCES
from .validators import (
    ALERT_TYPES,
    COIN_RE,
    DEFAULT_ALERT_TYPE,
    DEFAULT_EXCHANGE,
    EXCHANGE_ALIASES,
    EXCHANGES,
    PUSH_TIMEFRAMES,
    TIMEFRAMES,
)

# ── the value layer (G1–G5's shapes; moved verbatim from check.py) ──────────────────────────────

Field = Literal["size", "leverage", "stop"]

# The tool's own bounds (signal `src/lib/tool-param-schema.ts` PRE_TRADE_CHECK_PARAM_DECL). A value
# outside them is never sent: a typed one is ignored, an `Others` reply is asked for again.
SIZE_MAX_USD: Final = 100_000_000
LEVERAGE_MIN: Final = 1.0
LEVERAGE_MAX: Final = 200.0
STOP_MIN_PCT: Final = 0.01
STOP_MAX_PCT: Final = 50.0
COIN_MAX_LEN: Final = 20

#: G6's second pool: the coins a line prefers after the coin list (`/check` alone shows these).
QUICK_COINS: Final[tuple[str, ...]] = ("BTC", "ETH", "SOL")

_NUM: Final = r"\d[\d,]*(?:\.\d+)?"
_CUR_PREFIX: Final = r"(?:\$|usdt|usdc|usd)"
VALUE_BODY: Final = (
    rf"(?:-?(?:{_CUR_PREFIX}?{_NUM}(?:x|%|k?(?:\$|usd|usdt|usdc)?)|x{_NUM}))"
)
VALUE_SHAPED: Final = re.compile(rf"^{VALUE_BODY}$")
LEVERAGE_SHAPED: Final = re.compile(rf"^-?(?:{_CUR_PREFIX}?{_NUM}x|x{_NUM})$")
STOP_MARKERS: Final = ("stop-loss", "stop_loss", "stoploss", "stop", "s/l", "sl")
TARGET_MARKERS: Final = ("take-profit", "take_profit", "takeprofit", "target", "t/p", "tp")
#: The two-word markers, joined by `tokens` into their hyphenated form (`stop loss2` → `stop-loss2`).
_TWO_WORD_MARKERS: Final[dict[str, str]] = {"stop": "loss", "take": "profit"}
_SEP: Final = r"[:=]"
MARKER_TOKEN: Final = re.compile(
    rf"^(?P<m>{'|'.join(map(re.escape, STOP_MARKERS + TARGET_MARKERS))}){_SEP}?(?P<v>{VALUE_BODY})?$"
)
#: A value led by `:`/`=` (`sl :2`): a marker may take it; unclaimed, it is ignored.
SEP_LED: Final = re.compile(rf"^{_SEP}(?P<v>{VALUE_BODY})$")
#: A token `tokens` never splits on its comma: a value, or a value attached to a marker or to the
#: second word of a two-word marker (`sl1,5%`, `loss2,5`), or led by `:`/`=`.
_WHOLE_TOKEN: Final = re.compile(
    rf"^(?:(?:{'|'.join(map(re.escape, STOP_MARKERS + TARGET_MARKERS + ('loss', 'profit')))})"
    rf"{_SEP}?|{_SEP})?{VALUE_BODY}$"
)
_COIN_TOKEN: Final = re.compile(r"^[A-Z0-9][A-Z0-9.\-]*$")
_QUOTE_SUFFIX: Final = re.compile(r"[-/]?(?:USDT|USDC|USD|PERP)$")


def number(text: str) -> float | None:
    """`2500` · `2,500` (thousands) · `1,5` (a decimal comma) · `1.5` → a float, else None."""
    text = text.strip().rstrip(",")
    if re.fullmatch(r"\d{1,3}(?:,\d{3})+(?:\.\d+)?", text):
        text = text.replace(",", "")
    elif re.fullmatch(r"\d+,\d+", text):
        text = text.replace(",", ".")
    elif not re.fullmatch(r"\d+(?:\.\d+)?", text):
        return None
    value = float(text)
    return value if math.isfinite(value) else None


def in_range(field_: Field, value: float | None) -> float | None:
    """`value` rounded to cents / hundredths if the tool accepts it, else None."""
    if value is None:
        return None
    value = round(value, 2)
    if field_ == "size":
        return value if 0 < value <= SIZE_MAX_USD else None
    if field_ == "leverage":
        return value if LEVERAGE_MIN <= value <= LEVERAGE_MAX else None
    return value if STOP_MIN_PCT <= value <= STOP_MAX_PCT else None


#: A number and the units typed on it: a `-`, a `$` or usd prefix, an `x` prefix or suffix, `k`,
#: `%`, and a usd (or `$`) suffix. Any mix is matched, so a foreign unit is SEEN and refused.
_UNIT_TOKEN: Final = re.compile(
    rf"^(?P<minus>-)?(?P<dollar>{_CUR_PREFIX})?(?P<xpre>x)?(?P<n>{_NUM})(?P<k>k)?(?P<x>x)?(?P<pct>%)?"
    rf"(?P<cur>\$|usd|usdt|usdc)?$"
)
#: The units each reader takes (TG-CHECK-W1-R2 rulings 2026-12-20T18:23 and 18:38): a value carrying
#: any other is None for that reader — `2.5k` after `sl` is a $2,500 price level, never a 2.5% stop.
#: The stop reader drops a minus (`-1.5%` → 1.5); a minus is foreign to the size and the leverage.
READER_UNITS: Final[dict[Field, frozenset[str]]] = {
    "size": frozenset({"$", "k", "usd"}),
    "leverage": frozenset({"x"}),
    "stop": frozenset({"%", "-"}),
}


def units_of(low: str) -> tuple[str, frozenset[str]] | None:
    """One token's number and the units typed on it (a marker's attached value, or a `:`/`=`-led
    value, counts), or None."""
    if (marker := MARKER_TOKEN.fullmatch(low)) is not None and marker.group("v"):
        low = marker.group("v")
    elif led := SEP_LED.fullmatch(low):
        low = led.group("v")
    m = _UNIT_TOKEN.fullmatch(low)
    if m is None:
        return None
    units = {unit for unit, group in (("-", "minus"), ("x", "xpre"), ("k", "k"), ("x", "x"),
                                      ("%", "pct")) if m.group(group)}
    for group in ("dollar", "cur"):
        if m.group(group):
            units.add("$" if m.group(group) == "$" else "usd")
    return m.group("n"), frozenset(units)


def is_number(token: str) -> bool:
    return _UNIT_TOKEN.fullmatch(token.lower()) is not None


def one_reader(token: str) -> bool:
    """Every unit on `token` belongs to one reader (G1's join rule)."""
    got = units_of(token.lower())
    return got is not None and any(got[1] <= units for units in READER_UNITS.values())


def read_token(field_: Field, token: str) -> float | None:
    """`field_`'s reading of ONE token: None on a foreign unit or a value the tool refuses."""
    got = units_of(token.lower())
    if got is None:
        return None
    digits, units = got
    if units - READER_UNITS[field_]:
        return None
    value = number(digits)
    if value is not None and "k" in units:
        value *= 1000
    return in_range(field_, value)


# ── G1: the tokenizer ───────────────────────────────────────────────────────────────────────────

#: A unit typed as its own word, joined onto the number before it (`2500 usd`, `1.5 %`, `3 x`).
_UNIT_WORDS: Final = frozenset({"usd", "usdt", "usdc", "$", "%", "k", "x"})
#: A unit typed as its own word BEFORE the number (`x 3`, `$ 2500`, `usd 2500`).
_UNIT_PREFIXES: Final = frozenset({"x", "$", "usd", "usdt", "usdc"})
#: What the end of a word keeps although it is a symbol: a percent and a dollar are units.
_END_KEEPS: Final = frozenset("%$")
#: What the start of a word sheds besides an opening bracket: a quote.
_START_QUOTES: Final = frozenset("\"'`")
#: Emoji glue that sits on a symbol: variation selectors, the zero-width joiner, the keycap mark.
_EMOJI_GLUE: Final = frozenset("\ufe0e\ufe0f\u200d\u20e3")


def _sheds_at_end(ch: str) -> bool:
    if ch in _END_KEEPS:
        return False
    if ch in _EMOJI_GLUE:
        return True
    return unicodedata.category(ch)[0] in "PS"


def _sheds_at_start(ch: str) -> bool:
    return ch in _START_QUOTES or unicodedata.category(ch) in ("Ps", "Pi", "Pf")


def strip_edges(word: str) -> str:
    """G1's edge strip, Unicode-aware: the end loses punctuation and symbols except `%` and `$`
    (`95k.` → `95k`, `BTC…` → `BTC`, `long🚀` → `long`); the start loses opening brackets and
    quotes only — never `.`, `-`, `+` or `$` (`(2%)` → `2%`, `.5%` stays `.5%`)."""
    end = len(word)
    while end and _sheds_at_end(word[end - 1]):
        end -= 1
    start = 0
    while start < end and _sheds_at_start(word[start]):
        start += 1
    return word[start:end]


def tokens(words: list[str]) -> list[str]:
    """G1: whitespace words, split again on commas that are not inside a value (`_WHOLE_TOKEN`).
    A unit typed as its own word joins its number when the result is one reader's (`2500 usd` →
    `2500usd`, `x 3` → `x3`, `sl3 x` → `sl3x`; `$1000 x` stays apart), a spaced `x` between two
    numbers joins the one that reads as a leverage (`1000 x 10` → `1000`, `x10`), and
    `stop loss` / `take profit` join into one marker (`stop loss2` → `stop-loss2`) — so every
    reader sees the same tokens. Each word first sheds its edges (`strip_edges`), and each comma
    piece again; a word that is only punctuation is dropped."""
    out: list[str] = []
    for raw in " ".join(words).split():
        word = strip_edges(raw)
        if not word:
            continue
        if _WHOLE_TOKEN.fullmatch(word.lower()):
            out.append(word)
            continue
        out.extend(p for piece in word.split(",") if (p := strip_edges(piece)))
    merged: list[str] = []
    i = 0
    while i < len(out):
        token = out[i]
        i += 1
        if (token.lower() == "x" and merged and i < len(out)
                and is_number(merged[-1]) and is_number(out[i])):
            # a spaced x between two numbers: the one that reads as a leverage, the right first
            if read_token("leverage", "x" + out[i]) is not None:
                merged.append("x" + out[i])
                i += 1
                continue
            if read_token("leverage", merged[-1] + "x") is not None:
                merged[-1] += "x"
                continue
        if merged:
            prev = merged[-1]
            joined = prev + token
            if ((token.lower() in _UNIT_WORDS or prev.lower() in _UNIT_PREFIXES)
                    and _WHOLE_TOKEN.fullmatch(joined.lower()) and one_reader(joined)):
                merged[-1] = joined
                continue
            second = _TWO_WORD_MARKERS.get(prev.lower())
            if second is not None and token.lower().startswith(second) and MARKER_TOKEN.fullmatch(
                f"{prev}-{token}".lower()
            ):
                merged[-1] = f"{prev}-{token}"
                continue
        merged.append(token)
    return merged


# ── the coin reader (G6) ────────────────────────────────────────────────────────────────────────


def name_of(token: str) -> str | None:
    """A usual name, whole: before a quote ending is cut (`EURUSD`) and at any length up to
    `COIN_MAX_LEN`. One letter, or digits alone, is a word of the line and only a name with `$`."""
    name = coin_names.typed(token)
    if name is None or _marked(token):
        return name
    return name if len(name) > 1 and not name.isdigit() else None


def _marked(token: str) -> bool:
    return token.strip().startswith("$")


def coin_of(token: str) -> str | None:
    """A token that can be a ticker → the ticker (`$eth` → ETH, `BTCUSDT` → BTC, `btc/usdt` →
    BTC, `BTC-PERP` → BTC), else None. The shape `/check` has always read. A usual name counts
    first (`name_of`)."""
    if (name := name_of(token)) is not None:
        return name
    t = token.strip().lstrip("$#").upper()
    stripped = _QUOTE_SUFFIX.sub("", t)
    if len(stripped) >= 2:
        t = stripped
    if not (1 <= len(t) <= COIN_MAX_LEN) or not _COIN_TOKEN.fullmatch(t):
        return None
    if not any(c.isalpha() for c in t):
        return None
    return t


def pick_coin(
    candidates: list[str], known: Collection[str], coins: Collection[str]
) -> str | None:
    """G6, one coin: of the words that could be the coin, one on the coin list, else one in
    QUICK_COINS or `known` (the chat's watched coins), else the first."""
    if not candidates:
        return None
    for pool in (coins, frozenset(QUICK_COINS) | {k.upper() for k in known}):
        hit = next((c for c in candidates if c in pool), None)
        if hit is not None:
            return hit
    return candidates[0]


# ── the field readers ───────────────────────────────────────────────────────────────────────────

_TF_UNITS: Final[dict[str, str]] = {
    "m": "m", "min": "m", "mins": "m", "minute": "m", "minutes": "m",
    "h": "h", "hr": "h", "hrs": "h", "hour": "h", "hours": "h",
    "d": "d", "day": "d", "days": "d",
    "w": "w", "wk": "w", "wks": "w", "week": "w", "weeks": "w",
}
_TF_WORDS: Final[dict[str, str]] = {"hourly": "1h", "daily": "1d", "weekly": "1w"}
_TF_ONE: Final = re.compile(rf"^(\d{{1,4}})({'|'.join(sorted(_TF_UNITS, key=len, reverse=True))})$")


def timeframe_at(toks: list[str], i: int) -> tuple[str, int] | None:
    """The timeframe starting at `toks[i]` and how many tokens it takes: `4h` `4H` `4hr` `4hours`
    `15min` `daily` (one), `4 h` `4 hours` `1 day` (two) → `4h` `15m` `1d`, else None. Whether a
    command serves it is the command's question (`Spec.serves`)."""
    low = toks[i].lower()
    if low in _TF_WORDS:
        return _TF_WORDS[low], 1
    if m := _TF_ONE.fullmatch(low):
        return f"{int(m[1])}{_TF_UNITS[m[2]]}", 1
    if low.isdigit() and len(low) <= 4 and i + 1 < len(toks):
        unit = _TF_UNITS.get(toks[i + 1].lower())
        if unit is not None:
            return f"{int(low)}{unit}", 2
    return None


def exchange_of(token: str) -> str | None:
    """`binance` `Hyperliquid` `KC` `Gate.io` → BINANCE, HL, KUCOIN, GATE (punctuation and case
    are ignored), else None."""
    key = re.sub(r"[^A-Z0-9]", "", token.upper())
    key = EXCHANGE_ALIASES.get(key, key)
    return key if key in EXCHANGES else None


_COUNT: Final = re.compile(r"^(?:top)?(\d{1,6})$")


def count_of(token: str) -> int | None:
    """`20` `top20` → 20, else None. `top` typed as its own word is filler (`top 20`)."""
    m = _COUNT.fullmatch(token.lower())
    return int(m[1]) if m else None


_ALERT_WORDS: Final[dict[str, str]] = {
    "call": "calls", "calls": "calls", "signal": "calls", "signals": "calls",
    "regime": "regime", "regimes": "regime", "both": "both",
}


def alert_type_of(token: str) -> str | None:
    """`call` `calls` `signal` `signals` → calls; `regime(s)` → regime; `both`; else None."""
    kind = _ALERT_WORDS.get(token.lower())
    return kind if kind in ALERT_TYPES else None


def lens_of(token: str) -> str | None:
    """A rank lens the server advertises (`recognized_rank_tokens`, aliases included), raw."""
    low = token.lower()
    return low if low in recognized_rank_tokens() else None


_TOGGLE_WORDS: Final[dict[str, bool]] = {
    "off": True, "stop": True, "mute": True, "on": False, "start": False, "resume": False,
}


def toggle_of(token: str) -> bool | None:
    """/notifications: `off` `stop` `mute` → True (opted out); `on` `start` `resume` → False."""
    return _TOGGLE_WORDS.get(token.lower())


#: Words that are never a coin on any command: /check's filler and its side words. Anything else
#: unknown is skipped once a coin is found (rule 3).
LONG_WORDS: Final = frozenset({"long", "buy", "bull", "bullish"})
SHORT_WORDS: Final = frozenset({"short", "sell", "bear", "bearish"})
SIDE_WORDS: Final = LONG_WORDS | SHORT_WORDS
FILLER: Final = frozenset({
    "a", "an", "and", "at", "check", "for", "i", "in", "lev", "leverage", "me", "my", "of", "on",
    "order", "please", "pls", "perp", "perps", "position", "size", "the", "to", "trade", "usd",
    "usdc", "usdt", "with", "x",
})
_STOP_WORDS: Final = FILLER | SIDE_WORDS
ALL_TOKEN: Final = "all"


# ── a command's fields, and one line read against them ──────────────────────────────────────────

Kind = Literal[
    "coin", "timeframe", "exchange", "count", "alert_type", "lens", "cadence", "toggle",
]


@dataclass(frozen=True)
class Spec:
    """One field a command declares. `serves` is the set a timeframe or cadence must be in — any
    other typed value counts as missing. A count past `limit` takes `limit` (rule 6); below 1 it
    counts as missing. `many` keeps a list (`BTC ETH`, `BTC, ETH`); otherwise the first wins."""

    kind: Kind
    required: bool = False
    default: Any = None
    many: bool = False
    limit: int | None = None
    serves: frozenset[str] | None = None


@dataclass(frozen=True)
class Command:
    """A typed command and its fields. `all_binds` lists the fields an `all` may stand for — each
    `all` takes the first of them the line left empty. `second_timeframe_is_cadence` keeps
    /scanwatch's legacy `4h 1h` (timeframe, then cadence) reading."""

    name: str
    fields: tuple[Spec, ...]
    all_binds: tuple[Kind, ...] = ()
    second_timeframe_is_cadence: bool = False

    def spec(self, kind: Kind) -> Spec | None:
        return next((s for s in self.fields if s.kind == kind), None)


@dataclass(frozen=True)
class Reading:
    """What one line gave a command.

    `values` holds every declared field: what was typed, else the default (a list for a `many`
    field). `typed` names the fields the line supplied; `all_of` the ones typed as `all`;
    `missing` the required ones it left out (an unserved value counts as left out). `unknown`
    holds every word no reader claimed, in line order — a coin-shaped word not on the coin list
    included. `untracked` is the first coin-shaped word when the coin list is known and the line
    named no coin on it (the unknown-coin reply's subject; never a silent default). `unserved`
    names the fields typed only with values the command cannot serve (`/watch BTC 1m`)."""

    command: Command
    values: Mapping[Kind, Any]
    typed: frozenset[Kind]
    all_of: frozenset[Kind] = frozenset()
    missing: frozenset[Kind] = frozenset()
    unserved: frozenset[Kind] = frozenset()
    unknown: tuple[str, ...] = ()
    untracked: str | None = None
    claimed: tuple[str, ...] = field(default=())

    def value(self, kind: Kind) -> Any:
        return self.values.get(kind)


CoinList = Collection[str] | None
CoinSource = CoinList | Callable[[], CoinList]


def _coin_candidate(token: str) -> str | None:
    """A coin-shaped word for every command but /check: a usual name, else `coin_of`'s ticker
    inside `COIN_RE`."""
    if (name := name_of(token)) is not None:
        return name
    coin = coin_of(token)
    return coin if coin is not None and COIN_RE.fullmatch(coin) else None


def read(
    command: Command,
    words: list[str],
    *,
    coins: CoinSource = None,
    known: Collection[str] = (),
) -> Reading:
    """One line → what it gives `command`, in any order and any case (rules 1–3).

    `coins` is the coin list (or a function returning it, called only when the line holds a
    coin-shaped word); None means unknown — then a coin is any `COIN_RE`-shaped word, picked by
    G6 (QUICK_COINS or `known`, else the first; a `many` field keeps them all). Known: only the
    coins on it count — a `many` field keeps every one, a single field the first — and a line
    naming none is read by its coin shapes as above, with the first named in `untracked`."""
    toks = tokens(words)
    lows = [t.lower() for t in toks]
    has = {s.kind for s in command.fields}
    typed: dict[Kind, Any] = {}
    lists: dict[Kind, list[Any]] = {}
    unserved: set[Kind] = set()
    unknown: list[str] = []
    claimed: list[str] = []
    candidates: list[str] = []
    #: exchange words typed with `$`: the coin of that name, which the coin list leaves out
    named: set[str] = set()
    ambiguous: list[str] = []
    n_all = 0
    tf_seen = 0

    def put(kind: Kind, value: Any) -> None:
        spec = command.spec(kind)
        if spec is None:
            return
        if spec.serves is not None and value not in spec.serves:
            if kind not in typed and kind not in lists:
                unserved.add(kind)
            return
        if spec.many:
            bucket = lists.setdefault(kind, [])
            if value not in bucket:
                bucket.append(value)
        elif kind not in typed:
            typed[kind] = value

    i = 0
    while i < len(toks):
        tok, low = toks[i], lows[i]
        step = 1
        if "coin" in has and _marked(tok) and (coin := name_of(tok)) is not None:
            # `$ALL`, `$ON`, `$4`, `$HL`: with `$` a usual name is the coin, whatever else it says
            if coin not in candidates:
                candidates.append(coin)
            if coin in EXCHANGES:
                named.add(coin)
            i += step
            continue
        if "lens" in has and (lens := lens_of(low)) is not None:
            put("lens", lens)
        elif "cadence" in has and low == "every" and i + 1 < len(toks) and (
            got := timeframe_at(toks, i + 1)
        ):
            put("cadence", got[0])
            step = 1 + got[1]
        elif ("timeframe" in has or "cadence" in has) and (got := timeframe_at(toks, i)):
            tf_seen += 1
            if (command.second_timeframe_is_cadence and tf_seen == 2 and "cadence" not in typed):
                put("cadence", got[0])
            else:
                put("timeframe", got[0])
            step = got[1]
        elif "count" in has and low == "top":
            pass
        elif "count" in has and (n := count_of(low)) is not None:
            spec = command.spec("count")
            assert spec is not None
            if n < 1:
                if "count" not in typed:
                    unserved.add("count")
            else:
                put("count", min(n, spec.limit) if spec.limit is not None else n)
        elif command.all_binds and low == ALL_TOKEN:
            n_all += 1
        elif "exchange" in has and (ex := exchange_of(tok)) is not None:
            if "coin" in has and _coin_candidate(tok) == ex:
                ambiguous.append(ex)  # ASTER, HTX: a venue and a coin — settled below
            else:
                put("exchange", ex)
        elif "alert_type" in has and (kind := alert_type_of(low)) is not None:
            put("alert_type", kind)
        elif "toggle" in has and (flag := toggle_of(low)) is not None:
            put("toggle", flag)
        elif low in _STOP_WORDS:
            pass
        elif "coin" in has and (coin := _coin_candidate(tok)) is not None:
            if coin not in candidates:
                candidates.append(coin)
            i += step
            continue
        else:
            unknown.append(tok)
            i += step
            continue
        claimed.extend(toks[i:i + step])
        i += step

    untracked: str | None = None
    spec = command.spec("coin")
    if spec is not None and (candidates or ambiguous):
        coin_list = coins() if callable(coins) else coins
        hits: list[str] = []
        if coin_list is not None:
            listed = {c.upper() for c in coin_list}
            hits = [c for c in candidates if c in listed or c in named]
            if not hits:
                # a venue that is also a coin (ASTER, HTX) is the coin only when it is on the
                # list and the line names no other coin on it
                venue_coin = next((c for c in ambiguous if c in listed), None)
                if venue_coin is not None:
                    hits = [venue_coin]
                    ambiguous.remove(venue_coin)
            if not hits and candidates:
                # none tracked: the coin shapes decide, as with no list, so the command's own
                # path gives its unknown-coin reply for the first one — never a silent default
                untracked = candidates[0]
        if hits:
            chosen = hits if spec.many else hits[:1]
        elif candidates:
            chosen = list(candidates) if spec.many else [pick_coin(candidates, known, ()) or ""]
        else:
            chosen = []
        for c in chosen:
            put("coin", c)
        claimed.extend(chosen)
        unknown.extend(c for c in candidates if c not in chosen)
    for venue in ambiguous:
        put("exchange", venue)
        claimed.append(venue)

    all_of: set[Kind] = set()
    for kind in command.all_binds:
        if n_all and kind not in typed and kind not in lists:
            all_of.add(kind)
            n_all -= 1
    values: dict[Kind, Any] = {}
    for s in command.fields:
        if s.many:
            values[s.kind] = list(lists[s.kind]) if s.kind in lists else (
                list(s.default) if s.default is not None else []
            )
        else:
            values[s.kind] = typed.get(s.kind, s.default)
    supplied = frozenset(typed) | frozenset(lists)
    missing = frozenset(
        s.kind for s in command.fields if s.required and s.kind not in supplied | all_of
    )
    return Reading(
        command=command, values=values, typed=supplied, all_of=frozenset(all_of), missing=missing,
        unserved=frozenset(unserved) - supplied, unknown=tuple(unknown), untracked=untracked,
        claimed=tuple(claimed),
    )


# ── each command's fields (TG-FORGIVING-W1 CH2) ─────────────────────────────────────────────────
# A command that takes words declares them here, once; its handler reads through `read` and so
# forgives for free (any order, any case, common spellings, unknown words skipped, defaults, the
# limit). Bare commands keep their handlers' own defaults (/help's promise).

DEFAULT_COIN: Final = "BTC"
DEFAULT_TIMEFRAME: Final = "1h"
SCAN_DEFAULT_COUNT: Final = 20
SCAN_DEFAULT_TIMEFRAME: Final = "15m"
SCAN_MAX_COUNT: Final = 100
FUNDING_DEFAULT_COUNT: Final = 5
FUNDING_MAX_COUNT: Final = 20
_CADENCES: Final = frozenset(VALID_CADENCES)
_ALL_ROW: Final[tuple[Kind, ...]] = ("coin", "timeframe", "exchange")

#: /watch COINS TFS [EXCH] [TYPE]: a watch keeps sending, so a missing coin or timeframe is ASKED
#: for (rule 5), never defaulted; 1m cannot be scheduled.
WATCH: Final = Command("watch", (
    Spec("coin", required=True, many=True),
    Spec("timeframe", required=True, many=True, serves=PUSH_TIMEFRAMES),
    Spec("exchange", default=(DEFAULT_EXCHANGE,), many=True),
    Spec("alert_type", default=DEFAULT_ALERT_TYPE),
), all_binds=_ALL_ROW)
#: /regime and /call COIN TF [EXCH]: every part defaults (rule 4), so `/regime eth` is ETH 1h.
REGIME: Final = Command("regime", (
    Spec("coin", default=DEFAULT_COIN),
    Spec("timeframe", default=DEFAULT_TIMEFRAME, serves=TIMEFRAMES),
    Spec("exchange", default=DEFAULT_EXCHANGE),
))
CALL: Final = Command("call", REGIME.fields)
#: /scan [lens] [N] [TF] [EXCH]: the whole market, so a coin is an unknown word.
SCAN: Final = Command("scan", (
    Spec("count", default=SCAN_DEFAULT_COUNT, limit=SCAN_MAX_COUNT),
    Spec("timeframe", default=SCAN_DEFAULT_TIMEFRAME, serves=TIMEFRAMES),
    Spec("exchange", default=DEFAULT_EXCHANGE),
    Spec("lens"),
))
#: /scanwatch: /scan's fields on the push timeframes, plus a cadence (`every 4h`, or a second
#: timeframe as before: `4h 1h` is a 4h scan sent every 1h).
SCANWATCH: Final = Command("scanwatch", (
    Spec("count", default=SCAN_DEFAULT_COUNT, limit=SCAN_MAX_COUNT),
    Spec("timeframe", default=SCAN_DEFAULT_TIMEFRAME, serves=PUSH_TIMEFRAMES),
    Spec("exchange", default=DEFAULT_EXCHANGE),
    Spec("lens"),
    Spec("cadence", serves=_CADENCES),
), second_timeframe_is_cadence=True)
#: /unscanwatch names a digest by /scanwatch's fields; any timeframe that was ever added.
UNSCANWATCH: Final = Command("unscanwatch", (
    Spec("count", default=SCAN_DEFAULT_COUNT, limit=SCAN_MAX_COUNT),
    Spec("timeframe", default=SCAN_DEFAULT_TIMEFRAME, serves=TIMEFRAMES),
    Spec("exchange", default=DEFAULT_EXCHANGE),
    Spec("lens"),
    Spec("cadence", serves=_CADENCES),
), second_timeframe_is_cadence=True)
#: /funding [N]: cross-venue, so a count only; 25 is the top 20 (rule 6).
FUNDING: Final = Command("funding", (
    Spec("count", default=FUNDING_DEFAULT_COUNT, limit=FUNDING_MAX_COUNT),
))
#: /unwatch [COIN…] [TF] [EXCH]: removal accepts any timeframe that could ever have been added;
#: with a coin and a timeframe it removes — each named coin's match — with less it lists (rule 7).
UNWATCH: Final = Command("unwatch", (
    Spec("coin", many=True),
    Spec("timeframe", serves=TIMEFRAMES),
    Spec("exchange"),
), all_binds=_ALL_ROW)
#: /notifications off | on.
NOTIFICATIONS: Final = Command("notifications", (Spec("toggle"),))

#: Every command that reads words through `read`, by name.
COMMANDS: Final[dict[str, Command]] = {
    c.name: c for c in (
        WATCH, REGIME, CALL, SCAN, SCANWATCH, UNSCANWATCH, FUNDING, UNWATCH, NOTIFICATIONS,
    )
}
