"""Persist reusable JavaScript actions and resolve their TabBraid targets."""

from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3
from urllib.parse import urlsplit

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from mcp import ClientSession, types
from referencing import Registry
from referencing.exceptions import Unresolvable


class ScriptError(ValueError):
    """A saved script or its target could not be used."""


class BrowserPermissionError(ScriptError):
    """Safe to return to callers without disclosing application data."""


def validate_browser_permissions(dependencies, permissions, grants=None):
    for label, scope in (("permissions", permissions), ("grants", grants)):
        if scope is None:
            continue
        for method in ("browser.run", "browser.send", "browser.authenticated"):
            aliases = scope.get(method, [])
            if not isinstance(aliases, list) or any(
                not isinstance(alias, str) or alias not in dependencies or "://" in alias
                for alias in aliases
            ):
                raise BrowserPermissionError(
                    f"Invalid {label} for {method}. Use dependency aliases instead of URLs. "
                    "Inspect dependencies and save a new revision if declarations are wrong. "
                    "Nonempty arguments and writes require browser.send in both permissions and grants."
                )
            if label == "grants" and any(alias not in permissions.get(method, []) for alias in aliases):
                raise BrowserPermissionError(
                    f"Undeclared {method} grant. Check the pinned revision's permissions."
                )


def service_origin(url: str) -> str:
    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username is not None:
        raise ScriptError("The service must have an HTTP or HTTPS origin.")
    host = parsed.hostname.encode("idna").decode("ascii")
    if ":" in host:
        host = f"[{host}]"
    default_port = 443 if parsed.scheme == "https" else 80
    port = parsed.port
    suffix = f":{port}" if port is not None and port != default_port else ""
    return f"{parsed.scheme}://{host}{suffix}"


class ScriptRegistry:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("BEGIN")
            db.execute("""
                CREATE TABLE IF NOT EXISTS scripts (
                    name TEXT NOT NULL,
                    revision INTEGER NOT NULL,
                    origin TEXT NOT NULL,
                    definition TEXT NOT NULL,
                    PRIMARY KEY (name, revision)
                )
            """)

            db.execute("""
                CREATE TABLE IF NOT EXISTS applications (
                    name TEXT NOT NULL, revision INTEGER NOT NULL,
                    source TEXT NOT NULL, description TEXT NOT NULL,
                    sdk_version INTEGER NOT NULL, dependencies TEXT NOT NULL,
                    PRIMARY KEY (name, revision)
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS application_schemas (
                    name TEXT NOT NULL, revision INTEGER NOT NULL,
                    input_schema TEXT NOT NULL, output_schema TEXT NOT NULL,
                    PRIMARY KEY (name, revision),
                    FOREIGN KEY (name, revision) REFERENCES applications
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS application_grants (
                    name TEXT NOT NULL, revision INTEGER NOT NULL,
                    permissions TEXT NOT NULL,
                    PRIMARY KEY (name, revision),
                    FOREIGN KEY (name, revision) REFERENCES applications
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS application_runs (
                    run_id TEXT PRIMARY KEY NOT NULL,
                    name TEXT NOT NULL, revision INTEGER NOT NULL,
                    recorded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    duration_ms INTEGER NOT NULL, status TEXT NOT NULL,
                    operation_counts TEXT NOT NULL, acknowledged_writes TEXT NOT NULL,
                    FOREIGN KEY (name, revision) REFERENCES applications
                )
            """)

    def save_application(self, name: str, *, source: str, description: str,
                         sdk_version: int, dependencies: dict, permissions: dict,
                         input_schema: dict, output_schema: dict) -> dict:
        """Append a revision. Permission declarations do not authorize execution."""
        if not re.fullmatch(r"[a-z][a-z0-9-]{0,63}", name):
            raise ScriptError("Invalid application name.")
        if not source.strip() or len(source.encode()) > 128 * 1024:
            raise ScriptError("Supply a JavaScript function of at most 128 KiB.")
        if type(sdk_version) is not int or sdk_version < 1:
            raise ScriptError("Invalid SDK version.")
        if not isinstance(permissions, dict) or not isinstance(dependencies, dict):
            raise ScriptError("Expected permission and dependency maps.")
        validate_browser_permissions(dependencies, permissions)
        for schema in (input_schema, output_schema):
            try:
                Draft202012Validator.check_schema(schema)
            except SchemaError as error:
                raise ScriptError(f"Invalid application schema: {error.message}") from error
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("PRAGMA foreign_keys = ON")
            db.execute("BEGIN IMMEDIATE")
            revision, = db.execute(
                "SELECT COALESCE(MAX(revision), 0)+1 FROM applications WHERE name=?", (name,)
            ).fetchone()
            db.execute("INSERT INTO applications VALUES (?, ?, ?, ?, ?, ?)",
                       (name, revision, source, description, sdk_version,
                        json.dumps(dependencies, allow_nan=False)))
            db.execute("INSERT INTO application_schemas VALUES (?, ?, ?, ?)",
                       (name, revision, json.dumps(input_schema, allow_nan=False),
                        json.dumps(output_schema, allow_nan=False)))
            db.execute("INSERT INTO application_grants VALUES (?, ?, ?)",
                       (name, revision, json.dumps(permissions, allow_nan=False)))
        return {"name": name, "revision": revision}

    def get_application(self, name: str, revision: int | None = None) -> dict:
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            row = db.execute("""
                SELECT * FROM applications
                JOIN application_schemas USING (name, revision)
                JOIN application_grants USING (name, revision)
                WHERE name=? AND (? IS NULL OR revision=?)
                ORDER BY revision DESC LIMIT 1
            """, (name, revision, revision)).fetchone()
        if row is None:
            raise ScriptError("No matching application revision.")
        record = dict(row)
        for field in ("dependencies", "permissions", "input_schema", "output_schema"):
            record[field] = json.loads(record[field])
        return record

    def list_applications(self) -> list[dict]:
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            return [dict(row) for row in db.execute("""
                SELECT name, revision, description, sdk_version FROM applications
                JOIN (SELECT name, MAX(revision) AS revision FROM applications GROUP BY name)
                USING (name, revision) ORDER BY name
            """)]

    def record_application_run(self, run_id: str, name: str, revision: int, *,
                               duration_ms: int, status: str, operation_counts: dict,
                               acknowledged_writes: dict) -> None:
        """Store terminal metadata only, with counts by host operation."""
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", status):
            raise ScriptError("Expected a status code.")
        for counts in (operation_counts, acknowledged_writes):
            if not isinstance(counts, dict) or any(
                not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_.]{0,63}", key)
                or type(value) is not int or value < 0 for key, value in counts.items()
            ):
                raise ScriptError("Expected nonnegative operation counts.")
        if not run_id or type(duration_ms) is not int or duration_ms < 0:
            raise ScriptError("Invalid run ID or duration.")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("PRAGMA foreign_keys = ON")
            db.execute("""
                INSERT INTO application_runs
                (run_id, name, revision, duration_ms, status, operation_counts, acknowledged_writes)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (run_id, name, revision, duration_ms, status,
                  json.dumps(operation_counts), json.dumps(acknowledged_writes)))

    def get_application_run(self, run_id: str) -> dict | None:
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            row = db.execute("SELECT * FROM application_runs WHERE run_id=?", (run_id,)).fetchone()
        if row is None:
            return None
        result = dict(row)
        for field in ("operation_counts", "acknowledged_writes"):
            result[field] = json.loads(result[field])
        return result

    def clear_application_runs(self) -> None:
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DELETE FROM application_runs")

    def save(
        self,
        name: str,
        origin: str,
        operation: str,
        description: str,
        input_schema: dict,
        output_description: str,
        source: str,
    ) -> dict:
        if not re.fullmatch(r"[a-z][a-z0-9-]{0,63}", name):
            raise ScriptError("Use a lowercase script name with letters, digits, and hyphens.")
        if operation not in ("read", "write"):
            raise ScriptError("Set the operation to read or write.")
        if not source.strip() or len(source.encode()) > 128 * 1024:
            raise ScriptError("Supply a JavaScript function of at most 128 KiB.")
        if input_schema.get("type") != "object":
            raise ScriptError("The script input schema must describe a JSON object.")
        try:
            Draft202012Validator.check_schema(input_schema)
        except SchemaError as error:
            raise ScriptError(f"Invalid input schema: {error.message}") from error
        host = service_origin(origin)
        definition = {
            "description": description,
            "operation": operation,
            "input_schema": input_schema,
            "output_description": output_description,
            "source": source,
        }
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            prior = db.execute(
                "SELECT origin, revision FROM scripts WHERE name = ? ORDER BY revision DESC LIMIT 1",
                (name,),
            ).fetchone()
            if prior is not None and prior[0] != host:
                raise ScriptError("Use a different script name for another service origin.")
            revision = prior[1] + 1 if prior else 1
            db.execute(
                "INSERT INTO scripts VALUES (?, ?, ?, ?)",
                (name, revision, host, json.dumps(definition, allow_nan=False)),
            )
        definition.pop("source")
        return {"name": name, "revision": revision, "origin": host, **definition}

    def list(self, origin: str | None = None) -> list[dict]:
        host = service_origin(origin) if origin else None
        with closing(sqlite3.connect(self.path)) as db:
            rows = db.execute("""
                SELECT newer.name, newer.revision, newer.origin, newer.definition
                FROM scripts AS newer
                JOIN (SELECT name, MAX(revision) AS revision FROM scripts GROUP BY name)
                    AS latest USING (name, revision)
                WHERE ? IS NULL OR newer.origin = ? ORDER BY newer.name
            """, (host, host)).fetchall()
        results = []
        for row in rows:
            script = self._record(row)
            del script["source"]
            results.append(script)
        return results

    def get(self, name: str, revision: int | None = None) -> dict:
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute("""
                SELECT name, revision, origin, definition FROM scripts
                WHERE name = ? AND (? IS NULL OR revision = ?)
                ORDER BY revision DESC LIMIT 1
            """, (name, revision, revision)).fetchone()
        if row is None:
            raise ScriptError("No saved script matches that name and revision.")
        return self._record(row)

    @staticmethod
    def _record(row: tuple[str, int, str, str]) -> dict:
        name, revision, origin, definition = row
        return {"name": name, "revision": revision, "origin": origin, **json.loads(definition)}


def validate_script_arguments(script: dict, arguments: dict) -> None:
    validator = Draft202012Validator(script["input_schema"], registry=Registry())
    try:
        invalid = next(validator.iter_errors(arguments), None)
    except Unresolvable as error:
        raise ScriptError("The script uses an unavailable input schema reference.") from error
    if invalid is not None:
        location = ".".join(map(str, invalid.absolute_path)) or "arguments"
        raise ScriptError(f"Invalid script inputs at {location}.")


async def run_script(
    browser: ClientSession,
    script: dict,
    runtime_id: str,
    operation_id: str,
    arguments: dict,
    frame_id: str = "main",
    document_id: str | None = None,
) -> types.CallToolResult:
    validate_script_arguments(script, arguments)
    info = await browser.call_tool("page.info", {"runtime_id": runtime_id})
    if info.is_error:
        return info
    page = info.structured_content or {}
    frame = next((item for item in page.get("frames", []) if item["frame_id"] == frame_id), None)
    if not frame or not frame.get("ready"):
        raise ScriptError("The requested frame is not ready.")
    if document_id is not None and frame["document_id"] != document_id:
        raise ScriptError("The requested document changed. Inspect the current page before retrying.")
    if service_origin(frame.get("url") or "") != script["origin"]:
        raise ScriptError("The current frame is outside the script's service origin.")

    return await browser.call_tool("page.evaluate", {
        "runtime_id": runtime_id,
        "frame_id": frame_id,
        "document_id": frame["document_id"],
        "operation_id": operation_id,
        "script": script["source"],
        "args": arguments,
    })
