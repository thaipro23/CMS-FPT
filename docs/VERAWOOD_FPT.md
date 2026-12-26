# Open edX Verawood cho FPT · 21/12/2026

Trạng thái hiện tại là nhánh thử nghiệm. Chưa có bằng chứng về phiên bản image trên cụm, build Docker hoàn chỉnh hay migration trên cơ sở dữ liệu của trường.

## Mốc nguồn

| Thành phần | Mốc trên nhánh nâng cấp |
|---|---|
| CMS-FPT | Tích hợp từ `fpt-indigo-ui` tại `320efc7ae18dec68ec50f754bd04935e81d7fc58`, mốc cũ Ulmo.4 |
| Open edX | [release/verawood tại af61671aa4](https://github.com/openedx/openedx-platform/commit/af61671aa41e3f4365be9b1121433ed32a9a4c04) gồm các bản vá công bố [15–16/12](https://discuss.openedx.org/t/open-edx-developer-week-in-review-dec-10-16-2026/20446) |
| Tutor / MFE / Indigo | 22.0.5 / 22.1.2 / 22.1.0, common và Authn dùng release/verawood.2 |
| Learning | [852875f4a4](https://github.com/thaipro23/frontend-app-learning/commit/852875f4a43b783be71c6d3ed7777becfd6b92d4) từ openedx/frontend-app-learning `43cccb0559e973d52bb9d820b7acf687c64c97cc` với giao diện Verawood và Unit Reset theo từng lượt |
| Unit Reset | 0.4.20, giữ thao tác trên lượt đã chọn, thêm tối đa một lần lấy lại khóa trên PostgreSQL khi giao dịch ngoài cùng gặp xung đột trước khi reset. Không thêm migration riêng |
| Connector | 0.1.19, giữ chế độ quan sát ItemBank và chuyển tiếp cờ phát sự kiện khi reset đệ quy |

## Learning và làm lại Quiz

Dùng cùng nhánh `build/server-test` hoặc `build/production` ở CMS-FPT, frontend-app-learning và [CMS-AI](https://github.com/thaipro23/CMS-AI/tree/build/production). Cài plugin Unit Reset từ CMS-FPT. Hai script chuẩn bị Tutor kiểm tra cây Learning `bdf635d0209cefec26979568db419063eb78fe2c`. Khi triển khai UAT, cập nhật LMS, Studio và worker Open edX trước, tiếp theo MFE, cuối cùng backend, worker và giao diện Dash-CMS. Không cần migration riêng cho chức năng này. Quy trình nâng core Open edX vẫn cần bước nâng dữ liệu bên dưới.

| Khu vực | Đối chiếu và kiểm tra trên UAT |
|---|---|
| Header và footer | Giữ logo và menu Indigo, kiểm tra chỉ có một huy hiệu hiện diện trước menu người dùng và một footer FPT. Đã đối chiếu slot trong frontend-component-header 8.2.1 và footer 14.9.5 với cấu hình Tutor. |
| Trang học | Giữ sidebar, điều hướng, tiêu đề của Verawood. Chuyển sáng/tối, mở bài và thay đổi chiều cao iframe sau phản hồi. Video và HTML không có timer phải ẩn nút làm lại. |
| Quiz tự luyện | Tạo bài 15 phút, chờ 3 phút. Ở 02:59 nút bị khóa. Đúng 03:00 còn 12 phút, xác nhận làm lại chỉ xóa câu trả lời trong Unit đó, chọn lại câu và bắt đầu lượt 2 đủ 15 phút. Đặt 0 cho phép làm lại ngay. |
| Final Test | Với cấu hình mới, dùng `assessment_type=final_test` và `retake_cooldown_base=started_at`. Chờ từ lúc bắt đầu từng lượt, 0 cho phép ngay. Cấu hình cũ thiếu mốc hoặc dùng `expires_at` vẫn tính từ khi hết giờ. Giữ mốc của lượt đang chạy. Mỗi Quiz cũ muốn bật sớm cần kiểm tra đúng course và Unit trong Django Admin, giữ các khóa metadata hiện có rồi bổ sung `assessment_type=quiz`, `retake_cooldown_base=started_at` vào `UnitQuizTimerConfig.metadata_json` và đặt `cooldown_seconds` cho lượt mới. |
| Đồng thời và hết giờ | Thử hai tab, F5, mạng chậm. Chỉ tab nhận quyền tự nộp gửi đáp án. Xác nhận cấu hình `AI_QUIZ_RUNTIME_ALLOWED_ORIGINS` chứa chính xác origin MFE của môi trường. Kiểm tra điểm của các Unit khác và hàng đợi tính lại điểm. |
| Log học tập | Kiểm tra tracking.log có sự kiện server với `unit_reset_nonce=quiz-session:<id>` và `started_at` cùng mã khi F5, mã mới khi reset thành công. Xác minh `problem_check` có phiên bản nội dung và mã câu nếu CAPA cung cấp định nghĩa. Có thể tắt phần bổ sung bằng `UNIT_RESET_QUIZ_ANALYTICS_ENABLED=False`. |

Đã chạy thử component trong Chromium với API mô phỏng và mã iframe từ plugin, kiểm thử Django độc lập, kiểm tra các slot và render Tutor. Cần thử lại với dữ liệu mẫu trên LMS và image thật. Thay đổi quy tắc đạt tuyệt đối của nhánh `feat/global-perfect-pass-ulmo4-20261021` tách riêng khỏi thay đổi Learning.

## Kiểm kê chỉ đọc

Trên máy quản trị đang dùng môi trường hiện tại, lưu kết quả sau cùng với mã nguồn và digest image do CI cấp.

```bash
tutor --version
tutor config printvalue OPENEDX_COMMON_VERSION
tutor config printvalue EDX_PLATFORM_VERSION
tutor plugins list
kubectl config current-context
kubectl -n openedx get deployment -o 'custom-columns=NAME:.metadata.name,IMAGES:.spec.template.spec.containers[*].image'
kubectl -n openedx get pods -o 'custom-columns=NAME:.metadata.name,DIGEST:.status.containerStatuses[*].imageID'
```

## Build theo môi trường

Thực hiện theo [hướng dẫn server test và máy cá nhân](BUILD_TARGETS.md). Giữ config vận hành độc lập. Không dùng lệnh restart Tutor local trên cụm Kubernetes.

## Nâng cấp Kubernetes sau khi có bản sao lưu và cửa sổ bảo trì

1. Kiểm tra nhánh thực chạy là Ulmo. Nếu phiên bản khác, xác định lại đường nâng cấp. Tách biệt môi trường build khỏi môi trường triển khai. Giữ nguyên thư mục env của Tutor cũ cho đến khi chạy các tác vụ chuyển phiên bản. Chạy `tutor config save` trước trên môi trường cũ có thể khiến Tutor bỏ qua chúng. Xem [hướng dẫn Tutor](https://docs.tutor.edly.io/upgrading.html) và [ghi chú Verawood](https://docs.openedx.org/en/latest/community/release_notes/verawood/dev_op_release_notes.html).
2. Chặn ghi trong thời gian bảo trì, đợi tác vụ đang chạy kết thúc. Sao lưu và thử phục hồi MySQL, MongoDB, tệp MinIO, cấu hình, manifests, dữ liệu cần thiết và digest image cũ. Đối chiếu quyền và tên cơ sở dữ liệu dịch vụ ngoài cụm. Không dùng dữ liệu sinh viên thật để thử reset.
3. Với Tutor Kubernetes quản lý trực tiếp, kiểm tra context và namespace, chuẩn bị cùng bộ plugin và image riêng. Chạy quy trình nâng cấp một lần của Tutor 22. Nếu phải chạy riêng, bước từ Ulmo là `tutor k8s upgrade --from ulmo` trước khi hoàn thành bằng `tutor k8s launch`. Không chạy lặp bước chuyển phiên bản. Cụm dùng GitOps cần thực hiện các bước tương đương bằng pipeline quản lý cụm, tránh ghi đè cấu hình đang vận hành.
4. [Tutor 22.0.5](https://github.com/overhangio/tutor/blob/v22.0.5/tutor/commands/upgrade/k8s.py) chuyển Meilisearch v1.8 sang v1.36.0. Hai định dạng chỉ mục không tương thích. Với Meilisearch do Tutor quản lý, bước upgrade di chuyển dữ liệu chỉ mục và có thể xóa Deployment để tạo lại. Với dịch vụ ngoài, cần chuyển phiên bản riêng. Giữ bản sao để khôi phục. Không xóa PVC. Kiểm tra init jobs, migration LMS/CMS, reindex Studio và khóa học. Nếu `OPENEDX_INIT_REINDEX_COURSES` tắt, chạy job reindex khóa học sau khi dịch vụ sẵn sàng.
5. Kiểm tra đồng bộ phiên bản LMS, CMS, worker và MFE. Thử FEID/Google, từ chối tài khoản chưa liên kết, phân quyền tải báo cáo, tìm kiếm, import/export Studio, publish Library, điểm và completion. Kiểm tra timer, reset chọn đúng Unit, giữ điểm Unit khác và Connector đọc hai lần không làm thay đổi lựa chọn. Theo dõi lỗi và hàng đợi trước mở truy cập.
6. Nếu migration hoặc kiểm tra nghiệp vụ thất bại, tiếp tục chặn ghi. Khôi phục đồng bộ cấu hình, image và dữ liệu từ mốc đã diễn tập, gồm chỉ mục phù hợp phiên bản. Đổi tag image riêng lẻ không hoàn tác migration.

## Phạm vi kiểm chứng

Đã kiểm tra cây Git theo SHA, chạy kiểm thử plugin độc lập, thử ba ca khóa trên PostgreSQL 16 tạm, render Tutor 22 với cấu hình thử, kiểm tra mount, áp dụng bản vá lên Authn/Authoring Verawood và template Indigo/Studio. Chưa chạy toàn bộ Open edX, MySQL thực, pipeline FEID và endpoint tải báo cáo trong LMS, build Docker, migration hoặc UAT Kubernetes. Cần kiểm tra những phần này trước khi gộp.