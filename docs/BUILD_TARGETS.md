# Build Open edX và Dash-CMS theo môi trường

Dùng cùng tên nhánh trong ba kho. Hai nhánh có thể trỏ đến cùng commit đã kiểm tra. Tên nhánh đang checkout quyết định môi trường. Script dừng nếu các kho lệch nhánh, có thay đổi cục bộ hoặc Learning sai cây mã nguồn đã duyệt. Không dùng detached HEAD. Đặt mã nguồn trong filesystem Linux hoặc WSL2 để giữ symlink và quyền tệp.

| Nhánh | Máy thực hiện | Kết quả |
|---|---|---|
| `build/server-test` | Server test, Docker local | Bốn image `fpt-local/*` và danh sách tag local. Từ chối publish. |
| `build/production` | Máy cá nhân Linux hoặc WSL2, Docker local | Build bốn image, kiểm tra, sau đó publish riêng lên `harbor.poly.edu.vn/acms`. Kubernetes dùng digest. |

## Chuẩn bị trên từng máy

Cần Git, Python 3.12 có venv, Docker Engine hoặc Docker Desktop tích hợp WSL2, Buildx, Node.js và đủ dung lượng cho Open edX. Đích là Linux amd64. Xác minh Docker context trỏ về máy đang build. Dùng bộ lệnh dưới đây trong thư mục mới, chọn đúng một dòng khai báo nhánh.

```bash
BRANCH=build/server-test
# Trên máy cá nhân, thay dòng trên bằng BRANCH=build/production
WORK="$HOME/fpt-${BRANCH##*/}"
mkdir -p "$WORK" && cd "$WORK"
git clone --branch "$BRANCH" https://github.com/thaipro23/CMS-FPT.git edx-platform
git clone --branch "$BRANCH" https://github.com/thaipro23/frontend-app-learning.git frontend-app-learning
git clone --branch "$BRANCH" https://github.com/thaipro23/CMS-AI.git CMS-AI
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install 'tutor[full]==22.0.5' 'tutor-mfe==22.1.2' 'tutor-indigo==22.1.0'
docker context show
docker buildx inspect default
cd edx-platform
```

### Kiểm tra tên miền trước khi build

Các địa chỉ test là giá trị đề xuất. Chỉnh qua biến môi trường trước khi chạy nếu DNS thực tế khác. Dùng hostname thuần, không kèm giao thức hoặc đường dẫn. Production dùng cấu hình cố định theo các miền hiện có của FPT và Jenkinsfile.

| Biến cho test | Mặc định test | Production |
|---|---|---|
| FPT_TEST_LMS | cms-test.poly.edu.vn | cms.fpl.edu.vn |
| FPT_TEST_CMS | scms-test.poly.edu.vn | scms.fpl.edu.vn |
| FPT_TEST_MFE | app.cms-test.poly.edu.vn | edx.cms.fpl.edu.vn |
| FPT_TEST_DASH | ai.cms-test.poly.edu.vn | dash-cms.fpl.edu.vn |
| FPT_TEST_API | api-ai.cms-test.poly.edu.vn | dash-cms.fpl.edu.vn |

```bash
python scripts/fpt-release.py prepare
python scripts/fpt-release.py build
```

`prepare` kiểm tra phiên bản, mount và cấu hình trước khi build. `build` tự chạy cả phần chuẩn bị. Script dùng thư mục Tutor tạm rồi xóa khi kết thúc. Không đặt thông tin đăng nhập, config thật hoặc .env riêng vào checkout. Cấu hình build dùng endpoint MinIO giả để render plugin. Tuyệt đối không lấy cấu hình này cho runtime. Tại môi trường chạy thật cần cấu hình riêng MinIO, DB, Redis, FEID, CORS, CSRF, domain, API và `AI_QUIZ_RUNTIME_ALLOWED_ORIGINS` bao gồm đúng origin MFE.

## Server test

```bash
cat ~/.local/share/fpt-build/server-test/built.json
```

Dùng hai tag `openedx`, `mfe` cho `DOCKER_IMAGE_OPENEDX`, `MFE_DOCKER_IMAGE` trong Tutor test. Dùng `ai-server-backend`, `ai-server-frontend` cho `BACKEND_IMAGE`, `FRONTEND_IMAGE` trong Compose test. Chạy dịch vụ test với image local trên chính Docker Engine đã build, không ép pull. Bước build không dừng dịch vụ, khởi động lại hoặc migrate DB. Không dùng script clean rebuild cũ. Thử [các tình huống Learning và Unit Reset](VERAWOOD_FPT.md#learning-và-làm-lại-quiz) trước khi đưa mã lên nhánh production.

## Máy cá nhân và Harbor

Kiểm tra đúng dự án Harbor, quyền push và CA tin cậy. Sau khi build production thành công trên cùng máy, chạy từ thư mục edx-platform.

```bash
docker login harbor.poly.edu.vn
python scripts/fpt-release.py publish
```

Script đối chiếu ba SHA và bốn ID local, push từng tag riêng, kiểm tra digest và đọc lại manifest trên registry. Nếu lỗi giữa chừng, một số tag có thể đã tồn tại. Không dùng bộ thiếu image. File phát hành chỉ được tạo khi đủ bốn digest. Chuyển đúng file `~/.local/share/fpt-build/production/vw-*.json` mà lệnh in ra sang máy quản trị qua kênh tin cậy, đối chiếu checksum trước khi dùng. Giữ file của lần triển khai trước.

## Máy quản trị Kubernetes

Lệnh bên dưới chỉ đổi image trên cụm đã nâng Verawood, đã áp cấu hình và migration tương ứng. Nếu cụm vẫn chạy Ulmo, bắt buộc xem [quy trình nâng cấp và khôi phục](VERAWOOD_FPT.md) trước. Khi có Alembic migration, dùng job riêng với cùng digest backend sau khi sao lưu. Xác minh quyền pull Harbor, `harbor-regcred` hoặc ServiceAccount tương ứng trong namespace và kiến trúc node. Với GitOps, cập nhật các digest vào nguồn quản lý cụm và đồng bộ qua GitOps để tránh tự hoàn tác.

```bash
kubectl config current-context
python3 scripts/fpt-k8s-images.py ./release.json --context TEN_CONTEXT_PROD --namespace openedx
```

Thay tên file và context bằng giá trị đã kiểm tra. Lệnh mặc định dry-run trên API server. Kiểm tra đúng namespace, các tên container và 12 Deployment. Chỉ thêm `--apply` sau khi sẵn sàng rollout trên cụm quản lý trực tiếp. Mỗi Deployment được kiểm tra UID, container và image cũ trước khi đổi. Lệnh dừng ở lỗi đầu tiên, có thể đã cập nhật một phần. Đối chiếu rollout, Pod imageID, readiness, đăng nhập, Learning, Quiz, log và queue. Nếu lỗi và schema còn tương thích, dùng file release trước với cùng quy trình. Nếu schema không tương thích, khôi phục đồng bộ theo bản sao lưu.

| Image | Deployment |
|---|---|
| openedx | lms, cms, lms-worker, cms-worker |
| mfe | mfe |
| ai-server-backend | ai-server-backend, ai-server-worker, ai-server-worker-bulk, ai-server-worker-heavy, ai-server-worker-analytics, ai-server-beat |
| ai-server-frontend | ai-server-frontend |
