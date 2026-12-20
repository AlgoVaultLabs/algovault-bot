"""TG-BUTTON-UX-W1 — pure inline-keyboard builders.

NO DB / network / business logic — just `InlineKeyboardMarkup` construction, so
these are trivially unit-testable. Single source for every button grid: the main
`/start` menu (C4), the Watch wizard (C2) and Scan wizard (C3) step grids, and the
post-subscribe follow-up.

Callback data is short ASCII (≤64 bytes) in three reserved namespaces that do NOT
collide with the existing `bw:`/`uwa:`/`wb:`/`sw:`/`unlock:` handlers:
  - ``mnu:*``  main menu        — ``mnu:watch`` / ``mnu:scan`` / ``mnu:regime`` …
  - ``wz:*``   watch wizard     — ``wz:coin:BTC`` / ``wz:tf:15m`` / ``wz:ex:BYBIT`` /
                                  ``wz:mode:both`` / ``wz:type`` / ``wz:back`` / ``wz:cancel``
  - ``scn:*``  scan wizard      — same shape (C3 adds kind/topN grids)
  - ``stars:*`` Stars rail       — ``stars:interest[:<campaign>]``. RESERVED for the deferred
                                  Telegram-Stars checkout (`GROWTH-TG-STARS-CHECKOUT-W1`);
                                  `interest` is its first and, until that wave ships, only
                                  member. It takes NO payment — see `plan_picker_kb`.
  - ``plans:*`` plan picker      — ``plans:monthly[:<campaign>]``, the `Pay monthly instead`
                                  swap (PRICING-PREPAID-FIRST-BOT-W1). It takes NO payment and
                                  opens no URL — it edits the tapped message's keyboard.
  - ``chk:*``  /check            — built by `check.py` (TG-CHECK-W1): the coin and side taps,
                                  the answer's size / leverage / stop buttons and `Others`, and
                                  `📋 All the numbers`. Each carries the whole check it belongs to.

The step grids take a ``prefix`` so the Watch (``wz``) and Scan (``scn``) wizards
reuse the SAME TF/exchange builders (single-derivation — no duplicate arrays).
"""
from __future__ import annotations

import re
from typing import TYPE_CHECKING, Final

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from .messages import (
    RESUME_BUTTON_LABEL,
    SIGNUP_BASE,
    SignupInterval,
    SignupPlan,
    _usd,
    plan_signup_url,
)
from .validators import (
    EXCHANGE_DISPLAY_ORDER,
    EXCHANGES,
    PUSH_TIMEFRAMES,
    TF_SECONDS,
    TIMEFRAMES,
)

if TYPE_CHECKING:  # pragma: no cover — types only, never a runtime import
    # `quota` imports THIS module (for `plan_picker_kb`), so importing `Ladder` at runtime would
    # close the cycle. `from __future__ import annotations` makes every annotation a string, so
    # this form is complete: mypy sees the real type and Python never performs the import. Same
    # shape every module in this package uses when `quota` sits on the other side of the cycle.
    from .quota import Ladder

# Wizard TF grid — the full ON-DEMAND set (1m–1d), ordered shortest→longest. In parity
# with what the engine will ANSWER for, which is what the scan wizard's /scan half needs.
# NOT in parity with typed `/watch` any more: since SIGNAL-CLOSEDBAR-FLIP-W1 CH3 the push
# surfaces carry a floor (1m cannot be scheduled) — see PUSH_WIZARD_TIMEFRAMES below.
WIZARD_TIMEFRAMES: tuple[str, ...] = tuple(sorted(TIMEFRAMES, key=lambda t: TF_SECONDS[t]))

# The push-eligible subset, same order — for wizards that only ever SCHEDULE alerts.
# Derived from PUSH_TIMEFRAMES so the grid cannot drift from what the validators accept
# (SIGNAL-CLOSEDBAR-FLIP-W1 CH3).
PUSH_WIZARD_TIMEFRAMES: tuple[str, ...] = tuple(
    t for t in WIZARD_TIMEFRAMES if t in PUSH_TIMEFRAMES
)

# Stable display order — the single validators source (12 venues, HL-first, /help order).
_EXCHANGE_ORDER: tuple[str, ...] = EXCHANGE_DISPLAY_ORDER
EXCHANGE_DISPLAY: tuple[str, ...] = tuple(e for e in _EXCHANGE_ORDER if e in EXCHANGES)

# Watch-wizard quick-picks — a curated crypto + TradFi showcase (the bot watches BOTH:
# the live universe carries 900+ perps incl. XAU/gold, QQQ, and US-equity perps). A
# quick-pick tap commits DIRECTLY (skip_preflight), so EVERY entry MUST be a live-universe
# symbol — these were probed 2026-06-25. Any other symbol is reachable via 🔤 Type ticker.
WATCH_QUICKPICKS: tuple[str, ...] = ("BTC", "ETH", "SOL", "SPCX", "QQQ", "XAU")
# Fallback ONLY if the injected popular-coins source returns nothing — never primary.
FALLBACK_POPULAR_COINS: tuple[str, ...] = WATCH_QUICKPICKS

_MODE_LABELS: dict[str, str] = {
    "calls": "📈 Trade calls",
    "regime": "📊 Regime",
    "both": "📊📈 Both",
}


def _rows(buttons: list[InlineKeyboardButton], per_row: int) -> list[list[InlineKeyboardButton]]:
    return [buttons[i : i + per_row] for i in range(0, len(buttons), per_row)]


def _nav_row(prefix: str, *, back: bool = True) -> list[InlineKeyboardButton]:
    row: list[InlineKeyboardButton] = []
    if back:
        row.append(InlineKeyboardButton("⬅️ Back", callback_data=f"{prefix}:back"))
    row.append(InlineKeyboardButton("✖️ Cancel", callback_data=f"{prefix}:cancel"))
    return row


#: The demand-probe payload. `stars:interest`, optionally suffixed with the campaign that
#: produced the tap. Telegram caps `callback_data` at 64 BYTES, so the suffix is dropped rather
#: than truncated when it would not fit — a truncated campaign is a WRONG campaign, and this
#: field is a nice-to-have while the count is the product.
STARS_INTEREST_CB: Final = "stars:interest"
_CALLBACK_DATA_MAX_BYTES: Final = 64


def _stars_interest_row(campaign: str) -> list[InlineKeyboardButton]:
    """The ⭐ row. GROWTH-TG-STARS-DEMAND-PROBE-W1 R2.

    🛑 THIS BUTTON TAKES NO PAYMENT AND MUST NOT LEARN TO. It records that someone WANTED to pay
    with Stars, at the instant of purchase intent, under the four real SKUs — a revealed
    preference rather than a survey answer. The checkout itself is deferred behind the counter
    this feeds (`GROWTH-TG-STARS-CHECKOUT-W1`), which is the whole point: the rail gets built on
    a measurement, not on an opinion about what our users would do.

    It rides EVERY rendering the picker returns, including the Pro-only one. A paying Starter
    subscriber asking for Stars is the most valuable row in the table — that is someone who has
    already proved they will pay, telling us the rail they would rather pay on.
    """
    data = f"{STARS_INTEREST_CB}:{campaign}"
    if len(data.encode()) > _CALLBACK_DATA_MAX_BYTES:
        data = STARS_INTEREST_CB
    return [InlineKeyboardButton("⭐ Pay with Stars", callback_data=data)]


#: PRICING-PREPAID-FIRST-BOT-W1 — the `Pay monthly instead` button under a 6-month-led picker. A
#: CALLBACK, never a URL: the tap swaps the SAME message's keyboard for `plan_picker_monthly_kb`
#: (`handlers._on_pay_monthly`) and leaves its text alone. The campaign rides after the second
#: colon exactly as on the ⭐ row, and is DROPPED, never truncated, when it would not fit.
PAY_MONTHLY_LABEL: Final = "Pay monthly instead"
PAY_MONTHLY_CB: Final = "plans:monthly"
#: The ONE route for that payload — `handlers.register_handlers` registers exactly this, and
#: `_pay_monthly_row` emits a campaign suffix only when the suffixed payload matches it, so the
#: builder can never mint a tap the router would silently swallow. Group 1 is the campaign.
PAY_MONTHLY_PATTERN: Final = rf"^{PAY_MONTHLY_CB}(?::([A-Za-z0-9_]{{1,40}}))?$"
#: The prepay term, in months — what `6month` names. Both the `6 months` label and the per-month
#: figure (the 6-month total ÷ this) read it, so the two can never disagree about the term.
_PREPAY_TERM_MONTHS: Final = 6


def _pay_monthly_row(campaign: str) -> list[InlineKeyboardButton]:
    """The `Pay monthly instead` row. The campaign suffix is kept only when the payload both fits
    Telegram's 64 bytes AND matches `PAY_MONTHLY_PATTERN`; otherwise the bare payload, which the
    router still matches (the handler then has no campaign to tag a URL with, and refuses)."""
    data = f"{PAY_MONTHLY_CB}:{campaign}"
    if len(data.encode()) > _CALLBACK_DATA_MAX_BYTES or not re.match(PAY_MONTHLY_PATTERN, data):
        data = PAY_MONTHLY_CB
    return [InlineKeyboardButton(PAY_MONTHLY_LABEL, callback_data=data)]


def _sku_button(
    plan: SignupPlan,
    interval: SignupInterval,
    label: str,
    campaign: str,
    source: str | None,
) -> InlineKeyboardButton:
    """One SKU button: its label and the URL that names the same plan and the same period."""
    return InlineKeyboardButton(label, url=plan_signup_url(plan, interval, campaign, source))


def _monthly_label(plan_label: str, monthly: float) -> str:
    """`Starter · $9.99/mo` — the month term, as both the latent 2×2 and the monthly picker say it."""
    return f"{plan_label} · {_usd(monthly)}/mo"


def plan_picker_kb(
    ladder: Ladder,
    campaign: str,
    source: str | None = None,
    *,
    above_tier: str | None = None,
) -> InlineKeyboardMarkup | None:
    """THE one builder every money CTA in this bot calls. GROWTH-TG-PLAN-PICKER-W1 R3.

    PRICING-PREPAID-FIRST-BOT-W1 — THE PICKER FOLLOWS THE PUBLISHED LEAD (`ladder.lead_interval`,
    the period AlgoVault's own pages offer first). Top to bottom, one button per row:

        lead '6month'  [ Starter · 6 months · $39.90 ($6.65/mo) ]   -> plan=starter&interval=6month
                       [ Pro · 6 months · $129 ($21.50/mo) ]        -> plan=pro&interval=6month
                       [ Pay monthly instead ]                      -> callback, swaps in
                                                                       `plan_picker_monthly_kb`
                       [ ⭐ Pay with Stars ]                         -> unchanged, last

        lead 'month'   the pre-wave 2×2 — one ROW per plan, one COLUMN per term — and ⭐ last:
                       [ Starter · $9.99/mo ]   [ Starter · $39.90/6mo ]
                       [ Pro · $49/mo ]         [ Pro · $129/6mo ]

    The per-month figure on a 6-month label is the 6-month total ÷ 6. Every link names its period
    (`messages.plan_signup_url`), so a label can never offer one term while its URL bills another.

    🛑 RAIL-AGNOSTIC BY CONSTRUCTION, and that is the point rather than a nicety: a new rail costs
    a row and never a second copy of the ladder — measured: `GROWTH-TG-STARS-DEMAND-PROBE-W1`
    added its whole surface as the single ⭐ row, changing no label, no URL and no branch. The old
    single-SKU builders were DELETED rather than left beside this one for the same reason: two
    builders is how two surfaces end up disagreeing about what we sell.

    🛑 NO FIGURE IS TYPED HERE. Every label renders through `_usd` from the `ladder` argument,
    which `quota.resolve_ladder` derives from the server's published ladder with pinned per-field
    fallbacks that SERVE. Move a price — or the lead — in `plans.ts` and every button follows
    within one drain cycle, with no bot deploy.

    `above_tier` is the caller's EFFECTIVE tier (`quota.QuotaState.effective_tier.tier`) or None:

        None                 -> both plans (a free or unlinked chat)
        'starter'            -> Pro only — never sell someone the plan they have
        'pro' | 'enterprise' -> None. There is no self-serve rung above Pro, and a button that
                                leads nowhere is worse than no button; the CALLER sends text
                                only, and `messages.plan_picker_text` returns the ratified
                                top-of-ladder sentence for exactly these two values.

    PURE — no DB, no network, no clock (this module's contract; see the header). The caller
    resolves the ladder and passes it in.
    """
    if above_tier in ("pro", "enterprise"):
        return None
    # (plan, label, monthly price, 6-month total) — Starter first, and absent for a Starter.
    plans: list[tuple[SignupPlan, str, float, float]] = [
        ("pro", "Pro", ladder.pro_price_usd, ladder.pro_price_usd_6month)
    ]
    if above_tier != "starter":
        plans.insert(
            0,
            ("starter", "Starter", ladder.starter_price_usd, ladder.starter_price_usd_6month),
        )
    rows: list[list[InlineKeyboardButton]]
    if ladder.lead_interval == "month":
        rows = [
            [
                _sku_button(plan, "month", _monthly_label(label, monthly), campaign, source),
                _sku_button(
                    plan, "6month", f"{label} · {_usd(six_month)}/6mo", campaign, source
                ),
            ]
            for plan, label, monthly, six_month in plans
        ]
    else:
        rows = [
            [
                _sku_button(
                    plan,
                    "6month",
                    f"{label} · {_PREPAY_TERM_MONTHS} months · {_usd(six_month)}"
                    f" ({_usd(six_month / _PREPAY_TERM_MONTHS)}/mo)",
                    campaign,
                    source,
                )
            ]
            for plan, label, _monthly, six_month in plans
        ]
        rows.append(_pay_monthly_row(campaign))
    rows.append(_stars_interest_row(campaign))
    return InlineKeyboardMarkup(rows)


def plan_picker_monthly_kb(
    ladder: Ladder,
    campaign: str,
    source: str | None = None,
    *,
    above_tier: str | None = None,
) -> InlineKeyboardMarkup | None:
    """The picker `Pay monthly instead` swaps in — PRICING-PREPAID-FIRST-BOT-W1.

    One month button per row, each `interval=month`, then the ⭐ row, unchanged and last::

        [ Starter · $9.99/mo ]
        [ Pro · $49/mo ]
        [ ⭐ Pay with Stars ]

    It does not read `ladder.lead_interval`: a tap on an older message must still get the monthly
    picker after the lead flips. `above_tier` and `None` behave exactly as in `plan_picker_kb`.
    PURE, like everything in this module.
    """
    if above_tier in ("pro", "enterprise"):
        return None
    rows = [
        [_sku_button("pro", "month", _monthly_label("Pro", ladder.pro_price_usd), campaign, source)]
    ]
    if above_tier != "starter":
        rows.insert(0, [_sku_button(
            "starter", "month", _monthly_label("Starter", ladder.starter_price_usd),
            campaign, source,
        )])
    rows.append(_stars_interest_row(campaign))
    return InlineKeyboardMarkup(rows)


def _is_picker_row(row: tuple[InlineKeyboardButton, ...]) -> bool:
    """A row the plan picker renders: a checkout URL, the `Pay monthly instead` swap or the ⭐ row."""
    for b in row:
        if b.url is not None and b.url.startswith(f"{SIGNUP_BASE}?"):
            return True
        data = b.callback_data if isinstance(b.callback_data, str) else ""
        if any(data == cb or data.startswith(f"{cb}:") for cb in (PAY_MONTHLY_CB, STARS_INTEREST_CB)):
            return True
    return False


def swap_in_picker(
    current: InlineKeyboardMarkup | None, picker: InlineKeyboardMarkup | None
) -> InlineKeyboardMarkup | None:
    """The tapped message's keyboard with its plan-picker rows replaced by `picker`.

    Every row that is NOT the picker's stays where it was — the 🔑 Sign In row `with_signin_row`
    puts above /help's picker is the live case — and `picker` takes the place of the first picker
    row. `current` None (a message we cannot read) yields `picker` alone; a None result means the
    message ends with no keyboard at all, the same "no buttons" `plan_picker_kb` returns at the top
    of the ladder. PURE.
    """
    rows: list[list[InlineKeyboardButton]] = []
    placed = False
    for row in current.inline_keyboard if current is not None else ():
        if not _is_picker_row(row):
            rows.append(list(row))
        elif not placed:
            rows.extend(list(r) for r in (picker.inline_keyboard if picker is not None else ()))
            placed = True
    if not placed and picker is not None:
        rows.extend(list(r) for r in picker.inline_keyboard)
    return InlineKeyboardMarkup(rows) if rows else None


#: TG-SIGNIN-W1 — the 🔑 Sign In button. A CALLBACK in the menu namespace, never a URL: the tap
#: opens the paste-your-key prompt (`signin.send_prompt`) inside this chat.
SIGNIN_BUTTON_LABEL: Final = "🔑 Sign In"
SIGNIN_CALLBACK: Final = "mnu:signin"
#: B8's button: opens the PRIVATE chat with the bot, straight into the sign-in prompt
#: (`/start signin`). A key must never be typed where other people can read it.
OPEN_PRIVATE_CHAT_LABEL: Final = "Open private chat"
SIGNIN_PRIVATE_DEEP_LINK: Final = "https://t.me/algovaultofficialbot?start=signin"


def signin_button() -> InlineKeyboardButton:
    """The ONE 🔑 Sign In button — the menu and /help both render this, never a copy of it."""
    return InlineKeyboardButton(SIGNIN_BUTTON_LABEL, callback_data=SIGNIN_CALLBACK)


def with_signin_row(markup: InlineKeyboardMarkup | None) -> InlineKeyboardMarkup:
    """/help's keyboard: the 🔑 Sign In row above whatever the plan picker returned.

    The picker is passed in UNCHANGED, so its rows (and the ⭐ probe row it keeps last) are exactly
    what every other money surface shows. `None` — the top of the ladder, where the picker offers
    nothing — still leaves the sign-in row, because a subscriber on any plan may need to sign a
    chat in.
    """
    rows: list[list[InlineKeyboardButton]] = [[signin_button()]]
    if markup is not None:
        rows.extend(list(row) for row in markup.inline_keyboard)
    return InlineKeyboardMarkup(rows)


def open_private_chat_kb() -> InlineKeyboardMarkup:
    """B8's one button — the private chat, opened on the sign-in prompt."""
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton(OPEN_PRIVATE_CHAT_LABEL, url=SIGNIN_PRIVATE_DEEP_LINK)]]
    )


# ── TG-CHECK-W1 — `/check` in a group points to the private chat ─────────────────────────────
#: `/start check` — what the group pointer's button opens: the private chat, on `/check`'s coin
#: buttons. `handlers.parse_start_payload("check")` returns no acquisition source, so the link
#: writes none.
CHECK_START_PAYLOAD: Final = "check"
CHECK_PRIVATE_DEEP_LINK: Final = f"https://t.me/algovaultofficialbot?start={CHECK_START_PAYLOAD}"


def check_private_chat_kb() -> InlineKeyboardMarkup:
    """The group pointer's one button: the sign-in pointer's label, opening `/check` instead."""
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton(OPEN_PRIVATE_CHAT_LABEL, url=CHECK_PRIVATE_DEEP_LINK)]]
    )


# ── TG-STOP-PAUSE-W1 — the ▶️ Resume button on both `/stop` replies ──────────────────────
#: Its own `pause:` namespace, routed by `RESUME_PATTERN` in `handlers.register_handlers`.
RESUME_CALLBACK: Final = "pause:resume"
RESUME_PATTERN: Final = rf"^{RESUME_CALLBACK}$"


def resume_kb() -> InlineKeyboardMarkup:
    """The one ▶️ Resume button. Tapping it resumes the chat it was sent in."""
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton(RESUME_BUTTON_LABEL, callback_data=RESUME_CALLBACK)]]
    )


def main_menu_kb(*, signin: bool = True) -> InlineKeyboardMarkup:
    """The /start BotFather-style menu. Watch/Scan → wizards; others → existing handlers.

    GROWTH-TG-PLAN-PICKER-W1 R4: ⬆️ Upgrade is now a CALLBACK (`mnu:upgrade`), not a URL button.
    A URL button can carry one destination, so it could only ever advertise one SKU; the callback
    opens the four-SKU picker INSIDE Telegram, where the user compares prices before leaving.

    That also retires this builder's `source` parameter. It existed solely to thread `utm_medium`
    into the one URL built here; the picker's URLs are now built at the CALLBACK, which is where
    the chat_id — and therefore the acquisition source — is actually available. Threading it into
    a static menu was carrying a per-user value through a builder that has no user.

    TG-SIGNIN-W1: 🔑 Sign In sits beside ⬆️ Upgrade. `/start` passes `signin=False` for a chat that
    is already signed in; every other caller keeps the default."""
    last_row = [InlineKeyboardButton("⬆️ Upgrade", callback_data="mnu:upgrade")]
    if signin:
        last_row.append(signin_button())
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📈 Watch", callback_data="mnu:watch"),
         InlineKeyboardButton("🔍 Scan", callback_data="mnu:scan")],
        [InlineKeyboardButton("📡 Regime", callback_data="mnu:regime"),
         InlineKeyboardButton("🎯 Call", callback_data="mnu:call"),
         InlineKeyboardButton("💰 Funding", callback_data="mnu:funding")],
        [InlineKeyboardButton("📋 My list", callback_data="mnu:list"),
         InlineKeyboardButton("❓ Help", callback_data="mnu:help")],
        last_row,
    ])


def coin_grid_kb(coins: list[str], prefix: str = "wz", *, back: bool = False) -> InlineKeyboardMarkup:
    """Quick-pick shortlist (caller passes the curated WATCH_QUICKPICKS) + 🔤 Type ticker."""
    btns = [InlineKeyboardButton(c, callback_data=f"{prefix}:coin:{c}") for c in coins]
    rows = _rows(btns, 3)
    rows.append([InlineKeyboardButton("🔤 Type ticker", callback_data=f"{prefix}:type")])
    rows.append(_nav_row(prefix, back=back))
    return InlineKeyboardMarkup(rows)


def tf_grid_kb(prefix: str = "wz", *, push_only: bool = False) -> InlineKeyboardMarkup:
    """Timeframe grid, in parity with the typed path it mirrors. Shared by both wizards.

    `push_only=True` drops the timeframes that cannot be SCHEDULED (validators.PUSH_TIMEFRAMES)
    — used by the watch wizard, which only ever creates push alerts. It defaults to False
    because the scan wizard is entered by BOTH `/scan` (a one-shot answer, where every
    timeframe is valid) and `/scanwatch`; offering the full grid there and letting the
    scanwatch commit path explain the refusal is preferable to hiding a timeframe that the
    /scan half of the same wizard genuinely supports.
    """
    tfs = PUSH_WIZARD_TIMEFRAMES if push_only else WIZARD_TIMEFRAMES
    btns = [InlineKeyboardButton(tf, callback_data=f"{prefix}:tf:{tf}") for tf in tfs]
    rows = _rows(btns, 4)
    rows.append(_nav_row(prefix))
    return InlineKeyboardMarkup(rows)


def exchange_grid_kb(prefix: str = "wz") -> InlineKeyboardMarkup:
    """Exchange grid — the live 5. Shared by both wizards."""
    btns = [
        InlineKeyboardButton(e, callback_data=f"{prefix}:ex:{e}")  # uppercase, matches the typed convention
        for e in EXCHANGE_DISPLAY
    ]
    rows = _rows(btns, 3)
    rows.append(_nav_row(prefix))
    return InlineKeyboardMarkup(rows)


def mode_kb(prefix: str = "wz") -> InlineKeyboardMarkup:
    """Alert-type grid — calls / regime / both (the {regime,calls,both} SoT)."""
    btns = [
        InlineKeyboardButton(_MODE_LABELS[m], callback_data=f"{prefix}:mode:{m}")
        for m in ("calls", "regime", "both")
    ]
    rows = _rows(btns, 3)
    rows.append(_nav_row(prefix))
    return InlineKeyboardMarkup(rows)


def confirm_followup_kb() -> InlineKeyboardMarkup:
    """Shown under a subscription confirmation card — keep the user in the loop."""
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("➕ Add another", callback_data="mnu:watch"),
        InlineKeyboardButton("📋 My list", callback_data="mnu:list"),
    ]])


# ── Scan wizard (C3) — kind picker + top-N grid ──
def scan_kind_kb() -> InlineKeyboardMarkup:
    """One-shot scan vs a standing (recurring) scan digest."""
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("⚡ One-shot scan", callback_data="scn:kind:oneshot")],
        [InlineKeyboardButton("🔔 Standing digest", callback_data="scn:kind:standing")],
        [InlineKeyboardButton("✖️ Cancel", callback_data="scn:cancel")],
    ])


def topn_grid_kb(prefix: str = "scn") -> InlineKeyboardMarkup:
    """How many top perps (by OI) to scan."""
    btns = [InlineKeyboardButton(f"Top {n}", callback_data=f"{prefix}:n:{n}") for n in (5, 10, 20)]
    return InlineKeyboardMarkup([btns, _nav_row(prefix)])
