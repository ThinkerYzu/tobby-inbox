"""Reserve the sign-in profile and relay the embedded TabBraid viewer."""

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from functools import cache
from importlib.metadata import PackageNotFoundError, distribution
from ipaddress import IPv4Address
import json
import logging
import os
from pathlib import Path
import re
import secrets
import signal
from tempfile import TemporaryDirectory
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
from starlette.datastructures import Headers
from starlette.requests import HTTPConnection, Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.types import ASGIApp, Receive, Scope, Send
from starlette.websockets import WebSocket, WebSocketDisconnect, WebSocketState
from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException

from tobbyinbox.browser import profile_path, tabbraid_command
from tobbyinbox.mailbox import MAIN_BUSY, PRIVATE_LINE_LIMIT, Mailbox, ScheduledRun, serve_gateway
from tobbyinbox.web_access import SCRIPT, WebSessions


logger = logging.getLogger(__name__)

@cache
def has_parent_transport() -> bool:
    try:
        package = distribution("tabbraid")
        asset = package.locate_file("mini_runtime/bench/http-viewer/viewer.js")
        return b"tabbraid-viewer:connect" in asset.read_bytes()
    except (OSError, PackageNotFoundError):
        return False


class ProfileBusy(RuntimeError):
    """The profile is in use by a browser operation."""


class BrowserOpen(ProfileBusy):
    """Opening a scheduled task's browser would close the page in the Browser tab."""


def _http_origin(host: str, port: int) -> str:
    return f"http://{host}" if port == 80 else f"http://{host}:{port}"


@dataclass(frozen=True)
class ViewerOrigins:
    app: str
    viewer: str

    @classmethod
    def configured(cls) -> "ViewerOrigins | None":
        app = os.environ.get("TOBBYINBOX_APP_ORIGIN", "")
        viewer = os.environ.get("TOBBYINBOX_VIEWER_ORIGIN", "")
        if not app and not viewer:
            return None
        for origin in (app, viewer):
            url = urlsplit(origin)
            if (
                url.scheme not in ("http", "https")
                or not url.hostname
                or url.username is not None
                or url.path
                or url.query
                or url.fragment
            ):
                raise ValueError("Set both origins to complete HTTP(S) origins without paths.")
        if urlsplit(app).netloc == urlsplit(viewer).netloc:
            raise ValueError("The app and viewer must have distinct hosts or ports.")
        return cls(app, viewer)

    @property
    def uses_connection_host(self) -> bool:
        return urlsplit(self.app).hostname == urlsplit(self.viewer).hostname == "0.0.0.0"

    def for_connection(self, server: tuple[str, int] | None) -> "ViewerOrigins | None":
        if not self.uses_connection_host:
            return self
        if server is None:
            return None
        host, port = server
        app_port = urlsplit(self.app).port or 80
        viewer_port = urlsplit(self.viewer).port or 80
        try:
            address = IPv4Address(host)
        except ValueError:
            return None
        if address.is_unspecified or port not in (app_port, viewer_port):
            return None
        return ViewerOrigins(_http_origin(str(address), app_port), _http_origin(str(address), viewer_port))


@dataclass(frozen=True)
class ViewerSession:
    process: asyncio.subprocess.Process | None
    upstream: str
    upstream_token: str
    # Tells whether Done refers to this viewer session. It gives no access.
    lease: str
    closed: asyncio.Event = field(default_factory=asyncio.Event, repr=False, compare=False)
    _tokens: dict[str, str] = field(default_factory=dict, repr=False, compare=False)

    @property
    def headers(self) -> dict[str, str]:
        return {"Origin": self.upstream, "X-Viewer-Token": self.upstream_token}

    def token_for(self, access: str) -> str:
        """Return the viewer token of a browser session, or of all scripts, creating it when first needed."""
        return self._tokens.setdefault(access, secrets.token_urlsafe(32))

    def token_access(self, token: str) -> str | None:
        """Return the access that a viewer token was made for. The browser session may have ended since."""
        return next((access for access, known in self._tokens.items() if matches(token, known)), None)


@dataclass
class SharedViewer:
    """A page an agent shared. One with `login` belongs to a scheduled run, which waits for the owner.

    A scheduled page is pending until the owner opens it, and again if another scheduled page
    replaces it. `login_ended` is set once the owner answers.
    """
    id: str
    instructions: str
    upstream: str
    upstream_token: str
    session: ViewerSession | None = None
    login: Path | None = None
    task_id: str | None = None
    note_id: int | None = None
    login_done: bool = False
    login_ended: bool = False
    uses_main: bool = True
    agent_busy: bool = False
    timeout: asyncio.TimerHandle | None = None

    @property
    def url(self) -> str:
        return f"/browser/shared/{self.id}"


class ViewerManager:
    """Serve either a standalone sign-in or the agent’s current runtime."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._starting = False
        self._closing: asyncio.Task[None] | None = None
        self._session: ViewerSession | None = None
        self._monitor: asyncio.Task[None] | None = None
        self.shared: SharedViewer | None = None
        self.shares: dict[str, SharedViewer] = {}
        self._connections: set[asyncio.StreamWriter] = set()
        self.share_socket: Path | None = None
        self.requests = Mailbox()

    @property
    def current(self) -> ViewerSession | None:
        if self.shared:
            return self.shared.session
        session = self._session
        return session if session and session.process and session.process.returncode is None else None

    @property
    def reserved(self) -> bool:
        return self._starting or self._closing is not None or self.current is not None

    @property
    def logins(self) -> list[SharedViewer]:
        """Scheduled pages waiting for the owner, whether open or still pending."""
        return [share for share in self.shares.values() if share.login and not share.login_ended]

    @property
    def holds_main(self) -> bool:
        """Whether every chat must stay off the Main profile, for a page the owner has or was asked to open.

        A form request can hold Main too, but its own chat may go on, so callers check
        `requests.main_job` separately. A scheduled task with its own profile leaves Main free,
        even while its page is open.
        """
        own_page = self.shared is not None and not self.shared.uses_main
        return (self._starting or self._closing is not None or (self.current is not None and not own_page)
                or any(share.uses_main for share in self.logins))

    @asynccontextmanager
    async def accept_shares(self):
        if ViewerOrigins.configured() is None:
            yield
            return

        with TemporaryDirectory(prefix="tobby-share-", dir="/tmp") as directory:
            path = Path(directory) / "viewer.sock"
            server = await asyncio.start_unix_server(self._accept_share, path=path, limit=PRIVATE_LINE_LIMIT)
            async with server:
                self.share_socket = path
                os.environ["TOBBY_LOGIN_SOCKET"] = str(path)
                try:
                    yield
                finally:
                    # A scheduled run would be stopped if its marker were still there without the socket.
                    for job in self.requests.open_jobs:
                        self.requests.gateway_lost(job)
                    os.environ.pop("TOBBY_LOGIN_SOCKET", None)
                    self.share_socket = None
                    if self.shared:
                        self.finish_share(self.shared)
                    for writer in tuple(self._connections):
                        writer.close()

    async def _accept_share(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        share = None
        self._connections.add(writer)
        try:
            try:
                async with asyncio.timeout(5):
                    request = json.loads(await reader.readline())
                if isinstance(request, dict) and isinstance(request.get("form_chat"), str):
                    await serve_gateway(self.requests, reader, writer, request["form_chat"], self._check_form_browser)
                    return
                if isinstance(request, dict) and "form_run" in request:
                    run = self._scheduled_run(request["form_run"])
                    await serve_gateway(self.requests, reader, writer, request["form_run"],
                                        lambda: self._check_run_browser(run), run)
                    return
                instructions = share_instructions(request)
                upstream, token = viewer_endpoint(request["viewer_url"])
                share = SharedViewer(secrets.token_urlsafe(24), instructions, upstream, token)
                if "login_run" in request:
                    self.register_login(share, request["login_run"])
                else:
                    self.reopen_share(share)
                self.shares[share.id] = share
                reply = {"url": share.url}
            except ProfileBusy as error:
                reply = {"error": str(error)}
            except (KeyError, TypeError, ValueError, TimeoutError):
                reply = {"error": "The live browser viewer could not be shared."}
            writer.write(json.dumps(reply).encode() + b"\n")
            await writer.drain()
            if "error" in reply:
                return

            while line := await reader.readline():
                try:
                    response = self._share_command(share, json.loads(line))
                except ProfileBusy as error:
                    response = {"error": str(error)}
                except (KeyError, TypeError, ValueError):
                    response = {"error": "Invalid shared browser request."}
                writer.write(json.dumps(response).encode() + b"\n")
                await writer.drain()
        except (OSError, ValueError):
            pass
        finally:
            if share:
                if share.login and not share.login_ended and share.login.exists():
                    share.login.write_text("skip")
                self.finish_share(share)
                self.shares.pop(share.id, None)
            self._connections.discard(writer)
            writer.close()

    def _check_form_browser(self) -> None:
        """Refuse a form request while the owner has, or is about to get, the Main profile's page."""
        if self.holds_main:
            raise ProfileBusy("The user has the browser. Post the request after they click Done or close it.")

    def _check_run_browser(self, run: ScheduledRun) -> None:
        """Refuse a scheduled run's form request if its browser is not free for a Holder."""
        if any(share.login == run.marker for share in self.logins):
            raise ProfileBusy("The owner has this browser. Post the request after they click Done.")
        if run.uses_main:
            self._check_form_browser()

    def _scheduled_run(self, run_id: str) -> ScheduledRun:
        """Look up an active run and its marker file. Raises ValueError if there is no such run."""
        from ai_crontab import core
        from tobbyinbox.scheduling import own_profile_paths, scheduler_config

        if not re.fullmatch(r"r_[0-9a-f]+", run_id):
            raise ValueError("Invalid run")
        cfg = scheduler_config()
        with core.open_store(cfg) as store:
            run = next((run for run in store.active_runs() if run.id == run_id), None)
            if not run:
                raise ValueError("Inactive run")
            task = core.resolve(store, run.task_id)
        return ScheduledRun(task.id, task.name, self.share_socket.parent / run_id,
                            uses_main=task.id not in own_profile_paths(cfg))

    def register_login(self, share, run_id):
        from ai_crontab import core
        from tobbyinbox.scheduling import scheduler_config

        run = self._scheduled_run(run_id)
        share.task_id, share.login, share.uses_main = run.task_id, run.marker, run.uses_main
        share.login.touch()
        with core.open_store(scheduler_config()) as store:
            share.note_id = core.notify(store, run.task_id, run_id, f"Browser action needed for {run.task_name}",
                                        "Open the task's browser to complete the requested step. Later tasks are pending.")

    def _share_command(self, share: SharedViewer, request: dict) -> dict:
        action = request["action"]
        if share.login:
            if action != "status":
                raise ValueError("Invalid browser handoff")
            return {"done": share.login_done}
        if action == "agent_begin":
            if share.session:
                raise ProfileBusy("The user has the shared browser until they click Done.")
            share.agent_busy = True
        elif action == "agent_end":
            share.agent_busy = False
        elif action == "reopen":
            instructions = share_instructions(request)
            self.reopen_share(share)
            share.instructions = instructions
            return {"url": share.url}
        else:
            raise ValueError("Unknown shared browser request.")
        return {}

    def reopen_share(self, share: SharedViewer) -> None:
        if self.shared is share:
            return
        if any(job.uses_main for job in self.requests.open_jobs):
            raise ProfileBusy("A form request is using this page. Try again when it ends, or cancel it in Notifications.")
        if share.agent_busy:
            raise ProfileBusy("The assistant is using this page. Try again when its browser action finishes.")
        if self.reserved:
            raise ProfileBusy("Another browser viewer is already open.")
        self._show(share)
        share.timeout = asyncio.get_running_loop().call_later(15 * 60, self.finish_share, share)

    def _show(self, share: SharedViewer) -> None:
        share.session = ViewerSession(
            None, share.upstream, share.upstream_token, secrets.token_urlsafe(32),
        )
        self.shared = share

    async def open_login(self, share: SharedViewer, *, replace: bool = False) -> None:
        """Show a scheduled task's page, replacing the viewer that is open.

        Call only when the owner asks for it. A page shared by Chat or by another scheduled
        task is detached and stays alive. A page in the Browser tab is closed, which needs
        `replace`; without it this raises BrowserOpen and changes nothing.
        """
        await self.wait_for_close()
        if self.shared is None and self.current is not None:
            if not replace:
                raise BrowserOpen("Opening this browser closes the page you have open in the Browser tab.")
            await self.close()
        # Closing takes time. The run can end or another browser can start meanwhile.
        if share.login_ended or share.id not in self.shares:
            raise ProfileBusy("This browser handoff has ended.")
        if self.shared is share:
            return
        if self.shared is not None:
            self.finish_share(self.shared)
        elif self.reserved:
            raise ProfileBusy("Another browser is starting. Try again.")
        self._show(share)

    def finish_share(self, share: SharedViewer) -> None:
        if share.timeout:
            share.timeout.cancel()
            share.timeout = None
        if share.session:
            share.session.closed.set()
            share.session = None
        if self.shared is share:
            self.shared = None

    def request_close(self) -> None:
        if self._closing is not None:
            return
        if self._session:
            self._session.closed.set()
        self._closing = asyncio.create_task(self._close_requested())

    async def _close_requested(self) -> None:
        try:
            await self.close()
        except Exception:
            logger.exception("Could not close the TabBraid viewer.")
        finally:
            self._closing = None

    async def wait_for_close(self) -> None:
        if self._closing is not None:
            await asyncio.shield(self._closing)

    async def start(
        self, url: str, release_chat: Callable[[], Awaitable[None]]
    ) -> None:
        await self.wait_for_close()
        async with self._lock:
            if self.current:
                raise ProfileBusy("The browser is already open.")
            if self.requests.main_job:
                raise ProfileBusy(MAIN_BUSY)
            self._starting = True
            process = None
            try:
                await release_chat()
                process = await asyncio.create_subprocess_exec(
                    tabbraid_command(), "--profile", str(profile_path()), url,
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                )
                async with asyncio.timeout(30):
                    upstream, token = await read_viewer_url(process)
                self._session = ViewerSession(process, upstream, token, secrets.token_urlsafe(32))
                self._monitor = asyncio.create_task(drain_viewer(process))
            except BaseException:
                if process is not None:
                    await stop_process(process)
                raise
            finally:
                self._starting = False

    async def close(self) -> None:
        async with self._lock:
            session = self._session
            if session:
                session.closed.set()
            if session and session.process and session.process.returncode is None:
                try:
                    async with httpx.AsyncClient(timeout=2, trust_env=False) as client:
                        await client.post(
                            session.upstream + "/api/stop", headers=session.headers, json={}
                        )
                    await asyncio.wait_for(session.process.wait(), timeout=6)
                except (httpx.HTTPError, TimeoutError):
                    await stop_process(session.process)
            if self._monitor:
                await self._monitor
            self._session = self._monitor = None


def share_instructions(request: dict) -> str:
    instructions = request["instructions"]
    if not isinstance(instructions, str) or not 1 <= len(instructions) <= 1000:
        raise ValueError("Invalid shared browser instructions.")
    return instructions


def viewer_endpoint(value: str) -> tuple[str, str]:
    if not isinstance(value, str):
        raise ValueError("Invalid loopback viewer URL.")
    url = urlsplit(value)
    token = parse_qs(url.query).get("token", [""])[0]
    if (
        url.scheme != "http" or url.hostname != "127.0.0.1" or not url.port
        or url.username is not None or url.path != "/" or url.fragment or not token
    ):
        raise ValueError("Invalid loopback viewer URL.")
    return f"http://127.0.0.1:{url.port}", token


async def read_viewer_url(process: asyncio.subprocess.Process) -> tuple[str, str]:
    assert process.stdout is not None
    async for line in process.stdout:
        if b"Profile already in use:" in line:
            raise ProfileBusy("The browser profile is in use.")
        if line.startswith(b"VIEWER_URL "):
            try:
                return viewer_endpoint(line.split(maxsplit=1)[1].decode().strip())
            except (IndexError, ValueError):
                break
    raise RuntimeError("TabBraid did not start a loopback viewer.")


async def drain_viewer(process: asyncio.subprocess.Process) -> None:
    assert process.stdout is not None
    while await process.stdout.read(8192):
        pass
    await process.wait()


async def stop_process(process: asyncio.subprocess.Process) -> None:
    if process.returncode is not None:
        return
    try:
        process.send_signal(signal.SIGINT)
    except ProcessLookupError:
        pass
    try:
        await asyncio.wait_for(process.wait(), timeout=5)
    except TimeoutError:
        try:
            process.kill()
        except ProcessLookupError:
            pass
        await process.wait()


ASSETS = {"/", "/frame", "/viewer.js", "/media.js", "/webgl.js", "/adopted.js", "/canvas2d.js"}
API = {
    "/api/runtimes", "/api/attach", "/api/poll", "/api/input", "/api/detach",
    "/api/navigate", "/api/media-type", "/api/media-events", "/api/webgl",
    "/api/webgl-lost",
}


def matches(supplied: str, expected: str) -> bool:
    return secrets.compare_digest(supplied.encode(), expected.encode())


class ViewerGateway:
    """Route the viewer origin separately from the main application."""

    def __init__(self, app: ASGIApp, manager: ViewerManager, sessions: WebSessions) -> None:
        self.app = app
        self.manager = manager
        self.sessions = sessions

    def cookie_name(self, origins: ViewerOrigins) -> str:
        return self.sessions.cookie_name("viewer", secure=origins.viewer.startswith("https:"))

    def allows(self, session: ViewerSession, token: str) -> bool:
        """Whether a viewer token was made for a script or for a browser that is still signed in."""
        access = session.token_access(token)
        return access is not None and (access == SCRIPT or self.sessions.active(access))

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        origins = ViewerOrigins.configured()
        headers = Headers(scope=scope)
        if origins is not None and origins.uses_connection_host:
            server = scope.get("server")
            origins = origins.for_connection(server)
            if (
                server is None
                or origins is None
                or headers.getlist("host") != [urlsplit(_http_origin(*server)).netloc]
            ):
                if scope["type"] == "websocket":
                    await WebSocket(scope, receive, send).close(code=1008)
                else:
                    await JSONResponse({"detail": "Host does not match the listener."}, status_code=400)(
                        scope, receive, send,
                    )
                return
        if origins is None or headers.get("host") != urlsplit(origins.viewer).netloc:
            await self.app(scope, receive, send)
            return

        async def serve(scope: Scope, receive: Receive, send: Send) -> None:
            if scope["type"] == "websocket":
                await self.websocket(WebSocket(scope, receive, send), origins)
            else:
                response = await self.http(Request(scope, receive), origins)
                await response(scope, receive, send)

        # An unknown token belongs to no browser session. The checks in `serve` refuse it.
        session = self.manager.current
        access = session.token_access(self.credential(HTTPConnection(scope), origins)) if session else None
        await self.sessions.run_until_ended(access or SCRIPT, serve, scope, receive, send)

    def credential(self, connection: HTTPConnection, origins: ViewerOrigins) -> str:
        """Return the viewer token of a request: in the address when the viewer opens, then in its cookie."""
        if connection.scope.get("method") == "GET" and connection.url.path == "/":
            return connection.query_params.get("token", "")
        return connection.cookies.get(self.cookie_name(origins), "")

    async def http(self, request: Request, origins: ViewerOrigins) -> Response:
        session = self.manager.current
        path = request.url.path
        if not session or str(request.base_url).rstrip("/") != origins.viewer:
            return JSONResponse({"detail": "Viewer unavailable."}, status_code=404)
        opening = request.method == "GET" and path == "/"
        credential = self.credential(request, origins)
        origin = request.headers.get("origin")
        if (
            not self.allows(session, credential)
            or origin not in (None, origins.viewer)
            or (request.method == "POST" and origin != origins.viewer)
            or (path in API and not matches(
                request.headers.get("x-viewer-token", ""), credential
            ))
        ):
            return JSONResponse({"detail": "Viewer access denied."}, status_code=403)

        media = re.fullmatch(r"/media/[A-Za-z0-9_-]+", path) is not None
        if request.method == "GET" and (path in ASSETS or path in API or media):
            data = None
        elif request.method == "POST" and path in API:
            chunks = bytearray()
            async for chunk in request.stream():
                chunks.extend(chunk)
                if len(chunks) > 16 * 1024 * 1024:
                    return JSONResponse({"detail": "Request too large."}, status_code=413)
            data = bytes(chunks)
        else:
            return JSONResponse({"detail": "Viewer route unavailable."}, status_code=404)

        if session.closed.is_set():
            return JSONResponse({"detail": "Viewer unavailable."}, status_code=404)
        params = [(key, value) for key, value in request.query_params.multi_items() if key != "token"]
        if opening:
            params.append(("token", session.upstream_token))
        headers = {**session.headers, "Accept-Encoding": "identity"}
        for key in ("range", "content-type"):
            if key in request.headers:
                headers[key] = request.headers[key]
        client = httpx.AsyncClient(timeout=45, trust_env=False)
        try:
            upstream = await client.send(
                client.build_request(
                    request.method, session.upstream + path, params=params,
                    headers=headers, content=data,
                ),
                stream=media,
            )
        except httpx.HTTPError:
            await client.aclose()
            return JSONResponse({"detail": "TabBraid viewer disconnected."}, status_code=502)
        except asyncio.CancelledError:
            # The browser session ended while the viewer was waiting for news.
            await client.aclose()
            raise

        outgoing = {
            key: value for key, value in upstream.headers.items()
            if key in {
                "content-type", "content-security-policy", "content-range", "accept-ranges",
                "retry-after", "referrer-policy", "x-content-type-options",
            }
        }
        outgoing["cache-control"] = "no-store"
        if media:
            if "content-length" in upstream.headers:
                outgoing["content-length"] = upstream.headers["content-length"]

            async def media_chunks():
                try:
                    async for chunk in upstream.aiter_raw():
                        yield chunk
                finally:
                    await upstream.aclose()
                    await client.aclose()

            return StreamingResponse(media_chunks(), upstream.status_code, headers=outgoing)

        await client.aclose()
        if path in ("/", "/frame") and "content-security-policy" in outgoing:
            outgoing["content-security-policy"] = outgoing["content-security-policy"].replace(
                "frame-ancestors 'self'", f"frame-ancestors 'self' {origins.app}"
            )
        body = upstream.content
        if path == "/viewer.js":
            # The published viewer uses an explicit ws:// URL.
            body = body.replace(
                b'"ws://" + location.host',
                b'(location.protocol === "https:" ? "wss://" : "ws://") + location.host',
            )
        response = Response(body, upstream.status_code, headers=outgoing)
        if opening:
            response.set_cookie(
                self.cookie_name(origins), credential, httponly=True, samesite="strict",
                secure=origins.viewer.startswith("https:"),
            )
        return response

    async def websocket(self, websocket: WebSocket, origins: ViewerOrigins) -> None:
        session = self.manager.current
        scheme = "https" if websocket.url.scheme == "wss" else "http"
        credential = self.credential(websocket, origins)
        if (
            not session
            or websocket.url.path != "/api/ws"
            or f"{scheme}://{websocket.url.netloc}" != origins.viewer
            or websocket.headers.get("origin") != origins.viewer
            or not self.allows(session, credential)
            or not matches(websocket.query_params.get("token", ""), credential)
        ):
            await websocket.close(code=1008)
            return
        await relay_viewer(websocket, session)


async def relay_viewer(websocket: WebSocket, session: ViewerSession) -> None:
    url = session.upstream.replace("http://", "ws://", 1)
    query = urlencode({"token": session.upstream_token})
    try:
        async with connect(
            f"{url}/api/ws?{query}", origin=session.upstream, proxy=None, max_size=32 * 1024 * 1024, close_timeout=1
        ) as upstream:
            await websocket.accept()

            async def send_input() -> None:
                async for message in websocket.iter_text():
                    if session.closed.is_set():
                        return
                    await upstream.send(message)

            async def send_updates() -> None:
                async for message in upstream:
                    if isinstance(message, str):
                        await websocket.send_text(message)
                    else:
                        await websocket.send_bytes(message)

            tasks = [
                asyncio.create_task(send_input()),
                asyncio.create_task(send_updates()),
                asyncio.create_task(session.closed.wait()),
            ]
            try:
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    task.result()
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
    except (OSError, WebSocketException, WebSocketDisconnect):
        pass
    if websocket.client_state != WebSocketState.DISCONNECTED:
        await websocket.close()
