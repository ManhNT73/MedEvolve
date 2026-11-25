"""Module 3 probe: how vi/zh mentions align to the English-only NLM MeSH, rule baseline vs LLM agent.

Mentions are operator-chosen terms located in REAL Module 1 texts (first occurrence → code point span and
context window); they are not Module 2 output. Use it to see the cross-lingual behaviour on a tight
request budget, not as an evaluation (no gold).

Usage:
  python scripts/probe_crosslingual.py [--policy configs/alignment_policy.9router.yaml] [--max-requests 10] \
      [--mention "bạch hầu:DISEASE_OR_SYNDROME" ...] [--out out/probe_crosslingual/<policy name>]
  # model = a Claude Code sub-agent answering through files, run in rounds until nothing is pending:
  python scripts/probe_crosslingual.py --policy configs/alignment_policy.subagent.yaml --exchange

The rule baseline (B3) runs first and costs nothing. The agent (B4) shares one request cap across runs of
the same policy (default <out> = out/probe_crosslingual/<policy name>, e.g. .../9router, .../subagent):
API mode: the ledger <out>/llm_requests.json takes a slot before every request; keys are read from .env.
Exchange mode: requests go to <out>/exchange/pending/, answers come from <out>/exchange/answers/; every
answer counts toward the cap. Valid answers are cached in <out>/llm_cache.json, so re-running is free.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from medevolve.alignment import AlignmentService, load_alignment_config  # noqa: E402
from medevolve.alignment.config import AlignmentPolicyConfig  # noqa: E402
from medevolve.alignment.inputs import AlignmentRequest, context_window  # noqa: E402
from medevolve.alignment.service import build_adjudicator, build_chat_client  # noqa: E402
from medevolve.llm import CappedChatClient, ExchangeChatClient, FileResponseCache  # noqa: E402
from medevolve.mesh import kg_mesh_records, load_nlm_xml, nlm_release_names  # noqa: E402
from medevolve.persistence.memory import InMemoryAlignmentRepository, InMemoryKGSnapshot, InMemoryOutbox  # noqa: E402

DEFAULT_MENTIONS = [  # all occur in the YouMed pilot pages
    "bạch hầu:DISEASE_OR_SYNDROME",
    "tắc ruột:DISEASE_OR_SYNDROME",
    "hắc lào:DISEASE_OR_SYNDROME",
    "chứng khó đọc:DISEASE_OR_SYNDROME",
]


def load_dotenv(path: Path) -> None:
    """Minimal .env reader: sets variables that are not already set. Values are never printed."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip("'\""))


def real_texts(config_path: Path) -> list[tuple[str, str, str]]:
    """(document_version_id, language, normalized text) of every Module 1 version, verified like Module 2 does."""
    from medevolve.extraction.config import load_profile
    from medevolve.extraction.intake import verify_input
    from medevolve.ingestion.config import load_experiment
    from medevolve.ingestion.storage import ArtifactStore, State

    config, profile = load_experiment(config_path), load_profile()
    state, artifacts = State(config.state_db, read_only=True), ArtifactStore(config.artifact_root)
    try:
        out = []
        for row in state.db.execute("SELECT payload FROM document_versions ORDER BY created_at"):
            verified = verify_input(state, artifacts, json.loads(row["payload"]), profile, require_provider=False)
            out.append((verified.event.document_version_id, verified.event.language, verified.parsed.text))
        return out
    finally:
        state.db.close()


def build_requests(specs: list[str], texts, max_chars: int) -> list[AlignmentRequest]:
    requests = []
    for i, spec in enumerate(specs, 1):
        surface, _, entity_type = spec.rpartition(":")
        hit = next(((dv, lang, t, t.find(surface)) for dv, lang, t in texts if surface in t), None)
        if hit is None:
            raise SystemExit(f"'{surface}' does not occur in any acquired text")
        dv, lang, text, start = hit
        window, offset = context_window(text, start, start + len(surface), max_chars)
        requests.append(AlignmentRequest(
            extraction_run_id="probe_crosslingual", document_version_id=dv, mention_id=f"probe_m{i}",
            surface=surface, entity_type=entity_type, language=lang, context=window,
            context_mention_start=offset, context_source="DOCUMENT_TEXT",
        ))
    return requests


def show(label: str, results, mesh, records) -> None:
    steps = {r.result.mention_id: r.steps for r in records}
    print(f"--- {label}")
    for r in results:
        target = mesh.get(r.selected_target_uri) if r.selected_target_uri else None
        print(f"  {r.mention_id} {r.mapping_type.value:<9} {r.selected_target_uri or '-':<14} "
              f"{(target.preferred_label if target else ''):<28} {r.alignment_status.value:<10} "
              f"review={'Y' if r.requires_review else 'N'} {','.join(r.reason_codes)}")
        for s in steps.get(r.mention_id, []):
            extra = f" queries={s.queries}" if s.queries else ""
            print(f"      step {s.step_no} {s.action}{' (cached)' if s.cached else ''}{extra}"
                  f"{' error=' + s.error_code if s.error_code else ''}")
        if not steps.get(r.mention_id):
            for c in r.candidates[:3]:
                print(f"      cand {c.target_uri} {c.label or ''} [{c.semantic_relation.value}] via {c.method}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", type=Path, default=Path("configs/experiment.yaml"))
    parser.add_argument("--mesh-desc-xml", type=Path, default=Path("data/mesh/desc2026.xml"))
    parser.add_argument("--mesh-supp-xml", type=Path, help="add Supplementary Concept Records (e.g. data/mesh/supp2026.xml)")
    parser.add_argument("--policy", type=Path, default=ROOT / "configs" / "alignment_policy.9router.yaml")
    parser.add_argument("--exchange", action="store_true",
                        help="the model answers through files (e.g. a Claude Code sub-agent) instead of an API")
    parser.add_argument("--mention", action="append", help="'surface:ENTITY_TYPE' (default: 4 YouMed terms)")
    parser.add_argument("--max-requests", type=int, default=10, help="total cap across runs (ledger in --out)")
    parser.add_argument("--out", type=Path, help="default: out/probe_crosslingual/<policy name>")
    args = parser.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    load_dotenv(ROOT / ".env")
    args.out = args.out or Path("out/probe_crosslingual") / args.policy.stem.removeprefix("alignment_policy.")

    mesh_id, release = nlm_release_names(args.mesh_desc_xml, args.mesh_supp_xml)
    mesh = load_nlm_xml(args.mesh_desc_xml, args.mesh_supp_xml, mesh_snapshot_id=mesh_id, release_identifier=release)
    kg = InMemoryKGSnapshot({"revision": 1, "mesh_snapshot_id": mesh.snapshot_id, "mesh_records": kg_mesh_records(mesh)})
    policy = load_alignment_config(args.policy)
    requests = build_requests(args.mention or DEFAULT_MENTIONS, real_texts(args.config),
                              policy.adjudication.agent.max_context_chars)
    print(f"MeSH {mesh.snapshot_id} ({len(mesh)} records) | {len(requests)} mention(s) from real texts\n")

    rule_config = AlignmentPolicyConfig.model_validate(
        {**policy.model_dump(mode="json"), "adjudication": {**policy.adjudication.model_dump(mode="json"), "kind": "rule"}})
    rule_repo = InMemoryAlignmentRepository()
    rule = AlignmentService(mesh, kg, rule_repo, InMemoryOutbox(), config=rule_config)
    rule_results = rule.align_requests(requests, extraction_run_id="probe_crosslingual",
                                       document_version_id=requests[0].document_version_id).results
    show("B3 rule baseline (no model)", rule_results, mesh, rule_repo.all())

    agent = policy.adjudication.agent
    args.out.mkdir(parents=True, exist_ok=True)
    if args.exchange:
        client = ExchangeChatClient(args.out / "exchange", max_answers=args.max_requests,
                                    responder=f"exchange:{agent.model}")
        via = f"file exchange {args.out / 'exchange'}"
        print(f"\nanswers before this run: {len(client.answered())}/{args.max_requests}")
    else:
        if not os.environ.get(agent.api_key_env):
            print(f"\n{agent.api_key_env} not set (environment or .env); agent skipped, no request sent.")
            return 1
        client = CappedChatClient(build_chat_client(agent), max_requests=args.max_requests,
                                  ledger_path=args.out / "llm_requests.json")
        via = agent.base_url or (f"${agent.base_url_env}" if agent.base_url_env else "OpenRouter")
        print(f"\nrequests used before this run: {client.used}/{args.max_requests}")
    adjudicator = build_adjudicator(policy, chat_client=client, cache=FileResponseCache(args.out / "llm_cache.json"))
    agent_repo = InMemoryAlignmentRepository()
    service = AlignmentService(mesh, kg, agent_repo, InMemoryOutbox(), config=policy, adjudicator=adjudicator)
    batch = service.align_requests(requests, extraction_run_id="probe_crosslingual",
                                   document_version_id=requests[0].document_version_id)
    show(f"B4 agent {agent.model} via {via}", batch.results, mesh, agent_repo.all())
    for f in batch.failures:
        print(f"  FAILED {f.mention_id}: {f.code}")
    if args.exchange:
        waiting = client.waiting()
        print(f"\nanswers: {len(client.answered())}/{args.max_requests}; waiting for an answer: {len(waiting)}")
        for key in waiting:
            print(f"  {args.out / 'exchange' / 'pending' / (key + '.json')}")
        if waiting:
            print("Answer them (raw model output into exchange/answers/<key>.txt), then run again.")
    else:
        print(f"\nrequests used: {client.used}/{args.max_requests} (ledger {args.out / 'llm_requests.json'})")

    (args.out / "runs.json").write_text(json.dumps(
        {"rule": [r.model_dump(mode="json") for r in rule_repo.all()],
         "agent": [r.model_dump(mode="json") for r in agent_repo.all()]}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8")
    print(f"wrote {args.out / 'runs.json'} (requests, candidates, every agent step with raw output)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
