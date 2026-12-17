"""Shared templates and assets for the TobbyInbox workspace."""

import os
from functools import cache
from hashlib import sha256
from importlib.resources import files
from pathlib import Path

from fastapi import Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from tobbyinbox.viewer import has_parent_transport
from tobbyinbox.web_access import CHAT_COOKIE, chat_ticket

UI_ROOT = Path(__file__).parent
templates = Jinja2Templates(directory=UI_ROOT / "templates")


@cache
def asset_url(path: str) -> str:
    """Version workspace assets by their bytes, including dependency assets."""
    if path.startswith("/chat/static/"):
        asset = files("r2d2box").joinpath(path.removeprefix("/chat/"))
    else:
        asset = UI_ROOT / path.removeprefix("/")
    version = sha256(asset.read_bytes()).hexdigest()[:16]
    return f"{path}?v={version}"


templates.env.globals["asset_url"] = asset_url


def render_workspace(
    request: Request, template: str, context: dict, *, status_code: int = 200,
    referrer_policy: str = "strict-origin-when-cross-origin",
) -> HTMLResponse:
    """Render an owner-only workspace page and authorize its chat assets."""
    response = templates.TemplateResponse(
        request, template,
        {**context, "workspace_relay": has_parent_transport(), "referrer_policy": referrer_policy},
        status_code=status_code,
        headers={"Cache-Control": "no-store", "Referrer-Policy": referrer_policy},
    )
    response.set_cookie(
        CHAT_COOKIE,
        chat_ticket(os.environ["TOBBYINBOX_ACCESS_TOKEN"]),
        path="/chat", secure=request.url.scheme == "https", httponly=True, samesite="strict",
    )
    return response
