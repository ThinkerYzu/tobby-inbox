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


def test_signed_in_import(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from tobbyinbox.application_services import check_import

    origin = "https://www.amazon.com"
    registry = ScriptRegistry(tmp_path / "scripts.sqlite3")
    registry.save("orders", origin, "read", "Orders", {"type": "object"}, "", "async () => ({})")
    grants = {key: ["orders"] for key in ("browser.run", "browser.authenticated", "browser.send")}
    grants["db.batch"] = True
    pin = dict(name="orders", revision=1, origin=origin)
    registry.save_application("importer", description="Import", permissions=grants,
                              dependencies={"orders": pin}, sdk_version=1,
                              input_schema={}, output_schema={}, source="async () => ({})")
    args = dict(name="importer", revision=1, grants=grants, arguments={})
    query = dict(year=2026, start_index=0)

    class Page:
        url = origin
        value = {}
        changed = False

        async def call_tool(self, method, params):
            assert params["runtime_id"] == "owned"
            if method == "page.info":
                data = dict(frames=[dict(frame_id="main", ready=True, url=self.url,
                                         document_id="new" if self.changed else "doc")])
            else:
                assert method == "page.evaluate" and params["document_id"] == "doc"
                data = dict(value=self.value)
            return SimpleNamespace(is_error=False, structured_content=data)

    page = Page()

    from contextlib import asynccontextmanager
    from tobbyinbox import application_browser as ab
    closed = []

    async def release():
        closed.append(True)

    page.aclose = release

    async def probe(command, policy):
        assert policy == '["https://www.amazon.com"]'

    @asynccontextmanager
    async def streams(server, **kwargs):
        assert closed.pop()
        assert server.args == ["--mcp-stdio", "--browser-origins", '["https://www.amazon.com"]',
                               "--profile", str(tmp_path)]
        yield ()

    class Restricted:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def initialize(self):
            pass

        async def call_tool(self, method, params):
            if method == "runtime.open":
                assert params["url"] == origin
                return SimpleNamespace(is_error=False, structured_content={"runtime_id": "owned"})
            return await page.call_tool(method, params)

    monkeypatch.setattr(ab, "probe", probe)
    monkeypatch.setattr(ab, "stdio_client", streams)
    monkeypatch.setattr(ab, "ClientSession", Restricted)

    class Runtime:
        command = ["true"]

        async def run(self, *unused, services, requested):
            batch = services["db.batch"].invoke
            await batch(dict(sql="CREATE TABLE IF NOT EXISTS items(id INTEGER PRIMARY KEY)", rows=[[]]))
            await batch(dict(sql="INSERT OR REPLACE INTO items VALUES (?)", rows=[[1], [2]]))
            page.changed = change
            try:
                await services["browser.run"].invoke(dict(alias="orders", args=query))
            except ValueError:
                pass
            return {"count": 0}

    listed = None

    def run(policy=origin):
        if policy == "omitted":
            args.pop("permitted_origins", None)
        else:
            args["permitted_origins"] = [policy or origin]
        reply = asyncio.run(app_call("applications.run", args, APPLICATION_TOOLS,
                                     tmp_path, registry, page, runtime=Runtime(),
                                     share=SimpleNamespace(runtime_id="owned", close=lambda: None),
                                     chat_profile=tmp_path if policy else None,
                                     sign_in_allowed=listed))
        assert "private" not in reply.model_dump_json()
        return reply.structured_content

    change = False
    aliases = grants.pop("browser.authenticated")
    assert run()["status"] == "denied"
    grants["browser.authenticated"] = aliases
    assert run(None)["status"] == "browser_policy_unavailable"
    assert run("https://example.org")["status"] == "denied"
    page.url = "https://example.org"
    refused = run()
    assert refused["status"] == "browser_page_unavailable" and refused["browser_closed"] is False
    page.url = origin
    # A schedule that does not list the application is refused before its browser is touched.
    asked = []
    listed = lambda *pin: asked.append(pin)
    refused = run()
    assert refused["status"] == "denied" and refused["browser_closed"] is False and not closed
    assert "no permission" in refused["action"] and asked == [("importer", 1, ["orders"])]
    listed = lambda *pin: True
    # Another program can take the profile between the two browsers.
    with monkeypatch.context() as patch:
        @asynccontextmanager
        async def busy(server, *, errlog):
            assert closed.pop()
            errlog.write("http://127.0.0.1/?token=private\nProfile already in use: private\n")
            yield ()

        async def disconnected(self):
            raise RuntimeError("Connection closed")

        patch.setattr(ab, "stdio_client", busy)
        patch.setattr(Restricted, "initialize", disconnected)
        refused = run()
        assert refused["status"] == "profile_busy" and refused["browser_closed"] is True
        assert refused["acknowledged_writes"] == {}
    listed = None
    for reason in ("authentication_required", "challenge_required", "extraction_timeout", "private"):
        page.value = {"import_status": reason}
        reply = run()
        assert reply["status"] == (reason if reason != "private" else "extraction_failed")
        assert "summary" not in reply
        assert reply["acknowledged_writes"] == {"db.batch": 2}
        assert reply["database_affected_rows"] == 2
        assert reply["browser_closed"] is True
    page.value = dict(import_status="verified_empty", signed_in=True, year=2026, orders=[])
    assert run()["status"] == "extraction_failed"
    page.value["empty_verified"] = True
    assert run()["import_pages"] == {"verified_empty": 1}
    assert run()["status"] == "success"
    assert check_import(page.value, dict(year=2025)) == "extraction_failed"
    assert check_import(page.value, dict(year=2026, start_index=10)) == "extraction_failed"
    page.value.update(import_status="records", orders=[{"id": "private"}])
    assert run()["status"] == "success"
    # A caller may narrow one run without changing the pinned default.
    assert run("https://www.firstrade.com")["status"] == "denied"
    assert run("omitted")["status"] == "success"
    assert run("https://www.bankofamerica.com")["status"] == "denied"
    assert run()["status"] == "success"
    change = True
    assert run()["status"] == "extraction_failed"


def test_ordinary_chat_startup(tmp_path, monkeypatch):
    from tobbyinbox import browser_mcp

    monkeypatch.setenv("TOBBYINBOX_CHAT_ORIGIN", "https://www.amazon.com")

    async def inspect(child, *args):
        assert child.args == ["--mcp-stdio", "--profile", str(tmp_path)]

    monkeypatch.setattr(browser_mcp, "serve_child", inspect)
    asyncio.run(browser_mcp.serve("browser", tmp_path, tmp_path / "scripts.sqlite3", None))


def test_chat_restarts_after_profile_release(monkeypatch):
    from contextlib import asynccontextmanager
    from tobbyinbox import browser_mcp

    events = []

    @asynccontextmanager
    async def streams(child):
        events.append("open")
        try:
            yield ()
        finally:
            events.append("close")

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def initialize(self):
            pass

        async def call_tool(self, method, args):
            events.append(method)

    monkeypatch.setattr(browser_mcp, "stdio_client", streams)
    monkeypatch.setattr(browser_mcp, "ClientSession", Client)

    async def run():
        browser = browser_mcp.ChatBrowser(None)
        for _ in range(2):
            await browser.call_tool("runtime.open", {})
            await browser.aclose()

    asyncio.run(run())
    assert events == ["open", "runtime.open", "close"] * 2
