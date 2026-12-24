"""TG-BATCH-WATCHLIST-W1 C1 — asset-universe source for `all`-coin expansion.

`all` coins resolves to the set of assets the signal engine actually produces
signals for. Plan-Mode Step-0 probe (2026-05-29): `/api/assets` 404s, but the
existing `performance://signal-performance` MCP resource (already consumed by
``coverage_nudge``) exposes ``byAsset.<COIN>.{count, tier}`` — 751 keys live,
loopback-reachable, no new cross-repo contract. We reuse that read path.

- ``get_asset_universe()`` → sorted list of asset symbols (the `all` universe).
- ``get_top_assets(n)`` → the n most-ACTIVE assets, ranked by ``byAsset.count``
  desc (signal-activity as a liquidity/activity proxy — the honest substitute
  for an AUM/OI coin-ranking, which is not bot-reachable; AUM/OI ranking is a
  deferred upgrade, see OPS-TG-SHARED-FETCH-CACHE-W1 / status.md).

Defensive: any fetch failure returns an empty list — the caller degrades
(shows the user a "couldn't load the asset list, try specific coins" path)
rather than crashing. 5-minute in-process cache mirrors ``coverage_nudge``.

TG-FORGIVING-W1: ``coin_list()`` is the typed commands' read of the same cache — warm, else one
fetch bounded by ``COIN_LIST_TIMEOUT_S``, else None (the caller falls back to coin shapes).
``warm_coins()`` is its cache-only half, for paths that must never wait.

TG-COIN-NAMES-W1: ``byAsset`` has two shapes, today's one row per recorded name and, from the
server's switch on, one row per asset with its recorded names in ``coins``. Both are read, with and
without the table of usual names; with it, every word of the table is a coin too.
"""

from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from typing import Any

from . import coin_names
from .mcp_client import McpClient, McpError, from_env
from .validators import EXCHANGES

log = logging.getLogger(__name__)

_PERF_RESOURCE = "performance://signal-performance"
_CACHE_TTL_SECONDS = 300
_cached_perf: dict[str, Any] | None = None
_cached_at: float = 0.0


def _reset_cache_for_test() -> None:
    """Test seam — clear the cached payload."""
    global _cached_perf, _cached_at
    _cached_perf = None
    _cached_at = 0.0


def _fetch_perf(mcp: McpClient | None = None) -> dict[str, Any] | None:
    """Cached signal-performance payload (5-min TTL). None on any failure."""
    global _cached_perf, _cached_at
    now = time.time()
    if _cached_perf is not None and (now - _cached_at) < _CACHE_TTL_SECONDS:
        return _cached_perf
    try:
        if mcp is None:
            with from_env() as client:
                _cached_perf = client.read_resource(_PERF_RESOURCE)
        else:
            _cached_perf = mcp.read_resource(_PERF_RESOURCE)
        _cached_at = now
        return _cached_perf
    except McpError as exc:
        log.warning("asset_universe: signal-performance fetch failed: %s", exc)
        return None
    except Exception as exc:  # noqa: BLE001 — defensive; never crash the command path
        log.warning("asset_universe: unexpected error fetching signal-performance: %s", exc)
        return None


def _by_asset(mcp: McpClient | None) -> dict[str, Any]:
    perf = _fetch_perf(mcp)
    if not perf:
        return {}
    by_asset = perf.get("byAsset")
    return by_asset if isinstance(by_asset, dict) else {}


def get_asset_universe(mcp: McpClient | None = None) -> list[str]:
    """Return the `all`-coins universe (sorted asset symbols): the table's usual names when there
    is one, else the public list's rows. Empty on failure."""
    return sorted(coin_names.names() if coin_names.on() else _by_asset(mcp))


#: TG-FORGIVING-W1 — the longest a typed command waits for the coin list when the cache is cold.
COIN_LIST_TIMEOUT_S = 3.0
_FETCHER = ThreadPoolExecutor(max_workers=1, thread_name_prefix="coin-list")
_in_flight: Future[dict[str, Any] | None] | None = None
_in_flight_lock = threading.Lock()


def recorded_names(asset: str, row: Any) -> list[str]:
    """The names calls were recorded under in one row of the public list, most calls first: its
    `coins`, or the row's own name when it has none."""
    coins = row.get("coins") if isinstance(row, dict) else None
    return [str(c) for c in coins] if isinstance(coins, list) and coins else [asset]


def _coin_words(by_asset: dict[str, Any]) -> frozenset[str]:
    """Every word that is a coin: the list's rows, the names they were recorded under and the
    table's words. An exchange's own word is one only when calls were recorded under it (ASTER):
    `/call hl` keeps meaning Hyperliquid, and `$HL` is the coin."""
    recorded = {c.upper() for asset, row in by_asset.items() for c in recorded_names(asset, row)}
    named = {str(asset).upper() for asset in by_asset} | coin_names.words()
    return frozenset(recorded | (named - EXCHANGES))


def _warm_list() -> dict[str, Any] | None:
    perf = _cached_perf
    if not isinstance(perf, dict) or time.time() - _cached_at >= _CACHE_TTL_SECONDS:
        return None
    by_asset = perf.get("byAsset")
    return by_asset if isinstance(by_asset, dict) and by_asset else None


def warm_coins() -> frozenset[str] | None:
    """The coin list as the cache holds it right now, or None when the cache is cold or past its
    TTL and there is no table of names either. It never fetches."""
    by_asset = _warm_list()
    if by_asset is None and not coin_names.on():
        return None
    return _coin_words(by_asset or {})


def coin_list(timeout_s: float | None = None) -> frozenset[str] | None:
    """The coins a typed command checks its words against (copy T5, rule 2): the 5-min cache when
    warm; else ONE fetch that the command waits on for at most `timeout_s` (a fetch already in
    flight is shared, never repeated); on failure or timeout the warm cache, then None — the
    caller then reads coin shapes (`COIN_RE`). It never raises: a command is never blocked on it."""
    global _in_flight
    if _warm_list() is not None:
        return warm_coins()
    limit = COIN_LIST_TIMEOUT_S if timeout_s is None else timeout_s
    with _in_flight_lock:
        if _in_flight is None or _in_flight.done():
            _in_flight = _FETCHER.submit(_fetch_perf)
        future = _in_flight
    try:
        future.result(timeout=limit)
    except FutureTimeout:
        log.warning("asset_universe: coin list fetch still running after %.1fs", limit)
    except Exception as exc:  # noqa: BLE001 — _fetch_perf never raises; defensive all the same
        log.warning("asset_universe: coin list fetch failed: %s", exc)
    return warm_coins()


def get_top_assets(n: int, mcp: McpClient | None = None) -> list[str]:
    """Return the n most-active assets, ranked by lifetime signal count desc: n different coins,
    each by its usual name when there is a table."""
    by_asset = _by_asset(mcp)
    if not by_asset:
        return []

    def _count(item: tuple[str, Any]) -> int:
        try:
            return int((item[1] or {}).get("count") or 0)
        except (TypeError, ValueError):
            return 0

    ranked = sorted(by_asset.items(), key=_count, reverse=True)
    return list(dict.fromkeys(coin_names.name(coin) for coin, _ in ranked))[: max(0, n)]
