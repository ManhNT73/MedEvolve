# Module 6 — KG Evolution Service (MVP, deterministic writer)

Tham chiếu spec: §9 (ranh giới, quy tắc cứng, lịch sử, MeSH theo phiên bản, kiểu cập nhật), §10.2–§10.7 (mô hình graph), §11.6 (`UpdateApplied`), §12.1–§12.4 (event, apply endpoint, phân quyền), §13.2–§13.4 (idempotency, stale snapshot, rollback), §14 (kịch bản), §16.3 `evolution:`, §16.5 (pseudocode apply), §18 (test), §19 M5, §21.3 (checklist trước khi apply).

## 1. Ranh giới

- **Input:** event `proposal.accepted` (Module 5) hoặc lời gọi apply (§12.3) với `expected_kg_revision`, `validation_run_id`, `Idempotency-Key`; event `kg.revalidation.requested` (Module 5, §14.4); review task `requires_compensation` (Module 5, §8.5); bản phát hành MeSH mới (`MeshSnapshot`, §9.4).
- **Output:** commit lên graph projection (revision +1 mỗi lần), bản ghi `update_events` (§9.3, before/after + inverse patch), trạng thái proposal `APPLYING → APPLIED` (hoặc `APPLY_FAILED`/`MANUAL_RECOVERY`), audit entry, event `kg.update.applied` (§11.6), `kg.apply.conflict` [ĐỀ XUẤT] và `mesh.snapshot.updated` qua outbox.
- **Không làm:** không gọi LLM, không sinh Cypher tự do; không sửa proposal; không quyết định accept/reject (Module 5); không ghi MeSH chính thức ngoài job import MeSH; không xóa gì (rollback/rút nguồn = đổi trạng thái).

Như Module 4–5, Module 6 chỉ phụ thuộc hợp đồng dữ liệu và chạy trên store in-memory (`persistence/graph_memory.py` đứng thay Neo4j, `persistence/memory.py` đứng thay PostgreSQL).

## 2. Cấu trúc mã

| File | Vai trò |
|---|---|
| `domain/evolution.py` | Từ vựng graph (§10.2–§10.3: `NodeLabel`, `EdgeType`), `RecordStatus`, `PatchOp`, `UpdateEvent` (§9.3), `UpdateApplied` (§11.6), `ApplyConflict`, `MeshSnapshotUpdated`, `ApplyResult` (§12.3 → HTTP 200/409/422/403) |
| `persistence/graph_memory.py` | `InMemoryGraphStore`: projection có thuộc tính, commit nguyên tử + idempotent theo `update_event_id`, footprint mỗi commit, lịch sử để dựng lại mọi revision; `GraphSnapshot` = `KGSnapshotReader`/`AlignmentKGReader` cho Module 3–5 |
| `evolution/patch_builder.py` | Proposal → patch (§9.5), guard MeSH/provenance/DENOTES trên patch, `read_keys_for` (những gì validation đã đọc), `inverse_patch` |
| `evolution/service.py` | `KGEvolutionService`: apply (§16.5), consumer `proposal.accepted`, `compensate` (§13.4), `handle_revalidation_requested` (§14.4), `reconcile` (§13.2 bước 5) |
| `evolution/mesh_sync.py` | `MeshSyncService`: import revision MeSH riêng (§9.4), chỉ role `mesh_sync_service` |
| `evolution/queries.py` | `GraphQueries`: concept, chuỗi evidence, revision, update events — ở revision bất kỳ (§12.2 read API) |
| `evolution/config.py`, `configs/evolution_policy.yaml` | Chính sách (đổi gì phải tăng `policy_version`) |
| `domain/ports.py` | Thêm `UpdateEventRepository` |

## 3. Mô hình graph (§10.2–§10.3)

Node khóa theo `(label, id chuẩn hóa)` — tương ứng các unique constraint §10.7; edge khóa theo `(type, nguồn, đích)`. Không có thao tác nào tạo bản sao của bản ghi lẽ ra là duy nhất.

| Action (§9.5) | Patch |
|---|---|
| `ENRICH_LEXICAL` | `LexicalTerm` mới (`MEDE:LT:<uuid5(surface_norm, lang)>`) + `DENOTES {mapping_type, mapping_status=ACCEPTED}` → target |
| `LINK` | `DENOTES` từ term đã có → target; gộp evidence vào term |
| `ENRICH_DESCRIPTION` | `Description` (`MEDE:DESC:<uuid5(proposal)>`) + `DESCRIBES` → concept. `official_scope_note` không bao giờ bị đụng |
| `ENRICH_CLAIM` | `MedicalClaim` (`MEDE:CLAIM:<uuid5(proposal)>`, đủ trường §10.4: qualifiers, polarity, modality, statement kind, author stance, `epistemic_status`, `validation_status`) + `ABOUT_SUBJECT/ABOUT_OBJECT`; evidence theo stance → `SUPPORTED_BY`/`REFUTED_BY`/`HAS_CONTEXT`; `POTENTIALLY_RELATED`/`POTENTIALLY_CONFLICTING` (§14.3) |
| `CREATE_PROVISIONAL` | `LocalConcept(status=PROVISIONAL)` với **đúng** `payload.proposed_local_concept_id` + `LexicalTerm` nhãn (`DENOTES` theo đồng nhất nhãn, `mapping_status=PROVISIONAL`) + `CANDIDATE_MATCH {status=UNCONFIRMED, score, semantic_relation}` tới các ứng viên — không bao giờ `DENOTES` tới MeSH |
| `LINK_RELATION` | `CONCEPT_RELATION {relation ∈ BROADER/NARROWER/RELATED, mapping_status=ACCEPTED}` từ concept của mention tới đích (paper §2); không bao giờ `DENOTES` |
| `MERGE_LOCAL` | concept bị gộp → `record_status=MERGED`, `SUPERSEDED_BY` → survivor; mọi `DENOTES/DESCRIBES/ABOUT_*` và `CONCEPT_RELATION` (cả hai đầu) được chuyển: cạnh cũ giữ lại (`MERGED`, `redirected_to`), cạnh mới có `redirected_from` |
| `ATTACH_EVIDENCE` | thêm evidence vào entity + cạnh evidence |

Mọi node/edge local có `origin=MEDEVOLVE`, `proposal_id`, `update_event_id`, `validation_run_id`, `record_status` và `evidence_ids`. Provenance (§10.3): `(:Evidence)-[:PART_OF]->(:DocumentVersion)-[:PUBLISHED_BY]->(:Source)`; Evidence lưu offset code point + `quote_hash`, **không** lưu nguyên văn quote (chờ D10). `NO_OP` trùng lặp đã `ACCEPTED` được gom `additional_evidence_ids` khi apply (hợp đồng Module 4), ghi vào `merged_duplicate_proposal_ids`.

`record_status`: `ACTIVE`, `NEEDS_REVALIDATION`, `RETRACTED_BY_SOURCE`, `ROLLED_BACK`, `MERGED`, `DEPRECATED`, `OBSOLETE` (chỉ MeSH). Reader cho Module 3–5 chỉ thấy `ACTIVE` + `NEEDS_REVALIDATION` (bản ghi đang bị xem lại vẫn hiện để không ai đề xuất trùng); bản ghi đã rút/rollback chỉ còn trong lịch sử.

**Redirect (paper §2):** proposal quyết định trước một MERGE vẫn tham chiếu ID đã nghỉ; `PatchBuilder._require_concept` đi theo chuỗi `merged_into` tới concept sống sót, bản ghi mới mang ref đã resolve, `UpdateEvent.reason` ghi redirect. Reader cho Module 3–5 có `resolve_concept`; fixture có thêm `concept_relations` và `redirects`.

**Statement view và bất biến (paper §2):** `evolution/statements.py` chiếu đồ thị thành statement (subject, predicate, object, provenance) cho lớp M (`MESH:<snapshot>`) và H (`EVIDENCE:<anchor>`), tính Δ⁺/Δ⁻ của mỗi hành động. `evolution/invariants.py`: `MESH_MUTATED`, `LAYER_OVERLAP`, `ANCHOR_INVALID`, `REDIRECT_INCONSISTENT`; `orchestration.CycleRunner` chạy sau mỗi hành động được chấp nhận.

## 4. Apply (§12.3, §16.5)

Thứ tự kiểm tra — mỗi bước fail trả mã tương ứng, không ghi gì:

1. Role `kg_writer` (403); `Idempotency-Key` = `proposal.idempotency_key` (422).
2. Đã có APPLY cho proposal → trả lại update event cũ (200). Nếu graph đã commit mà `update_events` chưa có (crash giữa hai store) → hoàn tất trước rồi trả (§13.2 bước 6).
3. Proposal ở `ACCEPTED`/`APPROVED_BY_HUMAN` (hoặc đang `APPLYING`/`APPLY_FAILED` để tiếp tục) và là action ghi KG (422).
4. `validation_run_id` là run **mới nhất** của proposal, đúng idempotency key, có audit entry chuyển sang trạng thái được phép với chính run đó, `kg_revision_validated == expected_kg_revision`, cùng MeSH snapshot (422). Run cũ hơn → `STALE_VALIDATION_RUN` (event của run mới sẽ tới).
5. **Optimistic concurrency (§13.3):** MeSH snapshot của graph khác → 409. Graph mới hơn `expected_kg_revision`:
   - `STRICT`: luôn 409.
   - `REBASE_IF_DISJOINT` (mặc định): mỗi commit lưu *footprint* — các khóa tra cứu mà nó có thể làm đổi kết quả (`lex:<surface>|<lang>`, `concept:…`, `desc:<target>|<lang>`, `claim:<S>|<P>|<O>`, `lclabel:…`, `entity:…`; import MeSH = `*`). Nếu không commit nào sau revision đã validate chạm khóa mà V3/V6 đã đọc cho proposal này (`read_keys_for`) thì kết quả validation không thể khác → apply, ghi `rebased_from_revision`. Ngược lại 409 kèm `overlapping_keys`.
   409 phát `kg.apply.conflict` [ĐỀ XUẤT]; proposal giữ nguyên `ACCEPTED`; Module 5 gọi `validate(..., reason="apply.409")` trên snapshot mới → run mới, `proposal.accepted` mới. Phê duyệt của người được giữ nếu không có lý do review mới (logic Module 5).
6. Patch dựng trên graph hiện tại; guard chạy lại: `assert_no_official_mesh_mutation` trên bản lưu, payload đúng contract, patch không chạm `MeSHRecord/MeSHTerm/HAS_TERM`, bản ghi local có origin + evidence, `DENOTES` chỉ với `EXACT/SYNONYM` (§9.2 quy tắc 4). Precondition không còn đúng (target biến mất, trùng xuất hiện) → 409. Vi phạm bất biến → `APPLYING → APPLY_FAILED → MANUAL_RECOVERY` + 422 (không retry vô hạn).
7. `ACCEPTED → APPLYING` (audit) → commit nguyên tử, khóa `update_event_id = uuid5(proposal_id)` → `update_events` → `APPLYING → APPLIED` (audit) → `kg.update.applied`. Lỗi ghi graph → `APPLY_FAILED`, event **không** ACK; quá `max_apply_attempts` → `MANUAL_RECOVERY`.

`handle_proposal_accepted` chỉ đánh dấu event đã xử lý khi kết quả là cuối cùng (mọi outcome trừ `FAILED`).

## 5. Lịch sử, rollback, nguồn đính chính

- **`UpdateEvent` (§9.3):** `cycle_index`/`cycle_step` = phiên bản đồ thị `(t, j)` của paper khi apply chạy trong chu kỳ (`apply(..., graph_version=(t, j))`); `update_event_id`, `proposal_id`, `graph_revision_before/after`, `action`, `target_ref_after`, `patch` (đã resolve, mỗi op có `before`), `inverse_patch`, `evidence_ids`, `source_ids`, `document_version_ids`, `validated_by`, `validation_run_id`, `review_task_id`, `applied_by`, `actor_role`, `idempotency_key`, `model_config_hash`, `mesh_snapshot_id`, `writer_version`, `policy_version`, `applied_at`. Một APPLY cho mỗi proposal (UNIQUE `proposal_id` như §10.6).
- **Lịch sử graph:** store giữ trạng thái gốc + mọi commit → `graph.snapshot(revision)` dựng lại graph ở revision bất kỳ (E2E-05, thực nghiệm temporal §17.5).
- **Rollback (§13.4):** `compensate(proposal_id, reason, actor)` = commit mới (`COMPENSATION`) áp `inverse_patch`: bản ghi được tạo → `ROLLED_BACK`, thuộc tính bị ghi đè → giá trị cũ. Evidence không bị xóa. Nếu rollback một concept, các claim/description/DENOTES phụ thuộc → `NEEDS_REVALIDATION` (không tự gộp sang concept khác). Nếu một cập nhật sau đã đổi chính trường cần hoàn tác → `CompensationConflict` (cần người). Idempotent; proposal vẫn `APPLIED` (lịch sử). `reconcile` tự rollback các proposal có review task hậu kiểm `requires_compensation`.
- **Nguồn đính chính/rút bài (§14.4):** `kg.revalidation.requested` → commit `STATUS_CHANGE`: bản ghi do proposal tạo → `RETRACTED_BY_SOURCE` (nếu mọi evidence của nó thuộc version bị rút) hoặc `NEEDS_REVALIDATION`; cạnh evidence của version đó, node `Evidence` và `DocumentVersion` đổi `validity_status` — không xóa. Proposal đang `APPLYING` → hoãn (không ACK).

## 6. MeSH theo phiên bản (§9.4)

`MeshSyncService.import_snapshot(new, actor_id, role=mesh_sync_service)`:

1. Snapshot mới đã được nạp và ghim (`source_digest`).
2. `diff(new)` so với projection trong graph: `removed`, `deactivated`, `terms_changed`, `tree_changed`, `added`.
3. Một import revision riêng (`MESH_IMPORT`, `allow_official`), cập nhật `mesh_snapshot_id` của graph.
4–5. Cạnh local trỏ tới record bị đổi (`DENOTES`, `CANDIDATE_MATCH`, `DESCRIBES`, `ABOUT_*`) được gắn `mapping_review_status=NEEDS_REVIEW` (record bị xóa/ngừng hiệu lực → cạnh `NEEDS_REVALIDATION`); **không** remap.
6. Record bị bỏ → `OBSOLETE`, vẫn còn; `graph.snapshot(revision_trước_import)` cho lại đúng snapshot cũ.

Phát `mesh.snapshot.updated` (danh sách `affected_local_refs` cho revalidation của Module 3) và `kg.update.applied`. Proposal quyết định trên snapshot cũ → 409 `MESH_SNAPSHOT_CHANGED`; revalidation của Module 5 sẽ reject (`MESH_SNAPSHOT_MISMATCH`) → cần align lại. Import cùng release hai lần → một revision.

## 7. Điểm mở rộng hợp đồng cần thống nhất [ĐỀ XUẤT]

- Topic mới `kg.apply.conflict` (409 dạng event) và trường `update_kind` trên `kg.update.applied` (APPLY / COMPENSATION / STATUS_CHANGE / MESH_IMPORT) — Module 4 nên chỉ chạy lại item có `depends_on` khi `update_kind=APPLY`.
- Role mới `mesh_sync_service` trong `ActorRole` (§12.4 đã nêu, trước đây chưa có trong code).
- `UpdateEvent` thêm `rebased_from_revision`, `merged_duplicate_proposal_ids`, `compensates_update_event_id`, `trigger_event_id`, `kind`.
- ID local: `MEDE:LT:` (term, theo surface+lang), `MEDE:DESC:` / `MEDE:CLAIM:` (theo proposal), `MEDE:LC:` (Module 4).
- Một snapshot MeSH hiện hành trong graph + lịch sử revision (thay cho khóa tổ hợp `(mesh_snapshot_id, mesh_uri)` của §10.7). Khi chuyển sang Neo4j cần chọn: một DB/namespace mỗi snapshot hay khóa tổ hợp.

JSON Schema: `schemas/update_event.schema.json`, `update_applied.schema.json`, `apply_conflict.schema.json`, `mesh_snapshot_updated.schema.json`.

## 8. Chạy thử

```bash
.venv/Scripts/python -m pytest tests/unit/evolution tests/e2e/test_evolution_pipeline.py
# 4 -> 5 -> 6 trên demo batch; --approve-all thay chuyên gia; --repeat 2 để thấy idempotency
.venv/Scripts/python scripts/run_evolution.py --kg tests/fixtures/enrichment/kg_snapshot.json \
    --batch tests/fixtures/enrichment/batch_demo.json --upstream tests/fixtures/validation/upstream_demo.json \
    --auto-accept-tier TIER_DEMO_TRUSTED --approve-all dr_demo --repeat 2 [--out-kg out/kg_after.json]
```

Với `stale_revision_policy: STRICT` cùng lệnh cho ra đúng accepted graph đó (mỗi apply sau cái đầu đi qua 409 → revalidate → apply).

## 9. Việc tiếp theo

- Adapter PostgreSQL (`update_events`, `kg_revisions`, outbox trong cùng transaction với status) và Neo4j (`MERGE` theo ID chuẩn hóa, node `UpdateEvent` với constraint §10.7 làm "applied_events"), worker outbox.
- HTTP layer cho `POST /v1/update-proposals/{id}/apply`, `GET /v1/concepts/{id}`, `/v1/claims/{id}/evidence`, `/v1/kg/revisions/{id}`, `/v1/update-events` bọc `KGEvolutionService`/`GraphQueries`.
- Consumer trong Module 4 cho `kg.update.applied` (chạy lại item có `depends_on`) và trong Module 5 cho `kg.apply.conflict`; Module 3 cho `mesh.snapshot.updated` (`alignment.revalidation.affected_alignments`).
- Chốt D5 (khi nào LocalConcept được nâng khỏi `PROVISIONAL`), D10 (lưu quote trong graph), D11/D12 và ghi vào `docs/decision-log.md`.


## Local layer writes and read side (2026-11-26, docs/local-layer-design.md)

The patch writes information objects (alias = LexicalTerm + DENOTES edge with `info_kind=ALIAS`, `language`,
`target_ref`; Description and MedicalClaim nodes with `info_kind` and `language`) or the local concept graph.
CREATE_PROVISIONAL stores the MeSH-compatible record (`record_type: LOCAL`, `concepts[{preferred, terms[],
scope_note}]`, `tree_numbers: []`). The language scope is re-checked on the patch (`PatchInvalid`
`LANGUAGE_PAIR_NOT_ALLOWED` / `MERGE_ACROSS_LANGUAGES` / `LOCAL_CONCEPT_LANGUAGE_NOT_ALLOWED`); CANDIDATE_MATCH
edges only go to MeSH or same-language local concepts; MERGE carries `target_ref` of moved aliases to the
survivor. `check_language_scope` (`LANGUAGE_SCOPE_VIOLATED`) runs with the other graph invariants.
`GraphQueries.concept_view(id)` returns a `ConceptView` (MeSH record or `LocalConceptRecord` — accepted
same-language aliases as further terms, an accepted DEFINITION as scope note — plus `local_information`
{aliases, descriptions, claims} and allowed links); `export_local_layer()` lists every concept the local
layer says something about.
