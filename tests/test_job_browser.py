"""Page actions of a Secret Holder in a temporary browser, and what is left of that browser afterwards."""

import asyncio
from contextlib import asynccontextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
from pathlib import Path
import shutil
import signal
import sys
from threading import Thread
from urllib.parse import parse_qs, urlsplit

from mcp import Client, StdioServerParameters
import pytest

from scripted_holder import HolderClient
from test_form_requests import leave_waiting, with_holder
from tobbyinbox import job_browser, mailbox as mailbox_module
from tobbyinbox.holder_link import create_secret, holder_lifespan, load_secret, secret_path
from tobbyinbox.holder_page import BrowserLost
from tobbyinbox.job_browser import browsers_path, job_browsers
from tobbyinbox.mailbox import Mailbox, RequestError
from tobbyinbox.personal_data import reset_personal_data
from tobbyinbox.viewer import ViewerManager

SCRIPT = Path(__file__).with_name("scripted_holder.py")
USER, PASSWORD, ADDRESS, SESSION = "MARKER-USER-1", "MARKER-PASSWORD-1", "MARKER-ADDRESS-1", "MARKER-SESSION-1"
MARKERS = [value.encode() for value in (USER, PASSWORD, ADDRESS, SESSION)]

needs_tabbraid = pytest.mark.skipif(shutil.which("tabbraid") is None, reason="Install the browser extra.")


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def surroundings(monkeypatch, tmp_path):
    monkeypatch.delenv("TOBBYINBOX_HOLDER_HOST", raising=False)
    monkeypatch.setenv("TOBBYINBOX_HOLDER_PORT", "0")
    monkeypatch.setenv("TOBBYINBOX_APP_ORIGIN", "http://app.example.test")
    monkeypatch.setenv("TOBBYINBOX_VIEWER_ORIGIN", "http://viewer.example.test")
    # A file TabBraid would write outside its private directory lands where the tests look.
    (tmp_path / "home").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))


class Page(BaseHTTPRequestHandler):
    """A sign-in in two steps. The first is a GET form, so its value also ends up in an address."""

    def answer(self, body, **headers):
        body = f"<!doctype html><title>Site</title>{body}".encode()
        self.send_response(303 if "Location" in headers else 200)
        for name, value in {"Content-Type": "text/html", "Content-Length": str(len(body)), **headers}.items():
            self.send_header(name.replace("_", "-"), value)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        url = urlsplit(self.path)
        self.server.requests.append(self.path)
        if url.path == "/login":
            self.answer("<form action=/password><label>User <input name=user></label>"
                        "<select name=region><option>North<option>South</select><button>Next</button></form>")
        elif url.path == "/password":
            self.server.received.append(parse_qs(url.query))
            self.answer("<form action=/check method=post><input type=password name=password><button>Sign in</button></form>")
        elif url.path == "/account":
            signed_in = SESSION in self.headers.get("Cookie", "")
            self.answer(f"<h1>Welcome</h1><p>{ADDRESS}</p>" if signed_in else "<h1>Signed out</h1>")
        elif url.path == "/popup":
            self.answer("<form action=/password target=_blank><input name=user><button>Next</button></form>")
        elif url.path == "/moves":
            self.answer("<input name=user><button>Next</button><script>setInterval(async () => {"
                        "const to = await (await fetch('/where')).text(); if (to) location = to; }, 50)</script>")
        elif url.path == "/where":
            self.send_response(200)
            self.end_headers()
            self.wfile.write(self.server.move_to.encode())
        else:
            self.answer("<input name=user><button>Next</button>")

    def do_POST(self):
        self.server.received.append(parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode()))
        self.answer("", Location="/account", Set_Cookie=f"sid={SESSION}; Max-Age=3600; Path=/; HttpOnly")

    def log_message(self, *args):
        pass


@pytest.fixture
def site():
    with ThreadingHTTPServer(("127.0.0.1", 0), Page) as server:
        server.requests, server.received, server.move_to = [], [], ""
        server.origin = f"http://127.0.0.1:{server.server_port}"
        worker = Thread(target=server.serve_forever)
        worker.start()
        yield server
        server.shutdown()
        worker.join()


def processes(directory):
    """The processes started for a browser below `directory`. All inherit the address of its cache."""
    found = []
    for path in Path("/proc").glob("[0-9]*/environ"):
        try:
            if os.fsencode(f"XDG_CACHE_HOME={directory}/") in path.read_bytes():
                found.append(int(path.parent.name))
        except OSError:
            pass
    return found


def with_markers(directory):
    return [path for path in directory.rglob("*") if path.is_file()
            and any(marker in path.read_bytes() or marker in os.fsencode(path) for marker in MARKERS)]


async def until(condition, seconds=10):
    async with asyncio.timeout(seconds):
        while not condition():
            await asyncio.sleep(0.02)


def post(mailbox, url):
    return with_holder(mailbox).request("main", url, "Sign in", {})


async def main_document(browser):
    info = (await browser.call("page.info", {}))["result"]
    return next(frame for frame in info["frames"] if frame["frame_id"] == "main")["document_id"]


# With TabBraid


@pytest.mark.anyio
@needs_tabbraid
async def test_sign_in_end_to_end_leaves_no_secret(tmp_path, site, caplog, capfd):
    caplog.set_level(logging.DEBUG)
    state, holder_files = tmp_path / "state", tmp_path / "holder"
    state.mkdir()
    holder_files.mkdir()
    create_secret(state)
    login = holder_files / "login.json"
    login.write_text(json.dumps({"origin": site.origin, "success": "Welcome", "fields": {
        "user": USER, "region": "South", "password": PASSWORD}}))
    manager = ViewerManager()
    agent_saw = []
    async with (
        asyncio.timeout(60), manager.accept_shares(), job_browsers(manager.requests, state),
        holder_lifespan(manager.requests, state) as address,
        Client(StdioServerParameters(command=sys.executable, args=[
            "-m", "tobbyinbox.browser_mcp", "--tabbraid", "tabbraid", "--profile", str(state / "main"),
            "--database", str(state / "scripts.sqlite3"),
            "--viewer-socket", str(manager.share_socket), "--chat-session=main",
        ]), mode="2026-07-28", read_timeout_seconds=60) as agent,
    ):
        async def ask(name, **args):
            reply = await agent.call_tool(name, args)
            agent_saw.append(reply.model_dump_json())
            return reply.structured_content

        own = await ask("runtime.open", url=site.origin + "/account", operation_id="own")
        holder = await asyncio.create_subprocess_exec(
            sys.executable, "-I", str(SCRIPT), "--port", str(address[1]), "--secret-file", str(secret_path(state)),
            "--login", str(login), "--jobs", "1", stdout=asyncio.subprocess.DEVNULL,
        )
        try:
            await until(lambda: manager.requests.holder)
            job = await ask("form.request", url=site.origin + "/login", goal="Sign in")
            while job["state"] in ("waiting", "working"):
                job = await ask("form.wait", job_id=job["job_id"])
            # The agent hears of it only now, when nothing is left.
            assert (job["state"], job["message"]) == ("done", "Signed in.")
            assert list(browsers_path(state).iterdir()) == [] and processes(browsers_path(state)) == []
            assert await holder.wait() == 0
        finally:
            if holder.returncode is None:
                holder.kill()
                await holder.wait()
        assert site.received == [{"user": [USER], "region": ["South"]}, {"password": [PASSWORD]}]
        assert any(USER in address for address in site.requests)

        # The agent has its own page back, and is not signed in.
        page = {"runtime_id": own["runtime_id"], "document_id": own["frames"][0]["document_id"]}
        assert "Signed out" in json.dumps(await ask("page.read", **page))
        await ask("page.navigate", **page, action="reload", operation_id="reload")
        page["document_id"] = (await ask("page.info", runtime_id=page["runtime_id"]))["frames"][0]["document_id"]
        assert "Signed out" in json.dumps(await ask("page.read", **page))
    assert with_markers(state) == [] and with_markers(tmp_path / "home") == []
    said = "".join([*agent_saw, caplog.text, *capfd.readouterr()]).encode()
    assert [marker for marker in MARKERS if marker in said] == []


@pytest.mark.anyio
@needs_tabbraid
async def test_a_page_that_moves_after_the_check_is_not_filled(tmp_path, site):
    mailbox = Mailbox()
    other = f"http://localhost:{site.server_port}/other"
    async with asyncio.timeout(30), job_browsers(mailbox, tmp_path):
        job = post(mailbox, site.origin + "/moves")
        mailbox.claim(job.id, "temporary")
        browser = mailbox.page(job.id)
        checked = await main_document(browser)
        field = {"target": {"selector": "input"}, "text": PASSWORD}
        site.move_to = other
        while await main_document(browser) == checked:
            await asyncio.sleep(0.05)
        reply = await browser.call("page.type", {"document_id": checked, "operation_id": "fill", **field})
        assert reply["error"] == "stale_document"
        # Leaving the document out is no way around it.
        assert (await browser.call("page.type", {"operation_id": "fill-2", **field}))["error"] == "invalid_request"
        now = await main_document(browser)
        page = (await browser.call("page.read", {"document_id": now}))["result"]
        assert page["url"] == other and page["items"][0]["value"] == ""
        assert PASSWORD not in "".join(site.requests)


@pytest.mark.anyio
@needs_tabbraid
@pytest.mark.parametrize("path, outcome, message", [
    ("/popup", "refused", "This sign-in needs a pop-up window."),
    ("/moves", "refused", "The page belongs to another site."),
])
async def test_the_scripted_holder_declines_pages_it_cannot_trust_or_use(tmp_path, site, path, outcome, message):
    site.move_to = f"http://localhost:{site.server_port}/other"
    create_secret(tmp_path)
    login = tmp_path / "login.json"
    # The Holder may look before the page has moved. It must then notice at the next step.
    login.write_text(json.dumps({"origin": site.origin, "fields": {"user": USER}, "success": "Welcome"}))
    mailbox = Mailbox()
    async with asyncio.timeout(40), job_browsers(mailbox, tmp_path), holder_lifespan(mailbox, tmp_path) as address:
        job = leave_waiting(mailbox, "main", site.origin + path, "Sign in", {})
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-I", str(SCRIPT), "--port", str(address[1]), "--secret-file", str(secret_path(tmp_path)),
            "--login", str(login), "--jobs", "1", stdout=asyncio.subprocess.DEVNULL)
        await process.wait()
        assert (job.state, job.message) == (outcome, message)


@pytest.mark.anyio
@needs_tabbraid
@pytest.mark.parametrize("ending", ["done", "cancelled", "gateway lost", "while opening", "busy page", "killed", "server stops"])
async def test_every_ending_stops_the_browser_and_deletes_its_files(tmp_path, site, ending):
    mailbox, parent = Mailbox(), browsers_path(tmp_path)
    async with asyncio.timeout(40):
        async with job_browsers(mailbox, tmp_path):
            job = post(mailbox, site.origin + "/login")
            mailbox.claim(job.id, "temporary")
            browser = mailbox.page(job.id)
            waiting = None
            if ending == "while opening":
                await until(lambda: processes(parent))
            else:
                document = await main_document(browser)
                assert processes(parent) and list(parent.iterdir())
            if ending == "busy page":
                waiting = asyncio.create_task(browser.call("page.evaluate", {
                    "document_id": document, "operation_id": "busy", "timeout_ms": 60000, "script": "() => {while (1);}"}))
                await asyncio.sleep(0.3)
            if ending == "killed":
                for process in processes(parent):
                    os.kill(process, signal.SIGKILL)
                with pytest.raises(BrowserLost):
                    await browser.call("page.info", {})
                assert (job.state, job.message) == (
                    "failed", "The temporary browser could not open the page or stopped.")
            elif ending == "gateway lost":
                mailbox.gateway_lost(job)
            elif ending == "cancelled":
                mailbox.cancel(job.id, "Stop.")
            elif ending != "server stops":
                mailbox.finish(job.id, "done", "Signed in.")
            if ending != "server stops":
                await asyncio.wait_for(job.cleaned(), mailbox_module.CLEANUP_SECONDS)
                assert list(parent.iterdir()) == [] and processes(parent) == []
            if waiting:
                with pytest.raises(BrowserLost):
                    await asyncio.wait_for(waiting, 5)
        assert not job.open and list(parent.iterdir()) == [] and processes(parent) == []


@pytest.mark.anyio
@needs_tabbraid
async def test_a_page_that_cannot_open_fails_the_job(tmp_path):
    mailbox = Mailbox()
    async with asyncio.timeout(40), job_browsers(mailbox, tmp_path):
        job = post(mailbox, "http://127.0.0.1:1/")
        mailbox.claim(job.id, "temporary")
        with pytest.raises(BrowserLost):
            await mailbox.page(job.id).call("page.info", {})
        assert job.state == "failed" and list(browsers_path(tmp_path).iterdir()) == []


@pytest.mark.anyio
@needs_tabbraid
async def test_killing_the_holder_closes_the_browser(tmp_path, site, monkeypatch):
    monkeypatch.setattr(mailbox_module, "RECONNECT_SECONDS", 1)
    create_secret(tmp_path)
    mailbox, parent = Mailbox(), browsers_path(tmp_path)
    async with asyncio.timeout(40), job_browsers(mailbox, tmp_path), holder_lifespan(mailbox, tmp_path) as address:
        job = leave_waiting(mailbox, "main", site.origin + "/login", "Sign in", {})
        # It asks a question, so it is still attached with an open page when it is killed.
        holder = await asyncio.create_subprocess_exec(
            sys.executable, "-I", str(SCRIPT), "--port", str(address[1]), "--secret-file", str(secret_path(tmp_path)),
            "--ask", "Which?", stdout=asyncio.subprocess.DEVNULL)
        await until(lambda: job.state == "question")
        await main_document(mailbox.page(job.id))
        holder.kill()
        await holder.wait()
        await until(lambda: mailbox.holder is None)
        assert job.open and processes(parent)
        await job.ended.wait()
        await job.cleaned()
        assert job.message == "The Secret Holder disconnected."
        assert list(parent.iterdir()) == [] and processes(parent) == []


SERVER = """
import asyncio, sys
from pathlib import Path
from types import SimpleNamespace
from tobbyinbox.job_browser import job_browsers
from tobbyinbox.mailbox import Mailbox

async def main():
    mailbox = Mailbox()
    async with job_browsers(mailbox, Path(sys.argv[1])):
        mailbox.attach(SimpleNamespace(job_changed=lambda job: None))
        job = mailbox.request("main", sys.argv[2], "Sign in", {})
        mailbox.claim(job.id, "temporary")
        await mailbox.page(job.id).call("page.info", {})
        print("open", flush=True)
        await asyncio.sleep(60)

asyncio.run(main())
"""


@pytest.mark.anyio
@needs_tabbraid
async def test_a_killed_server_leaves_no_process_and_the_next_one_deletes_the_files(tmp_path, site):
    parent = browsers_path(tmp_path)
    server = await asyncio.create_subprocess_exec(
        sys.executable, "-c", SERVER, str(tmp_path), f"{site.origin}/password?user={USER}",
        stdout=asyncio.subprocess.PIPE)
    async with asyncio.timeout(30):
        try:
            assert await server.stdout.readline() == b"open\n"
        finally:
            server.kill()
            await server.wait()
        await until(lambda: not processes(parent))
        # TabBraid saves addresses when it exits, so searching these files for markers does find some.
        assert with_markers(parent) and parent.stat().st_mode & 0o777 == 0o700
        async with job_browsers(Mailbox(), tmp_path):
            assert list(parent.iterdir()) == []


# Without TabBraid


class FakeBrowser:
    """Stands for a job's browser. Calls and closing wait until the test lets them go on."""

    def __init__(self, url, lost):
        self.calls = []
        self.stopped = False
        self.go = asyncio.Event()
        self.closed = asyncio.Event()

    def stop(self):
        self.stopped = True

    async def call(self, tool, args):
        self.calls.append((tool, args))
        if tool == "page.type":
            await self.go.wait()
        if tool == "page.read":
            return {"ok": True, "result": {"text": "é" * 1_500_000}}
        return {"error": "stale_document", "result": {}} if tool == "page.click" else {"ok": True, "result": args}


@asynccontextmanager
async def attached(state):
    mailbox = Mailbox()
    mailbox.open_browser = FakeBrowser
    create_secret(state)
    async with asyncio.timeout(20), holder_lifespan(mailbox, state) as address:
        client = await asyncio.to_thread(HolderClient, address[1], load_secret(state), timeout=5)

        async def command(action, **fields):
            reply = await asyncio.to_thread(lambda: client.command(action, **fields))
            del reply["id"]
            return reply

        try:
            yield mailbox, client, command
        finally:
            client.close()


@pytest.mark.anyio
async def test_page_commands_are_checked_and_passed_on(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    async with attached(tmp_path) as (mailbox, client, command):
        job = post(mailbox, "https://clinic.example/")
        page = {"job_id": job.id, "tool": "page.info", "args": {}}
        assert "not being worked on" in (await command("page", **page))["error"]
        await command("claim", job_id=job.id, profile="temporary")
        assert await command("page", **page | {"args": {"a": PASSWORD}}) == {"ok": True, "result": {"a": PASSWORD}}
        assert await command("page", **page | {"tool": "page.click"}) == {"error": "stale_document", "result": {}}
        big = await command("page", **page | {"tool": "page.read"})
        assert len(big["result"]["text"]) == 1_500_000
        for tool in ("runtime.close", "page.clear_history", PASSWORD, None):
            assert await command("page", **page | {"tool": tool}) == {"error": "Unknown page tool."}
        assert await command("page", **page | {"args": [PASSWORD]}) == {"error": "Invalid command."}
        assert len(job.browser.calls) == 3
        mailbox.cancel(job.id, "Stop.")
        assert job.browser.stopped and "not being worked on" in (await command("page", **page))["error"]

        # A temporary browser cannot be cleared, and an unknown ending leaves the job open.
        job = post(mailbox, "https://clinic.example/")
        await command("claim", job_id=job.id, profile="temporary")
        finish = {"job_id": job.id, "outcome": "done", "message": "Done."}
        assert "always closed" in (await command("finish", **finish, ending="clear", url="https://clinic.example/"))["error"]
        assert "Invalid" in (await command("finish", **finish, ending="clear"))["error"]
        assert "close or clear" in (await command("finish", **finish, ending=PASSWORD))["error"]
        assert job.open
    assert PASSWORD not in caplog.text


@pytest.mark.anyio
async def test_a_long_page_action_holds_up_nothing_and_finish_answers_after_cleanup(tmp_path):
    async with attached(tmp_path) as (mailbox, client, command):
        job = post(mailbox, "https://clinic.example/")
        await command("claim", job_id=job.id, profile="temporary")
        client.send({"id": "slow", "action": "page", "job_id": job.id, "tool": "page.type", "args": {}})
        assert (await command("page", job_id=job.id, tool="page.info", args={}))["ok"]
        client.send({"id": "end", "action": "finish", "job_id": job.id, "outcome": "done", "message": "Signed in."})
        await until(lambda: job.browser.stopped)
        hearing = asyncio.create_task(job.cleaned())
        await asyncio.sleep(0.05)
        assert job.state == "done" and not hearing.done()
        job.browser.closed.set()
        await hearing
        job.browser.go.set()
        replies = set()
        while len(replies) < 2:
            message = await asyncio.to_thread(client.event)
            if "ok" in message:
                replies.add(message["id"])
        assert replies == {"slow", "end"}


@pytest.mark.anyio
async def test_a_browser_that_cannot_start_leaves_the_job_waiting(tmp_path):
    mailbox = Mailbox()
    async with job_browsers(mailbox, tmp_path):
        browsers_path(tmp_path).rmdir()
        job = post(mailbox, "https://clinic.example/")
        with pytest.raises(RequestError, match="could not start"):
            mailbox.claim(job.id, "temporary")
        assert job.state == "waiting"


@pytest.mark.anyio
async def test_a_missing_tabbraid_fails_the_job(tmp_path, monkeypatch):
    monkeypatch.setattr(job_browser, "tabbraid_command", lambda: str(tmp_path / "missing"))
    mailbox = Mailbox()
    async with asyncio.timeout(10), job_browsers(mailbox, tmp_path):
        job = post(mailbox, "https://clinic.example/")
        mailbox.claim(job.id, "temporary")
        await job.ended.wait()
        assert job.state == "failed" and list(browsers_path(tmp_path).iterdir()) == []


def test_reset_deletes_what_a_killed_server_left(tmp_path, monkeypatch):
    monkeypatch.setenv("TOBBYINBOX_STATE_DIR", str(tmp_path))
    left = browsers_path(tmp_path) / "job-left" / "profile"
    left.mkdir(parents=True)
    (left / "cookies").write_text(SESSION)
    reset_personal_data()
    assert not browsers_path(tmp_path).exists()


@pytest.mark.anyio
async def test_the_app_gives_its_mailbox_temporary_browsers(tmp_path, monkeypatch):
    from tobbyinbox import app

    monkeypatch.setenv("TOBBYINBOX_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("TOBBYINBOX_SCHEDULER", "external")
    async with app.lifespan(app.web_app):
        assert app.viewer.requests.open_browser is not None
    assert app.viewer.requests.open_browser is None
