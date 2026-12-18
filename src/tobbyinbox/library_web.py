"""Browse and search the library from the authenticated web UI."""


import secrets

from fastapi import APIRouter, Depends, HTTPException, Request
from markdown_it import MarkdownIt
from markupsafe import Markup

from tobbyinbox.browser import state_path
from tobbyinbox.diagrams import render_svg, svg_block
from tobbyinbox.library import Library, LibraryNotFound
from tobbyinbox.web_ui import render_workspace

markdown = MarkdownIt("commonmark", {"html": False}).enable("table")
markdown.block.ruler.before("html_block", "svg_block", svg_block, {"alt": ["paragraph"]})
markdown.renderer.rules["svg_block"] = render_svg


def render(request: Request, **context):
    return render_workspace(
        request,
        "library.html",
        context,
        referrer_policy="no-referrer",
    )


def library_router(require_owner) -> APIRouter:
    router = APIRouter(prefix="/library", dependencies=[Depends(require_owner)])

    def document_page(request: Request, path: str):
        try:
            document = Library(state_path()).read(path)
        except LibraryNotFound as error:
            raise HTTPException(404, str(error)) from error
        content = markdown.render(document.body)
        return render(
            request, document=document,
            diagram_nonce=secrets.token_hex(16) if 'class="language-mermaid"' in content else None,
            show_title=not document.body.lstrip().startswith("# "),
            content=Markup(content),
        )

    @router.get("/")
    def browse(request: Request):
        return document_page(request, "README.md")

    @router.get("/search")
    def search(request: Request, query: str = ""):
        items = []
        if query.strip():
            try:
                items = Library(state_path()).search(query)
            except ValueError as error:
                return render(request, search=True, query=query, items=[], error=str(error))
        return render(request, search=True, query=query, items=items)

    @router.get("/{path:path}")
    def open_document(request: Request, path: str):
        return document_page(request, path)

    return router
