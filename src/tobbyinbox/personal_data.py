"""Reset the app's personal data while its stores are idle."""

from contextlib import ExitStack, contextmanager
import fcntl
import os
from pathlib import Path
import shutil

from ai_crontab import config, core

from tobbyinbox.agent_database import database_path
from tobbyinbox.browser import profile_path, state_path
from tobbyinbox.browser_cache import caches_path
from tobbyinbox.job_browser import browsers_path
from tobbyinbox.library import Library
from tobbyinbox.scheduling import own_profile_paths
from tobbyinbox.scripts import ScriptRegistry


@contextmanager
def _lease(path: Path, kind: int, busy_message: str):
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "a") as lock:
        try:
            fcntl.flock(lock, kind | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ValueError(busy_message) from error
        yield


@contextmanager
def state_lease(state: Path, *, resetting: bool = False):
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    kind = fcntl.LOCK_EX if resetting else fcntl.LOCK_SH
    busy_message = (
        "Close TobbyInbox before resetting its personal data." if resetting
        else "TobbyInbox personal data is being reset. Try starting the app again."
    )
    with _lease(state / ".personal-data.lock", kind, busy_message):
        yield


def _remove_database(path: Path) -> None:
    for suffix in ("", "-wal", "-shm", "-journal"):
        path.with_name(path.name + suffix).unlink(missing_ok=True)


def reset_personal_data() -> None:
    state = state_path()
    profile = profile_path()
    chat = state / "chat"
    scheduler = state / "scheduler"
    leftovers = (browsers_path(state), caches_path(state))
    lock_name = ".viewer.lock"
    with state_lease(state, resetting=True), ExitStack() as stack:
        datasets = database_path(state)
        for directory in (profile.parent, profile, chat, *leftovers, state / "library", scheduler, scheduler / "tasks"):
            if directory.is_symlink():
                raise ValueError(f"Cannot reset a directory linked outside its normal location: {directory}")

        profile.mkdir(mode=0o700, parents=True, exist_ok=True)
        stack.enter_context(_lease(
            profile / lock_name, fcntl.LOCK_EX, "The browser profile is in use. Close TabBraid and retry.",
        ))

        cfg = None
        task_profiles = []
        if scheduler.is_dir():
            cfg = config.load(scheduler)
            stack.enter_context(_lease(
                cfg.lock_path, fcntl.LOCK_EX, "The scheduler is checking tasks. Wait for it to finish and retry.",
            ))
            if cfg.db_path.is_symlink():
                raise ValueError("Cannot reset a linked scheduler database.")
            store = stack.enter_context(core.open_store(cfg))
            stack.enter_context(store.conn)
            store.conn.execute("BEGIN IMMEDIATE")
            if store.active_runs():
                raise ValueError("Wait for the current scheduled runs to finish and retry.")
            task_profiles = [path for path in own_profile_paths(cfg).values() if path.exists()]
            for path in task_profiles:
                if path.is_symlink():
                    raise ValueError(f"Cannot reset a directory linked outside its normal location: {path}")
                stack.enter_context(_lease(
                    path / lock_name, fcntl.LOCK_EX, "A scheduled task's browser is in use. Close it and retry.",
                ))

        scripts = state / "scripts.sqlite3"
        if scripts.is_symlink():
            raise ValueError("Cannot reset a linked script registry.")
        if scripts.exists():
            ScriptRegistry(scripts).clear_application_runs()
        Library(state).reset_user_profile()
        if chat.exists():
            shutil.rmtree(chat)
        for directory in leftovers:
            # Files of browsers whose TobbyInbox process was killed.
            if directory.exists():
                shutil.rmtree(directory)
        _remove_database(state / "todos.sqlite3")
        _remove_database(datasets)

        # Keep the lock's inode so TabBraid and the reset always contend on the same file.
        for entry in profile.iterdir():
            if entry.name == lock_name:
                continue
            if entry.is_dir() and not entry.is_symlink():
                shutil.rmtree(entry)
            else:
                entry.unlink()

        if cfg is not None:
            # Commit the SQL changes before clearing files referenced by the tasks.
            # The tick lock still excludes a new scheduler pass.
            for task in store.list_tasks():
                store.remove_task(task.id)
            store.conn.commit()
            if cfg.tasks_dir.exists():
                shutil.rmtree(cfg.tasks_dir)
            for path in task_profiles:
                shutil.rmtree(path)
            _remove_database(scheduler / "results.sqlite3")
