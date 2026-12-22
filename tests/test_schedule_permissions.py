"""Sign-in permission saved with a scheduled prompt, and upgrade from stores without it."""

import asyncio
from contextlib import closing
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
from threading import Thread
import time

from ai_crontab import config, core
import httpx
import pytest

from tobbyinbox import scheduled_run as runner, scheduling as jobs
from tobbyinbox.app import app
from tobbyinbox.browser_mcp import TASK_TOOLS, app_call, scheduled_tool
from tobbyinbox.scheduled_mcp import TOOLS
from tobbyinbox.scripts import ScriptRegistry

SHOP = "https://shop.example"
ENTRY = {"name": "orders-import", "revision": 1, "browser.authenticated": ["orders"]}
SHOWN = {**ENTRY, "site": SHOP}


def save_import(registry, name="orders-import", *, aliases=("orders",), methods=("browser.run", "browser.authenticated"),
                origins=(SHOP,), operation="read"):
    dependencies = {}
    for alias, origin in zip(aliases, origins):
        script = f"{name}-{alias}"
        revision = registry.save(script, origin, operation, "Orders", {"type": "object"}, "", "async () => ({})")["revision"]
        dependencies[alias] = dict(name=script, revision=revision, origin=origin)
    return registry.save_application(
        name, source="async () => ({})", description="Import", sdk_version=1, dependencies=dependencies,
        permissions={method: list(aliases) for method in methods}, input_schema={}, output_schema={})


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def tasks(tmp_path, monkeypatch):
    monkeypatch.setenv("TOBBYINBOX_STATE_DIR", str(tmp_path))
    save_import(ScriptRegistry(tmp_path / "scripts.sqlite3"))
    return lambda tool, /, **args: scheduled_tool("tasks." + tool, args, tmp_path, "0" * 64)


def rows(cfg):
    with closing(sqlite3.connect(cfg.root / "results.sqlite3")) as db:
        return {row[0] for row in db.execute("SELECT task_id FROM application_permissions")}


def test_permission_follows_the_task(tasks, tmp_path):
    cfg = jobs.scheduler_config(tmp_path)

    def allowed(task, name="orders-import", revision=1, aliases=("orders",)):
        return jobs.signed_in_allowed(cfg, task["task_id"], name, revision, list(aliases))

    plain = tasks("schedule", name="Plain", schedule="0 9 * * *", prompt="Review notes.")
    assert tasks("get", task_id=plain["id"])["applications"] == []
    created = tasks("schedule", name="Import", schedule="0 9 * * *", prompt="Import.", applications=[ENTRY])
    assert created["applications"] == [SHOWN]
    ref = {"task_id": created["id"]}
    assert allowed(ref) and not allowed({"task_id": plain["id"]})
    assert not allowed(ref, name="other") and not allowed(ref, revision=2)
    assert not allowed(ref, aliases=("orders", "other")) and not allowed(ref, aliases=())

    # Omitting the field keeps the list. A list replaces it.
    assert tasks("update", **ref, prompt="Import 2026.", name="Orders")["applications"] == [SHOWN]
    assert tasks("update", **ref, applications=[])["applications"] == []
    assert not allowed(ref)
    assert tasks("update", **ref, applications=[ENTRY])["applications"] == [SHOWN]

    # The owner can withdraw it during a run, but not edit anything else.
    with core.open_store(cfg) as store:
        run_id = store.claim_run(ref["task_id"], config.utcnow())
    with pytest.raises(ValueError, match="current run"):
        tasks("update", **ref, applications=[], prompt="Other.")
    assert allowed(ref)
    tasks("update", **ref, applications=[])
    assert not allowed(ref)
    with core.open_store(cfg) as store:
        store.finish_run(run_id, "ok", config.utcnow())

    # Deleting here removes the entry. ai-crontab's own delete is cleaned up on the next save.
    tasks("update", **ref, applications=[ENTRY])
    tasks("control", **ref, action="delete")
    assert rows(cfg) == set()
    orphan = tasks("schedule", name="Orphan", schedule="0 9 * * *", prompt="Import.", applications=[ENTRY])
    with core.open_store(cfg) as store:
        core.remove_task(store, cfg, orphan["id"])
    assert rows(cfg) == {orphan["id"]}
    tasks("update", task_id=plain["id"], applications=[ENTRY])
    assert rows(cfg) == {plain["id"]}


@pytest.mark.skipif(shutil.which("tabbraid") is None, reason="Install the browser extra.")
def test_switching_to_a_browser_script_removes_permission(tasks, tmp_path):
    ScriptRegistry(tmp_path / "scripts.sqlite3").save(
        "heading", "http://127.0.0.1", "read", "Heading", {"type": "object"}, "", "() => 1")
    script = {"script": "heading", "url": "http://127.0.0.1/"}
    task = tasks("schedule", name="Import", schedule="0 9 * * *", prompt="Import.", applications=[ENTRY])
    ref = {"task_id": task["id"]}
    with pytest.raises(ValueError, match="Only an agent prompt"):
        tasks("update", **ref, **script, applications=[ENTRY])
    assert tasks("get", **ref)["prompt"] == "Import." and tasks("get", **ref)["applications"] == [SHOWN]
    assert "applications" not in tasks("update", **ref, **script)
    assert rows(jobs.scheduler_config(tmp_path)) == set()
    with pytest.raises(ValueError, match="Only an agent prompt"):
        tasks("schedule", name="Script", schedule="0 9 * * *", **script, applications=[ENTRY])
    assert len(tasks("list")["tasks"]) == 1


def test_refused_permissions_save_nothing(tasks, tmp_path):
    registry = ScriptRegistry(tmp_path / "scripts.sqlite3")
    save_import(registry, "undeclared", methods=("browser.run",))
    save_import(registry, "writer", operation="write",
                methods=("browser.run", "browser.authenticated", "browser.send"))
    save_import(registry, "insecure", origins=("http://shop.example",))
    save_import(registry, "two-sites", aliases=("orders", "bank"), origins=(SHOP, "https://bank.example"))
    both = ["orders", "bank"]
    task = tasks("schedule", name="Keep", schedule="0 9 * * *", prompt="Import.", applications=[ENTRY])
    for bad in ({"name": "missing"}, {"revision": 2}, {"browser.authenticated": ["other"]},
                {"name": "undeclared"}, {"name": "writer"}, {"name": "insecure"},
                {"name": "two-sites", "browser.authenticated": both}):
        entries = [ENTRY, {**ENTRY, **bad}]
        with pytest.raises(ValueError):
            tasks("schedule", name="New", schedule="0 9 * * *", prompt="Import.", applications=entries)
        with pytest.raises(ValueError):
            tasks("update", task_id=task["id"], name="Renamed", applications=entries)
    assert [item["name"] for item in tasks("list")["tasks"]] == ["Keep"]
    assert tasks("get", task_id=task["id"])["applications"] == [SHOWN]
    # Separate entries may use different sites.
    two = [{**ENTRY, "name": "two-sites", "browser.authenticated": [alias]} for alias in both]
    assert [entry["site"] for entry in tasks("update", task_id=task["id"], applications=two)["applications"]] == [
        SHOP, "https://bank.example"]


@pytest.mark.anyio
async def test_only_chat_offers_the_permission(tasks, tmp_path):
    assert not TOOLS.keys() & {"tasks.schedule", "tasks.update"}
    task = {"name": "Import", "schedule": "0 9 * * *", "prompt": "Import."}
    for entry in ({"name": "orders-import", "browser.authenticated": ["orders"]},
                  {**ENTRY, "browser.authenticated": []}, {**ENTRY, "browser.send": ["orders"]}):
        reply = await app_call("tasks.schedule", {**task, "applications": [entry]}, TASK_TOOLS, tmp_path, None, None)
        assert reply.is_error
    reply = await app_call("tasks.schedule", {**task, "applications": [ENTRY]}, TASK_TOOLS, tmp_path, None, None)
    assert not reply.is_error and reply.structured_content["applications"] == [SHOWN]


@pytest.mark.anyio
async def test_edit_page_shows_and_keeps_the_permission(tasks, monkeypatch):
    monkeypatch.setenv("TOBBYINBOX_ACCESS_TOKEN", "test-token")
    task = tasks("schedule", name="Import", schedule="0 9 * * *", prompt="Import.", applications=[ENTRY])
    path = f"/schedule/tasks/{task['id']}"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver",
                                 auth=("tobbyinbox", "test-token")) as client:
        assert f"orders-import revision 1 · orders · {SHOP}" in (await client.get(path)).text
        assert "saved sign-in" not in (await client.get("/schedule/new")).text
        saved = await client.post(path, headers={"Origin": "http://testserver"},
                                  data={"name": "Import", "schedule": "0 8 * * *", "prompt": "Import all."})
        assert saved.status_code == 303
    detail = tasks("get", task_id=task["id"])
    assert detail["prompt"] == "Import all." and detail["applications"] == [SHOWN]


@pytest.mark.anyio
async def test_edit_page_shows_declared_permissions(tasks, tmp_path, monkeypatch):
    monkeypatch.setenv("TOBBYINBOX_ACCESS_TOKEN", "test-token")
    # Saving a script task only checks that the browser command exists.
    monkeypatch.setenv("TOBBYINBOX_TABBRAID", sys.executable)
    registry = ScriptRegistry(tmp_path / "scripts.sqlite3")
    registry.save_application(
        "books", source="async () => ({})", description="Import", sdk_version=1,
        dependencies=registry.get_application("orders-import")["dependencies"],
        permissions={"browser.run": ["orders"], "browser.authenticated": ["orders"], "db.batch": True,
                     "db.query": False, "library.write": ["notes/a.md", "notes/b.md"]},
        input_schema={}, output_schema={})
    prompt = dict(schedule="0 9 * * *", prompt="Import.")
    books = tasks("schedule", name="Books", applications=[{**ENTRY, "name": "books"}], **prompt)
    plain = tasks("schedule", name="Plain", **prompt)
    script = tasks("schedule", name="Script", schedule="0 9 * * *", script="orders-import-orders",
                   url=SHOP + "/", arguments={})
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver",
                                 auth=("tobbyinbox", "test-token")) as client:
        async def page(task):
            reply = await client.get(f"/schedule/tasks/{task['id']}")
            assert reply.status_code == 200
            return reply.text

        shown = await page(books)
        for line in ("browser.authenticated: orders", "browser.run: orders", "db.batch",
                     "library.write: notes/a.md, notes/b.md"):
            assert f"<li>{line}</li>" in shown
        assert "db.query" not in shown and "None." not in shown
        empty = await page(plain)
        assert "saved sign-in" in empty and "None." in empty
        assert "saved sign-in" not in await page(script)

        with closing(sqlite3.connect(tmp_path / "scripts.sqlite3")) as db, db:
            for table in ("application_grants", "application_schemas", "applications"):
                db.execute(f"DELETE FROM {table} WHERE name = 'books'")
        missing = await page(books)
        assert "Declared permissions unavailable." in missing


def previous_release(state, site):
    """Load the stores written by source b84a422: three schedules, two results and one read marker."""
    source = Path(__file__).parent / "fixtures" / "schedules-b84a422"
    (state / "scheduler" / "work").mkdir(parents=True)
    for name, target in (("state.sql", "scheduler/state.db"), ("results.sql", "scheduler/results.sqlite3"),
                         ("scripts.sql", "scripts.sqlite3")):
        text = (source / name).read_text()
        for mark, value in {"@STATE@": state, "@SITE@": site, "@BIN@": Path(sys.executable).parent}.items():
            text = text.replace(mark, str(value))
        with closing(sqlite3.connect(state / target)) as db:
            db.executescript(text)
    return jobs.scheduler_config(state)


def test_upgrade_keeps_schedules_and_read_markers(tmp_path, monkeypatch):
    monkeypatch.setenv("TOBBYINBOX_STATE_DIR", str(tmp_path))
    cfg = previous_release(tmp_path, "http://127.0.0.1:8099")

    def dump():
        with closing(sqlite3.connect(cfg.root / "results.sqlite3")) as db:
            return list(db.iterdump())

    old = dump()
    tasks = {task.name: task for task in jobs.list_tasks(cfg)}
    assert set(tasks) == {"Prompt", "Script", "Application"}

    def call(tool, /, **args):
        return scheduled_tool("tasks." + tool, args, tmp_path, "0" * 64)

    ref = {"task_id": tasks["Prompt"].id}
    assert call("get", **ref)["applications"] == []
    assert not jobs.signed_in_allowed(cfg, ref["task_id"], "orders-import", 1, ["orders"])
    seen = jobs.inbox_state(cfg)[1]
    assert len(seen) == 1 and dump() == old

    # A failed table creation changes neither file, and a retry succeeds.
    class Failing(sqlite3.Connection):
        def execute(self, sql, *args):
            if "INSERT INTO application_permissions" in sql:
                raise sqlite3.OperationalError("disk full")
            return super().execute(sql, *args)

    with monkeypatch.context() as patch:
        patch.setattr(jobs.sqlite3, "connect", partial(sqlite3.connect, factory=Failing))
        with pytest.raises(sqlite3.OperationalError):
            call("update", **ref, name="Renamed", applications=[ENTRY])
    assert dump() == old and jobs.get_task(cfg, ref["task_id"]) == tasks["Prompt"]
    call("update", **ref, applications=[ENTRY])
    for _ in range(2):
        assert call("get", **ref)["applications"] == [SHOWN]
        assert jobs.inbox_state(cfg)[1] == seen
    assert {task.name: task.prompt for task in jobs.list_tasks(cfg)} == {
        name: task.prompt for name, task in tasks.items()}


@pytest.mark.anyio
@pytest.mark.skipif(shutil.which("tabbraid") is None, reason="Install the browser extra.")
async def test_upgraded_schedules_still_run(tmp_path, monkeypatch):
    monkeypatch.setenv("TOBBYINBOX_STATE_DIR", str(tmp_path))
    agent = tmp_path / "claude"
    agent.write_text(f"#!{sys.executable}\nimport sys\nfrom tobbyinbox.scheduled_run import output\n"
                     "sys.stdin.readline()\noutput('Prompt ran.')\n")
    agent.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    pages = tmp_path / "pages"
    pages.mkdir()
    (pages / "index.html").write_text("<!doctype html><h1>Script ran.</h1>")
    with ThreadingHTTPServer(("127.0.0.1", 0), partial(SimpleHTTPRequestHandler, directory=pages)) as server:
        Thread(target=server.serve_forever, daemon=True).start()
        try:
            cfg = previous_release(tmp_path, f"http://127.0.0.1:{server.server_port}")
            tasks = {task.name: task for task in jobs.list_tasks(cfg)}
            for name in ("Prompt", "Script"):
                run_id = await asyncio.to_thread(jobs.run_now, cfg, tasks[name].id)
                until = time.monotonic() + 40
                while (run := jobs.get_run(cfg, run_id)).state == "active":
                    assert time.monotonic() < until
                    await asyncio.sleep(0.1)
                assert run.state == "ok", run.error
                assert f"{name} ran." in jobs.result_text(cfg, run)
        finally:
            server.shutdown()

    class Runtime:
        def __init__(self, command):
            pass

        async def run(self, sdk, source, args, *, services, requested):
            return args

        async def aclose(self):
            pass

    monkeypatch.setattr(runner, "ApplicationRuntime", Runtime)
    job = json.loads(tasks["Application"].prompt.removeprefix(jobs.APPLICATION_JOB_PREFIX))
    reply = await runner.application_result(tmp_path, jobs.ApplicationJob(**job))
    assert reply["status"] == "success" and reply["summary"] == {"n": 3}
