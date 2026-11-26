# Module 2 — local extraction agent

Runtime hỗ trợ `EXT-B1-DIRECT`, `EXT-B2-FIXED` và `EXT-FULL`, dùng SQLite/artifact
store cùng Module 1. Đã có exact grounding, kiểm support/coverage, quy tắc assertion
VI/ZH, context/table routing, repair hữu hạn, native tool controller, review,
CLI, API và viewer. Kiểm thử HTTP provider double chứng minh hành vi kỹ thuật;
pilot model thật và chất lượng nguồn VI/ZH vẫn phải được đo riêng.

## Cài đặt

Chạy từ repository root, dùng môi trường Python của dự án:

```powershell
$py = '.\.venv\Scripts\python.exe'
& $py -m pip install --no-deps --no-build-isolation -e .
& $py -m medevolve.extraction init
& $py -m medevolve.extraction schemas --output schemas/extraction
```

Migrations 002–005 nối tiếp 001 bằng cùng runner M1. Migration 005 thêm split
parents, API idempotency và review decision audit. `init` không consume/ACK events.
JSON schemas được xuất từ Pydantic; CI kiểm schema được lưu khớp models.

## Để agent nhận OpenRouter key trên Windows

Mỗi tiến trình nhận bản sao biến môi trường khi được mở. Đặt key trong terminal
khác không cập nhật app agent đang chạy. Trong PowerShell của Windows, nhập key
qua prompt ẩn rồi lưu vào môi trường User:

```powershell
$secureKey = Read-Host 'OpenRouter API key' -AsSecureString
$env:OPENROUTER_API_KEY = [System.Net.NetworkCredential]::new('', $secureKey).Password
[Environment]::SetEnvironmentVariable('OPENROUTER_API_KEY', $env:OPENROUTER_API_KEY, 'User')
Remove-Variable secureKey
```

Đóng hoàn toàn app chạy agent và mở lại, rồi kiểm tra:

```powershell
$py = '.\.venv\Scripts\python.exe'
& $py -m medevolve.extraction doctor
```

Kết quả cần có `api_key_visible: true` và `ready: true`. `doctor` kiểm endpoint,
model revision, giá, schema support và auth; không tạo paid generation. Không gửi
key vào chat, YAML, Git hoặc artifacts. Codex có thể lọc subprocess environment
qua `shell_environment_policy`; chỉ kiểm cấu hình này nếu key đã có trong tiến
trình mới mà shell vẫn không thấy. Xem [tài liệu cấu hình môi trường chính thức](https://learn.chatgpt.com/docs/config-file/config-advanced#shell-environment-policy).

Windows sandbox có thể chạy shell bằng tài khoản riêng, ví dụ
`codexsandboxoffline`. Khi đó `GetEnvironmentVariable(..., 'User')` đọc môi trường
của tài khoản sandbox; giá trị rỗng không chứng minh tài khoản Windows chính chưa
cấu hình key. Kiểm tra bằng `whoami`. Trong pilot ngày 2026-11-23, `doctor` chạy
bằng tài khoản chính và nạp key User vào chính process đã trả `ready: true`.
Agent dùng lệnh ngoài sandbox được cấp quyền cho doctor/pilot, giữ key trong bộ
nhớ và không đổi cấu hình sandbox. Xem [OpenAI Docs về Windows sandbox](https://learn.chatgpt.com/docs/windows/windows-sandbox).

## Input, enqueue và các biến thể

```powershell
& $py -m medevolve.extraction verify-input --document-version DOCUMENT_VERSION_ID
& $py -m medevolve.extraction enqueue --document-version DOCUMENT_VERSION_ID --variant EXT-FULL
& $py -m medevolve.extraction run --document-version DOCUMENT_VERSION_ID --variant EXT-FULL
& $py -m medevolve.extraction status EXTRACTION_RUN_ID
```

`verify-input` mở DB read-only. `enqueue` chỉ tạo job/units. `run` gọi model và mặc
định B1 để giữ tương thích CLI; chỉ định `--variant` khi cần B2 hoặc FULL.

| Biến thể | Hành vi |
|---|---|
| EXT-B1-DIRECT | Một extraction và một checker mỗi unit; lỗi cần review |
| EXT-B2-FIXED | Mention pass, extraction giữ mentions, checker; context/repair theo thứ tự cố định |
| EXT-FULL | Extraction/check nhanh; lỗi đo được kích hoạt native tool controller chọn context, repair (theo `error_record_ids`), split hoặc review. Runtime tự resolve + check draft mới, tự finish unit đã ready, và tự chuyển review khi lỗi lặp lại y hệt sau repair, hết repair, hoặc chạm `limits.max_model_calls_per_unit` (decision-log 2026-11-26) |

Gate báo mọi record lỗi trong `details.errors` (ID nội bộ của draft, mã, chi tiết như `invalid`/`allowed`/`missing`),
để một lần repair sửa được tất cả. `field_path` dạng `claims[i].X` / `claim.X` / `author_stance` được
viết lại tất định và ghi vào `field_path_rewrites` của gate report.

Controller dùng `tool_choice: auto`. Executor kiểm unit/profile/draft/report IDs,
target records, source scope, budget và finish preconditions. Mọi call kể cả
MENTIONS/CHECK/CONTROL/REPAIR/retries dùng cùng budget ledger. Tool observation,
decision, request/response và lineage được lưu; không lưu hidden reasoning.

```powershell
& $py -m medevolve.extraction intake --limit 5 --variant EXT-FULL
& $py -m medevolve.extraction worker --once --limit 1 --variant EXT-FULL
```

Worker nhận `document.version.created` và lifecycle superseded/revert/removal theo
receipt riêng. Không xóa evidence lịch sử hoặc tự thu hồi KG. Global ACK của
consumer khác không làm mất job M2; lifecycle events vẫn dành cho downstream.
Worker xử lý jobs đã enqueue theo variant của chính job; `--variant` áp dụng cho
jobs mới nhận từ M1. Bỏ `--once` để chạy worker liên tục.

## Gates, context và trạng thái

Span dùng Unicode code point tuyệt đối trong normalized document. Model trả
quote/block/range hints, runtime tính offsets/IDs/hashes. Separator chèn giữa
segments không làm evidence. Exact grounding chứng minh vị trí nguồn; semantic
checker kiểm support/coverage độc lập. Evidence không phải xác minh y khoa.

Quy tắc VI/ZH có version phát hiện mất negation/modality, pseudo-negative, nhóm áp
dụng và số/đơn vị. Đây là conservative risk gates; trường hợp chưa rõ đi repair
hoặc review, không tự sửa polarity. Qualifiers giữ nguyên tiếng nguồn.

B2/FULL hỗ trợ bảng HTML chữ nhật có header rõ, dẫn chứng từng ô và kiểm cùng hàng,
population/age/dose từ header, điều kiện số từ caption. Bảng gộp ô, nhiều tầng,
footnote liên kết không rõ hoặc PDF table chưa có cell map đi
`TABLE_CONTEXT_INCOMPLETE`. B1 giữ bảng ở review. Context chỉ trong cùng version,
cùng section; không truy cập web hoặc tài liệu khác. Split chỉ tại ranh giới câu,
giữ đủ primary ownership và child ledger. Atomic unit quá lớn đi review.

Chỉ khi mọi leaf unit PASSED/EMPTY_VALID và mọi action đã hoàn tất mới commit
records/result/outbox nguyên tử. Các trạng thái cần xử lý:

- `WAITING_INPUT`: thiếu chunks; chạy lại enqueue đúng version/variant sau khi M1 bổ sung.
- `BLOCKED_UPSTREAM`: artifact/hash/mapping hỏng; sửa M1 trước.
- `REVIEW_REQUIRED`: context, semantics hoặc budget chưa đạt; không phát completed.
- `FAILED`: lỗi provider không phục hồi trong lượt chạy hoặc operator từ chối.

Cap pilot dùng chung ID `limits.pilot_id` của profile cho mọi run/generation/variant trong DB.
Profile cuối đặt `pilot_id: module2-final-budget-v1`, cap **0,15 USD** (`max_cost_usd_per_run`
0,06) vì số dư key chỉ còn 0,2 USD; ledger cũ `module2-small-pilot-v1` đã chi khoảng 0,36 USD.
Ledger chỉ biết giá cấu hình và usage provider trả về, không biết số dư thật trên OpenRouter. Reserve trước call, settle theo usage; timeout outcome không rõ
giữ reservation và không tự gửi lại. 429/5xx có response retry tối đa 3 attempts.
Các giới hạn calls/tokens/context/repairs/decisions/deadline giữ qua resume/review.

## API, viewer và review

```powershell
& $py -m medevolve.extraction serve --port 8002
```

Mở `http://127.0.0.1:8002`. Chạy worker trong terminal riêng nếu muốn thực thi jobs.
`serve` chỉ phục vụ API/viewer, không tự gọi model. API chỉ bind loopback; POST
cần `X-MedEvolve-Local: 1`, Origin cùng host nếu có, và Idempotency-Key khi enqueue.

| Endpoint | Nội dung |
|---|---|
| POST /v1/document-versions/{id}/extract | Enqueue theo profile/mode/variant; cùng key khác body trả 409 |
| GET /v1/extraction-runs[/{id}] | Danh sách, status, coverage, budget, review |
| GET /v1/extraction-runs/{id}/result | Result 200; chưa commit trả 202 |
| GET /v1/extraction-runs/{id}/trace | Attempts và controller actions |
| GET /v1/extraction-runs/{id}/source | Snapshot gắn đúng version, blocks/units/currentness |
| GET /v1/evidence-spans/{id} | Quote, code point span và raw locators |
| GET /v1/extraction-review-tasks/{id} | Report/hash/revision, draft và context options |
| POST /v1/extraction-review-tasks/{id}/decision | Quyết định có revision/hash và actor/reason |

Viewer hiển thị source/records/qualifiers, highlight code point, raw locator,
trace và review. Source được render bằng text nodes để escape HTML. Quyết định
review gồm CORRECT_EXTRACTION, RETRY_WITH_CONTEXT, REJECT, REQUEST_UPSTREAM_FIX.
Correction là quyết định cuối cho unit đó: tạo human attempt, chỉ kiểm cơ học
(schema, registry, tham chiếu, quote khớp đúng offset, phạm vi bảng) ngay lúc gửi;
sai thì trả `REVIEW_DRAFT_INVALID` kèm mã gốc (422) và không ghi gì. Không gửi lại cho
checker LLM. Luật modality/phủ định/qualifier chỉ cảnh báo (trả trong `warnings`, ghi
vào gate report và `uncertainty_notes` của result). Unit thành PASSED; nếu là unit cuối
thì run được commit ngay, 0 call. RETRY_WITH_CONTEXT vẫn để model trích lại và qua mọi
gate kể cả checker. Không sửa result đã publish. Stale revision/hash trả 409. CLI tương đương:

```powershell
& $py -m medevolve.extraction review --task REVIEW_TASK_ID
& $py -m medevolve.extraction review --task REVIEW_TASK_ID --file data/review-decision.json
```

## Resume và kiểm chứng

```powershell
& $py -m medevolve.extraction resume EXTRACTION_RUN_ID
& $py -m medevolve.extraction reprocess EXTRACTION_RUN_ID --reason 'operator requested a new generation'
& $py -m medevolve.extraction verify EXTRACTION_RUN_ID
& $py -m medevolve.extraction replay EXTRACTION_RUN_ID
& $py -m medevolve.extraction export EXTRACTION_RUN_ID --output data/export/extraction/EXTRACTION_RUN_ID
```

Response journal và durable action intent giúp resume không lặp paid call đã lưu.
Deadline/budget không reset. Reprocess tạo generation mới có parent/reason nhưng
giữ cap pilot chung. Đổi profile/prompt/registry cần run mới. `verify/replay/export`
mở DB read-only, không gọi provider/ACK. Replay dựng lại records từ draft và
effective source unit đã lưu, chạy grounding/assertion/semantic verdict gates và
reducer, đối chiếu kết quả đã publish. Giữ cả artifact store và response receipts
khi chuyển DB. `real_model_observed`/`agentic_success` không lấy provider double làm
bằng chứng model thật; FULL chạy fast path mà chưa dùng controller cũng không
được tính là đã quan sát agentic success.

## Pilot và kiểm thử

```powershell
# Offline: ghim hai VI snapshots và import hai HTML ZH tổng hợp qua parser/gates M1.
& $py -m medevolve.extraction.pilot prepare
# Paid: chỉ chạy sau khi doctor ready; dùng cap chung 1 USD.
& $py -m medevolve.extraction.pilot run   # thêm --variant EXT-FULL (lặp lại được) để chạy riêng biến thể
& $py -m pytest -q
```

Prepared dataset ở `data/pilot/module2/dataset.json`, report ở
`data/pilot/module2/report.json`. Preparation không gọi mạng/model và không enqueue
job có deadline. Synthetic captures được ghi rõ LOCAL_SYNTHETIC_IMPORT; không là
nguồn ZH thật. Runner kiểm input/profile hashes, giữ report sau từng case, dùng
cùng snapshots cho ba biến thể và so author-provided synthetic expectations.
VI chưa có expert gold nên không xuất chất lượng VI giả định. Report luôn tách
kiểm chứng kỹ thuật, model thật và chất lượng chuyên gia; pilot nhỏ chưa đủ chứng
cứ để xác nhận các ngưỡng release nghiên cứu trong đặc tả.

## Kết quả pilot (đã dừng theo quyết định của operator)

Báo cáo ánh xạ acceptance test: [Module_2_AT_Report.md](Module_2_AT_Report.md).

Pilot được dừng sớm theo yêu cầu của operator; 2 lần chạy Addison FULL, hai tài liệu ZH tổng hợp
và hai lần chạy ZH thật còn lại **chưa thực hiện** trong cohort cuối. Tổng chi phí ghi nhận
trong ledger cũ dùng chung: khoảng 0,36 USD trên cap 1 USD, gồm khoảng 0,027 USD reservation của
lời gọi bị ngắt giữa chừng (giữ nguyên theo quy tắc outcome không rõ).

| Nội dung | Kết quả quan sát |
|---|---|
| ZH văn bản tổng hợp (FULL) | COMPLETED; replay xác nhận, không gọi model |
| ZH bảng tổng hợp | B2-FIXED và FULL COMPLETED, 2/2 quan hệ kỳ vọng (F1 1.0 trên nhãn tự viết); B1-DIRECT bị gate coverage bảng chặn, sang review |
| VI Hắc lào, Addison | Mọi biến thể đã chạy đều REVIEW_REQUIRED (23–37 trên 37–45 units): `RELATION_TYPE_INVALID`, `EVIDENCE_NOT_FOUND`, `OUTPUT_TRUNCATED`, `TYPE_CONFLICT` |
| ZH thật (a-hospital.com, 糖尿病/癣/肾上腺皮质功能减退症) | Thu thập qua Module 1 thành công; mới chạy trang 癣: FULL và B1 đều REVIEW_REQUIRED (29–30/42 units) |
| Replay/verify | 6/6 run COMPLETED qua `verify` và `replay`, không gọi model |

Nhận định và giới hạn:

- Đây là bằng chứng **kỹ thuật**: gates, journal, budget, replay, review routing và coverage
  hoạt động trên model thật. Gate chặn đúng các kết quả sai hoặc thiếu thay vì xuất kết quả.
- Không có biến thể nào hoàn tất trên tài liệu VI/ZH thật. Model rẻ `tencent/hy4-flash` là nguyên
  nhân chính được ghi nhận cho các lỗi quan hệ/bằng chứng; chưa có thí nghiệm model mạnh hơn.
- FULL còn dừng ở `ACTION_SCOPE_DENIED`. Điều tra từ dữ liệu đã lưu (không gọi model): controller
  viết `artifact_refs` trỏ tới artifact của lượt trước, không còn nằm trong state hiện tại của unit
  (3 trong 6 action `REQUEST_REVIEW` gần nhất của một run); executor chặn đúng thiết kế rồi unit
  chuyển sang review. Chưa nới gate này vì chưa kiểm chứng được trên model thật. `agentic_success`
  vẫn false trong mọi report cuối.
- Kết quả dao động giữa các lần chạy: ca bảng ZH FULL hoàn tất 2/2 ở lượt trước nhưng ở lượt
  chạy lại với profile cuối bị gate `QUALIFIER_DROPPED_UNRESOLVED` chuyển sang review.
- Không có gold chuyên gia; không có chỉ số chất lượng VI/ZH. Nhãn ZH tổng hợp do repo tự viết.
- ZH thật: adapter `mediawiki-article` **chưa qua review/release** của Module 1 (run ghi
  `REAL_FETCH_UNREVIEWED_ADAPTER`); quyền sử dụng `USER_OVERRIDE_UNVERIFIED`. robots.txt của
  a-hospital.com có `Content-Signal: ai-train=no, use=reference`: chỉ dùng cho pilot, không huấn
  luyện hay phân phối lại. Script: `evaluation/extraction/acquire_zh_real.py`. Các site ZH khác
  trong danh sách đã thử và không dùng được: cnkang.com chặn bot (405), zydcd.com không có
  robots, jbk.39.net không kết nối được; chưa thử các site còn lại.

Xem [kế hoạch](Module_2_Implementation_Plan.md),
[đặc tả](Module_2_Extraction_Functional_Spec_v1.0.md) và
[annotation guide](../evaluation/extraction/annotation_guide.md).
