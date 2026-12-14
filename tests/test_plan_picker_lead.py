"""PRICING-PREPAID-FIRST-BOT-W1 — the plan picker follows the published lead.

signal-MCP publishes `lead_interval` on `GET /api/plans/public` (the paid period AlgoVault's own
pages offer first). The bot mirrors it into `Ladder.lead_interval` and the picker leads with it:

    lead '6month'  one 6-month SKU per row · `Pay monthly instead` · ⭐ last
    lead 'month'   the pre-wave 2×2 (one row per plan, one column per term) · ⭐ last

`Pay monthly instead` is a callback that swaps the same message's keyboard for the monthly
picker — one month SKU per row, ⭐ last — recomputing `above_tier` and the utm_medium source from
the chat's own state, never from the callback data.

AC 2.3's five properties run for lead ∈ {6month, month} × above_tier ∈ {None, starter} over BOTH
pickers, each as its OWN test so a mutation shows which property it broke (AC 2.4):

    (a) exact row order          (b) every URL carries `interval=`
    (c) each label's price and period match its URL's plan and interval
    (d) the ⭐ row is last and unchanged
    (e) every utm equals the pre-wave utm for the same campaign and source

The expected labels in (a) are the APPROVED COPY, typed once here on purpose (Mr.1, 2026-12-14):
this file is the contract the builder is checked against. They render from `_fallback_ladder()`,
whose pinned figures `tests/test_ladder_client.py` pins to the live ladder.
"""
from __future__ import annotations

import asyncio
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from telegram import InlineKeyboardMarkup, Message
from telegram.ext import CallbackQueryHandler

from algovault_bot import keyboards, messages
from algovault_bot.db import Database
from algovault_bot.handlers import register_handlers
from algovault_bot.quota import Ladder, _fallback_ladder

SRC = Path(__file__).resolve().parents[1] / "src" / "algovault_bot"
STARS = "⭐ Pay with Stars"
PAY_MONTHLY = "Pay monthly instead"
NOW = lambda: datetime.now(timezone.utc)  # noqa: E731

SIX_LED = _fallback_ladder()._replace(lead_interval="6month")
MONTH_LED = _fallback_ladder()._replace(lead_interval="month")
LADDERS = {"6month": SIX_LED, "month": MONTH_LED}

#: (a) — the approved rows, top to bottom, per (picker, lead, above_tier). The monthly picker is
#: the same under both leads: a tap on an older message must still get it after the lead flips.
EXPECTED_ROWS: dict[tuple[str, str, str | None], list[list[str]]] = {
    ("lead", "6month", None): [
        ["Starter · 6 months · $39.90 ($6.65/mo)"],
        ["Pro · 6 months · $129 ($21.50/mo)"],
        [PAY_MONTHLY],
        [STARS],
    ],
    ("lead", "6month", "starter"): [
        ["Pro · 6 months · $129 ($21.50/mo)"],
        [PAY_MONTHLY],
        [STARS],
    ],
    ("lead", "month", None): [
        ["Starter · $9.99/mo", "Starter · $39.90/6mo"],
        ["Pro · $49/mo", "Pro · $129/6mo"],
        [STARS],
    ],
    ("lead", "month", "starter"): [
        ["Pro · $49/mo", "Pro · $129/6mo"],
        [STARS],
    ],
    **{
        ("monthly", lead, None): [["Starter · $9.99/mo"], ["Pro · $49/mo"], [STARS]]
        for lead in LADDERS
    },
    **{
        ("monthly", lead, "starter"): [["Pro · $49/mo"], [STARS]]
        for lead in LADDERS
    },
}
CASES = sorted(EXPECTED_ROWS, key=lambda k: (k[0], k[1], k[2] or ""))
CASE_IDS = [f"{p}-{lead}-{tier or 'free'}" for p, lead, tier in CASES]
#: Real campaigns, the longest live one included, with and without a source.
TAGGINGS = [("upgrade_command", None), ("funding_quota_exhausted", "geo"), ("plan_wall", "devto")]


def _build(picker: str, lead: str, above_tier: str | None, campaign: str = "upgrade_command",
           source: str | None = None) -> InlineKeyboardMarkup:
    build = keyboards.plan_picker_kb if picker == "lead" else keyboards.plan_picker_monthly_kb
    kb = build(LADDERS[lead], campaign, source, above_tier=above_tier)
    assert kb is not None
    return kb


def _url_buttons(kb: InlineKeyboardMarkup) -> list:
    return [b for row in kb.inline_keyboard for b in row if b.url]


def _query(url: str) -> dict[str, str]:
    q = parse_qs(urlsplit(url).query, keep_blank_values=True)
    assert all(len(v) == 1 for v in q.values()), f"a repeated parameter: {url}"
    return {k: v[0] for k, v in q.items()}


# ── (a) exact row order ──────────────────────────────────────────────────────


@pytest.mark.parametrize("case", CASES, ids=CASE_IDS)
def test_a_exact_row_order(case: tuple[str, str, str | None]) -> None:
    picker, lead, tier = case
    kb = _build(picker, lead, tier)
    assert [[b.text for b in row] for row in kb.inline_keyboard] == EXPECTED_ROWS[case]


# ── (b) every URL carries `interval=` ────────────────────────────────────────


@pytest.mark.parametrize("case", CASES, ids=CASE_IDS)
def test_b_every_url_names_its_period(case: tuple[str, str, str | None]) -> None:
    picker, lead, tier = case
    urls = [b.url for b in _url_buttons(_build(picker, lead, tier))]
    assert urls, "a picker with no checkout link"
    for u in urls:
        assert "interval=" in u, u
        assert _query(u)["interval"] in ("month", "6month"), u


# ── (c) each label's price and period match its URL's plan and interval ──────

_SIX_LED_LABEL = re.compile(r"^(Starter|Pro) · 6 months · (\$[\d.]+) \((\$[\d.]+)/mo\)$")
_SIX_COL_LABEL = re.compile(r"^(Starter|Pro) · (\$[\d.]+)/6mo$")
_MONTH_LABEL = re.compile(r"^(Starter|Pro) · (\$[\d.]+)/mo$")


def _offer(label: str, ladder: Ladder) -> tuple[str, str]:
    """What a label OFFERS, read off the label alone: (plan, interval), its figures checked
    against the ladder for that plan and period. A label no shape matches fails here."""
    if m := _SIX_LED_LABEL.match(label):
        plan = m.group(1).lower()
        total = getattr(ladder, f"{plan}_price_usd_6month")
        assert m.group(2) == messages._usd(total), label
        assert m.group(3) == messages._usd(total / 6), label  # the per-month figure: total ÷ 6
        return plan, "6month"
    if m := _SIX_COL_LABEL.match(label):
        plan = m.group(1).lower()
        assert m.group(2) == messages._usd(getattr(ladder, f"{plan}_price_usd_6month")), label
        return plan, "6month"
    if m := _MONTH_LABEL.match(label):
        plan = m.group(1).lower()
        assert m.group(2) == messages._usd(getattr(ladder, f"{plan}_price_usd")), label
        return plan, "month"
    raise AssertionError(f"a label that names no plan and period: {label!r}")


@pytest.mark.parametrize("case", CASES, ids=CASE_IDS)
def test_c_each_label_matches_its_url(case: tuple[str, str, str | None]) -> None:
    picker, lead, tier = case
    for b in _url_buttons(_build(picker, lead, tier)):
        q = _query(b.url)
        assert _offer(b.text, LADDERS[lead]) == (q.get("plan"), q.get("interval")), b.text


# ── (d) the ⭐ row is last and unchanged ──────────────────────────────────────


@pytest.mark.parametrize("case", CASES, ids=CASE_IDS)
@pytest.mark.parametrize(("campaign", "source"), TAGGINGS)
def test_d_the_star_row_is_last_and_unchanged(
    case: tuple[str, str, str | None], campaign: str, source: str | None
) -> None:
    picker, lead, tier = case
    kb = _build(picker, lead, tier, campaign, source)
    (star,) = kb.inline_keyboard[-1]
    assert (star.text, star.url, star.callback_data) == (
        STARS, None, f"stars:interest:{campaign}"
    )
    # ...and it is the only ⭐ on the keyboard.
    assert sum(b.text == STARS for row in kb.inline_keyboard for b in row) == 1


# ── (e) every utm equals the pre-wave utm for the same campaign and source ───


def _pre_wave_utm_tail(campaign: str, source: str | None) -> str:
    """The utm run the pre-wave composer emitted after the plan (and, for 6month, the period)."""
    return f"&utm_source=tg_bot&utm_campaign={campaign}" + (f"&utm_medium={source}" if source else "")


@pytest.mark.parametrize("case", CASES, ids=CASE_IDS)
@pytest.mark.parametrize(("campaign", "source"), TAGGINGS)
def test_e_every_utm_equals_the_pre_wave_utm(
    case: tuple[str, str, str | None], campaign: str, source: str | None
) -> None:
    picker, lead, tier = case
    for b in _url_buttons(_build(picker, lead, tier, campaign, source)):
        q = _query(b.url)
        head = f"{messages.SIGNUP_BASE}?plan={q['plan']}&interval={q['interval']}"
        assert b.url == head + _pre_wave_utm_tail(campaign, source), b.url


# ── the top of the ladder, unchanged ─────────────────────────────────────────


@pytest.mark.parametrize("lead", sorted(LADDERS))
@pytest.mark.parametrize("tier", ["pro", "enterprise"])
def test_the_top_of_the_ladder_gets_no_keyboard_from_either_picker(lead: str, tier: str) -> None:
    assert keyboards.plan_picker_kb(LADDERS[lead], "plan_wall", above_tier=tier) is None
    assert keyboards.plan_picker_monthly_kb(LADDERS[lead], "plan_wall", above_tier=tier) is None


def test_the_resolved_ladder_drives_the_lead(tmp_path: Path) -> None:
    """End to end through the mirror: a mirrored `month` lead renders the 2×2; an unmirrored DB
    serves the pinned lead, which renders the 6-month-led picker."""
    db = Database(str(tmp_path / "lead.db"))
    from algovault_bot.quota import resolve_ladder

    assert resolve_ladder(db).lead_interval == "6month"
    six = keyboards.plan_picker_kb(resolve_ladder(db), "upgrade_command")
    assert six is not None and six.inline_keyboard[-2][0].text == PAY_MONTHLY
    db.upsert_free_tier_ladder(
        free_monthly=100, free_daily=100, starter_price_usd=9.99, starter_monthly_calls=10_000,
        fetched_at=NOW().isoformat(), lead_interval="month",
    )
    month = keyboards.plan_picker_kb(resolve_ladder(db), "upgrade_command")
    assert month is not None
    assert [len(r) for r in month.inline_keyboard] == [2, 2, 1]


# ── AC 2.2 — the `Pay monthly instead` payload ───────────────────────────────


def _live_picker_campaigns() -> set[str]:
    """Every campaign literal a `plan_picker_kb` call in the package passes — the same scan
    `tests/test_signup_url_source.py` inventories, read here so a NEW campaign is covered too."""
    found: set[str] = set()
    for path in SRC.glob("*.py"):
        code = "\n".join(
            ln for ln in path.read_text(encoding="utf-8").splitlines()
            if not ln.lstrip().startswith("#")
        )
        found |= set(re.findall(r"plan_picker_kb\(\s*[^,]+,\s*['\"]([a-z0-9_]+)['\"]", code))
    return found


def _pay_monthly_data(kb: InlineKeyboardMarkup) -> str:
    (button,) = kb.inline_keyboard[-2]
    assert (button.text, button.url) == (PAY_MONTHLY, None)
    assert isinstance(button.callback_data, str)
    return button.callback_data


def test_every_live_campaign_rides_the_pay_monthly_payload_within_64_bytes() -> None:
    campaigns = _live_picker_campaigns()
    assert "quota_exhausted_push" in campaigns and len(campaigns) >= 10, campaigns
    for c in campaigns:
        data = _pay_monthly_data(_build("lead", "6month", None, c))
        assert data == f"plans:monthly:{c}"
        assert len(data.encode()) <= 64
        m = re.match(keyboards.PAY_MONTHLY_PATTERN, data)
        assert m is not None and m.group(1) == c


@pytest.mark.parametrize("campaign", ["c" * 200, "c" * 41, "not-a-tag", "tag with space"])
def test_an_unfit_campaign_is_dropped_never_truncated(campaign: str) -> None:
    """Exactly the ⭐ row's rule — and the bare payload is one the router still matches."""
    data = _pay_monthly_data(_build("lead", "6month", None, campaign))
    assert data == "plans:monthly"
    m = re.match(keyboards.PAY_MONTHLY_PATTERN, data)
    assert m is not None and m.group(1) is None


# ── AC 2.2 — the handler, through the real registration ──────────────────────


class _CapturingApp:
    def __init__(self) -> None:
        self.captured: list = []

    def add_handler(self, handler, *a, **k) -> None:  # noqa: ANN001
        self.captured.append(handler)


def _pay_monthly_handler(db: Database):  # noqa: ANN202
    app = _CapturingApp()
    register_handlers(app, db)
    hits = [
        h for h in app.captured
        if isinstance(h, CallbackQueryHandler) and h.pattern is not None
        and h.pattern.match("plans:monthly:upgrade_command")
    ]
    assert len(hits) == 1, hits
    for data in ("plans:monthly", "plans:monthly:help_message"):
        assert hits[0].pattern.match(data)
    return hits[0].callback


class _Query:
    """A callback query on a REAL `telegram.Message` that carries the keyboard being tapped.

    `user_id` is the TAPPER. It defaults to the chat (a private chat); a group passes both."""

    def __init__(self, data: str, chat_id: int, markup: InlineKeyboardMarkup | None,
                 *, fail_edit: bool = False, user_id: int | None = None) -> None:
        tapper = chat_id if user_id is None else user_id
        self.data = data
        self.from_user = SimpleNamespace(id=tapper, username="tester", language_code="en")
        self.message = Message(
            message_id=1, date=NOW(),
            chat=SimpleNamespace(  # type: ignore[arg-type]
                id=chat_id, type="private" if tapper == chat_id else "group"
            ),
            text="⬆️ Upgrade — pick a plan", reply_markup=markup,
        )
        self.answered = False
        self.edits: list[InlineKeyboardMarkup | None] = []
        self.text_edits: list = []
        self._fail_edit = fail_edit

    async def answer(self, *a, **k) -> None:  # noqa: ANN002, ANN003
        self.answered = True

    async def edit_message_reply_markup(self, reply_markup=None, **k) -> None:  # noqa: ANN001, ANN003
        if self._fail_edit:
            raise RuntimeError("Message is not modified")
        self.edits.append(reply_markup)

    async def edit_message_text(self, *a, **k) -> None:  # noqa: ANN002, ANN003
        self.text_edits.append((a, k))


def _tap(db: Database, q: _Query) -> None:
    upd = SimpleNamespace(callback_query=q, effective_chat=SimpleNamespace(id=q.message.chat.id))
    asyncio.run(_pay_monthly_handler(db)(upd, SimpleNamespace()))


def _rows(kb: InlineKeyboardMarkup | None) -> list[list[tuple[str, str | None]]]:
    assert kb is not None
    return [[(b.text, b.url or b.callback_data) for b in row] for row in kb.inline_keyboard]


def _linked_starter(db: Database, chat_id: int) -> None:
    """A linked Starter with a FRESH tier-bearing mirror — the shape that withholds a rung."""
    db.upsert_subscriber(chat_id, "u", "en")
    db.link_subscriber(chat_id, f"av_live_{chat_id}", "starter")
    db.update_plan_mirror(
        chat_id,
        {
            "used": 1, "total": 10000, "allowed": True, "limit": None,
            "period_start": (NOW() - timedelta(days=3)).isoformat(),
            "daily_day": NOW().strftime("%Y-%m-%d"),
            "tier": "starter", "next_plan": None,
        },
        source="debit",
    )


@pytest.fixture()
def db(tmp_path: Path) -> Database:
    return Database(str(tmp_path / "pay_monthly.db"))


def test_the_tap_swaps_in_the_monthly_picker_and_leaves_the_text(db: Database) -> None:
    db.upsert_subscriber(5101, "u", "en")
    lead = keyboards.plan_picker_kb(SIX_LED, "upgrade_command")
    q = _Query(_pay_monthly_data(lead), 5101, lead)
    _tap(db, q)
    assert q.answered and q.text_edits == [], "the text stays; only the keyboard changes"
    (edited,) = q.edits
    assert _rows(edited) == _rows(keyboards.plan_picker_monthly_kb(SIX_LED, "upgrade_command"))
    assert [[t for t, _ in row] for row in _rows(edited)] == EXPECTED_ROWS[("monthly", "6month", None)]


def test_the_tap_recomputes_the_tier_from_the_chat_not_the_payload(db: Database) -> None:
    """The payload names only the campaign. A Starter tapping a FULL picker (sent before they
    paid) gets the Pro-only monthly picker, because the tier is read from their own state."""
    _linked_starter(db, 5102)
    full = keyboards.plan_picker_kb(SIX_LED, "plan_wall")
    q = _Query(_pay_monthly_data(full), 5102, full)
    _tap(db, q)
    (edited,) = q.edits
    assert [[t for t, _ in row] for row in _rows(edited)] == [["Pro · $49/mo"], [STARS]]
    assert all("plan=pro&interval=month&" in u for u in (b.url for b in _url_buttons(edited)))


def test_the_tap_recomputes_the_source_from_the_chat_not_the_payload(db: Database) -> None:
    db.upsert_subscriber(5103, "u", "en")
    assert db.set_acquisition_source_first_touch(5103, "devto") is True
    db.upsert_subscriber(5104, "u", "en")  # no source recorded: absence stays absence
    for chat_id, medium in ((5103, "&utm_medium=devto"), (5104, "")):
        lead = keyboards.plan_picker_kb(SIX_LED, "quota_75")
        q = _Query(_pay_monthly_data(lead), chat_id, lead)
        _tap(db, q)
        (edited,) = q.edits
        urls = [b.url for b in _url_buttons(edited)]
        assert len(urls) == 2
        assert all(u.endswith(f"&utm_campaign=quota_75{medium}") for u in urls), urls


def test_the_signin_row_above_the_help_picker_survives_the_swap(db: Database) -> None:
    db.upsert_subscriber(5105, "u", "en")
    help_kb = keyboards.with_signin_row(keyboards.plan_picker_kb(SIX_LED, "help_message"))
    q = _Query(_pay_monthly_data(help_kb), 5105, help_kb)
    _tap(db, q)
    (edited,) = q.edits
    assert _rows(edited) == _rows(keyboards.with_signin_row(
        keyboards.plan_picker_monthly_kb(SIX_LED, "help_message")
    ))


def test_a_pro_tapping_an_old_picker_keeps_only_the_rows_that_are_not_the_pickers(
    db: Database,
) -> None:
    """Top of the ladder: the monthly picker is None, so the picker rows go and nothing else."""
    db.upsert_subscriber(5106, "u", "en")
    db.link_subscriber(5106, "av_live_5106", "pro")
    db.update_plan_mirror(
        5106,
        {"used": 1, "total": 100000, "allowed": True, "limit": None,
         "period_start": (NOW() - timedelta(days=3)).isoformat(),
         "daily_day": NOW().strftime("%Y-%m-%d"), "tier": "pro", "next_plan": None},
        source="debit",
    )
    help_kb = keyboards.with_signin_row(keyboards.plan_picker_kb(SIX_LED, "help_message"))
    q = _Query(_pay_monthly_data(help_kb), 5106, help_kb)
    _tap(db, q)
    (edited,) = q.edits
    assert _rows(edited) == [[(keyboards.SIGNIN_BUTTON_LABEL, keyboards.SIGNIN_CALLBACK)]]


def test_a_payload_without_a_campaign_refuses_and_leaves_the_message(db: Database) -> None:
    """No campaign means no truthful utm_campaign: answer the tap, edit nothing, never throw."""
    db.upsert_subscriber(5107, "u", "en")
    lead = keyboards.plan_picker_kb(SIX_LED, "upgrade_command")
    q = _Query("plans:monthly", 5107, lead)
    _tap(db, q)
    assert q.answered and q.edits == [] and q.text_edits == []


def test_a_failed_edit_is_logged_not_raised(db: Database) -> None:
    db.upsert_subscriber(5108, "u", "en")
    lead = keyboards.plan_picker_kb(SIX_LED, "upgrade_command")
    q = _Query(_pay_monthly_data(lead), 5108, lead, fail_edit=True)
    _tap(db, q)  # must not raise
    assert q.answered


# ── review 1 F3 — in a group the chat and the tapper are two identities ───────
#
# The menu renders its picker for the TAPPER (`_on_menu_callback`: from_user.id); /upgrade and
# /help render for the CHAT (`_user_meta`: effective_chat.id). The swap edits a message every
# group member sees and a signup link names no chat, so the monthly picker withholds the HIGHER
# of the two rungs and is tagged with the chat's source, else the tapper's. Synthetic ids: a
# negative id is a group, as Telegram numbers them.


def test_in_a_group_a_MENU_rendered_picker_withholds_the_tappers_rung(db: Database) -> None:
    """Tapper Starter, group free: the menu showed the tapper Pro only, and the monthly picker it
    swaps in must too — tagged with the tapper's source, because the group has none."""
    _linked_starter(db, 5201)
    assert db.set_acquisition_source_first_touch(5201, "devto") is True
    menu_picker = keyboards.plan_picker_kb(SIX_LED, "start_welcome", "devto", above_tier="starter")
    q = _Query(_pay_monthly_data(menu_picker), -5202, menu_picker, user_id=5201)
    _tap(db, q)
    (edited,) = q.edits
    assert [[t for t, _ in row] for row in _rows(edited)] == [["Pro · $49/mo"], [STARS]]
    (url,) = [b.url for b in _url_buttons(edited)]
    assert url.endswith("plan=pro&interval=month&utm_source=tg_bot"
                        "&utm_campaign=start_welcome&utm_medium=devto"), url


def test_in_a_group_a_COMMAND_rendered_picker_withholds_the_groups_rung(db: Database) -> None:
    """Group Starter, tapper free: /upgrade showed the group Pro only, and a free member's tap must
    not reopen Starter. The chat's own source wins over the tapper's."""
    _linked_starter(db, -5203)
    assert db.set_acquisition_source_first_touch(-5203, "geo") is True
    db.upsert_subscriber(5204, "u", "en")
    assert db.set_acquisition_source_first_touch(5204, "devto") is True
    cmd_picker = keyboards.plan_picker_kb(SIX_LED, "upgrade_command", "geo", above_tier="starter")
    q = _Query(_pay_monthly_data(cmd_picker), -5203, cmd_picker, user_id=5204)
    _tap(db, q)
    (edited,) = q.edits
    assert [[t for t, _ in row] for row in _rows(edited)] == [["Pro · $49/mo"], [STARS]]
    (url,) = [b.url for b in _url_buttons(edited)]
    assert url.endswith("&utm_campaign=upgrade_command&utm_medium=geo"), url


@pytest.mark.parametrize(
    ("a", "b", "higher"),
    [
        (None, None, None), (None, "starter", "starter"), ("starter", None, "starter"),
        ("starter", "pro", "pro"), ("pro", "starter", "pro"), ("enterprise", "pro", "enterprise"),
        ("x402", None, None), ("x402", "starter", "starter"),
    ],
)
def test_the_higher_rung_is_ladder_order_with_None_lowest(
    a: str | None, b: str | None, higher: str | None
) -> None:
    """A value outside the ladder ranks with None, so it can never withhold a rung."""
    from algovault_bot.quota import higher_picker_rung

    assert higher_picker_rung(a, b) == higher


# ── swap_in_picker — pure ────────────────────────────────────────────────────


def test_swap_in_picker_replaces_only_the_picker_rows() -> None:
    monthly = keyboards.plan_picker_monthly_kb(SIX_LED, "help_message")
    lead = keyboards.plan_picker_kb(SIX_LED, "help_message")
    assert _rows(keyboards.swap_in_picker(lead, monthly)) == _rows(monthly)
    assert _rows(keyboards.swap_in_picker(None, monthly)) == _rows(monthly)
    assert keyboards.swap_in_picker(lead, None) is None
    signed = keyboards.with_signin_row(lead)
    assert _rows(keyboards.swap_in_picker(signed, monthly)) == _rows(
        keyboards.with_signin_row(monthly)
    )
