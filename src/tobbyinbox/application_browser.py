"""One disposable, policy-bound TabBraid page per application execution."""
import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
import json
import os
import secrets
import shutil
from tempfile import TemporaryDirectory

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from .application_services import BrowserSession, require
from .scripts import service_origin


POLICY_HELP = (
    "Check that pinned scripts match one HTTPS origin and writes have browser.send. "
    "Verify TabBraid supports --check-browser-origins (https-origins-v1) "
    "and can open the target in a disposable profile."
)


async def probe(command, policy):
    proc = await asyncio.create_subprocess_exec(
        command, "--check-browser-origins", "--browser-origins", policy,
        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL)
    try:
        stdout, _ = await proc.communicate()
        require(proc.returncode == 0 and stdout == b"https-origins-v1\n")
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()


def actions_for(registry, app, grants, read_only):
    require(app["sdk_version"] == 1)
    for scope in (app["permissions"], grants):
        require(type(scope["browser.run"]) is list and type(scope.get("browser.send", [])) is list)
    actions = {}
    for alias in grants["browser.run"]:
        require(type(alias) is str and alias in app["permissions"]["browser.run"])
        pin = app["dependencies"][alias]
        require(type(pin["revision"]) is int and pin["revision"] > 0)
        script = registry.get(pin["name"], pin["revision"])
        origin = script["origin"]
        require(origin.startswith("https://") and service_origin(origin) == origin == pin["origin"])
        send = not read_only and all(alias in scope.get("browser.send", [])
                                     for scope in (app["permissions"], grants))
        require(script["operation"] == "read" or send)
        actions[alias] = (script["name"], script["revision"], origin, script["operation"], send)

    # One main document. Never widen its network access for a second target.
    origin, = {action[2] for action in actions.values()}
    return actions, origin


async def connect(stack, command, registry, app, grants, read_only, stage, chat=None):
    actions, origin = actions_for(registry, app, grants, read_only)
    url = origin + "/"
    if chat is None:
        require(not grants.get("browser.authenticated"))
    else:
        require(not read_only and set(actions) == set(grants["browser.authenticated"]))
        require(all(action[3] == "read" for action in actions.values()))
        ordinary, share, profile = chat
    policy = json.dumps([origin])
    executable = shutil.which(command)
    require(executable)
    command = os.path.abspath(executable)
    await probe(command, policy)
    stage[0] = "browser_start_failed"
    root = stack.enter_context(TemporaryDirectory(prefix="tobby-app-"))
    flags = ["--mcp-stdio", "--browser-origins", policy, "--profile"]
    if chat is None:
        flags.append(root + "/profile")
    else:
        stage[0] = "browser_page_unavailable"
        require(share.runtime_id)
        info = await ordinary.call_tool("page.info", {"runtime_id": share.runtime_id})
        require(not info.is_error)
        url = next(frame["url"] for frame in info.structured_content["frames"]
                   if frame["frame_id"] == "main" and frame.get("ready"))
        require(service_origin(url) == origin)
        flags.extend([str(profile), "--reuse-chat-profile"])
        stage[0] = "browser_start_failed"
        share.close()
        share.runtime_id = share.viewer_url = None
        await ordinary.aclose()
    server = StdioServerParameters(command=command, args=flags,
        env={"XDG_CACHE_HOME": root})
    # The viewer prints a private access token on stderr.
    log = stack.enter_context(open(os.devnull, "w"))
    streams = await stack.enter_async_context(stdio_client(server, errlog=log))
    client = await stack.enter_async_context(ClientSession(*streams))
    await client.initialize()
    stage[0] = "browser_open_failed"
    opened = await client.call_tool("runtime.open", dict(
        url=url, operation_id=secrets.token_hex(16)))
    require(not opened.is_error)
    rid = opened.structured_content["runtime_id"]
    stage[0] = "browser_page_unavailable"
    return await bind(client, rid, actions, origin)


async def bind(client, rid, actions, origin):
    while True:
        info = await client.call_tool("page.info", {"runtime_id": rid})
        require(not info.is_error)
        frame = next((f for f in info.structured_content["frames"]
                      if f["frame_id"] == "main" and f.get("ready")), None)
        if frame:
            break
        await asyncio.sleep(.1)
    require(service_origin(frame["url"]) == origin)

    def authorize(session, alias, name, revision, target, operation, has_args):
        action = actions.get(alias)
        return (session is bound and action is not None
                and action[:4] == (name, revision, target, operation)
                and (not has_args or action[4]))

    bound = BrowserSession(client, rid, frame["document_id"], frozenset([origin]), authorize)
    return bound


@asynccontextmanager
async def restricted_browser(command, registry, app, grants, read_only, *, stage=None, chat=None):
    if stage is None:
        stage = ["browser_policy_unavailable"]
    async with AsyncExitStack() as stack:
        try:
            async with asyncio.timeout(20):
                session = await connect(stack, command, registry, app, grants, read_only, stage, chat)
        except TimeoutError:
            stage[0] = "browser_setup_timeout"
            session = None
        except Exception:
            session = None
        yield session
