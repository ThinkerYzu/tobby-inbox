import json
from types import SimpleNamespace

from fastapi.testclient import TestClient
import pytest
from starlette.websockets import WebSocketDisconnect

from tobbyinbox import app as module
from tobbyinbox.chat_sessions import ChatTranscriptStore
from tobbyinbox.viewer import ViewerSession
from tobbyinbox.workspace_socket import PROTOCOL


def test_workspace_routes_chat_and_authorized_viewer_on_one_socket(monkeypatch, tmp_path):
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
    headers = {"Origin": "http://testserver"}

    def connect():
        return client.websocket_connect("/chat/ws", subprotocols=[PROTOCOL], headers=headers)

    def send(ws, channel, id, event, **fields):
        ws.send_json({"channel": channel, "id": id, "event": event, **fields})

    def receive(ws, channel, id, event):
        frame = ws.receive_json()
        assert (frame["channel"], frame["id"], frame["event"]) == (channel, id, event)
        return frame.get("data")

    client = TestClient(module.app)
    with pytest.raises(WebSocketDisconnect), connect():
        pass
    assert client.get("/", auth=("tobbyinbox", "fixture")).status_code == 200
    with connect() as ws:
        assert ws.accepted_subprotocol == PROTOCOL
        ws.send_json({"event": "ping"})
        assert ws.receive_json() == {"event": "pong"}
        send(ws, "viewer", 1, "open", token="invalid")
        receive(ws, "viewer", 1, "close")

        send(ws, "chat", 2, "open")
        receive(ws, "chat", 2, "open")
        send(ws, "chat", 2, "message", data=json.dumps({"type": "attach", "topic": "test-workspace", "session": "main"}))
        data = json.loads(receive(ws, "chat", 2, "message"))
        assert data["type"] == "attached", data

        send(ws, "viewer", 3, "open", token=session.relay_token)
        receive(ws, "viewer", 3, "open")
        send(ws, "viewer", 3, "message", data='{"op":"attach"}')
        assert receive(ws, "viewer", 3, "message") == '{"op":"attach"}'
        send(ws, "viewer", 3, "close")

        send(ws, "chat", 2, "message", data='{"type":"status_query"}')
        data = json.loads(receive(ws, "chat", 2, "message"))
        assert data["type"] == "status", data
