"""Form requests of scheduled runs: the paused time limit, held tasks, and the task's own browser."""

import asyncio
from contextlib import asynccontextmanager
import fcntl
import json
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

from ai_crontab import config, core
import httpx
from mcp import Client, StdioServerParameters
import pytest
from r2d2box import SubmitRejected

from test_form_requests import APP_ORIGIN, FakeHolder, FakePage, origins, requests, with_holder  # noqa: F401
from test_job_browser import needs_tabbraid
from test_live_page import SECRET, SESSION, Agent, document_of, fill, site  # noqa: F401
from tobbyinbox import login_scheduler
from tobbyinbox import mailbox as mailbox_module
from tobbyinbox import scheduling as jobs
from tobbyinbox.app import app, chat, chat_opening, chat_prompt, viewer
from tobbyinbox.browser_cache import caches_path
from tobbyinbox.chat_sessions import CHAT_TOPIC
from tobbyinbox.form_tools import FormRequests
from tobbyinbox.mailbox import Mailbox, RequestError, ScheduledRun
from tobbyinbox.viewer import ProfileBusy, SharedViewer, ViewerManager

URL = "https://clinic.example/book"
REQUEST = {"url": URL, "goal": "Book a checkup"}

# Stands for the agent. It asks once, records each state it hears of, and never answers a question.
WORKER = """#!{python}
import asyncio, os, sys
from pathlib import Path
from tobbyinbox.form_tools import FormRequests

async def run():
    sys.stdin.readline()
    forms = FormRequests(Path(os.environ["TOBBY_LOGIN_SOCKET"]), os.environ["TOBBY_LOGIN_RUN"], asyncio.Lock(),
                         scheduled=True)
    view = await forms.call("form.request", {request})
    while {follow} and view["state"] in ("waiting", "working"):
        try:
            view = await forms.call("form.wait", {{"job_id": view["job_id"]}})
        except ValueError as error:
            view = {{"state": str(error)}}
    if view["state"] == "question":
        await asyncio.sleep(60)
    while not {follow} and not Path({leave!r}).exists():
        await asyncio.sleep(0.05)
    Path({heard!r}).write_text(view["state"])

asyncio.run(run())
"""


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def state(tmp_path, monkeypatch, origins):  # noqa: F811
    monkeypatch.setenv("TOBBYINBOX_STATE_DIR", str(tmp_path))
    return tmp_path


def scheduler(state, *, follow=True, limit=2):
    """A scheduler whose agent is WORKER, with the task under test and a later one."""
    cfg = jobs.scheduler_config()
    worker = state / "worker"
    worker.write_text(WORKER.format(python=sys.executable, request=REQUEST, follow=follow,
                                    heard=str(state / "heard"), leave=str(state / "leave")))
    worker.chmod(0o700)
    (cfg.root / "config.toml").write_text(
        f'claude_bin = "{worker}"\ntime_limit_sec = {limit}\nmax_concurrent_runs = 2\n')
    cfg = jobs.scheduler_config()
    return cfg, jobs.create_task(cfg, "Book", "* * * * *", "Book it."), jobs.create_task(cfg, "Later", "* * * * *", "Mail.")


async def until(condition, seconds=10):
    async with asyncio.timeout(seconds):
        while not condition():
            await asyncio.sleep(0.02)


async def finished(cfg, run_id):
    with core.open_store(cfg) as store:
        await until(lambda: not store.active_runs())
        return store.get_run(run_id)


def markers(manager):
    return list(manager.share_socket.parent.glob("r_*"))


# With the real supervisor


@pytest.mark.anyio
async def test_time_limit_stops_while_waiting_and_working_and_later_tasks_are_held(state):
    cfg, task, later = scheduler(state)
    manager = ViewerManager()
    with_holder(manager.requests)
    async with asyncio.timeout(40), manager.accept_shares():
        run_id = await asyncio.to_thread(jobs.run_now, cfg, task.id)
        await until(lambda: manager.requests.open_jobs)
        job, = manager.requests.open_jobs
        assert job.run.task_name == "Book" and not job.uses_main
        await asyncio.sleep(2.5)
        assert job.state == "waiting"
        with pytest.raises(ValueError, match="pending browser handoff or form request"):
            await asyncio.to_thread(jobs.run_now, cfg, later.id)
        manager.requests.claim(job.id)
        await asyncio.sleep(2.5)
        assert job.state == "working"
        manager.requests.finish(job.id, "done", "Booked.")
        run = await finished(cfg, run_id)
        assert run.state == "ok" and (state / "heard").read_text() == "done" and not markers(manager)
        # The later task can start now.
        await asyncio.to_thread(jobs.run_now, cfg, later.id)
        await until(lambda: manager.requests.open_jobs)


@pytest.mark.anyio
async def test_time_spent_on_a_question_counts(state):
    cfg, task, _ = scheduler(state)
    manager = ViewerManager()
    with_holder(manager.requests)
    async with asyncio.timeout(30), manager.accept_shares():
        run_id = await asyncio.to_thread(jobs.run_now, cfg, task.id)
        await until(lambda: manager.requests.open_jobs)
        job, = manager.requests.open_jobs
        manager.requests.claim(job.id)
        manager.requests.ask(job.id, "Which time?")
        assert not markers(manager)
        run = await finished(cfg, run_id)
        assert run.state == "timeout"
        await until(lambda: not job.open)
        assert job.state == "failed" and "scheduled run's" in job.message and not markers(manager)


@pytest.mark.anyio
@pytest.mark.parametrize("claimed", [False, True])
async def test_a_run_that_ends_with_its_job_open_releases_everything(state, claimed):
    cfg, task, later = scheduler(state, follow=False)
    manager = ViewerManager()
    with_holder(manager.requests)
    async with asyncio.timeout(30), manager.accept_shares():
        run_id = await asyncio.to_thread(jobs.run_now, cfg, task.id)
        await until(lambda: manager.requests.open_jobs)
        job, = manager.requests.open_jobs
        if claimed:
            manager.requests.claim(job.id)
        assert markers(manager)
        (state / "leave").touch()
        assert (await finished(cfg, run_id)).state == "ok"
        await until(lambda: not job.open)
        assert job.state == ("failed" if claimed else "cancelled") and not markers(manager)
        await asyncio.to_thread(jobs.run_now, cfg, later.id)


@pytest.mark.anyio
async def test_stopping_the_server_ends_the_request_but_not_the_run(state):
    cfg, task, _ = scheduler(state, limit=20)
    manager = ViewerManager()
    with_holder(manager.requests)
    async with asyncio.timeout(30):
        async with manager.accept_shares():
            run_id = await asyncio.to_thread(jobs.run_now, cfg, task.id)
            await until(lambda: manager.requests.open_jobs)
            job, = manager.requests.open_jobs
        assert job.state == "cancelled"
        run = await finished(cfg, run_id)
        assert run.state == "ok", run
        assert (state / "heard").exists()


# Without a supervisor


@asynccontextmanager
async def run_gateway(manager, cfg, task):
    """The form requests of an active run of `task`, with a stand-in for its browser."""
    with_holder(manager.requests)
    with core.open_store(cfg) as store:
        run_id = store.claim_run(task.id, config.utcnow())
    async with manager.accept_shares():
        forms = FormRequests(manager.share_socket, run_id, asyncio.Lock(), scheduled=True)
        forms.page = FakePage(forms)
        try:
            yield forms
        finally:
            forms.close()


def tick_is_held(monkeypatch):
    """Run the scheduler's own check, and say whether it stopped before starting tasks."""
    ticks = []
    monkeypatch.setattr(login_scheduler.cli, "main", lambda: ticks.append(1) or 0)
    monkeypatch.setattr(login_scheduler.tick, "spawn_supervisor", None)
    monkeypatch.setattr(sys, "argv", ["login_scheduler", "tick"])
    assert login_scheduler.main() == 0
    return not ticks


@pytest.mark.anyio
@pytest.mark.parametrize("ending", [
    "refused", "expired", "owner", "agent", "done", "cleared", "failed", "owner while working", "holder lost",
    "connection lost", "question failed",
])
async def test_later_tasks_are_released_on_every_ending(state, monkeypatch, ending):
    cfg = jobs.scheduler_config()
    task = jobs.create_task(cfg, "Book", "* * * * *", "Book it.")
    manager = ViewerManager()
    box = manager.requests
    if ending == "expired":
        box.expiry_seconds = 0.3
    async with asyncio.timeout(10), run_gateway(manager, cfg, task) as forms:
        assert not tick_is_held(monkeypatch)
        job = box.jobs[(await forms.call("form.request", REQUEST))["job_id"]]
        assert tick_is_held(monkeypatch) and job.run.marker.read_text() == ""
        if ending not in ("refused", "expired", "owner", "agent"):
            box.claim(job.id)
            assert tick_is_held(monkeypatch)
        if ending == "question failed":
            question = box.ask(job.id, "Which time?")
            assert not tick_is_held(monkeypatch)
            await forms.call("form.answer", {"job_id": job.id, "question_id": question.id, "answer": "10:30"})
            assert tick_is_held(monkeypatch)
            box.ask(job.id, "Which day?")
        {
            "refused": lambda: box.refuse(job.id, "Unknown site."),
            "expired": lambda: None,
            "owner": lambda: box.cancel(job.id, "The owner cancelled the request."),
            "agent": lambda: None,
            "done": lambda: box.finish(job.id, "done", ""),
            "cleared": lambda: box.finish(job.id, "done", "", URL),
            "failed": lambda: box.finish(job.id, "failed", ""),
            "owner while working": lambda: box.cancel(job.id, "The owner cancelled the request."),
            "holder lost": box.fail_claimed,
            "connection lost": forms.close,
            "question failed": lambda: box.finish(job.id, "failed", ""),
        }[ending]()
        if ending == "agent":
            await forms.call("form.cancel", {"job_id": job.id})
        await job.ended.wait()
        assert not tick_is_held(monkeypatch)
        await until(lambda: forms.refusal is None)
        # The run goes on and can ask again.
        assert (await forms.call("form.request", REQUEST))["state"] == "waiting"


@pytest.mark.anyio
async def test_a_killed_server_does_not_leave_the_time_limit_stopped(tmp_path):
    socket, marker = tmp_path / "viewer.sock", tmp_path / "r_1"
    connections = []

    async def server(reader, writer):
        connections.append(writer)
        assert json.loads(await reader.readline()) == {"form_run": "r_1"}
        writer.write(b'{"ready": true}\n')
        check = json.loads(await reader.readline())
        writer.write(json.dumps({"id": check["id"], "reply": {}}).encode() + b"\n")
        request = json.loads(await reader.readline())
        marker.touch()
        writer.write(json.dumps({"id": request["id"], "reply": {"job_id": "j", "state": "waiting"}}).encode() + b"\n")

    async with asyncio.timeout(5), await asyncio.start_unix_server(server, path=socket):
        forms = FormRequests(socket, "r_1", asyncio.Lock(), scheduled=True)
        await forms.call("form.request", REQUEST)
        assert marker.exists()
        connections[0].close()
        await until(lambda: forms.refusal is None)
        assert not marker.exists()


@pytest.mark.anyio
async def test_only_an_active_run_whose_owner_does_not_have_the_page_can_ask(state):
    cfg = jobs.scheduler_config()
    task = jobs.create_task(cfg, "Book", "* * * * *", "Book it.")
    manager = ViewerManager()
    async with asyncio.timeout(10), run_gateway(manager, cfg, task) as forms:
        for run_id in ("r_ffff", "../../r_1", "main"):
            stranger = FormRequests(manager.share_socket, run_id, asyncio.Lock(), scheduled=True)
            with pytest.raises(ValueError, match="cannot take form requests"):
                await stranger.call("form.request", REQUEST)
        share = SharedViewer("login", "Sign in.", "http://127.0.0.1:9", "upstream", login=forms.marker, uses_main=False)
        manager.shares["login"] = share
        with pytest.raises(ValueError, match="owner has this browser"):
            await forms.call("form.request", REQUEST)
        assert forms.refusal is None and not manager.requests.jobs
        share.login_ended = True
        assert (await forms.call("form.request", REQUEST))["state"] == "waiting"


# The Main profile


def scheduled_job(mailbox, tmp_path, *, uses_main):
    run = ScheduledRun("t_1", "Book <b>it</b>", tmp_path / "r_1", uses_main)
    return mailbox.request("r_1", URL, "Book a checkup", {}, run=run)


@pytest.mark.anyio
async def test_a_task_with_its_own_profile_leaves_main_free(requests, state, monkeypatch):  # noqa: F811
    monkeypatch.setattr(chat.host, "handoff_profile", AsyncMock())
    job = scheduled_job(requests, state, uses_main=False)
    own = requests.request("main", URL, "Sign in", {})
    requests.claim(job.id)
    assert requests.main_job is None and await chat_prompt(CHAT_TOPIC, "other", "Hello.", None) == "Hello."
    # Taking Main cancels only the chat's request.
    requests.release_main()
    assert own.state == "cancelled" and job.state == "working"
    page = SharedViewer("chat", "Look.", "http://127.0.0.1:9", "upstream")
    viewer.reopen_share(page)
    viewer.finish_share(page)


@pytest.mark.anyio
async def test_a_task_on_main_keeps_chat_and_the_browser_tab_off_it(requests, state, monkeypatch):  # noqa: F811
    monkeypatch.setattr(chat.host, "handoff_profile", AsyncMock())
    job = scheduled_job(requests, state, uses_main=True)
    for claimed in (False, True):
        if claimed:
            requests.claim(job.id)
        with pytest.raises(SubmitRejected, match="scheduled task's form request"):
            await chat_prompt(CHAT_TOPIC, "main", "Hello.", None)
        assert await chat_opening(CHAT_TOPIC, "main") is None
        with pytest.raises(ProfileBusy, match="form request"):
            await viewer.start("https://example.test/", AsyncMock())
        with pytest.raises(RequestError):
            requests.release_main()
        assert job.open
    requests.cancel(job.id, "Stop.")
    assert await chat_prompt(CHAT_TOPIC, "main", "Hello.", None) == "Hello."


@pytest.mark.anyio
async def test_owner_sees_the_task_and_cancels(requests, state):  # noqa: F811
    cfg = jobs.scheduler_config()
    task = jobs.create_task(cfg, "Book <b>it</b>", "0 9 * * *", "Book it.")
    run = ScheduledRun(task.id, task.name, state / "r_1", False)
    job = requests.request("r_1", URL, "Book a checkup", {}, run=run)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=APP_ORIGIN, auth=("tobbyinbox", "test-token"),
        headers={"Origin": APP_ORIGIN},
    ) as client:
        assert (await client.get("/schedule/counts")).json()["notifications"] == 1
        page = (await client.get("/schedule/notifications")).text
        assert "Scheduled task: Book &lt;b&gt;it&lt;/b&gt;. Later tasks wait" in page
        assert "The task cannot use its browser" in page and "the chat" not in page.lower()
        assert '<a href="/schedule/notifications">Form request open</a>' in (await client.get("/schedule")).text
        assert run.marker.exists()
        await client.post(f"/schedule/requests/{job.id}/cancel")
        assert job.state == "cancelled" and not run.marker.exists()
        assert "Form request open" not in (await client.get("/schedule")).text


# The real scheduled gateway and TabBraid


@asynccontextmanager
async def scheduled_gateway(state, manager, profile, *, socket=True):
    cfg = jobs.scheduler_config()
    task = jobs.create_task(cfg, f"Use {profile.name}", "* * * * *", "Book it.")
    with core.open_store(cfg) as store:
        run_id = store.claim_run(task.id, config.utcnow())
    async with manager.accept_shares():
        link = [str(manager.share_socket), run_id] if socket else []
        async with Client(StdioServerParameters(command=sys.executable, args=[
            "-m", "tobbyinbox.scheduled_mcp", str(state), str(profile), "tabbraid", *link, "--task-id", task.id,
        ]), mode="2026-07-28", read_timeout_seconds=60) as client:
            agent = Agent(client, manager.requests)
            agent.tools = {tool.name: tool for tool in (await client.list_tools()).tools}
            yield agent


@pytest.mark.anyio
@needs_tabbraid
async def test_a_holder_works_in_the_tasks_own_profile(state, site):  # noqa: F811
    manager = ViewerManager()
    profile = state / "profiles" / "own"
    async with asyncio.timeout(55), scheduled_gateway(state, manager, profile) as agent:
        assert "hours" in agent.tools["form.wait"].description
        await agent.open(site.origin + "/form")
        cache, = caches_path(state).glob("run-*")
        await agent.page("page.evaluate", script="() => 1")
        # Nobody is there to be told, so the error names only browser.share.
        assert (await agent.call("form.request", url=site.origin, goal="Fill it in"))["error"] == (
            "no_holder: No Secret Holder is attached, so nothing was requested. Use browser.share.")
        assert not manager.requests.jobs and not markers(manager) and "frames" in await agent.info()
        with_holder(manager.requests)
        assert "page_injected" in (await agent.call("form.request", url=site.origin, goal="Fill it in"))["error"]
        assert not markers(manager)
        await agent.page("page.navigate", action="reload")

        view = await agent.call("form.request", url=site.origin + "/form", goal="Fill it in")
        assert view["state"] == "waiting" and markers(manager)
        waiting = asyncio.create_task(agent.outcome(SimpleNamespace(id=view["job_id"])))
        await asyncio.sleep(0.2)
        # Tools that need no browser work while form.wait is pending.
        assert "todos" in await agent.call("todos.list")
        assert "locked while form request" in (await agent.info())["error"]
        assert "locked" in (await agent.call("browser.share", runtime_id=agent.runtime_id, instructions="Look."))["error"]
        job = manager.requests.claim(view["job_id"])
        await fill(manager.requests.page(job.id))
        # Being taken is no reason to wake the agent.
        assert not waiting.done()
        manager.requests.finish(job.id, "done", "Sent.", site.origin + "/account")
        done = await waiting
        assert done["state"] == "done" and done["browser"] == "cleared" and not markers(manager)
        assert site.received == [SECRET]
        # The task's own profile has the sign-in now.
        assert "Welcome" in json.dumps(await agent.page("page.read"))
        assert SECRET not in "".join(agent.saw) and SESSION not in "".join(agent.saw)

        # After a refusal the owner can be asked instead.
        FakeHolder(manager.requests, lambda job: manager.requests.refuse(job.id, "Unknown site."))
        assert (await agent.call("form.request", url=site.origin, goal="Again"))["state"] == "refused"
        sharing = asyncio.create_task(agent.call(
            "browser.share", runtime_id=agent.runtime_id, instructions="Do it by hand."))
        await until(lambda: manager.logins or sharing.done())
        share, = manager.logins
        share.login_done = share.login_ended = True
        share.login.unlink()
        assert "returned control" in (await sharing)["message"]
    assert profile.is_dir() and not cache.exists()


@pytest.mark.anyio
@needs_tabbraid
async def test_form_wait_returns_when_the_holder_leaves_before_it_claims(state, site, monkeypatch):  # noqa: F811
    monkeypatch.setattr(mailbox_module, "RECONNECT_SECONDS", 1)
    manager = ViewerManager()
    async with asyncio.timeout(40), scheduled_gateway(state, manager, state / "own") as agent:
        with_holder(manager.requests)
        await agent.open(site.origin + "/form")
        document = (await agent.info())["frames"][0]["document_id"]
        view = await agent.call("form.request", url=site.origin + "/form", goal="Fill it in")
        waiting = asyncio.create_task(agent.outcome(SimpleNamespace(id=view["job_id"])))
        await asyncio.sleep(0.2)
        manager.requests.detach()
        assert not waiting.done() and markers(manager)
        ended = await waiting
        assert (ended["state"], ended["browser"]) == ("failed", "kept") and not markers(manager)
        assert (await agent.info())["frames"][0]["document_id"] == document


@pytest.mark.anyio
@needs_tabbraid
async def test_an_agent_that_exits_during_form_wait_ends_its_job(state, site):  # noqa: F811
    manager = ViewerManager()
    async with asyncio.timeout(40):
        async with scheduled_gateway(state, manager, state / "own") as agent:
            with_holder(manager.requests)
            await agent.open(site.origin + "/form")
            job, browser = await agent.claimed(site.origin + "/form")
            assert await document_of(browser)
            waiting = asyncio.create_task(agent.outcome(job))
            await asyncio.sleep(0.2)
            marker = job.run.marker
            assert marker.exists()
            waiting.cancel()
            await asyncio.gather(waiting, return_exceptions=True)
            assert job.state == "working"
            # The agent's process goes away, and with it the gateway. The server stays.
            await agent.client.__aexit__(None, None, None)
            await until(lambda: not job.open)
            assert job.state == "failed" and not marker.exists()
            await until(lambda: not list(caches_path(state).glob("run-*")))


@pytest.mark.anyio
@needs_tabbraid
async def test_form_requests_need_the_server_and_a_free_profile(state):
    manager = ViewerManager()
    async with asyncio.timeout(40), scheduled_gateway(state, manager, state / "own", socket=False) as agent:
        assert "page.info" in agent.tools and not {"form.request", "browser.share"} & set(agent.tools)
        for name, args in (("form.request", REQUEST), ("form.wait", {"job_id": "x"})):
            assert "unavailable in this run" in (await agent.call(name, **args))["error"]

    profile = state / "busy"
    profile.mkdir()
    with (profile / ".viewer.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with_holder(manager.requests)
        async with asyncio.timeout(40), scheduled_gateway(state, manager, profile) as agent:
            assert "profile is busy" in (await agent.call("form.request", **REQUEST))["error"]
            assert not manager.requests.jobs and not markers(manager)
            assert "todos" in await agent.call("todos.list")
    assert not list(caches_path(state).glob("run-*"))
