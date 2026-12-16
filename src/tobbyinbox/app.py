"""ASGI entry point for the TobbyInbox web UI."""

import hmac
import os
import secrets
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from r2d2box import R2D2Box
from starlette.requests import HTTPConnection
from starlette.types import Receive, Scope, Send
from starlette.websockets import WebSocket

from tobbyinbox.browser import agent_config

auth = HTTPBasic(realm="TobbyInbox", auto_error=False)
chat = R2D2Box(agent_config)
app = FastAPI(title="TobbyInbox", openapi_url=None, lifespan=chat.lifespan)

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


app.mount("/chat", protected_chat)


@app.get("/")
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
    <div id="chat"></div>
  </main>
  <script src="/chat/static/vendor/marked.min.js"></script>
  <script src="/chat/static/vendor/purify.min.js"></script>
  <script src="/chat/static/r2d2box.js"></script>
  <script>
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
