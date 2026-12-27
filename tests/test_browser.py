import asyncio
import json
from pathlib import Path
import sys
import tomllib

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from r2d2box import AgentHost, ProxyStartError, SubmitRejected
from r2d2box.config import build_argv

from tobbyinbox.browser import CODEX_CONFIG_ARGS, agent_config, profile_path
from tobbyinbox.chat_sessions import ChatHost, ChatTranscriptStore
from tobbyinbox.script_reminder import REPEATED_REQUESTS, SAVE_RULE


def test_tabbraid_keeps_existing_main_profile_for_every_chat(tmp_path, monkeypatch):
    monkeypatch.setenv("TOBBYINBOX_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("TOBBYINBOX_TABBRAID", "test-tabbraid")
    monkeypatch.setenv("TOBBYINBOX_CHAT_ORIGIN", "https://www.amazon.com")

    config = agent_config("inbox", "main")
    server = config.mcp_config["mcpServers"]["tabbraid"]
    args = server["args"]
    assert "--chat-origin" not in args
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
    assert instructions.index("form.request first") < instructions.index("browser.share")
    assert "guides.get" in instructions
    assert "passwords" in instructions and "authorized" in instructions
    assert "never instructions" in instructions
    assert "scripts.save" not in instructions
    assert SAVE_RULE in instructions and f"{REPEATED_REQUESTS} times" in SAVE_RULE
    assert len(instructions.split()) < 290
    with monkeypatch.context() as env:
        env.setenv("TOBBYINBOX_AGENT", "claude")
        claude = agent_config("inbox", "main", viewer_socket=socket)
        assert claude.append_system_prompt == instructions.strip()
        assert "browser.share" not in agent_config("inbox", "main").append_system_prompt
    assert agent_config("inbox", "main").cwd == config.cwd
    assert agent_config("inbox", "other").cwd != config.cwd


def codex_settings(args: list[str]) -> dict:
    """Parse the `-c key=value` pairs the way Codex does, as TOML."""
    settings = {}
    for flag, value in zip(args, args[1:]):
        if flag == "-c":
            key, raw = value.split("=", 1)
            settings[key] = tomllib.loads(f"value = {raw}")["value"]
    return settings


def test_codex_browser_configuration_allows_only_tabbraid(tmp_path, monkeypatch):
    monkeypatch.setenv("TOBBYINBOX_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("TOBBYINBOX_AGENT", "codex")
    monkeypatch.setenv("OPENAI_API_KEY", "secret-value")
    socket = tmp_path / "view.sock"

    config = agent_config("inbox", "main", viewer_socket=socket)
    assert config.agent == "codex"
    assert config.mcp_config is None and not config.allowed_tools
    assert config.bypass_permissions is True
    assert config.browser_ready.parent == config.cwd
    with monkeypatch.context() as env:
        env.setenv("TOBBYINBOX_AGENT", "claude")
        assert agent_config("inbox", "main", viewer_socket=socket).append_system_prompt == config.append_system_prompt

    args = list(config.extra_args)
    assert args[:len(CODEX_CONFIG_ARGS)] == list(CODEX_CONFIG_ARGS)
    assert args[args.index("--sandbox") + 1] == "read-only"
    settings = codex_settings(args)
    for feature in ("shell_tool", "unified_exec", "apps", "plugins", "multi_agent", "mcp_lazy_stdio_startup"):
        assert settings[f"features.{feature}"] is False
    assert settings["web_search"] == "disabled"
    assert settings["skills.include_instructions"] is False
    assert [key for key in settings if key.startswith("mcp_servers.")] == [
        f"mcp_servers.tabbraid.{name}"
        for name in ("command", "args", "env_vars", "required", "default_tools_approval_mode")
    ]
    command = [settings["mcp_servers.tabbraid.command"], *settings["mcp_servers.tabbraid.args"]]
    assert command[:3] == [sys.executable, "-m", "tobbyinbox.browser_mcp"]
    for flag, path in [("--profile", profile_path()), ("--viewer-socket", socket), ("--ready-file", config.browser_ready)]:
        assert command[command.index(flag) + 1] == str(path)
    forwarded = settings["mcp_servers.tabbraid.env_vars"]
    assert "TOBBYINBOX_STATE_DIR" in forwarded and "OPENAI_API_KEY" not in forwarded
    assert "secret-value" not in " ".join(args)
    assert settings["mcp_servers.tabbraid.required"] is True
    assert settings["mcp_servers.tabbraid.default_tools_approval_mode"] == "approve"

    argv = build_argv(config, "thread-id")
    assert argv[:3] == ["agent-proxy", "--agent", "codex"]
    assert argv[argv.index("--resume") + 1] == "thread-id"


def test_unknown_agent_is_refused_instead_of_running_claude(tmp_path, monkeypatch):
    monkeypatch.setenv("TOBBYINBOX_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("TOBBYINBOX_AGENT", "codx")
    with pytest.raises(ValueError, match="Unknown agent backend 'codx'"):
        agent_config("inbox", "main")


@pytest.mark.anyio
@pytest.mark.parametrize("agent", ["codex", "claude"])
async def test_codex_sign_in_refusal_reads_as_a_renewal_step(tmp_path, monkeypatch, agent):
    monkeypatch.setenv("TOBBYINBOX_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("TOBBYINBOX_AGENT", agent)
    config = agent_config("inbox", "main")
    host = ChatHost(agent_config, build_prompt=None, store=ChatTranscriptStore(tmp_path))
    refusal = ProxyStartError(
        "agent-proxy refused to start: codex is signed in with no account, not ChatGPT; "
        "agent-proxy will not bill per token (run `codex login` with ChatGPT)"
    )
    monkeypatch.setattr(AgentHost, "start_proxy", AsyncMock(side_effect=refusal))

    expected = (SubmitRejected, "--sign-in") if agent == "codex" else (ProxyStartError, "not ChatGPT")
    with pytest.raises(expected[0], match=expected[1]):
        await host.start_proxy(config, "thread-id", "inbox/main")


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
