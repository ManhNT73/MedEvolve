CREATE TABLE extraction_runs(
    run_id TEXT PRIMARY KEY, run_key TEXT NOT NULL UNIQUE,
    document_version_id TEXT NOT NULL REFERENCES document_versions,
    profile_id TEXT NOT NULL, profile_hash TEXT NOT NULL,
    input_manifest_hash TEXT NOT NULL, chunk_manifest_hash TEXT NOT NULL,
    source_policy_hash TEXT NOT NULL, profile TEXT NOT NULL, input_snapshot TEXT NOT NULL,
    variant TEXT NOT NULL CHECK(variant IN ('EXT-B1-DIRECT','EXT-B2-FIXED','EXT-FULL')),
    generation INTEGER NOT NULL DEFAULT 0 CHECK(generation>=0),
    parent_run_id TEXT REFERENCES extraction_runs,
    status TEXT NOT NULL CHECK(status IN ('RECEIVED','WAITING_INPUT','BLOCKED_UPSTREAM','PLANNED','RUNNING','RETRY_WAIT','REVIEW_REQUIRED','VALIDATING','COMMITTING','COMPLETED','FAILED')),
    checkpoint TEXT NOT NULL DEFAULT '{}', budget TEXT NOT NULL DEFAULT '{}',
    lease_owner TEXT, lease_until TEXT, fencing_token INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL, deadline TEXT NOT NULL, finished_at TEXT,
    UNIQUE(run_id,document_version_id)
);
CREATE INDEX extraction_jobs ON extraction_runs(status,created_at);
CREATE TABLE extraction_inbox(
    consumer TEXT NOT NULL, event_id TEXT NOT NULL, event_hash TEXT NOT NULL,
    payload TEXT NOT NULL, run_id TEXT REFERENCES extraction_runs,
    status TEXT NOT NULL CHECK(status IN ('ACCEPTED','REJECTED')),
    error_code TEXT, received_at TEXT NOT NULL,
    PRIMARY KEY(consumer,event_id)
);
CREATE TABLE extraction_units(
    unit_id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES extraction_runs,
    unit_key TEXT NOT NULL, parent_unit_id TEXT REFERENCES extraction_units,
    disposition TEXT NOT NULL DEFAULT 'PENDING' CHECK(disposition IN ('PENDING','PASSED','EMPTY_VALID','REVIEW_REQUIRED','BLOCKED_UPSTREAM','FAILED')),
    payload TEXT NOT NULL, checkpoint TEXT NOT NULL DEFAULT '{}',
    UNIQUE(run_id,unit_key), UNIQUE(run_id,unit_id)
);
CREATE TABLE extraction_actions(
    action_id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES extraction_runs,
    decision_id TEXT NOT NULL, decision TEXT NOT NULL, status TEXT NOT NULL,
    observation TEXT, fencing_token INTEGER NOT NULL,
    created_at TEXT NOT NULL, UNIQUE(run_id,decision_id)
);
CREATE TABLE extraction_attempts(
    attempt_id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES extraction_runs,
    unit_id TEXT, attempt_no INTEGER NOT NULL CHECK(attempt_no>=1),
    parent_attempt_id TEXT REFERENCES extraction_attempts,
    action_id TEXT REFERENCES extraction_actions, request_hash TEXT NOT NULL,
    request_uri TEXT NOT NULL, response_uri TEXT, status TEXT NOT NULL,
    reserved_tokens INTEGER NOT NULL CHECK(reserved_tokens>=0),
    reserved_cost REAL NOT NULL CHECK(reserved_cost>=0), usage TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL, UNIQUE(unit_id,attempt_no),
    FOREIGN KEY(run_id,unit_id) REFERENCES extraction_units(run_id,unit_id)
);
CREATE TABLE extraction_results(
    run_id TEXT PRIMARY KEY REFERENCES extraction_runs,
    result_hash TEXT NOT NULL, result_uri TEXT NOT NULL,
    schema_version TEXT NOT NULL CHECK(schema_version='2.0'),
    coverage TEXT NOT NULL, gate_report TEXT NOT NULL, committed_at TEXT NOT NULL
);
CREATE TRIGGER extraction_result_no_update BEFORE UPDATE ON extraction_results BEGIN SELECT RAISE(ABORT,'IMMUTABLE_EXTRACTION_RESULT'); END;
CREATE TRIGGER extraction_result_no_delete BEFORE DELETE ON extraction_results BEGIN SELECT RAISE(ABORT,'IMMUTABLE_EXTRACTION_RESULT'); END;
CREATE TABLE evidence_spans(
    evidence_id TEXT PRIMARY KEY, run_id TEXT NOT NULL, document_version_id TEXT NOT NULL,
    start_char INTEGER NOT NULL CHECK(start_char>=0), end_char INTEGER NOT NULL CHECK(end_char>start_char),
    quote_hash TEXT NOT NULL, payload TEXT NOT NULL,
    FOREIGN KEY(run_id,document_version_id) REFERENCES extraction_runs(run_id,document_version_id),
    UNIQUE(run_id,evidence_id), UNIQUE(run_id,document_version_id,start_char,end_char,quote_hash)
);
CREATE TABLE mentions(
    mention_id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES extraction_runs,
    occurrence_key TEXT NOT NULL, payload TEXT NOT NULL,
    UNIQUE(run_id,occurrence_key), UNIQUE(run_id,mention_id)
);
CREATE TABLE mention_links(
    mention_link_id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES extraction_runs,
    from_id TEXT NOT NULL, link_type TEXT NOT NULL, to_id TEXT NOT NULL, payload TEXT NOT NULL,
    FOREIGN KEY(run_id,from_id) REFERENCES mentions(run_id,mention_id),
    FOREIGN KEY(run_id,to_id) REFERENCES mentions(run_id,mention_id),
    UNIQUE(run_id,from_id,link_type,to_id)
);
CREATE TABLE description_candidates(
    description_candidate_id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES extraction_runs,
    subject_id TEXT NOT NULL, description_hash TEXT NOT NULL, payload TEXT NOT NULL,
    FOREIGN KEY(run_id,subject_id) REFERENCES mentions(run_id,mention_id),
    UNIQUE(run_id,subject_id,description_hash)
);
CREATE TABLE claim_candidates(
    claim_candidate_id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES extraction_runs,
    subject_id TEXT NOT NULL, object_id TEXT NOT NULL, normalized_claim_hash TEXT NOT NULL, payload TEXT NOT NULL,
    FOREIGN KEY(run_id,subject_id) REFERENCES mentions(run_id,mention_id),
    FOREIGN KEY(run_id,object_id) REFERENCES mentions(run_id,mention_id),
    UNIQUE(run_id,normalized_claim_hash)
);
CREATE TABLE record_evidence_links(
    run_id TEXT NOT NULL REFERENCES extraction_runs, record_id TEXT NOT NULL,
    evidence_id TEXT NOT NULL, field_path TEXT NOT NULL, role TEXT NOT NULL, stance TEXT NOT NULL,
    FOREIGN KEY(run_id,evidence_id) REFERENCES evidence_spans(run_id,evidence_id),
    PRIMARY KEY(run_id,record_id,evidence_id,field_path,role)
);
CREATE TABLE extraction_review_tasks(
    task_id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES extraction_runs,
    reason TEXT NOT NULL, report_uri TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'OPEN',
    revision INTEGER NOT NULL DEFAULT 1, decision TEXT, created_at TEXT NOT NULL,
    UNIQUE(run_id,reason,report_uri)
);
CREATE TABLE extraction_pilot_budgets(
    pilot_id TEXT PRIMARY KEY, cap_usd REAL NOT NULL CHECK(cap_usd>0 AND cap_usd<=1),
    reserved_usd REAL NOT NULL DEFAULT 0 CHECK(reserved_usd>=0),
    spent_usd REAL NOT NULL DEFAULT 0 CHECK(spent_usd>=0)
);
