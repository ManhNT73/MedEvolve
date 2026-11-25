# Module 5 — Validation Agent (MVP, layered gates + human review)

Tham chiếu spec: §8 (mục đích, V0–V6, state machine, auto-accept, LLM-as-a-judge), §11.5 (`ValidationResult`), §12.1/§12.4 (event, phân quyền), §13.2–§13.4 (idempotency, stale snapshot), §14.4 (đính chính nguồn), §15 (tín hiệu, độc lập nguồn, risk), §18 (test).

## 1. Ranh giới

- **Input:** `UpdateProposal` ở `READY_FOR_VALIDATION` (event `proposal.created`), **một** KG snapshot cố định cho cả batch, và bản ghi upstream mà Module 1–3 đã lưu: `ExtractionResult` 2.0 (Module 2), `AlignmentResult`, văn bản chuẩn hóa của document version (Module 1), document version, source.
- **Output:** `ValidationResult` bất biến (một run cho mỗi bộ input), trạng thái proposal mới theo §8.3, review task, audit entry; event `proposal.accepted` (→ Module 6) và `proposal.review.requested` (→ UI review) qua outbox.
- **Không làm:** không ghi KG; không sửa proposal (chuyên gia chỉ sửa *nhãn*, lưu trên review task); không tự đặt ngưỡng số học.

Như Module 4, Module 5 chỉ phụ thuộc hợp đồng dữ liệu: chạy được với fixture JSON và bản in-memory (`persistence/memory.py`).

## 2. Cấu trúc mã

| File | Vai trò |
|---|---|
| `domain/validation.py` | `ValidationResult` (§11.5 + trường [ĐỀ XUẤT]), `GateResult`, `JudgeRecord`, `ReviewTask`, `AuditEntry`, event `ProposalAccepted` / `ProposalReviewRequested` / `KGRevalidationRequested` |
| `domain/state_machine.py` | Bảng chuyển trạng thái §8.3 + role được phép (§12.4); `REVALIDATABLE`, `APPLICABLE` |
| `domain/ports.py` | Thêm `KGSnapshotReader.entity_exists`, `ProposalStore` (CAS status), `UpstreamRecords`, `ValidationRepository`, `ReviewRepository`, `AuditLog`, `ProcessedEvents` |
| `validation/context.py` | Đọc **một lần** mọi dữ kiện gate cần; đồng thời là fingerprint của validation key |
| `validation/gates.py` | V0–V6 + gộp quyết định |
| `validation/judge.py` | `SemanticJudge`: `LexicalGroundingJudge` (baseline tất định) và `LLMSemanticJudge` (OpenRouter, như Module 1) |
| `validation/service.py` | `ValidationService`: validate/replay, map quyết định → trạng thái, task, event; consumer `proposal.created` và event tài liệu |
| `validation/review.py` | `ReviewService`: quyết định của chuyên gia, reopen, audit sau auto-accept |
| `validation/transitions.py` | `StatusWriter`: kiểm tra state machine + CAS + audit, idempotent |
| `configs/validation_policy.yaml` | Chính sách (đổi gì phải tăng `policy_version`) |
| `validation/prompts/validation-judge-v1.txt` | Prompt judge (hash được ghi vào mỗi `JudgeRecord`) |

## 3. Các tầng kiểm tra

Mỗi gate trả `GateResult{status, disposition, codes, details}`. `disposition` là yêu cầu của gate (`REJECTED` > `NEEDS_MORE_EVIDENCE` > `PENDING_REVIEW`); quyết định cuối = disposition nặng nhất, không có thì `ACCEPTED`. Không cộng điểm giữa các chiều (§15.1).

| Gate | Kiểm tra | Hệ quả khi fail |
|---|---|---|
| V0 Schema | Guard MeSH chính thức (§16.5) chạy lại; hợp đồng `UpdateProposal` chạy lại trên bản lưu; `proposal_id == uuid5(idempotency_key)`; ngôn ngữ ∈ `supported_languages` | REJECTED, các gate khác SKIPPED |
| V1 Evidence span | Evidence thuộc extraction của proposal; văn bản của document version tồn tại và đúng hash; `text[start:end]` (code point, **không** normalize lại) bằng `quote` và có hash = `quote_hash`. Độ trung thành: offset mention khớp surface và nằm trong một span của mention; payload không đổi surface/text; claim giữ nguyên predicate, polarity, **modality, statement kind, author stance** và **toàn bộ qualifier** (gồm `applies_to`) | REJECTED |
| V2 Provenance + temporal | Evidence cùng document version với proposal; version/source tồn tại; source `approved/enabled/allow_store`; tier bị chặn → REJECTED; tier không thuộc `auto_accept_trust_tiers` hoặc licence chưa xác minh → cần review. Trạng thái version → `temporal_status` | theo `temporal_dispositions` (SUPERSEDED → NEEDS_MORE_EVIDENCE, đã gỡ/rút → REJECTED) |
| V3 Ontology | Mọi concept tham chiếu phải tồn tại (hoặc resolve qua redirect MERGE → `CONCEPT_RESOLVED_THROUGH_MERGE`; concept do dependency bị từ chối → `DEPENDENCY_REJECTED`). `LINK_RELATION`: hai concept khác nhau, nguồn là concept tất định của mention, quan hệ = đúng `mapping_type` và đích của alignment đã lưu. LINK/ENRICH_LEXICAL chỉ với `EXACT/SYNONYM`, và **không mạnh hơn alignment đã lưu** (RELATED/NIL dù score cao → `CANDIDATE_MATCH_UPGRADED_TO_EXACT`); target là concept có trong snapshot; CREATE_PROVISIONAL không từ EXACT/SYNONYM và ID phải là ID tất định `MEDE:LC:<uuid5>`; claim: endpoint là concept, predicate ∈ `allowed_predicates` của **Module 5**, `qualifiers_hash` đúng; MERGE_LOCAL hai local concept khác nhau, quan hệ EXACT/SYNONYM; ATTACH_EVIDENCE vào entity có thật | REJECTED |
| V4 Semantic | `ENRICH_DESCRIPTION`, `ENRICH_CLAIM`: judge xác định evidence `SUPPORTS/REFUTES/INSUFFICIENT` (+ `ABSTAIN/ERROR`) và qualifier còn thiếu | theo `judge_dispositions`; thiếu điều kiện → `missing_qualifiers_disposition` |
| V5 Risk | `risk_level = max(base_risk[action], risk_hint, flag_risk, HIGH nếu predicate high-risk / xung đột / nguồn đính chính)`. Bắt buộc review: MERGE_LOCAL, claim high-risk, review flag của Module 4, risk HIGH, auto-accept tắt, action ngoài `auto_accept_actions`, risk > `auto_accept_max_risk` | PENDING_REVIEW |
| V6 Graph integrity | `mesh_snapshot_id` khớp; KG mới hơn lúc quyết định → kiểm tra lại trên snapshot mới (§13.3); trùng trong KG (term chính thức, term đã DENOTES, mô tả cùng hash, claim cùng S/P/O/polarity/qualifier, local concept đã tạo); trùng với proposal khác đã ACCEPTED/APPLIED cùng `dedup_key`; xung đột polarity → review; corroboration | REJECTED / PENDING_REVIEW |

Proposal không ghi KG (`VERIFY_MORE`, `HUMAN_REVIEW`, `REJECT`, `NO_OP`) chỉ qua V0–V2; giữ ý nghĩa của Module 4 (→ `NEEDS_MORE_EVIDENCE`, `PENDING_REVIEW`, `REJECTED`, `ACCEPTED`) trừ khi evidence/provenance hỏng (→ `REJECTED`). `NO_OP` được ACCEPTED để Module 6 có thể gom `additional_evidence_ids` đã kiểm chứng; không phát `proposal.accepted` cho proposal không ghi KG.

**Corroboration (§15.2, D7, paper §2):** các document hỗ trợ = proposal + proposal cùng `dedup_key` + `NO_OP` trỏ về nó (trừ bản bị reject). Chúng được gom thành **nguồn độc lập** (`independent_groups`): cùng `document_id`, cùng cluster đã biết, hoặc văn bản gần trùng (Jaccard shingle ký tự ≥ `near_duplicate_jaccard`) là một nguồn. Một nhóm → `SINGLE_SOURCE`; ≥ 2 nhóm và mọi cluster đã biết → `CORROBORATED`; thiếu cluster → `UNKNOWN`; evidence REFUTES / xung đột KG → `CONFLICTING` (→ review). Corroboration không tự nâng quyết định lên ACCEPTED ở MVP.

**Phụ thuộc (paper §2):** proposal ghi KG có `depends_on` chưa APPLIED bị **chặn** (`is_blocked`): `validate()` ném `DependencyBlocked`, `validate_ready()` / `handle_proposal_created` bỏ qua (ACK), `handle_update_applied` (consumer `kg.update.applied`) đánh thức. Dependency bị từ chối không chặn — V3 quyết định.

**Profile ablation:** `gate_profile: STRUCTURAL_ONLY_ABLATION` ("w/o validation" của paper) giữ V0, V1, phần truy vết của V2 (`EVIDENCE_FROM_OTHER_DOCUMENT_VERSION`, `DOCUMENT_VERSION_NOT_FOUND`, `SOURCE_NOT_REGISTERED`), V3 và các REJECTED của V6; V4 không chạy, V5 SKIPPED, disposition còn lại bị bỏ (vẫn ghi lại). Chỉ dùng cho thực nghiệm.

## 4. Chính sách auto-accept (§8.4)

Mặc định như §16.3: `enable_auto_accept: false` và `auto_accept_trust_tiers: []` → mọi proposal ghi KG vượt gate đều chờ người. Khi bật: chỉ `LINK, ENRICH_LEXICAL, ENRICH_DESCRIPTION, ATTACH_EVIDENCE`, risk ≤ MEDIUM, nguồn thuộc tier tin cậy, licence đã xác minh, judge SUPPORTS (với mô tả). Loader **từ chối** cấu hình: auto-accept `MERGE_LOCAL` / `CREATE_PROVISIONAL` (D5 chưa chốt) / action không ghi KG; coi `ABSTAIN/ERROR/REFUTES/INSUFFICIENT` là không chặn; bỏ chặn evidence bị nguồn rút; predicate high-risk ngoài tập cho phép. Claim không nằm trong danh sách auto → luôn review.

Kiểm toán ngẫu nhiên (§8.5): proposal auto-accept được chọn tất định với tỉ lệ `audit_sample_rate` (hash(seed, proposal_id)) → task `POST_ACCEPT_AUDIT`, **không** chặn apply. Chuyên gia không đồng ý: proposal chưa apply → `REJECTED_BY_HUMAN`; đã apply → `requires_compensation=true` cho Module 6 (sự kiện bù trừ, §13.4).

## 5. LLM-as-a-judge (§8.5)

- Model/prompt riêng (`judge.model`), cảnh báo `JUDGE_SAME_MODEL_AS_EXTRACTOR` nếu trùng model của extractor.
- Judge chỉ thấy statement (subject/predicate/object/polarity/qualifier hoặc mô tả) + quote evidence; **không** thấy `risk_hint`, `review_flags`, `evidence_stances`, `decision_trace` của Module 4.
- Quote truyền dưới dạng JSON data; prompt yêu cầu bỏ qua chỉ dẫn trong dữ liệu và không dùng kiến thức ngoài (§5.5).
- Phải trích `evidence_span_id` có thật; SUPPORTS/REFUTES không trích dẫn, trích ID lạ hoặc JSON sai → `ERROR` → review, không bao giờ coi là hỗ trợ.
- `JudgeRecord` lưu model, version trả về, temperature, prompt version + hash, input hash, output thô và đã chuẩn hóa. Cache theo model + prompt + input hash; chỉ cache câu trả lời hợp lệ.
- `LexicalGroundingJudge` là baseline không gọi model: SUPPORTS khi mô tả xuất hiện nguyên văn trong quote, còn lại ABSTAIN (claim luôn ABSTAIN).
- Policy có judge LLM: `configs/validation_policy.agent.yaml` (mặc định của `scripts/run_live.py`). Endpoint khai báo như agent Module 3/4: `base_url` / `base_url_env` / `api_key_env` (mặc định OpenRouter + `OPENROUTER_API_KEY`), client tạo bằng `medevolve.llm.chat_client_for`. Endpoint khác OpenRouter thì nằm trong identity của judge, tức trong cache key và `validation_key`. Config không khai endpoint dump/hash y như trước. Script: cache riêng (`judge_cache.json`), trần request chung với Module 3/4.

## 6. Trạng thái, review và idempotency

- State machine §8.3 mở rộng các cạnh revalidation (§13.3, §14.4) và reopen có audit (§12.4); mỗi bước kiểm tra role: `validator_service` cho kết quả validation, `clinical_reviewer` cho quyết định người, `kg_writer` cho APPLYING/APPLIED. Status đổi bằng compare-and-set; mỗi bước ghi `AuditEntry`.
- `validation_key = hash(idempotency_key của proposal, policy_version, config_hash, evaluator_version, judge identity, KG revision, mesh snapshot, fingerprint input)`; `validation_run_id = uuid5(key)`. Cùng key → trả lại kết quả cũ (không gọi lại judge); task, audit và event đều có ID tất định → gửi lại event hoặc crash giữa chừng không nhân bản. Input đổi (KG revision mới, version bị thay, trùng lặp được duyệt ở nơi khác) → run mới, task cũ `SUPERSEDED`.
- `proposal.accepted` mang `validation_run_id` và `expected_kg_revision` cho apply endpoint (§12.3). Nếu Module 6 trả 409, gọi `validate(..., reason="apply.409")` với snapshot mới → run mới, event mới.
- Proposal `APPROVED_BY_HUMAN` được revalidate: giữ phê duyệt chỉ khi không gate cứng nào fail và không có lý do review mới so với task đã duyệt; ngược lại về `REJECTED`/`NEEDS_MORE_EVIDENCE`/`PENDING_REVIEW`.
- `ReviewService.decide`: cần role `clinical_reviewer`, lý do không rỗng, đúng người được giao (nếu có); quyết định lặp lại giống hệt → no-op, khác → `ReviewConflict`. `reopen`: chỉ khi lần reject đến từ judge (V4); fail ở V0/V1/V2/V3/V6 là bất biến, không mở lại được.
- **Temporal (§14.4):** `on_document_event` nhận `document.version.superseded`, `document.current_version.changed`, `document.source_removed` (sau khi Module 1 đã cập nhật registry): proposal còn mở được revalidate; proposal `APPLYING/APPLIED` có evidence không còn hiện hành → event `kg.revalidation.requested` cho Module 6 (đánh dấu `NEEDS_REVALIDATION`/`RETRACTED_BY_SOURCE`, không xóa lịch sử).

## 7. Điểm mở rộng hợp đồng cần thống nhất [ĐỀ XUẤT]

Với Module 1–3 (`UpstreamRecords`):

- Offset evidence và mention đều là code point tuyệt đối **trong văn bản chuẩn hóa của document version** (Module 2 2.0, `offset_origin=normalized_document`); mention nằm trong một span evidence của nó.
- Source cần `trust_tier`, `approved`, `enabled`, `allow_store`, `license_policy` (đã có ở Module 1) và thêm `source_cluster_id` (Module 1 hiện có `publisher_group` — có thể dùng làm cluster).
- Document version cần trạng thái `CURRENT | SUPERSEDED | SOURCE_REMOVED | RETRACTED` và `superseded_by`.

Với Module 6:

- Chỉ apply proposal ở `ACCEPTED`/`APPROVED_BY_HUMAN` (`state_machine.APPLICABLE`), gửi `expected_kg_revision` và `validation_run_id` từ `proposal.accepted`; event cùng `event_id` là bản gửi lại.
- Tiêu thụ `kg.revalidation.requested` (topic mới, chưa có trong §12.1) và `ReviewTask.requires_compensation`.
- Proposal non-mutating `ACCEPTED`/`APPROVED_BY_HUMAN` không có gì để ghi.

JSON Schema: `schemas/validation_result.schema.json`, `review_task.schema.json`, `proposal_accepted.schema.json`, `proposal_review_requested.schema.json` (`python scripts/export_schemas.py`).

## 8. Chạy thử

```bash
.venv/Scripts/python -m pytest tests/unit/validation tests/e2e/test_validation_demo_batch.py
# Chính sách như cấu hình (auto-accept tắt): mọi thay đổi chờ review
.venv/Scripts/python scripts/run_validation.py --kg tests/fixtures/enrichment/kg_snapshot.json \
    --batch tests/fixtures/enrichment/batch_demo.json --upstream tests/fixtures/validation/upstream_demo.json
# Demo auto-accept cho tier fixture, chạy 2 lần để thấy idempotency
.venv/Scripts/python scripts/run_validation.py ... --auto-accept-tier TIER_DEMO_TRUSTED --repeat 2
```

`tests/fixtures/validation/upstream_demo.json` chứa `document_texts` khớp offset/`quote_hash` của `batch_demo.json` (ExtractionResult 2.0).

## 9. Việc tiếp theo

- Repository PostgreSQL cho `validation_runs`, `review_tasks`, audit, processed events (lưu result + status + audit + outbox trong **một** transaction); `UpstreamRecords` đọc từ DB của Module 1–3.
- Hiệu chỉnh judge LLM trên tập dev có nhãn (agreement với chuyên gia theo `vi`/`zh`, tỉ lệ REFUTES/INSUFFICIENT sai) trước khi dùng `REFUTES/INSUFFICIENT → REJECTED` cho dữ liệu thật; tới lúc đó có thể đặt hai verdict này thành `PENDING_REVIEW`.
- Kiểm tra kiểu domain/range của predicate (§8.2 V6 "quan hệ sai kiểu") khi Module 3/6 cung cấp loại concept.
- Chốt D2 (tier nguồn), D5 (tạo LocalConcept), D6 (review), D7 (độc lập nguồn), D10 (licence) và ghi vào `docs/decision-log.md`.
- API review (`POST /v1/review-tasks/{id}/decision`, §12.2) bọc `ReviewService`.


## Language scope in V3 (2026-11-26, docs/local-layer-design.md)

`v3_ontology` ends with `_language_scope`: an alias/description/claim may attach to MeSH (VI–EN, ZH–EN) or
to a local concept of its own language (VI–VI, ZH–ZH) — otherwise `LANGUAGE_PAIR_NOT_ALLOWED`; local
concepts are created from vi/zh sources only (`LOCAL_CONCEPT_LANGUAGE_NOT_ALLOWED`) and in the language of
the source (`INFORMATION_LANGUAGE_MISMATCH`); LINK_RELATION source/target and MERGE_LOCAL survivor/merged must
share a language (`MERGE_ACROSS_LANGUAGES`); ATTACH_EVIDENCE keeps text objects monolingual and claims bound
to the language of their local endpoints. All are REJECTED and not human-overridable (V3).
`evaluator_version: validation-gates-v2`.
