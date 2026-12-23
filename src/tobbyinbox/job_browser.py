"""Run a separate TabBraid for each form request a Secret Holder does in a temporary profile."""

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
import logging
import os
from pathlib import Path
import secrets
import shutil
from tempfile import mkdtemp
import time

import anyio
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from tobbyinbox.browser import tabbraid_command
from tobbyinbox.mailbox import Mailbox

logger = logging.getLogger(__name__)

# The page tools a Holder may use. operation.status tells a Holder that lost a reply what happened.
HOLDER_TOOLS = frozenset({
    "page.info", "page.read", "page.evaluate", "page.click", "page.type", "page.key", "page.scroll",
    "page.navigate", "page.diagnostics", "operation.status",
})
# The page may have tried to open a window during these, or since the call before.
WINDOW_TOOLS = frozenset({"page.click", "page.key", "page.evaluate", "page.info", "page.read"})
OPEN_SECONDS = 45
# TabBraid ends every call within 60 seconds by itself.
CALL_SECONDS = 75


def browsers_path(state: Path) -> Path:
    return state / "job-browsers"


def delete_directory(directory: Path) -> None:
    """Delete a browser's files. Never raises.

    A process of that browser that is still exiting can add a file meanwhile, so it tries again.
    """
    for attempt in range(5):
        if attempt:
            time.sleep(0.2)
        shutil.rmtree(directory, ignore_errors=True)
        if not directory.exists():
            return
    logger.error("Could not delete a temporary browser's files in %s.", directory)


class BrowserLost(Exception):
    """The browser stopped or never opened its page."""


class JobBrowser:
    """One browser with its own process, profile and cache, from the claim to the end of a job.

    `lost` is called if it stops by itself. Nothing here logs an exception, because its text can
    contain an address or a value from the page.
    """

    def __init__(self, parent: Path, url: str, lost: Callable[[], None]) -> None:
        self.url = url
        self.closed = asyncio.Event()
        self._lost = lost
        self._ready = asyncio.Event()
        self._scope = anyio.CancelScope()
        self._stopping = False
        self._session: ClientSession | None = None
        self._runtime_id = ""
        self._diagnostics_cursor = 0
        self._directory = Path(mkdtemp(prefix="job-", dir=parent))
        self._running = asyncio.create_task(self._run())

    def stop(self) -> None:
        """Close the browser and delete its files. `closed` is set when both are done."""
        self._stopping = True
        self._scope.cancel()

    async def call(self, tool: str, args: dict) -> dict:
        """Run one TabBraid tool once the page is open, and return what the Holder gets for it.

        `result` is TabBraid's answer, unchanged. If the tool failed, `error` is TabBraid's code,
        such as stale_document. Raises BrowserLost if the browser is gone, which ends the job.
        """
        await self._ready.wait()
        try:
            failed, data = await self._call(tool, args)
            reply = {"error": data["error"]["code"], "result": data} if failed else {"ok": True, "result": data}
            if tool in WINDOW_TOOLS and await self._window_blocked():
                reply["popup_blocked"] = True
        except Exception:
            self._scope.cancel()
            await self.closed.wait()
            raise BrowserLost from None
        return reply

    async def _call(self, tool: str, args: dict) -> tuple[bool, dict]:
        if self._stopping or self._session is None:
            raise BrowserLost
        if tool.startswith("page."):
            args = {**args, "runtime_id": self._runtime_id}
        reply = await self._session.call_tool(tool, args, read_timeout_seconds=CALL_SECONDS)
        if not isinstance(reply.structured_content, dict):
            raise BrowserLost
        return bool(reply.is_error), reply.structured_content

    async def _window_blocked(self) -> bool:
        """Whether the page tried to open a window since the last time this was asked.

        TabBraid refuses the window but reports the click as done. Its only trace is a warning.
        """
        while True:
            failed, data = await self._call("page.diagnostics", {"cursor": self._diagnostics_cursor})
            if failed:
                return False
            self._diagnostics_cursor = data["next_cursor"]
            if any(str(entry.get("message", "")).endswith("(pop-up blocked)") for entry in data["entries"]):
                return True
            if not data["has_more"]:
                return False

    async def _run(self) -> None:
        server = StdioServerParameters(
            command=tabbraid_command(), args=["--mcp-stdio", "--profile", str(self._directory / "profile")],
            # Fetched pages and request addresses go to the cache, so it must go with the profile.
            env={"XDG_CACHE_HOME": str(self._directory / "cache")},
        )
        try:
            # Cancelling the scope, unlike cancelling the task, lets stdio_client stop the process first.
            # TabBraid prints its viewer's access token on stderr.
            with self._scope, open(os.devnull, "w") as discarded:
                async with stdio_client(server, errlog=discarded) as streams, ClientSession(*streams) as session:
                    with anyio.fail_after(OPEN_SECONDS):
                        await session.initialize()
                        opened = await session.call_tool(
                            "runtime.open", {"url": self.url, "operation_id": secrets.token_hex(16)})
                    if not opened.is_error:
                        self._runtime_id = opened.structured_content["runtime_id"]
                        self._session = session
                        self._ready.set()
                        await anyio.sleep_forever()
        except Exception:
            pass  # `lost` reports it, without the text.
        finally:
            self._session = None
            self._ready.set()
            await asyncio.to_thread(delete_directory, self._directory)
            self.closed.set()
            if not self._stopping:
                self._lost()


@asynccontextmanager
async def job_browsers(mailbox: Mailbox, state: Path) -> AsyncIterator[None]:
    """Give the mailbox temporary browsers while the server runs. None is left when this ends."""
    parent = browsers_path(state)
    parent.mkdir(mode=0o700, exist_ok=True)
    # A server that was killed could not delete these. Their processes ended with it.
    for leftover in list(parent.iterdir()):
        await asyncio.to_thread(delete_directory, leftover)
    running: set[JobBrowser] = set()

    def open_browser(url: str, lost: Callable[[], None]) -> JobBrowser:
        browser = JobBrowser(parent, url, lost)
        running.add(browser)
        browser._running.add_done_callback(lambda _: running.discard(browser))
        return browser

    mailbox.open_browser = open_browser
    try:
        yield
    finally:
        mailbox.open_browser = None
        mailbox.fail_claimed()
        for browser in list(running):
            browser.stop()
            await browser.closed.wait()
