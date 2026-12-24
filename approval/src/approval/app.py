"""The routes of the approval page."""

import secrets
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qs

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from itsdangerous import BadSignature, TimestampSigner
from jinja2 import Environment, FileSystemLoader
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import MutableHeaders
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.sessions import SessionMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware

from approval.auth import SESSION_SECONDS, LoginGuard, Sessions, same
from approval.config import Settings
from approval.display import visible
from approval.store import Store, StoreOutcomeUnknown, StoreUnavailable

_HERE = Path(__file__).parent
_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}
_MAX_FORM_BYTES = 4096
_LOGIN_COOKIE = "approval_login"

_DECISIONS = {"approve": "approved", "reject": "rejected"}
# What is told after a decision. The session holds only the key.
_RESULTS = {
    "approved": "Approved. The change will now be saved to the ERP.",
    "rejected": "Rejected. Nothing will be saved.",
    "already_approved": "You already approved this change.",
    "already_rejected": "You already rejected this change.",
    "gone": "This change was already decided or has expired. Nothing was done.",
    "unknown": "Your decision was not confirmed. It may or may not have been recorded: "
    "check the list.",
}
_STATUSES = {
    "approved": "Approved, waiting to be saved",
    "saving": "Saving to the ERP",
    "checking": "Checking whether it was saved",
    "saved": "Saved",
    "rejected": "Rejected",
    "expired": "Expired",
    "conflict": "Conflict",
    "failed": "Failed",
    "needs_attention": "Needs attention",
}
_REFUSED = "This form was not accepted, so nothing was done."


class _App(FastAPI):
    """FastAPI that puts the secure headers on every response, also on its own error pages."""

    async def __call__(self, scope, receive, send):
        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers.update(_HEADERS)
                if not scope["path"].startswith("/static/"):
                    headers["Cache-Control"] = "no-store"
            await send(message)

        wrapped = send_with_headers if scope["type"] == "http" else send
        await super().__call__(scope, receive, wrapped)


async def _form(request: Request) -> dict[str, str]:
    """The fields of a form. A field given twice counts as not given."""
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > _MAX_FORM_BYTES:
            raise HTTPException(413)
    try:
        fields = parse_qs(body.decode("utf-8", "replace"), keep_blank_values=True, max_num_fields=8)
    except ValueError:
        raise HTTPException(400) from None
    return {name: values[0] for name, values in fields.items() if len(values) == 1}


def create_app(settings: Settings, clock: Callable[[], float] = time.monotonic) -> FastAPI:
    app = _App(docs_url=None, redoc_url=None, openapi_url=None)
    app.store = store = Store(settings.database_url)
    sessions = Sessions(clock)
    guard = LoginGuard(clock)
    login_signer = TimestampSigner(settings.session_secret, salt="login")
    # finalize: no text reaches a page without going through visible().
    templates = Jinja2Templates(
        env=Environment(
            loader=FileSystemLoader(_HERE / "templates"),
            autoescape=True,
            finalize=lambda value: visible(value) if type(value) is str else value,
        )
    )

    app.add_middleware(
        SessionMiddleware,
        secret_key=settings.session_secret,
        session_cookie="approval_session",
        max_age=SESSION_SECONDS,
        same_site="strict",
        https_only=settings.cookie_secure,
    )
    # Added last, so asked first.
    app.add_middleware(
        TrustedHostMiddleware, allowed_hosts=list(settings.allowed_hosts), www_redirect=False
    )
    app.mount("/static", StaticFiles(directory=_HERE / "static"), name="static")

    def page(request: Request, template: str, status: int = 200, **values):
        return templates.TemplateResponse(request, template, values, status_code=status)

    def error_page(request: Request, status: int, message: str, note: str = ""):
        return page(request, "error.html", status, message=message, note=note)

    def logged_in(request: Request) -> bool:
        return sessions.alive(request.session.get("sid"))

    def own_token(request: Request, form: dict[str, str]) -> bool:
        return same(form.get("csrf", ""), request.session["csrf"])

    def login_token(request: Request) -> str | None:
        """The token of this browser's login form, if it has a valid one."""
        try:
            cookie = request.cookies.get(_LOGIN_COOKIE, "")
            return login_signer.unsign(cookie, max_age=3600).decode()
        except BadSignature:
            return None

    def login_page(request: Request, status: int = 200, message: str = ""):
        # Its own cookie: showing this page must not replace a session.
        token = login_token(request) or secrets.token_urlsafe(32)
        response = page(request, "login.html", status, csrf=token, message=message)
        response.set_cookie(
            _LOGIN_COOKIE,
            login_signer.sign(token).decode(),
            max_age=3600,
            path="/login",
            httponly=True,
            samesite="strict",
            secure=settings.cookie_secure,
        )
        return response

    @app.get("/login")
    def show_login(request: Request):
        return login_page(request)

    @app.post("/login")
    async def log_in(request: Request):
        form = await _form(request)
        token = login_token(request)
        if token is None or not same(form.get("csrf", ""), token):
            return login_page(request, 403, "This form was not accepted. Try again.")
        # No await from here to record(), so attempts are counted one by one.
        if not guard.blocked():
            right = same(form.get("username", ""), settings.user) & same(
                form.get("password", ""), settings.password
            )
            guard.record(right)
            if right:
                sessions.end(request.session.get("sid"))
                request.session.clear()
                request.session.update(sessions.start())
                return RedirectResponse("/", 303)
        if guard.blocked():
            return login_page(
                request, 429, "Too many wrong passwords. Login is blocked for 1 minute."
            )
        return login_page(request, 401, "Wrong user name or password.")

    @app.post("/logout")
    async def log_out(request: Request):
        form = await _form(request)
        if logged_in(request):
            if not own_token(request, form):
                return error_page(request, 403, _REFUSED)
            sessions.end(request.session["sid"])
            request.session.clear()
        return RedirectResponse("/login", 303)

    @app.get("/")
    def show_list(request: Request):
        if not logged_in(request):
            return RedirectResponse("/login", 303)
        pending, recent = store.lists()
        return page(
            request,
            "index.html",
            pending=pending,
            recent=recent,
            statuses=_STATUSES,
            user=settings.user,
            loaded=datetime.now(UTC).strftime("%H:%M:%S UTC"),
            csrf=request.session["csrf"],
        )

    @app.post("/changes/{change_id}/decision")
    async def decide(request: Request, change_id: str):
        if not logged_in(request):
            return RedirectResponse("/login", 303)
        form = await _form(request)
        if not own_token(request, form):
            return error_page(request, 403, _REFUSED)
        decision = _DECISIONS.get(form.get("decision"))
        if decision is None:
            return error_page(request, 400, _REFUSED)
        try:
            change = uuid.UUID(change_id)
        except ValueError:
            raise HTTPException(404) from None
        try:
            # Read first, so that the result can name the change whatever happens then.
            found = await run_in_threadpool(store.find, change)
            outcome = await run_in_threadpool(store.decide, change, decision, settings.user)
            code = {"recorded": decision, "repeated": f"already_{decision}", "refused": "gone"}[
                outcome
            ]
        except StoreOutcomeUnknown:
            code = "unknown"
        except StoreUnavailable:
            return error_page(
                request,
                503,
                "The store is unavailable, so this click recorded nothing.",
                "Look at the list when it is back.",
            )
        # In the signed cookie, not in the URL: no link can make up a result.
        request.session["result"] = {"code": code, "change": found}
        # Not to the list: the next change's button would be under the pointer.
        return RedirectResponse("/result", 303)

    @app.get("/result")
    def show_result(request: Request):
        if not logged_in(request):
            return RedirectResponse("/login", 303)
        result = request.session.get("result")
        if result is None:
            return RedirectResponse("/", 303)
        message = _RESULTS[result["code"]]
        return page(request, "result.html", message=message, change=result["change"])

    @app.get("/health")
    def health():
        try:
            store.ping()
        except StoreUnavailable:
            return JSONResponse({"status": "unavailable"}, 503)
        return {"status": "ok"}

    @app.exception_handler(StoreUnavailable)
    async def unavailable(request: Request, error: StoreUnavailable):
        return error_page(request, 503, "The store is unavailable. Try again in a moment.")

    @app.exception_handler(StarletteHTTPException)
    async def refused(request: Request, error: StarletteHTTPException):
        response = error_page(request, error.status_code, f"{error.detail}.")
        response.headers.update(error.headers or {})
        return response

    @app.exception_handler(Exception)
    async def failed(request: Request, error: Exception):
        return error_page(
            request, 500, "Something went wrong.", "Look at the list to see what was recorded."
        )

    return app
