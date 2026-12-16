"""Browse and search the library from the authenticated web UI."""

from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.templating import Jinja2Templates
from markdown_it import MarkdownIt
from markupsafe import Markup

from tobbyinbox.browser import state_path
from tobbyinbox.library import Library, LibraryNotFound

templates = Jinja2Templates(directory=Path(__file__).with_name("templates"))
markdown = MarkdownIt("commonmark", {"html": False}).enable("table")


def render(request: Request, **context):
    return templates.TemplateResponse(
        request,
        "library.html",
        context,
        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
    )


def library_router(require_owner) -> APIRouter:
    router = APIRouter(prefix="/library", dependencies=[Depends(require_owner)])

    def document_page(request: Request, path: str):
        try:
            document = Library(state_path()).read(path)
        except LibraryNotFound as error:
            raise HTTPException(404, str(error)) from error
        return render(
            request, document=document,
            show_title=not document.body.lstrip().startswith("# "),
            content=Markup(markdown.render(document.body)),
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
