"""Owner interface for personal to-dos."""

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse

from tobbyinbox.browser import state_path
from tobbyinbox.todos import TodoNotFound, TodoStore
from tobbyinbox.web_access import same_origin
from tobbyinbox.web_ui import render_workspace


def open_todos() -> TodoStore:
    return TodoStore(state_path() / "todos.sqlite3")


def render(request: Request, section: str, *, error: str | None = None, **context):
    return render_workspace(
        request,
        "todos.html",
        {"section": section, "error": error, **context},
        status_code=422 if error else 200,
        referrer_policy="same-origin",
    )


def detail(request: Request, store: TodoStore, todo_id: int, **context):
    try:
        item, notes = store.view(todo_id)
    except TodoNotFound as error:
        raise HTTPException(404, str(error)) from error
    return render(request, "detail", item=item, notes=notes, todos=store.list("all"), **context)


def see_todo(todo_id: int) -> RedirectResponse:
    return RedirectResponse(f"/todos/{todo_id}", status_code=303)


def todos_router(require_owner) -> APIRouter:
    router = APIRouter(prefix="/todos", dependencies=[Depends(require_owner)])

    @router.get("")
    def list_todos(request: Request, status: Literal["open", "ready", "blocked", "completed", "all"] = "open"):
        return render(request, "list", status=status, items=open_todos().list(status))

    @router.get("/new")
    def new_todo(request: Request):
        return render(request, "new")

    @router.post("/new", dependencies=[Depends(same_origin)])
    def create_todo(request: Request, title: Annotated[str, Form()], details: Annotated[str, Form()] = ""):
        try:
            item = open_todos().create(title, details)
        except ValueError as error:
            return render(request, "new", error=str(error), title=title, details=details)
        return see_todo(item.id)

    @router.get("/{todo_id}")
    def view_todo(request: Request, todo_id: int):
        return detail(request, open_todos(), todo_id)

    @router.post("/{todo_id}/edit", dependencies=[Depends(same_origin)])
    def update_todo(
        request: Request, todo_id: int, title: Annotated[str, Form()],
        details: Annotated[str, Form()] = "",
    ):
        store = open_todos()
        try:
            store.update(todo_id, title=title, details=details)
        except TodoNotFound as error:
            raise HTTPException(404, str(error)) from error
        except ValueError as error:
            return detail(request, store, todo_id, error=str(error), title=title, details=details)
        return see_todo(todo_id)

    @router.post("/{todo_id}/progress", dependencies=[Depends(same_origin)])
    def add_progress(request: Request, todo_id: int, text: Annotated[str, Form()]):
        store = open_todos()
        try:
            store.add_progress(todo_id, text, author="user")
        except TodoNotFound as error:
            raise HTTPException(404, str(error)) from error
        except ValueError as error:
            return detail(request, store, todo_id, error=str(error), text=text)
        return see_todo(todo_id)

    @router.post("/{todo_id}/prerequisites", dependencies=[Depends(same_origin)])
    def change_prerequisite(
        request: Request, todo_id: int, prerequisite_id: Annotated[int, Form()],
        action: Annotated[Literal["link", "unlink"], Form()],
    ):
        store = open_todos()
        try:
            store.set_prerequisite(todo_id, prerequisite_id, linked=action == "link")
        except TodoNotFound as error:
            raise HTTPException(404, str(error)) from error
        except ValueError as error:
            return detail(request, store, todo_id, error=str(error))
        return see_todo(todo_id)

    @router.post("/{todo_id}/complete", dependencies=[Depends(same_origin)])
    def complete_todo(request: Request, todo_id: int):
        try:
            open_todos().complete(todo_id)
        except ValueError as error:
            return detail(request, open_todos(), todo_id, error=str(error))
        except TodoNotFound as error:
            raise HTTPException(404, str(error)) from error
        return see_todo(todo_id)

    return router
