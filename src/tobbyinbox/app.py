"""ASGI entry point for the TobbyInbox web UI."""

import os
import secrets
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials

auth = HTTPBasic(realm="TobbyInbox", auto_error=False)

app = FastAPI(title="TobbyInbox", openapi_url=None)


def require_owner(
    credentials: Annotated[HTTPBasicCredentials | None, Depends(auth)],
) -> None:
    access_token = os.environ.get("TOBBYINBOX_ACCESS_TOKEN")
    if not access_token:
        raise HTTPException(status_code=503, detail="Access is not configured.")

    if credentials is not None:
        valid_token = secrets.compare_digest(
            credentials.password.encode("utf-8"),
            access_token.encode("utf-8"),
        )
        if credentials.username == "tobbyinbox" and valid_token:
            return

    raise HTTPException(
        status_code=401,
        detail="Sign in to TobbyInbox.",
        headers={"WWW-Authenticate": 'Basic realm="TobbyInbox"'},
    )


@app.get("/", dependencies=[Depends(require_owner)])
def inbox() -> HTMLResponse:
    return HTMLResponse(
        """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>TobbyInbox</title>
</head>
<body>
  <main>
    <h1>TobbyInbox</h1>
    <p>Signed in.</p>
  </main>
</body>
</html>
""",
        headers={"Cache-Control": "no-store"},
    )
