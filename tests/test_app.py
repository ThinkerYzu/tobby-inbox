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
