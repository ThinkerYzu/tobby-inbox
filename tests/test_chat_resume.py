"""Chat sessions continue their backend conversation after a server restart."""

import asyncio
import json

import pytest
from r2d2box import AgentConfig, AgentHost
from r2d2box.store import Turn

from tobbyinbox.chat_sessions import CHAT_TOPIC, ChatHost, ChatTranscriptStore


class FakeProxy:
    """The part of AgentProxy a Session uses while no turn runs."""

    def __init__(self, agent: str, session_id: str) -> None:
        self.agent = agent
        self.session_id = session_id
        self.alive = True
        self.returncode = None
        self._closed = asyncio.Event()

    async def messages(self):
        await self._closed.wait()
        return
        yield

    async def close(self) -> None:
        self.alive = False
        self._closed.set()


class Backend:
    """Stands in for agent-proxy: records each resume id and mints a new id when none is given."""

    def __init__(self) -> None:
        self.agent = "claude"
        self.resumes: list[str | None] = []
        self.count = 0

    def config(self, topic, session):
        return AgentConfig(agent=self.agent)

    async def start(self, config, resume, tag):
        self.resumes.append(resume)
        self.count += 1
        return FakeProxy(config.agent, resume or f"{config.agent}-{self.count}")


@pytest.fixture
def backend(monkeypatch):
    backend = Backend()
    monkeypatch.setattr(AgentHost, "start_proxy", backend.start)
    return backend


async def start(store, backend, name="main"):
    """Run one server lifetime: attach to `name` and start its agent once."""
    host = ChatHost(backend.config, build_prompt=None, store=store)
    try:
        session = await host.session(CHAT_TOPIC, name)
        await session._ensure_started()
        return session.agent, session.agent_session_id
    finally:
        await host.close()


@pytest.mark.anyio
@pytest.mark.parametrize("agent", ["claude", "codex", "opencode"])
async def test_restart_resumes_the_same_backend_conversation(tmp_path, backend, agent):
    backend.agent = agent
    first = await start(ChatTranscriptStore(tmp_path), backend)
    second = await start(ChatTranscriptStore(tmp_path), backend)

    assert first == (agent, f"{agent}-1")
    assert backend.resumes == [None, f"{agent}-1"]
    assert second == first


@pytest.mark.anyio
async def test_backend_switch_after_restart_starts_fresh_and_is_remembered(tmp_path, backend):
    await start(ChatTranscriptStore(tmp_path), backend)
    backend.agent = "codex"
    switched = await start(ChatTranscriptStore(tmp_path), backend)
    again = await start(ChatTranscriptStore(tmp_path), backend)

    assert backend.resumes == [None, None, "codex-2"]
    assert switched == again == ("codex", "codex-2")


@pytest.mark.anyio
async def test_sessions_keep_separate_backend_conversations(tmp_path, backend):
    store = ChatTranscriptStore(tmp_path)
    await start(store, backend, "main")
    await start(store, backend, "other")
    assert store.load_agent(CHAT_TOPIC, "main") == ("claude", "claude-1")
    assert store.load_agent(CHAT_TOPIC, "other") == ("claude", "claude-2")


@pytest.mark.anyio
async def test_state_from_before_the_backend_record_loads_and_then_resumes(tmp_path, backend):
    # Layout written by earlier releases: transcripts and .created markers only.
    old = ChatTranscriptStore(tmp_path)
    await old.append_turn(CHAT_TOPIC, "main", Turn(id="t-1", user="Earlier question"))
    old.remember(CHAT_TOPIC, "empty")
    assert not (tmp_path / ".agents").exists()

    store = ChatTranscriptStore(tmp_path)
    listing = {info.session for info in await store.list_sessions(CHAT_TOPIC)}
    assert listing == {"main", "empty"}
    assert [turn.user for turn in await store.read_turns(CHAT_TOPIC, "main")] == ["Earlier question"]
    assert await start(store, backend) == ("claude", "claude-1")

    reopened = ChatTranscriptStore(tmp_path)
    assert {info.session for info in await reopened.list_sessions(CHAT_TOPIC)} == listing
    assert await start(reopened, backend) == ("claude", "claude-1")
    assert backend.resumes == [None, "claude-1"]
    assert len(list((tmp_path / ".agents").rglob("*.json"))) == 1


@pytest.mark.anyio
@pytest.mark.parametrize("content", ["{not json", "[]", '{"agent": "claude"}', '{"agent": "", "id": "x"}'])
async def test_unreadable_backend_record_starts_fresh(tmp_path, backend, content):
    store = ChatTranscriptStore(tmp_path)
    store.save_agent(CHAT_TOPIC, "main", "claude", "old")
    path = next((tmp_path / ".agents").rglob("*.json"))
    path.write_text(content, encoding="utf-8")

    assert await start(store, backend) == ("claude", "claude-1")
    assert backend.resumes == [None]
    assert json.loads(path.read_text(encoding="utf-8")) == {"agent": "claude", "id": "claude-1"}


@pytest.mark.anyio
async def test_deleting_a_session_forgets_its_backend_conversation(tmp_path, backend):
    store = ChatTranscriptStore(tmp_path)
    await start(store, backend)
    host = ChatHost(backend.config, build_prompt=None, store=store)
    await host.close_session(CHAT_TOPIC, "main", clear=True)

    assert store.load_agent(CHAT_TOPIC, "main") == (None, None)
    assert await start(store, backend) == ("claude", "claude-2")
