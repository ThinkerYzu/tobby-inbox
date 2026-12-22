BEGIN TRANSACTION;
CREATE TABLE meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
INSERT INTO "meta" VALUES('schema_version','2');
CREATE TABLE notifications (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id    TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    run_id     TEXT,
    priority   TEXT NOT NULL DEFAULT 'normal',
    title      TEXT NOT NULL,
    body       TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    read_at    TEXT
);
INSERT INTO "notifications" VALUES(1,'t_13d0a6','r_31cddc6d','normal','Imported','2 orders','2026-12-22T05:35:47.866492+00:00',NULL);
CREATE TABLE runs (
    id             TEXT PRIMARY KEY,
    task_id        TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    state          TEXT NOT NULL,
    supervisor_pid INTEGER,
    started_at     TEXT NOT NULL,
    ended_at       TEXT,
    exit_code      INTEGER,
    num_turns      INTEGER,
    cost_usd       REAL,
    summary        TEXT,
    error          TEXT
, script_result TEXT, agent_started_at TEXT, agent_deadline TEXT);
INSERT INTO "runs" VALUES('r_31cddc6d','t_13d0a6','ok',NULL,'2026-12-22T05:35:47.866139+00:00','2026-12-22T05:35:47.866139+00:00',NULL,NULL,NULL,'Read result',NULL,NULL,NULL,NULL);
INSERT INTO "runs" VALUES('r_8bb818de','t_a45e85','ok',NULL,'2026-12-22T05:35:47.866139+00:00','2026-12-22T05:35:47.866139+00:00',NULL,NULL,NULL,'Unread result',NULL,NULL,NULL,NULL);
CREATE TABLE tasks (
    id             TEXT PRIMARY KEY,
    name           TEXT NOT NULL UNIQUE,
    prompt         TEXT NOT NULL,
    schedule_kind  TEXT NOT NULL,
    schedule       TEXT NOT NULL,
    working_dir    TEXT NOT NULL,
    time_limit_sec INTEGER NOT NULL,
    enabled        INTEGER NOT NULL DEFAULT 1,
    next_run       TEXT,
    created_by     TEXT NOT NULL DEFAULT 'user',
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL
, kind TEXT NOT NULL DEFAULT 'agent', script TEXT NOT NULL DEFAULT '');
INSERT INTO "tasks" VALUES('t_13d0a6','Prompt','Import the missing year.','cron','0 9 * * *','@STATE@/scheduler/work',600,1,'2026-12-22T17:00:00+00:00','user','2026-12-22T05:35:47.859886+00:00','2026-12-22T05:35:47.859886+00:00','agent','');
INSERT INTO "tasks" VALUES('t_a45e85','Script','tobbyinbox:browser:v1
{"name": "heading", "revision": 1, "url": "@SITE@", "arguments": {}, "profile": "9d248922ad08715a2180a4f1d8e01b4a8492f4bf8e8ed9ee9b9e29b9db0f8abb", "command": "@BIN@/tabbraid", "notify": false}','cron','0 9 * * *','@STATE@/scheduler/work',600,1,'2026-12-22T17:00:00+00:00','user','2026-12-22T05:35:47.860993+00:00','2026-12-22T05:35:47.860993+00:00','agent','');
INSERT INTO "tasks" VALUES('t_f96d3c','Application','tobbyinbox:application:v1
{"name": "report", "revision": 1, "dependencies": {}, "arguments": {"n": 3}, "grants": {"db.query": true}, "required_grants": {"db.query": true}, "profile": "", "notify": false}','cron','0 9 * * *','@STATE@/scheduler/work',600,1,'2026-12-22T17:00:00+00:00','user','2026-12-22T05:35:47.865825+00:00','2026-12-22T05:35:47.865825+00:00','agent','');
CREATE INDEX runs_by_task ON runs(task_id, started_at);
CREATE INDEX runs_by_start ON runs(started_at);
CREATE UNIQUE INDEX runs_one_active_per_task
    ON runs(task_id) WHERE state = 'active';
CREATE INDEX notifications_unread ON notifications(read_at, created_at);
DELETE FROM "sqlite_sequence";
INSERT INTO "sqlite_sequence" VALUES('notifications',1);
COMMIT;
PRAGMA user_version=0;
