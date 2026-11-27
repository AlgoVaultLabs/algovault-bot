from __future__ import annotations

import json
import logging
import sqlite3

import pytest

from algovault_bot import db as db_mod
from algovault_bot.db import Database
from algovault_bot.validators import TF_SECONDS


def test_subscriber_upsert_idempotent(tmp_db: Database) -> None:
    tmp_db.upsert_subscriber(123, "alice", "en")
    tmp_db.upsert_subscriber(123, "alice2", "en")  # update path
    row = tmp_db.get_subscriber(123)
    assert row is not None
    assert row["username"] == "alice2"
    assert tmp_db.count_subscribers() == 1


def test_add_watch_then_list(tmp_db: Database) -> None:
    tmp_db.upsert_subscriber(1, "u", "en")
    inserted = tmp_db.add_watch(1, "BTC", "4h", "BINANCE", "both")
    assert inserted is True
    rows = tmp_db.list_watches(1)
    assert len(rows) == 1
    assert rows[0]["coin"] == "BTC"
    assert rows[0]["alert_type"] == "both"


def test_add_watch_idempotent_updates_alert_type(tmp_db: Database) -> None:
    tmp_db.upsert_subscriber(1, "u", "en")
    tmp_db.add_watch(1, "BTC", "4h", "BINANCE", "regime")
    inserted = tmp_db.add_watch(1, "BTC", "4h", "BINANCE", "calls")
    assert inserted is False
    rows = tmp_db.list_watches(1)
    assert len(rows) == 1
    assert rows[0]["alert_type"] == "calls"


def test_remove_watch(tmp_db: Database) -> None:
    tmp_db.upsert_subscriber(1, "u", "en")
    tmp_db.add_watch(1, "BTC", "4h", "BINANCE", "both")
    assert tmp_db.remove_watch(1, "BTC", "4h", "BINANCE") is True
    assert tmp_db.count_watches(1) == 0
    # Removing again returns False.
    assert tmp_db.remove_watch(1, "BTC", "4h", "BINANCE") is False


def test_count_watches_per_user(tmp_db: Database) -> None:
    tmp_db.upsert_subscriber(1, "u1", "en")
    tmp_db.upsert_subscriber(2, "u2", "en")
    tmp_db.add_watch(1, "BTC", "4h", "BINANCE", "both")
    tmp_db.add_watch(1, "ETH", "1h", "BINANCE", "both")
    tmp_db.add_watch(2, "BTC", "4h", "BINANCE", "both")
    assert tmp_db.count_watches(1) == 2
    assert tmp_db.count_watches(2) == 1


def test_due_watches_filter_by_age(tmp_db: Database) -> None:
    tmp_db.upsert_subscriber(1, "u", "en")
    tmp_db.add_watch(1, "BTC", "4h", "BINANCE", "both")  # last_fetched_at NULL → due
    from algovault_bot.validators import TF_SECONDS

    due = tmp_db.list_due_watches(1_700_000_000, TF_SECONDS)
    assert len(due) == 1
    assert due[0]["coin"] == "BTC"


def test_update_watch_after_fetch(tmp_db: Database) -> None:
    tmp_db.upsert_subscriber(1, "u", "en")
    tmp_db.add_watch(1, "BTC", "4h", "BINANCE", "both")
    tmp_db.update_watch_after_fetch(
        1, "BTC", "4h", "BINANCE", "TRENDING_UP", 2, "TRENDING_UP"
    )
    rows = tmp_db.list_watches(1)
    assert rows[0]["coin"] == "BTC"
    # last_fetched_at and last_verdict are written, but list_watches doesn't return them.
    # Use the cursor directly to validate.
    with tmp_db._cursor() as cur:
        cur.execute(
            "SELECT last_verdict, last_verdict_streak, regime_last_seen FROM watchlists "
            "WHERE chat_id=1 AND coin='BTC' AND timeframe='4h' AND exchange='BINANCE'"
        )
        r = cur.fetchone()
        assert r["last_verdict"] == "TRENDING_UP"
        assert r["last_verdict_streak"] == 2
        assert r["regime_last_seen"] == "TRENDING_UP"


# ── TG-REGIME-15M-W1 CH2: the timeframe a regime watch was read at, and the bar it read ─────────

_NEW_COLS = ("regime_tf_read", "regime_bar_epoch")

# (timeframe, alert_type) → the read the PRE-wave code made: the timeframe if 1h/4h/1d, else 1h.
_PRE_WAVE_ROWS = {
    ("15m", "regime"): "1h",
    ("5m", "both"): "1h",
    ("30m", "regime"): "1h",
    ("1h", "regime"): "1h",
    ("2h", "both"): "1h",
    ("4h", "regime"): "4h",
    ("12h", "regime"): "1h",
    ("1d", "both"): "1d",
    ("15m", "calls"): None,  # a calls row is never backfilled
}


def _cols(path: str) -> dict[str, str]:
    with sqlite3.connect(path) as conn:
        return {r[1]: r[2] for r in conn.execute("PRAGMA table_info(watchlists)")}


def _backfill_events(caplog: pytest.LogCaptureFixture) -> list[dict]:
    out = []
    for rec in caplog.records:
        try:
            ev = json.loads(rec.getMessage())
        except ValueError:
            continue
        if isinstance(ev, dict) and ev.get("event") == "watchlists_regime_read_backfill":
            out.append(ev)
    return out


def _pre_wave_db(path: str) -> None:
    """A DB as origin/main left it: today's schema minus the two columns, with regime rows."""
    d = Database(path)
    d.upsert_subscriber(1, "u", "en")
    for i, (tf, kind) in enumerate(_PRE_WAVE_ROWS):
        d.add_watch(1, f"C{i}X", tf, "BINANCE", kind)
    with sqlite3.connect(path) as conn:
        for col in _NEW_COLS:
            conn.execute(f"ALTER TABLE watchlists DROP COLUMN {col}")
    assert not set(_NEW_COLS) & set(_cols(path))


def test_fresh_db_create_table_carries_both_columns(
    tmp_db: Database, caplog: pytest.LogCaptureFixture
) -> None:
    assert "regime_tf_read" in db_mod.SCHEMA_SQL and "regime_bar_epoch" in db_mod.SCHEMA_SQL
    cols = _cols(tmp_db.path)
    assert cols["regime_tf_read"] == "TEXT"
    assert cols["regime_bar_epoch"] == "INTEGER"


def test_pre_wave_db_is_migrated_and_backfilled_with_the_old_mapping(
    tmp_path, caplog: pytest.LogCaptureFixture
) -> None:
    path = str(tmp_path / "state.db")
    _pre_wave_db(path)
    caplog.set_level(logging.INFO, logger="algovault_bot.db")
    Database(path)
    assert {"regime_tf_read", "regime_bar_epoch"} <= set(_cols(path))
    with sqlite3.connect(path) as conn:
        got = {
            (tf, kind): read
            for tf, kind, read, bar in conn.execute(
                "SELECT timeframe, alert_type, regime_tf_read, regime_bar_epoch FROM watchlists"
            )
            if bar is None
        }
    assert got == _PRE_WAVE_ROWS
    events = _backfill_events(caplog)
    assert events == [{"event": "watchlists_regime_read_backfill", "rows": 8}]


def test_the_backfill_is_idempotent_on_a_twice_migrated_db(
    tmp_path, caplog: pytest.LogCaptureFixture
) -> None:
    path = str(tmp_path / "state.db")
    _pre_wave_db(path)
    caplog.set_level(logging.INFO, logger="algovault_bot.db")
    Database(path)
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE watchlists SET regime_tf_read = '15m' WHERE timeframe = '15m'")
        first = sorted(conn.execute("SELECT timeframe, alert_type, regime_tf_read FROM watchlists"))
    Database(path)  # the second migration
    d = Database(path)
    with d._cursor() as cur:
        db_mod._migrate_watchlists_regime_read(cur)  # and the function itself, directly
    with sqlite3.connect(path) as conn:
        second = sorted(conn.execute("SELECT timeframe, alert_type, regime_tf_read FROM watchlists"))
    assert second == first  # nothing re-backfilled, nothing overwritten
    assert len(_backfill_events(caplog)) == 1


def test_list_due_watches_carries_the_read_columns(tmp_db: Database) -> None:
    tmp_db.upsert_subscriber(1, "u", "en")
    tmp_db.add_watch(1, "BTC", "15m", "BINANCE", "regime")
    (row,) = tmp_db.list_due_watches(1_700_000_000, TF_SECONDS)
    assert row["regime_tf_read"] is None and row["regime_bar_epoch"] is None


def _read_state(d: Database) -> sqlite3.Row:
    with d._cursor() as cur:
        return cur.execute(
            "SELECT last_verdict, last_verdict_streak, regime_last_seen, regime_tf_read, "
            "regime_bar_epoch, regime_pending FROM watchlists WHERE chat_id = 1"
        ).fetchone()


def test_update_watch_after_fetch_writes_the_read_and_keeps_it_when_not_given(
    tmp_db: Database,
) -> None:
    tmp_db.upsert_subscriber(1, "u", "en")
    tmp_db.add_watch(1, "BTC", "5m", "BINANCE", "regime")
    with tmp_db._cursor() as cur:
        cur.execute("UPDATE watchlists SET regime_pending = 'RANGING'")
    tmp_db.update_watch_after_fetch(
        1, "BTC", "5m", "BINANCE", "RANGING", 1, "RANGING",
        regime_tf_read="15m", regime_bar_epoch=1_788_450_300,
    )
    r = _read_state(tmp_db)
    assert (r["regime_tf_read"], r["regime_bar_epoch"], r["regime_pending"]) == (
        "15m", 1_788_450_300, "RANGING",
    )
    tmp_db.update_watch_after_fetch(1, "BTC", "5m", "BINANCE", "RANGING", 1, None)
    r = _read_state(tmp_db)
    assert (r["regime_tf_read"], r["regime_bar_epoch"]) == ("15m", 1_788_450_300)
    tmp_db.update_watch_after_fetch(
        1, "BTC", "5m", "BINANCE", "RANGING", 1, "RANGING", clear_regime_pending=True,
    )
    assert _read_state(tmp_db)["regime_pending"] is None


def test_record_fetch_failure_writes_the_read_too(tmp_db: Database) -> None:
    tmp_db.upsert_subscriber(1, "u", "en")
    tmp_db.add_watch(1, "BTC", "5m", "BINANCE", "both")
    tmp_db.record_fetch_failure(
        1, "BTC", "5m", "BINANCE", "RANGING", 1, "RANGING",
        regime_tf_read="15m", regime_bar_epoch=1_788_450_300,
    )
    r = _read_state(tmp_db)
    assert (r["regime_tf_read"], r["regime_bar_epoch"]) == ("15m", 1_788_450_300)


def test_a_calls_row_holding_regime_state_is_backfilled_too(
    tmp_path, caplog: pytest.LogCaptureFixture
) -> None:
    """Review 1 F2: `add_watch` flips alert_type in place and keeps the regime state, so a calls row
    that was regime/both earlier still carries a 1h-read `regime_last_seen`; it gets the legacy
    read. A calls row with no regime state stays NULL."""
    path = str(tmp_path / "state.db")
    d = Database(path)
    d.upsert_subscriber(1, "u", "en")
    for coin, tf, seen in (("AAX", "15m", "RANGING"), ("BBX", "4h", "VOLATILE"), ("CCX", "15m", None)):
        d.add_watch(1, coin, tf, "BINANCE", "calls")
        with d._cursor() as cur:
            cur.execute(
                "UPDATE watchlists SET regime_last_seen = ?, last_verdict = ? WHERE coin = ?",
                (seen, seen or "", coin),
            )
    with sqlite3.connect(path) as conn:
        for col in _NEW_COLS:
            conn.execute(f"ALTER TABLE watchlists DROP COLUMN {col}")
    caplog.set_level(logging.INFO, logger="algovault_bot.db")
    Database(path)
    with sqlite3.connect(path) as conn:
        got = dict(conn.execute("SELECT coin, regime_tf_read FROM watchlists"))
    assert got == {"AAX": "1h", "BBX": "4h", "CCX": None}
    assert _backfill_events(caplog) == [{"event": "watchlists_regime_read_backfill", "rows": 2}]
