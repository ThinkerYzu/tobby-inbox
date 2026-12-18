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


def test_diagram_rules_upgrade_only_the_original_guide(tmp_path):
    from tobbyinbox.library import ORIGINAL_ROOT_RULES

    guide = Library(tmp_path).root / "MAINTENANCE.md"
    current = guide.read_text()
    assert "`mermaid`" in current and "`<svg>`" in current
    guide.write_text(ORIGINAL_ROOT_RULES)
    Library(tmp_path)
    assert guide.read_text() == current
    custom = ORIGINAL_ROOT_RULES + "\nUse our house style.\n"
    guide.write_text(custom)
    Library(tmp_path)
    assert guide.read_text() == custom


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
