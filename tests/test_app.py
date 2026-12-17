import json
import re

import httpx
import pytest
from r2d2box import Turn

from tobbyinbox.app import app, chat, chat_config, chat_prompt
from tobbyinbox.chat_sessions import SESSION_COOKIE, ChatHost, ChatTranscriptStore


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def client():
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as test_client:
        yield test_client


@pytest.mark.anyio
async def test_inbox_requires_configured_access(client, monkeypatch):
    monkeypatch.delenv("TOBBYINBOX_ACCESS_TOKEN", raising=False)

    response = await client.get("/", auth=("tobbyinbox", "test-token"))

    assert response.status_code == 503


@pytest.mark.anyio
async def test_inbox_challenges_unauthenticated_requests(client, monkeypatch):
    monkeypatch.setenv("TOBBYINBOX_ACCESS_TOKEN", "test-token")

    response = await client.get("/")

    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"] == 'Basic realm="TobbyInbox"'


@pytest.mark.anyio
async def test_inbox_rejects_invalid_credentials(client, monkeypatch):
    monkeypatch.setenv("TOBBYINBOX_ACCESS_TOKEN", "test-token")

    wrong_token = await client.get("/", auth=("tobbyinbox", "wrong-token"))
    wrong_user = await client.get("/", auth=("someone-else", "test-token"))

    assert wrong_token.status_code == 401
    assert wrong_user.status_code == 401


@pytest.mark.anyio
async def test_owner_can_open_inbox(client, monkeypatch):
    monkeypatch.setenv("TOBBYINBOX_ACCESS_TOKEN", "test-token")

    response = await client.get("/", auth=("tobbyinbox", "test-token"))

    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    assert "<h1>TobbyInbox</h1>" in response.text
    assert '<a href="/" aria-current="page">Chat' in response.text
    assert '<a href="/browser">Browser' in response.text
    assert (await client.get("/static/workspace.css")).status_code == 200
    assert (await client.get("/static/workspace.js")).status_code == 200


@pytest.mark.anyio
async def test_chat_assets_and_sessions_require_the_owner_cookie(client, monkeypatch):
    monkeypatch.setenv("TOBBYINBOX_ACCESS_TOKEN", "test-token")

    assert (await client.get("/chat/static/r2d2box.js")).status_code == 403
    assert (await client.get("/chat/sessions/inbox")).status_code == 403

    home = await client.get("/", auth=("tobbyinbox", "test-token"))
    assert "/chat/static/r2d2box.js" in home.text
    assert "HttpOnly" in home.headers["set-cookie"]
    assert "SameSite=strict" in home.headers["set-cookie"]
    assert (await client.get("/chat/static/r2d2box.js")).status_code == 200
    sessions = await client.get("/chat/sessions/inbox")
    assert sessions.status_code == 200
    assert sessions.json()["sessions"] == []

    cross_origin = await client.post(
        "/chat/sessions/inbox", headers={"Origin": "http://other.example"}
    )
    assert cross_origin.status_code == 403


@pytest.mark.anyio
async def test_inbox_includes_only_selected_saved_turns(client, monkeypatch, tmp_path):
    monkeypatch.setenv("TOBBYINBOX_ACCESS_TOKEN", "test-token")
    store = ChatTranscriptStore(tmp_path)
    monkeypatch.setattr(chat, "host", ChatHost(chat_config, build_prompt=chat_prompt, store=store))
    await store.append_turn("inbox", "main", Turn(id="main-1", user="Main conversation"))
    message = "</script><script>alert(1)</script>"
    await store.append_turn("inbox", "other", Turn(id="other-1", user=message))

    client.cookies.set(SESSION_COOKIE, "other")
    assert message not in (await client.get("/")).text

    response = await client.get("/", auth=("tobbyinbox", "test-token"))
    assert response.status_code == 200
    assert message not in response.text
    payload = re.search(r'<script id="saved-turns" type="application/json">(.*?)</script>', response.text)
    assert payload is not None
    turns = json.loads(payload.group(1))
    assert [(turn["id"], turn["user"]) for turn in turns] == [("other-1", message)]


@pytest.mark.anyio
async def test_session_creation_and_remembered_selection(client, monkeypatch, tmp_path):
    monkeypatch.setenv("TOBBYINBOX_ACCESS_TOKEN", "test-token")
    store = ChatTranscriptStore(tmp_path)
    host = ChatHost(chat_config, build_prompt=chat_prompt, store=store)
    monkeypatch.setattr(chat, "host", host)
    await store.append_turn("inbox", "main", Turn(id="t-1", user="Existing conversation"))
    client.auth = ("tobbyinbox", "test-token")

    try:
        await client.get("/")
        created = await client.post("/chat/sessions/inbox", headers={"Origin": "http://testserver"})
        assert created.status_code == 201
        session = created.json()["session"]
        assert session != "main"

        reloaded = ChatTranscriptStore(tmp_path)
        listing = {info.session: info for info in await reloaded.list_sessions("inbox")}
        assert listing[session].turns == 0
        assert listing["main"].preview == "Existing conversation"
        assert await reloaded.read_turns("inbox", session) == []

        client.cookies.set(SESSION_COOKIE, session)
        assert f'data-session="{session}"' in (await client.get("/")).text
        deleted = await client.delete(
            f"/chat/sessions/inbox/{session}", headers={"Origin": "http://testserver"}
        )
        assert deleted.status_code == 200
        assert {info.session for info in await reloaded.list_sessions("inbox")} == {"main"}
        assert 'data-session="main"' in (await client.get("/")).text
    finally:
        await host.close()
