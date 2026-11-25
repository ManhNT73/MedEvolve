# Module 4 — Enrichment Agent (rule-based baseline + LLM agent cho danh tính concept)

Tham chiếu spec: §7 (nhiệm vụ, action space, policy, dedup), §11.2–§11.4 (hợp đồng), §13.2 (idempotency), §14 (kịch bản), §15.3 (risk).

## 1. Ranh giới

- **Input:** `ExtractionResult` **2.0** của Module 2 (cấp document; contract do Module 2 sở hữu, `medevolve.extraction.models`, re-export ở `domain/schemas.py`) + các `AlignmentResult` của từng mention (Module 3) + **một** KG snapshot cố định cho cả batch + proposal ledger.
- **Output:** các `UpdateProposal` nguyên tử (trạng thái `READY_FOR_VALIDATION`) + event `proposal.created` qua outbox.
- **Không làm:** không ghi KG, không quyết định accept/reject cuối cùng (Module 5). LLM chỉ được gọi khi policy có mục `agent` (§3a), và chỉ cho câu hỏi danh tính concept.

Vì Module 4 chỉ phụ thuộc vào hợp đồng dữ liệu, có thể phát triển và kiểm thử trước khi Module 1–3 có code: dùng fixture JSON (`tests/fixtures/enrichment/`) và bản in-memory (`persistence/memory.py`).

## 2. Cấu trúc mã

| File | Vai trò |
|---|---|
| `domain/schemas.py` | Hợp đồng input: re-export `ExtractionResult` 2.0 của Module 2; `AlignmentResult` (strict, `schema_version="1.0"`) |
| `domain/extraction.py` | Đọc 2.0: evidence mà record trích dẫn, stance theo evidence link, term type từ `ABBREVIATION_OF` |
| `domain/proposal.py` | `UpdateProposal` + payload có kiểu cho từng action |
| `domain/policies.py` | `assert_no_official_mesh_mutation` — Module 6 phải gọi lại trước khi apply |
| `domain/ports.py` | Interface `KGSnapshotReader`, `ProposalLedger`, `Outbox` |
| `enrichment/decision_policy.py` | `RuleBasedDecisionPolicy` (baseline §7.3); protocol `DecisionPolicy` cho research variant |
| `enrichment/deduplicator.py` | Dedup key §7.4 + tra cứu KG |
| `enrichment/proposal_generator.py` | Lõi quyết định, idempotency, replay |
| `enrichment/service.py` | Lưu ledger + outbox |
| `configs/enrichment_policy.yaml` | Bảng chiến lược, predicate, risk (đổi gì phải tăng `policy_version`) |

## 3. Bảng quyết định

**Mention** (theo `mapping_type`, cấu hình được):

| mapping_type | Chiến lược | Kết quả cụ thể |
|---|---|---|
| `EXACT`, `SYNONYM` | link/enrich lexical | term đã là MeSH term chính thức → `NO_OP`; term đã DENOTES target → `ATTACH_EVIDENCE` (evidence mới) hoặc `NO_OP`; term tồn tại nhưng trỏ concept khác → `LINK` + cờ `POLYSEMOUS_TERM`; chưa có → `ENRICH_LEXICAL`. Target không có trong snapshot → `HUMAN_REVIEW` |
| `BROADER`, `NARROWER`, `RELATED`, `NIL` | provisional | `CREATE_PROVISIONAL` (candidate mappings giữ nguyên, **không** link); với `BROADER/NARROWER/RELATED` có đích: thêm **`LINK_RELATION`** (quan hệ có kiểu concept của mention → đích, `depends_on` = CREATE) — paper §2; đã có local concept cùng nhãn khác ID → `HUMAN_REVIEW`; batch có ứng viên tương đương (cùng surface được link EXACT/SYNONYM ở bản ghi khác, hoặc cùng nhãn khác entity type) → `HUMAN_REVIEW` (`POSSIBLE_EQUIVALENT_IN_BATCH`) |
| `AMBIGUOUS`, `COMPOSITE` | review | `HUMAN_REVIEW` (không đổi KG, giữ danh sách ứng viên) |
| target là local concept và có ứng viên local khác `EXACT/SYNONYM` | — | thêm `MERGE_LOCAL` (risk HIGH, luôn review) |

Ràng buộc nạp config: chỉ `EXACT/SYNONYM` được phép link; `EXACT/SYNONYM` không được tạo provisional.

**Description:** subject đã resolve → `ENRICH_DESCRIPTION` (dedup theo target/type/hash nội dung/ngôn ngữ); subject là concept do một `CREATE_PROVISIONAL` đang chờ tạo → `ENRICH_DESCRIPTION` trỏ thẳng ID tất định của concept đó, `depends_on` = CREATE (paper §2: thứ tự phụ thuộc); không có concept nào (review/mơ hồ) → `VERIFY_MORE` với `depends_on`; mọi evidence link đều `CONTEXT_ONLY` → `REJECT` (`UNSUPPORTED_EXTRACTION`). `description_type` lấy từ Module 2 (`DEFINITION`/`CHARACTERIZATION`).

**Claim:** chỉ có evidence `CONTEXT_ONLY` → `REJECT`; predicate ngoài tập của Module 4 → `REJECT`; modality/statement kind ngoài `storable_modalities`/`storable_statement_kinds` (vd. `HYPOTHETICAL`, `RESEARCH_QUESTION`) → `REJECT` (`ASSERTION_NOT_STORABLE`); `RECOMMENDATION` → cờ `HIGH_RISK_CLAIM`; `author_stance=REFUTES` hoặc evidence link `REFUTES` → cờ `MIXED_EVIDENCE_STANCE` (risk HIGH); endpoint là concept do CREATE đang chờ tạo → `ENRICH_CLAIM` với `depends_on`; endpoint không có concept → `VERIFY_MORE`; trùng S/P/O + polarity + modality + qualifiers → `ATTACH_EVIDENCE`/`NO_OP`; khác qualifiers hoặc khác modality → claim mới kèm `related_claim_ids`; cùng qualifiers khác polarity → claim mới kèm `conflicting_claim_ids` + cờ `POTENTIAL_CONFLICT` (risk HIGH); predicate high-risk → cờ `HIGH_RISK_CLAIM` (risk HIGH).

`risk_hint` và `review_flags` chỉ là gợi ý; Module 5 quyết định `risk_level` và trạng thái cuối.

## 3a. LLM agent: danh tính concept trước khi tạo mới (spec §7.3, paper §2; ablation A7 = không có agent)

Bật bằng `configs/enrichment_policy.agent.yaml` (mục `agent`; không có mục này = chỉ rule, dump/hash y hệt trước đây). Mã: `enrichment/agent.py`, prompt `enrichment/prompts/enrichment-agent-v1.txt`.

- **Khi nào gọi:** mention mà rule sẽ biến thành concept mới (`NIL/BROADER/NARROWER/RELATED`), concept tất định của nó chưa có trong KG và chưa có CREATE cùng nhãn/ngôn ngữ/type đang chờ (trường hợp đó là trùng cấu trúc → `NO_OP`, không hỏi agent).
- **Agent thấy:** surface, entity type, ngôn ngữ, đoạn nguồn (quote evidence + description của chính mention, dạng dữ liệu), kết quả alignment (không có điểm số), tín hiệu của rule (`rule_signals`: cùng surface đã link MeSH ở bản ghi khác của batch, cùng nhãn khác type, local concept cùng nhãn) và các local concept tìm được (`l1…`: nhãn, term đa ngôn ngữ, type, trạng thái; `PROPOSED:<status>` = concept chỉ mới có CREATE đang chờ).
- **Hành động:** `SEARCH` (tối đa N truy vấn: bản dịch vi↔zh, dạng đầy đủ, biến thể) trên chỉ mục local concept (Dice n-gram ký tự, bỏ dấu); `DECIDE`:
  - `CREATE` → `CREATE_PROVISIONAL` (+ `LINK_RELATION` như rule), reason `AGENT_NEW_CONCEPT`;
  - `SAME_AS lK` → surface thành term của concept đó (`ENRICH_LEXICAL`/`LINK`/`ATTACH_EVIDENCE`, `mapping_type=SYNONYM`), `depends_on` = CREATE nếu concept đang chờ; cờ `MODEL_ONLY_EQUIVALENCE`; description/claim của mention trỏ vào concept này (`features.agent_concept`, cũng dùng khi replay);
  - `REVIEW` → `HUMAN_REVIEW` (giữ `candidate_change` CREATE và `existing_entity_ref` = concept nghi trùng).
- **Rào chắn:** không bao giờ SAME_AS với MeSH (chỉ local concept được hiển thị; ID lạ → sửa 1 lần, bước cuối sai → lỗi); SAME_AS khác entity type → `REVIEW`; Module 5: V3 chỉ nhận căn cứ `AGENT_EQUIVALENCE_PENDING_HUMAN` cho đích local có trong decision trace, V5 luôn buộc người duyệt (`MANDATORY_REVIEW_MODEL_ONLY_EQUIVALENCE`).
- **Lỗi / ngân sách:** `on_failure: DEGRADE` (mặc định) → quyết định của rule + `AGENT_UNAVAILABLE` (được lưu và replay); `FAIL` → mention (và description/claim của nó) ở trạng thái pending, lần chạy sau quyết định lại. `max_model_calls_per_batch` giới hạn mỗi batch; câu trả lời cache theo model + prompt hash + input hash.
- **Khóa:** danh tính agent (model, prompt hash, tham số) nằm trong `config_hash` của generator → decision/idempotency key khác run chỉ-rule; replay theo `decision_key` không gọi lại model.
- **Chạy:** `run_cycles.py` / `run_live.py` với `--enrichment-policy configs/enrichment_policy.agent.yaml`; dùng chung `--llm-cache` và `--max-requests` (một ledger) với agent Module 3. Không có `--max-requests` (hoặc `--mode replay`) = chỉ cache, miss → rule.

## 4. Idempotency và cập nhật liên tục

- `decision_key` = hash(item, extraction run, alignment run, evidence fingerprints, resolution của subject/object, policy version, config hash). Nếu ledger đã có proposal cho `decision_key` → trả lại (replay), **không quyết định lại**.
- `idempotency_key` = hash(action, subject, target, payload chuẩn hóa, evidence fingerprints, policy version) — không có timestamp (§11.4). `proposal_id = uuid5(idempotency_key)`.
- `dedup_key` (chỉ action có ghi KG): nếu một proposal giống hệt đang chờ/đã áp dụng → sinh `NO_OP` với `duplicate_of_proposal_id` + `additional_evidence_ids`.
- Description/claim/relation về một provisional concept đang chờ: proposal được tạo **ngay** với `depends_on`; chữ ký resolution chỉ gồm concept, nên khi concept đã được áp dụng và Module 4 chạy lại, quyết định được replay (không quyết định lại). Module 5 chặn (không validate) proposal có dependency chưa APPLIED.
- `EnrichmentService.propose_batch(items)` dựng `BatchContext` cho cả batch (paper: kiểm tra ứng viên tương đương trong batch trước khi tạo concept); `propose()` đơn lẻ dùng batch một tài liệu. Các sự kiện của batch là một phần decision key của mention.
- `UpdateProposal.change_type` ánh xạ action về 4 loại của paper (LINK/ENRICH/CREATE/MERGE); `anchors` = π(p).

## 5. Điểm mở rộng hợp đồng cần thống nhất [ĐỀ XUẤT]

Với Module 2/3:

- Input là `ExtractionResult` 2.0 của Module 2 (đã chốt; bản 1.0 cấp chunk ở §11.2 không còn được nhận). Payload `ENRICH_CLAIM` giữ `modality`, `statement_kind`, `author_stance`, `attribution` và `qualifiers` dạng list (`type`, `value_text`, `applies_to`, `evidence_ids`); modality là một phần dedup key của claim.
- `term_type` suy ra từ link `ABBREVIATION_OF` của Module 2 (`ABBREVIATION`), mặc định `default_term_type`.
- URI concept: `mesh:<ID>` / `http://id.nlm.nih.gov/mesh/...` cho MeSH, `MEDE:LC:<UUID>` cho local concept.
- Evidence: `quote_hash` = SHA-256 của quote; offset là Unicode code point tuyệt đối trong văn bản chuẩn hóa của document version.

Với Module 5/6:

- Action mới `ATTACH_EVIDENCE` (§7.4 "chỉ bổ sung evidence" vẫn là một thay đổi đồ thị cần proposal riêng).
- Trường mới trên proposal: `decision_key`, `dedup_key`, `depends_on`, `supersedes`, `risk_hint`, `review_flags`, `decision_trace`.
- Module 6 **phải** dùng `payload.proposed_local_concept_id` làm ID khi tạo LocalConcept (để dependent tham chiếu được), và gom `additional_evidence_ids` từ các `NO_OP` có `duplicate_of_proposal_id` khi apply.

JSON Schema xuất ra trong `schemas/` (`python scripts/export_schemas.py`) — gửi cho các nhóm kia làm hợp đồng.

## 6. Chạy thử

```bash
python -m venv .venv && .venv/Scripts/python -m pip install -e ".[dev]"
.venv/Scripts/python -m pytest
.venv/Scripts/python scripts/run_enrichment.py --kg tests/fixtures/enrichment/kg_snapshot.json \
    --batch tests/fixtures/enrichment/batch_demo.json --repeat 2
```

## 7. Việc tiếp theo

- Repository PostgreSQL cho ledger/outbox (bảng `update_proposals`, `outbox_events` §10.6, thêm cột ở §5) và `KGSnapshotReader` trên Neo4j.
- Worker tiêu thụ `alignment.completed` và `kg.update.applied` (chạy lại item có `depends_on` vừa được áp dụng).
- Research variant của `DecisionPolicy` (utility §7.3) + so sánh với baseline trên cùng input nhờ `decision_trace.features`.
- Dedup mô tả gần nghĩa (hiện chỉ so hash nội dung chuẩn hóa) — có thể thêm LLM/embedding judge sau khi có tập nhãn.
- Agent: mở rộng sang ngữ cảnh claim (xung đột thật vs khác điều kiện; cần `ClaimView` mang qualifiers dạng text) và description gần nghĩa; đánh giá agent với model thật so với rule (A7) trên tập dev có nhãn danh tính concept.


## Local layer output groups and language scope (2026-11-26, docs/local-layer-design.md)

Proposals fall into two groups (`UpdateProposal.output_group`): information objects (LINK / ENRICH_LEXICAL =
alias, ENRICH_DESCRIPTION, ENRICH_CLAIM, ATTACH_EVIDENCE on such an object) and the local concept graph
(CREATE_PROVISIONAL, LINK_RELATION, MERGE_LOCAL, ATTACH_EVIDENCE on a local concept). Evidence alone never
creates a concept: the action table of the design (alias / description / claim / new concept / relation /
new evidence / exact duplicate / ambiguous) is the existing decision policy. Language scope: the agent's
local-concept index only holds concepts of the mention's language (prompt `enrichment-agent-v2`, no VI↔ZH
translation); MERGE_LOCAL and LINK_RELATION are only proposed within one language; ENRICH_CLAIM carries the
claim's `language`. Policy versions: `enrichment-policy-v4`, `enrichment-policy-v4-agent2`.
