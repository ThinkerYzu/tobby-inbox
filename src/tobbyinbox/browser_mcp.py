"""Expose TabBraid and application tools through one MCP session."""

import argparse
import asyncio
from dataclasses import asdict
import json
from pathlib import Path

from jsonschema import Draft202012Validator
from mcp import ClientSession, StdioServerParameters, types
from mcp.client.stdio import stdio_client
from mcp.server import Server
from mcp.server.stdio import stdio_server

from tobbyinbox import scheduling as jobs
from tobbyinbox.browser_share import BrowserShare, share_tools
from tobbyinbox.library import Library, LibraryNotFound
from tobbyinbox.scripts import ScriptRegistry, run_script
from tobbyinbox.todos import TodoNotFound, TodoStore


def tool(name: str, description: str, properties: dict, required: tuple[str, ...]) -> types.Tool:
    return types.Tool(
        name=name,
        description=description,
        input_schema={
            "type": "object",
            "properties": properties,
            "required": list(required),
            "additionalProperties": False,
        },
    )


STRING = {"type": "string", "minLength": 1}
POSITIVE_INTEGER = {"type": "integer", "minimum": 1}
OBJECT = {"type": "object"}

SCRIPT_TOOLS = {
    item.name: item
    for item in (
        tool("scripts.list", "List the latest saved web scripts, optionally for one origin.",
             {"origin": STRING}, ()),
        tool("scripts.get", "Read a saved script and its metadata by name and optional revision.",
             {"name": STRING, "revision": POSITIVE_INTEGER}, ("name",)),
        tool("scripts.save", "Save a JavaScript function for a service origin as a new revision.",
             {
                 "name": STRING, "origin": STRING, "operation": {"enum": ["read", "write"]},
                 "description": STRING, "input_schema": OBJECT, "output_description": STRING,
                 "source": STRING,
             }, ("name", "origin", "operation", "description", "input_schema",
                 "output_description", "source")),
        tool("scripts.run", "Invoke a saved script in a current TabBraid frame for its service origin.",
             {
                 "name": STRING, "revision": POSITIVE_INTEGER, "runtime_id": STRING,
                 "frame_id": STRING, "document_id": STRING, "operation_id": STRING,
                 "arguments": OBJECT,
             }, ("name", "runtime_id", "operation_id", "arguments")),
    )
}

TASK_TOOLS = {
    item.name: item
    for item in (
        tool("tasks.list", "List the user's ai-crontab tasks and their schedules.", {}, ()),
        tool(
            "tasks.schedule",
            "Schedule user-authorized work using a prompt or a saved script revision and URL.",
            {
                "name": STRING, "schedule": STRING, "prompt": STRING, "script": STRING,
                "revision": POSITIVE_INTEGER, "url": STRING, "arguments": OBJECT,
                "notify": {"type": "boolean"},
            },
            ("name", "schedule"),
        ),
    )
}
TODO_TOOLS = {
    item.name: item
    for item in (
        tool("todos.list", "List the user's personal to-dos. Defaults to open items.",
             {"status": {"enum": ["open", "completed", "all"]}}, ()),
        tool("todos.get", "Read a personal to-do and its progress notes.",
             {"todo_id": POSITIVE_INTEGER}, ("todo_id",)),
        tool("todos.create", "Create a personal to-do for the user.",
             {"title": STRING, "details": {"type": "string"}}, ("title",)),
        tool("todos.update", "Update the title or details of an existing personal to-do.",
             {"todo_id": POSITIVE_INTEGER, "title": STRING, "details": {"type": "string"}},
             ("todo_id",)),
        tool("todos.add_progress", "Add a progress note to a personal to-do.",
             {"todo_id": POSITIVE_INTEGER, "text": STRING}, ("todo_id", "text")),
        tool("todos.complete", "Mark a personal to-do complete.",
             {"todo_id": POSITIVE_INTEGER}, ("todo_id",)),
    )
}
LIBRARY_TOOLS = {
    item.name: item
    for item in (
        tool("library.list", "List the Personal Information documents and their reader questions.", {}, ()),
        tool("library.search", "Find personal information documents by question, description, or text.",
             {"query": STRING}, ("query",)),
        tool("library.open", "Read a Markdown document or filing guide from the library.",
             {"path": STRING}, ("path",)),
        tool("library.file", "File a new Markdown document under Personal Information.",
             {"slug": STRING, "title": STRING, "description": STRING, "question": STRING, "body": STRING},
             ("slug", "title", "description", "question", "body")),
        tool("library.update", "Update a personal document or the body of USER-RULES.md. Maintenance guides are read-only.",
             {"path": STRING, "title": STRING, "description": STRING, "question": STRING, "body": STRING},
             ("path",)),
    )
}
APPLICATION_TOOLS = {**SCRIPT_TOOLS, **TASK_TOOLS, **TODO_TOOLS, **LIBRARY_TOOLS}

SHARE_TOOL = tool(
    "browser.share",
    "Share your live TabBraid page with the user. Return the URL as a chat link to TobbyInbox's "
    "Browser tab. Ask the user to click Done and tell you when to continue.",
    {"runtime_id": STRING, "instructions": {**STRING, "maxLength": 1000}},
    ("runtime_id", "instructions"),
)


def library_tool(name: str, args: dict, state: Path) -> dict:
    library = Library(state)
    if name == "library.list":
        return {"documents": [document.summary() for document in library.list()]}
    if name == "library.search":
        return {"documents": [document.summary() for document in library.search(**args)]}
    if name == "library.open":
        return asdict(library.read(args["path"]))
    if name == "library.file":
        return library.file(**args).summary()
    if name == "library.update":
        return library.update(**args).summary()
    raise ValueError("Unknown library tool.")


def todo_tool(name: str, args: dict, state: Path) -> dict:
    todos = TodoStore(state / "todos.sqlite3")
    if name == "todos.list":
        return {"todos": [asdict(todo) for todo in todos.list(**args)]}
    if name == "todos.get":
        todo, notes = todos.view(**args)
        return {"todo": asdict(todo), "progress": [asdict(note) for note in notes]}
    if name == "todos.create":
        return asdict(todos.create(**args))
    if name == "todos.update":
        return asdict(todos.update(**args))
    if name == "todos.add_progress":
        return asdict(todos.add_progress(**args, author="assistant"))
    if name == "todos.complete":
        return asdict(todos.complete(**args))
    raise ValueError("Unknown personal to-do tool.")


def scheduled_tool(name: str, args: dict, state: Path, profile: str) -> dict:
    cfg = jobs.scheduler_config(state)
    if name == "tasks.list":
        return {"tasks": [
            {
                "id": task.id, "name": task.name, "schedule": task.schedule,
                "enabled": task.enabled,
                "next_run": task.next_run.isoformat() if task.next_run else None,
            }
            for task in jobs.list_tasks(cfg)
        ]}

    task_name = args.pop("name")
    schedule = args.pop("schedule")
    script = args.pop("script", "")
    prompt = jobs.task_prompt(cfg=cfg, name=script, profile=profile, **args)
    task = jobs.create_task(cfg, task_name, schedule, prompt)
    return {
        "id": task.id, "name": task.name, "schedule": task.schedule,
        "next_run": task.next_run.isoformat() if task.next_run else None,
    }


def result(data: dict, *, error: bool = False) -> types.CallToolResult:
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=json.dumps(data, ensure_ascii=False))],
        structured_content=data,
        is_error=error,
    )


async def serve(
    command: str, profile: Path, database: Path, ready: Path | None, viewer_socket: Path | None = None,
) -> None:
    share = BrowserShare(viewer_socket) if viewer_socket else None
    tools = {**APPLICATION_TOOLS, SHARE_TOOL.name: SHARE_TOOL} if share else APPLICATION_TOOLS
    registry = ScriptRegistry(database)
    child = StdioServerParameters(command=command, args=["--mcp-stdio", "--profile", str(profile)])
    async with stdio_client(child) as (child_read, child_write):
        async with ClientSession(child_read, child_write) as browser:
            await browser.initialize()

            async def list_tools(_context, params):
                # The Claude connection and the upstream connection can negotiate
                # different protocol versions. Forward the cursor, not the envelope.
                cursor = types.PaginatedRequestParams(cursor=params.cursor) if params else None
                upstream = await browser.list_tools(params=cursor)
                exposed = share_tools(upstream.tools) if share else upstream.tools
                if upstream.next_cursor:
                    return upstream.model_copy(update={"tools": exposed})
                if ready is not None:
                    # Let the tool-list response reach the interactive client first.
                    asyncio.get_running_loop().call_later(0.05, ready.touch)
                return types.ListToolsResult(tools=[*exposed, *tools.values()])

            async def call_tool(_context, params):
                name = params.name
                args = dict(params.arguments or {})
                if share and (name not in tools or name in (SHARE_TOOL.name, "scripts.run")):
                    async with share.lock:
                        if name == SHARE_TOOL.name:
                            runtime_id = args.get("runtime_id")
                            if not share.registered and isinstance(runtime_id, str) and runtime_id == share.runtime_id:
                                current = await browser.call_tool("page.info", {"runtime_id": runtime_id})
                                if current.is_error:
                                    share.close()
                                    return result({"error": "That browser page has closed. Open it before sharing."}, error=True)
                            return await dispatch_tool(name, args)
                        try:
                            async with share.agent_access():
                                return await dispatch_tool(name, args)
                        except ValueError as error:
                            return result({"error": str(error)}, error=True)
                return await dispatch_tool(name, args)

            async def dispatch_tool(name, args):
                if name not in tools:
                    reply = await browser.call_tool(name, args)
                    return share.filter_reply(name, reply) if share else reply

                invalid = next(Draft202012Validator(tools[name].input_schema).iter_errors(args), None)
                if invalid is not None:
                    return result({"error": "Invalid tool arguments."}, error=True)
                try:
                    if name == SHARE_TOOL.name and share:
                        return result({"url": await share.start(**args)})
                    if name in TASK_TOOLS:
                        return result(scheduled_tool(name, args, database.parent, profile.name))
                    if name in LIBRARY_TOOLS:
                        return result(library_tool(name, args, database.parent))
                    if name in TODO_TOOLS:
                        return result(todo_tool(name, args, database.parent))
                    if name == "scripts.list":
                        return result({"scripts": registry.list(**args)})
                    if name == "scripts.get":
                        return result(registry.get(**args))
                    if name == "scripts.save":
                        return result(registry.save(**args))
                    script = registry.get(args.pop("name"), args.pop("revision", None))
                    return await run_script(browser, script, **args)
                except (ValueError, TodoNotFound, LibraryNotFound) as error:
                    return result({"error": str(error)}, error=True)

            async def list_resources(_context, params):
                cursor = types.PaginatedRequestParams(cursor=params.cursor) if params else None
                return await browser.list_resources(params=cursor)

            async def read_resource(_context, params):
                return await browser.read_resource(params.uri)

            server = Server(
                "TabBraid with TobbyInbox tools",
                instructions="Use the saved-script tools for recurring operations on a website.",
                on_list_tools=list_tools,
                on_call_tool=call_tool,
                on_list_resources=list_resources,
                on_read_resource=read_resource,
            )
            try:
                async with stdio_server() as (read_stream, write_stream):
                    await server.run(read_stream, write_stream, server.create_initialization_options())
            finally:
                if share:
                    share.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tabbraid", required=True)
    parser.add_argument("--profile", type=Path, required=True)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--ready-file", type=Path)
    parser.add_argument("--viewer-socket", type=Path)
    args = parser.parse_args()
    try:
        asyncio.run(serve(args.tabbraid, args.profile, args.database, args.ready_file, args.viewer_socket))
    finally:
        if args.ready_file is not None:
            args.ready_file.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
