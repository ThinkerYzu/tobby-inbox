"""ASGI entry point for the TobbyInbox web UI."""

from contextlib import asynccontextmanager
from datetime import datetime
import logging
import secrets
import sqlite3
from typing import Annotated
from urllib.parse import unquote, urlencode, urlsplit

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.exception_handlers import http_exception_handler, request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from r2d2box import AgentConfig, R2D2Box, SubmitRejected
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.requests import HTTPConnection
from starlette.types import Receive, Scope, Send
from starlette.websockets import WebSocket

from tobbyinbox.browser import agent_config, state_path
from tobbyinbox.browser_cache import cache_cleanup
from tobbyinbox.chat_sessions import (
    CHAT_OPENING_PROMPT, CHAT_TOPIC, MAIN_SESSION, OLD_LAST_CHAT_COOKIE, ChatHost, ChatTranscriptStore,
)
from tobbyinbox.holder_link import holder_lifespan
from tobbyinbox.job_browser import job_browsers
from tobbyinbox.library_web import library_router
from tobbyinbox.mailbox import configured_expiry
from tobbyinbox.agent_database import initialize_database
from tobbyinbox.personal_data import state_lease
from tobbyinbox.schedule_web import schedule_router
from tobbyinbox.scheduling import scheduler_lifespan
from tobbyinbox.todos_web import todos_router
from tobbyinbox.viewer import (
    BrowserOpen, ProfileBusy, SharedViewer, ViewerGateway, ViewerManager, ViewerOrigins, ViewerSession,
    has_parent_transport, relay_viewer,
)
from tobbyinbox.web_access import (
    IDLE_LIFETIME, SIGN_IN_PATH, check_guess, client_address, configured_login_id, has_own_origin, owner_token,
    page_guesses, remove_session_cookie, require_access, require_configured, return_path, same_origin, session_key,
    sessions, set_session_cookie, wait_message,
)
from tobbyinbox.web_ui import UI_ROOT, render_error, render_sign_in, render_workspace
from tobbyinbox.workspace_socket import PROTOCOL, workspace_socket

logger = logging.getLogger(__name__)
viewer = ViewerManager()


def require_chat_profile(session: str) -> None:
    job = viewer.requests.main_job
    if job and job.chat != session:
        owner = "A scheduled task's form request is open. " if job.run else "Another chat's form request is being filled in. "
        raise SubmitRejected(
            f"The browser profile is in use. {owner}"
            "Please wait for it to end or cancel it in Notifications."
        )
    if viewer.holds_main:
        action = "finish the shared browser step" if viewer.shared or viewer.logins else "close the browser"
        raise SubmitRejected(f"The browser profile is in use. Please {action} before using chat.")


def chat_config(topic: str, session: str) -> AgentConfig:
    require_chat_profile(session)
    return agent_config(topic, session, viewer_socket=viewer.share_socket if topic == CHAT_TOPIC else None)


async def chat_prompt(topic: str, session: str, text: str, context: object) -> str:
    await viewer.wait_for_close()
    require_chat_profile(session)
    await chat.host.handoff_profile((topic, session))
    if topic == CHAT_TOPIC:
        chat.host.store.site_requests.begin(session)
    return text


async def chat_opening(topic: str, session: str) -> str | None:
    if topic != CHAT_TOPIC:
        return None
    await viewer.wait_for_close()
    try:
        require_chat_profile(session)
        await chat.host.handoff_profile((topic, session), preserve_current=True)
    except SubmitRejected:
        return None
    return CHAT_OPENING_PROMPT


chat = R2D2Box(
    host=ChatHost(
        chat_config, build_prompt=chat_prompt, opening_prompt=chat_opening,
        store=ChatTranscriptStore(state_path() / "chat"), requests=viewer.requests,
    )
)


@asynccontextmanager
async def lifespan(application: FastAPI):
    viewer.requests.expiry_seconds = configured_expiry()
    state = state_path()
    with state_lease(state), sessions.opened(state, configured_login_id(), owner_token()):
        initialize_database(state_path())
        async with (
            cache_cleanup(state_path()), viewer.accept_shares(), chat.lifespan(application), scheduler_lifespan(),
            job_browsers(viewer.requests, state_path()), holder_lifespan(viewer.requests, state_path()),
            sessions.sweeping(),
        ):
            try:
                yield
            finally:
                await viewer.wait_for_close()
                await viewer.close()


web_app = FastAPI(title="TobbyInbox", openapi_url=None, lifespan=lifespan)


def wants_page(request: Request) -> bool:
    """Tell a page that a browser opens, or a form it sends, from a script or the workspace's own fetch."""
    return request.method in ("GET", "HEAD", "POST") and "text/html" in request.headers.get("accept", "")


@web_app.exception_handler(StarletteHTTPException)
async def show_http_error(request: Request, error: StarletteHTTPException) -> Response:
    # A redirect to the sign-in page is raised as an exception too.
    if error.status_code < 400 or not wants_page(request):
        return await http_exception_handler(request, error)
    message = "There is no such page." if error.detail == "Not Found" else str(error.detail)
    return render_error(request, message, error.status_code, error.headers)


@web_app.exception_handler(RequestValidationError)
async def show_invalid_form(request: Request, error: RequestValidationError) -> Response:
    if not wants_page(request):
        return await request_validation_exception_handler(request, error)
    return render_error(request, "Something in the address or the form is missing or not valid.", 422)


@web_app.exception_handler(Exception)
async def show_failure(request: Request, error: Exception) -> Response:
    """Answer an unexpected failure. Starlette still raises it afterwards, so the server logs it."""
    if not wants_page(request):
        return PlainTextResponse("Internal Server Error", 500)
    return render_error(request, "TobbyInbox could not finish this. Its log has the details.", 500)


async def require_owner(request: Request) -> None:
    """Refuse a request without access. Otherwise keep its session key for the page."""
    request.state.access = require_access(request)


@web_app.get(SIGN_IN_PATH)
async def sign_in_page(request: Request, next: str = "/", unsaved: str = "") -> Response:
    require_configured()
    if session_key(request):
        return RedirectResponse(return_path(next), status_code=303)
    return render_sign_in(request, return_path(next), unsaved=bool(unsaved))


@web_app.post(SIGN_IN_PATH, dependencies=[Depends(same_origin)])
async def sign_in(
    request: Request, username: Annotated[str, Form()] = "", password: Annotated[str, Form()] = "",
    next: Annotated[str, Form()] = "/",
) -> Response:
    require_configured()
    # The form field can be changed, so check it again.
    target = return_path(next)
    address = client_address(request)
    if wait := page_guesses.wait(address):
        return render_sign_in(request, target, username, error=wait_message(wait), status_code=429, retry_after=wait)
    if not check_guess(page_guesses, address, username, password):
        return render_sign_in(
            request, target, username, error="The login ID or access token is not correct.", status_code=401,
        )
    try:
        value = sessions.sign_in(replaced=session_key(request))
    except sqlite3.Error:
        logger.exception("Could not save a browser session.")
        return render_sign_in(
            request, target, username, status_code=503,
            error="TobbyInbox could not save the sign-in. Check its disk space and log, then try again.",
        )
    response = RedirectResponse(target, status_code=303, headers={"Cache-Control": "no-store"})
    set_session_cookie(request, response, value, IDLE_LIFETIME)
    return response


NOT_SAVED = "TobbyInbox tries again every minute. Check its disk space and log."


@web_app.post("/sign-out", dependencies=[Depends(same_origin)])
async def sign_out(request: Request) -> Response:
    """End this browser's session. It needs no access, because the session may have ended already."""
    key = session_key(request)
    if key is None or sessions.end(key):
        response = RedirectResponse(SIGN_IN_PATH, status_code=303, headers={"Cache-Control": "no-store"})
    else:
        response = render_sign_in(request, "/", status_code=503, error=(
            "You are signed out, but this could not be saved. After a restart, a copy of this browser's cookie "
            f"would work again. {NOT_SAVED}"
        ))
    remove_session_cookie(request, response)
    return response


def account_page(request: Request, *, error: str | None = None) -> HTMLResponse:
    key = request.state.access
    since = sessions.signed_in_at(key)
    return render_workspace(
        request, "account.html",
        {"since": datetime.fromtimestamp(since).astimezone() if since is not None else None,
         "others": sessions.count_others(key), "error": error},
        status_code=503 if error else 200,
    )


@web_app.get("/account", dependencies=[Depends(require_owner)])
async def account(request: Request) -> HTMLResponse:
    return account_page(request)


@web_app.post("/sign-out-others", dependencies=[Depends(require_owner), Depends(same_origin)])
async def sign_out_others(request: Request) -> Response:
    if not sessions.end_others(request.state.access):
        return account_page(request, error=(
            "The other browsers are signed out, but this could not be saved. After a restart, they would be "
            f"signed in again. {NOT_SAVED}"
        ))
    return RedirectResponse("/account", status_code=303)


async def protected_chat(scope: Scope, receive: Receive, send: Send) -> None:
    connection = HTTPConnection(scope)
    websocket = scope["type"] == "websocket"
    try:
        access = require_access(connection)
        if (websocket or scope["method"] not in ("GET", "HEAD")) and not has_own_origin(connection):
            raise HTTPException(403, "This action must come from TobbyInbox.")
    except HTTPException as refusal:
        if websocket:
            await WebSocket(scope, receive, send).close(code=1008)
        else:
            await JSONResponse({"detail": refusal.detail}, refusal.status_code, refusal.headers)(scope, receive, send)
        return

    if websocket and connection.url.path == "/chat/ws" and PROTOCOL in scope.get("subprotocols", ()):
        def viewer_channel(token: str):
            session = viewer.current
            if session is None or session.closed.is_set() or session.token_access(token) != access:
                return None

            async def relay(scope: Scope, receive: Receive, send: Send) -> None:
                await relay_viewer(WebSocket(scope, receive, send), session)

            return relay

        async def serve(scope: Scope, receive: Receive, send: Send) -> None:
            await workspace_socket(scope, receive, send, chat.router, viewer_channel)
    else:
        serve = chat.router

    await sessions.run_until_ended(access, serve, scope, receive, send)


web_app.mount("/chat", protected_chat)
web_app.mount("/static", StaticFiles(directory=UI_ROOT / "static"), name="static")
web_app.include_router(schedule_router(require_owner, viewer))
web_app.include_router(todos_router(require_owner))
web_app.include_router(library_router(require_owner))


def can_close_browser() -> bool:
    session = viewer.current if not viewer.shared else None
    return session is not None and not session.closed.is_set()


@web_app.get("/browser/status", dependencies=[Depends(require_owner)])
async def browser_status() -> JSONResponse:
    return JSONResponse({"can_close": can_close_browser()}, headers={"Cache-Control": "no-store"})


@web_app.get("/", dependencies=[Depends(require_owner)])
async def inbox(request: Request) -> HTMLResponse:
    last_chat_cookie = sessions.cookie_name("last_chat")
    name = unquote(request.cookies.get(
        last_chat_cookie, request.cookies.get(OLD_LAST_CHAT_COOKIE, MAIN_SESSION),
    ))
    selected = None
    if name and name != MAIN_SESSION:
        selected = next(
            (info for info in await chat.host.list_sessions(CHAT_TOPIC) if info.session == name),
            None,
        )
    return render_workspace(
        request, "chat.html",
        {"chat_session": selected.session if selected else MAIN_SESSION,
         "can_close_browser": can_close_browser(), "last_chat_cookie": last_chat_cookie,
         "selected": selected, "chat_opening_prompt": CHAT_OPENING_PROMPT},
    )


def browser_origins(request: Request, *, require_origin: bool = False) -> ViewerOrigins:
    origins = ViewerOrigins.configured()
    if origins is not None:
        origins = origins.for_connection(request.scope.get("server"))
    if origins is None:
        raise HTTPException(status_code=503, detail="Start the app with a viewer origin.")
    if str(request.base_url).rstrip("/") != origins.app or (
        require_origin and request.headers.get("origin") != origins.app
    ):
        raise HTTPException(status_code=403, detail="Browser origin is not authorized.")
    return origins


async def release_chat_profile() -> None:
    try:
        await chat.host.handoff_profile(None)
    except SubmitRejected as error:
        raise ProfileBusy(str(error)) from error


@web_app.get("/browser", dependencies=[Depends(require_owner)])
async def browser(request: Request) -> HTMLResponse:
    origins = browser_origins(request)
    share = viewer.shared
    if share:
        return shared_viewer_page(request, origins, share)
    session = viewer.current
    open_session = session if session and not session.closed.is_set() else None
    return render_workspace(
        request, "browser.html", {
            "target": viewer_url(origins, open_session, request.state.access) if open_session else None,
            "previous_share": next(
                (share for share in reversed(viewer.shares.values()) if not share.login), None),
            "logins": viewer.logins,
        },
        referrer_policy="same-origin",
    )


@web_app.post("/browser/start", dependencies=[Depends(require_owner)])
async def start_browser(request: Request, url: Annotated[str, Form()]) -> RedirectResponse:
    browser_origins(request, require_origin=True)
    try:
        target = urlsplit(url.strip())
        valid = target.scheme in ("http", "https") and target.hostname and target.username is None
    except ValueError:
        valid = False
    if not valid:
        raise HTTPException(status_code=422, detail="Enter an HTTP or HTTPS website URL.")
    try:
        await viewer.start(url.strip(), release_chat_profile)
    except ProfileBusy as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except (OSError, RuntimeError, TimeoutError) as error:
        raise HTTPException(status_code=502, detail="Could not start the TabBraid browser.") from error
    return RedirectResponse("/browser", status_code=303)


@web_app.post("/browser/finish", dependencies=[Depends(require_owner)])
async def finish_browser(request: Request) -> RedirectResponse:
    browser_origins(request, require_origin=True)
    viewer.request_close()
    return RedirectResponse("/", status_code=303)


def viewer_url(origins: ViewerOrigins, session: ViewerSession, access: str) -> str:
    query = {"token": session.token_for(access)}
    if has_parent_transport():
        query.update(transport="parent", parentOrigin=origins.app)
    return f"{origins.viewer}/?{urlencode(query)}"


@web_app.get("/browser/shared/{share_id}", dependencies=[Depends(require_owner)])
async def browse_shared(request: Request, share_id: str) -> HTMLResponse:
    origins = browser_origins(request)
    share = viewer.shares.get(share_id)
    if share is None:
        return render_workspace(
            request, "browser_shared.html", {"message": "This shared browser link has expired."},
            status_code=410, referrer_policy="same-origin",
        )
    return shared_viewer_page(request, origins, share)


def shared_viewer_page(
    request: Request, origins: ViewerOrigins, share: SharedViewer, *, error: str | None = None,
    confirm: str | None = None,
) -> HTMLResponse:
    session = share.session
    return render_workspace(
        request, "browser_shared.html",
        {
            "share": share, "target": viewer_url(origins, session, request.state.access) if session else None,
            "lease": session.lease if session else None, "error": error,
            "confirm": confirm,
        },
        # The workspace script opens the address of a 200 reply with GET, which this POST route refuses.
        status_code=409 if error or confirm else 200,
        referrer_policy="same-origin",
    )


@web_app.post("/browser/shared/{share_id}/reopen", dependencies=[Depends(require_owner)])
async def reopen_shared(request: Request, share_id: str, replace: Annotated[bool, Form()] = False):
    origins = browser_origins(request, require_origin=True)
    share = viewer.shares.get(share_id)
    if share is None:
        raise HTTPException(status_code=410, detail="This shared browser link has expired.")
    try:
        if share.login:
            await viewer.open_login(share, replace=replace)
        else:
            viewer.reopen_share(share)
    except BrowserOpen as warning:
        return shared_viewer_page(request, origins, share, confirm=str(warning))
    except ProfileBusy as error:
        return shared_viewer_page(request, origins, share, error=str(error))
    except (OSError, RuntimeError, TimeoutError) as error:
        raise HTTPException(status_code=502, detail="Could not close the open browser.") from error
    return RedirectResponse(share.url, status_code=303)


@web_app.post("/browser/shared/{share_id}/done", dependencies=[Depends(require_owner)])
async def finish_shared(request: Request, share_id: str, lease: Annotated[str, Form()],
                        action: Annotated[str, Form()] = "done") -> RedirectResponse:
    browser_origins(request, require_origin=True)
    share = viewer.shares.get(share_id)
    if share is None:
        raise HTTPException(status_code=410, detail="This shared browser link has expired.")
    if share.session and secrets.compare_digest(lease.encode(), share.session.lease.encode()):
        if share.login:
            if action not in ("done", "skip", "cancel"):
                raise HTTPException(400, "Invalid handoff action")
            if action == "cancel":
                from tobbyinbox.scheduling import control_task, scheduler_config
                control_task(scheduler_config(), share.task_id, "pause")
            share.login_ended = True
            if action == "done":
                share.login_done = True
                share.login.unlink(missing_ok=True)
            else:
                share.login.write_text("skip")
            viewer.finish_share(share)
            return RedirectResponse("/schedule/notifications", status_code=303)
        viewer.finish_share(share)
        return RedirectResponse("/", status_code=303)
    return RedirectResponse(share.url, status_code=303)


app = ViewerGateway(web_app, viewer, sessions)
