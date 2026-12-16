import shutil
import sys

import httpx
from mcp import Client, StdioServerParameters
import pytest

from tobbyinbox.app import app
from tobbyinbox.browser_mcp import todo_tool
from tobbyinbox.todos import TodoNotFound, TodoStore

ORIGIN = "http://testserver"


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def owner(tmp_path, monkeypatch):
    monkeypatch.setenv("TOBBYINBOX_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("TOBBYINBOX_ACCESS_TOKEN", "test-token")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=ORIGIN,
        auth=("tobbyinbox", "test-token"),
    ) as client:
        yield client


def test_to_do_partial_updates_and_completion_are_persistent(tmp_path):
    path = tmp_path / "todos.sqlite3"
    store = TodoStore(path)
    item = store.create(" Confirm the room ", "Call Avery after lunch.")

    reopened = TodoStore(path)
    assert reopened.update(item.id, title="Confirm the booking").details == item.details
    assert reopened.update(item.id, details="").details == ""
    complete = reopened.complete(item.id)
    assert complete.completed_at
    assert reopened.complete(item.id) == complete
    assert reopened.list() == []
    assert reopened.list("completed") == [complete]


def test_blank_inputs_and_missing_items_are_rejected(tmp_path):
    store = TodoStore(tmp_path / "todos.sqlite3")
    with pytest.raises(ValueError, match="title"):
        store.create("  ")
    item = store.create("Confirm the room")
    with pytest.raises(ValueError, match="progress note"):
        store.add_progress(item.id, "", author="user")
    with pytest.raises(TodoNotFound):
        store.add_progress(item.id + 1, "A note", author="assistant")
    with pytest.raises(TodoNotFound):
        store.complete(item.id + 1)
    assert store.view(item.id) == (item, [])


@pytest.mark.anyio
async def test_web_and_tool_actions_share_items_and_progress(owner, tmp_path):
    fields = {"title": "Confirm the room", "details": "<Avery> asked for a reply."}
    owner.auth = None
    assert (await owner.get("/todos")).status_code == 401
    owner.auth = ("tobbyinbox", "test-token")
    assert (await owner.post("/todos/new", data=fields)).status_code == 403

    headers = {"Origin": ORIGIN}
    created = await owner.post("/todos/new", data=fields, headers=headers)
    assert created.status_code == 303
    location = created.headers["location"]
    todo_id = int(location.rsplit("/", 1)[1])
    assert "&lt;Avery&gt;" in (await owner.get(location)).text
    assert todo_tool("todos.list", {}, tmp_path)["todos"][0]["title"] == "Confirm the room"

    todo_tool("todos.update", {"todo_id": todo_id, "title": "Confirm the Thursday room"}, tmp_path)
    todo_tool("todos.add_progress", {"todo_id": todo_id, "text": "Avery has the request."}, tmp_path)
    note = await owner.post(
        f"{location}/progress", data={"text": "Reply by noon."}, headers=headers,
    )
    assert note.status_code == 303
    view = await owner.get(location)
    assert "Confirm the Thursday room" in view.text
    assert "Avery has the request." in view.text
    assert "Assistant" in view.text
    progress = todo_tool("todos.get", {"todo_id": todo_id}, tmp_path)["progress"]
    assert [(note["author"], note["text"]) for note in progress] == [
        ("assistant", "Avery has the request."), ("user", "Reply by noon."),
    ]

    finished = await owner.post(f"{location}/complete", headers=headers)
    assert finished.status_code == 303
    assert todo_tool("todos.get", {"todo_id": todo_id}, tmp_path)["todo"]["completed_at"]
    assert "Confirm the Thursday room" in (await owner.get("/todos?status=completed")).text
    assert "Confirm the Thursday room" not in (await owner.get("/todos")).text


@pytest.mark.anyio
@pytest.mark.skipif(shutil.which("tabbraid") is None, reason="Install the browser extra.")
async def test_assistant_mcp_create_and_complete_appear_in_web_ui(owner, tmp_path):
    gateway = StdioServerParameters(command=sys.executable, args=[
        "-m", "tobbyinbox.browser_mcp", "--tabbraid", "tabbraid",
        "--profile", str(tmp_path / "profile"), "--database", str(tmp_path / "scripts.sqlite3"),
    ])
    async with Client(gateway, mode="2026-07-28", read_timeout_seconds=15) as client:
        assert "todos.create" in {tool.name for tool in (await client.list_tools()).tools}
        saved = await client.call_tool("todos.create", {"title": "Check the delivery"})
        todo_id = saved.structured_content["id"]
        assert "Check the delivery" in (await owner.get("/todos")).text
        edited = await owner.post(
            f"/todos/{todo_id}/edit", data={"title": "Check the package", "details": "On Friday"},
            headers={"Origin": ORIGIN},
        )
        assert edited.status_code == 303
        item = await client.call_tool("todos.get", {"todo_id": todo_id})
        assert item.structured_content["todo"]["title"] == "Check the package"
        completed = await client.call_tool("todos.complete", {"todo_id": todo_id})
        assert completed.structured_content["completed_at"]
        assert "Check the package" in (await owner.get("/todos?status=completed")).text
