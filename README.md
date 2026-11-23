# MedEvolve ? Module 1

Thu th?p t?i li?u y t? VI/ZH b?ng Python CLI, SQLite v? artifact store SHA-256.
HTTP/browser ? parse v? provenance ? quality gate ? version/chunks/outbox.
OpenRouter ?i?u ph?i c?ng c?; runtime ki?m tra policy, ch?t l??ng v? ng?n s?ch.

## C?i ??t v? ch?y

Ch?y t? th? m?c repository v?i Python 3.12+. M?i tr??ng local ?? ki?m th? b?ng
Python 3.14. API key ch? ??c t? `OPENROUTER_API_KEY` trong terminal ?ang ch?y.

```powershell
python -m venv .venv
$py = '.\.venv\Scripts\python.exe'
& $py -m pip install -r requirements.lock.txt
& $py -m pip install --no-deps -e .

& $py -m medevolve.ingestion init --all
& $py -m medevolve.ingestion doctor
& $py -m medevolve.ingestion run --source youmed_vi --mode bootstrap --variant ACQ-Full
```

`init` c?i adapter t? release ?? review, ki?m tra hash v? kh?ng thay adapter ?ang
active. Clone m?i kh?ng c?n DB, snapshot hay script onboarding t? qu? tr?nh build.
`doctor` ki?m tra key/model/provider m? kh?ng g?i paid generation. D?ng `ACQ-B0`
?? ch?y c?ng c? x?c ??nh kh?ng g?i LLM; `ACQ-Full` ch?y controller th?ch nghi.
`ACQ-B1` v?n h? tr? k? ho?ch c? ??nh khi c?n ??i ch?ng.

C?u h?nh ch?nh l? `configs/experiment.yaml`, `configs/source_registry.yaml` v?
`configs/source_adapters/`. C? th? d?ng `--config configs/local.yaml` cho thi?t l?p
ri?ng; file n?y ???c Git b? qua. ???ng d?n trong YAML t?nh t? th? m?c ?ang ch?y.
Model, provider v? gi? d? tr? n?m trong experiment; `doctor` ??i chi?u endpoint.
Ng?n s?ch hi?u l?c l?y gi?i h?n ch?t h?n gi?a experiment v? source.

Registry hi?n ch? b?t pilot YouMed 5 b?i ?? ki?m ch?ng. Gi?i h?n 30 request,
20 quy?t ??nh, 40.000 token, t?i ?a 1 USD/run. Quy?t ??nh b? x?c nh?n quy?n theo
ch? d?n ng??i d?ng ???c ghi `USER_OVERRIDE_UNVERIFIED`, kh?ng khai l? gi?y ph?p ??
x?c minh. B? sung ngu?n/template kh?c c?n c?u h?nh v? ki?m ch?ng t??ng ?ng.

N?u c?n render JavaScript, c?i Chromium m?t l?n:

```powershell
$env:PLAYWRIGHT_BROWSERS_PATH = "$PWD\data\browsers"
& $py -m playwright install chromium
```

## V?n h?nh v? b?n giao Module 2

```powershell
& $py -m medevolve.ingestion verify RUN_ID
& $py -m medevolve.ingestion export RUN_ID --output data/export/RUN_ID
& $py -m medevolve.ingestion replay RUN_ID
& $py -m medevolve.ingestion resume RUN_ID
& $py -m medevolve.ingestion monitor --all --variant ACQ-Full --once
& $py -m medevolve.ingestion review
& $py -m medevolve.ingestion schemas --output data/schemas
```

`verify`, `export`, `replay` kh?ng ACK event. Module 2 ??c outbox ho?c b? xu?t
`events.json`, `chunks.json`, `handoff.json`, `run.json`; xem
[contract b?n giao](docs/module2-handoff.md). Gi? DB v? artifact store c?ng d? li?u
xu?t. `artifact://` ch? ???c resolve trong artifact store ?? c?u h?nh.

Run l?i tr? exit code kh?c 0. Resume gi? budget/deadline v? t? ch?i thay ??i config.
Call LLM c? k?t qu? remote kh?ng r? ???c gi? reservation v? chuy?n review.
Ngu?n tr? 304 c? th? t?i s? d?ng snapshot h?p l?; ngu?n b? ch?n kh?ng ???c v??t ch?n.

Khi c?p nh?t adapter: `artifact-import`, `adapter-propose`, `adapter-test`, r?i
`review --candidate ... --report ... --decision accept --reason ...`. Gold ??c l?p
??t ? `data/gold/<source_id>__<template_id>.json`. Agent v?n c?n protected gold v?
release gate cho m?i b?n s?a; release c?u h?nh ban ??u l? input do operator qu?n l?.

## Ki?m th?

```powershell
& $py -m pytest -q
```

Fixture HTTP v? consumer gi? l?p ch? n?m trong `tests/support/`. Tests b?o v?
VI/ZH, Unicode/offset, b?ng, policy, cache, version/revert/removal, crash/resume,
controller v? outbox. Browser test c?n Chromium. CI ch?y Python 3.12 v? 3.14.
M?i l??t test c? th? m?c ri?ng trong `data/pytest-runs/` ?? tr?nh l?i ACL Windows.

Pilot ngu?n th?t ?? x?c minh m?t l??t Full: 5 b?i YouMed, 349 chunks, consumer
idempotent. Ch?a suy r?ng k?t qu? n?y sang to?n website ho?c ngu?n kh?c.
OCR, MeSH alignment và ghi KG chưa triển khai; runtime M2 được mô tả bên dưới.

??c t? g?c: [pipeline](MedEvolve_Pipeline_Implementation_Spec_v1.0.md),
[Module 1](docs/Module_1_Monitoring_Acquisition_Functional_Spec_v1.0.md),
[Module 2](docs/Module_2_Extraction_Functional_Spec_v1.0.md).

## Module 2 — extraction agent và baselines

Đã có contracts/intake, OpenRouter backend, shared pilot budget ledger, exact
grounding, semantic checker, VI/ZH assertion gates và atomic result/outbox commit.
Runtime hỗ trợ `EXT-B1-DIRECT`, `EXT-B2-FIXED`, `EXT-FULL`, bounded context/table
repair, native tool controller, review, local API/viewer và worker. Kiểm thử offline
đã có. Pilot model thật nhỏ đã chạy và được dừng theo quyết định operator: bằng chứng kỹ thuật
(gates, replay, review routing) đạt trên ca ZH tổng hợp; tài liệu VI/ZH thật phần lớn về review do
model rẻ. Chưa có gold chuyên gia hay chỉ số chất lượng; xem "Kết quả pilot" trong
[docs/Module_2_Development.md](docs/Module_2_Development.md).

```powershell
& $py -m medevolve.extraction schemas --output schemas/extraction
& $py -m medevolve.extraction init
& $py -m medevolve.extraction doctor
& $py -m medevolve.extraction run --document-version DOCUMENT_VERSION_ID --variant EXT-FULL
& $py -m medevolve.extraction status EXTRACTION_RUN_ID
& $py -m medevolve.extraction verify EXTRACTION_RUN_ID
& $py -m medevolve.extraction serve --port 8002
```

`doctor` không tạo paid generation. `run` cần `OPENROUTER_API_KEY` trong môi trường
hiện tại; mọi calls dùng chung cap pilot 1 USD. Xem
[hướng dẫn sử dụng](docs/Module_2_Development.md),
[kế hoạch triển khai](docs/Module_2_Implementation_Plan.md) và
[pilot manifest](evaluation/extraction/dataset_manifest.json).
