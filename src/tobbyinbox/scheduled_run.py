"""Run a scheduler-authorized browser script or hand a prompt task to Claude."""

import asyncio
import json
import os
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryFile

from ai_crontab import config, core
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from tobbyinbox.scheduling import BrowserJob
from tobbyinbox.scripts import ScriptRegistry, run_script


async def browser_result(state: Path, job: BrowserJob, run_id: str) -> str:
    script = ScriptRegistry(state / "scripts.sqlite3").get(job.name, job.revision)
    profile = state / "profiles" / job.profile
    browser = StdioServerParameters(
        command=job.command, args=["--mcp-stdio", "--profile", str(profile)],
    )

    with TemporaryFile(mode="w+") as log:
        try:
            async with asyncio.timeout(90):
                async with stdio_client(browser, errlog=log) as (read, write):
                    async with ClientSession(read, write) as session:
                        await session.initialize()
                        opened = await session.call_tool("runtime.open", {
                            "url": job.url, "operation_id": f"{run_id}-open",
                        })
                        opened_data = opened.structured_content or {}
                        if opened.is_error:
                            raise RuntimeError(browser_error(opened_data))
                        result = await run_script(
                            session, script, opened_data["runtime_id"], run_id, job.arguments,
                        )
                        data = result.structured_content or {}
                        if result.is_error:
                            raise RuntimeError(browser_error(data))
        except Exception as error:
            log.seek(0)
            if "Profile already in use:" in log.read():
                raise RuntimeError("The TabBraid profile is busy. Try again after the current session.") from error
            if isinstance(error, BaseExceptionGroup):
                raise RuntimeError(first_error(error)) from error
            raise
    return json.dumps(data.get("result"), ensure_ascii=False, indent=2)


def first_error(error: BaseExceptionGroup) -> str:
    first = error.exceptions[0]
    return first_error(first) if isinstance(first, BaseExceptionGroup) else str(first)


def browser_error(data: dict) -> str:
    error = data.get("error", {})
    return error.get("message", "TabBraid could not complete the operation.")


def run_context(args: list[str]):
    path = Path(args[args.index("--mcp-config") + 1])
    return json.loads(path.read_text())["mcpServers"]["ai_crontab"]["env"]


def output(text: str, *, error: bool = False) -> None:
    print(json.dumps({
        "type": "assistant", "message": {"content": [{"type": "text", "text": text}]},
    }), flush=True)
    print(json.dumps({"type": "result", "result": text, "is_error": error}), flush=True)


def main() -> int:
    args = sys.argv[1:]
    context = run_context(args)
    cfg = config.load(context["AI_CRONTAB_ROOT"])
    task_id = context["AI_CRONTAB_TASK_ID"]
    run_id = context["AI_CRONTAB_RUN_ID"]
    with core.open_store(cfg) as store:
        task = core.resolve(store, task_id)
    job = BrowserJob.decode(task.prompt)
    if job is None:
        claude = shutil.which("claude", path=cfg.run_path)
        if not claude:
            output("Claude Code is not available on the scheduler's run path.", error=True)
            return 1
        os.execv(claude, [
            claude, *args, "--strict-mcp-config", "--tools", "",
            "--settings", json.dumps({
                "disableClaudeAiConnectors": True, "env": {"ENABLE_TOOL_SEARCH": "false"},
            }),
        ])

    # ai-crontab writes a first user message before it starts monitoring.
    sys.stdin.readline()
    try:
        text = asyncio.run(browser_result(cfg.root.parent, job, run_id))
    except Exception as error:
        message = str(error) or "The scheduled browser operation did not complete."
        output(message, error=True)
        return 0
    if job.notify:
        with core.open_store(cfg) as store:
            core.notify(store, task_id, run_id, f"{task.name} finished", text[:4000])
    output(text)
    return 0
