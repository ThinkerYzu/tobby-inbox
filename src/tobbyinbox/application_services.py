"""Per-execution application SDK and trusted host bindings."""
import asyncio
from collections import Counter
from copy import deepcopy
from dataclasses import dataclass
from pathlib import PurePosixPath
import secrets
from typing import Callable

from jsonschema import Draft202012Validator
from referencing import Registry

from .application_runtime import LIMITS, Service, _encode
from .browser_mcp import database_tool
from .personal_data import state_lease
from .library import Library, SUBJECT
from .scripts import run_script, service_origin

SDK = """host => ({
  browser: {run: (alias, args = {}) => host.call("browser.run", {alias, args})},
  db: {
    query: (sql, bindings = []) => host.call("db.query", {sql, bindings}),
    batch: (sql, rows) => host.call("db.batch", {sql, rows})
  },
  library: {
    read: path => host.call("library.read", {path}),
    write: (path, text) => host.call("library.write", {path, text})
  }
})"""


@dataclass(frozen=True)
class BrowserSession:
    """Trusted adapter must enforce policy from session creation through teardown.

    authorize checks the live session, target and exact action, including
    permission to send arguments. Never supply an unrestricted page client.
    """
    client: object
    runtime_id: str
    document_id: str
    origins: frozenset[str]
    authorize: Callable | None = None


def require(condition):
    if not condition:
        raise PermissionError


async def settled(function, *args):
    # Cancellation cannot stop a worker thread. Keep the destination lock
    # until the worker finishes, leaving the runtime to flag uncertain writes.
    task = asyncio.create_task(asyncio.to_thread(function, *args))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.gather(task, return_exceptions=True)
        raise


def library_call(state, path, text=None):
    relative = PurePosixPath(path)
    require(not relative.is_absolute() and '..' not in relative.parts
            and relative.as_posix() == path and relative.suffix == '.md'
            and '\\' not in path and '\0' not in path)
    with state_lease(state):
        library = Library(state)
        target = library.root / relative
        require(target.resolve() == target and not target.is_symlink())
        if text is None:
            if target.exists():
                require(target.stat().st_size <= 1024 * 1024)
            return library.read(path).body
        require(relative.parent == PurePosixPath(SUBJECT)
                and len(text.encode()) <= 512 * 1024)
        if target.exists():
            library.update(path, body=text)
        else:
            title = relative.stem.replace('-', ' ').capitalize()
            library.file(relative.stem, title, 'Application report', f'Where is {title}?', text)
        return {'path': path}


def check_import(value, args):
    if isinstance(value, dict):
        status = value.get("import_status")
        if status in ("authentication_required", "challenge_required", "extraction_timeout"):
            return status
        rows = value.get("orders")
        if (value.get("signed_in") is True and type(args.get("year")) is int
                and value.get("year") == args["year"] and isinstance(rows, list)):
            if rows and status == "records":
                return None
            if (not rows and status == "verified_empty" and value.get("empty_verified") is True
                    and args.get("start_index", 0) == 0):
                return None
    return "extraction_failed"


class ApplicationServices:
    """Bind once per run. Pass services and requested to ApplicationRuntime.run."""

    def __init__(self, state, registry, application, grants, *, browser=None, read_only=False):
        require(application['sdk_version'] == 1)
        self.failure = None
        self.affected = 0
        self.imports = Counter()
        self.operations = Counter()
        self.writes = Counter()
        self.services = {}
        declared = deepcopy(application['permissions'])
        dependencies = deepcopy(application['dependencies'])
        grants = deepcopy(grants)

        def allowed(method, resource=None):
            for permissions in (declared, grants):
                scope = permissions.get(method)
                if resource is None:
                    if scope is not True:
                        return False
                elif type(scope) is not list or resource not in scope:
                    return False
            return True

        async def query(sql, bindings):
            return await settled(database_tool, 'database.query',
                                 dict(sql=sql, params=bindings), state)

        async def batch(sql, rows):
            require(type(rows) is list and 1 <= len(rows) <= 32)
            statements = [dict(sql=sql, params=row) for row in rows]
            result = await settled(database_tool, 'database.execute', dict(statements=statements), state)
            self.affected += sum(result['affected_rows'])
            return result

        async def read(path):
            require(type(path) is str and allowed('library.read', path))
            return await settled(library_call, state, path)

        async def write(path, text):
            require(type(path) is str and type(text) is str and allowed('library.write', path))
            return await settled(library_call, state, path, text)

        def browser_script(params):
            alias, args = params.get('alias'), params.get('args')
            require(type(alias) is str and type(args) is dict and allowed('browser.run', alias))
            pin = dependencies.get(alias)
            require(browser and browser.authorize and browser.document_id and browser.runtime_id
                    and isinstance(pin, dict) and type(pin.get('revision')) is int
                    and pin['revision'] > 0 and type(pin.get('name')) is str)
            script = registry.get(pin['name'], pin['revision'])
            origin = script['origin']
            require(origin.startswith('https://') and origin == service_origin(origin)
                    and origin == pin.get('origin') and origin in browser.origins)
            return script

        def browser_write(params):
            return browser_script(params)['operation'] == 'write'

        async def run(alias, args):
            script = browser_script(dict(alias=alias, args=args))
            origin = script['origin']
            pin = dependencies[alias]
            writing = script['operation'] == 'write'
            if writing or args:
                require(not read_only and allowed('browser.send', alias))
            require(browser.authorize(browser, alias, script['name'], script['revision'],
                                      origin, script['operation'], bool(args)) is True)
            reply = await run_script(browser.client, script, browser.runtime_id,
                                     secrets.token_hex(16), args, document_id=browser.document_id)
            if reply.is_error:
                raise ValueError
            payload = reply.structured_content
            value = payload.get('result', payload)['value']
            if allowed("browser.authenticated", alias):
                failure = check_import(value, args)
                if failure:
                    self.failure = self.failure or failure
                    raise ValueError
            if 'output_schema' in pin:
                Draft202012Validator(pin['output_schema'], registry=Registry()).validate(value)
            if allowed("browser.authenticated", alias):
                self.imports[value["import_status"]] += 1
            if writing:
                self.writes['browser.run'] += 1
            return value

        def register(method, fields, handler, destination=None):
            if method.startswith('db.') and not allowed(method):
                return
            if read_only and method in ('db.batch', 'library.write'):
                return
            if not method.startswith('db.') and not (declared.get(method) and grants.get(method)):
                return

            async def invoke(params):
                require(set(params) == set(fields))
                self.operations[method] += 1
                require(not self.failure)
                try:
                    result = await handler(**params)
                except Exception:
                    if method == "browser.run" and grants.get("browser.authenticated"):
                        self.failure = self.failure or "extraction_failed"
                    raise
                if destination and method != 'browser.run':
                    self.writes[method] += 1
                if len(_encode(result, LIMITS['maxDepth'] - 1)) > 1024 * 1024:
                    raise ValueError
                return result

            self.services[method] = Service(
                invoke, destination, browser_write if method == 'browser.run' else None
            )

        register('db.query', ('sql', 'bindings'), query)
        register('db.batch', ('sql', 'rows'), batch, 'database')
        register('library.read', ('path',), read)
        register('library.write', ('path', 'text'), write, 'library')
        register('browser.run', ('alias', 'args'), run, 'browser')
        self.requested = tuple(self.services)
