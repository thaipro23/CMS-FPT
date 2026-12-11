# CMS-FPT — snapshot nguồn

Đọc trực tiếp Git ngày **15/10/2026 (UTC)** trên `fpt-indigo-ui`, commit
[`c68efc2fcbae18eb1f7266a0fdcfee263d693496`](https://github.com/thaipro23/CMS-FPT/commit/c68efc2fcbae18eb1f7266a0fdcfee263d693496).
Source snapshot, không tự cập nhật theo catalog và không xác nhận deployed image.

| Thành phần | Nguồn đã xác minh | Giới hạn |
|---|---|---|
| Unit Reset | [setup.py](../openedx_unit_reset/setup.py): `0.4.19` | Cần kiểm tra version trong image đang chạy |
| Connector package | [setup.py](../openedx_connector_plugin/setup.py): `0.1.19` | Không đồng nhất với runtime tag |
| Connector runtime | [runtime.py](../openedx_connector_plugin/openedx_ai_connector/runtime.py): `25.9.16.5.109` | Cần đối chiếu runtime thực tế |
| Unit Reset schema | [0003 reconciliation](../openedx_unit_reset/openedx_unit_reset/migrations/0003_unitresetgradereconciliation.py) | Chưa kiểm tra migration DB production trong đợt tổng hợp docs |
| UI build baseline theo guide | Tutor `21.0.9`, Tutor MFE `21.0.2`, Indigo `21.2.1`, `release/ulmo.4` | Baseline tài liệu, không phải kiểm kê runtime vừa chạy |

## Làm lại Quiz tự luyện từ đầu lượt · 11/12/2026

Baseline `320efc7a`. Khi tạo Quiz có timer ở Dash CMS, giảng viên đặt số phút chờ N (mặc định 3, cho phép 0). Dash gửi `retake_cooldown_base=started_at` đến LMS. Mỗi lượt mới lưu mốc làm lại riêng. Ví dụ quiz 15 phút bắt đầu 10:00 mở làm lại lúc 10:03. Bấm xác nhận sẽ reset Unit và tạo lượt mới. Nếu tiếp tục làm thì timer và tự nộp khi hết giờ vẫn hoạt động. Final test và cấu hình cũ thiếu khóa này dùng mốc hết giờ.

Đã kiểm tra 39 ca Unit Reset (Django/SQLite và kiểm tra mã), biên 179,999/180 giây của nút Làm lại, đồng hồ máy khách lệch 5 phút và validation 0–10080 phút. Chưa chạy được bộ kiểm thử khóa dòng PostgreSQL do môi trường chặn socket. Chưa UAT trên Open edX hoặc triển khai production. Rollout plugin Unit Reset và Learning MFE trước frontend/backend/worker Dash CMS. Không cần migration.

## Cập nhật quy trình — 16/10/2026 (Asia/Ho_Chi_Minh)

Nguồn đọc trước thay đổi docs này: [`d1be98a171883ace245def277dcbe3d15cef03eb`](https://github.com/thaipro23/CMS-FPT/commit/d1be98a171883ace245def277dcbe3d15cef03eb).
Giữ nguyên mốc nguồn/nghiệp vụ và bằng chứng kiểm thử ở các phần bên dưới.

- Ghi rõ vai trò Principal Architect / Tech Lead / Senior Engineer trong `AGENTS.md`;
  quy tắc chuẩn ở [ENGINEERING_STANDARDS](ENGINEERING_STANDARDS.md).
- Mỗi phiên bản/hotfix/bàn giao phải cập nhật snapshot, tài liệu bị ảnh hưởng và
  catalog; chất lượng và tuyên bố hiệu năng cần bằng chứng, rủi ro phải được bàn giao.
- Phạm vi lần này: docs/hướng dẫn và catalog metadata; không thay đổi source ứng dụng,
  schema, VERSION/package, cấu hình runtime hoặc deploy. Hiệu năng ứng dụng: **KHÔNG
  ÁP DỤNG** cho thay đổi docs; không có số đo mới hoặc acceptance production mới.
- Kiểm chứng đã thực hiện: đối chiếu catalog nền với Git tree tại mốc nguồn trên;
  kiểm tra target của link Markdown, JSON và whitespace của tài liệu thay đổi.
  Không chạy lại test ứng dụng cho thay đổi thuần docs. Đối chiếu SHA/inventory
  catalog mới và HEAD sau publish là điều kiện bàn giao, kết quả ghi ở bàn giao cuối.
- Việc tiếp theo: áp dụng tiêu chuẩn cho thay đổi kế tiếp; các acceptance/deploy còn
  mở bên dưới vẫn cần xác minh. Bộ quy tắc trong docs không phải CI gate tự động.

## Thay đổi và bằng chứng

Guard 0.4.19 tái sử dụng successful XBlock lookup trong một invocation và dùng
read-only SplitMongo `bulk_operations(..., emit_signals=False)` để giảm deserialize
cấu trúc. Không cache lỗi/attempt state giữa request. [Profiling record](../openedx_unit_reset/QUIZ_GUARD_PERF_0_4_19.md)
ghi baseline 13/10: 554 POST `problem_check`, mean 9.96s, p95 39.65s, max 48.65s;
probe một learner timeout ở 10s với 494 `get_item`. Đây là **số liệu trước tối ưu**,
không phải kết quả đã rollout. Chưa chứng minh toàn bộ độ trễ Quiz đã giải quyết.

[Reset/reconciliation 0.4.18 record](../openedx_unit_reset/DEPLOY_RESET_0_4_18.md)
ghi 30 standalone reset tests, 39 Connector tests, 5 read-only selection tests;
Open edX image integration và concurrency PostgreSQL/MySQL thật chưa chạy tại
workspace của record đó. Các số này là bằng chứng nguồn, không phải test ứng dụng
vừa chạy lại khi sửa docs. Fixture/mock không xác minh hết hành vi nền tảng.

## Việc tiếp theo

1. Trước rollout, so cùng read-only guard profile trên UAT với baseline; xác minh
   image chứa Unit Reset 0.4.19, Connector runtime và migration 0003.
2. Acceptance trên test learner: giữ điểm Quiz 1/Final khi reset Quiz 2, đúng selected
   leaves/cooldown/timer/grade reconciliation, thêm lỗi publish/rebuild và concurrency.
3. Theo dõi `problem_check` p50/p95/p99, CPU LMS và 502/504 sau rollout; không tắt timer guard.
4. Custom Learning MFE ngoài repo chưa được đọc ở đợt docs này. Khi sửa UI/MFE phải
   kiểm tra branch `mfe-unit-reset-runtime-clean`, build context và smoke theo
   [FPT UI guide](FPT_INDIGO_UI.md).

Deploy/UAT/merge ổn định cần bằng chứng riêng. Chỉ đổi settings
`UNIT_RESET_QUIZ_GUARD_BULK_READ_ENABLED=False` nếu rollback scoped-read optimization
trong tác vụ vận hành đã xác định; giữ `UNIT_RESET_QUIZ_TIMER_SERVER_GUARD_ENABLED`.
