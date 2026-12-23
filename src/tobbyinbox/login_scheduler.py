"""Adapt ai-crontab 0.2.0 in isolated tick and supervisor subprocesses only."""

import os
from pathlib import Path
import subprocess
import sys
import time

from ai_crontab import cli, model, supervisor, tick


def spawn(cfg, run_id):
    env = tick.child_env(cfg)
    env["TOBBY_LOGIN_SOCKET"] = os.environ["TOBBY_LOGIN_SOCKET"]
    subprocess.Popen(
        [sys.executable, "-m", "tobbyinbox.login_scheduler", "run", run_id],
        env=env, start_new_session=True, stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )


def wait(cfg, proc, reader, warn_at, deadline):
    """Keep the upstream warning and termination semantics on an active-time clock."""
    directory = Path(os.environ["TOBBY_LOGIN_SOCKET"]).parent
    marker = directory / sys.argv[-1]
    previous = supervisor.utcnow()
    closed = False
    try:
        while True:
            code = proc.poll()
            now = supervisor.utcnow()
            try:
                status = marker.read_text()
            except FileNotFoundError:
                status = None
            if status is not None:
                if status == "skip" or not (directory / "viewer.sock").exists():
                    supervisor._kill(proc, cfg.grace_sec)
                    return model.FAILED, proc.poll(), "Browser handoff interrupted or skipped by owner."
                if deadline:
                    deadline += now - previous
                if warn_at:
                    warn_at += now - previous
            if code is not None:
                return (model.OK if code == 0 else model.FAILED), code, None
            if not closed and reader.finished.is_set():
                supervisor._close_stdin(proc)
                closed = True
            elif warn_at and now >= warn_at:
                supervisor._send(proc, supervisor.user_message(
                    supervisor.prompt.wrap_up((deadline - now).total_seconds())))
                warn_at = None
            if deadline and now >= deadline:
                supervisor._kill(proc, cfg.grace_sec)
                return model.TIMEOUT, proc.poll(), "exceeded its time limit"
            previous = now
            time.sleep(0.2)
    finally:
        marker.unlink(missing_ok=True)


def main():
    socket = os.environ.get("TOBBY_LOGIN_SOCKET")
    if socket:
        if sys.argv[1] == "run":
            supervisor._wait = wait
            os.environ["TOBBY_LOGIN_RUN"] = sys.argv[-1]
        elif any(Path(socket).parent.glob("r_*")):
            if "run-now" in sys.argv:
                print("Resolve the pending browser handoff or form request first.", file=sys.stderr)
                return 1
            return 0
        else:
            tick.spawn_supervisor = spawn
    return cli.main()


if __name__ == "__main__":
    sys.exit(main())
