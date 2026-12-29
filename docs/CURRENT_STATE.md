# CMS-FPT — snapshot nguồn

**29/12/2026 (VN) · fix/ulmo-rerun-quiz-timers → build/production-ulmo**, nền `0e9d5bee41`, tích hợp #10 và #11 tại `1d251f1c9c`. Unit Reset 0.4.21 sao chép timer riêng khi Studio Re-run. [Phạm vi và UAT](FPT_CMS_QUIZ_PERFORMANCE.md#rerun-timers). Không thay schema, MFE, Dash hoặc dữ liệu người học.

Django 4.2, Python 3.12, Studio mô phỏng. Từ `openedx_unit_reset` chạy `python -m pytest -c /dev/null --rootdir=. --confcutdir=. tests --ignore=tests/analytics` (55 đạt, 3 ca khóa dòng bỏ qua trên SQLite), chạy riêng `tests/analytics` (4 đạt). PostgreSQL 16.2 tạm, chạy `tests/test_rerun_timers.py tests/test_reset_row_locks.py` (12 đạt, gồm ba ca khóa dòng). Đã sửa E306 trong test và kiểm tra lại pycodestyle. Ruff E9,F đạt trên tệp sửa, toàn plugin còn F401 cũ trong test_reset_runtime.py. Chưa thử Studio, MySQL, broker hoặc image thực, chưa đo tải hay triển khai production.

**29/12/2026 (VN) · perf/ulmo-quiz-final-grade-recovery → build/production-ulmo** · Tích hợp [Connector 0.1.22](FPT_CMS_QUIZ_PERFORMANCE.md) trên nền `46040e0279`. Giữ kiểm tra image của #10. Đã chạy 73 kiểm thử Connector với dữ liệu mô phỏng và kiểm tra cú pháp build. Chưa đo trên lớp thật hay triển khai image. Kiểm tra điểm tổng hợp, phần thiếu, reset, điểm 0 và thời gian truy vấn trên lớp thử trước rollout.

**28/12/2026 (VN) · Ulmo.5** · Kiểm tra image MFE đã build bằng `bash scripts/fpt-ui-verify-mfe.sh "$MFE_IMAGE"`. Quy tắc kiểm tra JS, CSS và tài nguyên nằm ở `scripts/fpt-verify-mfe-assets.py`.

Nền 0e9d5bee41. Thay hai dấu hiệu CSS đã lỗi thời bằng màu nền, bố cục và nút SSO thực tế trong authn.patch. Kiểm tra tệp đóng gói, bỏ qua source map. Đã chạy unittest, ShellCheck và thử quy trình với Docker mô phỏng. Chưa kiểm tra image thật hoặc trình duyệt. Không thay đổi mã chạy của MFE, dữ liệu hay cấu hình cluster. Cần kiểm tra đúng tag và UAT trước khi push.

**28/12/2026 (VN) · build/production-ulmo** · [Chặn tự đăng ký LMS và Studio](ULMO5_FPT_CANDIDATE.md#public-registration). Cấu hình production trong `lms/envs/production.py` và `cms/envs/production.py`, kiểm tra tại `openedx/core/djangoapps/user_authn/views/register.py` trước khi xử lý biểu mẫu.

Nền 761ee946c5. Đã thử riêng hàm POST với Django trên 5 đường dẫn cho mỗi ứng dụng, kiểm tra cú pháp và 68 test connector. Không thay đổi schema, job hoặc luồng SSO. Không đo tải vì kiểm tra cờ trước khi đọc dữ liệu. Chưa xác minh image hoặc production. Cần kiểm tra lại cấu hình sau khi render và chạy UAT.

**26/12/2026 · build/production-ulmo** · [Ulmo.5, Tutor 21 và Learning](ULMO5_FPT_CANDIDATE.md) · [Connector 0.1.21, Quiz và Final](FPT_CMS_QUIZ_PERFORMANCE.md). Nguồn để build riêng, cần kiểm tra image và UAT trước triển khai. Các mốc cũ bên dưới dùng để đối chiếu.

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
