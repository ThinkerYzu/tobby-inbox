"""Check the TabBraid Chat profile patch. Run with the Python that has TabBraid installed."""
import fcntl
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

from mini_runtime.tools import view


with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, XDG_CACHE_HOME=tmp), \
        patch.object(os, "execve") as launch:
    profile = Path(tmp) / "chat"
    profile.mkdir()
    (profile / "store").mkdir()
    args = ["tabbraid", "--profile", str(profile), "https://example.com",
            "--browser-origins", '["https://example.com"]']

    def run(extra, success=False):
        with patch.object(sys, "argv", args + extra), patch.object(sys, "stderr"):
            try:
                view.main()
            except SystemExit as error:
                assert error.code and not success
            else:
                assert success

    run([])
    flag = ["--reuse-chat-profile"]
    run(flag, True)
    env = launch.call_args.args[2]
    assert env["MRT_VIEWER_STORE"] == str(profile / "store")
    assert env["API_HTTPS_ORIGINS"] == args[-1]
    assert env["VIEWER_PROXY_RESOURCES"] == "1"
    with (profile / ".viewer.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        run(flag)
    args[-1] = '["https://example.org","https://example.com"]'
    run(flag)
    del args[1:3]
    run(flag)
    launch.assert_called_once()
