"""Form requests for the Secret Holder: states, the agent's browser lockout, cancelling and chat switches."""

import asyncio
from contextlib import asynccontextmanager
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import shutil
import sys
from threading import Thread
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
from mcp import Client, MCPError, StdioServerParameters
import pytest
from r2d2box import AgentConfig, SubmitRejected

from tobbyinbox import mailbox as mailbox_module
from tobbyinbox.__main__ import add_server_arguments
from tobbyinbox.app import app, chat, chat_prompt, viewer
from tobbyinbox.chat_sessions import CHAT_TOPIC, ChatHost, ChatTranscriptStore
from tobbyinbox.form_tools import FormRequests
from tobbyinbox.holder_page import BrowserLost
from tobbyinbox.mailbox import Mailbox, RequestError, configured_expiry
from tobbyinbox.viewer import ProfileBusy, SharedViewer, ViewerManager

APP_ORIGIN = "http://app.example.test"
URL = "https://clinic.example/book"


class IdleHolder:
    """Attached, but takes no job."""

    def job_changed(self, job):
        pass


def with_holder(mailbox):
    """The mailbox, with a Holder that takes no job unless it already has one."""
    if mailbox.holder is None:
        mailbox.attach(IdleHolder())
    return mailbox


def leave_waiting(mailbox, *args):
    """Post a job whose Holder disconnects before it claims it."""
    job = with_holder(mailbox).request(*args)
    mailbox.detach()
    return job


class FakeHolder:
    """Takes jobs inside the server process, as the real Holder will over its own connection."""

    def __init__(self, mailbox, on_waiting=None):
        self.mailbox = mailbox
        self.on_waiting = on_waiting
        self.seen = []
        if isinstance(mailbox.holder, IdleHolder):
            mailbox.detach()
        mailbox.attach(self)

    def job_changed(self, job):
        self.seen.append((job.id, job.state, job.answer))
        if job.state == "waiting" and self.on_waiting:
            self.on_waiting(job)


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def origins(monkeypatch):
    monkeypatch.setenv("TOBBYINBOX_APP_ORIGIN", APP_ORIGIN)
    monkeypatch.setenv("TOBBYINBOX_VIEWER_ORIGIN", "http://viewer.example.test")
    monkeypatch.setenv("TOBBYINBOX_ACCESS_TOKEN", "test-token")


@pytest.fixture
def requests(monkeypatch):
    """A fresh mailbox in the running app's viewer and chat host."""
    requests = with_holder(Mailbox())
    monkeypatch.setattr(viewer, "requests", requests)
    monkeypatch.setattr(chat.host, "requests", requests)
    monkeypatch.setattr(viewer, "_session", None)
    return requests


def post(mailbox, chat_name="main"):
    return with_holder(mailbox).request(chat_name, URL, "Book a checkup", {"date": "2027-01-12"})


# States


@pytest.mark.anyio
async def test_holder_completes_a_job_after_a_question():
    mailbox = Mailbox()
    early = leave_waiting(mailbox, "main", URL, "Book a checkup", {})
    assert mailbox.agent_view(early) == {"job_id": early.id, "state": "waiting", "holder_attached": False}
    holder = FakeHolder(mailbox)
    assert holder.seen == [(early.id, "waiting", None)]
    other = post(mailbox, "other")
    assert holder.seen[-1] == (other.id, "waiting", None)

    waiting = asyncio.create_task(mailbox.wait("main", early.id))
    await asyncio.sleep(0)
    mailbox.claim(early.id)
    assert (await waiting).state == "working"

    question = mailbox.ask(early.id, "Which time?", ("09:00", "10:30"))
    # An open question is returned at once, every time.
    view = mailbox.agent_view(await mailbox.wait("main", early.id))
    assert view["state"] == "question"
    assert view["question"] == {"id": question.id, "text": "Which time?", "choices": ["09:00", "10:30"],
                                "untrusted": mailbox_module.UNTRUSTED}
    for outcome in ("done", "refused"):
        with pytest.raises(RequestError):
            mailbox.finish(early.id, outcome, "Too soon.")
    with pytest.raises(RequestError, match="not open"):
        mailbox.answer("main", early.id, "stale", "09:00")
    mailbox.answer("main", early.id, question.id, "10:30")
    assert early.state == "working" and holder.seen[-1] == (early.id, "working", "10:30")
    with pytest.raises(RequestError, match="not open"):
        mailbox.answer("main", early.id, question.id, "09:00")

    mailbox.finish(early.id, "done", "Booked.")
    view = mailbox.agent_view(await mailbox.wait("main", early.id))
    assert view["state"] == "done" and view["message"] == "Booked." and "question" not in view
    assert early.ended.is_set() and early.close_browser and early.details == {}
    # The other chat's job is untouched, and its page can be offered next.
    assert mailbox.open_jobs == [other]


def reach(mailbox, state):
    job = post(mailbox)
    if state != "waiting":
        mailbox.claim(job.id)
    if state == "question":
        mailbox.ask(job.id, "Which time?")
    assert job.state == state
    return job


@pytest.mark.anyio
@pytest.mark.parametrize("start, end, action", [
    ("waiting", "refused", lambda box, job: box.refuse(job.id, "Unknown site.")),
    ("waiting", "cancelled", lambda box, job: box.cancel(job.id, "Stop.")),
    ("waiting", "cancelled", lambda box, job: box.gateway_lost(job)),
    ("working", "done", lambda box, job: box.finish(job.id, "done", "")),
    ("working", "refused", lambda box, job: box.finish(job.id, "refused", "")),
    ("working", "failed", lambda box, job: box.finish(job.id, "failed", "")),
    ("working", "cancelled", lambda box, job: box.cancel(job.id, "Stop.")),
    ("working", "failed", lambda box, job: box.gateway_lost(job)),
    ("question", "failed", lambda box, job: box.finish(job.id, "failed", "")),
    ("question", "cancelled", lambda box, job: box.cancel(job.id, "Stop.")),
    ("question", "failed", lambda box, job: box.gateway_lost(job)),
])
async def test_every_ending_is_final_and_says_whether_the_page_was_touched(start, end, action):
    mailbox = Mailbox()
    job = reach(mailbox, start)
    action(mailbox, job)
    assert job.state == end and job.ended.is_set() and not mailbox.open_jobs
    assert job.close_browser is (start != "waiting")
    for late in (
        lambda: mailbox.claim(job.id), lambda: mailbox.refuse(job.id, ""), lambda: mailbox.ask(job.id, "Late?"),
        lambda: mailbox.finish(job.id, "done", ""), lambda: mailbox.answer("main", job.id, "q", "a"),
    ):
        with pytest.raises(RequestError):
            late()
    mailbox.cancel(job.id, "Late.")
    mailbox.gateway_lost(job)
    assert job.state == end
    assert post(mailbox).state == "waiting"


@pytest.mark.anyio
async def test_a_job_in_a_temporary_profile_leaves_the_agents_page_alone():
    mailbox = Mailbox()
    job = post(mailbox)
    with pytest.raises(RequestError, match="profile"):
        mailbox.claim(job.id, "main")
    mailbox.claim(job.id, "temporary")
    with pytest.raises(RequestError, match="not waiting"):
        mailbox.claim(job.id)
    with pytest.raises(RequestError, match="always closed"):
        mailbox.finish(job.id, "done", "Paid.", URL)
    assert job.open
    mailbox.finish(job.id, "done", "Paid.")
    assert not job.close_browser


@pytest.mark.anyio
async def test_only_a_configured_limit_expires_a_waiting_job(monkeypatch):
    mailbox = Mailbox()
    assert mailbox.expiry_seconds is None and post(mailbox).expiry is None

    mailbox = Mailbox()
    mailbox.expiry_seconds = 0.02
    ignored = post(mailbox)
    assert (await mailbox.wait("main", ignored.id, 5)).state == "expired" and not ignored.close_browser
    taken = post(mailbox)
    mailbox.claim(taken.id)
    await asyncio.sleep(0.05)
    assert taken.state == "working"

    monkeypatch.delenv("TOBBYINBOX_FORM_EXPIRY_MINUTES", raising=False)
    assert configured_expiry() is None
    monkeypatch.setenv("TOBBYINBOX_FORM_EXPIRY_MINUTES", "15")
    assert configured_expiry() == 900
    for bad in ("0", "-1", "soon"):
        monkeypatch.setenv("TOBBYINBOX_FORM_EXPIRY_MINUTES", bad)
        with pytest.raises(ValueError, match="whole number of minutes"):
            configured_expiry()


def test_expiry_option_is_off_unless_given():
    import argparse
    parser = argparse.ArgumentParser()
    add_server_arguments(parser)
    assert parser.parse_args([]).form_expiry_minutes is None
    assert parser.parse_args(["--form-expiry-minutes", "15"]).form_expiry_minutes == 15
    with pytest.raises(SystemExit):
        parser.parse_args(["--form-expiry-minutes", "0"])


@pytest.mark.anyio
async def test_requests_are_checked_and_belong_to_their_chat():
    mailbox = Mailbox()
    for url in ("file:///etc/passwd", "https://", "https://me:pw@clinic.example/", "clinic.example", None):
        with pytest.raises(RequestError, match="URL"):
            mailbox.request("main", url, "Sign in", {})
    with pytest.raises(RequestError, match="goal"):
        mailbox.request("main", URL, "", {})
    with pytest.raises(RequestError, match="details"):
        mailbox.request("main", URL, "Sign in", {"note": "x" * 5000})
    job = post(mailbox)
    with pytest.raises(RequestError, match="still open"):
        post(mailbox)
    for call in (lambda: mailbox.cancel(job.id, "", chat="other"), lambda: mailbox.answer("other", job.id, "q", "a")):
        with pytest.raises(RequestError, match="Unknown"):
            call()
    with pytest.raises(RequestError, match="Unknown"):
        await mailbox.wait("other", job.id)
    # Nothing changed, so the wait ends at its limit.
    assert (await mailbox.wait("main", job.id, 0.01)).state == "waiting"
    FakeHolder(mailbox)
    with pytest.raises(RequestError, match="Another Holder"):
        FakeHolder(mailbox)


@pytest.mark.anyio
async def test_old_outcomes_are_dropped(monkeypatch):
    monkeypatch.setattr(mailbox_module, "ENDED_JOBS_KEPT", 2)
    mailbox = Mailbox()
    ids = []
    for _ in range(4):
        ids.append(post(mailbox).id)
        mailbox.cancel(ids[-1], "Stop.")
    assert list(mailbox.jobs) == ids[-2:]


# The gateway's lock


class FakePage:
    """Stands for the agent's browser. Records what is done with it, which must always be behind the lock."""

    def __init__(self, forms):
        self.forms = forms
        self.closed = 0
        self.checks = 0
        self.cleared = []
        self.calls = []
        self.can_clear = True
        self.refusal = None

    async def check(self, url):
        assert self.forms.refusal
        self.checks += 1
        if self.refusal:
            raise ValueError(self.refusal)

    async def call(self, tool, args):
        assert self.forms.refusal
        self.calls.append(tool)
        if tool == "page.type":
            await asyncio.sleep(30)
        if tool == "page.click":
            raise BrowserLost
        return {"ok": True, "result": {"text": "é" * args.get("size", 0) + "\ud800" * args.get("broken", 0)}}

    async def clear(self, url):
        assert self.forms.refusal
        self.cleared.append(url)
        return self.can_clear

    async def close(self):
        assert self.forms.refusal, "The browser must stay locked until it is closed."
        await asyncio.sleep(0.02)
        self.closed += 1


@asynccontextmanager
async def gateway(manager, chat_name="main", *, holder=True):
    """This chat's side of the private socket, with a stand-in for its browser."""
    if holder:
        with_holder(manager.requests)
    async with manager.accept_shares():
        forms = FormRequests(manager.share_socket, chat_name, asyncio.Lock())
        forms.page = FakePage(forms)
        try:
            yield forms
        finally:
            forms.close()


REQUEST = {"url": URL, "goal": "Book a checkup"}


async def until(condition):
    async with asyncio.timeout(3):
        while not condition():
            await asyncio.sleep(0.005)


@pytest.mark.anyio
async def test_request_waits_for_a_running_browser_call_and_then_locks(origins):
    manager = ViewerManager()
    async with asyncio.timeout(10), gateway(manager) as forms:
        assert forms.refusal is None
        async with forms.browser_lock:
            asking = asyncio.create_task(forms.call("form.request", REQUEST))
            await asyncio.sleep(0.05)
            assert not manager.requests.jobs
        view = await asking
        assert view["job_id"] in forms.refusal
        with pytest.raises(ValueError, match="locked while form request"):
            await forms.call("form.request", REQUEST)

        # Cancelling works while form.wait is pending. Nobody took the job, so the page stays.
        waiting = asyncio.create_task(forms.call("form.wait", {"job_id": view["job_id"]}))
        await asyncio.sleep(0.05)
        assert (await forms.call("form.cancel", {"job_id": view["job_id"]}))["state"] == "cancelled"
        assert (await waiting)["state"] == "cancelled"
        assert forms.refusal is None and forms.page.closed == 0


@pytest.mark.anyio
@pytest.mark.parametrize("end", ["agent", "owner", "done"])
async def test_claimed_job_closes_the_browser_before_the_lock_opens(origins, end):
    manager = ViewerManager()
    async with asyncio.timeout(10), gateway(manager) as forms:
        FakeHolder(manager.requests, lambda job: manager.requests.claim(job.id))
        job_id = (await forms.call("form.request", REQUEST))["job_id"]
        assert manager.requests.main_job.id == job_id
        if end == "agent":
            view = await forms.call("form.cancel", {"job_id": job_id})
        else:
            waiting = asyncio.create_task(forms.call("form.wait", {"job_id": job_id}))
            await asyncio.sleep(0.05)
            if end == "owner":
                manager.requests.cancel(job_id, "The owner cancelled the request.")
            else:
                manager.requests.finish(job_id, "done", "Booked.")
            view = await waiting
        assert view["state"] == ("done" if end == "done" else "cancelled")
        # The agent learns the outcome only after the browser is closed.
        assert forms.page.closed == 1 and forms.refusal is None


@pytest.mark.anyio
@pytest.mark.parametrize("works", [True, False])
async def test_a_browser_that_cannot_be_cleared_is_closed(origins, works):
    manager = ViewerManager()
    async with asyncio.timeout(10), gateway(manager) as forms:
        forms.page.can_clear = works
        FakeHolder(manager.requests, lambda job: manager.requests.claim(job.id))
        job_id = (await forms.call("form.request", REQUEST))["job_id"]
        job = manager.requests.jobs[job_id]
        with pytest.raises(RequestError, match="URL"):
            manager.requests.finish(job_id, "done", "", "file:///etc/passwd")
        assert job.open
        manager.requests.finish(job_id, "done", "Booked.", URL)
        await job.cleaned()
        view = await forms.call("form.wait", {"job_id": job_id})
        assert view["browser"] == ("cleared" if works else "closed")
        assert forms.page.cleared == [URL] and forms.page.closed == (not works) and forms.refusal is None


@pytest.mark.anyio
async def test_a_page_that_is_refused_posts_nothing_and_unlocks(origins):
    manager = ViewerManager()
    async with asyncio.timeout(10), gateway(manager) as forms:
        forms.page.refusal = "page_injected: Reload it."
        with pytest.raises(ValueError, match="page_injected"):
            await forms.call("form.request", REQUEST)
        assert forms.refusal is None and not manager.requests.jobs and forms.page.closed == 0
        forms.page.refusal = None
        assert (await forms.call("form.request", REQUEST))["state"] == "waiting"


@pytest.mark.anyio
async def test_no_holder_is_reported_before_the_page_is_looked_at(origins):
    manager = ViewerManager()
    async with asyncio.timeout(10), gateway(manager, holder=False) as forms:
        forms.page.refusal = "page_injected: Reload it."
        with pytest.raises(ValueError) as refused:
            await forms.call("form.request", REQUEST)
        assert str(refused.value) == (
            "no_holder: No Secret Holder is attached, so nothing was requested. Use browser.share, or tell the user.")
        assert forms.refusal is None and not manager.requests.jobs and forms.page.checks == 0
        # The page counts again once there is a Holder.
        with_holder(manager.requests)
        with pytest.raises(ValueError, match="page_injected"):
            await forms.call("form.request", REQUEST)


@pytest.mark.anyio
async def test_a_holder_that_leaves_during_the_page_check_gets_no_job(origins, monkeypatch):
    manager = ViewerManager()
    async with asyncio.timeout(10), gateway(manager) as forms:
        async def check(url):
            manager.requests.detach()

        monkeypatch.setattr(forms.page, "check", check)
        with pytest.raises(ValueError, match="no_holder"):
            await forms.call("form.request", REQUEST)
        assert forms.refusal is None and not manager.requests.jobs and forms.page.closed == 0


@pytest.mark.anyio
async def test_a_connection_lost_during_the_holder_check_leaves_the_browser_alone(origins, monkeypatch):
    manager = ViewerManager()
    async with asyncio.timeout(10), gateway(manager) as forms:
        def lose(**_):
            for writer in tuple(manager._connections):
                writer.close()

        with monkeypatch.context() as patch:
            patch.setattr(manager.requests, "check_holder", lose)
            with pytest.raises(ValueError, match="lost"):
                await forms.call("form.request", REQUEST)
        assert forms.refusal is None and forms.page.closed == 0 and not manager.requests.jobs
        assert (await forms.call("form.request", REQUEST))["state"] == "waiting"


@pytest.mark.anyio
@pytest.mark.parametrize("returns", [True, False])
async def test_a_waiting_job_outlives_its_holder_only_for_the_reconnect_time(origins, monkeypatch, returns):
    monkeypatch.setattr(mailbox_module, "RECONNECT_SECONDS", 0.3)
    manager = ViewerManager()
    async with asyncio.timeout(10), gateway(manager) as forms:
        job_id = (await forms.call("form.request", REQUEST))["job_id"]
        job = manager.requests.jobs[job_id]
        # With a Holder attached there is no limit.
        await asyncio.sleep(0.5)
        assert job.state == "waiting"
        manager.requests.detach()
        await asyncio.sleep(0.1)
        assert job.state == "waiting" and forms.refusal
        if returns:
            holder = FakeHolder(manager.requests)
            assert holder.seen == [(job_id, "waiting", None)]
            await asyncio.sleep(0.5)
            assert job.state == "waiting"
            return
        view = await forms.call("form.wait", {"job_id": job_id})
        assert (view["state"], view["browser"]) == ("failed", "kept") and "disconnected" in view["message"]
        assert forms.refusal is None and forms.page.closed == 0 and forms.page.cleared == []


@pytest.mark.anyio
async def test_page_actions_reach_the_agents_browser_and_stop_with_the_job(origins):
    manager = ViewerManager()
    async with asyncio.timeout(10), gateway(manager) as forms:
        FakeHolder(manager.requests, lambda job: manager.requests.claim(job.id))
        job_id = (await forms.call("form.request", REQUEST))["job_id"]
        browser = manager.requests.page(job_id)
        # Page content is far longer than the lines this socket carried before.
        reply = await browser.call("page.read", {"size": 1_500_000})
        assert len(reply["result"]["text"]) == 1_500_000
        assert (await browser.call("page.read", {"broken": 1}))["ok"]
        running = asyncio.create_task(browser.call("page.type", {}))
        await until(lambda: "page.type" in forms.page.calls)
        manager.requests.finish(job_id, "done", "", URL)
        with pytest.raises(BrowserLost):
            await running
        with pytest.raises(BrowserLost):
            await browser.call("page.info", {})
        await manager.requests.jobs[job_id].cleaned()
        assert not forms._actions and forms.page.cleared == [URL]


@pytest.mark.anyio
async def test_a_lost_page_fails_the_job_and_closes_the_browser(origins):
    manager = ViewerManager()
    async with asyncio.timeout(10), gateway(manager) as forms:
        FakeHolder(manager.requests, lambda job: manager.requests.claim(job.id))
        job_id = (await forms.call("form.request", REQUEST))["job_id"]
        with pytest.raises(BrowserLost):
            await manager.requests.page(job_id).call("page.click", {})
        view = await forms.call("form.wait", {"job_id": job_id})
        assert view["state"] == "failed" and view["message"] == "The chat's browser could not open the page or stopped."
        assert view["browser"] == "closed" and forms.page.closed == 1


@pytest.mark.anyio
async def test_holder_refusing_at_once_unlocks_an_untouched_browser(origins):
    manager = ViewerManager()
    async with asyncio.timeout(10), gateway(manager) as forms:
        FakeHolder(manager.requests, lambda job: manager.requests.refuse(job.id, "Unknown site."))
        view = await forms.call("form.request", REQUEST)
        assert view["state"] == "refused" and view["message"] == "Unknown site."
        assert forms.refusal is None and forms.page.closed == 0


@pytest.mark.anyio
async def test_cancelled_tool_call_keeps_the_lock_and_the_job_id(origins, monkeypatch):
    manager = ViewerManager()
    async with asyncio.timeout(10), gateway(manager) as forms:
        asking = asyncio.create_task(forms.call("form.request", REQUEST))
        await until(lambda: forms.locked)
        asking.cancel()
        await asyncio.gather(asking, return_exceptions=True)
        assert forms.refusal
        await until(lambda: forms.job_id)
        assert (await forms.call("form.cancel", {"job_id": forms.job_id}))["state"] == "cancelled"
        assert forms.refusal is None


@pytest.mark.anyio
async def test_lost_server_closes_the_browser_and_ends_the_job(origins):
    manager = ViewerManager()
    async with asyncio.timeout(10), gateway(manager) as forms:
        job_id = (await forms.call("form.request", REQUEST))["job_id"]
        waiting = asyncio.create_task(forms.call("form.wait", {"job_id": job_id}))
        await asyncio.sleep(0.05)
        for writer in tuple(manager._connections):
            writer.close()
        with pytest.raises(ValueError, match="lost"):
            await waiting
        await until(lambda: forms.refusal is None)
        assert forms.page.closed == 1 and manager.requests.jobs[job_id].state == "cancelled"
        # The outcome can still be read, over a new connection.
        assert (await forms.call("form.wait", {"job_id": job_id}))["state"] == "cancelled"
        assert (await forms.call("form.request", REQUEST))["state"] == "waiting"


@pytest.mark.anyio
async def test_rejected_or_undeliverable_request_does_not_lock(origins, tmp_path):
    manager = ViewerManager()
    async with asyncio.timeout(10), gateway(manager) as forms:
        with pytest.raises(ValueError, match="Invalid tool arguments"):
            await forms.call("form.request", {**REQUEST, "secret": "x"})
        with pytest.raises(ValueError, match="details"):
            await forms.call("form.request", {**REQUEST, "details": {"note": "x" * 70000}})
        page = SharedViewer("chat", "Check the form.", "http://127.0.0.1:9", "upstream")
        manager.reopen_share(page)
        with pytest.raises(ValueError, match="user has the browser"):
            await forms.call("form.request", REQUEST)
        assert forms.refusal is None and not manager.requests.jobs
        manager.finish_share(page)

        await forms.call("form.request", REQUEST)
        # The owner cannot take the page back while the request is open.
        with pytest.raises(ProfileBusy, match="form request"):
            manager.reopen_share(page)
    offline = FormRequests(tmp_path / "missing.sock", "main", asyncio.Lock())
    with pytest.raises(ValueError, match="cannot take form requests"):
        await offline.call("form.request", REQUEST)
    assert offline.refusal is None


# The real gateway process and TabBraid


@pytest.mark.anyio
@pytest.mark.skipif(shutil.which("tabbraid") is None, reason="Install the browser extra.")
async def test_gateway_refuses_every_browser_path_during_a_request(origins, tmp_path):
    site = tmp_path / "site"
    site.mkdir()
    (site / "index.html").write_text("<!doctype html><title>Clinic</title><input id=date>")
    manager = ViewerManager()
    requests = manager.requests

    async def refused(client, name, args):
        reply = await client.call_tool(name, args)
        return reply.is_error and "locked while form request" in reply.structured_content["error"]

    async def runtimes(client):
        return (await client.call_tool("runtime.list", {})).structured_content["runtimes"]

    handler = partial(SimpleHTTPRequestHandler, directory=site)
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        origin = f"http://127.0.0.1:{server.server_port}/"
        worker = Thread(target=server.serve_forever)
        worker.start()
        try:
            async with asyncio.timeout(45), manager.accept_shares(), Client(StdioServerParameters(
                command=sys.executable, args=[
                    "-m", "tobbyinbox.browser_mcp", "--tabbraid", "tabbraid", "--profile", str(tmp_path / "main"),
                    "--database", str(tmp_path / "scripts.sqlite3"),
                    "--viewer-socket", str(manager.share_socket), "--chat-session=main",
                ],
            ), mode="2026-07-28", read_timeout_seconds=30) as client:
                names = {tool.name for tool in (await client.list_tools()).tools}
                assert {"form.request", "form.wait", "form.answer", "form.cancel"} <= names

                opened = await client.call_tool("runtime.open", {"url": origin, "operation_id": "open"})
                page = {"runtime_id": opened.structured_content["runtime_id"]}
                ask = {"url": origin, "goal": "Book a checkup"}

                # Without a Holder the injected page keeps its input and stays usable.
                async def act(tool, **args):
                    document = (await client.call_tool("page.info", page)).structured_content["frames"][0]["document_id"]
                    reply = await client.call_tool(tool, {**page, "document_id": document, **args})
                    assert not reply.is_error, reply
                    return reply.structured_content

                async def look(script, operation):
                    return (await act("page.evaluate", operation_id=operation, script=script))["result"]["value"]

                await look("() => { document.querySelector('#date').value = 'typed'; return true; }", "type")
                nobody = await client.call_tool("form.request", ask)
                assert nobody.is_error and nobody.structured_content["error"].startswith("no_holder")
                assert not requests.jobs and await look("() => document.querySelector('#date').value", "look") == "typed"
                with_holder(requests)
                assert "page_injected" in (await client.call_tool("form.request", ask)).structured_content["error"]
                await act("page.clear_history")
                await act("page.navigate", action="reload", operation_id="reload")
                job = (await client.call_tool("form.request", ask)).structured_content
                assert job["state"] == "waiting" and job["holder_attached"] is True
                for name, args in {
                    "page.info": page, "runtime.list": {}, "runtime.close": page,
                    "operation.status": {"operation_id": "open"}, "page.diagnostics": page,
                    "browser.share": {**page, "instructions": "Look."},
                    "scripts.run": {"name": "any", **page, "operation_id": "run", "arguments": {}},
                    "applications.run": {"name": "any", "revision": 1, "arguments": {},
                                         "grants": {"browser.authenticated": ["read"]}},
                }.items():
                    assert await refused(client, name, args), name
                for read in (client.list_resources, lambda: client.read_resource("tabbraid://runtimes")):
                    with pytest.raises(MCPError, match="locked while form request"):
                        await read()
                assert not (await client.call_tool("todos.list", {})).is_error
                await client.list_tools()

                # Cancelled before anyone took it: the same page, still open.
                await client.call_tool("form.cancel", {"job_id": job["job_id"]})
                info = await client.call_tool("page.info", page)
                assert not info.is_error, info
                assert (await client.list_resources()).resources

                FakeHolder(requests, lambda job: requests.claim(job.id))
                job = (await client.call_tool("form.request", ask)).structured_content
                question = requests.ask(job["job_id"], "Which time?")
                assert await refused(client, "page.info", page)
                asked = (await client.call_tool("form.wait", {"job_id": job["job_id"]})).structured_content
                assert asked["question"]["id"] == question.id
                answered = await client.call_tool("form.answer", {
                    "job_id": job["job_id"], "question_id": question.id, "answer": "10:30",
                })
                assert answered.structured_content["state"] == "working"
                requests.finish(job["job_id"], "done", "Booked.")
                done = (await client.call_tool("form.wait", {"job_id": job["job_id"]})).structured_content
                assert done["state"] == "done" and done["message"] == "Booked."
                # A Holder used this browser, so its page is gone and a new one can be opened.
                assert await runtimes(client) == []
                again = await client.call_tool("runtime.open", {"url": origin, "operation_id": "again"})
                assert not again.is_error, again
            # The agent's process ended with nothing open.
            assert not requests.open_jobs
        finally:
            server.shutdown()
            worker.join()


# Chats sharing the profile


def chat_host(tmp_path, monkeypatch, mailbox):
    host = ChatHost(lambda *_: AgentConfig(), build_prompt=None, store=ChatTranscriptStore(tmp_path), requests=mailbox)
    sessions = [SimpleNamespace(topic=CHAT_TOPIC, name=name, pending_turns=0, task_ids=[], active=False, process_alive=True, stop_process=AsyncMock(),
                                last_active=time.monotonic() - 7200) for name in ("main", "other")]
    monkeypatch.setattr(host, "live_sessions", lambda topic=None: sessions)
    return host, *sessions


@pytest.mark.anyio
@pytest.mark.parametrize("recipient", [("inbox", "other"), None])
async def test_another_chat_or_the_browser_tab_cancels_a_waiting_job(tmp_path, monkeypatch, recipient):
    mailbox = Mailbox()
    host, main, _ = chat_host(tmp_path, monkeypatch, mailbox)
    await host.handoff_profile((CHAT_TOPIC, "main"))
    job = post(mailbox)
    # The chat's own next prompt changes nothing, and neither does only opening another chat.
    await host.handoff_profile((CHAT_TOPIC, "main"))
    with pytest.raises(SubmitRejected):
        await host.handoff_profile((CHAT_TOPIC, "other"), preserve_current=True)
    assert job.state == "waiting"
    await host.handoff_profile(recipient)
    assert job.state == "cancelled" and not job.close_browser and "took over" in job.message
    main.stop_process.assert_awaited_once()


@pytest.mark.anyio
@pytest.mark.parametrize("recipient", [("inbox", "other"), None])
async def test_a_claimed_job_keeps_the_browser_from_another_chat(tmp_path, monkeypatch, recipient):
    mailbox = Mailbox()
    host, main, _ = chat_host(tmp_path, monkeypatch, mailbox)
    await host.handoff_profile((CHAT_TOPIC, "main"))
    job = post(mailbox)
    mailbox.claim(job.id)
    with pytest.raises(SubmitRejected, match="form request"):
        await host.handoff_profile(recipient)
    assert job.state == "working"
    main.stop_process.assert_not_awaited()
    mailbox.finish(job.id, "done", "")
    await host.handoff_profile(recipient)
    main.stop_process.assert_awaited_once()


@pytest.mark.anyio
async def test_only_the_claiming_chat_can_go_on(requests, monkeypatch):
    handoff = AsyncMock()
    monkeypatch.setattr(chat.host, "handoff_profile", handoff)
    job = post(requests)
    assert await chat_prompt(CHAT_TOPIC, "other", "Hello.", None) == "Hello."
    requests.claim(job.id)
    assert await chat_prompt(CHAT_TOPIC, "main", "Any news?", None) == "Any news?"
    with pytest.raises(SubmitRejected, match="Another chat's form request"):
        await chat_prompt(CHAT_TOPIC, "other", "Hello.", None)
    release = AsyncMock()
    with pytest.raises(ProfileBusy, match="form request"):
        await viewer.start("https://example.test/", release)
    release.assert_not_awaited()


@pytest.mark.anyio
async def test_an_open_job_keeps_its_idle_chat_running(tmp_path, monkeypatch):
    mailbox = Mailbox()
    host, main, other = chat_host(tmp_path, monkeypatch, mailbox)
    host._sessions = {(CHAT_TOPIC, session.name): session for session in (main, other)}
    job = post(mailbox)
    assert await host.evict_idle() == 1
    main.stop_process.assert_not_awaited()
    other.stop_process.assert_awaited_once()
    # After the job ends, the usual idle time starts from that moment.
    mailbox.cancel(job.id, "Stop.")
    other.process_alive = False
    assert await host.evict_idle() == 0
    main.last_active -= host.idle_timeout_s + 1
    assert await host.evict_idle() == 1
    main.stop_process.assert_awaited_once()


# The owner's Notifications page


@pytest.mark.anyio
async def test_owner_sees_and_cancels_requests_in_notifications(origins, requests, tmp_path, monkeypatch):
    monkeypatch.setenv("TOBBYINBOX_STATE_DIR", str(tmp_path))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=APP_ORIGIN, auth=("tobbyinbox", "test-token"),
    ) as client:
        assert "No notifications." in (await client.get("/schedule/notifications")).text
        job = requests.request("main", URL, "Book <b>now</b>", {"date": "PRIVATE-DETAIL"})
        assert (await client.get("/schedule/counts")).json()["notifications"] == 1
        page = (await client.get("/schedule/notifications")).text
        assert "Book &lt;b&gt;now&lt;/b&gt;" in page and URL in page and "Waiting for a Secret Holder" in page
        assert "PRIVATE-DETAIL" not in page and "No notifications." not in page
        requests.claim(job.id)
        assert "closes the chat's browser page" in (await client.get("/schedule/notifications")).text

        cancel = f"/schedule/requests/{job.id}/cancel"
        assert (await client.post(cancel)).status_code == 403
        assert job.state == "working"
        headers = {"Origin": APP_ORIGIN}
        for _ in range(2):  # A second click finds it already ended.
            done = await client.post(cancel, headers=headers)
            assert done.status_code == 303 and done.headers["Location"] == "/schedule/notifications"
        assert job.state == "cancelled" and job.close_browser and "owner" in job.message
        assert (await client.post("/schedule/requests/unknown/cancel", headers=headers)).status_code == 404
        assert (await client.get("/schedule/counts")).json()["notifications"] == 0
        assert "Cancel request" not in (await client.get("/schedule/notifications")).text
