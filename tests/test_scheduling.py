import asyncio
from datetime import timedelta
import json
import os
from functools import partial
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
                competing_id = jobs.control_task(cfg, task["id"], "run")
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
