# Contract Module 1 ? Module 2

SQLite l? ngu?n tr?ng th?i chu?n. Module 1 l?u artifact tr??c khi commit ??ng th?i
version, current pointer, observation, chunks v? outbox. Ch? t?i li?u gate PASS
m?i t?o `document.version.created`.

## ??u v?o

- `document.version.created`, schema **1.1**: document/version/source IDs, URL,
  language, hashes, parser version v? URI raw/text/blocks/manifest.
- `document.version.superseded`, schema **1.0**: SOURCE_CHANGE/PARSER_REPROCESS.
- `document.current_version.changed`, schema **1.0**: SOURCE_REVERT, d?ng l?i version c?.
- `document.source_removed`, schema **1.0**: c?c observation x?c nh?n removal.
- `DocumentChunk`: ID, document_version_id, text, text_hash, block IDs, section,
  locator v? context_ranges (v? d? header c?a b?ng).

Ki?u Python t?i `medevolve.ingestion.models`; xu?t JSON Schema b?ng l?nh `schemas`.
Kh?ng ??i schema 1.1 th?nh 1.0 khi ??c event version-created.

## ??c v? ki?m ch?ng

`ArtifactStore(root).read(uri)` ki?m tra URI/hash v? ch? ??c b?n trong root.
URI `artifact://sha256/<digest>` kh?ng ph?i URL ?? t?i l?i website. Raw snapshot,
normalized text UTF-8, parsed blocks v? acquisition manifest ph?i ???c gi? c?ng nhau.
Offsets l? Unicode code point, zero-based, `[start,end)` sau NFC; kh?ng d?ng byte
ho?c UTF-16 offsets. Kh?ng normalize l?i evidence tr??c khi ??i chi?u range.

`handoff.validate_event(state, artifacts, event)` ki?m tra manifest, gate, raw/text/
content hashes, locators v? chunks. `verify RUN_ID` ki?m tra c?c version quan s?t
trong run. C?c h?m n?y kh?ng ghi receipt ho?c ACK event.

## ??c outbox / export

??c `outbox_events` c? `delivery_status='PENDING'`, l?c b?n event type ? tr?n.
D?ng `event_id` ?? ch?ng x? l? tr?ng trong job/receipt ledger c?a Module 2; ACK sau
khi ?? ghi nh?n b?n v?ng vi?c ti?p nh?n. Module 1 ch?a th?c hi?n Extraction.

L?nh `export` t?o b?n file:

| File | N?i dung |
|---|---|
| `events.json` | Event objects c? event_type/schema_version/event_id |
| `chunks.json` | M?ng DocumentChunk tr?c ti?p, kh?ng b?c trong chu?i payload |
| `handoff.json` | Run ID, artifact_root v? k?t qu? ki?m ch?ng |
| `run.json` | Tr?ng th?i, budget, counters v? provenance c?a run |

Export l? b?n d?n xu?t, kh?ng thay DB. Artifact store v?n n?m ? artifact_root;
copy c? store khi chuy?n b? d? li?u sang m?y kh?c, r?i c?u h?nh root m?i cho resolver.
C?c l?nh `verify`, `export`, `replay` kh?ng g?i LLM v? kh?ng ACK outbox.
