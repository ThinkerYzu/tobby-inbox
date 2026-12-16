"""Shared personal to-dos for the web UI and the assistant."""

from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
import sqlite3


class TodoNotFound(LookupError):
    """No to-do exists with that ID."""


@dataclass(frozen=True)
class Todo:
    id: int
    title: str
    details: str
    created_at: str
    updated_at: str
    completed_at: str | None


@dataclass(frozen=True)
class ProgressNote:
    id: int
    author: str
    text: str
    created_at: str


def timestamp() -> str:
    return datetime.now(UTC).isoformat()


def title_text(title: str) -> str:
    title = title.strip()
    if not title:
        raise ValueError("Enter a title for the to-do.")
    return title


class TodoStore:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        with closing(self._connect()) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS todos (
                    id INTEGER PRIMARY KEY,
                    title TEXT NOT NULL,
                    details TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    completed_at TEXT
                );
                CREATE TABLE IF NOT EXISTS progress (
                    id INTEGER PRIMARY KEY,
                    todo_id INTEGER NOT NULL REFERENCES todos(id),
                    author TEXT NOT NULL,
                    text TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS progress_by_todo ON progress (todo_id, id);
            """)

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        return db

    @staticmethod
    def _get(db: sqlite3.Connection, todo_id: int) -> Todo:
        row = db.execute("SELECT * FROM todos WHERE id = ?", (todo_id,)).fetchone()
        if row is None:
            raise TodoNotFound(f"To-do {todo_id} was not found.")
        return Todo(**row)

    def list(self, status: str = "open") -> list[Todo]:
        if status not in ("open", "completed", "all"):
            raise ValueError("Choose open, completed, or all to-dos.")
        with closing(self._connect()) as db:
            rows = db.execute("""
                SELECT * FROM todos
                WHERE ? = 'all'
                   OR (? = 'open' AND completed_at IS NULL)
                   OR (? = 'completed' AND completed_at IS NOT NULL)
                ORDER BY updated_at DESC, id DESC
            """, (status, status, status))
            return [Todo(**row) for row in rows]

    def view(self, todo_id: int) -> tuple[Todo, list[ProgressNote]]:
        with closing(self._connect()) as db, db:
            db.execute("BEGIN")
            item = self._get(db, todo_id)
            rows = db.execute("""
                SELECT id, author, text, created_at FROM progress
                WHERE todo_id = ? ORDER BY id
            """, (todo_id,))
            return item, [ProgressNote(**row) for row in rows]

    def create(self, title: str, details: str = "") -> Todo:
        now = timestamp()
        with closing(self._connect()) as db, db:
            cursor = db.execute("""
                INSERT INTO todos (title, details, created_at, updated_at)
                VALUES (?, ?, ?, ?)
            """, (title_text(title), details, now, now))
            return self._get(db, cursor.lastrowid)

    def update(
        self, todo_id: int, *, title: str | None = None, details: str | None = None
    ) -> Todo:
        if title is None and details is None:
            raise ValueError("Supply a title or details to update.")
        if title is not None:
            title = title_text(title)
        with closing(self._connect()) as db, db:
            db.execute("""
                UPDATE todos SET title = COALESCE(?, title), details = COALESCE(?, details),
                                 updated_at = ? WHERE id = ?
            """, (title, details, timestamp(), todo_id))
            return self._get(db, todo_id)

    def add_progress(self, todo_id: int, text: str, *, author: str) -> ProgressNote:
        text = text.strip()
        if not text:
            raise ValueError("Enter a progress note.")
        now = timestamp()
        with closing(self._connect()) as db, db:
            cursor = db.execute("UPDATE todos SET updated_at = ? WHERE id = ?", (now, todo_id))
            if not cursor.rowcount:
                raise TodoNotFound(f"To-do {todo_id} was not found.")
            note = db.execute("""
                INSERT INTO progress (todo_id, author, text, created_at)
                VALUES (?, ?, ?, ?)
            """, (todo_id, author, text, now))
            return ProgressNote(note.lastrowid, author, text, now)

    def complete(self, todo_id: int) -> Todo:
        now = timestamp()
        with closing(self._connect()) as db, db:
            db.execute("""
                UPDATE todos SET completed_at = ?, updated_at = ?
                WHERE id = ? AND completed_at IS NULL
            """, (now, now, todo_id))
            return self._get(db, todo_id)
