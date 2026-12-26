"""Sign-in, browser sessions and access checks for the web UI.

DESIGN.md, "Sign-in and browser sessions", explains the decisions behind this file.
"""

import base64
import binascii
from collections import deque
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass, field
import hashlib
import hmac
import logging
import math
import os
from pathlib import Path
import secrets
import sqlite3
import threading
import time
from urllib.parse import quote, urlencode

from fastapi import HTTPException, Request
from starlette.datastructures import Headers
from starlette.requests import HTTPConnection
from starlette.responses import Response

from tobbyinbox import DEFAULT_LOGIN_ID

_log = logging.getLogger(__name__)

DAY = 24 * 60 * 60
IDLE_LIFETIME = 30 * DAY
TOTAL_LIFETIME = 180 * DAY
RENEWAL_INTERVAL = DAY

SIGN_IN_PATH = "/sign-in"
# Returning to one of these after sign-in would loop or end the new session.
NO_RETURN_PATHS = (SIGN_IN_PATH, "/sign-out", "/sign-out-others")

# The access of a request with HTTP Basic, which belongs to no browser session.
SCRIPT = ""

SCHEMA = """
CREATE TABLE instance (
    only_row INTEGER PRIMARY KEY CHECK (only_row = 1),
    id TEXT NOT NULL,
    state_path TEXT NOT NULL,
    login_id TEXT NOT NULL,
    token_salt BLOB,
    token_hash BLOB
);
CREATE TABLE sessions (
    hash TEXT PRIMARY KEY,
    signed_in REAL NOT NULL,
    renewed REAL NOT NULL
);
PRAGMA user_version = 1;
"""

# SQLite errors about the disk or another process. The file itself may be fine, so keep it.
STORAGE_ERRORS = {
    sqlite3.SQLITE_PERM, sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_NOMEM,
    sqlite3.SQLITE_READONLY, sqlite3.SQLITE_IOERR, sqlite3.SQLITE_FULL, sqlite3.SQLITE_CANTOPEN,
}


class UnusableFile(Exception):
    """The session file has content that this version cannot use."""


def session_path(state: Path) -> Path:
    return state / "web-access.sqlite3"


def _token_hash(token: str, salt: bytes) -> bytes:
    # The owner can choose a weak token, so a copied file must be slow to guess from.
    return hashlib.scrypt(token.encode(), salt=salt, n=16384, r=8, p=1)


def _session_hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


class WebSessions:
    """The browser sessions of this instance, kept in its state directory.

    A session is named by the hash of its cookie value, its `key`. Route handlers can run in
    worker threads, so every use of the database holds the lock.
    """

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self.clock = clock
        self.instance_id = secrets.token_hex(8)
        self._db: sqlite3.Connection | None = None
        self._lock = threading.Lock()

    @contextmanager
    def opened(self, state: Path, login_id: str, owner_token: str | None):
        """Use the sessions in `state` until the block ends.

        Pass None as `owner_token` if the launcher generated the token. A different login ID
        or owner's token ends the earlier sessions. If the file cannot be used at all, the app
        still runs, but nobody can sign in.
        """
        path = session_path(state)
        try:
            try:
                self._open(path, state, login_id, owner_token)
            except UnusableFile as error:
                kept = path.with_name(path.name + ".unusable")
                _log.warning("Could not read %s (%s). It is now %s, and browsers must sign in again.",
                             path, error, kept.name)
                path.replace(kept)
                for suffix in ("-journal", "-wal", "-shm"):
                    path.with_name(path.name + suffix).unlink(missing_ok=True)
                self._open(path, state, login_id, owner_token)
        except (OSError, sqlite3.Error, UnusableFile):
            _log.exception("Could not open %s. Browsers cannot sign in.", path)
        try:
            yield
        finally:
            with self._lock:
                if self._db is not None:
                    self._db.close()
                    self._db = None

    def _open(self, path: Path, state: Path, login_id: str, owner_token: str | None) -> None:
        os.close(os.open(path, os.O_CREAT | os.O_RDONLY, 0o600))
        db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        try:
            instance_id = self._prepare(db, str(state.resolve()), login_id, owner_token)
        except BaseException as error:
            db.close()
            if isinstance(error, (TypeError, ValueError)):
                raise UnusableFile(str(error)) from error
            if isinstance(error, sqlite3.DatabaseError):
                # Extended error codes keep the general one in the low byte.
                if getattr(error, "sqlite_errorcode", 0) & 0xFF not in STORAGE_ERRORS:
                    raise UnusableFile(str(error)) from error
            raise
        self.instance_id = instance_id
        self._db = db

    def _prepare(self, db: sqlite3.Connection, state_path: str, login_id: str, owner_token: str | None) -> str:
        """Create or check the file, end sessions that no longer count, and return the instance ID."""
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version == 0:
            if db.execute("SELECT count(*) FROM sqlite_master").fetchone()[0]:
                raise UnusableFile("it is another kind of database")
            db.executescript(f"BEGIN IMMEDIATE; {SCHEMA} COMMIT;")
        elif version != 1:
            raise UnusableFile(f"it has version {version}")

        row = db.execute("SELECT id, state_path, login_id, token_salt, token_hash FROM instance").fetchone()
        instance_id, old_path, old_login, salt, old_hash = row or (None, None, None, None, None)
        new_token = owner_token is not None and (
            old_hash is None or not hmac.compare_digest(old_hash, _token_hash(owner_token, salt))
        )
        if new_token:
            salt = secrets.token_bytes(16)
            old_hash = _token_hash(owner_token, salt)
        # A copied state directory must not share cookies or sessions with the original.
        if old_path != state_path:
            instance_id = secrets.token_hex(8)
        if new_token or old_path != state_path or old_login != login_id:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM sessions")
            db.execute("INSERT OR REPLACE INTO instance VALUES (1, ?, ?, ?, ?, ?)",
                       (instance_id, state_path, login_id, salt, old_hash))
            db.execute("COMMIT")
        return instance_id

    def cookie_name(self, purpose: str, *, secure: bool = False) -> str:
        """Name a cookie for this instance only, because browsers share cookies between ports.

        Browsers accept a name with the `__Host-` prefix only from a secure page of this host.
        """
        return f"{'__Host-' if secure else ''}tobbyinbox_{self.instance_id}_{purpose}"

    def sign_in(self, replaced: str | None = None) -> str:
        """Start a session, end the `replaced` one, and return the new cookie value.

        Raises sqlite3.Error if the session cannot be saved.
        """
        value = secrets.token_urlsafe(32)
        now = self.clock()
        with self._lock:
            if self._db is None:
                raise sqlite3.OperationalError("The session file is not open.")
            self._db.execute("BEGIN IMMEDIATE")
            try:
                self._db.execute("DELETE FROM sessions WHERE hash = ? OR renewed <= ? OR signed_in <= ?",
                                 (replaced, now - IDLE_LIFETIME, now - TOTAL_LIFETIME))
                self._db.execute("INSERT INTO sessions VALUES (?, ?, ?)", (_session_hash(value), now, now))
                self._db.execute("COMMIT")
            except BaseException:
                if self._db.in_transaction:
                    self._db.execute("ROLLBACK")
                raise
        return value

    def find(self, value: str) -> str | None:
        """Return the key of the active session with this cookie value."""
        key = _session_hash(value)
        return key if value and self.active(key) else None

    def active(self, key: str) -> bool:
        return self._times(key) is not None

    def _times(self, key: str) -> tuple[float, float] | None:
        """Return when an active session was signed in and last renewed."""
        with self._lock:
            if self._db is None:
                return None
            try:
                row = self._db.execute("SELECT signed_in, renewed FROM sessions WHERE hash = ?", (key,)).fetchone()
            except sqlite3.Error:
                _log.exception("Could not read the browser sessions.")
                return None
        now = self.clock()
        return row if row and now < row[0] + TOTAL_LIFETIME and now < row[1] + IDLE_LIFETIME else None

    def renew(self, key: str) -> int | None:
        """Extend a session at most once a day. Returns its new lifetime in seconds if it did."""
        times = self._times(key)
        now = self.clock()
        if times is None or now < times[1] + RENEWAL_INTERVAL:
            return None
        try:
            with self._lock:
                if self._db is None:
                    return None
                self._db.execute("UPDATE sessions SET renewed = ? WHERE hash = ?", (now, key))
        except sqlite3.Error:
            _log.exception("Could not renew a browser session.")
            return None
        return int(min(IDLE_LIFETIME, times[0] + TOTAL_LIFETIME - now))


@dataclass
class _Guesses:
    count: int = 0
    last: float = 0
    blocked_until: float = 0
    recent: deque[bytes] = field(default_factory=lambda: deque(maxlen=16))


class GuessLimit:
    """Slow down wrong guesses from one address, without a long wait for the owner."""

    FREE = 5
    WAITS = (5, 10, 20, 40, 60)
    FORGET_AFTER = 15 * 60
    MAX_ADDRESSES = 1024

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self.clock = clock
        self._key = secrets.token_bytes(32)
        self._addresses: dict[str, _Guesses] = {}

    def wait(self, address: str) -> int:
        """Return how many seconds this address must wait, or 0. Do not check a guess before then."""
        guesses = self._addresses.get(address)
        return max(0, math.ceil(guesses.blocked_until - self.clock())) if guesses else 0

    def wrong(self, address: str, login_id: str, token: str) -> int:
        """Record a wrong guess and return the wait that it starts, or 0.

        Repeating a recent guess does not count: a script with an old token must not block
        the owner on the same computer.
        """
        now = self.clock()
        guesses = self._addresses.pop(address, None)
        if guesses is None or now >= guesses.last + self.FORGET_AFTER:
            guesses = _Guesses()
        while len(self._addresses) >= self.MAX_ADDRESSES:
            del self._addresses[next(iter(self._addresses))]
        self._addresses[address] = guesses

        guess = hmac.digest(self._key, f"{login_id}\0{token}".encode(errors="replace"), "sha256")
        if guess in guesses.recent:
            return 0
        guesses.recent.append(guess)
        guesses.count += 1
        guesses.last = now
        if guesses.count <= self.FREE:
            return 0
        wait = self.WAITS[min(guesses.count - self.FREE, len(self.WAITS)) - 1]
        guesses.blocked_until = now + wait
        return wait

    def reset(self, address: str) -> None:
        self._addresses.pop(address, None)

    def clear(self) -> None:
        self._addresses.clear()


sessions = WebSessions()
# Counted separately, so that typing errors on the sign-in page do not stop scripts.
page_guesses = GuessLimit()
script_guesses = GuessLimit()


def configured_login_id() -> str:
    return os.environ.get("TOBBYINBOX_LOGIN_ID", DEFAULT_LOGIN_ID)


def owner_token() -> str | None:
    """Return the token the owner set, or None if the launcher generated it or there is none."""
    if os.environ.get("TOBBYINBOX_ACCESS_TOKEN_GENERATED") == "1":
        return None
    return os.environ.get("TOBBYINBOX_ACCESS_TOKEN") or None


def require_configured() -> str:
    token = os.environ.get("TOBBYINBOX_ACCESS_TOKEN")
    if not token:
        raise HTTPException(status_code=503, detail="Access is not configured.")
    return token


def client_address(connection: HTTPConnection) -> str:
    return connection.client.host if connection.client else ""


def check_guess(limit: GuessLimit, address: str, login_id: str, token: str) -> bool:
    """Check a login ID and access token. Call it only when `limit` has no wait for the address."""
    expected = require_configured()
    valid_id = secrets.compare_digest(login_id.encode(errors="replace"), configured_login_id().encode())
    valid_token = secrets.compare_digest(token.encode(errors="replace"), expected.encode())
    if valid_id and valid_token:
        limit.reset(address)
        return True
    limit.wrong(address, login_id, token)
    return False


def from_browser(headers: Headers) -> bool:
    """Tell browsers from scripts, which get another reply when they have no access.

    Browsers leave out Sec-Fetch-Mode over plain HTTP except on loopback, so also look at
    the User-Agent.
    """
    return "sec-fetch-mode" in headers or headers.get("user-agent", "").startswith("Mozilla/")


def basic_credentials(headers: Headers) -> tuple[str, str] | None:
    scheme, _, encoded = headers.get("authorization", "").partition(" ")
    if scheme.lower() != "basic":
        return None
    try:
        login_id, separator, token = base64.b64decode(encoded.strip(), validate=True).decode().partition(":")
    except (binascii.Error, ValueError):
        return None
    return (login_id, token) if separator else None


def return_path(value: str) -> str:
    """Return `value` if it is a path of this app to open after sign-in, otherwise `/`."""
    if (
        not value.startswith("/") or value[1:2] == "/" or len(value) > 2048
        # Browsers read a backslash as a slash and drop tabs and line breaks.
        or any(char == "\\" or char.isspace() or not char.isprintable() for char in value)
        or value.partition("?")[0].partition("#")[0] in NO_RETURN_PATHS
    ):
        return "/"
    return value


def _app_origin(connection: HTTPConnection) -> str:
    scheme = "https" if connection.url.scheme in ("https", "wss") else "http"
    return f"{scheme}://{connection.url.netloc}"


def _sign_in_url(connection: HTTPConnection) -> str | None:
    """Return where to send a signed-out browser that opens a page or submits a form."""
    method = connection.scope.get("method")
    if method not in ("GET", "HEAD", "POST") or "text/html" not in connection.headers.get("accept", ""):
        return None
    fields = {}
    if method == "POST":
        target = "/"
        referer = connection.headers.get("referer", "")
        if referer.startswith(_app_origin(connection) + "/"):
            target = referer.removeprefix(_app_origin(connection))
        fields["unsaved"] = "1"
    else:
        raw_path = connection.scope.get("raw_path")
        target = raw_path.decode("latin-1") if raw_path else quote(connection.scope["path"])
        if query := connection.scope.get("query_string"):
            target += "?" + query.decode("latin-1")
    return f"{SIGN_IN_PATH}?{urlencode({'next': return_path(target), **fields})}"


def session_key(connection: HTTPConnection) -> str | None:
    """Return the key of the active browser session that sent this request."""
    secure = connection.url.scheme in ("https", "wss")
    return sessions.find(connection.cookies.get(sessions.cookie_name("session", secure=secure), ""))


def require_access(connection: HTTPConnection) -> str:
    """Return the session key of a signed-in browser, or SCRIPT for a script with HTTP Basic.

    Otherwise raises HTTPException with the reply. Browsers never get the header that opens
    their password box, and their HTTP Basic is ignored: they keep sending remembered
    credentials after the owner signs out.
    """
    require_configured()
    if key := session_key(connection):
        return key

    headers = {"Cache-Control": "no-store"}
    if from_browser(connection.headers):
        if url := _sign_in_url(connection):
            raise HTTPException(303, "Sign in to TobbyInbox.", {**headers, "Location": url})
        raise HTTPException(401, "Sign in to TobbyInbox.", headers)

    if credentials := basic_credentials(connection.headers):
        address = client_address(connection)
        if wait := script_guesses.wait(address):
            raise HTTPException(429, wait_message(wait), {**headers, "Retry-After": str(wait)})
        if check_guess(script_guesses, address, *credentials):
            return SCRIPT
    raise HTTPException(401, "Sign in to TobbyInbox.", {**headers, "WWW-Authenticate": 'Basic realm="TobbyInbox"'})


def wait_message(seconds: int) -> str:
    return f"Too many wrong attempts. Try again in {seconds} second{'' if seconds == 1 else 's'}."


def set_session_cookie(request: Request, response: Response, value: str, max_age: int) -> None:
    secure = request.url.scheme == "https"
    # Lax lets a link in an email open the app. It can only send a GET, which changes nothing.
    response.set_cookie(
        sessions.cookie_name("session", secure=secure), value,
        max_age=max_age, path="/", secure=secure, httponly=True, samesite="lax",
    )


def renew_session(request: Request, response: Response) -> None:
    """Extend the browser session of an opened page, together with its cookie."""
    key = request.state.access
    if key != SCRIPT and (max_age := sessions.renew(key)):
        name = sessions.cookie_name("session", secure=request.url.scheme == "https")
        set_session_cookie(request, response, request.cookies[name], max_age)


def has_own_origin(connection: HTTPConnection) -> bool:
    return connection.headers.get("origin") == _app_origin(connection)


def same_origin(request: Request) -> None:
    if request.headers.get("origin") != str(request.base_url).rstrip("/"):
        raise HTTPException(403, "This action must come from TobbyInbox.")
