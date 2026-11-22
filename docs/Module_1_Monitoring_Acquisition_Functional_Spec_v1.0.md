# MedEvolve — Đặc tả chức năng chi tiết Module 1: Monitoring & Acquisition Agent

> **Phiên bản:** 1.0\
> **Ngày tách tài liệu:** 22/11/2026\
> **Nguồn:** [MedEvolve Pipeline Implementation Spec v1.0](../MedEvolve_Pipeline_Implementation_Spec_v1.0.md), bản có cập nhật agent Module 1 ngày 22/11/2026.\
> **Phạm vi:** Đặc tả phục vụ thiết kế, triển khai và nghiệm thu riêng Module 1.\
> **Trạng thái:** Thiết kế đề xuất cho MVP; không phải xác nhận hệ thống đã được cài đặt hoặc đánh giá thực nghiệm.\
> **Dấu vết bản nguồn:** SHA-256 `92cb4c8f6ae9ded81010c486bcd4523ead59c7986c5f76806b97aeb64666f97c`.

## 0. Cách đọc và quan hệ với tài liệu gốc

Tài liệu này tách nguyên phần nghiệp vụ Module 1, đồng thời tập hợp các yêu cầu liên quan đang nằm ở phần mô hình dữ liệu, giao tiếp, cấu hình, vận hành và kiểm thử của tài liệu gốc. Mục 4 giữ cách đánh số 4.1–4.16 để đối chiếu; các mục còn lại được tổ chức cho việc đọc độc lập. Tham chiếu `§...` trong nội dung là số mục của tài liệu này, trừ các liên kết ghi rõ tài liệu nguồn hoặc mục trong RFC.

- **[MVP]**: yêu cầu cần cho phiên bản đầu chạy end-to-end.
- **[ĐỀ XUẤT]**: lựa chọn thiết kế kế thừa từ bản nguồn, có thể thay thế nếu vẫn giữ hợp đồng và bất biến.
- **[MỞ RỘNG]**: triển khai sau baseline và tập kiểm thử.
- **[CẦN QUYẾT ĐỊNH]**: chi tiết chưa được nguồn chốt; không được tự coi là yêu cầu đã được duyệt.

Các mã `M1-FR-*` và `M1-AT-*` được bổ sung để theo dõi yêu cầu và nghiệm thu; chúng không thay đổi nghiệp vụ của pipeline. Các bảng contract tổng hợp trường đã mô tả trong nguồn; schema máy đọc và chi tiết API chưa chốt được liệt kê ở §9.3. Tài liệu gốc không bị chỉnh sửa trong lần tách này.

## 1. Mục tiêu, phạm vi và ranh giới

### 1.1. Mục tiêu chức năng

Module 1 theo dõi các nguồn y tế đã được phê duyệt bằng tiếng Việt (`vi`) và tiếng Trung (`zh`), phát hiện tài liệu mới hoặc sửa đổi, lấy toàn văn và cấu trúc đủ chất lượng, lưu provenance/version rồi bàn giao cho Extraction. Một LLM controller điều phối thực sự qua vòng quan sát–quyết định–gọi công cụ–kiểm chứng–điều chỉnh; crawler/parser và các bước ghi dữ liệu là công cụ có hành vi xác định.

Kết quả hợp lệ phải trả lời được: tài liệu đến từ nguồn nào; được quan sát/tải khi nào; raw artifact nào đã được sử dụng; parser/adapter nào tạo văn bản; vì sao agent chọn hành động; mỗi block nằm ở đâu trong snapshot; và vì sao version được tạo, tái sử dụng hoặc giữ lại để review.

### 1.2. Trong phạm vi MVP

- Source registry, source policy, khảo sát/onboarding và adapter theo nguồn/template.
- Monitoring theo lịch hoặc trigger; discovery qua API, RSS/Atom, sitemap, HTML listing; refresh bài cũ và archive scan.
- URL frontier, phân trang, checkpoint, giới hạn crawl, tải có điều kiện và browser fallback.
- Parse HTML/JSON/XML/PDF có khả năng trích xuất; metadata, bảng, sections, locators, chuẩn hóa và chunking tại ranh giới bàn giao.
- Acquisition quality gate, fingerprint, document version, observations, source removal/revert và phát sự kiện downstream.
- Controller LLM, action validation, bộ nhớ theo nguồn, sửa/kiểm thử/promote adapter theo policy, review và trace.
- Retry, idempotency, budget, quyền hạn, quan sát vận hành và kiểm thử riêng acquisition.

### 1.3. Ngoài phạm vi và phụ thuộc downstream

Module 1 không trích xuất medical claims bằng LLM, không alignment MeSH, không tự xác nhận đúng/sai y khoa, không tạo enrichment proposal và không ghi accepted KG. Đây là trách nhiệm của Modules 2–6. Độ tin cậy của nguồn không chứng minh mọi claim trên nguồn đó là đúng.

OCR cho PDF scan/ảnh không bật mặc định trong MVP; chỉ chuyển sang worker đã được cấu hình/duyệt riêng hoặc ghi `OCR_REQUIRED`. Không tự vượt đăng nhập, CAPTCHA, paywall hoặc mở thêm host/path/license/trust tier.

MeSH import/sync và việc revalidate tri thức sau khi nhận revision/removal event là phụ thuộc của pipeline tổng thể, không phải thao tác agent Module 1 được trực tiếp thực hiện.

## 2. Tác nhân, đầu vào và đầu ra

### 2.1. Tác nhân và trách nhiệm

| Tác nhân | Trách nhiệm trong Module 1 |
|---|---|
| Người quản trị nguồn/policy | Duyệt nguồn, scope, quyền sử dụng, trust tier, lịch bắt buộc, giới hạn và release policy |
| Scheduler hoặc người vận hành được cấp quyền | Tạo run/trigger; không thay thế quyết định acquisition của controller |
| Monitoring & Acquisition Agent | Lập/chỉnh plan, chọn tool, quan sát kết quả, xử lý ngoại lệ, đề xuất adapter và dừng/review |
| Policy/tool executor và workers | Kiểm tra action, thực thi discovery/fetch/parse/gate/version, trả observation và lưu trace |
| Người kiểm tra acquisition | Xử lý onboarding, template, nội dung thiếu hoặc quyền truy cập; tách với clinical proposal review |
| Extraction worker / Module 2 | Nhận version và artifact hợp lệ, lấy chunk rồi trích xuất tri thức |
| Evidence revalidation consumer | Nhận superseded/revert/removal, đánh giá các tri thức đã phụ thuộc phiên bản trước |

### 2.2. Đầu vào

| Đầu vào | Điều kiện sử dụng |
|---|---|
| Source registry + policy/config version | Nguồn đã được duyệt; `enabled`, host/path, quyền và ngân sách phải kiểm tra trước thực thi |
| Adapter active hoặc candidate | Active phải có version/test report; nguồn mới chưa có adapter được khảo sát trong discovery scope |
| Trigger, cửa sổ run và checkpoint | Phân biệt bootstrap, incremental discovery, refresh và archive scan |
| Frontier/document history | Là trạng thái bền vững để tránh trùng, nhận biết sửa đổi và tiếp tục sau crash |
| Raw/page observations, quality/test reports | Có artifact ref; nội dung web chỉ là dữ liệu điều khiển, không phải chỉ dẫn hệ thống |
| Model/prompt configuration và fixture gold | Model/prompt được version; gold/threshold thuộc phần được bảo vệ ngoài quyền agent |

### 2.3. Đầu ra

| Đầu ra | Mục đích |
|---|---|
| `AcquisitionPlan`, decisions/actions/observations | Truy nguyên quyết định và trạng thái run |
| Frontier/cursor/checkpoint, run report và budget ledger | Đối soát coverage/backlog, tiếp tục và vận hành |
| Adapter candidate/active version + test report | Tái sử dụng cấu hình và kiểm soát việc sửa template |
| Raw snapshot, parsed blocks, normalized text, acquisition manifest | Tái lập parse và truy ngược bằng chứng |
| `DocumentVersion`, document observations và `DocumentChunk` | Bàn giao đầu vào đủ chất lượng, có version và offset |
| Created/superseded/current-version-changed/removal events | Kích hoạt extraction hoặc revalidation tương ứng |
| Acquisition review task/lỗi có cấu trúc | Giữ lại trường hợp chưa giải quyết; không làm mất URL hoặc bằng chứng |

## 3. Danh mục yêu cầu chức năng

Mọi yêu cầu dưới đây kế thừa phạm vi MVP/đề xuất tương ứng trong nguồn. Cột nghiệm thu trỏ tới case ở §8.1; chi tiết nghiệp vụ ở mục 4 và các contract liên quan ở mục 5.

| Mã | Yêu cầu và kết quả phải quan sát được | Chi tiết | Nghiệm thu |
|---|---|---|---|
| `M1-FR-001` | Quản lý source registry/policy có version; chặn nguồn tắt hoặc ngoài scope | §4.1, §4.6 | `M1-AT-01` |
| `M1-FR-002` | Khảo sát nguồn và đề xuất adapter từ trang/endpoint đã quan sát | §4.6, §4.14 | `M1-AT-02` |
| `M1-FR-003` | Tạo run theo lịch/trigger, giữ refresh bắt buộc và archive checkpoint | §4.7, §4.13 | `M1-AT-03` |
| `M1-FR-004` | Discovery bằng API/feed/sitemap/listing, phân biệt excerpt/toàn văn và role URL | §4.7 | `M1-AT-04` |
| `M1-FR-005` | Chuẩn hóa URL, dedup frontier, giới hạn phân trang/crawl trap và resume | §4.7 | `M1-AT-05` |
| `M1-FR-006` | Fetch/cache/redirect/rate limit đúng policy, lưu raw và headers | §4.8 | `M1-AT-06` |
| `M1-FR-007` | Render có điều kiện/ngân sách; không suy ra body không đổi từ HTML shell `304` | §4.8 | `M1-AT-07` |
| `M1-FR-008` | Parse main content/metadata/cấu trúc đa định dạng, phân biệt attachment và bài | §4.9 | `M1-AT-08` |
| `M1-FR-009` | Chuẩn hóa VI/ZH, bảo toàn bảng/unit và mapping offset/locator | §4.10, §5.5 | `M1-AT-09` |
| `M1-FR-010` | Quality gate trả `PASS/REVIEW/FAIL`; chặn đầu vào Extraction chưa đủ chất lượng | §4.10 | `M1-AT-10` |
| `M1-FR-011` | Tính raw/text/content hashes, version/reprocess/revert đúng, giữ lịch sử | §4.11 | `M1-AT-11` |
| `M1-FR-012` | Commit version/observation/outbox nhất quán, bàn giao event và chunk đúng | §5.3–§5.6, §6.3 | `M1-AT-12` |
| `M1-FR-013` | LLM quyết định và gọi tools theo observation; có replan và source memory có kiểm chứng | §4.13–§4.16 | `M1-AT-13` |
| `M1-FR-014` | Test/promote adapter bằng gate độc lập, version check và policy | §4.14–§4.15 | `M1-AT-14` |
| `M1-FR-015` | Validate action, chặn ngoài quyền/prompt injection; không cho sửa evidence/gold/KG | §4.14, §6.4 | `M1-AT-15` |
| `M1-FR-016` | Giới hạn model/tool budget, phát hiện không tiến triển, stop/review/degrade có trace | §4.15, §6.1 | `M1-AT-16` |
| `M1-FR-017` | Resume action/run sau crash không lặp side effect, không reset budget | §4.15, §6.3 | `M1-AT-17` |
| `M1-FR-018` | Báo cáo trạng thái/metrics/trace; đánh giá agent độc lập bằng gold và baseline | §5.7, §8.2–§8.3 | `M1-AT-18` |

## 4. Module 1 — Monitoring & Acquisition Agent

### 4.1. Chức năng

**[MVP]** Giám sát tập nguồn được phê duyệt, phát hiện tài liệu mới hoặc đã sửa đổi mà không cần chờ knowledge-gap signal.

**[ĐỀ XUẤT] [MVP]** Một **LLM controller** chịu trách nhiệm cả kế hoạch monitoring và quá trình acquisition: khảo sát nguồn, chọn kênh discovery, thực thi qua tools, đánh giá kết quả, điều chỉnh ưu tiên và sửa cấu hình trích xuất khi template đổi. Scheduler chỉ tạo trigger; crawler/parser là công cụ của agent. Một controller đủ cho MVP, chưa cần tách thêm planner/browser agents hoặc tăng số module.

**Source registry tối thiểu:**

| Field | Type | Ý nghĩa |
|---|---|---|
| `source_id` | UUID | ID nội bộ |
| `name` | string | Tên nguồn |
| `base_url` | URL | Domain/cổng nguồn |
| `language` | enum(`vi`,`zh`,`mixed`) | Ngôn ngữ kỳ vọng |
| `source_type` | enum | `health_authority`,`clinical_guideline`,`research`,`medical_news`,`other` |
| `access_method` | enum | `rss`,`api`,`sitemap`,`html_listing`,`manual_upload` |
| `trust_tier` | enum | Hồ sơ mức tin cậy nguồn; **không phải** đúng/sai của claim |
| `allowed_paths` | list | Đường dẫn cho phép |
| `crawl_interval` | string | Cấu hình lịch, không cố định trong thuật toán |
| `enabled` | bool | Có giám sát không |
| `license_policy` | string | Quyền khai thác/lưu trữ/phát hành |
| `last_success_at` | timestamp | Lần tải thành công gần nhất |

### 4.2. Quy trình

`DISCOVER -> FETCH -> PARSE -> FINGERPRINT -> VERSION -> EMIT`.

- `DISCOVER`: nhận URL tài liệu từ API/RSS/sitemap hoặc trang danh sách.
- `FETCH`: kiểm soát timeout, tần suất truy cập, retry và lỗi 429.
- `PARSE`: trích xuất title, main text, sections, author, agency, language và các trường ngày.
- `FINGERPRINT`: tính SHA-256 trên nội dung đã chuẩn hóa có phiên bản parser.
- `VERSION`: so với bản cuối đã lưu.
- `EMIT`: phát sự kiện `document.version.created` nếu nội dung thực sự mới.

Chi tiết từ URL nguồn đến tài liệu sạch nằm ở §4.5–§4.12; vòng agent điều khiển các bước nằm ở §4.13–§4.16. Đây vẫn là **một Module 1** trong sáu module hiện tại. Chuỗi trên mô tả data path; agent có thể chọn kênh, gọi lại công cụ hoặc thay adapter dựa trên observation, nhưng mọi dữ liệu trước khi emit vẫn phải qua các gate. `PARSE` là lấy cấu trúc/văn bản, còn trích xuất tri thức thuộc Module 2.

Lưu ba thời điểm khác nhau:

- `published_at`: do nguồn công bố.
- `updated_at_source`: nguồn thông báo sửa đổi, nếu có.
- `fetched_at`: hệ thống ghi nhận/tải tài liệu.

**Không được tự suy ra** `published_at = fetched_at` nếu thiếu metadata.

### 4.3. Các trường hợp cạnh

- Cùng URL nhưng nội dung thay đổi: tạo `DocumentVersion` mới, không xóa phiên bản cũ.
- URL khác nhưng nội dung giống: lưu quan hệ trùng/nội dung sao chép; không mặc định độc lập nguồn.
- Tài liệu bị xóa: tạo sự kiện `SOURCE_REMOVED`; không xóa evidence lịch sử.
- HTML không trích xuất được: `PARSE_FAILED` và lưu artifact để chẩn đoán.
- Tài liệu PDF quét ảnh: ngoài phạm vi MVP hoặc chuyển quy trình OCR được cấu hình riêng.
- Trang tin dẫn lại guideline: metadata phải ghi được *nguồn gốc thực sự* nếu xác định được.

### 4.4. Tín hiệu chất lượng

Số tài liệu mới, số tài liệu sửa đổi, tỷ lệ parse lỗi, trùng lặp, thời gian từ cập nhật nguồn đến phát hiện; đo riêng theo nguồn và ngôn ngữ.

### 4.5. Cơ sở lựa chọn phương pháp và công cụ

**[ĐỀ XUẤT] [MVP]** Dùng **crawler có giới hạn theo nguồn + adapter cho từng kiểu trang + bộ trích xuất nội dung chính + quality gate trước Extraction LLM**. URL trang chủ của một cơ quan uy tín là điểm bắt đầu tìm kiếm, chưa phải URL bài viết và chưa đủ để suy ra cách parse toàn bộ website.

| Paper/công cụ tham khảo | Điều có thể kế thừa | Áp dụng vào MedEvolve |
|---|---|---|
| Kohlschütter et al., *Boilerplate Detection using Shallow Text Features*, WSDM 2010 | Phân biệt nội dung chính với menu/quảng cáo bằng đặc trưng khối văn bản, trong đó có mật độ liên kết | Dùng đặc trưng để phát hiện parse nhiễm boilerplate; không chỉ gọi `get_text()` trên toàn trang. [Paper](https://www.wsdm-conference.org/2010/proceedings/docs/p441.pdf) |
| Barbaresi, *Trafilatura*, ACL-IJCNLP 2021 | Kết hợp khám phá tài liệu, trích xuất main text và metadata | Chọn Trafilatura làm bộ trích xuất HTML dùng chung; adapter theo nguồn giữ vai trò kiểm soát cấu trúc. [Paper](https://aclanthology.org/2021.acl-demo.15/) |
| Scrapy | Spider có callback để lấy dữ liệu và tìm URL tiếp theo; có `SitemapSpider` và AutoThrottle | Dùng cho discovery/fetch; lưu hàng đợi bền vững và lịch tái kiểm tra trong PostgreSQL. [Spiders](https://docs.scrapy.org/en/latest/topics/spiders.html), [AutoThrottle](https://docs.scrapy.org/en/latest/topics/autothrottle.html) |
| Playwright; Crawl4AI | Playwright chạy trang trong trình duyệt; Crawl4AI hỗ trợ BFS/DFS/best-first cùng giới hạn độ sâu, số trang và bộ lọc | Playwright là nhánh render dự phòng; Crawl4AI là phương án thay lớp crawler/render nếu nhóm đã dùng, phải xuất cùng contract. [Playwright](https://playwright.dev/python/docs/navigations), [Crawl4AI](https://docs.crawl4ai.com/core/deep-crawling/) |
| Auer et al., *Docling Technical Report*, 2024 | Chuyển PDF với phân tích bố cục và nhận dạng cấu trúc bảng | Thử Docling cho guideline/PDF có bố cục phức tạp; không giả định bảng hay OCR đã chính xác. [Paper](https://arxiv.org/abs/2408.09869), [mô hình tài liệu](https://docling-project.github.io/docling/concepts/docling_document/) |

Đây là **tổng hợp thiết kế của MedEvolve**, không phải một pipeline đã được các paper trên kiểm chứng nguyên vẹn. Kết quả benchmark của công cụ không chứng minh chất lượng trên website y tế `vi/zh`; phải đánh giá riêng tại §8.2. Ghim phiên bản thư viện, adapter và cấu hình trong mỗi lần chạy.

**Stack MVP ưu tiên:** Scrapy + lxml/Parsel + Trafilatura + object storage/PostgreSQL; thêm Playwright khi nguồn thực sự cần. Không chạy đồng thời hai crawler độc lập trên cùng một source; nếu chọn Crawl4AI thì thay adapter tương ứng. Với ít nguồn, có thể dùng httpx thay downloader Scrapy, nhưng vẫn phải thực hiện đầy đủ frontier, giới hạn truy cập và retry dưới đây.

**Paper định hướng lớp agent (đối chiếu ngày 22/11/2026):**

| Paper | Ý tưởng có bằng chứng trong paper | Cách vận dụng được đề xuất cho MedEvolve |
|---|---|---|
| Yao et al., *ReAct*, ICLR 2023 | Kết hợp lập kế hoạch, hành động và phản hồi từ môi trường | Controller chọn tool, đọc observation rồi quyết định bước tiếp; chỉ lưu kế hoạch/lý do ngắn và trace hành động. [Paper](https://arxiv.org/abs/2210.03629) |
| Huang et al., *AutoScraper*, EMNLP 2024 | Khảo sát HTML theo cấu trúc phân cấp và các trang tương tự để sinh scraper tái sử dụng | Agent khảo sát nhiều trang mẫu để đề xuất và kiểm thử adapter; MVP chỉ sinh cấu hình khai báo, không chạy mã Python/JavaScript do LLM sinh. [Paper](https://aclanthology.org/2024.emnlp-main.141/) |
| Abuelsaad et al., *Agent-E*, 2024 | DOM được rút gọn theo tác vụ, công cụ chuyên biệt và phản hồi về thay đổi sau hành động | Trả DOM subtree có node ID, kết quả parse và diff trước/sau cho agent. Chỉ kế thừa cơ chế, không tái lập kiến trúc nhiều agent của paper. [Paper](https://arxiv.org/abs/2407.13032) |
| Yu et al., *Craw4LLM*, Findings ACL 2025 | Ưu tiên crawl theo mục tiêu sử dụng dữ liệu thay vì chỉ dựa vào liên kết | Ưu tiên frontier theo độ mới, nhu cầu refresh, độ phủ và chi phí; giữ lịch kiểm tra bắt buộc. Paper phục vụ pretraining, không phải agent acquisition y tế. [Paper](https://aclanthology.org/2025.findings-acl.712/) |
| Zhou et al., *WebArena*, ICLR 2024 | Đánh giá agent bằng tính đúng chức năng của trạng thái cuối trong môi trường có thể tái lập | Đánh giá bằng tập URL/nội dung/gate thực tế và trạng thái job, không dựa vào agent tự tuyên bố thành công. Xây fixture y tế riêng, không gọi đó là benchmark WebArena. [Paper](https://proceedings.iclr.cc/paper_files/paper/2024/hash/4410c0711e9154a7a2d26f9b3816d1ef-Abstract-Conference.html) |

Thiết kế kết hợp **agent thích nghi khi khảo sát/lỗi/thay đổi + thực thi hàng loạt bằng adapter đã kiểm thử** là đề xuất của MedEvolve. Không suy ra cải thiện trên nguồn `vi/zh` từ kết quả của những paper này; lợi ích phải được đo so với crawler không dùng agent (§8.2).

### 4.6. Onboarding một URL nguồn và cấu hình adapter

**Đầu vào onboarding:** `base_url`, ngôn ngữ kỳ vọng, phạm vi chuyên mục, chính sách sử dụng do người quản trị duyệt. Agent khảo sát trang chủ, trang danh sách, bài viết và tệp đính kèm mẫu trong phạm vi đó qua `INSPECT_SOURCE`, rồi đề xuất cấu hình để xác định:

1. Kênh discovery: API/RSS chính thức, sitemap, rồi trang chuyên mục/archive nếu các kênh trước thiếu độ phủ.
2. Các host/path được phép, URL bài viết, phân trang/cursor, nội dung đầy đủ nằm trong HTML hay API/JavaScript.
3. Selector của title/body/date/author, kiểu PDF, timezone nguồn và các thành phần phải loại bỏ. Có thể có nhiều `template_id` cho một website.
4. Fixture và kết quả mong đợi cho từng template, gồm cả `vi/zh`, trang rỗng, bài ngắn và bài có bảng. Kết quả chuẩn do người gán nhãn/xác nhận độc lập cung cấp; agent không tự tạo gold rồi tự công nhận đạt. Chỉ bật lịch định kỳ sau khi adapter qua kiểm tra (§4.15).

**Bổ sung cấu hình vào Source registry §4.1** qua một `adapter_config` được version. Ví dụ dưới đây là **schema cấu hình riêng của MedEvolve**, không phải tham số có thể truyền trực tiếp cho Scrapy/Trafilatura. Domain, đường dẫn và selector đều là placeholders, phải thay bằng kết quả khảo sát nguồn thật:

```yaml
source_id: "src_vi_authority_demo"
base_url: "https://example.org"
language: "vi"                     # nguồn zh cấu hình riêng
adapter_version: "authority-v1"
allowed_hosts: ["example.org"]     # kiểm tra exact host; không tự mở mọi subdomain
allowed_paths: ["/health/", "/guidelines/", "/files/"]
discovery:
  methods: ["rss", "sitemap", "html_listing"]
  feed_urls: ["https://example.org/health/feed.xml"]
  sitemap_urls: ["https://example.org/sitemap.xml"]
  seed_urls: ["https://example.org/health/"]
  article_url_patterns: ['^https://example\.org/health/articles/[^?#]+(?:\?[^#]*)?$']
  listing_link_selector: ".article-list a[href]"
  next_page_selector: 'a[rel="next"]'
  drop_query_keys: ["utm_source", "utm_medium", "utm_campaign", "fbclid"]
  excluded_path_patterns: ["/search", "/login", "/calendar"]
  max_listing_depth: 2
  max_pagination_pages: 20
  max_requests_per_run: 500
  run_deadline_seconds: 1800
fetch:
  concurrency_per_host: 1
  min_delay_seconds: 2
  timeout_seconds: 30
  max_attempts: 3
  max_response_bytes: 20000000
  render_mode: "fallback"          # none | fallback | required
  render_wait_selector: "article .article-body"
  max_render_seconds: 30
  max_rendered_pages_per_run: 20
parse:
  template_id: "article-v1"
  title_selector: "h1"
  body_selector: "article .article-body"
  published_selector: "time.published"
  excluded_selectors: ["nav", "footer", ".related", ".share", ".comments"]
  fallback_extractor: "trafilatura"
  include_tables: true
  include_comments: false
  source_timezone: null           # điền khi đã xác minh
  allow_pdf: true
  allow_ocr: false
refresh:
  discovery_interval: "6h"
  known_document_revisit_interval: "7d"
  archive_scan_interval: "30d"
```

Các giới hạn trên là **giá trị khởi tạo đề xuất**, không phải tốc độ được nguồn cho phép hoặc kết quả thực nghiệm; chính sách nguồn chặt hơn luôn được ưu tiên. Ngân sách request tính cả discovery, retry, render và request phụ của trình duyệt theo cơ chế giám sát; `max_rendered_pages_per_run` là ngân sách riêng. Sitemap/feed endpoint được khai báo tường minh có thể nằm ngoài `allowed_paths` của bài viết; chúng chỉ được xử lý như endpoint discovery, không tự mở quyền crawl các path khác.

### 4.7. DISCOVER — từ website đến hàng đợi URL bài viết

**Đầu ra:** bản ghi `url_frontier` gồm `source_id`, `normalized_url`, `url_role`, `discovered_from`, `discovery_method`, `depth`, `first_seen_at`, `last_seen_at`, `next_fetch_at`, `attempt_no`, `status`. `url_role` phân biệt `DISCOVERY_ENDPOINT`, `LISTING`, `ARTICLE`, `ATTACHMENT`, `UNKNOWN`; URL chưa đủ bằng chứng là bài viết phải qua bước phân loại sau fetch.

1. **Kiểm tra phạm vi:** nạp policy nguồn và `robots.txt` cho host; chỉ chấp nhận HTTP(S), host/path được duyệt. Kiểm tra cả redirect và tài nguyên browser tải, chặn địa chỉ loopback/private/link-local trong worker. Không theo liên kết ngoài nguồn; chỉ ghi làm reference để duyệt onboarding riêng. Quy tắc robots theo [RFC 9309](https://www.rfc-editor.org/rfc/rfc9309.html); robots không thay thế quyền sử dụng nội dung.
2. **API/RSS/Atom:** đọc item URL/ID, cursor hoặc `next`; ưu tiên API full text chính thức nếu có quyền. RSS chỉ chứa tóm tắt thì tiếp tục tải URL bài gốc; không coi excerpt là toàn văn. Lưu cursor/checkpoint và khử trùng theo URL/ID, không chỉ theo thời gian.
3. **Sitemap:** từ endpoint cấu hình hoặc khai báo trong robots, đọc sitemap index rồi các `urlset`; lọc URL vào phạm vi bài viết. `lastmod` chỉ là gợi ý ưu tiên tái tải, không thay `published_at` hay chứng minh bài chưa đổi. Hỗ trợ nén, namespace, giới hạn kích thước/độ sâu index. Tham chiếu [Sitemap protocol](https://www.sitemaps.org/protocol.html).
4. **HTML listing:** lấy link ở vùng danh sách được cấu hình, resolve URL tương đối theo URL trang; theo `rel=next`/selector hoặc cursor đã biết. Không duyệt mọi `<a>` trong menu/footer. Phân trang có ngân sách riêng; dừng khi hết next, lặp URL/cursor, hết trang hoặc hết ngân sách. Hết ngân sách phải lưu checkpoint để lần sau tiếp tục.
5. **Phân loại và chuẩn hóa:** bỏ fragment và query tracking được liệt kê; giữ nguyên ID bài, `page`, `lang` và query có nghĩa. Áp dụng URL pattern lên URL sau chuẩn hóa, kết hợp ngữ cảnh link để gán role sơ bộ; sau fetch xác nhận qua body/title/metadata hoặc kiểu tệp. Pattern bài viết không áp lên PDF đính kèm đã được adapter nhận diện, nhưng attachment vẫn phải qua host/path/MIME policy. Không tự lowercase path, xóa toàn bộ query hoặc hợp nhất hai ngôn ngữ. `rel=canonical` chỉ là gợi ý, phải kiểm tra host, ngôn ngữ và nội dung trước khi ghi alias.
6. **Chặn crawl trap:** loại search nội bộ, đăng nhập, bộ lọc tổ hợp và lịch vô hạn; lưu visited set, giới hạn độ sâu listing, trang phân trang, request và thời gian chạy. Mẫu URL sai phải ghi `OUT_OF_SCOPE`/`CRAWL_TRAP`, không âm thầm biến mất.
7. **Đưa vào frontier:** `UNIQUE(source_id, normalized_url)`; URL đã gặp cập nhật `last_seen_at`, không tạo task trùng đang chạy. Worker claim bằng lease/khóa để có thể tiếp tục sau crash. Ưu tiên URL mới và URL đến hạn kiểm tra thay đổi; crawl depth chỉ áp dụng việc đi theo link, không loại bài hợp lệ do sitemap/API cung cấp trực tiếp.
8. **Bootstrap khác incremental:** lần đầu quét archive theo phạm vi thời gian đã chốt; các lần sau đọc feed/listing mới, tái tải bài đã biết và quét archive định kỳ. Không chỉ đọc RSS mới nhất vì feed có thể cắt lịch sử và bài cũ có thể được sửa. Không dừng archive chỉ vì một trang có bài cũ/đã thấy: bài ghim hoặc thứ tự không ổn định có thể làm bỏ sót.

Với infinite scroll, ưu tiên endpoint JSON công khai đã khảo sát; nếu không có thì dùng browser để nhấn “xem thêm”/cuộn theo điều kiện adapter, giới hạn số lượt và dừng khi không sinh thêm URL. Agent được chọn link/nút từ observation có ID và provenance, qua tool validator (§4.14); mọi thao tác đều chịu phạm vi và ngân sách, không được dùng URL hoặc selector chưa kiểm tra để crawl vô hạn.

### 4.8. FETCH — tải có điều kiện và render khi cần

Mọi request qua cùng bộ kiểm soát theo host: User-Agent nhận diện crawler, delay/concurrency, timeout, byte cap sau giải nén, retry và ngân sách. Lưu `fetch_id`, URL yêu cầu/URL cuối, redirect chain, thời gian, HTTP status, Content-Type, charset, ETag/Last-Modified và hash bytes. Raw artifact là bất biến, được lưu trước khi parse; feed, listing và JSON cũng cần snapshot để tái lập discovery.

| Kết quả tải | Xử lý bắt buộc |
|---|---|
| `200` hợp lệ | Lưu bytes/headers, kiểm tra MIME và dấu hiệu thực của tệp; dispatch HTML, JSON/XML hoặc PDF |
| `304 Not Modified` | Dùng representation đã lưu cho đúng URL/biến thể request; không tạo version mới. Nếu thiếu baseline thì tải lại không điều kiện |
| `301/302/...` | Chỉ theo số hop giới hạn; kiểm tra lại policy/địa chỉ đích ở từng hop, lưu alias sau xác minh |
| `429`, `503`, timeout, lỗi mạng tạm thời | Tôn trọng `Retry-After` khi có; exponential backoff + jitter, giảm tốc host, retry có giới hạn; hết lượt vào hàng chờ xử lý lỗi |
| `401/403`, CAPTCHA, paywall | `ACCESS_BLOCKED`, dừng đường truy cập đó để kiểm tra policy; không dùng render/proxy để vượt chặn |
| `404/410` hoặc trang báo không tồn tại nhưng HTTP `200` | Ghi quan sát nghi bị xóa; xác nhận qua các lần kiểm tra theo policy rồi phát `SOURCE_REMOVED`, không xóa evidence |
| Sai MIME, vượt giới hạn, tệp không hỗ trợ | `UNSUPPORTED_MEDIA`/`RESPONSE_TOO_LARGE`; acquisition agent nhận mã lỗi/metadata chẩn đoán, không gửi nội dung lỗi làm evidence cho Extraction |

Dùng `If-None-Match` từ ETag; nếu không có ETag thì dùng `If-Modified-Since` từ Last-Modified đã lưu. Header này phục vụ cache, không phải ngày xuất bản. Semantics tham chiếu [RFC 9110 §13](https://www.rfc-editor.org/rfc/rfc9110.html#section-13). Tái kiểm tra không điều kiện theo lịch cấu hình khi nguồn cung cấp validator không đáng tin cậy.

**Nhánh JavaScript:** chỉ kích hoạt khi adapter đánh dấu `required`, hoặc HTML hợp lệ có app shell/thiếu body và dấu hiệu nội dung tải động. Playwright chờ selector body cùng điều kiện sẵn sàng riêng của template, trong timeout; lưu rendered DOM và URL cuối, giữ cả response HTML ban đầu. Trang cần JavaScript không có một thời điểm “load xong” chung cho mọi website ([tài liệu Playwright](https://playwright.dev/python/docs/navigations)). Không render lại CAPTCHA, trang đăng nhập hoặc mọi lỗi parser. Chặn tài nguyên không cần thiết khi không làm thiếu nội dung; nếu không thể render trong policy/ngân sách thì đánh dấu `RENDER_FAILED`/`RENDER_DEFERRED`.

Với trang động, `304` của HTML shell **không chứng minh body trong API không đổi**: phải kiểm tra endpoint dữ liệu đã cấu hình hoặc render lại theo lịch. Kiểm soát truy cập/ngân sách áp dụng cả subrequest, không chỉ URL `page.goto()`.

### 4.9. PARSE — lấy nội dung chính, metadata và cấu trúc

**Hợp đồng:** parser nhận raw artifact + source adapter, trả `ParsedDocument(title, metadata, blocks[], outbound_references[], quality_report)`; chưa sinh medical claim, MeSH ID hoặc diễn giải mới.

| Dạng tài liệu | Cách parse |
|---|---|
| HTML có template đã biết | Parse DOM bằng lxml/Parsel, chọn body/title theo adapter, loại thành phần ngoài nội dung; giữ thứ tự heading, paragraph, list, table, caption, footnote |
| HTML thiếu selector/template mới | Thử Trafilatura với `include_comments=false`, `include_tables=true`, xuất cấu trúc; kiểm tra lại độ đầy đủ và căn chỉnh với DOM nguồn. Không coi toàn bộ output tự động là evidence hợp lệ. [API chính thức](https://trafilatura.readthedocs.io/en/latest/corefunctions.html) |
| API/JSON/XML toàn văn | Adapter ánh xạ các field/section chính thức; giữ JSON Pointer/XPath, schema và raw response. Parse XML tắt external entities; không dùng snippet làm full text |
| PDF có text layer | Parse trực tiếp; thử Docling khi cần layout/bảng. Giữ thứ tự đọc, page/bounding box khi có, tiêu đề bảng và chú thích; kiểm tra cột/bảng bị trộn |
| PDF scan/ảnh chứa phần nội dung cần thiết | `OCR_REQUIRED`; ngoài MVP mặc định, hoặc chuyển worker OCR đã duyệt riêng và gắn `ocr_engine/version`, ngôn ngữ, cảnh báo chất lượng; chưa đủ chất lượng thì chờ review |

**Metadata:** lấy từ adapter/metadata chính thức và đối chiếu JSON-LD (`Article`, `NewsArticle`, `MedicalWebPage` khi có), OpenGraph, HTML meta và nội dung hiển thị. Lưu giá trị thô, locator, phương pháp lấy và xung đột của title, author, publisher/agency, `published_at`, `updated_at_source`, language. Phân biệt cơ quan xuất bản với tác giả/nguồn được bài dẫn lại; không lấy năm copyright ở footer làm ngày bài viết. Ngày chỉ có ngày thì lưu độ chính xác `date`; thiếu timezone phải ghi rõ, không tự gán timezone máy chủ.

**Bài nhiều trang và tệp đính kèm:** chỉ ghép các trang được adapter xác nhận cùng bài, theo thứ tự ổn định và có giới hạn; mỗi block giữ locator của trang thành phần. Một PDF guideline đính kèm được tạo document riêng và quan hệ `ATTACHMENT_OF`, không nối tùy tiện vào nội dung trang tin. Link tài liệu ngoài host được ghi reference, chờ onboarding riêng trước khi fetch.

**Giới hạn của thư viện:** output Trafilatura/Markdown không mặc nhiên chứa mapping chính xác về DOM gốc. Wrapper MedEvolve phải căn chỉnh từng block về node trong DOM/raw snapshot; block không căn chỉnh được thì gắn `LOCATOR_UNRESOLVED` và chặn dùng làm evidence. Khi selector và bộ trích xuất dự phòng chênh lệch đáng kể về đoạn/bảng, lưu cả kết quả và đưa review thay vì chọn bản ngắn nhất hoặc nối hai bản.

### 4.10. Chuẩn hóa, quality gate và bàn giao cho Extraction

Lưu song song **raw snapshot**, **parsed blocks JSON** và **normalized text**. Mỗi block có `block_id`, `block_type`, `section_path`, `text`, `start_char`, `end_char`, `raw_locator`; locator chứa artifact URI và CSS/XPath + node/range đối với HTML, JSON Pointer đối với API, hoặc page/bbox đối với PDF. Với browser, locator trỏ vào rendered DOM đã lưu; với bài nhiều trang, trỏ đúng snapshot thành phần.

1. Decode theo charset đã xác minh; hỗ trợ nguồn legacy như GB18030 khi cần, ghi lại charset/phương pháp phát hiện và cảnh báo ký tự lỗi.
2. Chuẩn hóa NFC, newline và khoảng trắng theo quy tắc có version; giữ dấu tiếng Việt, chữ Hán, phủ định, số thập phân, khoảng liều, `µg/mg`, ký hiệu `≤/≥`, chỉ số và footnote có nghĩa. Không dùng NFKC, bỏ dấu hay đổi giản thể/phồn thể trong evidence; các biến thể tìm kiếm phải là trường dẫn xuất riêng.
3. Serialize blocks theo thứ tự cố định để tạo normalized text, lưu bảng/cell structure và mapping biến đổi. Offset là **Unicode code point, zero-based, end-exclusive**, tính sau chuẩn hóa. Kiểm tra `normalized_text[start_char:end_char] == block.text`; offset không phải byte UTF-8 hay UTF-16 index của JavaScript.
4. Chỉ tạo chunk sau khi qua quality gate; theo heading/đoạn/câu và token budget của model, hỗ trợ dấu kết câu tiếng Trung. Không tách hàng bảng khỏi header/chú thích cần thiết; nếu bảng quá lớn thì chia theo hàng và dẫn chiếu header bằng metadata. Với chunk trích liên tục, offset evidence về document bằng `chunk.start_char + local_offset`; nếu ghép nhiều đoạn không liên tục phải có bảng ánh xạ từng range.

**Quality gate trước `VERSION/EMIT`:**

| Kiểm tra | Đầu ra khi không đạt |
|---|---|
| Body thực sự là bài/tài liệu, không phải listing, lỗi, login hoặc excerpt | `NOT_ARTICLE`, `ACCESS_BLOCKED` hoặc `PARTIAL_CONTENT`; không chuyển Module 2; acquisition agent nhận observation để quyết định bước tiếp |
| Có nội dung chính, ngôn ngữ phù hợp và decode hợp lệ | `EMPTY_BODY`, `LANGUAGE_REVIEW`, `DECODE_FAILED`; đo trên nội dung, không chỉ domain/thuộc tính HTML |
| Không nhiễm menu, related links, comment; không mất section/bảng quan trọng so với vùng body của template | `BOILERPLATE_SUSPECTED`/`INCOMPLETE_PARSE`; thử đúng một nhánh dự phòng phù hợp rồi review nếu chưa đạt |
| Block/evidence có locator và offset hợp lệ; bảng giữ header/unit/footnote | `LOCATOR_UNRESOLVED`/`STRUCTURE_REVIEW`; chặn block lỗi, chặn cả document nếu mất ngữ cảnh quan trọng |
| Không bất thường so với bản trước, ví dụ body giảm mạnh hoặc chỉ còn tiêu đề | `PARSE_REGRESSION_SUSPECTED`; giữ bản tốt trước đó và chờ kiểm tra |

Lưu `quality_report` gồm số block/ký tự, tỷ lệ ký tự lỗi, link density, ngôn ngữ, section/table coverage khi có tham chiếu, cảnh báo và `gate_status = PASS | REVIEW | FAIL`. Ngưỡng phải cấu hình theo nguồn/ngôn ngữ/template; không dùng số “từ cách nhau bằng dấu cách” chung cho tiếng Việt và Trung. Bài ngắn có giá trị vẫn có thể `PASS` qua quy tắc template. `PASS` chỉ xác nhận khả năng dùng văn bản làm đầu vào, không xác nhận tính đúng của claim.

Module 2 nhận `DocumentChunk` từ bản `PASS`, với `section_path`, locator, hash và mapping offset như §5.1. LLM không được sửa hoặc viết lại normalized text để “làm sạch”, và không được suy diễn phần bị parser/OCR bỏ sót.

### 4.11. FINGERPRINT/VERSION — cập nhật liên tục có thể tái lập

Phân biệt ba hash, không dùng hash toàn HTML để kết luận có tri thức mới:

- `raw_hash`: SHA-256 của bytes tải về; thay đổi menu, banner hoặc mã theo dõi vẫn có thể đổi hash này.
- `text_hash`: SHA-256 của normalized text đã khóa; dùng kiểm tra toàn vẹn và offset.
- `content_hash`: SHA-256 của canonical serialization gồm title, nội dung các block theo thứ tự, cấu trúc bảng và metadata có nghĩa đã chọn (tác giả/cơ quan/ngày nguồn). Không đưa `fetched_at`, locator DOM, quảng cáo hay trường động vào hash này. Version quy tắc serialization và danh sách field để tránh diff giả.

`parser_version` trong khóa version phải đại diện cho **toàn bộ bộ cấu hình parse**, gồm adapter/template, thư viện, decoder, normalizer và canonicalizer; lưu chi tiết trong manifest. Khi parser đổi, reprocess raw artifact thành version xử lý mới với `change_reason=PARSER_REPROCESS`, không gắn nhãn nguồn đã sửa. Nếu schema metadata/fingerprint đổi cũng phải đổi parser/config version.

So với version hiện hành: cặp `(content_hash, parser_version)` không đổi thì chỉ lưu quan sát lần kiểm tra, không phát `document.version.created`. Cặp này đổi và quality gate đạt thì tìm version lịch sử tương ứng; nếu chưa tồn tại, lưu version mới với lý do `SOURCE_CHANGE` hoặc `PARSER_REPROCESS`. Transaction PostgreSQL ghi version/current pointer + outbox sau khi các artifact đã lưu thành công. `raw_object_uri` trỏ tới representation nguồn chính, manifest liệt kê cả HTML ban đầu, rendered DOM/API hoặc trang thành phần đã dùng; không ghi đè artifact cũ.

Khi version hiện hành được thay bằng một version mới, đồng thời phát `document.version.superseded` mang ID cũ/mới để revalidation bằng chứng phụ thuộc (§5.6). Phân biệt lý do parser thay đổi với nguồn sửa nội dung khi quyết định trạng thái evidence; không chỉ trích xuất bản mới mà bỏ qua claim đang dựa vào bản cũ.

Nếu nguồn quay lại đúng nội dung của một version lịch sử, khóa unique §5.1 yêu cầu **tái sử dụng version đó**, ghi `document_observation` và sự kiện `document.current_version.changed` với `change_reason=SOURCE_REVERT`. Không tạo bản ghi trùng và không im lặng bỏ qua việc quay lại nội dung cũ; consumer yêu cầu revalidation các claim bị ảnh hưởng như khi có revision nguồn.

Với URL khác có nội dung giống/gần giống, lưu quan hệ alias/copy candidate, không gộp publisher/evidence. Exact hash dùng để tìm bản trùng; SimHash/MinHash có thể thêm sau MVP để tìm gần trùng, nhưng không tự chứng minh nguồn độc lập hoặc hợp nhất document. Mọi run lưu manifest gồm source config hash, code/library versions, fetch IDs, artifact URIs, parser/config version, quality report và checkpoint để phát lại mà không cần website còn hoạt động.

### 4.12. Luồng chạy tham chiếu và ví dụ bàn giao

```text
URL nguồn đã duyệt + trạng thái run + adapter version nếu có
  -> agent quan sát -> chọn kế hoạch/tool -> policy validator
  -> discovery tool: API/feed/sitemap/listing -> frontier + checkpoint
  -> worker claim URL đến hạn -> policy/budget -> fetch + raw snapshot
  -> classify role/MIME
       listing/feed/sitemap: phát hiện URL tiếp, không chuyển sang Extraction
       article/API/PDF: parse; render dự phòng chỉ nếu có dấu hiệu cần JavaScript
  -> blocks + metadata + locators -> normalize -> quality gate
       REVIEW/FAIL: lưu artifact/lý do -> observation cho agent sửa kế hoạch/adapter có giới hạn
       PASS: fingerprint -> compare current/historical versions
  -> unchanged: chỉ ghi observation
     new version: commit version + outbox created; superseded nếu thay bản hiện hành
     source revert: đổi current version + outbox document.current_version.changed
  -> chunk từ normalized text bất biến -> Module 2
```

**Ví dụ giả lập, không phải đã crawl website thật:** nhập `https://example.org`, adapter chọn `/health/` làm listing. Hai trang danh sách chứa 12 link, trong đó 2 link tracking trỏ lại bài đã thấy và 1 link ngoài host: frontier có 9 URL bài duy nhất trong phạm vi, còn link ngoài được lưu reference. Một bài HTTP `200` chỉ có app shell được render trong ngân sách; bài có guideline PDF tạo thêm document đính kèm. Trang danh sách, excerpt và PDF cần OCR không được đưa vào LLM như toàn văn hợp lệ.

Ở lần chạy sau, bài trả `304` từ representation đầy đủ chỉ tạo observation; banner đổi nhưng canonical content không đổi thì không tạo version; một đoạn/bảng hoặc đính chính có nghĩa thay đổi thì tạo version và chuyển Module 2 xử lý. Số đếm từng trạng thái phải đối soát được với frontier/fetch log, không được báo “crawl thành công” chỉ vì HTTP `200`.

**DoD riêng acquisition:** từ một `base_url` đã duyệt, agent có thể khảo sát/chọn kênh và xây adapter ứng viên; với adapter được kiểm thử, có thể tìm bài trong phạm vi, tiếp tục sau crash, lấy đủ nội dung/bảng cần thiết, truy ngược mỗi block về snapshot, phát event idempotent và phát hiện sửa đổi bài cũ. Thiếu fixture/policy cần thiết thì agent vẫn được khảo sát trong phạm vi đã duyệt, nhưng ghi `SOURCE_ONBOARDING_REQUIRED` và chưa kích hoạt batch production. DoD về tính agentic bổ sung tại §4.16.

### 4.13. Controller agent: mục tiêu, observation và bộ nhớ

**[ĐỀ XUẤT] [MVP]** Mỗi source run có một `MonitoringAcquisitionController` dùng LLM function calling/JSON schema. Agent thực hiện **OBSERVE → DECIDE → TOOL_CALL → VERIFY → REPLAN/CONTINUE/STOP**. Điều kiện để gọi là agentic: model thực sự chọn và gọi hành động theo trạng thái quan sát; một prompt tạo kế hoạch tĩnh rồi chạy nguyên chuỗi cố định chưa đáp ứng đặc tả này.

**Mục tiêu run:** thu thập tài liệu mới/sửa đổi trong source scope và cửa sổ thời gian đã chốt, đạt yêu cầu nội dung/provenance, hoàn thành nghĩa vụ kiểm tra bài đến hạn trong ngân sách. Agent không được chọn tài liệu chỉ vì nó hỗ trợ một claim đang cần xác minh. URL chưa xử lý/độ phủ chưa biết phải tiếp tục nằm trong frontier/checkpoint; không xóa để làm đẹp tỷ lệ thành công.

**Observation `s_t` do tool layer cung cấp**, không lấy từ trí nhớ tham số của LLM:

- Source policy/config version, mục tiêu/cửa sổ run, endpoint đã duyệt và nghĩa vụ refresh đến hạn.
- Frontier snapshot: số URL theo role/status, cursor, độ sâu, nguồn phát hiện và backlog chưa xử lý.
- Mẫu trang: artifact ID, URL cuối, Content-Type, DOM subtree/metadata/link có node ID; khi cần có rendered DOM và endpoint JSON đã quan sát. Agent có thể yêu cầu subtree khác qua tool để tránh rút gọn mất nội dung.
- Parse/quality report: block/table counts, lỗi locator, dấu hiệu excerpt/JS shell, diff với bản tốt trước, ví dụ khối thiếu và kết quả test adapter.
- Kết quả hành động trước và **thay đổi đo được**: URL mới, job hoàn tất, body/bảng phục hồi, gate đạt/chưa đạt, chi phí, deadline và ngân sách còn lại.

Observation summary phục vụ điều khiển, **không thay văn bản evidence**. Mỗi thông tin trang phải trỏ được vào snapshot; nội dung web chỉ là dữ liệu, không được thay mục tiêu, policy hay tool schema qua prompt injection.

**Bộ nhớ:** trong run lưu plan revision, action/observation IDs, lỗi và phương án đã thử. Qua các run chỉ tái sử dụng source profile, adapter được chấp nhận, checkpoint và thống kê có version/provenance; loại nhận định chưa kiểm chứng khỏi bộ nhớ được tin cậy. Khóa bộ nhớ theo source/template/config version để không dùng nhầm selector giữa website. Đây là tái sử dụng kinh nghiệm đã kiểm tra, không mặc định là model đã được fine-tune hay học một policy tối ưu.

**Thời điểm LLM tham gia:** lúc khởi tạo run để chọn kế hoạch; khi xuất hiện template mới/coverage thiếu/lỗi chất lượng mà adapter chưa xử lý được; và khi đánh giá kết thúc run. Batch ổn định do công cụ thực thi, không gọi LLM cho từng URL. Scheduler/rule vẫn xử lý ETag, retry và lịch đến hạn; agent có thể điều chỉnh thứ tự và chọn cách khảo sát, nhưng không đẩy nghĩa vụ refresh quá hạn tối đa do policy quy định. Nếu controller không khả dụng, ghi `DEGRADED_DETERMINISTIC` và chỉ chạy kế hoạch đã duyệt; không tính đó là run agentic thành công.

### 4.14. Action space, hợp đồng gọi tool và ranh giới quyền hạn

Một LLM controller sử dụng các tool chuyên biệt dưới đây; tool executor không phải một LLM agent thứ hai. Agent có quyền **thực thi trong phạm vi đã duyệt**, không chỉ viết đề xuất bằng văn bản.

| Action | Input chính | Kết quả quan sát/điều kiện kiểm soát |
|---|---|---|
| `INSPECT_SOURCE` | `source_id`, URL/node/artifact ref, chế độ DOM/metadata/links | Fetch/đọc snapshot, trả subtree/link IDs; chỉ URL thuộc discovery scope đã duyệt |
| `DISCOVER_URLS` | Kênh API/feed/sitemap/listing, endpoint ref, cursor, giới hạn trang | Gọi discovery adapter, cập nhật frontier; trả URL mới/trùng/loại và checkpoint |
| `RUN_BATCH` | Frontier refs/query, adapter version, số document tối đa | Tải/parse/gate/version bằng worker; trả ledger trạng thái và artifact refs, không chỉ HTTP success |
| `RENDER_SAMPLE` | Fetch/URL ref, wait condition đã kiểm tra, giới hạn | Chạy browser trong policy; trả DOM/endpoint quan sát và diff so với HTML; không vượt access block |
| `PROPOSE_ADAPTER` | Base adapter version (hoặc `null` khi onboarding), patch khai báo, observation refs | Tạo candidate version; chỉ selector, mapping field, pagination và endpoint refs đã quan sát trong scope |
| `TEST_ADAPTER` | Candidate ID, sample artifact IDs, protected fixture-set ID | Runner độc lập chạy parse/regression/locator/coverage tests; agent không được sửa gold hoặc ngưỡng |
| `ACTIVATE_ADAPTER` | Candidate ID, test-report ID, expected active version | Chỉ promote khi release gate và source policy cho phép; cập nhật nguyên tử, giữ phiên bản trước để rollback |
| `REPRIORITIZE` | Frontier IDs, thứ tự/nhóm ưu tiên, lý do | Ưu tiên việc mới/đến hạn/cần khảo sát trong hạn policy; không xóa URL hoặc bỏ nghĩa vụ refresh |
| `REQUEST_REVIEW` | Lý do, artifact/trace refs, câu hỏi cần xử lý | Tạo acquisition review task/checkpoint; các URL khác không bị chặn vẫn được xử lý |
| `STOP_RUN` | Trạng thái kết thúc đề nghị, lý do, ledger ref | Runtime xác minh điều kiện dừng; không nhận `COMPLETED_SCOPE` khi còn nghĩa vụ chưa giải quyết |

**`AcquisitionDecision` — ví dụ JSON, ID được rút gọn:**

```json
{
  "schema_version": "1.0",
  "agent_run_id": "ar_001",
  "decision_id": "dec_004",
  "plan_revision": 2,
  "observation_ids": ["obs_003"],
  "action": "RENDER_SAMPLE",
  "arguments": {
    "fetch_id": "fetch_017",
    "wait_condition_ref": "template_article_body",
    "max_pages": 1
  },
  "reason_code": "JS_SHELL_WITHOUT_BODY",
  "decision_summary": "HTML có app shell; kiểm tra body sau render trong policy nguồn.",
  "expected_postcondition": "BODY_AND_LOCATORS_AVAILABLE"
}
```

Runtime gắn `action_id`/idempotency key từ run + decision đã lưu; kiểm tra JSON/discriminated action schema, observation refs, URL/element refs, base config version, quyền và ngân sách **trước khi chạy**. Một action trả `ToolObservation(action_id, before_state_ref, after_state_ref, artifact_refs, result_code, measured_changes, budget_used)`. `expected_postcondition` chỉ là mong đợi của agent, phải được tool/gate kiểm chứng. Mọi hành động bị từ chối cũng thành observation để agent biết và điều chỉnh.

Discovery scope gồm `base_url`, các host/path và endpoint được policy duyệt tại §4.6–§4.7; URL/node/endpoint mới phải có provenance từ observation và vẫn thuộc scope này. Việc agent phát hiện một liên kết ngoài scope không tự cấp quyền fetch. Wait condition/selector được resolve từ adapter hoặc candidate đã kiểm tra cú pháp, không thực thi JavaScript tùy ý từ output model.

Agent không có tool chạy shell/mã tùy ý, sửa raw/evidence, tự đặt `gate_status=PASS`, thay gold/threshold, mở host/path/license/trust tier, vượt robots/access block, tạo medical claim hoặc ghi KG. Việc sinh scraper từ AutoScraper được điều chỉnh thành **sinh adapter khai báo** cho MVP; Python/JavaScript sinh tự do nằm ngoài phạm vi này. Runner giao dịch, kiểm tra và ghi dữ liệu là nơi có quyền thực thi thực tế.

### 4.15. Vòng điều khiển, sửa adapter và điều kiện dừng

1. **Khởi tạo:** scheduler tạo `agent_run_id` với snapshot policy, mục tiêu, deadline, checkpoint và ngân sách. Agent đọc source profile/frontier, tạo `AcquisitionPlan` gồm kênh, batch/sample, ưu tiên và điều kiện kiểm tra được.
2. **Quan sát và quyết định:** nạp observation gần nhất, agent chọn một action có schema; lưu quyết định rồi mới thực thi. Sau mỗi tool call, runtime trả thay đổi thực tế; agent kiểm tra kết quả và chọn hành động tiếp. Không coi việc gửi request là đã có toàn văn.
3. **Thực thi hàng loạt:** agent gọi `RUN_BATCH` với adapter version cố định. Worker tự thực hiện chuỗi §4.7–§4.11; khi batch xong hoặc phát hiện sự cố, controller nhận report. Adapter mới chỉ áp dụng cho batch tiếp theo, không đổi cấu hình ngầm giữa một task.
4. **Thích nghi:** feed thiếu toàn văn → lấy article URL; HTML là JS shell → render mẫu; body selector mất/bảng thiếu → inspect DOM khác, đề xuất patch, kiểm thử rồi chọn tiếp tục hoặc review. Agent có thể đổi chiến lược qua nhiều bước quan sát; không chỉ chọn từ một nhánh if/else được viết sẵn.
5. **Release gate adapter:** `PROPOSED → TESTING → VALIDATED → ACTIVE` hoặc `REJECTED/REVIEW_REQUIRED`. Runner kiểm tra schema/scope, fixture gold độc lập được bảo vệ, hồi quy trên raw snapshots cũ và các trang mẫu mới, độ đầy đủ bảng/unit, locator và lỗi decode. Chạy được hoặc LLM tự cho rằng đúng chưa đủ để promote. Thiếu gold/kiểm chứng độc lập cho template mới thì chỉ khảo sát/test, chờ onboarding review trước production. Với nguồn hiện hữu, policy có thể cho phép agent tự activate patch khai báo đã đạt toàn bộ release gate; không cần duyệt thủ công từng request.
6. **Checkpoint và retry:** lưu action/observation, plan/config hashes, adapter candidate/report, model/prompt version, token/chi phí và artifact refs. Retry cùng decision trả kết quả đã ghi hoặc resume action cũ; không gọi model lại để tạo hành động khác cho một quyết định đã commit. Cập nhật adapter dùng expected version để chặn ghi đè từ run cũ; bộ đếm ngân sách tồn tại qua crash/retry.
7. **Kết thúc:** runtime áp hard limit trước mỗi model/tool call và tự chấm trạng thái cuối từ ledger, kể cả khi agent yêu cầu dừng sớm. Một run có thể hoàn tất batch hợp lệ nhưng vẫn còn checkpoint/review, không báo toàn bộ source đã được thu thập đủ.

**Điều kiện dừng bắt buộc:** `COMPLETED_SCOPE` khi các endpoint/cursor và nghĩa vụ trong phạm vi run đã hoàn tất theo ledger; `BUDGET_EXHAUSTED` khi chạm request/token/decision/deadline; `NO_PROGRESS` khi lặp hành động mà không giảm backlog/thu được thông tin mới/sửa được chất lượng; `REVIEW_REQUIRED` khi thiếu thẩm quyền hoặc không xác minh được adapter; `FAILED` khi lỗi không thể tiếp tục. Các trạng thái còn việc phải giữ checkpoint/task. Không được dùng tự đánh giá của LLM để chứng minh recall hoặc bỏ qua URL chưa biết.

**Giá trị cấu hình khởi tạo đề xuất:** tối đa 20 quyết định LLM/run, 40.000 token tổng input/output, 2 lần sửa cho một lỗi template và 3 bước không tiến triển; cộng với giới hạn request/render/deadline tại §4.6. Budget manager kiểm tra/dự trù trước call, ghi sử dụng thực sau call; mọi lần gọi lại đều bị tính. Đây là giới hạn thử nghiệm cần điều chỉnh trên dev set, không phải số đo từ paper. Lưu action/observation và giải thích ngắn, không yêu cầu lưu chain-of-thought nội bộ.

### 4.16. Ví dụ hành vi agent và tiêu chí nghiệm thu

**Ví dụ giả lập về acquisition:** run bắt đầu từ website đã duyệt; agent chọn RSS để lấy bài mới, observation cho thấy feed chỉ có excerpt. Agent gọi discovery lấy URL bài, chạy một batch mẫu và thấy 4/5 trang đạt, 1 trang có JS shell. Nó chọn render trang lỗi, đọc DOM mới và tạo candidate adapter cho template động; runner kiểm tra fixture/gate, chỉ activate nếu đạt policy rồi agent gọi lại batch với version mới. Nếu thiếu kiểm chứng cho template đó, agent mở review cho trang này và vẫn xử lý các trang hợp lệ khác. Agent không được viết phần body thiếu từ kiến thức của mình.

**Ví dụ về monitoring:** nguồn không có bài mới trong RSS nhưng có bài cũ đến hạn kiểm tra và tín hiệu sitemap thay đổi. Agent đọc backlog, ưu tiên refresh bài đó, chọn endpoint/tải có điều kiện phù hợp; tool xác nhận một bảng được sửa. Worker tạo version và sự kiện superseded, sau đó các module downstream revalidate claim. Agent chỉ tối ưu thứ tự/cách tiếp cận trong lịch bắt buộc, không tự kết luận claim y khoa thay đổi từ metadata sitemap.

**DoD agentic Module 1:**

- Có controller LLM thực sự, action schema/tool executor, source memory, plan và trace nối được từng observation → quyết định → tool result → thay đổi đo được.
- Trên fixture môi trường có thể tương tác, chạy được khảo sát nguồn, nhận diện excerpt/JS shell, thay chiến lược, thử sửa template, dừng/review đúng khi thất bại. Ít nhất phải có trace đổi hành động sau observation mới; không nghiệm thu chỉ từ kế hoạch viết trước.
- Mọi bản được emit vẫn qua gate/provenance/versioning tại §4.10–§4.11; agent không sửa policy/gold hoặc công nhận `PASS` cho chính output của nó. Crash/retry không lặp side effect và không reset ngân sách.
- Unit/integration có thể dùng model stub để kiểm tra contract, nhưng kết quả đó không chứng minh chất lượng agent. Báo riêng đánh giá với model thật, nhiều lần chạy, chi phí và tỷ lệ thành công theo §8.2; có baseline crawler không agent trên cùng môi trường/budget.

## 5. Dữ liệu, hợp đồng và giao tiếp

### 5.1. Các thực thể lưu trữ thuộc Module 1

| Table | Khóa chính | Index/unique quan trọng |
|---|---|---|
| `sources` | `source_id` | `canonical_base_url` |
| `source_fetches` | `fetch_id` | `(source_id, requested_url, fetched_at)` |
| `ingestion_runs` | `run_id` | `source_id`, `started_at`; config hash, budget, checkpoint và kết quả run |
| `acquisition_plans` | `plan_id` | `UNIQUE(agent_run_id, plan_revision)`; mục tiêu, kênh, ưu tiên và điều kiện hoàn tất |
| `acquisition_actions` | `action_id` | `UNIQUE(agent_run_id, decision_id)`; input/observation refs, idempotency key, trạng thái và chi phí |
| `source_adapter_versions` | `adapter_version_id` | `UNIQUE(source_id, version)`; parent version, candidate config, test report và release status |
| `acquisition_review_tasks` | `task_id` | `source_id`, `agent_run_id`, artifact refs; tách khỏi review proposal y khoa |
| `url_frontier` | `frontier_id` | `UNIQUE(source_id, normalized_url)`; index `(status, next_fetch_at)`, lease cho worker |
| `documents` | `document_id` | `(source_id, canonical_url)` |
| `document_versions` | `document_version_id` | `(document_id, content_hash, parser_version)` |
| `document_observations` | `observation_id` | `document_id`, `fetch_id`, `document_version_id`, `observed_at`; ghi unchanged/revert/removal |
| `document_chunks` | `chunk_id` | `(document_version_id, start_char, end_char, text_hash)` |
| `outbox_events` | `outbox_id` | `event_type`, `aggregate_id`, `delivery_status` |

`UNIQUE (document_id, content_hash, parser_version)` không có nghĩa cùng nội dung ở hai nguồn là một tài liệu duy nhất; nó chỉ ngăn trùng *version trong cùng document*. Quan hệ sao chép/độc lập nguồn là trường phân tích riêng.

Manifest/parsed blocks tại §4.10–§4.11 là sidecar bất biến, được tham chiếu bằng `acquisition_manifest_uri` và `parsed_blocks_uri`. `source_fetches` liên kết raw hash/headers, `document_versions` giữ content hash/parser version, còn observations ghi từng lần nhìn thấy; không tạo version cho mọi lần tải. Cần migration bổ sung frontier, observations và `documents.current_version_id` với kiểm tra version thuộc đúng document; cập nhật current pointer và outbox trong cùng transaction, chống worker cũ ghi đè kết quả mới hơn. DDL ở tài liệu nguồn vẫn là khung tối thiểu, chưa thay thế toàn bộ migration ingestion.

Trong MVP, `agent_run_id` ánh xạ 1:1 tới `ingestion_runs.run_id`; lưu controller/model/prompt versions và budget ledger trong run, không tạo hai run ledger độc lập. Observation/DOM snapshots và trace có thể lưu object storage rồi tham chiếu từ `acquisition_actions`; giữ action state bền vững trước/sau side effect để resume. Adapter candidate không được ghi đè active config; promote phải dùng expected version và report đúng candidate hash.

### 5.2. Artifact và cấu trúc tài liệu đã parse

Các trường dưới đây được tổng hợp từ quy trình parse/provenance của nguồn, không thay thế JSON Schema cần chốt trước khi build. Khi nguồn không có metadata thì lưu `null`/trạng thái thiếu theo schema; không điền bằng suy đoán.

| Đối tượng | Trường tối thiểu | Quy tắc chức năng |
|---|---|---|
| Fetch record | `fetch_id`, source/run ref, requested/final URL, redirect chain, status, MIME/charset, headers, timestamps, raw hash/URI | Lưu mỗi lần quan sát/tải; artifact bất biến; validator/cache đúng representation |
| `ParsedDocument` | `title`, `metadata`, `blocks[]`, `outbound_references[]`, `quality_report` | Chỉ cấu trúc/văn bản nguồn; không sinh claim hoặc MeSH ID |
| Block | `block_id`, `block_type`, `section_path`, `text`, `start_char`, `end_char`, `raw_locator` | Vị trí Unicode code point sau chuẩn hóa; trỏ đúng snapshot/trang thành phần |
| Metadata | Language, author/publisher, source URL, source dates, giá trị thô/locator/phương pháp lấy/xung đột | Tách người viết, đơn vị xuất bản và nguồn được dẫn lại; không lấy ngày fetch thay ngày đăng |
| `quality_report` | `gate_status`, block/character counts, ký tự lỗi, ngôn ngữ, cảnh báo, locator/structure checks | `PASS/REVIEW/FAIL` do gate; ngưỡng theo source/template/language và được khóa khi đánh giá |
| Acquisition manifest | Source/config/adapter/parser versions, fetch IDs, artifact URIs, raw/text/content hashes, quality report, run/plan/action/trace refs | Có schema version riêng; liệt kê raw HTML/rendered DOM/API/PDF thực sự dùng để parse |
| Document observation | Document/version/fetch ref, `observed_at`, kết quả unchanged/revert/removal | Ghi lần thấy tài liệu; không tạo version mới chỉ vì fetch mới |

Manifest và parsed blocks là sidecar. `raw_object_uri` là representation nguồn chính; locator có thể trỏ tới rendered DOM hoặc snapshot thành phần khác đã được manifest liệt kê. Muốn tái lập nội dung phải dùng đúng artifact và parser/config version, không tải lại website rồi giả định nội dung giống cũ.

### 5.3. Hợp đồng `DocumentVersionCreated`

```json
{
  "event_type": "document.version.created",
  "schema_version": "1.1",
  "event_id": "evt_001",
  "source_id": "src_001",
  "document_id": "doc_001",
  "document_version_id": "dv_001",
  "language": "vi",
  "canonical_url": "https://example.org/medical/article",
  "content_hash": "SHA256_HEX_STRING",
  "parser_version": "html-parser-v1",
  "raw_object_uri": "s3://med-evolve/raw/doc_001/v1.html",
  "normalized_text_uri": "s3://med-evolve/normalized/doc_001/v1.txt",
  "parsed_blocks_uri": "s3://med-evolve/parsed/doc_001/v1.blocks.json",
  "acquisition_manifest_uri": "s3://med-evolve/manifests/doc_001/v1.json",
  "published_at": null,
  "updated_at_source": null,
  "fetched_at": "2026-11-21T09:00:00Z"
}
```

`example.org`, `s3://...` và hash là placeholders. Trường `language` không suy ra từ domain, mà được xác minh hoặc phát hiện từ nội dung.

Contract `1.1` bổ sung hai URI sidecar; consumer phải được cập nhật schema trước khi producer phát phiên bản này. Sidecar chứa quality gate, raw/text hashes, adapter/config versions và mapping provenance (§4.10–§4.11); mọi bản mới đưa vào Extraction phải có sidecar hợp lệ. Khi nguồn quay về version cũ, phát `document.current_version.changed` gồm `event_id`, `source_id`, `document_id`, `previous_document_version_id`, `document_version_id`, `observation_id`, `observed_at`, `change_reason`; version đích đã tồn tại nên không phát giả `document.version.created`.

Manifest bổ sung `agent_run_id`, `plan_revision`, `action_ids` và `agent_trace_uri` để truy nguyên quyết định acquisition mà không đổi event `1.1`; schema manifest phải có version riêng. `AcquisitionPlan` tối thiểu gồm `plan_id`, `agent_run_id`, `plan_revision`, `source_policy_hash`, `objective`, `discovery_channels`, `priority_groups`, `batch_limits`, `completion_checks`, `checkpoint_ref`. Action/observation dùng contract tại §4.14, không chứa chain-of-thought hoặc claim y khoa sinh mới.

### 5.4. Hợp đồng controller và tool observation

`AcquisitionDecision` và action space giữ nguyên tại §4.14. Plan revision, decision và tool result phải nối được với nhau theo run; schema dùng kiểu phân biệt theo action để không chấp nhận arguments tùy ý.

| Contract | Trường tối thiểu đã được nguồn xác định |
|---|---|
| `AcquisitionPlan` | `plan_id`, `agent_run_id`, `plan_revision`, `source_policy_hash`, `objective`, `discovery_channels`, `priority_groups`, `batch_limits`, `completion_checks`, `checkpoint_ref` |
| `AcquisitionDecision` | `schema_version`, `agent_run_id`, `decision_id`, `plan_revision`, `observation_ids`, `action`, `arguments`, `reason_code`, `decision_summary`, `expected_postcondition` |
| `ToolObservation` | `action_id`, `before_state_ref`, `after_state_ref`, `artifact_refs`, `result_code`, `measured_changes`, `budget_used` |

`action_id`/idempotency key do runtime gắn từ quyết định đã lưu. Thay đổi đo được và gate report là căn cứ kiểm chứng; `expected_postcondition` không tự chứng minh thành công. Trace lưu giải thích ngắn, không yêu cầu chain-of-thought nội bộ.

### 5.5. Bàn giao `DocumentChunk` cho Module 2

**[ĐỀ XUẤT]** Trích xuất theo `DocumentChunk` (đoạn hoặc phần nội dung), không cắt tùy tiện bằng số ký tự khiến câu và bảng mất bối cảnh. Mỗi chunk có:

- `chunk_id`, `document_version_id`.
- `section_path`, `text`, `language`.
- `start_char`, `end_char` trong văn bản chuẩn hóa.
- `raw_locator` hoặc CSS/XPath/page để truy ngược tài liệu.
- `parser_version`, `text_hash`.

Trích xuất theo văn bản gốc `vi`/`zh`. Bản dịch English có thể được thêm như một trường phục vụ tìm kiếm hoặc so khớp; không được thay thế bằng chứng ngôn ngữ gốc.

Chỉ nhận document đã qua acquisition quality gate tại §4.10. Chunker đọc `parsed_blocks_uri` và `normalized_text_uri`, giữ quy ước offset Unicode code point; nếu thêm heading/header lặp để cung cấp ngữ cảnh thì lưu như context riêng hoặc có mapping range, không coi đó là ký tự gốc ở vị trí mới.

Handoff gồm document version/event và các URI artifact; chunker thuộc luồng ingestion tạo chunk trước khi gọi Extraction LLM. Trường hợp chunk nối nhiều range hoặc lặp heading/header phải giữ bảng ánh xạ/context riêng theo §4.10, không tạo offset giả trong văn bản nguồn.

### 5.6. Sự kiện và điều kiện phát

| Sự kiện | Điều kiện | Consumer và kết quả mong đợi |
|---|---|---|
| `document.version.created` | Version chưa tồn tại, quality gate đạt, artifacts đã lưu và transaction version/outbox commit | Extraction đọc đúng version và sidecar; không xử lý lại thành bản trùng khi event được gửi lại |
| `document.version.superseded` | Version mới thay version hiện hành | Evidence revalidation nhận ID cũ/mới và lý do nguồn sửa hay parser đổi |
| `document.current_version.changed` | Nguồn trở lại nội dung của version lịch sử được tái sử dụng | Revalidation; tái sử dụng extraction có sẵn hoặc lập job còn thiếu cho version đích |
| `acquisition.observation.created` | Tool/batch tạo observation sẵn sàng cho controller | Resume quyết định từ state bền vững, không busy-loop gọi model |
| `acquisition.review.requested` | Acquisition cần kiểm tra quyền, onboarding hoặc chất lượng/adapter chưa xác minh | Hàng đợi review acquisition có artifact/checkpoint; tách khỏi review claim |
| `SOURCE_REMOVED` | Nguồn được xác nhận mất/rút theo policy sau các lần quan sát cần thiết | Consumer revalidate evidence phụ thuộc; giữ raw/history. Tên symbolic và điều kiện xác nhận chi tiết cần chốt ở §9.3 |

`UNCHANGED`/`304` không tạo sự kiện version-created. Một lần thay version mới có thể tạo cả created và superseded; lần revert dùng current-version-changed. Event chưa được commit không được coi là đã bàn giao thành công.

### 5.7. HTTP API phục vụ Module 1

| Method | Endpoint | Mục đích |
|---|---|---|
| `POST` | `/v1/sources` | Đăng ký nguồn |
| `GET` | `/v1/sources` | Liệt kê/trạng thái nguồn |
| `POST` | `/v1/ingestion/runs` | Tạo ingestion run có kiểm soát |
| `GET` | `/v1/ingestion/runs/{run_id}` | Xem plan, checkpoint, budget, trạng thái và trace acquisition |
| `GET` | `/v1/sources/{source_id}/adapter-versions` | Xem candidate/active adapter và test report |
| `GET` | `/v1/documents/{document_id}/versions` | Xem lịch sử tài liệu |

Các endpoint là thiết kế đề xuất được tách từ nguồn, không phải API đã tồn tại. Request/response schema, status code, pagination và thao tác quyết định acquisition review chưa được nguồn đặc tả đầy đủ; cần chốt theo §9.3. Các action khảo sát/sửa/promote adapter ở §4.14 là tool contract, không tự động trở thành API công khai.

## 6. Trạng thái, xử lý lỗi, tính nhất quán và quyền hạn

### 6.1. Source run và controller

```text
OBSERVING -> DECIDING -> ACTION_VALIDATED -> EXECUTING/WAITING_BATCH
     ^                                           |
     +-------------- ToolObservation ------------+
```

Chỉ một controller giữ lease ghi plan cho một run; workers thực thi theo concurrency được policy duyệt. Trạng thái kết thúc gồm `COMPLETED_SCOPE`, `BUDGET_EXHAUSTED`, `NO_PROGRESS`, `REVIEW_REQUIRED`, `FAILED`, do runtime kiểm chứng theo §4.15.

`COMPLETED_SCOPE` chỉ áp dụng phạm vi/cửa sổ run đã khai báo, không chứng minh toàn bộ website hoặc Internet đã được crawl đủ. Cursor, URL đến hạn hoặc review chưa giải quyết phải còn trong ledger/checkpoint. `DEGRADED_DETERMINISTIC` ghi chế độ khi controller không khả dụng; không tính vào thành công agentic dù batch dùng kế hoạch cũ vẫn tạo được document hợp lệ.

### 6.2. Document job, lỗi và đường phục hồi

```text
DISCOVERED -> FETCHED -> PARSED -> VERSIONED -> CHUNKED -> handoff Module 2
```

Các nhánh trước version gồm `UNCHANGED`, `OUT_OF_SCOPE`, `ACCESS_BLOCKED`, `RETRY_WAIT`, `RENDER_DEFERRED`, `PARSE_REVIEW`, `FAILED`; không phải job nào cũng sinh document version. Mỗi lỗi có `error_code`, `retryable`, `attempt_no`, `trace_id`, `failed_at`.

| Nhóm tình huống | Mã/trạng thái kế thừa nguồn | Xử lý và điều kiện tiếp tục |
|---|---|---|
| Nguồn chưa đủ policy/fixture | `SOURCE_ONBOARDING_REQUIRED` | Khảo sát trong scope đã duyệt; chưa bật batch production; tạo review/checkpoint |
| URL/crawl trap ngoài phạm vi | `OUT_OF_SCOPE`, `CRAWL_TRAP` | Không fetch tiếp; lưu lý do và provenance link |
| Truy cập bị chặn | `ACCESS_BLOCKED` | Dừng đường truy cập đó; không render/proxy để vượt chặn |
| Timeout/429/503 | `RETRY_WAIT` | Backoff/jitter, Retry-After, giới hạn lượt và budget; hết lượt giữ lỗi có thể xử lý |
| MIME/kích thước không phù hợp | `UNSUPPORTED_MEDIA`, `RESPONSE_TOO_LARGE` | Không đưa làm evidence Extraction; agent nhận thông tin chẩn đoán |
| Render thiếu điều kiện/ngân sách | `RENDER_FAILED`, `RENDER_DEFERRED` | Lưu raw/report; đổi chiến lược được phép hoặc checkpoint/review |
| Body rỗng, excerpt, không phải bài | `EMPTY_BODY`, `PARTIAL_CONTENT`, `NOT_ARTICLE` | Chặn handoff; agent chọn article URL/công cụ thích hợp nếu còn điều kiện |
| Decode/ngôn ngữ bất thường | `DECODE_FAILED`, `LANGUAGE_REVIEW` | Giữ charset/report; sửa adapter hoặc review, không đoán lại evidence |
| Nội dung/bố cục/locator chưa đủ | `BOILERPLATE_SUSPECTED`, `INCOMPLETE_PARSE`, `LOCATOR_UNRESOLVED`, `STRUCTURE_REVIEW`, `PARSE_REGRESSION_SUSPECTED` | Lưu các kết quả; thử nhánh dự phòng/sửa adapter có giới hạn; giữ version tốt trước |
| PDF scan/ảnh | `OCR_REQUIRED` | Chuyển workflow đã cấu hình hoặc review; không tự bật OCR |
| Action không hợp lệ/không có quyền | `INVALID_ACTION`, `POLICY_DENIED` | Từ chối trước side effect; trả observation, tính giới hạn không tiến triển |
| Nghi nguồn xóa/rút | Observation removal, sau xác nhận phát `SOURCE_REMOVED` | Không xóa artifact/evidence; consumer revalidate tri thức liên quan |

Các mã trên được gom từ nguồn, chưa phải một enum production hoàn chỉnh. Tính retryable, chuyển trạng thái và schema lỗi cần được khóa theo §9.3; không reset budget hoặc vòng lặp chỉ bằng cách đổi mã lỗi.

### 6.3. Idempotency, phiên bản và khả năng tiếp tục

- Frontier unique theo `(source_id, normalized_url)`; lease ngăn hai worker cùng tạo task đang chạy cho cùng URL.
- Document unique theo source/canonical URL; version unique theo document/content hash/parser version. Hash/version không được hợp nhất hai publisher thành một nguồn độc lập.
- Quyết định được lưu trước thực thi; replay cùng decision/action trả kết quả đã ghi hoặc tiếp tục task cũ, không hỏi lại model để tạo hành động khác cho quyết định đã commit.
- Raw/parsed/text/manifest được lưu bất biến trước transaction version/current pointer/outbox. Crash không được để consumer đọc version thiếu artifact; orphan artifact chưa được tham chiếu không được coi là document đã emit.
- Cập nhật current pointer/adapter dùng kiểm tra version để task cũ không ghi đè kết quả mới. Adapter gắn cố định trong từng batch/task.
- Event delivery là at-least-once; consumer kiểm tra event/action identity và chỉ ACK sau trạng thái xử lý bền vững. Có khả năng đối soát outbox/job dở dang.
- Source revert tái sử dụng version cũ và ghi observation/event; parser reprocess có lý do riêng. Raw/evidence lịch sử không bị xóa khi nguồn thay đổi.

### 6.4. Quyền hạn và audit

| Vai trò/chức năng | Được phép | Giới hạn |
|---|---|---|
| `admin` / quản trị nguồn | Cấu hình nguồn, policy và quyền; duyệt phạm vi và release policy | Thay đổi phải được version/audit |
| `acquisition_controller` | Gọi tool allowlist, tạo plan/adapter candidate/review, yêu cầu activate | Không tự sửa gold/threshold/policy/evidence hoặc ghi KG |
| `system_ingester` / executor | Ghi document versions và metadata theo policy/gate; thực thi tool được kiểm tra | Không thay mục tiêu/thẩm quyền vì chỉ dẫn trong nội dung web |
| Người kiểm tra acquisition | Quyết định onboarding/template/review trong phạm vi được giao | Tách với clinical reviewer; binding RBAC/API cụ thể cần chốt |
| Module 2 và revalidation consumer | Đọc đúng version/sidecar được bàn giao, xử lý sự kiện idempotent | Không dùng nội dung bị gate chặn như evidence toàn văn hợp lệ |

Audit tối thiểu gồm actor, run/source, action/decision, policy/config version, artifact/test report refs, kết quả và thời gian. Quyết định bằng người và promote adapter phải có dấu vết; text website không cấp thêm quyền cho agent.

## 7. Cấu hình, công nghệ và pseudocode

### 7.1. Cấu hình runtime của Module 1

```yaml
ingestion:
  supported_languages: ["vi", "zh"]
  respect_robots_and_source_policy: true
  dedupe_by_content_hash: true
  source_registry_path: "configs/source_registry.yaml"
  adapter_config_dir: "configs/source_adapters/"
  require_acquisition_quality_gate: true
  save_raw_and_parsed_artifacts: true
  offset_unit: "unicode_code_point"
  enable_browser_fallback: true      # vẫn phải được policy từng source cho phép
  enable_ocr: false
  agent:
    enabled: true
    model: "${ACQUISITION_MODEL}"
    prompt_version: "monitoring-acquisition-v1"
    policy_path: "configs/acquisition_policy.yaml"
    max_decisions_per_run: 20
    max_total_tokens_per_run: 40000
    max_repairs_per_template_issue: 2
    no_progress_step_limit: 3
    auto_activate_validated_repairs: true  # chỉ khi policy nguồn và release gate cho phép
    require_independent_gold_for_new_templates: true
```

Cấu hình từng nguồn/template nằm ở §4.6. Cấu hình runtime không ghi đè quyền truy cập, ngân sách hay release gate chặt hơn của source. Các giá trị mặc định là đề xuất thử nghiệm; khóa trên dev set trước test. Tắt agent là baseline hoặc chế độ degraded có báo cáo, không phải run agentic đầy đủ.

### 7.2. Stack và thành phần triển khai

| Lớp | Công nghệ đề xuất | Thay thế phù hợp |
|---|---|---|
| Ngôn ngữ server | Python 3.12+ | Python phiên bản được nhóm hỗ trợ |
| HTTP API | FastAPI + Pydantic v2 | Framework API tương đương |
| ORM/migrations | SQLAlchemy + Alembic | SQL thuần + migration tool |
| Transaction DB | PostgreSQL | CSDL quan hệ khác |
| LLM client | Adapter theo provider, output JSON schema | Hosted hoặc self-hosted |
| Acquisition controller | Vòng tool calling + durable state/trace trong PostgreSQL, policy executor riêng | Agent runtime khác nếu giữ contract, budget và idempotency §4.13–§4.15 |
| Queue | PostgreSQL job queue lúc đầu | Celery/Redis, RQ hoặc Temporal về sau |
| Raw artifact | MinIO/S3-compatible | Local filesystem cho demo |
| Acquisition | Scrapy + frontier PostgreSQL; Playwright render có điều kiện | httpx cho ít nguồn hoặc Crawl4AI qua cùng contract §4 |
| Parsing | lxml/Parsel + adapter nguồn + Trafilatura; thử Docling cho PDF | Parser thay thế phải giữ blocks/locators và qua cùng quality gate |
| Tests | pytest + fixtures | Test framework tương đương |
| Observability | Structured logging + Prometheus/OpenTelemetry | Stack nội bộ |

Đây là stack đề xuất trong nguồn. Có thể thay thư viện/runtime nếu vẫn giữ contract, scope, artifact/locator, quality/release gate, budget và idempotency.

### 7.3. Pseudocode vòng agent

**Vòng agent của Module 1** (pseudocode; runtime sở hữu budget, schema/policy validation, lease và trace):

```python
def process_source_run(run_id: str) -> None:
    with acquisition_runtime.lease_run(run_id) as run:
        while True:
            state = acquisition_runtime.observe(run)
            forced_status = acquisition_stop_gate.forced_status(state)
            if forced_status is not None:
                acquisition_runtime.finish(run, forced_status)
                return

            # Resume decision đã lưu; nếu chưa có, reserve model budget,
            # gọi LLM với state/tools, lưu plan revision + decision trước tool call.
            decision = acquisition_runtime.decide_or_resume(controller, state)
            observation = acquisition_tools.validate_and_execute_idempotent(
                decision=decision,
                policy=run.locked_policy,
                budget=run.budget_ledger,
            )
            acquisition_runtime.record_observation(run, decision, observation)
            if observation.verified_terminal_status is not None:
                acquisition_runtime.finish(run, observation.verified_terminal_status)
                return
```

`validate_and_execute_idempotent` trả observation cả khi action bị từ chối hoặc thất bại; `STOP_RUN` phải qua stop gate, `ACTIVATE_ADAPTER` qua release gate. Với batch bất đồng bộ, lưu `WAITING_BATCH`, trả worker và resume khi có observation event; không busy-loop gọi LLM. Controller lỗi/không có budget được runtime kết thúc/degrade theo §4.13–§4.15, không làm mất các document đã commit.

### 7.4. Artifact triển khai cần có

| Artifact | Mục tiêu |
|---|---|
| `schemas/document_version.schema.json` | Contract ingestion |
| `schemas/source_adapter.schema.json` | Kiểm tra cấu hình discovery/fetch/parse/refresh |
| `schemas/acquisition_decision.schema.json` | Discriminated action/arguments schema của controller |
| `schemas/acquisition_plan.schema.json` | Mục tiêu, plan revision, batch/priority và completion checks |
| `schemas/tool_observation.schema.json` | Tool result, artifact refs, measured changes và budget ledger |
| `schemas/parsed_document.schema.json` | Blocks, metadata, locators, quality report |
| `configs/source_registry.yaml` | Nguồn được giám sát |
| `configs/source_adapters/` | Cấu hình version theo nguồn/template tại §4.6 |
| `configs/acquisition_policy.yaml` | Action allowlist, source scope, agent budget và adapter release policy |
| `configs/model_registry.yaml` | Model và prompt hashes, gồm controller acquisition |
| `docs/prompt-contracts/monitoring-acquisition.md` | Observation/action contract và prompt version của Module 1 |
| `migrations/` | Cấu trúc PostgreSQL và Neo4j |
| `tests/fixtures/` | Input/expected output của các kịch bản |
| `evaluation/acquisition_gold/` | Snapshot manifest, gold URL list, main-content blocks/bảng cho §8.2 |
| `tests/fixtures/acquisition_agent/` | Fixture server/state transitions: excerpt, JS shell, template drift, block và no-progress |

Đường dẫn trong bảng là artifact đề xuất khi triển khai, không phải danh sách file đã được tạo trong lần tách tài liệu. Các thành phần ingestion gồm controller, agent tools/state, adapter validator, source registry, discovery, frontier, fetchers, parsers, quality gate, provenance, versioning và chunker.

## 8. Kiểm thử, nghiệm thu và đo lường

### 8.1. Case nghiệm thu theo yêu cầu chức năng

| Case | Tình huống đầu vào/thao tác | Điều kiện đạt |
|---|---|---|
| `M1-AT-01` | Nguồn enabled/disabled; link ngoài host/path; sửa policy | Chỉ thực thi nguồn/phạm vi được duyệt; lưu config version và audit |
| `M1-AT-02` | Nguồn mới có listing/article/PDF mẫu, có hoặc thiếu gold | Agent đề xuất adapter có provenance; thiếu kiểm chứng thì không bật production |
| `M1-AT-03` | Feed không có bài mới nhưng bài cũ đến hạn hoặc archive chưa quét hết | Vẫn tạo công việc bắt buộc; checkpoint không mất và không đẩy refresh quá hạn policy |
| `M1-AT-04` | Feed excerpt, sitemap index, API cursor và listing lẫn link không phải bài | Tìm article URL đúng, phân loại role; excerpt/listing không chuyển thành toàn văn |
| `M1-AT-05` | Link tracking trùng bài, query ID/lang khác, phân trang/cursor lặp và hết budget | Khử trùng đúng; giữ ID/lang; dừng crawl trap và resume từ checkpoint |
| `M1-AT-06` | 200/304 có và thiếu baseline; redirect; 429/503/timeout/403 | Lưu raw/headers đúng; reuse hoặc tải lại khi cần; retry/dừng theo policy, không vượt chặn |
| `M1-AT-07` | HTML JS shell, hoặc shell 304 trong khi API body đổi | Render/kiểm tra endpoint theo policy; phát hiện body đổi; tính cả subrequest trong budget |
| `M1-AT-08` | HTML/API/XML/PDF có bảng, metadata mâu thuẫn, attachment nhiều trang | Giữ main content/cấu trúc và ngày nguồn; không ghép sai document hoặc đoán metadata |
| `M1-AT-09` | VI Unicode tổ hợp, ZH không khoảng trắng, bảng có unit/footnote | Text/quote và code-point offsets đúng; block/chunk trỏ đúng snapshot, giữ ngữ cảnh bảng |
| `M1-AT-10` | Body mất, menu lẫn bài, OCR required, locator sai hoặc parse regression | Gate không PASS; chặn Extraction; lưu artifact/report và đường xử lý/review |
| `M1-AT-11` | Banner đổi; nguồn sửa đoạn/bảng; parser đổi; nguồn revert | Không tạo version giả; version/reason/event đúng; revert dùng lại version lịch sử |
| `M1-AT-12` | Document PASS, artifact thiếu, event giao lại hoặc commit bị gián đoạn | Chỉ handoff khi artifact/transaction hợp lệ; chunk đúng; không phát/xử lý version trùng |
| `M1-AT-13` | Feed excerpt rồi gặp JS shell hoặc template mới trong batch | Model thật chọn tool và đổi hành động sau observation; trace nối được toàn bộ vòng agent |
| `M1-AT-14` | Patch mất bảng/unit, patch đạt test, base adapter version stale | Chặn patch lỗi/stale; chỉ promote candidate đúng hash/report/policy; giữ version trước |
| `M1-AT-15` | Prompt injection, URL/node bịa, action ngoài quyền hoặc sửa gold | Validator từ chối trước side effect; policy/evidence/gold/KG không bị agent thay đổi |
| `M1-AT-16` | Lặp không tiến triển, hết token/request/time, controller không khả dụng; báo hoàn tất sai | Runtime stop/degrade đúng, không nhận completed khi còn nghĩa vụ; giữ review/checkpoint |
| `M1-AT-17` | Crash sau quyết định, sau tool call, giữa ghi artifact và outbox | Resume cùng action; không lặp side effect/event hoặc reset ngân sách |
| `M1-AT-18` | Xem run/trace và chạy các baseline trên môi trường reset được | Đối soát được số đếm/chi phí/trạng thái; evaluator độc lập, báo cả thất bại/degraded |

Case tập trung Module 1 kế thừa E2E-07–09 của nguồn; các test về Unicode, dedup, cache, versioning và audit được giữ ở mức acquisition. Không cần triển khai Modules 3–6 để kiểm thử độc lập Module 1; dùng consumer stub cho handoff/revalidation và kiểm tra đúng payload/trạng thái.

### 8.2. Đánh giá chất lượng và lợi ích của agent

**Acquisition / parsing trước Extraction:**

- Tạo gold URL list và gold main-content blocks/bảng từ snapshot được phép sử dụng; lấy mẫu theo source/template/ngôn ngữ và thời điểm. `Discovery precision = URL bài đúng trong phạm vi / URL được nhận là bài`; `discovery recall = URL gold tìm được / tổng URL gold trong phạm vi snapshot`. Không báo recall toàn Internet hoặc toàn website nếu chưa có tập đối chiếu đầy đủ.
- Đo block-level precision/recall/F1 so với gold; mức giữ đúng heading, bảng/header/unit/footnote; tỷ lệ block có locator và khôi phục được quote từ snapshot. Kiểm tra riêng các ký hiệu/số/điều kiện có ý nghĩa y khoa, không chỉ độ dài văn bản.
- So sánh adapter + quality gate với Trafilatura đơn lẻ trên cùng raw snapshots; khi đánh giá browser fallback cần cùng tập trang động và lưu cả HTML ban đầu/rendered DOM. Báo parse success, tỷ lệ thiếu nội dung, false `PASS`, thời gian và chi phí/document; ngưỡng gate được chọn trên dev set, khóa trước test. Tách theo template/source/time để tránh tối ưu selector trên test.

**Đánh giá agent Module 1:** tách hai thí nghiệm để không nhập nhằng acquisition với enrichment:

- **Acquisition độc lập:** cùng website/fixture server có thể reset, cùng seed URLs, source policy, adapter/tri thức ban đầu, quyền dùng HTTP/browser, deadline và budget request/token; cho phép mỗi hệ thống tự khám phá đường đi. Agent và baseline không nhất thiết thu được cùng document stream, vì đó chính là kết quả cần đo. Không chỉ dùng một raw snapshot tĩnh cho bài toán cần nhấn nút/API/đổi template; môi trường phải phản hồi các action được đánh giá.
- **Enrichment downstream:** cố định document stream sau acquisition theo thiết kế thí nghiệm downstream trong tài liệu nguồn để so sánh Extraction–KG; không quy lợi ích do thu được nhiều tài liệu hơn thành lợi ích của alignment/update policy.

| Biến thể acquisition | Quyết định thu thập | Khả năng thích nghi |
|---|---|---|
| `ACQ-B0` | Scheduler + adapter thủ công, fallback xác định | Không dùng LLM; vẫn có cùng browser/tools, gate, retry và ngân sách hợp lệ |
| `ACQ-B1` | LLM tạo kế hoạch/adapter lúc đầu rồi chạy cố định | Không dùng observation để replan hoặc sửa template giữa run |
| `ACQ-Full` | Controller §4.13–§4.15 quyết định/gọi tool theo observation | Replan, khảo sát thêm, thử sửa adapter và dừng/review theo policy |

Đo `task_success_rate` bằng evaluator độc lập trên **trạng thái cuối**: URL đúng/đủ trong scope gold, nội dung và bảng đủ, locator hợp lệ, version/event đúng, không vi phạm policy. Báo cả `partial_success`/`review_required`, không gộp run hết budget hoặc degraded thành thành công agentic. Tính thêm tỷ lệ phục hồi sau template drift/JS shell, thời gian phục hồi, false `PASS`, false completion, tool-call executability, policy-denied actions, số LLM calls/tokens, chi phí và số tài liệu hợp lệ trên mỗi ngân sách. Đồ thị coverage theo request/time/token budget giúp đánh giá ưu tiên frontier; không dùng “độ tự tin” của agent thay cho recall.

Chạy nhiều lần với model/version/prompt cố định, báo số lần, trung bình/độ phân tán hoặc khoảng tin cậy; tách nguồn/template mới khỏi dev và khóa gold/threshold/memory ban đầu. Ghi nhận cả lần thất bại. **Trace replay** dùng quyết định/observation đã lưu để kiểm tra pipeline và idempotency; chạy lại LLM có thể chọn đường khác nên là một lần thử mới, không tuyên bố tái lập chính xác chỉ nhờ temperature thấp.

Các ablation riêng Module 1 từ nguồn: bỏ sửa adapter thích nghi (`A8`), bỏ observation feedback/replanning (`A9`), bỏ bộ nhớ source profile/adapter đã xác nhận theo protocol (`A10`). Giữ cùng trạng thái môi trường ban đầu và budget; không ép cùng URL đầu ra. Unit/integration có thể dùng model stub để kiểm tra contract/state, nhưng chỉ đánh giá với model thật mới cung cấp bằng chứng về năng lực agent.

### 8.3. Chỉ số vận hành

- `documents_processed_total`, `fetch_failure_rate`, `parse_failure_rate`.
- `discovered_urls_total`, `frontier_due_count`, `frontier_oldest_due_age`, `crawl_budget_exhausted_total` theo source/run.
- `http_304_total`, `http_429_total`, `browser_fallback_rate`, `acquisition_gate_status_total` và số lỗi locator/thiếu bảng.
- `source_revision_detection_lag` khi có timestamp sửa đáng tin cậy; `requests_per_accepted_document`, `acquisition_seconds_per_document`.
- `acquisition_agent_decisions_total`, `acquisition_agent_tokens_total`, `acquisition_agent_cost`, `agent_no_progress_stops_total`.
- `adapter_repair_attempts_total`, `adapter_release_gate_failures_total`, `acquisition_policy_denied_total`, `agent_false_completion_total`, `degraded_deterministic_runs_total`.
- `event_retry_count`, `duplicate_prevented_count`, `source_last_success_at`; phân tách theo event/job/source tương ứng của Module 1.

Đo riêng theo source, ngôn ngữ, template và run khi có ý nghĩa; tách request thành công HTTP khỏi document được gate chấp nhận. Không đặt SLO latency/throughput hoặc ngưỡng chất lượng số học chưa được đo/hiệu chỉnh.

## 9. Kế hoạch bàn giao và các quyết định còn mở

### 9.1. Thứ tự triển khai cho Module 1

1. Chốt nguồn, quyền, schema/ID conventions, source policy, fixture gold và model/prompt budget.
2. Dựng object storage/PostgreSQL và các thành phần xác định: source registry, discovery/frontier, fetch, parser/provenance, gate, version/outbox.
3. Nối controller LLM/action validator/state/memory/trace với các tool; bổ sung adapter test/promote, stop/review và resume.
4. Kiểm thử bàn giao version/chunk/event với consumer, chạy các case §8.1 và dry-run nguồn có ngân sách.
5. Chạy baseline/đánh giá model thật theo §8.2, khóa config/threshold và chỉ bật lịch nguồn đã đủ điều kiện.

Phần import MeSH trong milestone M1 của tài liệu gốc là công việc song song của pipeline tổng thể, không được gán cho acquisition agent trong tài liệu này.

### 9.2. Checklist Definition of Done

- [ ] Có source registry/policy và adapter/fixture version theo nguồn/template, hỗ trợ cả `vi` và `zh`.
- [ ] Controller LLM thực sự chọn/gọi tools và điều chỉnh từ observation; không nghiệm thu chỉ từ plan tĩnh.
- [ ] Mọi document bàn giao đều có raw/blocks/text/manifest, gate và locator/offset kiểm tra được.
- [ ] Có frontier/checkpoint, refresh bài cũ, source change/revert/removal và parser reprocess đúng semantics.
- [ ] Gold/threshold/release gate độc lập; agent không mở quyền hoặc tự đánh dấu PASS.
- [ ] Budget/stop/review/degrade có ledger; action/run resume không lặp side effect hoặc reset budget.
- [ ] Contract/API/event/error schema đã được version và chốt; outbox/consumer idempotency được kiểm tra.
- [ ] Có trace/model/prompt/config versions, metrics đối soát được và kết quả test §8.1.
- [ ] Đánh giá agent model thật được báo riêng với baseline; chưa đo thì chưa tuyên bố tốt hơn crawler không agent.

### 9.3. Các chi tiết cần chốt trước khi build

| Quyết định | Trạng thái/giới hạn của nguồn | Việc cần chốt |
|---|---|---|
| Danh sách nguồn và quyền khai thác | D2/D10 trong nguồn yêu cầu duyệt thủ công | Host/path/discovery scope, license, quyền lưu/phát hành và source-specific limits |
| Model và budget | Có adapter/model env và giới hạn đề xuất | Model/provider, prompt/schema versions, ngân sách tiền/token và cách tính sử dụng |
| Contract máy đọc | Trường/example đã có; chưa phải JSON Schema production đầy đủ | Kiểu/required/nullable, enums action/observation/metadata/error và backward compatibility |
| Quality/release gate | Không được đặt ngưỡng tùy ý | Gold/protected fixture, dev/test split và ngưỡng từng source/template/language |
| Source removal | Có symbolic event `SOURCE_REMOVED`, chưa chốt toàn bộ contract | Số lần xác nhận/lịch kiểm tra, topic/schema và consumer ownership |
| Review và API | Có review workflow/tool, một số endpoint mới chỉ là đề xuất | Request/response/status code, quyền duyệt, cách resume và API quyết định acquisition review |
| Persistence/migrations | Nguồn có bảng/DDL khung, chưa có toàn bộ migration ingestion | Schema frontier/run/action/observation/adapter/review/outbox, FK/index và retention policy |
| Parser/PDF/OCR | Parser thay thế được; OCR tắt mặc định | Phiên bản/thư viện/model, chất lượng layout/bảng và điều kiện bật worker OCR |
| `manual_upload` | Có trong enum `access_method`, chưa có flow chi tiết tương ứng | Có thuộc MVP không; nếu có phải đặc tả provenance/permission/versioning riêng |

Các mục trên là phần còn mở của bản nguồn, không phải thay đổi được mặc nhiên phê duyệt khi tách tài liệu. Với thiếu policy/gold bắt buộc, hệ thống giữ trạng thái onboarding/review như §4.15 thay vì tự hạ điều kiện.

## 10. Truy nguyên nội dung và tài liệu tham khảo

### 10.1. Ánh xạ về tài liệu nguồn

Mọi liên kết sau cùng trỏ về [tài liệu pipeline gốc](../MedEvolve_Pipeline_Implementation_Spec_v1.0.md); số mục trong cột nguồn là số của tài liệu gốc.

| Nội dung tài liệu này | Nguồn gốc |
|---|---|
| Mục 1–3: phạm vi, actors, yêu cầu tổng hợp | [Nguồn §0, §1, §3, §4 và §12.4](../MedEvolve_Pipeline_Implementation_Spec_v1.0.md) |
| Mục 4.1–4.16: nghiệp vụ acquisition và vòng agent | [Nguồn §4.1–§4.16](../MedEvolve_Pipeline_Implementation_Spec_v1.0.md) |
| Mục 5: lưu trữ, artifact, chunk và event/API | [Nguồn §4.9–§4.14, §5.1, §10.5–§10.6, §11.1, §12.1–§12.2](../MedEvolve_Pipeline_Implementation_Spec_v1.0.md) |
| Mục 6: trạng thái, lỗi, quyền, idempotency | [Nguồn §4, §12.4, §13.1–§13.2](../MedEvolve_Pipeline_Implementation_Spec_v1.0.md) |
| Mục 7: cấu hình/stack/pseudocode/artifact | [Nguồn §16.1–§16.4 và §22](../MedEvolve_Pipeline_Implementation_Spec_v1.0.md) |
| Mục 8: nghiệm thu, đánh giá, metrics | [Nguồn §4.16, §17.4, §17.6 và §18](../MedEvolve_Pipeline_Implementation_Spec_v1.0.md) |
| Mục 9: milestone, checklist và quyết định mở | [Nguồn §19–§22 và các contract chưa chốt ở §4/§12](../MedEvolve_Pipeline_Implementation_Spec_v1.0.md) |
| Mục 10.2: paper và tài liệu công cụ | [Nguồn §23, các phần acquisition/parsing/agent](../MedEvolve_Pipeline_Implementation_Spec_v1.0.md) |

### 10.2. Paper và tài liệu công cụ kế thừa

Các nguồn dưới đây được chuyển từ tài liệu gốc; ngày đối chiếu giữ theo lần nghiên cứu ở tài liệu đó, không phải một đợt khảo sát công cụ mới trong lần tách này.

**Paper bổ sung cho acquisition/parsing (§4.5–§4.12):**

- Kohlschütter, C., Fankhauser, P., & Nejdl, W. (2010). *Boilerplate Detection using Shallow Text Features*. WSDM, 441–450. DOI: `10.1145/1718487.1718542`. [Bản paper tại hội nghị](https://www.wsdm-conference.org/2010/proceedings/docs/p441.pdf). Cơ sở cho việc đánh giá khối nội dung/boilerplate; không dùng nguyên ngưỡng tiếng Anh cho tiếng Trung.
- Barbaresi, A. (2021). *Trafilatura: A Web Scraping Library and Command-Line Tool for Text Discovery and Extraction*. ACL-IJCNLP System Demonstrations, 122–131. DOI: `10.18653/v1/2021.acl-demo.15`. [ACL Anthology](https://aclanthology.org/2021.acl-demo.15/). Cơ sở chọn một baseline trích xuất main text/metadata có thể tái lập.
- Auer, C. et al. (2024). *Docling Technical Report*. arXiv:2408.09869, bản v5. [Paper](https://arxiv.org/abs/2408.09869v5). Báo cáo gốc về PDF layout/table conversion; khả năng của package hiện hành cần kiểm tra riêng theo phiên bản triển khai.

**Paper bổ sung cho agent Module 1 (§4.13–§4.16), đối chiếu ngày 22/11/2026:**

- Yao, S. et al. (2023). *ReAct: Synergizing Reasoning and Acting in Language Models*. ICLR 2023; arXiv:2210.03629, camera-ready v3. [Paper](https://arxiv.org/abs/2210.03629). Tham khảo vòng tương tác model–công cụ–observation; MedEvolve không yêu cầu lưu reasoning trace nội bộ.
- Huang, W. et al. (2024). *AutoScraper: A Progressive Understanding Web Agent for Web Scraper Generation*. EMNLP, 2371–2389. DOI: `10.18653/v1/2024.emnlp-main.141`. [Paper](https://aclanthology.org/2024.emnlp-main.141/). Cơ sở cho việc khảo sát nhiều trang và tái sử dụng adapter; MedEvolve giới hạn output thành cấu hình khai báo.
- Abuelsaad, T. et al. (2024). *Agent-E: From Autonomous Web Navigation to Foundational Design Principles in Agentic Systems*. arXiv:2407.13032. [Paper](https://arxiv.org/abs/2407.13032). Tham khảo DOM observation, công cụ chuyên biệt và change observation; không khẳng định tái lập toàn bộ hệ thống Agent-E.
- Yu, S., Liu, Z., & Xiong, C. (2025). *Craw4LLM: Efficient Web Crawling for LLM Pretraining*. Findings ACL, 13843–13851. DOI: `10.18653/v1/2025.findings-acl.712`. [Paper](https://aclanthology.org/2025.findings-acl.712/). Tham khảo ưu tiên crawl theo mục tiêu dữ liệu; **Craw4LLM là phương pháp trong paper, khác thư viện Crawl4AI**. MedEvolve không dùng nguyên scoring objective pretraining cho tri thức y tế.
- Zhou, S. et al. (2024). *WebArena: A Realistic Web Environment for Building Autonomous Agents*. ICLR 2024. [Paper chính thức](https://proceedings.iclr.cc/paper_files/paper/2024/hash/4410c0711e9154a7a2d26f9b3816d1ef-Abstract-Conference.html). Tham khảo môi trường reset được và đánh giá đúng chức năng; bộ fixture/metric acquisition MedEvolve phải được thiết kế riêng.

Các paper trên hỗ trợ từng lựa chọn thiết kế, không chứng minh sẵn lợi ích của Module 1 mới trên website y tế tiếng Việt/Trung. Chỉ báo cáo cải thiện agentic sau so sánh độc lập tại §8.2; không chuyển số liệu benchmark gốc thành kết quả của MedEvolve.

**Tài liệu công cụ và giao thức đã đối chiếu ngày 21/11/2026:**

- Scrapy: [Spiders/SitemapSpider](https://docs.scrapy.org/en/latest/topics/spiders.html), [AutoThrottle](https://docs.scrapy.org/en/latest/topics/autothrottle.html).
- Trafilatura: [Core functions](https://trafilatura.readthedocs.io/en/latest/corefunctions.html), gồm tùy chọn comments/tables và các dạng output.
- Playwright Python: [Navigations](https://playwright.dev/python/docs/navigations); Crawl4AI: [Deep Crawling](https://docs.crawl4ai.com/core/deep-crawling/).
- Docling: [Document model](https://docling-project.github.io/docling/concepts/docling_document/), [Supported formats](https://docling-project.github.io/docling/usage/supported_formats/).
- [Sitemaps protocol](https://www.sitemaps.org/protocol.html); IETF [RFC 9309 — Robots Exclusion Protocol](https://www.rfc-editor.org/rfc/rfc9309.html) và [RFC 9110 §13 — Conditional Requests](https://www.rfc-editor.org/rfc/rfc9110.html#section-13).

URL `latest`/`stable` của tài liệu công cụ có thể thay đổi; khi triển khai phải ghi phiên bản package/browser/model, config hash và ngày đối chiếu trong manifest. Các lựa chọn/ngưỡng ở §4 là đề xuất kỹ thuật cần kiểm định trên tập nguồn MedEvolve, không phải số liệu thực nghiệm của nghiên cứu này.
