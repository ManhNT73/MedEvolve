# Module 4 — Enrichment Agent (MVP, rule-based baseline)

Tham chiếu spec: §7 (nhiệm vụ, action space, policy, dedup), §11.2–§11.4 (hợp đồng), §13.2 (idempotency), §14 (kịch bản), §15.3 (risk).

## 1. Ranh giới

- **Input:** `ExtractionResult` (Module 2) + các `AlignmentResult` của từng mention (Module 3) + **một** KG snapshot cố định cho cả batch + proposal ledger.
- **Output:** các `UpdateProposal` nguyên tử (trạng thái `READY_FOR_VALIDATION`) + event `proposal.created` qua outbox.
- **Không làm:** không ghi KG, không quyết định accept/reject cuối cùng (Module 5), không gọi LLM ở MVP.

Vì Module 4 chỉ phụ thuộc vào hợp đồng dữ liệu, có thể phát triển và kiểm thử trước khi Module 1–3 có code: dùng fixture JSON (`tests/fixtures/enrichment/`) và bản in-memory (`persistence/memory.py`).

## 2. Cấu trúc mã

| File | Vai trò |
|---|---|
| `domain/schemas.py` | Hợp đồng input: `ExtractionResult`, `AlignmentResult` (strict, `schema_version="1.0"`) |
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
| `BROADER`, `NARROWER`, `RELATED`, `NIL` | provisional | `CREATE_PROVISIONAL` (candidate mappings giữ nguyên, **không** link); đã có local concept cùng nhãn khác ID → `HUMAN_REVIEW` |
| `AMBIGUOUS`, `COMPOSITE` | review | `HUMAN_REVIEW` (không đổi KG, giữ danh sách ứng viên) |
| target là local concept và có ứng viên local khác `EXACT/SYNONYM` | — | thêm `MERGE_LOCAL` (risk HIGH, luôn review) |

Ràng buộc nạp config: chỉ `EXACT/SYNONYM` được phép link; `EXACT/SYNONYM` không được tạo provisional.

**Description:** subject đã resolve → `ENRICH_DESCRIPTION` (dedup theo target/type/hash nội dung/ngôn ngữ); chưa resolve → `VERIFY_MORE` với `depends_on`; không evidence → `REJECT`.

**Claim:** không evidence / `UNSUPPORTED_EXTRACTION` → `REJECT`; predicate ngoài tập MVP → `REJECT`; endpoint chưa resolve → `VERIFY_MORE`; trùng S/P/O + polarity + qualifiers → `ATTACH_EVIDENCE`/`NO_OP`; khác qualifiers → claim mới kèm `related_claim_ids`; cùng qualifiers khác polarity → claim mới kèm `conflicting_claim_ids` + cờ `POTENTIAL_CONFLICT` (risk HIGH); predicate high-risk → cờ `HIGH_RISK_CLAIM` (risk HIGH).

`risk_hint` và `review_flags` chỉ là gợi ý; Module 5 quyết định `risk_level` và trạng thái cuối.

## 4. Idempotency và cập nhật liên tục

- `decision_key` = hash(item, extraction run, alignment run, evidence fingerprints, resolution của subject/object, policy version, config hash). Nếu ledger đã có proposal cho `decision_key` → trả lại (replay), **không quyết định lại**.
- `idempotency_key` = hash(action, subject, target, payload chuẩn hóa, evidence fingerprints, policy version) — không có timestamp (§11.4). `proposal_id = uuid5(idempotency_key)`.
- `dedup_key` (chỉ action có ghi KG): nếu một proposal giống hệt đang chờ/đã áp dụng → sinh `NO_OP` với `duplicate_of_proposal_id` + `additional_evidence_ids`.
- Description/claim chờ một provisional concept: khi Module 6 áp dụng concept đó và Module 4 chạy lại với snapshot mới, resolution thay đổi → quyết định mới (`ENRICH_DESCRIPTION`/`ENRICH_CLAIM`) với `supersedes` trỏ về `VERIFY_MORE` cũ.

## 5. Điểm mở rộng hợp đồng cần thống nhất [ĐỀ XUẤT]

Với Module 2/3:

- `Mention.term_type` (tùy chọn), `DescriptionCandidate.description_type` (tùy chọn).
- Schema `ClaimCandidate` (spec §11.2 để `claims: []`): `subject_mention_id`, `predicate`, `object_mention_id`, `polarity`, `qualifiers`, `evidence_ids`, `extraction_status`.
- URI concept: `mesh:<ID>` / `http://id.nlm.nih.gov/mesh/...` cho MeSH, `MEDE:LC:<UUID>` cho local concept.
- `text_hash` của evidence là SHA-256 hex thật; offset là Unicode code point.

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
