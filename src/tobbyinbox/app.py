"""ASGI entry point for the TobbyInbox web UI."""

from contextlib import asynccontextmanager
import hmac
from html import escape
import os
import secrets
from typing import Annotated
from urllib.parse import urlencode, urlsplit

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from r2d2box import AgentConfig, FileTranscriptStore, R2D2Box, SubmitRejected
from starlette.requests import HTTPConnection
from starlette.types import Receive, Scope, Send
from starlette.websockets import WebSocket

from tobbyinbox.browser import agent_config, state_path
from tobbyinbox.library_web import library_router
from tobbyinbox.schedule_web import schedule_router
from tobbyinbox.scheduling import scheduler_lifespan
from tobbyinbox.todos_web import todos_router
from tobbyinbox.viewer import ProfileBusy, ViewerGateway, ViewerManager, ViewerOrigins

auth = HTTPBasic(realm="TobbyInbox", auto_error=False)
viewer = ViewerManager()


def require_chat_profile(topic: str, session: str) -> None:
    if (topic, session) == ("inbox", "main") and viewer.reserved:
        raise SubmitRejected("The browser profile is in use. Finish sign-in before using chat.")


def chat_config(topic: str, session: str) -> AgentConfig:
    require_chat_profile(topic, session)
    return agent_config(topic, session)


def chat_prompt(topic: str, session: str, text: str, context: object) -> str:
    require_chat_profile(topic, session)
    return text


chat = R2D2Box(
    chat_config, build_prompt=chat_prompt, store=FileTranscriptStore(state_path() / "chat")
)


@asynccontextmanager
async def lifespan(application: FastAPI):
    async with chat.lifespan(application), scheduler_lifespan():
        try:
            yield
        finally:
            await viewer.close()


web_app = FastAPI(title="TobbyInbox", openapi_url=None, lifespan=lifespan)

CHAT_COOKIE = "tobbyinbox_chat"


def chat_ticket(access_token: str) -> str:
    return hmac.digest(access_token.encode("utf-8"), b"tobbyinbox-chat", "sha256").hex()


def require_owner(
    credentials: Annotated[HTTPBasicCredentials | None, Depends(auth)],
) -> str:
    access_token = os.environ.get("TOBBYINBOX_ACCESS_TOKEN")
    if not access_token:
        raise HTTPException(status_code=503, detail="Access is not configured.")

    if credentials is not None:
        valid_token = secrets.compare_digest(
            credentials.password.encode("utf-8"),
            access_token.encode("utf-8"),
        )
        if credentials.username == "tobbyinbox" and valid_token:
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

    await chat.router(scope, receive, send)


web_app.mount("/chat", protected_chat)
web_app.include_router(schedule_router(require_owner))
web_app.include_router(todos_router(require_owner))
web_app.include_router(library_router(require_owner))


@web_app.get("/")
def inbox(
    connection: HTTPConnection, access_token: Annotated[str, Depends(require_owner)]
) -> HTMLResponse:
    response = HTMLResponse(
        """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>TobbyInbox</title>
  <link rel="stylesheet" href="/chat/static/r2d2box.css">
  <style>
    main { max-width: 56rem; margin: 2rem auto; padding: 0 1rem; }
    #chat { height: 70vh; min-height: 20rem; }
  </style>
</head>
<body>
  <main>
    <h1>TobbyInbox</h1>
    <nav aria-label="TobbyInbox">
      <a href="/browser">Browser sign-in</a>
      <a href="/todos">To-dos</a>
      <a href="/library/">Library</a>
      <a href="/schedule">Scheduled tasks</a>
      <a href="/schedule/results">Results <span id="results-count"></span></a>
      <a href="/schedule/notifications">Notifications <span id="notifications-count"></span></a>
    </nav>
    <div id="chat"></div>
  </main>
  <script src="/chat/static/vendor/marked.min.js"></script>
  <script src="/chat/static/vendor/purify.min.js"></script>
  <script src="/chat/static/r2d2box.js"></script>
  <script>
    async function updateScheduleCounts() {
      try {
        const response = await fetch("/schedule/counts");
        if (!response.ok) return;
        const counts = await response.json();
        for (const tab of ["results", "notifications"]) {
          document.getElementById(tab + "-count").textContent =
            counts[tab] === 0 ? "(0)" : "(" + counts[tab] + " new)";
        }
      } catch {
        // A transient scheduler error should leave chat usable.
      }
    }
    updateScheduleCounts();
    setInterval(updateScheduleCounts, 15000);
    R2D2Box.mount(document.getElementById("chat"), {
      endpoint: "/chat",
      topic: "inbox",
      session: "main",
    });
  </script>
</body>
</html>
""",
        headers={"Cache-Control": "no-store"},
    )
    response.set_cookie(
        CHAT_COOKIE,
        chat_ticket(access_token),
        path="/chat",
        secure=connection.url.scheme == "https",
        httponly=True,
        samesite="strict",
    )
    return response


def browser_origins(request: Request, *, require_origin: bool = False) -> ViewerOrigins:
    origins = ViewerOrigins.configured()
    if origins is None:
        raise HTTPException(status_code=503, detail="Start the app with a viewer origin.")
    if str(request.base_url).rstrip("/") != origins.app or (
        require_origin and request.headers.get("origin") != origins.app
    ):
        raise HTTPException(status_code=403, detail="Browser origin is not authorized.")
    return origins


async def release_chat_profile() -> None:
    for session in chat.host.live_sessions("inbox"):
        if session.name == "main" and session.active:
            raise ProfileBusy("Chat is using the browser profile. Let the current turn finish.")
    await chat.host.close_session("inbox", "main")


@web_app.get("/browser", dependencies=[Depends(require_owner)])
async def browser(request: Request) -> HTMLResponse:
    origins = browser_origins(request)
    session = viewer.current
    if session:
        target = escape(f"{origins.viewer}/?{urlencode({'token': session.relay_token})}", quote=True)
        content = f"""
          <form method="post" action="/browser/finish">
            <button>Finish sign-in</button>
          </form>
          <iframe src="{target}" title="TabBraid browser"
            style="display:block;width:100%;height:75vh;border:1px solid"></iframe>
        """
    else:
        content = """
          <form method="post" action="/browser/start">
            <label>Website <input name="url" type="url" value="https://mail.google.com/" required></label>
            <button>Open browser</button>
          </form>
        """
    return HTMLResponse(
        f"""<!doctype html>
<html lang="en">
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>Browser sign-in · TobbyInbox</title></head>
<body><main><h1>Browser sign-in</h1><p><a href="/">Back to chat</a></p>{content}</main></body>
</html>""",
        headers={"Cache-Control": "no-store", "Referrer-Policy": "same-origin"},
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
    await viewer.close()
    return RedirectResponse("/", status_code=303)


app = ViewerGateway(web_app, viewer)
