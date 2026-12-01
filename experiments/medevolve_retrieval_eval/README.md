# MedEvolve: đánh giá retrieval trên tập test

8 setting = {BM25 VI, BM25 EN, BGE-M3, Hybrid} × {baseline, + KG}, 100 query test, top 10.

## Cấu trúc

| Đường dẫn | Nội dung |
| --- | --- |
| `data/test_queries.jsonl` | 100 query test: `id`, `vi`, `en` |
| `prompts/relevance_rubric.txt` | Rubric nhị phân để chấm relevant |
| `config.json` | Đường dẫn và toàn bộ tham số |
| `medevolve/index.py`, `bm25.py`, `dense.py` | Index VI+EN, BM25, BGE-M3 qua API |
| `medevolve/kg.py`, `matching.py`, `annotate.py` | KG tham chiếu, gắn concept cho tài liệu |
| `medevolve/link_queries.py` | Nhận diện và liên kết thực thể trong query |
| `medevolve/rerank.py` | Hybrid (RRF) và rerank bằng KG |
| `medevolve/judge.py`, `evaluate.py` | Pipeline relevant (3 LLM, voting) và metric |

## Dữ liệu cần chuẩn bị (không nằm trong gói)

Đặt vào `inputs/` hoặc sửa `paths` trong `config.json`:

| Khóa | Yêu cầu |
| --- | --- |
| `kg_nodes`, `kg_edges` | KG đã gộp VietMedKG + MeSH. Node: `id,label,name_vi,name_en,vmk_kind,mesh_entry_terms,mesh_scope_note,vmk_description`; edge: `src,dst,type` |
| `corpus_vi`, `corpus_en` | JSONL / JSONL.GZ: `doc_id` (EN có thể dùng `chunk_id`), `title`, `text`, `url`, `pmid`, `metadata`. Bản ghi không có `text` bị bỏ qua |
| `en_mesh_manifest` | Parquet theo bài PubMed: `pmid, has_mesh, descriptor_uis, major_descriptor_uis` |

## Chạy

Python 3.8+, Linux.

```sh
pip install -r requirements.txt
cp .env.example .env     # điền LLM_API_KEY, DENSE_API_URL
./run.sh                 # kết quả: work/results/report.md
```

Mọi đầu ra nằm trong `work/`. Các bước gọi API (`dense`, `link_queries`, `judge`) chạy lại được và chỉ
gửi phần còn thiếu. `python -m medevolve.judge --status` xem tiến độ mà không gọi API.

## Phương pháp

- **Baseline:** BM25 trên một index chung VI+EN (query VI hoặc query EN tương ứng); BGE-M3 dense với
  query VI; Hybrid = RRF (k = 60) của BM25 VI và BGE-M3. Top 1000, gộp chunk về bài.
- **KG:** KG tham chiếu được đóng băng. Không bước nào thêm node, cạnh hay alias vào KG.
- **Rerank:** `min-max(điểm baseline) + λ × field / max(field)`; `field` là BM25 trên concept ID.
- **Relevant:** đa số của Qwen, GLM, DeepSeek; mỗi request một cặp, luôn dùng query tiếng Việt.
  Nếu bộ lọc nội dung từ chối, nhãn lấy từ các model còn lại khi chúng thống nhất.
- **Metric:** P@10, nDCG@10 (ideal từ pool đã chấm của 8 setting), MRR@10, Hit@k (`evaluation.hit_k`);
  hoán vị dấu theo query, 10.000 lần, chưa hiệu chỉnh nhiều so sánh.

## Lưu ý khi báo cáo

- `λ = 0,4` là giá trị cố định, đã chọn trên một bộ 100 query development tách biệt (chọn khi Hybrid còn
  lấy từ API ngoài). Code chọn tham số và query development không nằm trong gói. Không chỉnh tham số theo
  kết quả trên 100 query test.
- Các số đã chạy trước đây dùng KG có thêm alias sinh từ query development ở bước liên kết query và
  prompt chấm không cố định ngôn ngữ query. Chạy gói này cần liên kết và chấm lại; số có thể khác.
- API dense xếp hạng trên collection của server rồi mới lọc về corpus cục bộ.
- Nhãn relevant do LLM chấm, chưa có người kiểm định.
