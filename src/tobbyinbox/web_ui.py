"""Shared templates and assets for the TobbyInbox workspace."""

from functools import cache
from hashlib import sha256
from importlib.resources import files
from pathlib import Path

from fastapi.templating import Jinja2Templates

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
