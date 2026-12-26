import asyncio
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from types import SimpleNamespace

import httpx
import pytest
from r2d2box import SubmitRejected

from tobbyinbox.app import app, chat_config, chat_prompt, viewer
from tobbyinbox.viewer import ProfileBusy, SharedViewer, ViewerSession
from tobbyinbox.web_access import SCRIPT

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
        session = ViewerSession(process, base_url, "upstream", "lease")
        session._tokens[SCRIPT] = "relay"
        monkeypatch.setattr(viewer, "_session", session)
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
                lease = viewer.shared.session.lease
                token = viewer.shared.session.token_for(SCRIPT)
                assert token != lease and f"token={token}" in browser_tab.text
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
                assert done.status_code == 303 and done.headers["Location"] == "/"
                assert '<a href="/" aria-current="page">Chat' in (await client.get("/")).text
                assert (await client.get(f"{VIEWER_ORIGIN}/?token={token}")).status_code == 404
                assert "Reopen browser" in (await client.get(link)).text
                assert "Reopen shared browser" in (await client.get("/browser")).text

                assert await command("agent_begin") == {}
                busy = await client.post(link + "/reopen", headers={"Origin": APP_ORIGIN})
                assert busy.status_code == 409 and "assistant is using this page" in busy.text
                assert await command("agent_end") == {}
                assert (await client.post(link + "/reopen", headers={"Origin": VIEWER_ORIGIN})).status_code == 403
                assert (await client.post(link + "/reopen", headers={"Origin": APP_ORIGIN})).status_code == 303
                assert viewer.shared.session.lease != lease
                assert (await client.get(f"{VIEWER_ORIGIN}/?token={token}")).status_code == 403
                assert (await client.get(f"{VIEWER_ORIGIN}/?token={viewer.shared.session.token_for(SCRIPT)}")).status_code == 200

                stale = await client.post(link + "/done", data={"lease": lease}, headers={"Origin": APP_ORIGIN})
                assert stale.status_code == 303 and stale.headers["Location"] == link
                reopened = await client.post(
                    link + "/done", data={"lease": viewer.shared.session.lease}, headers={"Origin": APP_ORIGIN},
                )
                assert reopened.status_code == 303 and reopened.headers["Location"] == "/"
                writer.close()
                await writer.wait_closed()
                assert await asyncio.wait_for(reader.read(), 2) == b""
                # Our own close ends the read, so the server may not have noticed it yet.
                async with asyncio.timeout(2):
                    while viewer.shares:
                        await asyncio.sleep(0.01)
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


@pytest.mark.anyio
@pytest.mark.parametrize("action", ["done", "skip", "cancel"])
async def test_scheduled_sign_in(origins, upstream, tmp_path, monkeypatch, action):
    import sys
    from ai_crontab import core
    from tobbyinbox import scheduling as jobs

    monkeypatch.setattr(viewer, "_session", None)
    monkeypatch.setenv("TOBBYINBOX_STATE_DIR", str(tmp_path))
    worker = tmp_path / "worker"
    worker.write_text(f"""#!{sys.executable}
import asyncio, os, sys
from pathlib import Path
from tobbyinbox.browser_share import BrowserShare

async def login():
    sys.stdin.readline()
    share = BrowserShare(Path(os.environ["TOBBY_LOGIN_SOCKET"]))
    share.runtime_id = "runtime"
    share.viewer_url = "{upstream[1]}/?token=upstream"
    await share.start("runtime", "Sign in", login_run=os.environ["TOBBY_LOGIN_RUN"])
    while not (await share._command("status"))["done"]:
        await asyncio.sleep(0.1)
    Path({str(tmp_path / 'continued')!r}).touch()
    share.close()

asyncio.run(login())
""")
    worker.chmod(0o700)
    cfg = jobs.scheduler_config()
    (cfg.root / "config.toml").write_text(
        f'claude_bin = "{worker}"\ntime_limit_sec = 3\nmax_concurrent_runs = 2\n')
    cfg = jobs.scheduler_config()
    task = jobs.create_task(cfg, "Login", "* * * * *", "Check mail.")
    other = jobs.create_task(cfg, "Later", "* * * * *", "Other work.")
    async with viewer.accept_shares(), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=APP_ORIGIN,
        auth=("tobbyinbox", "test-token"),
    ) as client:
        run_id = await asyncio.to_thread(jobs.run_now, cfg, task.id)
        with core.open_store(cfg) as store:
            for _ in range(100):
                if viewer.logins:
                    break
                await asyncio.sleep(0.1)
            assert viewer.logins, store.get_run(run_id)
            share, = viewer.logins
            assert viewer.shared is None and not share.uses_main
            assert share.timeout is None
            from tobbyinbox.browser_mcp import TASK_TOOLS, app_call

            for name, args in [
                ("notifications.delete", {"notification_id": share.note_id}),
                ("results.delete", {"run_id": run_id}),
            ]:
                reply = await app_call(name, args, TASK_TOOLS, tmp_path, None, None)
                assert reply.is_error
            assert share.login.read_text() == "" and not share.login_done
            assert "Waiting for you" in (await client.get("/schedule")).text
            note = await client.get(f"/schedule/notifications/{share.note_id}")
            assert share.url in note.text
            page = await client.get(share.url)
            assert "Open the task&#39;s browser" in page.text or "Open the task's browser" in page.text
            assert "TabBraid browser" not in page.text and viewer.shared is None
            opened = await client.post(share.url + "/reopen", headers={"Origin": APP_ORIGIN})
            assert opened.status_code == 303 and viewer.shared is share
            page = await client.get(share.url)
            assert "Skip this run" in page.text and "Cancel schedule" in page.text
            assert "token=upstream" not in page.text
            with pytest.raises(ValueError, match="pending browser"):
                await asyncio.to_thread(jobs.run_now, cfg, other.id)
            if action == "done":
                await asyncio.sleep(3.2)
                assert viewer.shared is share
            response = await client.post(
                share.url + "/done", headers={"Origin": APP_ORIGIN},
                data={"lease": share.session.lease, "action": action},
            )
            assert response.status_code == 303
            for _ in range(100):
                if not store.active_runs():
                    break
                await asyncio.sleep(0.1)
            assert not store.active_runs()
            assert (tmp_path / "continued").exists() == (action == "done")
            assert store.get_task(task.id).enabled == (action != "cancel")
            assert not share.login.exists()


@pytest.mark.anyio
async def test_scheduled_login_keeps_tabbraid_runtime(origins, upstream, tmp_path, monkeypatch):
    import shutil
    import sys
    from ai_crontab import config, core
    from mcp import Client, StdioServerParameters
    from tobbyinbox import scheduling as jobs

    if not shutil.which("tabbraid"):
        pytest.skip("Install the browser extra.")
    monkeypatch.setenv("TOBBYINBOX_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(viewer, "_session", None)
    cfg = jobs.scheduler_config()
    task = jobs.create_task(cfg, "Fixture", "* * * * *", "Check mail.")
    with core.open_store(cfg) as store:
        run_id = store.claim_run(task.id, config.utcnow())
    async with viewer.accept_shares():
        server = StdioServerParameters(command=sys.executable, args=[
            "-m", "tobbyinbox.scheduled_mcp", str(tmp_path), str(tmp_path / "main"),
            "tabbraid", str(viewer.share_socket), run_id,
        ])
        async with Client(server, mode="2026-07-28", read_timeout_seconds=20) as client:
            opened = await client.call_tool("runtime.open", {"url": upstream[1], "operation_id": "open"})
            assert not opened.is_error and "viewer_url" not in opened.structured_content
            from tobbyinbox.browser_mcp import SHARE_TOOL
            tools = {t.name: t for t in (await client.list_tools()).tools}
            assert "browser.login" not in tools
            assert tools["browser.share"].input_schema == SHARE_TOOL.input_schema
            args = {"runtime_id": opened.structured_content["runtime_id"],
                    "instructions": "Complete the verification on this page."}
            wrong = await client.call_tool("browser.share", dict(args, runtime_id="wrong"))
            assert wrong.is_error and not viewer.logins
            pending = asyncio.create_task(client.call_tool("browser.share", args))
            for _ in range(50):
                if viewer.logins or pending.done():
                    break
                await asyncio.sleep(0.1)
            assert viewer.logins and not pending.done()
            share, = viewer.logins
            await viewer.open_login(share)
            assert viewer.shared is share
            assert share.instructions == args["instructions"]
            share.login_done = True
            share.login.unlink()
            viewer.finish_share(share)
            assert not (await pending).is_error
            listing = await client.call_tool("runtime.list", {})
            assert opened.structured_content["runtime_id"] in str(listing.structured_content)


def pending_login(tmp_path, name="login", *, uses_main=False):
    """Register a scheduled page that waits for the owner, as register_login leaves it."""
    share = SharedViewer(name, f"Sign in for {name}.", "http://127.0.0.1:9", "upstream",
                         login=tmp_path / name, task_id=name, note_id=1, uses_main=uses_main)
    viewer.shares[name] = share
    return share


@pytest.fixture
def owner(origins, monkeypatch):
    monkeypatch.setattr(viewer, "shares", {})
    monkeypatch.setattr(viewer, "shared", None)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=APP_ORIGIN,
                             auth=("tobbyinbox", "test-token"), headers={"Origin": APP_ORIGIN})


@pytest.mark.anyio
async def test_scheduled_page_replaces_the_browser_tab_after_confirmation(owner, upstream, tmp_path, monkeypatch):
    share = pending_login(tmp_path)
    standalone = viewer.current
    closed = []

    async def close():
        closed.append(viewer._session)
        viewer._session = None

    monkeypatch.setattr(viewer, "close", close)
    async with owner as client:
        # The open page stays until the owner confirms.
        tab = await client.get("/browser")
        assert "Close browser" in tab.text and share.url in tab.text
        asked = await client.post(share.url + "/reopen")
        assert asked.status_code == 409 and "closes the page you have open" in asked.text
        assert 'name="replace" value="true"' in asked.text
        assert not closed and viewer.current is standalone and viewer.shared is None
        denied = await client.post(share.url + "/reopen", data={"replace": "true"}, headers={"Origin": VIEWER_ORIGIN})
        assert denied.status_code == 403 and not closed

        opened = await client.post(share.url + "/reopen", data={"replace": "true"})
        assert opened.status_code == 303 and closed == [standalone] and viewer.shared is share
        assert "Skip this run" in (await client.get("/browser")).text
        # Opening it again changes nothing.
        session = share.session
        assert (await client.post(share.url + "/reopen")).status_code == 303 and share.session is session


@pytest.mark.anyio
async def test_scheduled_page_only_detaches_another_shared_page(owner, tmp_path, monkeypatch):
    monkeypatch.setattr(viewer, "_session", None)
    chat_page = SharedViewer("chat", "Check the form.", "http://127.0.0.1:9", "upstream")
    viewer.shares["chat"] = chat_page
    viewer.reopen_share(chat_page)
    first, second = pending_login(tmp_path, "first"), pending_login(tmp_path, "second")
    async with owner as client:
        old = chat_page.session
        assert (await client.post(first.url + "/reopen")).status_code == 303
        assert viewer.shared is first and old.closed.is_set() and chat_page.session is None and chat_page.timeout is None
        # The other scheduled page goes back to waiting and can be opened again.
        stale = first.session.lease
        assert (await client.post(second.url + "/reopen")).status_code == 303
        assert viewer.shared is second and viewer.logins == [first, second]
        late = await client.post(first.url + "/done", data={"lease": stale})
        assert late.headers["Location"] == first.url and not first.login_ended
        done = await client.post(second.url + "/done", data={"lease": second.session.lease})
        assert done.headers["Location"] == "/schedule/notifications" and second.login_done
        assert "This browser step has ended." in (await client.get(second.url)).text
        assert (await client.post(second.url + "/reopen")).status_code == 409
        assert (await client.post(first.url + "/reopen")).status_code == 303 and viewer.shared is first
        viewer.finish_share(first)
        # Chat's page is still there to reopen.
        assert (await client.post(chat_page.url + "/reopen")).status_code == 303 and viewer.shared is chat_page
        viewer.finish_share(chat_page)


@pytest.mark.anyio
async def test_run_that_ends_while_the_browser_closes_is_not_opened(owner, upstream, tmp_path, monkeypatch):
    share = pending_login(tmp_path)

    async def close():
        viewer._session = None
        viewer.shares.pop(share.id)

    monkeypatch.setattr(viewer, "close", close)
    with pytest.raises(ProfileBusy, match="ended"):
        await viewer.open_login(share, replace=True)
    assert viewer.shared is None and share.session is None


@pytest.mark.anyio
async def test_chat_works_while_a_task_with_its_own_profile_waits(owner, tmp_path, monkeypatch):
    monkeypatch.setattr(viewer, "_session", None)
    share = pending_login(tmp_path)
    assert not viewer.holds_main
    await viewer.open_login(share)
    assert viewer.reserved and not viewer.holds_main
    share.uses_main = True
    assert viewer.holds_main
    viewer.finish_share(share)
    assert viewer.holds_main
    with pytest.raises(SubmitRejected, match="shared browser step"):
        await chat_prompt("inbox", "main", "Continue.", None)
