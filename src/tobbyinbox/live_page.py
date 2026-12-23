"""Hand the agent's own browser page to a Secret Holder and take it back clean or closed."""

import asyncio
from contextlib import suppress
import secrets
from typing import Protocol

from mcp import types

from tobbyinbox.browser_share import BrowserShare
from tobbyinbox.holder_page import CALL_SECONDS, OPEN_SECONDS, BrowserLost, HolderPage

SETTLE_SECONDS = 10
CLEAR_SECONDS, CLEAR_LOAD_MS = 30, 20_000

INJECTED = (
    "page_injected: A script was sent into this page, by page.evaluate or a saved script, so it cannot be handed "
    "over. Call page.clear_history, then page.navigate with action reload, and ask again. A reload loses unsaved "
    "input, so fill it in again without scripts. Read the page with page.read."
)
UNSETTLED = "The page is still loading or not answering. Wait for it, or close it with runtime.close, and ask again."
NO_RECORD = ("This TabBraid version does not record whether a script was sent into the page, so form requests are not "
             "available. Use browser.share.")


class BrowserUnavailable(ValueError):
    """The agent's browser cannot start. The text is safe to show to the agent."""


class Browser(Protocol):
    async def call_tool(self, name: str, args: dict) -> types.CallToolResult: ...

    async def aclose(self) -> None: ...


def main_document(info: dict) -> str:
    return next(frame["document_id"] for frame in info["frames"] if frame["frame_id"] == "main")


class LivePage:
    """The agent's browser during a form request. Its tool gateway keeps the agent out meanwhile.

    No exception from the browser is passed on or logged, because its text can contain an
    address or a value from the page.
    """

    def __init__(self, browser: Browser, share: BrowserShare) -> None:
        self._browser = browser
        self._share = share
        self._url = ""
        self._holder: HolderPage | None = None
        self._turn = asyncio.Lock()

    async def check(self, url: str) -> None:
        """Raise ValueError, with text for the agent, unless its page can be handed over.

        Call it once the agent is locked out. `url` is opened for the Holder if no page is open.
        """
        self._url, self._holder = url, None
        try:
            runtime_id = await self._runtime_id()
            info = await self._settled(runtime_id) if runtime_id else {"injected": False}
        except TimeoutError as error:
            raise ValueError(UNSETTLED) from error
        except BrowserUnavailable:
            raise
        except Exception:
            # The browser died, so there is no page. A new one starts when it is needed.
            with suppress(Exception):
                await self.close()
            return
        if "injected" not in info:
            raise ValueError(NO_RECORD)
        if info["injected"] is not False:
            raise ValueError(INJECTED)

    async def call(self, tool: str, args: dict) -> dict:
        """Run one page tool for the Holder, after those before it. Raises BrowserLost if the browser is gone."""
        async with self._turn:
            try:
                if self._holder is None:
                    holder = HolderPage(self._call, await self._runtime_id() or await self._open(self._url))
                    # Skip the warnings about windows the agent tried to open.
                    await holder.window_blocked()
                    self._holder = holder
                return await self._holder.call(tool, args)
            except Exception:
                raise BrowserLost from None

    async def clear(self, url: str) -> bool:
        """Leave the browser at `url` with nothing of the Holder's pages in it.

        Returns False if any step failed. The caller must then close the browser.
        """
        try:
            async with asyncio.timeout(CLEAR_SECONDS), self._turn:
                self._holder = None
                runtime_id = await self._runtime_id()
                if runtime_id is None:
                    runtime_id, before = await self._open(url), None
                else:
                    before = main_document(await self._settled(runtime_id))
                    await self._data("page.navigate", runtime_id=runtime_id, document_id=before, action="goto",
                                     url=url, operation_id=secrets.token_hex(16), timeout_ms=CLEAR_LOAD_MS)
                document = main_document(await self._settled(runtime_id))
                # A change of only the #fragment keeps the document, with everything in it.
                if document == before:
                    return False
                await self._data("page.clear_history", runtime_id=runtime_id, document_id=document)
                return True
        except Exception:
            return False

    async def close(self) -> None:
        """Stop the browser. Its process is gone afterwards even if this raises."""
        self._holder = None
        self._share.close()
        self._share.runtime_id = self._share.viewer_url = None
        await self._browser.aclose()

    async def _call(self, tool: str, args: dict, seconds: float = CALL_SECONDS) -> types.CallToolResult:
        async with asyncio.timeout(seconds):
            return await self._browser.call_tool(tool, args)

    async def _data(self, tool: str, **args) -> dict:
        reply = await self._call(tool, args)
        if reply.is_error or not isinstance(reply.structured_content, dict):
            raise BrowserLost
        return reply.structured_content

    async def _runtime_id(self) -> str | None:
        # Asked each time, because the agent can have cancelled a runtime.open that still succeeded.
        runtimes = (await self._data("runtime.list"))["runtimes"]
        return runtimes[0]["runtime_id"] if runtimes else None

    async def _open(self, url: str) -> str:
        reply = await self._call(
            "runtime.open", {"url": url, "operation_id": secrets.token_hex(16)}, OPEN_SECONDS)
        self._share.track_page("runtime.open", reply)
        if reply.is_error:
            raise BrowserLost
        return reply.structured_content["runtime_id"]

    async def _settled(self, runtime_id: str) -> dict:
        """page.info once no other document is on its way. Raises TimeoutError if one still is."""
        async with asyncio.timeout(SETTLE_SECONDS):
            while True:
                info = await self._data("page.info", runtime_id=runtime_id)
                if not info.get("navigation") and any(
                        frame["frame_id"] == "main" and frame.get("ready") for frame in info["frames"]):
                    return info
                await asyncio.sleep(0.1)
