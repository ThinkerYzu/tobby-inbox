import httpx
import pytest

from tobbyinbox.app import app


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
    assert '<a href="/browser">Browser sign-in' in response.text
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
