"""Shared templates and assets for the TobbyInbox workspace."""

from functools import cache
from hashlib import sha256
from importlib.resources import files
from pathlib import Path

from fastapi import Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from tobbyinbox.viewer import has_parent_transport
from tobbyinbox.web_access import renew_session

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
    """Render an owner-only workspace page and renew the browser's session."""
    response = templates.TemplateResponse(
        request, template,
        {**context, "workspace_relay": has_parent_transport(), "referrer_policy": referrer_policy},
        status_code=status_code,
        headers={"Cache-Control": "no-store", "Referrer-Policy": referrer_policy},
    )
    renew_session(request, response)
    return response


def render_sign_in(
    request: Request, target: str, login_id: str = "", *, error: str | None = None, unsaved: bool = False,
    status_code: int = 200, retry_after: int | None = None,
) -> HTMLResponse:
    """Render the sign-in page, which returns to `target`. Pass a target that `return_path` checked."""
    headers = {
        "Cache-Control": "no-store", "Referrer-Policy": "same-origin",
        "Content-Security-Policy": "frame-ancestors 'none'",
    }
    if retry_after is not None:
        headers["Retry-After"] = str(retry_after)
    return templates.TemplateResponse(
        request, "sign_in.html", {"target": target, "login_id": login_id, "error": error, "unsaved": unsaved},
        status_code=status_code, headers=headers,
    )


def render_error(request: Request, message: str, status_code: int, headers: dict | None = None) -> HTMLResponse:
    """Render a failed page request with links to go on. It needs no access, so `message` must be safe to show."""
    return templates.TemplateResponse(
        request, "error.html",
        {"heading": "Page not found" if status_code == 404 else "This did not work", "message": message,
         # Repeating a form could do its work twice.
         "can_reload": request.method in ("GET", "HEAD")},
        status_code=status_code,
        headers={
            **(headers or {}), "Cache-Control": "no-store", "Referrer-Policy": "same-origin",
            "Content-Security-Policy": "frame-ancestors 'none'",
        },
    )
