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
curl.exe -o data/mesh/supp2026.gz https://nlmpubs.nlm.nih.gov/projects/mesh/MESH_FILES/xmlmesh/supp2026.gz
& $py -c "import gzip,shutil; [shutil.copyfileobj(gzip.open(f'data/mesh/{n}.gz'), open(f'data/mesh/{n}.xml','wb')) for n in ('desc2026','supp2026')]"
```

`desc2026.xml` ≈ 300 MB, 31.110 descriptor, ~135k term. `supp2026.xml` ≈ 790 MB, 324.046 Supplementary Concept
Record (SCR: ~249k hóa chất, ~65k sinh vật, ~6,5k bệnh hiếm, ~1,2k phác đồ, ...), ~729k term. Cả hai **chỉ có tiếng
Anh**. `run_live.py` nạp cả hai theo mặc định (paper: alignment so với descriptor, entry term, SCR và quan hệ phân
cấp): snapshot id `mesh-desc2026-supp2026`, digest SHA-256 của cả hai file được ghim trong manifest. Chi phí: nạp
~1 phút, RAM đỉnh ~5 GB (chỉ descriptor: ~1 GB); index Module 3 phần MeSH dựng một lần (~50 s), mỗi truy vấn
~0,7 s. `--no-mesh-supp` = chỉ descriptor (snapshot `mesh-desc2026` của các lần chạy trước khi có SCR; KG/cache
của hai snapshot không lẫn nhau: `--kg` gắn snapshot khác bị từ chối, alignment key chứa digest).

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
| Module 2 | chỉ đọc run đã COMPLETED | inbox → run mới; `--extraction-runs-per-cycle N` chạy tối đa N run/chu kỳ. Chỉ run của **đúng profile `--profile`** và **thế hệ mới nhất** của phiên bản đó (trong profile ấy) mới được chạy; run của profile khác báo `SKIPPED:EXTRACTION_PROFILE_CHANGED`, thế hệ cũ báo `SKIPPED:SUPERSEDED_BY_GENERATION_n`, cả hai và `NOT_RUN:*` đều không chiếm suất. Câu trả lời VALIDATED đã có trong store cho request giống hệt được **phát lại** (0 cost, `REUSED`; các phần tử chỉ khác nhau ở ID, ví dụ hai link COREFERS_TO cùng trỏ về một mention, được ghép qua ID của mention), chỉ request mới mới gọi model; trần theo profile (`max_model_calls_per_run`…) |
| Agent Module 3/4 / judge LLM Module 5 | **chỉ cache** (`llm_cache.json`, `judge_cache.json`); miss → phán quyết luật + review (judge: `ERROR` → `PENDING_REVIEW`), có đếm | cache trước, miss thì gọi model; trần chung `--max-requests` (judge có trần riêng nếu có `--max-judge-requests`) |
| Mạng / tiền | không | có, theo các cờ trên |

```powershell
# Lặp lại bao nhiêu lần cũng được, không tốn gì: dùng store + cache của các lần trước
& $py scripts/run_live.py --cycles 2 --review approve-all --out out/live_rule
& $py scripts/run_live.py --alignment-policy configs/alignment_policy.9router.yaml --llm-cache out/live/llm_cache.json --cycles 2 --review approve-all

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
| `kg_initial.json` / `kg_after.json` | G_0 và đồ thị sau cùng (kèm MeSH: ~110 MB mỗi file với SCR, ~15 MB chỉ descriptor) |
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

### Thực nghiệm có reviewer người (file quyết định JSON)

`--review approve-all` chỉ là giả lập. Khi chạy thực nghiệm thật, mỗi cấu hình dùng **một file quyết định riêng**:

```powershell
& $py scripts/run_cycles.py --stream out/live/stream.json --kg out/live/kg_initial.json --variant full `
    --mesh-desc-xml data/mesh/desc2026.xml --mesh-supp-xml data/mesh/supp2026.xml --alignment-policy configs/alignment_policy.9router.yaml `
    --llm-cache out/live/llm_cache.json --review-file review/full.json [--max-requests 20] --out out/exp_full
```

Khi có `--review-file`, **Module 3 chạy trực tiếp trên G_{t-1}** ở mỗi chu kỳ (`--align live`, mặc định), nên alias
và local concept do reviewer duyệt sẽ ảnh hưởng đến alignment sau đó. Cách này cần bản MeSH đầy đủ (`--mesh-desc-xml`
hoặc `--mesh`), vì phần chiếu MeSH trong `kg_initial.json` không có cấu trúc concept. Phải dùng đúng bộ file
đã tạo `kg_initial.json`: có SCR thì thêm `--mesh-supp-xml data/mesh/supp2026.xml` (snapshot id phải khớp).

- Câu trả lời của agent lấy từ `--llm-cache` (dùng chung cache với `run_live.py`). Khi cache miss, script chỉ gọi
  model nếu có `--max-requests N` (trần tính qua mọi lần chạy, ledger `review/full.llm_requests.json`). Nếu không,
  mention đó **DEGRADED**: lấy phán quyết luật và cần review.
- Mọi quyết định của Module 3, kể cả DEGRADED, được ghi vào `review/full.alignments.jsonl`, với khóa là nội dung
  đồ thị đã đọc. Chạy lại một chu kỳ đã ghi thì phát lại đúng quyết định cũ mà không gọi model; một đồ thị khác
  (do quyết định review khác) không bao giờ dùng lại chúng. File này là một phần của bản ghi thực nghiệm: giữ nó
  cùng với file review.
- `--retry-degraded`: quyết định lại các mention DEGRADED (ví dụ sau khi tăng `--max-requests`). Việc này chỉ được
  phép khi chưa có quyết định review nào dựa trên chu kỳ đó; nếu đã có thì bị từ chối (`REPLAY_DIVERGED`).
- `--align stream`: dùng kết quả Module 3 lưu trong stream (tính một lần, trên đồ thị của lần chạy tạo stream).
  Chỉ dùng cho demo.
- Thời điểm có hiệu lực: đề xuất được duyệt sau chu kỳ t được **áp trong** chu kỳ t+1, sau khi Module 3 đã align
  batch của chu kỳ t+1 trên G_t. Vì vậy alias mới duyệt bắt đầu ảnh hưởng alignment từ chu kỳ t+2.

1. Lần chạy đầu tiên chạy chu kỳ 1, ghi các review task còn mở vào `review/full.json` (`"decision": null`), rồi
   dừng với **mã thoát 3**. Mỗi task có: `summary`, `statement` (với claim), `payload`, `evidence` (quote kèm
   ngữ cảnh, phần được trích nằm trong `⟦…⟧`), `document` (nguồn, ngôn ngữ, trust tier), `validation` (gate,
   mã lý do, kết quả judge) và `depends_on`.
2. Reviewer điền vào từng task `decision` (`APPROVE` | `REJECT` | `DEFER`), `reviewer` (ID của mình) và
   `reason`. Không sửa các trường khác.
3. Chạy lại **đúng lệnh cũ**. Script phát lại từ G_0, áp các quyết định đã có, chạy chu kỳ tiếp theo và dừng
   ở các task mới. Lặp lại cho đến khi script trả **mã 0**; chỉ khi đó mới có `metrics.json` và các file kết quả.

Quy tắc:

- Review chỉ diễn ra **giữa** các chu kỳ. Task của chu kỳ cuối không được xuất ra; đề xuất còn chờ sau chu kỳ
  cuối tính là không được chấp nhận. `metrics.review_tasks` = số task đã tạo / approve / reject / còn mở.
- `DEFER`: đề xuất vẫn ở trạng thái chờ (chỉ chặn các đề xuất phụ thuộc vào nó) và không bị hỏi lại.
- File gắn với đúng một thực nghiệm: biến thể, hash của stream/KG/MeSH, số chu kỳ và ba policy. Dùng file của
  cấu hình khác thì bị từ chối (`EXPERIMENT_MISMATCH`, **mã 2**).
- Sau mỗi chu kỳ, file lưu digest trạng thái. Lần chạy lại với cùng các quyết định trước đó phải ra đúng digest
  đó (`replay VERIFIED`). Nếu không (code, cache model hoặc dữ liệu đã đổi) thì bị từ chối (`REPLAY_DIVERGED`,
  mã 2).
- Đổi một quyết định cũ là được phép: các chu kỳ sau được tính lại (`RECOMPUTED`). Quyết định của những task
  không còn được tạo ra chuyển vào `orphaned`; chúng được giữ lại, không bị xóa.
- Mọi timestamp lấy từ đồng hồ logic gắn với stream, nên cùng đầu vào và cùng quyết định cho ra file giống hệt
  từng byte. Digest của mỗi chu kỳ bao gồm cả phán quyết của Module 3.
- Thử trên bài Addison (2026-11-25, chỉ dùng cache, policy `bio`): 117 mention, 109 DEGRADED (cache chỉ có câu
  trả lời cho một số ít mention), 112 review task cho một bài. Muốn giảm số task thì cần gọi model
  (`--max-requests`) và/hoặc nguồn có trust tier được auto-accept.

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
  `alignment_policy.9router.yaml` dùng LLM agent (`IR-benchmark` qua 9router; `alignment_policy.live.yaml` dùng OpenRouter `tencent/hy4-flash` đã bị xóa 2026-11-26 — chưa phải
  quyết định D8): agent tự viết truy vấn tiếng Anh vào cùng index; EXACT/SYNONYM chỉ dựa vào model vẫn bị đánh
  dấu review (`review_model_only_equivalence`). Lỗi provider → `DEGRADE` (phán quyết luật + review).
- Judge của Module 5 trong `run_live.py` mặc định là **LLM** (`configs/validation_policy.agent.yaml`:
  `IR-benchmark` qua 9router, key `NINEROUTER_KEY`, cùng endpoint với agent Module 3/4). Judge kiểm tra V4 cho
  từng ENRICH_DESCRIPTION / ENRICH_CLAIM: evidence có ủng hộ không, phải trích span ID, báo qualifier bị thiếu.
  Replay: chỉ dùng `judge_cache.json`, miss → `ERROR` → `PENDING_REVIEW` (không bao giờ tính là ủng hộ). Baseline
  `lexical` (không gọi model): `--policy configs/validation_policy.yaml`. `run_cycles.py` giữ mặc định lexical
  (fixture demo/test); bật judge LLM bằng `--policy configs/validation_policy.agent.yaml` (cache
  `<review file>.judge_cache.json` hoặc `--judge-cache`, trần chung `--max-requests`).
- Không có gold: `A_align` = null. Không dùng các con số này làm kết quả nghiên cứu.
- Mọi thứ của Module 3–6 vẫn chạy trên store in-memory (chưa có PostgreSQL/Neo4j); trạng thái giữa các lần chạy
  chỉ được giữ qua `--kg kg_after.json` và các cache. Module 1/2 thì bền (SQLite): chạy lại ở replay luôn thấy
  đúng những gì Module 1/2 đã làm.

## Lần chạy với model `bio` (9router từ xa, 2026-11-24)

Profile `configs/extraction/medical-vi-zh-bio.yaml` (key `API_KEY_1`, prompt CHECK v2 qua `prompt_files`),
policy `configs/alignment_policy.bio.yaml` — **đã xóa 2026-11-26** cùng các config `bio*` khác (xem
`docs/decision-log.md`); đoạn này chỉ còn là lịch sử. Địa chỉ router không nằm trong repo: cả hai dùng `base_url_env:
BIO_ROUTER_BASE_URL`, đặt `BIO_ROUTER_BASE_URL=http://<host>:20128/v1` trong `.env` (`run_live.py` tự đọc `.env`;
CLI Module 2 thì phải export: `source <(grep -E '^(API_KEY_1|BIO_ROUTER_BASE_URL)=' .env)` trong `set -a`). Gate đã đổi: `empty_supported` bị bỏ qua khi có record
(`docs/decision-log.md`). Module 2 (run `ext_e807fc86…`): 83 call → 32/37 unit (29 PASSED, 3 EMPTY_VALID),
5 unit kẹt do lỗi trích xuất (EVIDENCE_FIELD_INVALID, MODALITY_DROPPED, ASSERTION_EVIDENCE_MISSING,
SPAN_AMBIGUOUS); 2 lần `PROVIDER_USAGE_EXCEEDS_RESERVATION` (upstream đếm token prompt nhiều hơn cận theo
byte). Run chưa COMPLETED: tài liệu chờ review, không vào Module 3–6. (Một demo partial cũ trên run này,
`out/live_bio*`, dùng lối `--stream` đã bị bỏ; nhận xét còn giá trị từ đó: Module 3 căn chỉnh từng mention,
không dùng lại quyết định cho cùng surface trong một tài liệu, nên ngân sách agent có thể hết trước khi tới
chủ ngữ của các claim.)

