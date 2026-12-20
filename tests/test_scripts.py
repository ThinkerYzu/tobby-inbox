from contextlib import closing
import json
import sqlite3

import pytest
from mcp import types

from tobbyinbox.scripts import ScriptError, ScriptRegistry, run_script

ORIGIN = "https://mail.example.test"
SOURCE = "(args) => ({message: args.message})"
INPUTS = {
    "type": "object",
    "properties": {"message": {"type": "string"}},
    "required": ["message"],
    "additionalProperties": False,
}


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def registry(tmp_path):
    return ScriptRegistry(tmp_path / "scripts.sqlite3")


def save(registry, source=SOURCE, origin=ORIGIN):
    return registry.save(
        name="read-inbox",
        origin=origin,
        operation="read",
        description="Read the current inbox.",
        input_schema=INPUTS,
        output_description="Object containing message text.",
        source=source,
    )


def test_scripts_persist_distinct_revisions(registry):
    assert save(registry)["revision"] == 1
    assert save(registry, "() => ({})")["revision"] == 2

    reopened = ScriptRegistry(registry.path)
    assert reopened.get("read-inbox", 1)["source"] == SOURCE
    assert reopened.get("read-inbox")["source"] == "() => ({})"
    latest, = reopened.list(ORIGIN)
    assert latest["revision"] == 2
    assert "source" not in latest
    assert reopened.list("https://another.example.test") == []
    with pytest.raises(ScriptError, match="another service"):
        save(reopened, origin="https://another.example.test")


class Browser:
    def __init__(self, url=ORIGIN, failure=None):
        self.url = url
        self.failure = failure
        self.evaluation = None

    async def call_tool(self, name, args):
        if name == "page.info":
            assert args == {"runtime_id": "tab"}
            return types.CallToolResult(content=[], structured_content={"frames": [
                {"frame_id": "main", "document_id": "main-document", "url": ORIGIN, "ready": True},
                {"frame_id": "child", "document_id": "child-document", "url": self.url, "ready": True},
            ]})
        assert name == "page.evaluate"
        self.evaluation = args
        if self.failure:
            return self.failure
        return types.CallToolResult(content=[], structured_content={"value": args["args"]})


@pytest.mark.anyio
async def test_run_targets_current_frame_and_passes_arguments_as_json(registry):
    save(registry)
    browser = Browser()
    args = {"message": '"hello"\nbackslash: \\'}

    answer = await run_script(browser, registry.get("read-inbox"), "tab", "read-1", args, "child")

    assert answer.structured_content == {"value": args}
    assert browser.evaluation == {
        "runtime_id": "tab",
        "frame_id": "child",
        "document_id": "child-document",
        "operation_id": "read-1",
        "script": SOURCE,
        "args": args,
    }


@pytest.mark.anyio
@pytest.mark.parametrize(("url", "document_id", "error"), [
    ("https://other.example.test", None, "outside"),
    (ORIGIN, "old-document", "document changed"),
])
async def test_run_rejects_wrong_origin_or_document(registry, url, document_id, error):
    save(registry)
    browser = Browser(url=url)

    with pytest.raises(ScriptError, match=error):
        await run_script(browser, registry.get("read-inbox"), "tab", "read-1",
                         {"message": "hi"}, "child", document_id)

    assert browser.evaluation is None


@pytest.mark.anyio
async def test_run_reports_malformed_inputs_and_tab_failure(registry):
    save(registry)
    failure = types.CallToolResult(
        content=[], structured_content={"error": {"code": "stale_document"}}, is_error=True,
    )
    browser = Browser(failure=failure)
    script = registry.get("read-inbox")

    with pytest.raises(ScriptError, match="Invalid script inputs"):
        await run_script(browser, script, "tab", "read-1", {"message": 4})
    assert browser.evaluation is None

    assert await run_script(browser, script, "tab", "read-2", {"message": "hi"}) == failure


@pytest.mark.anyio
async def test_application_upgrade(tmp_path):
    path = tmp_path / "scripts.sqlite3"
    definition = dict(description="old", operation="read", source=SOURCE,
                      input_schema=INPUTS, output_description="Message")
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("""CREATE TABLE scripts (name TEXT NOT NULL, revision INTEGER NOT NULL,
                    origin TEXT NOT NULL, definition TEXT NOT NULL, PRIMARY KEY(name, revision))""")
        db.execute("INSERT INTO scripts VALUES ('inbox', 1, ?, ?)", (ORIGIN, json.dumps(definition)))
        db.execute("CREATE INDEX application_runs ON scripts(origin)")
    with pytest.raises(sqlite3.OperationalError):
        ScriptRegistry(path)
    with closing(sqlite3.connect(path)) as db:
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='applications'").fetchone()
        assert db.execute("SELECT definition FROM scripts").fetchone() == (json.dumps(definition),)
        db.execute("DROP INDEX application_runs")

    registry = ScriptRegistry(path)
    fields = dict(source=SOURCE, description="Import", sdk_version=1,
                  dependencies={"read": dict(name="inbox", revision=1, origin=ORIGIN)},
                  permissions={"browser": ["read"]}, input_schema=INPUTS, output_schema=INPUTS)
    pin = registry.save_application("inbox", **fields)
    assert pin == dict(name="inbox", revision=1)
    with pytest.raises(ScriptError):
        registry.save_application("inbox", **dict(fields, output_schema={"type": "bad"}))
    registry.save_application("inbox", **dict(fields, source="() => ({})", permissions={}))
    run = dict(duration_ms=10, status="failed", operation_counts={"db.batch": 2},
               acknowledged_writes={"db.batch": 1})
    registry.record_application_run("r", **pin, **run)
    with pytest.raises(sqlite3.IntegrityError):
        registry.record_application_run("other", "inbox", 3, **run)

    reopened = ScriptRegistry(path)
    assert reopened.get_application(**pin) == {**fields, **pin}
    assert reopened.get_application("inbox")["permissions"] == {}
    assert reopened.list_applications() == [
        dict(name="inbox", revision=2, description="Import", sdk_version=1)]
    history = reopened.get_application_run("r")
    assert history.pop("recorded_at")
    assert history == dict(run_id="r", **pin, **run)
    assert len(reopened.list()) == 1
    old = reopened.get("inbox", 1)
    assert old == dict(origin=ORIGIN, **pin, **definition)
    browser = Browser()
    await run_script(browser, old, "tab", "read-1", {"message": "hello"}, "child")
    assert browser.evaluation["script"] == SOURCE
