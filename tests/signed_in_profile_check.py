"""Check signed-in application runs with a real TabBraid, loopback HTTPS sites and a disposable profile.

Usage: signed_in_profile_check.py MINI_RUNTIME_DIR CERT_DIR WORK_DIR new|old [PYTHON]

MINI_RUNTIME_DIR is the installed TabBraid package. CERT_DIR holds a self-signed `cert` and `key`
for localhost and 127.0.0.1. WORK_DIR must not exist. `old` expects a TabBraid that refuses a
profile with data. PYTHON is the interpreter with TabBraid's dependencies (default: this one).
"""
import asyncio
from contextlib import aclosing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import secrets
import shutil
import ssl
import sys
import threading
from types import SimpleNamespace

from mcp import StdioServerParameters

from tobbyinbox.application_runtime import ApplicationRuntime
from tobbyinbox.browser_mcp import APPLICATION_TOOLS, ChatBrowser, app_call
from tobbyinbox.scripts import ScriptRegistry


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
        self.send_response(200)
        if self.path == "/login":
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


if __name__ == "__main__":
    package, certs, work, expected, *python = sys.argv[1:]
    assert expected in ("new", "old")
    asyncio.run(asyncio.wait_for(check(Path(package), Path(certs).resolve(), Path(work).resolve(),
                                       expected, *(python or [sys.executable])), 60))
