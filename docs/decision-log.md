# Decision log

Settled decisions (spec §20 D1–D12 and implementation choices that change results). Newest first.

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

