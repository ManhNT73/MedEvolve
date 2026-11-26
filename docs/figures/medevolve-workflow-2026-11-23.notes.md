# MedEvolve — Luồng hoạt động

[Hình PNG](medevolve-workflow-2026-11-23.png), đối chiếu workspace ngày 23/11/2026.

Hình được tạo bằng công cụ imagegen tích hợp, sau đó chỉnh các mũi tên bàn giao và phản hồi ở Module 2. Đã kiểm tra trực quan bản cuối và kiểm tra file PNG.

## Cách đọc

- Viền liền: đã có runtime M1–M2. Viền đứt: M3–M6 và ứng dụng vẫn thuộc thiết kế.
- Cam: agent/quyết định ngữ nghĩa; xanh: xử lý xác định; tím: review/phản hồi.
- M1 giám sát, điều phối công cụ và lưu phiên bản tài liệu, chunks, provenance cùng outbox trên SQLite/kho artifact SHA-256.
- M2 trích xuất, grounding, kiểm semantic/assertion và coverage. Kết quả bất biến chỉ được phát khi đủ điều kiện; trường hợp chưa đạt có context/repair/split hữu hạn hoặc review.
- M3 đối sánh mở với MeSH/KG hiện tại; không ép mọi mention thành exact match. M4 đề xuất, M5 kiểm chứng, M6 áp dụng thay đổi được duyệt lên lớp mở rộng và lưu lịch sử.
- MeSH được tham chiếu theo snapshot; luồng enrichment không ghi đè backbone chính thức. Review trích xuất và review đề xuất KG là hai bước riêng.

## Giới hạn hiện trạng

M1 đã có pilot giới hạn; registry đang bật YouMed. M2 có runtime, kiểm thử offline và pilot nhỏ, chưa có gold chuyên gia hay xác nhận chất lượng trên nguồn VI/ZH thật. Không xem việc có runtime là hệ thống đã hoàn thiện. Theo báo cáo hiện tại, các tài liệu VI/ZH thật đã chạy chưa có run extraction hoàn tất; các kết quả hoàn tất thuộc ca tổng hợp. Hình mô tả đường đi được hỗ trợ và kiến trúc dự kiến, không phải kết quả đánh giá chất lượng.

Các chi tiết PostgreSQL/Neo4j trong đặc tả là lựa chọn thiết kế cho giai đoạn sau; không được biểu diễn thành hạ tầng runtime hiện tại trong hình.

## Nguồn đối chiếu

- [Pipeline tổng thể, đặc biệt §3, §6–9, §12–13](../../MedEvolve_Pipeline_Implementation_Spec_v1.0.md).
- [README hiện tại](../../README.md).
- [Đặc tả M1](../Module_1_Monitoring_Acquisition_Functional_Spec_v1.0.md).
- [Hợp đồng M1 → M2](../module2-handoff.md).
- [Đặc tả M2, đặc biệt §4.1](../Module_2_Extraction_Functional_Spec_v1.0.md).
- [Runtime và kết quả pilot M2](../Module_2_Development.md).
- [Runtime extraction](../../medevolve/extraction/runtime.py), [gates](../../medevolve/extraction/gates.py), [intake](../../medevolve/extraction/intake.py), [controller prompt](../../medevolve/extraction/prompts/controller.v2.txt).
- [Source registry](../../configs/source_registry.yaml).

## Prompt đã sử dụng

- [Prompt tạo hình](medevolve-workflow-2026-11-23.prompt.txt).
- [Prompt chỉnh mũi tên](medevolve-workflow-2026-11-23.edit-prompt.txt).

Không thay đổi mã nguồn, cấu hình chạy hoặc dữ liệu pilot.
