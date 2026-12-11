"""Account, session, history, quota and OAuth routes."""

import logging
import re
from types import SimpleNamespace
from urllib.parse import urlsplit

from email_validator import EmailNotValidError, validate_email
from fastapi import BackgroundTasks, FastAPI, HTTPException, Request, Response
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field
from sqlalchemy.exc import IntegrityError

from .. import auth, mail, oauth, ratelimit, tiers
from ..config import Settings
from ..logging_setup import log

logger = logging.getLogger("hotload.accounts")


class Credentials(BaseModel):
    email: str = Field(max_length=320)
    password: str = Field(min_length=1, max_length=128)


class Token(BaseModel):
    token: str = Field(max_length=1024)


class Forgot(BaseModel):
    email: str = Field(max_length=320)


class Reset(BaseModel):
    token: str = Field(max_length=1024)
    password: str = Field(min_length=1, max_length=128)


VERIFY_MAX_AGE = 3 * 24 * 3600
RESET_MAX_AGE = 3600


class DeleteAccount(BaseModel):
    password: str | None = Field(default=None, max_length=128)


def _email(raw: str) -> str:
    try:
        return validate_email(raw.strip(), check_deliverability=False).normalized.lower()
    except EmailNotValidError as exc:
        raise HTTPException(422, "Enter a valid email address") from exc


def add_account_routes(app: FastAPI, settings: Settings, client_ip) -> None:
    oauth_client = oauth.build(settings)

    def write_cookie(response: Response, user, session_id: str | None) -> None:
        response.set_cookie(auth.COOKIE, app.state.sessions.issue(user.id, user.session_epoch, session_id),
                            max_age=auth.MAX_AGE, httponly=True, samesite="lax", secure=settings.secure_cookies, path="/")

    async def set_cookie(response: Response, request: Request, user) -> None:
        """Sign this browser in: a new row in the device list, and a cookie that names it."""
        row = await app.state.db.start_session(user.id, auth.describe_agent(request.headers.get("user-agent")),
                                               auth.coarse_network(client_ip(request)), auth.MAX_AGE)
        write_cookie(response, user, row.id)

    async def current_user(request: Request):
        """The signed-in user for a cookie session, or None.

        A request that carries an `Authorization: Bearer hl_...` header authenticates only through that key
        (see keys.authenticate); the cookie is deliberately ignored so a cookie can never ride along with a key.
        """
        if request.headers.get("authorization", "").lower().startswith("bearer hl_"):
            return None
        session = app.state.sessions.read(request.cookies.get(auth.COOKIE))
        if session is None:
            return None
        uid, epoch, sid = session
        if sid is None:  # a cookie from before the device list: valid until it expires or the epoch moves
            user = await app.state.db.user_by_id(uid)
        else:
            found = await app.state.db.session_user(sid, uid)
            if found is None:
                return None  # signed out from the device list (or by signing out everywhere)
            user, row = found
        if user is None or user.session_epoch != epoch:
            return None  # a bumped epoch revokes it
        if sid is not None:
            request.state.session_id = sid
            await app.state.db.touch_session(row, auth.coarse_network(client_ip(request)))
        return user
    app.state.current_user = current_user

    async def require_user(request: Request):
        user = await current_user(request)
        if user is None:
            raise HTTPException(401, "Sign in required")
        return user

    def view(user) -> dict:
        t = tiers.tier_for(user)
        return {"id": user.id, "email": user.email, "tier": tiers.effective_name(user),
                "tier_expires": user.tier_expires if tiers.effective_name(user) != "free" else None,
                "is_admin": bool(user.is_admin), "has_password": bool(user.password_hash),
                "email_verified": bool(user.email_verified),
                "provider": user.oauth_provider, "limits": _limits(t)}

    def _limits(t: tiers.Tier) -> dict:
        return {"jobs_per_12h": t.jobs_per_window, "max_minutes": t.max_duration // 60, "batch_size": t.batch_size,
                "trim_video": t.trim_video, "audio_tracks": t.audio_tracks, "enforced": settings.quotas_enabled,
                "live_minutes": t.live_minutes if settings.quotas_enabled else settings.max_live_minutes,
                "scheduled": (t.scheduled_max if settings.quotas_enabled else settings.max_scheduled_per_user)
                if settings.scheduled_enabled else 0}

    def link(path: str, token: str) -> str:
        # The token sits in the URL fragment: browsers never send it to servers, proxies, logs or Referer headers.
        return f"{settings.public_url.rstrip('/')}{path}#token={token}"

    def queue_verification(background: BackgroundTasks, user) -> None:
        mailer = app.state.mailer
        if mailer is None or user.email_verified:
            return
        token = app.state.tokens.issue("verify", user.id, user.email)
        background.add_task(mailer.send, user.email, *mail.verify_message(link("/account/verify/", token)))

    @app.post("/api/v1/auth/verify/send", status_code=202)
    async def send_verification(request: Request, background: BackgroundTasks):
        user = await require_user(request)
        if app.state.mailer is None:
            raise HTTPException(503, "Email is not set up on this server")
        if user.email_verified:
            return {"sent": False, "verified": True}
        if not await ratelimit.allow(app.state.redis, f"verifysend:{user.id}", 5, 3600):
            raise HTTPException(429, "Too many requests, try again later")
        queue_verification(background, user)
        return {"sent": True, "verified": False}

    @app.post("/api/v1/auth/verify")
    async def verify_email(body: Token, request: Request):
        # POST, not GET: link scanners and prefetchers open links, and must not be able to consume or trigger anything.
        if not await ratelimit.allow(app.state.redis, f"verify:{client_ip(request)}", 30, 900):
            raise HTTPException(429, "Too many attempts, try again later")
        read = app.state.tokens.read("verify", body.token, VERIFY_MAX_AGE)
        if read is None or not await app.state.db.mark_email_verified(read[0], read[1]):
            raise HTTPException(400, "This link is invalid or has expired")
        return {"verified": True}

    @app.post("/api/v1/auth/password/forgot", status_code=202)
    async def forgot_password(body: Forgot, request: Request, background: BackgroundTasks):
        if app.state.mailer is None:
            raise HTTPException(503, "Password reset is not available on this server")
        ip = client_ip(request)
        try:
            email = _email(body.email)
        except HTTPException:
            email = None
        # Every outcome returns the same answer, so this cannot be used to learn which addresses have accounts.
        allowed = await ratelimit.allow(app.state.redis, f"forgotip:{ip}", 10, 3600)
        if email and allowed and await ratelimit.allow(app.state.redis, f"forgot:{email}", 3, 3600):
            user = await app.state.db.user_by_email(email)
            if user is not None and user.password_hash:  # sign-in-with-provider accounts have no password to reset
                token = app.state.tokens.issue("reset", user.id, auth.fingerprint(user.password_hash))
                background.add_task(app.state.mailer.send, user.email, *mail.reset_message(link("/account/reset/", token)))
        return {"ok": True}

    @app.post("/api/v1/auth/password/reset")
    async def reset_password(body: Reset, request: Request, response: Response):
        if not await ratelimit.allow(app.state.redis, f"reset:{client_ip(request)}", 20, 900):
            raise HTTPException(429, "Too many attempts, try again later")
        if len(body.password) < 10:
            raise HTTPException(422, "Password must be at least 10 characters")
        read = app.state.tokens.read("reset", body.token, RESET_MAX_AGE)
        user = await app.state.db.user_by_id(read[0]) if read else None
        if user is None or not user.password_hash or not auth.safe_equal(read[1], auth.fingerprint(user.password_hash)):
            raise HTTPException(400, "This link is invalid or has expired")
        if not await app.state.db.reset_password(user.id, user.password_hash, auth.hash_password(body.password)):
            raise HTTPException(400, "This link is invalid or has expired")  # lost a race with another use of the same link
        # Every earlier session ended (epoch bump); sign this browser in fresh.
        await set_cookie(response, request, await app.state.db.user_by_id(user.id))
        return {"ok": True}

    @app.post("/api/v1/auth/register", status_code=201)
    async def register(body: Credentials, request: Request, response: Response, background: BackgroundTasks):
        if not settings.registration_open:
            raise HTTPException(403, "Registration is closed")
        if not await ratelimit.allow(app.state.redis, f"reg:{client_ip(request)}", 5, 3600):
            raise HTTPException(429, "Too many sign-ups from this address")
        email = _email(body.email)
        if len(body.password) < 10:
            raise HTTPException(422, "Password must be at least 10 characters")
        try:
            user = await app.state.db.add_user(email=email, password_hash=auth.hash_password(body.password))
        except IntegrityError:
            raise HTTPException(409, "An account with this email already exists") from None
        await set_cookie(response, request, user)
        queue_verification(background, user)
        return view(user)

    @app.post("/api/v1/auth/login")
    async def login(body: Credentials, request: Request, response: Response):
        try:
            email = _email(body.email)  # the same normalisation as registration, or some users could never sign in
        except HTTPException:
            email = body.email.strip().lower()
        ip = client_ip(request)
        # Three layers: one address+account pair, one address across all accounts (credential stuffing), and one account
        # from anywhere (a distributed guess). The per-account cap is generous so it cannot be used to lock a victim out.
        for bucket, limit, window in ((f"login:{ip}:{email}", 10, 900), (f"loginip:{ip}", 40, 900), (f"loginacct:{email}", 60, 3600)):
            if not await ratelimit.allow(app.state.redis, bucket, limit, window):
                raise HTTPException(429, "Too many attempts, try again in a few minutes")
        user = await app.state.db.user_by_email(email)
        if not auth.verify_password(user.password_hash if user else None, body.password) or user is None:
            raise HTTPException(401, "Incorrect email or password")  # same message for unknown email
        await set_cookie(response, request, user)
        return view(user)

    @app.post("/api/v1/auth/logout", status_code=204)
    async def logout(request: Request, response: Response):
        session = app.state.sessions.read(request.cookies.get(auth.COOKIE))
        if session is not None and session[2]:
            await app.state.db.end_session(session[0], session[2])  # gone from the device list, and a copy stops working
        elif session is not None and await current_user(request) is not None:
            # A cookie from before the device list has no row to delete, so the only way to make its copies stop working
            # is to end every session of the account. It happens once per such browser, during the 30 days after upgrade.
            await app.state.db.bump_epoch(session[0])
        response.delete_cookie(auth.COOKIE, path="/")

    @app.post("/api/v1/auth/logout-all", status_code=204)
    async def logout_all(request: Request, response: Response):
        """Sign out everywhere: every session issued so far stops working (e.g. a copied cookie)."""
        user = await require_user(request)
        await app.state.db.bump_epoch(user.id)
        response.delete_cookie(auth.COOKIE, path="/")

    @app.get("/api/v1/me/sessions")
    async def list_sessions(request: Request):
        """The browsers signed in to this account, most recently used first; `current` marks this one."""
        user = await require_user(request)
        current = getattr(request.state, "session_id", None)
        return {"sessions": await app.state.db.list_sessions(user.id, current), "current_listed": current is not None}

    @app.delete("/api/v1/me/sessions/{session_id}", status_code=204)
    async def end_session(session_id: str, request: Request, response: Response):
        user = await require_user(request)
        if not await app.state.db.end_session(user.id, session_id[:64]):
            raise HTTPException(404, "Session not found")
        if session_id == getattr(request.state, "session_id", None):
            response.delete_cookie(auth.COOKIE, path="/")

    @app.post("/api/v1/me/sessions/end-others")
    async def end_other_sessions(request: Request, response: Response):
        """Sign out every browser but this one. Cookies older than the device list end too (epoch bump), and this
        browser gets a fresh cookie with the new epoch so it stays signed in."""
        user = await require_user(request)
        current = getattr(request.state, "session_id", None)
        ended = await app.state.db.end_other_sessions(user.id, current)
        user = await app.state.db.user_by_id(user.id)
        if current is None:
            await set_cookie(response, request, user)  # an old cookie: move this browser onto a listed session
        else:
            write_cookie(response, user, current)
            await app.state.db.touch_session(SimpleNamespace(id=current, last_seen=0, network=""),
                                             auth.coarse_network(client_ip(request)))  # the re-issued cookie counts as use
        return {"ended": ended}

    @app.get("/api/v1/me")
    async def me(request: Request):
        user = await require_user(request)
        data = view(user)
        data["used_12h"] = await tiers.used(app.state.redis, tiers.subject(user, client_ip(request)))
        return data

    @app.delete("/api/v1/me", status_code=204)
    async def delete_me(body: DeleteAccount, request: Request, response: Response):
        user = await require_user(request)
        if user.password_hash:
            # Password checks here are as guessable as login, so they share a limit (a stolen cookie must not be an oracle).
            if not await ratelimit.allow(app.state.redis, f"pwcheck:{user.id}", 10, 900):
                raise HTTPException(429, "Too many attempts, try again in a few minutes")
            if not auth.verify_password(user.password_hash, body.password or ""):
                raise HTTPException(403, "Password is incorrect")
        await app.state.db.delete_user(user.id)
        response.delete_cookie(auth.COOKIE, path="/")

    @app.get("/api/v1/me/history")
    async def history(request: Request, limit: int = 50):
        user = await require_user(request)
        return await app.state.db.list_history(user.id, max(1, min(limit, 200)))

    @app.delete("/api/v1/me/history", status_code=204)
    async def clear_history(request: Request):
        user = await require_user(request)
        await app.state.db.clear_history(user.id)

    @app.get("/api/v1/auth/providers")
    async def providers():
        return {"password": settings.registration_open, "oauth": oauth.enabled(settings),
                "email": app.state.mailer is not None}

    def callback_url(request: Request, provider: str) -> str:
        base = (settings.public_url or str(request.base_url)).rstrip("/")
        return f"{base}/api/v1/auth/oauth/{provider}/callback"

    @app.get("/api/v1/auth/oauth/{provider}/login")
    async def oauth_login(provider: str, request: Request):
        if provider not in oauth.enabled(settings):
            raise HTTPException(404, "Unknown sign-in provider")
        return await getattr(oauth_client, provider).authorize_redirect(request, callback_url(request, provider))

    @app.get("/api/v1/auth/oauth/{provider}/callback")
    async def oauth_callback(provider: str, request: Request):
        if provider not in oauth.enabled(settings):
            raise HTTPException(404, "Unknown sign-in provider")
        try:
            profile = await oauth.fetch_profile(oauth_client, provider, request)
        except Exception:  # noqa: BLE001 - state mismatch, denied consent, provider outage
            log(logger, "oauth callback failed", logging.WARNING, provider=provider)
            return RedirectResponse("/account/?error=oauth", status_code=303)
        if not profile.email or not profile.email_verified:
            return RedirectResponse("/account/?error=unverified_email", status_code=303)
        db = app.state.db
        user = await db.user_by_oauth(provider, profile.sub)
        if user is None:
            existing = await db.user_by_email(profile.email)  # linking is safe: the provider verified this email
            if existing and existing.password_hash and not existing.email_verified:
                # Pre-hijack defence: someone else may have registered this address with a password they know.
                await db.take_over_for_oauth(existing.id, provider, profile.sub)
                user = await db.user_by_id(existing.id)
                log(logger, "oauth took over a password account", logging.WARNING, user=existing.id, provider=provider)
            elif existing:  # no password, or a password whose owner already proved the mailbox: keep both ways in
                await db.link_oauth(existing.id, provider, profile.sub)
                user = existing
            elif not settings.registration_open:
                return RedirectResponse("/account/?error=closed", status_code=303)
            else:
                user = await db.add_user(email=profile.email, oauth_provider=provider, oauth_sub=profile.sub,
                                         email_verified=True)
        response = RedirectResponse("/", status_code=303)
        await set_cookie(response, request, user)
        return response


_SAFE_HOST = re.compile(r"^[A-Za-z0-9.\-:\[\]]+$")


def origin_allowed(request: Request, settings: Settings) -> bool:
    """CSRF defence for cookie auth: browsers send Origin on cross-site writes; it must match us or be allow-listed."""
    origin = request.headers.get("origin")
    if not origin:
        return True  # non-browser clients (curl, SDKs) send no Origin
    if origin == "null":
        return False
    host = urlsplit(origin).netloc
    if not host or not _SAFE_HOST.match(host):
        return False
    expected = {request.headers.get("host", ""), urlsplit(settings.public_url or "").netloc}
    return host in expected or origin in settings.allowed_origins
