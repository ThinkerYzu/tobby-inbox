#!/app/venv/bin/python
"""Provision Claude Code and launch TobbyInbox inside Flatpak."""

import argparse
import fcntl
import hashlib
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from urllib.request import urlopen


CLAUDE_VERSION = "2.1.345"
# Linux x86-64 checksum from Anthropic's signed 2.1.345 release manifest.
CLAUDE_SHA256 = "ae700e8ead0ca546017716bb07d708b13647de63e0cb9218eed14f3ec59139d6"
CLAUDE_URL = f"https://downloads.claude.ai/claude-code-releases/{CLAUDE_VERSION}/linux-x64/claude"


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


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog="TobbyInbox also accepts --port, --viewer-port, and --scheduler.",
        allow_abbrev=False,
    )
    parser.add_argument("--access-token", help="Use this token for the local web UI")
    parser.add_argument("--sign-in", action="store_true", help="Start Claude Code sign-in")
    args, server_args = parser.parse_known_args()

    token = args.access_token
    if token is None:
        token = os.environ.get("TOBBYINBOX_ACCESS_TOKEN") or None
    if token is not None and (not token or not token.isascii() or not token.isprintable()):
        parser.error("The access token must be nonempty and contain only printable ASCII characters.")

    data = Path(os.environ["XDG_DATA_HOME"])
    config = Path(os.environ["XDG_CONFIG_HOME"]) / "claude-code"
    config.mkdir(parents=True, mode=0o700, exist_ok=True)
    os.environ["CLAUDE_CONFIG_DIR"] = str(config)
    os.environ["DISABLE_AUTOUPDATER"] = "1"
    os.environ.setdefault("TOBBYINBOX_STATE_DIR", str(data / "tobbyinbox"))

    try:
        claude = install_claude(data / "claude-code")
    except (OSError, ValueError) as error:
        parser.exit(1, f"Could not install Claude Code: {error}\n")
    os.environ["PATH"] = os.pathsep.join((str(claude.parent), str(Path(sys.executable).parent), os.environ["PATH"]))

    if args.sign_in or sys.stdin.isatty():
        status = subprocess.run([claude, "auth", "status"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if args.sign_in or status.returncode:
            login = subprocess.run([claude, "auth", "login"])
            if login.returncode:
                print("Claude Code sign-in did not complete. Use --sign-in to try again.", file=sys.stderr)

    if token is None:
        token = secrets.token_urlsafe(32)
        print(f"Local access token: {token}", flush=True)
    os.environ["TOBBYINBOX_ACCESS_TOKEN"] = token
    os.execv(sys.executable, [sys.executable, "-m", "tobbyinbox", *server_args])


if __name__ == "__main__":
    main()
