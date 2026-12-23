"""Owner interface for tasks, results, and scheduler notifications."""

import json
from typing import Annotated, Literal

from ai_crontab import core, model
from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, field_validator

from tobbyinbox import scheduling as jobs
from tobbyinbox.browser import profile_path
from tobbyinbox.mailbox import RequestError
from tobbyinbox.scripts import ScriptError, ScriptRegistry
from tobbyinbox.web_access import same_origin
from tobbyinbox.web_ui import render_workspace


class TaskForm(BaseModel):
    name: str = ""
    schedule: str = ""
    prompt: str = ""
    script: str = ""
    revision: int | None = None
    url: str = ""
    arguments: str = "{}"
    notify: bool = False
    browser_profile: Literal["", "own", "main"] = ""

    @field_validator("revision", mode="before")
    @classmethod
    def blank_revision_is_latest(cls, revision: str | int | None) -> str | int | None:
        return None if revision == "" else revision

    @classmethod
    def from_task(cls, task: model.Task, *, own_profile: bool) -> "TaskForm":
        job = jobs.BrowserJob.decode(task.prompt)
        if job:
            return cls(
                name=task.name, schedule=task.schedule, script=job.name, revision=job.revision,
                url=job.url, arguments=json.dumps(job.arguments), notify=job.notify,
            )
        return cls(name=task.name, schedule=task.schedule, prompt=task.prompt,
                   browser_profile="own" if own_profile else "main")

    @property
    def own_profile(self) -> bool | None:
        """The submitted browser choice, or None when the form has none or runs a browser script."""
        return None if self.script or not self.browser_profile else self.browser_profile == "own"

    def execution(self, cfg) -> str:
        inputs = json.loads(self.arguments) if self.script else None
        return jobs.task_prompt(
            cfg=cfg, prompt=self.prompt, name=self.script, revision=self.revision, url=self.url,
            arguments=inputs, profile=profile_path().name, notify=self.notify,
        )


def render(request: Request, cfg, section: str, *, form_requests=(), **context):
    runs, seen, unread_notes = jobs.inbox_state(cfg)
    return render_workspace(
        request,
        "schedule.html",
        {
            "section": section, "runs": runs, "seen": seen, "notes_count": unread_notes + len(form_requests),
            "form_requests": form_requests,
            "results_count": sum(run.id not in seen for run, _ in runs), **context,
        },
        referrer_policy="same-origin",
    )


def declared_permissions(registry: ScriptRegistry, entry: dict) -> list[str]:
    """Describe the most a run of this application revision can be granted.

    Returns one line per declared permission, or an empty list when the revision
    is not in the registry.
    """
    try:
        permissions = registry.get_application(entry["name"], entry["revision"])["permissions"]
    except ScriptError:
        return []
    return [method if value is True else f"{method}: {', '.join(value)}"
            for method, value in sorted(permissions.items()) if value]


def editor(request: Request, cfg, fields: TaskForm, *, task_id=None, error=None):
    registry = ScriptRegistry(cfg.root.parent / "scripts.sqlite3")
    applications = None
    if task_id and jobs.is_agent_prompt(jobs.get_task(cfg, task_id)):
        applications = [{**entry, "declared": declared_permissions(registry, entry)}
                        for entry in jobs.permission_sites(cfg, task_id)]
    return render(
        request, cfg, "edit", fields=fields, task_id=task_id, error=error,
        scripts=registry.list(), applications=applications,
        own_profile=task_id in jobs.own_profile_paths(cfg),
    )


def task_or_404(cfg, task_id):
    try:
        return jobs.get_task(cfg, task_id)
    except core.TaskNotFound as error:
        raise HTTPException(404, "Task not found.") from error


def schedule_router(require_owner, viewer=None) -> APIRouter:
    router = APIRouter(prefix="/schedule", dependencies=[Depends(require_owner)])

    def form_requests():
        return viewer.requests.open_jobs if viewer else []

    @router.get("")
    def tasks(request: Request):
        cfg = jobs.scheduler_config()
        tasks, running = jobs.task_overview(cfg)
        waiting = {job.run.task_id: ("/schedule/notifications", "Form request open")
                   for job in form_requests() if job.run}
        if viewer:
            waiting.update((share.task_id, (share.url, "Waiting for you")) for share in viewer.logins)
        return render(request, cfg, "tasks", tasks=tasks, running=running, waiting=waiting)

    @router.get("/counts")
    def counts():
        runs, seen, unread_notes = jobs.inbox_state(jobs.scheduler_config())
        return {
            "results": sum(run.id not in seen for run, _ in runs),
            "notifications": unread_notes + len(form_requests()),
        }

    @router.get("/new")
    def new_task(request: Request):
        return editor(request, jobs.scheduler_config(), TaskForm())

    @router.post("/new", dependencies=[Depends(same_origin)])
    def add_task(request: Request, fields: Annotated[TaskForm, Form()]):
        cfg = jobs.scheduler_config()
        try:
            jobs.create_task(cfg, fields.name, fields.schedule, fields.execution(cfg),
                             own_profile=fields.own_profile)
        except ValueError as error:
            return editor(request, cfg, fields, error=str(error))
        return RedirectResponse("/schedule", status_code=303)

    @router.get("/tasks/{task_id}")
    def edit_task(request: Request, task_id: str):
        cfg = jobs.scheduler_config()
        task = task_or_404(cfg, task_id)
        own = task.id in jobs.own_profile_paths(cfg)
        return editor(request, cfg, TaskForm.from_task(task, own_profile=own), task_id=task.id)

    @router.post("/tasks/{task_id}", dependencies=[Depends(same_origin)])
    def save_task(request: Request, task_id: str, fields: Annotated[TaskForm, Form()]):
        cfg = jobs.scheduler_config()
        task = task_or_404(cfg, task_id)
        try:
            jobs.change_task(cfg, task.id, name=fields.name, schedule=fields.schedule, prompt=fields.execution(cfg),
                             own_profile=fields.own_profile)
        except ValueError as error:
            return editor(request, cfg, fields, task_id=task.id, error=str(error))
        return RedirectResponse("/schedule", status_code=303)

    @router.post("/tasks/{task_id}/control", dependencies=[Depends(same_origin)])
    def control(request: Request, task_id: str, action: Annotated[str, Form()]):
        cfg = jobs.scheduler_config()
        task = task_or_404(cfg, task_id)
        try:
            run_id = jobs.control_task(cfg, task.id, action)
        except ValueError as error:
            tasks, running = jobs.task_overview(cfg)
            return render(request, cfg, "tasks", tasks=tasks, running=running, error=str(error))
        target = f"/schedule/results/{run_id}" if run_id else "/schedule"
        return RedirectResponse(target, status_code=303)

    @router.get("/results")
    def results(request: Request):
        return render(request, jobs.scheduler_config(), "results")

    @router.get("/results/{run_id}")
    def result(request: Request, run_id: str):
        cfg = jobs.scheduler_config()
        run = jobs.get_run(cfg, run_id)
        if run is None:
            raise HTTPException(404, "Run not found.")
        task = task_or_404(cfg, run.task_id)
        return render(request, cfg, "result", run=run, task=task, text=jobs.result_text(cfg, run))

    @router.post("/results/{run_id}/open", dependencies=[Depends(same_origin)])
    def open_result(run_id: str):
        if jobs.get_run(jobs.scheduler_config(), run_id, mark_seen=True) is None:
            raise HTTPException(404, "Run not found.")
        return RedirectResponse(f"/schedule/results/{run_id}", status_code=303)

    @router.get("/notifications")
    def notifications(request: Request):
        cfg = jobs.scheduler_config()
        return render(request, cfg, "notifications", notes=jobs.notifications(cfg), form_requests=form_requests())

    # Async, so the mailbox changes on the event loop and not in a worker thread.
    @router.post("/requests/{job_id}/cancel", dependencies=[Depends(same_origin)])
    async def cancel_form_request(job_id: str):
        try:
            viewer.requests.cancel(job_id, "The owner cancelled the request.")
        except RequestError as error:
            raise HTTPException(404, "Form request not found.") from error
        return RedirectResponse("/schedule/notifications", status_code=303)

    @router.get("/notifications/{note_id}")
    async def notification(request: Request, note_id: int):
        cfg = jobs.scheduler_config()
        note = jobs.get_notification(cfg, note_id)
        if note is None:
            raise HTTPException(404, "Notification not found.")
        login = next((share.url for share in viewer.logins if share.note_id == note_id), None) if viewer else None
        return render(request, cfg, "notification", note=note, login=login, form_requests=form_requests())

    @router.post("/notifications/{note_id}/open", dependencies=[Depends(same_origin)])
    def open_notification(note_id: int):
        if jobs.get_notification(jobs.scheduler_config(), note_id, mark_seen=True) is None:
            raise HTTPException(404, "Notification not found.")
        return RedirectResponse(f"/schedule/notifications/{note_id}", status_code=303)

    return router
