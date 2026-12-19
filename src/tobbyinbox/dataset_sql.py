"""Run one bounded dataset request in an isolated worker process."""

from contextlib import closing
import json
import resource
import sqlite3 as sql
import sys
from pathlib import Path

from tobbyinbox.agent_database import initialize_database

READ = {sql.SQLITE_SELECT, sql.SQLITE_READ, sql.SQLITE_RECURSIVE}
WRITE = {
    sql.SQLITE_INSERT, sql.SQLITE_UPDATE, sql.SQLITE_DELETE,
    sql.SQLITE_CREATE_TABLE, sql.SQLITE_DROP_TABLE, sql.SQLITE_ALTER_TABLE,
    sql.SQLITE_CREATE_INDEX, sql.SQLITE_DROP_INDEX, sql.SQLITE_REINDEX,
    sql.SQLITE_CREATE_VIEW, sql.SQLITE_DROP_VIEW,
}


def authorize(writable, functions):
    def check(action, first, second, database, source):
        if action == sql.SQLITE_FUNCTION:
            return sql.SQLITE_OK if second.lower() in functions else sql.SQLITE_DENY
        if database not in (None, "main"):
            return sql.SQLITE_DENY
        if action in READ or (writable and action in WRITE):
            return sql.SQLITE_OK
        return sql.SQLITE_DENY
    return check


def rows(cursor):
    if not cursor.description:
        raise ValueError("Expected a query that returns rows.")
    columns = [column[0] for column in cursor.description]
    result = {"columns": columns, "rows": []}
    size = len(json.dumps(result))
    if size > 65536:
        raise ValueError("Column names exceed 64 KiB. Use shorter aliases.")
    for row in cursor:
        if len(result["rows"]) >= 200:
            raise ValueError("Over 200 rows. Use LIMIT and OFFSET or aggregate.")
        if any(isinstance(value, bytes) for value in row):
            raise ValueError("Use hex() to return binary data.")
        size += len(json.dumps(row, allow_nan=False)) + 2
        if size > 65536:
            raise ValueError("Result exceeds 64 KiB. Select fewer or shorter values.")
        result["rows"].append(row)
    return result


def run(state: Path, name: str, args: dict):
    writable = name == "database.execute"
    with closing(sql.connect(initialize_database(state), timeout=1, isolation_level=None)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA temp_store=MEMORY")
        db.setlimit(sql.SQLITE_LIMIT_ATTACHED, 0)
        db.setlimit(sql.SQLITE_LIMIT_LENGTH, 1024 * 1024)
        db.setlimit(sql.SQLITE_LIMIT_SQL_LENGTH, 32768)
        db.setlimit(sql.SQLITE_LIMIT_VARIABLE_NUMBER, 500)
        db.setlimit(sql.SQLITE_LIMIT_COLUMN, 128)
        functions = {row[0] for row in db.execute("PRAGMA function_list") if row[1]}
        functions.difference_update({"load_extension", "readfile", "writefile", "edit", "fts3_tokenizer"})
        # Bound growth from generated rows even when a statement uses few CPU cycles.
        if writable:
            page_size = db.execute("PRAGMA page_size").fetchone()[0]
            pages = db.execute("PRAGMA page_count").fetchone()[0]
            db.execute(f"PRAGMA max_page_count={pages + (64 << 20) // page_size}")
            db.execute("BEGIN IMMEDIATE")
        else:
            db.execute("PRAGMA query_only=ON")
        db.set_authorizer(authorize(writable, functions))
        if name == "database.schema":
            return rows(db.execute(
                "SELECT type, name, tbl_name, sql FROM sqlite_schema "
                "WHERE name NOT GLOB 'sqlite_*' AND (? IS NULL OR tbl_name = ?) "
                "ORDER BY tbl_name, type, name LIMIT ? OFFSET ?",
                (args.get("table"), args.get("table"), args.get("limit", 200), args.get("offset", 0)),
            ))
        if not writable:
            return rows(db.execute(args["sql"], args.get("params", [])))
        changes = []
        for statement in args["statements"]:
            cursor = db.execute(statement["sql"], statement.get("params", []))
            if cursor.description:
                raise ValueError("Use database.query for results. Omit RETURNING from writes.")
            changes.append(max(0, cursor.rowcount))
        db.set_authorizer(None)
        db.commit()
        return {"affected_rows": changes}


if __name__ == "__main__":
    resource.setrlimit(resource.RLIMIT_AS, (256 << 20, 256 << 20))
    resource.setrlimit(resource.RLIMIT_CPU, (3, 3))
    try:
        request = json.load(sys.stdin)
        response = run(Path(sys.argv[1]), request["name"], request["args"])
        print(json.dumps(response, allow_nan=False))
    except (sql.Error, ValueError, OverflowError, OSError, MemoryError) as exc:
        print(json.dumps({"error": str(exc)[:512] or "Database resource limit reached."}))
