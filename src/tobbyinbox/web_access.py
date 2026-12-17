"""Access checks for workspace forms and chat."""

import hmac
import os

from fastapi import HTTPException, Request

from tobbyinbox import DEFAULT_LOGIN_ID

CHAT_COOKIE = "tobbyinbox_chat"


def chat_ticket(access_token: str) -> str:
    login_id = os.environ.get("TOBBYINBOX_LOGIN_ID", DEFAULT_LOGIN_ID)
    purpose = b"tobbyinbox-chat"
    if login_id != DEFAULT_LOGIN_ID:
        purpose += b"\0" + login_id.encode("utf-8")
    return hmac.digest(access_token.encode("utf-8"), purpose, "sha256").hex()


def same_origin(request: Request) -> None:
    if request.headers.get("origin") != str(request.base_url).rstrip("/"):
        raise HTTPException(403, "This action must come from TobbyInbox.")
