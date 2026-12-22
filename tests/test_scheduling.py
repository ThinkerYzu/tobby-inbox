import asyncio
from datetime import timedelta
import json
import os
from functools import partial
from pathlib import Path
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import shutil
import subprocess
import sys
from threading import Thread

from ai_crontab import config, core
import anyio
import httpx
from mcp import Client, StdioServerParameters
import pytest

from tobbyinbox import scheduling as jobs
from tobbyinbox.app import app, web_app
from tobbyinbox.browser import profile_path
from tobbyinbox.browser_mcp import scheduled_tool
from tobbyinbox import scheduled_run
from tobbyinbox.scheduled_run import flatpak_backend
from tobbyinbox.scripts import ScriptRegistry

APP_ORIGIN = "http://testserver"


@pytest.fixture
def anyio_backend():
    return "asyncio"



@pytest.mark.parametrize(
    "mode, expected_model",
    [({}, None), ({"opencode_local_model": "local-model"}, "local-model"),
     ({"opencode_allow_hosted": True}, "provider/model")],
)
def test_scheduled_prompt_recovers_flatpak_backend_from_state(tmp_path, monkeypatch, mode, expected_model):
    for name in ("XDG_CONFIG_HOME", "AGENTPROXY_OPENCODE_BIN", "TOBBYINBOX_OPENCODE_MODEL",
                 "OPENCODE_DISABLE_AUTOUPDATE", "TOBBYINBOX_OPENCODE_ALLOW_HOSTED",
                 "AGENTPROXY_OPENCODE_LOCAL_URL"):
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)
    assert flatpak_backend(tmp_path) == ("claude", None)
    monkeypatch.setenv("AGENTPROXY_OPENCODE_LOCAL_URL", "http://127.0.0.1:1/v1")

    opencode = str(tmp_path / "bin" / "opencode")
    private_config = str(tmp_path / "config")
    url = "http://127.0.0.1:12345/v1"
    (tmp_path / "agent-backend.json").write_text(json.dumps({
        "agent": "opencode", "opencode_model": "provider/model",
        "xdg": {"XDG_CONFIG_HOME": private_config}, "executable": opencode,
        "opencode_local_url": url, **mode,
    }))
    assert flatpak_backend(tmp_path) == ("opencode", opencode)
    assert os.environ["XDG_CONFIG_HOME"] == private_config
    assert os.environ["AGENTPROXY_OPENCODE_BIN"] == opencode
    assert os.environ.get("TOBBYINBOX_OPENCODE_MODEL") == expected_model
    hosted = mode.get("opencode_allow_hosted")
    assert os.environ["TOBBYINBOX_OPENCODE_ALLOW_HOSTED"] == ("1" if hosted else "0")
    assert os.environ.get("AGENTPROXY_OPENCODE_LOCAL_URL") == (None if hosted else url)


def test_scheduled_prompt_selects_codex_without_claude_fallback(tmp_path, monkeypatch):
    for name in ("XDG_CONFIG_HOME", "CODEX_HOME", "AGENTPROXY_CODEX_BIN", "CLAUDE_CONFIG_DIR"):
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)
    codex = str(tmp_path / "bin" / "codex")
    private_config = tmp_path / "config"
    settings = {"agent": "codex", "xdg": {"XDG_CONFIG_HOME": str(private_config)}, "executable": codex}
    (tmp_path / "agent-backend.json").write_text(json.dumps(settings))
    assert flatpak_backend(tmp_path) == ("codex", codex)
    assert os.environ["CODEX_HOME"] == str(private_config / "codex")
    assert os.environ["AGENTPROXY_CODEX_BIN"] == codex
    assert "CLAUDE_CONFIG_DIR" not in os.environ

    (tmp_path / "agent-backend.json").write_text(json.dumps({**settings, "agent": "gemini"}))
    with pytest.raises(ValueError, match="Unknown agent backend 'gemini'"):
        flatpak_backend(tmp_path)
    (tmp_path / "agent-backend.json").write_text(json.dumps({**settings, "agent": None}))
    assert flatpak_backend(tmp_path) == ("claude", codex)


class StubProxy:
    """Stands in for AgentProxy: records the start and replays scripted events."""

    def __init__(self, events):
        self.events = events
        self.submitted = []
        self.closed = False

    async def submit(self, prompt, message_id):
        self.submitted.append(prompt)

    async def messages(self):
        for event in self.events:
            yield event

    async def close(self):
        self.closed = True


def scheduler_server(tmp_path, monkeypatch):
    # codex_result exports these; restore the environment after the test.
    for name in ("AI_CRONTAB_ROOT", "AI_CRONTAB_RUN_ID", "AI_CRONTAB_TASK_ID"):
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)
    return {
        "command": "ai-crontab", "args": ["mcp"],
        "env": {"AI_CRONTAB_ROOT": str(tmp_path / "scheduler"), "AI_CRONTAB_RUN_ID": "r_codex",
                "AI_CRONTAB_TASK_ID": "t_codex"},
    }


@pytest.mark.anyio
async def test_codex_scheduled_prompt_uses_only_the_scheduled_servers(tmp_path, monkeypatch):
    jobs.scheduler_config(tmp_path)
    started = []
    proxy = StubProxy([
        {"type": "text", "text": "Checking to-dos."}, {"type": "text", "text": "Added one."},
        {"type": "turn_end", "outcome": "success"},
    ])

    async def start(config, *, tag):
        started.append(config)
        assert Path(config.cwd).is_dir()
        return proxy

    monkeypatch.setattr(scheduled_run.AgentProxy, "start", start)
    text = await scheduled_run.codex_result(scheduler_server(tmp_path, monkeypatch), "Review renewals.")
    assert text == "Checking to-dos.\n\nAdded one."
    assert proxy.submitted == ["Review renewals."] and proxy.closed
    config, = started
    assert config.agent == "codex" and config.append_system_prompt == scheduled_run.RUN_INSTRUCTIONS
    assert config.mcp_config is None and not Path(config.cwd).exists()
    args = config.extra_args
    settings = dict(args[i + 1].split("=", 1) for i in range(len(args) - 1) if args[i] == "-c")
    servers = {key.split(".")[1] for key in settings if key.startswith("mcp_servers.")}
    assert servers == {"tobbyinbox", "datasets", "ai_crontab"}
    assert json.loads(settings["mcp_servers.ai_crontab.command"]) == "ai-crontab"
    assert json.loads(settings["mcp_servers.datasets.args"]) == [
        "-m", "tobbyinbox.database_mcp", str(tmp_path),
    ]
    assert json.loads(settings["mcp_servers.tobbyinbox.args"])[:3] == [
        "-m", "tobbyinbox.scheduled_mcp", str(tmp_path),
    ]
    assert json.loads(settings["mcp_servers.tobbyinbox.args"])[-2:] == ["--task-id", "t_codex"]
    # The run identifiers reach the ai-crontab server by name, not on the command line.
    assert os.environ["AI_CRONTAB_RUN_ID"] == "r_codex"
    assert "AI_CRONTAB_RUN_ID" in json.loads(settings["mcp_servers.ai_crontab.env_vars"])
    assert "r_codex" not in " ".join(args)
    assert args[args.index("--sandbox") + 1] == "read-only"


@pytest.mark.anyio
@pytest.mark.parametrize("events, message", [
    ([{"type": "input_request", "id": "q"}], "requested interactive input"),
    ([{"type": "turn_end", "outcome": "error", "error": "usage limit"}], "usage limit"),
    ([{"type": "text", "text": "partial"}], "exited before the scheduled turn finished"),
])
async def test_codex_scheduled_turn_failures(tmp_path, monkeypatch, events, message):
    jobs.scheduler_config(tmp_path)
    proxy = StubProxy(events)

    async def start(config, *, tag):
        return proxy

    monkeypatch.setattr(scheduled_run.AgentProxy, "start", start)
    with pytest.raises(RuntimeError, match=message):
        await scheduled_run.codex_result(scheduler_server(tmp_path, monkeypatch), "Check.")
    assert proxy.closed


@pytest.mark.anyio
async def test_signed_out_codex_reports_sign_in(tmp_path, monkeypatch):
    from r2d2box.proxy import ProxyStartError

    jobs.scheduler_config(tmp_path)

    async def start(config, *, tag):
        raise ProxyStartError("codex is signed in with no account, not ChatGPT")

    monkeypatch.setattr(scheduled_run.AgentProxy, "start", start)
    with pytest.raises(RuntimeError, match="not signed in with a ChatGPT account.*--sign-in"):
        await scheduled_run.codex_result(scheduler_server(tmp_path, monkeypatch), "Check.")


@pytest.mark.anyio
async def test_sigterm_cancels_an_unattended_run():
    import signal

    closed = asyncio.Event()

    async def run():
        try:
            await asyncio.sleep(30)
        finally:
            closed.set()

    loop = asyncio.get_running_loop()
    loop.call_later(0.05, os.kill, os.getpid(), signal.SIGTERM)
    with pytest.raises(RuntimeError, match="stopped before it finished"):
        await scheduled_run.cancellable(run())
    assert closed.is_set()


@pytest.mark.anyio
@pytest.mark.parametrize("mode", [None, "external"])
async def test_server_scheduler_mode(tmp_path, monkeypatch, mode):
    monkeypatch.setenv("TOBBYINBOX_STATE_DIR", str(tmp_path))
    if mode is None:
        monkeypatch.delenv("TOBBYINBOX_SCHEDULER", raising=False)
    else:
        monkeypatch.setenv("TOBBYINBOX_SCHEDULER", mode)
    assert jobs.TICK_INTERVAL == 600
    monkeypatch.setattr(jobs, "TICK_INTERVAL", 0.02)
    calls = asyncio.Queue()
    loop = asyncio.get_running_loop()
    monkeypatch.setattr(jobs, "tick_once", lambda root: loop.call_soon_threadsafe(calls.put_nowait, root))

    root = tmp_path / "scheduler"
    async with web_app.router.lifespan_context(web_app):
        assert (root / "config.toml").is_file()
        if mode == "external":
            with anyio.move_on_after(0.06):
                await calls.get()
                pytest.fail("external mode started a tick")
        else:
            with anyio.fail_after(2):
                assert await calls.get() == root
                assert await calls.get() == root


@pytest.fixture
async def schedule_client(tmp_path, monkeypatch):
    monkeypatch.setenv("TOBBYINBOX_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("TOBBYINBOX_ACCESS_TOKEN", "test-token")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=APP_ORIGIN,
        auth=("tobbyinbox", "test-token"),
    ) as client:
        yield client


@pytest.mark.anyio
async def test_web_task_controls_share_the_scheduler_store(schedule_client):
    client = schedule_client
    form = {"name": "Morning check", "prompt": "Summarize the handoff.", "schedule": "0 9 * * *"}
    assert (await client.post("/schedule/new", data=form)).status_code == 403
    headers = {"Origin": APP_ORIGIN}
    created = await client.post("/schedule/new", data=form, headers=headers)
    assert created.status_code == 303, created.text

    cfg = jobs.scheduler_config()
    task, = jobs.list_tasks(cfg)
    assert task.name == "Morning check"
    edit = await client.post(
        f"/schedule/tasks/{task.id}", data={**form, "schedule": "30 10 * * *"}, headers=headers,
    )
    assert edit.status_code == 303, edit.text
    assert jobs.get_task(cfg, task.id).schedule == "30 10 * * *"

    for action, enabled in (("pause", False), ("resume", True)):
        response = await client.post(
            f"/schedule/tasks/{task.id}/control", data={"action": action}, headers=headers,
        )
        assert response.status_code == 303
        assert jobs.get_task(cfg, task.id).enabled is enabled

    deleted = await client.post(
        f"/schedule/tasks/{task.id}/control", data={"action": "delete"}, headers=headers,
    )
    assert deleted.status_code == 303
    assert jobs.list_tasks(cfg) == []


@pytest.mark.anyio
async def test_results_and_notifications_have_independent_read_state(schedule_client):
    client = schedule_client
    cfg = jobs.scheduler_config()
    task = jobs.create_task(cfg, "Fixture task", "0 9 * * *", "Check status.")
    now = config.utcnow()
    with core.open_store(cfg) as store:
        run_id = store.claim_run(task.id, now)
        store.finish_run(run_id, "ok", now, summary="The run had &6 results.")
        note_id = core.notify(store, task.id, run_id, "Fixture notification", "Needs attention.")

    assert (await client.get("/schedule/counts")).json() == {"results": 1, "notifications": 1}
    results = await client.get("/schedule/results")
    assert results.status_code == 200 and "Fixture task" in results.text
    alerts = await client.get("/schedule/notifications")
    assert alerts.status_code == 200 and "Fixture notification" in alerts.text
    headers = {"Origin": APP_ORIGIN}
    result = await client.post(f"/schedule/results/{run_id}/open", headers=headers, follow_redirects=True)
    assert result.status_code == 200 and "The run had &amp;6 results." in result.text
    assert '<a href="/schedule/results" aria-current="location">Results' in result.text
    assert (await client.get("/schedule/counts")).json() == {"results": 0, "notifications": 1}
    note = await client.post(f"/schedule/notifications/{note_id}/open", headers=headers, follow_redirects=True)
    assert note.status_code == 200 and "Needs attention." in note.text
    assert '<a href="/schedule/notifications" aria-current="location">Notifications' in note.text
    assert (await client.get("/schedule/counts")).json() == {"results": 0, "notifications": 0}


@pytest.mark.anyio
@pytest.mark.skipif(shutil.which("tabbraid") is None, reason="Install the browser extra.")
async def test_due_script_job_runs_without_web_server(tmp_path, monkeypatch):
    monkeypatch.setenv("TOBBYINBOX_STATE_DIR", str(tmp_path))
    profile = profile_path("inbox", "main")
    mailbox = tmp_path / "mail"
    mailbox.mkdir()
    (mailbox / "index.html").write_text("<!doctype html><h1>Confirm the room</h1>")
    handler = partial(SimpleHTTPRequestHandler, directory=mailbox)
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        worker = Thread(target=server.serve_forever)
        worker.start()
        try:
            origin = f"http://127.0.0.1:{server.server_port}"
            registry = ScriptRegistry(tmp_path / "scripts.sqlite3")
            registry.save(
                "room-reminder", origin, "read", "Read the mailbox heading.",
                {"type": "object"}, "The heading text.",
                "() => document.querySelector('h1').textContent",
            )
            due = config.utcnow() + timedelta(seconds=2)
            task = scheduled_tool("tasks.schedule", {
                "name": "Read the room reminder", "schedule": due.isoformat(),
                "script": "room-reminder", "url": origin, "arguments": {}, "notify": True,
            }, tmp_path, profile.name)
            registry.save(
                "room-reminder", origin, "read", "An updated revision.",
                {"type": "object"}, "A fixed text.",
                "() => 'This job should be pinned to revision one.'",
            )

            cfg = jobs.scheduler_config()
            await anyio.sleep(max(0, (due - config.utcnow()).total_seconds()) + 0.1)
            subprocess.run(
                [sys.executable, "-m", "ai_crontab", "--root", str(cfg.root), "tick"],
                check=True, timeout=10, capture_output=True,
            )
            with anyio.fail_after(40):
                while not (runs := jobs.inbox_state(cfg)[0]):
                    await anyio.sleep(0.1)
            run, _ = runs[0]
            assert run.task_id == task["id"]
            assert run.state == "ok", run.error
            assert "Confirm the room" in run.summary
            assert "Confirm the room" in jobs.notifications(cfg)[0].body

            # A real TabBraid process holding that profile must prevent the same
            # job from taking it over on an immediate run.
            occupied = StdioServerParameters(
                command="tabbraid", args=["--mcp-stdio", "--profile", str(profile)],
            )
            async with Client(occupied, mode="2026-07-28", read_timeout_seconds=10):
                competing_id = scheduled_tool("tasks.control", {
                    "task_id": task["id"], "action": "run",
                }, tmp_path, profile.name)["run_id"]
                with anyio.fail_after(25):
                    while (competing := jobs.get_run(cfg, competing_id)).state == "active":
                        await anyio.sleep(0.1)
                assert competing.state == "failed"
                assert "profile is busy" in competing.error
        finally:
            server.shutdown()
            worker.join()


@pytest.mark.anyio
async def test_web_browser_task_pins_the_saved_revision(schedule_client, monkeypatch):
    monkeypatch.setenv("TOBBYINBOX_TABBRAID", sys.executable)
    cfg = jobs.scheduler_config()
    registry = ScriptRegistry(cfg.root.parent / "scripts.sqlite3")
    registry.save(
        "check-mail", "https://mail.example.test", "read", "Read the inbox.",
        {"type": "object"}, "The current title.", "() => document.title",
    )

    response = await schedule_client.post(
        "/schedule/new",
        data={
            "name": "Check inbox", "schedule": "0 9 * * *", "script": "check-mail",
            "revision": "", "url": "https://mail.example.test/inbox", "arguments": "{}",
            "notify": "on",
        },
        headers={"Origin": APP_ORIGIN},
    )

    assert response.status_code == 303, response.text
    task, = jobs.list_tasks(cfg)
    job = jobs.BrowserJob.decode(task.prompt)
    assert job.revision == 1
    assert job.arguments == {}
    assert job.notify is True
    assert job.profile == profile_path("inbox", "main").name
    registry.save("check-mail", "https://mail.example.test", "read", "New version.",
                  {"type": "object"}, "A title.", "() => document.title")
    updated = scheduled_tool("tasks.update", {
        "task_id": task.id, "schedule": "0 10 * * *", "notify": False,
    }, cfg.root.parent, job.profile)
    assert updated["revision"] == 1 and not updated["notify"]
    assert updated["url"] == job.url and "command" not in updated and "profile" not in updated


def test_agent_schedule_controls_and_exact_ids(tmp_path, monkeypatch):
    def call(tool, **args):
        return scheduled_tool("tasks." + tool, args, tmp_path, "main")

    task = call("schedule", name="Morning", schedule="0 9 * * *", prompt="Review notes.")
    ref = {"task_id": task["id"]}
    assert call("get", **ref)["prompt"] == "Review notes."
    with pytest.raises(ValueError, match="exact task ID"):
        call("control", task_id="Morning", action="delete")
    with pytest.raises(ValueError, match="not found"):
        call("get", task_id="missing")
    with pytest.raises(ValueError, match="Supply fields"):
        call("update", **ref)
    updated = call("update", **ref, name="Evening", schedule="0 18 * * *")
    assert updated["prompt"] == "Review notes." and updated["name"] == "Evening"
    assert call("update", **ref, prompt="Review tasks.")["schedule"] == "0 18 * * *"
    for action, enabled in (("pause", False), ("resume", True)):
        call("control", **ref, action=action)
        assert call("list")["tasks"][0]["enabled"] is enabled
    monkeypatch.setattr(jobs, "run_now", lambda cfg, task_id: "r_1234")
    assert call("control", **ref, action="run")["run_id"] == "r_1234"
    call("control", **ref, action="delete")
    assert call("list")["tasks"] == []


@pytest.mark.anyio
async def test_agent_inboxes_preserve_web_counts_until_explicitly_marked(schedule_client, tmp_path):
    def call(tool, **args):
        return scheduled_tool(tool, args, tmp_path, "main")

    cfg = jobs.scheduler_config(tmp_path)
    task = jobs.create_task(cfg, "Check", "0 9 * * *", "Review the report.")
    now = config.utcnow()
    with core.open_store(cfg) as store:
        run_id = store.claim_run(task.id, now)
        store.finish_run(run_id, "failed", now, error="Report unavailable.")
        note_id = core.notify(store, task.id, run_id, "Check failed", "Try again.")
        core.notify(store, task.id, run_id, "Second note", "Other details.")
    assert call("results.list", task_id=task.id)["results"][0]["state"] == "failed"
    assert call("results.get", run_id=run_id)["text"] == "Report unavailable."
    page = call("notifications.list", limit=1, offset=1)
    assert page["total"] == 2 and len(page["notifications"]) == 1
    assert call("notifications.get", notification_id=note_id)["body"] == "Try again."
    assert (await schedule_client.get("/schedule/counts")).json() == {"results": 1, "notifications": 2}
    call("notifications.mark_read", notification_id=note_id)
    assert not call("notifications.get", notification_id=note_id)["unread"]
    assert call("notifications.list", unread_only=True)["total"] == 1
    assert (await schedule_client.get("/schedule/counts")).json() == {"results": 1, "notifications": 1}
    call("results.mark_read", run_id=run_id)
    assert call("results.list", unread_only=True)["total"] == 0
    assert not call("results.get", run_id=run_id)["unread"]
    assert (await schedule_client.get("/schedule/counts")).json() == {"results": 0, "notifications": 1}
    with pytest.raises(ValueError, match="not found"):
        call("results.get", run_id="missing")
    with pytest.raises(ValueError, match="not found"):
        call("notifications.mark_read", notification_id=9999)


@pytest.mark.anyio
@pytest.mark.skipif(shutil.which("tabbraid") is None, reason="Install the browser extra.")
async def test_agent_discovers_and_uses_schedule_tools(tmp_path):
    from tobbyinbox.browser_mcp import TASK_TOOLS

    gateway = StdioServerParameters(command=sys.executable, args=[
        "-m", "tobbyinbox.browser_mcp", "--tabbraid", "tabbraid",
        "--profile", str(tmp_path / "profile"), "--database", str(tmp_path / "scripts.sqlite3"),
    ])
    async with Client(gateway, mode="2026-07-28", read_timeout_seconds=15) as client:
        assert set(TASK_TOOLS) <= {tool.name for tool in (await client.list_tools()).tools}
        task = await client.call_tool("tasks.schedule", {
            "name": "Test", "schedule": "0 9 * * *", "prompt": "Review notes.",
        })
        ref = {"task_id": task.structured_content["id"]}
        assert not (await client.call_tool("tasks.control", {**ref, "action": "pause"})).is_error
        assert not (await client.call_tool("tasks.get", ref)).structured_content["enabled"]
        for name in ("results.list", "notifications.list"):
            assert (await client.call_tool(name, {})).structured_content["total"] == 0
        assert (await client.call_tool("results.get", {"run_id": "missing"})).is_error
        assert (await client.call_tool("notifications.list", {"limit": 0})).is_error

        cfg = jobs.scheduler_config(tmp_path)
        now = config.utcnow()
        with core.open_store(cfg) as store:
            run_id = store.claim_run(ref["task_id"], now)
            store.finish_run(run_id, "ok", now, summary="Renew the pass.")
            note_id = core.notify(store, ref["task_id"], run_id, "Renewal", "Due Friday.")
        result = (await client.call_tool("results.get", {"run_id": run_id})).structured_content
        note = (await client.call_tool("notifications.get", {"notification_id": note_id})).structured_content
        todo = await client.call_tool("todos.create", {"title": result["text"], "details": note["body"]})
        assert todo.structured_content["details"] == "Due Friday."
        filed = await client.call_tool("library.file", {
            "slug": "renewal", "title": note["title"], "description": result["text"],
            "question": "When is renewal due?", "body": note["body"],
        })
        assert filed.structured_content["path"] == "personal-information/renewal.md"
        assert jobs.inbox_state(cfg)[1:] == (set(), 1)


def test_upgrade_run_limit_preserves_settings_and_recovers_from_failure(tmp_path, monkeypatch):
    root = tmp_path / "scheduler"
    root.mkdir()
    path = root / "config.toml"
    old = b'# max_concurrent_runs was unset\nmodel = "test"\nrun_path = "/bin"\n'
    path.write_bytes(old)
    with monkeypatch.context() as patch:
        def fail_replace(*args):
            raise OSError("interrupted")
        patch.setattr(os, "replace", fail_replace)
        with pytest.raises(OSError, match="interrupted"):
            jobs.scheduler_config(tmp_path)
    assert path.read_bytes() == old
    assert jobs.scheduler_config(tmp_path).max_concurrent_runs == 1
    assert path.read_bytes() == b"max_concurrent_runs = 1\n" + old
    path.write_bytes(old + b'max_concurrent_runs = 3 # manual\n')
    assert jobs.scheduler_config(tmp_path).max_concurrent_runs == 3
    jobs.scheduler_config(tmp_path, max_concurrent_runs=2)
    assert path.read_bytes() == old + b'max_concurrent_runs = 2 # manual\n'
    assert config.load(root).max_concurrent_runs == 2
    assert jobs.scheduler_config(tmp_path).max_concurrent_runs == 2


@pytest.mark.parametrize("limit", [None, 3])
def test_tick_respects_saved_limit(tmp_path, limit):
    from ai_crontab.tick import tick

    cfg = jobs.scheduler_config(tmp_path, max_concurrent_runs=limit)
    for i in range(4):
        jobs.create_task(cfg, f"Task {i}", "* * * * *", "Check.")
    now = config.utcnow() + timedelta(minutes=2)
    with core.open_store(cfg) as store:
        launched = tick(config.load(cfg.root), store, now=now, spawn=lambda *_: None)
        assert len(launched) == (limit or 1)
        assert len(list(store.due_tasks(now))) == 4 - len(launched)


@pytest.mark.anyio
async def test_agent_delete_by_id(tmp_path, schedule_client):
    from tobbyinbox.browser_mcp import TASK_TOOLS, app_call
    from tobbyinbox.scheduled_mcp import TOOLS

    assert TOOLS.keys() & TASK_TOOLS.keys() == {"results.delete", "notifications.delete"}

    async def call(tools, name, **args):
        return await app_call(name, args, tools, tmp_path, None, None)

    cfg = jobs.scheduler_config(tmp_path)
    task = jobs.create_task(cfg, "Check", "0 9 * * *", "Check notes.")
    now = config.utcnow()
    with core.open_store(cfg) as store:
        run_id = store.claim_run(task.id, now)
        note = core.notify(store, task.id, run_id, "Help", "Sign in.")
        sibling = core.notify(store, task.id, run_id, "Update", "Details")
    for name, args in [
        ("results.delete", {"run_id": run_id}),
        ("notifications.delete", {"notification_id": note}),
        ("notifications.delete", {}),
        ("results.delete", {}),
        ("notifications.delete", {"notification_id": True}),
        ("results.delete", {"run_id": ""}),
    ]:
        assert (await call(TOOLS, name, **args)).is_error
    with core.open_store(cfg) as store:
        store.finish_run(run_id, "failed", now, error="Timeout")
    transcript = cfg.transcript_path(task.id, run_id)
    transcript.parent.mkdir(parents=True, exist_ok=True)
    transcript.write_text("{}\n")
    jobs.get_run(cfg, run_id, mark_seen=True)
    other = jobs.create_task(cfg, "Other", "0 8 * * *", "Other work.")
    with core.open_store(cfg) as store:
        keep = store.claim_run(other.id, now)
        store.finish_run(keep, "ok", now, summary="Keep")
        alert = core.notify(store, other.id, keep, "Other alert", "Keep")

    async def check_tabs(result_present, note_present):
        for tab, target, retained_id, present in [
            ("results", run_id, keep, result_present),
            ("notifications", note, alert, note_present),
        ]:
            path = f"/schedule/{tab}"
            page = await schedule_client.get(path)
            assert page.status_code == 200
            assert (f"{path}/{target}/open" in page.text) == present
            assert f"{path}/{retained_id}/open" in page.text

    await check_tabs(True, True)
    reply = await call(TASK_TOOLS, "notifications.delete", notification_id=note)
    assert reply.structured_content == {"deleted": True, "id": note}
    assert jobs.get_notification(cfg, note) is None
    assert jobs.result_seen(cfg, run_id)
    await check_tabs(True, False)
    reply = await call(TOOLS, "results.delete", run_id=run_id)
    assert reply.structured_content == {"deleted": True, "id": run_id}
    assert jobs.get_run(cfg, run_id) is None
    assert not transcript.exists() and not jobs.result_seen(cfg, run_id)
    retained = jobs.get_notification(cfg, sibling)
    assert retained.run_id is None and retained.is_unread and retained.body == "Details"
    assert jobs.get_task(cfg, task.id).schedule == task.schedule
    assert (await call(TOOLS, "notifications.delete", notification_id=note)).is_error
    assert (await call(TASK_TOOLS, "results.delete", run_id=run_id)).is_error
    await check_tabs(False, False)
    await check_tabs(False, False)  # Reload both lists.
    assert jobs.get_task(cfg, other.id).schedule == other.schedule
    assert jobs.get_notification(cfg, alert).run_id == keep
