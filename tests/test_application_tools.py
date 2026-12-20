import asyncio

from tobbyinbox.application_runtime import RuntimeFailure
from tobbyinbox.browser_mcp import APPLICATION_TOOLS, app_call
from tobbyinbox.scheduled_mcp import TOOLS
from tobbyinbox.scripts import ScriptRegistry


class FixtureRuntime:
    async def run(self, sdk, source, args, *, services, requested):
        if args["mode"] == "fixture":
            assert "db.batch" not in services and "library.write" not in services
        rows = await services["db.query"].invoke(
            dict(sql="SELECT ? AS value", bindings=["private-row"]))
        assert rows["rows"] == [["private-row"]]
        if args["mode"] == "failure":
            await services["db.batch"].invoke(dict(sql="CREATE TABLE test(id INTEGER)", rows=[[]]))
            raise RuntimeFailure("script_error") from ValueError("private-error")
        if args["mode"] == "large":
            return {"count": "private-row" * 2000}
        if args["mode"] == "wrong":
            return {"count": "private-row"}
        return {"count": 1 if source.endswith("1") else 2}


def test_agent_tools(tmp_path):
    registry = ScriptRegistry(tmp_path / "scripts.sqlite3")

    def call(action, **args):
        name = "applications." + action
        assert name in TOOLS
        reply = asyncio.run(app_call(name, args, APPLICATION_TOOLS, tmp_path, registry,
                                     None, runtime=FixtureRuntime()))
        if action != "inspect":
            assert "private-" not in reply.model_dump_json()
        return reply.structured_content

    grants = {"db.query": True, "db.batch": True, "library.write": ["test.md"]}
    app = dict(source="async () => 1 // private-source1", sdk_version=1, dependencies={},
               permissions=grants, input_schema={"required": ["mode"]},
               output_schema={"properties": {"count": {"type": "integer"}}})
    assert call("validate", application=app, arguments={"mode": "fixture"},
                grants=grants)["summary"] == {"count": 1}
    for revision in (1, 2):
        app["source"] = f"async () => {revision} // private-source{revision}"
        assert call("save", name="report", description="Report", **app)["revision"] == revision
    assert call("list")["applications"][0]["revision"] == 2
    assert call("inspect", name="report", revision=1)["source"].endswith("1")
    assert "error" in call("run", name="report", grants=grants, arguments={})
    pin = dict(name="report", revision=1, grants=grants)
    assert "error" in call("run", **pin, arguments={})
    for mode, status in [("run", "success"), ("wrong", "invalid_output"),
                         ("large", "limit_exceeded"), ("failure", "script_error")]:
        reply = call("run", **pin, arguments={"mode": mode, "secret": "private-arg"})
        assert reply["status"] == status
        history = registry.get_application_run(reply["run_id"])
        assert history["revision"] == 1 and history["status"] == status
        assert "private-" not in str(history)
        if mode == "run":
            assert reply["summary"] == {"count": 1}
        else:
            assert "summary" not in reply
        if mode == "failure":
            assert reply["acknowledged_writes"] == {"db.batch": 1}
