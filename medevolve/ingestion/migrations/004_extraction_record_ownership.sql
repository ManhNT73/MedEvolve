-- Guard both sides of a move: an unpublished row cannot be moved into a committed run.
DROP TRIGGER mentions_published_no_update;
CREATE TRIGGER mentions_published_no_update BEFORE UPDATE ON mentions WHEN EXISTS(SELECT 1 FROM extraction_results WHERE run_id IN (OLD.run_id,NEW.run_id)) BEGIN SELECT RAISE(ABORT,'IMMUTABLE_EXTRACTION_RECORD'); END;
DROP TRIGGER mention_links_published_no_update;
CREATE TRIGGER mention_links_published_no_update BEFORE UPDATE ON mention_links WHEN EXISTS(SELECT 1 FROM extraction_results WHERE run_id IN (OLD.run_id,NEW.run_id)) BEGIN SELECT RAISE(ABORT,'IMMUTABLE_EXTRACTION_RECORD'); END;
DROP TRIGGER description_candidates_published_no_update;
CREATE TRIGGER description_candidates_published_no_update BEFORE UPDATE ON description_candidates WHEN EXISTS(SELECT 1 FROM extraction_results WHERE run_id IN (OLD.run_id,NEW.run_id)) BEGIN SELECT RAISE(ABORT,'IMMUTABLE_EXTRACTION_RECORD'); END;
DROP TRIGGER claim_candidates_published_no_update;
CREATE TRIGGER claim_candidates_published_no_update BEFORE UPDATE ON claim_candidates WHEN EXISTS(SELECT 1 FROM extraction_results WHERE run_id IN (OLD.run_id,NEW.run_id)) BEGIN SELECT RAISE(ABORT,'IMMUTABLE_EXTRACTION_RECORD'); END;
DROP TRIGGER evidence_spans_published_no_update;
CREATE TRIGGER evidence_spans_published_no_update BEFORE UPDATE ON evidence_spans WHEN EXISTS(SELECT 1 FROM extraction_results WHERE run_id IN (OLD.run_id,NEW.run_id)) BEGIN SELECT RAISE(ABORT,'IMMUTABLE_EXTRACTION_RECORD'); END;
DROP TRIGGER record_evidence_links_published_no_update;
CREATE TRIGGER record_evidence_links_published_no_update BEFORE UPDATE ON record_evidence_links WHEN EXISTS(SELECT 1 FROM extraction_results WHERE run_id IN (OLD.run_id,NEW.run_id)) BEGIN SELECT RAISE(ABORT,'IMMUTABLE_EXTRACTION_RECORD'); END;
DROP TRIGGER extraction_unit_outputs_published_no_update;
CREATE TRIGGER extraction_unit_outputs_published_no_update BEFORE UPDATE ON extraction_unit_outputs WHEN EXISTS(SELECT 1 FROM extraction_results WHERE run_id IN (OLD.run_id,NEW.run_id)) BEGIN SELECT RAISE(ABORT,'IMMUTABLE_EXTRACTION_RECORD'); END;
