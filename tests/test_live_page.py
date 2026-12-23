"""The agent's own browser page, handed to a Secret Holder and taken back cleared or closed."""

import asyncio
from contextlib import asynccontextmanager
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
from pathlib import Path
import signal
import sys
from threading import Thread
from urllib.parse import parse_qs, urlsplit

from mcp import Client, StdioServerParameters, types
import pytest

from test_form_requests import with_holder
from test_job_browser import SCRIPT, needs_tabbraid, processes, until
from tobbyinbox import browser_cache
from tobbyinbox.browser_cache import PrivateCache, cache_cleanup, caches_path, delete_unused_caches
from tobbyinbox.browser_mcp import ChatBrowser
from tobbyinbox.browser_share import BrowserShare
from tobbyinbox.holder_link import create_secret, holder_lifespan, secret_path
from tobbyinbox.holder_page import BrowserLost
from tobbyinbox.live_page import LivePage
from tobbyinbox.personal_data import reset_personal_data
from tobbyinbox.viewer import ViewerManager

SECRET, SESSION = "MARKER-SECRET-1", "MARKER-SESSION-1"
NOTE = "The agent wrote this"


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def surroundings(monkeypatch, tmp_path):
    monkeypatch.delenv("TOBBYINBOX_HOLDER_HOST", raising=False)
    monkeypatch.setenv("TOBBYINBOX_HOLDER_PORT", "0")
    monkeypatch.setenv("TOBBYINBOX_APP_ORIGIN", "http://app.example.test")
    monkeypatch.setenv("TOBBYINBOX_VIEWER_ORIGIN", "http://viewer.example.test")
    (tmp_path / "home").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))


class Page(BaseHTTPRequestHandler):
    """A form whose value ends up everywhere a page can leave it: address, history, storage and errors."""

    def answer(self, body, **headers):
        body = f"<!doctype html><title>Site</title>{body}".encode()
        self.send_response(303 if "Location" in headers else 200)
        for name, value in {"Content-Type": "text/html", "Content-Length": str(len(body)), **headers}.items():
            self.send_header(name.replace("_", "-"), value)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        url = urlsplit(self.path)
        if url.path == "/form":
            self.answer("<form action=/sent><label>Note <input name=note></label>"
                        "<label>Secret <input name=secret></label><button>Send</button></form>")
        elif url.path == "/sent":
            secret = parse_qs(url.query).get("secret", [""])[0]
            self.server.received.append(secret)
            self.answer(f"<h1>Sent</h1><p>{escape(secret)}</p><script>const secret = {json.dumps(secret)};"
                        "sessionStorage.kept = secret; console.error('failed: ' + secret);"
                        "history.pushState({secret}, '', '/sent?again=' + secret)</script>",
                        Set_Cookie=f"sid={SESSION}; Path=/; HttpOnly")
        elif url.path == "/login":
            self.answer("<form action=/check method=post><input type=password name=password><button>Sign in</button></form>")
        elif url.path == "/account":
            self.answer("<h1>Welcome</h1>" if SESSION in self.headers.get("Cookie", "") else "<h1>Signed out</h1>")
        elif url.path == "/popup":
            self.answer("<form action=/form target=_blank><button>Open</button></form>")
        else:
            self.answer("<h1>Home</h1>")

    def do_POST(self):
        self.server.received.append(parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode())["password"][0])
        self.answer("", Location="/account", Set_Cookie=f"sid={SESSION}; Path=/; HttpOnly")

    def log_message(self, *args):
        pass


@pytest.fixture
def site():
    with ThreadingHTTPServer(("127.0.0.1", 0), Page) as server:
        server.received = []
        server.origin = f"http://127.0.0.1:{server.server_port}"
        worker = Thread(target=server.serve_forever)
        worker.start()
        yield server
        server.shutdown()
        worker.join()


class Agent:
    """The agent's side: its tools through the real gateway process, and everything they ever returned."""

    def __init__(self, client, mailbox):
        self.client = client
        self.mailbox = mailbox
        self.saw = []
        self.runtime_id = None
        self.operations = 0

    async def call(self, name, **args):
        reply = await self.client.call_tool(name, args)
        self.saw.append(reply.model_dump_json())
        return reply.structured_content

    async def open(self, url):
        self.runtime_id = (await self.call("runtime.open", url=url, operation_id="open"))["runtime_id"]

    async def info(self):
        return await self.call("page.info", runtime_id=self.runtime_id)

    async def page(self, tool, *, operation_id=None, **args):
        """Run a page tool on the current document."""
        self.operations += 1
        document = (await self.info())["frames"][0]["document_id"]
        if tool not in ("page.read", "page.clear_history"):
            args["operation_id"] = operation_id or f"agent-{self.operations}"
        return await self.call(tool, runtime_id=self.runtime_id, document_id=document, **args)

    async def claimed(self, url):
        """Post a request, take it as the Holder with this browser, and return the job and its browser."""
        view = await self.call("form.request", url=url, goal="Fill in the form")
        job = self.mailbox.claim(view["job_id"])
        return job, self.mailbox.page(job.id)

    async def outcome(self, job):
        return await self.call("form.wait", job_id=job.id)


@asynccontextmanager
async def agent_gateway(state, manager, *, holder=True):
    """A chat's tool gateway in its own process. Tests take its jobs themselves, unless a real `holder` will."""
    if holder:
        with_holder(manager.requests)
    async with manager.accept_shares(), Client(StdioServerParameters(command=sys.executable, args=[
        "-m", "tobbyinbox.browser_mcp", "--tabbraid", "tabbraid", "--profile", str(state / "main"),
        "--database", str(state / "scripts.sqlite3"),
        "--viewer-socket", str(manager.share_socket), "--chat-session=main",
    ]), mode="2026-07-28", read_timeout_seconds=60) as client:
        yield Agent(client, manager.requests)


async def document_of(browser):
    return (await browser.call("page.info", {}))["result"]["frames"][0]["document_id"]


async def field(browser, document, name):
    items = (await browser.call("page.read", {"document_id": document}))["result"]["items"]
    return next(item for item in items if item["type"] == "field" and item["name"] == name)


async def fill(browser, text=SECRET):
    """Type `text` into the secret field and send the form, as a Holder would."""
    document = await document_of(browser)
    target = {"node_ref": (await field(browser, document, "secret"))["node_ref"]}
    typed = await browser.call("page.type", {
        "document_id": document, "operation_id": "fill", "target": target, "text": text})
    assert typed["ok"] and typed["result"]["operation_id"] == "fill"
    assert (await browser.call("page.click", {
        "document_id": document, "operation_id": "send", "target": {"selector": "button"}}))["ok"]
    async with asyncio.timeout(10):
        while await document_of(browser) == document:
            await asyncio.sleep(0.05)
    return document


@pytest.mark.anyio
@needs_tabbraid
async def test_only_a_page_without_a_script_is_handed_over_with_its_input(tmp_path, site):
    manager = ViewerManager()
    async with asyncio.timeout(50), agent_gateway(tmp_path, manager) as agent:
        form = site.origin + "/form"
        await agent.open(form)
        await agent.page("page.evaluate", script="() => document.title")
        refused = await agent.call("form.request", url=form, goal="Fill in the form")
        assert refused["error"].startswith("page_injected") and "page.clear_history" in refused["error"]
        # Nothing was posted, and the agent has its page back to do what the error says.
        assert not manager.requests.jobs
        await agent.page("page.clear_history")
        assert "error" not in await agent.page("page.navigate", action="reload")

        await agent.page("page.type", target={"selector": "[name=note]"}, text=NOTE)
        await agent.page("page.read")
        before = (await agent.info())["frames"][0]["document_id"]
        job, browser = await agent.claimed(form)
        document = await document_of(browser)
        assert document == before and (await field(browser, document, "note"))["value"] == NOTE

        # The same page goes back untouched if the Holder never took it.
        manager.requests.finish(job.id, "failed", "", site.origin + "/home")
        assert (await agent.outcome(job))["browser"] == "cleared"
        view = await agent.call("form.request", url=form, goal="Again")
        assert (await agent.call("form.cancel", job_id=view["job_id"]))["browser"] == "kept"
        assert (await agent.info())["url"] == site.origin + "/home"


@pytest.mark.anyio
@needs_tabbraid
async def test_nothing_of_the_holders_page_can_be_recovered_after_clear(tmp_path, site, caplog, capfd):
    caplog.set_level(logging.DEBUG)
    manager = ViewerManager()
    async with asyncio.timeout(50), agent_gateway(tmp_path, manager) as agent:
        await agent.open(site.origin + "/form")
        # The Holder uses this ID too. It must act, not get the agent's old outcome.
        await agent.page("page.type", operation_id="fill", target={"selector": "[name=note]"}, text=NOTE)
        job, browser = await agent.claimed(site.origin + "/form")
        await fill(browser)
        assert site.received == [SECRET]

        # Each of these has the marker now, so finding none later means that it was cleared.
        document = await document_of(browser)
        stored = await browser.call("page.evaluate", {
            "document_id": document, "operation_id": "look",
            "script": "() => [sessionStorage.kept, history.state.secret, location.href]"})
        assert json.dumps(stored).count(SECRET) == 3
        assert SECRET in json.dumps(await browser.call("page.diagnostics", {"cursor": 0}))
        assert (await browser.call("operation.status", {"operation_id": "look"}))["result"]["state"] == "done"

        manager.requests.finish(job.id, "done", "Sent.", site.origin + "/home")
        outcome = await agent.outcome(job)
        assert (outcome["state"], outcome["message"], outcome["browser"]) == ("done", "Sent.", "cleared")
        info = await agent.info()
        assert info["url"] == site.origin + "/home" and info["runtime_id"] == agent.runtime_id
        assert info["injected"] is False

        for operation in ("fill", "send", "look", "open"):
            assert (await agent.call("operation.status", operation_id=operation))["state"] == "unknown"
        assert (await agent.call("page.diagnostics", runtime_id=agent.runtime_id, cursor=0))["entries"] == []
        left = await agent.page("page.evaluate", script=(
            "() => [sessionStorage.length, history.length, history.state, document.referrer]"))
        assert left["result"]["value"] == [0, 1, None, ""]
        for action in ("back", "forward"):
            assert (await agent.page("page.navigate", action=action))["error"]["code"] == "no_history_entry"
        await agent.page("page.read")
        await agent.call("runtime.list")
        await agent.client.list_resources()
        # The browser keeps the site's sign-in.
        await agent.page("page.navigate", action="goto", url=site.origin + "/account")
        assert "Welcome" in json.dumps(await agent.page("page.read"))
    said = "".join([*agent.saw, caplog.text, *capfd.readouterr()])
    assert SECRET not in said and NOTE not in caplog.text
    assert list(caches_path(tmp_path).glob("chat-*")) == []


@pytest.mark.anyio
@needs_tabbraid
@pytest.mark.parametrize("ending", ["close", "fragment", "unreachable", "unfinished", "cancel", "killed"])
async def test_every_other_ending_closes_the_browser_and_keeps_the_sign_in(tmp_path, site, ending):
    manager, caches = ViewerManager(), caches_path(tmp_path)
    async with asyncio.timeout(50), agent_gateway(tmp_path, manager) as agent:
        await agent.open(site.origin + "/form")
        job, browser = await agent.claimed(site.origin + "/form")
        await fill(browser)
        document = await document_of(browser)
        assert processes(caches)
        # The page has changed its own address, so only this one names the same document.
        url = {"fragment": f"{site.origin}/sent?again={SECRET}#top", "unreachable": "http://127.0.0.1:1/"}.get(ending, site.origin + "/home")
        busy = None
        if ending in ("unfinished", "cancel"):
            busy = asyncio.create_task(browser.call("page.evaluate", {
                "document_id": document, "operation_id": "busy", "timeout_ms": 60000, "script": "() => {while (1);}"}))
            await asyncio.sleep(0.3)
        if ending == "killed":
            for process in processes(caches):
                os.kill(process, signal.SIGKILL)
            with pytest.raises(BrowserLost):
                await browser.call("page.info", {})
        elif ending == "cancel":
            manager.requests.cancel(job.id, "The owner cancelled the request.")
        else:
            manager.requests.finish(job.id, "done", "Sent.", None if ending == "close" else url)
        outcome = await agent.outcome(job)
        assert outcome["browser"] == "closed"
        assert outcome["state"] == {"killed": "failed", "cancel": "cancelled"}.get(ending, "done")
        if busy:
            with pytest.raises(BrowserLost):
                await busy
        # By the time the agent hears of it, the process and its files are gone.
        assert processes(caches) == [] and list(caches.glob("chat-*")) == []
        assert (await agent.call("runtime.list"))["runtimes"] == []
        assert (await agent.call("operation.status", operation_id="fill"))["state"] == "unknown"
        if ending != "killed":
            # The site's cookie has no expiry date, and still the next browser process has it.
            await agent.open(site.origin + "/account")
            assert "Welcome" in json.dumps(await agent.page("page.read"))
    assert SECRET not in "".join(agent.saw)


@pytest.mark.anyio
@needs_tabbraid
async def test_a_holder_process_signs_the_agent_in(tmp_path, site):
    create_secret(tmp_path)
    login = tmp_path / "home" / "login.json"
    login.write_text(json.dumps({"origin": site.origin, "success": "Welcome", "fields": {"password": SECRET}}))
    manager = ViewerManager()
    async with (asyncio.timeout(50), agent_gateway(tmp_path, manager, holder=False) as agent,
                holder_lifespan(manager.requests, tmp_path) as address):
        holder = await asyncio.create_subprocess_exec(
            sys.executable, "-I", str(SCRIPT), "--port", str(address[1]), "--secret-file", str(secret_path(tmp_path)),
            "--profile", "agent", "--login", str(login), "--clear", site.origin + "/account", "--jobs", "1",
            stdout=asyncio.subprocess.DEVNULL)
        try:
            # The agent has no page open, so the requested one is opened for the Holder.
            await until(lambda: manager.requests.holder)
            job = await agent.call("form.request", url=site.origin + "/login", goal="Sign in")
            while job["state"] in ("waiting", "working"):
                job = await agent.call("form.wait", job_id=job["job_id"])
            assert (job["state"], job["message"], job["browser"]) == ("done", "Signed in.", "cleared")
            assert await holder.wait() == 0
        finally:
            if holder.returncode is None:
                holder.kill()
                await holder.wait()
        assert site.received == [SECRET]
        agent.runtime_id = (await agent.call("runtime.list"))["runtimes"][0]["runtime_id"]
        assert "Welcome" in json.dumps(await agent.page("page.read"))
        # The page the Holder opened can be shared with the owner like any other.
        shared = await agent.call("browser.share", runtime_id=agent.runtime_id, instructions="Look.")
        assert "url" in shared, shared
    assert SECRET not in "".join(agent.saw)


# One TabBraid, without the gateway process


@asynccontextmanager
async def live_page(state):
    browser = ChatBrowser(StdioServerParameters(
        command="tabbraid", args=["--mcp-stdio", "--profile", str(state / "main")]), state)
    try:
        yield LivePage(browser, BrowserShare(None)), browser
    finally:
        await browser.aclose()


@pytest.mark.anyio
@needs_tabbraid
async def test_a_failed_or_lost_clear_command_does_not_count_as_clear(tmp_path, site, monkeypatch):
    async with asyncio.timeout(40), live_page(tmp_path) as (page, browser):
        await page.check(site.origin + "/popup")
        document = await document_of(page)
        clicked = await page.call("page.click", {
            "document_id": document, "operation_id": "open", "target": {"selector": "button"}})
        assert clicked["popup_blocked"]
        # The next job must not be told of a window from before.
        await page.check(site.origin + "/popup")
        assert "popup_blocked" not in await page.call("page.info", {})

        real, answer = browser.call_tool, None

        async def call_tool(name, args):
            if name != "page.clear_history":
                return await real(name, args)
            if answer is None:
                raise ConnectionError("lost")
            return answer

        monkeypatch.setattr(browser, "call_tool", call_tool)
        assert not await page.clear(site.origin + "/1")
        answer = types.CallToolResult(content=[], is_error=True, structured_content={
            "error": {"code": "clear_incomplete"}, "not_cleared": {"windows": "still open: 1"}})
        assert not await page.clear(site.origin + "/2")
        monkeypatch.undo()
        assert await page.clear(site.origin + "/3")


class FakeBrowser:
    """Answers page.info with `info`, or raises it."""

    def __init__(self, info):
        self.info = info
        self.closed = False

    async def call_tool(self, name, args):
        if isinstance(self.info, Exception):
            raise self.info
        data = {"runtimes": [{"runtime_id": "r-1"}]} if name == "runtime.list" else self.info
        return types.CallToolResult(content=[], structured_content=data)

    async def aclose(self):
        self.closed = True
        raise RuntimeError("It had already stopped.")


@pytest.mark.anyio
async def test_a_page_whose_record_is_unknown_is_refused(monkeypatch):
    monkeypatch.setattr("tobbyinbox.live_page.SETTLE_SECONDS", 0.2)
    ready = {"navigation": None, "frames": [{"frame_id": "main", "document_id": "d-1", "ready": True}]}
    for info, text in [
        ({**ready, "injected": True}, "page_injected"),
        ({**ready, "injected": None}, "page_injected"),
        (ready, "TabBraid version"),
        # A new document is on its way, so the record is about to change.
        ({**ready, "injected": False, "navigation": {"url": "x"}}, "still loading"),
    ]:
        browser = FakeBrowser(info)
        with pytest.raises(ValueError, match=text):
            await LivePage(browser, BrowserShare(None)).check("https://clinic.example/")
        assert not browser.closed
    # A browser that died has no page. It is closed, so the next call starts a new one.
    browser = FakeBrowser(ConnectionError("PRIVATE"))
    await LivePage(browser, BrowserShare(None)).check("https://clinic.example/")
    assert browser.closed


# The cache directory


HOLD_CACHE = """
import sys, time
from pathlib import Path
from tobbyinbox.browser_cache import PrivateCache
cache = PrivateCache(Path(sys.argv[1]))
print(cache.path, flush=True)
time.sleep(60)
"""


@pytest.mark.anyio
async def test_only_caches_nobody_uses_are_deleted(tmp_path, monkeypatch):
    monkeypatch.setattr(browser_cache, "SWEEP_SECONDS", 0.05)
    delete_unused_caches(tmp_path)  # A state directory from an earlier version has none.
    mine = PrivateCache(tmp_path)
    assert caches_path(tmp_path).stat().st_mode & 0o777 == 0o700
    async with asyncio.timeout(20), cache_cleanup(tmp_path):
        other = await asyncio.create_subprocess_exec(
            sys.executable, "-c", HOLD_CACHE, str(tmp_path), stdout=asyncio.subprocess.PIPE)
        try:
            theirs = Path((await other.stdout.readline()).decode().strip())
            (theirs / "request.log").write_text(SECRET)
            await asyncio.sleep(0.2)
            assert mine.path.exists() and theirs.exists()
        finally:
            other.kill()
            await other.wait()
        await until(lambda: not theirs.exists())
        assert mine.path.exists()
        mine.delete()
        assert not mine.path.exists()


def test_reset_deletes_the_caches(tmp_path, monkeypatch):
    monkeypatch.setenv("TOBBYINBOX_STATE_DIR", str(tmp_path))
    left = caches_path(tmp_path) / "chat-left"
    left.mkdir(parents=True)
    (left / "request.log").write_text(SECRET)
    reset_personal_data()
    assert not caches_path(tmp_path).exists()
