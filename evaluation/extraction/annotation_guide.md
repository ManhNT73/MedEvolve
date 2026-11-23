# Annotation guide — extraction pilot v1

Đây là guide khởi tạo cho fixtures/pilot, chưa phải gold được chuyên gia nghiệm thu.
Nguồn tổng hợp dùng tên giả; không coi các câu này là kết luận hay khuyến cáo y khoa.

1. Ghim document version, raw/normalized/blocks/manifest hashes trước gán nhãn.
   Dùng offset Unicode code point zero-based `[start,end)` trong normalized document;
   không sửa NFC, dấu, script, đơn vị hoặc quote. Python `text[start:end]` phải khớp.
2. Mỗi occurrence là một mention riêng. Giữ nested spans có nghĩa độc lập và
   chữ viết tắt/antecedent chỉ khi có bằng chứng. `OTHER_MEDICAL` đi review.
3. Dùng entity/relation/qualifier registries trong `configs/extraction/`. Chốt
   chủ thể/đối tượng và chiều; cùng xuất hiện không tự tạo ASSOCIATION.
4. Description EXTRACTIVE giữ nguyên câu và đúng chủ thể. Không thêm tri thức,
   MeSH ID, tên dịch hoặc official scope note.
5. Claim phải giữ polarity, modality, statement kind và attribution. “Chưa đủ
   bằng chứng” không thành chống chỉ định; “có thể” không thành ASSERTED.
6. Qualifiers chỉ lấy từ nguồn: population, age/range, dose/unit, time… Giữ
   `<` khác `≤`; không tính liều/đổi đơn vị. MVP dùng RAW_ONLY và evidence riêng.
7. Evidence links chỉ rõ field/role/stance. Header/caption/footnote phải được đọc
   và map trước khi dùng làm điều kiện; không ghép subject và value khác row.
8. Thiếu context/antecedent hoặc không rõ phủ định: ghi uncertainty và review.
   EMPTY_VALID khác refusal/truncation/failed. Mention-only không phải empty.
9. Lưu mọi sửa nhãn với annotator/revision/reason. Examples và dev fixtures được
   tách khỏi test; các versions/near-duplicates ở cùng split.

Pilot đầu gồm hai snapshots VI M1 có sẵn và hai tài liệu ZH tổng hợp có kỳ vọng
do người viết fixtures cung cấp. Chưa dùng tập nhỏ này để kết luận F1/độ đúng
y khoa hoặc chất lượng trên nguồn ZH thật. Gold chuyên gia 100/600 tài liệu là mốc riêng.
