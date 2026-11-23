# Chạy thử toàn pipeline với dữ liệu thật

Luồng: **Module 1** thu thập bài thật (SQLite `data/state.sqlite` + artifact store) → **Module 2** trích xuất
bằng model thật → `scripts/run_live.py` đọc kết quả đã kiểm chứng, nạp **MeSH chính thức của NLM**, rồi chạy
**Module 3–6** theo chu kỳ (Module 3 chạy trực tiếp trên G_{t-1} ở mỗi chu kỳ).

Lệnh viết cho PowerShell, chạy từ thư mục gốc repo. `$py = '.\.venv\Scripts\python.exe'`.

## 0. Một lần: môi trường + MeSH

```powershell
& $py -m pip install -r requirements.lock.txt; & $py -m pip install --no-deps -e .
New-Item -ItemType Directory -Force data/mesh
curl.exe -o data/mesh/desc2026.gz https://nlmpubs.nlm.nih.gov/projects/mesh/MESH_FILES/xmlmesh/desc2026.gz
& $py -c "import gzip,shutil; shutil.copyfileobj(gzip.open('data/mesh/desc2026.gz'), open('data/mesh/desc2026.xml','wb'))"
```

`desc2026.xml` ≈ 300 MB, 31.110 descriptor, ~135k term — **chỉ có tiếng Anh**. Snapshot id mặc định
`mesh-desc2026`, digest SHA-256 của file được ghim trong manifest. SCR (`supp2026.xml`, rất lớn) là tùy chọn:
`--mesh-supp-xml`.

## 1. Module 1 — thu thập

```powershell
& $py -m medevolve.ingestion init --all
& $py -m medevolve.ingestion run --source youmed_vi --mode bootstrap --variant ACQ-B0   # không gọi LLM
```

Registry hiện chỉ bật pilot YouMed 5 bài (`configs/source_registry.yaml`, `license_policy:
USER_OVERRIDE_UNVERIFIED`). `ACQ-Full` dùng controller LLM (cần key). Thêm nguồn = thêm source + adapter
đã review (xem README).

## 2. OpenRouter key

Module 2 bắt buộc gọi model. Đặt `OPENROUTER_API_KEY` theo [Module_2_Development.md](Module_2_Development.md)
(mục "Để agent nhận OpenRouter key trên Windows"), mở lại terminal/app, rồi:

```powershell
& $py -m medevolve.extraction doctor     # cần api_key_visible: true, ready: true; không tốn tiền
```

## 3. Module 2 — trích xuất

```powershell
& $py -m medevolve.extraction init
& $py -m medevolve.extraction worker --once --limit 10 --variant EXT-FULL   # nhận event M1 + chạy mọi job
```

Hoặc từng bài: `extraction run --document-version DV_ID --variant EXT-FULL`. Xem trạng thái:

```powershell
& $py -c "import sqlite3; db=sqlite3.connect('data/state.sqlite'); [print(*r) for r in db.execute('select run_id,document_version_id,variant,status from extraction_runs')]"
```

- Chỉ run **COMPLETED** mới sang bước 4. `REVIEW_REQUIRED` phải review (`extraction serve --port 8002` →
  http://127.0.0.1:8002, hoặc `extraction review --task ...`); pilot trước cho thấy với model rẻ phần lớn tài
  liệu thật rơi vào review.
- Ngân sách: profile `configs/extraction/medical-vi-zh-v1.yaml` giới hạn 0,06 USD/run, 0,15 USD tổng
  (`pilot_id`, ledger nằm trong DB). Hết ngân sách thì run dừng trước khi gọi; muốn tăng phải sửa profile
  (đổi profile = run mới).

## 4. Module 3–6 theo chu kỳ

```powershell
# Alignment bằng LLM agent (khuyến nghị cho vi/zh, xem bên dưới); 2 chu kỳ; reviewer giả lập duyệt hết
& $py scripts/run_live.py --alignment-policy configs/alignment_policy.live.yaml --cycles 2 --review approve-all

# Baseline luật (B3), không gọi model
& $py scripts/run_live.py --cycles 2 --review approve-all --out out/live_rule
```

Script in ra: các run được dùng/bỏ qua (mọi run đều được `verify` lại như `extraction verify`), MeSH snapshot,
rồi mỗi chu kỳ: mapping types của Module 3, từng đề xuất với phiên bản đồ thị `(t, j)`, outcome
(ACCEPTED / DEFERRED / REJECTED…), Δ+/Δ-, mã lý do; cuối cùng là metrics (N_con, N_rel…).

Tùy chọn hay dùng: `--source youmed_vi`, `--extraction-variant EXT-FULL`, `--auto-accept-tier TIER`
(bật auto-accept cho tier đó — YouMed đang là `UNASSESSED`, nên mặc định mọi thứ đi review), `--kg
out/live/kg_after.json` (chạy tiếp từ đồ thị lần trước), `--review none` (giữ đề xuất ở trạng thái chờ).

Với `--review approve-all`, script thêm một chu kỳ cuối không có bản ghi mới: đề xuất được duyệt giữa các chu
kỳ chỉ được áp ở chu kỳ **sau**. Đây là giả lập reviewer cho demo, **không** phải đánh giá lâm sàng.

### Kết quả (`out/live/`)

| File | Nội dung |
|---|---|
| `alignments.json` | Mỗi mention: surface, entity type, mapping type, MeSH target + nhãn, review, 3 ứng viên đầu |
| `local_layer.json` | Chỉ phần MedEvolve thêm vào (local concepts, lexical terms, descriptions, claims) |
| `reports.json` / `metrics.json` | Báo cáo từng chu kỳ/bước, metrics của paper |
| `relations.json` | Quan hệ được chấp nhận kèm evidence trích dẫn (đầu vào blinded review) |
| `kg_initial.json` / `kg_after.json` | G_0 và đồ thị sau cùng (kèm MeSH, ~15 MB) |
| `stream.json` | Bản ghi + extraction + alignment đã tính: chạy lại không tốn tiền |
| `llm_cache.json` | Cache câu trả lời của alignment agent (key gồm model + prompt hash + input) |

So sánh biến thể trên **cùng** dữ liệu, không gọi model:

```powershell
& $py scripts/run_cycles.py --stream out/live/stream.json --kg out/live/kg_initial.json --variant full --review approve-all
& $py scripts/run_cycles.py --stream out/live/stream.json --kg out/live/kg_initial.json --variant wo_validation --review approve-all
& $py scripts/run_cycles.py --stream out/live/stream.json --kg out/live/kg_initial.json --variant wo_alignment --review approve-all
```

(`wo_alignment` lấy MeSH từ `--kg` khi không có `--mesh`; đủ dùng vì `kg_initial.json` chứa mọi term.)

## Probe xuyên ngôn ngữ (9router, hoặc sub-agent Claude Code)

| Policy | Model | Cách gọi |
|---|---|---|
| `configs/alignment_policy.9router.yaml` (mặc định) | `IR-benchmark` qua `http://localhost:20128/v1` (combo reasoning, timeout 180 s) | HTTP, key `NINEROUTER_KEY` trong `.env` |
| `configs/alignment_policy.subagent.yaml` + `--exchange` | sub-agent Haiku của Claude Code | qua file: `exchange/pending/<key>.json` → `exchange/answers/<key>.txt` |

```powershell
& $py scripts/probe_crosslingual.py --mention "bạch hầu:DISEASE_OR_SYNDROME"   # 9router, thử 1 mention trước
& $py scripts/probe_crosslingual.py --max-requests 10                         # 4 thuật ngữ VI thật, B3 vs B4
& $py scripts/probe_crosslingual.py --policy configs/alignment_policy.subagent.yaml --exchange   # lặp theo vòng
```

Trần request là **tổng qua mọi lần chạy của cùng policy** (`out/probe_crosslingual/<9router|subagent>/`). API:
`llm_requests.json` giữ chỗ *trước* khi gửi (kể cả request lỗi/timeout), ghi mã HTTP + đầu nội dung lỗi. Exchange: mỗi
file trả lời tính 1 request; không ghi request mới khi số đã trả lời + đang chờ chạm trần. Chế độ exchange chạy theo
vòng: chạy script → sub-agent trả lời các file `pending` → chạy lại (SEARCH sinh request DECIDE ở vòng sau). Code agent,
prompt, parse và bất biến giữ nguyên; chỉ đường truyền khác. Sub-agent chạy trong Claude Code (system prompt riêng,
không chỉnh temperature) nên đây là probe, không phải đánh giá model có kiểm soát. Câu trả lời hợp lệ được cache.
9router đã dùng 3/10, cả 3 lỗi (upstream Gemini 403: cần billing).
Module 2 không chạy được trong 10 request: bài ngắn nhất (Addison) có 37 unit × ≥ 2 call.

## VI/ZH với MeSH chỉ có tiếng Anh

Ba lớp, đều không sửa MeSH chính thức và giữ evidence bằng ngôn ngữ gốc:

1. **Alias cục bộ đã duyệt** (`LOCAL_ALIAS`): khi reviewer chấp nhận một LINK EXACT/SYNONYM, Module 4 đề xuất
   `ENRICH_LEXICAL` → `LexicalTerm(lang=vi|zh)` DENOTES bản ghi MeSH trong lớp local. Lần sau index khớp exact
   alias đó → luật (B3) tự link SYNONYM, không cần model. Lớp này lớn dần theo chu kỳ.
2. **Bản dịch có giấy phép** nạp thành `MeshTerm(lang, source)` của snapshot (loader đã hỗ trợ; quyết định D10).
3. **Truy xuất xuyên ngôn ngữ** cho phần còn lại: agent B4 viết truy vấn tiếng Anh (`AGENT_SEARCH`), hoặc
   embedding đa ngôn ngữ (`retrieval.embedding`, đang tắt — D8). Chỉ là truy xuất: EXACT/SYNONYM không có Term/
   alias khớp surface luôn `requires_review` (`review_model_only_equivalence`); NIL khi không có truy xuất xuyên
   ngôn ngữ mang `CROSS_LINGUAL_RETRIEVAL_UNAVAILABLE`.

## Lưu ý khi đọc kết quả

- **MeSH chỉ có term tiếng Anh.** Với mention vi/zh, baseline luật không có term khớp chính xác: ứng viên chỉ
  đến từ n-gram ký tự (ví dụ "sốt" → "Soot") nên kết quả là AMBIGUOUS/NIL + review. Policy
  `alignment_policy.live.yaml` dùng LLM agent (model rẻ `tencent/hy4-flash`, cùng model với M1/M2 — chưa phải
  quyết định D8): agent tự viết truy vấn tiếng Anh vào cùng index; EXACT/SYNONYM chỉ dựa vào model vẫn bị đánh
  dấu review (`review_model_only_equivalence`). Lỗi provider → `DEGRADE` (phán quyết luật + review).
- Judge của Module 5 mặc định là `lexical` (không gọi model). Bật judge LLM bằng một bản copy của
  `configs/validation_policy.yaml` (`judge.kind: llm`, `judge.model`, tăng `policy_version`) và `--policy`.
- Không có gold: `A_align` = null. Không dùng các con số này làm kết quả nghiên cứu.
- Mọi thứ của Module 3–6 vẫn chạy trên store in-memory (chưa có PostgreSQL/Neo4j); trạng thái giữa các lần chạy
  chỉ được giữ qua `--kg kg_after.json` và `llm_cache.json`.
