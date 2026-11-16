"""TG-SIGNIN-W1-R2 CH1 — redeem the one-time token on the after-payment page's Open Telegram button.

The after-payment page (signal-MCP, R2 CH2) mints `tgl_` + 32 lowercase hex characters (16
random bytes) beside the key it reveals once, keeps only the token's sha256, and links its Open
Telegram button to `https://t.me/algovaultofficialbot?start=tgl_<token>`. The chat that opens the
link sends `/start tgl_<token>`; `handlers._start` hands the token to `redeem`, and only that chat
is signed in. A plan link copied from someone else's chat carries no token, so it signs nobody in.

    redeem(token) -> POST {"token": ...} to /api/bot/signin-token/redeem
        OK             200 {ok: true, api_key: <str>, tier: 'starter'|'pro', email_masked: <str>}
        INVALID        200 {ok: false} — unknown, used, expired or malformed: signs nothing in
        INDETERMINATE  anything else — a timeout, a non-200, a body we cannot read

An OK body without the masked email is PARTIAL: B10 names it, and the route's contract always
carries it. INDETERMINATE is never the user's fault — the route leaves the token redeemable on a
Stripe error (503), so the existing retry text ("tap the link again") is true.

Shaped on `entitlement_client`: the same env (`ALGOVAULT_INTERNAL_BYPASS_KEY`; the base derived
from `ALGOVAULT_MCP_URL`) and the same header (`X-AlgoVault-Internal-Key`), sync httpx — the caller
runs it in `asyncio.to_thread` — and FAIL-SOFT: `redeem` never raises.

🛑 NEVER LOG THE TOKEN, THE KEY OR THE EMAIL. The token travels in the JSON body, never the URL
(httpx INFO logs URLs). A log line carries a status code or an exception TYPE, never `str(err)`
or a body; `Redemption`'s repr leaves the key and the email out.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any, Final, Literal

import httpx

from .entitlement_client import _headers
from .referral_client import _referral_base

log = logging.getLogger(__name__)

#: `/start` payload prefix. `handlers.parse_start_payload` keeps such a payload whole.
TOKEN_PREFIX: Final = "tgl_"
#: The only shape that is ever redeemed (Build Rule 4). Hex has no `-`, so the `-src_` split
#: could not touch it anyway; any other `tgl_` text gets the plain welcome.
TOKEN_RE: Final = re.compile(r"^tgl_[0-9a-f]{32}$")
REDEEM_PATH: Final = "/api/bot/signin-token/redeem"
HTTP_TIMEOUT: Final = 10.0
#: The plans a token can sign a chat into — the route only mints for these.
REDEEMABLE_TIERS: Final = frozenset({"starter", "pro"})

RedeemStatus = Literal["OK", "INVALID", "INDETERMINATE"]


@dataclass(frozen=True)
class Redemption:
    """What the route answered. `api_key`, `tier` and `email_masked` are set only on OK."""

    status: RedeemStatus
    reason: str
    tier: str | None = None
    email_masked: str | None = field(default=None, repr=False)
    api_key: str | None = field(default=None, repr=False)


def _indeterminate(reason: str) -> Redemption:
    log.warning('{"event": "signin_token_redeem_indeterminate", "reason": "%s"}', reason)
    return Redemption("INDETERMINATE", reason)


def _classify(body: Any) -> Redemption:
    """A 200 body → OK / INVALID / INDETERMINATE. Strict: `ok` must be a real boolean."""
    if not isinstance(body, dict):
        return _indeterminate("bad_body")
    ok = body.get("ok")
    if ok is False:
        return Redemption("INVALID", "not_redeemable")
    if ok is not True:
        return _indeterminate("bad_body")
    api_key, tier, email = body.get("api_key"), body.get("tier"), body.get("email_masked")
    if not isinstance(api_key, str) or not api_key:
        return _indeterminate("partial_body")
    if not isinstance(tier, str) or tier not in REDEEMABLE_TIERS:
        return _indeterminate("partial_body")
    if not isinstance(email, str) or not email:
        return _indeterminate("partial_body")
    return Redemption("OK", "ok", tier=tier, email_masked=email, api_key=api_key)


def redeem(token: str) -> Redemption:
    """Spend `token` once and read the paid key behind it. Never raises; never logs a secret."""
    headers = _headers()
    if headers is None:
        return _indeterminate("no_internal_key")
    try:
        resp = httpx.post(
            f"{_referral_base()}{REDEEM_PATH}",
            headers=headers,
            json={"token": token},
            timeout=HTTP_TIMEOUT,
        )
    except Exception as err:  # noqa: BLE001 — fail soft; the TYPE only, never str(err)
        return _indeterminate(f"transport_{type(err).__name__}")
    if resp.status_code != 200:
        return _indeterminate(f"http_{resp.status_code}")
    try:
        body = resp.json()
    except Exception:  # noqa: BLE001 — an unreadable body is INDETERMINATE, never a crash
        return _indeterminate("bad_json")
    return _classify(body)
