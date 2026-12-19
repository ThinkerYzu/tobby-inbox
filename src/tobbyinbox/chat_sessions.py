"""Keep new chat sessions discoverable before their first turn is stored."""

import asyncio
from hashlib import sha256
from pathlib import Path

from r2d2box import (
    AgentConfig, AgentHost, AgentProxy, FileTranscriptStore, ProxyStartError, Session, SessionInfo, SubmitRejected,
)

from tobbyinbox.browser import BrowserAgentConfig

CHAT_TOPIC = "inbox"
MAIN_SESSION = "main"
SESSION_COOKIE = "tobbyinbox_session"
BROWSER_READY_TIMEOUT = 12
CODEX_SIGN_IN_MESSAGE = (
    "Codex is not signed in with a ChatGPT account. Quit TobbyInbox, then run it in a terminal "
    "with --sign-in to sign in again."
)
CHAT_OPENING_PROMPT = (
    "Open the user profile with library.open and welcome the user. If any essential profile "
    "questions are unanswered, present the short questionnaire. Otherwise, briefly ask what "
    "the user would like help with. Use only the profile read tool in this opening turn."
)


class ChatTranscriptStore(FileTranscriptStore):
    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self._created = root / ".created"

    def _markers(self, topic: str) -> Path:
        return self._created / sha256(topic.encode()).hexdigest()

    def _marker(self, topic: str, session: str) -> Path:
        return self._markers(topic) / sha256(session.encode()).hexdigest()

    def remember(self, topic: str, session: str) -> None:
        marker = self._marker(topic, session)
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(session, encoding="utf-8")

    async def list_sessions(self, topic: str) -> list[SessionInfo]:
        sessions = {info.session: info for info in await super().list_sessions(topic)}
        for marker in self._markers(topic).glob("*"):
            try:
                name = marker.read_text(encoding="utf-8")
                if name and name not in sessions:
                    sessions[name] = SessionInfo(name, marker.stat().st_mtime)
            except FileNotFoundError:
                continue
        return sorted(sessions.values(), key=lambda info: info.last_active, reverse=True)

    async def clear(self, topic: str, session: str) -> None:
        await super().clear(topic, session)
        self._marker(topic, session).unlink(missing_ok=True)


class ChatHost(AgentHost):
    store: ChatTranscriptStore

    def __init__(self, agent_config, *, build_prompt, store: ChatTranscriptStore, opening_prompt=None) -> None:
        super().__init__(agent_config, build_prompt=build_prompt, store=store, opening_prompt=opening_prompt)
        self._profile_lock = asyncio.Lock()
        self._profile_owner: Session | None = None

    async def create_session(self, topic: str) -> Session:
        session = await super().create_session(topic)
        self.store.remember(topic, session.name)
        return session

    async def start_proxy(self, config: AgentConfig, resume: str | None, tag: str) -> AgentProxy:
        try:
            proxy = await super().start_proxy(config, resume, tag)
        except ProxyStartError as error:
            # agent-proxy refuses a missing or non-ChatGPT login before `ready`. Rejecting
            # the prompt also keeps r2d2box from replacing the saved thread with a new one.
            if config.agent == "codex" and "not ChatGPT" in str(error):
                raise SubmitRejected(CODEX_SIGN_IN_MESSAGE) from error
            raise
        if not isinstance(config, BrowserAgentConfig) or config.browser_ready is None:
            return proxy

        # Claude snapshots its tools before UserPromptSubmit can wait for them.
        try:
            async with asyncio.timeout(BROWSER_READY_TIMEOUT):
                while proxy.alive and not config.browser_ready.is_file():
                    await asyncio.sleep(0.05)
            if not proxy.alive:
                raise SubmitRejected("The agent stopped before TabBraid finished loading. Please try again.")
        except TimeoutError as error:
            await proxy.close()
            raise SubmitRejected("TabBraid did not finish loading its tools. Please try again.") from error
        except BaseException:
            await proxy.close()
            raise
        return proxy

    async def handoff_profile(
        self, recipient: tuple[str, str] | None, *, preserve_current: bool = False,
    ) -> None:
        """Yield the shared browser profile to a submitting chat or to sign-in."""
        async with self._profile_lock:
            target = None
            if recipient is not None:
                topic, name = recipient
                target = next(
                    (session for session in self.live_sessions(topic) if session.name == name), None
                )
                if target is None:
                    raise SubmitRejected("This chat session has closed. Reopen it and try again.")

            owner = self._profile_owner
            if owner is target:
                return
            if owner is not None:
                if owner.active or (preserve_current and owner.process_alive):
                    raise SubmitRejected("A chat is using the browser profile. Let its turn finish.")
                await owner.stop_process()

            self._profile_owner = target
