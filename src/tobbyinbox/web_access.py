"""Request checks shared by the HTML forms."""

from fastapi import HTTPException, Request


def same_origin(request: Request) -> None:
    if request.headers.get("origin") != str(request.base_url).rstrip("/"):
        raise HTTPException(403, "This action must come from TobbyInbox.")
