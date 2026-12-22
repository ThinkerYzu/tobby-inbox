BEGIN TRANSACTION;
CREATE TABLE application_grants (
                    name TEXT NOT NULL, revision INTEGER NOT NULL,
                    permissions TEXT NOT NULL,
                    PRIMARY KEY (name, revision),
                    FOREIGN KEY (name, revision) REFERENCES applications
                );
INSERT INTO "application_grants" VALUES('orders-import',1,'{"browser.run": ["orders"], "browser.authenticated": ["orders"], "browser.send": ["orders"], "db.batch": true}');
INSERT INTO "application_grants" VALUES('report',1,'{"db.query": true}');
CREATE TABLE application_runs (
                    run_id TEXT PRIMARY KEY NOT NULL,
                    name TEXT NOT NULL, revision INTEGER NOT NULL,
                    recorded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    duration_ms INTEGER NOT NULL, status TEXT NOT NULL,
                    operation_counts TEXT NOT NULL, acknowledged_writes TEXT NOT NULL,
                    FOREIGN KEY (name, revision) REFERENCES applications
                );
CREATE TABLE application_schemas (
                    name TEXT NOT NULL, revision INTEGER NOT NULL,
                    input_schema TEXT NOT NULL, output_schema TEXT NOT NULL,
                    PRIMARY KEY (name, revision),
                    FOREIGN KEY (name, revision) REFERENCES applications
                );
INSERT INTO "application_schemas" VALUES('orders-import',1,'{}','{}');
INSERT INTO "application_schemas" VALUES('report',1,'{}','{}');
CREATE TABLE applications (
                    name TEXT NOT NULL, revision INTEGER NOT NULL,
                    source TEXT NOT NULL, description TEXT NOT NULL,
                    sdk_version INTEGER NOT NULL, dependencies TEXT NOT NULL,
                    PRIMARY KEY (name, revision)
                );
INSERT INTO "applications" VALUES('orders-import',1,'async () => ({})','Import orders',1,'{"orders": {"name": "orders-page", "revision": 1, "origin": "https://shop.example"}}');
INSERT INTO "applications" VALUES('report',1,'async (args) => args','Report',1,'{}');
CREATE TABLE scripts (
                    name TEXT NOT NULL,
                    revision INTEGER NOT NULL,
                    origin TEXT NOT NULL,
                    definition TEXT NOT NULL,
                    PRIMARY KEY (name, revision)
                );
INSERT INTO "scripts" VALUES('heading',1,'@SITE@','{"description": "Read the heading", "operation": "read", "input_schema": {"type": "object"}, "output_description": "Text", "source": "() => document.querySelector(''h1'').textContent"}');
INSERT INTO "scripts" VALUES('orders-page',1,'https://shop.example','{"description": "Read orders", "operation": "read", "input_schema": {"type": "object"}, "output_description": "Orders", "source": "async () => ({})"}');
COMMIT;
PRAGMA user_version=0;
