"""TobbyInbox added to a home screen: DESIGN.md, "Installed as an app"."""

import json
import re
import struct
from pathlib import Path
from urllib.parse import urljoin

import httpx
import pytest

from tobbyinbox.app import app
from tobbyinbox.web_access import sessions
from tobbyinbox.web_ui import UI_ROOT

ORIGIN = "http://testserver"
PAGE = {"User-Agent": "Mozilla/5.0 (iPhone)", "Accept": "text/html,application/xhtml+xml,*/*;q=0.8"}
FETCH = {"User-Agent": "Mozilla/5.0 (iPhone)", "Accept": "*/*"}
OWNER = ("tobbyinbox", "test-token")


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def state(monkeypatch, tmp_path):
    monkeypatch.setenv("TOBBYINBOX_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("TOBBYINBOX_ACCESS_TOKEN", OWNER[1])
    for name in ("LOGIN_ID", "APP_ORIGIN", "VIEWER_ORIGIN"):
        monkeypatch.delenv(f"TOBBYINBOX_{name}", raising=False)
    with sessions.opened(tmp_path, *OWNER):
        yield tmp_path


def browser(origin=ORIGIN, **options):
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    return httpx.AsyncClient(transport=transport, base_url=origin, headers=PAGE, **options)


async def sign_in(client):
    reply = await client.post(
        "/sign-in", data={"username": OWNER[0], "password": OWNER[1]}, headers={"Origin": ORIGIN})
    assert reply.status_code == 303


def png(data: bytes) -> tuple[int, int, bool]:
    """Return the width and height of a PNG and whether it can be transparent."""
    assert data.startswith(b"\x89PNG\r\n\x1a\n")
    width, height, _, colour_type = struct.unpack(">IIBB", data[16:26])
    return width, height, colour_type in (4, 6) or b"tRNS" in data


# The scheme is what a trusted proxy with HTTPS reports.
@pytest.mark.parametrize("origin", [ORIGIN, "https://inbox.example"])
@pytest.mark.anyio
async def test_manifest_and_icons_load_while_signed_out(state, origin):
    async with browser(origin) as client:
        page = await client.get("/sign-in")
        href = re.search(r'<link rel="manifest" href="([^"]+)"', page.text)[1]
        reply = await client.get(href)
        assert reply.status_code == 200
        assert reply.headers["content-type"].startswith("application/manifest+json")
        assert "set-cookie" not in reply.headers

        manifest = json.loads(reply.content)
        assert manifest["name"] and len(manifest["short_name"]) <= 12
        assert manifest["display"] == "standalone"
        for field in ("id", "start_url", "scope"):
            assert urljoin(origin + href, manifest[field]) == origin + "/"

        found = set()
        for icon in manifest["icons"]:
            address = urljoin(origin + href, icon["src"])
            assert address.startswith(origin + "/static/")
            image = await client.get(address)
            assert image.status_code == 200 and image.headers["content-type"] == icon["type"] == "image/png"
            width, height, transparent = png(image.content)
            assert icon["sizes"] == f"{width}x{height}"
            purpose = icon.get("purpose", "any")
            assert purpose == "any" or not transparent
            found.add((width, purpose))
        assert found == {(192, "any"), (512, "any"), (512, "maskable")}

        touch = re.search(r'<link rel="apple-touch-icon" sizes="180x180" href="([^"]+)"', page.text)[1]
        assert png((await client.get(touch)).content) == (180, 180, False)


@pytest.mark.anyio
async def test_every_page_can_be_added_to_a_home_screen(state):
    async with browser() as client:
        pages = [await client.get("/sign-in"), await client.get("/nowhere")]
        await sign_in(client)
        pages += [await client.get(path) for path in ("/", "/todos", "/library/", "/schedule", "/account")]
        for page in pages:
            for tag in ('rel="manifest"', 'rel="apple-touch-icon"', 'name="apple-mobile-web-app-title"',
                        "viewport-fit=cover", 'rel="icon"'):
                assert page.text.count(tag) == 1
        for page in pages[2:]:
            assert "data-app-back" in page.text and "data-app-reload" in page.text


def test_manifest_is_packaged():
    package_data = (Path(__file__).parents[1] / "pyproject.toml").read_text()
    assert '"static/*.webmanifest"' in package_data
    assert (UI_ROOT / "static/app.webmanifest").is_file()


@pytest.mark.parametrize("path, status, message", [
    ("/nowhere", 404, "There is no such page."),
    ("/todos/999", 404, "not found"),
    ("/todos/word", 422, "missing or not valid"),
    ("/library/missing.md", 404, ""),
    ("/schedule/results/missing", 404, "Run not found."),
    ("/browser", 503, "Start the app with a viewer origin."),
    ("/browser/start", 405, "Method Not Allowed"),
])
@pytest.mark.anyio
async def test_failed_page_has_links_and_fetch_still_gets_json(state, path, status, message):
    async with browser() as client:
        await sign_in(client)
        page = await client.get(path)
        assert page.status_code == status and page.headers["content-type"].startswith("text/html")
        assert message.lower() in page.text.lower()
        assert '<a href="/">Open Chat</a>' in page.text and '<a href="">Try again</a>' in page.text
        assert page.headers["cache-control"] == "no-store"
        assert page.headers["content-security-policy"] == "frame-ancestors 'none'"

        data = await client.get(path, headers=FETCH)
        assert data.status_code == status and "detail" in data.json()


@pytest.mark.anyio
async def test_failed_form_offers_no_repeat(state):
    async with browser() as client:
        await sign_in(client)
        page = await client.post("/todos/999/complete", headers={"Origin": ORIGIN})
        assert page.status_code == 404
        assert "Open Chat" in page.text and "Try again" not in page.text and "data-app-reload" not in page.text


@pytest.mark.anyio
async def test_error_page_escapes_the_message_and_keeps_headers(state):
    async with browser() as client:
        await sign_in(client)
        page = await client.get("/library/%3Cscript%3Ealert(1)%3C/script%3E.md")
        assert page.status_code == 404 and "<script>alert" not in page.text
        # A signed-out browser still goes to the sign-in page, and a script still gets the challenge.
        client.cookies.clear()
        assert (await client.get("/todos")).status_code == 303
        script = await client.get("/todos", headers={"User-Agent": "tool/1", "Accept": "text/html"})
        assert script.status_code == 401 and script.headers["www-authenticate"].startswith("Basic")


@pytest.mark.anyio
async def test_unexpected_failure_shows_no_details(state, monkeypatch):
    def fail(*args, **options):
        raise RuntimeError("private detail")

    monkeypatch.setattr("tobbyinbox.app.account_page", fail)
    async with browser() as client:
        await sign_in(client)
        page = await client.get("/account")
        assert page.status_code == 500 and "Open Chat" in page.text and "private detail" not in page.text
        assert (await client.get("/account", headers=FETCH)).text == "Internal Server Error"
