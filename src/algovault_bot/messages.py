"""User-facing message strings.

D3-A: every CTA URL points at canonical ``api.algovault.com/signup`` (NOT
``algovault.com/signup`` — that surface 404s; verified live 2026-05-08). The PLAN rides as a
query parameter: text CTAs use ``signup_url`` (starter/month), and the plan picker's buttons use
``plan_signup_url`` with the SKU the user tapped (GROWTH-TG-PLAN-PICKER-W1 R3).

The welcome-message constants exposed here are byte-stable: the C1
verification gate fixtures grep against the literal lines.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final, Literal

if TYPE_CHECKING:  # pragma: no cover — types only, never a runtime import
    # `quota` imports THIS module, so importing `Ladder` at runtime would close the cycle.
    # `from __future__ import annotations` makes every annotation below a string, so the
    # TYPE_CHECKING-only form is complete: mypy sees the real type, Python never imports it.
    from .quota import Ladder

from .batch import DEFAULT_TOP_N, TF_ORDER
# `plan_ladder` is a pure-data LEAF that imports nothing from the package — see its docstring.
# `quota` imports THIS module, so the pinned ladder cannot be read from there; a default argument
# is evaluated at `def` time, which also rules out a deferred import inside the function body.
from .plan_ladder import STARTER_PRICE_6MONTH_USD, BillingInterval
# `plan_ladder` imports nothing local, so this cannot cycle — same edge `referral.py` uses to
# reach `lang`.
# TG-REGIME-15M-W1 (C6): the served regime set. `regime_timeframes` imports only `capabilities` and
# `validators`, neither of which imports this module, so this cannot cycle either.
from .regime_timeframes import regime_timeframes


#: The signup path, WITHOUT a plan. GROWTH-TG-PLAN-PICKER-W1 R3 moved `?plan=starter` out of this
#: constant and into `plan_signup_url`, because the bot now offers four SKUs and the plan is an
#: ARGUMENT, not part of the address. A bare `/signup` renders the web plan picker (200) — correct
#: for a human, wrong for a button, because it loses per-button attribution. Every bot button
#: therefore carries `plan` (and `interval`) itself.
#: GROWTH-TG-NOTICE-COMPOSER-AND-WALL-CADENCE-W1-V2 CH1 R3 — the scheme is PART OF THE ADDRESS.
#: It was absent, so every text CTA emitted a scheme-less domain and Telegram auto-linked it as
#: `http://`; the operator's own tap on the downgrade notice did not work. The BUTTON URLs were
#: already correct only because `keyboards.py` concatenated `"https://" +` at two sites — a
#: scheme living in the keyboard builder rather than in the address. Both halves move here.
#: Measured: the emitted BUTTON url is byte-identical before and after, so no historical
#: `signup_attribution` row, `deriveChannel` slug or REVENUE-TRUTH-W1 join moves.
SIGNUP_BASE: Final = "https://api.algovault.com/signup"

#: The SKUs the bot can send a buyer to. `enterprise` is deliberately absent: it has no self-serve
#: Stripe Price, so a button for it would 4xx a paying prospect.
SignupPlan = Literal["starter", "pro"]
#: The billing terms `src/index.ts` accepts — `plan_ladder.BillingInterval`, the ONE definition the
#: ladder mirror also validates against. Every bot paid link names its term, month included
#: (PRICING-PREPAID-FIRST-BOT-W1; see `plan_signup_url`).
SignupInterval = BillingInterval


def plan_signup_url(
    plan: SignupPlan,
    interval: SignupInterval,
    campaign: str,
    source: str | None = None,
) -> str:
    """THE composer for every bot-side signup URL. GROWTH-TG-PLAN-PICKER-W1 R3.

    Shape, and the PARAMETER ORDER is part of the contract::

        api.algovault.com/signup?plan=<plan>&interval=<interval>&utm_source=tg_bot
                                &utm_campaign=<campaign>[&utm_medium=<source>]

    🛑 EVERY LINK NAMES ITS PERIOD, `month` INCLUDED (PRICING-PREPAID-FIRST-BOT-W1). Until that
    wave `interval=month` emitted nothing and the month links rode `src/index.ts`'s implicit
    default (`req.query.interval === '6month' ? '6month' : 'month'`). That default bills the same
    term, so the explicit form changes no checkout — it makes the link state what its label offers,
    the rule signal-MCP's own `paid-links.ts` `paidCheckoutHref` already follows. The bytes of the
    month URLs move by exactly `&interval=month`; R0 measured (grep, signal-MCP origin/main
    b6ea6a3e) that every consumer reads this URL by PARAMETER — `/signup` reads `req.query.*`,
    `signup_attribution` stores the utm values by name, `deriveChannel` keys on `utm_source` —
    and none on its bytes.

    Three ORTHOGONAL dimensions ride this URL and must never be collapsed:

        plan + interval -> WHICH SKU the buyer chose      (this wave)
        utm_campaign    -> WHICH in-bot CTA converted
        utm_medium      -> HOW the user found the bot

    ``utm_source`` stays ``tg_bot`` FOREVER. signal-MCP's ``deriveChannel``
    (src/lib/subscriber-attribution.ts) keys the channel slug off it, so re-slugging would orphan
    every historical row and break REVENUE-TRUTH-W1's join. Add; never re-slug.
    """
    url = f"{SIGNUP_BASE}?plan={plan}&interval={interval}"
    url = f"{url}&utm_source=tg_bot&utm_campaign={campaign}"
    if source:
        url = f"{url}&utm_medium={source}"
    return url


def signup_url(campaign: str, source: str | None = None) -> str:
    """The starter/month projection of `plan_signup_url`. Used for every TEXT CTA.

    🛑 A PROJECTION, NOT A SECOND COMPOSER. It exists so the ~13 call sites that send a buyer to
    the default SKU in prose keep reading the way they always did, and so `tests/
    test_signup_url_source.py`'s byte assertion — the one that guards ~400 historical
    `signup_attribution` rows against a silent re-slug — pins the one composer's output.
    PRICING-PREPAID-FIRST-BOT-W1 moved that pin by exactly `&interval=month`, and nothing else.

    GROWTH-TG-CHANNEL-ACQUISITION-W1 (CH2): ``source`` is the subscriber's first-touch acquisition
    channel (db.get_acquisition_source), carried as ``utm_medium``. It is already read by
    signal-MCP (index.ts) and persisted to ``signup_attribution.utm_medium``, which was verified
    NULL on all 396 live rows at that wave — so it needed ZERO change in that repo.

    ``source=None`` (every pre-CH1 subscriber, and anyone who arrived untagged) emits the URL
    BYTE-IDENTICALLY to before that wave. Absence is absence: no empty parameter, no
    ``utm_medium=none``.
    """
    return plan_signup_url("starter", "month", campaign, source)


# ── the plan picker's copy (GROWTH-TG-PLAN-PICKER-W1 R3) ─────────────────────────────────────
#
# Ratified copy, dispatched as the wave's §Copy block. T2 voice: short sentences, action-verb
# lead, the `alerts` unit (the Telegram-bot carve-out — this bot meters a DELIVERED ALERT, the API
# meters a returned verdict), no HOLD claim, and NO urgency or scarcity framing on either prepay
# price. brand-facts.md: Starter $39.90/6mo is standing copy; Pro $129/6mo is limited-time by
# owner intent but NO end date exists, so the bot states the price and nothing else.
#
# 🛑 EVERY FIGURE IS INTERPOLATED FROM THE LADDER ARGUMENT. Not one is typed here — that is the
# whole point of R1 + R2, and gate legs L4/L4b/L5 exist to keep it that way.

#: The top-of-ladder sentence. ONE derivation, shared by the plan wall (`quota.
#: build_plan_refusal_text`) and the picker: a Pro subscriber must not be told two different
#: things by two surfaces answering the same question. Ratified 2026-08-17
#: (PRICING-BOT-DELIVERY-METERING-W1 CH5d) and live since.
TOP_SELF_SERVE_EN: Final = (
    "You are on the top self-serve plan — reply here and we will size the next step with you."
)
TOP_SELF_SERVE_ID: Final = (
    "Anda sudah di paket mandiri tertinggi — balas di sini dan kami bantu langkah berikutnya."
)
TOP_SELF_SERVE_ZH: Final = "您已使用最高自助套餐——请回复，我们将为您安排后续方案。"


#: The ⭐ demand probe's toast. GROWTH-TG-STARS-DEMAND-PROBE-W1, ratified §Copy.
#:
#: Telegram caps a callback answer at 200 characters and shows it for a few seconds over the
#: chat — so it must be true, complete and finished in one read. Two sentences, ≤20 words each:
#: the first is HONEST about what does not exist yet (a probe that implies a live rail is a lie
#: that converts), the second names what works TODAY so the tap is not a dead end, and it
#: promises a message on this surface rather than an email nobody gave us.
STARS_INTEREST_TOAST: Final = (
    "Noted — Stars checkout isn't live yet. "
    "Card checkout works today; we'll message you here when Stars is ready."
)


def plan_picker_text(ladder: Ladder, *, above_tier: str | None = None) -> str:
    """The message body the plan picker's keyboard hangs under.

    `above_tier` is the caller's EFFECTIVE tier (`quota.QuotaState.effective_tier.tier`, the single
    derivation every tier label in this bot projects from), or None for a free/unlinked chat:

        None        -> the full ladder, both rungs, four buttons
        'starter'   -> "move up to Pro": the Pro line only, two buttons
        'pro' | 'enterprise' -> the top-of-ladder sentence, NO buttons

    Pairs with `keyboards.plan_picker_kb`, which takes the same argument and returns None on
    exactly the branch that renders no buttons here. The two are kept in step by
    `tests/test_plan_picker.py` rather than by this comment.

    Plain text, no parse_mode — every caller sends it that way, so the domain auto-links and a
    stray `<` in a future edit cannot break the send.
    """
    if above_tier in ("pro", "enterprise"):
        return TOP_SELF_SERVE_EN
    pro_line = (
        f"Pro · {ladder.pro_monthly_calls:,} alerts/mo · {ladder.pro_daily_calls:,}/day"
    )
    if above_tier == "starter":
        return (
            "⬆️ Move up to Pro\n"
            "\n"
            f"{pro_line}\n"
            "\n"
            "Same key works in this bot and in the API. Card checkout via Stripe."
        )
    return (
        "⬆️ Upgrade — pick a plan\n"
        "\n"
        f"Starter · {ladder.starter_monthly_calls:,} alerts/mo · {ladder.starter_daily_calls:,}/day\n"
        f"{pro_line}\n"
        "\n"
        "Same key works in this bot and in the API. Card checkout via Stripe."
    )


# TG-COPY-DEFAULTS-VENUES-W1 (R1): plain-language onboarding, PLAIN TEXT (no HTML tags;
# handle_start sends without parse_mode so the plain domain auto-links). The clickable
# Upgrade CTA moved to /help (byte-identical URL); /start is link-light by design.
def _usd(amount: float) -> str:
    """`$9.99` / `$49` / `$39.90` — a price as it renders in copy.

    Mirrors signal-MCP's `plans.ts::planPriceLabel` so the same number renders identically on both
    sides of the estate: a WHOLE number gets no decimals, and everything else gets EXACTLY two.
    GROWTH-TG-QUOTA-PARITY-W1 CH3b-2.

    🛑 DO NOT "TIDY" A TRAILING ZERO AWAY. This function used to end
    `.rstrip("0").rstrip(".")`, which is NOT what `planPriceLabel` does — that helper is
    `Number.isInteger(p) ? p : p.toFixed(2)` and never strips. The divergence was invisible for as
    long as every price the bot rendered happened to have a non-zero cent (`$9.99`, `$49`), and it
    surfaced the moment GROWTH-TG-PLAN-PICKER-W1 R2 fed it the six-month total: the ratified brand
    figure `$39.90` came out as `$39.9`. `planPrepayPriceLabel(starter, 6)` returns `"$39.90"`,
    measured, and brand-facts.md carries `$39.90/6mo` as standing copy — so the bug was here, in
    the mirror, not in the number. Every previously-rendered value is byte-identical either way.
    """
    return f"${amount:.2f}" if amount % 1 else f"${int(amount)}"


def daily_cap_is_material(monthly_total: int, daily_total: int) -> bool:
    """Whether the free tier's per-day clause belongs in the copy — ONE predicate for every site.

    GROWTH-TG-FREE-ALLOWANCE-W1, ruling R-2. A daily cap at or above the monthly allowance can
    never be the wall that stops anyone on that ladder, so "100 a month, up to 100 a day" reads as
    a second limit that does not exist. When it is material the clause renders exactly as before;
    when it is not, it is dropped — omitted, never denied (`brand-facts.md`: per-day phrasing is
    REQUIRED only where the cap is material).

    Ladder-level by ruling: a referral bonus or a window opened under a higher allowance can still
    make the daily cap bind for ONE chat, and the unchanged daily-wall notice is what tells that
    chat. Every `{daily_total}` copy site — `welcome_message`, `help_message`,
    `notices.compose_downgrade` — projects from this one call.
    """
    return daily_total < monthly_total


def welcome_message(
    monthly_total: int,
    daily_total: int,
    starter_price_usd: float,
    starter_monthly_calls: int,
    starter_price_usd_6month: float = STARTER_PRICE_6MONTH_USD,
) -> str:
    """GROWTH-TG-QUOTA-PARITY-W1 CH3a — a FUNCTION, because a constant cannot interpolate.

    Every figure below arrives from the caller's `QuotaState`, which projects the ladder mirror.
    It was a module-level `Final` holding the allowance as a literal, bound to `quota.py` by
    nothing at all — which is precisely the defect this wave exists to retire. Gate leg L5 now
    makes the literal form unwritable, so this cannot regress quietly.

    GROWTH-TG-PLAN-PICKER-W1 R2 added the six-month total, which CH3a had to leave hand-typed
    because `/api/plans/public` carried no prepay field. It is DEFAULTED so every pre-existing
    caller and fixture emits a BYTE-IDENTICAL string with no edit — the default is the very
    constant `quota` would have served on the fallback path.

    GROWTH-TG-FREE-ALLOWANCE-W1: the two allowance sentences state the daily cap only where
    `daily_cap_is_material`; otherwise they render the ratified §Copy A form. The material form
    is byte-identical to before.
    """
    material = daily_cap_is_material(monthly_total, daily_total)
    allowance = (
        f"You get {monthly_total} free alerts a month, up to {daily_total} a day. "
        if material
        else f"You get {monthly_total} free alerts a month. "
    )
    free_line = (
        f"Free: {monthly_total} alerts/month, {daily_total}/day. "
        if material
        else f"Free: {monthly_total} alerts/month. "
    )
    return (
    "👋 Welcome to AlgoVault, the brain layer for AI trading agents.\n"
    "\n"
    "I watch the markets for you and message you the moment something changes.\n"
    "\n"
    f"{allowance}"
    "Each alert I send uses one. Silent HOLDs are always free.\n"
    "\n"
    "Two kinds of alerts:\n"
    "📊 Regime: the market's mood flips (trending, ranging, or wild)\n"
    "📈 Trade call: a clear BUY or SELL\n"
    "\n"
    "You choose what to watch: 900+ markets (crypto, gold, stocks, pre-IPO) across 12 exchanges, on any timeframe from 1m to 1d.\n"
    "\n"
    "Start here:\n"
    "🔔 Watch a coin → /watch BTC 4h\n"
    "🔍 Scan the top movers → /scan\n"
    "📈 Get one call now → /call ETH 1h\n"
    f"{WELCOME_CHECK_LINE}\n"
    "\n"
    "New here? Just type /watch and I'll start you on BTC 1h (Binance).\n"
    "\n"
    "📋 See your picks → /list\n"
    "❓ Every command → /help\n"
    "✅ Live, on-chain-verified results → https://algovault.com/track-record\n"
    "\n"
    # The x402 clause is gone from this body: a human in Telegram cannot pay per call with
    # x402, so it was an API noun on a consumer surface. The rail itself is untouched and is
    # still named where it IS actionable — `alert_image.py`'s "X402 Plan" card label and
    # `quota.PAID_TIERS`. (V2 CH1 R3 / architect ruling Q14(i).)
    f"{free_line}Want more? Starter is "
    f"{_usd(starter_price_usd)}/mo or {_usd(starter_price_usd_6month)}/6mo for "
    f"{starter_monthly_calls:,} API calls/mo."
    )


# TG-COPY-DEFAULTS-VENUES-W1 (R2): plain-language full guide, PLAIN TEXT (sent without
# parse_mode by _help, so <coin>/<timeframe> render literally). Upgrade URL byte-identical
# via signup_url('help_message'). 12 venues listed.
def help_message(monthly_total: int, daily_total: int) -> str:
    """GROWTH-TG-QUOTA-PARITY-W1 CH3a — see `welcome_message` for why this stopped being a
    constant. GROWTH-TG-FREE-ALLOWANCE-W1: the free-tier sentence states the daily cap only where
    `daily_cap_is_material` (§Copy B otherwise; the material form is byte-identical)."""
    free_tier = (
        f"Free tier: {monthly_total} alerts a month, up to {daily_total} a day. "
        if daily_cap_is_material(monthly_total, daily_total)
        else f"Free tier: {monthly_total} alerts a month. "
    )
    # TG-REGIME-15M-W1 (C6): /regime's timeframes render from the served set, never typed.
    regime_tfs = "/".join(regime_timeframes())
    return (
    "📖 AlgoVault — full command guide\n"
    "\n"
    "I send you alerts when the market changes. You pick the coins, timeframes, and alert type.\n"
    "New here? Every command works on its own — just type /watch, /scan, or /call and I'll use a smart default.\n"
    "\n"
    "Every command uses three simple parts:\n"
    "• Coin — BTC, ETH, SOL … or a stock like XAU, TSLA, QQQ\n"
    "• Timeframe — 1m 3m 5m 15m 30m 1h 2h 4h 8h 12h 1d\n"
    "• Exchange — optional, default Binance\n"
    "   HL · Binance · Bybit · OKX · Bitget · Aster · BingX · Gate · HTX · KuCoin · MEXC · Phemex\n"
    "\n"
    "━━ Get alerts ━━\n"
    "🔔 /watch <coin> <timeframe> [exchange] [regime|calls|both]\n"
    "Recurring alerts for a coin. Default alert type: calls.\n"
    "   /watch                      → BTC 1h on Binance (calls)\n"
    "   /watch BTC 4h               → BUY/SELL alerts, BTC 4h\n"
    "   /watch ETH 15m Bybit regime → mood-change alerts, ETH 15m on Bybit\n"
    "\n"
    "🔍 /scan [lens] [how many] [timeframe] [exchange]\n"
    "One-time ranking of the top coins with a live BUY/SELL.\n"
    "   /scan                       → top 20 by open interest, Binance, 15m\n"
    "\n"
    "🔁 /scanwatch [lens] [how many] [timeframe] [exchange]\n"
    "The scan on repeat — I re-check on your chosen timeframe and message only new BUY/SELL calls.\n"
    "   /scanwatch                  → top 20 by open interest, Binance, 15m (re-checked every 15m)\n"
    "\n"
    "Scan lenses (how to rank the top coins):\n"
    "   oi: most open interest (default)\n"
    "   volume: most traded (vol)\n"
    "   gainers: biggest 24h winners (gain)\n"
    "   losers: biggest 24h losers (lose)\n"
    "   movers: biggest moves either way (move)\n"
    "   funding_positive: crowded longs (pfr)\n"
    "   funding_negative: crowded shorts (nfr)\n"
    "   volatility: most volatile (atr)\n"
    "   oi_change: fastest-rising open interest (oid)\n"
    "\n"
    "━━ Check right now ━━\n"
    f"{HELP_CHECK_LINE}\n"
    "📈 /call <coin> <timeframe> [exchange]     one BUY/SELL/HOLD call (default BTC 1h Binance)\n"
    f"📊 /regime <coin> <timeframe> [exchange]   the market's mood, {regime_tfs} (default BTC 1h Binance)\n"
    "💰 /funding [how many]                     biggest funding gaps across exchanges (default top 5)\n"
    "\n"
    "━━ Manage ━━\n"
    "📋 /list                          your watchlist\n"
    "✂️ /unwatch                       tap a watch to remove it\n"
    "🧹 /unwatchall                    clear everything\n"
    "🔕 /unscanwatch                   tap a scan digest to stop it\n"
    "🧹 /unscanwatchall                stop every scan digest\n"
    f"{HELP_STOP_LINE}\n"
    "🎁 /referral                      invite friends, earn rewards\n"
    "\n"
    "Power moves:\n"
    "   /watch BTC all            every timeframe for BTC\n"
    "   /watch BTC,ETH,SOL 15m    three coins at once\n"
    "   /unwatch BTC all          remove every BTC watch\n"
    "\n"
    f"{free_tier}"
    "Regime and BUY/SELL alerts each use one. Silent HOLDs are free.\n"
    "Informational analytics, not financial advice.\n"
    # TG-SCANWATCH-TF-CADENCE-W1 (B): CTA lead-in → the inline Upgrade button renders below
    # (attached as reply_markup by _help); the raw signup URL line is gone.
    f"Need more than {monthly_total} alerts a month?"
    )


# `cap_reached_message` DELETED — V2 CH1 R3, architect ruling Q2.
#
# There is no per-user watchlist cap. `bb103cd` removed it ("bulk-capable /watch + /unwatch +
# /unwatchall, uncapped"); `handle_watch`'s own docstring says "The cap is GONE"; and
# `PER_USER_WATCHLIST_CAP` survives ONLY as the `/list` paging threshold, which is why it stays
# in `db.py`. This function had ZERO callers and hand-typed its own `50` beside that constant, so
# it was simultaneously dead copy, a second source of truth for a number, and — had it ever been
# sent — an offer of "unlimited tracking" to users who already have it.


def watch_added_message(coin: str, timeframe: str, exchange: str, alert_type: str) -> str:
    types = {
        "regime": "regime only",
        "calls": "trade calls only",
        "both": "regime + calls",
    }
    return f"✅ Watching {coin} {timeframe} on {exchange} ({types[alert_type]})."


# TG-BUTTON-UX-W1 — the single persistent subscription-confirmation card. ONE
# renderer projected by the typed /watch + /scanwatch paths AND the Watch + Scan
# wizards (single-derivation). Plain text (no HTML special chars) so it renders
# identically via sendMessage and edit_message_text regardless of parse_mode.
# Used ONLY for RECURRING subscribes (/watch, /scanwatch) — never one-shot /scan,
# /call (their verdict IS the result). `lang` is reserved for forward-compat
# (the watch/scan surface is English today, matching watch_added_message).
_CONFIRM_MODE_LABELS: Final[dict[str, str]] = {
    "regime": "Regime",
    "calls": "Trade calls",
    "both": "Regime + Calls",
}


def format_subscription_confirmation(
    kind: str,
    *,
    coin: str | None = None,
    top_n: int | None = None,
    tf: str,
    exchange: str,
    mode: str | None = None,
    cadence: str | None = None,
    monthly_total: int,
    lang: str = "en",
) -> str:
    """Persistent confirmation card for a recurring subscribe. `kind` ∈ {watch, scanwatch}."""
    exch = exchange  # uppercase (BINANCE/HL/OKX…) — matches the typed convention
    if kind == "watch":
        mode_label = _CONFIRM_MODE_LABELS.get(mode or "calls", "Trade calls")
        return (
            "✅ You're now watching\n"
            f"{coin} · {tf} · {exch} · {mode_label}\n"
            f"📊 Regime + 📈 BUY/SELL alerts both count toward your {monthly_total}/mo\n"
            "Manage: /list · /unwatch"
        )
    if kind == "scanwatch":
        # TG-SCANWATCH-TF-CADENCE-W1: cadence == the timeframe; content-deduped to new calls.
        return (
            f"✅ Standing scan: top {top_n} · {tf} · {exch}\n"
            f"🔁 I'll re-check every {tf} and message only NEW BUY/SELL — repeats + HOLD rounds stay silent + free.\n"
            f"📈 Actionable digests count toward your {monthly_total} alerts/mo. "
            "Manage: /list · /unscanwatch"
        )
    raise ValueError(f"unknown subscription kind: {kind!r}")


def watch_removed_message(coin: str, timeframe: str, exchange: str) -> str:
    return f"🗑️ No longer watching {coin} {timeframe} on {exchange}."


def watch_not_found_message(coin: str, timeframe: str, exchange: str) -> str:
    return f"That entry isn't on your watchlist: {coin} {timeframe} on {exchange}."


def list_empty_message() -> str:
    return (
        "Your watchlist is empty.\n"
        "Try `/watch BTC 4h` to start tracking. /help for the full command list."
    )


def list_message(rows: list[dict[str, str]], cap: int = 50) -> str:
    type_glyph = {"regime": "📊", "calls": "📈", "both": "📊📈"}
    lines = ["Your watchlist:"]
    for r in rows:
        glyph = type_glyph.get(r["alert_type"], "")
        # OPS-TRADE-CALL-CLUSTER-W1 CH4 — `nudge` field optional (handlers.py
        # populates from coverage_nudge.format_nudge_short); empty string for
        # backward-compatible call sites that don't pass a nudge.
        nudge = r.get("nudge", "")
        lines.append(
            f"  {glyph} {r['coin']} {r['timeframe']} on {r['exchange']}  ({r['alert_type']}){nudge}"
        )
    # TG-BATCH-WATCHLIST-W1: cap removed — footer is a plain count (no "/50").
    n = len(rows)
    lines.append(f"\n{n} watch{'es' if n != 1 else ''}.")
    return "\n".join(lines)


def list_summary_message(rows: list[dict[str, str]]) -> str:
    """TG-BATCH-WATCHLIST-W1: bounded grouped summary for large watchlists
    (used when a user has more than the per-page threshold). Aggregates by
    timeframe + exchange so the message length stays bounded regardless of
    how many coins are watched (a per-row dump of thousands is unusable)."""
    n = len(rows)
    coins = {r["coin"] for r in rows}
    by_tf: dict[str, int] = {}
    by_exch: dict[str, int] = {}
    for r in rows:
        by_tf[r["timeframe"]] = by_tf.get(r["timeframe"], 0) + 1
        by_exch[r["exchange"]] = by_exch.get(r["exchange"], 0) + 1
    # TF in canonical ascending order; exchanges by count desc.
    tf_lines = [
        f"  {tf}: {by_tf[tf]}" for tf in TF_ORDER if tf in by_tf
    ]
    exch_lines = [
        f"  {x}: {c}" for x, c in sorted(by_exch.items(), key=lambda kv: kv[1], reverse=True)
    ]
    lines = [
        f"📋 Your watchlist — {n} watches "
        f"({len(coins)} coins, {len(by_tf)} timeframes, {len(by_exch)} exchanges).",
        "",
        "By timeframe:",
        *tf_lines,
        "",
        "By exchange:",
        *exch_lines,
        "",
        "Too many to list one-by-one. Trim with /unwatch <COIN> all, "
        "/unwatch all <TF>, or /unwatchall.",
    ]
    return "\n".join(lines)


# ── TG-BATCH-WATCHLIST-W1 — batch add / nudge / bulk-remove copy ──

# Inline-keyboard button labels (T2 plain voice; honest to the byAsset.count
# "most-active" ranking — NOT "most-liquid", which would imply an AUM source).
def batch_btn_add_all(n: int) -> str:
    return f"✅ Add all {n}"


def batch_btn_top_n(n: int) -> str:
    return f"Top {n} most-active"


BATCH_BTN_CANCEL: Final = "Cancel"
UNWATCHALL_BTN_YES: Final = "Yes, clear all"
UNWATCHALL_BTN_CANCEL: Final = "Cancel"


def batch_watch_added_message(
    n_combos: int, n_coins: int, n_tfs: int, n_exch: int, alert_type: str
) -> str:
    types = {"regime": "regime only", "calls": "trade calls only", "both": "regime + calls"}
    return (
        f"✅ Watching {n_combos} combos: "
        f"{n_coins} coins × {n_tfs} TFs × {n_exch} exchanges ({types[alert_type]})."
    )


def batch_confirm_message(
    n_combos: int, n_coins: int, n_tfs: int, n_exch: int, monthly_total: int
) -> str:
    return (
        f"⚠️ That's {n_combos} combos ({n_coins} coins × {n_tfs} TFs × {n_exch} exchanges) "
        f"→ expect a lot of alerts and your {monthly_total} free alerts/month can go fast. "
        f"Add all, or start with the Top {DEFAULT_TOP_N} most-active?"
    )


def batch_cancelled_message() -> str:
    return "Cancelled — nothing added."


def batch_expired_message() -> str:
    return "That request expired. Re-run your /watch command."


def batch_unwatch_message(removed: int) -> str:
    if removed <= 0:
        return "Nothing matched — that isn't on your watchlist."
    return f"🗑️ Removed {removed} watch{'es' if removed != 1 else ''}."


def unwatchall_confirm_message(n: int) -> str:
    return f"Remove all {n} watch{'es' if n != 1 else ''}? This can't be undone."


def unwatchall_empty_message() -> str:
    return "Your watchlist is already empty."


def unwatchall_done_message(n: int) -> str:
    return f"🗑️ Cleared your watchlist — removed {n} watch{'es' if n != 1 else ''}."


# ── TG-UNWATCH-BUTTONS-W1 — tap-to-remove pickers + /unscanwatchall copy ──

PICKER_BTN_PREV: Final = "◀ Prev"
PICKER_BTN_NEXT: Final = "Next ▶"
UNSCANWATCHALL_BTN_YES: Final = "Yes, stop all"
UNSCANWATCHALL_BTN_CANCEL: Final = "Cancel"


def _page_suffix(page: int, n_pages: int) -> str:
    return f" Page {page + 1}/{n_pages}." if n_pages > 1 else ""


def unwatch_picker_message(n: int, page: int, n_pages: int) -> str:
    return (
        f"✂️ Tap a watch to remove it — {n} on your list.{_page_suffix(page, n_pages)}\n"
        "Or /unwatchall to clear everything."
    )


def unwatch_picker_empty_message() -> str:
    return "Your watchlist is empty — nothing to remove. Start one with /watch BTC 4h."


def watch_already_removed_message() -> str:
    return "That watch was already removed."


def unscanwatch_picker_message(n: int, page: int, n_pages: int) -> str:
    return (
        f"🔕 Tap a scan digest to stop it — {n} active.{_page_suffix(page, n_pages)}\n"
        "Or /unscanwatchall to stop them all."
    )


def unscanwatch_picker_empty_message() -> str:
    return "You have no scan digests — nothing to stop. Start one with /scanwatch."


def scan_watch_removed_message(top_n: int, timeframe: str, exchange: str, lens: str) -> str:
    return f"🗑️ Stopped scan digest — top {top_n} · {exchange} · {timeframe} · {lens}."


def scan_watch_already_removed_message() -> str:
    return "That scan digest was already stopped."


def unscanwatchall_confirm_message(n: int) -> str:
    return f"Stop all {n} scan digest{'s' if n != 1 else ''}? This can't be undone."


def unscanwatchall_done_message(n: int) -> str:
    return f"🗑️ Stopped all scan digests — removed {n}."


def removal_cancelled_message() -> str:
    return "Cancelled — nothing removed."


def usage_watch_message() -> str:
    return (
        # TG-COPY-DEFAULTS-VENUES-W1 (R3): fires only on UNPARSEABLE /watch — bare
        # /watch now runs the BTC 1h Binance calls default (handle_watch), not this.
        "🤔 I couldn't read that watch.\n"
        "\n"
        "Format: /watch <coin> <timeframe> [exchange] [regime|calls|both]\n"
        "Exchange and alert type are optional. Defaults: Binance, calls.\n"
        "\n"
        "Try:\n"
        "   /watch BTC 4h\n"
        "   /watch ETH 1h Bybit regime\n"
        "\n"
        "Tip: just type /watch for BTC 1h on Binance.\n"
        "❓ Full guide → /help"
    )


def usage_unwatch_message() -> str:
    return (
        "Send /unwatch on its own to tap a watch off your list.\n"
        "Or type: /unwatch <COIN> <TF> [EXCH]   (TF/EXCH can be \"all\")\n"
        "Example: /unwatch BTC 4h"
    )


def scan_error_message(arg: str) -> str:
    # TG-COPY-DEFAULTS-VENUES-W1 (R4): fires only on an UNPARSEABLE /scan token; {arg} is
    # the offending token (bare /scan runs the oi/20/15m/Binance default, not this).
    return (
        f"🤔 I didn't recognize \"{arg}\" in that scan.\n"
        "\n"
        "Format: /scan [lens] [how many] [timeframe] [exchange]\n"
        "Everything is optional. Default: top 20 by open interest, Binance, 15m.\n"
        "\n"
        "Try:\n"
        "   /scan            top 20 by open interest\n"
        "   /scan nfr 20     20 most-crowded shorts\n"
        "   /scan gain 1h    top 24h gainers, 1h\n"
        "\n"
        "Lenses: oi, volume, gainers, losers, movers, funding_positive, funding_negative, volatility, oi_change\n"
        "Want specific coins? Use /watch — scan ranks the whole market.\n"
        "❓ Full guide → /help"
    )


def symbol_unknown_message(coin: str, exchange: str) -> str:
    """Reply when /watch tried to add a symbol the upstream doesn't recognize.

    BOT-WATCH-VALIDATE-W1 (2026-05-17): preflight `get_trade_call` returned a
    clean null-call/null-price response — the upstream silently doesn't know
    the symbol. Tell the user before the watch lands in the DB and starts
    swallowing 1m ticks for days with zero alerts.
    """
    return (
        f"❌ '{coin}' isn't recognized by AlgoVault on {exchange}.\n"
        "\n"
        "TradFi symbols (Binance / Bybit / OKX / Bitget):\n"
        "  • GOLD or XAU — gold\n"
        "  • SP500 — S&P 500\n"
        "  • TSLA, NVDA, MSTR, AAPL — US stocks\n"
        "Crypto: use uppercase tickers (BTC, ETH, SOL, DOGE, etc.).\n"
        "\n"
        "Use /help for the full command reference."
    )


# ── BOT-W2 link confirmation messages ──────────────────────────


# PRICING-BOT-DELIVERY-METERING-W1 CH6a — `_TIER_QUOTA` is DELETED.
#
# It hard-typed a per-tier allowance dict that the server's ladder had long since moved past, so
# it had been wrong for every linked subscriber from the day it drifted — and `_quota_str`
# rendered a bare "no ceiling" word for any tier absent from that dict, which included `x402`
# (a member of PAID_TIERS), so an x402 subscriber was told they had no cap.
#
# The figures are deliberately NOT restated here, not even as history: gate leg L4b fails a
# ladder-shaped run of numbers in a comment, and it caught this very block on its first run. A
# comment that restates a ladder is a ladder that goes stale with nothing able to notice. The
# live values live in signal-MCP's `src/lib/plans.ts` and reach the bot only via the mirror.
#
# The bot no longer states a plan allowance it has not been told. Figures come from the server
# mirror; when there is no mirror the clause is OMITTED rather than guessed. Gate leg L4 makes a
# replacement dict unwritable.


# ── TG-SIGNIN-W1 — 🔑 Sign In (§Copy B, verbatim; approved by Mr.1 2026-11-15) ───────────────
#
# Every sign-in confirmation — a pasted key, the `/start auth_` deep link, and (TG-SIGNIN-W1-R2) the
# one-tap sign-in from the after-payment page's Open Telegram button — renders through the
# functions below and ONE quota line. The plan figures in that line come from the server's plan
# mirror (`db.update_plan_mirror`), never from this module: it states only what it was handed.

#: B1 — the `/signin` command description (the `/` menu and Menu button).
SIGNIN_COMMAND_DESCRIPTION: Final = "🔑 Sign in with your API key"
#: B2's first line. `signin.prompt_reply_key` recognises a reply to the prompt by it.
SIGNIN_PROMPT_FIRST_LINE: Final = "🔑 Paste your AlgoVault API key (it starts with av_live_)."
#: B2 — sent with a ForceReply, so the user's next message is a reply to this one.
SIGNIN_PROMPT: Final = (
    f"{SIGNIN_PROMPT_FIRST_LINE}\n"
    "It's in your welcome email, or at https://api.algovault.com/account"
)
#: B7 — a free key needs no sign-in: the chat already has the free allowance.
SIGNIN_FREE_KEY: Final = (
    "That's a free key — no sign-in needed. This chat already has its free allowance.\n"
    "Upgrade any time: /upgrade"
)
#: B8 — a key, or the prompt, in a group. Sent with `keyboards.open_private_chat_kb`.
SIGNIN_PRIVATE_ONLY: Final = "🔒 For your security, sign in in a private chat with me."
#: B9 — the per-chat attempt limit (`signin.FailureLimiter`).
SIGNIN_TOO_MANY_ATTEMPTS: Final = "Too many attempts. Try again in an hour."


def quota_line(used: int, total: int | None, reset: str) -> str:
    """The live quota line under every sign-in confirmation (§Copy `quota_line`).

    `used` / `total` are the PLAN mirror's figures, which the caller has just refreshed from the
    server; `reset` is `quota.reset_sentence("plan", …)`, the one reset derivation. `total is None`
    is a plan with no ceiling: the line then states what was used and nothing else — it never
    claims "unlimited", because the bot has not been told that.
    """
    if total is None:
        return f"📊 Quota: {used:,} calls used"
    return f"📊 Quota: {used:,} / {total:,} calls · {reset}"


def quota_line_unread(total: int) -> str:
    """The quota line when the plan read failed: the plan's size from the LADDER mirror.

    A key in its first minute can read as unknown (the server finds it through Stripe search),
    so a failed read is expected right after a purchase. What the plan holds is still true then;
    how much of it is used is not known, so no usage is stated.
    """
    return f"📊 Quota: {total:,} calls / 30 days"


def _with_quota(head: str, quota: str | None) -> str:
    """B3/B10's two lines. A missing quota line (no figure the bot can state) drops the line —
    it is never guessed."""
    return f"{head}\n{quota}" if quota else head


def link_first_time_message(tier: str, quota: str | None) -> str:
    """B3 — the first sign-in of this chat."""
    return _with_quota(f"✅ Signed in — {tier.capitalize()} plan", quota)


def link_tier_changed_message(prev_tier: str | None, new_tier: str, quota: str | None) -> str:
    """B3 — a re-sign-in with a key on a different plan."""
    prev = (prev_tier or "free").capitalize()
    return _with_quota(f"✅ Plan updated: {prev} → {new_tier.capitalize()}", quota)


def link_already_linked_message(tier: str, quota: str | None) -> str:
    """B3 — the same plan, signed in again."""
    return _with_quota(f"✅ Already signed in — {tier.capitalize()} plan", quota)


def link_signed_in_message(tier: str, email_masked: str, quota: str | None) -> str:
    """B10 — a chat signed in by the one-time token on the after-payment page (TG-SIGNIN-W1-R2).

    `email_masked` is the route's own masking of the buyer's email (`maskEmail`), shown so the
    buyer can see whose plan this chat now draws on."""
    return _with_quota(f"✅ You're signed in — {tier.capitalize()} plan ({email_masked})", quota)


def link_invalid_key_message() -> str:
    """B6 — shown ONLY on a DETERMINED negative: the server told us there is no active
    subscription behind this key. OPS-BOT-LINKED-TIER-REFRESH-W1 CH1: it used to be shown
    for "we could not check" too, which is why the retry message below exists.

    TG-SIGNIN-W1: the second line is there because a key in its first minute can read as
    unknown — the server finds it through Stripe search, which lags a fresh write."""
    return (
        "❌ Key not recognized. Check it and try again.\n"
        "Just subscribed? Your key can take a minute to activate."
    )


# `link_downgraded_message` DELETED — V2 CH2 R7c, architect ruling Q8.
#
# It was the LAST `signup_url(...)` literal in this package, and retiring it is what empties
# `DIRECT_TAGS` and finishes the class "a money CTA is a scheme-less URL in prose". Its copy,
# ratified 2026-08-21 and re-ratified by this wave's dispatch, now lives in
# `notices.compose_downgrade`, where the body and the button are composed together — the split
# between them is what let this exact message ship a broken-looking link.
#
# Two live composers for one notice would be the duplication `notices.py` exists to retire, so
# this is a MOVE, not a fork. `tests/test_link_lifecycle.py` follows it.
def link_could_not_verify_message() -> str:
    """OPS-BOT-LINKED-TIER-REFRESH-W1 CH1 — the INDETERMINATE reply.

    Assigns no blame to the customer's key, because at this point we have not
    established anything about it, and states plainly that nothing changed. One
    action, no signup link: sending a paying customer to the signup page implies
    their subscription is the problem, which is the very claim we cannot make.
    """
    return (
        "⏳ We couldn't verify your subscription just now — that's on our side, "
        "not your key.\n"
        "Nothing has changed here. Please tap the link again in a few minutes."
    )


# ── TG-STOP-PAUSE-W1 — `/stop` pauses every message the bot sends on its own ───────────────
#
# Copy approved by Mr.1 2026-12-20 (vault `Prompt/ARC-TG-CHECK-copy-T2.md`, "P1 Ok"). Byte-exact:
# `tests/test_stop_pause.py` pins every string below. Replies to the chat's own commands still
# come while paused; only pushes are refused, at `outbound.py`.

#: The `/` menu and Menu-button description (`handlers.CURATED_COMMANDS`).
STOP_COMMAND_DESCRIPTION: Final = "Pause my messages (your watches stay)"
#: The reply to `/stop` from a running chat. Sent with `keyboards.resume_kb`.
STOP_PAUSED: Final = (
    "⏸️ Paused. I won't message you on my own — no alerts, scan digests or notices — until you "
    "resume. Your watches are kept.\n"
    "\n"
    "Tap Resume or send /start to turn messages back on."
)
#: The reply to `/stop` from a chat that is already paused. Sent with `keyboards.resume_kb`.
STOP_ALREADY_PAUSED: Final = (
    "You're already paused. Tap Resume or send /start to turn messages back on."
)
#: After the Resume button, or a bare `/start` from a paused chat (instead of the welcome).
#: A stale Resume tap answers this too.
RESUMED: Final = "▶️ Resumed. Your alerts are back on.\n📋 See your picks → /list"
#: The one button on both `/stop` replies.
RESUME_BUTTON_LABEL: Final = "▶️ Resume"
#: The `/help` line, under `━━ Manage ━━`.
HELP_STOP_LINE: Final = "⏸️ /stop    pause my messages (your watches stay) · /start resumes"


# ── TG-CHECK-W1 — `/check`, the pre-trade check ──────────────────────────────────────────────
#
# Copy approved by Mr.1 2026-12-20 (vault `Prompt/ARC-TG-CHECK-copy-T3.md`, v3, P3 with his
# `Others` amendment). Byte-exact: `tests/test_check.py` pins every string below. Venue names and
# rule sentences are never typed here — they are the tool's own words, passed through.

#: The `/` menu and Menu-button description, private chats only (`handlers.PRIVATE_COMMANDS`).
CHECK_COMMAND_DESCRIPTION: Final = "Check a trade before you place it: GO, CAUTION or WAIT"
#: The `/help` line, the first under `━━ Check right now ━━`.
HELP_CHECK_LINE: Final = (
    "✅ /check BTC long                 GO, CAUTION or WAIT before you trade (or send /check and tap)"
)
#: The `/start` welcome line, in "Start here:" after the `/call` line.
WELCOME_CHECK_LINE: Final = "✅ Check a trade first → /check BTC long"
#: `/check` with no coin. Sent with the coin buttons.
CHECK_WHICH_COIN: Final = "✅ Which coin? Tap one, or type /check DOGE long"
#: The two side buttons.
CHECK_LONG_BUTTON: Final = "🟢 Long"
CHECK_SHORT_BUTTON: Final = "🔴 Short"
#: The answer's buttons that are words, not values.
CHECK_NO_LEVERAGE_BUTTON: Final = "No leverage"
CHECK_OTHERS_BUTTON: Final = "Others"
CHECK_ALL_NUMBERS_BUTTON: Final = "📋 All the numbers"
#: Appended to the button whose value is in use.
CHECK_IN_USE_MARK: Final = " ✓"
#: Mr.1's prompts, verbatim, each sent with a ForceReply so the user's next message answers it.
CHECK_FILL_SIZE: Final = "Fill $..."
CHECK_FILL_LEVERAGE: Final = "Fill ..x"
CHECK_FILL_STOP: Final = "Fill Stop .. %"
#: The answer when no rule failed (a GO).
CHECK_NO_RULE_FAILED: Final = "No rule failed."
#: A check that failed or ran out of time. It uses no alert.
CHECK_FAILED: Final = "⌛ I couldn't finish that check. Try again in a minute."
#: `/check` in a group. Sent with `keyboards.check_private_chat_kb`.
CHECK_PRIVATE_ONLY: Final = "🔒 I answer /check in a private chat with me."
#: The first words of each decision's headline.
CHECK_DECISION_HEAD: Final[dict[str, str]] = {
    "GO": "✅ GO",
    "CAUTION": "⚠️ CAUTION",
    "WAIT": "🛑 WAIT",
}


def _trim(value: float, places: int) -> str:
    """A number to at most `places` decimals, with no trailing zeros: 10.15 → 10.2, 12.0 → 12."""
    text = f"{value:.{places}f}"
    return text.rstrip("0").rstrip(".") if "." in text else text


def check_usd_order(amount: float) -> str:
    """An order size: `$1,000` · `$2,500` · `$1,234.50`."""
    return f"${amount:,.2f}" if amount % 1 else f"${int(amount):,}"


def check_usd_cost(amount: float) -> str:
    """A cost in dollars and cents: `$1.03` · `$1,234.56`."""
    return f"${amount:,.2f}"


def check_leverage(leverage: float) -> str:
    """`5x` · `12.5x`."""
    return f"{_trim(leverage, 2)}x"


def check_stop(stop_pct: float) -> str:
    """The stop button: `Stop 1%` · `Stop 1.5%`."""
    return f"Stop {_trim(stop_pct, 2)}%"


def check_unknown_coin(coin: str) -> str:
    """A coin the tool does not list. Sent with the coin buttons."""
    return f"I couldn't find {coin}. Which coin?"


def check_which_side(coin: str) -> str:
    """After the coin. Sent with the side buttons."""
    return f"{coin}: long or short?"


def check_checking(coin: str, side: str) -> str:
    """Shown while it checks, then edited into the answer."""
    return f"⏳ Checking {coin} {side}…"


def check_headline(
    decision: str,
    coin: str,
    side: str,
    size_usd: float,
    leverage: float | None,
    stop_pct: float | None,
    hold_hours: float | None,
) -> str:
    """`✅ GO — BTC long, $1,000 order, 8h hold` — exactly what was checked.

    A leverage or a stop the user chose shows after the order, in its button's words (`10x`,
    `stop 2%`), so the first line always says what the answer is for."""
    parts = [f"{coin} {side}", f"{check_usd_order(size_usd)} order"]
    if leverage is not None:
        parts.append(check_leverage(leverage))
    if stop_pct is not None:
        parts.append(f"stop {_trim(stop_pct, 2)}%")
    if hold_hours is not None:
        parts.append(f"{_trim(hold_hours, 2)}h hold")
    return f"{CHECK_DECISION_HEAD[decision]} — " + ", ".join(parts)


def check_failed_line(detail: str) -> str:
    """One failed rule, in the tool's words."""
    return f"✗ {detail}"


def check_rule_line(result: str, detail: str) -> str:
    """`📋 All the numbers`: a rule as ✓ (pass), ✗ (fail) or · (not checked), in the tool's words."""
    mark = {"pass": "✓", "fail": "✗"}.get(result, "·")
    return f"{mark} {detail}"


#: `📋 All the numbers`: the liquidation rule the tool could not check. Its own sentence names an API
#: field (`stopPct`), so the bot says it in its own words (copy v3 §8, v1's text).
CHECK_LIQ_UNCHECKED: Final = "· Liquidation before your stop: add leverage and a stop to check it."
#: Venue names as v1 writes them. Any other venue is spelled as the tool spells it.
CHECK_VENUE_NAMES: Final[dict[str, str]] = {
    "OKX": "OKX", "BINANCE": "Binance", "BYBIT": "Bybit", "BITGET": "Bitget",
}


def check_venue_name(exchange: str) -> str:
    return CHECK_VENUE_NAMES.get(exchange, exchange)


def check_cheapest(exchange: str, cost_usd: float, cost_bps: float) -> str:
    """`💸 Cheapest: OKX, $1.03 in fees and funding (10.3 bps)` — the tool's `best_venue`."""
    return (
        f"💸 Cheapest: {check_venue_name(exchange)}, {check_usd_cost(cost_usd)} in fees and funding "
        f"({_trim(cost_bps, 1)} bps)"
    )


def check_venue_costs(costs: list[tuple[str, float]], hold_hours: float) -> str:
    """`📋 All the numbers`, one line, cheapest first as given:
    `OKX $1.03 · Binance $1.07 · Bybit $1.16 · Bitget $1.26 (fees + funding over 8h)`."""
    venues = " · ".join(f"{check_venue_name(ex)} {check_usd_cost(usd)}" for ex, usd in costs)
    return f"{venues} (fees + funding over {_trim(hold_hours, 2)}h)"


def check_break_even_detail(accuracy_pct: float, hold_hours: float, move_pct: float) -> str:
    """`📋 All the numbers`: `Break-even accuracy 55.0% · expected move over 8h 1.00%`."""
    return (
        f"Break-even accuracy {accuracy_pct:.1f}% · expected move over "
        f"{_trim(hold_hours, 2)}h {move_pct:.2f}%"
    )


def check_break_even(accuracy_pct: float) -> str:
    """`🎯 To break even, be right 55% of the time`."""
    from decimal import ROUND_HALF_UP, Decimal

    whole = Decimal(str(accuracy_pct)).quantize(Decimal(1), rounding=ROUND_HALF_UP)
    return f"🎯 To break even, be right {whole}% of the time"


def check_funding(hold_hours: float, value_bps: float, limit_bps: float) -> str:
    """`💰 Funding over 8h: 0.32 bps (limit 10)`."""
    return (
        f"💰 Funding over {_trim(hold_hours, 2)}h: {_trim(value_bps, 2)} bps "
        f"(limit {_trim(limit_bps, 2)})"
    )


def check_regime(timeframe: str, label: str, confidence: float) -> str:
    """`📊 4h regime: RANGING (confidence 30)`."""
    return f"📊 {timeframe} regime: {label} (confidence {_trim(confidence, 0)})"
