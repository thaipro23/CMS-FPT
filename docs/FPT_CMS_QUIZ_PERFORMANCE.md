# Studio với bộ đề lớn

Connector 0.1.20 phục vụ Dash-CMS khi tạo Quiz, Final và đưa bộ đề lên Library V2.

## Luồng xử lý

- Tham số `quiz_outline=1` giới hạn đọc cây Studio ở Course và các mục cấp đầu. Các yêu cầu đồng bộ nội dung thông thường giữ nguyên.
- Sau khi chuẩn bị Library, trả `release_verify_batch_v1` nếu core hỗ trợ. Endpoint xác minh nhận thêm `problem_ids` gồm 1 đến 25 mã chuẩn cùng Library. Chỉ xác nhận câu đã xuất bản và không còn thay đổi nháp. Quyền của endpoint giữ nguyên.
- Khi Dash yêu cầu `release_create_only`, kiểm tra Library hiện hữu và dừng nếu mã đã tồn tại. Không ghi đè OLX hoặc ảnh khi có xung đột. Kiểm tra nhãn trực tiếp trên câu, chỉ tra cứu thêm toàn bộ Library nếu cần. Luồng nhập thường và sửa thủ công vẫn như cũ.
- Lập bảng tra cứu câu hiện có một lần cho mỗi ItemBank. Kiểm tra lại mã, cha và upstream khi dùng lại. Ghi tuần tự theo nhóm 5 bằng `bulk_operations` của Studio nếu có. Đọc lại sau khi kết thúc nhóm, giữ kiểm tra tài nguyên tĩnh, số câu và hoàn tác khi có lỗi.

## Kiểm thử và vận hành

Chạy `python -m pytest -q openedx_connector_plugin/tests`. Các ca dùng kho giả lập, gồm Course có 2.400 mục con và ItemBank 100 câu với 0, 50 hoặc 100 câu đã có. Cần kiểm tra bản build Studio trên môi trường thử để đo thời gian thật và quan sát tính nhất quán khi ghi.

1. Build image Open edX với connector từ kho này. Đợi toàn bộ pod CMS dùng bản mới trước khi cập nhật Dash. Không đổi schema hay dung lượng ổ đĩa.
2. Thử bộ có ảnh, bộ có câu đã xác minh, bộ có thay đổi nháp và bộ bị ngắt giữa chừng. Đối chiếu mã, ảnh và số câu với Library. Tạo 12 Quiz từ 1.200 câu, sau đó tạo Final từ cùng nguồn. Kiểm tra số câu rút, timer, quyền truy cập và thời gian từng lệnh ghi.
3. Có thể tắt xác minh nhóm bằng `AI_CONNECTOR_RELEASE_BATCH_VERIFY=false` và tắt gom ghi bằng `AI_CONNECTOR_QUIZ_BULK=false`. Áp dụng đồng nhất trên các pod CMS. Đợi các job kết thúc trước khi quay về image cũ, tránh phối hợp hai phiên bản trong một lần ghi.
