# Chạy thử toàn pipeline với dữ liệu thật

Luồng: `scripts/run_live.py` chạy **Module 1–6 theo chu kỳ** (`medevolve/orchestration/pipeline.py`). Mỗi chu kỳ:
**Module 1** thu thập (tùy chọn) → **Module 2** nhận event và chạy run trích xuất (tùy chọn) → **cổng bàn giao**:
chỉ tài liệu có run COMPLETED đã verify mới sang → **Module 3–6** trên G_{t-1} với **MeSH chính thức của NLM**.
Tài liệu chưa xong (đang review, chưa chạy…) được liệt kê là *đang chờ* và vào chu kỳ đầu tiên sau khi xong.
**Không bao giờ bàn giao kết quả partial** (`docs/decision-log.md`, 2026-11-25). Các bước 1–3 bên dưới chạy
Module 1/2 bằng CLI riêng; bước 4 chạy cả vòng.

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

## 2b. Module 2 qua 9router (thay OpenRouter)

Profile `configs/extraction/medical-vi-zh-9router.yaml` có `backend.endpoint` (base_url, `api_key_env:
NINEROUTER_KEY`, context_length) → CLI dùng `OpenAICompatibleBackend`: preflight chỉ `GET /models`; không pin
provider; tên model upstream được lưu theo từng call (không bắt buộc = `IR-benchmark`); schema output được nêu
thêm trong một system message (9router→Gemini bỏ qua `response_format`), một lớp ```json fence được gỡ, kiểm
schema giữ nguyên; router không báo giá → cost ước tính từ token thật × giá danh nghĩa trong profile, đánh dấu
`ESTIMATED_FROM_PROFILE_NOMINAL_PRICES`. Trần thật là `max_model_calls_per_run: 95`.

```bash
set -a; source <(grep '^NINEROUTER_KEY=' .env); set +a      # CLI không tự đọc .env
python -m medevolve.extraction --profile configs/extraction/medical-vi-zh-9router.yaml doctor
python -m medevolve.extraction --profile configs/extraction/medical-vi-zh-9router.yaml run --document-version DV_ID --variant EXT-B1-DIRECT
```

Lần chạy 2026-11-24 (bài Addison, 37 unit, EXT-B1-DIRECT, run `ext_d4dfa6ef…`): 61 call; 18/37 unit xong (16 PASSED, 2 EMPTY_VALID), 14 chưa chạy, 5 kẹt review. Nguyên nhân: (1) 7 unit `CONTEXT_UNRESOLVED` (tên bệnh chỉ ở heading) — retry kèm HEADING giải quyết được 4, 3 unit hết 2 lượt đọc ngữ cảnh và bản nháp của model vẫn bị gate trả về; (2) upstream chập chờn: Gemini free tier hết quota (403/429 → 503), rồi model fallback chậm → timeout 120 s (`MODEL_OUTCOME_UNKNOWN`) làm run dừng mỗi lần, cần quyết định review mới chạy tiếp. Run chưa COMPLETED nên Module 3–6 chưa chạy trên output thật. Run hết hạn (`run_deadline_seconds`) thì `reprocess`. Mặc định reprocess là một lần lặp **độc lập** (gọi
model lại); `reprocess RUN_ID --reuse-responses --reason ...` thì phát lại mọi câu trả lời VALIDATED của các run
cha cho request giống hệt (so khớp sau khi bỏ id riêng của run, `medevolve/extraction/reuse.py`), ghi thành attempt
`accounting_status=REUSED` (0 call, 0 cost, `reused_from_attempt_id`), gate chạy lại trên đó. Timeout/5xx/output
lỗi không bao giờ được dùng lại. Lease của worker = max(180 s, timeout + 60 s) nên timeout có thể > 120 s
(trần 600 s).

Lần 2 (run `ext_f578adf2…`, thế hệ 2, `--reuse-responses`): dùng lại được ngay, nhưng upstream fallback
`gemini-3.8-flash` cũng hết quota free tier (429) sau 3 call → dừng. Tổng thử nghiệm: 66 request.

Lần 3 (run `ext_2eefb767…`, profile `medical-vi-zh-subagent.yaml`: sub-agent Claude Code (haiku) trả lời qua
file, `backends/exchange.py` + `scripts/exchange_wait.py`; `reprocess --reuse-responses --reuse-across-models`):
49 câu trả lời Gemini được phát lại, 44 câu trả lời Haiku (0 lỗi schema). Kết quả 29/37 unit (18 từ Gemini: 38
mention, 11 claim HAS_SYMPTOM; 11 từ Haiku: 26 mention, 0 claim), 4 review, 4 chưa chạy → chạm trần 44
(`BUDGET_EXHAUSTED`); tổng thử nghiệm 110/120. Module 3 qua file: `run_live.py --mode live --alignment-policy
configs/alignment_policy.subagent.yaml --exchange out/live_subagent/exchange_m3 --max-requests 10`.

Lần 4 (+26 request được duyệt; run `ext_5a9b0ba7…`, trần 16): 8 câu trả lời Haiku mới → vẫn 29/37; 8 unit
còn lại không thể tiến tiếp nếu không có người sửa bản trích (hết lượt đọc ngữ cảnh, hoặc CHECK của Haiku báo
`SEMANTIC_COVERAGE_UNRESOLVED`/`CHECKER_REFERENCES_INVALID`). Run chưa COMPLETED.

**Demo partial đã bỏ (2026-11-25).** Trước đây 29 unit đã qua gate được gộp thành một `ExtractionResult`
gắn `PARTIAL_DEMO` rồi đưa vào Module 3–6 qua `run_live.py --stream` (`out/live_partial*`). Lối này đã bị
xóa: `--stream` không còn, và `CycleRunner` từ chối mọi extraction gắn nhãn partial (`EXTRACTION_PARTIAL`).
Các thư mục `out/live_partial*` chỉ là dấu vết của demo cũ, không phải kết quả.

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

## 4. Module 1–6 theo chu kỳ

Hai chế độ:

| | `--mode replay` (mặc định) | `--mode live` |
|---|---|---|
| Store Module 1/2 | mở **chỉ đọc** | ghi được |
| Module 1 | không chạy | `--acquire SOURCE` (mỗi chu kỳ một run; `ACQ-B0` không gọi LLM) |
| Module 2 | chỉ đọc run đã COMPLETED | inbox → run mới; `--extraction-runs-per-cycle N` chạy tối đa N run/chu kỳ. Câu trả lời VALIDATED đã có trong store cho request giống hệt được **phát lại** (0 cost, `REUSED`), chỉ request mới mới gọi model; trần theo profile (`max_model_calls_per_run`…) |
| Module 3 agent / judge LLM | **chỉ cache** (`llm_cache.json`, `judge_cache.json`); miss → phán quyết luật + review, có đếm | cache trước, miss thì gọi model; trần `--max-requests` / `--max-judge-requests` |
| Mạng / tiền | không | có, theo các cờ trên |

```powershell
# Lặp lại bao nhiêu lần cũng được, không tốn gì: dùng store + cache của các lần trước
& $py scripts/run_live.py --cycles 2 --review approve-all --out out/live_rule
& $py scripts/run_live.py --alignment-policy configs/alignment_policy.live.yaml --llm-cache out/live/llm_cache.json --cycles 2 --review approve-all

# Live: Module 2 chạy tối đa 1 run/chu kỳ qua 9router, Module 3 agent tối đa 10 request
& $py scripts/run_live.py --mode live --profile configs/extraction/medical-vi-zh-9router.yaml --extraction-runs-per-cycle 1 --alignment-policy configs/alignment_policy.9router.yaml --max-requests 10 --cycles 2 --review approve-all

# Live có Module 1: mỗi chu kỳ thu thập incremental trước
& $py scripts/run_live.py --mode live --acquire youmed_vi --acquire-mode incremental --cycles 3
```

Không có `--acquire`: các phiên bản tài liệu được chia thành `--cycles` chu kỳ theo `fetched_at` (replay theo thời
gian). Có `--acquire`: mỗi chu kỳ lấy mọi thứ có trong store sau run Module 1 của chu kỳ đó.

Script in ra mỗi chu kỳ: run Module 1/2 (số call thật / số call phát lại), tài liệu **vào** Module 3–6 (kèm số
chu kỳ trễ), tài liệu **đang chờ** extraction (trạng thái, số unit chưa xác nhận, lý do review), mapping types,
từng đề xuất với phiên bản đồ thị `(t, j)`, outcome, Δ+/Δ-; cuối cùng là metrics (N_con, N_rel…). Tài liệu
đang chờ: review bằng `python -m medevolve.extraction serve` / `review --task ...`, rồi chạy lại script — run
COMPLETED sẽ vào chu kỳ kế tiếp. Script trả mã 1 nếu không tài liệu nào vào được Module 3–6.

Tùy chọn hay dùng: `--source youmed_vi`, `--extraction-variant EXT-FULL` (lọc run được đọc), `--intake-variant`,
`--no-response-reuse` (run Module 2 là lần lặp độc lập), `--auto-accept-tier TIER` (YouMed đang là
`UNASSESSED`, nên mặc định mọi thứ đi review), `--kg out/live/kg_after.json` (chạy tiếp từ đồ thị lần trước;
lưu ý: mọi tài liệu hoàn tất lại được bàn giao, trạng thái chu kỳ chưa được lưu giữa các lần chạy),
`--review none` (giữ đề xuất ở trạng thái chờ).

Với `--review approve-all`, script thêm một chu kỳ cuối không có việc Module 1/2: đề xuất được duyệt giữa các chu
kỳ chỉ được áp ở chu kỳ **sau**. Đây là giả lập reviewer **đề xuất** cho demo, **không** phải đánh giá lâm
sàng, và **không** review extraction của Module 2.

### Kết quả (`out/live/`)

| File | Nội dung |
|---|---|
| `alignments.json` | Mỗi mention: surface, entity type, mapping type, MeSH target + nhãn, review, 3 ứng viên đầu |
| `local_layer.json` | Chỉ phần MedEvolve thêm vào (local concepts, lexical terms, descriptions, claims) |
| `reports.json` / `metrics.json` | Báo cáo từng chu kỳ/bước, metrics của paper |
| `relations.json` | Quan hệ được chấp nhận kèm evidence trích dẫn (đầu vào blinded review) |
| `kg_initial.json` / `kg_after.json` | G_0 và đồ thị sau cùng (kèm MeSH, ~15 MB) |
| `pipeline.json` | Mỗi chu kỳ: run Module 1/2, tài liệu vào (kèm độ trễ), tài liệu đang chờ và lý do |
| `stream.json` | Chỉ bản ghi + extraction hoàn chỉnh đã vào Module 3–6 (theo đúng chu kỳ) + alignment đã tính |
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
  chỉ được giữ qua `--kg kg_after.json` và các cache. Module 1/2 thì bền (SQLite): chạy lại ở replay luôn thấy
  đúng những gì Module 1/2 đã làm.

## Lần chạy với model `bio` (9router từ xa, 2026-11-24)

Profile `configs/extraction/medical-vi-zh-bio.yaml` (key `API_KEY_1`, prompt CHECK v2 qua `prompt_files`),
policy `configs/alignment_policy.bio.yaml`. Địa chỉ router không nằm trong repo: cả hai dùng `base_url_env:
BIO_ROUTER_BASE_URL`, đặt `BIO_ROUTER_BASE_URL=http://<host>:20128/v1` trong `.env` (`run_live.py` tự đọc `.env`;
CLI Module 2 thì phải export: `source <(grep -E '^(API_KEY_1|BIO_ROUTER_BASE_URL)=' .env)` trong `set -a`). Gate đã đổi: `empty_supported` bị bỏ qua khi có record
(`docs/decision-log.md`). Module 2 (run `ext_e807fc86…`): 83 call → 32/37 unit (29 PASSED, 3 EMPTY_VALID),
5 unit kẹt do lỗi trích xuất (EVIDENCE_FIELD_INVALID, MODALITY_DROPPED, ASSERTION_EVIDENCE_MISSING,
SPAN_AMBIGUOUS); 2 lần `PROVIDER_USAGE_EXCEEDS_RESERVATION` (upstream đếm token prompt nhiều hơn cận theo
byte). Run chưa COMPLETED: tài liệu chờ review, không vào Module 3–6. (Một demo partial cũ trên run này,
`out/live_bio*`, dùng lối `--stream` đã bị bỏ; nhận xét còn giá trị từ đó: Module 3 căn chỉnh từng mention,
không dùng lại quyết định cho cùng surface trong một tài liệu, nên ngân sách agent có thể hết trước khi tới
chủ ngữ của các claim.)

