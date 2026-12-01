# MedEvolve

Framework agent có kiểm soát chất lượng để làm giàu liên tục một đồ thị tri thức y khoa đa ngôn ngữ.
Hệ thống theo dõi các nguồn y khoa tiếng Việt (`vi`) và tiếng Trung (`zh`), trích xuất tri thức
có bằng chứng, căn chỉnh vào **MeSH** và áp các cập nhật có kiểm soát lên một **lớp local tách
riêng**. MeSH chính thức luôn chỉ đọc.

Repo này chỉ chứa code pipeline và bộ cấu hình gốc. Dữ liệu chạy, test, dữ liệu đánh giá và tài liệu
thiết kế không nằm trong repo.

## Pipeline

| Module | Package | Vai trò |
|---|---|---|
| 1. Monitoring & Acquisition | `medevolve/ingestion/` | Agent điều phối thu thập; worker tất định fetch → parse → quality gate → version |
| 2. Extraction | `medevolve/extraction/` | Mention, mô tả, claim, mỗi mục gắn với một evidence span (offset theo code point) |
| 3. Alignment | `medevolve/alignment/`, `medevolve/mesh/` | Truy xuất ứng viên + phân xử: `EXACT/SYNONYM/BROADER/NARROWER/RELATED/COMPOSITE/AMBIGUOUS/NIL` |
| 4. Enrichment | `medevolve/enrichment/` | Sinh `UpdateProposal` nguyên tử (LINK, ENRICH_*, CREATE_PROVISIONAL, MERGE_LOCAL, …) |
| 5. Validation | `medevolve/validation/` | Gate V0–V6, LLM judge, review của người |
| 6. KG Evolution | `medevolve/evolution/` | Bộ ghi tất định (không LLM), revision check, rollback bằng sự kiện bù |

Chu kỳ cập nhật nằm trong `medevolve/orchestration/`, thực nghiệm trong `medevolve/evaluation/`,
các store in-memory (thay PostgreSQL/Neo4j) trong `medevolve/persistence/`. Điểm vào dòng lệnh
nằm trong `scripts/`.

## Cài đặt

Cần Python 3.12 trở lên.

```powershell
python -m venv .venv
.\.venv\Scripts\python -m pip install -r requirements.lock.txt
.\.venv\Scripts\python -m pip install -e .            # thêm ".[browser]" nếu cần render JS, ".[eval]" cho embedding
```

Trên Linux/macOS thay `.\.venv\Scripts\python` bằng `.venv/bin/python`.

Nếu cài extra `browser`, cài Chromium một lần: `python -m playwright install chromium`.

### Khóa API

Đặt khóa trong file `.env` ở thư mục gốc (file này bị Git bỏ qua). Các script đọc `.env`
nhưng không in giá trị ra.

```
OPENROUTER_API_KEY=...   # mặc định cho Module 1/2 và các agent không khai báo endpoint riêng
NINEROUTER_KEY=...       # nếu dùng endpoint OpenAI-compatible tự host (xem api_key_env trong config)
```

### Dữ liệu MeSH

Tải bản phát hành NLM MeSH XML và đặt vào `data/mesh/`:
`desc2026.xml` (descriptor) và tùy chọn `supp2026.xml` (SCR, cần khoảng 5 GB RAM; bỏ qua bằng `--no-mesh-supp`).

## Cấu hình

Đường dẫn trong YAML tính từ thư mục đang chạy, nên hãy chạy từ thư mục gốc của repo.

| File | Dùng cho |
|---|---|
| `configs/experiment.yaml` | Lưu trữ Module 1/2 (SQLite, artifact store), model, ngân sách |
| `configs/source_registry.yaml`, `configs/source_adapters/` | Nguồn được phép và adapter khai báo |
| `configs/extraction/medical-vi-zh-v1.yaml` + `*_registry.v1.yaml` | Profile trích xuất, tập entity/relation/qualifier |
| `configs/alignment_policy.yaml` | Module 3 (mặc định: bộ phân xử luật, không gọi model) |
| `configs/enrichment_policy.yaml`, `enrichment_policy.agent.yaml` | Module 4, bản luật và bản có agent |
| `configs/validation_policy.yaml`, `validation_policy.agent.yaml` | Module 5, judge từ vựng và LLM judge |
| `configs/evolution_policy.yaml` | Module 6 |

Muốn dùng nhà cung cấp model khác, sao chép một file policy, sửa `model`, `base_url`, `api_key_env`
rồi **tăng `policy_version`**, vì version là một phần của mọi khóa idempotency. Đặt tên file kiểu
`configs/<tên>.local.yaml` để Git bỏ qua.

## Chạy

```powershell
# Module 1: thu thập
python -m medevolve.ingestion init --all
python -m medevolve.ingestion doctor
python -m medevolve.ingestion run --source youmed_vi --mode bootstrap --variant ACQ-B0

# Module 2: trích xuất
python -m medevolve.extraction init
python -m medevolve.extraction run --document-version DOCUMENT_VERSION_ID --variant EXT-FULL

# Module 1–6 theo chu kỳ trên store thật
python scripts/run_live.py --mode replay --cycles 2 --review approve-all          # không gọi model
python scripts/run_live.py --mode live --extraction-runs-per-cycle 1 --max-requests 50

# Module 3–6 trên một record stream và một KG snapshot cho sẵn
python scripts/run_cycles.py --stream STREAM.json --kg KG.json --variant full --review approve-all
```

`--mode replay` mở store ở chế độ chỉ đọc và chỉ trả lời từ cache. `--mode live` có thể tốn
phí model, giới hạn bằng `--max-requests`. Kết quả ghi vào `out/` (bị Git bỏ qua).

Các script riêng cho từng module: `run_alignment.py`, `run_enrichment.py`, `run_validation.py`,
`run_evolution.py`; đánh giá: `evaluate_alignment.py`, `evaluate_kg_rules.py`. Mỗi script có `--help`.
Đánh giá bằng LLM judge (claim precision, mapping precision, coverage) nằm trong
`experiments/medevolve_kg_eval/`, retrieval trong `experiments/medevolve_retrieval_eval/`.

## Bất biến chính

- MeSH chính thức chỉ đọc; chỉ job đồng bộ MeSH được thay snapshot.
- Mọi node/edge local mang `origin=MEDEVOLVE` cùng nguồn và bằng chứng.
- Phạm vi ngôn ngữ: VI–EN, VI–VI, ZH–EN, ZH–ZH; không nối VI↔ZH.
- `NIL` không bao giờ gán ép một MeSH ID; nó tạo một `LocalConcept` ở trạng thái `PROVISIONAL`.
- Lịch sử không bao giờ bị xóa: rollback là một sự kiện bù.
- Hệ thống không xử lý dữ liệu bệnh nhân và không đưa ra khuyến nghị lâm sàng.
