"""The chat agent is reminded to save a script when it runs its own code on a site request after request."""

import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import shutil
import sys
from threading import Thread
from types import SimpleNamespace
from unittest.mock import AsyncMock

from mcp import Client, StdioServerParameters, types
import pytest

from tobbyinbox.app import chat, chat_prompt
from tobbyinbox.chat_guides import CHAT_GUIDES
from tobbyinbox.chat_sessions import ChatTranscriptStore
from tobbyinbox.script_reminder import REPEATED_REQUESTS, SAVE_RULE, ScriptReminder, SiteRequests
from tobbyinbox.scripts import ScriptRegistry

SITE = "https://news.example.com"
OTHER = "https://shop.example.com"
VALUE = {"operation_id": "op", "state": "done", "result": {"kind": "value", "value": ["A headline"]}}


@pytest.fixture
def anyio_backend():
    return "asyncio"


def reply(data, *, error=False):
    return types.CallToolResult(content=[types.TextContent(type="text", text=json.dumps(data))],
                                structured_content=data, is_error=error)


class FakeBrowser:
    """A page whose main frame is `url`, with one frame of another site."""

    def __init__(self, url=SITE + "/today"):
        self.url = url
        self.result = reply(VALUE)

    async def call_tool(self, name, args):
        if name == "page.info":
            return reply({"frames": [{"frame_id": "main", "url": self.url},
                                     {"frame_id": "ad", "url": OTHER + "/banner"}]})
        assert name == "page.evaluate"
        return self.result


@pytest.fixture
def world(tmp_path):
    requests = SiteRequests(tmp_path / "chat")
    registry = ScriptRegistry(tmp_path / "scripts.sqlite3")
    return SimpleNamespace(requests=requests, registry=registry, browser=FakeBrowser(),
                           reminder=ScriptReminder(requests, "main", registry), state=tmp_path)


async def run(world, **args):
    """Run a script and return its reminder, after checking that the rest of the result is unchanged."""
    result = await world.reminder.evaluate(world.browser, {"runtime_id": "r", "script": "() => 1", **args})
    data = dict(result.structured_content)
    note = data.pop("reminder", None)
    assert data == world.browser.result.structured_content
    assert result.content[0] == world.browser.result.content[0]
    assert [item.text for item in result.content[1:]] == ([note] if note else [])
    return note


def save(registry, name, origin):
    registry.save(name, origin, "read", "Read.", {"type": "object"}, "A list.", "() => 1")


@pytest.mark.anyio
async def test_the_third_request_gets_one_note_however_often_scripts_run(world):
    for number in range(1, REPEATED_REQUESTS + 2):
        world.requests.begin("main")
        notes = [await run(world) for _ in range(3)]
        if number < REPEATED_REQUESTS:
            assert notes == [None] * 3
        else:
            assert f"user request {number} " in notes[0] and SITE in notes[0] and "No script is saved" in notes[0]
            assert notes[1:] == [None, None]


@pytest.mark.anyio
async def test_sites_and_chats_are_counted_separately(world):
    other_chat = ScriptReminder(world.requests, "other", world.registry)
    for number in range(1, REPEATED_REQUESTS + 1):
        world.requests.begin("main")
        assert bool(await run(world)) == (number == REPEATED_REQUESTS)
        if number > 1:
            assert await run(world, frame_id="ad") is None
    # A new request of one chat starts nothing in another.
    for _ in range(REPEATED_REQUESTS):
        world.requests.begin("main")
        assert "reminder" not in (await other_chat.evaluate(world.browser, {"runtime_id": "r"})).structured_content


@pytest.mark.anyio
async def test_the_note_names_the_scripts_saved_for_the_site(world):
    save(world.registry, "read-headlines", SITE)
    save(world.registry, "read-weather", SITE)
    save(world.registry, "read-prices", OTHER)
    for _ in range(REPEATED_REQUESTS):
        world.requests.begin("main")
        note = await run(world)
    assert "read-headlines, read-weather" in note and "read-prices" not in note


@pytest.mark.anyio
async def test_failed_scripts_and_pages_without_a_site_are_not_counted(world):
    failed = reply({"state": "failed", "error": {"code": "script_error"}}, error=True)
    good = world.browser.result
    for url, result in ((SITE, failed), ("about:blank", good), (None, good)):
        world.browser.url, world.browser.result = url, result
        for _ in range(REPEATED_REQUESTS + 1):
            world.requests.begin("main")
            assert await run(world) is None


@pytest.mark.anyio
async def test_a_broken_count_never_stops_the_chat(world):
    world.requests.path.parent.mkdir()
    world.requests.path.write_text("This is no database, but the chat must work anyway.")
    world.requests.begin("main")
    assert await run(world) is None


@pytest.mark.anyio
async def test_the_count_survives_a_restart_and_goes_with_the_chat(world):
    # A state directory from before the count existed.
    store = ChatTranscriptStore(world.state / "chat")
    store.remember("inbox", "main")
    store.site_requests.begin("main")
    await store.clear("inbox", "never-used")
    assert not world.requests.path.exists()

    for number in range(1, REPEATED_REQUESTS + 1):
        # The server and the gateway both start again before each request.
        store = ChatTranscriptStore(world.state / "chat")
        store.site_requests.begin("main")
        world.reminder = ScriptReminder(SiteRequests(world.state / "chat"), "main", world.registry)
        assert bool(await run(world)) == (number == REPEATED_REQUESTS)
    assert [info.session for info in await store.list_sessions("inbox")] == ["main"]

    await store.clear("inbox", "main")
    assert world.requests.count("main", SITE) == 1


@pytest.mark.anyio
async def test_a_chat_message_starts_a_request(tmp_path, monkeypatch):
    monkeypatch.setattr(chat.host, "handoff_profile", AsyncMock())
    requests = SiteRequests(tmp_path)
    monkeypatch.setattr(chat.host.store, "site_requests", requests)
    assert [requests.count("main", SITE), requests.count("main", SITE)] == [1, None]
    assert await chat_prompt("inbox", "main", "Do again", None) == "Do again"
    assert requests.count("main", SITE) == 2
    assert b"Do again" not in requests.path.read_bytes()


def test_the_browser_guide_has_the_rule():
    assert SAVE_RULE in CHAT_GUIDES["browser"]


@pytest.mark.anyio
@pytest.mark.skipif(shutil.which("tabbraid") is None, reason="Install the browser extra.")
async def test_the_real_gateway_reminds_the_agent_but_not_for_saved_scripts(tmp_path):
    class Page(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(b"<!doctype html><h1>News</h1>")

        def log_message(self, *args):
            pass

    requests = SiteRequests(tmp_path / "chat")
    with ThreadingHTTPServer(("127.0.0.1", 0), Page) as server:
        Thread(target=server.serve_forever).start()
        try:
            origin = f"http://127.0.0.1:{server.server_port}"
            async with asyncio.timeout(45), Client(StdioServerParameters(command=sys.executable, args=[
                "-m", "tobbyinbox.browser_mcp", "--tabbraid", "tabbraid", "--profile", str(tmp_path / "main"),
                "--database", str(tmp_path / "scripts.sqlite3"), "--chat-session=main",
            ]), mode="2026-07-28", read_timeout_seconds=30) as client:
                async def call(tool, /, **args):
                    result = await client.call_tool(tool, args)
                    assert not result.is_error, result
                    return result.structured_content

                tab = (await call("runtime.open", url=origin, operation_id="open"))["runtime_id"]
                document = (await call("page.info", runtime_id=tab))["frames"][0]["document_id"]
                await call("scripts.save", name="read-news", origin=origin, operation="read", description="Read.",
                           input_schema={"type": "object"}, output_description="A heading.", source="() => 1")

                async def evaluate(operation):
                    return await call("page.evaluate", runtime_id=tab, document_id=document, operation_id=operation,
                                      script="() => document.querySelector('h1').textContent")

                for number in range(REPEATED_REQUESTS):
                    requests.begin("main")
                    ran = await call("scripts.run", name="read-news", runtime_id=tab, operation_id=f"s{number}",
                                     arguments={})
                    assert "reminder" not in ran
                for number in range(1, REPEATED_REQUESTS + 1):
                    requests.begin("main")
                    result = await evaluate(f"e{number}")
                    assert result["result"]["value"] == "News"
                    assert ("reminder" in result) == (number == REPEATED_REQUESTS)
                assert "read-news" in result["reminder"]
                assert "reminder" not in await evaluate("again")
        finally:
            server.shutdown()
