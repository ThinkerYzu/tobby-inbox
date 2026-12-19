from pathlib import Path
import shutil
import sys

import pytest

from tobbyinbox import __main__ as launcher
from tobbyinbox.backup import backup_library
from tobbyinbox.library import Library, MAP, USER_PROFILE, USER_RULES
from tobbyinbox.personal_data import reset_personal_data


def test_cli_snapshot_and_offline_restore(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("TOBBYINBOX_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(sys, "argv", ["tobbyinbox", "--backup-library"])
    library = Library(tmp_path)
    doc = library.file("demo", "Demo", "Description", "What?", "Original")
    library.update(USER_PROFILE, body="Private answer")
    library.save_rules("Keep receipts")
    paths = [doc.path, MAP, USER_PROFILE, USER_RULES]
    expected = {path: library.read(path) for path in paths}
    launcher.main()
    snapshot = Path(capsys.readouterr().out.strip())
    assert snapshot.parent == tmp_path / "backups"
    assert snapshot.stat().st_mode & 0o077 == 0
    library.update(doc.path, title="Changed", body="Replacement")
    library.save_rules("Different")
    assert backup_library() != snapshot
    (library.root / doc.path).unlink()
    reset_personal_data()
    library.root.rename(tmp_path / "previous")
    shutil.copytree(snapshot, library.root)
    restored = Library(tmp_path)
    assert {path: restored.read(path) for path in paths} == expected


def test_failure_preserves_existing_backup(tmp_path, monkeypatch):
    monkeypatch.setenv("TOBBYINBOX_STATE_DIR", str(tmp_path))
    library = Library(tmp_path)
    snapshot = backup_library()

    def fail(*args):
        raise OSError("disk full")

    monkeypatch.setattr(shutil, "copy2", fail)
    with pytest.raises(OSError, match="disk full"):
        backup_library()
    assert list(snapshot.parent.iterdir()) == [snapshot]
    assert (snapshot / MAP).read_bytes() == (library.root / MAP).read_bytes()


def test_reject_missing_library_and_links(tmp_path, monkeypatch):
    monkeypatch.setenv("TOBBYINBOX_STATE_DIR", str(tmp_path))
    with pytest.raises(ValueError, match="local Library"):
        backup_library()
    library = Library(tmp_path)
    (library.topic / "outside").symlink_to(tmp_path)
    with pytest.raises(ValueError, match="link"):
        backup_library()
    assert not list((tmp_path / "backups").iterdir())
