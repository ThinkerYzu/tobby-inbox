#!/app/venv/bin/python
"""Configure an agent backend and launch TobbyInbox inside Flatpak."""

import argparse
from datetime import UTC, datetime
import fcntl
import hashlib
from importlib.util import find_spec
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import tarfile
from tempfile import NamedTemporaryFile, TemporaryDirectory
from urllib.request import urlopen

from tobbyinbox_server import add_server_arguments, handle_maintenance, serve


CLAUDE_VERSION = "2.1.345"
# Linux x86-64 checksum from Anthropic's signed 2.1.345 release manifest.
CLAUDE_SHA256 = "ae700e8ead0ca546017716bb07d708b13647de63e0cb9218eed14f3ec59139d6"
CLAUDE_URL = f"https://downloads.claude.ai/claude-code-releases/{CLAUDE_VERSION}/linux-x64/claude"


OPENCODE_VERSION = "2.6.1"
OPENCODE_SHA256 = "90802c57ae6c1aab322744314812c9ca4c9aee5ea994d3f79d55d48036e5ea02"
OPENCODE_URL = (
    f"https://github.com/anomalyco/opencode/releases/download/v{OPENCODE_VERSION}/"
    "opencode-linux-x64-baseline.tar.gz"
)


def install_opencode(directory: Path) -> Path:
    binary = directory / OPENCODE_VERSION / "opencode"
    directory.mkdir(parents=True, mode=0o700, exist_ok=True)
    with (directory / ".install.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not binary.is_file():
            print(f"Downloading OpenCode {OPENCODE_VERSION}…", flush=True)
            with TemporaryDirectory(dir=directory) as temporary:
                archive = Path(temporary) / "opencode.tar.gz"
                with urlopen(OPENCODE_URL, timeout=30) as response, archive.open("wb") as output:
                    shutil.copyfileobj(response, output)
                with archive.open("rb") as source:
                    digest = hashlib.file_digest(source, "sha256").hexdigest()
                if digest != OPENCODE_SHA256:
                    raise ValueError("The OpenCode archive does not match the release checksum.")
                executable = Path(temporary) / "opencode"
                with tarfile.open(archive) as release:
                    member = release.getmember("opencode")
                    if not member.isfile():
                        raise ValueError("The OpenCode release is missing its executable.")
                    with release.extractfile(member) as source, executable.open("wb") as output:
                        shutil.copyfileobj(source, output)
                executable.chmod(0o700)
                binary.parent.mkdir(mode=0o700, exist_ok=True)
                executable.replace(binary)
    return binary


def supports_opencode() -> bool:
    from r2d2box import config
    from tobbyinbox import browser

    return (
        hasattr(browser, "opencode_args")
        and getattr(config, "OPENCODE_AGENT", None) == "opencode"
        and find_spec("agentproxy.opencode_cli") is not None
    )


def choose_agent(available: tuple[str, ...]) -> str:
    if len(available) == 1 or not sys.stdin.isatty():
        return available[0]
    while True:
        choice = input("Agent backend [1] Claude Code, [2] OpenCode (default 1): ").strip().lower()
        if choice in ("", "1", "claude"):
            return "claude"
        if choice in ("2", "opencode"):
            return "opencode"
        print("Enter 1 for Claude Code or 2 for OpenCode.")


def valid_model(model: str, *, hosted: bool = False) -> bool:
    if not model or any(character.isspace() for character in model):
        return False
    if hosted:
        provider, _, name = model.partition("/")
        return bool(provider and name)
    return True


def choose_local_model(model: str | None) -> str:
    print("OpenCode uses a local model. For Ollama, run 'ollama list' on the host to see installed models.")
    while True:
        reply = input(f"Local model name [{model or 'required'}]: ").strip()
        if not reply and model:
            return model
        if valid_model(reply):
            return reply
        print("Enter the name of a locally installed model.")


def setup_opencode(
    binary: Path, model: str | None, *, configure: bool, choose_model: bool, sign_in: bool,
) -> str | None:
    # Standalone setup commands use the private sandbox config without leaving a daemon.
    command = [binary, "--standalone"]
    if configure and not sign_in:
        print("OpenCode uses the credentials or providers configured inside this Flatpak.")
        sign_in = input("Connect a model provider now? [y/N] ").strip().lower() in ("y", "yes")
    if sign_in:
        subprocess.run([*command, "auth", "login"], check=True)
    if choose_model:
        while True:
            reply = input(f"OpenCode model [provider/model, ? to list, - for OpenCode default] "
                          f"({model or 'OpenCode default'}): ").strip()
            if not reply:
                break
            if reply == "?":
                subprocess.run([*command, "models"], check=False)
            elif reply == "-":
                return None
            elif valid_model(reply, hosted=True):
                return reply
            else:
                print("Enter an OpenCode model in provider/model format.")
    return model


def load_opencode_settings(path: Path, saved: dict) -> tuple[dict, bool]:
    try:
        settings = json.loads(path.read_text())
    except FileNotFoundError:
        return {
            "allow_hosted": False,
            "local_model": saved.get("opencode_local_model"),
            "local_url": saved.get("opencode_local_url"),
            "hosted_model": saved.get("opencode_model"),
        }, True
    if not isinstance(settings, dict) or type(settings.get("allow_hosted", False)) is not bool:
        raise ValueError(f"{path} must contain a JSON object with a boolean allow_hosted setting.")
    for key in ("local_model", "local_url", "hosted_model"):
        value = settings.get(key)
        if value is not None and (not isinstance(value, str) or not value.strip()):
            raise ValueError(f"{key} in {path} must be a nonempty string or null.")
    return settings, False


def save_settings(path: Path, settings: dict) -> None:
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    with NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as output:
        temporary = Path(output.name)
        try:
            json.dump(settings, output)
            output.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def install_claude(directory: Path) -> Path:
    binary = directory / CLAUDE_VERSION / "claude"
    launcher = directory / "bin" / "claude"
    launcher.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    with (directory / ".install.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with TemporaryDirectory(dir=directory) as temporary:
            if not binary.is_file():
                print(f"Downloading Claude Code {CLAUDE_VERSION} (about 304 MB)…", flush=True)
                download = Path(temporary) / "claude"
                with urlopen(CLAUDE_URL, timeout=30) as response, download.open("wb") as output:
                    shutil.copyfileobj(response, output)
                with download.open("rb") as source:
                    digest = hashlib.file_digest(source, "sha256").hexdigest()
                if digest != CLAUDE_SHA256:
                    raise ValueError("The Claude Code binary does not match the release checksum.")
                download.chmod(0o700)
                binary.parent.mkdir(mode=0o700, exist_ok=True)
                download.replace(binary)

            # ai-crontab records PATH when it first creates the scheduler config.
            link = Path(temporary) / "claude-link"
            link.symlink_to(os.path.relpath(binary, launcher.parent))
            link.replace(launcher)
    return launcher


def claude_sign_in_reason(claude: Path) -> str | None:
    try:
        result = subprocess.run(
            [claude, "auth", "status"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=10,
        )
        status = json.loads(result.stdout)
        if not isinstance(status, dict) or not isinstance(status.get("loggedIn"), bool):
            raise ValueError("Invalid Claude authentication status")
        if result.returncode != int(not status["loggedIn"]):
            raise ValueError("Unexpected Claude authentication exit code")
        if not status["loggedIn"]:
            return "Claude Code is signed out."
        expiry = status.get("loginExpiresAt")
        if status.get("authMethod") == "claude.ai" and expiry is not None:
            expires_at = datetime.fromisoformat(expiry)
            if expires_at <= datetime.now(UTC):
                return "Claude Code sign-in has expired."
    except (OSError, subprocess.TimeoutExpired, ValueError, TypeError):
        print("Could not check Claude Code sign-in. Use --sign-in to renew it manually.", file=sys.stderr)
    return None


def setup_claude(data: Path, *, sign_in: bool, interactive: bool) -> Path:
    config = Path(os.environ["XDG_CONFIG_HOME"]) / "claude-code"
    config.mkdir(parents=True, mode=0o700, exist_ok=True)
    os.environ["CLAUDE_CONFIG_DIR"] = str(config)
    os.environ["DISABLE_AUTOUPDATER"] = "1"
    claude = install_claude(data / "claude-code")
    os.environ["PATH"] = os.pathsep.join((str(claude.parent), os.environ["PATH"]))
    reason = None if sign_in else claude_sign_in_reason(claude)
    if reason:
        print(reason, file=sys.stderr)
    if sign_in or (reason and interactive):
        subprocess.run([claude, "auth", "login"], check=True)
    elif reason:
        print("Run TobbyInbox in a terminal with --sign-in to renew it.", file=sys.stderr)



def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__,
        allow_abbrev=False,
    )
    parser.add_argument("--access-token", help="Use this token for the local web UI")
    parser.add_argument("--agent", choices=("claude", "opencode"), help="Select and remember an agent backend")
    parser.add_argument("--configure-agent", action="store_true", help="Run setup for the selected backend")
    parser.add_argument("--sign-in", action="store_true", help="Start sign-in for the selected backend")
    parser.add_argument("--model", help="Remember an OpenCode local model or a provider/model in hosted mode")
    add_server_arguments(parser)
    args = parser.parse_args()
    data = Path(os.environ["XDG_DATA_HOME"])
    os.environ.setdefault("TOBBYINBOX_STATE_DIR", str(data / "tobbyinbox"))
    if args.max_concurrent_runs is not None:
        # First-time scheduler configuration captures PATH before backend setup.
        os.environ["PATH"] = os.pathsep.join((str(Path(sys.executable).parent), os.environ["PATH"]))
    if handle_maintenance(parser, args):
        return

    token = args.access_token
    if token is None:
        token = os.environ.get("TOBBYINBOX_ACCESS_TOKEN") or None
    if token is not None and (not token or not token.isascii() or not token.isprintable()):
        parser.error("The access token must be nonempty and contain only printable ASCII characters.")

    preferences = Path(os.environ["TOBBYINBOX_STATE_DIR"]).resolve() / "agent-backend.json"
    interactive = sys.stdin.isatty()
    available = ("claude", "opencode") if supports_opencode() else ("claude",)
    try:
        try:
            saved = json.loads(preferences.read_text())
        except FileNotFoundError:
            saved = {}
        if not isinstance(saved, dict):
            raise ValueError(f"Expected an object in {preferences}")
        previous = saved.get("agent")
        agent = args.agent or previous or choose_agent(available)
        if agent not in available:
            parser.error(f"Backend {agent!r} is unavailable in this bundle. Use --agent claude or build with --local-agents.")
        if args.model is not None and agent != "opencode":
            parser.error("--model requires OpenCode.")
        if (args.configure_agent or args.sign_in) and not interactive:
            parser.error("--configure-agent and --sign-in require an interactive terminal.")

        hosted = False
        hosted_model = saved.get("opencode_model")
        local_model = saved.get("opencode_local_model")
        local_url = saved.get("opencode_local_url")
        model = None
        configure = interactive and (args.configure_agent or previous != agent)
        if agent == "opencode":
            config_path = Path(os.environ["XDG_CONFIG_HOME"]) / "tobbyinbox" / "opencode.json"
            opencode_settings, needs_save = load_opencode_settings(config_path, saved)
            hosted = opencode_settings.get("allow_hosted", False)
            local_url = opencode_settings.get("local_url")
            local_model = opencode_settings.get("local_model")
            hosted_model = opencode_settings.get("hosted_model")
            model = args.model
            if model is None:
                model = hosted_model if hosted else local_model
            if model is not None and (not isinstance(model, str) or not valid_model(model, hosted=hosted)):
                format_hint = "provider/model" if hosted else "a local model name"
                parser.error(f"--model requires {format_hint}.")
            if not hosted:
                if args.sign_in:
                    parser.error(f"Set allow_hosted to true in {config_path} to sign in to a hosted provider.")
                if args.model is None and interactive and (configure or model is None):
                    model = choose_local_model(model)
                if model is None:
                    parser.error("Select a local OpenCode model with --model MODEL or launch in a terminal.")
                local_model = model
            executable = install_opencode(data / "opencode-cli")
            os.environ["AGENTPROXY_OPENCODE_BIN"] = str(executable)
            os.environ["OPENCODE_DISABLE_AUTOUPDATE"] = "true"
            if hosted:
                model = hosted_model = setup_opencode(
                    executable, model, configure=configure, choose_model=configure and args.model is None,
                    sign_in=args.sign_in,
                )
            model_key = "hosted_model" if hosted else "local_model"
            if needs_save or opencode_settings.get(model_key) != model:
                opencode_settings[model_key] = model
                save_settings(config_path, opencode_settings)
        else:
            executable = setup_claude(data, sign_in=args.sign_in or args.configure_agent, interactive=interactive)
        # ai-crontab starts workers with a reduced environment. Record the sandbox
        # locations needed to reuse the selected backend and its private credentials.
        settings = {
            "agent": agent if interactive or args.agent or previous else None,
            "opencode_model": hosted_model,
            "opencode_local_model": local_model,
            "opencode_allow_hosted": agent == "opencode" and hosted,
            "opencode_local_url": local_url,
            "xdg": {
                name: os.environ[name]
                for name in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME")
                if name in os.environ
            },
            "executable": str(executable),
        }
        if settings != saved:
            save_settings(preferences, settings)
    except (OSError, ValueError, EOFError, KeyError, tarfile.TarError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"Could not configure the agent backend: {error}\n")

    print(f"Agent backend: {'OpenCode' if agent == 'opencode' else 'Claude Code'}", flush=True)
    os.environ["TOBBYINBOX_AGENT"] = agent
    os.environ["TOBBYINBOX_OPENCODE_ALLOW_HOSTED"] = "1" if hosted else "0"
    if agent == "opencode" and not hosted and local_url:
        os.environ["AGENTPROXY_OPENCODE_LOCAL_URL"] = local_url
    else:
        os.environ.pop("AGENTPROXY_OPENCODE_LOCAL_URL", None)
    if model and agent == "opencode":
        os.environ["TOBBYINBOX_OPENCODE_MODEL"] = model
    else:
        os.environ.pop("TOBBYINBOX_OPENCODE_MODEL", None)
    os.environ["PATH"] = os.pathsep.join((str(Path(sys.executable).parent), os.environ["PATH"]))

    generated_token = None
    if token is None:
        token = generated_token = secrets.token_urlsafe(32)
    os.environ["TOBBYINBOX_ACCESS_TOKEN"] = token
    # Chat drives Claude through a hidden terminal, so its onboarding screen cannot be answered.
    os.environ.setdefault("IS_DEMO", "1")
    # The chat PTY is outside GNU Screen. Inheriting its session marker can
    # make Claude show a workspace-trust prompt in that hidden terminal.
    os.environ.pop("STY", None)
    serve(parser, args, generated_token=generated_token)


if __name__ == "__main__":
    main()
