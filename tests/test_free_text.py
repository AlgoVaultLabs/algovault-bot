"""TG-FORGIVING-W1 CH3 — a line without a slash (rules 8 and 9), private chats only.

Rule 8: a line that starts with a command that takes words, then names at least one coin,
timeframe or count and no unknown word, runs through the very handler its `/` form reaches — and
clears a waiting /check value prompt as a `/` command does. Rule 9: any other private text that
no prompt reply, sign-in, Others or wizard flow takes gets the approved line, at most once per
10 minutes per chat.

Every test drives REAL PTB dispatch through the REAL registration (`register_handlers`), so the
handler order — sign-in in group -1, the /check prompt reply and the wizards before the free-text
handler in group 0 — is what is under test. Each rule carries a mutation proof.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any, Final
from unittest.mock import patch

import pytest
from telegram import CallbackQuery, Chat, Message, MessageEntity, Sticker, Update, User
from telegram.ext import ApplicationBuilder, ExtBot, MessageHandler, filters

from algovault_bot import check, handlers, messages
from algovault_bot.db import Database
from tests.test_check import LIVE_ANSWER, _Tool
from tests.test_signin import LIVE_KEY, STATE, VALID

#: Copy T5, rule 9 — the approved line, byte for byte.
COPY_T5_LINE: Final = (
    "🤔 Not sure what you mean. Try /check BTC long, /call ETH 4h or /watch SOL 1h — "
    "/help lists them all."
)
COINS: Final = frozenset({"BTC", "ETH", "SOL", "DOGE", "PEPE", "ARB"})
GROUP: Final = "group"

# The harness awaits the block=False handlers' tasks itself (the app is never started).
pytestmark = pytest.mark.filterwarnings("ignore:Tasks created via")


@pytest.fixture(autouse=True)
def _fresh(monkeypatch: pytest.MonkeyPatch) -> Any:
    check.reset_state()
    handlers._HINT_SENT.clear()
    monkeypatch.setattr(handlers, "_coin_list", lambda: COINS)
    yield
    check.reset_state()
    handlers._HINT_SENT.clear()


class _Chat:
    """One chat, driven through real dispatch. Records every message the bot sends or edits."""

    def __init__(self, db: Database, chat_id: int = 42, chat_type: str = Chat.PRIVATE,
                 app: Any = None) -> None:
        self.db, self.chat_id, self.chat_type = db, chat_id, chat_type
        if app is None:
            app = ApplicationBuilder().token("123456:TESTTOKEN").build()
            app._initialized = True
            app.bot._bot_user = User(id=7, first_name="bot", is_bot=True,
                                     username="algovaultofficialbot")
            handlers.register_handlers(app, db)
        self.app = app
        self.bot_msgs: dict[int, dict[str, Any]] = {}
        self.sent: list[dict[str, Any]] = []
        self._n = 0

    # ── the Telegram side, recorded ──
    def _bot_message(self, text: str, markup: Any = None, **kw: Any) -> Message:
        self._n += 1
        mid = 1000 + self._n
        rec = {"id": mid, "text": text, "markup": markup, "entities": kw.get("entities")}
        self.bot_msgs[mid] = rec
        self.sent.append(rec)
        msg = Message(message_id=mid, date=datetime.now(timezone.utc),
                      chat=Chat(id=self.chat_id, type=self.chat_type), text=text,
                      from_user=User(id=7, first_name="bot", is_bot=True))
        msg.set_bot(self.app.bot)
        return msg

    def _edit(self, mid: int, text: str, markup: Any) -> None:
        self.bot_msgs.setdefault(mid, {"id": mid})
        self.bot_msgs[mid].update(text=text, markup=markup)

    def _patches(self) -> list[Any]:
        chat = self

        async def reply_text(msg: Message, text: str, *a: Any, **k: Any) -> Message:
            return chat._bot_message(text, k.get("reply_markup"), entities=k.get("entities"))

        async def edit_text(msg: Message, text: str, *a: Any, **k: Any) -> Message:
            chat._edit(msg.message_id, text, k.get("reply_markup"))
            return msg

        async def q_edit(q: CallbackQuery, text: str, *a: Any, **k: Any) -> bool:
            if isinstance(q.message, Message):
                chat._edit(q.message.message_id, text, k.get("reply_markup"))
            return True

        async def bot_edit(bot: Any, text: str, chat_id: Any = None, message_id: Any = None,
                           *a: Any, **k: Any) -> bool:
            chat._edit(int(message_id), text, k.get("reply_markup"))
            return True

        async def answer(q: CallbackQuery, *a: Any, **k: Any) -> bool:
            return True

        async def delete(msg: Message, *a: Any, **k: Any) -> bool:
            return True

        return [patch.object(Message, "reply_text", reply_text),
                patch.object(Message, "edit_text", edit_text),
                patch.object(Message, "delete", delete),
                patch.object(CallbackQuery, "edit_message_text", q_edit),
                patch.object(CallbackQuery, "answer", answer),
                patch.object(ExtBot, "edit_message_text", bot_edit)]

    def _run(self, update: Update) -> None:
        async def go() -> None:
            await self.app.process_update(update)
            while rest := [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]:
                await asyncio.gather(*rest)  # the block=False handlers (/check) finish too

        ps = self._patches()
        for p in ps:
            p.start()
        try:
            asyncio.run(go())
        finally:
            for p in ps:
                p.stop()

    # ── the user side ──
    def _user_message(self, **kw: Any) -> Message:
        self._n += 1
        msg = Message(message_id=self._n, date=datetime.now(timezone.utc),
                      chat=Chat(id=self.chat_id, type=self.chat_type),
                      from_user=User(id=42, first_name="t", is_bot=False), **kw)
        msg.set_bot(self.app.bot)
        return msg

    def say(self, text: str, reply_to: dict[str, Any] | None = None) -> None:
        head = text.split(" ", 1)[0]
        entities = ((MessageEntity(type=MessageEntity.BOT_COMMAND, offset=0, length=len(head)),)
                    if text.startswith("/") else ())
        extra: dict[str, Any] = {}
        if reply_to is not None:
            extra["reply_to_message"] = Message(
                message_id=reply_to["id"], date=datetime.now(timezone.utc),
                chat=Chat(id=self.chat_id, type=self.chat_type), text=reply_to["text"],
                from_user=User(id=7, first_name="bot", is_bot=True))
        msg = self._user_message(text=text, entities=entities, **extra)
        self._run(Update(update_id=self._n, message=msg))

    def sticker(self) -> None:
        sticker = Sticker(file_id="s", file_unique_id="s", width=1, height=1, is_animated=False,
                          is_video=False, type=Sticker.REGULAR)
        self._run(Update(update_id=self._n + 1, message=self._user_message(sticker=sticker)))

    def tap(self, mid: int, label: str, row: int | None = None) -> None:
        rows = self.bot_msgs[mid]["markup"].inline_keyboard
        rows = rows if row is None else [rows[row]]
        (data,) = [b.callback_data for r in rows for b in r if b.text == label]
        self._n += 1
        source = Message(message_id=mid, date=datetime.now(timezone.utc),
                         chat=Chat(id=self.chat_id, type=self.chat_type),
                         text=self.bot_msgs[mid]["text"],
                         from_user=User(id=7, first_name="bot", is_bot=True))
        source.set_bot(self.app.bot)
        q = CallbackQuery(id=str(self._n), chat_instance="c", data=data, message=source,
                          from_user=User(id=42, first_name="t", is_bot=False))
        q.set_bot(self.app.bot)
        self._run(Update(update_id=self._n, callback_query=q))

    def texts(self) -> list[str]:
        return [m["text"] for m in self.sent]

    def hints(self) -> int:
        return sum(m["text"] == messages.FREE_TEXT_HINT for m in self.sent)


def _answer(chat: _Chat) -> int:
    """The /check answer: the message the check's buttons sit under."""
    (mid,) = [m["id"] for m in chat.bot_msgs.values() if m.get("markup") is not None]
    return int(mid)


def _tool(monkeypatch: pytest.MonkeyPatch) -> _Tool:
    tool = _Tool(LIVE_ANSWER)
    monkeypatch.setattr(check, "_mcp_factory", tool)
    return tool


# ── rule 8: a slashless line runs the command ──────────────────────────────────────────────────

def test_check_btc_long_runs_the_check(tmp_db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    tool = _tool(monkeypatch)
    chat = _Chat(tmp_db)
    chat.say("check btc long")
    assert tool.calls == [("pre_trade_check", {"coin": "BTC", "side": "long", "sizeUsd": 1000})]
    assert chat.hints() == 0


def test_watch_eth_4h_adds_the_watch(tmp_db: Database) -> None:
    chat = _Chat(tmp_db)
    chat.say("watch eth 4h")
    assert "ETH · 4h · BINANCE · Trade calls" in chat.texts()[-1]
    (row,) = tmp_db.list_watches(42)
    assert (row["coin"], row["timeframe"], row["exchange"]) == ("ETH", "4h", "BINANCE")
    assert chat.hints() == 0


def test_a_slashless_line_reaches_the_same_handler_as_its_slash_form(tmp_db: Database) -> None:
    seen: list[list[str]] = []

    def spy(db: Any, chat_id: int, u: Any, lang: Any, args: list[str]) -> str:
        seen.append(list(args))
        return "regime reply"

    with patch.object(handlers, "handle_regime", spy):
        chat = _Chat(tmp_db)
        chat.say("/regime Eth 4h")
        chat.say("Regime Eth 4h")
    assert seen == [["Eth", "4h"], ["Eth", "4h"]]
    assert chat.texts() == ["regime reply", "regime reply"]


@pytest.mark.parametrize("line", [
    "call me later", "watch this", "scan btc", "check that out", "funding is great",
    "watch out", "regime change", "unwatch everything",
])
def test_a_line_with_an_unknown_word_or_nothing_to_read_runs_nothing(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch, line: str
) -> None:
    tool = _tool(monkeypatch)
    ran: list[str] = []
    for name in ("handle_call", "handle_watch", "handle_scan", "handle_regime", "handle_funding",
                 "handle_unwatch"):
        monkeypatch.setattr(handlers, name, lambda *a, _n=name: ran.append(_n) or "x")
    chat = _Chat(tmp_db)
    chat.say(line)
    assert ran == [] and tool.calls == []
    assert chat.texts() == [messages.FREE_TEXT_HINT]


def test_mutation_proof_a_gate_that_skips_the_unknown_word_check_runs_call_me_later(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    ran: list[list[str]] = []
    monkeypatch.setattr(handlers, "handle_call", lambda db, c, u, lang, args: ran.append(args) or "x")
    monkeypatch.setattr(handlers, "read_slashless", lambda text, coins, known=(): "/" + text
                        if text.split()[0].lower() in handlers.SLASHLESS_COMMANDS else None)
    _Chat(tmp_db).say("call me later")
    assert ran == [["me", "later"]]


@pytest.mark.parametrize("line,command", [
    ("check btc long", "/check btc long"), ("watch eth 4h", "/watch eth 4h"),
    ("Watch ETH 4h", "/watch ETH 4h"), ("scan top 20", "/scan top 20"),
    ("funding 10", "/funding 10"), ("regime eth", "/regime eth"),
    ("call sol 4h", "/call sol 4h"), ("unwatch btc", "/unwatch btc"),
    ("scanwatch 4h", "/scanwatch 4h"), ("unscanwatch top 20", "/unscanwatch top 20"),
    ("watch btc please", "/watch btc please"), ("check eth short 2k 3x sl 2%",
                                                 "/check eth short 2k 3x sl 2%"),
    ("call me later", None), ("hello", None), ("watch", None), ("scan btc", None),
    ("check later", None), ("notifications off", None), ("start", None), ("watch all", None),
])
def test_the_rule_8_reading(line: str, command: str | None) -> None:
    assert handlers.read_slashless(line, COINS) == command


def test_with_no_coin_list_only_quick_or_watched_coins_count() -> None:
    assert handlers.read_slashless("watch eth 4h", None) == "/watch eth 4h"
    assert handlers.read_slashless("watch pepe 4h", None) is None
    assert handlers.read_slashless("watch pepe 4h", None, ["PEPE"]) == "/watch pepe 4h"
    assert handlers.read_slashless("call me later", None) is None


def test_a_slashless_command_clears_a_waiting_check_prompt(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    _tool(monkeypatch)
    chat = _Chat(tmp_db)
    chat.say("/check btc long")
    chat.tap(_answer(chat), "Others", row=0)
    assert chat.texts()[-1] == messages.CHECK_FILL_SIZE
    assert check._LATEST.get(42) is not None  # the size prompt waits
    chat.say("watch eth 4h")
    assert check._LATEST.get(42) is None  # cleared, as a `/` command does
    assert "ETH · 4h · BINANCE · Trade calls" in chat.texts()[-1]


def test_mutation_proof_a_forget_that_only_sees_slashes_leaves_the_prompt_waiting(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    _tool(monkeypatch)
    monkeypatch.setattr(check, "is_command",
                        lambda m: (getattr(m, "text", None) or "").startswith("/"))
    chat = _Chat(tmp_db)
    chat.say("/check btc long")
    chat.tap(_answer(chat), "Others", row=0)
    chat.say("watch eth 4h")
    assert tmp_db.count_watches(42) == 0  # the prompt ate the line


# ── the flows that keep their replies ──────────────────────────────────────────────────────────

def test_an_others_reply_reaches_the_check(tmp_db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    tool = _tool(monkeypatch)
    chat = _Chat(tmp_db)
    chat.say("/check btc long")
    chat.tap(_answer(chat), "Others", row=0)
    chat.say("2500")
    assert tool.calls[-1] == ("pre_trade_check", {"coin": "BTC", "side": "long", "sizeUsd": 2500})
    assert chat.hints() == 0


def test_a_pasted_key_reaches_sign_in(tmp_db: Database) -> None:
    chat = _Chat(tmp_db)
    with patch("algovault_bot.handlers.validate_api_key", return_value=VALID), \
         patch("algovault_bot.signin.read_state", return_value=STATE):
        chat.say(LIVE_KEY)
    assert chat.hints() == 0 and chat.sent  # sign-in answered; no hint


def test_a_typed_ticker_reaches_the_watch_wizard(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    from algovault_bot import asset_universe

    monkeypatch.setattr(asset_universe, "get_asset_universe", lambda: sorted(COINS))
    chat = _Chat(tmp_db)
    chat.say("/watch 4h")
    chat.tap(chat.sent[-1]["id"], "🔤 Type ticker")
    chat.say("arb")
    assert "ARB · 4h · BINANCE · Trade calls" in chat.texts()[-1]
    assert chat.hints() == 0


def test_mutation_proof_a_free_text_handler_in_its_own_group_answers_the_wizard_too(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    from algovault_bot import asset_universe

    monkeypatch.setattr(asset_universe, "get_asset_universe", lambda: sorted(COINS))
    chat = _Chat(tmp_db)
    (free,) = [h for h in chat.app.handlers[0]
               if isinstance(h, MessageHandler) and h.callback.__name__ == "_free_text"]
    chat.app.remove_handler(free, 0)
    chat.app.add_handler(free, 1)  # the mutant: no longer behind the wizards in group 0
    chat.say("/watch 4h")
    chat.tap(chat.sent[-1]["id"], "🔤 Type ticker")
    chat.say("arb")
    assert chat.hints() == 1


# ── private chats only; text only ──────────────────────────────────────────────────────────────

def test_a_group_chat_gets_nothing(tmp_db: Database) -> None:
    chat = _Chat(tmp_db, chat_id=-1001, chat_type=GROUP)
    chat.say("watch eth 4h")
    chat.say("hello")
    assert chat.sent == [] and tmp_db.count_watches(-1001) == 0


def test_a_sticker_gets_nothing(tmp_db: Database) -> None:
    chat = _Chat(tmp_db)
    chat.sticker()
    assert chat.sent == []


def test_mutation_proof_a_filter_without_private_answers_a_group(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(handlers, "FREE_TEXT", filters.TEXT & ~filters.COMMAND)
    chat = _Chat(tmp_db, chat_id=-1001, chat_type=GROUP)
    chat.say("hello")
    assert chat.hints() == 1


# ── rule 9: the hint line ──────────────────────────────────────────────────────────────────────

def test_the_line_is_byte_equal_to_the_copy() -> None:
    assert messages.FREE_TEXT_HINT == COPY_T5_LINE
    assert messages.FREE_TEXT_HINT.encode() == COPY_T5_LINE.encode()


def _span(text: str, entity: MessageEntity) -> str:
    raw = text.encode("utf-16-le")
    return raw[entity.offset * 2:(entity.offset + entity.length) * 2].decode("utf-16-le")


def test_hello_gets_the_line_with_exactly_its_three_examples_as_code(tmp_db: Database) -> None:
    """Review 1 R6: a sender sets only formatting entities (TDLib `inputMessageText`); Telegram
    detects `bot_command` itself, so /help goes as plain text and no BOT_COMMAND is sent."""
    chat = _Chat(tmp_db)
    chat.say("hello")
    (sent,) = chat.sent
    assert sent["text"] == COPY_T5_LINE
    spans = [(e.type, _span(sent["text"], e)) for e in sent["entities"]]
    assert spans == [
        (MessageEntity.CODE, "/check BTC long"), (MessageEntity.CODE, "/call ETH 4h"),
        (MessageEntity.CODE, "/watch SOL 1h"),
    ]


def test_mutation_proof_offsets_counted_in_code_points_miss_the_examples() -> None:
    text = messages.FREE_TEXT_HINT
    naive = [MessageEntity(type="code", offset=text.index(p), length=len(p))
             for p in messages.FREE_TEXT_HINT_CODE]
    assert [_span(text, e) for e in naive] != list(messages.FREE_TEXT_HINT_CODE)


def test_two_hints_in_ten_minutes_send_one(tmp_db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    now = [1000.0]
    monkeypatch.setattr(handlers, "_hint_clock", lambda: now[0])
    chat = _Chat(tmp_db)
    chat.say("hello")
    now[0] += 599
    chat.say("are you there?")
    assert chat.hints() == 1
    now[0] += 1
    chat.say("hello again")
    assert chat.hints() == 2


def test_the_limit_is_per_chat(tmp_db: Database) -> None:
    first = _Chat(tmp_db, chat_id=42)
    first.say("hello")
    second = _Chat(tmp_db, chat_id=43, app=first.app)
    second.say("hello")
    assert first.hints() == 1 and second.hints() == 1


def test_mutation_proof_no_limit_sends_two(tmp_db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(handlers, "_hint_due", lambda chat_id: True)
    chat = _Chat(tmp_db)
    chat.say("hello")
    chat.say("hello")
    assert chat.hints() == 2


def test_help_is_still_a_command(tmp_db: Database) -> None:
    chat = _Chat(tmp_db)
    chat.say("/help")
    assert chat.hints() == 0 and "/watch" in chat.texts()[-1]


# ── review 1 R1: the tap that completes a partial /watch commits under the chat ────────────────

@pytest.mark.parametrize("tapper_started", [False, True])
def test_a_group_watch_completed_by_a_tap_lands_in_the_group(
    tmp_db: Database, tapper_started: bool
) -> None:
    if tapper_started:
        tmp_db.upsert_subscriber(42, "t", "en")  # the tapper also has a DM with the bot
    chat = _Chat(tmp_db, chat_id=-100555, chat_type=GROUP)
    chat.say("/watch btc")
    assert chat.texts() == ["📈 BTC — pick a timeframe:"]
    chat.tap(chat.sent[-1]["id"], "4h")
    (row,) = tmp_db.list_watches(-100555)
    assert (row["coin"], row["timeframe"], row["exchange"]) == ("BTC", "4h", "BINANCE")
    assert tmp_db.count_watches(42) == 0  # nothing lands in the tapper's DM


# ── review 1 R3: a slashless line is a command to the watch wizard too ─────────────────────────

def test_a_slashless_watch_while_the_wizard_waits_adds_the_watch_and_ends_the_ask(
    tmp_db: Database
) -> None:
    chat = _Chat(tmp_db)
    chat.say("/watch 4h")  # the wizard now waits for a coin
    assert chat.texts() == [messages.WATCH_COIN_PROMPT]
    chat.say("watch eth 4h")
    assert "ETH · 4h · BINANCE · Trade calls" in chat.texts()[-1]
    assert [(r["coin"], r["timeframe"]) for r in tmp_db.list_watches(42)] == [("ETH", "4h")]
    chat.say("hello")
    assert chat.texts()[-1] == messages.FREE_TEXT_HINT


class _NeverACommand(filters.MessageFilter):
    def filter(self, message: Message) -> bool:
        return False


def test_mutation_proof_a_wizard_text_step_that_sees_only_slashes_swallows_the_line(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(check, "COMMAND_LIKE", _NeverACommand())
    chat = _Chat(tmp_db)
    chat.say("/watch 4h")
    chat.say("watch eth 4h")
    assert tmp_db.count_watches(42) == 0  # the coin step took the line as a ticker


# ── review 1 R5: one derivation of what /check reads ───────────────────────────────────────────

def test_handlers_keeps_no_copy_of_what_check_reads() -> None:
    import inspect

    assert not hasattr(handlers, "_CHECK_TIMEFRAME") and not hasattr(handlers, "_check_line_ok")
    assert r"\d+[mhdw]" not in inspect.getsource(handlers)


def test_a_slashless_check_line_is_read_by_checks_own_predicate(
    monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[list[str]] = []

    def spy(words: list[str], tracked: Any) -> bool:
        seen.append(list(words))
        return True

    monkeypatch.setattr(check, "reads_whole_line", spy)
    assert handlers.read_slashless("check zzz qqq", COINS) == "/check zzz qqq"
    assert seen == [["zzz", "qqq"]]


@pytest.mark.parametrize("words,whole", [
    ("btc long", True), ("eth short 2k 3x sl 2%", True), ("btc 4h", True),
    ("btc lnog", True),          # one slip of `long`: /check reads it as the side
    ("btc long shrot", False),   # with a side typed, /check reads the slip as a coin it lacks
    ("later", False), ("", False), ("btc later", False),
])
def test_the_check_predicate_is_parse_lines_own_reading(words: str, whole: bool) -> None:
    assert check.reads_whole_line(words.split(), COINS) is whole
    if whole:
        assert check.parse_line(words.split(), universe=COINS).coin in COINS
