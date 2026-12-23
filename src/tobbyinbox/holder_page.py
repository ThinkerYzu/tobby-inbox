"""What a Secret Holder can do with a browser page, whichever process that browser belongs to."""

from collections.abc import Awaitable, Callable
import hashlib
import secrets

from mcp import types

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


class BrowserLost(Exception):
    """The browser stopped or never opened its page."""


class HolderPage:
    """One open TabBraid page for one job. `call_tool` sends a call to the browser that has it."""

    def __init__(
        self, call_tool: Callable[[str, dict], Awaitable[types.CallToolResult]], runtime_id: str,
    ) -> None:
        self._call_tool = call_tool
        self._runtime_id = runtime_id
        self._diagnostics_cursor = 0
        self._operation_key = secrets.token_hex(16)

    async def call(self, tool: str, args: dict) -> dict:
        """Run one of HOLDER_TOOLS and return what the Holder gets for it.

        `result` is TabBraid's answer. If the tool failed, `error` is TabBraid's code, such as
        stale_document. Raises an exception, whose text must not be logged, if the browser is gone.
        """
        given = args.get("operation_id")
        if isinstance(given, str) and 1 <= len(given) <= 128:
            # TabBraid returns the old outcome for a known ID instead of acting again. In the
            # agent's browser the agent may have used the same one.
            args = {**args, "operation_id": hashlib.sha256(f"{self._operation_key}\0{given}".encode()).hexdigest()}
        failed, data = await self._call(tool, args)
        if "operation_id" in data and given is not None:
            data = {**data, "operation_id": given}
        reply = {"error": data["error"]["code"], "result": data} if failed else {"ok": True, "result": data}
        if tool in WINDOW_TOOLS and await self.window_blocked():
            reply["popup_blocked"] = True
        return reply

    async def window_blocked(self) -> bool:
        """Whether the page tried to open a window since the last time this was asked.

        TabBraid refuses the window but reports the click as done. Its only trace is a warning.
        """
        blocked = False
        while True:
            failed, data = await self._call("page.diagnostics", {"cursor": self._diagnostics_cursor})
            if failed:
                return blocked
            self._diagnostics_cursor = data["next_cursor"]
            blocked |= any(str(entry.get("message", "")).endswith("(pop-up blocked)") for entry in data["entries"])
            if not data["has_more"]:
                return blocked

    async def _call(self, tool: str, args: dict) -> tuple[bool, dict]:
        if tool.startswith("page."):
            args = {**args, "runtime_id": self._runtime_id}
        reply = await self._call_tool(tool, args)
        if not isinstance(reply.structured_content, dict):
            raise BrowserLost
        return bool(reply.is_error), reply.structured_content
