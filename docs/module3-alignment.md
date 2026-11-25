# Module 3 — Alignment Agent (MVP: hybrid retrieval + adjudication có thể abstain)

Tham chiếu spec: §2.1 (cấu trúc MeSH), §6 (alignment), §9.4 (cập nhật MeSH), §10.5 (`alignment_runs`, `mapping_candidates`), §11.3 (`AlignmentResult`), §12.1 (event), §13.2 (idempotency), §14.2/§14.5 (kịch bản B, E), §15.1 (tín hiệu tách rời), §16.3 (`alignment:`), §17.3–§17.4 (baseline, metrics), §18 (test), §19 M3.

## 1. Ranh giới

- **Input:** mention + ngữ cảnh + entity type + ngôn ngữ, **một** MeSH snapshot đã ghim và **một** KG revision cố định cho cả batch. Upstream là `ExtractionResult` **2.0** của Module 2 (cấp document) — cùng contract mà Module 4 nhận. Consumer phải gọi `medevolve.extraction.contracts.validate_completed(...)` trước, rồi `AlignmentService.consume_extraction_completed(...)` hoặc `align_document_extraction(result, document_text=...)`.
- **Output:** một `AlignmentResult` (§11.3, schema 1.0 + trường [ĐỀ XUẤT] ở §7) cho mỗi mention, bản ghi run kèm trace, và event `alignment.completed` qua outbox.
- **Không làm:** không ghi KG, không sửa MeSH, không tạo `LocalConcept` (đó là đề xuất `CREATE_PROVISIONAL` của Module 4), không quyết định novelty, không biến similarity thành `EXACT`.

## 2. Cấu trúc mã

| File | Vai trò |
|---|---|
| `mesh/models.py` | Bản ghi MeSH gốc: `MeshRecord` (DESCRIPTOR/SCR), `MeshConcept` (preferred + quan hệ NRW/BRD/REL), `MeshTerm`, tree numbers, `MeshSnapshotManifest` (digest) |
| `mesh/snapshot.py` | `MeshSnapshot` chỉ đọc; `load_mesh_json` (fixture), `load_nlm_xml` (desc/supp XML của NLM, stream), `kg_mesh_records` (chiếu sang KG fixture), `diff_snapshots` |
| `alignment/inputs.py` | `AlignmentRequest` + adapter từ `ExtractionResult` 2.0; ngữ cảnh theo code point |
| `alignment/retrieval.py` | Stage 1: `CandidateIndex` (exact/alias, lexical, embedding), RRF, provenance |
| `alignment/embedding.py` | `Embedder` + client `/embeddings` tương thích OpenAI (tắt mặc định) |
| `alignment/adjudication.py` | Stage 2: `RuleAdjudicator` (baseline B3) + `enforce_invariants` |
| `alignment/agent.py` | `LLMAlignmentAgent` (B4): vòng SEARCH/DECIDE có giới hạn |
| `alignment/service.py` | `AlignmentService`: key, replay, lưu, event, consumer at-least-once |
| `alignment/revalidation.py` | MeSH đổi bản → alignment cần xem lại (không tự remap) |
| `alignment/evaluation.py` | Metrics §17.4 + chạy trên gold §17.2 |
| `alignment/prompts/alignment-agent-v1.txt` | Prompt agent (hash ghi vào mọi step) |
| `configs/alignment_policy.yaml` | Chính sách (đổi gì phải tăng `policy_version`) |
| `llm.py` | Client OpenRouter + cache dùng chung với Module 5 (tách từ `validation/judge.py`, tên cũ vẫn re-export) |

## 3. Stage 1 — truy xuất ứng viên

Index dựng **một lần mỗi batch** trên MeSH snapshot + lớp local của KG revision:

| Nguồn index | Vai trò (`EntryRole`) |
|---|---|
| Term thuộc concept preferred của Descriptor/SCR | `RECORD_PREFERRED` hoặc `PREFERRED_CONCEPT_TERM` |
| Term thuộc concept không preferred | `SUBORDINATE_CONCEPT_TERM` + quan hệ NRW/BRD/REL |
| `LexicalTerm` đã accepted trong KG | `LOCAL_ALIAS` (+ số concept nó DENOTES) |
| Nhãn `LocalConcept` (status ∈ `local_concept_statuses`) | `LOCAL_LABEL` |

Record inactive và record type không nằm trong `candidate_record_types` không bao giờ là ứng viên.

| Method | Cách làm | Ghi chú |
|---|---|---|
| `exact_alias` | Khớp `match_key` (NFKC + casefold + bỏ dấu câu rìa) | Bắt buộc; mọi exact hit luôn được đưa vào adjudication |
| `lexical` | Gập dấu VI (chỉ là ứng viên, **không** là bằng chứng exact) + BM25 trên n-gram ký tự (VI theo âm tiết, ZH không khoảng trắng), xếp lại bằng Dice ≥ `min_similarity` | Ngưỡng chưa hiệu chỉnh |
| `embedding` | Cosine ≥ `min_cosine` qua `Embedder` | Tắt cho tới khi chốt model (D8) |

Kết quả các method/query được hợp nhất bằng **reciprocal rank fusion**; giá trị lưu vào `retrieval_score` chỉ để xếp hạng, không phải xác suất. Mỗi ứng viên giữ `methods`, `method_scores`, `matched_surface`, và toàn bộ `MatchEvidence` (method, query, origin, term khớp).

Query gồm surface của mention (`MENTION`) và các surface Module 2 nối bằng `ABBREVIATION_OF`/`COREFERS_TO` (`EXPANSION`). Chỉ hai loại này được coi là **bằng chứng định danh**; query do agent tự viết (`AGENT_SEARCH`) chỉ là truy xuất.

## 4. Stage 2 — phân xử

### 4.1. Baseline luật (`adjudication.kind: rule`, B3)

| Mention khớp exact với… | Quan hệ ứng viên | `mapping_type` |
|---|---|---|
| Term preferred của record / nhãn local concept | `EXACT` | `EXACT` |
| Term khác của concept preferred / alias local chỉ trỏ 1 concept | `SYNONYM` | `SYNONYM` |
| Term của concept con NRW/BRD/REL | `NARROWER`/`BROADER`/`RELATED` | cùng nhãn, **không** link |
| Term thuộc ≥ 2 record tương đương | — | `AMBIGUOUS` + review |
| Term khớp nhưng nhóm cây MeSH trái entity type | `RELATED` | `AMBIGUOUS` + review |
| Chỉ có ứng viên lexical/embedding | `UNKNOWN` | `unverified_candidates_mapping` (mặc định `AMBIGUOUS`; loader cấm `EXACT/SYNONYM`) |
| Không có ứng viên | — | `NIL` (không gán ID) |

### 4.2. LLM agent (`adjudication.kind: llm_agent`, B4)

- Mỗi step model trả **một** JSON: `SEARCH` (≤ `max_queries_per_search` truy vấn ngắn, chạy qua chính `CandidateIndex`, không ra web) hoặc `DECIDE` (`mapping_type`, ứng viên chọn, quan hệ + certainty cho từng ứng viên, lý do ngắn, điểm chưa chắc). Step cuối chỉ nhận `DECIDE`.
- Ứng viên được gọi bằng ID cục bộ `c1…cN` → model không bịa được URI. Thẻ ứng viên có nhãn, term, concept con, tree number, cha, scope note, method tìm ra; **không có điểm retrieval**.
- Nguồn đi trong trường JSON `mention.context`; prompt nói rõ đây là dữ liệu, bỏ qua chỉ dẫn bên trong.
- Output sai (JSON hỏng, ID lạ, quyết định tự mâu thuẫn) được phản hồi để sửa một lần trong giới hạn `max_steps`; ở step cuối, mâu thuẫn được `enforce_invariants` hạ cấp thay vì chấp nhận.
- Mỗi step lưu model, version trả về, temperature, prompt version + hash, input hash, output thô/đã parse, usage. Không lưu chuỗi suy luận ẩn. Cache theo model + prompt + input; chỉ cache câu trả lời hợp lệ. `CallBudget` giới hạn số call mỗi batch.
- Lỗi provider/hết budget → `AlignmentFailure(retryable=True)`; `on_failure: DEGRADE` thì dùng phán quyết luật + `alignment_status=DEGRADED` + review.

### 4.3. Bất biến (chạy trên mọi phán quyết, chỉ làm yếu đi)

| Điều kiện | Hệ quả |
|---|---|
| `NIL/AMBIGUOUS/COMPOSITE` | Không có target |
| `EXACT/SYNONYM` mà ứng viên được chọn không được phán EXACT/SYNONYM, hoặc ≥ 2 ứng viên tương đương | `AMBIGUOUS` + review |
| `EXACT/SYNONYM` trái nhóm cây với entity type (chỉ khi biết chắc) | `AMBIGUOUS` + review |
| `EXACT/SYNONYM` không có Term/alias khớp surface (chỉ dựa vào model) | giữ nhãn, `requires_review` (`review_model_only_equivalence`) |
| `NIL` mà ngôn ngữ mention không có term chính thức và không chạy truy xuất xuyên ngôn ngữ | `requires_review` + `CROSS_LINGUAL_RETRIEVAL_UNAVAILABLE` |
| Ngôn ngữ ngoài `supported_languages` (vd. `mixed`) | `requires_review` |

## 5. Idempotency, event, lỗi

- `alignment_key` = hash(fingerprint request (surface, type, ngôn ngữ, context, expansions, hints), digest MeSH + KG revision + cấu hình retrieval + embedder, identity adjudicator (model/prompt hash/…), `policy_version`, hash cấu hình). `alignment_run_id = uuid5(alignment_key)`. Cùng key → trả bản đã lưu, **không gọi model**. KG revision mới hoặc MeSH mới → run mới.
- `alignment.completed` chỉ phát khi mọi mention của extraction run có kết quả; `event_id` sinh từ extraction run + tập run ID nên phát lại là trùng.
- `consume_extraction_completed` bỏ qua event đã xử lý; chỉ đánh dấu xử lý khi batch đầy đủ, nên lỗi một phần được làm lại khi event được giao lại (run đã lưu replay, không tốn call).

## 6. MeSH snapshot

- Giữ loại bản ghi và định danh gốc (Descriptor `D…`, SCR `C…`), concept preferred/không preferred và quan hệ, term theo ngôn ngữ/nguồn. SCR thừa hưởng tree number của descriptor `HeadingMappedTo`.
- `MeshSnapshotManifest.source_digest` ghim nội dung (hash file XML hoặc JSON chuẩn hóa). `AlignmentService` từ chối chạy nếu `mesh.snapshot_id ≠ kg.mesh_snapshot_id`.
- Không có hàm ghi. Bản dịch zh/vi (nếu có giấy phép, D10) nạp dưới dạng term có `lang` và `source`; fixture dùng `FIXTURE_TRANSLATION`.
- Bản MeSH mới: `diff_snapshots` + `affected_alignments` liệt kê run có target bị xóa/inactive, đổi term/cây, hoặc mention NIL/AMBIGUOUS nay khớp term mới. Không tự chuyển mapping; chạy lại trên snapshot mới tạo run mới, run cũ giữ cho benchmark theo thời gian.

## 7. Mở rộng hợp đồng cần thống nhất [ĐỀ XUẤT]

Với Module 4/5 (đã thêm, đều tùy chọn nên fixture cũ vẫn hợp lệ; `schemas/alignment.schema.json` đã xuất lại):

- `AlignmentCandidate`: `record_type`, `label`, `matched_surface`, `methods`, `method_scores`, `retrieval_rank`, `adjudication_certainty` (HIGH/MEDIUM/LOW, tách khỏi `retrieval_score`).
- `AlignmentResult`: `extraction_run_id`, `alignment_status` (ADJUDICATED/ABSTAINED/DEGRADED), `adjudicator`, `alignment_key`, `reason_codes`, `uncertainty_notes`; contract nay cấm ứng viên trùng `target_uri`.
- Event `alignment.completed` (`schemas/alignment_completed.schema.json`).
- Port `AlignmentKGReader` (liệt kê lexical term/local concept), `AlignmentRepository`; `LocalConceptView.preferred_label`; `ChatCompletion.usage`.

**Tích hợp M2 → M3 → M4:** Module 4/5 đã nâng lên `ExtractionResult` 2.0, nên cùng một kết quả của Module 2 đi qua Module 3 và Module 4 không cần chuyển đổi; contract 1.0 cấp chunk đã bị bỏ.

## 8. Chạy thử

```bash
.venv/Scripts/python -m pytest tests/unit/alignment tests/e2e/test_alignment_pipeline.py
.venv/Scripts/python scripts/run_alignment.py --mesh tests/fixtures/alignment/mesh_snapshot.json \
    --kg tests/fixtures/alignment/kg_snapshot.json --batch tests/fixtures/alignment/batch_demo.json --repeat 2 --enrich
.venv/Scripts/python scripts/evaluate_alignment.py --gold tests/fixtures/alignment/gold_dev.json \
    --mesh tests/fixtures/alignment/mesh_snapshot.json --kg tests/fixtures/alignment/kg_snapshot.json --show-errors
```

MeSH thật: `--mesh-desc-xml descYYYY.xml [--mesh-supp-xml suppYYYY.xml] --mesh-snapshot-id <id>` (KG phải dùng cùng snapshot id). Agent LLM: đặt `adjudication.kind: llm_agent` và `agent.model` trong một bản copy của policy, cần `OPENROUTER_API_KEY`.

## 9. Đánh giá

`evaluation.py` tính trên hàng gold §17.2: Accuracy@1 và Recall@k (trên mention có gold EXACT/SYNONYM), macro-F1 nhãn + confusion, NIL P/R/F1, false exact-match rate, tỉ lệ review. So sánh B3 (rule) với B4 (agent) phải dùng cùng gold, MeSH snapshot, KG revision.

`tests/fixtures/alignment/gold_dev.json` có 16 hàng **do tác giả repo tự gán** (`AUTHOR_SYNTHETIC`) trên snapshot fixture: chỉ kiểm tra pipeline. Trên tập này baseline luật có false exact-match = 0, Accuracy@1 = 0.6 (thiếu các ca cần xuyên ngôn ngữ như "cảm lạnh", "trẻ em"). **Không** dùng các số này làm kết quả nghiên cứu.

## 10. Giới hạn và việc tiếp theo

- Chưa chạy agent với model thật; test dùng client giả lập nên chỉ chứng minh contract/trạng thái (§17.4). Cần pilot có ngân sách và gold chuyên gia (D8, D9).
- Embedding tắt; chưa chọn/đánh giá model. MeSH thật chỉ có term tiếng Anh: không có bản dịch vi/zh được cấp phép thì baseline luật chỉ link được qua alias local đã accepted, còn lại abstain/NIL kèm review.
- Mọi ngưỡng (`min_similarity`, `min_cosine`, `top_k`, số ứng viên) chưa hiệu chỉnh.
- Repository PostgreSQL (`alignment_runs`, `mapping_candidates`) và worker đọc outbox SQLite của Module 2 chưa có; hiện là bản in-memory như Module 4/5.
- Index lexical/embedding dựng trong bộ nhớ mỗi batch; với MeSH đầy đủ nên chuyển embedding sang pgvector (§10.1).


## Language scope (2026-11-26, docs/local-layer-design.md)

Every search is scoped to the language of the original mention, including the English queries the agent
writes (`CandidateIndex.search(queries, mention_language=)`). A vi mention may reach official MeSH terms in
English (or in Vietnamese if the snapshot carries a licensed translation), local aliases in Vietnamese and
local concepts in Vietnamese; zh likewise; `mixed` reaches the English MeSH side only. Candidate cards shown
to the agent list only the allowed terms (`entries_for(..., mention_language=)`). `enforce_invariants`
abstains (`LANGUAGE_PAIR_NOT_ALLOWED`) if a verdict selects a local concept of another language. Query text
is retrieval only: it never becomes an alias and never replaces the source evidence. The index identity has
`language_scope: local-layer-v1`, so alignments stored before the scope existed are not replayed.
