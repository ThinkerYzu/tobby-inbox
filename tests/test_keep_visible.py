"""TabBraid's keep-visible option: every kind of start passes it, and pages stay visible with it."""

import asyncio
from contextlib import asynccontextmanager
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import shutil
import subprocess
import sys
from threading import Thread
from types import SimpleNamespace

from mcp import Client, StdioServerParameters
import pytest

from tobbyinbox import browser_mcp, scheduled_mcp, scheduled_run
from tobbyinbox.browser import KEEP_VISIBLE, browser_args
from tobbyinbox.job_browser import JobBrowser
from tobbyinbox.live_page import BrowserUnavailable

TABBRAID = shutil.which("tabbraid")
# Longer than the 5 seconds after which TabBraid hides a navigated page that nobody views.
SECONDS_IN_USE = 9


@pytest.fixture
def anyio_backend():
    return "asyncio"


def launcher(tmp_path, help_text, command="exit 1"):
    """Write a stand-in for tabbraid that prints `help_text`, or records its arguments and runs `command`."""
    path = tmp_path / "launcher"
    path.write_text("#!/bin/sh\n"
                    f'if [ "$*" = --help ]; then echo "{help_text}"; exit; fi\n'
                    f'echo "$*" >> "{tmp_path}/started"\n{command}\n')
    path.chmod(0o755)
    return str(path)


async def start_chat(command, tmp_path, monkeypatch):
    async def start(child, *args):
        subprocess.run([child.command, *child.args])

    monkeypatch.setattr(browser_mcp, "serve_child", start)
    await browser_mcp.serve(command, tmp_path / "profile", tmp_path / "scripts.sqlite3", None)


async def start_scheduled_agent(command, tmp_path, monkeypatch):
    with pytest.raises(BrowserUnavailable):
        async with scheduled_mcp.connection(command, tmp_path / "profile"):
            pass


async def start_scheduled_script(command, tmp_path, monkeypatch):
    monkeypatch.setattr(scheduled_run, "ScriptRegistry", lambda path: SimpleNamespace(get=lambda *args: None))
    job = SimpleNamespace(command=command, profile="profile", name="script", revision=1)
    with pytest.raises(Exception):
        await scheduled_run.browser_result(tmp_path, job, "run")


async def start_form_request(command, tmp_path, monkeypatch):
    monkeypatch.setenv("TOBBYINBOX_TABBRAID", command)
    await JobBrowser(tmp_path, "http://127.0.0.1/", lambda: None).closed.wait()


@pytest.mark.anyio
@pytest.mark.parametrize("supported", [True, False])
@pytest.mark.parametrize("start", [start_chat, start_scheduled_agent, start_scheduled_script, start_form_request])
async def test_every_start_passes_the_option_to_a_tabbraid_that_has_it(tmp_path, monkeypatch, start, supported):
    command = launcher(tmp_path, f"[--mcp-stdio] [{KEEP_VISIBLE}]" if supported else "[--mcp-stdio]")
    async with asyncio.timeout(20):
        await start(command, tmp_path, monkeypatch)
    started, = (tmp_path / "started").read_text().splitlines()
    assert started.startswith("--mcp-stdio --profile ")
    assert (KEEP_VISIBLE in started.split()) == supported


@pytest.mark.anyio
async def test_a_missing_tabbraid_is_left_for_the_start_to_report(tmp_path):
    assert await browser_args(str(tmp_path / "missing"), tmp_path) == ["--mcp-stdio", "--profile", str(tmp_path)]


# With TabBraid


@pytest.fixture
def site(tmp_path):
    pages = tmp_path / "site"
    pages.mkdir()
    (pages / "index.html").write_text("<!doctype html><h1>First</h1>")
    (pages / "second.html").write_text(
        "<!doctype html><h1>Second</h1><script>let ticks = 0, hidden = 0; setInterval(() => ticks++, 100);"
        "document.addEventListener('visibilitychange', () => { if (document.hidden) hidden++; });</script>")
    with ThreadingHTTPServer(("127.0.0.1", 0), partial(SimpleHTTPRequestHandler, directory=pages)) as server:
        worker = Thread(target=server.serve_forever)
        worker.start()
        yield f"http://127.0.0.1:{server.server_port}"
        server.shutdown()
        worker.join()


@asynccontextmanager
async def agent_page(module, command, tmp_path, url):
    args = ["-m", f"tobbyinbox.{module}"]
    if module == "browser_mcp":
        args += ["--tabbraid", command, "--profile", str(tmp_path / "main"),
                 "--database", str(tmp_path / "scripts.sqlite3")]
    else:
        args += [str(tmp_path), str(tmp_path / "main"), command]
    server = StdioServerParameters(command=sys.executable, args=args)
    async with Client(server, mode="2026-07-28", read_timeout_seconds=30) as client:
        async def call(tool, **args):
            reply = await client.call_tool(tool, args)
            assert not reply.is_error, reply
            return reply.structured_content

        runtime = (await call("runtime.open", url=url, operation_id="open"))["runtime_id"]
        yield partial(call, runtime_id=runtime)


@asynccontextmanager
async def form_request_page(command, tmp_path, url):
    browser = JobBrowser(tmp_path, url, lambda: None)

    async def call(tool, **args):
        reply = await browser.call(tool, args)
        assert "result" in reply, reply
        return reply["result"]

    try:
        yield call
    finally:
        browser.stop()
        await browser.closed.wait()


async def use_navigated_page(call, site):
    """Navigate, use page tools for a while, and return what the page saw."""
    async def document(path):
        while True:
            for frame in (await call("page.info"))["frames"]:
                if frame["frame_id"] == "main" and frame.get("ready") and frame["url"] == site + path:
                    return frame["document_id"]
            await asyncio.sleep(0.05)

    await call("page.navigate", document_id=await document("/"), operation_id="navigate",
               action="goto", url=site + "/second.html")
    page = await document("/second.html")
    for number in range(SECONDS_IN_USE * 2):
        await asyncio.sleep(0.5)
        reply = await call("page.evaluate", document_id=page, operation_id=f"look-{number}",
                           script="() => ({state: document.visibilityState, ticks, hidden})")
    return reply["result"]["value"] if "value" in reply["result"] else reply["result"]


@pytest.mark.anyio
@pytest.mark.skipif(TABBRAID is None, reason="Install the browser extra.")
@pytest.mark.parametrize("kind", ["chat", "scheduled", "form request", "chat without the option"])
async def test_a_navigated_page_stays_visible_while_it_is_used(tmp_path, monkeypatch, site, kind):
    if KEEP_VISIBLE not in await browser_args(TABBRAID, tmp_path):
        pytest.skip("This TabBraid does not have the keep-visible option.")
    command = TABBRAID
    if kind == "chat without the option":
        command = launcher(tmp_path, "[--mcp-stdio]", f'exec "{TABBRAID}" "$@"')
    monkeypatch.setenv("TOBBYINBOX_TABBRAID", command)
    opened = {
        "form request": form_request_page,
        "scheduled": partial(agent_page, "scheduled_mcp"),
    }.get(kind, partial(agent_page, "browser_mcp"))
    async with asyncio.timeout(60), opened(command, tmp_path, site + "/") as call:
        seen = await use_navigated_page(call, site)
    if kind == "chat without the option":
        # The comparison: TabBraid hides the page although it is in use.
        assert seen["hidden"] > 0, seen
    else:
        assert seen["state"] == "visible" and seen["hidden"] == 0, seen
        assert seen["ticks"] > SECONDS_IN_USE * 5, seen
