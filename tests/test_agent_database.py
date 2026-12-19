from contextlib import closing
from pathlib import Path
import shutil
import sqlite3
import sys

import pytest

from tobbyinbox import __main__ as launcher
from tobbyinbox.agent_database import initialize_database
from tobbyinbox.backup import backup_database
from tobbyinbox.personal_data import reset_personal_data


@pytest.mark.parametrize("journal", ["wal", "delete"])
def test_live_backup_reset_and_offline_restore(tmp_path, monkeypatch, capsys, journal):
    monkeypatch.setenv("TOBBYINBOX_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(sys, "argv", ["tobbyinbox", "--backup-database"])
    path = initialize_database(tmp_path)
    assert path.stat().st_mode & 0o077 == 0
    with closing(sqlite3.connect(path)) as writer:
        assert writer.execute(f"PRAGMA journal_mode={journal}").fetchone() == (journal,)
        writer.execute("CREATE TABLE prices (price INTEGER)")
        writer.execute("INSERT INTO prices VALUES (10)")
        writer.commit()
        writer.execute("INSERT INTO prices VALUES (20)")
        launcher.main()
        snapshot = Path(capsys.readouterr().out.strip())
        assert snapshot.parent == tmp_path / "backups"
        assert snapshot.stat().st_mode & 0o077 == 0
        assert list(snapshot.parent.iterdir()) == [snapshot]
        writer.commit()

    with closing(sqlite3.connect(initialize_database(tmp_path))) as db:
        assert db.execute("SELECT * FROM prices ORDER BY price").fetchall() == [(10,), (20,)]
    assert backup_database() != snapshot
    reset_personal_data()
    assert not list(path.parent.iterdir())
    with closing(sqlite3.connect(initialize_database(tmp_path))) as db:
        assert not db.execute("SELECT name FROM sqlite_schema").fetchall()
    path.parent.rename(tmp_path / "previous")
    path.parent.mkdir(mode=0o700)
    shutil.copy2(snapshot, path)
    with closing(sqlite3.connect(initialize_database(tmp_path))) as db:
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert db.execute("SELECT * FROM prices").fetchall() == [(10,)]


def test_reject_missing_linked_and_invalid_database(tmp_path, monkeypatch):
    monkeypatch.setenv("TOBBYINBOX_STATE_DIR", str(tmp_path))
    with pytest.raises(ValueError, match="initialize"):
        backup_database()
    path = initialize_database(tmp_path)
    path.write_bytes(b"invalid database")
    with pytest.raises(sqlite3.DatabaseError):
        backup_database()
    assert not list((tmp_path / "backups").iterdir())
    path.unlink()
    path.symlink_to(tmp_path / "todos.sqlite3")
    with pytest.raises(ValueError, match="private"):
        initialize_database(tmp_path)
    with pytest.raises(ValueError, match="private"):
        backup_database()
