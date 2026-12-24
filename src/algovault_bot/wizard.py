"""TG-BUTTON-UX-W1 / C2 (+C3) — guided tap-to-subscribe wizards (ConversationHandler).

INPUT COLLECTOR only: the terminal step calls the SAME subscribe fn the typed
command calls (passed in — no forked persist / quota logic). Per-user state lives
in ``context.user_data`` (single-process polling bot). ``per_message=False`` — the
conversation mixes callback-button grids with a ForceReply "type ticker" message,
and ``per_message=True`` would warn "not every handler is tracked" on that mix.

Dependency-injected (no import of handlers.py → no module cycle): the builder takes
the typed handler + the existing commit fn + the live coin sources, so the wizard
reuses the exact same business logic the typed `/watch` path runs.
"""
from __future__ import annotations

import warnings
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from telegram import ForceReply, Message, Update
from telegram.ext import (
    BaseHandler,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)
from telegram.warnings import PTBUserWarning

from . import check, coin_names, keyboards, messages
from .notices import MoneyNotice
from .reply import send_reply
from .validators import ValidationError, normalize_coin

# Watch wizard states.
W_COIN, W_TF, W_EXCHANGE, W_MODE = range(4)
_UD = "wz_watch"  # context.user_data key for the in-flight pick
POPULAR_N = 9  # coins in the shortlist grid (3×3)

# Scan wizard states (separate ConversationHandler → independent state space).
S_KIND, S_TOPN, S_TF, S_EXCHANGE = range(4)
_SUD = "wz_scan"


@dataclass(frozen=True)
class WatchAsk:
    """TG-FORGIVING-W1 (rule 5): a typed /watch missing its coin or its timeframe. ``text`` is
    the prompt; ``spec`` is the typed line, opaque here, handed back to ``finish_watch`` with
    the tapped coin or timeframe so the typed path commits it (typed or default exchange/type)."""

    text: str
    spec: object
    needs_coin: bool
    needs_timeframe: bool


#: (update, ctx, spec, tapped coin, tapped timeframe) → commits and shows the card.
FinishWatch = Callable[
    [Update, ContextTypes.DEFAULT_TYPE, object, "str | None", "str | None"], Awaitable[None]
]
_ASK = "ask"  # the in-flight pick's key for a WatchAsk


def build_watch_conversation(
    db: Any,
    *,
    typed_watch: Callable[[Update, ContextTypes.DEFAULT_TYPE], Awaitable[WatchAsk | None]],
    commit_watch: Callable[[int, str, str, str, str], str],
    get_popular_coins: Callable[[], list[str]],
    get_universe: Callable[[], list[str]],
    finish_watch: FinishWatch | None = None,
) -> ConversationHandler:
    """Watch wizard: COIN → TF → EXCHANGE → MODE → (commit + card).

    TG-FORGIVING-W1 (rule 5): a typed /watch missing its coin or its timeframe enters here too —
    ``typed_watch`` returns a ``WatchAsk``; the wizard asks for what is missing with its own
    prompt and grid, and the tap that completes the line goes to ``finish_watch``."""

    def _pick(ctx: ContextTypes.DEFAULT_TYPE) -> dict[str, Any]:
        if ctx.user_data is None:  # pragma: no cover - PTB always provides it under polling
            return {}
        return ctx.user_data.setdefault(_UD, {})

    def _shown(ctx: ContextTypes.DEFAULT_TYPE) -> str:
        return coin_names.show_typed(str(_pick(ctx).get("coin")))

    async def _send_coin_grid(send: Callable[..., Awaitable[Any]]) -> int:
        coins = get_popular_coins() or list(keyboards.FALLBACK_POPULAR_COINS)
        await send(messages.WATCH_COIN_PROMPT, reply_markup=keyboards.coin_grid_kb(coins, "wz"))
        return W_COIN

    def _ask(ctx: ContextTypes.DEFAULT_TYPE) -> WatchAsk | None:
        ask = _pick(ctx).get(_ASK)
        return ask if isinstance(ask, WatchAsk) and finish_watch is not None else None

    async def _entry_command(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
        # TG-COPY-DEFAULTS-VENUES-W1: the bare TYPED /watch now runs the default
        # (handle_watch defaults to BTC 1h Binance calls) instead of launching the wizard
        # — always delegate. The button path (mnu:watch → _entry_menu) STILL opens the wizard.
        # TG-FORGIVING-W1 (rule 5): a typed line missing its coin or timeframe comes back as
        # a WatchAsk — ask for the missing part here, then finish the typed line.
        if update.message is None:
            return ConversationHandler.END
        _pick(ctx).clear()
        ask = await typed_watch(update, ctx)
        if ask is None or finish_watch is None:
            return ConversationHandler.END
        _pick(ctx)[_ASK] = ask
        if ask.needs_coin:
            coins = get_popular_coins() or list(keyboards.FALLBACK_POPULAR_COINS)
            await update.message.reply_text(
                ask.text, reply_markup=keyboards.coin_grid_kb(coins, "wz")
            )
            return W_COIN
        await update.message.reply_text(
            ask.text, reply_markup=keyboards.tf_grid_kb("wz", push_only=True)
        )
        return W_TF

    async def _coin_given(update: Update, ctx: ContextTypes.DEFAULT_TYPE, coin: str) -> int | None:
        """A typed line that still needs its coin: the coin completes it, unless the timeframe
        is missing too (then the timeframe grid follows, as in the wizard). None = no ask."""
        ask = _ask(ctx)
        if ask is None:
            return None
        if ask.needs_timeframe:
            _pick(ctx)[_ASK] = WatchAsk(ask.text, ask.spec, needs_coin=False, needs_timeframe=True)
            return None
        assert finish_watch is not None
        await finish_watch(update, ctx, ask.spec, coin, None)
        _pick(ctx).clear()
        return ConversationHandler.END

    async def _entry_menu(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
        q = update.callback_query
        if q is None or q.message is None:
            return ConversationHandler.END
        await q.answer()
        _pick(ctx).clear()
        return await _send_coin_grid(q.edit_message_text)

    async def _pick_coin(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
        q = update.callback_query
        if q is None or q.data is None:
            return W_COIN
        await q.answer()
        # a grid sent before the names came holds an old text; a button names no exchange
        _pick(ctx)["coin"] = coin_names.name(q.data.split(":", 2)[2])
        if (done := await _coin_given(update, ctx, _pick(ctx)["coin"])) is not None:
            return done
        await q.edit_message_text(
            messages.watch_tf_prompt(_shown(ctx)),
            reply_markup=keyboards.tf_grid_kb("wz", push_only=True),
        )
        return W_TF

    async def _type_ticker(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
        q = update.callback_query
        if q is None or q.message is None:
            return W_COIN
        await q.answer()
        await q.edit_message_text("🔤 Send the ticker symbol (e.g. ARB):")
        if isinstance(q.message, Message):
            await q.message.reply_text("Type a ticker:", reply_markup=ForceReply(selective=True))
        return W_COIN

    async def _got_ticker(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
        if update.message is None:
            return W_COIN
        raw = (update.message.text or "").strip()
        try:
            coin = normalize_coin(raw)
        except ValidationError as e:
            await update.message.reply_text(
                f"❌ {e}\nType a ticker:", reply_markup=ForceReply(selective=True)
            )
            return W_COIN
        # validated against the live 710+ universe; a usual name is always one of its coins
        if coin not in coin_names.names() and coin not in set(get_universe()):
            await update.message.reply_text(
                f"❌ {coin} isn't a tracked perp. Type another ticker:",
                reply_markup=ForceReply(selective=True),
            )
            return W_COIN
        _pick(ctx)["coin"] = coin
        if (done := await _coin_given(update, ctx, coin)) is not None:
            return done
        await update.message.reply_text(
            messages.watch_tf_prompt(_shown(ctx)),
            reply_markup=keyboards.tf_grid_kb("wz", push_only=True),
        )
        return W_TF

    async def _pick_tf(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
        q = update.callback_query
        if q is None or q.data is None:
            return W_TF
        await q.answer()
        _pick(ctx)["tf"] = q.data.split(":", 2)[2]
        if (ask := _ask(ctx)) is not None:
            # TG-FORGIVING-W1 (rule 5): the typed line had its exchange and type (typed or
            # default) — the timeframe completes it.
            assert finish_watch is not None
            await finish_watch(update, ctx, ask.spec, _pick(ctx).get("coin"), _pick(ctx)["tf"])
            _pick(ctx).clear()
            return ConversationHandler.END
        await q.edit_message_text(
            f"📈 {_shown(ctx)} · {_pick(ctx)['tf']} — pick an exchange:",
            reply_markup=keyboards.exchange_grid_kb("wz"),
        )
        return W_EXCHANGE

    async def _pick_exchange(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
        q = update.callback_query
        if q is None or q.data is None:
            return W_EXCHANGE
        await q.answer()
        _pick(ctx)["exchange"] = q.data.split(":", 2)[2]
        await q.edit_message_text(
            "📈 Alert type — what should I push?", reply_markup=keyboards.mode_kb("wz")
        )
        return W_MODE

    async def _pick_mode(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
        q = update.callback_query
        if q is None or q.data is None or q.from_user is None:
            return W_MODE
        await q.answer("Added ✓")
        pick = _pick(ctx)
        mode = q.data.split(":", 2)[2]
        # SAME subscribe fn as the typed path — no fork, normal quota.
        card = commit_watch(q.from_user.id, pick["coin"], pick["tf"], pick["exchange"], mode)
        await q.edit_message_text(card, reply_markup=keyboards.confirm_followup_kb())
        pick.clear()
        return ConversationHandler.END

    # ── Back (per-state) ──
    async def _back_to_coin(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
        q = update.callback_query
        if q is None:
            return W_TF
        await q.answer()
        return await _send_coin_grid(q.edit_message_text)

    async def _back_to_tf(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
        q = update.callback_query
        if q is None:
            return W_EXCHANGE
        await q.answer()
        await q.edit_message_text(
            messages.watch_tf_prompt(_shown(ctx)),
            reply_markup=keyboards.tf_grid_kb("wz", push_only=True),
        )
        return W_TF

    async def _back_to_exchange(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
        q = update.callback_query
        if q is None:
            return W_MODE
        await q.answer()
        await q.edit_message_text(
            f"📈 {_shown(ctx)} · {_pick(ctx).get('tf')} — pick an exchange:",
            reply_markup=keyboards.exchange_grid_kb("wz"),
        )
        return W_EXCHANGE

    async def _cancel(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
        q = update.callback_query
        _pick(ctx).clear()
        if q is not None:
            await q.answer()
            await q.edit_message_text("✖️ Cancelled. Send /watch to start again.")
        elif update.message is not None:
            await update.message.reply_text("✖️ Cancelled.")
        return ConversationHandler.END

    _cancel_h: BaseHandler[Update, Any, object] = CallbackQueryHandler(_cancel, pattern=r"^wz:cancel$")
    entry: list[BaseHandler[Update, Any, object]] = [
        CommandHandler("watch", _entry_command),
        CallbackQueryHandler(_entry_menu, pattern=r"^mnu:watch$"),
    ]
    states: dict[object, list[BaseHandler[Update, Any, object]]] = {
        W_COIN: [
            CallbackQueryHandler(_pick_coin, pattern=r"^wz:coin:"),
            CallbackQueryHandler(_type_ticker, pattern=r"^wz:type$"),
            # Review 1 R3: a line read as a command (rule 8) is a command here too — it runs
            # as its `/` form, never as a typed ticker.
            MessageHandler(filters.TEXT & ~filters.COMMAND & ~check.COMMAND_LIKE, _got_ticker),
            _cancel_h,
        ],
        W_TF: [
            CallbackQueryHandler(_pick_tf, pattern=r"^wz:tf:"),
            CallbackQueryHandler(_back_to_coin, pattern=r"^wz:back$"),
            _cancel_h,
        ],
        W_EXCHANGE: [
            CallbackQueryHandler(_pick_exchange, pattern=r"^wz:ex:"),
            CallbackQueryHandler(_back_to_tf, pattern=r"^wz:back$"),
            _cancel_h,
        ],
        W_MODE: [
            CallbackQueryHandler(_pick_mode, pattern=r"^wz:mode:"),
            CallbackQueryHandler(_back_to_exchange, pattern=r"^wz:back$"),
            _cancel_h,
        ],
    }
    fallbacks: list[BaseHandler[Update, Any, object]] = [_cancel_h, CommandHandler("cancel", _cancel)]
    # per_message=False is correct for this MIXED conversation (callback grids + a
    # ForceReply ticker): track per (chat, user) and edit the evolving message via the
    # callback. PTB warns "CallbackQueryHandler not tracked per message" for ANY
    # per_message setting on a mixed conversation — suppress that one known, benign warning.
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", category=PTBUserWarning)
        # allow_reentry (TG-FORGIVING-W1): a /watch typed while the wizard waits (it now asks
        # for a missing coin or timeframe) starts over instead of being swallowed.
        return ConversationHandler(
            entry_points=entry, states=states, fallbacks=fallbacks,
            per_message=False, name="watch_wizard", allow_reentry=True,
        )


def build_scan_conversation(
    db: Any,
    *,
    typed_scan: Callable[[Update, ContextTypes.DEFAULT_TYPE], Awaitable[None]],
    typed_scanwatch: Callable[[Update, ContextTypes.DEFAULT_TYPE], Awaitable[None]],
    run_scan: Callable[[int, str | None, str | None, int, str, str], str | MoneyNotice],
    commit_scanwatch: Callable[[int, str | None, str | None, int, str, str], str],
) -> ConversationHandler:
    """Scan wizard: KIND (one-shot vs standing) → TOP_N → TF → EXCHANGE → result/card.
    One-shot reuses the typed /scan (verdict IS the result — NO card); standing reuses
    the typed /scanwatch (→ confirmation card). Reuses the C2 TF/exchange grids."""

    def _pick(ctx: ContextTypes.DEFAULT_TYPE) -> dict[str, Any]:
        if ctx.user_data is None:  # pragma: no cover
            return {}
        return ctx.user_data.setdefault(_SUD, {})

    async def _send_topn(send: Callable[..., Awaitable[Any]], kind: str, ctx: ContextTypes.DEFAULT_TYPE) -> int:
        _pick(ctx)["kind"] = kind
        label = "One-shot scan" if kind == "oneshot" else "Standing digest"
        await send(f"🔍 {label} — how many top perps?", reply_markup=keyboards.topn_grid_kb("scn"))
        return S_TOPN

    async def _entry_scan(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
        # TG-COPY-DEFAULTS-VENUES-W1: bare TYPED /scan runs the default (oi 20 15m Binance);
        # mnu:scan → _entry_menu still opens the wizard.
        if update.message is None:
            return ConversationHandler.END
        await typed_scan(update, ctx)
        return ConversationHandler.END

    async def _entry_scanwatch(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
        # TG-COPY-DEFAULTS-VENUES-W1: bare TYPED /scanwatch runs the default (oi 20 15m
        # Binance, hourly); mnu:scan → _entry_menu still opens the wizard.
        if update.message is None:
            return ConversationHandler.END
        await typed_scanwatch(update, ctx)
        return ConversationHandler.END

    async def _entry_menu(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
        q = update.callback_query
        if q is None or q.message is None:
            return ConversationHandler.END
        await q.answer()
        _pick(ctx).clear()
        await q.edit_message_text(
            "🔍 Scan — one-shot, or a standing digest?", reply_markup=keyboards.scan_kind_kb()
        )
        return S_KIND

    async def _pick_kind(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
        q = update.callback_query
        if q is None or q.data is None:
            return S_KIND
        await q.answer()
        return await _send_topn(q.edit_message_text, q.data.split(":", 2)[2], ctx)

    async def _pick_topn(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
        q = update.callback_query
        if q is None or q.data is None:
            return S_TOPN
        await q.answer()
        _pick(ctx)["top_n"] = int(q.data.split(":", 2)[2])
        await q.edit_message_text("🔍 Pick a timeframe:", reply_markup=keyboards.tf_grid_kb("scn"))
        return S_TF

    async def _pick_tf(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
        q = update.callback_query
        if q is None or q.data is None:
            return S_TF
        await q.answer()
        _pick(ctx)["tf"] = q.data.split(":", 2)[2]
        await q.edit_message_text("🔍 Pick an exchange:", reply_markup=keyboards.exchange_grid_kb("scn"))
        return S_EXCHANGE

    async def _pick_exchange(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
        q = update.callback_query
        if q is None or q.data is None or q.from_user is None:
            return S_EXCHANGE
        pick = _pick(ctx)
        pick["exchange"] = q.data.split(":", 2)[2]
        u = q.from_user
        top_n, tf, exch = int(pick["top_n"]), str(pick["tf"]), str(pick["exchange"])
        if pick.get("kind") == "standing":
            await q.answer("Scheduled ✓")
            card = commit_scanwatch(u.id, u.username, u.language_code, top_n, tf, exch)
            await q.edit_message_text(card, reply_markup=keyboards.confirm_followup_kb())
        else:
            await q.answer("Scanning…")
            await q.edit_message_text("🔍 Scanning the top perps…")
            result = run_scan(u.id, u.username, u.language_code, top_n, tf, exch)
            # One-shot: the verdict IS the result — NO "subscribed" card.
            #
            # V2 CH1 R3 — `q` and NOT `q.message`: this site EDITS its own "🔍 Scanning the top
            # perps…" placeholder in place, which is the behaviour `send_reply` reproduces for a
            # CallbackQuery target. It also keeps `disable_web_page_preview=True`, which is the
            # helper's DEFAULT precisely so no call site has to remember it.
            await send_reply(q, result)
        pick.clear()
        return ConversationHandler.END

    async def _back_to_kind(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
        q = update.callback_query
        if q is None:
            return S_TOPN
        await q.answer()
        await q.edit_message_text(
            "🔍 Scan — one-shot, or a standing digest?", reply_markup=keyboards.scan_kind_kb()
        )
        return S_KIND

    async def _back_to_topn(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
        q = update.callback_query
        if q is None:
            return S_TF
        await q.answer()
        return await _send_topn(q.edit_message_text, str(_pick(ctx).get("kind", "oneshot")), ctx)

    async def _back_to_tf(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
        q = update.callback_query
        if q is None:
            return S_EXCHANGE
        await q.answer()
        await q.edit_message_text("🔍 Pick a timeframe:", reply_markup=keyboards.tf_grid_kb("scn"))
        return S_TF

    async def _cancel(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
        q = update.callback_query
        _pick(ctx).clear()
        if q is not None:
            await q.answer()
            await q.edit_message_text("✖️ Cancelled. Send /scan or /scanwatch to start again.")
        elif update.message is not None:
            await update.message.reply_text("✖️ Cancelled.")
        return ConversationHandler.END

    _cancel_h: BaseHandler[Update, Any, object] = CallbackQueryHandler(_cancel, pattern=r"^scn:cancel$")
    entry: list[BaseHandler[Update, Any, object]] = [
        CommandHandler("scan", _entry_scan),
        CommandHandler("scanwatch", _entry_scanwatch),
        CallbackQueryHandler(_entry_menu, pattern=r"^mnu:scan$"),
    ]
    states: dict[object, list[BaseHandler[Update, Any, object]]] = {
        S_KIND: [CallbackQueryHandler(_pick_kind, pattern=r"^scn:kind:"), _cancel_h],
        S_TOPN: [
            CallbackQueryHandler(_pick_topn, pattern=r"^scn:n:"),
            CallbackQueryHandler(_back_to_kind, pattern=r"^scn:back$"),
            _cancel_h,
        ],
        S_TF: [
            CallbackQueryHandler(_pick_tf, pattern=r"^scn:tf:"),
            CallbackQueryHandler(_back_to_topn, pattern=r"^scn:back$"),
            _cancel_h,
        ],
        S_EXCHANGE: [
            CallbackQueryHandler(_pick_exchange, pattern=r"^scn:ex:"),
            CallbackQueryHandler(_back_to_tf, pattern=r"^scn:back$"),
            _cancel_h,
        ],
    }
    fallbacks: list[BaseHandler[Update, Any, object]] = [_cancel_h, CommandHandler("cancel", _cancel)]
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", category=PTBUserWarning)
        return ConversationHandler(
            entry_points=entry, states=states, fallbacks=fallbacks,
            per_message=False, name="scan_wizard",
        )
