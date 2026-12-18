import asyncio
from contextlib import asynccontextmanager
import json
from types import SimpleNamespace

import httpx
import pytest

from tobbyinbox import app as module
from tobbyinbox.chat_sessions import ChatTranscriptStore
from tobbyinbox.viewer import ViewerSession
from tobbyinbox.workspace_socket import PROTOCOL


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
async def test_workspace_routes_chat_and_authorized_viewer_on_one_socket(monkeypatch, tmp_path):
    monkeypatch.setenv("TOBBYINBOX_ACCESS_TOKEN", "fixture")
    monkeypatch.setattr(module.chat.host, "_opening_prompt", None)
    monkeypatch.setattr(module.chat.host, "store", ChatTranscriptStore(tmp_path))
    session = ViewerSession(SimpleNamespace(returncode=None), "http://127.0.0.1:1", "upstream-secret", "viewer-lease")
    monkeypatch.setattr(module.viewer, "_session", session)

    async def fake_relay(socket, current):
        assert current is session
        await socket.accept()
        async for message in socket.iter_text():
            await socket.send_text(message)

    monkeypatch.setattr(module, "relay_viewer", fake_relay)
    @asynccontextmanager
    async def connect(cookie: str | None = None):
        headers = [(b"host", b"testserver"), (b"origin", b"http://testserver")]
        if cookie is not None:
            headers.append((b"cookie", f"{module.CHAT_COOKIE}={cookie}".encode("ascii")))
        scope = {
            "type": "websocket", "scheme": "ws", "http_version": "1.1",
            "path": "/chat/ws", "root_path": "", "query_string": b"",
            "headers": headers, "server": ("testserver", 80), "subprotocols": [PROTOCOL],
        }
        incoming, outgoing = asyncio.Queue(), asyncio.Queue()
        await incoming.put({"type": "websocket.connect"})
        async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
            tasks.create_task(module.app(scope, incoming.get, outgoing.put))
            try:
                yield incoming, outgoing
            finally:
                # Let the app handle the disconnect before tearing down its task.
                await incoming.put({"type": "websocket.disconnect", "code": 1000})

    async def send(incoming, channel, id, event, **fields):
        await incoming.put({
            "type": "websocket.receive",
            "text": json.dumps({"channel": channel, "id": id, "event": event, **fields}),
        })

    async def receive(outgoing, channel, id, event):
        packet = await outgoing.get()
        assert packet["type"] == "websocket.send"
        frame = json.loads(packet["text"])
        assert (frame["channel"], frame["id"], frame["event"]) == (channel, id, event)
        return frame.get("data")

    async with connect() as (_, outgoing):
        assert (await outgoing.get())["type"] == "websocket.close"

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=module.app), base_url="http://testserver",
    ) as client:
        home = await client.get("/", auth=("tobbyinbox", "fixture"))
        assert home.status_code == 200
        cookie = home.cookies[module.CHAT_COOKIE]

    async with connect(cookie) as (incoming, outgoing):
        accepted = await outgoing.get()
        assert accepted["type"] == "websocket.accept"
        assert accepted["subprotocol"] == PROTOCOL
        await send(incoming, "viewer", 1, "open", token="invalid")
        await receive(outgoing, "viewer", 1, "close")

        await send(incoming, "chat", 2, "open")
        await receive(outgoing, "chat", 2, "open")
        await send(incoming, "chat", 2, "message", data=json.dumps({"type": "attach", "topic": "test-workspace", "session": "main"}))
        data = json.loads(await receive(outgoing, "chat", 2, "message"))
        assert data["type"] == "attached", data

        await send(incoming, "viewer", 3, "open", token=session.relay_token)
        await receive(outgoing, "viewer", 3, "open")
        await send(incoming, "viewer", 3, "message", data='{"op":"attach"}')
        assert await receive(outgoing, "viewer", 3, "message") == '{"op":"attach"}'
        await send(incoming, "viewer", 3, "close")

        await send(incoming, "chat", 2, "message", data='{"type":"status_query"}')
        data = json.loads(await receive(outgoing, "chat", 2, "message"))
        assert data["type"] == "status", data
