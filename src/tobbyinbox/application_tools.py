"""Agent-facing application operations. Only explicit inspection returns source."""
import asyncio
from contextlib import AsyncExitStack
from time import monotonic
from uuid import uuid4

from jsonschema import Draft202012Validator
from referencing import Registry

from .scripts import BrowserPermissionError, validate_browser_permissions
from .application_browser import restricted_browser, POLICY_HELP, actions_for, bind
from .application_runtime import LIMITS, RuntimeFailure, _encode
from .application_services import SDK, ApplicationServices


def matches(schema, value):
    return Draft202012Validator(schema, registry=Registry()).is_valid(value)


async def application_call(name, args, state, registry, runtime, *, browser=None, chat=None):
    if name == "applications.list":
        return {"applications": registry.list_applications()}
    if name == "applications.inspect":
        return registry.get_application(**args)
    if name == "applications.save":
        try:
            return registry.save_application(**args)
        except BrowserPermissionError as error:
            return {"error": str(error)}

    inline = name == "applications.validate"
    if inline:
        app = args["application"]
        for field in ("input_schema", "output_schema"):
            Draft202012Validator.check_schema(app[field])
    else:
        app = registry.get_application(args["name"], args["revision"])
    try:
        validate_browser_permissions(app["dependencies"], app["permissions"], args["grants"])
    except BrowserPermissionError as error:
        return {"error": str(error)}
    if not matches(app["input_schema"], args["arguments"]):
        return {"error": "Invalid application input."}

    async with AsyncExitStack() as stack:
        stage = ["browser_policy_unavailable"]
        unavailable = None
        grants = args["grants"]
        protected = set(app["permissions"].get("browser.authenticated", []))
        requested = protected.intersection(grants.get("browser.run", []))
        if requested.difference(grants.get("browser.authenticated", [])):
            unavailable = "denied"
        elif grants.get("browser.authenticated"):
            browser = None
            unavailable = "browser_policy_unavailable"
            if chat and not inline:
                client, rid, origin = chat
                try:
                    actions, target = actions_for(registry, app, grants, False)
                    if (target == origin and set(actions) == set(grants["browser.authenticated"])
                            and all(a[3] == "read" for a in actions.values())):
                        unavailable = "browser_page_unavailable"
                        if rid:
                            async with asyncio.timeout(20):
                                browser = await bind(client, rid, actions, origin)
                            unavailable = None
                except TimeoutError:
                    unavailable = "browser_setup_timeout"
                except Exception:
                    pass
        elif browser is None and args["grants"].get("browser.run"):
            browser = await stack.enter_async_context(restricted_browser(
                runtime.command[0], registry, app, args["grants"], inline, stage=stage))
            unavailable = stage[0] if browser is None else None
        return await execute(state, registry, app, args, runtime, browser, inline, unavailable)


async def execute(state, registry, app, args, runtime, browser, inline, unavailable):
    binding = ApplicationServices(state, registry, app, args["grants"], browser=browser, read_only=inline)
    started = monotonic()
    run_id = uuid4().hex
    status = "failed"
    reply = {}
    try:
        if unavailable:
            reply["action"] = ("Check TOBBYINBOX_CHAT_ORIGIN, viewer and open matching page."
                               if args["grants"].get("browser.authenticated") else POLICY_HELP)
            raise RuntimeFailure(unavailable)
        summary = await runtime.run(SDK, app["source"], args["arguments"],
                                    services=binding.services, requested=binding.requested)
        if args["grants"].get("browser.authenticated") and not binding.imports:
            raise RuntimeFailure("extraction_failed")
        if len(_encode(summary, LIMITS["maxDepth"])) > LIMITS["summaryBytes"]:
            status = "limit_exceeded"
        elif not matches(app["output_schema"], summary):
            status = "invalid_output"
        else:
            status = "success"
            reply["summary"] = summary
    except RuntimeFailure as failure:
        status = "outcome_unknown" if failure.unknown_writes else failure.reason
    except asyncio.CancelledError as failure:
        status = "outcome_unknown" if getattr(failure, "unknown_writes", ()) else "cancelled"
        raise
    except Exception:
        # Schema resolution and serialization errors can contain private data.
        status = "invalid_output"
    finally:
        if binding.failure and status not in ("outcome_unknown", "cancelled", "timeout"):
            status = binding.failure
            reply.pop("summary", None)
        if binding.imports:
            reply["import_pages"] = dict(binding.imports)
        reply["database_affected_rows"] = binding.affected
        metadata = dict(duration_ms=int((monotonic() - started) * 1000), status=status,
                        operation_counts=dict(binding.operations),
                        acknowledged_writes=dict(binding.writes))
        if not inline:
            registry.record_application_run(run_id, app["name"], app["revision"], **metadata)
            reply.update(run_id=run_id, revision=app["revision"])
    return {**reply, **metadata}
