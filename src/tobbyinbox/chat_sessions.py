"""Keep new chat sessions discoverable before their first turn is stored."""

import asyncio
from hashlib import sha256
import json
import logging
import os
from pathlib import Path
import time

from r2d2box import (
    AgentConfig, AgentHost, AgentProxy, FileTranscriptStore, ProxyStartError, Session, SessionInfo, SubmitRejected,
)

from tobbyinbox.browser import BrowserAgentConfig
from tobbyinbox.mailbox import Mailbox, RequestError
from tobbyinbox.script_reminder import SiteRequests

_log = logging.getLogger(__name__)

CHAT_TOPIC = "inbox"
MAIN_SESSION = "main"
# Every instance on a host shared this name. Read it only until the browser has the instance's own cookie.
OLD_LAST_CHAT_COOKIE = "tobbyinbox_session"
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
        self._agents = root / ".agents"
        self.site_requests = SiteRequests(root)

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

    def _agent_file(self, topic: str, session: str) -> Path:
        return (self._agents / sha256(topic.encode()).hexdigest()
                / f"{sha256(session.encode()).hexdigest()}.json")

    def save_agent(self, topic: str, session: str, agent: str, agent_session_id: str) -> None:
        """Record which backend conversation a chat session continues after a restart.

        Written to a temporary file and renamed, so a crash mid-write leaves the
        previous record rather than a truncated one.
        """
        path = self._agent_file(topic, session)
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        temporary.write_text(json.dumps({"agent": agent, "id": agent_session_id}), encoding="utf-8")
        os.replace(temporary, path)

    def load_agent(self, topic: str, session: str) -> tuple[str | None, str | None]:
        """The saved (backend, conversation id) of a chat session, or (None, None).

        State from before this record existed has no file and starts a new backend
        conversation, as it always did. An unreadable record costs only the resume.
        """
        path = self._agent_file(topic, session)
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
            agent, agent_session_id = record["agent"], record["id"]
        except FileNotFoundError:
            return None, None
        except (OSError, ValueError, TypeError, KeyError) as error:
            _log.warning("ignoring unreadable backend record %s: %s", path, error)
            return None, None
        if not (isinstance(agent, str) and agent and isinstance(agent_session_id, str) and agent_session_id):
            _log.warning("ignoring incomplete backend record %s", path)
            return None, None
        return agent, agent_session_id

    async def clear(self, topic: str, session: str) -> None:
        await super().clear(topic, session)
        self._marker(topic, session).unlink(missing_ok=True)
        self._agent_file(topic, session).unlink(missing_ok=True)
        if topic == CHAT_TOPIC:
            self.site_requests.forget(session)


class ChatHost(AgentHost):
    store: ChatTranscriptStore

    def __init__(
        self, agent_config, *, build_prompt, store: ChatTranscriptStore, opening_prompt=None,
        requests: Mailbox | None = None,
    ) -> None:
        super().__init__(agent_config, build_prompt=build_prompt, store=store, opening_prompt=opening_prompt)
        self.requests = requests or Mailbox()
        self._profile_lock = asyncio.Lock()
        self._profile_owner: Session | None = None
        # r2d2box labels each start "topic/session"; map it back without parsing.
        self._sessions_by_tag: dict[str, tuple[str, str]] = {}

    async def create_session(self, topic: str) -> Session:
        session = await super().create_session(topic)
        self.store.remember(topic, session.name)
        return session

    def _make(self, topic: str, name: str) -> Session:
        # r2d2box keeps a session's backend conversation id in memory only. Seed
        # it from the store so a chat continues the same Claude session, Codex
        # thread or OpenCode session after a server restart. r2d2box's own logic
        # then applies unchanged: a failed resume is retried, then starts fresh,
        # and a session whose saved backend differs from the configured one
        # starts a new conversation instead of resuming a foreign id.
        session = super()._make(topic, name)
        self._sessions_by_tag[f"{topic}/{name}"] = (topic, name)
        session.agent, session.agent_session_id = self.store.load_agent(topic, name)
        return session

    async def start_proxy(self, config: AgentConfig, resume: str | None, tag: str) -> AgentProxy:
        proxy = await self._start_ready_proxy(config, resume, tag)
        # Session adopts this proxy's id as soon as start_proxy returns, so save it now.
        key = self._sessions_by_tag.get(tag)
        if key is None:
            return proxy
        try:
            self.store.save_agent(*key, proxy.agent, proxy.session_id)
        except OSError:
            _log.exception("could not save the backend conversation of %s", tag)
        return proxy

    async def _start_ready_proxy(self, config: AgentConfig, resume: str | None, tag: str) -> AgentProxy:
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

    async def evict_idle(self) -> int:
        """Stop idle agents, except one whose chat has an open form request.

        Stopping it would close the browser page the request is about. The idle time starts
        again when the request ends, so the owner still finds the page afterwards.
        """
        for session in self.live_sessions(CHAT_TOPIC):
            if self.requests.open_job(session.name):
                session.last_active = time.monotonic()
        return await super().evict_idle()

    async def handoff_profile(
        self, recipient: tuple[str, str] | None, *, preserve_current: bool = False,
    ) -> None:
        """Yield the shared browser profile to a submitting chat or to sign-in.

        A form request of the previous chat is cancelled if it is still waiting. If a Holder
        has claimed it, this raises SubmitRejected and the previous chat keeps the profile.
        """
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
                try:
                    self.requests.release_main()
                except RequestError as error:
                    raise SubmitRejected(str(error)) from error
                await owner.stop_process()

            self._profile_owner = target
