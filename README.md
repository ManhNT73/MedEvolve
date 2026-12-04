# MedEvolve

A quality-aware agentic framework for continually enriching a medical knowledge graph.
The system monitors Vietnamese (`vi`) medical sources, extracts evidence-backed knowledge,
aligns it to **MeSH**, and applies controlled updates to a **separate local layer**.
Official MeSH is always read-only.

The pipeline runs end to end without a human: every judgement (extraction, alignment, concept
identity, validation, review between cycles) is made by an LLM agent, and deterministic code
enforces the gates and writes the graph.

This repository contains the pipeline code, the base configuration and the evaluation data:
`dataset/queries/queries_vi_100.jsonl` (100 Vietnamese queries) and
`dataset/documents/documents_vi_1000.jsonl` (1,000 randomly sampled Vietnamese medical article
links with metadata). Run data, tests and design documents are not included.

## Pipeline

| Module | Package | Role |
|---|---|---|
| 1. Monitoring & Acquisition | `medevolve/ingestion/` | Agent that plans acquisition; deterministic workers fetch → parse → quality gate → version |
| 2. Extraction | `medevolve/extraction/` | Agent extracts mentions, descriptions and claims, each tied to an evidence span (code-point offsets); units that fail the gates are settled by rule, not by a reviewer |
| 3. Alignment | `medevolve/alignment/`, `medevolve/mesh/` | Candidate retrieval (exact/alias, lexical, English query translation) + agent adjudication: `EXACT/SYNONYM/BROADER/NARROWER/RELATED/COMPOSITE/AMBIGUOUS/NIL` |
| 4. Enrichment | `medevolve/enrichment/` | Agent decides concept identity (new concept, same as an existing local concept, not a concept); emits atomic `UpdateProposal`s (LINK, ENRICH_*, CREATE_PROVISIONAL, MERGE_LOCAL, …) |
| 5. Validation | `medevolve/validation/` | Gates V0–V6 with an LLM judge; a model reviewer (`concept-check`) settles the proposals left for review |
| 6. KG Evolution | `medevolve/evolution/` | Deterministic writer (no LLM), revision check, rollback via compensating events |

The update cycles live in `medevolve/orchestration/`, the experiments in `medevolve/evaluation/`,
and the in-memory stores (standing in for PostgreSQL/Neo4j) in `medevolve/persistence/`.
Command-line entry points are in `scripts/`.

## Installation

Requires Python 3.12 or later.

```powershell
python -m venv .venv
.\.venv\Scripts\python -m pip install -r requirements.lock.txt
.\.venv\Scripts\python -m pip install -e .            # add ".[browser]" for JS rendering, ".[eval]" for embeddings
```

On Linux/macOS, replace `.\.venv\Scripts\python` with `.venv/bin/python`.

If you install the `browser` extra, install Chromium once: `python -m playwright install chromium`.

### API keys

Put your API keys in a `.env` file at the repository root.

### MeSH data

Download the NLM MeSH XML release and place it in `data/mesh/`:
`desc2026.xml` (descriptors) and optionally `supp2026.xml`.

## Configuration

Paths in the YAML files are resolved from the current working directory, so run everything from the repository root.

| File | Used for |
|---|---|
| `configs/experiment.yaml` | Module 1/2 storage (SQLite, artifact store), model, budget |
| `configs/source_registry.yaml`, `configs/source_adapters/` | Allowed sources and declarative adapters |
| `configs/extraction/medical-vi-zh-v1.yaml` + `*_registry.v1.yaml` | Extraction profile; entity/relation/qualifier sets |
| `configs/alignment_policy.yaml` | Module 3, rule-based adjudicator (baseline, no model calls) |
| `configs/enrichment_policy.yaml`, `enrichment_policy.agent.yaml` | Module 4, rule-only baseline and agent version |
| `configs/validation_policy.yaml`, `validation_policy.agent.yaml` | Module 5, lexical judge baseline and LLM judge |
| `configs/evolution_policy.yaml` | Module 6 |

### Agent configs

The configs that point the agents at a provider are kept locally and ignored by Git. To create them,
copy the base file, then **bump `policy_version`** (it is part of every idempotency key):

| Local file (example) | Copy of | Change |
|---|---|---|
| `configs/extraction/medical-vi-zh-local.yaml` | `medical-vi-zh-v1.yaml` | `backend.model_id`, `backend.endpoint.base_url` / `api_key_env`, `on_unresolved: DROP_FAILED`, run limits |
| `configs/alignment_policy.local.yaml` | `alignment_policy.yaml` | `adjudication.kind: llm_agent`, the agent's `model` / `base_url` / `api_key_env`, `retrieval.query_translation.enabled: true`, `max_model_calls_per_batch` |
| `configs/enrichment_policy.local.yaml` | `enrichment_policy.agent.yaml` | `agent.model` / `base_url` / `api_key_env` |
| `configs/validation_policy.local.yaml` | `validation_policy.agent.yaml` | `judge.model` / `base_url` / `api_key_env` |

## Running

```powershell
# Module 1: acquisition
python -m medevolve.ingestion init --all
python -m medevolve.ingestion doctor
python -m medevolve.ingestion run --source youmed_vi --mode bootstrap --variant ACQ-B0

# Module 2: extraction
python -m medevolve.extraction init
python -m medevolve.extraction --profile configs/extraction/medical-vi-zh-local.yaml run --document-version DOCUMENT_VERSION_ID --variant EXT-FULL

# Modules 1–6 in cycles on the real store, all agents, no human
python scripts/run_live.py --mode live --source youmed_vi `
  --profile configs/extraction/medical-vi-zh-local.yaml `
  --alignment-policy configs/alignment_policy.local.yaml `
  --enrichment-policy configs/enrichment_policy.local.yaml `
  --policy configs/validation_policy.local.yaml `
  --extraction-runs-per-cycle 1 --review concept-check --review-cycles 2 `
  --workers 5 --max-requests 2000 --out out/run

# Same run replayed from the caches (read-only store, no model calls)
python scripts/run_live.py --mode replay ...same policies... --out out/run

# KG before / after a run
python scripts/diff_kg.py --dir out/run
```

`--mode replay` opens the store read-only and answers only from cache. `--mode live` may incur
model costs; `--max-requests` caps the agent requests across runs (ledger `<out>/llm_requests.json`),
`--max-judge-requests` caps the LLM judge separately. If the cap runs out, the run stops (exit code 4)
rather than falling back to rule verdicts: raise the cap and rerun with `--retry-degraded`. Use `--kg` to start from an earlier graph
(e.g. a previous `kg_after.json`) and `--only-version` / `--exclude-version` to pick documents.
Output goes to `out/` (ignored by Git).

Other scripts (each has `--help`):

- `import_vietmedkg.py` — import VietMedKG as the local layer of the starting graph (`--kg`).
- `run_cycles.py` — Modules 3–6 on a given record stream and KG snapshot.
- `run_alignment.py`, `run_enrichment.py`, `run_validation.py`, `run_evolution.py` — one module at a time.
- `probe_crosslingual.py` — Module 3 on single Vietnamese terms, rule vs. agent.
- `evaluate_alignment.py`, `evaluate_kg_rules.py` — evaluation without an LLM.

LLM-judge evaluations (claim precision, mapping precision, coverage) are in
`experiments/medevolve_kg_eval/`, retrieval evaluation in `experiments/medevolve_retrieval_eval/`.

## Key invariants

- Official MeSH is read-only; only the MeSH sync job may replace the snapshot.
- Every local node/edge carries `origin=MEDEVOLVE` together with its source and evidence.
- Language scope: VI–EN (Vietnamese term ↔ MeSH) and VI–VI (Vietnamese local concepts).
- `NIL` never forces a MeSH ID; it creates a `LocalConcept` with status `PROVISIONAL`.
- Agents decide; only deterministic code writes the graph, and only after the validation gates.
- History is never deleted: a rollback is a compensating event.
- The system handles no patient data and gives no clinical recommendations.
