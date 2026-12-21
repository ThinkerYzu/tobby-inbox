import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest
import yaml

ROOT = Path(__file__).parents[1]
APP_ID = "io.github.ThinkerYzu.TobbyInbox"


@pytest.mark.parametrize("version", ["0.1.6.dev10", "0.1.6.dev12", "0.1.6.dev2612211313", "0.1.7"])
def test_supplied_tabbraid_wheel_gets_checked_chat_patch(tmp_path, version):
    checkout = tmp_path / "checkout"
    shutil.copytree(ROOT / "packaging", checkout / "packaging")
    (checkout / "src/tobbyinbox").mkdir(parents=True)
    shutil.copy(ROOT / "src/tobbyinbox/__main__.py", checkout / "src/tobbyinbox")
    wheel = tmp_path / f"tabbraid-{version}-py3-none-linux_x86_64.whl"
    wheel.touch()

    # The stubs save the staged manifest and create the files the script expects.
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stubs = {
        "uv": 'touch "${@: -1}/tobbyinbox-0.1.6-py3-none-any.whl"',
        "flatpak-builder": 'cp -R -- "$(dirname -- "${@: -1}")" "$STAGED"',
        "flatpak": 'if [[ $1 == build-bundle ]]; then touch "${@: -2:1}"; else echo 0.1.6; fi',
    }
    for name, body in stubs.items():
        stub = bin_dir / name
        stub.write_text(f"#!/usr/bin/env bash\nset -eu\n{body}\n")
        stub.chmod(0o755)
    staged = tmp_path / "staged"
    subprocess.run(
        [checkout / "packaging/flatpak/build.sh", "--from-source", "--tabbraid-wheel", wheel],
        check=True, capture_output=True, text=True,
        env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "STAGED": str(staged)},
    )

    module = yaml.safe_load((staged / f"{APP_ID}.yml").read_text())["modules"][0]
    commands = module["build-commands"]
    install = next(i for i, command in enumerate(commands) if "tobbyinbox tabbraid" in command)
    assert commands[install + 1].startswith("patch ")
    assert commands[install + 1].endswith("< chat-profile.patch")
    assert commands[install + 2] == "/app/venv/bin/python check-chat-profile.py"
    paths = {source["path"] for source in module["sources"] if isinstance(source, dict)}
    assert {"chat-profile.patch", "check-chat-profile.py"} <= paths
    wheels = json.loads((staged / "python-wheels.json").read_text())
    assert {"type": "file", "path": wheel.name} in wheels
