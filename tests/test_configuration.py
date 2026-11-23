import json
from functools import partial
from pathlib import Path

import pytest
import yaml

from medevolve.ingestion import cli
from medevolve.ingestion.config import initialize
from medevolve.ingestion.models import Limits, SourceAdapter, SourcePolicy, digest
from medevolve.ingestion.network import AcquisitionError
from medevolve.ingestion.runtime import Pipeline
from medevolve.ingestion.storage import ArtifactStore, State


@pytest.fixture
def deployment(lab, tmp_path):
    env, reviewed, source, adapter = lab
    config = reviewed.experiment.model_copy(deep=True)
    config.state_db = str(tmp_path / "fresh.sqlite")
    config.artifact_root = str(tmp_path / "fresh-artifacts")
    config.gold_dir = str(tmp_path / "absent-gold")
    config.adapter_dir = str(tmp_path / "adapters")
    config.registry = str(tmp_path / "sources.yaml")
    folder = Path(config.adapter_dir)
    folder.mkdir()
    adapter_path = folder / (source.source_id + ".yaml")
    adapter_path.write_text(yaml.safe_dump(adapter.model_dump()), encoding="utf-8")
    report = reviewed.state.one("SELECT payload FROM adapter_test_reports WHERE passed=1")
    release = json.loads(report["payload"]) | {"source_id": source.source_id, "template_id": adapter.template_id}
    release_path = adapter_path.with_suffix(".release.json")
    release_path.write_text(json.dumps(release), encoding="utf-8")
    Path(config.registry).write_text(yaml.safe_dump({"sources": [source.model_dump()]}), encoding="utf-8")
    config_path = tmp_path / "experiment.yaml"
    config_path.write_text(yaml.safe_dump(config.model_dump()), encoding="utf-8")
    state = State(config.state_db)
    pipeline = Pipeline(state, ArtifactStore(config.artifact_root), config, fetcher_factory=env.fetcher_factory)
    try:
        yield pipeline, source, adapter_path, release_path, config_path, env
    finally:
        state.close()


def test_reviewed_release_bootstraps_without_build_database_or_snapshots(deployment):
    pipeline, source, _, _, _, _ = deployment
    first = initialize(pipeline, [source])
    assert initialize(pipeline, [source]) == first
    assert pipeline.state.one("SELECT COUNT(*) AS n FROM source_adapter_versions")["n"] == 1
    assert not Path(pipeline.experiment.gold_dir).exists()
    run = pipeline.create_run(source.source_id)
    assert pipeline.baseline(run)["status"] == "COMPLETED_SCOPE"


@pytest.mark.parametrize("change", ["missing", "hash", "failed", "unapproved"])
def test_init_rejects_missing_or_modified_release(deployment, change):
    pipeline, source, adapter_path, release_path, _, _ = deployment
    if change == "missing":
        release_path.unlink()
    elif change == "unapproved":
        adapter = yaml.safe_load(adapter_path.read_text(encoding="utf-8"))
        adapter["quality_profile_approved"] = False
        adapter_path.write_text(yaml.safe_dump(adapter), encoding="utf-8")
    else:
        release = json.loads(release_path.read_text(encoding="utf-8"))
        if change == "hash":
            release["candidate_hash"] = digest("different adapter")
        else:
            release["outcomes"][0]["checks"]["tables"] = False
        release_path.write_text(json.dumps(release), encoding="utf-8")
    with pytest.raises(AcquisitionError, match="REVIEWED_RELEASE"):
        initialize(pipeline, [source])
    assert not pipeline.state.rows("SELECT * FROM source_adapter_versions WHERE status='ACTIVE'")


def test_cli_fresh_init_run_verify_and_export(deployment, monkeypatch, capsys, tmp_path):
    pipeline, source, _, _, config_path, env = deployment
    monkeypatch.setattr(cli, "Pipeline", partial(Pipeline, fetcher_factory=env.fetcher_factory))
    prefix = ["--config", str(config_path)]
    cli.main(prefix + ["init", "--all"])
    capsys.readouterr()
    cli.main(prefix + ["run", "--source", source.source_id, "--mode", "bootstrap"])
    run = json.loads(capsys.readouterr().out)
    assert run["status"] == "COMPLETED_SCOPE"
    cli.main(prefix + ["verify", run["run_id"]])
    assert json.loads(capsys.readouterr().out)["documents"] == 1
    cli.main(prefix + ["export", run["run_id"], "--output", str(tmp_path / "export")])
    assert json.loads(capsys.readouterr().out)["status"] == "COMPLETED_SCOPE"
    assert pipeline.state.one("SELECT COUNT(*) AS n FROM consumer_receipts")["n"] == 0


def test_cli_returns_failure_for_uninitialized_source(deployment, capsys):
    _, source, _, _, config_path, _ = deployment
    with pytest.raises(SystemExit) as result:
        cli.main(["--config", str(config_path), "run", "--source", source.source_id])
    assert result.value.code == 1
    assert "SOURCE_ONBOARDING_REQUIRED" in capsys.readouterr().out


@pytest.mark.parametrize("model", [SourceAdapter(source_id="test"), SourcePolicy(allowed_hosts=["example.org"]), Limits()])
def test_contract_hash_survives_json_round_trip(model):
    assert digest(model.model_dump()) == digest(type(model).model_validate_json(model.model_dump_json()).model_dump())
