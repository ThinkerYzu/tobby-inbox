"""Get the chat agent to save a script when the user keeps asking for the same web work."""

from contextlib import closing
import logging
from pathlib import Path
import sqlite3

from mcp import types

from tobbyinbox.scripts import ScriptError, ScriptRegistry, service_origin

_log = logging.getLogger(__name__)

# How many requests for the same thing make it worth a saved script. The rule and the reminder use it.
REPEATED_REQUESTS = 3

SAVE_RULE = (
    "Before writing new code for a site, look for a saved script with scripts.list. "
    f"Once the user has asked for the same thing {REPEATED_REQUESTS} times in this chat, save it as a script "
    "before answering, and tell them. \"Do again\" counts as asking for the same thing. "
    "Save at once if they ask for a script or say they will need it again. "
    "A one-time look at a page needs no script."
)


class SiteRequests:
    """Counts, for each chat and site, the user requests in which the agent ran its own code there.

    The web server starts each request and the chat's gateway counts, in separate processes. The
    file keeps the count when a chat is resumed. It holds chat names, sites and numbers only.
    """

    def __init__(self, chat_directory: Path) -> None:
        self.path = chat_directory / ".site-requests.sqlite3"

    def _open(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.path, timeout=2)
        try:
            db.execute("""
                CREATE TABLE IF NOT EXISTS site_requests (
                    chat TEXT NOT NULL, origin TEXT NOT NULL,
                    requests INTEGER NOT NULL, in_current_request INTEGER NOT NULL,
                    PRIMARY KEY (chat, origin)
                )
            """)
        except BaseException:
            db.close()
            raise
        return db

    def begin(self, chat: str) -> None:
        """Start a new user request. A failure only costs a reminder, so it never stops the message."""
        if not self.path.exists():
            return
        try:
            with closing(self._open()) as db, db:
                db.execute("UPDATE site_requests SET in_current_request = 0 WHERE chat = ?", (chat,))
        except (OSError, sqlite3.Error):
            _log.exception("could not start counting a chat request")

    def count(self, chat: str, origin: str) -> int | None:
        """Count the current request for a site. Returns the new total, or None if it was counted already."""
        with closing(self._open()) as db, db:
            row = db.execute("""
                INSERT INTO site_requests VALUES (?, ?, 1, 1)
                ON CONFLICT (chat, origin) DO UPDATE SET requests = requests + 1, in_current_request = 1
                WHERE in_current_request = 0
                RETURNING requests
            """, (chat, origin)).fetchone()
        return row[0] if row else None

    def forget(self, chat: str) -> None:
        """Delete the counts of a deleted chat."""
        if self.path.exists():
            with closing(self._open()) as db, db:
                db.execute("DELETE FROM site_requests WHERE chat = ?", (chat,))


class ScriptReminder:
    """Adds a note to page.evaluate's result when the user may be asking for the same thing again."""

    def __init__(self, requests: SiteRequests, chat: str, registry: ScriptRegistry) -> None:
        self.requests = requests
        self.chat = chat
        self.registry = registry

    async def evaluate(self, browser, args: dict) -> types.CallToolResult:
        """Run page.evaluate for the agent, with a `reminder` in the result when one is due."""
        # The script may navigate away, so ask for the site first.
        origin = await self._origin(browser, args)
        reply = await browser.call_tool("page.evaluate", args)
        if origin is None or reply.is_error or reply.structured_content is None:
            return reply
        try:
            note = self._note(origin)
        except (OSError, sqlite3.Error):
            _log.exception("could not count a chat request")
            return reply
        if note is None:
            return reply
        # Clients differ in whether they show the text or the structured content to the agent.
        return reply.model_copy(update={
            "structured_content": {**reply.structured_content, "reminder": note},
            "content": [*reply.content, types.TextContent(type="text", text=note)],
        })

    @staticmethod
    async def _origin(browser, args: dict) -> str | None:
        """The site of the document that the script is for, or None if it has none."""
        runtime_id = args.get("runtime_id")
        if not isinstance(runtime_id, str):
            return None
        info = await browser.call_tool("page.info", {"runtime_id": runtime_id})
        if info.is_error:
            return None
        frame_id = args.get("frame_id", "main")
        for frame in (info.structured_content or {}).get("frames", []):
            if frame.get("frame_id") == frame_id:
                try:
                    return service_origin(frame.get("url") or "")
                except (ScriptError, ValueError):
                    return None
        return None

    def _note(self, origin: str) -> str | None:
        total = self.requests.count(self.chat, origin)
        if total is None or total < REPEATED_REQUESTS:
            return None
        names = ", ".join(script["name"] for script in self.registry.list(origin))
        saved = f"Scripts saved for this site: {names}." if names else "No script is saved for this site yet."
        return (
            f"TobbyInbox: this is user request {total} in this chat for which you ran your own code on {origin}. "
            f"{saved} If the user is asking for the same work again, check scripts.list and use a matching script, "
            "or save the steps with scripts.save before you answer, and tell the user. "
            "Keep credentials and personal data out of the script. If the work is different, ignore this."
        )
