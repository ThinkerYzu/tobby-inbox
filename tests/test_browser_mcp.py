"""Exercise the modern MCP gateway against the optional TabBraid wheel."""

from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import shutil
import sys
from threading import Thread

import anyio
from mcp import Client, StdioServerParameters
import pytest


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
@pytest.mark.skipif(shutil.which("tabbraid") is None, reason="Install the browser extra.")
@pytest.mark.parametrize("scheduled_run", [False, True])
async def test_saved_script_reuses_current_document_in_new_tabbraid_session(tmp_path, scheduled_run):
    mailbox = tmp_path / "mail"
    mailbox.mkdir()
    index = mailbox / "index.html"
    handler = partial(SimpleHTTPRequestHandler, directory=mailbox)
    database = tmp_path / "scripts.sqlite3"

    def gateway(profile):
        return Client(StdioServerParameters(
            command=sys.executable,
            args=[
                "-m", "tobbyinbox.browser_mcp", "--tabbraid", "tabbraid",
                "--profile", str(tmp_path / profile), "--database", str(database),
            ],
        ), mode="2026-07-28", read_timeout_seconds=15)

    async def open_mail(client, origin, operation_id):
        reply = await client.call_tool("runtime.open", {"url": origin, "operation_id": operation_id})
        assert not reply.is_error, reply
        return reply.structured_content["runtime_id"]

    async def run(client, tab, operation_id):
        reply = await client.call_tool("scripts.run", {
            "name": "read-mail", "runtime_id": tab, "operation_id": operation_id,
            "arguments": {"label": 'Subject: "new"'},
        })
        assert not reply.is_error, reply
        return reply.structured_content["result"]["value"]

    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        origin = f"http://127.0.0.1:{server.server_port}"
        worker = Thread(target=server.serve_forever)
        worker.start()
        try:
            with anyio.fail_after(45):
                index.write_text("<!doctype html><h1>Room booking for Thursday</h1>")
                async with gateway("first") as client:
                    names = {tool.name for tool in (await client.list_tools()).tools}
                    assert {"page.evaluate", "scripts.save", "scripts.run"} <= names
                    assert "guides.get" in names
                    assert {"applications." + op for op in ("list", "inspect", "validate", "save", "run")} <= names
                    for topic, phrase in {
                        "applications": "applications.validate",
                        "profile": "numbered list", "browser": "scripts.save",
                        "library": "MAINTENANCE.md", "database": "database.schema",
                    }.items():
                        guide = await client.call_tool("guides.get", {"topic": topic})
                        assert phrase in guide.structured_content["instructions"]
                    invalid = await client.call_tool("guides.get", {"topic": "../private"})
                    assert invalid.is_error
                    assert (await client.list_resources()).resources
                    first = await open_mail(client, origin, "open-first")
                    saved = await client.call_tool("scripts.save", {
                        "name": "read-mail", "origin": origin, "operation": "read",
                        "description": "Read a fixture subject.",
                        "input_schema": {
                            "type": "object", "properties": {"label": {"type": "string"}},
                            "required": ["label"],
                        },
                        "output_description": "A label followed by the page heading.",
                        "source": "(args) => args.label + ' ' + document.querySelector('h1').textContent",
                    })
                    assert not saved.is_error, saved
                    assert (await run(client, first, "read-first")).endswith("Room booking for Thursday")

                index.write_text("<!doctype html><h1>Pick up a package</h1>")
                scheduled = StdioServerParameters(command=sys.executable, args=[
                    "-m", "tobbyinbox.scheduled_mcp", str(tmp_path), str(tmp_path / "second"), "tabbraid",
                ])
                second_client = (Client(scheduled, mode="2026-07-28", read_timeout_seconds=15)
                                 if scheduled_run else gateway("second"))
                async with second_client as client:
                    assert "runtime.open" in {t.name for t in (await client.list_tools()).tools}
                    if scheduled_run:
                        assert not (tmp_path / "second").exists()
                    second = await open_mail(client, origin, "open-second")
                    assert second != first
                    assert await run(client, second, "read-second") == 'Subject: "new" Pick up a package'
        finally:
            server.shutdown()
            worker.join()


@pytest.mark.anyio
@pytest.mark.skipif(shutil.which("tabbraid") is None, reason="Install the browser extra.")
async def test_busy_main_does_not_block_scheduled_todos(tmp_path):
    profile = str(tmp_path / "main")
    occupied = StdioServerParameters(command="tabbraid", args=["--mcp-stdio", "--profile", profile])
    app = StdioServerParameters(command=sys.executable, args=[
        "-m", "tobbyinbox.scheduled_mcp", str(tmp_path), profile, "tabbraid",
    ])
    async with Client(app, mode="2026-07-28", read_timeout_seconds=15) as client:
        async with Client(occupied, mode="2026-07-28") as owner:
            await owner.call_tool("runtime.list", {})
            reply = await client.call_tool("runtime.list", {})
            assert reply.is_error and "busy" in reply.structured_content["error"]
            assert not (await client.call_tool("todos.list", {})).is_error
            assert not (await owner.call_tool("runtime.list", {})).is_error
        # A failed start is not remembered once the other user lets go.
        reply = await client.call_tool("runtime.list", {})
        assert not reply.is_error, reply


@pytest.mark.anyio
async def test_scheduled_local_tools_without_tabbraid(tmp_path):
    server = StdioServerParameters(command=sys.executable, args=[
        "-m", "tobbyinbox.scheduled_mcp", str(tmp_path), str(tmp_path / "main"), "",
    ])
    async with Client(server, mode="2026-07-28") as client:
        names = {t.name for t in (await client.list_tools()).tools}
        assert "runtime.open" not in names
        assert not (await client.call_tool("guides.get", {"topic": "library"})).is_error
        assert not (await client.call_tool("library.list", {})).is_error
        ids = []
        for title in ("Buy", "Pack"):
            item = await client.call_tool("todos.create", {"title": title})
            ids.append(item.structured_content["id"])
        linked = await client.call_tool("todos.link", {"todo_id": ids[1], "prerequisite_id": ids[0]})
        assert linked.structured_content["status"] == "blocked"
        assert (await client.call_tool("todos.complete", {"todo_id": ids[1]})).is_error
