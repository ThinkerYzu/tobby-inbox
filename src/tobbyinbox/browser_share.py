"""Register an agent-owned TabBraid viewer with the local TobbyInbox app."""

import asyncio
from contextlib import asynccontextmanager
import json
from pathlib import Path

from mcp import types


class BrowserShare:
    """The agent's open page, and its live view in the app when `socket` is given."""

    def __init__(self, socket: Path | None) -> None:
        self.socket = socket
        self.lock = asyncio.Lock()
        self.runtime_id: str | None = None
        self.viewer_url: str | None = None
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None

    def close(self) -> None:
        if self._writer is not None:
            self._writer.close()
        self._reader = self._writer = None

    @property
    def registered(self) -> bool:
        if self._reader is not None and not self._reader.at_eof():
            return True
        self.close()
        return False

    @staticmethod
    async def _request(reader, writer, message: dict) -> dict:
        async with asyncio.timeout(7):
            writer.write(json.dumps(message, ensure_ascii=False).encode() + b"\n")
            await writer.drain()
            reply = json.loads(await reader.readline())
        if "error" in reply:
            raise ValueError(reply["error"])
        return reply

    async def _command(self, action: str, **fields) -> dict:
        assert self._reader is not None and self._writer is not None
        try:
            return await self._request(self._reader, self._writer, {"action": action, **fields})
        except (OSError, TimeoutError, json.JSONDecodeError, asyncio.CancelledError) as error:
            self.close()
            if isinstance(error, asyncio.CancelledError):
                raise
            raise ValueError("TobbyInbox lost the shared browser connection.") from error

    @asynccontextmanager
    async def agent_access(self):
        reader = self._reader if self.registered else None
        if reader is not None:
            await self._command("agent_begin")
        try:
            yield
        finally:
            if reader is not None and self._reader is reader:
                try:
                    await self._command("agent_end")
                except ValueError:
                    self.close()

    async def start(self, runtime_id: str, instructions: str, *, login_run: str | None = None) -> str:
        if runtime_id != self.runtime_id or not self.viewer_url:
            raise ValueError("Open the page with runtime.open before sharing it.")
        if self.registered:
            return (await self._command("reopen", instructions=instructions))["url"]

        writer = None
        try:
            async with asyncio.timeout(7):
                reader, writer = await asyncio.open_unix_connection(self.socket)
            reply = await self._request(reader, writer, {
                **({"login_run": login_run} if login_run else {}),
                "viewer_url": self.viewer_url, "instructions": instructions,
            })
            url = reply["url"]
            self._reader, self._writer = reader, writer
            return url
        except (OSError, TimeoutError, json.JSONDecodeError, KeyError) as error:
            raise ValueError("TobbyInbox could not open the shared viewer.") from error
        finally:
            if writer is not None and writer is not self._writer:
                writer.close()

    def track_page(self, name: str, reply: types.CallToolResult) -> None:
        """Follow which page is open from a TabBraid tool's reply."""
        data = reply.structured_content
        if reply.is_error or data is None:
            return
        if name == "runtime.open":
            if self.runtime_id != data.get("runtime_id"):
                self.close()
            self.runtime_id = data.get("runtime_id")
            self.viewer_url = data.get("viewer_url")
        elif name == "runtime.close":
            self.close()
            self.runtime_id = self.viewer_url = None

    def filter_reply(self, name: str, reply: types.CallToolResult) -> types.CallToolResult:
        """Track the page and hide the private viewer address from the agent."""
        self.track_page(name, reply)
        data = reply.structured_content
        if reply.is_error or data is None or name not in ("runtime.open", "runtime.close", "operation.status"):
            return reply

        def without_viewer(value):
            if isinstance(value, dict):
                return {key: without_viewer(item) for key, item in value.items() if key != "viewer_url"}
            if isinstance(value, list):
                return [without_viewer(item) for item in value]
            return value

        filtered = without_viewer(data)
        return reply.model_copy(update={
            "structured_content": filtered,
            "content": [types.TextContent(type="text", text=json.dumps(filtered, ensure_ascii=False))],
        })


def share_tools(upstream: list[types.Tool]) -> list[types.Tool]:
    tools = []
    for item in upstream:
        if item.name == "runtime.open":
            schema = item.output_schema
            if schema:
                schema = {
                    **schema,
                    "properties": {key: value for key, value in schema["properties"].items() if key != "viewer_url"},
                    "required": [key for key in schema["required"] if key != "viewer_url"],
                }
            item = item.model_copy(update={
                "output_schema": schema,
                "description": "Open an HTTP(S) page in the empty runtime slot. Returns runtime and "
                               "document IDs. Use browser.share to let the user interact with the page.",
            })
        tools.append(item)
    return tools
