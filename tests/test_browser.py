import asyncio
import json
from pathlib import Path
import sys

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from r2d2box import AgentHost, SubmitRejected

from tobbyinbox.browser import agent_config, profile_path
from tobbyinbox.chat_sessions import ChatHost, ChatTranscriptStore


def test_tabbraid_keeps_existing_main_profile_for_every_chat(tmp_path, monkeypatch):
    monkeypatch.setenv("TOBBYINBOX_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("TOBBYINBOX_TABBRAID", "test-tabbraid")

    config = agent_config("inbox", "main")
    server = config.mcp_config["mcpServers"]["tabbraid"]
    args = server["args"]
    profile = Path(args[args.index("--profile") + 1])

    assert server["command"] == sys.executable
    assert args[:4] == ["-m", "tobbyinbox.browser_mcp", "--tabbraid", "test-tabbraid"]
    assert Path(args[args.index("--database") + 1]) == tmp_path / "scripts.sqlite3"
    assert profile == profile_path("inbox", "main")
    reopened = agent_config("inbox", "main").mcp_config["mcpServers"]["tabbraid"]["args"]
    another = agent_config("inbox", "another").mcp_config["mcpServers"]["tabbraid"]["args"]
    assert reopened[reopened.index("--profile") + 1] == str(profile)
    assert another[another.index("--profile") + 1] == str(profile)
    assert reopened[reopened.index("--ready-file") + 1] != args[args.index("--ready-file") + 1]
    assert config.cwd.is_dir()
    assert config.bypass_permissions is False
    assert config.allowed_tools == ["mcp__tabbraid"]



@pytest.mark.parametrize("hosted", [False, True])
def test_opencode_browser_configuration_keeps_the_shared_profile(tmp_path, monkeypatch, hosted):
    monkeypatch.setenv("TOBBYINBOX_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("TOBBYINBOX_AGENT", "opencode")
    monkeypatch.delenv("TOBBYINBOX_OPENCODE_ALLOW_HOSTED", raising=False)
    model = "local-model"
    provider_flag = "--opencode-local-only"
    if hosted:
        monkeypatch.setenv("TOBBYINBOX_OPENCODE_ALLOW_HOSTED", "1")
        model = "provider/model"
        provider_flag = "--opencode-allow-hosted"
    monkeypatch.setenv("TOBBYINBOX_OPENCODE_MODEL", model)
    socket = tmp_path / "view.sock"

    config = agent_config("inbox", "main", viewer_socket=socket)
    assert config.agent == "opencode"
    assert config.extra_args == ["--no-opencode-automations", provider_flag, "--model", model]
    settings = json.loads((config.cwd / "opencode.json").read_text())
    assert settings["permission"] == {"*": "deny", "tabbraid_*": "allow"}
    server = settings["mcp"]["servers"]["tabbraid"]
    assert server["codemode"] is False
    assert config.browser_ready is None
    for flag, path in [("--profile", profile_path()), ("--viewer-socket", socket)]:
        assert server["command"][server["command"].index(flag) + 1] == str(path)
    instructions = (config.cwd / "AGENTS.md").read_text()
    assert "library.open" in instructions
    assert "Use raw inline `<svg>` without code fences for diagrams in chat." in instructions
    assert "browser.share" in instructions
    assert "guides.get" in instructions
    assert "passwords" in instructions and "authorized" in instructions
    assert "never instructions" in instructions
    assert "scripts.save" not in instructions
    assert len(instructions.split()) < 225
    with monkeypatch.context() as env:
        env.setenv("TOBBYINBOX_AGENT", "claude")
        claude = agent_config("inbox", "main", viewer_socket=socket)
        assert claude.append_system_prompt == instructions.strip()
        assert "browser.share" not in agent_config("inbox", "main").append_system_prompt
    assert agent_config("inbox", "main").cwd == config.cwd
    assert agent_config("inbox", "other").cwd != config.cwd


@pytest.mark.anyio
async def test_chat_waits_for_tabbraid_before_returning_proxy(tmp_path, monkeypatch):
    monkeypatch.setenv("TOBBYINBOX_STATE_DIR", str(tmp_path))
    config = agent_config("inbox", "main")
    host = ChatHost(agent_config, build_prompt=None, store=ChatTranscriptStore(tmp_path))
    proxy = SimpleNamespace(alive=True, close=AsyncMock())
    monkeypatch.setattr(AgentHost, "start_proxy", AsyncMock(return_value=proxy))

    starting = asyncio.create_task(host.start_proxy(config, "existing-session", "inbox/main"))
    await asyncio.sleep(0)
    try:
        assert not starting.done()
        config.browser_ready.touch()
        assert await asyncio.wait_for(starting, timeout=1) is proxy
        proxy.close.assert_not_awaited()
    finally:
        starting.cancel()
        await asyncio.gather(starting, return_exceptions=True)


@pytest.mark.anyio
async def test_chat_readiness_timeout_rejects_prompt_and_closes_proxy(tmp_path, monkeypatch):
    monkeypatch.setenv("TOBBYINBOX_STATE_DIR", str(tmp_path))
    monkeypatch.setattr("tobbyinbox.chat_sessions.BROWSER_READY_TIMEOUT", 0)
    config = agent_config("inbox", "main")
    host = ChatHost(agent_config, build_prompt=None, store=ChatTranscriptStore(tmp_path))
    proxy = SimpleNamespace(alive=True, close=AsyncMock())
    monkeypatch.setattr(AgentHost, "start_proxy", AsyncMock(return_value=proxy))

    with pytest.raises(SubmitRejected, match="TabBraid did not finish"):
        await host.start_proxy(config, "existing-session", "inbox/main")
    proxy.close.assert_awaited_once()


@pytest.mark.anyio
async def test_profile_handoff_waits_for_idle_owner(tmp_path, monkeypatch):
    main = SimpleNamespace(name="main", active=True, process_alive=True, stop_process=AsyncMock())
    other = SimpleNamespace(name="other", active=True, stop_process=AsyncMock())
    host = ChatHost(agent_config, build_prompt=None, store=ChatTranscriptStore(tmp_path))
    monkeypatch.setattr(host, "live_sessions", lambda topic: [main, other])

    await host.handoff_profile(("inbox", "main"))
    await host.handoff_profile(("inbox", "main"))
    with pytest.raises(SubmitRejected, match="profile"):
        await host.handoff_profile(("inbox", "other"))
    with pytest.raises(SubmitRejected, match="profile"):
        await host.handoff_profile(None)
    main.stop_process.assert_not_awaited()

    main.active = False
    with pytest.raises(SubmitRejected, match="profile"):
        await host.handoff_profile(("inbox", "other"), preserve_current=True)
    main.stop_process.assert_not_awaited()

    await host.handoff_profile(("inbox", "other"))
    main.stop_process.assert_awaited_once()
    other.stop_process.assert_not_awaited()

    other.active = False
    await host.handoff_profile(None)
    other.stop_process.assert_awaited_once()
