"""Opt-in deployment check. Set AMAZON_TEST_REGISTRY to the instance scripts.sqlite3."""
from contextlib import AsyncExitStack, asynccontextmanager
import os
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tobbyinbox import application_browser as policy
from tobbyinbox.application_runtime import ApplicationRuntime
from tobbyinbox.application_services import SDK
from tobbyinbox.application_tools import application_call
from tobbyinbox.browser_mcp import database_tool
from tobbyinbox.scripts import ScriptRegistry, ScriptError, run_script

ORIGIN = "https://www.amazon.com"
# Exercise the pinned parser against the DOM subset it reads, without network access.
PAGE = """
async args => {
  const document = {
    body: {appendChild() {}},
    createElement() {
      return {
        style: {},
        set onload(callback) { callback() },
        remove() {},
        contentWindow: {location: {pathname: '/your-orders/orders'}},
        contentDocument: {
          querySelectorAll() {
            return Array.from({length: Math.min(10, COUNT - args.start_index)}, (_, i) => ({
              innerText: 'ORDER PLACED March 2, 2026 TOTAL $2.50 ORDER # 111-'
                + (args.start_index + i) + ' Delivered March 5',
              querySelectorAll: () => [{innerText: 'Book'}]
            }))
          },
          querySelector: () => ({classList: {contains: () => args.start_index + 10 >= COUNT}})
        }
      }
    }
  };
  const setTimeout = () => {};
  return (PARSER)(args);
}
"""


class Fixture:
    url = ORIGIN

    def __init__(self, engine):
        self.engine = engine
        self.calls = []

    async def initialize(self):
        pass

    async def call_tool(self, name, params):
        if name == "runtime.open":
            assert params["url"] == ORIGIN + "/"
            data = {"runtime_id": "fixture"}
        elif name == "page.info":
            data = dict(frames=[dict(frame_id="main", ready=True, url=self.url,
                                     document_id="doc")])
        else:
            assert name == "page.evaluate"
            self.calls.append(params["args"])
            data = dict(value=await self.engine.run(
                SDK, PAGE.replace("COUNT", str(self.count)).replace("PARSER", params["script"]), params["args"]))
        return SimpleNamespace(is_error=False, structured_content=data)


@asynccontextmanager
async def context(value):
    yield value


@unittest.skipUnless(os.getenv("AMAZON_TEST_REGISTRY"), "requires deployed scripts")
class Refresh(unittest.IsolatedAsyncioTestCase):
    async def test_refresh(self):
        with tempfile.TemporaryDirectory() as root:
            state = Path(root)
            path = state / "scripts.sqlite3"
            uri = Path(os.environ["AMAZON_TEST_REGISTRY"]).as_uri()
            async with AsyncExitStack() as stack:
                src = sqlite3.connect(uri + "?mode=ro", uri=True)
                stack.callback(src.close)
                dest = sqlite3.connect(path)
                stack.callback(dest.close)
                src.backup(dest)
                registry = ScriptRegistry(path)
                runtime = ApplicationRuntime()
                engine = ApplicationRuntime()
                stack.push_async_callback(runtime.aclose)
                stack.push_async_callback(engine.aclose)
                page = Fixture(engine)
                stack.enter_context(patch.object(policy, "stdio_client",
                                                  lambda *a, **kw: context((None, None))))
                stack.enter_context(patch.object(policy, "ClientSession", lambda *a: context(page)))
                database_tool("database.execute", dict(statements=[dict(
                    sql="CREATE TABLE amazon_orders(order_date TEXT, order_id TEXT PRIMARY KEY, "
                        "total REAL, items TEXT, status TEXT, fetched_at TEXT)", params=[])]), state)
                args = dict(name="amazon-orders-refresh", revision=4, arguments={"years": [2026]},
                            grants={"browser.run": ["orders"], "browser.send": ["orders"],
                                    "db.query": True, "db.batch": True})
                for count in (11, 33, 65):
                    database_tool("database.execute", dict(statements=[dict(
                        sql="DELETE FROM amazon_orders", params=[])]), state)
                    for fresh in (count, 0):
                        page.count = count
                        page.calls.clear()
                        result = await application_call("applications.run", args, state, registry, runtime)
                        self.assertIn("summary", result, result)
                        year, = result["summary"]["years"]
                        self.assertEqual(page.calls, [dict(year=2026, start_index=i) for i in range(0, count, 10)])
                        self.assertEqual((year["pages"], year["orders"], year["new_orders"],
                                          year["new_total"], len(year["new_items"])),
                                         ((count + 9) // 10, count, fresh, fresh * 2.5, fresh))
                        rows = database_tool("database.query", dict(
                            sql="SELECT count(*), count(DISTINCT order_id), sum(total) FROM amazon_orders "
                                "WHERE items='Book' AND order_date='2026-03-02' AND status='Delivered March 5'",
                            params=[]), state)
                        self.assertEqual(rows["rows"], [[count, count, count * 2.5]])
                page.count = 11
                script = registry.get("amazon-orders-year", 2)
                standalone = (page, script, "fixture", "op", dict(year=2026, start_index=10))
                reply = await run_script(*standalone)
                self.assertEqual(reply.structured_content["value"]["count"], 1)
                page.url = "https://example.org"
                page.calls.clear()
                with self.assertRaises(ScriptError):
                    await run_script(*standalone)
                denied = await application_call("applications.run", args, state, registry, runtime)
                self.assertEqual(denied["status"], "browser_policy_unavailable")
                self.assertFalse(page.calls)


if __name__ == "__main__":
    unittest.main()
