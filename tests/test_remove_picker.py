"""TG-UNWATCH-BUTTONS-W1 — tap-to-remove pickers for /unwatch + /unscanwatch, and /unscanwatchall.

Typed removal was unreliable: bare /unscanwatch silently targeted the defaults, `top 20` was
rejected, and /list never showed the lens that is part of a digest's identity. The pickers carry
each row's full primary key in the button, so a tap removes exactly that row — stateless, and
scoped to the tapper's own chat_id.
"""
from __future__ import annotations

import re

from algovault_bot import handlers, remove_picker as rp
from algovault_bot.capabilities import recognized_rank_tokens
from algovault_bot.validators import EXCHANGES, TIMEFRAMES


def _buttons(p: rp.Picker) -> list:
    assert p.markup is not None
    return [b for row in p.markup.inline_keyboard for b in row]


def _rm_buttons(p: rp.Picker, prefix: str) -> list:
    return [b for b in _buttons(p) if b.callback_data.startswith(prefix + ":")]


def _seed_watches(db, chat_id: int, n: int) -> list[str]:
    db.upsert_subscriber(chat_id, "u", "en")
    coins = [f"C{i:02d}" for i in range(n)]
    for c in coins:
        db.add_watch(chat_id, c, "4h", "BINANCE", "calls")
    return coins


# ── callback data: stateless, ≤ 64 bytes, namespaced ──

def test_callback_data_worst_case_fits_telegram_64_byte_limit():
    longest_ex = max(EXCHANGES, key=len)
    longest_tf = max(TIMEFRAMES, key=len)
    longest_rank = max(recognized_rank_tokens(), key=len)
    w = rp.encode_watch_rm("X" * 10, longest_tf, longest_ex, 9999)
    s = rp.encode_scan_rm(100, longest_tf, longest_ex, longest_rank, 9999)
    assert w is not None and len(w.encode()) <= 64
    assert s is not None and len(s.encode()) <= 64


def test_encode_refuses_oversize_instead_of_throwing():
    assert rp.encode_watch_rm("X" * 80, "4h", "BINANCE", 0) is None


def test_watch_callback_round_trips_and_matches_its_route_pattern():
    data = rp.encode_watch_rm("BTC", "15m", "BINGX", 3)
    assert data is not None
    assert re.match(rp.WATCH_RM_PATTERN, data)
    assert rp.decode_watch_rm(data) == ("BTC", "15m", "BINGX", 3)


def test_scan_callback_round_trips_and_matches_its_route_pattern():
    data = rp.encode_scan_rm(20, "15m", "BINGX", "funding_negative", 0)
    assert data is not None
    assert re.match(rp.SCAN_RM_PATTERN, data)
    assert rp.decode_scan_rm(data) == (20, "15m", "BINGX", "funding_negative", 0)


def test_namespaces_do_not_collide_with_existing_routes():
    existing = [r"^uwa:(yes|cancel)$", r"^bw:(add|top|cancel):", r"^wb:", r"^sw:", r"^mnu:"]
    samples = [
        rp.encode_watch_rm("BTC", "4h", "BINANCE", 0), rp.encode_scan_rm(20, "15m", "BINGX", "oi", 0),
        "rmwp:1", "rmsp:1", "rmsa:yes", "rmsa:cancel",
    ]
    for s in samples:
        assert s is not None
        assert not any(re.match(p, s) for p in existing), s


# ── /unwatch picker ──

def test_watch_picker_empty_has_no_keyboard(tmp_db):
    tmp_db.upsert_subscriber(1, "u", "en")
    p = rp.watch_picker(tmp_db, 1)
    assert p.markup is None
    assert "empty" in p.text.lower()


def test_watch_picker_pages_eight_per_page_with_nav(tmp_db):
    _seed_watches(tmp_db, 2, 19)  # 3 pages: 8 + 8 + 3
    first = rp.watch_picker(tmp_db, 2, page=0)
    assert len(_rm_buttons(first, "rmw")) == rp.PAGE_SIZE == 8
    nav = [b.callback_data for b in _buttons(first) if b.callback_data.startswith("rmwp:")]
    assert nav == ["rmwp:1"]  # no ◀ on the first page
    assert "1/3" in first.text and "19" in first.text

    middle = rp.watch_picker(tmp_db, 2, page=1)
    assert [b.callback_data for b in _buttons(middle) if b.callback_data.startswith("rmwp:")] == [
        "rmwp:0", "rmwp:2",
    ]
    last = rp.watch_picker(tmp_db, 2, page=2)
    assert len(_rm_buttons(last, "rmw")) == 3
    assert [b.callback_data for b in _buttons(last) if b.callback_data.startswith("rmwp:")] == ["rmwp:1"]


def test_watch_picker_single_page_has_no_nav(tmp_db):
    _seed_watches(tmp_db, 3, 5)
    p = rp.watch_picker(tmp_db, 3)
    assert len(_rm_buttons(p, "rmw")) == 5
    assert not [b for b in _buttons(p) if b.callback_data.startswith("rmwp:")]
    assert "/unwatchall" in p.text


def test_watch_button_label_names_the_row(tmp_db):
    tmp_db.upsert_subscriber(4, "u", "en")
    tmp_db.add_watch(4, "BTC", "4h", "BYBIT", "calls")
    (btn,) = _rm_buttons(rp.watch_picker(tmp_db, 4), "rmw")
    assert "BTC" in btn.text and "4h" in btn.text and "BYBIT" in btn.text


def test_tap_removes_exactly_that_watch_and_rerenders(tmp_db):
    _seed_watches(tmp_db, 5, 3)
    p = rp.watch_picker(tmp_db, 5)
    target = _rm_buttons(p, "rmw")[1]
    after = rp.tap_remove_watch(tmp_db, 5, target.callback_data)
    left = {r["coin"] for r in tmp_db.list_watches(5)}
    assert left == {"C00", "C02"}
    assert "C01" in after.text  # the removal notice names it
    assert len(_rm_buttons(after, "rmw")) == 2


def test_tap_is_scoped_to_the_tapper(tmp_db):
    _seed_watches(tmp_db, 6, 1)
    _seed_watches(tmp_db, 7, 1)  # same coin/tf/exch, different user
    data = _rm_buttons(rp.watch_picker(tmp_db, 6), "rmw")[0].callback_data
    rp.tap_remove_watch(tmp_db, 7, data)  # user 7 taps user 6's button
    assert len(tmp_db.list_watches(6)) == 1
    assert len(tmp_db.list_watches(7)) == 0


def test_double_tap_is_harmless(tmp_db):
    _seed_watches(tmp_db, 8, 2)
    data = _rm_buttons(rp.watch_picker(tmp_db, 8), "rmw")[0].callback_data
    rp.tap_remove_watch(tmp_db, 8, data)
    again = rp.tap_remove_watch(tmp_db, 8, data)
    assert "already" in again.text.lower()
    assert len(tmp_db.list_watches(8)) == 1


def test_removing_last_on_last_page_clamps_to_previous_page(tmp_db):
    _seed_watches(tmp_db, 9, 9)  # page 1 holds exactly one row
    p = rp.watch_picker(tmp_db, 9, page=1)
    (only,) = _rm_buttons(p, "rmw")
    after = rp.tap_remove_watch(tmp_db, 9, only.callback_data)
    assert len(_rm_buttons(after, "rmw")) == 8  # landed back on page 0


def test_removing_the_final_watch_drops_the_keyboard(tmp_db):
    _seed_watches(tmp_db, 10, 1)
    data = _rm_buttons(rp.watch_picker(tmp_db, 10), "rmw")[0].callback_data
    after = rp.tap_remove_watch(tmp_db, 10, data)
    assert after.markup is None
    assert tmp_db.list_watches(10) == []


def test_page_tap_out_of_range_clamps(tmp_db):
    _seed_watches(tmp_db, 11, 3)
    p = rp.tap_page_watch(tmp_db, 11, "rmwp:7")
    assert len(_rm_buttons(p, "rmw")) == 3


# ── /unscanwatch picker ──

def test_scan_picker_lists_each_digest_with_its_lens(tmp_db):
    tmp_db.upsert_subscriber(20, "u", "en")
    tmp_db.add_scan_watch(20, 20, "15m", "BINGX", "1h")
    tmp_db.add_scan_watch(20, 20, "15m", "BINGX", "1h", "nfr")
    p = rp.scan_picker(tmp_db, 20)
    btns = _rm_buttons(p, "rms")
    assert len(btns) == 2
    assert all("top 20" in b.text and "BINGX" in b.text and "15m" in b.text for b in btns)
    assert "OI" in btns[0].text and "funding (most negative)" in btns[1].text
    assert "/unscanwatchall" in p.text


def test_scan_tap_removes_exactly_that_lens(tmp_db):
    tmp_db.upsert_subscriber(21, "u", "en")
    tmp_db.add_scan_watch(21, 20, "15m", "BINGX", "1h")
    tmp_db.add_scan_watch(21, 20, "15m", "BINGX", "1h", "nfr")
    nfr = _rm_buttons(rp.scan_picker(tmp_db, 21), "rms")[1]
    after = rp.tap_remove_scan(tmp_db, 21, nfr.callback_data)
    rows = tmp_db.list_scan_watches(21)
    assert [r["rank_by"] for r in rows] == ["oi"]
    assert len(_rm_buttons(after, "rms")) == 1


def test_scan_picker_empty_has_no_keyboard(tmp_db):
    tmp_db.upsert_subscriber(22, "u", "en")
    p = rp.scan_picker(tmp_db, 22)
    assert p.markup is None


# ── /unscanwatchall ──

def test_unscanwatchall_confirms_then_clears_only_the_tapper(tmp_db):
    for cid in (30, 31):
        tmp_db.upsert_subscriber(cid, "u", "en")
        tmp_db.add_scan_watch(cid, 20, "15m", "BINGX", "1h")
        tmp_db.add_scan_watch(cid, 10, "4h", "BYBIT", "4h")
    p = rp.open_unscanwatchall(tmp_db, 30)
    assert "2" in p.text
    assert {b.callback_data for b in _buttons(p)} == {"rmsa:yes", "rmsa:cancel"}
    assert len(tmp_db.list_scan_watches(30)) == 2  # nothing removed before the tap
    done = rp.commit_unscanwatchall(tmp_db, 30, "yes")
    assert "2" in done
    assert tmp_db.list_scan_watches(30) == []
    assert len(tmp_db.list_scan_watches(31)) == 2


def test_unscanwatchall_cancel_removes_nothing(tmp_db):
    tmp_db.upsert_subscriber(32, "u", "en")
    tmp_db.add_scan_watch(32, 20, "15m", "BINGX", "1h")
    msg = rp.commit_unscanwatchall(tmp_db, 32, "cancel")
    assert "nothing removed" in msg.lower()
    assert len(tmp_db.list_scan_watches(32)) == 1


def test_unscanwatchall_empty_has_no_keyboard(tmp_db):
    tmp_db.upsert_subscriber(33, "u", "en")
    p = rp.open_unscanwatchall(tmp_db, 33)
    assert p.markup is None


# ── typed path: what /list prints can be typed back ──

def test_unscanwatch_accepts_top_word_and_topN(tmp_db):
    for args in (["top", "20", "15m", "Bingx"], ["top20", "15m", "bingx"]):
        handlers.handle_scanwatch(tmp_db, 40, "u", "en", ["20", "15m", "BINGX"])
        reply = handlers.handle_unscanwatch(tmp_db, 40, "u", "en", args)
        assert reply.startswith("Removed"), (args, reply)
        assert tmp_db.list_scan_watches(40) == []


def test_list_scan_section_shows_lens_and_points_at_buttons(tmp_db):
    tmp_db.upsert_subscriber(41, "u", "en")
    tmp_db.add_scan_watch(41, 20, "15m", "BINGX", "1h", "nfr")
    reply = handlers.handle_list(tmp_db, 41, "u", "en")
    assert "funding (most negative)" in reply
    assert "/unscanwatch" in reply and "/unscanwatchall" in reply
    assert "<TOP_N>" not in reply


def test_unscanwatchall_is_a_curated_command():
    assert "unscanwatchall" in {c.command for c in handlers.CURATED_COMMANDS}


# ── wiring: the routes exist, are unambiguous, and a tap edits the message in place ──

class _CapturingApp:
    def __init__(self) -> None:
        self.captured: list = []

    def add_handler(self, handler, *args, **kwargs) -> None:  # noqa: ANN001
        self.captured.append(handler)


def _callback_handlers(db) -> list:  # noqa: ANN001
    app = _CapturingApp()
    handlers.register_handlers(app, db)
    return [h for h in app.captured if getattr(h, "pattern", None) is not None]


def test_unscanwatchall_command_is_registered(tmp_db):
    app = _CapturingApp()
    handlers.register_handlers(app, tmp_db)
    cmds = set().union(*(getattr(h, "commands", None) or set() for h in app.captured))
    assert {"unwatch", "unscanwatch", "unscanwatchall"} <= cmds


def test_every_picker_callback_routes_to_exactly_one_handler(tmp_db):
    cbs = _callback_handlers(tmp_db)
    for data in (
        rp.encode_watch_rm("BTC", "4h", "BINANCE", 0), "rmwp:1",
        rp.encode_scan_rm(20, "15m", "BINGX", "nfr", 0), "rmsp:0", "rmsa:yes", "rmsa:cancel",
        # PRICING-PREPAID-FIRST-BOT-W1 — the plan picker's two callbacks, in both payload shapes.
        "plans:monthly", "plans:monthly:upgrade_command",
        "stars:interest", "stars:interest:upgrade_command",
    ):
        assert data is not None
        hits = [h for h in cbs if h.pattern.match(data)]
        assert len(hits) == 1, (data, hits)


class _FakeQuery:
    def __init__(self, data: str, user_id: int) -> None:
        self.data = data
        self.from_user = type("U", (), {"id": user_id})()
        self.edits: list = []

    async def answer(self, *a, **k) -> None:  # noqa: ANN002, ANN003
        return None

    async def edit_message_text(self, text, reply_markup=None, **k) -> None:  # noqa: ANN001, ANN003
        self.edits.append((text, reply_markup))


def test_tap_through_the_registered_handler_removes_and_edits(tmp_db):
    import asyncio

    _seed_watches(tmp_db, 50, 2)
    data = _rm_buttons(rp.watch_picker(tmp_db, 50), "rmw")[0].callback_data
    (h,) = [h for h in _callback_handlers(tmp_db) if h.pattern.match(data)]
    q = _FakeQuery(data, 50)
    asyncio.run(h.callback(type("Upd", (), {"callback_query": q})(), None))
    assert [r["coin"] for r in tmp_db.list_watches(50)] == ["C01"]
    (text, markup), = q.edits
    assert "C00" in text and markup is not None
