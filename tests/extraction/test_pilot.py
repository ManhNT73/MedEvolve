import json
from pathlib import Path

import pytest

from medevolve.extraction.errors import ExtractionError
from medevolve.extraction.pilot import prepare, run_pilot, pilot_report
from medevolve.extraction.config import load_profile
from .test_adaptive import AdaptiveDouble


def test_pilot_preparation_is_offline_pinned_and_repeatable(lab,tmp_path):
    _,pipeline,_,_ = lab
    manifest = json.loads(Path('evaluation/extraction/dataset_manifest.json').read_text(encoding='utf-8'))
    manifest['documents'] = [d for d in manifest['documents'] if d['kind']=='synthetic']
    path,output = tmp_path/'manifest.json',tmp_path/'dataset.json'
    path.write_text(json.dumps(manifest),encoding='utf-8')
    profile = load_profile()
    first = prepare(pipeline.experiment,profile,path,output)
    dataset = json.loads(output.read_text(encoding='utf-8'))
    assert first['model_called'] is False
    assert len(dataset['documents']) == 2
    assert all(d['document_version_id'] and d['input_manifest_hash'] and d['chunks'] for d in dataset['documents'])
    count = pipeline.state.one('SELECT COUNT(*) AS n FROM document_versions')['n']
    prepare(pipeline.experiment,profile,path,output)
    assert pipeline.state.one('SELECT COUNT(*) AS n FROM document_versions')['n'] == count
    assert not pipeline.state.rows('SELECT * FROM extraction_attempts')
    from medevolve.extraction.repository import ExtractionRepository
    from medevolve.extraction.intake import verify_input
    from medevolve.extraction.context import prepare_table,check_table_rows
    from medevolve.extraction.models import ExtractionUnit
    from medevolve.extraction.gates import UnitRecords
    table_doc = next(d for d in dataset['documents'] if d['id']=='zh-table')
    repository = ExtractionRepository(pipeline.state,pipeline.artifacts)
    run = repository.enqueue_version(table_doc['document_version_id'],profile,variant='EXT-FULL')
    event = json.loads(pipeline.state.one('SELECT payload FROM document_versions WHERE document_version_id=?',(table_doc['document_version_id'],))['payload'])
    verified = verify_input(pipeline.state,pipeline.artifacts,event,profile)
    unit = next(ExtractionUnit.model_validate_json(r['payload']) for r in repository.units(run['run_id']) if 'TABLE' in json.loads(r['payload'])['obligations'])
    mapped,table = prepare_table(verified,unit)
    assert len(table['required_relations']) == 2
    empty = UnitRecords(mentions=[],mention_links=[],descriptions=[],claims=[],evidence_spans=[])
    with pytest.raises(ExtractionError,match='SEMANTIC_COVERAGE_UNRESOLVED'):
        check_table_rows(verified,mapped,empty)
    check_table_rows(verified,mapped,empty,require_relations=False)


def test_pilot_double_never_counts_as_real_model_or_expert_quality(lab,tmp_path):
    _,pipeline,_,_ = lab
    manifest = json.loads(Path('evaluation/extraction/dataset_manifest.json').read_text(encoding='utf-8'))
    manifest['documents'] = [d for d in manifest['documents'] if d['id']=='zh-text']
    path,dataset,report_path = tmp_path/'manifest.json',tmp_path/'dataset.json',tmp_path/'report.json'
    path.write_text(json.dumps(manifest),encoding='utf-8')
    from dataclasses import replace
    profile = load_profile()
    profile = replace(profile,config=profile.config.model_copy(update={'backend':profile.config.backend.model_copy(update={'provider':'synthetic-stub','model_id':'no-model-called','revision':'fixture-v1'})}))
    prepare(pipeline.experiment,profile,path,dataset)
    provider = AdaptiveDouble(profile)
    report = run_pilot(pipeline.experiment,profile,dataset,report_path,backend=provider.backend)
    assert len(report['runs']) == 3
    assert report['all_runs_completed']
    assert not report['real_model_observed']
    assert not report['quality_release_accepted']
    assert all(r['synthetic_checks']['recall'] == 0 for r in report['runs'])
    summary = pilot_report(pipeline.experiment,dataset,execution_reports=[report_path])
    assert summary['expected_cases'] == summary['completed_cases'] == 3
    assert not summary['quality_release_accepted']
    assert not any(c['real_model_observed'] for c in summary['cases'])
    calls = len(provider.posts)
    run_pilot(pipeline.experiment,profile,dataset,report_path,backend=provider.backend)
    assert len(provider.posts) == calls
    pinned = json.loads(dataset.read_text(encoding='utf-8'))
    pinned['profile_hash'] = '0'*64
    dataset.write_text(json.dumps(pinned),encoding='utf-8')
    with pytest.raises(ExtractionError,match='PILOT_PROFILE_OR_DATABASE_CHANGED'):
        run_pilot(pipeline.experiment,profile,dataset,report_path,backend=provider.backend)


def test_pilot_cli_prepare_and_report_accept_string_paths(lab,tmp_path,capsys):
    import yaml
    from medevolve.extraction.pilot import main
    _,pipeline,_,_ = lab
    config,manifest,dataset,report = [tmp_path/name for name in ('experiment.yaml','manifest.json','dataset.json','report.json')]
    config.write_text(yaml.safe_dump(pipeline.experiment.model_dump()),encoding='utf-8')
    template = json.loads(Path('evaluation/extraction/dataset_manifest.json').read_text(encoding='utf-8'))
    template['documents'] = [d for d in template['documents'] if d['kind']=='synthetic']
    manifest.write_text(json.dumps(template),encoding='utf-8')
    assert main(['--config',str(config),'prepare','--manifest',str(manifest),'--output',str(dataset)]) == 0
    assert json.loads(capsys.readouterr().out)['model_called'] is False
    assert main(['--config',str(config),'report','--dataset',str(dataset),'--output',str(report)]) == 0
    assert json.loads(capsys.readouterr().out)['observed_cases'] == 0
    assert not pipeline.state.rows('SELECT * FROM extraction_attempts')
