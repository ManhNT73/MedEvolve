# Decision log

Settled decisions (spec §20 D1–D12 and implementation choices that change results). Newest first.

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

