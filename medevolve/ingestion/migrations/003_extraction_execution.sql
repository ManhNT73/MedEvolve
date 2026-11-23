ALTER TABLE extraction_attempts ADD COLUMN kind TEXT NOT NULL DEFAULT 'EXTRACT';
ALTER TABLE extraction_attempts ADD COLUMN logical_key TEXT;
ALTER TABLE extraction_attempts ADD COLUMN pilot_id TEXT REFERENCES extraction_pilot_budgets;
ALTER TABLE extraction_attempts ADD COLUMN fencing_token INTEGER NOT NULL DEFAULT 0;
ALTER TABLE extraction_attempts ADD COLUMN accounting_status TEXT NOT NULL DEFAULT 'RESERVED';
ALTER TABLE extraction_attempts ADD COLUMN accounted_tokens INTEGER NOT NULL DEFAULT 0;
ALTER TABLE extraction_attempts ADD COLUMN accounted_cost REAL NOT NULL DEFAULT 0;
ALTER TABLE extraction_attempts ADD COLUMN error_code TEXT;
CREATE INDEX extraction_call_lookup ON extraction_attempts(run_id,logical_key,attempt_no);
CREATE TABLE extraction_unit_outputs(
    unit_id TEXT PRIMARY KEY, run_id TEXT NOT NULL,
    records_uri TEXT NOT NULL, gate_report_uri TEXT NOT NULL, draft_attempt_id TEXT NOT NULL REFERENCES extraction_attempts,
    check_attempt_id TEXT NOT NULL REFERENCES extraction_attempts,
    FOREIGN KEY(run_id,unit_id) REFERENCES extraction_units(run_id,unit_id)
);
CREATE TRIGGER mentions_published_no_insert BEFORE INSERT ON mentions WHEN EXISTS(SELECT 1 FROM extraction_results WHERE run_id=NEW.run_id) BEGIN SELECT RAISE(ABORT,'IMMUTABLE_EXTRACTION_RECORD'); END;
CREATE TRIGGER mentions_published_no_update BEFORE UPDATE ON mentions WHEN EXISTS(SELECT 1 FROM extraction_results WHERE run_id=OLD.run_id) BEGIN SELECT RAISE(ABORT,'IMMUTABLE_EXTRACTION_RECORD'); END;
CREATE TRIGGER mentions_published_no_delete BEFORE DELETE ON mentions WHEN EXISTS(SELECT 1 FROM extraction_results WHERE run_id=OLD.run_id) BEGIN SELECT RAISE(ABORT,'IMMUTABLE_EXTRACTION_RECORD'); END;
CREATE TRIGGER mention_links_published_no_insert BEFORE INSERT ON mention_links WHEN EXISTS(SELECT 1 FROM extraction_results WHERE run_id=NEW.run_id) BEGIN SELECT RAISE(ABORT,'IMMUTABLE_EXTRACTION_RECORD'); END;
CREATE TRIGGER mention_links_published_no_update BEFORE UPDATE ON mention_links WHEN EXISTS(SELECT 1 FROM extraction_results WHERE run_id=OLD.run_id) BEGIN SELECT RAISE(ABORT,'IMMUTABLE_EXTRACTION_RECORD'); END;
CREATE TRIGGER mention_links_published_no_delete BEFORE DELETE ON mention_links WHEN EXISTS(SELECT 1 FROM extraction_results WHERE run_id=OLD.run_id) BEGIN SELECT RAISE(ABORT,'IMMUTABLE_EXTRACTION_RECORD'); END;
CREATE TRIGGER description_candidates_published_no_insert BEFORE INSERT ON description_candidates WHEN EXISTS(SELECT 1 FROM extraction_results WHERE run_id=NEW.run_id) BEGIN SELECT RAISE(ABORT,'IMMUTABLE_EXTRACTION_RECORD'); END;
CREATE TRIGGER description_candidates_published_no_update BEFORE UPDATE ON description_candidates WHEN EXISTS(SELECT 1 FROM extraction_results WHERE run_id=OLD.run_id) BEGIN SELECT RAISE(ABORT,'IMMUTABLE_EXTRACTION_RECORD'); END;
CREATE TRIGGER description_candidates_published_no_delete BEFORE DELETE ON description_candidates WHEN EXISTS(SELECT 1 FROM extraction_results WHERE run_id=OLD.run_id) BEGIN SELECT RAISE(ABORT,'IMMUTABLE_EXTRACTION_RECORD'); END;
CREATE TRIGGER claim_candidates_published_no_insert BEFORE INSERT ON claim_candidates WHEN EXISTS(SELECT 1 FROM extraction_results WHERE run_id=NEW.run_id) BEGIN SELECT RAISE(ABORT,'IMMUTABLE_EXTRACTION_RECORD'); END;
CREATE TRIGGER claim_candidates_published_no_update BEFORE UPDATE ON claim_candidates WHEN EXISTS(SELECT 1 FROM extraction_results WHERE run_id=OLD.run_id) BEGIN SELECT RAISE(ABORT,'IMMUTABLE_EXTRACTION_RECORD'); END;
CREATE TRIGGER claim_candidates_published_no_delete BEFORE DELETE ON claim_candidates WHEN EXISTS(SELECT 1 FROM extraction_results WHERE run_id=OLD.run_id) BEGIN SELECT RAISE(ABORT,'IMMUTABLE_EXTRACTION_RECORD'); END;
CREATE TRIGGER evidence_spans_published_no_insert BEFORE INSERT ON evidence_spans WHEN EXISTS(SELECT 1 FROM extraction_results WHERE run_id=NEW.run_id) BEGIN SELECT RAISE(ABORT,'IMMUTABLE_EXTRACTION_RECORD'); END;
CREATE TRIGGER evidence_spans_published_no_update BEFORE UPDATE ON evidence_spans WHEN EXISTS(SELECT 1 FROM extraction_results WHERE run_id=OLD.run_id) BEGIN SELECT RAISE(ABORT,'IMMUTABLE_EXTRACTION_RECORD'); END;
CREATE TRIGGER evidence_spans_published_no_delete BEFORE DELETE ON evidence_spans WHEN EXISTS(SELECT 1 FROM extraction_results WHERE run_id=OLD.run_id) BEGIN SELECT RAISE(ABORT,'IMMUTABLE_EXTRACTION_RECORD'); END;
CREATE TRIGGER record_evidence_links_published_no_insert BEFORE INSERT ON record_evidence_links WHEN EXISTS(SELECT 1 FROM extraction_results WHERE run_id=NEW.run_id) BEGIN SELECT RAISE(ABORT,'IMMUTABLE_EXTRACTION_RECORD'); END;
CREATE TRIGGER record_evidence_links_published_no_update BEFORE UPDATE ON record_evidence_links WHEN EXISTS(SELECT 1 FROM extraction_results WHERE run_id=OLD.run_id) BEGIN SELECT RAISE(ABORT,'IMMUTABLE_EXTRACTION_RECORD'); END;
CREATE TRIGGER record_evidence_links_published_no_delete BEFORE DELETE ON record_evidence_links WHEN EXISTS(SELECT 1 FROM extraction_results WHERE run_id=OLD.run_id) BEGIN SELECT RAISE(ABORT,'IMMUTABLE_EXTRACTION_RECORD'); END;
CREATE TRIGGER extraction_unit_outputs_published_no_insert BEFORE INSERT ON extraction_unit_outputs WHEN EXISTS(SELECT 1 FROM extraction_results WHERE run_id=NEW.run_id) BEGIN SELECT RAISE(ABORT,'IMMUTABLE_EXTRACTION_RECORD'); END;
CREATE TRIGGER extraction_unit_outputs_published_no_update BEFORE UPDATE ON extraction_unit_outputs WHEN EXISTS(SELECT 1 FROM extraction_results WHERE run_id=OLD.run_id) BEGIN SELECT RAISE(ABORT,'IMMUTABLE_EXTRACTION_RECORD'); END;
CREATE TRIGGER extraction_unit_outputs_published_no_delete BEFORE DELETE ON extraction_unit_outputs WHEN EXISTS(SELECT 1 FROM extraction_results WHERE run_id=OLD.run_id) BEGIN SELECT RAISE(ABORT,'IMMUTABLE_EXTRACTION_RECORD'); END;
