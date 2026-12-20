"""TG-STOP-PAUSE-W1 CH1 1.4 — `scripts/check-push-seam.py`, the gate that keeps every push on
the one seam `/stop` is enforced at.

Each violation the gate exists for is PLANTED in a scratch tree and must turn it FAIL; an
unparseable file must turn it INDETERMINATE; the real tree must PASS. Verdicts are read the way
`hooks/pre-push` reads them — line-anchored — never by substring. The method sets the gate bakes
are held to the installed python-telegram-bot, so an upgrade that adds a send method turns this
file red instead of opening a silent route around the seam.
"""
from __future__ import annotations

import importlib.util
import inspect
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
GATE = REPO / "scripts" / "check-push-seam.py"
TOKEN = "PUSH_SEAM_VERDICT="


def _gate_module():
    spec = importlib.util.spec_from_file_location("check_push_seam", GATE)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


GATE_MOD = _gate_module()


def _run(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, str(GATE), *args], capture_output=True, text=True)


def _verdicts(stdout: str) -> list[str]:
    return re.findall(rf"^{TOKEN}([A-Z]+)$", stdout, re.M)


def _tree(tmp: Path, files: dict[str, str]) -> Path:
    """A tree with a working seam and the one allow-listed digest site, plus `files`."""
    files = dict(files)
    files.setdefault(GATE_MOD.SEAM, GATE_MOD._SEAM_OK)
    files.setdefault("src/algovault_bot/digest.py", GATE_MOD._DIGEST_OK)
    for rel, body in files.items():
        p = tmp / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body)
    return tmp


def _verdict_for(tmp: Path, files: dict[str, str]) -> tuple[list[str], int, str]:
    r = _run("--root", str(_tree(tmp, files)))
    return _verdicts(r.stdout), r.returncode, r.stdout


# ── the real tree ─────────────────────────────────────────────────────────────────────────


def test_the_current_tree_passes() -> None:
    r = _run()
    assert _verdicts(r.stdout) == ["PASS"], r.stdout + r.stderr
    assert r.returncode == 0
    m = re.search(r"^\[push-seam\] (\d+) files scanned, 0 violation\(s\)$", r.stdout, re.M)
    assert m and int(m.group(1)) > 0, r.stdout


def test_the_self_test_passes_both_ways_with_one_token() -> None:
    r = _run("--self-test")
    assert r.returncode == 0, r.stdout + r.stderr
    assert _verdicts(r.stdout) == ["PASS"], r.stdout
    assert re.search(r"^\[self-test\] PASS .* → FAIL$", r.stdout, re.M), r.stdout
    assert re.search(r"^\[self-test\] PASS .* → PASS$", r.stdout, re.M), r.stdout
    assert re.search(r"^\[self-test\] PASS .* → INDETERMINATE$", r.stdout, re.M), r.stdout


# ── each planted violation is FAIL ────────────────────────────────────────────────────────

PLANTS = {
    "direct_send_message": "async def go(bot):\n    await bot.send_message(chat_id=1, text='x')\n",
    "direct_send_photo": "async def go(bot):\n    await bot.send_photo(chat_id=1, photo=b'')\n",
    "copy_message": "async def go(bot):\n    await bot.copy_message(1, 2, 3)\n",
    "forward_message": "async def go(bot):\n    await bot.forward_message(1, 2, 3)\n",
    "camel_alias": "async def go(bot):\n    await bot.sendMessage(chat_id=1, text='x')\n",
    "message_shortcut": "async def go(msg):\n    await msg.forward_to(1)\n",
    "aliased_not_called": "def go(bot):\n    return bot.send_message\n",
    "getattr_by_name": "def go(bot):\n    return getattr(bot, 'send_message')\n",
    "raw_api_host": "import httpx\nhttpx.post('https://api.telegram.org/bot' + 'T/x')\n",
    "api_method_literal": "async def go(bot):\n    await bot.do_api_request('sendMessage', {})\n",
    "api_method_any_case": "async def go(bot):\n    await bot.do_api_request('SENDPHOTO', {})\n",
    "fstring_raw_api": "def go(t):\n    return f'https://api.telegram.org/bot{t}/x'\n",
}


@pytest.mark.parametrize("name", sorted(PLANTS))
def test_a_planted_route_around_the_seam_fails(tmp_path: Path, name: str) -> None:
    verdicts, code, out = _verdict_for(tmp_path, {"src/algovault_bot/lane.py": PLANTS[name]})
    assert verdicts == ["FAIL"] and code == 1, out
    assert "src/algovault_bot/lane.py:" in out, "a violation is named by file and line"


def test_scripts_are_in_the_corpus(tmp_path: Path) -> None:
    verdicts, code, out = _verdict_for(tmp_path, {"scripts/one-off.py": PLANTS["direct_send_message"]})
    assert verdicts == ["FAIL"] and code == 1 and "scripts/one-off.py:" in out


def test_the_allow_list_is_function_scoped(tmp_path: Path) -> None:
    """The literal is allowed INSIDE `send_via_internal_monitor` only — the same file's other
    functions get no exemption."""
    digest = GATE_MOD._DIGEST_OK + "\ndef other():\n    return 'https://api.telegram.org/bot'\n"
    verdicts, code, out = _verdict_for(tmp_path, {"src/algovault_bot/digest.py": digest})
    assert verdicts == ["FAIL"] and code == 1 and "digest.py:" in out


def test_a_stale_allow_list_entry_fails(tmp_path: Path) -> None:
    verdicts, code, out = _verdict_for(
        tmp_path, {"src/algovault_bot/digest.py": "def send_via_internal_monitor():\n    return 1\n"}
    )
    assert verdicts == ["FAIL"] and code == 1 and "stale allow-list entry" in out


def test_the_allow_list_is_exactly_one_entry() -> None:
    assert GATE_MOD.ALLOWED_LITERAL_SITES == frozenset(
        {("src/algovault_bot/digest.py", "send_via_internal_monitor")}
    )


def test_docstrings_and_comments_are_prose_not_pushes(tmp_path: Path) -> None:
    body = '"""Posts via sendMessage at api.telegram.org/bot."""\n# bot.send_message is the seam\nX = 1\n'
    verdicts, code, out = _verdict_for(tmp_path, {"src/algovault_bot/notes.py": body})
    assert verdicts == ["PASS"] and code == 0, out


def test_replies_are_not_pushes(tmp_path: Path) -> None:
    body = "async def h(update):\n    await update.message.reply_text('ok')\n"
    verdicts, code, out = _verdict_for(tmp_path, {"src/algovault_bot/h.py": body})
    assert verdicts == ["PASS"] and code == 0, out


# ── could not see is INDETERMINATE, never PASS ────────────────────────────────────────────


def test_an_unparseable_file_is_indeterminate(tmp_path: Path) -> None:
    verdicts, code, out = _verdict_for(tmp_path, {"src/algovault_bot/broken.py": "def (((\n"})
    assert verdicts == ["INDETERMINATE"] and code == 3, out
    assert "broken.py" in out


def test_a_violation_beside_an_unparseable_file_is_still_fail(tmp_path: Path) -> None:
    verdicts, code, out = _verdict_for(
        tmp_path,
        {"src/algovault_bot/broken.py": "def (((\n", "src/algovault_bot/lane.py": PLANTS["direct_send_photo"]},
    )
    assert verdicts == ["FAIL"] and code == 1, out


def test_a_missing_seam_is_indeterminate(tmp_path: Path) -> None:
    (tmp_path / "src" / "algovault_bot").mkdir(parents=True)
    (tmp_path / "src" / "algovault_bot" / "digest.py").write_text(GATE_MOD._DIGEST_OK)
    r = _run("--root", str(tmp_path))
    assert _verdicts(r.stdout) == ["INDETERMINATE"] and r.returncode == 3, r.stdout


def test_an_empty_corpus_is_indeterminate(tmp_path: Path) -> None:
    r = _run("--root", str(tmp_path))
    assert _verdicts(r.stdout) == ["INDETERMINATE"] and r.returncode == 3, r.stdout


# ── the baked method sets ARE python-telegram-bot's ───────────────────────────────────────


def test_the_baked_method_sets_match_the_installed_telegram_library() -> None:
    import telegram

    prefixed = re.compile(r"^(send|copy|forward)_")
    found: set[str] = set()
    for _name, cls in inspect.getmembers(telegram, inspect.isclass):
        for attr in dir(cls):
            if prefixed.match(attr) and callable(getattr(cls, attr, None)):
                found.add(attr)
    on_bot = {a for a in found if callable(getattr(telegram.Bot, a, None))}

    assert on_bot == set(GATE_MOD.TELEGRAM_API_METHODS)
    assert found - on_bot == set(GATE_MOD.TELEGRAM_SHORTCUT_METHODS)
    camel_on_bot = {
        a for a in dir(telegram.Bot)
        if re.match(r"^(send|copy|forward)[A-Z]", a) and callable(getattr(telegram.Bot, a))
    }
    assert camel_on_bot == set(GATE_MOD.TELEGRAM_API_CAMEL)
