from pathlib import Path
import sys

from tobbyinbox.browser import agent_config


def test_tabbraid_receives_a_stable_profile_for_each_session(tmp_path, monkeypatch):
    monkeypatch.setenv("TOBBYINBOX_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("TOBBYINBOX_TABBRAID", "test-tabbraid")

    config = agent_config("inbox", "main")
    server = config.mcp_config["mcpServers"]["tabbraid"]
    args = server["args"]
    profile = Path(args[args.index("--profile") + 1])

    assert server["command"] == sys.executable
    assert args[:4] == ["-m", "tobbyinbox.browser_mcp", "--tabbraid", "test-tabbraid"]
    assert Path(args[args.index("--database") + 1]) == tmp_path / "scripts.sqlite3"
    assert profile.parent == tmp_path / "profiles"
    reopened = agent_config("inbox", "main").mcp_config["mcpServers"]["tabbraid"]["args"]
    another = agent_config("inbox", "another").mcp_config["mcpServers"]["tabbraid"]["args"]
    assert reopened[reopened.index("--profile") + 1] == str(profile)
    assert another[another.index("--profile") + 1] != str(profile)
    assert reopened[reopened.index("--ready-file") + 1] != args[args.index("--ready-file") + 1]
    assert config.cwd.is_dir()
    assert config.bypass_permissions is False
    assert config.allowed_tools == ["mcp__tabbraid"]
