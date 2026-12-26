from hashlib import sha256
import re

import httpx
import pytest
from r2d2box import Turn

from tobbyinbox.app import app, chat, chat_config, chat_prompt
from tobbyinbox.chat_sessions import ChatHost, ChatTranscriptStore
from tobbyinbox.web_access import sessions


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
async def test_custom_login_id_controls_inbox_and_chat_access(client, monkeypatch):
    monkeypatch.setenv("TOBBYINBOX_ACCESS_TOKEN", "test-token")
    monkeypatch.setenv("TOBBYINBOX_LOGIN_ID", "reviewer")

    assert (await client.get("/", auth=("tobbyinbox", "test-token"))).status_code == 401
    assert (await client.get("/", auth=("reviewer", "wrong-token"))).status_code == 401
    assert (await client.get("/", auth=("reviewer", "test-token"))).status_code == 200
    assert (await client.get("/chat/sessions/inbox", auth=("reviewer", "test-token"))).status_code == 200
    assert (await client.get("/chat/sessions/inbox", auth=("tobbyinbox", "test-token"))).status_code == 401


@pytest.mark.anyio
async def test_owner_can_open_inbox(client, monkeypatch):
    monkeypatch.setenv("TOBBYINBOX_ACCESS_TOKEN", "test-token")

    response = await client.get("/", auth=("tobbyinbox", "test-token"))

    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    assert "<h1>TobbyInbox</h1>" in response.text
    assert '<a href="/" aria-current="page">Chat' in response.text
    assert '<a href="/browser">Browser' in response.text
    assets = re.findall(r'(?:href|src)="(/(?:chat/)?static/[^"]+)"', response.text)
    assert {url.split("?")[0] for url in assets} >= {
        "/static/workspace.css",
        "/static/workspace.js",
        "/static/chat-sessions.js",
        "/chat/static/r2d2box.js",
    }
    for url in assets:
        asset = await client.get(url, auth=("tobbyinbox", "test-token"))
        assert asset.status_code == 200
        assert url.endswith("?v=" + sha256(asset.content).hexdigest()[:16])


@pytest.mark.anyio
async def test_direct_todos_entry_uses_chat_workspace_assets(client, monkeypatch, tmp_path):
    monkeypatch.setenv("TOBBYINBOX_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("TOBBYINBOX_ACCESS_TOKEN", "test-token")
    monkeypatch.setattr("tobbyinbox.web_ui.has_parent_transport", lambda: True)

    before_signin = await client.get("/todos")
    assert before_signin.status_code == 401
    assert "set-cookie" not in before_signin.headers

    auth = ("tobbyinbox", "test-token")
    todos = await client.get("/todos", auth=auth)
    assert todos.status_code == 200
    assert (await client.get("/chat/static/r2d2box.js", auth=auth)).status_code == 200
    chat_page = await client.get("/", auth=auth)
    scripts = r'<script src="([^"]+)"'
    assert re.findall(scripts, todos.text) == re.findall(scripts, chat_page.text)
    assert "/static/workspace-socket.js?v=" in todos.text


@pytest.mark.anyio
async def test_chat_assets_and_sessions_require_access(client, monkeypatch):
    monkeypatch.setenv("TOBBYINBOX_ACCESS_TOKEN", "test-token")

    assert (await client.get("/chat/static/r2d2box.js")).status_code == 401
    assert (await client.get("/chat/sessions/inbox")).status_code == 401

    client.auth = ("tobbyinbox", "test-token")
    home = await client.get("/")
    assert "/chat/static/r2d2box.js" in home.text
    assert "set-cookie" not in home.headers
    assert (await client.get("/chat/static/r2d2box.js")).status_code == 200
    sessions = await client.get("/chat/sessions/inbox")
    assert sessions.status_code == 200
    assert sessions.json()["sessions"] == []

    cross_origin = await client.post(
        "/chat/sessions/inbox", headers={"Origin": "http://other.example"}
    )
    assert cross_origin.status_code == 403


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

        client.cookies.set(sessions.cookie_name("last_chat"), session)
        assert f'data-session="{session}"' in (await client.get("/")).text
        deleted = await client.delete(
            f"/chat/sessions/inbox/{session}", headers={"Origin": "http://testserver"}
        )
        assert deleted.status_code == 200
        assert {info.session for info in await reloaded.list_sessions("inbox")} == {"main"}
        assert 'data-session="main"' in (await client.get("/")).text
    finally:
        await host.close()
