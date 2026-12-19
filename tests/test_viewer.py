import asyncio
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from types import SimpleNamespace

import httpx
import pytest
from r2d2box import SubmitRejected

from tobbyinbox.app import app, chat_config, chat_prompt, viewer
from tobbyinbox.viewer import ViewerSession

APP_ORIGIN = "http://app.example.test"
VIEWER_ORIGIN = "http://viewer.example.test"


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def origins(monkeypatch):
    monkeypatch.setenv("TOBBYINBOX_APP_ORIGIN", APP_ORIGIN)
    monkeypatch.setenv("TOBBYINBOX_VIEWER_ORIGIN", VIEWER_ORIGIN)
    monkeypatch.setenv("TOBBYINBOX_ACCESS_TOKEN", "test-token")


@pytest.fixture
def upstream(monkeypatch):
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            calls.append((self.path, self.headers["Origin"], self.headers["X-Viewer-Token"]))
            self.send_response(200)
            self.send_header("Content-Security-Policy", "script-src 'none'; frame-ancestors 'self'")
            self.end_headers()
            self.wfile.write(b"TabBraid viewer")

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        base_url = f"http://127.0.0.1:{server.server_port}"
        process = SimpleNamespace(returncode=None)
        monkeypatch.setattr(viewer, "_session", ViewerSession(process, base_url, "upstream", "relay"))
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            yield calls, base_url
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.anyio
async def test_browser_form_checks_owner_and_origin(origins):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=APP_ORIGIN,
    ) as client:
        assert (await client.get("/browser")).status_code == 401
        client.auth = ("tobbyinbox", "test-token")
        browser = await client.get("/browser")
        assert browser.status_code == 200
        assert "<title>Browser · TobbyInbox</title>" in browser.text
        assert "<h1>Browser</h1>" in browser.text
        denied = await client.post(
            "/browser/start", data={"url": "https://example.test/"},
            headers={"Origin": VIEWER_ORIGIN},
        )
        assert denied.status_code == 403


@pytest.mark.anyio
async def test_viewer_relay_maps_credentials_and_preserves_frame_policy(origins, upstream):
    calls, base_url = upstream
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=APP_ORIGIN,
        auth=("tobbyinbox", "test-token"),
    ) as client:
        browser = await client.get("/browser")
        assert browser.status_code == 200
        assert "<button>Close browser</button>" in browser.text

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=VIEWER_ORIGIN,
    ) as client:
        assert (await client.get("/")).status_code == 403
        shell = await client.get("/?token=relay")
        assert shell.status_code == 200
        assert "upstream" not in shell.headers["set-cookie"]
        assert f"frame-ancestors 'self' {APP_ORIGIN}" in shell.headers["content-security-policy"]
        frame = await client.get("/frame")
        assert frame.status_code == 200
        assert "script-src 'none'" in frame.headers["content-security-policy"]
        assert (await client.get("/api/poll")).status_code == 403
        poll = await client.get(
            "/api/poll?after=0", headers={"Origin": VIEWER_ORIGIN, "X-Viewer-Token": "relay"},
        )
        assert poll.status_code == 200
        assert (await client.get("/mcp")).status_code == 404
        denied = await client.post(
            "/api/input", json={}, headers={"Origin": APP_ORIGIN, "X-Viewer-Token": "relay"},
        )
        assert denied.status_code == 403

    assert calls == [
        ("/?token=upstream", base_url, "upstream"),
        ("/frame", base_url, "upstream"),
        ("/api/poll?after=0", base_url, "upstream"),
    ]


@pytest.mark.anyio
@pytest.mark.parametrize("address", ["127.0.0.1", "192.168.1.25"])
async def test_wildcard_viewer_uses_local_ip_and_rejects_wrong_host(address, origins, upstream, monkeypatch):
    monkeypatch.setenv("TOBBYINBOX_APP_ORIGIN", "http://0.0.0.0:18080")
    monkeypatch.setenv("TOBBYINBOX_VIEWER_ORIGIN", "http://0.0.0.0:18081")
    app_origin = f"http://{address}:18080"
    viewer_origin = f"http://{address}:18081"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=app_origin, auth=("tobbyinbox", "test-token"),
    ) as client:
        browser = await client.get("/browser")
        assert browser.status_code == 200
        assert f'{viewer_origin}/?token=relay' in browser.text
        spoofed = await client.get("/browser", headers={"Host": "wrong.test:18080"})
        assert spoofed.status_code == 400
        assert (await client.get("/?token=relay", headers={"Host": f"{address}:18081"})).status_code == 400

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=viewer_origin,
    ) as client:
        assert (await client.get("/")).status_code == 403
        shell = await client.get("/?token=relay")
        assert shell.status_code == 200
        assert f"frame-ancestors 'self' {app_origin}" in shell.headers["content-security-policy"]
        assert (await client.get("/?token=relay", headers={"Origin": "http://wrong.test"})).status_code == 403


@pytest.mark.anyio
async def test_no_chat_can_use_profile_reserved_for_sign_in(upstream):
    with pytest.raises(SubmitRejected, match="profile is in use"):
        chat_config("inbox", "main")
    with pytest.raises(SubmitRejected, match="profile is in use"):
        await chat_prompt("inbox", "another", "Read my mail.", None)


@pytest.mark.anyio
async def test_done_releases_viewer_and_link_reopens_live_runtime(origins, upstream, monkeypatch):
    _, base_url = upstream
    monkeypatch.setattr(viewer, "_session", None)
    async with viewer.accept_shares():
        reader, writer = await asyncio.open_unix_connection(viewer.share_socket)
        try:
            writer.write(json.dumps({
                "viewer_url": base_url + "/?token=upstream",
                "instructions": "Fill in the <sample> field.",
            }).encode() + b"\n")
            await writer.drain()
            link = json.loads(await asyncio.wait_for(reader.readline(), 2))["url"]
            assert link.startswith("/browser/shared/")
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url=APP_ORIGIN,
            ) as client:
                assert (await client.get(link)).status_code == 401
                client.auth = ("tobbyinbox", "test-token")
                page = await client.get(link)
                assert page.status_code == 200
                assert "Fill in the &lt;sample&gt; field." in page.text
                assert "token=upstream" not in page.text
                browser_tab = await client.get("/browser")
                assert browser_tab.status_code == 200
                assert '<a href="/browser" aria-current="page">Browser' in browser_tab.text
                assert f'action="{link}/done"' in browser_tab.text
                assert 'title="TabBraid browser"' in browser_tab.text
                assert 'id="browser-reminder" hidden' in (await client.get("/")).text
                assert (await client.get("/browser/status")).json() == {"can_close": False}
                lease = viewer.shared.session.relay_token
                assert (await client.post(
                    link + "/done", data={"lease": lease}, headers={"Origin": VIEWER_ORIGIN},
                )).status_code == 403
                with pytest.raises(SubmitRejected, match="shared browser step"):
                    await chat_prompt("inbox", "main", "Continue.", None)

                async def command(action):
                    writer.write(json.dumps({"action": action}).encode() + b"\n")
                    await writer.drain()
                    return json.loads(await asyncio.wait_for(reader.readline(), 2))

                assert "click Done" in (await command("agent_begin"))["error"]
                done = await client.post(link + "/done", data={"lease": lease}, headers={"Origin": APP_ORIGIN})
                assert done.status_code == 303 and done.headers["Location"] == link
                assert (await client.get(f"{VIEWER_ORIGIN}/?token={lease}")).status_code == 404
                assert "Reopen browser" in (await client.get(link)).text
                assert "Reopen shared browser" in (await client.get("/browser")).text

                assert await command("agent_begin") == {}
                busy = await client.post(link + "/reopen", headers={"Origin": APP_ORIGIN})
                assert busy.status_code == 409 and "assistant is using this page" in busy.text
                assert await command("agent_end") == {}
                assert (await client.post(link + "/reopen", headers={"Origin": VIEWER_ORIGIN})).status_code == 403
                assert (await client.post(link + "/reopen", headers={"Origin": APP_ORIGIN})).status_code == 303
                assert viewer.shared.session.relay_token != lease
                assert (await client.get(f"{VIEWER_ORIGIN}/?token={lease}")).status_code == 403
                assert (await client.get(f"{VIEWER_ORIGIN}/?token={viewer.shared.session.relay_token}")).status_code == 200

                assert (await client.post(link + "/done", data={"lease": lease}, headers={"Origin": APP_ORIGIN})).status_code == 303
                assert viewer.shared is not None
                writer.close()
                await writer.wait_closed()
                assert await asyncio.wait_for(reader.read(), 2) == b""
                assert (await client.get(link)).status_code == 410
        finally:
            writer.close()
            await writer.wait_closed()


@pytest.mark.anyio
async def test_close_browser_returns_to_chat_before_cleanup(origins, upstream, monkeypatch):
    from tobbyinbox.app import chat

    started, finish = asyncio.Event(), asyncio.Event()
    handed_off = asyncio.Event()
    session = viewer.current

    async def slow_close():
        started.set()
        await finish.wait()
        viewer._session = None

    async def handoff(_recipient):
        handed_off.set()

    monkeypatch.setattr(viewer, "close", slow_close)
    monkeypatch.setattr(chat.host, "handoff_profile", handoff)
    prompting = None
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=APP_ORIGIN,
        auth=("tobbyinbox", "test-token"),
    ) as client:
        try:
            async with asyncio.timeout(1):
                page = await client.get("/")
                assert 'method="post" action="/browser/finish"' in page.text
                assert 'Close browser</button>' in page.text
                assert 'id="browser-reminder">' in page.text
                assert (await client.get("/browser/status")).json() == {"can_close": True}
                response = await client.post("/browser/finish", headers={"Origin": APP_ORIGIN})
                assert response.status_code == 303 and response.headers["location"] == "/"
                await started.wait()
                assert viewer.reserved and session.closed.is_set()
                page = await client.get("/")
                assert page.status_code == 200
                assert 'id="browser-reminder" hidden' in page.text
                assert (await client.get("/browser/status")).json() == {"can_close": False}
            prompting = asyncio.create_task(chat_prompt("inbox", "main", "Hello", None))
            await asyncio.sleep(0)
            assert not prompting.done() and not handed_off.is_set()
        finally:
            finish.set()
            await viewer.wait_for_close()
        assert await prompting == "Hello"
        assert handed_off.is_set() and not viewer.reserved
        assert 'id="browser-reminder" hidden' in (await client.get("/")).text
        assert (await client.get("/browser/status")).json() == {"can_close": False}
