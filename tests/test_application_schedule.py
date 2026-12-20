from contextlib import asynccontextmanager
import fcntl
import io
import json
import sys

from tobbyinbox import scheduling as jobs, scheduled_run as runner
from tobbyinbox.application_runtime import RuntimeFailure
from tobbyinbox.scripts import ScriptRegistry


def test_direct_schedule(tmp_path, monkeypatch, capsys):
    cfg = jobs.scheduler_config(tmp_path)
    registry = ScriptRegistry(tmp_path / "scripts.sqlite3")
    legacy = jobs.create_task(cfg, "Legacy", "0 9 * * *", "Review mail")
    grants = {"db.batch": True}
    app = dict(description="Report", permissions=grants, dependencies={}, sdk_version=1,
               input_schema={}, output_schema={})
    registry.save_application("report", source="first", **app)
    prompt = jobs.application_prompt(cfg, "report", grants=grants, arguments={"n": 3}, notify=True)
    task = jobs.create_task(cfg, "Report", "0 9 * * *", prompt)
    registry.save_application("report", source="second", **app)
    assert jobs.get_task(cfg, legacy.id).prompt == "Review mail"
    closed = []
    notices = []

    class Runtime:
        def __init__(self, command):
            pass

        async def run(self, sdk, source, args, *, services, requested):
            assert source == "first" and args == {"n": 3}
            if closed:
                raise RuntimeFailure("timeout")
            await services["db.batch"].invoke(dict(sql="CREATE TABLE test(id INTEGER)", rows=[[]]))
            return {"count": 1}

        async def aclose(self):
            closed.append(True)

    monkeypatch.setattr(runner, "ApplicationRuntime", Runtime)
    monkeypatch.setattr(runner, "flatpak_backend", lambda *_: sys.exit("model forbidden"))
    monkeypatch.setattr(runner.core, "notify", lambda *args: notices.append(args[-1]))
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    monkeypatch.setattr(runner, "scheduler_mcp", lambda _: {"env": dict(
        AI_CRONTAB_ROOT=str(cfg.root), AI_CRONTAB_TASK_ID=task.id, AI_CRONTAB_RUN_ID="run")})

    def launch(status):
        assert runner.main() == 0
        output = json.loads(capsys.readouterr().out.splitlines()[-1])
        assert output["result"] == notices[-1]
        result = json.loads(output["result"])
        assert output["is_error"] == (status != "success")
        assert registry.get_application_run(result["run_id"])["status"] == status
        return result

    assert launch("success")["acknowledged_writes"] == {"db.batch": 1}
    launch("timeout")
    jobs.revoke_application_grant(cfg, task.id, "db.batch")
    assert launch("denied")["operation_counts"] == {}
    assert len(closed) == 2

    profile = "a" * 64
    origin = "https://mail.example.test"
    registry.save("mail", origin, "read", "Inbox", {"type": "object"}, "Title", "() => document.title")
    app.update(permissions={"browser.run": ["mail"]},
               dependencies={"mail": dict(name="mail", revision=1, origin=origin)})
    registry.save_application("report", source="browser", **app)
    prompt = jobs.application_prompt(cfg, "report", grants=app["permissions"], arguments={},
                                     notify=True, profile=profile)
    jobs.change_task(cfg, task.id, prompt=prompt)
    path = tmp_path / "profiles" / profile
    path.mkdir(parents=True)
    with runner._lease(path / ".viewer.lock", fcntl.LOCK_EX, "busy"):
        launch("profile_busy")
    launch("browser_policy_unavailable")

    @asynccontextmanager
    async def signed_out(*args):
        raise RuntimeFailure("sign_in_required")
        yield

    monkeypatch.setattr(runner, "restricted_browser", signed_out)
    launch("sign_in_required")
    assert not jobs.get_task(cfg, task.id).enabled
    with runner._lease(path / ".viewer.lock", fcntl.LOCK_EX, "busy"):
        assert len(closed) == 2
