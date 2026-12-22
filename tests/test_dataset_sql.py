import asyncio
import json
import os
from pathlib import Path
import shutil
import sys
import time

from mcp import Client, StdioServerParameters
import pytest

from tobbyinbox import scheduling as jobs
from tobbyinbox.browser_mcp import DATABASE_TOOLS, database_tool


def write(state, *statements):
    return database_tool("database.execute", {"statements": [
        {"sql": item} if isinstance(item, str) else item for item in statements
    ]}, state)


def query(state, sql):
    return database_tool("database.query", {"sql": sql}, state)["rows"]


def test_schema_bound_values_transactions_and_deletion(tmp_path):
    value = "owner's price; DROP TABLE prices"
    write(tmp_path, "CREATE TABLE prices(item TEXT UNIQUE, amount REAL)",
          {"sql": "INSERT INTO prices VALUES (?, ?)", "params": [value, 12.5]})
    schema = database_tool("database.schema", {"table": "prices"}, tmp_path)
    assert schema["rows"][0][:3] == ["table", "prices", "prices"]
    with pytest.raises(ValueError):
        write(tmp_path, "CREATE TABLE extra(x)", "DELETE FROM prices", "INSERT INTO missing VALUES(1)")
    assert database_tool("database.schema", {}, tmp_path) == schema
    assert query(tmp_path, "SELECT * FROM prices") == [[value, 12.5]]
    write(tmp_path, "UPDATE prices SET amount=11", "ALTER TABLE prices ADD COLUMN source TEXT")
    assert query(tmp_path, "SELECT avg(amount) FROM prices") == [[11]]
    write(tmp_path, "DELETE FROM prices")
    assert query(tmp_path, "SELECT * FROM prices") == []
    write(tmp_path, "DROP TABLE prices")
    assert database_tool("database.schema", {}, tmp_path)["rows"] == []


def test_isolation_and_limits(tmp_path):
    other = tmp_path / "todos.sqlite3"
    other.write_bytes(b"private")
    copy = tmp_path / "export.db"
    write(tmp_path, "CREATE TABLE notes(body)")
    for sql in (
        f"ATTACH DATABASE '{other}' AS other", f"VACUUM INTO '{copy}'",
        "PRAGMA writable_schema=ON", "COMMIT", "SAVEPOINT mine",
        "CREATE VIRTUAL TABLE malicious USING fts5(content)",
        "CREATE TEMP TABLE other(x)", "SELECT 1; DROP TABLE notes",
        "INSERT INTO notes VALUES(load_extension('unknown'))",
    ):
        with pytest.raises(ValueError):
            write(tmp_path, sql)
    for sql in (
        "DROP TABLE notes", "INSERT INTO notes VALUES('test') RETURNING body",
        "PRAGMA database_list", "SELECT load_extension('unknown')",
        f"SELECT readfile('{other}')", f"SELECT writefile('{copy}', 'bad')",
        "SELECT * FROM other.notes", "SELECT hex(zeroblob(40000))",
        "WITH RECURSIVE n(x) AS (VALUES(1) UNION ALL SELECT x+1 FROM n) SELECT * FROM n",
    ):
        with pytest.raises(ValueError):
            query(tmp_path, sql)
    assert other.read_bytes() == b"private"
    assert not copy.exists()
    assert query(tmp_path, "SELECT * FROM notes") == []


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
@pytest.mark.skipif(shutil.which("tabbraid") is None, reason="Install the browser extra.")
async def test_scheduled_write_then_two_chat_sessions(tmp_path, monkeypatch):
    # Use the actual scheduler and worker with a deterministic stand-in for the model.
    agent = tmp_path / "claude"
    agent.write_text(f"#!{sys.executable}\n" + """
import asyncio, json, sys
from mcp import Client, StdioServerParameters
from tobbyinbox.scheduled_run import output

async def record():
    sys.stdin.readline()
    servers = json.loads(sys.argv[sys.argv.index("--mcp-config")+1])["mcpServers"]
    assert set(servers) == {"ai_crontab", "datasets", "tobbyinbox"}
    assert "--append-system-prompt" in sys.argv
    async with Client(StdioServerParameters(**servers["tobbyinbox"]), mode="2026-07-28") as client:
        names = {t.name for t in (await client.list_tools()).tools}
        assert {"runtime.open", "library.open", "scripts.run", "todos.link", "guides.get"} <= names
        assert not names.intersection({"tasks.control", "browser.share", "database.execute"})
        profile = await client.call_tool("library.open", {"path": "personal-information/user-profile.md"})
        assert not profile.is_error
        assert not (await client.call_tool("todos.create", {"title": "Review prices"})).is_error
    async with Client(StdioServerParameters(**servers["datasets"]), mode="2026-07-28") as client:
        assert {t.name for t in (await client.list_tools()).tools} == {
            "database.schema", "database.query", "database.execute"}
        result = await client.call_tool("database.execute", {"statements": [
            {"sql": "CREATE TABLE sample(price INTEGER)"},
            {"sql": "INSERT INTO sample VALUES (10),(20)"}]})
        assert not result.is_error, result
    output("Recorded prices.")

asyncio.run(record())
""")
    agent.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    cfg = jobs.scheduler_config(tmp_path)
    task = jobs.create_task(cfg, "Record", "0 9 * * *", "Record prices.")
    run_id = jobs.run_now(cfg, task.id)
    until = time.monotonic() + 30
    while (run := jobs.get_run(cfg, run_id)).state == "active":
        assert time.monotonic() < until
        await asyncio.sleep(0.1)
    assert run.state == "ok", run.error
    for profile, sql, expected in [
        ("first", "SELECT avg(price) FROM sample", 15),
        ("second", "SELECT sum(price) FROM sample", 30),
    ]:
        server = StdioServerParameters(command=sys.executable, args=[
            "-m", "tobbyinbox.browser_mcp", "--tabbraid", "tabbraid",
            "--profile", str(tmp_path / profile), "--database", str(tmp_path / "scripts.sqlite3"),
        ])
        async with Client(server, mode="2026-07-28", read_timeout_seconds=15) as client:
            assert set(DATABASE_TOOLS) <= {t.name for t in (await client.list_tools()).tools}
            todos = await client.call_tool("todos.list", {})
            assert todos.structured_content["todos"][0]["title"] == "Review prices"
            result = await client.call_tool("database.query", {"sql": sql})
            assert result.structured_content["rows"] == [[expected]]
            assert (await client.call_tool("database.query", {"sql": "DELETE FROM sample"})).is_error


def test_worker_limit_leaves_database_usable(tmp_path):
    with pytest.raises(ValueError, match="timed out|resource limit"):
        query(tmp_path, "WITH RECURSIVE n(x) AS (VALUES(1) UNION ALL SELECT x+1 FROM n) SELECT max(x) FROM n")
    assert query(tmp_path, "SELECT 42") == [[42]]


@pytest.mark.anyio
async def test_opencode_schedule_configuration(tmp_path, monkeypatch):
    from tobbyinbox import scheduled_run

    async def start(config, *, tag):
        settings = json.loads((Path(config.cwd) / "opencode.json").read_text())
        assert settings["permission"] == {"*": "deny", "ai_crontab_*": "allow", "datasets_*": "allow", "tobbyinbox_*": "allow"}
        assert "unattended" in (Path(config.cwd) / "AGENTS.md").read_text()
        servers = settings["mcp"]["servers"]
        assert servers["tobbyinbox"]["command"][2:4] == ["tobbyinbox.scheduled_mcp", str(tmp_path)]
        assert servers["tobbyinbox"]["command"][-2:] == ["--task-id", "t_1"]
        assert servers["datasets"]["command"] == [
            sys.executable, "-m", "tobbyinbox.database_mcp", str(tmp_path),
        ]
        assert set(servers) == {"ai_crontab", "datasets", "tobbyinbox"}
        raise RuntimeError("Checked configuration")

    monkeypatch.setattr(scheduled_run.AgentProxy, "start", start)
    with pytest.raises(RuntimeError, match="Checked configuration"):
        await scheduled_run.opencode_result({
            "command": "ai-crontab", "args": ["mcp"],
            "env": {"AI_CRONTAB_ROOT": str(tmp_path / "scheduler"), "AI_CRONTAB_TASK_ID": "t_1"},
        }, "Record prices.")
