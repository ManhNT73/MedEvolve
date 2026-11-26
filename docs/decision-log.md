# Decision log

Settled decisions (spec §20 D1–D12 and implementation choices that change results). Newest first.

## 2026-11-26 — Module 2: a split child in review keeps its own task (runtime `extraction-agent-v7`)

- **Bug (live run, zh `dv_19f5cd13…`, model `bio`, run `ext_c70ec852…`).** EXT-FULL processes the children of
  a SPLIT_UNIT inside the parent's action (`adaptive._split`). A child that ended in review by rule
  (`_rule_stop` raises its gate error, here MODALITY_DROPPED) or with a provider error propagated that error
  into the parent's SPLIT action. The parent's controller then went on (extra CONTROL calls) and finally
  requested review on its own pre-split draft. The task sat on a split parent: CORRECT_EXTRACTION is refused
  there (`REVIEW_CORRECTION_SPLIT_UNIT_UNSUPPORTED`), there was no context option, and REJECT fails the
  whole run. The remaining siblings stayed PENDING. The run could not complete.
- **Fix.**
  - `_split` handles each child like a top-level unit (`BaselineRuntime._unit_problem`): the review task (or
    FAILED) goes on the child, and the other children go on. A run-stopping code (`RUN_STOP_CODES`,
    `MODEL_*`) stops the run, as at top level.
  - Unresolved children → `SPLIT_CHILDREN_IN_REVIEW`. This is not an error of the parent: `_execute`
    re-raises it before any bookkeeping, so the SPLIT action stays PREPARED (pending_action kept), no
    further controller call is made, and the parent stays PENDING. `run()` creates no parent task for it
    (`stop_run` in the details breaks the loop).
  - Once the children are resolved, the parent settles without a model call: the commit-only path
    (`review._commit_if_resolved`, `run()` without backend) ignores split parents and requires every leaf
    PASSED/EMPTY_VALID. Admission no longer counts split parents.
  - A pass that ends with open review tasks but raised no new problem sets the run REVIEW_REQUIRED
    (`ExecutionStore.await_review`) instead of leaving it RUNNING.
- **Tests.** `tests/extraction/test_adaptive.py::test_split_child_in_review_keeps_the_task_on_the_child`
  covers both paths (child controller REQUEST_REVIEW, child rule stop after a repeated failure). Both fail
  on v6.
- **Consequences.** The profile hash changes (runtime version). Runs started before this cannot be resumed;
  `ext_c70ec852…` stays REVIEW_REQUIRED (its task is on the split parent). Reprocess with `--reuse-responses`
  replays EXTRACT/CHECK/REPAIR answers for identical requests, but not CONTROL.

## 2026-11-26 — One version per prompt and config (cleanup before commit)

- **Prompts.** Only the latest version of each prompt is kept, and every profile/policy uses it:
  - Module 1: `monitoring-acquisition-v5` (v3/v4 removed). The compact control view (`control_view`,
    `next_step_options`) is now always on. It is the default `LLMConfig.prompt_version` and the value in
    `configs/experiment.yaml`; any other value is `UNKNOWN_PROMPT_VERSION`.
  - Module 2: `controller.v2.txt`, `targeted_repair.v2.txt`, `examples.v2.json`, `local_support_check.v3.txt`
    (v1/v2 removed), plus the unchanged `direct.v1.txt`, `mentions.v1.txt`, `staged.v1.txt`. The prompt
    slots are named after these files, and the `prompt_files` profile field (per-profile override) is gone.
    The OpenRouter profile `medical-vi-zh-v1` now uses the same prompts as the 9router/sub-agent profiles.
  - Module 4: `enrichment-agent-v2` (v1 removed).
- **Configs.** The trial run configs `configs/*.bio.yaml` and `configs/extraction/medical-vi-zh-bio*.yaml`
  (bio, bio-small, bio-vi80, bio-vi240, bio-zh25; never committed) are removed. The entries below still name
  them as history.
- **Consequences.** Every Module 2 profile hash changes (prompt slot names and texts), and the Module 1
  observation changes for profiles that used v3. Runs started before this cannot be resumed; reprocess
  with `--reuse-responses` replays stored answers only for identical requests.

## 2026-11-26 — Module 2: checker omissions, split size, per-unit history (runtimes `extraction-agent-v5`, `-v6`)

- **Why.** First live runs of v4 on one small document (zh Erysipeloid `dv_749a8484…`, profile
  `configs/extraction/medical-vi-zh-bio-small.yaml`, model `bio`, SECTION packing = 4 units):
  - `ext_c44d5980…` (v4, cap 20): REVIEW_REQUIRED at 20/20 calls. The checker returned verdicts for the claims
    only (7 of 19 records) or none (0 of 15 mention/link records) → `CHECKER_REFERENCES_INVALID` with empty
    details. The controller then split a 249-character unit into 10 sentence children (~20 calls) and cut
    “（另见细菌概述。）” before “）”. It also saw another unit's REPAIR_RECORDS history (no `unit_id` argument)
    and cited that unit's artifacts (ACTION_SCOPE_DENIED).
  - `ext_87690b91…` (v5, cap 15, reprocess with reuse): 10 calls + 4 reused, 1/4 units passed. The checker
    judged all 19 records of the intro unit (prompt v3), but returned 0 verdicts for a mention-only draft
    whose `empty_reason` was NO_SUPPORTED_RELATION. The controller targeted an UNSUPPORTED claim by its
    canonical ID `c_…` (ACTION_SCOPE_DENIED). A draft without evidence `stance` failed
    OUTPUT_SCHEMA_INVALID with no details, so the repair could not target the fields.
- **v5.**
  - `check_semantics` reports `missing` / `unexpected` / `duplicated` IDs.
  - A support check that only *leaves out* records (no foreign or repeated IDs, right unit) is completed by
    one more CHECK call for the missing IDs (`already_checked_record_ids` in the payload; all records still
    visible). The verdict lists are merged (`gates.merge_checks`, coverage/notes conservative). The gate
    report lists both attempts (`check_attempt_ids`) and `replay` merges them again. A second omission goes
    the usual way (no loop). Adaptive runtimes only (EXT-B2, EXT-FULL); EXT-B1 keeps one CHECK.
  - Prompt `local_support_check.v3.txt` = v2 + mention/link records need verdicts too (selected per profile).
  - SPLIT_UNIT (`adaptive.split_groups`) makes the fewest children that fit `max_source_context_tokens`, of
    balanced size, cut at paragraph boundaries. A paragraph is cut at sentence ends only when it alone
    exceeds a child's share or is the unit's only paragraph, and never inside brackets or quotes.
  - The controller history is this unit's own actions (joined via the CONTROL attempt's unit).
- **v6.**
  - The checker receives `empty_reason` only for a draft without records (`gates.checked_empty_reason`,
    also EXT-B1).
  - Verdict failures fill `error_record_ids` with the draft-local IDs (`canonicalize(id_map=…)`). REPAIR
    accepts canonical IDs as targets and reads them as their draft records.
  - OUTPUT_SCHEMA_INVALID carries `details.errors` (field location, type, message; at most 20) and
    `error_count`.
- **Consequences.** Every profile hash changes again; v4/v5 runs cannot be resumed (reprocess with
  `--reuse-responses` replays their EXTRACT/REPAIR/CHECK answers for identical requests).

## 2026-11-26 — Module 2: fewer model calls per unit (runtime `extraction-agent-v4`)

- **Why.** In 9 EXT-FULL runs on 9router (2026-11-25/26, 209 paid calls), 52 % of the calls were controller
  calls (`CONTROL`). About half of the 99 decisions were steps with one legal outcome: RESOLVE_SPANS 16,
  CHECK_RECORDS 19, FINISH_UNIT 4, INSPECT_UNIT 2, REQUEST_REVIEW 14. 31 units entered the controller and
  used 3–13 calls each; only 4 passed. The most frequent gate failure, `EVIDENCE_FIELD_INVALID` (15/31),
  repeated across repairs because the gate named neither the record nor the field. About 48 % of the
  evidence `field_path` values in the drafts were invalid: `claims[i]`, `relation_surface`,
  `claims[i].predicate`, `author_stance`.
- **Gates** (`gates.py`). `canonicalize` checks every record. The error code is that of the first failing
  record, which is what the fail-fast gate raised. `details.errors` lists every failing record: draft-local
  ID, code, and details (`invalid` + `allowed` for field paths, `missing` cues, entity types, …).
  `check_semantics` keeps `details.verdict` and adds every rejected verdict as `details.verdicts`.
  Unambiguous spellings of a claim field are rewritten: `claims[i].X` / `claim.X` → `X`, and
  `attribution` / `author_stance` → `source_context.…`. The unit's gate report records each rewrite under
  `field_path_rewrites`. `relation_surface` and `claims[i]` name no field and stay invalid.
- **EXT-FULL loop** (`adaptive.py`):
  - After EXTRACT_RECORDS / REPAIR_RECORDS, the runtime resolves and checks the new draft in the same
    action.
  - A ready unit is finished without a controller call.
  - The unit goes to review without a controller call when one of these holds: the new draft fails exactly
    as the previous one (`failure_key`), no repair is left, or the unit reached
    `limits.max_model_calls_per_unit`. The review code is the unresolved gate error.
  - The controller still decides what needs judgement: which records to repair (the observation now carries
    `error_record_ids`), which context to read, splitting, and early review.
  - EXT-B2 repairs only the failing records and the mentions they reference.
- **Admission.** Calls per pending unit: 2 for B1, 4 for B2 and 3 for FULL (`ADMISSION_CALLS_PER_UNIT`).
  `limits.admission_calls_per_unit` overrides it. Before, every variant used 2.
- **Reuse.** `gate_…` report IDs are run-derived (`reuse.RUN_DERIVED_ID`), so a reprocess replays REPAIR
  calls too. CONTROL is still never replayed.
- **Prompts / schema.** The schema gives a description of the allowed `field_path` values. It is not an enum
  or pattern, because `qualifiers[N]` is open-ended and some upstreams reject `pattern`. The 9router and
  sub-agent profiles select `controller.v2.txt`, `targeted_repair.v2.txt`, `examples.v2.json` and
  `max_model_calls_per_unit: 8`.
- **Consequences.**
  - Every profile hash changes (runtime version), so runs started before this cannot be resumed
    (`EXTRACTION_PROFILE_CHANGED`).
  - EXTRACT/REPAIR request bodies change (draft schema), so responses stored before this are not reused for
    them. CHECK requests are unchanged.
  - Not done: no automatic GET_CONTEXT, since choosing context stays the controller's decision (EXT-FULL vs
    EXT-B2 ablation), and no partial acceptance of a unit.

## 2026-11-26 — Local layer design adopted (`docs/local-layer-design.md`)

- **Decision (user, 2026-11-26).** `local-layer-design.md` is the final pipeline design for the local layer;
  the code follows it. Two output groups: *information objects* (alias, description, claim — each with its own
  content, language, provenance and review status, attached to a MeSH or local concept by a concept reference)
  and the *local concept graph* (new concepts in a MeSH-compatible record + allowed relations/merges).
- **Language scope.** Only VI–EN, VI–VI, ZH–EN, ZH–ZH (`medevolve/domain/local_layer.py`). Module 3 scopes
  every search to the *original mention's* language, also the English queries of the agent
  (`CandidateIndex.search(..., mention_language=)`; MeSH terms in EN or the mention's language, local
  aliases/concepts only in the mention's language; `mixed` reaches MeSH EN only); `enforce_invariants` abstains
  on a cross-language local target (`LANGUAGE_PAIR_NOT_ALLOWED`). Module 4: the agent's local-concept index is
  scoped to the mention language (prompt `enrichment-agent-v2`, no VI↔ZH translation), MERGE_LOCAL and
  LINK_RELATION only within one language, claims carry `language`. Module 5 V3 rejects cross-language
  attachments/relations/merges and local concepts from a non-vi/zh source (final, not overridable). Module 6
  re-checks on the patch (`PatchInvalid`), plus the graph invariant `LANGUAGE_SCOPE_VIOLATED`.
- **Local concept record.** CREATE_PROVISIONAL stores `record_type: LOCAL`, `concepts: [{preferred, terms[],
  scope_note}]`, `tree_numbers: []` on the node (`initial_local_record_props`); the read side
  (`GraphQueries.concept_view`, `export_local_layer`) returns `LocalConceptRecord` with accepted same-language
  aliases as further terms and an accepted DEFINITION description as scope note, plus `local_information`
  (aliases[], descriptions[], claims[]) and allowed links. Physical storage stays LexicalTerm+DENOTES /
  Description / MedicalClaim nodes, now tagged `info_kind`, `language`, `target_ref`.
- **Versions bumped** (stored decisions are not replayed under the new semantics): enrichment
  `enrichment-policy-v4` / `-v4-agent2`, prompt `enrichment-agent-v2`; validation `evaluator_version:
  validation-gates-v2`; alignment index identity `language_scope: local-layer-v1`. Cached LLM answers stay
  valid where the prompt content is unchanged.
- **Old run configs removed** (user request): `*_policy.bio*.yaml`, `experiment.bio*.yaml`,
  `extraction/medical-vi-zh-bio*.yaml` (bio, bio-agents, bio-cap20, bio-fast). The entries below still name
  them as history; tests that used them build equivalent configs in place (`tests/extraction/support.py
  router_profile`). Kept: default/agent policies, `alignment_policy.{9router,subagent,live}.yaml`,
  `extraction/medical-vi-zh-{v1,9router,subagent}.yaml`.

## 2026-11-26 — bio-fast: one vi + one zh document through all 5 agents in ≤ 30 min

- **Goal (user, 2026-11-26).** All five agents (M1 ACQ-Full, M2 EXT-FULL, M3, M4, M5) on model `bio` via the
  remote 9router, one new vi and one new zh document, ≤ 30 min wall time, ~70 requests.
- **Why the 2026-11-25 run was too slow.** (1) The M1 agent called only INSPECT_SOURCE (7–9 min and 14–15
  calls per source, ~50k tokens per call, no document); (2) Module 2 made one unit per M1 chunk (= paragraph):
  the Alzheimer article was 71 units ≈ 142 calls, refused up front (`BUDGET_ADMISSION_DENIED`); (3) the router
  backend never declared tool calling, so every EXT-FULL unit that needed the adaptive controller stopped
  with `MODEL_TOOL_CALLING_UNSUPPORTED`; (4) `reasoning_enabled: false` was dropped for routers, so `bio` kept
  thinking 400–15 700 tokens per call.
- **Changes.** Module 2 profile `unit_packing: SECTION` (consecutive chunks of one section up to
  `limits.target_source_context_tokens` UTF-8 bytes per unit; tables and split tables alone; hashed only when
  set). `reasoning_effort` (low/medium/high) for router endpoints in Module 1 (`llm`), Module 2 (`backend`),
  Module 3/4 agents and the Module 5 judge (hashed only when set; probe: `none` is refused upstream as
  "thinking level MINIMAL", `low` = 0 reasoning tokens, ~2× faster). The router backend of Module 2 declares
  tool calling (checked on each response) and sends a Gemini-safe tool schema without the JSON-output
  contract. Module 1 prompt v5: shortened observation + `next_step_options` computed from the persisted
  state (the model still chooses; every action is validated as before). `Pipeline.due_frontier` skips URLs
  outside the run's locked scope (found under an earlier, wider policy).
- **Documents (user: "find a vi article with few units").** Scope narrowed in `source_registry.yaml` to
  YouMed `phong-tranh-benh-cum-mua` (35 paragraphs → 7 units; shortest of 75 scanned) and MSD CN
  `erysipeloid` (697 characters → 4 units). MeSH descriptors only (`--no-mesh-supp`) for load time.
- **Configs.** `experiment.bio-fast.yaml`, `extraction/medical-vi-zh-bio-fast.yaml`, `*_policy.bio-fast.yaml`.
  Results are not like-for-like with the `.bio` runs (unit size, reasoning, MeSH snapshot).
- **Outcome (2026-11-26, `out/fast_e2e_20261126`).** M1 agent: YouMed DISCOVER → RUN_BATCH → STOP in 4 calls /
  26 s (VERSION_CREATED); MSD VERSION_CREATED in 3 calls, then one more INSPECT → `BUDGET_EXHAUSTED` (5/5).
  M2 first pass: every router controller call failed `ACTION_ARGUMENTS_MISMATCH` (Gemini filled the first
  anyOf variant `{unit_id}` for every action) → fixed with one merged `arguments` object
  (`controller_arguments_schema`, `select_controller_arguments`). Reprocess with response reuse: controller
  calls valid, but only 1/7 vi and 2/4 zh units pass; the rest end REVIEW_REQUIRED after repairs
  (EVIDENCE_FIELD_INVALID ×4, CONTEXT_UNRESOLVED, CHECKER_OCCURRENCE_MISMATCH, ASSERTION_EVIDENCE_MISSING; vi run
  hit its 30-call cap). The gate reports carry empty `details`, so a repair cannot see which field is wrong.
  One packed unit produced 8 188 output tokens (OUTPUT_TRUNCATED at max_output_tokens 8192). ~80 requests
  used; modules 3–6 not reached. Open: smaller packing vs per-chunk units, gate report details for repair.

## 2026-11-25 — MeSH snapshot includes the Supplementary Concept Records

- **Decision (user, 2026-11-25).** Load the SCRs. Paper §2: the alignment agent compares terms with "MeSH
  descriptors, entry terms, supplementary concept records, and hierarchical relations". `run_live.py` now
  loads `data/mesh/desc2026.xml` + `data/mesh/supp2026.xml` by default (31,110 descriptors + 324,046 SCRs,
  ~864k English terms), snapshot id `mesh-desc2026-supp2026` (`nlm_release_names`); `--no-mesh-supp` keeps
  the descriptor-only snapshot `mesh-desc2026` of earlier runs. The two snapshots never mix (KG pin check,
  alignment keys carry the source digest), so Module 3 answers cached on `mesh-desc2026` are not reused.
- **Scale (implementation).** The in-memory stand-ins did not scale to 10× the official layer (per accepted
  action: deep copy + snapshot rebuild + official statements ≈ 45 s, Module 3 index ≈ 6 GB). Now: the
  official layer of `GraphState` is shared between copies and read-only (`FrozenProps`; copy on write by
  the MeSH import), what readers derive from it is cached per official version (`official_cached`), the
  invariants scan only the local layer plus a cached official check, and the Module 3 index has a MeSH
  part built once per snapshot with array postings. Retrieval results are byte-identical to before on the
  descriptor-only snapshot. Cost with SCRs: load ~1 min, index ~50 s once, ~0.7 s per query, peak ~5 GB.
- **Observed (replay, rule adjudicator, 117 YouMed mentions).** SCRs add 1 correct EXACT
  (`fludrocortisone acetate` → `C034635`) and turn 5 NIL into AMBIGUOUS: character n-grams of Vietnamese
  surfaces match chemical / population SCR names (`khuỷu tay` → "Tay people", `huyết áp của bạn giảm` →
  "Vespa mandarinia"). **Open:** restrict fuzzy (lexical) retrieval to descriptors and reach SCRs by exact
  term / agent search only, or filter SCR classes — a policy change (bump `policy_version`), to be decided
  on the dev set with the agent, not on this sample.

## 2026-11-25 — Module 5 runs the LLM judge in the pipeline

- **Decision (user, 2026-11-25).** In the pipeline Module 5 uses the LLM judge (V4), not the lexical
  baseline. `configs/validation_policy.agent.yaml` = `validation_policy.yaml` + `judge.kind: llm`
  (`IR-benchmark` via 9router, the Module 3/4 endpoint; `policy_version: validation-v3-llmjudge1`).
  It is the default of `scripts/run_live.py`. `run_cycles.py` keeps the lexical default, because its
  fixtures and tests depend on it; experiments pass `--policy configs/validation_policy.agent.yaml`.
  The lexical judge stays as the deterministic baseline / ablation.
- **Wiring.** `JudgeConfig` gains `base_url` / `base_url_env` / `api_key_env` (as the agents);
  `build_judge` creates the client through `chat_client_for`, which previously meant OpenRouter only.
  The scripts give the judge its own answer cache and the shared request cap. A cache miss without
  allowed calls, a provider error or a reached cap gives verdict `ERROR` → `PENDING_REVIEW`, never support.
  A config without endpoint fields dumps and hashes as before (same validation keys / review files).
- **Open.** §8.5 asks for a judge model separate from the extractor; it currently shares the router combo
  with Module 2–4 until D8 picks one. The judge is still a single call per item (no SEARCH loop).

## 2026-11-25 — Module 4 gets an LLM agent: concept identity before CREATE_PROVISIONAL

- **Decision (user, 2026-11-25).** Modules 4 and 5 become real agents (the paper and the figure call them
  agents; until now Module 4 was rule-only and Module 5 had a single-call judge). Module 4 first.
- **Scope (implementation choice, open for review).** The agent decides the one question the rules cannot:
  a mention the rules would turn into a new concept (NIL / BROADER / NARROWER / RELATED) — `CREATE`,
  `SAME_AS` an existing or pending *local* concept (its surface becomes a term of it, possibly across
  vi/zh), or `REVIEW`. Paper §2: "before proposing a new concept, the system checks local concepts and
  other candidates in the current batch for equivalents". Bounded SEARCH/DECIDE loop over a local-concept
  index (KG local concepts + their terms + open CREATE proposals), candidates as `l1…`, cached, budgeted —
  same pattern as the Module 3 agent. Everything else (dedup keys, predicates, risk, claims) stays rule-based.
  Config `configs/enrichment_policy.agent.yaml`; the rule-only `enrichment_policy.yaml` is ablation A7.
- **Guards.** MeSH is never a SAME_AS target (only Module 3 makes identity links to MeSH). SAME_AS across
  entity types becomes REVIEW. SAME_AS proposals carry `MODEL_ONLY_EQUIVALENCE`: Module 5 V3 accepts this
  basis only for a local target named in the decision trace and a non-identity alignment, and V5 always
  sends it to a human (not configurable; the `wo_validation` ablation skips V5 by design). Agent failure:
  `DEGRADE` (default) = rule decision with `AGENT_UNAVAILABLE`, stored and replayed like any decision;
  `FAIL` = mention pending, decided again next run.
- **Compatibility.** A config without `agent` dumps and hashes exactly as before (same proposal IDs, same
  experiment fingerprints / review files). With the agent, its identity (model, prompt hash, ...) is part
  of every decision/idempotency key. Module 3 and Module 4 share one answer cache and one request cap in
  `run_cycles.py` / `run_live.py`.

## 2026-11-25 — Experiment reviewers: JSON decision file through the CLI, replay from G_0

- **Decision (user, 2026-11-25).** Reviewers of update proposals in the experiments work through a JSON
  file and `scripts/run_cycles.py --review-file F` (no web UI). Modules 3–6 keep no state between runs
  (persistent stores are not needed for the paper's replay setup): every run replays the stream from
  G_0 with the decisions recorded so far.
- **Protocol.** Decisions apply between cycles only (after cycles 1..T-1). The run stops after the first
  cycle with an undecided pre-apply task and writes it to F (`decision: null` + action, payload, quoted
  evidence with context, validation gates); exit code 3. `APPROVE` / `REJECT` go through
  `ReviewService.decide` (role CLINICAL_REVIEWER, reviewer ID and reason from the file); `DEFER` leaves the
  proposal pending and is not asked again. Tasks still open after the last cycle count as not accepted
  (paper-alignment item 11). `metrics.review_tasks` reports raised / approved / rejected / open.
- **Guards.** F is bound to the experiment (variant, stream/KG/MeSH file hashes, cycles, the three policy
  configs): another configuration is refused (`EXPERIMENT_MISMATCH`). After each cycle F records a state
  digest (graph commits, proposal statuses, review tasks) with the decisions applied before it; the same
  inputs must reproduce it (`REPLAY_DIVERGED` otherwise, e.g. code or a model cache changed). Changing an
  earlier decision recomputes later cycles; their decisions that no longer match a task move to
  `orphaned` (kept).
- **Determinism.** `run_experiment` uses a `LogicalClock` pinned to the stream (latest acquisition time
  of the cycle's records, +1 µs per read) instead of the wall clock; IDs were already deterministic. Two
  processes with different `PYTHONHASHSEED` give byte-identical review files and outputs
  (`tests/e2e/test_review_file_cli.py`).
- **Module 3 in the loop (user, same day).** With `--review-file`, `run_cycles.py` runs Module 3 on G_{t-1}
  in every cycle (`--align live`, needs the MeSH release) instead of replaying the stream's alignments,
  which were computed on the graph of another run (and would favour `wo_alignment`, which always ran
  live). Decisions, DEGRADED ones included, go to `<F>.alignments.jsonl`, namespaced by the content of the
  local layer read (`persistence/alignment_records.py`): `alignment_key` holds only the KG revision
  number, which identifies a graph within one history but not across replays with other decisions. A
  replayed cycle gets its decisions back without a model call; agent misses call the model only with
  `--max-requests`; `--retry-degraded` re-decides DEGRADED mentions. The cycle digest includes Module 3
  verdicts. A cycle whose state differs is recomputed silently only while no reviewer decision rests on
  it (cycle >= t); otherwise `REPLAY_DIVERGED`.
- **Timing (existing semantics, made explicit).** Proposals approved after cycle t are applied inside cycle
  t+1, after Module 3 aligned that batch on G_t, so a newly approved alias first affects alignment in
  cycle t+2.

## 2026-11-25 — A reviewer's correction is final for its unit (no model re-check)

- **Decision (user, 2026-11-25).** Flow: the model checker cannot confirm a unit → review task →
  `CORRECT_EXTRACTION` → unit PASSED → the document goes on to Module 3. The reviewer's draft is no longer
  sent to the LLM support check (before, the checker could reject the human correction and send it back to
  review, with REJECT as the only way out).
- **Still checked, mechanically, at submission** (`review._check_correction`): schema, registry, references,
  every quote at its exact code-point offsets, table scope. A failure returns `REVIEW_DRAFT_INVALID` with the
  underlying code (API 422 + `details`); nothing is written and the task stays open. These keep the evidence
  offsets valid for modules 3–6; they do not judge the content.
- **Warnings only.** The modality / negation / qualifier rules (`MODALITY_DROPPED`, `NEGATION_SCOPE_UNRESOLVED`,
  `QUALIFIER_DROPPED`) do not block a correction: they are returned (`warnings`), stored in the unit's gate
  report (`human_review`) and published in the result's `uncertainty_notes` as
  `REVIEWER_KEPT_DESPITE_RULE:<code>:<claim id>`. For model output they still block.
- **Cost.** A correction makes no model call; if it resolves the last open unit, `decide(..., profile)` commits
  the run at once (runtime without a backend). Without the run's profile it stays PLANNED and `resume` / the
  cycle pipeline commits it, still without a model call. `RETRY_WITH_CONTEXT` is unchanged: the model
  re-extracts and its output passes every gate, the support check included.
- **Limits.** A correction on a split parent unit is refused (`REVIEW_CORRECTION_SPLIT_UNIT_UNSUPPORTED`).
  `replay` re-runs the mechanical gates on a corrected unit and requires the same warnings as recorded.

## 2026-11-25 — No partial handoff from Module 2; Modules 1/2 run inside the cycles

- **Decision (user, 2026-11-25).** Only a COMPLETED, verified extraction run reaches modules 3–6: every
  required unit PASSED or EMPTY_VALID, gate PASS (spec M2 §4.17 MVP, `publish_partial_results=false`, which
  stays a `Literal[False]`). A document with an unconfirmed unit waits for extraction review
  (RETRY_WITH_CONTEXT / CORRECT_EXTRACTION / REJECT / REQUEST_UPSTREAM_FIX); its passed units stay staged.
  The [MỞ RỘNG] `extraction.partial.ready` handoff (M2 §4.17, §6 events, open-decision table) is dropped.
- **Removed.** `scripts/run_live.py --stream` (fed any stream JSON, e.g. the `PARTIAL_DEMO` streams built from
  the staged units of the Addison runs). `CycleRunner` refuses an extraction whose uncertainty notes label it
  partial (`handoff_problems` → `EXTRACTION_PARTIAL`), so stream files and fixtures cannot bypass the rule.
  The outputs in `out/live_partial*` and `out/live_bio*` are demos of the old path, not results.
- **Cycles.** `medevolve/orchestration/pipeline.py` (`CyclePipeline`) runs Module 1 (optional), Module 2
  intake/runs, the handoff gate (`ModuleStore`) and modules 3–6 per cycle. A version due in cycle t that is
  not complete is reported as waiting (status, unresolved units, review reasons) and enters the first later
  cycle in which it is complete (`delay_cycles`); one that completes after a newer version of its document
  entered is `obsolete`.
- **Reuse.** `--mode replay` (default): read-only store, no Module 1/2 work, Module 3/5 answer from cache only
  (miss = rule verdict + review, counted). `--mode live`: Module 2 runs replay validated responses already
  in the store for identical requests (`reuse.py` scope `store`, runs rejected in review excluded) before
  calling the model; Module 3/5 cache first, capped by `--max-requests` / `--max-judge-requests`.
- **Why.** A partial result makes the unreviewed part look absent: with a new version of a document,
  temporal revalidation would read it as a retraction. Waiting costs latency only (staged work is kept), and
  the paper's contribution is update-decision quality, not volume.

## 2026-11-24 — Module 2 gate: `empty_supported` ignored when records exist

- **Change (user, 2026-11-24).** `check_semantics` no longer rejects a support check that has records and
  `empty_supported=true` (`CHECKER_REFERENCES_INVALID`). The field only judges an empty extraction.
- **Still enforced.** Exactly one verdict per record (no other IDs), each SUPPORTED with evidence that
  resolves inside the unit, mention occurrence inside the cited evidence, `coverage_complete=true`, no
  checker uncertainty notes; for an empty extraction `empty_supported=true` is still required.
- **Why.** Model `bio` sets the field to true regardless of the v2 prompt; everything else in its checks
  was consistent. Applies to every model; results before/after are not like-for-like on this point.

## 2026-11-24 — Module 2 support-check prompt v2 (`local_support_check.v2.txt`)

- **Problem.** v1 only says when `empty_supported` may be true *if no records exist*. In a real run
  (Addison, remote 9router model `bio`, upstream gemini-3.8-flash-n) the checker set `empty_supported=true`
  on every unit that had records; the gate (`check_semantics`) rightly rejects that contradiction
  (`CHECKER_REFERENCES_INVALID`), so no unit with records could pass.
- **Decision (user, 2026-11-24).** Add v2 with one clarification: when at least one record ID is supplied,
  `empty_supported` MUST be false. v1 is unchanged.
- **Scope.** Selected per profile with `prompt_files` (`{"local_support_check.v1.txt":
  "local_support_check.v2.txt"}`); only `configs/extraction/medical-vi-zh-bio.yaml` uses it. Profiles
  without `prompt_files` keep their hash; runs record the prompt text hash in their profile snapshot, so
  old runs stay verifiable. Results under v1 and v2 are not a like-for-like comparison.
- **Outcome (same day).** Not sufficient for `bio`: with v2 in the request, its checker still set
  `empty_supported=true` on units with records (2/2 checks; run `ext_2bd69343…` stopped after 6 calls).
  The clarification stays (harmless, clearer); the open question is whether the gate should keep
  rejecting this contradiction or the checker should be a different model.

