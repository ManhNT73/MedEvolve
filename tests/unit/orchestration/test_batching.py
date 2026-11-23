"""Extraction batches B_t, content keys and K_t (paper §2 "Continual Multilingual Acquisition")."""

import pytest

from medevolve.orchestration import AcquiredRecord, ContentKeyIndex, content_key, split_into_cycles


def rec(record_id: str, text: str, at: str, *, source: str = "s1", document: str | None = None) -> AcquiredRecord:
    return AcquiredRecord(record_id=record_id, document_id=document or f"doc_{record_id}", source_id=source,
                          language="vi", acquired_at=at, text=text)


def test_content_key_ignores_format_only_differences():
    assert content_key("Sốt  xuất\nhuyết ") == content_key("Sốt xuất huyết")
    # NFKC: full-width forms (common in zh) and composed/decomposed vi diacritics hash the same.
    assert content_key("登革热１") == content_key("登革热1")
    assert content_key("Sốt") == content_key("Sốt")
    assert content_key("Sốt cao") != content_key("Sốt nhẹ")


def test_batch_keeps_first_record_per_new_key_in_acquisition_order_with_stable_ties():
    index = ContentKeyIndex()
    records = [
        rec("b", "nội dung A", "2026-01-01T00:00:00Z", source="mirror"),
        rec("a", "nội dung A", "2026-01-01T00:00:00Z"),  # same time: record id breaks the tie
        rec("c", "nội dung B", "2026-01-02T00:00:00Z"),
        rec("z", "nội dung C", "2025-12-31T00:00:00Z"),
    ]
    batch = index.plan(1, records)
    assert batch.record_ids == ["z", "a", "c"]
    [dup] = batch.duplicates
    assert (dup.record_id, dup.canonical_record_id, dup.reason, dup.source_id) == ("b", "a", "DUPLICATE_IN_BATCH", "mirror")
    assert index.keys == frozenset()  # K is only updated after processing
    index.commit(batch)
    assert index.keys == {content_key("nội dung A"), content_key("nội dung B"), content_key("nội dung C")}


def test_keys_seen_in_earlier_cycles_are_not_extracted_again_and_their_provenance_is_logged():
    index = ContentKeyIndex()
    index.commit(index.plan(1, [rec("a", "nội dung A", "2026-01-01T00:00:00Z")]))
    batch = index.plan(2, [rec("a2", "nội dung  A", "2026-01-08T00:00:00Z", source="other"),
                           rec("r", "nội dung A (sửa)", "2026-01-08T01:00:00Z", document="doc_a")])
    assert batch.record_ids == ["r"]  # a revision has new content: retained
    [dup] = batch.duplicates
    assert dup.reason == "SEEN_IN_EARLIER_CYCLE" and dup.canonical_record_id == "a"
    index.commit(batch)
    index.commit(batch)  # idempotent per cycle
    assert [d.record_id for d in index.duplicates_of("a")] == ["a2"]
    assert ContentKeyIndex.from_json(index.to_json()).keys == index.keys


def test_duplicate_record_ids_in_one_cycle_are_refused():
    with pytest.raises(ValueError):
        ContentKeyIndex().plan(1, [rec("a", "x", "2026-01-01T00:00:00Z"), rec("a", "y", "2026-01-02T00:00:00Z")])


def test_chronological_split_into_cycles():
    records = [rec(f"r{i}", f"t{i}", f"2026-01-{i + 1:02d}T00:00:00Z") for i in range(7)]
    cycles = split_into_cycles(reversed(records), 3)
    assert [[r.record_id for r in c] for c in cycles] == [["r0", "r1", "r2"], ["r3", "r4"], ["r5", "r6"]]
