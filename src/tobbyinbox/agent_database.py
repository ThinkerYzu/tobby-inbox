"""Persistent SQLite storage for agent-managed datasets."""

from contextlib import closing
from pathlib import Path
import sqlite3


def database_path(state: Path) -> Path:
    directory = state / "datasets"
    if directory.is_symlink():
        raise ValueError("Cannot use a linked datasets directory.")
    path = directory / "agent.sqlite3"
    for suffix in ("", "-wal", "-shm", "-journal"):
        entry = directory / (path.name + suffix)
        if entry.is_symlink() or (entry.exists() and (not entry.is_file() or entry.stat().st_nlink != 1)):
            raise ValueError(f"Expected a private database file: {entry}")
    return path


def initialize_database(state: Path) -> Path:
    path = database_path(state)
    path.parent.mkdir(mode=0o700, exist_ok=True)
    if not path.exists():
        path.touch(mode=0o600)
    with closing(sqlite3.connect(path)) as db:
        # Materialize a valid, empty SQLite file without imposing an agent schema.
        if not path.stat().st_size:
            db.execute("PRAGMA user_version = 0")
        db.execute("SELECT count(*) FROM sqlite_schema").fetchone()
    return path
