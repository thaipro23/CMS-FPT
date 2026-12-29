# Studio với bộ đề lớn

<a id="rerun-timers"></a>
## Studio Re-run và cấu hình từng Unit · 29/12/2026

Unit Reset 0.4.21 xử lý `COURSE_RERUN_COMPLETED` trong CMS worker. Sự kiện chỉ chứa khóa đích. Plugin lấy khóa nguồn từ `CourseRerunState` thành công, đối chiếu mã vertical do split store giữ lại và tìm sequential hiện tại. Không khớp theo tên bài.

- Mỗi Unit còn tồn tại có timer riêng đang bật sẽ giữ thời lượng, thời gian chờ, mốc tính chờ, loại bài và hai cờ tự nộp, khóa khi hết giờ. Giữ nguyên chính sách LMS hiện có, trong đó API luôn trả tự nộp bật. Không tạo mặc định cho bài thiếu timer hoặc timer tắt. Native Timed Exam do Studio quản lý.
- Không ghi đè cấu hình khóa đích kể cả cấu hình đã tắt. Không chép phiên, điểm, câu trả lời, mã instance, mapping hoặc lịch sử Dash. Trên khóa mới Dash chưa quản lý, kiểm tra Studio trước khi tạo thêm để tránh trùng. Nếu thay bài thì xóa đúng bài sao chép trên Studio, nhập Course ID mới và lưu mapping trên Dash. Với bài Dash đã quản lý, dùng Khôi phục từ lịch sử của chính khóa đó.
- Dùng image openedx mới cho CMS và worker, đồng nhất LMS và worker theo quy trình phát hành. Không cần build MFE, migration hoặc tăng tài nguyên. Chỉ áp dụng cho Re-run sau khi triển khai. Kiểm tra log `Quiz timers rerun` và số bài bỏ qua. Lỗi sao chép chỉ tạo tác vụ khôi phục timer sau 30 giây, tối đa ba lượt kể cả hai lần retry. Nếu hết lượt, kiểm tra broker, bảng cấu hình và trạng thái khóa trước khi gọi lại `copy_for_rerun(CourseKey.from_string(course_id))` trong Django shell của CMS với đúng khóa đích. Không cần tạo lại khóa.
- UAT trên khóa thử có Quiz 15 phút, Final 60 phút, một bài không giới hạn và một bài đã xóa. So sánh từng Unit, thử hết giờ và thời điểm làm lại bằng tài khoản thử. Sửa riêng một timer đích, gọi lại hàm khôi phục và kiểm tra giá trị mới được giữ. Xác nhận không có phiên từ khóa gốc. Khi quay lại image cũ, dừng tác vụ khôi phục trước. Các bản ghi đã chép vẫn còn.

## Khi thêm nhóm câu 1/1 bị timeout · 26/12/2026

Một nhóm có thể chứa 100 ứng viên. Trước đây Studio ghi tuần tự từng đợt 5 câu nhưng giữ kết nối HTTP đến khi hoàn tất cả nhóm. Khi Studio trả `quiz_chunks_v1`, mỗi yêu cầu mới chỉ đồng bộ tối đa 5 câu. Dash gửi kế hoạch đầy đủ và vị trí tiếp theo. Mỗi lần ghi tiếp phải thuộc đúng Unit, Problem Bank và danh sách câu con đã xác nhận. Chỉ đợt đầu dọn dữ liệu cũ. Chỉ xác nhận thành công sau khi kiểm tra toàn bộ ứng viên, Library và số câu rút.

- Mỗi lần ghi dùng một mã ngẫu nhiên. Studio lưu kết quả theo dấu vân tay của yêu cầu trong cache Django hiện có trong 180 giây. Cần cache dùng chung để đọc kết quả giữa các pod. Không có migration.
- Nếu timeout hoặc lỗi gateway, Dash chỉ hỏi kết quả tối đa 4 lần. Không gửi lại thao tác ghi. Nếu không xác nhận được, giữ bản nháp và chặn tạo trùng. Kiểm tra Lịch sử Quiz cùng Studio, xác nhận đã ngừng ghi trước khi quyết định khôi phục. Bản sửa không tự xử lý các lần thất bại trước đó.
- Triển khai đồng nhất connector CMS-FPT 0.1.21 trên Studio trước khi cập nhật Dash. Với connector cũ, Dash vẫn gửi cả nhóm. Để tắt cho job mới, đặt `AI_CONNECTOR_QUIZ_CHUNKS=false` trên Studio. Chờ hết job trước khi hạ phiên bản. Tránh trộn các pod khác phiên bản.
- Trên kho mô phỏng, 100 ứng viên rút 10 câu cần 20 lượt ghi vào 1 bank. Thử 12 Quiz cộng Final với 2.400 liên kết, khi rút 5, 10, 20 câu mỗi bài theo Concept cần lần lượt 510, 480, 624 yêu cầu. Rút 15 câu ngẫu nhiên không chia độ khó cần 480 yêu cầu. Giữ đủ 2.400 liên kết, đọc câu con 4.800 lần khi tạo, 9.600 lần khi chạy lại, không tạo trùng. Số request tăng để hạn chế thời gian mỗi lần chờ. Chưa đo trên máy chủ thật.
- UAT cần thử dữ liệu có ảnh, mất phản hồi sau ghi, nhiều pod, thời gian mỗi đợt, số câu rút và thời gian chờ hàng đợi. Không dùng lớp đang thi để kiểm thử.

Connector 0.1.21 phục vụ Dash-CMS khi tạo Quiz, Final và đưa bộ đề lên Library V2.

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

## Đọc điểm Quiz và Final từ Connector 0.1.22

Khi đã đọc đủ cấu trúc khóa học, Connector giữ nguyên điểm tổng hợp hợp lệ (kể cả 0). Nếu mọi phần có câu hỏi đã đủ điểm, bước lấy điểm thành phần bỏ qua truy vấn StudentModule. Với lớp thiếu điểm, Connector đọc lựa chọn đã lưu của các ngân hàng liên quan, lấy hợp các câu cần thiết theo lô và kiểm tra riêng từng sinh viên. Thiếu lựa chọn sau reset hoặc thiếu điểm của câu được chọn sẽ chặn tính điểm dự phòng cho phần đó. Khi cấu trúc thiếu, Connector vẫn tìm điểm ngoài bản đồ câu hỏi.

Luồng tính tiến độ chính thức giữ nguyên. Cần build image Open edX và cập nhật LMS cùng các dịch vụ dùng chung image. Không đổi API Dash, schema hay MFE. Kiểm tra sau rollout bằng cách so sánh cùng lớp trước và sau cập nhật, gồm điểm 0, chưa nộp, Final, reset, điểm tổng và tiến độ. Đo thời gian class-analytics riêng với lớp đã đủ điểm và lớp thiếu điểm.
