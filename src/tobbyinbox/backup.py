"""Take manual snapshots without starting the web server."""

from contextlib import closing
from datetime import datetime, timezone
import fcntl
from pathlib import Path
import shutil
import sqlite3
import stat
from time import monotonic
from tempfile import TemporaryDirectory

from tobbyinbox.agent_database import database_path
from tobbyinbox.browser import state_path
from tobbyinbox.personal_data import state_lease


def _copy_directory(source: Path, destination: Path) -> None:
    destination.mkdir(mode=0o700)
    for entry in source.iterdir():
        mode = entry.lstat().st_mode
        if stat.S_ISDIR(mode):
            _copy_directory(entry, destination / entry.name)
        elif stat.S_ISREG(mode):
            shutil.copy2(entry, destination / entry.name)
        else:
            raise ValueError(f"Cannot back up a link or special file: {entry}")


def _prepare_backups(backups: Path) -> None:
    if backups.is_symlink():
        raise ValueError(f"Cannot use a linked backup directory: {backups}")
    backups.mkdir(mode=0o700, exist_ok=True)


def backup_database() -> Path:
    state = state_path()
    backups = state / "backups"
    with state_lease(state):
        source = database_path(state)
        if not source.is_file():
            raise ValueError("Start TobbyInbox once to initialize the agent database.")
        _prepare_backups(backups)
        with TemporaryDirectory(dir=backups, prefix=".partial-") as staging:
            snapshot = Path(staging) / "agent.sqlite3"
            snapshot.touch(mode=0o600)
            deadline = monotonic() + 60

            def check_progress(status: int, remaining: int, total: int) -> None:
                if remaining or status != sqlite3.SQLITE_DONE:
                    if monotonic() > deadline:
                        raise TimeoutError("Database backup timed out. Retry when writes have slowed.")

            with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as live, \
                    closing(sqlite3.connect(snapshot)) as copy:
                live.backup(copy, pages=256, progress=check_progress)
                copy.execute("PRAGMA journal_mode=DELETE").fetchone()
                if copy.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                    raise ValueError("Agent database snapshot failed its integrity check.")
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
            return snapshot.rename(backups / f"agent-{stamp}.sqlite3")


def backup_library() -> Path:
    state = state_path()
    source = state / "library"
    backups = state / "backups"
    with state_lease(state), (state / "library.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_SH)
        if source.is_symlink() or not source.is_dir():
            raise ValueError(f"Expected a local Library directory at {source}")
        _prepare_backups(backups)
        with TemporaryDirectory(dir=backups, prefix=".partial-") as staging:
            snapshot = Path(staging) / "library"
            _copy_directory(source, snapshot)
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
            return snapshot.rename(backups / f"library-{stamp}")


if __name__ == "__main__":
    print(backup_library())
