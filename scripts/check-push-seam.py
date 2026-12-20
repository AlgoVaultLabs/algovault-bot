#!/usr/bin/env python3
"""TG-STOP-PAUSE-W1 CH1 1.4 — every push leaves through `outbound.py`, or this gate goes red.

WHY THIS EXISTS (read before "simplifying" it)

`/stop` promises a user the bot will not message them on its own. That promise is kept in ONE
place — `src/algovault_bot/outbound.py`, which refuses a paused chat's push — and it only holds
while every push actually goes through there. A new lane that calls `bot.send_message` directly
would ship green, message a paused user, and nothing would notice: every test of the old lanes
would still pass. So the rule "only the seam talks to Telegram" is a gate, not a convention.

WHAT IT CHECKS — every `*.py` under `src/` and `scripts/`, by AST, importing nothing from them:

  (A) METHOD. An attribute named like a Telegram send / copy / forward method — the
      `TELEGRAM_*_METHODS` sets below, baked from python-telegram-bot 22.7 and held to the
      installed library by `tests/test_push_seam.py` — anywhere outside `outbound.py`. An
      ATTRIBUTE, not only a call: `f = bot.send_message; await f(...)` is caught at the alias.
      `getattr(x, "<method>")` with a constant name is caught too.
  (B) LITERAL. A string constant holding a Bot API push method name (`sendMessage`, matched
      case-insensitively, because the Bot API's method names are) or the raw API host path
      `api.telegram.org/bot`, outside the allow-list. That is the raw-HTTP and
      `do_api_request("sendMessage")` route around (A). Docstrings are prose and are skipped.

THE ALLOW-LIST IS ONE ENTRY, BY CONTRACT: `digest.send_via_internal_monitor`, the operator's own
monitoring digest, which posts to the operator channel by raw HTTP and is not a subscriber push.
An allow-list entry that no longer matches a literal is STALE and FAILS: an exemption that
outlives its reason is a hole with a comment on it.

WHAT IT DOES NOT CATCH, stated so nobody trusts it for more: a method name built at runtime from
fragments, a send performed by a third-party library on our behalf, and REPLIES
(`message.reply_*`, `query.edit_message_*`), which answer the chat's own command and are not
pushes by design — a paused chat still gets its replies.

VERDICTS — callers gate on the token, never the exit code:
  PUSH_SEAM_VERDICT=PASS           (exit 0) the corpus was read and holds no route around
  PUSH_SEAM_VERDICT=FAIL           (exit 1) a route around the seam, or a stale allow-list entry
  PUSH_SEAM_VERDICT=INDETERMINATE  (exit 3) a file could not be parsed, or there was nothing to
                                            verify (no corpus, no seam, a seam that sends nothing)
A definite violation in hand is FAIL even when another file was unparseable: evidence of a defect
is never downgraded to "could not see".

Usage: check-push-seam.py [--root DIR] | --self-test
"""
from __future__ import annotations

import argparse
import ast
import pathlib
import sys
import tempfile
import warnings

REPO = pathlib.Path(__file__).resolve().parent.parent
SEAM = "src/algovault_bot/outbound.py"
CORPUS_DIRS = ("src", "scripts")

#: Bot API methods (python-telegram-bot 22.7 `telegram.Bot`) that put a message in a chat.
TELEGRAM_API_METHODS = frozenset({
    "copy_message", "copy_messages", "forward_message", "forward_messages",
    "send_animation", "send_audio", "send_chat_action", "send_checklist", "send_contact",
    "send_dice", "send_document", "send_game", "send_gift", "send_invoice", "send_location",
    "send_media_group", "send_message", "send_message_draft", "send_paid_media", "send_photo",
    "send_poll", "send_sticker", "send_venue", "send_video", "send_video_note", "send_voice",
})
#: The same verbs as shortcuts on `Message` / `Chat` / `User` (22.7), which call the above.
TELEGRAM_SHORTCUT_METHODS = frozenset({
    "forward_from", "forward_messages_from", "forward_messages_to", "forward_to",
    "send_action", "send_copies", "send_copy",
})


def _camel(snake: str) -> str:
    head, *rest = snake.split("_")
    return head + "".join(part.title() for part in rest)


#: The Bot API's own names (`sendMessage`), which python-telegram-bot also exposes as aliases.
#: DERIVED, never spelled out: written literally they would trip rule (B) in this very file.
TELEGRAM_API_CAMEL = frozenset(_camel(m) for m in TELEGRAM_API_METHODS)
PUSH_ATTRIBUTES = TELEGRAM_API_METHODS | TELEGRAM_SHORTCUT_METHODS | TELEGRAM_API_CAMEL
_HOST = "api.telegram" + ".org/bot"
LITERAL_NEEDLES = tuple(sorted({m.lower() for m in TELEGRAM_API_CAMEL} | {_HOST}))

#: (file, function) pairs where rule (B) does not apply. ONE entry, by the wave's contract.
ALLOWED_LITERAL_SITES = frozenset({("src/algovault_bot/digest.py", "send_via_internal_monitor")})

TOKEN = "PUSH_SEAM_VERDICT="
VERDICT_PASS = TOKEN + "PASS"
VERDICT_FAIL = TOKEN + "FAIL"
VERDICT_INDETERMINATE = TOKEN + "INDETERMINATE"


class _Scan(ast.NodeVisitor):
    """One file's findings. Tracks the enclosing function so (B) can honour the allow-list."""

    def __init__(self, rel: str) -> None:
        self.rel = rel
        self.func: list[str] = []
        self.docstrings: set[int] = set()
        self.violations: list[str] = []
        self.sends = 0  # rule-(A) attributes seen — counted in the seam for the vacuity guard
        self.allowed_hits: set[tuple[str, str]] = set()

    def _where(self, node: ast.AST) -> str:
        return f"{self.rel}:{getattr(node, 'lineno', '?')}"

    def _note_docstring(self, body: list[ast.stmt]) -> None:
        if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
            self.docstrings.add(id(body[0].value))

    def visit_Module(self, node: ast.Module) -> None:
        self._note_docstring(node.body)
        self.generic_visit(node)

    def _visit_scope(self, node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) -> None:
        self._note_docstring(node.body)
        self.func.append(node.name)
        self.generic_visit(node)
        self.func.pop()

    visit_FunctionDef = _visit_scope
    visit_AsyncFunctionDef = _visit_scope
    visit_ClassDef = _visit_scope

    def visit_Expr(self, node: ast.Expr) -> None:
        # A bare string statement anywhere is prose, not a value the program uses.
        if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            self.docstrings.add(id(node.value))
        self.generic_visit(node)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if node.attr in PUSH_ATTRIBUTES:
            self.sends += 1
            if self.rel != SEAM:
                self.violations.append(
                    f"{self._where(node)} .{node.attr} — a Telegram push outside {SEAM}"
                )
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        if (
            isinstance(node.func, ast.Name)
            and node.func.id == "getattr"
            and len(node.args) >= 2
            and isinstance(node.args[1], ast.Constant)
            and node.args[1].value in PUSH_ATTRIBUTES
        ):
            self.sends += 1
            if self.rel != SEAM:
                self.violations.append(
                    f"{self._where(node)} getattr(…, {node.args[1].value!r}) — a Telegram push "
                    f"outside {SEAM}"
                )
        self.generic_visit(node)

    def visit_Constant(self, node: ast.Constant) -> None:
        if isinstance(node.value, str) and id(node) not in self.docstrings:
            low = node.value.lower()
            hit = next((n for n in LITERAL_NEEDLES if n in low), None)
            if hit is not None:
                site = (self.rel, self.func[-1] if self.func else "<module>")
                if site in ALLOWED_LITERAL_SITES:
                    self.allowed_hits.add(site)
                else:
                    self.violations.append(
                        f"{self._where(node)} literal containing {hit!r} — a raw Bot API push "
                        f"outside the allow-list"
                    )


def evaluate(root: pathlib.Path) -> tuple[str, list[str], list[str]]:
    """Return (verdict, violations, notes). Pure: no printing, no exit."""
    files = sorted(
        p for d in CORPUS_DIRS if (root / d).is_dir() for p in (root / d).rglob("*.py")
        if "egg-info" not in str(p)
    )
    notes: list[str] = []
    if not files:
        return VERDICT_INDETERMINATE, [], [f"no *.py under {', '.join(CORPUS_DIRS)} of {root}"]

    violations: list[str] = []
    unparseable: list[str] = []
    allowed_hits: set[tuple[str, str]] = set()
    seam_sends: int | None = None
    for path in files:
        rel = path.relative_to(root).as_posix()
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")  # reading, not running: its warnings aren't ours
                tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        except (SyntaxError, UnicodeDecodeError, OSError, ValueError) as exc:
            unparseable.append(f"unparseable: {rel}: {exc}")
            continue
        scan = _Scan(rel)
        scan.visit(tree)
        violations.extend(scan.violations)
        allowed_hits |= scan.allowed_hits
        if rel == SEAM:
            seam_sends = scan.sends

    unread = {u.split(": ", 2)[1] for u in unparseable}
    for site in sorted(ALLOWED_LITERAL_SITES - allowed_hits):
        if site[0] not in unread:  # an unreadable file is "could not see", never "stale"
            violations.append(
                f"stale allow-list entry {site[0]}::{site[1]} — it matches no literal; "
                f"remove the entry rather than keep an unused exemption"
            )

    notes.append(f"{len(files)} files scanned, {len(violations)} violation(s)")
    notes.extend(unparseable)
    if violations:
        return VERDICT_FAIL, violations, notes
    if unparseable:
        return VERDICT_INDETERMINATE, [], notes
    if seam_sends is None:
        return VERDICT_INDETERMINATE, [], notes + [f"the seam {SEAM} is missing"]
    if seam_sends == 0:
        return VERDICT_INDETERMINATE, [], notes + [f"the seam {SEAM} sends nothing"]
    return VERDICT_PASS, [], notes


def emit(verdict: str, violations: list[str], notes: list[str]) -> int:
    for n in notes:
        print(f"[push-seam] {n}")
    if verdict == VERDICT_FAIL:
        for v in violations:
            print(f"[push-seam]   {v}")
        print(
            f"[push-seam] Route the push through outbound.push_message / outbound.push_photo "
            f"({SEAM}); a reply to the chat's own command uses message.reply_* instead."
        )
    print(verdict)
    return {VERDICT_PASS: 0, VERDICT_FAIL: 1}.get(verdict, 3)


# ── self-test ───────────────────────────────────────────────────────────────────────────────
_SEAM_OK = "async def push_message(bot, db, chat_id, **kw):\n    await bot.send_message(chat_id=chat_id, **kw)\n"
_DIGEST_OK = (
    "def send_via_internal_monitor(token, chat_id, text):\n"
    "    url = f'https://" + _HOST + "{token}/' + 'send' + 'Message'\n"
    "    return url\n"
)


def _fixture(root: pathlib.Path, files: dict[str, str]) -> pathlib.Path:
    """A tree that always carries a working seam and the one allow-listed site, unless the
    scenario overrides them — so a fixture cannot drift from the live contract."""
    files.setdefault(SEAM, _SEAM_OK)
    files.setdefault("src/algovault_bot/digest.py", _DIGEST_OK)
    for rel, body in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body)
    return root


def self_test() -> int:
    results: list[tuple[str, bool, str]] = []

    def check(label: str, got: object, want: object) -> None:
        why = f"got {got!r}, want {want!r}"
        results.append((label.replace(TOKEN, ""), got == want, why.replace(TOKEN, "")))

    with tempfile.TemporaryDirectory() as td:
        base = pathlib.Path(td)
        v, _, _ = evaluate(_fixture(base / "a", {}))
        check("(a) seam + allow-listed digest only → PASS", v, VERDICT_PASS)

        v, viol, _ = evaluate(_fixture(base / "b", {
            "src/algovault_bot/lane.py": "async def go(bot):\n    await bot.send_photo(chat_id=1, photo=b'')\n",
        }))
        check("(b) a direct send outside the seam → FAIL", v, VERDICT_FAIL)
        check("(b) names the file", any("lane.py" in x for x in viol), True)

        v, _, _ = evaluate(_fixture(base / "c", {
            "scripts/raw.py": "import httpx\nhttpx.post('https://" + _HOST + "T/x')\n",
        }))
        check("(c) a raw API literal outside the allow-list → FAIL", v, VERDICT_FAIL)

        v, _, _ = evaluate(_fixture(base / "d", {"src/algovault_bot/broken.py": "def (((\n"}))
        check("(d) an unparseable file → INDETERMINATE", v, VERDICT_INDETERMINATE)

        v, _, _ = evaluate(_fixture(base / "e", {
            "src/algovault_bot/digest.py": "def send_via_internal_monitor():\n    return 1\n",
        }))
        check("(e) a stale allow-list entry → FAIL", v, VERDICT_FAIL)

        v, _, _ = evaluate(_fixture(base / "f", {SEAM: "def push_message():\n    return None\n"}))
        check("(f) a seam that sends nothing → INDETERMINATE", v, VERDICT_INDETERMINATE)

        # (g) THE SEAM THE FIXTURES BYPASS: the real tree, read for real.
        v_real, viol_real, _ = evaluate(REPO)
        check("(g) the real tree → PASS", v_real, VERDICT_PASS)
        check("(g) the real tree has no violations", viol_real, [])

    passed = sum(ok for _, ok, _ in results)
    for label, ok, why in results:
        print(f"[self-test] {'PASS' if ok else 'FAIL'} {label}" + ("" if ok else f" ({why})"))
    print(f"[self-test] {passed}/{len(results)} passed")
    verdict = VERDICT_PASS if passed == len(results) else VERDICT_FAIL
    print(verdict)
    return 0 if verdict == VERDICT_PASS else 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--root", type=pathlib.Path, default=REPO)
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args(argv)
    if args.self_test:
        return self_test()
    return emit(*evaluate(args.root.resolve()))


if __name__ == "__main__":
    sys.exit(main())
