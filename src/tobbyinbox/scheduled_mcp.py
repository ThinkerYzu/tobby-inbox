"""Application tools for unattended runs, with lazy access to the task's browser profile."""

import argparse
import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile

from mcp import ClientSession, StdioServerParameters, types
from mcp.client.stdio import stdio_client
from mcp.server import Server
from mcp.server.stdio import stdio_server

from tobbyinbox import scheduling as jobs
from tobbyinbox.application_runtime import ApplicationRuntime
from tobbyinbox.browser_mcp import (
    APPLICATION_SCRIPT_TOOLS, GUIDE_TOOL, LIBRARY_TOOLS, SCRIPT_TOOLS, SHARE_TOOL, TASK_TOOLS, TODO_TOOLS, app_call, result,
)
from tobbyinbox.browser_share import BrowserShare, share_tools
from tobbyinbox.personal_data import state_lease
from tobbyinbox.scripts import ScriptRegistry

TOOLS = {**APPLICATION_SCRIPT_TOOLS, **LIBRARY_TOOLS, **SCRIPT_TOOLS, **TODO_TOOLS, GUIDE_TOOL.name: GUIDE_TOOL}
TOOLS.update({name: TASK_TOOLS[name] for name in ("results.delete", "notifications.delete")})


@asynccontextmanager
async def connection(command: str, profile: Path):
    params = StdioServerParameters(command=command, args=["--mcp-stdio", "--profile", str(profile)])
    with TemporaryFile(mode="w+") as log:
        try:
            async with stdio_client(params, errlog=log) as streams:
                async with ClientSession(*streams) as session:
                    await session.initialize()
                    yield session
        except Exception as error:
            log.seek(0)
            if "Profile already in use:" in log.read():
                raise ValueError("The TabBraid profile is busy. Try again later.") from error
            raise ValueError("TabBraid is unavailable. Browser state is unknown.") from error


async def discover(command):
    # Only query schemas here. No user operation runs against the disposable profile.
    with TemporaryDirectory(prefix="tobbyinbox-catalog-") as directory:
        async with connection(command, Path(directory)) as session:
            tools = {}
            cursor = None
            while True:
                params = types.PaginatedRequestParams(cursor=cursor) if cursor else None
                page = await session.list_tools(params=params)
                tools.update((tool.name, tool) for tool in page.tools)
                cursor = page.next_cursor
                if not cursor:
                    return tools


class RunBrowser:
    """TabBraid on the task's profile for the agent. It starts on first use, so other work never waits for the profile.

    After aclose() or a failed start, the next call starts it again.
    """

    def __init__(self, command, profile):
        self.command = command
        self.profile = profile
        self.owner = None

    async def _serve(self, ready, stop):
        # Enter and exit the MCP client's cancellation scopes in the same task.
        try:
            async with connection(self.command, self.profile) as session:
                ready.set_result(session)
                await stop.wait()
        except ValueError as error:
            if not ready.done():
                ready.set_exception(error)

    async def call_tool(self, name, args):
        if not self.command:
            raise ValueError("TabBraid is unavailable.")
        if self.owner is None:
            self.ready = asyncio.get_running_loop().create_future()
            self.stop = asyncio.Event()
            self.owner = asyncio.create_task(self._serve(self.ready, self.stop))
        try:
            session = await asyncio.shield(self.ready)
        except ValueError:
            await self.aclose()
            raise
        return await session.call_tool(name, args)

    async def aclose(self):
        owner, self.owner = self.owner, None
        if owner is not None:
            self.stop.set()
            await owner


async def serve(state: Path, profile: Path, command: str, socket=None, run_id=None, task_id=None):
    runtime = ApplicationRuntime((command or "tabbraid",))
    browser = RunBrowser(command, profile)
    registry = ScriptRegistry(state / "scripts.sqlite3")
    try:
        upstream = await asyncio.wait_for(discover(command), timeout=10) if command else {}
    except (ValueError, TimeoutError):
        upstream = {}
    if not upstream:
        browser.command = ""

    # Applications need the open page even when no viewer can share it.
    page = BrowserShare(Path(socket) if socket else None)
    share = page if socket and upstream else None
    lock = asyncio.Lock()
    if share:
        upstream = {item.name: item for item in share_tools(list(upstream.values()))}
        upstream[SHARE_TOOL.name] = SHARE_TOOL.model_copy(update={
            "description": "Share the live page for sign-in or another manual step. "
                           "Give brief instructions without secrets. The owner is notified "
                           "and this call waits for Done. Verify the result before continuing.",
        })

    def sign_in_allowed(name, revision, aliases):
        # Read again for each run, so a removed permission stops the next one.
        return bool(task_id) and jobs.signed_in_allowed(
            jobs.scheduler_config(state), task_id, name, revision, aliases)

    async def list_tools(_context, params):
        return types.ListToolsResult(tools=list({**upstream, **TOOLS}.values()))

    async def call_tool(_context, params):
        async with lock:
            return await dispatch(params)

    async def dispatch(params):
        name, args = params.name, dict(params.arguments or {})
        try:
            if share and name == SHARE_TOOL.name:
                runtime_id = args.get("runtime_id")
                instructions = args.get("instructions")
                if not runtime_id or runtime_id != share.runtime_id:
                    raise ValueError("Use the current open runtime.")
                if not isinstance(instructions, str) or not 1 <= len(instructions.strip()) <= 1000:
                    raise ValueError("Provide brief instructions for the owner.")
                current = await browser.call_tool("page.info", {"runtime_id": runtime_id})
                if current.is_error:
                    raise ValueError("Open the page before sharing it.")
                await share.start(runtime_id, instructions.strip(), login_run=run_id)
                try:
                    while not (await share._command("status"))["done"]:
                        await asyncio.sleep(0.4)
                finally:
                    share.close()
                return result({"message": "Owner returned control. Verify the requested step before continuing."})
            if name in TOOLS:
                return await app_call(name, args, TOOLS, state, registry, browser, runtime=runtime, share=page,
                                      chat_profile=profile if browser.command else None,
                                      sign_in_allowed=sign_in_allowed)
            if name in upstream:
                reply = await browser.call_tool(name, args)
                if share:
                    return share.filter_reply(name, reply)
                page.track_page(name, reply)
                return reply
            return result({"error": "Unknown scheduled tool."}, error=True)
        except ValueError as error:
            return result({"error": str(error)}, error=True)

    server = Server(
        "TobbyInbox scheduled tools", on_list_tools=list_tools, on_call_tool=call_tool,
        instructions="TabBraid is unavailable." if not upstream else "Use the browser tools for authorized browsing.",
    )
    try:
        async with stdio_server() as streams:
            await server.run(*streams, server.create_initialization_options())
    finally:
        page.close()
        try:
            await browser.aclose()
        finally:
            await runtime.aclose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--task-id", help="scheduled task whose saved permissions apply")
    parser.add_argument("state", type=Path)
    parser.add_argument("profile", type=Path)
    parser.add_argument("command", help="TabBraid executable, or empty when it is unavailable")
    parser.add_argument("socket", nargs="?", help="viewer socket for browser.share")
    parser.add_argument("run_id", nargs="?")
    options = parser.parse_args()
    with state_lease(options.state):
        asyncio.run(serve(options.state, options.profile, options.command, options.socket, options.run_id,
                          options.task_id))
