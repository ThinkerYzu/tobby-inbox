"""Run a separate TabBraid for each form request a Secret Holder does in a temporary profile."""

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from functools import partial
import os
from pathlib import Path
import secrets
from tempfile import mkdtemp

import anyio
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from tobbyinbox.browser import browser_args, tabbraid_command
from tobbyinbox.browser_cache import delete_directory
from tobbyinbox.holder_page import CALL_SECONDS, OPEN_SECONDS, BrowserLost, HolderPage
from tobbyinbox.mailbox import Mailbox


def browsers_path(state: Path) -> Path:
    return state / "job-browsers"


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
        self._page: HolderPage | None = None
        self._directory = Path(mkdtemp(prefix="job-", dir=parent))
        self._running = asyncio.create_task(self._run())

    def stop(self) -> None:
        """Close the browser and delete its files. `closed` is set when both are done."""
        self._stopping = True
        self._scope.cancel()

    async def call(self, tool: str, args: dict) -> dict:
        """Run one TabBraid tool once the page is open, and return what the Holder gets for it.

        Raises BrowserLost if the browser is gone, which ends the job.
        """
        await self._ready.wait()
        try:
            if self._stopping or self._page is None:
                raise BrowserLost
            return await self._page.call(tool, args)
        except Exception:
            self._scope.cancel()
            await self.closed.wait()
            raise BrowserLost from None

    async def _run(self) -> None:
        command = tabbraid_command()
        try:
            # Cancelling the scope, unlike cancelling the task, lets stdio_client stop the process first.
            # TabBraid prints its viewer's access token on stderr.
            with self._scope, open(os.devnull, "w") as discarded:
                server = StdioServerParameters(
                    command=command, args=await browser_args(command, self._directory / "profile"),
                    # Fetched pages and request addresses go to the cache, so it must go with the profile.
                    env={"XDG_CACHE_HOME": str(self._directory / "cache")},
                )
                async with stdio_client(server, errlog=discarded) as streams, ClientSession(*streams) as session:
                    with anyio.fail_after(OPEN_SECONDS):
                        await session.initialize()
                        opened = await session.call_tool(
                            "runtime.open", {"url": self.url, "operation_id": secrets.token_hex(16)})
                    if not opened.is_error:
                        self._page = HolderPage(
                            partial(session.call_tool, read_timeout_seconds=CALL_SECONDS),
                            opened.structured_content["runtime_id"])
                        self._ready.set()
                        await anyio.sleep_forever()
        except Exception:
            pass  # `lost` reports it, without the text.
        finally:
            self._page = None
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
