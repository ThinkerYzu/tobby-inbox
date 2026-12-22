"""Run against staged wheels with TABBRAID_CANDIDATE and TABBRAID_OLD."""
import io
import json
import os
import socket
import sys
import tempfile
from contextlib import aclosing

import pytest

from tobbyinbox import scheduling as jobs, scheduled_run as runner
from tobbyinbox.application_runtime import ApplicationRuntime, RuntimeFailure
from tobbyinbox.application_services import database_tool, library_call
from tobbyinbox.browser_mcp import APPLICATION_TOOLS, app_call
from tobbyinbox.scripts import ScriptRegistry

candidate = os.getenv("TABBRAID_CANDIDATE")
old = os.getenv("TABBRAID_OLD")
report = "personal-information/invoices.md"
protected = "personal-information/MAINTENANCE.md"
grants = {"db.batch": True, "library.write": [report, protected]}
source = """async ({rows, path}, api) => {
  await api.db.batch("INSERT OR REPLACE INTO invoices VALUES (?, ?)", rows);
  await api.library.write(path, rows.map(row => row.join(": ")).join("\\n"));
  return {count: rows.length};
}"""


@pytest.fixture
def anyio_backend():
    return "asyncio"


def prepare(state):
    registry = ScriptRegistry(state / "scripts.sqlite3")
    database_tool("database.execute", {"statements": [
        dict(sql="CREATE TABLE invoices(id TEXT PRIMARY KEY, amount INTEGER)", params=[])
    ]}, state)
    registry.save_application("importer", description="Invoices", permissions=grants,
                              dependencies={}, sdk_version=1, input_schema={},
                              output_schema={}, source=source)
    return registry


def invoices(state):
    return database_tool("database.query", dict(
        sql="SELECT * FROM invoices ORDER BY id", params=[]), state)["rows"]


@pytest.mark.skipif(not candidate, reason="candidate required")
@pytest.mark.anyio
async def test_transfer(tmp_path):
    registry = prepare(tmp_path)
    rows = [["private-A", 13], ["private-B", 27]]
    async with aclosing(ApplicationRuntime((candidate,))) as runtime:
        for path in (report, report, protected):
            if path == protected:
                rows.append(["private-C", 42])
            args = dict(name="importer", revision=1, grants=grants,
                        arguments=dict(rows=rows, path=path))
            reply = await app_call("applications.run", args, APPLICATION_TOOLS,
                                   tmp_path, registry, None, runtime=runtime)
            result = reply.structured_content
            assert "private-" not in reply.model_dump_json()
            assert "private-" not in str(registry.get_application_run(result["run_id"]))
            if path == report:
                assert result["summary"] == {"count": 2}, result
            else:
                assert result["status"] != "success" and "summary" not in result
                assert result["acknowledged_writes"] == {"db.batch": 1}
            assert invoices(tmp_path) == rows
            assert library_call(tmp_path, report).strip() == "private-A: 13\nprivate-B: 27"


@pytest.mark.skipif(not candidate, reason="candidate required")
def test_schedule(tmp_path, monkeypatch, capsys):
    cfg = jobs.scheduler_config(tmp_path)
    registry = prepare(tmp_path)
    prompt = jobs.application_prompt(cfg, "importer", grants=grants,
                                     arguments=dict(rows=[["A", 5]], path=report))
    task = jobs.create_task(cfg, "Import", "0 9 * * *", prompt)
    monkeypatch.setenv("TOBBYINBOX_TABBRAID", candidate)
    monkeypatch.setattr(runner, "flatpak_backend", lambda *_: pytest.fail("model"))
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    monkeypatch.setattr(runner, "scheduler_mcp", lambda _: {"env": dict(
        AI_CRONTAB_ROOT=str(cfg.root), AI_CRONTAB_TASK_ID=task.id, AI_CRONTAB_RUN_ID="run")})
    for status in ("success", "denied"):
        assert runner.main() == 0
        result = json.loads(json.loads(capsys.readouterr().out.splitlines()[-1])["result"])
        assert registry.get_application_run(result["run_id"])["status"] == status, result
        assert invoices(tmp_path) == [["A", 5]]
        if status == "success":
            jobs.revoke_application_grant(cfg, task.id, "db.batch")
        else:
            assert result["operation_counts"] == {}


@pytest.mark.skipif(not old, reason="legacy wheel required")
@pytest.mark.anyio
async def test_old():
    async with aclosing(ApplicationRuntime((old,))) as runtime:
        with pytest.raises(RuntimeFailure, match="unavailable"):
            await runtime.run("", "async () => 42", {})


@pytest.mark.skipif(not candidate, reason="candidate required")
@pytest.mark.anyio
async def test_pinned_browser_import(tmp_path):
    from types import SimpleNamespace

    from tobbyinbox.application_services import BrowserSession
    from tobbyinbox.application_tools import application_call

    origin = "https://billing.example.test"
    registry = prepare(tmp_path)
    for script in ("() => window.invoices", "() => []"):
        registry.save("extract", origin, "read", "Invoices", {"type": "object"}, "", script)

    class Page:
        async def call_tool(self, name, params):
            if name == "page.info":
                data = dict(frames=[dict(frame_id="main", ready=True, url=origin,
                                         document_id="doc")])
            else:
                assert params["script"] == "() => window.invoices"
                data = dict(value=[["private-A", 13], ["private-B", 27]])
            return SimpleNamespace(is_error=False, structured_content=data)

    browser = BrowserSession(Page(), "session", "doc", frozenset([origin]), lambda *_: True)
    permissions = grants | {"browser.run": ["invoices"]}
    dependency = dict(name="extract", revision=1, origin=origin,
                      output_schema={"type": "array", "items": {"type": "array"}})
    program = source.replace("{rows, path}", "{path}").replace(
        "await api.db", 'const rows = await api.browser.run("invoices", {}); await api.db')
    registry.save_application("billing", description="Invoices", permissions=permissions,
                              dependencies={"invoices": dependency}, sdk_version=1,
                              input_schema={}, output_schema={}, source=program)
    args = dict(name="billing", revision=1, grants=permissions, arguments={"path": report})
    async with aclosing(ApplicationRuntime((candidate,))) as runtime:
        for _ in range(2):
            result = await application_call("applications.run", args, tmp_path, registry,
                                            runtime, browser=browser)
            assert result.get("summary") == {"count": 2}, result
            assert "private-" not in str(result)
            assert invoices(tmp_path) == [["private-A", 13], ["private-B", 27]]
            assert library_call(tmp_path, report).strip() == "private-A: 13\nprivate-B: 27"


@pytest.mark.skipif(not candidate or not os.getenv("LIVE_BROWSER"), reason="live HTTPS opt-in")
@pytest.mark.anyio
async def test_live_browser(tmp_path, monkeypatch, request):
    from tobbyinbox.application_tools import application_call

    monkeypatch.setenv("TOBBYINBOX_TABBRAID", candidate)
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    denied = socket.socket()
    request.addfinalizer(denied.close)
    denied.bind(("127.0.0.1", 0))
    denied.listen()
    denied.setblocking(False)
    port = denied.getsockname()[1]
    origin = "https://example.com"
    registry = prepare(tmp_path)
    registry.save("title", origin, "read", "Title", {"type": "object"}, "",
                  f"""async () => {{
                      try {{ await fetch("https://127.0.0.1:{port}/"); }}
                      catch (e) {{ return document.title; }}
                      return "unexpected contact";
                  }}""")
    permissions = {"browser.run": ["page"]}
    registry.save_application("live", description="Title", permissions=permissions,
        dependencies={"page": dict(name="title", revision=1, origin=origin)},
        sdk_version=1, input_schema={}, output_schema={},
        source='async (_, api) => await api.browser.run("page", {})')
    args = dict(name="live", revision=1, arguments={}, grants=permissions)
    async with aclosing(ApplicationRuntime((candidate,))) as runtime:
        result = await application_call("applications.run", args, tmp_path, registry, runtime)
        assert result.get("summary") == "Example Domain", result
    if old:
        async with aclosing(ApplicationRuntime((old,))) as runtime:
            refused = await application_call("applications.run", args, tmp_path, registry, runtime)
            assert refused["status"] == "browser_policy_unavailable"
            assert refused["operation_counts"] == {}
    prompt = jobs.application_prompt(jobs.scheduler_config(tmp_path), **args, profile="a" * 64)
    job = jobs.ApplicationJob(**json.loads(prompt.removeprefix(jobs.APPLICATION_JOB_PREFIX)))
    result = await runner.application_result(tmp_path, job)
    assert result.get("summary") == "Example Domain", result
    with pytest.raises(BlockingIOError):
        denied.accept()
    assert not list(tmp_path.glob("tobby-app-*"))
    with runner._lease(tmp_path / "profiles" / job.profile / ".viewer.lock",
                       runner.fcntl.LOCK_EX, "busy"):
        pass


@pytest.mark.anyio
async def test_browser_alias_diagnostics(tmp_path):
    from types import SimpleNamespace
    from tobbyinbox.application_tools import application_call

    registry = ScriptRegistry(tmp_path / "scripts.sqlite3")
    origin = "https://example.com"
    registry.save("year", origin, "read", "Year", {"type": "object"}, "", "async () => 1")
    pin = dict(name="year", revision=1, origin=origin)
    app = dict(name="refresh", description="Refresh", dependencies={"orders": pin},
               source="async () => 1", sdk_version=1, input_schema={}, output_schema={},
               permissions={"browser.run": [origin]})
    runtime = SimpleNamespace(command=["missing-af3-tabbraid"])

    async def call(method, args):
        return await application_call("applications." + method, args, tmp_path, registry, runtime)

    assert "aliases" in (await call("save", app))["error"]
    grants = {"browser.run": ["orders"], "browser.send": ["orders"]}
    app["permissions"] = grants
    saved = await call("save", app)
    args = dict(**saved, arguments={}, grants={**grants, "browser.send": [origin]})
    assert "browser.send" in (await call("run", args))["error"]
    args["grants"] = grants
    result = await call("run", args)
    assert result["status"] == "browser_policy_unavailable"
    assert "https-origins-v1" in result["action"]
    assert result["operation_counts"] == {}
