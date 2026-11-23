# Báo cáo M2-AT-01…18

Phạm vi: đối chiếu từng acceptance test của đặc tả với test tự động và pilot đã chạy.
Ánh xạ dựa trên tên và nội dung test trong `tests/extraction/`; các test dùng provider
double **không** chứng minh khả năng của model thật và **không** là gold chuyên gia.

Ký hiệu: **STUB** = có test tự động với provider double; **REAL** = có quan sát model thật
trong pilot; **PARTIAL** = chỉ bao phủ một phần các tình huống của AT; **GAP** = chưa có.

| AT | Mức bao phủ | Bằng chứng | Phần còn thiếu |
|---|---|---|---|
| 01 Manifest/route hợp lệ | STUB | `test_bad_input_is_durable_review_without_model`, `test_changed_inventory_is_blocked_before_paid_call`, `test_missing_key_prevents_any_reservation_or_post`, `test_historical_verification_does_not_require_provider_permission` | — |
| 02 Offset code point | STUB | `test_roundtrip_code_points_and_repeated_quote` (dấu tổ hợp VI, emoji, offset khác 0, quote lặp), `test_authored_fixtures_preserve_m1_locators_and_expected_source`, `test_overlap_ownership_is_partitioned_and_separator_is_unmapped` | Multi-range context chưa có test riêng |
| 03 Route VI/ZH/mixed | PARTIAL | Fixtures VI/ZH, `test_m1_to_durable_intake_and_module3_contract[vi/zh]` | Chưa có test mixed Latin và ngôn ngữ ngoài profile |
| 04 Mentions/coreference | PARTIAL | `test_feedback_repairs_dropped_population_and_commits`, `test_negative_claim_description_and_abbreviation_survive_commit` | Nested entity và đại từ hai antecedent chưa có test riêng |
| 05 Description | STUB | `test_negative_claim_description_and_abbreviation_survive_commit`, `test_evidence_role_must_support_its_declared_field` | Mô tả nhiều chủ thể chưa có test riêng |
| 06 Relations theo registry | PARTIAL | `test_invalid_or_unsupported_output_never_completes`; pilot: `RELATION_TYPE_INVALID` bị gate chặn trên model thật | Chiều quan hệ và đồng xuất hiện chưa có test riêng |
| 07 Phủ định/modality/qualifier | STUB | `test_assertion_scope_and_qualifier_risks` (gồm 不能排除), `test_feedback_repairs_dropped_population_and_commits` | Pilot: model rẻ còn bỏ sót modality/phạm vi phủ định (`MODALITY_DROPPED`, `NEGATION_SCOPE_UNRESOLVED`) bị gate chặn |
| 08 Bảng | STUB + REAL | `test_simple_table_has_exact_cell_locators_and_no_joined_cell_quote`, `test_table_end_to_end_preserves_row_population_and_cell_evidence`, `test_prose_baseline_defers_table_to_context_review`; pilot ZH bảng: B2-FIXED và FULL khớp 2/2, B1 bị chặn `TABLE_CONTEXT_INCOMPLETE` | Bảng gộp ô/footnote phức tạp vẫn đi review (theo thiết kế) |
| 09 Gates và sửa hữu hạn | STUB + REAL | `test_invalid_or_unsupported_output_never_completes`, `test_repair_receives_record_specific_semantic_diagnosis`; pilot có gate thật `EVIDENCE_NOT_FOUND`, `TYPE_CONFLICT`, `OUTPUT_TRUNCATED` | — |
| 10 Agent chọn tool theo observation | PARTIAL (REAL) | `test_controller_cannot_escape_scope_or_finish_early`; pilot: FULL gọi native tool thật (check, repair, REQUEST_REVIEW) | Mọi report cuối có `agentic_success: false`; chưa có run FULL COMPLETED có trace thích nghi trên tài liệu thật. `ACTION_SCOPE_DENIED` do controller cite artifact_refs cũ không còn trong state; gate chặn đúng, chưa nới |
| 11 Dedup | PARTIAL | `test_overlap_ownership_is_partitioned_and_separator_is_unmapped`, `test_split_inventory_covers_primary_without_duplicate_ownership` | Claims cùng arguments khác polarity/population và quan hệ đối xứng chưa có test riêng |
| 12 Coverage/EMPTY_VALID | STUB + REAL | `test_empty_valid_is_distinct_from_refusal`, `test_budget_denial_happens_before_post`, `test_split_inventory_covers_primary_without_duplicate_ownership`; pilot: coverage không đủ giữ `REVIEW_REQUIRED` | — |
| 13 Commit nguyên tử/consumer | STUB | `test_baseline_commits_once_and_replay_export_never_call_provider`, `test_ack_job_units_and_receipt_rollback_together`, `test_consumer_rejects_invalid_or_ungrounded_exports`, `test_database_blocks_cross_run_references_and_mutating_result` | — |
| 14 Idempotency/resume | STUB | `test_crash_recovery_reuses_responses_and_preserves_atomic_commit`, `test_agent_crash_after_action_commit_resumes_same_effect`, `test_stale_worker_cannot_publish_but_saved_units_can_resume`, `test_timeout_retains_reservation_and_is_not_automatically_retried`, `test_global_pilot_budget_cannot_be_reset_by_new_generation`, `test_api_idempotency_source_result_and_origin_scope` | — |
| 15 Injection/ngoài quyền/vượt cap | PARTIAL | `test_controller_cannot_escape_scope_or_finish_early`, `test_context_cannot_cross_document_or_section`, `test_budget_denial_happens_before_post`, `test_schema_export_and_action_scope_and_budget` | Chưa có test prompt injection trong nội dung nguồn |
| 16 Version/revert/removal | PARTIAL | `test_lifecycle_receipt_is_idempotent_and_does_not_ack_downstream`, `test_event_id_conflict_and_variants_generations_are_distinct` | Test heading đổi nhưng paragraph giữ nguyên và removal chưa có |
| 17 API/viewer/review | STUB | `test_viewer_uses_code_point_highlights_and_escapes_source`, `test_review_correction_is_revision_checked_and_gated_before_publish`, `test_review_rejection_and_upstream_requests_are_durable` | Đối soát metrics/usage/outbox lag chưa có test riêng |
| 18 Gold độc lập, baseline công bằng | GAP | Ba biến thể chạy cùng snapshot, hash và ledger (`pilot.py`) | Không có gold chuyên gia; không có metric chất lượng theo ngôn ngữ; ngoài phạm vi đã chấp nhận |

## Tổng kết

- Hard gates kỹ thuật (AT-01, 02, 09, 12, 13, 14, 17) có bằng chứng tự động; 6/6 run COMPLETED
  qua `verify` và `replay` mà không gọi model.
- AT-10 chỉ đạt một phần; AT-18 chưa có. Các AT đánh dấu PARTIAL còn thiếu những tình huống
  nêu ở cột cuối. Chưa xác nhận bất kỳ chất lượng VI/ZH nào.
- Tài liệu này không thay thế báo cáo chạy thật; xem mục "Kết quả pilot" trong
  [Module_2_Development.md](Module_2_Development.md).
