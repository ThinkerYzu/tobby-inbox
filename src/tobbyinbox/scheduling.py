"""Manage TobbyInbox jobs through a dedicated ai-crontab store."""

import asyncio
from contextlib import asynccontextmanager, closing, suppress
from dataclasses import asdict, dataclass
import fcntl
import json
import logging
import os
from pathlib import Path
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tomllib
from tempfile import NamedTemporaryFile

from ai_crontab import config, core, model

from tobbyinbox.browser import state_path, tabbraid_command
from tobbyinbox.scripts import validate_browser_permissions, ScriptRegistry, service_origin, validate_script_arguments

BROWSER_JOB_PREFIX = "tobbyinbox:browser:v1\n"
APPLICATION_JOB_PREFIX = "tobbyinbox:application:v1\n"
SCHEDULER_MODES = ("bundled", "external")
TICK_INTERVAL = 10 * 60
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class BrowserJob:
    name: str
    revision: int
    url: str
    arguments: dict
    profile: str
    command: str
    notify: bool

    def encode(self) -> str:
        return BROWSER_JOB_PREFIX + json.dumps(asdict(self), allow_nan=False)

    @classmethod
    def decode(cls, prompt: str) -> "BrowserJob | None":
        if prompt.startswith(BROWSER_JOB_PREFIX):
            return cls(**json.loads(prompt.removeprefix(BROWSER_JOB_PREFIX)))
        return None


@dataclass(frozen=True)
class ApplicationJob:
    name: str
    revision: int
    dependencies: dict
    arguments: dict
    grants: dict
    required_grants: dict
    profile: str
    notify: bool

    def validate(self, registry):
        from .application_tools import matches

        if type(self.revision) is not int or self.revision < 1:
            raise ValueError("Missing application revision.")
        app = registry.get_application(self.name, self.revision)
        if app["sdk_version"] != 1 or self.dependencies != app["dependencies"]:
            raise ValueError("Application dependencies changed.")
        if not isinstance(self.arguments, dict) or not matches(app["input_schema"], self.arguments):
            raise ValueError("Invalid application arguments.")
        if self.grants != self.required_grants:
            raise PermissionError("Scheduled grants changed.")
        validate_browser_permissions(self.dependencies, app["permissions"], self.grants)
        for method, scope in self.grants.items():
            allowed = app["permissions"].get(method)
            if method in ("db.query", "db.batch"):
                valid = scope is True and allowed is True
            else:
                valid = (method in ("library.read", "library.write", "browser.run", "browser.send")
                         and isinstance(scope, list) and isinstance(allowed, list)
                         and all(isinstance(item, str) and item in allowed for item in scope))
            if not valid:
                raise PermissionError("Application grant unavailable.")
        if self.grants.get("browser.run"):
            if not re.fullmatch(r"[0-9a-f]{64}", self.profile):
                raise ValueError("Invalid browser profile.")
            for alias in self.grants["browser.run"]:
                pin = self.dependencies[alias]
                if type(pin["revision"]) is not int or pin["revision"] < 1:
                    raise ValueError("Missing browser revision.")
                script = registry.get(pin["name"], pin["revision"])
                if script["origin"] != pin["origin"] or not pin["origin"].startswith("https://"):
                    raise PermissionError("Invalid browser origin.")


def application_prompt(cfg, name, *, grants, arguments, revision=None, profile="", notify=False):
    if Path(cfg.claude_bin).name != "tobbyinbox-scheduled-run":
        raise ValueError("Application schedules require the TobbyInbox worker.")
    registry = ScriptRegistry(cfg.root.parent / "scripts.sqlite3")
    app = registry.get_application(name, revision)
    job = ApplicationJob(name, app["revision"], app["dependencies"], arguments, grants, grants, profile, notify)
    job.validate(registry)
    return APPLICATION_JOB_PREFIX + json.dumps(asdict(job), allow_nan=False)


def revoke_application_grant(cfg, task_id, method):
    """Invalidate the schedule until explicitly authorized again."""
    with core.open_store(cfg) as store, store.conn:
        store.conn.execute("BEGIN IMMEDIATE")
        task = core.resolve(store, task_id)
        if not task.prompt.startswith(APPLICATION_JOB_PREFIX):
            raise ValueError("Expected an application schedule.")
        job = ApplicationJob(**json.loads(task.prompt.removeprefix(APPLICATION_JOB_PREFIX)))
        job.grants.pop(method)
        prompt = APPLICATION_JOB_PREFIX + json.dumps(asdict(job), allow_nan=False)
        return core.modify_task(store, cfg, task.id, prompt=prompt)


def configure_run_limit(root: Path, limit: int | None) -> None:
    """Upgrade older scheduler files without changing unrelated TOML settings."""
    if limit is not None and limit < 1:
        raise ValueError("The scheduled run limit must be positive.")
    path = root / "config.toml"
    with (root / ".config.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if path.exists():
            text = path.read_bytes().decode("utf-8")
        else:
            worker = Path(sys.executable).with_name("tobbyinbox-scheduled-run")
            text = (f"claude_bin = {json.dumps(str(worker))}\n"
                    f"run_path = {json.dumps(os.environ.get('PATH', os.defpath))}\n")
        settings = tomllib.loads(text)
        key = "max_concurrent_runs"
        if key in settings and (limit is None or settings[key] == limit):
            return
        value = limit if limit is not None else 1
        if key in settings:
            text = re.sub(
                r"""(?m)^([ \t]*(?:max_concurrent_runs|"max_concurrent_runs"|'max_concurrent_runs')[ \t]*=[ \t]*)[^#\s]+""",
                lambda match: match[1] + str(value), text, count=1,
            )
        else:
            text = f"{key} = {value}\n" + text
        if tomllib.loads(text) != {**settings, key: value}:
            raise ValueError("Could not safely update the scheduler run limit.")
        with NamedTemporaryFile(mode="wb", dir=root, delete=False) as temporary:
            try:
                temporary.write(text.encode("utf-8"))
                temporary.flush()
                os.fsync(temporary.fileno())
                os.replace(temporary.name, path)
            finally:
                Path(temporary.name).unlink(missing_ok=True)


def scheduler_config(state: Path | None = None, *, max_concurrent_runs: int | None = None) -> config.Config:
    root = (state or state_path()) / "scheduler"
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = root / "config.toml"
    if (max_concurrent_runs is not None or not path.exists()
            or "max_concurrent_runs" not in tomllib.loads(path.read_text(encoding="utf-8"))):
        configure_run_limit(root, max_concurrent_runs)
    return config.load(root)


def tick_once(root: Path) -> None:
    subprocess.run(
        [sys.executable, "-m", "tobbyinbox.login_scheduler", "--root", str(root), "tick"],
        stdout=subprocess.DEVNULL, check=True, timeout=30,
    )


async def tick_periodically(root: Path) -> None:
    loop = asyncio.get_running_loop()
    while True:
        started = loop.time()
        try:
            await asyncio.to_thread(tick_once, root)
        except (OSError, subprocess.SubprocessError):
            logger.exception("ai-crontab tick failed")
        await asyncio.sleep(max(0, started + TICK_INTERVAL - loop.time()))


@asynccontextmanager
async def scheduler_lifespan():
    mode = os.environ.get("TOBBYINBOX_SCHEDULER", "bundled")
    if mode not in SCHEDULER_MODES:
        raise ValueError("Set TOBBYINBOX_SCHEDULER to bundled or external.")
    root = scheduler_config().root
    if mode == "external":
        yield
        return
    ticker = asyncio.create_task(tick_periodically(root))
    try:
        yield
    finally:
        ticker.cancel()
        with suppress(asyncio.CancelledError):
            await ticker


def task_prompt(
    *,
    cfg: config.Config,
    prompt: str = "",
    name: str = "",
    revision: int | None = None,
    url: str = "",
    arguments: dict | None = None,
    profile: str = "",
    notify: bool = False,
) -> str:
    if not name:
        if not prompt.strip() or prompt.lstrip().startswith((BROWSER_JOB_PREFIX, APPLICATION_JOB_PREFIX)):
            raise ValueError("Enter a prompt for the scheduled task.")
        return prompt
    if Path(cfg.claude_bin).name != "tobbyinbox-scheduled-run":
        raise ValueError("This scheduler needs the TobbyInbox worker for browser jobs.")
    if not re.fullmatch(r"[0-9a-f]{64}", profile):
        raise ValueError("Invalid TabBraid profile.")
    script = ScriptRegistry(cfg.root.parent / "scripts.sqlite3").get(name, revision)
    if service_origin(url) != script["origin"]:
        raise ValueError("The target URL must match the saved script's origin.")
    inputs = {} if arguments is None else arguments
    if not isinstance(inputs, dict):
        raise ValueError("Script arguments must be a JSON object.")
    validate_script_arguments(script, inputs)
    executable = shutil.which(tabbraid_command(), path=cfg.run_path)
    if not executable:
        raise ValueError("TabBraid is not available on the scheduler's run path.")
    return BrowserJob(name, script["revision"], url, inputs, profile, executable, notify).encode()


def is_agent_prompt(task: model.Task) -> bool:
    return task.kind == "agent" and not task.prompt.startswith((BROWSER_JOB_PREFIX, APPLICATION_JOB_PREFIX))


def signed_in_site(registry: ScriptRegistry, entry: dict) -> str:
    """Return the one site a permission entry lets its application use signed in.

    Raises ValueError unless the exact revision exists and declares every alias,
    and all aliases pin read scripts of the same HTTPS origin.
    """
    from .application_browser import actions_for

    aliases = entry["browser.authenticated"]
    app = registry.get_application(entry["name"], entry["revision"])
    try:
        if not aliases or not set(aliases) <= set(app["permissions"]["browser.authenticated"]):
            raise PermissionError
        _, origin = actions_for(registry, app, {"browser.run": aliases}, True)
    except (PermissionError, ValueError, KeyError, TypeError) as error:
        raise ValueError(
            f"Cannot save sign-in permission for {entry['name']} revision {entry['revision']}. "
            "Each alias must be declared under browser.run and browser.authenticated, and all "
            "must pin read scripts of one HTTPS site."
        ) from error
    return origin


def _permission_table(db: sqlite3.Connection) -> bool:
    return db.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'application_permissions'"
    ).fetchone() is not None


def application_permissions(cfg: config.Config, task_id: str) -> list[dict]:
    """Return the applications this task may run with the saved sign-in."""
    with closing(_result_state(cfg)) as db:
        row = _permission_table(db) and db.execute(
            "SELECT applications FROM application_permissions WHERE task_id = ?", (task_id,)
        ).fetchone()
    return json.loads(row[0]) if row else []


def permission_sites(cfg: config.Config, task_id: str) -> list[dict]:
    """Return the task's permission entries, each with its site for display."""
    registry = ScriptRegistry(cfg.root.parent / "scripts.sqlite3")
    entries = application_permissions(cfg, task_id)
    for entry in entries:
        try:
            entry["site"] = signed_in_site(registry, entry)
        except ValueError:
            entry["site"] = "unavailable"
    return entries


def signed_in_allowed(cfg: config.Config, task_id: str, name: str, revision: int, aliases: list[str]) -> bool:
    allowed = {alias for entry in application_permissions(cfg, task_id)
               if (entry["name"], entry["revision"]) == (name, revision)
               for alias in entry["browser.authenticated"]}
    return bool(aliases) and set(aliases) <= allowed


def _own_profiles(db: sqlite3.Connection) -> dict[str, str]:
    """Map task IDs to profile keys. A store from an older release has no such table."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'task_profiles'").fetchone():
        return {}
    return dict(db.execute("SELECT task_id, profile FROM task_profiles"))


def own_profile_paths(cfg: config.Config) -> dict[str, Path]:
    """Map each task that has its own browser profile to that profile's directory."""
    with closing(_result_state(cfg)) as db:
        return {task_id: cfg.root.parent / "profiles" / key for task_id, key in _own_profiles(db).items()}


def _delete_profile(path: Path) -> None:
    """Delete a task's saved sign-ins. Raises ValueError while a browser uses them."""
    from .personal_data import _lease

    if not path.exists():
        return
    with _lease(path / ".viewer.lock", fcntl.LOCK_EX, "The task's browser profile is in use. Try again later."):
        shutil.rmtree(path)


def _save_own_profile(cfg: config.Config, store, task: model.Task, own: bool) -> None:
    """Give the task its own browser profile, or delete it so the task uses Main.

    Call inside the store's write transaction with no active run of the task. The key
    is random, so a later task that gets the same ID never inherits the sign-ins.
    """
    if own and not is_agent_prompt(task):
        raise ValueError("Only an agent prompt can have its own browser profile.")
    profiles = own_profile_paths(cfg)
    if not own and not profiles:
        return
    with closing(_result_state(cfg)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS task_profiles (task_id TEXT PRIMARY KEY, profile TEXT NOT NULL)")
        if own:
            db.execute("INSERT OR IGNORE INTO task_profiles VALUES (?, ?)", (task.id, secrets.token_hex(32)))
        elif task.id in profiles:
            _delete_profile(profiles[task.id])
            db.execute("DELETE FROM task_profiles WHERE task_id = ?", (task.id,))
        # ai-crontab deletes tasks without knowing this table.
        for task_id in profiles.keys() - {item.id for item in store.list_tasks()} - {task.id}:
            with suppress(ValueError):
                _delete_profile(profiles[task_id])
                db.execute("DELETE FROM task_profiles WHERE task_id = ?", (task_id,))


def _save_permissions(cfg: config.Config, store, task: model.Task, entries: list[dict]) -> None:
    """Replace the task's permission list. Call inside the store's write transaction.

    The list lives in a separate file, so the caller commits the task afterward and
    a failure here leaves the task unchanged.
    """
    if entries:
        if not is_agent_prompt(task):
            raise ValueError("Only an agent prompt can have applications with sign-in permission.")
        registry = ScriptRegistry(cfg.root.parent / "scripts.sqlite3")
        for entry in entries:
            signed_in_site(registry, entry)
    with closing(_result_state(cfg)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        if entries:
            db.execute("""
                CREATE TABLE IF NOT EXISTS application_permissions (
                    task_id TEXT PRIMARY KEY, applications TEXT NOT NULL
                )
            """)
        elif not _permission_table(db):
            return
        db.execute("DELETE FROM application_permissions WHERE task_id = ?", (task.id,))
        if entries:
            db.execute("INSERT INTO application_permissions VALUES (?, ?)", (task.id, json.dumps(entries)))
        # ai-crontab deletes tasks without knowing this table.
        live = {item.id for item in store.list_tasks()}
        for (task_id,) in db.execute("SELECT task_id FROM application_permissions").fetchall():
            if task_id not in live:
                db.execute("DELETE FROM application_permissions WHERE task_id = ?", (task_id,))


def create_task(
    cfg: config.Config, name: str, schedule: str, prompt: str, *, applications: list[dict] | None = None,
    own_profile: bool | None = None,
) -> model.Task:
    """Add a task. An agent prompt gets its own browser profile unless `own_profile` is False."""
    if not name.strip():
        raise ValueError("Enter a task name.")
    work = cfg.root / "work"
    work.mkdir(mode=0o700, exist_ok=True)
    with core.open_store(cfg) as store, store.conn:
        store.conn.execute("BEGIN IMMEDIATE")
        task = core.add_task(store, cfg, name.strip(), prompt, schedule, working_dir=work)
        if applications:
            _save_permissions(cfg, store, task, applications)
        if is_agent_prompt(task) if own_profile is None else own_profile:
            _save_own_profile(cfg, store, task, True)
        return task


def list_tasks(cfg: config.Config) -> list[model.Task]:
    with core.open_store(cfg) as store:
        return store.list_tasks()


def task_overview(cfg: config.Config) -> tuple[list[model.Task], set[str]]:
    with core.open_store(cfg) as store:
        return store.list_tasks(), {run.task_id for run in store.active_runs()}


def get_task(cfg: config.Config, task_id: str) -> model.Task:
    with core.open_store(cfg) as store:
        return core.resolve(store, task_id)


def change_task(
    cfg: config.Config, task_id: str, *, applications: list[dict] | None = None,
    own_profile: bool | None = None, **changes,
) -> model.Task:
    """Edit a task. `applications` replaces its sign-in permission list, and None keeps it.

    `own_profile` gives it its own browser profile or returns it to Main, which deletes the
    sign-ins saved in its own. None keeps the current choice.

    A running task accepts only a permission change, so the owner can withdraw it at once.
    """
    if "name" in changes:
        changes["name"] = changes["name"].strip()
        if not changes["name"]:
            raise ValueError("Enter a task name.")
    with core.open_store(cfg) as store, store.conn:
        store.conn.execute("BEGIN IMMEDIATE")
        if changes or own_profile is not None:
            if any(run.task_id == task_id for run in store.active_runs()):
                raise ValueError("Wait for the current run to finish before editing this task.")
        task = core.modify_task(store, cfg, task_id, **changes) if changes else core.resolve(store, task_id)
        if not is_agent_prompt(task):
            applications = [] if applications is None else applications
            own_profile = bool(own_profile)
        if applications is not None:
            _save_permissions(cfg, store, task, applications)
        if own_profile is not None:
            _save_own_profile(cfg, store, task, own_profile)
        return task


def run_now(cfg: config.Config, task_id: str) -> str:
    # The CLI starts the supervisor in a separate session and can exit right away.
    # Keep the detached subprocess outside the long-running web process.
    call = subprocess.run(
        [sys.executable, "-m", "tobbyinbox.login_scheduler", "--root", str(cfg.root), "run-now", task_id],
        capture_output=True, text=True, timeout=15,
    )
    if call.returncode:
        if call.stderr.strip() == "already running":
            raise ValueError("This task already has a run in progress.")
        raise ValueError(call.stderr.strip() or "The scheduler could not start the task.")
    run_id = call.stdout.strip()
    if not re.fullmatch(r"r_[0-9a-f]+", run_id):
        raise ValueError("The scheduler did not return a run ID.")
    return run_id


def control_task(cfg: config.Config, task_id: str, action: str) -> str | None:
    if action == "run":
        return run_now(cfg, task_id)
    with core.open_store(cfg) as store, store.conn:
        if action == "delete":
            store.conn.execute("BEGIN IMMEDIATE")
            task = core.resolve(store, task_id)
            if any(run.task_id == task.id for run in store.active_runs()):
                raise ValueError("Wait for the current run to finish before deleting this task.")
            _save_permissions(cfg, store, task, [])
            _save_own_profile(cfg, store, task, False)
            core.remove_task(store, cfg, task.id)
            return None
        if action in ("pause", "resume"):
            core.modify_task(store, cfg, task_id, enabled=action == "resume")
            return None
        raise ValueError("Unknown task action.")


def _result_state(cfg: config.Config) -> sqlite3.Connection:
    db = sqlite3.connect(cfg.root / "results.sqlite3")
    db.execute("CREATE TABLE IF NOT EXISTS seen (id TEXT PRIMARY KEY)")
    return db


def inbox_state(cfg: config.Config) -> tuple[list[tuple[model.Run, str]], set[str], int]:
    with core.open_store(cfg) as store:
        runs = [
            (run, task.name)
            for task in store.list_tasks()
            for run in store.run_history(task.id, limit=-1)
            if run.state != model.ACTIVE
        ]
        unread_notifications = store.unread_count()
    runs.sort(key=lambda entry: entry[0].started_at, reverse=True)
    with closing(_result_state(cfg)) as db:
        seen = {row[0] for row in db.execute("SELECT id FROM seen")}
    return runs, seen, unread_notifications


def result_seen(cfg: config.Config, run_id: str) -> bool:
    with closing(_result_state(cfg)) as db:
        return db.execute("SELECT 1 FROM seen WHERE id = ?", (run_id,)).fetchone() is not None


def get_run(cfg: config.Config, run_id: str, *, mark_seen: bool = False) -> model.Run | None:
    with core.open_store(cfg) as store:
        run = store.get_run(run_id)
    if run is not None and mark_seen and run.state != model.ACTIVE:
        with closing(_result_state(cfg)) as db, db:
            db.execute("INSERT OR IGNORE INTO seen (id) VALUES (?)", (run.id,))
    return run


def result_text(cfg: config.Config, run: model.Run) -> str | None:
    if run.error:
        return run.error
    transcript = cfg.transcript_path(run.task_id, run.id)
    if transcript.is_file() and run.state != model.ACTIVE:
        try:
            with transcript.open() as lines:
                for line in lines:
                    try:
                        event = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if event.get("type") == "result" and isinstance(event.get("result"), str):
                        return event["result"]
        except FileNotFoundError:
            pass
    return run.summary


def notifications(cfg: config.Config) -> list[model.Notification]:
    with core.open_store(cfg) as store:
        return store.list_notifications(unread_only=False, limit=-1)


def get_notification(
    cfg: config.Config, note_id: int, *, mark_seen: bool = False
) -> model.Notification | None:
    with core.open_store(cfg) as store:
        note = store.get_notification(note_id)
        if note and mark_seen and note.is_unread:
            store.mark_read(note_id, config.utcnow())
    return note


def delete_result(cfg: config.Config, run_id: str) -> None:
    # ai-crontab 0.2.0 has no single-run removal API.
    with core.open_store(cfg) as store, store.conn as db:
        db.execute("BEGIN IMMEDIATE")
        run = store.get_run(run_id)
        if run is None:
            raise ValueError("Result not found.")
        if run.state == model.ACTIVE:
            raise ValueError("Cannot delete an active run.")
        db.execute("UPDATE notifications SET run_id = NULL WHERE run_id = ?", (run.id,))
        if db.execute("DELETE FROM runs WHERE id = ?", (run.id,)).rowcount != 1:
            raise ValueError("Result not deleted.")

    failures = []
    try:
        cfg.transcript_path(run.task_id, run.id).unlink(missing_ok=True)
    except OSError:
        failures.append("transcript")
    try:
        with closing(_result_state(cfg)) as db, db:
            db.execute("DELETE FROM seen WHERE id = ?", (run.id,))
    except (sqlite3.Error, OSError):
        failures.append("read marker")
    if failures:
        raise ValueError(f"Result {run.id} deleted, but cleanup failed for {', '.join(failures)}.")


def delete_notification(cfg: config.Config, notification_id: int) -> None:
    if type(notification_id) is not int or not 0 < notification_id < 2**63:
        raise ValueError("Invalid notification ID.")
    with core.open_store(cfg) as store, store.conn as db:
        db.execute("BEGIN IMMEDIATE")
        note = store.get_notification(notification_id)
        if note is None:
            raise ValueError("Notification not found.")
        run = store.get_run(note.run_id) if note.run_id else None
        if run and run.state == model.ACTIVE:
            raise ValueError("Cannot delete a notification linked to an active run.")
        if not store.delete_notification(note.id):
            raise ValueError("Notification not deleted.")
