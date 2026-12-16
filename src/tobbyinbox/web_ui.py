"""Shared templates and assets for the TobbyInbox workspace."""

from pathlib import Path

from fastapi.templating import Jinja2Templates

UI_ROOT = Path(__file__).parent
templates = Jinja2Templates(directory=UI_ROOT / "templates")
