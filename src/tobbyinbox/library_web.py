"""Browse and search the library from the authenticated web UI."""


import secrets

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from markdown_it import MarkdownIt
from markupsafe import Markup

from tobbyinbox.browser import state_path
from tobbyinbox.diagrams import render_svg, svg_block
from tobbyinbox.library import Library, LibraryNotFound, RulesChanged, USER_RULES
from tobbyinbox.web_access import same_origin
from tobbyinbox.web_ui import render_workspace

markdown = MarkdownIt("commonmark", {"html": False}).enable("table")
markdown.block.ruler.before("html_block", "svg_block", svg_block, {"alt": ["paragraph"]})
markdown.renderer.rules["svg_block"] = render_svg


def render(request: Request, *, status_code: int = 200, **context):
    return render_workspace(
        request,
        "library.html",
        context,
        status_code=status_code,
        referrer_policy="same-origin" if context.get("editing_rules") else "no-referrer",
    )


def library_router(require_owner) -> APIRouter:
    router = APIRouter(prefix="/library", dependencies=[Depends(require_owner)])

    def document_page(request: Request, path: str, *, conflict: str | None = None):
        try:
            document = Library(state_path()).read(path)
        except LibraryNotFound as error:
            raise HTTPException(404, str(error)) from error
        content = markdown.render(document.body)
        return render(
            request, document=document, editing_rules=document.path == USER_RULES,
            conflict=conflict, status_code=409 if conflict is not None else 200,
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

    @router.post("/USER-RULES.md", dependencies=[Depends(same_origin)])
    def save_rules(request: Request, revision: str = Form(...), body: str = Form("")):
        try:
            Library(state_path()).save_rules(body, revision)
        except RulesChanged:
            return document_page(request, USER_RULES, conflict=body)
        except LibraryNotFound as error:
            raise HTTPException(404, str(error)) from error
        return RedirectResponse("/library/USER-RULES.md", status_code=303)

    @router.get("/{path:path}")
    def open_document(request: Request, path: str):
        return document_page(request, path)

    return router
