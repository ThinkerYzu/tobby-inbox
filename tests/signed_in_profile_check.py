"""Check signed-in application runs with a real TabBraid, loopback HTTPS sites and a disposable profile.

Usage: signed_in_profile_check.py MINI_RUNTIME_DIR CERT_DIR WORK_DIR new|old|scheduled [PYTHON]

MINI_RUNTIME_DIR is the installed TabBraid package. CERT_DIR holds a self-signed `cert` and `key`
for localhost and 127.0.0.1. WORK_DIR must not exist. `old` expects a TabBraid that refuses a
profile with data. `scheduled` checks the tools of a scheduled agent, with permission saved on its
task, instead of Chat. PYTHON is the interpreter with TabBraid's dependencies (default: this one).
"""
import asyncio
from contextlib import aclosing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import shutil
import ssl
import sys
import threading
from types import SimpleNamespace

from mcp import Client, StdioServerParameters

from tobbyinbox import scheduling as jobs
from tobbyinbox.application_runtime import ApplicationRuntime
from tobbyinbox.browser import profile_path
from tobbyinbox.browser_mcp import APPLICATION_TOOLS, ChatBrowser, app_call, scheduled_tool
from tobbyinbox.scheduled_run import workspace_server
from tobbyinbox.scripts import ScriptRegistry
from tobbyinbox.viewer import ViewerManager


def install(package, certs, work, python):
    """Copy TabBraid into the work directory and return a launcher that trusts the test certificate."""
    # TabBraid drops API_* from its environment, so set the test CA in a shim around the
    # API binary. All other files, including the launcher under test, are unmodified.
    site = work / "site"
    shutil.copytree(package, site / "mini_runtime")
    api = site / "mini_runtime/mrt-api/target/release/mrt-api"
    api.rename(api.with_name("mrt-api.real"))
    api.write_text(f'#!/bin/sh\nexport API_CA="{certs}/cert"\nexec "{api}.real" "$@"\n')
    api.chmod(0o755)
    launcher = work / "tabbraid"
    launcher.write_text(
        f'#!/bin/sh\nexport HOME="{work}" PYTHONPATH="{site}"\necho "$@" >> "{work}/launches"\n'
        # With this file present, another process holds the profile when the restricted browser starts.
        f'case "$*" in "--mcp-stdio --browser-origins"*) if rm "{work}/take-profile" 2>/dev/null; then\n'
        f'flock "{work}/profile/.viewer.lock" sleep 3 </dev/null >/dev/null 2>&1 & sleep .5; fi;; esac\n'
        f'exec "{python}" -m mini_runtime.tools.view "$@"\n')
    launcher.chmod(0o755)
    return str(launcher)


class Page(BaseHTTPRequestHandler):
    def do_GET(self):
        cookie = self.headers.get("Cookie", "")
        if self.path != "/favicon.ico":
            self.server.requests.append((self.path, cookie))
        who = "signed-in" if "sid=saved" in cookie else "signed-out"
        body = f"<title>Test</title><p id=who>{who}</p>".encode()
        if self.path == "/wait":
            body += b"<script>setInterval(() => fetch('/session'), 300)</script>"
        self.send_response(200)
        session = self.path == "/session" and self.server.owner_ready
        self.server.signed_in |= session
        if self.path == "/login" or session:
            self.send_header("Set-Cookie", "sid=saved; Max-Age=3600; Path=/; Secure; HttpOnly")
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class Site(ThreadingHTTPServer):
    """An HTTPS site that records requests and counts connections, even ones that send nothing."""
    connections = 0
    owner_ready = signed_in = False

    def __init__(self, certs):
        super().__init__(("127.0.0.1", 0), Page)
        self.requests = []
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(certs / "cert", certs / "key")
        self.socket = tls.wrap_socket(self.socket, server_side=True, do_handshake_on_connect=False)
        threading.Thread(target=self.serve_forever, daemon=True).start()

    def get_request(self):
        connection = super().get_request()
        self.connections += 1
        return connection


async def open_page(chat, url, close=None):
    if close:
        closed = await chat.call_tool("runtime.close", dict(runtime_id=close, operation_id=secrets.token_hex(16)))
        assert not closed.is_error, closed
    opened = await chat.call_tool("runtime.open", dict(url=url, operation_id=secrets.token_hex(16)))
    assert not opened.is_error, opened
    runtime_id = opened.structured_content["runtime_id"]
    while True:
        info = await chat.call_tool("page.info", {"runtime_id": runtime_id})
        if any(f["frame_id"] == "main" and f.get("ready") for f in info.structured_content["frames"]):
            return runtime_id
        await asyncio.sleep(.1)


def save_applications(registry, origin, denied):
    registry.save("who", origin, "read", "Who", {"type": "object"}, "", f"""async () => {{
        let contact = "reached";
        try {{ await fetch("{denied}/fetch", {{mode: "no-cors"}}); }} catch (e) {{ contact = "blocked"; }}
        return {{import_status: "records", signed_in: true, year: 2026,
                 orders: [{{who: document.getElementById("who").textContent, contact}}]}}; }}""")
    pin = {"who": dict(name="who", revision=1, origin=origin)}
    permissions = {
        "plain": ("{}", ["browser.run"]),
        "signed": ("{year: 2026, start_index: 0}", ["browser.run", "browser.authenticated", "browser.send"]),
    }
    for name, (arguments, methods) in permissions.items():
        grants = {method: ["who"] for method in methods}
        registry.save_application(
            name, description=name, permissions=grants, dependencies=pin, sdk_version=1,
            input_schema={}, output_schema={},
            source=f'async (_, {{browser}}) => (await browser.run("who", {arguments})).orders[0]')
        yield dict(name=name, revision=1, grants=grants, arguments={})


async def check(package, certs, work, expected, python):
    work.mkdir(parents=True)
    launcher = install(package, certs, work, python)
    granted, other = Site(certs), Site(certs)
    origin = f"https://localhost:{granted.server_port}"
    denied = f"https://127.0.0.1:{other.server_port}"
    profile = work / "profile"
    registry = ScriptRegistry(work / "scripts.sqlite3")
    plain, signed = save_applications(registry, origin, denied)
    chat = ChatBrowser(StdioServerParameters(command=launcher, args=["--mcp-stdio", "--profile", str(profile)]))

    async with aclosing(ApplicationRuntime((launcher,))) as runtime, aclosing(chat):
        page = await open_page(chat, origin + "/login")
        page = await open_page(chat, origin + "/", page)
        assert granted.requests[-1] == ("/", "sid=saved")
        share = SimpleNamespace(runtime_id=page, viewer_url=None, close=lambda: None)

        async def run(args):
            granted.requests.clear()
            reply = await app_call("applications.run", args, APPLICATION_TOOLS, work, registry, chat,
                                   share=share, runtime=runtime, chat_profile=profile)
            print(args["name"], reply.structured_content["status"], reply.structured_content.get("summary"))
            return reply.structured_content

        # Without browser.authenticated the run gets an empty profile and sends no cookie.
        result = await run(plain)
        assert result["summary"] == dict(who="signed-out", contact="blocked"), result
        assert granted.requests == [("/", "")]
        # With it the saved cookie reaches the granted origin. An older TabBraid opens nothing.
        result = await run(signed)
        if expected == "new":
            assert result["summary"] == dict(who="signed-in", contact="blocked"), result
            assert granted.requests == [("/", "sid=saved")]
        else:
            assert result["status"] == "browser_start_failed" and "summary" not in result, result
            assert granted.requests == []
        assert other.connections == 0
        # Ordinary Chat keeps its sign-in and can reach the other site, so the zero above is real.
        page = await open_page(chat, origin + "/")
        assert granted.requests[-1] == ("/", "sid=saved")
        await open_page(chat, denied + "/", page)
        assert other.connections > 0

    # Order: Chat, the temporary profile, the named profile, Chat again.
    launches = [line for line in (work / "launches").read_text().splitlines() if "--mcp-stdio" in line]
    assert ["--browser-origins" in line for line in launches] == [False, True, True, False], launches
    assert [line.endswith(f"--profile {profile}") for line in launches] == [True, False, True, True], launches
    print("PASS", expected)


async def check_scheduled(package, certs, work, _, python):
    """A scheduled agent's MCP server: permission, handover, reopening and refusals."""
    work.mkdir(parents=True)
    launcher = install(package, certs, work, python)
    granted, other = Site(certs), Site(certs)
    origin = f"https://localhost:{granted.server_port}"
    denied = f"https://127.0.0.1:{other.server_port}"
    profile = work / "profile"
    registry = ScriptRegistry(work / "scripts.sqlite3")
    plain, signed = save_applications(registry, origin, denied)
    # A second revision exists but stays off the task's list.
    app = registry.get_application("signed", 1)
    registry.save_application(**{key: app[key] for key in (
        "name", "source", "description", "sdk_version", "dependencies", "permissions", "input_schema", "output_schema")})

    def tools(tool, /, **args):
        return scheduled_tool(tool, args, work, "0" * 64)

    listed = [{"name": "signed", "revision": 1, "browser.authenticated": ["who"]}]
    task = tools("tasks.schedule", name="Agent", schedule="0 9 * * *", prompt="Import.", applications=listed)["id"]
    unlisted_task = tools("tasks.schedule", name="Other", schedule="0 9 * * *", prompt="Import.")["id"]

    def server(task_id, profile=profile, *login):
        return Client(StdioServerParameters(command=sys.executable, args=[
            "-m", "tobbyinbox.scheduled_mcp", str(work), str(profile), launcher, *login, "--task-id", task_id,
        ]), mode="2026-07-28", read_timeout_seconds=30)

    cfg = jobs.scheduler_config(work)

    def show(label, data):
        print(label, data.get("status"), data.get("summary"), "browser_closed:", data.get("browser_closed"))

    async def run(client, args, label):
        granted.requests.clear()
        reply = (await client.call_tool("applications.run", args)).structured_content
        show(label, reply)
        return reply

    async def alive(client, page):
        return not (await client.call_tool("page.info", {"runtime_id": page})).is_error

    async with server(task) as client:
        names = {tool.name for tool in (await client.list_tools()).tools}
        assert not names & {"tasks.schedule", "tasks.update"}
        reply = await client.call_tool("tasks.update", {"task_id": task, "applications": listed})
        assert reply.is_error

        # No page yet, then a page on another site: both are refused with the browser untouched.
        reply = await run(client, signed, "no page:")
        assert reply["status"] == "browser_page_unavailable" and not reply["browser_closed"]
        page = await open_page(client, denied + "/")
        reply = await run(client, signed, "other site:")
        assert reply["status"] == "browser_page_unavailable" and not reply["browser_closed"]
        assert await alive(client, page)
        page = await open_page(client, origin + "/login", page)
        page = await open_page(client, origin + "/", page)
        assert granted.requests[-1] == ("/", "sid=saved")
        reached = other.connections

        # A revision or application that is not listed is denied and the page stays open.
        reply = await run(client, {**signed, "revision": 2}, "unlisted revision:")
        assert reply["status"] == "denied" and not reply["browser_closed"] and await alive(client, page)
        # Without the grant the profile is empty.
        reply = await run(client, plain, "no grant:")
        assert reply["summary"] == dict(who="signed-out", contact="blocked"), reply
        assert granted.requests == [("/", "")] and await alive(client, page)

        # With it the saved cookie reaches the granted site only.
        reply = await run(client, signed, "signed in:")
        assert reply["summary"] == dict(who="signed-in", contact="blocked"), reply
        assert reply["browser_closed"] and granted.requests == [("/", "sid=saved")]
        assert other.connections == reached
        assert not await alive(client, page)

        # The agent browses again, still signed in, and other sites are reachable.
        page = await open_page(client, origin + "/")
        assert granted.requests[-1] == ("/", "sid=saved")
        page = await open_page(client, denied + "/", page)
        assert other.connections > reached

        # Another program takes the profile between the two browsers. A later attempt succeeds.
        page = await open_page(client, origin + "/", page)
        (work / "take-profile").touch()
        reply = await run(client, signed, "profile taken:")
        assert reply["status"] == "profile_busy" and reply["browser_closed"] and granted.requests == []
        assert "token" not in json.dumps(reply)
        busy = await client.call_tool("runtime.open", dict(url=origin, operation_id=secrets.token_hex(16)))
        assert busy.is_error and "busy" in busy.structured_content["error"], busy
        await asyncio.sleep(4)
        page = await open_page(client, origin + "/")
        reply = await run(client, signed, "profile free:")
        assert reply["summary"] == dict(who="signed-in", contact="blocked"), reply
        page = await open_page(client, origin + "/")

        # Withdrawing permission during the run stops the next application.
        with jobs.core.open_store(cfg) as store:
            run_id = store.claim_run(task, jobs.config.utcnow())
        tools("tasks.update", task_id=task, applications=[])
        reply = await run(client, signed, "permission removed:")
        assert reply["status"] == "denied" and not reply["browser_closed"] and await alive(client, page)

    async with server(unlisted_task) as client:
        page = await open_page(client, origin + "/")
        reply = await run(client, signed, "task without permission:")
        assert reply["status"] == "denied" and await alive(client, page)

    # Signed out: the owner signs in through browser.share, then the application runs.
    tools("tasks.update", task_id=task, applications=listed)
    os.environ.update(TOBBYINBOX_STATE_DIR=str(work), TOBBYINBOX_APP_ORIGIN="http://127.0.0.1:1",
                      TOBBYINBOX_VIEWER_ORIGIN="http://127.0.0.1:2")
    viewers = ViewerManager()
    async with viewers.accept_shares(), server(task, work / "fresh", str(viewers.share_socket), run_id) as client:
        page = await open_page(client, origin + "/wait")
        assert ("/wait", "") in granted.requests
        sharing = asyncio.create_task(client.call_tool("browser.share", {
            "runtime_id": page, "instructions": "Sign in."}))
        while not viewers.logins:
            assert not sharing.done(), sharing.result()
            await asyncio.sleep(.1)
        # The page signs in by itself once the stand-in owner agrees.
        granted.owner_ready = True
        while not granted.signed_in:
            await asyncio.sleep(.1)
        share, = viewers.logins
        await viewers.open_login(share)
        share.login_done = True
        share.login.unlink()
        viewers.finish_share(share)
        assert not (await sharing).is_error
        reply = await run(client, signed, "after browser.share:")
        assert reply["summary"] == dict(who="signed-in", contact="blocked"), reply
        await open_page(client, origin + "/")
        assert granted.requests[-1] == ("/", "sid=saved")
    # Chat keeps Main open while the task browses and signs in on its own profile.
    main = work / "profiles" / profile_path().name
    own = Path(workspace_server(work, task)["args"][3])
    assert own != main
    chat = ChatBrowser(StdioServerParameters(command=launcher, args=["--mcp-stdio", "--profile", str(main)]))
    async with aclosing(chat), server(task, own) as client:
        chat_page = await open_page(chat, origin + "/login")
        page = await open_page(client, origin + "/")
        assert granted.requests[-1] == ("/", "")
        page = await open_page(client, origin + "/login", page)
        page = await open_page(client, origin + "/", page)
        reply = await run(client, signed, "own profile beside Chat:")
        assert reply["summary"] == dict(who="signed-in", contact="blocked"), reply
        assert not (await chat.call_tool("page.info", {"runtime_id": chat_page})).is_error
    # The sign-in is still there in the next run.
    async with server(task, own) as client:
        await open_page(client, origin + "/")
        assert granted.requests[-1] == ("/", "sid=saved")
    print("PASS scheduled")


if __name__ == "__main__":
    package, certs, work, expected, *python = sys.argv[1:]
    checks = {"new": check, "old": check, "scheduled": check_scheduled}
    asyncio.run(asyncio.wait_for(checks[expected](Path(package), Path(certs).resolve(), Path(work).resolve(),
                                                  expected, *(python or [sys.executable])), 60))
