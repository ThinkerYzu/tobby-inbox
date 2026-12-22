"""Agent-facing application operations. Only explicit inspection returns source."""
import asyncio
from contextlib import AsyncExitStack
from time import monotonic
from uuid import uuid4

from jsonschema import Draft202012Validator
from referencing import Registry

from .scripts import BrowserPermissionError, validate_browser_permissions
from .application_browser import BrowserSetup, restricted_browser, POLICY_HELP, actions_for
from .application_runtime import LIMITS, RuntimeFailure, _encode
from .application_services import SDK, ApplicationServices


def matches(schema, value):
    return Draft202012Validator(schema, registry=Registry()).is_valid(value)


SIGN_IN_DENIED_HELP = (
    "This task has no permission to run that application revision with those aliases signed in. "
    "Report it. Do not retry with other grants. The owner can change the permission in Chat."
)
PROFILE_BUSY_HELP = "Nothing was written. The browser profile is in use. Reopen the page later and run again."
SIGNED_IN_HELP = "Check granted origins and profile support. Reopen the matching page."


async def application_call(name, args, state, registry, runtime, *, browser=None, chat=None, sign_in_allowed=None):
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
        setup = BrowserSetup()
        unavailable = None
        action = None
        grants = args["grants"]
        protected = set(app["permissions"].get("browser.authenticated", []))
        requested = protected.intersection(grants.get("browser.run", []))
        authenticated = grants.get("browser.authenticated")
        if "permitted_origins" in args:
            try:
                _, target = actions_for(registry, app, grants, inline)
                if args["permitted_origins"] != [target]:
                    unavailable = "denied"
            except (ValueError, KeyError, TypeError, PermissionError):
                unavailable = "denied"
        if requested.difference(authenticated or []):
            unavailable = "denied"
        elif authenticated and not inline and sign_in_allowed and not sign_in_allowed(
                app["name"], app["revision"], authenticated):
            unavailable = "denied"
            action = SIGN_IN_DENIED_HELP
        elif authenticated and (inline or not chat or not grants.get("browser.run")):
            unavailable = "browser_policy_unavailable"
        elif not unavailable and (authenticated or browser is None) and grants.get("browser.run"):
            browser = await stack.enter_async_context(restricted_browser(
                runtime.command[0], registry, app, grants, inline, setup=setup,
                chat=chat if authenticated else None))
            unavailable = setup.reason if browser is None else None
        if unavailable and action is None:
            action = (PROFILE_BUSY_HELP if unavailable == "profile_busy"
                      else SIGNED_IN_HELP if authenticated else POLICY_HELP)
        reply = await execute(state, registry, app, args, runtime, browser, inline, unavailable, action)
        if authenticated:
            reply["browser_closed"] = setup.browser_closed
        return reply


async def execute(state, registry, app, args, runtime, browser, inline, unavailable, action=None):
    binding = ApplicationServices(state, registry, app, args["grants"], browser=browser, read_only=inline)
    started = monotonic()
    run_id = uuid4().hex
    status = "failed"
    reply = {}
    try:
        if unavailable:
            reply["action"] = action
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
