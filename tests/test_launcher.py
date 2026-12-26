import argparse
import json
from contextlib import ExitStack
import os
from pathlib import Path
import runpy
import sys

import pytest

from tobbyinbox import __main__ as launcher


@pytest.mark.parametrize(
    ("host_options", "bind_host", "advertised_host"),
    [
        ([], "127.0.0.1", "127.0.0.1"),
        (["--host", "0.0.0.0"], "0.0.0.0", "127.0.0.1"),
        (["--host", "0.0.0.0", "--advertise-host", "192.168.1.10"], "0.0.0.0", "192.168.1.10"),
    ],
)
def test_busy_defaults_use_distinct_free_ports(monkeypatch, capsys, host_options, bind_host, advertised_host):
    monkeypatch.setenv("TOBBYINBOX_LOGIN_ID", "environment-id")
    parser = argparse.ArgumentParser()
    launcher.add_server_arguments(parser)
    listen = launcher.listen

    def assert_origins(server, *, sockets):
        app_port, viewer_port = [listener.getsockname()[1] for listener in sockets]
        assert all(listener.getsockname()[0] == bind_host for listener in sockets)
        assert len({app_port, viewer_port, *occupied.values()}) == 4
        infer_host = bind_host == "0.0.0.0" and "--advertise-host" not in host_options
        origin_host = bind_host if infer_host else advertised_host
        assert os.environ["TOBBYINBOX_APP_ORIGIN"] == f"http://{origin_host}:{app_port}"
        assert os.environ["TOBBYINBOX_VIEWER_ORIGIN"] == f"http://{origin_host}:{viewer_port}"
        assert server.config.proxy_headers is not infer_host
        assert os.environ["TOBBYINBOX_LOGIN_ID"] == "reviewer"
        assert os.environ["TOBBYINBOX_ACCESS_TOKEN_GENERATED"] == "1"
        output = capsys.readouterr().out
        assert f"http://{advertised_host}:{app_port}/" in output
        assert "sign in as reviewer." in output
        assert "Local access token: generated-for-test" in output

    with ExitStack() as stack:
        occupied = {port: stack.enter_context(listen(0)).getsockname()[1] for port in (8080, 8081)}
        monkeypatch.setattr(launcher, "listen", lambda port, host: listen(occupied.get(port, port), host))
        monkeypatch.setattr(launcher.uvicorn.Server, "run", assert_origins)
        monkeypatch.setenv("TOBBYINBOX_APP_ORIGIN", "")
        monkeypatch.setenv("TOBBYINBOX_VIEWER_ORIGIN", "")
        monkeypatch.setenv("TOBBYINBOX_ACCESS_TOKEN_GENERATED", "")
        args = parser.parse_args(["--login-id", "reviewer", *host_options])
        launcher.serve(parser, args, generated_token="generated-for-test")


def test_an_inherited_mark_does_not_turn_the_owners_token_into_a_generated_one(monkeypatch):
    monkeypatch.setattr(os, "environ", {**os.environ, "TOBBYINBOX_ACCESS_TOKEN_GENERATED": "1"})
    parser = argparse.ArgumentParser()
    launcher.add_server_arguments(parser)
    marks = []
    monkeypatch.setattr(
        launcher.uvicorn.Server, "run",
        lambda *_, **__: marks.append(os.environ.get("TOBBYINBOX_ACCESS_TOKEN_GENERATED")),
    )
    launcher.serve(parser, parser.parse_args([]))
    assert marks == [None]


def test_explicit_busy_port_exits_before_printing_token(capsys):
    parser = argparse.ArgumentParser()
    launcher.add_server_arguments(parser)

    with launcher.listen(0) as occupied:
        port = occupied.getsockname()[1]
        with pytest.raises(SystemExit) as error:
            launcher.serve(parser, parser.parse_args(["--viewer-port", str(port)]), generated_token="unused")

    assert error.value.code == 1
    output = capsys.readouterr()
    assert f"Cannot start the viewer on 127.0.0.1:{port}" in output.err
    assert output.out == ""


@pytest.mark.parametrize("flatpak", [False, True])
def test_cli_saves_scheduler_limit_and_exits(tmp_path, monkeypatch, capsys, flatpak):
    from ai_crontab import config

    monkeypatch.setenv("TOBBYINBOX_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(sys, "argv", ["tobbyinbox", "--max-concurrent-runs", "3"])
    monkeypatch.setattr(launcher, "serve", lambda *a, **kw: pytest.fail("Unexpected server start"))
    if flatpak:
        monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
        monkeypatch.setenv("PATH", os.defpath)
        monkeypatch.setenv("TOBBYINBOX_ACCESS_TOKEN", "invalid token")
        monkeypatch.setitem(sys.modules, "tobbyinbox_server", launcher)
        script = Path(__file__).resolve().parents[1] / "packaging/flatpak/launcher.py"
        runpy.run_path(str(script), run_name="__main__")
    else:
        launcher.main()
    assert capsys.readouterr().out.strip() == "Maximum concurrent scheduled runs: 3"
    cfg = config.load(tmp_path / "scheduler")
    assert cfg.max_concurrent_runs == 3
    if flatpak:
        assert cfg.run_path.split(os.pathsep)[0] == str(Path(sys.executable).parent)
    assert not (tmp_path / "agent-backend.json").exists()


def test_scheduler_limit_rejects_invalid_or_conflicting_options():
    parser = argparse.ArgumentParser()
    launcher.add_server_arguments(parser)
    for invalid in ("0", "-2", "1.5"):
        with pytest.raises(SystemExit):
            parser.parse_args(["--max-concurrent-runs", invalid])
    with pytest.raises(SystemExit):
        parser.parse_args(["--max-concurrent-runs", "3", "--reset-personal-data"])


def flatpak_launcher(monkeypatch):
    """Load the Flatpak launcher module without running main()."""
    monkeypatch.setitem(sys.modules, "tobbyinbox_server", launcher)
    script = Path(__file__).resolve().parents[1] / "packaging/flatpak/launcher.py"
    return runpy.run_path(str(script))


def fake_codex(tmp_path, *, status: str, code: int) -> Path:
    """Write a codex stub whose `login status` prints to stderr, like Codex 0.179.0."""
    codex = tmp_path / "codex"
    codex.write_text(
        "#!/bin/sh\n"
        f'echo "$@" >> "{tmp_path}/calls"\n'
        'case "$*" in *"login status"*) '
        f"echo 'WARNING: test warning' >&2; printf '%s\\n' '{status}' >&2; exit {code};; esac\n"
    )
    codex.chmod(0o700)
    return codex


@pytest.mark.parametrize("status, code, reason", [
    ("Logged in using ChatGPT", 0, None),
    ("Not logged in", 1, "Codex is signed out."),
    ("Logged in using access token", 0, "Codex is not signed in with a ChatGPT account."),
    ("Error checking login status: broken", 1, None),
])
def test_codex_sign_in_reason_reads_status_without_echoing_it(
    tmp_path, monkeypatch, capsys, status, code, reason,
):
    module = flatpak_launcher(monkeypatch)
    codex = fake_codex(tmp_path, status=status, code=code)
    assert module["codex_sign_in_reason"](codex) == reason
    output = capsys.readouterr()
    assert status not in output.out + output.err
    calls = (tmp_path / "calls").read_text()
    assert 'forced_login_method="chatgpt"' in calls and 'cli_auth_credentials_store="file"' in calls
    if reason is None and code:
        assert "Could not check Codex sign-in" in output.err


@pytest.mark.parametrize("interactive", [False, True])
def test_setup_codex_uses_instance_home_and_prompts_only_in_a_terminal(tmp_path, monkeypatch, capsys, interactive):
    module = flatpak_launcher(monkeypatch)
    codex = fake_codex(tmp_path, status="Not logged in", code=1)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setitem(module["setup_codex"].__globals__, "install_codex", lambda directory: codex)
    monkeypatch.setattr("builtins.input", lambda prompt: pytest.fail("Unexpected prompt") if not interactive else "")
    assert module["setup_codex"](tmp_path / "data", sign_in=False, interactive=interactive) == codex
    assert os.environ["CODEX_HOME"] == str(tmp_path / "config" / "codex")
    assert os.environ["AGENTPROXY_CODEX_BIN"] == str(codex)
    assert (tmp_path / "config" / "codex").stat().st_mode & 0o777 == 0o700
    calls = (tmp_path / "calls").read_text().splitlines()
    logins = [call for call in calls if call.endswith("login --device-auth")]
    assert len(logins) == (1 if interactive else 0)
    if not interactive:
        assert "--sign-in to renew it" in capsys.readouterr().err


def test_install_codex_adds_the_code_mode_host_beside_codex(tmp_path, monkeypatch):
    module = flatpak_launcher(monkeypatch)
    installed = []

    def install_release(directory, **release):
        installed.append(release)
        return directory / release["version"] / release["command"]

    monkeypatch.setitem(module["install_codex"].__globals__, "install_release", install_release)
    codex = module["install_codex"](tmp_path)
    assert codex == tmp_path / "0.179.0" / "codex"
    assert [release["command"] for release in installed] == ["codex-code-mode-host", "codex"]
    assert all(release["version"] == module["CODEX_VERSION"] for release in installed)
    assert installed[0]["url"].endswith("/rust-v0.179.0/codex-code-mode-host-x86_64-unknown-linux-musl.tar.gz")
    assert installed[0]["sha256"] == module["CODEX_HOST_SHA256"]


def test_flatpak_and_package_pass_the_same_codex_settings(monkeypatch):
    from tobbyinbox import browser

    assert flatpak_launcher(monkeypatch)["CODEX_CONFIG_ARGS"] == browser.CODEX_CONFIG_ARGS


def run_flatpak_main(monkeypatch, tmp_path, argv, *, tty, answers=(), codex=True, opencode=False):
    """Run the Flatpak launcher's main() with backend setup and the server stubbed out.

    Returns the backends whose setup ran, the prompts shown and the environment
    the server would start with. `answers` feeds input() in order.
    """
    module = flatpak_launcher(monkeypatch)
    names = module["main"].__globals__
    monkeypatch.setattr(os, "environ", dict(os.environ))
    for name in ("XDG_DATA_HOME", "XDG_CONFIG_HOME"):
        os.environ[name] = str(tmp_path / name.lower())
    os.environ["TOBBYINBOX_STATE_DIR"] = str(tmp_path / "state")
    os.environ.pop("TOBBYINBOX_ACCESS_TOKEN", None)
    (tmp_path / "state").mkdir(exist_ok=True)
    ran, prompts, served = [], [], {}

    def setup(agent):
        def run(data, *, sign_in, interactive):
            ran.append((agent, sign_in))
            return tmp_path / agent
        return run

    replies = iter(answers)

    def ask(prompt):
        prompts.append(prompt)
        return next(replies)

    monkeypatch.setitem(names, "supports_codex", lambda: codex)
    monkeypatch.setitem(names, "supports_opencode", lambda: opencode)
    monkeypatch.setitem(names, "setup_claude", setup("claude"))
    monkeypatch.setitem(names, "setup_codex", setup("codex"))
    monkeypatch.setitem(names, "serve", lambda *a, **kw: served.update(os.environ))
    monkeypatch.setattr("builtins.input", ask)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: tty)
    monkeypatch.setattr(sys, "argv", ["tobbyinbox", *argv])
    module["main"]()
    return ran, prompts, served


def saved_backend(tmp_path) -> dict:
    return json.loads((tmp_path / "state" / "agent-backend.json").read_text())


@pytest.mark.parametrize("available, menu", [
    (("claude", "opencode", "codex"), "[1] Claude Code, [2] OpenCode, [3] Codex"),
    (("claude", "codex"), "[1] Claude Code, [3] Codex"),
    (("claude", "opencode"), "[1] Claude Code, [2] OpenCode"),
])
def test_first_launch_menu_keeps_numbers_and_lists_supported_backends(monkeypatch, available, menu):
    choose_agent = flatpak_launcher(monkeypatch)["choose_agent"]
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    prompts = []
    monkeypatch.setattr("builtins.input", lambda prompt: prompts.append(prompt) or "")
    assert choose_agent(available) == "claude"
    assert prompts == [f"Agent backend {menu} (default 1): "]
    for answer, agent in (("1", "claude"), ("2", "opencode"), ("3", "codex"), ("Codex", "codex")):
        replies = iter([answer, "1"])
        monkeypatch.setattr("builtins.input", lambda prompt, replies=replies: next(replies))
        assert choose_agent(available) == (agent if agent in available else "claude")


def test_first_launch_choice_3_saves_codex_and_restart_keeps_it(tmp_path, monkeypatch):
    ran, prompts, served = run_flatpak_main(monkeypatch, tmp_path, [], tty=True, answers=["3"])
    assert prompts == ["Agent backend [1] Claude Code, [3] Codex (default 1): "]
    assert ran == [("codex", False)]
    assert served["TOBBYINBOX_AGENT"] == "codex"
    saved = saved_backend(tmp_path)
    assert saved["agent"] == "codex" and saved["executable"] == str(tmp_path / "codex")
    assert saved["xdg"]["XDG_CONFIG_HOME"] == str(tmp_path / "xdg_config_home")

    # A restart, interactive or not, keeps Codex without asking again.
    for tty in (True, False):
        ran, prompts, served = run_flatpak_main(monkeypatch, tmp_path, [], tty=tty)
        assert (ran, prompts, served["TOBBYINBOX_AGENT"]) == ([("codex", False)], [], "codex")
        assert saved_backend(tmp_path) == saved


def test_agent_option_switches_backend_and_sign_in_reaches_codex(tmp_path, monkeypatch):
    run_flatpak_main(monkeypatch, tmp_path, ["--agent", "codex"], tty=False)
    assert saved_backend(tmp_path)["agent"] == "codex"
    ran, _, served = run_flatpak_main(monkeypatch, tmp_path, ["--agent", "claude"], tty=False)
    assert ran == [("claude", False)] and served["TOBBYINBOX_AGENT"] == "claude"
    assert saved_backend(tmp_path)["executable"] == str(tmp_path / "claude")
    ran, prompts, _ = run_flatpak_main(monkeypatch, tmp_path, ["--agent", "codex", "--sign-in"], tty=True)
    assert (ran, prompts) == ([("codex", True)], [])
    ran, _, _ = run_flatpak_main(monkeypatch, tmp_path, ["--configure-agent"], tty=True)
    assert ran == [("codex", True)]
    with pytest.raises(SystemExit):
        run_flatpak_main(monkeypatch, tmp_path, ["--sign-in"], tty=False)
    assert saved_backend(tmp_path)["agent"] == "codex"


def test_unavailable_codex_is_refused_before_saving(tmp_path, monkeypatch, capsys):
    with pytest.raises(SystemExit):
        run_flatpak_main(monkeypatch, tmp_path, ["--agent", "codex"], tty=True, codex=False)
    assert "do not support Codex" in capsys.readouterr().err
    assert not (tmp_path / "state" / "agent-backend.json").exists()

    # A saved Codex choice in a bundle without Codex fails the same way and is kept.
    run_flatpak_main(monkeypatch, tmp_path, ["--agent", "codex"], tty=False)
    saved = saved_backend(tmp_path)
    with pytest.raises(SystemExit):
        run_flatpak_main(monkeypatch, tmp_path, [], tty=True, codex=False)
    assert saved_backend(tmp_path) == saved


def test_noninteractive_first_launch_runs_claude_without_saving_a_choice(tmp_path, monkeypatch):
    ran, prompts, served = run_flatpak_main(monkeypatch, tmp_path, [], tty=False)
    assert (ran, prompts, served["TOBBYINBOX_AGENT"]) == ([("claude", False)], [], "claude")
    assert saved_backend(tmp_path)["agent"] is None
    # The menu still appears at the first terminal launch.
    ran, prompts, _ = run_flatpak_main(monkeypatch, tmp_path, [], tty=True, answers=["3"])
    assert ran == [("codex", False)] and len(prompts) == 1


@pytest.mark.parametrize("previous, agent", [
    # Written by the launcher before task fb0: Claude saved no executable.
    ({"agent": "claude", "opencode_model": None, "opencode_local_model": None,
      "opencode_allow_hosted": False, "opencode_local_url": None, "executable": None}, "claude"),
    ({"agent": None, "opencode_model": None, "opencode_local_model": None,
      "opencode_allow_hosted": False, "opencode_local_url": None, "executable": None}, None),
    ({"agent": "codex", "opencode_model": None, "opencode_local_model": None,
      "opencode_allow_hosted": False, "opencode_local_url": None}, "codex"),
])
def test_preferences_from_the_previous_launcher_keep_their_choice(tmp_path, monkeypatch, previous, agent):
    from tobbyinbox import scheduled_run

    (tmp_path / "state").mkdir()
    previous = {**previous, "xdg": {"XDG_CONFIG_HOME": str(tmp_path / "xdg_config_home"),
                                    "XDG_DATA_HOME": str(tmp_path / "xdg_data_home")}}
    if agent == "codex":
        previous["executable"] = str(tmp_path / "codex")
    (tmp_path / "state" / "agent-backend.json").write_text(json.dumps(previous))
    monkeypatch.setattr(os, "environ", dict(os.environ))
    # The scheduler reads the old file as before.
    assert scheduled_run.flatpak_backend(tmp_path / "state")[0] == (agent or "claude")

    ran, prompts, served = run_flatpak_main(monkeypatch, tmp_path, [], tty=False)
    assert ran == [(agent or "claude", False)] and prompts == []
    upgraded = saved_backend(tmp_path)
    assert upgraded["agent"] == agent
    assert upgraded["executable"] == str(tmp_path / (agent or "claude"))
    assert scheduled_run.flatpak_backend(tmp_path / "state") == (agent or "claude", upgraded["executable"])

    # The next launch finds nothing to change.
    path = tmp_path / "state" / "agent-backend.json"
    before = path.stat().st_mtime_ns
    run_flatpak_main(monkeypatch, tmp_path, [], tty=False)
    assert path.stat().st_mtime_ns == before and saved_backend(tmp_path) == upgraded
