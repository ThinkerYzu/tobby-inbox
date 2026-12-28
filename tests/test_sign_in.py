"""The sign-in page and browser sessions: DESIGN.md, "Tests for sign-in and sessions"."""

import asyncio
import base64
from contextlib import asynccontextmanager, contextmanager
import hmac
import json
import os
import re
import signal
import socket
import sqlite3
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from r2d2box import Turn
from starlette.responses import StreamingResponse
from starlette.websockets import WebSocket
import uvicorn
from websockets.asyncio.client import connect as connect_async
from websockets.exceptions import ConnectionClosed, InvalidStatus
from websockets.sync.client import connect

from tobbyinbox import web_access
from tobbyinbox.app import app, viewer, web_app
from tobbyinbox.chat_sessions import ChatTranscriptStore
from tobbyinbox.personal_data import reset_personal_data
from tobbyinbox.todos import TodoStore
from tobbyinbox.viewer import ViewerGateway, ViewerManager, ViewerSession
from tobbyinbox.web_access import DAY, GuessLimit, WebSessions, return_path, session_path, sessions

ORIGIN = "http://testserver"
BROWSER = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:140.0) Gecko/20100101 Firefox/140.0"}
PAGE = {**BROWSER, "Accept": "text/html,application/xhtml+xml,*/*;q=0.8"}
OWNER = ("tobbyinbox", "test-token")


@pytest.fixture
def anyio_backend():
    return "asyncio"


class Clock:
    def __init__(self):
        self.now = 1_800_000_000.0

    def __call__(self):
        return self.now


@pytest.fixture
def clock(monkeypatch):
    clock = Clock()
    for user in (sessions, web_access.page_guesses, web_access.script_guesses):
        monkeypatch.setattr(user, "clock", clock)
    return clock


@pytest.fixture
def state(monkeypatch, tmp_path):
    monkeypatch.setenv("TOBBYINBOX_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("TOBBYINBOX_ACCESS_TOKEN", "test-token")
    monkeypatch.delenv("TOBBYINBOX_LOGIN_ID", raising=False)
    with sessions.opened(tmp_path, *OWNER):
        yield tmp_path


def browser(origin=ORIGIN, headers=PAGE, **options):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=origin, headers=headers, **options)


def form(token="test-token", login_id="tobbyinbox", **fields):
    return {"username": login_id, "password": token, **fields}


async def sign_in(client, token="test-token", origin=ORIGIN, **fields):
    return await client.post("/sign-in", data=form(token, **fields), headers={"Origin": origin})


@pytest.mark.anyio
async def test_signed_out_browser_signs_in_and_returns_to_its_page(state):
    async with browser() as client:
        refused = await client.get("/library/?q=a%26b&n=1")
        assert refused.status_code == 303
        location = refused.headers["Location"]
        assert urlsplit(location).path == "/sign-in"
        assert parse_qs(urlsplit(location).query) == {"next": ["/library/?q=a%26b&n=1"]}

        page = await client.get(location)
        assert page.status_code == 200
        assert page.headers["Cache-Control"] == "no-store"
        assert page.headers["Referrer-Policy"] == "same-origin"
        assert page.headers["Content-Security-Policy"] == "frame-ancestors 'none'"
        username = re.search(r'<input id="username"[^>]+>', page.text)[0]
        for attribute in ('name="username"', 'autocomplete="username"', 'autocapitalize="none"', 'spellcheck="false"', 'value=""'):
            assert attribute in username
        password = re.search(r'<input id="password"[^>]+>', page.text)[0]
        for attribute in ('name="password"', 'type="password"', 'autocomplete="current-password"'):
            assert attribute in password
        assert "not saved" not in page.text
        for asset in re.findall(r'(?:href|src)="(/static/[^"]+)"', page.text):
            assert (await client.get(asset)).status_code == 200

        target = re.search(r'name="next" value="([^"]+)"', page.text)[1].replace("&amp;", "&")
        done = await sign_in(client, next=target)
        assert done.status_code == 303 and done.headers["Location"] == "/library/?q=a%26b&n=1"
        assert (await client.get("/todos")).status_code == 200
        assert (await client.get("/chat/sessions/inbox")).status_code == 200
        again = await client.get(location)
        assert again.status_code == 303 and again.headers["Location"] == "/library/?q=a%26b&n=1"


@pytest.mark.parametrize("target", [
    "//other.example", "/\\other.example", "\\\\other.example", "/\t/other.example", "/\n/other.example",
    "/ /other.example", "https://other.example", "other.example", "javascript:alert(1)", "", "/\x00", "/\u2028",
    "/" + "a" * 2048, "/sign-in", "/sign-in?next=/todos", "/sign-out", "/sign-out-others", "/sign-out#x",
])
@pytest.mark.anyio
async def test_return_path_never_leaves_the_app(state, target):
    assert return_path(target) == "/"
    async with browser() as client:
        page = await client.get("/sign-in", params={"next": target})
        assert 'name="next" value="/"' in page.text
        # The form field can be changed after the page was made.
        assert (await sign_in(client, next=target)).headers["Location"] == "/"
        assert (await client.get("/sign-in", params={"next": target})).headers["Location"] == "/"


@pytest.mark.anyio
async def test_form_sent_while_signed_out_returns_to_its_page_with_a_notice(state):
    async def post(referer):
        return await client.post("/todos/new", data={"title": "Lost"}, headers={"Origin": ORIGIN, "Referer": referer})

    async with browser() as client:
        refused = await post(ORIGIN + "/todos?show=all")
        assert refused.status_code == 303
        fields = parse_qs(urlsplit(refused.headers["Location"]).query)
        assert fields == {"next": ["/todos?show=all"], "unsaved": ["1"]}
        assert "was not saved" in (await client.get(refused.headers["Location"])).text
        for referer in ("http://other.example/todos", ORIGIN + ".other.example/todos", ""):
            location = (await post(referer)).headers["Location"]
            assert parse_qs(urlsplit(location).query)["next"] == ["/"]
    assert TodoStore(state / "todos.sqlite3").list() == []


@pytest.mark.anyio
async def test_browsers_never_get_the_password_box_and_their_basic_is_ignored(state):
    async with browser(headers=BROWSER) as client:
        for options in ({}, {"auth": OWNER}):
            for path in ("/", "/todos", "/browser/status", "/chat/sessions/inbox"):
                refused = await client.get(path, **options)
                assert refused.status_code == 401 and "WWW-Authenticate" not in refused.headers
                refused = await client.get(path, headers=PAGE, **options)
                assert refused.status_code == 303 and "WWW-Authenticate" not in refused.headers
    async with browser(headers={}) as client:
        fetched = await client.get("/", headers={"Sec-Fetch-Mode": "cors"}, auth=OWNER)
        assert fetched.status_code == 401 and "WWW-Authenticate" not in fetched.headers


@pytest.mark.anyio
async def test_scripts_use_basic_on_pages_and_chat(state):
    async with browser(headers={}) as client:
        for path in ("/", "/todos", "/chat/sessions/inbox"):
            challenged = await client.get(path)
            assert challenged.status_code == 401
            assert challenged.headers["WWW-Authenticate"] == 'Basic realm="TobbyInbox"'
            allowed = await client.get(path, auth=OWNER)
            assert allowed.status_code == 200 and "Set-Cookie" not in allowed.headers
        for header in ("Basic !!!", "Basic " + base64.b64encode(b"no-colon").decode(), "Bearer test-token", "Basic"):
            assert (await client.get("/", headers={"Authorization": header})).status_code == 401


@pytest.mark.anyio
async def test_origin_checks_apply_to_sessions_and_basic(state):
    other = {"Origin": "http://other.example"}
    async with browser() as signed_in, browser(headers={}, auth=OWNER) as script:
        assert (await signed_in.post("/sign-in", data=form(), headers=other)).status_code == 403
        assert (await signed_in.post("/sign-in", data=form())).status_code == 403
        assert not signed_in.cookies
        await sign_in(signed_in)
        for client in (signed_in, script):
            for path in ("/todos/new", "/chat/sessions/inbox"):
                assert (await client.post(path, data={"title": "x"}, headers=other)).status_code == 403
                assert (await client.post(path, data={"title": "x"})).status_code == 403


@pytest.mark.anyio
async def test_access_must_be_configured(state, monkeypatch):
    monkeypatch.delenv("TOBBYINBOX_ACCESS_TOKEN")
    async with browser() as client:
        for path in ("/", "/sign-in", "/chat/sessions/inbox"):
            assert (await client.get(path)).status_code == 503
        assert (await sign_in(client, token="")).status_code == 503


@pytest.mark.anyio
async def test_cookie_attributes_and_stored_hash(state):
    async with browser() as client:
        plain = await sign_in(client)
        cookie = plain.headers["Set-Cookie"]
        name, value = cookie.split(";")[0].split("=")
        assert name == f"tobbyinbox_{sessions.instance_id}_session"
        attributes = {part.strip().lower() for part in cookie.split(";")[1:]}
        assert {"httponly", "samesite=lax", "path=/", f"max-age={30 * DAY}"} <= attributes
        assert not any(part.startswith(("secure", "domain")) for part in attributes)
        # A new sign-in in the same browser ends the earlier session.
        old = dict(client.cookies)
        await sign_in(client)
    async with browser(cookies=old) as client:
        assert (await client.get("/")).status_code == 303
    async with browser("https://testserver") as client:
        secure = await sign_in(client, origin="https://testserver")
        cookie = secure.headers["Set-Cookie"]
        assert cookie.startswith(f"__Host-{name}=") and "; Secure" in cookie
        assert (await client.get("/")).status_code == 200

    stored = session_path(state)
    assert value.encode() not in stored.read_bytes() and b"test-token" not in stored.read_bytes()
    assert stored.stat().st_mode & 0o777 == 0o600


@pytest.mark.anyio
async def test_wrong_input_is_reported_once_for_both_fields_and_not_logged(state, caplog):
    async with browser() as client:
        for fields in (form("wrong-<token>"), form(login_id="<someone>")):
            refused = await client.post("/sign-in", data={**fields, "next": "/todos"}, headers={"Origin": ORIGIN})
            assert refused.status_code == 401 and "Set-Cookie" not in refused.headers
            assert "WWW-Authenticate" not in refused.headers
            assert "The login ID or access token is not correct." in refused.text
            assert 'name="next" value="/todos"' in refused.text
            assert "wrong-" not in refused.text and "test-token" not in refused.text
        assert 'value="&lt;someone&gt;"' in refused.text
    assert "wrong-" not in caplog.text


@pytest.mark.anyio
async def test_session_ends_after_30_days_unused_and_180_days_in_use(state, clock):
    async with browser() as client:
        await sign_in(client)
        clock.now += DAY - 1
        assert "Set-Cookie" not in (await client.get("/")).headers
        clock.now += 2
        # Background checks do not renew. Opening a page does, once a day.
        assert "Set-Cookie" not in (await client.get("/browser/status")).headers
        renewed = await client.get("/")
        assert f"Max-Age={30 * DAY}" in renewed.headers["Set-Cookie"]
        assert "Set-Cookie" not in (await client.get("/")).headers
        clock.now += 30 * DAY - 1
        value = dict(client.cookies)
        assert (await client.get("/browser/status")).status_code == 200
        clock.now += 1
    async with browser(cookies=value) as client:
        assert (await client.get("/browser/status")).status_code == 303

    async with browser() as client:
        await sign_in(client)
        value, start = dict(client.cookies), clock.now
    async with browser(cookies=value) as client:
        for day in range(29, 180, 29):
            clock.now = start + day * DAY
            page = await client.get("/")
            assert page.status_code == 200
        left = int(re.search(r"Max-Age=(\d+)", page.headers["Set-Cookie"])[1])
        assert left == (180 - day) * DAY
        clock.now = start + 180 * DAY - 1
        assert (await client.get("/browser/status")).status_code == 200
        clock.now += 1
        assert (await client.get("/browser/status")).status_code == 303


@pytest.mark.anyio
async def test_wrong_guesses_wait_without_a_long_lockout(state, clock):
    def at(address):
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=(address, 1)), base_url=ORIGIN, headers=PAGE)

    async with at("192.0.2.1") as client, at("192.0.2.2") as other:
        for number in range(5):
            assert (await sign_in(client, f"wrong-{number}")).status_code == 401
        for number, wait in enumerate((5, 10, 20, 40, 60, 60), 5):
            assert (await sign_in(client, f"wrong-{number}")).status_code == 401
            blocked = await sign_in(client)
            assert blocked.status_code == 429 and blocked.headers["Retry-After"] == str(wait)
            assert f"Try again in {wait} seconds." in blocked.text and "Set-Cookie" not in blocked.headers
            clock.now += wait - 1
            assert (await sign_in(client)).headers["Retry-After"] == "1"
            clock.now += 1
        assert (await sign_in(client, "wrong-10")).status_code == 401
        assert (await sign_in(client, "wrong-10")).status_code == 401, "a repeated guess must not count"
        assert (await sign_in(client, "wrong-11")).status_code == 401
        assert (await sign_in(client)).status_code == 429
        # Other addresses, scripts at this address and signed-in browsers go on.
        assert (await sign_in(other)).status_code == 303
        assert (await client.get("/", headers={"User-Agent": "curl/8", "Accept": "*/*"}, auth=OWNER)).status_code == 200
        client.cookies = other.cookies
        assert (await client.get("/")).status_code == 200
        client.cookies.clear()
        clock.now += 60
        assert (await sign_in(client)).status_code == 303
        client.cookies.clear()
        for number in range(5):
            assert (await sign_in(client, f"again-{number}")).status_code == 401
        assert (await sign_in(client)).status_code == 303, "a correct sign-in starts the count again"


@pytest.mark.anyio
async def test_wrong_basic_waits_apart_from_the_page(state, clock):
    async with browser(headers={}) as script, browser() as page:
        for _ in range(20):
            assert (await script.get("/", auth=("tobbyinbox", "old-token"))).status_code == 401
        for number in range(5):
            assert (await script.get("/", auth=("tobbyinbox", f"wrong-{number}"))).status_code == 401
        blocked = await script.get("/chat/sessions/inbox", auth=OWNER)
        assert blocked.status_code == 429 and blocked.headers["Retry-After"] == "5"
        assert (await script.get("/")).status_code == 401
        assert (await sign_in(page)).status_code == 303
        clock.now += 5
        assert (await script.get("/", auth=OWNER)).status_code == 200


def test_guess_limit_forgets_after_15_minutes_and_keeps_a_bounded_number_of_addresses():
    clock = Clock()
    limit = GuessLimit(clock)
    for number in range(6):
        limit.wrong("a", "id", str(number))
    assert limit.wait("a") == 5
    clock.now += 15 * 60
    assert limit.wrong("a", "id", "new") == 0
    for number in range(2000):
        limit.wrong(str(number), "id", "x")
    assert len(limit._addresses) == 1024 and "a" not in limit._addresses and "1999" in limit._addresses


GENERATED = None


@pytest.mark.parametrize("starts, stays", [
    ([("me", "first"), ("me", "first")], True),
    ([("me", "first"), ("me", GENERATED)], True),
    ([("me", GENERATED), ("me", GENERATED)], True),
    ([("me", "first"), ("me", GENERATED), ("me", "first")], True),
    ([("me", "first"), ("me", "second")], False),
    ([("me", GENERATED), ("me", "first")], False),
    ([("me", "first"), ("you", "first")], False),
    ([("me", GENERATED), ("you", GENERATED)], False),
])
def test_only_credentials_that_the_owner_changed_end_sessions(tmp_path, starts, stays):
    store = WebSessions()
    with store.opened(tmp_path, *starts[0]):
        value, instance_id = store.sign_in(), store.instance_id
        assert store.find(value)
    for start in starts[1:]:
        store = WebSessions()
        with store.opened(tmp_path, *start):
            assert bool(store.find(value)) is stays
            assert store.instance_id == instance_id


def test_copied_state_directory_gets_its_own_id_and_no_sessions(tmp_path):
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    original, copy = WebSessions(), WebSessions()
    with original.opened(first, "me", "token"):
        value = original.sign_in()
    session_path(second).write_bytes(session_path(first).read_bytes())
    with original.opened(first, "me", "token"), copy.opened(second, "me", "token"):
        assert original.find(value) and not copy.find(value)
        assert original.instance_id != copy.instance_id


@pytest.mark.parametrize("damage", ["text", "newer", "other", "cut"])
def test_unusable_file_is_kept_under_another_name(tmp_path, caplog, damage):
    path = session_path(tmp_path)
    store = WebSessions()
    if damage == "text":
        path.write_text("not a database " * 100)
    else:
        if damage != "other":
            with store.opened(tmp_path, "me", "token"):
                store.sign_in()
        if damage == "cut":
            path.write_bytes(path.read_bytes()[:4096])
        else:
            db = sqlite3.connect(path)
            db.execute("PRAGMA user_version = 2" if damage == "newer" else "CREATE TABLE notes (text)")
            db.close()
    before = path.read_bytes()
    with store.opened(tmp_path, "me", "token"):
        assert store.find(store.sign_in())
        kept_id = store.instance_id
    assert path.with_name("web-access.sqlite3.unusable").read_bytes() == before
    assert "browsers must sign in again" in caplog.text
    with store.opened(tmp_path, "me", "token"):
        assert store.instance_id == kept_id


def test_interrupted_creation_starts_again(tmp_path):
    session_path(tmp_path).touch()
    store = WebSessions()
    with store.opened(tmp_path, "me", "token"):
        assert store.find(store.sign_in())
    assert [path.name for path in tmp_path.iterdir()] == ["web-access.sqlite3"]


@pytest.mark.anyio
async def test_storage_that_cannot_be_written_refuses_sign_in_only(state, clock):
    async with browser() as client, browser() as new:
        await sign_in(client)
        sessions._db.execute("PRAGMA query_only = 1")
        refused = await sign_in(new)
        assert refused.status_code == 503 and "could not save the sign-in" in refused.text
        assert "Set-Cookie" not in refused.headers
        clock.now += 2 * DAY
        page = await client.get("/")
        assert page.status_code == 200 and "Set-Cookie" not in page.headers
        sessions._db.execute("PRAGMA query_only = 0")
        assert (await sign_in(new)).status_code == 303


def test_app_runs_without_sign_in_if_the_file_cannot_be_opened(tmp_path, caplog):
    session_path(tmp_path).mkdir()
    store = WebSessions()
    with store.opened(tmp_path, "me", "token"):
        with pytest.raises(sqlite3.Error):
            store.sign_in()
        assert store.find("x") is None
    assert "Browsers cannot sign in" in caplog.text


def test_reset_keeps_the_sessions(tmp_path, monkeypatch):
    monkeypatch.setenv("TOBBYINBOX_STATE_DIR", str(tmp_path))
    store = WebSessions()
    with store.opened(tmp_path, "me", "token"):
        value = store.sign_in()
    reset_personal_data()
    with store.opened(tmp_path, "me", "token"):
        assert store.find(value)


@pytest.mark.anyio
async def test_each_browser_has_its_own_viewer_token(state, monkeypatch):
    monkeypatch.setenv("TOBBYINBOX_APP_ORIGIN", ORIGIN)
    monkeypatch.setenv("TOBBYINBOX_VIEWER_ORIGIN", "http://viewer.test")
    session = ViewerSession(SimpleNamespace(returncode=None), "http://127.0.0.1:1", "upstream", "lease")
    monkeypatch.setattr(viewer, "_session", session)

    def token(page):
        return re.search(r"http://viewer\.test/\?token=([\w-]+)", page.text)[1]

    async with browser() as phone, browser() as laptop, browser("http://viewer.test") as frame:
        await sign_in(phone)
        await sign_in(laptop)
        phone_token = token(await phone.get("/browser"))
        assert phone_token == token(await phone.get("/browser"))
        assert phone_token != token(await laptop.get("/browser"))
        # 502: the gateway let the request through to a viewer that is not there.
        assert (await frame.get("/", params={"token": phone_token})).status_code == 502
        assert (await frame.get("/", params={"token": "lease"})).status_code == 403
        await sign_in(phone)
        assert (await frame.get("/", params={"token": phone_token})).status_code == 403


@pytest.mark.anyio
async def test_two_viewers_on_one_host_work_side_by_side(tmp_path, monkeypatch):
    monkeypatch.setenv("TOBBYINBOX_APP_ORIGIN", "http://127.0.0.1:1")
    monkeypatch.setenv("TOBBYINBOX_VIEWER_ORIGIN", "http://127.0.0.1:2")

    class Upstream(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(self.headers["X-Viewer-Token"].encode())

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Upstream) as server:
        Thread(target=server.serve_forever, daemon=True).start()
        jar, frames = httpx.Cookies(), []
        for name in ("one", "two"):
            manager, store = ViewerManager(), WebSessions()
            manager._session = ViewerSession(
                SimpleNamespace(returncode=None), f"http://127.0.0.1:{server.server_port}", name, "lease")
            transport = httpx.ASGITransport(app=ViewerGateway(web_app, manager, store))
            token = manager.current.token_for(web_access.SCRIPT)
            async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:2") as client:
                opened = await client.get("/", params={"token": token})
                assert opened.status_code == 200
                assert "samesite=strict" in opened.headers["Set-Cookie"].lower()
                jar.update(client.cookies)
            frames.append((transport, token, name))
        for transport, token, name in frames:
            async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:2", cookies=jar) as client:
                reply = await client.get("/api/poll", headers={"X-Viewer-Token": token})
                assert (reply.status_code, reply.text) == (200, name)
        server.shutdown()


class WaitingViewer:
    """A TabBraid viewer that never finishes a reply. `open` holds the connections it serves."""

    def __init__(self):
        self.open = []

    async def __call__(self, scope, receive, send):
        name = scope["path"]
        self.open.append(name)
        try:
            if scope["type"] == "websocket":
                websocket = WebSocket(scope, receive, send)
                await websocket.accept()
                async for text in websocket.iter_text():
                    await websocket.send_text(text)
            elif name == "/api/poll":
                while (await receive())["type"] != "http.disconnect":
                    pass
            else:
                async def endless():
                    while True:
                        yield b"frame"
                        await asyncio.sleep(0.01)

                await StreamingResponse(endless())(scope, receive, send)
        finally:
            self.open.remove(name)


@asynccontextmanager
async def serving(application, *sockets):
    listener = uvicorn.Server(uvicorn.Config(
        application, ws="websockets-sansio", lifespan="off", log_level="warning", timeout_graceful_shutdown=1))
    task = asyncio.create_task(listener.serve(sockets=list(sockets)))
    try:
        async with asyncio.timeout(10):
            while not listener.started:
                await asyncio.sleep(0.01)
        yield
    finally:
        listener.should_exit = True
        await task


def listen():
    listener = socket.create_server(("127.0.0.1", 0))
    return listener, f"http://127.0.0.1:{listener.getsockname()[1]}"


class OpenBrowser:
    """A signed-in browser that keeps each kind of connection open."""

    def __init__(self, origin, viewer_origin):
        self.origin, self.viewer_origin = origin, viewer_origin
        self.client = httpx.AsyncClient(headers=PAGE, timeout=10)

    def cookies(self):
        return {"Cookie": "; ".join(f"{name}={value}" for name, value in self.client.cookies.items())}

    def connect(self, origin, path, **options):
        return connect_async(origin.replace("http", "ws", 1) + path, origin=origin, additional_headers=self.cookies(),
                             user_agent_header=BROWSER["User-Agent"], proxy=None, **options)

    async def open(self):
        assert (await self.client.post(
            self.origin + "/sign-in", data=form(), headers={"Origin": self.origin})).status_code == 303
        page = await self.client.get(self.origin + "/browser")
        self.token = re.search(r"token=([\w-]+)", page.text)[1]
        # The gateway sets this cookie when the viewer page opens.
        self.client.cookies.set(sessions.cookie_name("viewer"), self.token, domain="127.0.0.1")

        self.chat = await self.connect(self.origin, "/chat/ws")
        self.workspace = await self.connect(self.origin, "/chat/ws", subprotocols=["tobbyinbox.workspace.v1"])
        for number, name in enumerate(("chat", "viewer")):
            await self.workspace.send(json.dumps({"channel": name, "id": number, "event": "open", "token": self.token}))
            assert json.loads(await self.workspace.recv()) == {"channel": name, "id": number, "event": "open"}
        self.viewer = await self.connect(self.viewer_origin, f"/api/ws?token={self.token}")
        await self.viewer.send("ping")
        assert await self.viewer.recv() == "ping"
        self.poll = asyncio.create_task(self.client.get(
            self.viewer_origin + "/api/poll", headers={"X-Viewer-Token": self.token}))
        self.media = await self.client.send(
            self.client.build_request("GET", self.viewer_origin + "/media/video"), stream=True)
        self.frames = self.media.aiter_raw()
        assert (await anext(self.frames)).startswith(b"frame")

    async def expect_open(self):
        await self.viewer.send("still here")
        assert await self.viewer.recv() == "still here"
        await self.workspace.send(json.dumps({"channel": "viewer", "id": 1, "event": "message", "data": "hello"}))
        assert json.loads(await self.workspace.recv())["data"] == "hello"
        assert await anext(self.frames)
        await (await self.chat.ping())
        assert not self.poll.done()
        assert (await self.client.get(self.origin + "/account")).status_code == 200

    async def expect_closed(self):
        async with asyncio.timeout(5):
            for websocket in (self.chat, self.workspace, self.viewer):
                with pytest.raises(ConnectionClosed) as closed:
                    while True:
                        await websocket.recv()
                assert closed.value.rcvd.code == 1008
            assert (await self.poll).status_code == 401
            with pytest.raises(httpx.RemoteProtocolError):
                async for _ in self.frames:
                    pass

    async def expect_refused(self, cookies):
        """Try the cookies and the viewer token of the ended session again."""
        self.client.cookies = cookies
        headers = {"Accept": "*/*", "X-Viewer-Token": self.token}
        for url, status in (
            (self.origin + "/account", 401), (self.origin + "/chat/sessions/inbox", 401),
            (self.viewer_origin + "/?token=" + self.token, 403), (self.viewer_origin + "/api/poll", 403),
            (self.viewer_origin + "/media/video", 403),
        ):
            assert (await self.client.get(url, headers=headers)).status_code == status, url
        for origin, path, options in (
            (self.origin, "/chat/ws", {}), (self.origin, "/chat/ws", {"subprotocols": ["tobbyinbox.workspace.v1"]}),
            (self.viewer_origin, f"/api/ws?token={self.token}", {}),
        ):
            with pytest.raises(InvalidStatus):
                await self.connect(origin, path, **options)


@asynccontextmanager
async def open_browsers(monkeypatch, count):
    """Serve the app with an open viewer to browsers that use every kind of connection."""
    (app_socket, origin), (viewer_socket, viewer_origin), (upstream_socket, upstream_origin) = (listen() for _ in range(3))
    monkeypatch.setenv("TOBBYINBOX_APP_ORIGIN", origin)
    monkeypatch.setenv("TOBBYINBOX_VIEWER_ORIGIN", viewer_origin)
    monkeypatch.setattr(viewer, "_session", ViewerSession(
        SimpleNamespace(returncode=None), upstream_origin, "upstream", "lease"))
    upstream = WaitingViewer()
    async with serving(upstream, upstream_socket), serving(app, app_socket, viewer_socket):
        browsers = [OpenBrowser(origin, viewer_origin) for _ in range(count)]
        try:
            for one in browsers:
                await one.open()
            yield upstream, *browsers
        finally:
            for one in browsers:
                await one.client.aclose()


async def expect_viewer_connections(upstream, browsers):
    """The app must also end its own connections to TabBraid."""
    expected = sorted(["/api/ws", "/api/ws", "/api/poll", "/media/video"] * browsers)
    async with asyncio.timeout(5):
        while sorted(upstream.open) != expected:
            await asyncio.sleep(0.01)


@pytest.mark.anyio
async def test_sign_out_ends_open_connections_and_stays_after_a_restart(state, monkeypatch):
    async with open_browsers(monkeypatch, 2) as (upstream, phone, laptop):
        await expect_viewer_connections(upstream, 2)
        cookies = [httpx.Cookies(one.client.cookies) for one in (phone, laptop)]
        page = await laptop.client.get(laptop.origin + "/account")
        assert "1 other browser is" in page.text and "This browser signed in on" in page.text

        post = {"Origin": laptop.origin}
        done = await laptop.client.post(laptop.origin + "/sign-out-others", headers=post)
        assert done.status_code == 303 and done.headers["Location"] == "/account"
        await phone.expect_closed()
        await phone.expect_refused(cookies[0])
        await laptop.expect_open()
        await expect_viewer_connections(upstream, 1)
        assert "No other browser is" in (await laptop.client.get(laptop.origin + "/account")).text

        done = await laptop.client.post(laptop.origin + "/sign-out", headers=post)
        assert done.status_code == 303 and done.headers["Location"] == "/sign-in"
        assert sessions.cookie_name("session") not in laptop.client.cookies
        await laptop.expect_closed()
        await laptop.expect_refused(cookies[1])
        await expect_viewer_connections(upstream, 0)
    assert not sessions._connections

    restarted = WebSessions()
    with restarted.opened(state, *OWNER):
        for jar in cookies:
            assert restarted.find(jar[sessions.cookie_name("session")]) is None


@pytest.mark.anyio
async def test_expiry_and_a_new_sign_in_end_open_connections(state, clock, monkeypatch):
    monkeypatch.setattr(web_access, "SWEEP_SECONDS", 0.05)
    async with open_browsers(monkeypatch, 2) as (_, phone, laptop), sessions.sweeping():
        # A new sign-in in the same browser replaces its session.
        await phone.client.post(phone.origin + "/sign-in", data=form(), headers={"Origin": phone.origin})
        await phone.expect_closed()
        await laptop.expect_open()
        clock.now += 30 * DAY
        await laptop.expect_closed()
    assert sessions._db.execute("SELECT count(*) FROM sessions").fetchone() == (0,)


@pytest.mark.anyio
async def test_sign_out_needs_the_apps_origin_and_no_session(state):
    async with browser() as client, browser(headers={}, auth=OWNER) as script:
        await sign_in(client)
        for path in ("/sign-out", "/sign-out-others"):
            for headers in ({}, {"Origin": "http://other.example"}):
                assert (await client.post(path, headers=headers)).status_code == 403
            assert (await client.get(path)).status_code == 405
        assert (await client.get("/account")).status_code == 200
        async with browser() as signed_out:
            assert (await signed_out.post("/sign-out", headers={"Origin": ORIGIN})).headers["Location"] == "/sign-in"
            refused = await signed_out.post("/sign-out-others", headers={"Origin": ORIGIN})
            assert urlsplit(refused.headers["Location"]).path == "/sign-in"
        assert (await client.get("/account")).status_code == 200

        # A script has no session of its own, so it ends all of them and goes on.
        assert "HTTP Basic" in (await script.get("/account")).text
        assert (await script.post("/sign-out-others", headers={"Origin": ORIGIN})).status_code == 303
        assert (await client.get("/account")).status_code == 303
        assert (await script.get("/account")).status_code == 200


@pytest.mark.anyio
async def test_sign_out_that_cannot_be_saved_holds_and_is_reported(state):
    async with browser() as one, browser() as two, browser() as three:
        for client in (one, two, three):
            await sign_in(client)
        cookies = dict(one.cookies)
        sessions._db.execute("PRAGMA query_only = 1")
        failed = await one.post("/sign-out", headers={"Origin": ORIGIN})
        assert failed.status_code == 503 and "could not be saved" in failed.text and not one.cookies
        failed = await two.post("/sign-out-others", headers={"Origin": ORIGIN})
        assert failed.status_code == 503 and "could not be saved" in failed.text and "No other browser is" in failed.text
        assert (await two.get("/account")).status_code == 200
        assert (await three.get("/account")).status_code == 303
        async with browser(cookies=cookies) as copy:
            assert (await copy.get("/account")).status_code == 303
        # The next sweep saves it.
        sessions._db.execute("PRAGMA query_only = 0")
        sessions.sweep()
        assert sessions._db.execute("SELECT count(*) FROM sessions").fetchone() == (1,)


# Starts the server as the Flatpak launcher does when it generated the token.
GENERATED_TOKEN_START = """
import argparse, os
from tobbyinbox.__main__ import add_server_arguments, serve
parser = argparse.ArgumentParser()
add_server_arguments(parser)
serve(parser, parser.parse_args(), generated_token=os.environ["TOBBYINBOX_ACCESS_TOKEN"])
"""


@contextmanager
def server(state, token, *, generated=False):
    """Run the real server on free ports and yield its address."""
    env = {**os.environ, "TOBBYINBOX_STATE_DIR": str(state), "TOBBYINBOX_ACCESS_TOKEN": token}
    for name in ("TOBBYINBOX_LOGIN_ID", "TOBBYINBOX_ACCESS_TOKEN_GENERATED"):
        env.pop(name, None)
    start = ["-c", GENERATED_TOKEN_START] if generated else ["-m", "tobbyinbox"]
    process = subprocess.Popen(
        [sys.executable, *start, "--scheduler", "external"],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    try:
        address = re.search(r"http://127\.0\.0\.1:\d+", process.stdout.readline())[0]
        # The socket already listens. The first request waits until the app is ready.
        yield address
    finally:
        process.send_signal(signal.SIGTERM)
        try:
            output = process.communicate(timeout=20)[0]
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate()
            raise
    assert "Traceback" not in output, output


def server_sign_in(client, address, token):
    reply = client.post(address + "/sign-in", data=form(token), headers={"Origin": address})
    assert reply.status_code == 303, reply.text


def test_two_instances_on_one_host_and_a_script(tmp_path, monkeypatch):
    # Opening the chat starts an agent. This one only waits, so the test needs no Claude Code.
    agent = tmp_path / "bin" / "claude"
    agent.parent.mkdir()
    agent.write_text("#!/bin/sh\nexec sleep 60\n")
    agent.chmod(0o755)
    monkeypatch.setenv("PATH", f"{agent.parent}{os.pathsep}{os.environ['PATH']}")
    states = [tmp_path / "one", tmp_path / "two"]
    with server(states[0], "token-one") as one, server(states[1], "token-two") as two:
        # A cookie jar ignores ports, as browsers do.
        with httpx.Client(headers=PAGE, timeout=30) as client:
            chats = {}
            for address, token, folder in ((one, "token-one", states[0]), (two, "token-two", states[1])):
                server_sign_in(client, address, token)
                chat = client.post(address + "/chat/sessions/inbox", headers={"Origin": address}).json()["session"]
                page = client.get(address + "/").text
                client.cookies.set(re.search(r'data-last-chat-cookie="([^"]+)"', page)[1], chat, domain="127.0.0.1")
                chats[address] = chat
            for address, chat in chats.items():
                page = client.get(address + "/")
                assert page.status_code == 200 and f'data-session="{chat}"' in page.text
            names = sorted(name for name in client.cookies if name.endswith("_session"))
            assert len(names) == 2
            values = [client.cookies[name] for name in names]
        with httpx.Client(headers=PAGE, timeout=30, cookies=dict(zip(names, reversed(values)))) as swapped:
            assert [swapped.get(address + "/").status_code for address in (one, two)] == [303, 303]

        # A script opens the chat WebSocket with HTTP Basic. The origin check stays.
        url = one.replace("http", "ws", 1) + "/chat/ws"
        basic = {"Authorization": "Basic " + base64.b64encode(b"tobbyinbox:token-one").decode()}
        with connect(url, origin=one, additional_headers=basic, subprotocols=["tobbyinbox.workspace.v1"]) as socket:
            socket.send(json.dumps({"channel": "chat", "id": 1, "event": "open", "token": ""}))
            assert json.loads(socket.recv(timeout=10))["event"] == "open"
        for origin, headers, agent in (
            (two, basic, "script"), (one, {}, "script"), (one, basic, BROWSER["User-Agent"]),
        ):
            with pytest.raises(InvalidStatus):
                connect(url, origin=origin, additional_headers=headers, user_agent_header=agent).close()


def test_session_survives_restarts_until_the_owner_changes_the_token(tmp_path):
    with httpx.Client(headers=PAGE, timeout=30) as client:
        def status(address):
            return client.get(address + "/browser/status", headers={"Accept": "*/*"}).status_code

        with server(tmp_path, "generated-1", generated=True) as address:
            server_sign_in(client, address, "generated-1")
        with server(tmp_path, "generated-2", generated=True) as address:
            assert status(address) == 200
        with server(tmp_path, "chosen") as address:
            assert status(address) == 401
            server_sign_in(client, address, "chosen")
        with server(tmp_path, "chosen") as address:
            assert status(address) == 200
        with server(tmp_path, "changed") as address:
            assert status(address) == 401


@pytest.mark.anyio
async def test_upgrade_keeps_existing_data_and_the_last_chat(tmp_path):
    # State as the previous version left it: no session file.
    settings = tmp_path / "agent-backend.json"
    settings.write_text('{"agent":"claude"}')
    todo = TodoStore(tmp_path / "todos.sqlite3").create("An existing to-do")
    chats = ChatTranscriptStore(tmp_path / "chat")
    await chats.append_turn("inbox", "earlier", Turn(id="t-1", user="Existing conversation"))
    kept = {path: path.read_bytes() for path in (tmp_path / "chat").rglob("*") if path.is_file()}
    kept[settings] = settings.read_bytes()
    # web_access.chat_ticket() of the previous version for the default login ID and this token.
    ticket = "tobbyinbox_chat=" + hmac.digest(b"test-token", b"tobbyinbox-chat", "sha256").hex()

    names = []
    with httpx.Client(headers=PAGE, timeout=30) as client:
        for start in range(2):
            with server(tmp_path, "test-token") as address:
                if start == 0:
                    old = {"Cookie": ticket, "Accept": "*/*"}
                    assert client.get(address + "/chat/sessions/inbox", headers=old).status_code == 401
                    server_sign_in(client, address, "test-token")
                    client.cookies.set("tobbyinbox_session", "earlier", domain="127.0.0.1")
                home = client.get(address + "/")
                assert home.status_code == 200 and 'data-session="earlier"' in home.text
                names.append(re.search(r'data-last-chat-cookie="([^"]+)"', home.text)[1])
                assert todo.title in client.get(address + "/todos").text
    assert names[0] == names[1]
    assert {path: path.read_bytes() for path in kept} == kept
    assert session_path(tmp_path).exists()
