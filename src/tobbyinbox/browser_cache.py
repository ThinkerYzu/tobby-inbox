"""Give each agent browser a cache directory of its own that is deleted when the browser stops.

TabBraid writes fetched pages and request addresses there. After a form request they can contain
what a Secret Holder filled in.
"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import fcntl
import logging
from pathlib import Path
import shutil
from tempfile import mkdtemp
import time

logger = logging.getLogger(__name__)

LOCK_NAME = ".lock"
SWEEP_SECONDS = 60


def caches_path(state: Path) -> Path:
    return state / "browser-caches"


def delete_directory(directory: Path) -> None:
    """Delete a browser's files. Never raises.

    A process of that browser that is still exiting can add a file meanwhile, so it tries again.
    """
    for attempt in range(5):
        if attempt:
            time.sleep(0.2)
        shutil.rmtree(directory, ignore_errors=True)
        if not directory.exists():
            return
    logger.error("Could not delete a browser's files in %s.", directory)


def _in_use(directory: Path) -> bool:
    try:
        with (directory / LOCK_NAME).open() as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except OSError:
        pass  # Being deleted, or its process was killed before it had a lock.
    return False


def delete_unused_caches(state: Path) -> None:
    """Delete the caches of processes that were killed before they could do it. Blocks."""
    parent = caches_path(state)
    if not parent.is_dir():
        return
    with (parent / LOCK_NAME).open("w") as creating:
        fcntl.flock(creating, fcntl.LOCK_EX)
        for directory in list(parent.iterdir()):
            if directory.is_dir() and not _in_use(directory):
                delete_directory(directory)


class PrivateCache:
    """A new cache directory. This process holds its lock until delete(), so no other one deletes it.

    Creating and deleting both block. Delete it only after the browser has exited, because
    TabBraid saves request addresses when it exits.
    """

    def __init__(self, state: Path, prefix: str = "chat-") -> None:
        parent = caches_path(state)
        parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (parent / LOCK_NAME).open("w") as creating:
            fcntl.flock(creating, fcntl.LOCK_EX)
            self.path = Path(mkdtemp(prefix=prefix, dir=parent))
            self._lock = (self.path / LOCK_NAME).open("w")
            fcntl.flock(self._lock, fcntl.LOCK_EX)

    def delete(self) -> None:
        delete_directory(self.path)
        self._lock.close()


@asynccontextmanager
async def cache_cleanup(state: Path) -> AsyncIterator[None]:
    """Delete unused caches at the start, every minute, and at the end, while the server runs.

    Stopping an agent usually kills its tool gateway before the gateway can delete its cache.
    """
    async def sweep() -> None:
        while True:
            try:
                await asyncio.to_thread(delete_unused_caches, state)
            except OSError:
                logger.exception("Could not check for unused browser caches.")
            await asyncio.sleep(SWEEP_SECONDS)

    sweeping = asyncio.create_task(sweep())
    try:
        yield
    finally:
        sweeping.cancel()
        await asyncio.gather(sweeping, return_exceptions=True)
        await asyncio.to_thread(delete_unused_caches, state)
