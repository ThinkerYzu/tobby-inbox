from pathlib import Path

from tobbyinbox.browser import agent_config


def test_tabbraid_receives_a_stable_profile_for_each_session(tmp_path, monkeypatch):
    monkeypatch.setenv("TOBBYINBOX_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("TOBBYINBOX_TABBRAID", "test-tabbraid")

    config = agent_config("inbox", "main")
    server = config.mcp_config["mcpServers"]["tabbraid"]
    profile = Path(server["args"][2])

    assert server["command"] == "test-tabbraid"
    assert server["args"][:2] == ["--mcp-stdio", "--profile"]
    assert profile.parent == tmp_path / "profiles"
    assert agent_config("inbox", "main").mcp_config == config.mcp_config
    assert agent_config("inbox", "another").mcp_config != config.mcp_config
    assert config.cwd.is_dir()
    assert config.bypass_permissions is False
    assert config.allowed_tools == ["mcp__tabbraid"]
