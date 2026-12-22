import fcntl
import sys

from ai_crontab import config, core
import pytest

from tobbyinbox import __main__ as launcher
from tobbyinbox import scheduling
from tobbyinbox.browser import profile_path
from tobbyinbox.chat_sessions import ChatTranscriptStore
from tobbyinbox.library import Library, PROFILE_QUESTIONS, USER_PROFILE
from tobbyinbox.personal_data import reset_personal_data, state_lease
from tobbyinbox.scripts import ScriptRegistry
from tobbyinbox.todos import TodoStore


def add_scheduled_run(state, *, complete):
    cfg = scheduling.scheduler_config(state)
    task = scheduling.create_task(cfg, "Daily check", "0 9 * * *", "Check the inbox.")
    now = config.utcnow()
    with core.open_store(cfg) as store:
        run_id = store.claim_run(task.id, now)
        if complete:
            store.finish_run(run_id, "ok", now, summary="Done.")
            core.notify(store, task.id, run_id, "Daily check finished")
    return cfg, task, run_id


@pytest.mark.anyio
async def test_reset_command_clears_personal_data_and_preserves_settings(tmp_path, monkeypatch):
    monkeypatch.setenv("TOBBYINBOX_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(sys, "argv", ["tobbyinbox", "--reset-personal-data"])
    monkeypatch.setattr(launcher, "serve", lambda *_: pytest.fail("Reset started the web server."))

    library = Library(tmp_path)
    library.update(USER_PROFILE, body="# User profile\n\nExample private answer.")
    document = library.file("reference", "Reference", "Saved material", "Where is the file?", "A note.")
    profile = profile_path()
    (profile / "store").mkdir(parents=True)
    (profile / "store" / "cookies.sqlite").write_text("test cookie")
    (profile / ".viewer.lock").touch()
    inode = (profile / ".viewer.lock").stat().st_ino

    chat = ChatTranscriptStore(tmp_path / "chat")
    chat.remember("inbox", "Old conversation")
    assert await chat.list_sessions("inbox")
    todos = TodoStore(tmp_path / "todos.sqlite3")
    todo = todos.create("An existing to-do")
    todos.add_progress(todo.id, "Existing note", author="user")
    cfg, task, run_id = add_scheduled_run(tmp_path, complete=True)
    task_profile = scheduling.own_profile_paths(cfg)[task.id]
    task_profile.mkdir()
    (task_profile / "cookies.sqlite").write_text("test cookie")
    transcript = cfg.transcript_path(task.id, run_id)
    transcript.parent.mkdir(parents=True, exist_ok=True)
    transcript.write_text("Existing result log.")
    scheduling.get_run(cfg, run_id, mark_seen=True)

    settings = tmp_path / "agent-backend.json"
    settings.write_text('{"agent":"opencode","opencode_local_model":"my-model"}')
    scheduler_config = (cfg.root / "config.toml").read_bytes()
    scripts = ScriptRegistry(tmp_path / "scripts.sqlite3")
    script = scripts.save("check", "https://example.com", "read", "Read status.",
                          {"type": "object"}, "The status.", "() => 'ok'")

    scripts.save_application("check", description="Check", source="() => 1", sdk_version=1,
                             dependencies={}, permissions={}, input_schema={}, output_schema={})
    saved = scripts.get_application("check")
    scripts.record_application_run("r", "check", 1, duration_ms=1, status="ok",
                                   operation_counts={}, acknowledged_writes={})
    launcher.main()
    launcher.main()  # Repeating the command is safe.
    assert not task_profile.exists()
    assert (profile / ".viewer.lock").stat().st_ino == inode
    assert sorted(path.name for path in profile.iterdir()) == [".viewer.lock"]
    assert library.read(USER_PROFILE).body.count("Unanswered.") == len(PROFILE_QUESTIONS)
    assert library.read(document.path) == document
    assert await chat.list_sessions("inbox") == []
    assert TodoStore(todos.path).list() == []
    assert scheduling.list_tasks(cfg) == []
    assert scheduling.notifications(cfg) == []
    assert scheduling.get_run(cfg, run_id) is None
    assert not transcript.exists()
    assert scheduling.inbox_state(cfg)[1] == set()
    assert settings.read_text() == '{"agent":"opencode","opencode_local_model":"my-model"}'
    assert (cfg.root / "config.toml").read_bytes() == scheduler_config
    reopened = ScriptRegistry(scripts.path)
    assert reopened.get_application("check") == saved
    assert reopened.get_application_run("r") is None
    assert scripts.list() == [script]
    assert scripts.get("check")["source"] == "() => 'ok'"


@pytest.mark.parametrize("busy", ["app", "browser", "scheduler"])
def test_busy_reset_leaves_existing_data(tmp_path, monkeypatch, busy):
    monkeypatch.setenv("TOBBYINBOX_STATE_DIR", str(tmp_path))
    todos = TodoStore(tmp_path / "todos.sqlite3")
    todo = todos.create("Keep while running")
    if busy == "app":
        with state_lease(tmp_path), pytest.raises(ValueError, match="Close TobbyInbox"):
            reset_personal_data()
    elif busy == "browser":
        profile = profile_path()
        profile.mkdir(parents=True)
        with (profile / ".viewer.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with pytest.raises(ValueError, match="browser profile is in use"):
                reset_personal_data()
    else:
        cfg, _, run_id = add_scheduled_run(tmp_path, complete=False)
        with pytest.raises(ValueError, match="scheduled runs to finish"):
            reset_personal_data()
        assert scheduling.get_run(cfg, run_id).state == "active"
    assert todos.list() == [todo]
