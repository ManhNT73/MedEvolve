"""Small, explicit pilot runner. Preparation is offline; run makes paid calls."""
import argparse
import json
import time
from datetime import datetime
from pathlib import Path

from medevolve.ingestion.config import load_experiment
from medevolve.ingestion.models import Source, SourceAdapter, canonical, digest, uid, utcnow
from medevolve.ingestion.network import AcquisitionError
from medevolve.ingestion.runtime import Pipeline
from medevolve.ingestion.storage import ArtifactStore, State, atomic_json
from .adaptive import AdaptiveRuntime
from .backends.openrouter import OpenRouterBackend
from .config import load_profile
from .errors import ExtractionError
from .intake import verify_input
from .repository import ExtractionRepository, VARIANTS
from .reporting import replay, verify_result
from .runtime import BaselineRuntime


def import_synthetic(pipeline, item):
    """Import repository-authored HTML through M1 parsing/locator/commit gates.

    The fetch row explicitly identifies a LOCAL_SYNTHETIC_IMPORT. No HTTP request,
    adapter activation, real-source gold, or acquisition completion is fabricated.
    """
    raw = Path(item["fixture"]).read_bytes()
    source_id = "module2-pilot-synthetic-zh"
    source = Source(source_id=source_id, name="Module 2 repository-authored synthetic ZH", base_url="https://synthetic.medevolve.invalid/", language="zh", policy={"allowed_hosts":["synthetic.medevolve.invalid"],"allowed_paths":["/"],"approved":True,"enabled":True,"allow_store":True,"allow_provider":True,"license_policy":"Repository-authored synthetic test data; not medical guidance"})
    pipeline.register(source)
    adapter = SourceAdapter(source_id=source_id, template_id="synthetic-article", version="module2-pilot-v1", quality_profile_approved=True, min_body_chars=30, fallback_extractor=False)
    url = source.base_url + item["id"] + ".html"
    existing = pipeline.state.one("SELECT v.payload FROM documents d JOIN document_versions v ON v.document_version_id=d.current_version_id WHERE d.source_id=? AND d.canonical_url=?", (source_id,url))
    if existing:
        event = json.loads(existing["payload"])
        manifest = pipeline.artifacts.load(event["acquisition_manifest_uri"])
        from medevolve.ingestion.parsing import parser_version
        if manifest["raw_hash"] == digest(raw) and event["parser_version"] == parser_version(adapter):
            return event
        raise ExtractionError("PILOT_SYNTHETIC_INPUT_CHANGED")
    run_id = pipeline.create_run(source_id, mode="refresh")
    raw_uri, now, fetch_id = pipeline.artifacts.put(raw), utcnow(), uid("fetch")
    fetch = {"fetch_id":fetch_id,"source_id":source_id,"run_id":run_id,"requested_url":url,"final_url":url,"representation_key":digest(["local-synthetic",url,digest(raw)]),"fetched_at":now,"status":200,"headers":canonical({"content-type":"text/html; charset=utf-8","x-medevolve-origin":"local-synthetic-file"}).decode(),"redirect_chain":"[]","raw_uri":raw_uri,"raw_hash":digest(raw),"mime":"text/html","result_code":"LOCAL_SYNTHETIC_IMPORT","attempt_no":1}
    pipeline.state.db.execute("INSERT INTO source_fetches("+','.join(fetch)+") VALUES("+','.join('?' for _ in fetch)+")", tuple(fetch.values()))
    outcome = pipeline.process_fetch(run_id,fetch,adapter)
    pipeline.finish(run_id, "COMPLETED_SCOPE" if outcome == "VERSION_CREATED" else "REVIEW_REQUIRED", {"origin":"LOCAL_SYNTHETIC_IMPORT","outcome":outcome,"model_called":False,"network_called":False})
    if outcome != "VERSION_CREATED":
        raise ExtractionError("PILOT_SYNTHETIC_INPUT_REJECTED", details={"outcome":outcome})
    return json.loads(pipeline.state.one("SELECT v.payload FROM documents d JOIN document_versions v ON v.document_version_id=d.current_version_id WHERE d.source_id=? AND d.canonical_url=?", (source_id,url))["payload"])


def prepare(config, profile, manifest_path, output):
    output = Path(output)
    manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    if manifest["pilot_cost_cap_usd"] < profile.config.limits.pilot_cost_cap_usd or manifest["variants"] != list(VARIANTS):
        raise ExtractionError("PILOT_MANIFEST_INVALID")
    state = State(config.state_db)
    artifacts = ArtifactStore(config.artifact_root)
    pipeline = Pipeline(state,artifacts,config)
    try:
        documents = []
        for item in manifest["documents"]:
            if item["kind"] == "synthetic":
                event = import_synthetic(pipeline,item)
            else:
                row = state.one("SELECT payload FROM document_versions WHERE document_version_id=?", (item["document_version_id"],))
                if not row:
                    raise ExtractionError("DOCUMENT_VERSION_NOT_FOUND")
                event = json.loads(row["payload"])
            verified = verify_input(state,artifacts,event,profile)
            if item.get("input_manifest_hash",verified.manifest_hash) != verified.manifest_hash or item.get("chunk_manifest_hash",verified.chunk_manifest_hash) != verified.chunk_manifest_hash:
                raise ExtractionError("PILOT_INPUT_HASH_CHANGED")
            documents.append({**item,"document_version_id":event["document_version_id"],"input_manifest_hash":verified.manifest_hash,"chunk_manifest_hash":verified.chunk_manifest_hash,"chunks":len(verified.chunks)})
        result = {**manifest,"status":"PREPARED_NOT_RUN","prepared_at":utcnow(),"profile_hash":profile.profile_hash,"profile_snapshot":profile.snapshot,"state_db":config.state_db,"documents":documents,"model_called":False}
        atomic_json(output,result)
        return {"prepared_dataset":str(output),"documents":len(documents),"profile_hash":profile.profile_hash,"model_called":False}
    finally:
        state.close()


def synthetic_checks(result, expected):
    mentions = {m.mention_id:m for m in result.mentions}
    actual = [(mentions[c.subject_mention_id].surface, c, mentions[c.object_mention_id].surface) for c in result.claims]
    matches = 0
    used = set()
    for target in expected["claims"]:
        for index,(subject,claim,obj) in enumerate(actual):
            if index in used or subject != target["subject"] or obj != target["object"] or claim.predicate != target["predicate"]:
                continue
            if any(getattr(claim,k) != target[k] for k in ("polarity","modality") if k in target):
                continue
            if any(not any(q.type == kind and target[key] in q.surface for q in claim.qualifiers) for key,kind in (("population","POPULATION"),("age","AGE")) if key in target):
                continue
            matches += 1
            used.add(index)
            break
    total = len(expected["claims"])
    precision = matches/len(actual) if actual else 0.0
    recall = matches/total if total else 1.0
    forbidden = sum([subject,obj] in expected.get("forbidden_pairs",[]) for subject,_,obj in actual)
    return {"scope":"author-provided synthetic expectations; not expert gold", "matched":matches,"expected":total,"predicted":len(actual),"precision":precision,"recall":recall,"f1":2*precision*recall/(precision+recall) if precision+recall else 0.0,"forbidden_pairs":forbidden}


def run_pilot(config, profile, dataset_path, output, *, backend=None, selected_variants=VARIANTS):
    output = Path(output)
    dataset = json.loads(Path(dataset_path).read_text(encoding="utf-8"))
    if dataset["profile_hash"] != profile.profile_hash or dataset["state_db"] != config.state_db:
        raise ExtractionError("PILOT_PROFILE_OR_DATABASE_CHANGED")
    owns_backend = backend is None
    backend = backend or OpenRouterBackend(profile)
    state = State(config.state_db)
    repository = ExtractionRepository(state,ArtifactStore(config.artifact_root))
    report = {"dataset_id":dataset["dataset_id"],"profile_hash":profile.profile_hash,"started_at":utcnow(),"pilot_cost_cap_usd":profile.config.limits.pilot_cost_cap_usd,"pilot_id":profile.config.limits.pilot_id,"runs":[],"limitations":dataset["limitations"],"expert_gold_evaluation":"NOT_AVAILABLE","quality_release_accepted":False}
    try:
        backend.preflight()  # Fail without enqueuing time-limited jobs when key is missing.
        for item in dataset["documents"]:
            row = state.one("SELECT payload FROM document_versions WHERE document_version_id=?", (item["document_version_id"],))
            verified = verify_input(state,repository.artifacts,json.loads(row["payload"]),profile)
            if (verified.manifest_hash,verified.chunk_manifest_hash) != (item["input_manifest_hash"],item["chunk_manifest_hash"]):
                raise ExtractionError("PILOT_INPUT_HASH_CHANGED")
            for variant in selected_variants:
                if variant not in VARIANTS:
                    raise ExtractionError("VARIANT_UNSUPPORTED")
                run = repository.enqueue_version(item["document_version_id"],profile,variant=variant)
                runtime = BaselineRuntime if variant == "EXT-B1-DIRECT" else AdaptiveRuntime
                start = time.monotonic()
                runner = runtime(repository,profile,backend)
                outcome = runner.run(run["run_id"]) if run["status"] in {"PLANNED","RUNNING","RETRY_WAIT","COMPLETED"} else runner.report(run["run_id"])
                summary = {"document_id":item["id"],"language":item["language"],"kind":item["kind"],"variant":variant,"elapsed_seconds":time.monotonic()-start,**outcome}
                if outcome["status"] == "COMPLETED":
                    summary["replay"] = replay(repository,run["run_id"],profile)
                    if item["kind"] == "synthetic":
                        expectations = json.loads(Path(item["expected"]).read_text(encoding="utf-8"))
                        key = item["language"]+'/'+Path(item["fixture"]).name
                        summary["synthetic_checks"] = synthetic_checks(verify_result(repository,run["run_id"],profile),expectations[key])
                summary["gate_errors"] = state.rows("SELECT reason,COUNT(*) AS count FROM extraction_review_tasks WHERE run_id=? GROUP BY reason", (run["run_id"],))
                report["runs"].append(summary)
                report["updated_at"] = utcnow()
                atomic_json(output,report)  # Preserve every completed/reviewed case on interruption.
                if outcome.get("checkpoint",{}).get("stop_reason") in {"BUDGET_EXHAUSTED","MODEL_OUTCOME_UNKNOWN","PROVIDER_USAGE_EXCEEDS_RESERVATION"}:
                    return report
        report["finished_at"] = utcnow()
        report["all_runs_completed"] = all(r["status"] == "COMPLETED" for r in report["runs"])
        report["real_model_observed"] = any(r["real_model_observed"] for r in report["runs"])
        report["adaptive_tool_use_observed"] = any(r["agentic_success"] for r in report["runs"])
        atomic_json(output,report)
        return report
    finally:
        state.close()
        if owns_backend:
            backend.close()


def pilot_report(config, dataset_path, *, execution_reports=()):
    """Read-only cohort report; warm-up charges remain in the global ledger."""
    dataset = json.loads(Path(dataset_path).read_text(encoding='utf-8'))
    timings = {}
    for path in execution_reports:
        if Path(path).is_file():
            for row in json.loads(Path(path).read_text(encoding='utf-8')).get('runs',[]):
                timings[row['run_id']] = row.get('elapsed_seconds')
    state = State(config.state_db,read_only=True)
    artifacts = ArtifactStore(config.artifact_root)
    try:
        cases,groups = [],{}
        with state.transaction():
            ledger = state.one("SELECT * FROM extraction_pilot_budgets WHERE pilot_id=?",(dataset['dataset_id'],))
            total_attempts = state.one("SELECT COUNT(*) AS n FROM extraction_attempts WHERE pilot_id=?",(dataset['dataset_id'],))['n']
            for document in dataset['documents']:
                for variant in dataset['variants']:
                    expected_hash = digest({'profile_hash':dataset['profile_hash'],'variant':variant})
                    rows = state.rows('SELECT * FROM extraction_runs WHERE document_version_id=? AND profile_hash=? ORDER BY generation DESC,created_at DESC',(document['document_version_id'],expected_hash))
                    if not rows:
                        cases.append({'document_id':document['id'],'language':document['language'],'variant':variant,'status':'NOT_RUN'})
                        continue
                    run = rows[0]
                    attempts = state.rows("SELECT * FROM extraction_attempts WHERE run_id=? AND kind NOT IN ('REVIEW','RULE')",(run['run_id'],))
                    roles = {}
                    for attempt in attempts:
                        role = roles.setdefault(attempt['kind'],{'calls':0,'tokens':0,'spent_usd':0.0})
                        role['calls'] += 1
                        role['tokens'] += attempt['accounted_tokens']
                        role['spent_usd'] += attempt['accounted_cost']
                    actual = [artifacts.load(a['response_uri']) for a in attempts if a['response_uri']]
                    real = any(a.get('test_double') is False for a in actual)
                    control = any(a['kind']=='CONTROL' and a['response_uri'] and artifacts.load(a['response_uri']).get('test_double') is False for a in attempts)
                    outputs = state.one('SELECT COUNT(*) AS n FROM claim_candidates WHERE run_id=?',(run['run_id'],))['n']
                    elapsed = timings.get(run['run_id'])
                    if elapsed is None and run['finished_at']:
                        elapsed = (datetime.fromisoformat(run['finished_at'])-datetime.fromisoformat(run['created_at'])).total_seconds()
                    item = {'document_id':document['id'],'language':document['language'],'kind':document['kind'],'variant':variant,'run_id':run['run_id'],'status':run['status'],'elapsed_seconds':elapsed,'budget':json.loads(run['budget']),'usage_by_role':roles,'coverage':state.rows('SELECT disposition,COUNT(*) AS count FROM extraction_units WHERE run_id=? AND is_split_parent=0 GROUP BY disposition',(run['run_id'],)),'gate_errors':state.rows('SELECT reason,COUNT(*) AS count FROM extraction_review_tasks WHERE run_id=? GROUP BY reason',(run['run_id'],)),'published_claims':outputs,'real_model_observed':real,'native_control_observed':control,'agentic_success':run['status']=='COMPLETED' and variant=='EXT-FULL' and control}
                    if run['status']=='COMPLETED' and document['kind']=='synthetic':
                        from .reporting import historical_profile
                        archive = historical_profile(run,None)
                        expected = json.loads(Path(document['expected']).read_text(encoding='utf-8'))[document['language']+'/'+Path(document['fixture']).name]
                        item['synthetic_checks'] = synthetic_checks(verify_result(ExtractionRepository(state,artifacts),run['run_id'],archive),expected)
                    cases.append(item)
                    group = groups.setdefault(document['language']+'/'+variant,{'cases':0,'completed':0,'spent_usd':0.0,'calls':0,'latencies_seconds':[]})
                    group['cases'] += 1
                    group['completed'] += run['status']=='COMPLETED'
                    group['spent_usd'] += item['budget'].get('spent_usd',0)
                    group['calls'] += item['budget'].get('calls',0)
                    if elapsed is not None:
                        group['latencies_seconds'].append(elapsed)
            for group in groups.values():
                values = sorted(group.pop('latencies_seconds'))
                def percentile(q):
                    if not values:
                        return None
                    position = (len(values)-1)*q
                    left = int(position)
                    return values[left]+(values[min(left+1,len(values)-1)]-values[left])*(position-left)
                group.update(latency_samples=len(values),p50_seconds=percentile(.5),p95_seconds=percentile(.95))
        return {'dataset_id':dataset['dataset_id'],'profile_hash':dataset['profile_hash'],'reported_at':utcnow(),'expected_cases':len(dataset['documents'])*len(dataset['variants']),'observed_cases':sum(c['status']!='NOT_RUN' for c in cases),'completed_cases':sum(c['status']=='COMPLETED' for c in cases),'cases':cases,'by_language_variant':groups,'global_pilot_ledger':ledger,'global_model_attempts':total_attempts,'scope':'Exact fixed-input cohort; global ledger includes discovery/other profile runs','expert_gold_evaluation':'NOT_AVAILABLE','quality_release_accepted':False,'limitations':dataset['limitations']}
    finally:
        state.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config',default='configs/experiment.yaml')
    parser.add_argument('--profile',default='configs/extraction/medical-vi-zh-v1.yaml')
    commands = parser.add_subparsers(dest='command',required=True)
    prep = commands.add_parser('prepare',help='Offline: import synthetic HTML and pin all input hashes')
    prep.add_argument('--manifest',default='evaluation/extraction/dataset_manifest.json')
    prep.add_argument('--output',default='data/pilot/module2/dataset.json')
    run = commands.add_parser('run',help='Paid: execute prepared pilot with the shared $1 ledger')
    run.add_argument('--dataset',default='data/pilot/module2/dataset.json')
    run.add_argument('--output',default='data/pilot/module2/report.json')
    run.add_argument('--variant',action='append',choices=VARIANTS,help='Run only this variant (repeatable); default runs all three')
    report = commands.add_parser('report',help='Read-only cohort, coverage, usage and latency summary; no model calls')
    report.add_argument('--dataset',default='data/pilot/module2/dataset.json')
    report.add_argument('--execution-report',action='append',default=[])
    report.add_argument('--output',default='data/pilot/module2/summary.json')
    args = parser.parse_args(argv)
    try:
        config,profile = load_experiment(args.config),load_profile(args.profile)
        if args.command == 'prepare':
            result = prepare(config,profile,args.manifest,args.output)
        elif args.command == 'report':
            result = pilot_report(config,args.dataset,execution_reports=args.execution_report)
            atomic_json(Path(args.output),result)
        else:
            result = run_pilot(config,profile,args.dataset,args.output,selected_variants=tuple(args.variant or VARIANTS))
        print(json.dumps(result,ensure_ascii=True,indent=2))
        return 0 if args.command in {'prepare','report'} or result.get('all_runs_completed') else 2
    except (ExtractionError,AcquisitionError) as exc:
        print(json.dumps({"error":exc.code}))
        return 2
    except (OSError,ValueError,KeyError):
        print(json.dumps({"error":"PILOT_CONFIG_OR_STORAGE_INVALID"}))
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
