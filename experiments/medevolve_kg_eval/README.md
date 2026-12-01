# MedEvolve: đánh giá bản cập nhật KG bằng LLM judge

Ba phép đo trên kết quả một lần chạy pipeline (G₀ → G_T). Đánh giá retrieval nằm riêng trong
`experiments/medevolve_retrieval_eval/`.

| Phép đo | Gói | Giao thức gốc | Đơn vị chấm |
| --- | --- | --- | --- |
| Claim precision | `kg_eval/claims` | MedKGent (Zhang et al., arXiv 2508.12393 v3, "Quality assessment") | Triple do Module 2 trích, thang 0–3, hợp lệ khi ≥ 2 |
| Mapping precision | `kg_eval/mapping` | Thang và định dạng trả lời của MedKGent | Link alignment mới trong Δ = G_T − G₀ (alias → MeSH / concept local, BROADER / NARROWER / RELATED), mẫu phân tầng |
| Coverage | `kg_eval/coverage` | MINE (KGGen, Mo et al., arXiv 2502.09956 v2) | Fact tham chiếu chưa có trong G₀ được G_T khôi phục |

Docstring của mỗi gói (`kg_eval/*/__init__.py`) ghi phần giữ nguyên từ bài gốc và từng chỗ phải đổi, kèm lý do.

## Cấu trúc

| Đường dẫn | Nội dung |
| --- | --- |
| `kg_eval/core/` | Dùng chung: endpoint judge và client text (`endpoints.py`), gọi model có cache và chính sách lỗi (`model.py`), store `judgments.json` và sheet CSV (`store.py`), thang MedKGent (`scale.py`), thống kê đồng thuận (`stats.py`), phần CLI (`runner.py`) |
| `kg_eval/claims/` | `triples.py` (claim → triple, lấy mẫu bài), `judge.py` (prompt, parse, chạy), `human.py`, `report.py`, `cli.py` |
| `kg_eval/mapping/` | `population.py` (Δ, phân tầng, lấy mẫu), `render.py` (đoạn trích, concept MeSH/local), `judge.py` (mục đánh số, các vòng hỏi lại), `report.py`, `cli.py` |
| `kg_eval/coverage/` | `facts.py` (sinh fact, kiểm tay), `graph.py` (G₀/G_T và output Module 2 thành triple), `retrieval.py` (MINE-2, MINE-1, cache embedding), `judge.py`, `report.py`, `cli.py` |
| `prompts/` | Prompt của judge và generator. Tên file nằm trong khóa cache: đổi nội dung thì đổi tên (version mới) |
| `configs/` | Config của từng lần chạy, không commit (xem bên dưới) |

## Chuẩn bị

- Cài package của repo: `pip install -e ".[eval]"` ở thư mục gốc (`eval` = sentence-transformers, chỉ cần cho `coverage retrieve` và `retrieve-m2`).
- Key: biến môi trường có tên trong `api_key_env` / `base_url_env` của config, đặt trong `.env` của thư mục này hoặc của repo. Giá trị không bao giờ được in ra.
- Đầu vào lấy từ một lần chạy `scripts/run_live.py`: `stream.json` (văn bản đã chuẩn hóa và output Module 2), lớp local trước/sau (`local_layer_initial.json`, `local_layer.json`), `alignments.jsonl` (Module 3), MeSH XML của NLM (`data/mesh/desc2026.xml`, `supp2026.xml`).

### Config

Mặc định đọc `configs/claims.yaml`, `configs/mapping.yaml`, `configs/coverage.yaml` (đổi bằng `--config`). Mọi config có:

| Khóa | Ý nghĩa |
| --- | --- |
| `eval_version` | Ghi vào mọi file của thư mục chạy; đổi bất cứ gì làm thay đổi kết quả (model, prompt, batch, retrieval, mẫu) thì phải tăng version và dùng `--out` mới |
| `seed` | Seed lấy mẫu |
| `judges` | Danh sách endpoint: `name`, `model`, `base_url` hoặc `base_url_env`, `api_key_env`, tùy chọn `provider`, `reasoning_effort`, `enable_thinking`, `temperature`, `max_output_tokens`, `request_timeout_seconds` |

Riêng từng phép đo:

- `claims`: `prompt_version` (`triple-quality-v1`), `languages`, `llm_documents` / `human_documents` (null = tất cả), `max_triples_per_call`.
- `mapping`: `prompt_version` (`link-quality-v1`), `sample.size`, `sample.min_per_stratum`, `max_links_per_call`, `retry_rounds`.
- `coverage`: `languages`, `facts_per_document`, `facts_prompt_version` (`mine-facts-v1`), `judge_prompt_version` (`mine-judge-v1`), `facts_per_call`, `generator` (một endpoint), `retrieval` (`embedding_model`, `top_k`, `hop_k`, `hops`, `bm25_weight`, `bm25_k1`, `bm25_b`, `embed_batch_size`, `mesh_entry_terms`, `mesh_scr`), `mine1` (`top_k_nodes`, `depth`, `include_descriptions`).

Judge không được cùng họ model với pipeline: `claims judge` và `mapping judge` từ chối judge cùng họ với model trích xuất / alignment ghi trong dữ liệu.

## Chạy

Từ thư mục gốc của repo (đường dẫn trong tham số tính từ thư mục hiện tại):

```sh
K="python experiments/medevolve_kg_eval"

# Claim precision
$K claims judge --stream S.json --out O --dry-run                 # đếm request, không gửi gì
$K claims judge --stream S.json --out O --max-requests N [--workers 4] [--judges NAME ...]
$K claims human-export --stream S.json --out O                    # O/human/sheet.csv + documents/
$K claims human-import --stream S.json --out O
$K claims score --stream S.json --out O                           # O/report.md, O/report.json

# Mapping precision
$K mapping sample --before G0.json --after GT.json --stream S1.json S2.json --alignments A1.jsonl A2.jsonl --out O
$K mapping judge --out O --max-requests N
$K mapping score --out O

# Coverage
$K coverage facts --stream S1.json S2.json --out O --max-requests N
$K coverage facts-export --stream S1.json S2.json --out O         # tùy chọn: kiểm tay fact (keep = 1/0)
$K coverage facts-import --out O
$K coverage retrieve --out O --g0-layer G0.json --gt-layer GT.json --mesh-desc data/mesh/desc2026.xml --mesh-supp data/mesh/supp2026.xml
$K coverage judge --out O --max-requests N
$K coverage retrieve-m2 --stream S1.json S2.json --out O          # chẩn đoán: MINE-1 trên output Module 2
$K coverage judge --graph M2 --out O --max-requests N
$K coverage human-export --out O                                  # 60 cặp fact–KG cho người chấm
$K coverage human-import --out O
$K coverage score --out O
```

Mỗi bước có `--help`. Exit code: 0 = xong, 2 = dừng (chạm giới hạn request, hoặc provider từ chối một judge).

## Quy tắc chung

- **Giới hạn request:** mọi bước gọi model cần `--max-requests` (hoặc `--dry-run`). Số đếm nằm trong `O/llm_requests.json`, dùng chung cho mọi bước của thư mục chạy; một slot được ghi trước khi gửi.
- **Cache:** câu trả lời đúng định dạng được cache theo model, tham số, prompt (version + hash) và đầu vào; chạy lại chỉ gửi phần còn thiếu. Câu trả lời sai định dạng không được cache, được ghi là `ERROR` (không bao giờ tính là đúng) và lưu nguyên văn trong `O/rejects.jsonl`.
- **Lỗi provider:** HTTP 401/402/403/429 hoặc lỗi quota từ router thì judge đó không nhận thêm request, các judge khác chạy tiếp. Chạm giới hạn request thì dừng hẳn.
- **Store:** `O/judgments.json` = rater → mục → điểm, ghi sau mỗi lời gọi. Câu trả lời mới thay câu cũ, trừ `ERROR` không bao giờ thay một điểm `OK`. Import lại sheet của người chấm sẽ thay toàn bộ lượt chấm trước của người đó.
- **Mapping:** mục chưa có điểm được gom lại theo thứ tự khác và hỏi lại (`retry_rounds`); vòng 0 chạy cho mọi judge trước mọi vòng hỏi lại.
- **Coverage:** mỗi judge chấm mọi fact trên G₀ trước; fact được 1 (đã có) rời khỏi mẫu số của judge đó, phần còn lại (R_new) mới được chấm trên G_T. Báo cả macro (cách của MINE) và micro. Embedding được cache trong `out/coverage/embeddings/` (đổi bằng `--embed-dir`).
- Kết quả chạy không nằm trong repo.
