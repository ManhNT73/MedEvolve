# Kế hoạch triển khai Module 2 — Extraction Agent

Ngày lập: 23/11/2026. Nhánh: `module-2`. Mốc code đã đối chiếu: `b871cb4`.

Đây là kế hoạch xây dựng; trạng thái triển khai được ghi riêng ở cuối tài liệu.
Yêu cầu chức năng lấy từ [đặc tả Module 2](Module_2_Extraction_Functional_Spec_v1.0.md),
[contract Module 1 → 2](module2-handoff.md) và code hiện tại. Khi ví dụ trong tài
liệu pipeline khác đặc tả M2, dùng quy ước offset và payload 2.0 của đặc tả M2;
giữ nguyên contract đầu vào Module 1.

## 1. Kết quả cần bàn giao

Từ một document version đã qua acquisition gate PASS, Module 2 tạo kết quả bất
biến gồm mentions, local mention links, descriptions, claim candidates và evidence
spans. Mỗi record đủ điều kiện phải truy ngược được đúng snapshot, vị trí và
ngữ cảnh; giữ polarity, modality, qualifiers và attribution theo lời nguồn.

Luồng triển khai:

```text
M1 event + manifest + chunks
  → intake / kiểm tra policy và artifacts
  → unit inventory / source maps / coverage
  → extraction direct hoặc agent chọn tools
  → grounding / reference checks / semantic gates
  → repair, thêm context hoặc review
  → dedup / document coverage gate
  → immutable result + records + outbox trong một transaction
  → Module 3 consumer stub
```

MVP hỗ trợ VI/ZH/mixed, description EXTRACTIVE, mentions liên tục, registry nhỏ
theo đặc tả và `publish_partial_results=false`. Chỉ phát `extraction.completed`
khi toàn bộ required units đã PASSED/EMPTY_VALID và các gates đạt. Coverage 100%
nghĩa là đã xử lý đủ inventory, không phải recall 100%.

MeSH alignment, novelty, xác minh đa nguồn, ghi accepted KG, crawling và OCR thuộc
module khác. `SOURCE_REPORTED` và `NOT_EVALUATED` phải được giữ ở kết quả M2.

Các lựa chọn đã chốt cùng người dùng: MVP agent local, SQLite, pilot nhỏ;
model `tencent/hy4-flash`, provider `tencent/fp8`, profile riêng M2; trần tổng
pilot 1 USD cho mọi variants/calls/checker/repair/retry. Pilot gồm hai snapshots
VI hắc lào/Addison hiện có và hai tài liệu ZH tổng hợp có nhãn kỳ vọng. Gold
chuyên gia 100/600 tài liệu là mốc sau, không là điều kiện bàn giao MVP đầu.

## 2. Hiện trạng và các quyết định triển khai

| Thành phần | Hiện trạng đã đối chiếu | Hướng triển khai |
|---|---|---|
| Python/package | Có `medevolve/ingestion`, Pydantic v2, httpx, CLI và pytest | Thêm `medevolve/extraction`; giữ cách tổ chức package của repo |
| Input/provenance | Có `DocumentVersionCreated` 1.1, chunks, manifest, `validate_event`, ArtifactStore | Tái sử dụng kiểm chứng M1, bổ sung checks và báo lỗi riêng của M2 |
| Metadata/storage | SQLite WAL, `State`, migrations, consumer receipts và outbox | MVP local dùng cùng SQLite/artifact store để receipt/job/ACK và result/outbox có transaction rõ ràng |
| Production storage | Đặc tả đề xuất PostgreSQL/S3 | Giữ repository interface; PostgreSQL/S3 là bước chuyển hạ tầng sau MVP local, cần nghiệm thu concurrency riêng |
| Model transport | Có OpenRouter controller phục vụ acquisition | Backend extraction riêng; tái sử dụng cách cấu hình/redaction khi phù hợp, tránh phụ thuộc action/schema/budget của ingestion |
| Table metadata | `Block.table` là ma trận chuỗi; locator ở cấp block, chưa có contract cell/header/footnote đầy đủ | Chỉ trích xuất khi map xác thực được; bảng thiếu thông tin đi upstream review; bổ sung sidecar M1 tương thích nếu cần |
| Event output | `State.event()` tự thêm `schema_version=1.0` | Writer riêng cho extraction; chốt rõ `event_schema_version`/`result_schema_version`, không áp nhãn mặc định M1 cho event 2.0 |
| Gold/tests | Có tests VI/ZH và gold acquisition; chưa có bộ gold extraction được quản lý trong repo | Tạo fixtures và gold extraction riêng, không coi gold parser là gold y khoa |
| Module 3 | Chưa triển khai consumer thực | Consumer stub kiểm schema/hash và bảo toàn claims/evidence/context để nghiệm thu M2 |

SQLite là lựa chọn cho MVP local của kế hoạch này, khác mặc định hạ tầng được đề
xuất trong đặc tả. Worker ban đầu chạy một tiến trình; vẫn thiết kế unique keys,
leases/fencing và kiểm thử tranh chấp. Chưa suy kết quả local thành khả năng chạy
nhiều worker production. Không cần thêm Neo4j/vector DB cho phạm vi này.

## 3. Cấu trúc code dự kiến

```text
medevolve/extraction/
  __init__.py, __main__.py, cli.py
  models.py, config.py, errors.py
  intake.py, repository.py, runtime.py
  units.py, context.py, grounding.py
  assertion.py, gates.py, reducer.py
  controller.py, tool_executor.py, budget.py
  events.py, review.py, reporting.py
  api.py, viewer.py
  backends/base.py, backends/openrouter.py
  prompts/direct.v1.txt, staged.v1.txt
  prompts/local_support_check.v3.txt, targeted_repair.v2.txt, examples.v2.json, mentions.v1.txt
  prompts/controller.v2.txt
configs/extraction/
  medical-vi-zh-v1.yaml
  entity_registry.v1.yaml, relation_registry.v1.yaml
  qualifier_registry.v1.yaml
  assertion_rules.vi.v1.yaml, assertion_rules.zh.v1.yaml
schemas/extraction/
  draft.v1.schema.json, result.v2.schema.json
  events.v2.schema.json, decisions.v1.schema.json
tests/extraction/
  fixtures/vi/, fixtures/zh/, fixtures/tables/
evaluation/extraction/
  annotation_guide.md, dataset_manifest.json
  baselines.yaml, evaluate.py, report_template.md
```

Đây là danh sách cần tạo, không phải các files đã tồn tại. Prompts đặt trong
Python package để đóng gói giống Module 1; bổ sung package data và CLI entrypoint
trong `pyproject.toml`. HTTP API và viewer là công cụ xem evidence/review tối thiểu.

Migration M2 tiếp tục chuỗi migration hiện tại, dự kiến
`medevolve/ingestion/migrations/002_extraction.sql`, qua một migration runner chung.
Không tạo runner thứ hai dùng riêng `PRAGMA user_version` trên cùng DB. Kiểm tra
cả cài mới lẫn nâng DB M1, giữ nguyên dữ liệu và contract ingestion.

## 4. Các mốc triển khai

### M2-0 — Chốt contracts và chuẩn bị đánh giá

Phụ thuộc: đặc tả M2 và contract bàn giao hiện có.

- Tạo models draft, export 2.0, events, decisions, plans, gate reports; xuất JSON
  Schema từ models để tránh hai nguồn định nghĩa không đồng nhất.
- Tách schema draft do model trả về khỏi schema export: runtime gắn canonical
  offsets, stable IDs, hashes và trạng thái publish.
- Chốt entity/relation/qualifier registry từ §4.7–§4.10; mỗi predicate có type
  pairs, direction/symmetry, ví dụ dương/âm và quy tắc qualifiers.
- Chốt locator adapter từ `RawLocator` M1 sang export M2, giữ artifact URI và
  parser/mapping provenance; không tự khai locator chính xác hơn dữ liệu có sẵn.
- Viết annotation guide, dataset manifest và sample VI/ZH/table; tách gold khỏi
  examples được đưa vào prompts. Bắt đầu pilot annotation ngay trong mốc này.
- Định nghĩa consumer stub nhận result 2.0, từ chối version không hỗ trợ và giữ
  nguyên assertion/qualifiers/context.

Đầu ra: schemas, registries, guide, sample contracts, consumer contract tests.
Hoàn thành khi sample VI/ZH hợp lệ qua producer/consumer; table sample thể hiện
đúng cả đường hợp lệ và thiếu mapping; các quyết định còn mở có profile rõ ràng.

### M2-1 — Intake, lưu trữ, units và evidence

Phụ thuộc: M2-0. Đây là nền tảng trước khi chạy model thật.

- Thêm bảng runs/units/attempts/actions/results, records/evidence/links, review,
  inbox, usage reservations và lease/fencing; dùng outbox hiện có qua writer M2.
- Nhận event 1.1 từ outbox hoặc bộ export. Chống lặp bằng consumer + event ID;
  cùng event ID khác payload phải báo conflict. Chỉ ACK sau khi receipt và job
  hoặc disposition lỗi đã được lưu bền vững. Không ACK thay consumer khác.
- Khi dùng chung DB, transaction receipt/job/ACK cùng DB. Import export dùng
  inbox M2; không giả định đã ACK outbox tại nơi xuất. Resolver chỉ đọc artifact
  store được cấu hình; mọi URIs phải qua allowlist/hash checks.
- Tái sử dụng `handoff.validate_event` cho kiểm chứng M1; chuẩn hóa lỗi M2,
  bổ sung source map/policy/route checks. Thiếu chunks → WAITING_INPUT và yêu
  cầu ingestion; artifact/map hỏng → BLOCKED_UPSTREAM, không gọi LLM.
- Lập inventory trước extraction: primary ownership ổn định khi overlap,
  context ranges cùng version, child unit partition và coverage ledger.
- Xây exact grounding service: offset document-absolute `[start,end)`, Unicode
  code point; xử lý quote lặp bằng occurrence hints, không lấy match đầu tiên.
- Map từng source segment 1:1; separator do runtime sinh không được làm evidence.
  Tạo source viewer tối thiểu với chuyển code point ↔ UTF-16 khi highlight.

Đầu ra: migration, intake/repository, units/maps, grounding và viewer bản đầu.
Hoàn thành khi G0/G2 qua Unicode, emoji, ZH, offset khác 0, overlap, multi-range,
quote lặp và input hỏng; DB M1 cũ nâng cấp được và toàn bộ tests M1 vẫn đạt.

### M2-2 — Baseline direct chạy xuyên pipeline

Phụ thuộc: M2-1 và profile model được cấu hình.

- Xây backend interface và OpenRouter adapter đầu tiên theo hạ tầng repo;
  kiểm model/provider/schema capability, source policy và cấu hình giá trước
  paid run. Ghim revision/deployment ID có thể lấy được và ghi giới hạn tái lập.
- Quản lý tokenizer/context window theo backend; tính cả prompt/schema/examples
  và phần output dự trữ. Profile thiếu cách đếm/bound hợp lệ phải bị chặn.
- Thực hiện reservation và attempt ledger trước call; lưu request/response
  bất biến, usage, refusal/truncation và errors trước xử lý kết quả.
- Viết prompt direct VI/ZH trả mentions, links, extractive descriptions, claims,
  polarity/modality/statement kind, qualifiers và evidence hints.
- Nối schema, grounding, reference và semantic gates cơ bản; không bật publish
  nếu G0–G6 chưa đạt. Nối reducer, coverage và commit service bản đầu.
- Commit result artifact/hash, canonical records, trạng thái run và completed
  outbox nguyên tử. Chạy `EXT-B1-DIRECT` đến consumer stub bằng model stub,
  rồi smoke test model thật trên tập nhỏ có budget được cấu hình.
- Thêm CLI tối thiểu `init`, `doctor`, `run`, `status`, `result`, `schemas`;
  doctor không tạo paid generation.

Đầu ra: baseline chạy được từ input M1 đến result/consumer, trace và báo cáo
ban đầu. Hoàn thành khi có kết quả VI/ZH thật truy ngược evidence được; unit
refusal/truncation/lỗi không thể biến thành EMPTY_VALID hoặc completed.

### M2-3 — Hoàn thiện gates, context, repair và review

Phụ thuộc: M2-2; dùng lỗi trên pilot dev để ưu tiên fixtures.

- Hoàn thiện G1–G6 và dependency checks toàn result; G4 kết hợp rules VI/ZH
  với checker trả SUPPORTED/UNSUPPORTED/UNCERTAIN có evidence/reason codes.
- Kiểm polarity scope, pseudo-negation, insufficient evidence, statement kind,
  attribution, age/population/dose/range/unit. Case quan trọng chưa rõ đi review.
- Thêm staged extraction, local abbreviation/coreference links và bounded context
  reads cùng version; ghi context hashes và phạm vi đã đọc.
- Hỗ trợ table rows với header/caption/footnote đã map. Phân biệt dữ liệu có thể
  đọc thêm và dữ liệu đã mất ở upstream; lập acquisition review request thay vì
  để LLM đoán ô gộp/đơn vị/footnote.
- Targeted repair tối đa 2 lần/unit, tạo attempt mới kèm parent/diff; chạy lại
  gates bị ảnh hưởng và reference checks toàn result. Split giữ nghĩa và ownership.
- Hoàn thiện reducer theo occurrence/evidence/claim keys: giữ riêng claims khác
  polarity, modality, qualifier hoặc attribution; canonicalize symmetric relations.
- Review lưu candidate mới, artifact hash, task revision và audit; quyết định
  stale bị từ chối. Correction sau publish phải tạo run/generation mới.
- Tạo `EXT-B2-FIXED`: staged/checker/repair lịch cố định để làm đối chứng agent.

Đầu ra: gates/context/repair/reducer/review và fixtures đầy đủ.
Hoàn thành khi mô tả đúng chủ thể, không suy quan hệ từ đồng xuất hiện, không
gộp mất điều kiện và không phát completed khi còn required record/unit unresolved.

### M2-4 — Agent, độ bền, API và vận hành

Phụ thuộc: M2-3; ledger/reservations đã có từ M2-1/M2-2.

- Controller chọn actions từ observations đã lưu; tool executor cưỡng chế schemas,
  version/scope và allowlist. Không thêm vòng planning model cho mọi unit ổn định.
- Hỗ trợ inspect/context/extract/resolve/check/repair/split/review/finish/finalize;
  candidate IE chỉ bật khi có backend profile đã qua contract tests.
- Giới hạn khởi tạo: 8 adaptive decisions, 2 repairs, 2 context reads/unit và
  2 bước không tiến triển; cap calls/tokens/cost/deadline ở cấp run. Các con số
  phải khóa trong profile; không reset khi resume/split.
- Hoàn thiện retry/backoff, UNKNOWN outcome/usage, response recovery, lease renewal,
  fencing và compare-and-set chọn winning attempt. Không giữ write transaction
  trong lúc chờ provider; worker cũ không được publish.
- Fault tests tại ranh giới request/response/artifact/DB/outbox; event duplicate,
  worker tranh chấp, source supersede/removal/revert và reprocess generation.
- Hoàn thiện CLI `resume`, `reprocess`, `verify`, `export`, `replay`, `review`,
  worker `--once`; replay dùng response đã lưu và không gọi model lại.
- Thêm API theo §5.7: enqueue extract, run/result/trace, evidence và review decision;
  idempotency key/body conflict và stale revision trả 409. Ban đầu đề xuất FastAPI theo đề
  xuất spec, khóa dependency sau khi kiểm tra môi trường Python 3.12/3.14.
- Hoàn thiện viewer source/highlight/qualifiers/gate failures, escape source/model
  content; bổ sung structured logs, usage/coverage/outbox lag và runbook.

Đầu ra: EXT-FULL, API/viewer/review, recovery và vận hành.
Hoàn thành khi model thật dùng observation để chọn context/repair hoặc abstain;
trace chứng minh hành vi. Crash/retry không nhân đôi logical result/event,
không gọi lại model khi đã có response để recover và không reset budget.

### M2-5 — Pilot nhỏ và quyết định bàn giao MVP

Phụ thuộc: M2-4, fixtures và profile/evaluator đã khóa. Guide và manifest pilot
được chuẩn bị từ M2-0. Không yêu cầu bộ gold chuyên gia lớn trong mốc này.

- Pilot 4 documents đã chốt trong `evaluation/extraction/dataset_manifest.json`:
  2 snapshots VI và 2 tài liệu ZH tổng hợp; chạy 3 variants, tối đa 12 logical
  runs trong tổng cap 1 USD. Hết cap thì checkpoint và báo chưa nghiệm thu.
- Gold chuyên gia pilot 100 và confirmatory 600 documents (300 VI/300 ZH)
  theo spec là giai đoạn nghiên cứu riêng; chưa coi dữ liệu này đã có.
- Chạy EXT-B1-DIRECT, EXT-B2-FIXED và EXT-FULL trên cùng snapshots/maps/registry;
  báo usage thực tế, coverage, review/failures, latency/cost và recovery riêng VI/ZH.
- Đòi hỏi ít nhất một result hoàn chỉnh cho mỗi ngôn ngữ và trace agent thật chọn
  context/repair hoặc abstain theo observations. Không mặc định agent tốt hơn.
- Train/dev/test 60/20/20 theo nhóm document và annotators chuyên môn, bootstrap CI,
  3 replicates và các nhánh B0/UIE/LangExtract thuộc giai đoạn nghiên cứu sau.
- Tổng hợp M2-AT-01…18, package/CLI/API smoke tests, regression M1 và handoff M3.
  Xuất báo cáo, profile/dependency lock, dataset/model/prompt hashes và runbook.

Đầu ra: báo cáo pilot và quyết định bàn giao MVP có phạm vi rõ. Hoàn thành khi
hard engineering gates và pilot model thật đạt trong cap đã chốt. Không dùng tập
tổng hợp nhỏ để kết luận chất lượng trên nguồn ZH thật hoặc chất lượng nghiên cứu.

## 5. Thứ tự làm và ước lượng

Đường phụ thuộc chính: `M2-0 → M2-1 → M2-2 → M2-3 → M2-4 → M2-5`.
Annotation/chuẩn bị nguồn VI-ZH và thiết kế evaluator bắt đầu cùng M2-0; feedback
pilot dùng trên dev, không dùng test gold để sửa prompts/rules.

Ước lượng sơ bộ cho một lập trình viên dành toàn thời gian, có người phụ trách
ngôn ngữ/y khoa hỗ trợ; là ngày công kỹ thuật, chưa gồm thời gian chờ annotation,
quyền dữ liệu, hạ tầng hoặc review chuyên gia:

| Mốc | Ngày công dự kiến | Điểm kiểm tra |
|---|---:|---|
| M2-0 | 2–3 | Contracts/registry/sample/guide thống nhất |
| M2-1 | 4–6 | Input/source maps/grounding đáng tin cậy |
| M2-2 | 4–6 | Baseline xuyên pipeline trên tập nhỏ |
| M2-3 | 5–7 | Semantics/table/repair/review/coverage |
| M2-4 | 5–8 | Agent thật, recovery, API/viewer |
| M2-5 | 2–3 | Pilot nhỏ/report/bàn giao MVP |
| Tổng | 22–33 | Điều chỉnh sau M2-1 và pilot model thật |

Nếu cần ưu tiên bản dùng thử, M2-2 là mốc baseline chạy được. Hoàn thành baseline
chưa đồng nghĩa đã hoàn thành Extraction Agent hoặc đạt chất lượng phát hành.

## 6. Kiểm thử và điều kiện nghiệm thu

| Nhóm | Nội dung bắt buộc | Yêu cầu/case |
|---|---|---|
| Input/contracts | Schema M1 1.1, export M2 2.0, manifest/hash/policy, unsupported versions | FR-001/003/013; AT-01/03/13 |
| Source/evidence | Unicode, emoji, nested/repeated mentions, unit maps, local/document offsets | FR-002/004; AT-02/04 |
| Meaning | Description subject, relation direction/type, negation/modality/qualifiers/attribution, tables | FR-005…008; AT-05…08 |
| Runtime | Gates, repair lineage, agent observations/actions, overlap dedup, empty/coverage | FR-009…012; AT-09…12 |
| Durability/scope | Duplicate events, crash/retry/stale worker, budgets, injection, source version/revert/removal | FR-014…016; AT-14…16 |
| Operations/evaluation | Viewer offsets/escaping, API idempotency, review revision, metrics, fixed-input baselines | FR-017/018; AT-17/18 |

Các mã rút gọn trong bảng tương ứng `M2-FR-*` và `M2-AT-*` của đặc tả M2.
Tests tự động dùng fixtures/stubs để chứng minh contract, state và fault recovery;
AT-10 và kết luận lợi ích agent cần model thật. CI kế thừa Python 3.12/3.14 và
không gọi paid provider; smoke/benchmark model thật chạy bằng profile riêng.

Hard gates:

- 100% records export hợp schema và cùng run/version; mention/evidence round trip
  đúng source, hash và locator trong fixtures và bước verify trước publish.
- Không completed sớm, không duplicate logical result/outbox event qua fault tests.
- Không thực thi action ngoài scope/provider/budget; không sửa source/gold/KG.
- Có báo cáo toàn bộ AT-01…18 và phân biệt rõ case dùng stub/model thật.

Targets chất lượng khởi tạo theo §8.4, cần chốt sau pilot và khóa trước test:
exact mention span+type F1 ≥ 0,85; strict claim precision ≥ 0,90 và recall ≥ 0,70
riêng từng ngôn ngữ; unsupported publish ≤ 0,02; critical qualifier omission
≤ 0,05. Đây là mục tiêu, chưa phải kết quả đã đạt hay xác nhận y khoa.

## 7. Rủi ro và quyết định còn phụ thuộc dữ liệu

| Điểm cần theo dõi | Cách xử lý trong kế hoạch |
|---|---|
| Table cell/header/footnote maps chưa đầy đủ | Kiểm ngay M2-1; sidecar M1 tương thích khi cần. Bảng mất ngữ cảnh đi review, không hạ gate để đủ coverage |
| Gold extraction và nguồn ZH chưa sẵn sàng | Annotation từ M2-0; tách fixtures kỹ thuật khỏi gold nguồn thật; báo phạm vi VI/ZH đã được đo |
| Model/provider/tokenizer/giá chưa chốt cho M2 | Profile riêng và preflight trước pilot; cấu hình explicit, ghi revision và khóa budget trước benchmark |
| Semantics khó dù quote đúng | G4 + expert gold; abstain/review khi unresolved, không coi exact substring là support y khoa |
| SQLite tranh chấp khi tăng worker | Một worker cho pilot; fencing/fault tests trước mở concurrency; chuyển PostgreSQL là mốc hạ tầng riêng |
| API/viewer/dependencies mới | Thêm theo từng mốc, kiểm package installation trên Python 3.12/3.14; chỉ khóa version sau kiểm tương thích |
| Schema v2 khác examples v1 và event helper M1 | Contract tests producer/consumer từ M2-0; writer/locator adapter M2 rõ version, không đổi nhãn dữ liệu cũ |
| Nhiều vòng model tăng chi phí mà không tăng chất lượng | Đo EXT-B1 từ M2-2, thêm EXT-B2 trước EXT-FULL; mọi call chung budget và so quality–cost |

## 8. Batch triển khai đầu tiên

Phạm vi batch đầu: M2-0 và nền lưu trữ tối thiểu của M2-1.

1. Tạo package `medevolve/extraction` và models/config/errors.
2. Thêm profile, entity/relation/qualifier registries và sample VI/ZH/table.
3. Xuất schemas draft/result/events/decisions; thêm Module 3 consumer stub.
4. Viết annotation guide và manifest pilot extraction.
5. Thêm migration ledger/inbox/review và kiểm nâng cấp DB M1 không mất dữ liệu.
6. Nối intake/source-map checks vào handoff M1 và chạy contract/regression tests.

Batch này hoàn thành khi input hợp lệ tạo đúng logical run, input sai bị chặn
trước model và sample export 2.0 được consumer kiểm chứng. Sau đó triển khai unit
inventory/grounding đầy đủ rồi mới nối provider ở M2-2.

## 9. Trạng thái triển khai hiện tại

Đã thêm contracts draft/export/events/decisions/plans, registries và profile M2;
migration 002 dùng cùng runner M1; intake/inbox/job/review, inventory và exact
source maps/grounding; consumer-side validation cùng Module 3 stub trong tests;
schema export CLI, fixtures VI/ZH/table, annotation guide và manifest pilot.

Batch tiếp theo đã thêm OpenRouter adapter/preflight, request/response + shared
pilot budget ledger, direct extraction, basic G4 checker, reducer và atomic result
commit/outbox. Đã có resume/reprocess và read-only verify/replay/export/trace.
Migrations 003–004 giữ history và khóa records của result đã commit; migration 005
thêm split parent marker, API idempotency và review decisions. Runtime đã có cả
EXT-B1-DIRECT, EXT-B2-FIXED và EXT-FULL. B2/FULL có exact cell mapping cho bảng HTML
đơn giản, context trong cùng version/section, assertion risk rules VI/ZH, targeted
repair hữu hạn và sentence split có primary coverage ledger. FULL chọn native tool
theo lỗi quan sát; executor kiểm scope/limits/preconditions và lưu decision/action
observation. Bảng gộp ô/footnote phức tạp hoặc atomic unit quá lớn vẫn cần review.

Đã có loopback HTTP API/viewer bằng Python stdlib (thay đề xuất FastAPI để giữ
dependency nhỏ), revision/hash checked review, CLI worker, lifecycle receipts,
durable action resume và replay grounding/gates/reducer từ responses đã lưu.
Pilot runner chuẩn bị hai VI snapshots + hai HTML ZH tổng hợp qua M1 parser/gates,
ghim input/profile hashes và chạy ba variants trên cùng dữ liệu/cap 1 USD.

Kết quả tests provider double không được coi là model thật hoặc gold chuyên gia.
M2-5 còn cần OPENROUTER_API_KEY hiện diện trong process để chạy pilot thật, xử lý
review/lỗi quan sát trên model và chốt báo cáo. Chưa nghiệm thu chất lượng nghiên
cứu VI/ZH; bộ gold chuyên gia lớn vẫn thuộc giai đoạn đánh giá riêng đã chốt.
