import json
from pathlib import Path

import yaml

from .models import Experiment, Source, SourceAdapter, canonical, digest
from .network import AcquisitionError


def load_experiment(path):
    value = Experiment.model_validate(yaml.safe_load(Path(path).read_text(encoding="utf-8")))
    for key in ("state_db", "artifact_root", "registry", "adapter_dir", "gold_dir", "report_dir"):
        setattr(value, key, str(Path(getattr(value, key)).resolve()))
    return value


def load_sources(path):
    value = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    sources = [Source.model_validate(s) for s in value["sources"]]
    if len({s.source_id for s in sources}) != len(sources):
        raise ValueError("Duplicate source IDs")
    return sources


def initialize(pipeline, sources):
    """Install operator-reviewed releases into a fresh DB; never replace active adapters.

    Release metadata is trusted deployment input, separate from agent proposals.
    Agent repairs still require protected local fixtures and Pipeline.activate().
    """
    installed = []
    for source in sources:
        pipeline.register(source)
        if not source.policy.enabled:
            continue
        if not (source.policy.approved and source.policy.allow_store and source.policy.license_policy):
            raise AcquisitionError("SOURCE_ONBOARDING_REQUIRED")
        folder = Path(pipeline.experiment.adapter_dir)
        paths = sorted(folder.glob(source.source_id + "*.yaml"))
        if not paths:
            raise AcquisitionError("SOURCE_ADAPTER_REQUIRED")
        for path in paths:
            adapter = SourceAdapter.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
            release_path = path.with_suffix(".release.json")
            if not release_path.is_file():
                raise AcquisitionError("REVIEWED_RELEASE_REQUIRED")
            release = json.loads(release_path.read_text(encoding="utf-8"))
            outcomes = release.get("outcomes", [])
            if not (adapter.source_id == source.source_id and adapter.quality_profile_approved
                    and release.get("source_id") == source.source_id
                    and release.get("template_id") == adapter.template_id
                    and release.get("candidate_hash") == digest(adapter.model_dump())
                    and release.get("passed") is True and release.get("annotator")
                    and release.get("fixture_hash") and outcomes
                    and all(o.get("passed") is True and o.get("checks")
                            and all(v is True for v in o["checks"].values()) for o in outcomes)):
                raise AcquisitionError("REVIEWED_RELEASE_MISMATCH")
            active = pipeline.state.one("SELECT adapter_id FROM source_adapter_versions WHERE source_id=? AND status='ACTIVE' AND json_extract(config,'$.template_id')=?", (source.source_id, adapter.template_id))
            if active:
                installed.append(active["adapter_id"])
                continue
            evidence = pipeline.artifacts.json(release)
            with pipeline.state.transaction():
                adapter_id = pipeline.propose(source.source_id, adapter)
                pipeline.state.db.execute("UPDATE source_adapter_versions SET status='ACTIVE' WHERE adapter_id=?", (adapter_id,))
                pipeline.state.db.execute("UPDATE sources SET active_adapter_id=COALESCE(active_adapter_id,?) WHERE source_id=?", (adapter_id, source.source_id))
                memory = {"adapter_id": adapter_id, "release_uri": evidence, "source_policy_hash": digest(source.policy.model_dump())}
                pipeline.state.db.execute("INSERT OR REPLACE INTO source_memory VALUES(?,?,?,?)", (source.source_id, adapter.template_id, digest(adapter.model_dump()), canonical(memory).decode()))
                pipeline.state.audit("operator", "REVIEWED_RELEASE_INSTALLED", source.source_id, details=memory)
            installed.append(adapter_id)
    return {"initialized_adapters": installed}
