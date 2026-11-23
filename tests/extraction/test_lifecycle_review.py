import json

import pytest

from medevolve.extraction.context import context_options, expand_context
from medevolve.extraction.errors import ExtractionError
from medevolve.extraction.intake import verify_input
from medevolve.extraction.models import ExtractionUnit
from medevolve.extraction.review import ReviewDecision, decide, task_view
from medevolve.extraction.runtime import BaselineRuntime
from medevolve.ingestion.models import DocumentRevisionEvent, DocumentSourceRemoved, utcnow
from .provider_double import ProviderDouble, prose_input


def test_lifecycle_receipt_is_idempotent_and_does_not_ack_downstream(lab, monkeypatch):
    pipeline, repository, profile, run = prose_input(lab, monkeypatch)
    event = json.loads(run['input_snapshot'])['event']
    document = pipeline.state.one('SELECT document_id FROM document_versions WHERE document_version_id=?', (event['document_version_id'],))['document_id']
    revision = DocumentRevisionEvent(event_type='document.current_version.changed', event_id='evt-revert', source_id=event['source_id'], document_id=document, previous_document_version_id=event['document_version_id'], document_version_id=event['document_version_id'], change_reason='SOURCE_REVERT')
    removed = DocumentSourceRemoved(event_id='evt-removed', source_id=event['source_id'], document_id=document, document_version_id=event['document_version_id'], observation_ids=['observation'], observed_at=utcnow())
    invalid = revision.model_copy(update={'event_id':'evt-bad-previous','previous_document_version_id':'foreign-version'})
    for item in (revision, removed, invalid):
        pipeline.state.event(item.event_type, document, item.model_dump(), event_id=item.event_id)
    before = pipeline.state.one('SELECT COUNT(*) AS n FROM extraction_runs')['n']
    report = repository.consume_lifecycle_once(profile, variant='EXT-B1-DIRECT')
    assert set(report['processed_event_ids']) == {revision.event_id,removed.event_id}
    assert pipeline.state.one('SELECT COUNT(*) AS n FROM extraction_runs')['n'] == before
    assert repository.consume_lifecycle_once(profile)['processed_event_ids'] == []
    assert pipeline.state.one("SELECT status FROM extraction_inbox WHERE event_id=?", (invalid.event_id,))['status'] == 'REJECTED'
    assert all(r['delivery_status'] != 'ACKED' for r in pipeline.state.rows('SELECT delivery_status FROM outbox_events WHERE event_id IN (?,?)', (revision.event_id,removed.event_id)))
    assert not pipeline.state.rows('SELECT * FROM extraction_results')


@pytest.mark.parametrize('decision,status', [('REJECT','FAILED'),('REQUEST_UPSTREAM_FIX','BLOCKED_UPSTREAM')])
def test_review_rejection_and_upstream_requests_are_durable(lab, monkeypatch, decision, status):
    pipeline, repository, profile, run = prose_input(lab, monkeypatch)
    provider = ProviderDouble(profile,mode='unsupported')
    assert BaselineRuntime(repository,profile,provider.backend).run(run['run_id'])['status'] == 'REVIEW_REQUIRED'
    task_id = pipeline.state.one('SELECT task_id FROM extraction_review_tasks WHERE run_id=?',(run['run_id'],))['task_id']
    task = task_view(repository,task_id,profile)
    original_deadline = repository.run(run['run_id'])['deadline']
    body = ReviewDecision(expected_revision=task['revision'],reviewed_artifact_hash=task['reviewed_artifact_hash'],decision=decision,reason='Operator checked captured source')
    decide(repository,task_id,body)
    assert repository.run(run['run_id'])['status'] == status
    assert repository.run(run['run_id'])['deadline'] == original_deadline
    assert not pipeline.state.rows('SELECT * FROM extraction_results')
    assert pipeline.state.one('SELECT COUNT(*) AS n FROM extraction_review_decisions')['n'] == 1
    with pytest.raises(ExtractionError,match='REVIEW_REVISION_CONFLICT'):
        decide(repository,task_id,body)
    if decision == 'REJECT':
        assert pipeline.state.one("SELECT event_id FROM outbox_events WHERE event_type='extraction.failed'")
    else:
        assert pipeline.state.one('SELECT task_id FROM acquisition_review_tasks')


def test_context_cannot_cross_document_or_section(lab, monkeypatch):
    _, repository, profile, run = prose_input(lab,monkeypatch)
    verified = verify_input(repository.state,repository.artifacts,json.loads(run['input_snapshot'])['event'],profile)
    unit = next(ExtractionUnit.model_validate_json(r['payload']) for r in repository.units(run['run_id']) if any(s['role']=='PRIMARY' and '😀' in json.loads(r['payload'])['text'] for s in json.loads(r['payload'])['segments']))
    options = context_options(verified,unit)
    with pytest.raises(ExtractionError,match='CONTEXT_SCOPE_DENIED'):
        expand_context(verified,unit,'PREVIOUS_PARAGRAPH',['foreign-block'])
    if options['HEADING']:
        expanded = expand_context(verified,unit,'HEADING',options['HEADING'])
        assert expanded.document_version_id == unit.document_version_id
        assert any(s.role == 'CONTEXT' for s in expanded.segments)


def test_input_review_can_request_upstream_fix_without_a_unit(lab,monkeypatch):
    pipeline,repository,profile,base = prose_input(lab,monkeypatch)
    source = pipeline.source(json.loads(base['input_snapshot'])['event']['source_id'])
    source.policy.allow_provider = False
    pipeline.register(source)
    run = repository.enqueue_version(base['document_version_id'],profile,variant='EXT-FULL')
    task_id = pipeline.state.one('SELECT task_id FROM extraction_review_tasks WHERE run_id=?',(run['run_id'],))['task_id']
    task = task_view(repository,task_id,profile)
    assert not task.get('unit_id')
    decision = ReviewDecision(expected_revision=task['revision'],reviewed_artifact_hash=task['reviewed_artifact_hash'],decision='REQUEST_UPSTREAM_FIX',reason='Request source policy review')
    assert decide(repository,task_id,decision)['status'] == 'RESOLVED'
    assert repository.run(run['run_id'])['status'] == 'BLOCKED_UPSTREAM'
    assert not pipeline.state.rows('SELECT * FROM extraction_attempts')
