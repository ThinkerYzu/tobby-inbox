"""Take a manual Library snapshot without starting the web server."""

from datetime import datetime, timezone
import fcntl
from pathlib import Path
import shutil
import stat
from tempfile import TemporaryDirectory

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


def backup_library() -> Path:
    state = state_path()
    source = state / "library"
    backups = state / "backups"
    with state_lease(state), (state / "library.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_SH)
        if source.is_symlink() or not source.is_dir():
            raise ValueError(f"Expected a local Library directory at {source}")
        if backups.is_symlink():
            raise ValueError(f"Cannot use a linked backup directory: {backups}")
        backups.mkdir(mode=0o700, exist_ok=True)
        with TemporaryDirectory(dir=backups, prefix=".partial-") as staging:
            snapshot = Path(staging) / "library"
            _copy_directory(source, snapshot)
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
            return snapshot.rename(backups / f"library-{stamp}")


if __name__ == "__main__":
    print(backup_library())
