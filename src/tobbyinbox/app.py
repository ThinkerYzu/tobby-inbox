"""ASGI entry point for the TobbyInbox web UI."""

from contextlib import asynccontextmanager
import os
import secrets
from typing import Annotated
from urllib.parse import unquote, urlencode, urlsplit

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.staticfiles import StaticFiles
from r2d2box import AgentConfig, R2D2Box, SubmitRejected
from starlette.requests import HTTPConnection
from starlette.types import Receive, Scope, Send
from starlette.websockets import WebSocket

from tobbyinbox import DEFAULT_LOGIN_ID
from tobbyinbox.browser import agent_config, state_path
from tobbyinbox.browser_cache import cache_cleanup
from tobbyinbox.chat_sessions import (
    CHAT_OPENING_PROMPT, CHAT_TOPIC, MAIN_SESSION, SESSION_COOKIE, ChatHost, ChatTranscriptStore,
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
    has_parent_transport, matches, relay_viewer,
)
from tobbyinbox.web_access import CHAT_COOKIE, chat_ticket
from tobbyinbox.web_ui import UI_ROOT, render_workspace
from tobbyinbox.workspace_socket import PROTOCOL, workspace_socket

auth = HTTPBasic(realm="TobbyInbox", auto_error=False)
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
    with state_lease(state_path()):
        initialize_database(state_path())
        async with (
            cache_cleanup(state_path()), viewer.accept_shares(), chat.lifespan(application), scheduler_lifespan(),
            job_browsers(viewer.requests, state_path()), holder_lifespan(viewer.requests, state_path()),
        ):
            try:
                yield
            finally:
                await viewer.wait_for_close()
                await viewer.close()


web_app = FastAPI(title="TobbyInbox", openapi_url=None, lifespan=lifespan)

def require_owner(
    credentials: Annotated[HTTPBasicCredentials | None, Depends(auth)],
) -> str:
    access_token = os.environ.get("TOBBYINBOX_ACCESS_TOKEN")
    if not access_token:
        raise HTTPException(status_code=503, detail="Access is not configured.")

    if credentials is not None:
        login_id = os.environ.get("TOBBYINBOX_LOGIN_ID", DEFAULT_LOGIN_ID)
        valid_token = secrets.compare_digest(
            credentials.password.encode("utf-8"),
            access_token.encode("utf-8"),
        )
        if credentials.username == login_id and valid_token:
            return access_token

    raise HTTPException(
        status_code=401,
        detail="Sign in to TobbyInbox.",
        headers={"WWW-Authenticate": 'Basic realm="TobbyInbox"'},
    )


async def protected_chat(scope: Scope, receive: Receive, send: Send) -> None:
    connection = HTTPConnection(scope)
    access_token = os.environ.get("TOBBYINBOX_ACCESS_TOKEN")
    cookie = connection.cookies.get(CHAT_COOKIE, "")
    valid_ticket = access_token and secrets.compare_digest(
        cookie.encode("utf-8"), chat_ticket(access_token).encode("ascii")
    )
    websocket = scope["type"] == "websocket"
    if websocket or scope["method"] not in ("GET", "HEAD"):
        scheme = "https" if connection.url.scheme in ("https", "wss") else "http"
        allowed_origin = f"{scheme}://{connection.url.netloc}"
        valid_ticket = valid_ticket and connection.headers.get("origin") == allowed_origin
    if not valid_ticket:
        if websocket:
            await WebSocket(scope, receive, send).close(code=1008)
        else:
            await JSONResponse({"detail": "Sign in to TobbyInbox."}, status_code=403)(
                scope, receive, send
            )
        return

    if websocket and connection.url.path == "/chat/ws" and PROTOCOL in scope.get("subprotocols", ()):
        def viewer_channel(token: str):
            session = viewer.current
            if session is None or session.closed.is_set() or not matches(token, session.relay_token):
                return None

            async def relay(scope: Scope, receive: Receive, send: Send) -> None:
                await relay_viewer(WebSocket(scope, receive, send), session)

            return relay

        await workspace_socket(scope, receive, send, chat.router, viewer_channel)
        return

    await chat.router(scope, receive, send)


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
    name = unquote(request.cookies.get(SESSION_COOKIE, MAIN_SESSION))
    selected = None
    if name and name != MAIN_SESSION:
        selected = next(
            (info for info in await chat.host.list_sessions(CHAT_TOPIC) if info.session == name),
            None,
        )
    return render_workspace(
        request, "chat.html",
        {"chat_session": selected.session if selected else MAIN_SESSION,
         "can_close_browser": can_close_browser(),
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
    return render_workspace(
        request, "browser.html", {
            "target": viewer_url(origins, session) if session and not session.closed.is_set() else None,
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


def viewer_url(origins: ViewerOrigins, session: ViewerSession) -> str:
    query = {"token": session.relay_token}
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
            "share": share, "target": viewer_url(origins, session) if session else None,
            "lease": session.relay_token if session else None, "error": error,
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
    if share.session and secrets.compare_digest(lease.encode(), share.session.relay_token.encode()):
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


app = ViewerGateway(web_app, viewer)
