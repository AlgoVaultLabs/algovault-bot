"""TG-REGIME-15M-W1 CH1 — get_market_regime's timeframes: ONE mapping, fed by /capabilities.

The bot used to hard-code the regime timeframes twice (a module tuple in ``handlers`` and an
inline one in ``alert_engine.process_one_row``), so a 15m /regime or regime watch read 1h and
never said so. Both call sites now ask :func:`resolve_regime_tf`, which reads the set the MCP SERVES —
``GET /capabilities`` ``tools[].timeframes`` for get_market_regime (REGIME-15M-SERVE-W1) — and
picks the finest served timeframe at or above the asked one.

Why this is its own module and not part of ``capabilities.py``: the mapping needs
``validators.TF_SECONDS``, and ``validators`` imports ``capabilities`` (for
``BOT_TOOL_SURFACE``) at module scope. A module-scope import the other way closes that cycle.
This leaf imports both and is imported by neither.

Tiers, the ``capabilities.rank_lenses`` pattern:
  1. live ``GET /capabilities``                 } both via ``capabilities.fetch_capabilities``
  2. the committed ``capabilities-fallback.json`` }
  3. :data:`FALLBACK_REGIME_TIMEFRAMES`, logged once per refresh as ``regime_tfs_fallback``.
A live server that answers WITHOUT the field predates 15m, so it reads tier 3, not the
snapshot: the server we call is the authority on what it serves.
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any, Final, Sequence

from .capabilities import fetch_capabilities
from .validators import TF_SECONDS

log = logging.getLogger(__name__)

# The set every get_market_regime server version serves. Tier 3 ONLY — never a second mapping.
# Its same-shaped sibling `db._LEGACY_REGIME_READ_SQL` is a DIFFERENT fact (the read the pre-wave
# code made, frozen for the one-time backfill) and must not be merged with this one.
FALLBACK_REGIME_TIMEFRAMES: Final[tuple[str, ...]] = ("1h", "4h", "1d")

_REGIME_TIMEFRAMES_TTL = 300.0
_regime_tfs_cache: tuple[float, tuple[str, ...]] | None = None


def _by_duration(tfs: Sequence[str]) -> tuple[str, ...]:
    return tuple(sorted(tfs, key=TF_SECONDS.__getitem__))


def derive_regime_timeframes(caps: dict[str, Any]) -> tuple[str, ...] | None:
    """get_market_regime's advertised ``timeframes``, shortest first, or None when absent or
    empty. A string the bot does not know (not in ``TF_SECONDS``) is dropped, never trusted."""
    for t in caps.get("tools", []):
        if isinstance(t, dict) and t.get("name") == "get_market_regime":
            raw = t.get("timeframes")
            if not isinstance(raw, list):
                return None
            known = {tf for tf in raw if isinstance(tf, str) and tf in TF_SECONDS}
            return _by_duration(list(known)) or None
    return None


def regime_timeframes(*, force: bool = False) -> tuple[str, ...]:
    """The served set, cached for ``_REGIME_TIMEFRAMES_TTL`` seconds. Never empty."""
    global _regime_tfs_cache
    now = time.monotonic()
    if not force and _regime_tfs_cache and now - _regime_tfs_cache[0] < _REGIME_TIMEFRAMES_TTL:
        return _regime_tfs_cache[1]
    served = derive_regime_timeframes(fetch_capabilities())
    if served is None:
        log.warning(json.dumps({"event": "regime_tfs_fallback"}))
        served = FALLBACK_REGIME_TIMEFRAMES
    _regime_tfs_cache = (now, served)
    return served


def _reset_regime_timeframes_cache() -> None:
    """Test seam — clear the served-set cache between cases."""
    global _regime_tfs_cache
    _regime_tfs_cache = None


def resolve_regime_tf(asked: str, served: Sequence[str] | None = None) -> str:
    """The finest served timeframe whose duration is >= the asked one's; above the coarsest, the
    coarsest. Callers pass a validated timeframe (``validators.TIMEFRAMES``)."""
    ordered = _by_duration(served if served is not None else regime_timeframes())
    need = TF_SECONDS[asked]
    for tf in ordered:
        if TF_SECONDS[tf] >= need:
            return tf
    return ordered[-1]


def series(tfs: Sequence[str], conjunction: str, *, serial_comma: bool) -> str:
    """Join timeframes for copy: ``15m, 1h, 4h, or 1d`` (serial comma) / ``15m, 1h, 4h and 1d``."""
    items = list(tfs)
    if len(items) <= 1:
        return "".join(items)
    if len(items) == 2:
        return f"{items[0]} {conjunction} {items[1]}"
    comma = "," if serial_comma else ""
    return f"{', '.join(items[:-1])}{comma} {conjunction} {items[-1]}"


def read_note(read_tf: str) -> str:
    """C7 — the line a /regime reply or regime alert carries when the read differs from the
    asked timeframe (the caller decides that; this only renders)."""
    served = series(regime_timeframes(), "and", serial_comma=False)
    return f"Read at {read_tf} — regime runs on {served}."
