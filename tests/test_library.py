import shutil
import sys

import httpx
from mcp import Client, StdioServerParameters
import pytest

from tobbyinbox.app import app
from tobbyinbox.library import Library, LibraryNotFound, MAP, PROFILE_QUESTIONS, USER_PROFILE

FILE = {
    "slug": "community-center-pass",
    "title": "Community center pass",
    "description": "Renewal deadline for the community center membership.",
    "question": "When does the center membership expire?",
    "body": "The membership expires **June 30**.",
}
DOCUMENT = "personal-information/community-center-pass.md"


@pytest.fixture
def anyio_backend():
    return "asyncio"


def test_virtual_guides_archive_old_files_without_overwriting_backups(tmp_path):
    from tobbyinbox.library import GUIDES, USER_RULES

    library = Library(tmp_path)
    for name, guide in GUIDES.items():
        path = library.root / name
        assert not path.exists()
        assert library.read(name).body == guide
        path.write_bytes(b"Custom rules\r\n")
        path.with_suffix(".md.bak").write_text("Earlier backup")
        assert library.read(name).body == guide
        with pytest.raises(ValueError, match="read-only"):
            library.update(name, body="Replace")
    reopened = Library(tmp_path)
    for name in GUIDES:
        path = library.root / name
        assert not path.exists()
        assert path.with_suffix(".md.bak").read_text() == "Earlier backup"
        assert path.with_suffix(".md.bak.1").read_bytes() == b"Custom rules\r\n"
    assert "Black or dark lines can disappear" in reopened.read("MAINTENANCE.md").body
    assert "USER-RULES.md" in reopened.read("MAINTENANCE.md").body
    reopened.update(USER_RULES, body="Use short titles.")
    assert Library(tmp_path).read(USER_RULES).body == "Use short titles."
    with pytest.raises(ValueError, match="only the body"):
        reopened.update(USER_RULES, title="New title")


def test_guide_links_cannot_redirect_writes(tmp_path):
    from tobbyinbox.library import USER_RULES

    library = Library(tmp_path)
    target = tmp_path / "outside.md"
    target.write_text("private")
    (library.root / "MAINTENANCE.md").symlink_to(target)
    rules = library.root / USER_RULES
    rules.unlink()
    rules.symlink_to(target)
    reopened = Library(tmp_path)
    assert "private" not in reopened.read("MAINTENANCE.md").body
    with pytest.raises(LibraryNotFound):
        reopened.update(USER_RULES, body="overwrite")
    assert target.read_text() == "private"


def test_library_initializes_maps_and_rules_and_updates_in_place(tmp_path):
    library = Library(tmp_path)
    assert "[Personal Information](personal-information/README.md)" in library.read("README.md").body
    assert "Find a personal reference document" in library.read(MAP).body
    assert "Scope" in library.read("personal-information/MAINTENANCE.md").body.title()
    assert [document.path for document in library.list()] == [USER_PROFILE]

    original = library.file(**FILE)
    assert original.path == DOCUMENT
    assert FILE["question"] in library.read(MAP).body
    assert "[Community center pass](community-center-pass.md)" in library.read(MAP).body
    assert Library(tmp_path).search("membership renewal deadline") == [original]
    with pytest.raises(ValueError, match="already exists"):
        library.file(**FILE)

    updated = library.update(DOCUMENT, question="When should I renew the pass?", body="Renew in May.")
    assert {document.path for document in library.list()} == {USER_PROFILE, updated.path}
    assert "When should I renew the pass?" in library.read(MAP).body
    assert "When does the center membership expire?" not in library.read(MAP).body
    assert library.search("renew May membership") == [updated]


def test_user_profile_is_seeded_in_existing_libraries_and_preserves_answers(tmp_path):
    library = Library(tmp_path)
    existing = library.file(**FILE)
    profile_path = library.root / USER_PROFILE
    profile_path.unlink()

    reopened = Library(tmp_path)
    profile = reopened.read(USER_PROFILE)
    assert all(f"## {question}\n\nUnanswered." in profile.body for question in PROFILE_QUESTIONS)
    assert "[User profile](user-profile.md)" in reopened.read(MAP).body
    assert reopened.read(DOCUMENT) == existing

    updated = reopened.update(USER_PROFILE, body=profile.body.replace("Unanswered.", "Track project milestones.", 1))
    assert Library(tmp_path).read(USER_PROFILE) == updated


def test_library_rejects_outside_paths_and_preserves_the_filing_guides(tmp_path):
    library = Library(tmp_path)
    outside = tmp_path / "private.md"
    outside.write_text("Unrelated data")
    (library.topic / "outside.md").symlink_to(outside)
    with pytest.raises(LibraryNotFound):
        library.read("../private.md")
    with pytest.raises(LibraryNotFound):
        library.read("personal-information/outside.md")
    with pytest.raises(ValueError, match="filename"):
        library.file(**{**FILE, "slug": "../private"})
    with pytest.raises(ValueError, match="document in the Personal Information"):
        library.update(MAP, body="Replace the map.")
    assert outside.read_text() == "Unrelated data"


@pytest.fixture
async def owner(tmp_path, monkeypatch):
    monkeypatch.setenv("TOBBYINBOX_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("TOBBYINBOX_ACCESS_TOKEN", "test-token")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver",
    ) as client:
        yield client


@pytest.mark.anyio
async def test_owner_browses_and_searches_markdown_without_executing_html(owner, tmp_path):
    assert (await owner.get("/library/")).status_code == 401
    owner.auth = ("tobbyinbox", "test-token")

    library = Library(tmp_path)
    library.file(**{**FILE, "body": FILE["body"] + "\n\n<script>alert('example')</script>"})
    root = await owner.get("/library/")
    assert root.status_code == 200
    assert 'href="personal-information/README.md"' in root.text
    subject = await owner.get("/library/" + MAP)
    assert "When does the center membership expire?" in subject.text
    assert 'href="community-center-pass.md"' in subject.text
    page = await owner.get("/library/" + DOCUMENT)
    assert "<strong>June 30</strong>" in page.text
    assert "<script>" not in page.text and "&lt;script&gt;" in page.text
    results = await owner.get("/library/search", params={"query": "renewal deadline"})
    assert f'href="/library/{DOCUMENT}"' in results.text
    assert (await owner.get("/library/%2E%2E/private.md")).status_code == 404


@pytest.mark.anyio
@pytest.mark.skipif(shutil.which("tabbraid") is None, reason="Install the browser extra.")
async def test_mcp_files_once_and_finds_the_document_in_a_later_session(owner, tmp_path):
    owner.auth = ("tobbyinbox", "test-token")

    def gateway(profile):
        return Client(StdioServerParameters(command=sys.executable, args=[
            "-m", "tobbyinbox.browser_mcp", "--tabbraid", "tabbraid",
            "--profile", str(tmp_path / profile), "--database", str(tmp_path / "scripts.sqlite3"),
        ]), mode="2026-07-28", read_timeout_seconds=15)

    async with gateway("first") as client:
        filed = await client.call_tool("library.file", FILE)
        assert not filed.is_error, filed
        assert filed.structured_content["path"] == DOCUMENT

    subject = await owner.get("/library/" + MAP)
    assert 'href="community-center-pass.md"' in subject.text
    assert "June 30" in (await owner.get("/library/" + DOCUMENT)).text

    async with gateway("later") as client:
        found = await client.call_tool("library.search", {"query": "renewal deadline membership"})
        assert not found.is_error, found
        document, = found.structured_content["documents"]
        assert document["path"] == DOCUMENT
        opened = await client.call_tool("library.open", {"path": document["path"]})
        assert opened.structured_content["body"] == FILE["body"] + "\n"
        deleted = await client.call_tool("library.delete", {"path": DOCUMENT})
        assert not deleted.is_error, deleted
        assert deleted.structured_content == {"deleted": DOCUMENT}
        assert (await client.call_tool("library.delete", {"path": DOCUMENT})).is_error
    assert (await owner.get("/library/" + DOCUMENT)).status_code == 404
    assert "community-center-pass.md" not in (await owner.get("/library/" + MAP)).text


def test_static_svg_is_an_image_and_code_examples_stay_literal():
    from base64 import b64decode
    from tobbyinbox.library_web import markdown

    source = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 50 50">
<title>A &amp; B</title>

<circle cx="20" cy="20" r="5" fill="url(#shade)"/>
</svg>"""
    html = markdown.render(source + "\n\n**Next**")
    assert '<img class="library-diagram" alt="A &amp; B" src="data:image/svg+xml;base64,' in html
    assert b'<circle' in b64decode(html.split("base64,")[1].split('"')[0])
    assert "<strong>Next</strong>" in html
    assert "&lt;svg" in markdown.render(f"```svg\n{source}\n```")


@pytest.mark.parametrize("source, alt", [
    ('<svg aria-label="Label"><desc>Text</desc><title>Title</title></svg>', "Title"),
    ('<svg aria-label="Label"><desc>Text</desc></svg>', "Label"),
    ('<svg><desc>\n  Text\n</desc></svg>', "Text"),
    ('<svg><desc> </desc></svg>', "Diagram"),
    ('<svg><desc/></svg>', "Diagram"),
    ('<svg><g><desc>Part</desc></g></svg>', "Diagram"),
    ('<svg></svg>', "Diagram"),
    ('<svg><desc>"A" &lt; B &amp; C</desc></svg>', "&quot;A&quot; &lt; B &amp; C"),
])
def test_svg_alt_text_comes_from_the_first_source_present(source, alt):
    from tobbyinbox.diagrams import static_svg

    assert f' alt="{alt}" src=' in static_svg(source)


@pytest.mark.parametrize("source", [
    '<svg onload="run()"></svg>',
    '<svg><script>run()</script></svg>',
    '<svg><foreignObject/></svg>',
    '<svg><image href="https://example.org/a"/></svg>',
    '<svg><path fill="url(https://example.org/b)"/></svg>',
    '<svg><style>body {display:none}</style></svg>',
    '<svg><path></svg>',
    '<svg><text>incomplete',
])
def test_unsupported_svg_is_escaped(source):
    from tobbyinbox.library_web import markdown

    html = markdown.render(source)
    assert "&lt;svg" in html and "<svg" not in html and "<img" not in html


@pytest.mark.anyio
async def test_mermaid_uses_local_sandbox_and_preserves_source(owner, tmp_path):
    owner.auth = ("tobbyinbox", "test-token")
    library = Library(tmp_path)
    body = "```mermaid\nflowchart LR\nA --> B\n```"
    library.file(**{**FILE, "body": body})
    page = await owner.get("/library/" + DOCUMENT)
    assert 'sandbox="allow-scripts"' in page.text
    assert "allow-same-origin" not in page.text
    assert "default-src &#39;none&#39;" in page.text
    assert "/static/mermaid.min.js?v=" in page.text
    assert "A --&gt; B" in page.text
    assert library.read(DOCUMENT).body.strip() == body
    assert "diagram-renderer" not in (await owner.get("/library/")).text


@pytest.mark.anyio
async def test_user_rules_editor_and_agent_share_preferences(owner, tmp_path):
    from tobbyinbox.browser_mcp import library_tool
    from tobbyinbox.library import USER_RULES

    url = "/library/USER-RULES.md"
    headers = {"Origin": "http://testserver"}
    assert (await owner.post(url, headers=headers)).status_code == 401
    owner.auth = ("tobbyinbox", "test-token")
    assert url in (await owner.get("/library/")).text
    for path in ("MAINTENANCE.md", "personal-information/MAINTENANCE.md"):
        page = await owner.get("/library/" + path)
        assert page.status_code == 200 and "Save rules" not in page.text
        assert (await owner.post("/library/" + path, headers=headers)).status_code == 405
        assert "read-only" in library_tool("library.open", {"path": path}, tmp_path)["body"]
    revision = Library(tmp_path).read(USER_RULES).revision
    assert revision in (await owner.get(url)).text
    data = {"revision": revision, "body": "File by year."}
    assert (await owner.post(url, data=data)).status_code == 403
    assert (await owner.post(url, data=data, headers=headers)).status_code == 303
    assert library_tool("library.open", {"path": USER_RULES}, tmp_path)["body"] == data["body"]
    library_tool("library.update", {"path": USER_RULES, "body": "File by month."}, tmp_path)
    conflict = await owner.post(url, data=data, headers=headers)
    assert conflict.status_code == 409
    assert "File by year." in conflict.text and "File by month." in conflict.text
    assert Library(tmp_path).read(USER_RULES).body == "File by month."


def test_delete_removes_document_and_preserves_other_links(tmp_path):
    library = Library(tmp_path)
    library.file(**FILE)
    other = library.file("index", "Index", "Links", "Where?", "[Pass](community-center-pass.md)")
    library.delete(DOCUMENT)
    assert not (library.root / DOCUMENT).exists()
    assert not library.search("membership")
    assert "community-center-pass.md" not in library.read(MAP).body
    assert "index.md" in library.read(MAP).body
    assert library.read(other.path) == other
    with pytest.raises(LibraryNotFound):
        library.delete(DOCUMENT)


def test_delete_rejects_reserved_and_indirect_paths(tmp_path):
    library = Library(tmp_path)
    original = library.file(**FILE)
    (library.topic / "alias.md").symlink_to(library.root / DOCUMENT)
    for path in (
        "README.md", MAP, USER_PROFILE, "USER-RULES.md", "MAINTENANCE.md",
        "personal-information/MAINTENANCE.md", "../private.md", str(library.root / DOCUMENT),
        "personal-information/../" + DOCUMENT, "personal-information/nested/file.md",
    ):
        with pytest.raises(ValueError):
            library.delete(path)
    with pytest.raises(LibraryNotFound):
        library.delete("personal-information/alias.md")
    assert library.read(DOCUMENT) == original
    assert (library.topic / "alias.md").is_symlink()


def test_delete_rolls_back_if_map_write_fails(tmp_path, monkeypatch):
    library = Library(tmp_path)
    original = library.file(**FILE)
    before = library.read(MAP)

    def fail():
        raise OSError("disk full")

    monkeypatch.setattr(library, "_write_map", fail)
    with pytest.raises(OSError, match="disk full"):
        library.delete(DOCUMENT)
    assert library.read(DOCUMENT) == original
    assert library.read(MAP) == before
