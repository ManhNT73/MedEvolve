ALTER TABLE extraction_units ADD COLUMN is_split_parent INTEGER NOT NULL DEFAULT 0 CHECK(is_split_parent IN (0,1));
CREATE TABLE extraction_api_requests(idempotency_key TEXT PRIMARY KEY,body_hash TEXT NOT NULL,run_id TEXT NOT NULL REFERENCES extraction_runs,created_at TEXT NOT NULL);
CREATE TABLE extraction_review_decisions(task_id TEXT NOT NULL REFERENCES extraction_review_tasks,revision INTEGER NOT NULL,actor TEXT NOT NULL,decision TEXT NOT NULL,reason TEXT NOT NULL,candidate_uri TEXT,created_at TEXT NOT NULL,PRIMARY KEY(task_id,revision));
