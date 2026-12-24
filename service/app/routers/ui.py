import asyncio
import base64
import hashlib
import json
import secrets
import math
import time

import httpx
from fastapi import APIRouter, Depends, Form, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session
from typing import Optional
from urllib.parse import quote as _quote, urlencode as _urlencode

from ..config import settings, BUYMEACOFFEE_URL, APP_VERSION, GITHUB_REPO
from ..passwords import verify_secret, looks_hashed
from .. import totp as local_totp
from ..database import get_db
from ..ingress import ingress_path, ingress_redirect
from ..models.db_models import ExpiryDefault
from ..services.grocy import GrocyClient, GrocyError, error_payload
from ..services import auth_state
from ..services import passkeys
from ..services.request_origin import has_forwarding_headers
from ..storage_categories import all_categories, OTHER
from ..templating import templates

router = APIRouter(prefix="/ui", tags=["ui"])


def _image_media_type(ctype) -> str:
    """The content type for a picture fetched on the page's behalf: the
    upstream's own when it is an image type, JPEG otherwise, so a fetched
    page is never served as a page from this address."""
    from ..services.cameras import _feed_media_type
    return _feed_media_type(ctype, "image/jpeg")

# The honest refusal when a login arrives from outside on a device that has no
# device 2FA to challenge with. The kitchen owner sets up device 2FA from the
# home network, or uses the setup code once and turns 2FA on then. A Forager
# sign-in stands in for it only when the account's own two-factor was checked
# (the cloud answers mfa), and a passkey always does. A
# request that came through a proxy or tunnel (a reverse proxy on this same
# machine included) gets the proxy wording, since its owner may well be at home.
_LOCAL_INTERNET_MSG = (
    "Signing in from outside your home network needs a second factor. Turn on "
    "two-factor for this device from your home network, or sign in once with "
    "the setup code from this kitchen's log and turn it on then.")
_PROXY_2FA_MSG = (
    "Signing in through a proxy or tunnel needs a second factor. Turn on "
    "two-factor in Settings, Security from your home network, or sign in once "
    "with the setup code from this kitchen's log and turn it on then.")
# The Forager form's own refusal from outside, shown in its message slot.
_FORAGER_OUTSIDE_MSG = (
    "Signing in from outside your home network needs a second factor. Turn on "
    "two-factor for your Forager account (on the Forager site, under Security) "
    "and sign in again, or add a passkey for this kitchen in Settings, "
    "Security.")
# Linked or not, the second factor has to be this device's own, so the
# refusal reads the same either way.
_LOCAL_INTERNET_MSG_NO_FORAGER = _LOCAL_INTERNET_MSG
_PROXY_2FA_MSG_NO_FORAGER = _PROXY_2FA_MSG

_CLOUD_TIMEOUT = httpx.Timeout(8.0, connect=5.0)


def _is_internet_request(request: Request) -> bool:
    """Whether this login should be treated as arriving from the internet, so a
    second factor is required.

    Not just the built-in Forager tunnel: a request that came through ANY
    reverse proxy (a reverse proxy on this same machine included, even one on
    nginx's defaults that adds no forwarding header) or straight from a public
    address counts too, so a bare password is never accepted as a single factor
    from outside the home network, whatever front-end is used (FoodAssistant-
    7svb). Home Assistant's Ingress, the home network and the Home networks
    setting are home.

    The rule lives in services/access.py (sign_in_from_outside) so the setup
    code page, which is the way in when this refuses, and Settings, Security
    judge every request exactly the same way."""
    from ..services import access
    return access.sign_in_from_outside(request)


def _internet_refusal(request: Request) -> str:
    """The refusal copy for a bare password from outside: the proxy wording when
    the request came through a proxy or tunnel, else the outside-the-home one.
    Forager is offered only when the kitchen is linked, since only then does
    the page show its sign-in."""
    from ..services import access
    linked = settings.cloud_linked()
    if has_forwarding_headers(request.headers) or access.classify_origin(request) == "proxied":
        return _PROXY_2FA_MSG if linked else _PROXY_2FA_MSG_NO_FORAGER
    return _LOCAL_INTERNET_MSG if linked else _LOCAL_INTERNET_MSG_NO_FORAGER


def _json_or_empty(r) -> dict:
    try:
        body = r.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _forager_outside_refusal(request: Request, answer: dict):
    """Refuse a Forager or Google sign-in from outside when neither side added
    a second factor, or None when it may go ahead.

    Asked after the cloud confirmed the account: its answer says (mfa) whether
    the account's own two-factor was just checked, and that is a second factor
    as good as this device's. An older cloud does not say, which counts as no.
    The person already knows the password was right when they see this, so
    asking first gives nothing away."""
    if settings.local_2fa_active() or not _is_internet_request(request):
        return None
    if answer.get("mfa") is True:
        return None
    return _render_login(request, status_code=401,
                         forager_error=_FORAGER_OUTSIDE_MSG)


def _set_trust_cookie(request: Request, response) -> None:
    """Remember this browser after a correct code, so it is not asked again
    for 30 days (FoodAssistant-qtm5f). The cookie holds a random token whose
    hash is on file; a password or two-factor change ends every trust."""
    from ..services import sessions
    from ..session_cookie import secure_request
    token = sessions.trust(request.headers.get("user-agent", ""))
    response.set_cookie(sessions.TRUST_COOKIE, token, max_age=sessions.TRUST_DAYS * 86400,
                        httponly=True, samesite="lax", path="/",
                        secure=secure_request(request.scope, request.headers))


def _needs_device_code(request: Request) -> bool:
    """Whether a sign-in that got past its first step must enter the device's
    authenticator code next (FoodAssistant-qtm5f): two-factor is on, and
    neither the "only from outside" choice (signing in from home) nor a
    browser trusted after an earlier code lets this one skip it."""
    if not settings.local_2fa_active():
        return False
    if settings.local_totp_scope == "outside" and not _is_internet_request(request):
        return False
    from ..services import sessions
    return not sessions.is_trusted(request.cookies.get(sessions.TRUST_COOKIE, ""))


def _remember_choice(remember_choice, remember) -> bool:
    """Keep me signed in: on unless the sign-in form said otherwise. Forms
    from before the choice existed send neither field."""
    return not remember_choice or bool(remember)


def _open_session(request: Request, role: str, remember: bool = True):
    """Every finished sign-in ends here: the signed-in session, a fresh
    sign-in id, and whether the cookie outlives the browser."""
    request.session.pop("totp_pending", None)
    request.session.pop("pending_role", None)
    request.session.pop("pending_remember", None)
    request.session["authed"] = True
    request.session["role"] = role
    request.session["remember"] = bool(remember)
    auth_state.stamp_session(request.session)


def _open_forager_session(request: Request, answer: dict | None = None,
                          remember: bool = True):
    """Finish a sign-in the linked Forager account vouched for. When the
    account's own two-factor was just checked (mfa), that is the second
    factor and the session opens now. Otherwise, with device 2FA on, the
    device's code is asked for next, the same as after a password."""
    if (answer or {}).get("mfa") is not True and _needs_device_code(request):
        _start_totp_step(request, "admin", remember)
        return _render_login(request, step="totp")
    _open_session(request, "admin", remember)
    return ingress_redirect(request, "/ui/")


# How long the code step waits after the password was accepted. Past this
# the sign-in starts over, so a half-finished sign-in left in a browser is
# not one code away from a session.
TOTP_STEP_SECONDS = 600
# Codes from the authenticator app are single-use: the last time step that
# signed someone in is refused again (one process, FoodAssistant-n6mta).
_totp_last_step: dict[str, int] = {}
# Wrong codes are also counted for the whole device, not only per address,
# so many addresses do not each get their own run of guesses.
_TOTP_DEVICE_KEY = "totp:device"


def _start_totp_step(request: Request, role: str, remember: bool = True) -> None:
    request.session["totp_pending"] = time.time()
    request.session["pending_role"] = role
    request.session["pending_remember"] = bool(remember)


def _totp_step_live(request: Request) -> bool:
    """Whether this browser is on the code step, dropping a stale one."""
    started = request.session.get("totp_pending")
    if not started:
        return False
    if (isinstance(started, (int, float)) and not isinstance(started, bool)
            and 0 <= time.time() - started < TOTP_STEP_SECONDS):
        return True
    request.session.pop("totp_pending", None)
    request.session.pop("pending_role", None)
    return False


def _totp_code_ok(code: str) -> bool:
    secret = settings.local_totp_effective_secret()
    step = local_totp.totp_matched_step(secret, code)
    if step is None:
        return False
    # Keyed by the secret, so setting up a new authenticator starts fresh.
    tag = hashlib.sha256(secret.encode("utf-8")).hexdigest()
    last = _totp_last_step.get(tag)
    if last is not None and step <= last:
        return False
    _totp_last_step.clear()
    _totp_last_step[tag] = step
    return True


def _settings_locked_note() -> str:
    """The reason sign-in cannot work while settings.json is damaged with no
    good copy (config.SETTINGS_DAMAGED) or cannot be opened
    (config.SETTINGS_UNREADABLE), or '' on a healthy install."""
    from .. import config as _config
    if _config.SETTINGS_DAMAGED:
        return _config.SETTINGS_LOCKED_MESSAGE
    return _config.SETTINGS_UNREADABLE_MESSAGE if _config.SETTINGS_UNREADABLE else ""


def _signin_news() -> bool:
    from ..services import signin_news
    return signin_news.showing(settings)


def _passkeys_here(request) -> bool:
    """Whether a passkey was added for the address this page is open on, so
    the sign-in page offers the passkey button only where it can work."""
    from ..services import access
    raw = request.headers.get("x-forwarded-host") or request.headers.get("host") or ""
    host = access.host_name(raw.split(",")[0].strip())
    return bool(host) and bool(passkeys.for_site(settings, host))


_OIDC_ONLY_MSG = ("This kitchen signs people in through {name}. From home, the device "
                  "password still works if {name} cannot be reached.")


def _oidc_context(request) -> dict:
    """What the sign-in page offers for the identity provider: its button on
    the address the account was linked on, a pointer there elsewhere, and
    whether the other ways in are hidden (only the device password from
    home stays, for when the provider is down)."""
    from ..services import oidc
    from .auth_oidc import request_host
    if not oidc.linked(settings):
        return {"oidc_button": False, "oidc_elsewhere": "", "oidc_only": False,
                "oidc_name": "", "oidc_recovery": False}
    here = oidc.host_matches(settings, request_host(request))
    only = oidc.only(settings)
    return {"oidc_button": here, "oidc_elsewhere": "" if here else settings.oidc_host,
            "oidc_only": only, "oidc_name": oidc.display_name(settings),
            "oidc_recovery": only and not _is_internet_request(request)}


def _oidc_only() -> bool:
    from ..services import oidc
    return oidc.only(settings)


def _oidc_only_refusal(request):
    from ..services import oidc
    return _render_login(request, status_code=403, error=_OIDC_ONLY_MSG.format(
        name=oidc.display_name(settings)))


def _render_login(request, *, step="password", status_code=200, **ctx):
    base = {
        "request": request, "step": step, "error": None, "setup_done": False,
        "cloud_linked": settings.cloud_linked(),
        "google_unlock": _google_unlock_available(),
        "forager_error": None, "forager_notice": None,
        "forager_need_code": False, "forager_email": "",
        "settings_locked": _settings_locked_note(),
        "passkeys_here": _passkeys_here(request),
        "signin_news": _signin_news(),
        **_oidc_context(request),
    }
    if base["oidc_only"]:
        # The other ways in are refused on the server too (login()).
        base.update(cloud_linked=False, google_unlock=False, passkeys_here=False,
                    signin_news=False)
    base.update(ctx)
    return templates.TemplateResponse(request, "login.html", base,
                                      status_code=status_code)


# --- "Sign in with Google" on the login page (FoodAssistant-cd34) -----------
#
# A Forager account created with Google has no password, so the email+password
# form above cannot unlock the device for its owner. The login page therefore
# offers the cloud's Google sign-in, gated on the same capability source the
# setup wizard uses (/v1/meta), fetched server-side into the template context.
# Both legs of the flow ride the /ui/login path itself (?google=start leaves
# for the cloud, ?code=... is the cloud's return), which is already public and
# PIN-exempt, so no middleware changes are needed.
#
# The meta answer is cached briefly: the GET login page refreshes it (with a
# short timeout so a dead cloud cannot hang the page), and every re-render
# after a failed POST reads the cached value without touching the network.
_GOOGLE_META_TTL = 60.0
_GOOGLE_META_TIMEOUT = httpx.Timeout(3.0, connect=2.0)
# ts is monotonic-clock based; it starts at -inf (never fetched) because a
# plain 0.0 would read as "fresh" on a machine whose uptime is under the TTL,
# which is exactly a Pi kiosk booting straight to the login page.
_google_meta_cache = {"ts": float("-inf"), "ok": False}

# Friendly refusals for the Google unlock legs. User-forward, and none of them
# ever echoes the code or anything else from the request.
_GOOGLE_MISMATCH_MSG = (
    "That Google account is not the one this kitchen is connected to. Sign in "
    "with the Google account you use for Forager, or use your device password.")
_GOOGLE_EXPIRED_MSG = (
    "That Google sign-in expired or was already used. Try again, or use your "
    "device password.")
_GOOGLE_NO_ACCOUNT_MSG = (
    "No Forager account uses that Google address. Use your device password, "
    "or sign in with your Forager email and password.")


def _google_unlock_available() -> bool:
    """Whether the login page should offer "Sign in with Google": the install
    is linked AND the cloud's last meta answer offered the unlock flow."""
    return bool(settings.cloud_linked() and _google_meta_cache["ok"])


async def _refresh_google_unlock() -> None:
    """Refresh the cached cloud capability answer when it has gone stale.

    Degrades to "no button" on an unreachable or older cloud (one that does
    not answer google_unlock yet), never to an error. The timestamp is set
    before the call so a dead cloud is retried once per TTL, not per render.
    """
    if not settings.cloud_linked():
        return
    now = time.monotonic()
    if now - _google_meta_cache["ts"] < _GOOGLE_META_TTL:
        return
    _google_meta_cache["ts"] = now
    ok = False
    try:
        async with httpx.AsyncClient(timeout=_GOOGLE_META_TIMEOUT) as client:
            r = await client.get(f"{settings.cloud_base_url.rstrip('/')}/v1/meta")
        body = r.json() if r.status_code == 200 else {}
        body = body if isinstance(body, dict) else {}
        ok = bool(body.get("oauth_google")) and bool(body.get("google_unlock"))
    except (httpx.HTTPError, ValueError):
        ok = False
    _google_meta_cache["ok"] = ok


def _request_origin(request: Request) -> str:
    """The scheme://host the browser used for this request, for building the
    address the cloud sends the browser back to. A proxy's forwarded scheme
    wins when present, so a tunneled https page is not sent back to http."""
    scheme = (request.headers.get("x-forwarded-proto")
              or request.url.scheme or "http").split(",")[0].strip()
    host = request.headers.get("host") or request.url.netloc
    return f"{scheme}://{host}"


def _google_unlock_start(request: Request):
    """Leave for the cloud's Google sign-in (flow=unlock). The destination is
    built only from the configured cloud address, never from user input, so
    this public leg cannot be turned into an open redirect."""
    if not settings.cloud_linked():
        return ingress_redirect(request, "/ui/login")
    return_url = _request_origin(request) + ingress_path(request) + "/ui/login"
    base = settings.cloud_base_url.rstrip("/")
    # PKCE (S256): the verifier stays in this browser's session, so an unlock
    # code that lands anywhere else cannot be spent here.
    verifier = secrets.token_urlsafe(48)
    request.session["google_unlock_verifier"] = verifier
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
    query = _urlencode({"flow": "unlock", "return_url": return_url,
                        "code_challenge": challenge, "code_challenge_method": "S256"})
    return RedirectResponse(f"{base}/auth/google/start?{query}",
                            status_code=303)


async def _google_unlock_return(request: Request, code: str):
    """The cloud's return leg: spend the single-use unlock code at
    verify-unlock, which confirms the Google sign-in belongs to the SAME
    account this install is linked to, then open the normal session.

    Unlike the mode=forager form this endpoint accepts an attacker-suppliable
    ?code= directly (the cloud's per-instance throttle is only reached after a
    round trip), so failures feed the same local limiter as bad passwords.
    The code is never logged and never echoed into the page."""
    from ..services.rate_limit import login_guard, client_key
    key = client_key(request)
    if login_guard.blocked(key):
        wait = login_guard.retry_after(key)
        return _render_login(
            request, status_code=429,
            error=f"Too many attempts. Wait about {max(1, wait // 60)} minute(s) "
                  "and try again.")
    if not settings.cloud_linked():
        # The top-level error slot: the Forager block (and its own message
        # slot) only renders on a linked install.
        return _render_login(request, status_code=400,
                             error="This device is not connected to Forager yet.")
    verifier = request.session.pop("google_unlock_verifier", "")
    base = settings.cloud_base_url.rstrip("/")
    headers = {"Authorization": f"Bearer {settings.cloud_instance_token}",
               "X-Device-Version": APP_VERSION,
               "X-Device-Mode": settings.deployment_mode or "server"}
    try:
        async with httpx.AsyncClient(timeout=_CLOUD_TIMEOUT) as client:
            r = await client.post(f"{base}/v1/instance/verify-unlock",
                                  headers=headers,
                                  json={"code": code.strip(),
                                        "code_verifier": verifier if isinstance(verifier, str) else ""})
    except httpx.HTTPError:
        return _render_login(
            request, status_code=502,
            forager_error=("Forager could not be reached. Check the internet "
                           "connection and try again, or use your device "
                           "password."))
    body = _json_or_empty(r)
    if r.status_code == 200 and body.get("ok"):
        login_guard.reset(key)
        refused = _forager_outside_refusal(request, body)
        if refused is not None:
            return refused
        return _open_forager_session(request, body)
    err = ""
    try:
        err = (r.json() or {}).get("error", "")
    except ValueError:
        err = ""
    login_guard.record(key)
    msg = _GOOGLE_MISMATCH_MSG if err == "account_mismatch" else _GOOGLE_EXPIRED_MSG
    return _render_login(request, status_code=401, forager_error=msg)


async def _passkey_finish(request: Request, credential: str, key: str):
    from ..services.rate_limit import login_guard
    try:
        cred = json.loads(credential or "")
        records = passkeys.finish_authentication(settings, request.session,
                                                 request.headers.get("origin", ""), cred)
    except ValueError:
        login_guard.record(key)
        return JSONResponse({"ok": False, "error": passkeys.SIGN_IN_FAILED_MSG},
                            status_code=401)
    except passkeys.PasskeyError as exc:
        login_guard.record(key)
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=401)
    try:
        await asyncio.to_thread(settings.save, {"local_passkeys": records})
    except Exception:
        pass  # the counter update is best effort; the sign-in itself stands
    login_guard.reset(key)
    _open_session(request, "admin")
    return JSONResponse({"ok": True, "next": ingress_path(request) + "/ui/"})


def _consume_local_recovery(code: str) -> bool:
    """Try a local-2FA recovery code, burning it on a match (persisted)."""
    matched, remaining = local_totp.consume_recovery_code(
        code, settings.local_totp_recovery)
    if matched:
        try:
            settings.save({"local_totp_recovery": remaining})
        except Exception:
            pass
    return matched


# Between the Forager password and its code, the typed email and password
# wait here for five minutes under a random id kept in the session, instead
# of being written back into the page (FoodAssistant-s48wm).
_FORAGER_PENDING_SECONDS = 300
_forager_pending: dict[str, tuple[str, str, float]] = {}


def _hold_forager(request: Request, email: str, password: str) -> None:
    now = time.time()
    for k in [k for k, v in _forager_pending.items() if v[2] <= now]:
        _forager_pending.pop(k, None)
    while len(_forager_pending) >= 64:
        _forager_pending.pop(next(iter(_forager_pending)), None)
    token = secrets.token_urlsafe(24)
    _forager_pending[token] = (email, password, now + _FORAGER_PENDING_SECONDS)
    request.session["forager_pending"] = token


def _held_forager(request: Request) -> tuple[str, str] | None:
    token = request.session.get("forager_pending")
    held = _forager_pending.get(token) if isinstance(token, str) else None
    if not held or held[2] <= time.time():
        return None
    return held[0], held[1]


def _drop_forager(request: Request) -> None:
    token = request.session.pop("forager_pending", None)
    if isinstance(token, str):
        _forager_pending.pop(token, None)


async def _forager_login(request: Request, email: str, password: str, code: str,
                         remember: bool = True):
    """The "Sign in with Forager" path: confirm the account credentials (and the
    account's 2FA, which the cloud enforces) against the linked account, then
    open the normal local session on success."""
    email = (email or "").strip()
    password = password or ""
    if code and not password:
        held = _held_forager(request)
        if held is None:
            _drop_forager(request)
            return _render_login(request, status_code=400, forager_open=True,
                                 forager_error="That took too long. Enter your Forager email and password again.")
        email, password = held
    if not settings.cloud_linked():
        return _render_login(request, status_code=400,
                             forager_error="This device is not connected to Forager yet.")
    if not email or not password:
        return _render_login(request, status_code=400,
                             forager_email=email,
                             forager_error="Enter your Forager email and password.")
    base = settings.cloud_base_url.rstrip("/")
    headers = {"Authorization": f"Bearer {settings.cloud_instance_token}",
               "X-Device-Version": APP_VERSION,
               "X-Device-Mode": settings.deployment_mode or "server"}
    try:
        async with httpx.AsyncClient(timeout=_CLOUD_TIMEOUT) as client:
            r = await client.post(f"{base}/v1/instance/verify-login",
                                  headers=headers,
                                  json={"email": email, "password": password,
                                        "totp": (code or "").strip()})
    except httpx.HTTPError:
        # Honest degraded error: keep the email and the waiting code step, so
        # a retry is short. The password is never written back into the page.
        if code:
            _hold_forager(request, email, password)
        return _render_login(
            request, status_code=502, forager_email=email,
            forager_need_code=bool(code),
            forager_error=("Forager could not be reached. Check the internet "
                           "connection and try again, or use your device password."))
    body = _json_or_empty(r)
    if r.status_code == 200 and body.get("ok"):
        refused = _forager_outside_refusal(request, body)
        _drop_forager(request)
        if refused is not None:
            return refused
        return _open_forager_session(request, body, remember)
    err = body.get("error", "")
    if err in ("totp_required", "totp_invalid"):
        _hold_forager(request, email, password)
        if err == "totp_required":
            return _render_login(
                request, status_code=401, forager_email=email, forager_need_code=True,
                forager_notice="Enter the code from your authenticator app to finish.")
        return _render_login(
            request, status_code=401, forager_email=email, forager_need_code=True,
            forager_error="That code did not match. Try again.")
    _drop_forager(request)
    return _render_login(request, status_code=401, forager_email=email,
                        forager_error="That email or password was not right.")


@router.get("/login", response_class=HTMLResponse)
async def login_page(request: Request, google: str = "", code: str = "",
                     error: str = "", setup: str = ""):
    if not settings.auth_password or (request.session.get("authed")
                                      and auth_state.session_is_current(request.session)):
        return ingress_redirect(request, "/ui/")
    if _totp_step_live(request):
        return _render_login(request, step="totp")
    # The Google unlock legs ride this already-public path: ?google=start
    # leaves for the cloud's sign-in, ?code=... is the cloud's return with the
    # single-use unlock code, and ?error=no-account is its friendly refusal
    # when the Google address has no Forager account.
    if (google == "start" or code) and _oidc_only():
        return _oidc_only_refusal(request)
    if google == "start":
        return _google_unlock_start(request)
    if code:
        return await _google_unlock_return(request, code)
    await _refresh_google_unlock()
    if error == "no-account":
        return _render_login(request, forager_error=_GOOGLE_NO_ACCOUNT_MSG)
    # ?setup=done is the setup wizard handing off right after the password it
    # set went live, so the page says why it is asking.
    return _render_login(request, step="password", setup_done=(setup == "done"))


@router.post("/login")
async def login(request: Request, mode: str = Form(""), password: str = Form(None),
                totp_code: str = Form(None), email: str = Form(None),
                fpass: str = Form(None), fcode: str = Form(None),
                credential: str = Form(None), remember: str = Form(None),
                remember_choice: str = Form(None), trust: str = Form(None),
                trust_choice: str = Form(None)):
    # Throttle brute force against the local password / TOTP (FoodAssistant-7svb).
    # The Forager path is checked by the cloud (its own throttling), so it is not
    # counted here.
    from ..services.rate_limit import login_guard, client_key
    key = client_key(request)
    on_code_step = _totp_step_live(request)
    if mode != "forager" and (login_guard.blocked(key) or (
            on_code_step and login_guard.blocked(_TOTP_DEVICE_KEY))):
        wait = max(login_guard.retry_after(key), login_guard.retry_after(_TOTP_DEVICE_KEY))
        if mode in ("passkey_begin", "passkey_finish"):
            return JSONResponse({"ok": False, "error": (
                f"Too many attempts. Wait about {max(1, wait // 60)} minute(s) "
                "and try again.")}, status_code=429)
        step = "totp" if on_code_step else "password"
        return _render_login(
            request, step=step, status_code=429,
            error=f"Too many attempts. Wait about {max(1, wait // 60)} minute(s) "
                  "and try again.")

    # With the identity provider as the one way in, only the device password
    # from home (and its code step) is left, for when the provider is down.
    if _oidc_only() and (mode in ("passkey_begin", "passkey_finish", "forager")
                         or (not on_code_step and mode != "cancel"
                             and _is_internet_request(request))):
        if mode in ("passkey_begin", "passkey_finish"):
            return JSONResponse({"ok": False, "available": False}, status_code=403)
        return _oidc_only_refusal(request)

    # Passkey sign-in (FoodAssistant-kc2cy). Both legs answer JSON for
    # static/js/pages/login-passkey.js. A passkey checks the person and the
    # device together, so it opens the admin session on its own: no
    # authenticator code after it, from home or from outside.
    if mode == "passkey_begin":
        options = passkeys.authentication_options(settings, request.session,
                                                  request.headers.get("origin", ""))
        if options is None:
            return JSONResponse({"ok": False, "available": False})
        return JSONResponse({"ok": True, "available": True, "options": options})
    if mode == "passkey_finish":
        return await _passkey_finish(request, credential, key)

    # "Start over" on the code step: drop the half-finished sign-in.
    if mode == "cancel":
        request.session.pop("totp_pending", None)
        request.session.pop("pending_role", None)
        request.session.pop("pending_remember", None)
        return ingress_redirect(request, "/ui/login")
    keep = _remember_choice(remember_choice, remember)

    # Step 2: local TOTP challenge (the password was accepted this session).
    if on_code_step:
        code = (totp_code or "").strip()
        if code and (_totp_code_ok(code)
                     or await asyncio.to_thread(_consume_local_recovery, code)):
            role = request.session.get("pending_role", "admin")
            kept = request.session.get("pending_remember", True) is not False
            _open_session(request, role, kept)
            login_guard.reset(key)
            login_guard.reset(_TOTP_DEVICE_KEY)
            response = ingress_redirect(request, "/ui/")
            if not trust_choice or trust:
                _set_trust_cookie(request, response)
            return response
        login_guard.record(key)
        login_guard.record(_TOTP_DEVICE_KEY)
        return _render_login(request, step="totp", status_code=401,
                            error="That code did not match. Try again.")

    # The "Sign in with Forager" form: email + password (+ code) checked against
    # the linked account by the cloud, which owns that account's 2FA.
    if mode == "forager":
        return await _forager_login(request, email, fpass, fcode, keep)

    internet = _is_internet_request(request)

    # Local password (hashed at rest, FoodAssistant-ufwz). The admin password is
    # tried first; a viewer password opens a kitchen-only session instead.
    if settings.auth_password and password and await asyncio.to_thread(
            verify_secret, password, settings.auth_password):
        if not looks_hashed(settings.auth_password):
            try:
                settings.save({"auth_password": password})
            except Exception:
                pass
        if _needs_device_code(request):
            # A second factor is required next: on the LAN because 2FA is on, and
            # over the internet because it is forced there.
            _start_totp_step(request, "admin", keep)
            return _render_login(request, step="totp")
        if internet and not settings.local_2fa_active():
            # No device 2FA to challenge with, so a bare password cannot complete
            # over the internet (FoodAssistant-x1ty). The setup code is the way in
            # for an install reachable only from outside: with this password it
            # opens one session that leads straight to turning two-factor on.
            # The link is offered only while that page takes the code for this
            # request, so it never leads back here.
            from . import setup_code as setup_code_router
            return _render_login(request, status_code=401,
                                 error=_internet_refusal(request),
                                 setup_code_link=setup_code_router.mode_for(request) is not None)
        login_guard.reset(key)
        _open_session(request, "admin", keep)
        return ingress_redirect(request, "/ui/")

    if settings.viewer_password and password and await asyncio.to_thread(
            verify_secret, password, settings.viewer_password):
        if not looks_hashed(settings.viewer_password):
            try:
                settings.save({"viewer_password": password})
            except Exception:
                pass
        # A viewer session has no second factor of its own, so it stays a LAN /
        # loopback login: over the internet it is refused like any bare password.
        # No setup code link here: the code only ever opens an admin session.
        if internet:
            return _render_login(request, status_code=401,
                                 error=_internet_refusal(request))
        login_guard.reset(key)
        _open_session(request, "viewer", keep)
        return ingress_redirect(request, "/ui/")

    login_guard.record(key)
    return _render_login(request, status_code=401, error="Incorrect password.")


def _sign_out(request: Request):
    from ..services import sessions
    sid = request.session.get(sessions.SID_KEY)
    request.session.clear()
    if isinstance(sid, str) and sid:
        # Ends the sign-in itself, so a copy of this browser's cookie stops
        # working too (FoodAssistant-6lbsa).
        sessions.revoke(sid)
    return ingress_redirect(request, "/ui/login")


@router.post("/logout")
def logout_post(request: Request):
    return _sign_out(request)


@router.get("/logout")
def logout(request: Request):
    # Sign Out links are plain links, so GET still signs out. A link on
    # another site cannot: its navigation is marked cross-site.
    if request.headers.get("sec-fetch-site", "") in ("cross-site", "same-site"):
        return ingress_redirect(request, "/ui/")
    return _sign_out(request)


@router.get("/pin", response_class=HTMLResponse)
def pin_page(request: Request):
    # No PIN configured (or not a satellite): nothing to unlock.
    if not settings.pin_lock_active() or settings.pin_unlocked(request.session):
        return ingress_redirect(request, "/ui/")
    return templates.TemplateResponse(request, "pin.html",
        {"request": request, "error": None})


@router.post("/pin/verify")
def pin_verify(request: Request, pin: str = Form(None)):
    if not settings.pin_lock_active():
        return ingress_redirect(request, "/ui/")
    # A short numeric PIN is the most guessable secret in the app, so throttle it
    # (FoodAssistant-7svb).
    from ..services.rate_limit import pin_guard, client_key
    key = client_key(request)
    if pin_guard.blocked(key):
        wait = pin_guard.retry_after(key)
        return templates.TemplateResponse(request, "pin.html",
            {"request": request, "error": (
                f"Too many attempts. Wait about {max(1, wait // 60)} minute(s).")},
            status_code=429)
    if pin and verify_secret(pin.strip(), settings.kiosk_pin):
        pin_guard.reset(key)
        if not looks_hashed(settings.kiosk_pin):
            try:
                settings.save({"kiosk_pin": pin.strip()})
            except Exception:
                pass
        # After the save above: the mark follows the PIN as it is stored.
        settings.pin_mark_unlocked(request.session)
        return ingress_redirect(request, "/ui/")
    pin_guard.record(key)
    return templates.TemplateResponse(request, "pin.html",
        {"request": request, "error": "Incorrect PIN."}, status_code=401)


# First-boot readiness page (FoodAssistant-0m61). On a freshly flashed Pi the
# app serves minutes before its co-hosted inventory service does; this page
# shows honest progress in that gap and hands the browser to the setup wizard
# the moment the backend answers. services/readiness owns the rules: the page
# can only exist on an unconfigured pi_hosted install whose Grocy has never
# answered, and it never comes back once it has.
_first_run_kick_task = None


@router.get("/getting-ready", response_class=HTMLResponse)
async def getting_ready_page(request: Request):
    from ..services import readiness
    kiosk = request.query_params.get("kiosk") == "1"
    if not await readiness.gate_active():
        # Anything but the narrow first-boot window goes straight to setup.
        return ingress_redirect(request, "/setup?kiosk=1" if kiosk else "/setup")
    return templates.TemplateResponse(request, "getting-ready.html", {
        "request": request,
        "kiosk": kiosk,
    })


@router.get("/getting-ready/status")
async def getting_ready_status():
    """Poll target for the readiness page. Once the inventory service answers,
    kick the zero-touch provisioner immediately (instead of waiting for its
    next scheduled retry) so the wizard the page hands off to finds a
    connected inventory as soon as possible."""
    from ..services import readiness
    st = await readiness.status()
    if st["grocy_serving"] and not st["grocy_connected"] \
            and not settings.is_satellite():
        global _first_run_kick_task
        if _first_run_kick_task is None or _first_run_kick_task.done():
            import asyncio
            from ..services.first_run import startup_first_run
            _first_run_kick_task = asyncio.create_task(
                startup_first_run(attempts=10, delay=5.0, initial_delay=0))
    return st


@router.get("/", response_class=HTMLResponse)
async def ui_index(request: Request):
    """Land on whatever page leads the nav menu, not a hardcoded one
    (Pantry Raider). When the user moves another page (e.g. the Start Page) to
    the top, /ui shows that instead of the inventory dashboard. Only redirects to
    an internal ui/ page, and never to the inventory root, to avoid a loop."""
    from ..navigation import first_visible_href
    href = (first_visible_href() or "ui/").strip()
    target = href.rstrip("/")
    if target and target != "ui" and target.startswith("ui/"):
        # Carry the query string across (FoodAssistant-r4kt). The appliance's
        # kiosk service always boots http://localhost/ui/?kiosk=1, and that
        # flag is what latches kiosk mode in the browser: the panel's touch
        # CSS and its safe-area insets both hang off it. Dropping the query
        # here meant the page that actually runs the script never saw
        # ?kiosk=1, so a panel whose browser storage had been cleared came up
        # as a plain desktop browser: content off the edges, and the install-
        # the-app bar offering to install the app onto the app. This only
        # started biting when the home page became a redirect (before the nav
        # work /ui rendered the dashboard in place and the query was moot).
        dest = "/" + target
        if request.url.query:
            dest += "?" + request.url.query
        return ingress_redirect(request, dest)
    return await inventory_page(request)


@router.get("/inventory", response_class=HTMLResponse)
async def inventory_page(request: Request):
    categories = all_categories()
    return templates.TemplateResponse(request, "inventory.html", {
        "request": request,
        "active": "inventory",
        "message": request.query_params.get("msg"),
        "message_type": request.query_params.get("msg_type", "success"),
        # Movable categories (built-in + custom) and the always-on "other" panel
        "categories": categories,
        "panels": categories + [{**OTHER, "custom": False}],
        "grocy_url": settings.grocy_link_url(),
    })


@router.get("/add", response_class=HTMLResponse)
async def add_page(request: Request):
    # Manage Pantry: one page, four scanner-mode tabs (stock up, use stock,
    # shopping list, audit). The tabs are the shared scanner mode itself, so
    # the page, the USB scanner routing, and the Stream Deck key always agree.
    from ..services import stemma
    # A NeoKey pad beside the screen (FoodAssistant-3alc) lets the kiosk stand
    # the mode tiles up as a column lined up with the physical keys.
    has_neokey = any((d.get("kind") or "").strip().lower() == "neokey"
                     for d in stemma.configured_devices())
    return templates.TemplateResponse(request, "add.html", {
        "request": request,
        "active": "add",
        "has_neokey": has_neokey,
    })


def _may_admin(request: Request, path: str) -> bool:
    """Whether this visitor may POST to an admin route on this install.

    A Bandit's inbox is its main server's, and so are the keys and settings
    its items talk about, so a Bandit never offers these buttons."""
    if settings.is_satellite():
        return False
    try:
        from ..services import access
        decision = access.decide(access.principal(request), "POST", path,
                                 "admin", access.snapshot(request))
        return decision.action in ("serve", "serve_grace")
    except Exception:
        return False


def _may_manage_keys(request: Request) -> bool:
    """Whether this visitor may remove a key from an inbox item."""
    return _may_admin(request, "/api/credentials")


@router.get("/pending", response_class=HTMLResponse)
async def pending_page(request: Request):
    return templates.TemplateResponse(request, "pending.html", {
        "request": request,
        "active": "pending",
        "manages_keys": _may_manage_keys(request),
        # May turn kitchen history off from its inbox notice (FoodAssistant-p3ind).
        "manages_settings": _may_admin(request, "/setup/save"),
    })


@router.get("/recipes", response_class=HTMLResponse)
async def recipes_page(request: Request):
    from ..services import recipe_catalogs, recipe_source
    backend = recipe_source.active_backend()
    return templates.TemplateResponse(request, "recipes.html", {
        "request": request,
        "active": "recipes",
        "mealie_configured": settings.mealie_configured(),
        "mealie_url": settings.mealie_link_url(),
        # Native recipe store (FoodAssistant-zwwe): the page works with no
        # Mealie at all when the backend is native, and offers the one-click
        # Mealie migration while a Mealie is still connected.
        "recipes_backend": backend,
        "recipes_enabled": backend == "native" or settings.mealie_configured(),
        "library_name": "Mealie" if backend == "mealie" else "My Recipes",
        # Whether the Share-to-community action and the community source show
        # (FoodAssistant-l2hk): the install must be linked to a Forager account.
        "forager_linked": settings.cloud_linked(),
        "forager_recipes_active": settings.forager_recipes_active(),
        "recipe_catalogs_enabled": bool(recipe_catalogs.enabled()),
        # Pre-fill "who to credit" in the share hub with the user-chosen device
        # name when one is set; auto-detected hostnames make poor credits, so
        # only the explicit setting is used and the field stays editable.
        "share_attribution_default": (settings.device_hostname or "").strip(),
    })


@router.get("/cook", response_class=HTMLResponse)
async def cook_page(request: Request):
    from ..services import recipe_catalogs, recipe_source
    backend = recipe_source.active_backend()
    return templates.TemplateResponse(request, "cook.html", {
        "request": request,
        "active": "cook",
        # The recipe library is built in, so the page always works; the Mealie
        # link and "save to" labels follow the active backend.
        "recipes_backend": backend,
        "library_name": "Mealie" if backend == "mealie" else "My Recipes",
        "mealie_url": settings.mealie_link_url() if backend == "mealie" else None,
        "recipe_catalogs_enabled": bool(recipe_catalogs.enabled()),
    })


@router.get("/current-recipe", response_class=HTMLResponse)
async def current_recipe_page(request: Request):
    from ..services import recipe_source, screens
    backend = recipe_source.active_backend()
    return templates.TemplateResponse(request, "current-recipe.html", {
        "request": request,
        "active": "current_recipe",
        "recipes_backend": backend,
        "mealie_url": settings.mealie_link_url() if backend == "mealie" else None,
        # A tablet in Pantry Raider mode shows the recipe it is cooking (its
        # own, else the kitchen's), the one its cook mode and voice follow.
        "tablet": (bool(screens.app_session_screen(request.session))
                   and not settings.is_satellite()),
    })


@router.get("/recipes-in-progress")
async def recipes_in_progress_page(request: Request):
    """The In Progress view was merged into the 'On the Line' page (current
    recipe), which now shows every recipe in progress with a course selector.
    Kept as a redirect so old links/bookmarks still land somewhere (i8hz)."""
    # Relative to /ui/, so it works under an Ingress prefix too.
    return RedirectResponse(url="current-recipe", status_code=307)


@router.get("/mealplan", response_class=HTMLResponse)
async def mealplan_page(request: Request):
    from ..services import recipe_source
    return templates.TemplateResponse(request, "mealplan.html", {
        "request": request,
        "active": "mealplan",
        # Where the plan lives: "native" (Pantry Raider's own table, the
        # default) or "mealie". Follows the recipe backend, since plan entries
        # reference the recipe library.
        "mealplan_backend": recipe_source.active_backend(),
        "mealie_url": settings.mealie_link_url(),
    })


@router.get("/shopping", response_class=HTMLResponse)
async def shopping_page(request: Request):
    from ..services import shopping_source
    return templates.TemplateResponse(request, "shopping.html", {
        "request": request,
        "active": "shopping",
        # Where the list lives: "grocy" (next to the inventory, the default)
        # or "mealie" (installs still running their recipes there).
        "shopping_backend": shopping_source.active_backend(),
        "mealie_url": settings.mealie_link_url(),
    })


def _best_by_words(best_before_date: str | None) -> str:
    """"best by Oct 25" for an Expiring row's questions, written the way the
    Inventory page writes a row's date (the year only when it is far off),
    or "" for a row without a readable date. Pure."""
    from datetime import date
    try:
        day = date.fromisoformat(best_before_date or "")
    except ValueError:
        return ""
    text = f"{day:%b} {day.day}"
    if abs((day - date.today()).days) > 300:
        text += f", {day.year}"
    return f"best by {text}"


@router.get("/expiring", response_class=HTMLResponse)
async def expiring_page(request: Request, days: int = 7):
    from ..services.grocy import is_hard_expiry
    from ..services.waste import load_waste
    grocy = GrocyClient()
    grocy_error = None
    grocy_hint = None
    grocy_repairable = False
    waste = None
    try:
        # One row per product, place and best-by date, so a row's buttons
        # take only the stock it shows (get_expiring_by_date).
        items = await grocy.get_expiring_by_date(days)
    except Exception as e:
        # Keep the page shell up during a Grocy outage, but say so honestly:
        # an empty list would read as "all clear" (FoodAssistant-2cmm). A
        # Grocy-reported setup problem brings its fix hint along, and the
        # one-click repair where this device can apply it.
        items = []
        failure = error_payload(e)
        grocy_error = (failure["detail"]
                       or "Your inventory is not reachable right now. It will return when it is.")
        grocy_hint = failure.get("hint")
        grocy_repairable = bool(failure.get("repairable"))
    if not grocy_error:
        # A hard expiration date (due_type 2) is a safety date, so the row
        # gets no sniff test chips (FoodAssistant-uqci); consume and toss stay.
        for item in items:
            item["hard_expiry"] = is_hard_expiry(item)
            # The row's date in words for its questions: "best by Oct 25".
            item["best_by_words"] = _best_by_words(item.get("best_before_date"))
        # The waste picture stays None during an outage so the template does
        # not claim "no spoilage recorded" when the truth is unknowable.
        waste = await load_waste(grocy)
    from .expiring import summary_counts
    return templates.TemplateResponse(request, "expiring.html", {
        "request": request,
        "items": items,
        # Counted by product on its soonest row, like /expiring/count and the
        # badge on the nav, not by row.
        "summary": summary_counts(items),
        "waste": waste,
        "grocy_error": grocy_error,
        "grocy_hint": grocy_hint,
        "grocy_repairable": grocy_repairable,
        "days": days,
        "active": "expiring",
        "mealie_configured": settings.mealie_configured(),
        "message": request.query_params.get("msg"),
        "message_type": request.query_params.get("msg_type", "success"),
    })


@router.post("/consume/{product_id}")
async def consume_item(request: Request, product_id: int, amount: float = Form(1.0),
                       name: str = Form(""), location_id: int | None = Form(None),
                       best_before_date: str | None = Form(None),
                       expected_amount: float | None = Form(None)):
    from urllib.parse import quote
    # Refuse what the API route refuses: NaN, infinity, zero or a negative
    # amount would reach Grocy as a nonsense booking.
    if not math.isfinite(amount) or amount <= 0:
        return ingress_redirect(
            request, f"/ui/expiring?msg={quote('Enter an amount more than 0.')}&msg_type=danger")
    grocy = GrocyClient()
    try:
        # Name the product in the toast so it is clear what just left stock
        # (an icon-only button plus a vague toast read wrong, FoodAssistant-w0kh).
        msg = f"{name} marked as consumed." if name.strip() else "Item marked as consumed."
        msg_type = "success"
        if best_before_date and location_id:
            # An Expiring row is the stock of one best-by date in one place,
            # and takes only that, never the product's stock with a later date.
            # With the amount the row showed, a row that changed since the
            # page loaded is left alone (check_expected_amount).
            result = await grocy.consume_stock_group(product_id, amount, location_id,
                                                     best_before_date,
                                                     expected_amount=expected_amount)
            if not result["complete"]:
                msg = (f"Used {result['consumed']:g} of {result['requested']:g} "
                       f"{name.strip() or 'items'}. Grocy would use other stock for the rest.")
                msg_type = "warning"
        else:
            # The Inventory page sends the row's location, so consuming a
            # product kept in two places takes the stock from the row that was
            # tapped (#73).
            await grocy.consume_stock(product_id, amount, location_id=location_id)
    except GrocyError as e:
        if e.kind in ("gone", "group", "changed"):
            # Nothing was used, and the reason is written for the person.
            what = name.strip() or "this item"
            msg = f"Could not mark {what} consumed: {e}"
            msg_type = "warning"
        else:
            msg = f"Error: {e}"
            msg_type = "danger"
    except Exception as e:
        msg = f"Error: {e}"
        msg_type = "danger"
    return ingress_redirect(request, f"/ui/expiring?msg={quote(msg)}&msg_type={msg_type}")


@router.get("/journal", response_class=HTMLResponse)
async def journal_page(request: Request):
    return templates.TemplateResponse(request, "journal.html", {
        "request": request,
        "active": "inventory",
    })


@router.get("/defaults", response_class=HTMLResponse)
def defaults_page(
    request: Request,
    db: Session = Depends(get_db),
):
    rows = db.query(ExpiryDefault).order_by(
        ExpiryDefault.category, ExpiryDefault.name_pattern
    ).all()
    categories = sorted(set(r.category for r in rows))
    return templates.TemplateResponse(request, "defaults.html", {
        "request": request,
        "defaults": rows,
        "categories": categories,
        "active": "defaults",
        "message": request.query_params.get("msg"),
        "message_type": request.query_params.get("msg_type", "success"),
    })


@router.post("/defaults/create")
def create_default(
    request: Request,
    category: str = Form(...),
    name_pattern: str = Form(...),
    storage_type: str = Form(...),
    default_days: int = Form(...),
    notes: Optional[str] = Form(None),
    db: Session = Depends(get_db),
):
    row = ExpiryDefault(
        category=category,
        name_pattern=name_pattern,
        storage_type=storage_type,
        default_days=default_days,
        notes=notes or None,
        priority=1,
    )
    db.add(row)
    db.commit()
    return ingress_redirect(request, "/ui/defaults?msg=Rule+added.")


@router.post("/defaults/{default_id}/update")
def update_default(
    request: Request,
    default_id: int,
    category: str = Form(...),
    name_pattern: str = Form(...),
    storage_type: str = Form(...),
    default_days: int = Form(...),
    notes: Optional[str] = Form(None),
    db: Session = Depends(get_db),
):
    row = db.query(ExpiryDefault).filter(ExpiryDefault.id == default_id).first()
    if row:
        row.category = category
        row.name_pattern = name_pattern
        row.storage_type = storage_type
        row.default_days = default_days
        row.notes = notes or None
        db.commit()
    return ingress_redirect(request, "/ui/defaults?msg=Rule+updated.")


@router.get("/convert", response_class=HTMLResponse)
async def convert_page(request: Request):
    return templates.TemplateResponse(request, "convert.html", {
        "request": request,
        "active": "convert",
        "convert_custom_rows": settings.convert_custom_rows,
    })


@router.get("/scanner-setup", response_class=HTMLResponse)
async def scanner_setup_page(request: Request, model: str = ""):
    """Barcode-scanner setup wizard (FoodAssistant-udpk).

    Shows a scan-engine module's configuration codes one at a time so the reader
    can program itself off the screen. The `model` query parameter picks which
    reader's code sequence to show; a blank or unknown value falls back to the
    reader the saved scanner_type points at, else the recommended default. The
    whole sequence is rendered and the page steps through it client-side, so a
    kiosk and a phone both work with no extra round trips.
    """
    from ..services import scanner_wizard
    from .qr import lan_url_for

    chosen = model or scanner_wizard.default_model_for(settings.scanner_type)
    active = scanner_wizard.get_model(chosen)
    return templates.TemplateResponse(request, "scanner_setup.html", {
        "request": request,
        "active": "scanner_setup",
        "models": scanner_wizard.MODELS,
        "model": active,
        "model_id": active["id"],
        # LAN link to this same wizard, encoded as the mobile-launch QR so a
        # user can run it on a phone by the reader instead of at the kiosk.
        "wizard_lan_url": lan_url_for(request, f"/ui/scanner-setup?model={active['id']}"),
    })


@router.get("/kitchen-guide", response_class=HTMLResponse)
async def kitchen_guide_page(request: Request):
    """Static reference: safe cooking temperatures, doneness, substitutions,
    and technique tips (FoodAssistant-95ad). No backend data required."""
    return templates.TemplateResponse(request, "kitchen_guide.html", {
        "request": request,
        "active": "guide",
    })


@router.get("/timers", response_class=HTMLResponse)
async def timers_page(request: Request, view: str = ""):
    # Time & Temp is one page in three views (FoodAssistant-gg33): the header
    # sub-pill switches via ?view=timers|thermometers (default both). The active
    # nav key follows the view so the right sub-pill lights up.
    view = view if view in ("timers", "thermometers") else "both"
    active = {"timers": "tt_timers", "thermometers": "tt_thermo"}.get(view, "tt_both")
    return templates.TemplateResponse(request, "timers.html", {
        "request": request,
        "active": active,
        "initial_view": view,
    })


@router.get("/cubs", response_class=HTMLResponse)
async def cubs_page(request: Request):
    """The Bandit Cubs flasher page (docs/design/bandit-cub.md). Flashes a Cub
    over USB from the browser with ESP Web Tools (Web Serial), and always offers
    a per-profile firmware download plus a copyable esptool command so a browser
    without Web Serial, or a page opened over an insecure LAN address, still has
    a way through. The ESP Web Tools bundle is self-hosted under static/vendor,
    so the page makes no external requests at runtime."""
    from ..services import cub as cub_svc
    profiles = [
        {
            "id": pid,
            "label": meta["label"],
            "board": meta["board"],
            "chip_family": meta["chip_family"],
            "esptool_chip": meta["esptool_chip"],
            "asset": cub_svc.firmware_asset_name(pid, APP_VERSION),
            "esptool": cub_svc.esptool_command(pid, APP_VERSION),
        }
        for pid, meta in cub_svc.CUB_PROFILES.items()
    ]
    return templates.TemplateResponse(request, "cubs.html", {
        "request": request,
        "active": "cubs",
        "cub_profiles": profiles,
        "cub_version": APP_VERSION,
        # The escape hatch points at the same ESPHome project the prebuilt
        # images are built from, in the public repo.
        "esphome_repo_url": f"https://github.com/{GITHUB_REPO}/tree/main/esphome",
    })


@router.get("/audit", response_class=HTMLResponse)
async def audit_page(request: Request):
    # Pantry audit: pick a storage location, start, then scan items there. The
    # page polls /audit/status and highlights matched, missing, and unexpected
    # items. Read-only: nothing is written to Grocy (FoodAssistant-ugku).
    return templates.TemplateResponse(request, "audit.html", {
        "request": request,
        "active": "audit",
    })


@router.get("/camera", response_class=HTMLResponse)
async def camera_page(request: Request, cam: str = ""):
    # ``cam`` selects which camera to open on load (by index or name); a Stream
    # Deck camera key passes it so pressing the key pulls up the requested feed
    # rather than always camera 0 (FoodAssistant-f230). It falls back to the
    # first camera when empty, out of range, or unknown.
    from ..services.cameras import camera_sources, resolve_camera_index
    cams = settings.streamdeck_cameras
    resp = templates.TemplateResponse(request, "camera.html", {
        "request": request,
        "active": "camera",
        "cameras": camera_sources(cams),
        "initial_index": resolve_camera_index(cams, cam),
    })
    # Never let a kiosk serve a stale copy of this page: the camera list and the
    # display logic change, and a cached page would keep showing an old (broken)
    # version after an update.
    resp.headers["Cache-Control"] = "no-store"
    return resp


@router.get("/camera/diag")
async def camera_diag():
    """One-shot camera diagnostics (JSON), for troubleshooting a blank feed.

    Reports what the server sees (how many cameras, whether HA is configured)
    and, per camera, the resolved entity and the result of actually fetching its
    snapshot from Home Assistant. Tokens are never included.
    """
    from ..services.cameras import resolve_ha_entity, ha_feed, should_relay
    cams = settings.streamdeck_cameras or []
    out = {
        "camera_count": len(cams),
        "ha_base_url_set": bool(settings.streamdeck_ha_base_url),
        "ha_token_set": bool(settings.streamdeck_ha_token),
        "ha_base_url": settings.streamdeck_ha_base_url or "",
        "ha_connected": settings.ha_connected(),
        "ha_via_main_server": settings.fleet_relay_active("ha"),
        "cameras": [],
    }
    for idx, cam in enumerate(cams):
        if not isinstance(cam, dict):
            continue
        entity, base = resolve_ha_entity(cam)
        info = {
            "index": idx,
            "name": cam.get("name", ""),
            "is_ha": bool(entity),
            "entity": entity,
            "has_direct_snapshot": bool(cam.get("snapshot_url")),
        }
        if should_relay(cam):
            # The main server holds this camera's login and fetches it.
            info["relayed"] = True
            out["cameras"].append(info)
            continue
        url, headers = ha_feed(cam, "snapshot")
        if url:
            # Show the upstream path without the token (it is in the header).
            info["upstream"] = url
            try:
                from ..services import egress
                async with egress.guarded_async_client(allow_private=True, timeout=8.0) as c:
                    r = await c.get(url, headers=headers)
                info["fetch_status"] = r.status_code
                info["fetch_bytes"] = len(r.content) if r.status_code == 200 else 0
                info["content_type"] = r.headers.get("content-type", "")
            except Exception as e:
                info["fetch_error"] = str(e)
        out["cameras"].append(info)
    return out


@router.get("/camera/preview")
async def camera_preview(entity: str = "", snapshot_url: str = ""):
    """Proxy a still frame for a not-yet-added camera, so the Cameras setup page
    can preview a discovered camera before adding it (FoodAssistant-kval).

    An HA ``entity`` is fetched server-side with the bearer token; a direct
    ``snapshot_url`` (an IP camera) is redirected to so the browser fetches it."""
    from fastapi.responses import Response
    from ..services.cameras import ha_feed, BLOCKED_HOST_MESSAGE, _feed_media_type
    from ..services import egress
    entity = (entity or "").strip()
    snapshot_url = (snapshot_url or "").strip()
    if entity:
        url, headers = ha_feed({"ha_entity": entity}, "snapshot")
        if url:
            try:
                # allow_private: HA and LAN cameras live on the local network.
                # The guarded client resolves, validates and pins the address at
                # connect time, so it is the only guard needed here: a separate
                # pre-check would resolve DNS on the event loop and could not
                # refuse anything the pinned connect does not already refuse
                # (DNS rebinding, FoodAssistant-wrib).
                async with egress.guarded_async_client(allow_private=True, timeout=8.0) as c:
                    r = await c.get(url, headers=headers)
            except egress.BlockedHostError:
                return JSONResponse({"detail": BLOCKED_HOST_MESSAGE}, status_code=400)
            except Exception as e:
                return JSONResponse({"detail": f"Camera unreachable: {e}"}, status_code=502)
            if r.status_code != 200:
                return JSONResponse({"detail": f"Camera returned HTTP {r.status_code}."}, status_code=502)
            return Response(content=r.content,
                            media_type=_feed_media_type(r.headers.get("content-type"), "image/jpeg"))
    if snapshot_url.startswith(("http://", "https://")):
        # Never let a previewed URL point the server back at itself or an
        # internal-only address (SSRF, FoodAssistant-e9al): the server would
        # otherwise fetch loopback as a trusted local admin, or reach the cloud
        # metadata address. LAN and public camera addresses stay allowed. The
        # guarded client below is that refusal, including an unresolvable host.
        # Fetch server-side rather than redirect: a plain http camera (Frigate,
        # an IP cam) previewed from an https page would be blocked as mixed
        # content, and the browser may not reach a camera the server can
        # (FoodAssistant-p1w5). Pinned connection re-checks the resolved address.
        try:
            async with egress.guarded_async_client(allow_private=True, timeout=8.0) as c:
                r = await c.get(snapshot_url)
        except egress.BlockedHostError:
            return JSONResponse({"detail": BLOCKED_HOST_MESSAGE}, status_code=400)
        except Exception as e:
            return JSONResponse({"detail": f"Camera unreachable: {e}"}, status_code=502)
        if r.status_code != 200:
            return JSONResponse({"detail": f"Camera returned HTTP {r.status_code}."}, status_code=502)
        # Whatever the address answers is shown as a picture, never as a page.
        return Response(content=r.content,
                        media_type=_feed_media_type(r.headers.get("content-type"), "image/jpeg"))
    return JSONResponse({"detail": "Nothing to preview."}, status_code=404)


def _feed_camera(idx: str, name: str):
    """The (index, entry) a camera feed request names, or None.

    The index in the path must be plain digits, the same form the access
    rules match on, so "+1", "-1", "1.0" or " 1" never reaches a camera by a
    path those rules do not recognise."""
    from ..services import cameras
    raw = "" if idx is None else str(idx)
    if not (0 < len(raw) <= 6 and raw.isascii() and raw.isdigit()):
        return None
    cams = settings.streamdeck_cameras or []
    i = cameras.resolve_camera_by_name(cams, int(raw), name)
    if i is None:
        return None
    return i, cams[i]


@router.get("/camera/{idx}/snapshot")
async def camera_snapshot(idx: str, name: str = ""):
    """Proxy a still frame for camera ``idx``.

    Home Assistant, Reolink, and manual cameras with an http(s) snapshot URL
    are all fetched server-side, so no token or login reaches the browser; see
    cameras.snapshot_response. ``name`` (sent by a satellite) picks the camera
    by name, so a list whose order drifted never shows a different camera. On
    a satellite whose main server holds the camera's login, the frame comes
    from the main server.
    """
    from ..services import cameras
    found = _feed_camera(idx, name)
    if found is None:
        return JSONResponse({"detail": "Unknown camera."}, status_code=404)
    i, entry = found
    if cameras.should_relay(entry):
        return await cameras.relay_snapshot(i, entry)
    return await cameras.snapshot_response(entry)


@router.get("/camera/{idx}/stream")
async def camera_stream(idx: str, name: str = ""):
    """Proxy the live MJPEG stream for camera ``idx``.

    Home Assistant streams, and manual streams whose URL carries a login or
    token, are relayed server-side; a clean manual stream redirects to its own
    address. See cameras.stream_response. ``name`` and the satellite relay
    work as for the snapshot.
    """
    from ..services import cameras
    found = _feed_camera(idx, name)
    if found is None:
        return JSONResponse({"detail": "Unknown camera."}, status_code=404)
    i, entry = found
    if cameras.should_relay(entry):
        return await cameras.relay_stream(i, entry)
    return await cameras.stream_response(entry)


@router.get("/start", response_class=HTMLResponse)
async def start_page(request: Request):
    """Optional full-screen on-screen Start Page (Pantry Raider): a launcher grid
    that works like an on-screen Stream Deck. Off by default; when disabled it
    still renders (so the Settings preview link works) but is plain."""
    # Split view hand-off (FoodAssistant-dqpq). The appliance kiosk boots
    # http://localhost/ui/?kiosk=1, which lands here when Glance leads the nav
    # (the default). When the two-pane split view is on, send that kiosk boot
    # to /ui/split instead, so existing kiosks pick the split up with no
    # provisioning change. Only a kiosk-flagged visit is redirected (a phone
    # or desktop browser still gets Glance), and a pane inside the split
    # carries in_split=1 so the Glance pane can never bounce back here in a
    # redirect loop. The split view belongs to this install's own panel, so a
    # tablet signed in as a screen is never sent there.
    if (settings.kiosk_split_enabled
            and request.query_params.get("kiosk")
            and not request.query_params.get("in_split")
            and request.session.get("role") != "screen"):
        return ingress_redirect(request, "/ui/split?kiosk=1")
    from ..services import start_page as sp
    from ..navigation import glance_pages
    from ..templating import wall_profile
    # A wall tablet with its profile on always gets Glance, trimmed to the
    # pages it is used for: this page is its home, whatever the Start Page
    # settings for this install's own display say.
    wall = wall_profile(request)
    # Glance (the default) is a preset of the same layout engine Custom uses
    # (FoodAssistant-7598): the top-level nav pages seed the grid, sized to fit
    # them, and both modes render through the one .start-grid template path.
    # The glance flag only gates the notification-pills row now.
    glance = wall or (getattr(settings, "start_page_mode", "glance") or "glance") != "custom"
    catalog = await sp.fetch_deck_catalog()
    if glance:
        layout = sp.glance_layout(glance_pages(), catalog=catalog)
        keys = len(layout)
    else:
        keys = sp.normalize_key_count(settings.start_page_keys)
        if settings.start_page_layout:
            layout = sp.resolve_layout(settings.start_page_layout, keys, catalog=catalog)
        else:
            # Custom with nothing arranged yet: start from the Glance preset
            # instead of an all-blank grid, so switching modes never lands on
            # an empty home (FoodAssistant-7598).
            layout = sp.glance_layout(glance_pages(), keys=keys, catalog=catalog)
    cols, rows = sp.GRID_SHAPES[keys]
    ctx = {
        "request": request,
        "enabled": settings.start_page_enabled or wall,
        "glance": glance,
        "keys": keys, "cols": cols, "rows": rows, "layout": layout,
        # The live weather/forecast faces show the temperature unit symbol; use
        # the same saved units the deck and the weather page use.
        "weather_units": (settings.streamdeck_weather_units or "f").lower(),
    }
    if wall:
        ctx["wall_lead"], ctx["wall_rest"] = sp.wall_tiles(layout)
    return templates.TemplateResponse(request, "start.html", ctx)


@router.get("/split", response_class=HTMLResponse)
async def split_page(request: Request):
    """Two-pane split view for ultrawide or tall kiosk panels
    (FoodAssistant-dqpq): a minimal wrapper of two same-origin iframes, side
    by side in landscape and stacked in portrait, each pane its own app page.
    Navigation inside a pane stays in that pane naturally (each iframe is its
    own browsing surface); the wrapper never navigates. Renders whether or
    not the setting is on, so the Settings preview link always works."""
    from ..navigation import (split_pane_href, SPLIT_DEFAULT_PRIMARY,
                              SPLIT_DEFAULT_SECONDARY)
    kiosk = bool(request.query_params.get("kiosk"))

    def pane_src(href: str) -> str:
        # in_split=1 marks a framed page so the start route's split redirect
        # never loops; the kiosk flag is passed through so the framed pages
        # latch kiosk mode (touch CSS, on-screen keyboard) like any kiosk page.
        sep = "&" if "?" in href else "?"
        src = f"{href}{sep}in_split=1"
        if kiosk:
            src += "&kiosk=1"
        return src

    primary = split_pane_href(settings.kiosk_split_primary,
                              SPLIT_DEFAULT_PRIMARY)
    secondary = split_pane_href(settings.kiosk_split_secondary,
                                SPLIT_DEFAULT_SECONDARY)
    return templates.TemplateResponse(request, "split.html", {
        "request": request,
        "primary_src": pane_src(primary),
        "secondary_src": pane_src(secondary),
        "lock_primary": settings.kiosk_split_lock_primary,
        "kiosk": kiosk,
    })


@router.get("/start/glance-seed")
async def start_glance_seed():
    """The Glance arrangement as stored-layout tokens (plus its grid size), so
    the Settings Custom editor can start from the current home instead of a
    blank grid when there is no saved layout yet (FoodAssistant-7598)."""
    from ..services import start_page as sp
    from ..navigation import glance_pages
    catalog = await sp.fetch_deck_catalog()
    pages = glance_pages()
    keys = sp.glance_key_count(len(pages))
    return JSONResponse({"ok": True, "keys": keys,
                         "layout": sp.glance_seed_tokens(pages, keys, catalog=catalog)})


@router.post("/start/fire/{key_name}")
async def start_fire(key_name: str, long: bool = False):
    """Execute a deck-only Start Page key server-side (HA toggle, media, macro,
    or a built-in ha_1..ha_5 slot key). Always answers 200 with a toastable
    {ok, detail} so the Start Page can report the outcome inline."""
    from ..services import start_actions
    return JSONResponse(await start_actions.fire_key(key_name, long=long, source="screen"))


@router.get("/start/suggested")
async def start_suggested(request: Request, db: Session = Depends(get_db)):
    """Suggested Custom Buttons (FoodAssistant-1a8h): quick-add buttons the
    Start Page and Stream Deck editors can offer based on what the user
    actually does (groceries bought often, recipes cooked often). Shared by
    both editors, so a suggestion accepted or dismissed in one disappears from
    the other too. Never fails the page: Grocy/Mealie being down, or any
    lookup error, degrades to an empty list rather than a 500."""
    from ..services import cook_counts, suggested_actions as sa

    grocery_signals: list = []
    try:
        rows = await GrocyClient().get_stock_log(limit=500)
        grocery_signals = sa.rank_grocery_purchases(rows)
    except Exception:
        grocery_signals = []

    cook_signals: list = []
    try:
        cook_signals = sa.rank_cook_counts(
            await run_in_threadpool(cook_counts.top_counts, db, min_count=2))
    except Exception:
        cook_signals = []

    existing_shopping_items = {
        str(ov.get("item") or "").strip()
        for ov in (settings.streamdeck_key_overrides or [])
        if isinstance(ov, dict) and ov.get("type") == "shopping_add" and ov.get("item")
    }
    # The physical deck's own saved layout (built-in tokens like "cook") lives
    # in the controller's config.toml on a Pi, not in settings, so only the
    # Start Page layout is checked here; a "cook" button already on a physical
    # deck but not the Start Page is still offered once, harmlessly (accepting
    # it just adds a second shortcut to it).
    existing_layout_tokens = {str(tok) for tok in (settings.start_page_layout or []) if tok}

    suggestions = sa.build_suggestions(
        grocery_signals, cook_signals,
        existing_shopping_items=existing_shopping_items,
        existing_layout_tokens=existing_layout_tokens,
        dismissed_ids=settings.start_page_suggestions_dismissed or [],
    )
    return JSONResponse({"ok": True, "suggestions": suggestions})


@router.post("/start/suggested/dismiss")
async def start_suggested_dismiss(payload: dict = None):
    """Hide a suggestion by id. Persisted in settings so it stays dismissed
    across restarts and shows the same in both editors (FoodAssistant-1a8h)."""
    sid = str((payload or {}).get("id") or "").strip()
    if not sid:
        return JSONResponse({"ok": False, "detail": "Missing suggestion id."}, status_code=400)
    current = list(settings.start_page_suggestions_dismissed or [])
    if sid not in current:
        current.append(sid)
        settings.save({"start_page_suggestions_dismissed": current})
    return JSONResponse({"ok": True, "dismissed": current})


@router.get("/weather", response_class=HTMLResponse)
async def weather_page(request: Request):
    # Full-screen forecast for the kiosk. Opened by the Stream Deck weather and
    # forecast keys, and reachable from the nav. Uses the same location/units the
    # deck weather widget uses (streamdeck_weather_location/units); a blank
    # location lets the forecast service auto-detect from the device IP.
    return templates.TemplateResponse(request, "weather.html", {
        "request": request,
        "active": "weather",
        "weather_location": settings.streamdeck_weather_location or "",
        "weather_units": settings.streamdeck_weather_units or "f",
        "weather_api_base": settings.weather_api_base or "",
    })


@router.get("/weather/data")
async def weather_data(location: str | None = None, units: str | None = None):
    """Server-side forecast for the kiosk weather page and the Stream Deck
    weather tiles (FoodAssistant-afqd, 34k7).

    Fetches Open-Meteo first (honouring weather_api_base) with wttr.in as the
    fallback, so neither surface depends on a single flaky provider or the
    kiosk's own internet access. ``location`` and ``units`` override the saved
    ones (per-key deck overrides carry their own). Returns {ok, forecast} or
    {ok: false, error} with the reason it failed, so callers can show
    something actionable.

    Results go through a shared in-process TTL cache keyed by (location,
    units), so several deck tiles plus the weather page cost one upstream
    fetch per location per window instead of one each (FoodAssistant-17tb)."""
    from ..services import weather as weather_svc
    loc = location if location is not None else (settings.streamdeck_weather_location or "")
    u = (units or "").strip().lower()
    if u not in ("f", "c"):
        u = settings.streamdeck_weather_units or "f"
    forecast, error = await weather_svc.fetch_forecast_cached(loc, u)
    if forecast is None:
        return {"ok": False, "error": error, "location": loc}
    # 12/24-hour setting: re-read the hourly strip and sunrise/sunset labels
    # without touching the cached copy, so the page and the deck tiles agree
    # with every other clock in the kitchen.
    forecast = weather_svc.apply_clock_format(forecast, settings.clock_format)
    cur = forecast.get("current") or {}
    # A light, food-themed line under the current conditions. It rotates by
    # day-of-year, so the same forecast reads a little differently tomorrow.
    forecast["note"] = weather_svc.forecast_insight(cur)
    return {"ok": True, "forecast": forecast, "location": loc}


@router.get("/screensaver/photos")
async def screensaver_photos():
    """Photo list for the screensaver slideshow (FoodAssistant-5w4m, af1l).

    Returns {ok, photos, urls}: `urls` is the list of ready-to-use image src
    strings the saver plays, from the configured photo source (a folder, an
    Immich album, or direct links); `photos` keeps the legacy bare-name shape
    for the built-in USB source. With the built-in source on a Pi appliance
    the attached flash drive is only visible to the host, so names come from
    the bridge (GET /usb/photos). Never raises; any failure is an empty list
    and the screensaver falls back to the bouncing logo."""
    from ..services import photo_source as ps
    photos: list = []
    source = ps.normalize_photo_source(settings.photo_source)
    if source != "built-in":
        urls = await ps.list_photos(settings)
    else:
        urls = []
        if settings.is_pi_appliance():
            from ..services.usb_backup import _bridge_get
            data = await _bridge_get("/usb/photos")
            got = data.get("photos") if isinstance(data, dict) else None
            if isinstance(got, list):
                photos = [n for n in got if isinstance(n, str)]
                urls = ["ui/screensaver/photo?name=" + _quote(n) for n in photos]
    # A short cache keeps repeated saver starts cheap without hiding a newly
    # plugged-in drive or freshly dropped photo for long.
    return JSONResponse({"ok": True, "photos": photos, "urls": urls},
                        headers={"Cache-Control": "private, max-age=60"})


@router.get("/screensaver/photo/local")
async def screensaver_photo_local(name: str = ""):
    """Serve one image from the configured photos folder (FoodAssistant-af1l).

    Traversal-guarded: only a bare image file name directly inside the
    folder is served (safe_photo_path rejects separators, dot-dot, hidden
    files, and non-image extensions), so the route can never read outside
    the photos folder."""
    from fastapi.responses import FileResponse
    from ..services import photo_source as ps
    if ps.normalize_photo_source(settings.photo_source) != "folder":
        return JSONResponse({"detail": "Photo not found."}, status_code=404)
    target = ps.safe_photo_path(ps.effective_photo_folder(settings), name)
    if target is None:
        return JSONResponse({"detail": "Photo not found."}, status_code=404)
    return FileResponse(target,
                        headers={"Cache-Control": "private, max-age=3600"})


@router.get("/screensaver/photo/immich")
async def screensaver_photo_immich(id: str = ""):
    """Proxy one Immich asset preview for the slideshow (FoodAssistant-af1l).

    The app fetches the preview-size thumbnail with the stored API key, so
    the key never reaches the browser and the kiosk never pulls full-size
    originals over the LAN. Cached an hour like the USB photo proxy."""
    from ..services import photo_source as ps
    base = (settings.immich_base_url or "").strip().rstrip("/")
    key = settings.immich_api_key or ""
    if (ps.normalize_photo_source(settings.photo_source) != "immich"
            or not base or not key
            or not ps._IMMICH_ID_RE.match(id or "")):
        return JSONResponse({"detail": "Photo not found."}, status_code=404)
    import httpx
    from fastapi.responses import Response
    try:
        async with httpx.AsyncClient(timeout=20.0) as c:
            r = await c.get(f"{base}/api/assets/{_quote(id)}/thumbnail",
                            params={"size": "preview"},
                            headers=ps.immich_headers(key))
    except Exception as e:
        return JSONResponse({"detail": f"Photo unavailable: {e.__class__.__name__}"},
                            status_code=502)
    if r.status_code != 200:
        return JSONResponse({"detail": "Photo not found."}, status_code=404)
    return Response(content=r.content,
                    media_type=_image_media_type(r.headers.get("content-type")),
                    headers={"Cache-Control": "private, max-age=3600"})


class PhotoSourceTest(BaseModel):
    """Candidate photo-source values from the settings form (unsaved)."""
    photo_source: str = ""
    photo_folder: str = ""
    immich_base_url: str = ""
    immich_api_key: str = ""   # blank = the stored key, for the stored address only
    immich_album_id: str = ""
    photo_urls: str = ""


_IMMICH_NEW_SERVER_KEY_MSG = ("Enter the API key to test a different Immich address. "
                              "The saved key is only used with the saved address.")


@router.post("/screensaver/photos/test")
async def screensaver_photos_test(payload: PhotoSourceTest):
    """Try the photo-source values currently in the form (FoodAssistant-af1l).

    Counts what the source would play without saving anything, so a wrong
    folder path or Immich key shows up before it ever reaches the kiosk.
    Returns {ok, count, sample}: `sample` is a src usable as a thumbnail
    when one can work pre-save (a direct link always can; folder and Immich
    previews go through routes that read SAVED settings, so the sample is
    only returned when the tested values match the stored ones)."""
    from pathlib import Path
    from ..services import photo_source as ps
    source = ps.normalize_photo_source(payload.photo_source)
    count, sample, detail = 0, "", ""
    if source == "urls":
        urls = ps.parse_photo_urls(payload.photo_urls)
        count = len(urls)
        sample = urls[0] if urls else ""
        if not count:
            detail = "No usable links found. One direct http(s) image link per line."
    elif source == "folder":
        folder = Path(payload.photo_folder.strip()) if payload.photo_folder.strip() \
            else Path(settings.data_dir) / "photos"
        names = ps.list_folder_photos(folder)
        count = len(names)
        if not folder.is_dir():
            detail = f"Folder does not exist yet: {folder}"
        elif not count:
            detail = f"No images found in {folder}."
        elif (ps.normalize_photo_source(settings.photo_source) == "folder"
                and folder == ps.effective_photo_folder(settings)):
            sample = ps.folder_photo_src(names[0])
    elif source == "immich":
        # A blank key field means the saved key, which only ever goes to the
        # saved server: the address comes from the form, and anyone who can
        # open a kitchen page could otherwise send the saved key anywhere.
        same_server = (payload.immich_base_url.strip().rstrip("/")
                       == (settings.immich_base_url or "").strip().rstrip("/"))
        key = payload.immich_api_key or (settings.immich_api_key if same_server else "") or ""
        if not key and not same_server and settings.immich_api_key:
            return {"ok": False, "source": source, "count": 0, "sample": "",
                    "detail": _IMMICH_NEW_SERVER_KEY_MSG}
        ids = await ps.immich_album_asset_ids(
            payload.immich_base_url, key, payload.immich_album_id)
        ps.invalidate_immich_cache()   # a test must never serve stale results
        count = len(ids)
        if not count:
            detail = ("No photos found. Check the server URL, the API key, "
                      "and the album id (the last part of the album's URL).")
        elif (ps.normalize_photo_source(settings.photo_source) == "immich"
                and not payload.immich_api_key
                and payload.immich_base_url.strip().rstrip("/")
                == (settings.immich_base_url or "").strip().rstrip("/")):
            sample = ps.immich_photo_src(ids[0])
    else:
        detail = "The built-in source plays the USB drive on a Pi appliance; nothing to test here."
    return {"ok": count > 0, "source": source, "count": count,
            "sample": sample, "detail": detail}


@router.get("/screensaver/photo")
async def screensaver_photo(name: str = ""):
    """Proxy one slideshow image from the bridge (GET /usb/photo).

    The bridge does the path-safety and size checks; this just relays the
    bytes. Cached for an hour so the kiosk browser does not refetch the same
    photo on every slideshow cycle."""
    if not settings.is_pi_appliance() or not name:
        return JSONResponse({"detail": "Photo not found."}, status_code=404)
    from fastapi.responses import Response
    from ..services.usb_backup import _BRIDGE
    from ..services.bridge import bridge_client
    try:
        # Token-carrying client so the photo proxy survives token enforcement
        # (FoodAssistant-ow4f).
        async with bridge_client(timeout=20.0) as c:
            r = await c.get(f"{_BRIDGE}/usb/photo", params={"path": name})
    except Exception as e:
        return JSONResponse({"detail": f"Photo unavailable: {e.__class__.__name__}"},
                            status_code=502)
    if r.status_code != 200:
        return JSONResponse({"detail": "Photo not found."}, status_code=404)
    return Response(content=r.content,
                    media_type=_image_media_type(r.headers.get("content-type")),
                    headers={"Cache-Control": "private, max-age=3600"})


@router.get("/nutrition", response_class=HTMLResponse)
async def nutrition_page(request: Request):
    """Food-intake / nutrition tracker (FoodAssistant-e6qt)."""
    return templates.TemplateResponse(request, "nutrition.html", {
        "request": request,
        "active": "nutrition",
        "ai_configured": settings.ai_configured(),
    })


@router.get("/about", response_class=HTMLResponse)
async def about_page(request: Request):
    return templates.TemplateResponse(request, "about.html", {
        "request": request,
        "active": "about",
        "buymeacoffee_url": BUYMEACOFFEE_URL,
    })


@router.post("/defaults/{default_id}/delete")
def delete_default(request: Request, default_id: int, db: Session = Depends(get_db)):
    row = db.query(ExpiryDefault).filter(ExpiryDefault.id == default_id).first()
    if row:
        db.delete(row)
        db.commit()
    return ingress_redirect(request, "/ui/defaults?msg=Rule+deleted.&msg_type=warning")
