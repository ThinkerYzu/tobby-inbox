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
async def test_saved_script_reuses_current_document_in_new_tabbraid_session(tmp_path):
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
                    for topic, phrase in {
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
                async with gateway("second") as client:
                    second = await open_mail(client, origin, "open-second")
                    assert second != first
                    assert await run(client, second, "read-second") == 'Subject: "new" Pick up a package'
        finally:
            server.shutdown()
            worker.join()
